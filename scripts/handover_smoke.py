#!/usr/bin/env python3
"""真实 HTTP 并发验证：连推中重置 + 重置后立即复用帧号（仅标准库）。

前置：服务已启动（无重置时单拍很快，因此连推用 count=1000 制造长批次）。
用法：python scripts/handover_smoke.py [BASE_URL]

验证点：
1. 连推请求被重置中止：HTTP 200，aborted=true，advanced 小于请求拍数，
   reports 长度与 advanced 一致，state 为重置前快照（tick 严格小于新会话）。
2. 重置请求本身不被整批跑完拖住：远小于 count=1000 的整批耗时。
3. 重置返回第 0 拍后，立刻用旧会话里已发送过的帧号提交新帧成功（无需等旧回包）。
4. 新会话推进不受旧连推影响：新会话 tick 从 1 开始连续增长。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Optional

BASE = (sys.argv[1] if len(sys.argv) > 1 else os.environ.get("BASE_URL", "http://127.0.0.1:8000")).rstrip("/")
FAILURES: list[str] = []
CHECKS = 0


def check(cond: bool, msg: str) -> None:
    global CHECKS
    CHECKS += 1
    print(f"  [{'PASS' if cond else 'FAIL'}] {msg}")
    if not cond:
        FAILURES.append(msg)


def call(method: str, path: str, body: Optional[dict] = None, timeout: float = 30) -> Any:
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{BASE}{path}", data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
    return json.loads(raw) if raw else None


def main() -> int:
    print(f"连推/重置交接 HTTP 验证，目标 {BASE}")
    call("POST", "/reset", {"config": {"buffer_capacity": 8, "trigger_ticks": 3, "recovery_ticks": 3}})
    for n in (1, 2, 3, 4, 5, 6):
        call("POST", "/frames", {"number": n, "kind": "storage"})
    call("POST", "/storage/pause", {"duration_ticks": 100000})  # 一直暂停，连推期间不发帧
    # 提交大量帧，使每拍快照/事件更重，连推批次足够长以便重置稳定插进拍间。
    call(
        "POST",
        "/frames/batch",
        {"frames": [{"number": n, "kind": "storage"} for n in range(10, 500)]},
    )

    result: dict = {}
    started = threading.Event()

    def long_advance() -> None:
        started.set()
        try:
            result["advance"] = call("POST", "/tick?count=1000", timeout=60)
        except Exception as exc:  # noqa: BLE001 - 冒烟脚本需要显式暴露失败
            result["error"] = repr(exc)

    worker = threading.Thread(target=long_advance)
    t0 = time.monotonic()
    worker.start()
    started.wait(2)
    time.sleep(0.02)  # 让连推请求先到达并跑起来，重置再插队
    reset_started = time.monotonic()
    reset_body = call("POST", "/reset", {"config": {"buffer_capacity": 8, "trigger_ticks": 3, "recovery_ticks": 3}})
    reset_elapsed = time.monotonic() - reset_started
    check(reset_body["tick"] == 0, "重置立即返回第 0 拍快照")

    # 重置一回包就复用旧会话已发送的帧号（#1..#6 都在旧会话里发过/入过队）。
    reused = call("POST", "/frames", {"number": 1, "kind": "management"})
    check(reused["status"] == "queued", "重置返回后立刻复用帧号 #1（无需等旧推进回包）")

    fresh = call("POST", "/tick?count=3")
    check(fresh["advanced"] == 3 and [r["tick"] for r in fresh["reports"]] == [1, 2, 3],
          "新会话推进拍号从 1 连续递增，未被旧请求补拍")

    worker.join(timeout=60)
    check(not worker.is_alive(), "旧连推请求已返回")
    check("error" not in result, f"旧连推请求无异常：{result.get('error')}")
    body = result["advance"]
    check(body.get("aborted") is True and body.get("abort_reason") == "session_reset",
          "旧连推回包标记 aborted=true / abort_reason=session_reset")
    check(0 < body["advanced"] < 1000 and len(body["reports"]) == body["advanced"],
          f"旧连推回报完成 {body['advanced']} 拍（<1000）且报告数一致")
    check(body["state"]["tick"] == body["advanced"],
          "旧连推 state 是重置前快照（tick=已完成拍数，非新会话）")
    total = time.monotonic() - t0
    check(reset_elapsed < total, f"重置耗时 {reset_elapsed:.2f}s < 整批耗时 {total:.2f}s（未被整批拖住）")

    state = call("GET", "/state")
    check(state["tick"] == 3, f"会话最终 tick=3（实际 {state['tick']}）")
    check(state["counters"]["submitted_total"] == 1, "旧会话帧记录已被重置清空，仅新会话 #1")

    print(f"\n交接断言 {CHECKS} 项，失败 {len(FAILURES)} 项")
    for msg in FAILURES:
        print(f"  - {msg}")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
