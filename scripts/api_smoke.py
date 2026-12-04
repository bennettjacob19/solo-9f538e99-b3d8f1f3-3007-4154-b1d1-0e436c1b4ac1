#!/usr/bin/env python3
"""对运行中的 PFC 演练服务做端到端 HTTP 冒烟（仅标准库 urllib）。

用法：
    python scripts/api_smoke.py [BASE_URL]
默认 BASE_URL=http://127.0.0.1:8000

典型用法（Docker Compose 启动后）：
    docker compose up --build -d
    python scripts/api_smoke.py http://127.0.0.1:8000
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any, Optional

BASE = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("BASE_URL", "http://127.0.0.1:8000")
BASE = BASE.rstrip("/")

FAILURES: list[str] = []
CHECKS = 0


def check(cond: bool, msg: str) -> None:
    global CHECKS
    CHECKS += 1
    print(f"  [{'PASS' if cond else 'FAIL'}] {msg}")
    if not cond:
        FAILURES.append(msg)


def call(method: str, path: str, body: Optional[dict] = None, expect_status: int = 200) -> Any:
    url = f"{BASE}{path}"
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            status = resp.status
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read().decode("utf-8")
    parsed = json.loads(raw) if raw else None
    check(status == expect_status, f"{method} {path} -> HTTP {status}（期望 {expect_status}）")
    if status != expect_status:
        print(f"        响应: {raw[:400]}")
    return parsed


def post_tick() -> dict:
    return call("POST", "/tick")["reports"][0]


def main() -> int:
    print(f"PFC 演练 HTTP 冒烟，目标 {BASE}")

    health = call("GET", "/health")
    check(health and health.get("status") == "ok", "GET /health 返回 ok")

    call("POST", "/reset", {"config": {"buffer_capacity": 8, "trigger_ticks": 3, "recovery_ticks": 3}})
    call("PUT", "/config", {"buffer_capacity": 8, "trigger_ticks": 3, "recovery_ticks": 3})

    # 提交 4 个存储帧
    for n in (1, 2, 3, 4):
        rec = call("POST", "/frames", {"number": n, "kind": "storage"})
        check(rec["status"] == "queued", f"存储帧 #{n} 入队")

    # 设定 2 拍暂停，推进 2 拍（进度 1->2，暂停用尽）
    pause = call("POST", "/storage/pause", {"duration_ticks": 2})
    check(pause["pause"]["remaining_ticks"] == 2, "设定暂停 2 拍")
    t1 = post_tick()
    t2 = post_tick()
    check(t1["trigger_progress"] == 1 and t2["trigger_progress"] == 2, "前两拍触发进度 1->2")

    # 续延 5 拍（沿用已等拍数）-> 第 3 个条件拍隔离
    call("POST", "/storage/pause", {"duration_ticks": 5})
    t3 = post_tick()
    state = call("GET", "/state")
    check(t3["isolation_after"] == "isolated" and state["isolation"]["state"] == "isolated",
          "续延后第 3 拍触发隔离")

    # 隔离拒收新存储帧
    rej = call("POST", "/frames", {"number": 5, "kind": "storage"})
    check(rej["status"] == "rejected" and rej["reason"] == "isolated", "隔离中存储帧 #5 被拒收留痕")

    # 重复编号 -> 409
    call("POST", "/frames", {"number": 1, "kind": "storage"}, expect_status=409)

    # 丢弃最老积压 #1，提交管理帧 #100
    disc = call("POST", "/isolation/discard-storage", {"count": 1})
    check(disc["discarded_numbers"] == [1], "丢弃最老存储积压 #1")
    mgmt = call("POST", "/frames", {"number": 100, "kind": "management"})
    check(mgmt["status"] == "queued", "存储占位下管理帧 #100 仍被接纳")

    t4 = post_tick()
    check(t4["sent"] is not None and t4["sent"]["number"] == 100, "管理帧 #100 严格优先发送")

    # 恢复窗口中再次暂停 -> 重新计算
    call("POST", "/storage/resume")
    t5 = post_tick()
    t6 = post_tick()
    check(t5["recovery_progress"] == 1 and t6["recovery_progress"] == 2, "恢复观察连续 2 拍")
    call("POST", "/storage/pause", {"duration_ticks": 3})
    t7 = post_tick()
    check(t7["recovery_progress"] == 0 and t7["isolation_after"] == "isolated",
          "恢复中再次暂停，恢复计数清零")
    call("POST", "/storage/resume")
    post_tick()
    post_tick()
    t10 = post_tick()
    check(t10["isolation_after"] == "normal", "重新连续无暂停满 3 拍后恢复")
    t11 = post_tick()
    check(t11["sent"] is not None and t11["sent"]["number"] == 2, "恢复后发送最老剩余存储帧 #2")

    # 查询三类记录
    dropped = call("GET", "/frames?status=dropped")["frames"]
    check([f["number"] for f in dropped] == [1], "丢弃记录包含 #1")
    rejected = call("GET", "/frames?status=rejected")["frames"]
    check([f["number"] for f in rejected] == [5], "拒收记录包含 #5")
    sent = call("GET", "/frames?status=sent")["frames"]
    check({f["number"] for f in sent} == {100, 2}, f"发送记录为 #100/#2，实际 {[f['number'] for f in sent]}")

    events = call("GET", "/events?limit=500")["events"]
    etypes = {e["type"] for e in events}
    check({"isolation_triggered", "recovery_progress_reset", "isolation_recovered"} <= etypes,
          "事件时间线含隔离触发/恢复重算/隔离恢复")

    final_state = call("GET", "/state")
    occ = final_state["occupancy"]
    check(occ["total"] <= occ["capacity"] and occ["storage"] + occ["management"] == occ["total"],
          f"最终两级占用不变量成立：{occ}")

    print(f"\nHTTP 冒烟断言 {CHECKS} 项，失败 {len(FAILURES)} 项")
    if FAILURES:
        for msg in FAILURES:
            print(f"  - {msg}")
        return 1
    print("HTTP 端到端冒烟全部通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
