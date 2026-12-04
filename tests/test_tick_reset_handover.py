"""连批推进与重置的交接测试。

覆盖：
1. 连推中重置：当前拍结束后生效，跳过剩余拍；被中止的推进回报已完成拍数、
   各拍报告与重置前状态快照，并带 aborted 标记。
2. 重置返回第 0 拍后即可复用旧帧号，无需等旧推进回包。
3. 重置前已在排队的旧推进请求被取消，不给新会话加拍。
4. 无重置时多个推进请求依次执行、不交叉，回包维持原格式。

为让「重置插进两拍之间」在测试中稳定复现，用 monkeypatch 给单拍迁移注入
固定延时；被测逻辑本身不依赖延时。
"""

from __future__ import annotations

import threading
import time
from typing import Callable, Optional

import pytest

from app.main import SessionRuntime
from app.sim import Config, Simulation

DEFAULT_CONFIG = Config(buffer_capacity=8, trigger_ticks=3, recovery_ticks=3)


def _slow_ticks(sim: Simulation, delay: float = 0.03) -> Callable[[], None]:
    """把单拍迁移包一层延时，返回恢复函数。"""
    original = sim.advance_tick

    def slow_advance_tick():
        time.sleep(delay)
        return original()

    sim.advance_tick = slow_advance_tick  # type: ignore[method-assign]

    def restore() -> None:
        sim.advance_tick = original  # type: ignore[method-assign]

    return restore


def _wait_until(predicate: Callable[[], bool], timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.002)
    raise AssertionError("等待条件超时")


@pytest.fixture()
def runtime() -> SessionRuntime:
    sim = Simulation(DEFAULT_CONFIG)
    return SessionRuntime(sim)


def test_reset_during_rolling_advance_aborts_after_current_tick(
    runtime: SessionRuntime,
) -> None:
    sim = runtime.sim
    # 先在旧会话里积累一些状态：提交 #1/#2 并在无暂停时推进 2 拍（#1、#2 已发送）。
    sim.submit_frame(1, "storage")
    sim.submit_frame(2, "storage")
    runtime.advance(2)

    restore = _slow_ticks(sim)
    result: dict = {}

    def run_advance() -> None:
        result["advance"] = runtime.advance(10)

    worker = threading.Thread(target=run_advance)
    worker.start()
    try:
        # 等到第 3 拍（连推的第 1 拍）已经落地，再发起重置。
        _wait_until(lambda: sim.tick >= 3)
        reset_snapshot = runtime.reset()
    finally:
        worker.join(timeout=5)
        restore()

    assert not worker.is_alive(), "被重置的连推请求应立即返回，而不是等整批跑完"
    body = result["advance"]
    assert body["aborted"] is True
    assert body["abort_reason"] == "session_reset"
    completed = body["advanced"]
    # 重置在拍间生效：至少完成当前拍，且绝不会跑满请求的 10 拍。
    assert 1 <= completed < 10
    assert len(body["reports"]) == completed
    # 只跑了紧接旧 tick=2 的连续若干拍，没有被重置打断后串到别的拍号。
    assert [r["tick"] for r in body["reports"]] == list(range(3, 3 + completed))
    # 被中止请求看到的是重建之前的状态快照。
    assert body["state"]["tick"] == 2 + completed
    assert body["state"]["tick"] < 3 + 10

    # 重置请求本身返回第 0 拍快照。
    assert reset_snapshot["tick"] == 0
    assert reset_snapshot["counters"]["submitted_total"] == 0
    # 新会话没有被旧连推补拍。
    assert sim.tick == 0


def test_frame_number_reusable_right_after_reset(
    runtime: SessionRuntime,
) -> None:
    sim = runtime.sim
    first = sim.submit_frame(1, "storage")
    assert first.status == "queued"
    runtime.advance(3)  # #1 已发送，旧会话中编号 1 已占用

    restore = _slow_ticks(sim)
    result: dict = {}

    def run_advance() -> None:
        result["advance"] = runtime.advance(10)

    worker = threading.Thread(target=run_advance)
    worker.start()
    try:
        _wait_until(lambda: sim.tick >= 1)
        reset_snapshot = runtime.reset()
        # 重置一回包就复用旧编号，不必等待仍在收尾的旧推进请求。
        reused = sim.submit_frame(1, "management")
        assert reused.status == "queued"
        assert reused.submit_seq == 1  # 新会话的序号从头开始
        assert reset_snapshot["tick"] == 0
        fresh = runtime.advance(1)
        assert fresh.get("aborted", False) is False
        assert fresh["state"]["tick"] == 1
        assert fresh["reports"][0]["sent"]["number"] == 1
        assert fresh["reports"][0]["sent"]["kind"] == "management"
    finally:
        worker.join(timeout=5)
        restore()

    old = result["advance"]
    assert old["aborted"] is True
    # 旧请求回报的仍是旧会话快照，不暴露新会话。
    assert old["state"]["tick"] >= 1


def test_queued_old_advance_canceled_by_reset(runtime: SessionRuntime) -> None:
    sim = runtime.sim
    sim.submit_frame(1, "storage")
    restore = _slow_ticks(sim)

    queued: dict = {}
    queued_token_ready = threading.Event()

    def first_advance() -> None:
        queued["first"] = runtime.advance(10)

    def queued_advance() -> None:
        # 模拟中间件：请求在重置之前到达并取号，然后因线程池/批次锁排队。
        token = runtime.arrival_token()
        queued_token_ready.set()
        queued["second"] = runtime.advance(5, token=token)

    first = threading.Thread(target=first_advance)
    second = threading.Thread(target=queued_advance)
    first.start()
    try:
        _wait_until(lambda: sim.tick >= 1)
        second.start()
        assert queued_token_ready.wait(timeout=3), "旧推进请求应已到达并取号"
        reset_snapshot = runtime.reset()
    finally:
        first.join(timeout=5)
        second.join(timeout=5)
        restore()

    assert not first.is_alive() and not second.is_alive()
    assert queued["first"]["aborted"] is True
    old = queued["second"]
    assert old["aborted"] is True
    assert old["advanced"] == 0 and old["reports"] == []
    # 排队旧请求拿到的是它所属旧会话在重置前的快照，而不是新会话状态。
    assert old["state"]["tick"] == queued["first"]["state"]["tick"] >= 1
    assert reset_snapshot["tick"] == 0

    # 新会话从 0 开始，旧请求没有偷偷加拍。
    assert sim.tick == 0
    fresh = runtime.advance(2)
    assert [r["tick"] for r in fresh["reports"]] == [1, 2]
    assert "aborted" not in fresh


def test_concurrent_advances_serialize_without_reset(runtime: SessionRuntime) -> None:
    sim = runtime.sim
    for n in (1, 2, 3, 4, 5, 6):
        sim.submit_frame(n, "storage")
    restore = _slow_ticks(sim)
    results: dict[str, dict] = {}

    def advance(name: str, count: int) -> None:
        results[name] = runtime.advance(count)

    a = threading.Thread(target=advance, args=("a", 3))
    b = threading.Thread(target=advance, args=("b", 3))
    a.start()
    time.sleep(0.01)  # 让 a 先到，更接近“依次执行”的真实排队
    b.start()
    try:
        a.join(timeout=10)
        b.join(timeout=10)
    finally:
        restore()

    assert not a.is_alive() and not b.is_alive()
    for body in results.values():
        assert "aborted" not in body
        assert body["advanced"] == 3
        assert set(body) == {"advanced", "reports", "state"}
    ticks = [r["tick"] for body in results.values() for r in body["reports"]]
    assert ticks == [1, 2, 3, 4, 5, 6], "两个推进请求应整批依次执行，不交叉"
    assert [f["number"] for f in sim.frame_records(status="sent")] == [1, 2, 3, 4, 5, 6]
