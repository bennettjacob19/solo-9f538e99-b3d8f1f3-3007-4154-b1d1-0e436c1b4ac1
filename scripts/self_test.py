#!/usr/bin/env python3
"""PFC 单出口演练 —— 核心状态机自测（仅依赖标准库）。

直接运行：
    python scripts/self_test.py
或在容器中：
    docker compose --profile selftest run --rm selftest

重点覆盖任务要求的两个必测场景：
  1. 暂停续期（续延）沿用已等待拍数，不重新计时；
  2. 恢复观察期内再次暂停，恢复时间重新计算。
并覆盖：每拍一帧 / 管理优先 / 同级 FIFO、触发隔离条件、隔离拒收、
丢弃腾位、管理帧保护路径、两级容量硬上限、隔离前不丢帧、全链路记录。
"""

from __future__ import annotations

import os
import sys
from typing import Any, List

# 允许从仓库任意位置运行：把仓库根目录加入 sys.path。
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app.sim import (  # noqa: E402
    Config,
    DuplicateFrameError,
    InvalidOperationError,
    IsolationState,
    Simulation,
)

CHECKS = 0
FAILURES: List[str] = []


def check(condition: bool, message: str) -> None:
    global CHECKS
    CHECKS += 1
    if condition:
        print(f"  [PASS] {message}")
    else:
        FAILURES.append(message)
        print(f"  [FAIL] {message}")


def section(title: str) -> None:
    print(f"\n=== {title} ===")


def assert_capacity_invariant(sim: Simulation, tag: str) -> None:
    occ = sim.occupancy()
    check(
        occ["total"] == occ["storage"] + occ["management"],
        f"[{tag}] 两级占用合计自洽 ({occ['storage']}+{occ['management']}={occ['total']})",
    )
    check(
        occ["total"] <= occ["capacity"],
        f"[{tag}] 合计占用 {occ['total']} <= 总缓存 {occ['capacity']}",
    )
    check(
        len(sim.storage_q) == occ["storage"] and len(sim.management_q) == occ["management"],
        f"[{tag}] 队列长度与占用计数一致",
    )


def sent_numbers(reports: List[Any]) -> List[int]:
    return [r.sent["number"] for r in reports if r.sent]


# ---------------------------------------------------------------------------
def test_scheduling_priority_and_fifo() -> None:
    section("场景 1：每拍最多一帧、管理帧严格优先、同级按入队顺序 FIFO")
    sim = Simulation(Config(buffer_capacity=10, trigger_ticks=3, recovery_ticks=3))
    # 编号故意不按提交顺序，证明排序依据是入队顺序而非编号大小。
    sim.submit_frame(5, "storage")
    sim.submit_frame(2, "storage")
    sim.submit_frame(101, "management")
    sim.submit_frame(9, "storage")
    sim.submit_frame(102, "management")

    reports = [sim.advance_tick() for _ in range(5)]
    order = sent_numbers(reports)
    check(order == [101, 102, 5, 2, 9], f"实际发送顺序 {order}，期望 [101, 102, 5, 2, 9]")
    check(all(r.sent is not None for r in reports), "前 5 拍每拍恰好发送一帧")
    check(sim.occupancy()["total"] == 0, "5 帧全部发完后两级占用为 0")
    for number, tick in [(101, 1), (102, 2), (5, 3), (2, 4), (9, 5)]:
        record = sim.frames[number]
        check(record.status == "sent" and record.resolved_tick == tick,
              f"帧 #{number} 记录为 sent，发送拍号 {tick}（实际 {record.resolved_tick}）")
    assert_capacity_invariant(sim, "sched")


def test_pause_renewal_carries_wait_ticks() -> None:
    section("场景 2（必测）：暂停续期沿用已等拍数")
    # 2a：短时暂停用尽 -> 等待 2 拍 -> 续延 -> 第 3 拍触发。
    sim = Simulation(Config(buffer_capacity=8, trigger_ticks=3, recovery_ticks=3))
    for number in (1, 2, 3, 4):
        sim.submit_frame(number, "storage")
    sim.set_pause(2)

    r1 = sim.advance_tick()
    r2 = sim.advance_tick()
    check(r1.trigger_progress == 1 and r2.trigger_progress == 2,
          f"前两拍触发等待进度 {r1.trigger_progress}->{r2.trigger_progress}（期望 1->2）")
    check(sim.isolation is IsolationState.NORMAL, "暂停 2 拍期间（需满 3 拍）尚未隔离")
    check(sim.pause_status()["active"] is False, "第 2 拍末限时暂停用尽")

    status = sim.set_pause(5)  # 续延：剩余 0 + 5
    check(status["remaining_ticks"] == 5, f"续延后剩余 {status['remaining_ticks']} 拍（期望 5）")
    r3 = sim.advance_tick()
    check(sim.isolation is IsolationState.ISOLATED and r3.isolation_after == "isolated",
          f"续延后第 3 个满足条件的拍（总第 3 拍）触发隔离，实际状态 {sim.isolation.value}")
    check(sim.isolated_since_tick == 3, f"隔离起始拍号 {sim.isolated_since_tick}（期望 3）")
    check(any(e.type == "isolation_triggered" for e in sim.events), "事件流包含 isolation_triggered")

    # 2b：暂停仍有效时续延（剩余累加），进度连续累计到阈值。
    sim2 = Simulation(Config(buffer_capacity=16, trigger_ticks=4, recovery_ticks=3))
    for number in range(1, 6):
        sim2.submit_frame(number, "storage")
    sim2.set_pause(3)
    sim2.advance_tick()  # 进度 1，剩余 2
    sim2.advance_tick()  # 进度 2，剩余 1
    status2 = sim2.set_pause(2)  # 续延累加：1 + 2 = 3
    check(status2["remaining_ticks"] == 3,
          f"有效暂停中续延 2 拍后剩余 {status2['remaining_ticks']}（期望 3，累加而非重置）")
    sim2.advance_tick()  # 进度 3
    r4 = sim2.advance_tick()  # 进度 4 -> 隔离
    check(sim2.isolation is IsolationState.ISOLATED and sim2.tick == 4,
          "若续期重置等待计数则第 4 拍不会隔离；实际第 4 拍如期隔离，证明已等拍数沿用")
    assert_capacity_invariant(sim2, "renew-active")

    # 2c：暂停真正解除（非续延）会打断连续性，进度清零且存储帧恢复发送。
    sim3 = Simulation(Config(buffer_capacity=8, trigger_ticks=3, recovery_ticks=3))
    sim3.submit_frame(1, "storage")
    sim3.submit_frame(2, "storage")
    sim3.set_pause(2)
    sim3.advance_tick()
    sim3.advance_tick()  # 进度 2，暂停用尽
    r3 = sim3.advance_tick()  # 本拍无暂停：发送 #1，触发进度清零
    check(r3.sent is not None and r3.sent["number"] == 1, "暂停解除后存储帧恢复发送（#1）")
    check(sim3.trigger_progress == 0 and sim3.isolation is IsolationState.NORMAL,
          "暂停连续性中断后触发等待计数清零，不触发隔离")
    check(sim3.frames[1].status == "sent" and sim3.frames[2].status == "queued",
          "帧记录状态符合预期（#1 sent，#2 queued）")


def test_isolation_reject_discard_and_management_protection() -> None:
    section("场景 3：触发隔离 -> 拒收新存储帧 -> 丢弃积压腾位 -> 管理帧准入优先")
    sim = Simulation(Config(buffer_capacity=6, trigger_ticks=2, recovery_ticks=3))
    for number in range(1, 7):  # 6 个存储帧恰好占满总缓存
        sim.submit_frame(number, "storage")
    assert_capacity_invariant(sim, "fill")
    check(sim.occupancy()["free"] == 0, "6 帧占满容量 6")

    sim.set_pause(10)
    r1 = sim.advance_tick()
    r2 = sim.advance_tick()
    check(r1.trigger_progress == 1 and r1.sent is None, "第 1 拍：暂停+积压，进度 1，存储帧不发送")
    check(sim.isolation is IsolationState.ISOLATED and r2.isolation_after == "isolated",
          "连续满 2 拍后第 2 拍末进入隔离")

    dropped_before = [f for f in sim.frames.values() if f.status == "dropped"]
    check(dropped_before == [], "隔离触发前没有丢弃任何已接收帧")
    assert_capacity_invariant(sim, "isolated-entry")

    # 隔离时新存储帧一律拒收。
    rejected = sim.submit_frame(7, "storage")
    check(rejected.status == "rejected" and rejected.reason == "isolated",
          f"隔离中提交存储帧 #7 被拒收（status={rejected.status}, reason={rejected.reason}）")
    check(sim.occupancy()["total"] == 6, "被拒收帧不占缓存，合计仍为 6")
    check(sim.frames[7].resolved_tick == 2, "拒收记录带处置拍号")

    # 丢弃最老 1 帧腾位。
    discarded = sim.discard_storage(count=1)
    check(discarded == [1], f"按 FIFO 丢弃最老积压 #1，实际 {discarded}")
    check(sim.frames[1].status == "dropped" and sim.frames[1].reason == "isolated_backlog_reclaim",
          "#1 留下 dropped + 原因记录")
    occ = sim.occupancy()
    check(occ["storage"] == 5 and occ["management"] == 0 and occ["total"] == 5 and occ["free"] == 1,
          f"丢弃后两级占用 {occ}")

    # 存储仍占 5/6 时提交管理帧：必须被接纳（不能因存储占位被拒收）。
    mgmt = sim.submit_frame(100, "management")
    check(mgmt.status == "queued", f"管理帧 #100 成功入队（status={mgmt.status}）")
    check(sim.occupancy()["total"] == 6, "管理帧入队后合计回到容量上限 6，未超限")

    # 下一拍管理帧严格优先发送（存储仍在暂停中）。
    r3 = sim.advance_tick()
    check(r3.sent is not None and r3.sent["number"] == 100 and r3.sent_kind == "management",
          "第 3 拍优先发送管理帧 #100")

    # 按编号丢弃 + 丢弃全部剩余。
    d2 = sim.discard_storage(numbers=[2, 3])
    check(d2 == [2, 3], f"按编号丢弃 #2,#3，实际 {d2}")
    d3 = sim.discard_storage()
    check(sorted(d3) == [4, 5, 6], f"默认丢弃全部剩余存储积压，实际 {sorted(d3)}")
    check(sim.occupancy()["storage"] == 0, "存储积压已清空")
    assert_capacity_invariant(sim, "after-discard")

    # 非隔离态禁止丢弃。
    normal = Simulation(Config(buffer_capacity=8, trigger_ticks=3, recovery_ticks=3))
    normal.submit_frame(1, "storage")
    raised = False
    try:
        normal.discard_storage()
    except InvalidOperationError:
        raised = True
    check(raised, "正常态调用丢弃接口返回 InvalidOperationError（隔离前不丢帧）")

    # 容量满时新存储帧按 buffer_full 拒收并留痕。
    full = Simulation(Config(buffer_capacity=2, trigger_ticks=3, recovery_ticks=3))
    full.submit_frame(1, "storage")
    full.submit_frame(2, "storage")
    r = full.submit_frame(3, "storage")
    check(r.status == "rejected" and r.reason == "buffer_full",
          f"容量满时存储帧 #3 被记为 buffer_full 拒收（{r.status}/{r.reason}）")

    # 编号唯一约束。
    dup_raised = False
    try:
        full.submit_frame(1, "storage")
    except DuplicateFrameError:
        dup_raised = True
    check(dup_raised, "重复帧编号抛出 DuplicateFrameError")


def test_recovery_window_and_repause_reset() -> None:
    section("场景 4（必测）：连续无暂停满恢复拍数才恢复；恢复中再次暂停重新计算")
    sim = Simulation(Config(buffer_capacity=8, trigger_ticks=2, recovery_ticks=3))
    for number in (1, 2, 3):
        sim.submit_frame(number, "storage")
    sim.set_pause(10)
    sim.advance_tick()  # t1 进度 1
    sim.advance_tick()  # t2 进度 2 -> 隔离
    check(sim.isolation is IsolationState.ISOLATED and sim.tick == 2, "第 2 拍进入隔离")

    sim.resume_pause()  # 值班员解除 PFC 暂停，开始恢复观察
    r3 = sim.advance_tick()  # t3 无暂停：恢复进度 1；隔离期存储帧仍不发送
    check(r3.recovery_progress == 1 and r3.sent is None,
          "恢复观察第 1 拍：recovery_progress=1，隔离态存储帧仍被扣留不发送")
    check(sim.frames[1].status == "queued", "恢复窗口内积压存储帧保持 queued")

    r4 = sim.advance_tick()  # t4 恢复进度 2（未满 3）
    check(r4.recovery_progress == 2 and sim.isolation is IsolationState.ISOLATED,
          "仅连续 2 拍无暂停（< 恢复所需 3 拍），仍处于隔离")

    sim.set_pause(5)  # 恢复中途再次暂停
    check(sim.pause_status()["active"] is True, "恢复中重新设定暂停成功")
    r5 = sim.advance_tick()  # t5 暂停生效 -> 恢复计数清零
    check(r5.recovery_progress == 0 and r5.isolation_after == "isolated",
          "恢复观察期内再次暂停：recovery_progress 归零，状态保持隔离")
    check(any(e.type == "recovery_progress_reset" for e in sim.events),
          "事件流记录 recovery_progress_reset")

    sim.resume_pause()
    r6 = sim.advance_tick()  # t6 -> 1
    r7 = sim.advance_tick()  # t7 -> 2
    r8 = sim.advance_tick()  # t8 -> 3 -> 恢复
    check(r6.recovery_progress == 1 and r7.recovery_progress == 2, "重新连续无暂停后进度 1->2")
    check(sim.isolation is IsolationState.NORMAL and r8.isolation_after == "normal",
          "重新连续无暂停满 3 拍后第 8 拍末解除隔离")
    check(any(e.type == "isolation_recovered" and e.tick == 8 for e in sim.events),
          "isolation_recovered 事件记录在第 8 拍")

    r9 = sim.advance_tick()  # t9 恢复后下一拍：存储收发恢复
    check(r9.sent is not None and r9.sent["number"] == 1,
          "恢复后的下一拍发送积压最老存储帧 #1，收发恢复")
    check(sim.frames[1].status == "sent" and sim.frames[1].resolved_tick == 9,
          "#1 发送拍号为 9")
    assert_capacity_invariant(sim, "recovery")


def test_queries_and_records() -> None:
    section("场景 5：状态快照 / 帧记录过滤 / 事件时间线")
    sim = Simulation(Config(buffer_capacity=4, trigger_ticks=1, recovery_ticks=1))
    sim.submit_frame(1, "storage")
    sim.submit_frame(2, "management")
    sim.set_pause(1)
    sim.advance_tick()  # t1: 管理 #2 优先发送；暂停+存储积压 -> 触发隔离（trigger=1）
    snap = sim.snapshot()
    check(set(["tick", "config", "isolation", "pause", "occupancy", "queues",
               "counters", "last_tick", "events_total"]).issubset(snap.keys()),
          "快照包含全部要求的查询字段")
    check(snap["isolation"]["state"] == "isolated", "快照隔离状态为 isolated")
    check(snap["occupancy"]["storage"] == 1 and snap["occupancy"]["management"] == 0,
          "两级占用：storage=1（#1 积压），management=0（#2 已发）")
    check(snap["queues"]["storage"] == [1] and snap["queues"]["management"] == [],
          "队列编号顺序正确")

    sent = sim.frame_records(status="sent")
    check([f["number"] for f in sent] == [2], f"按状态过滤 sent 记录：{[f['number'] for f in sent]}")
    storage_records = sim.frame_records(kind="storage")
    check([f["number"] for f in storage_records] == [1], "按级别过滤 storage 记录")
    check(sim.get_frame(2).resolved_tick == 1, "单帧查询 #2 的发送拍号为 1")
    events = sim.events_tail(50)
    types = [e["type"] for e in events]
    check("frame_sent" in types and "isolation_triggered" in types and "pause_set" in types,
          f"事件时间线包含 pause_set/frame_sent/isolation_triggered：{types}")


def main() -> int:
    print("PFC 单出口演练核心自测（纯标准库）")
    print(f"仓库根目录：{ROOT}")
    test_scheduling_priority_and_fifo()
    test_pause_renewal_carries_wait_ticks()
    test_isolation_reject_discard_and_management_protection()
    test_recovery_window_and_repause_reset()
    test_queries_and_records()

    print("\n" + "=" * 60)
    print(f"断言 {CHECKS} 项，失败 {len(FAILURES)} 项")
    if FAILURES:
        print("失败项：")
        for msg in FAILURES:
            print(f"  - {msg}")
        return 1
    print("全部自测通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
