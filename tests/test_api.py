"""FastAPI 接口层测试（pytest + TestClient）。

运行：
    PYTHONPATH=/workspace:/tmp/pylibs python3 -m pytest tests -q
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app, sim

DEFAULT_CONFIG = {"buffer_capacity": 8, "trigger_ticks": 3, "recovery_ticks": 3}


@pytest.fixture()
def client() -> TestClient:
    with TestClient(app) as c:
        # 每个用例都回到默认参数的干净会话，避免全局单例互相干扰。
        c.post("/reset", json={"config": DEFAULT_CONFIG})
        yield c
    sim.reset()


def test_docs_health_and_openapi(client: TestClient) -> None:
    r = client.get("/docs")
    assert r.status_code == 200
    assert "swagger" in r.text.lower()

    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"

    spec = client.get("/openapi.json").json()
    for path in [
        "/config",
        "/frames",
        "/frames/batch",
        "/storage/pause",
        "/storage/resume",
        "/tick",
        "/isolation/discard-storage",
        "/state",
        "/frames",
        "/events",
    ]:
        assert path in spec["paths"], path


def test_config_put_and_get(client: TestClient) -> None:
    r = client.put(
        "/config",
        json={"buffer_capacity": 12, "trigger_ticks": 4, "recovery_ticks": 2},
    )
    assert r.status_code == 200
    assert r.json()["config"] == {
        "buffer_capacity": 12,
        "trigger_ticks": 4,
        "recovery_ticks": 2,
    }
    assert client.get("/config").json()["buffer_capacity"] == 12


def test_config_shrink_below_occupancy_conflicts(client: TestClient) -> None:
    client.put("/config", json={"buffer_capacity": 4, "trigger_ticks": 2, "recovery_ticks": 2})
    client.post("/frames", json={"number": 1, "kind": "storage"})
    client.post("/frames", json={"number": 2, "kind": "storage"})  # 占用 2

    # 容量调到 1 < 现占用 2 -> 409 配置冲突，且原配置保持不变
    r = client.put(
        "/config", json={"buffer_capacity": 1, "trigger_ticks": 2, "recovery_ticks": 2}
    )
    assert r.status_code == 409
    assert r.json()["code"] == "ConfigConflictError"
    assert client.get("/config").json()["buffer_capacity"] == 4

    # 容量等于现占用 -> 允许
    r = client.put(
        "/config", json={"buffer_capacity": 2, "trigger_ticks": 2, "recovery_ticks": 2}
    )
    assert r.status_code == 200

    # 越界参数 -> 422
    r = client.put(
        "/config", json={"buffer_capacity": 0, "trigger_ticks": 2, "recovery_ticks": 2}
    )
    assert r.status_code == 422
    r = client.put(
        "/config", json={"buffer_capacity": 8, "trigger_ticks": 0, "recovery_ticks": 2}
    )
    assert r.status_code == 422


def test_frame_alias_tolerant_inputs_and_batch(client: TestClient) -> None:
    r = client.post("/frames/batch", json={"frames": [
        {"id": 201, "type": "management"},
        {"frame_id": 202, "class": "storage"},
        {"number": 203, "kind": "存储"},
    ]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["submitted"] == 3 and body["rejected"] == 0
    assert [f["number"] for f in body["results"]] == [201, 202, 203]
    assert body["results"][0]["kind"] == "management"
    assert body["results"][1]["kind"] == "storage"
    assert body["results"][2]["kind"] == "storage"

    # 批量内重复编号 -> 409，且不产生半批写入
    r = client.post("/frames/batch", json={"frames": [
        {"number": 1, "kind": "storage"},
        {"number": 1, "kind": "management"},
    ]})
    assert r.status_code == 409
    assert client.get("/frames", params={"number": 1}).json()["count"] == 0

    # 与已有编号冲突 -> 409
    r = client.post("/frames", json={"number": 201, "kind": "management"})
    assert r.status_code == 409

    # 无法识别的帧级别 -> 422
    r = client.post("/frames", json={"number": 300, "kind": "unknown"})
    assert r.status_code == 422


def test_full_http_flow_renewal_and_repause(client: TestClient) -> None:
    # 1) 参数：总缓存 8，触发 3 拍，恢复 3 拍（fixture 已设默认值，这里显式声明）
    client.put("/config", json=DEFAULT_CONFIG)
    # 2) 4 个存储帧占 4 个槽位
    for n in (1, 2, 3, 4):
        assert client.post("/frames", json={"number": n, "kind": "storage"}).status_code == 200

    # 3) 设定 2 拍暂停，推进 2 拍：等待进度 1->2，第 2 拍末限时暂停用尽
    r = client.post("/storage/pause", json={"duration_ticks": 2})
    assert r.status_code == 200 and r.json()["pause"]["remaining_ticks"] == 2
    t1 = client.post("/tick").json()["reports"][0]
    t2 = client.post("/tick").json()["reports"][0]
    assert t1["trigger_progress"] == 1 and t2["trigger_progress"] == 2
    assert t1["sent"] is None and t2["sent"] is None  # 暂停中存储帧不发送
    assert client.get("/state").json()["isolation"]["state"] == "normal"

    # 4) 续延 5 拍（已等 2 拍沿用）-> 第 3 个条件拍（总第 3 拍）触发隔离
    client.post("/storage/pause", json={"duration_ticks": 5})
    t3 = client.post("/tick").json()["reports"][0]
    state = client.get("/state").json()
    assert t3["isolation_after"] == "isolated"
    assert state["isolation"]["state"] == "isolated"
    assert state["isolation"]["isolated_since_tick"] == 3

    # 5) 隔离中拒收新存储帧：HTTP 200 + 帧记录 rejected/isolated
    rej = client.post("/frames", json={"number": 5, "kind": "storage"}).json()
    assert rej["status"] == "rejected" and rej["reason"] == "isolated"

    # 6) 丢弃最老积压 #1 腾位，然后提交管理帧 #100
    d = client.post("/isolation/discard-storage", json={"count": 1}).json()
    assert d["discarded_numbers"] == [1]
    m = client.post("/frames", json={"number": 100, "kind": "management"}).json()
    assert m["status"] == "queued"

    # 7) 第 4 拍：暂停仍生效，但管理帧严格优先 -> 发送 #100；隔离态恢复计数仍为 0
    t4 = client.post("/tick").json()["reports"][0]
    assert t4["sent"] is not None and t4["sent"]["number"] == 100
    assert t4["paused"] is True and t4["recovery_progress"] == 0

    # 8) 显式恢复 -> 观察 2 拍 -> 中途再次暂停 -> 清零 -> 重新连续 3 拍 -> 恢复
    client.post("/storage/resume")
    t5 = client.post("/tick").json()["reports"][0]  # 恢复进度 1（隔离态存储仍扣留）
    t6 = client.post("/tick").json()["reports"][0]  # 恢复进度 2
    assert t5["recovery_progress"] == 1 and t5["sent"] is None
    assert t6["recovery_progress"] == 2
    client.post("/storage/pause", json={"duration_ticks": 3})  # 恢复中再次暂停
    t7 = client.post("/tick").json()["reports"][0]  # 暂停生效 -> 恢复计数清零
    assert t7["recovery_progress"] == 0 and t7["isolation_after"] == "isolated"
    client.post("/storage/resume")
    client.post("/tick")  # 进度 1（总第 8 拍）
    client.post("/tick")  # 进度 2（总第 9 拍）
    t10 = client.post("/tick").json()["reports"][0]  # 进度 3 -> 拍末恢复（总第 10 拍）
    assert t10["isolation_after"] == "normal"

    # 9) 恢复后下一拍发送剩余最老存储帧 #2（#1 已丢弃、#100 已发送）
    t11 = client.post("/tick").json()["reports"][0]
    assert t11["sent"]["number"] == 2

    # 10) 三类记录均可查询
    dropped = client.get("/frames", params={"status": "dropped"}).json()["frames"]
    assert [f["number"] for f in dropped] == [1]
    assert dropped[0]["reason"] == "isolated_backlog_reclaim"
    rejected = client.get("/frames", params={"status": "rejected"}).json()["frames"]
    assert [f["number"] for f in rejected] == [5]
    sent = client.get("/frames", params={"status": "sent"}).json()["frames"]
    assert {f["number"] for f in sent} == {100, 2}

    events = client.get("/events", params={"limit": 500}).json()["events"]
    etypes = [e["type"] for e in events]
    assert "isolation_triggered" in etypes
    assert "recovery_progress_reset" in etypes
    assert "isolation_recovered" in etypes

    # 11) 全程两级容量不变量
    occ = client.get("/state").json()["occupancy"]
    assert occ["total"] <= occ["capacity"]
    assert occ["storage"] + occ["management"] == occ["total"]


def test_discard_before_isolation_rejected_by_state(client: TestClient) -> None:
    client.put("/config", json=DEFAULT_CONFIG)
    client.post("/frames", json={"number": 1, "kind": "storage"})
    r = client.post("/isolation/discard-storage", json={})
    assert r.status_code == 409
    assert r.json()["code"] == "InvalidOperationError"
    frame = client.get("/frames/1").json()
    assert frame["status"] == "queued"  # 未被丢弃


def test_buffer_full_rejection_and_priority_send(client: TestClient) -> None:
    client.put(
        "/config", json={"buffer_capacity": 3, "trigger_ticks": 9, "recovery_ticks": 9}
    )
    for n in (1, 2, 3):
        assert client.post("/frames", json={"number": n, "kind": "storage"}).status_code == 200
    r = client.post("/frames", json={"number": 4, "kind": "storage"})
    assert r.json()["status"] == "rejected" and r.json()["reason"] == "buffer_full"

    # count=0 违反 ge=1 -> 422
    assert client.post("/isolation/discard-storage", json={"count": 0}).status_code == 422

    # 无暂停时每拍发一帧存储；推进一拍发出 #1，腾出槽位
    client.post("/tick")
    # 此时提交管理帧可入队，且下一拍严格优先发送
    m = client.post("/frames", json={"number": 900, "kind": "management"})
    assert m.status_code == 200 and m.json()["status"] == "queued"
    t = client.post("/tick").json()["reports"][0]
    assert t["sent"]["number"] == 900 and t["sent_kind"] == "management"


def test_tick_count_query(client: TestClient) -> None:
    client.post("/frames", json={"number": 1, "kind": "storage"})
    r = client.post("/tick", params={"count": 2})
    assert r.status_code == 200
    body = r.json()
    assert body["advanced"] == 2 and len(body["reports"]) == 2
    assert body["state"]["tick"] == 2
    assert client.post("/tick", params={"count": 0}).status_code == 422
    assert client.post("/tick", params={"count": 1001}).status_code == 422


def test_reset_clears_session(client: TestClient) -> None:
    client.post("/frames", json={"number": 1, "kind": "storage"})
    client.post("/tick")
    r = client.post("/reset", json={"config": DEFAULT_CONFIG})
    assert r.status_code == 200
    state = r.json()
    assert state["tick"] == 0
    assert state["counters"]["submitted_total"] == 0
    assert state["occupancy"]["total"] == 0
    assert client.get("/frames").json()["count"] == 0
