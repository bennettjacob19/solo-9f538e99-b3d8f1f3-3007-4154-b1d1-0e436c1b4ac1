# PFC 单出口：暂停 / 隔离 / 恢复演练（FastAPI + Docker Compose）

面向值班员的单出口离散拍演练：当存储流量被 PFC 长时间暂停时，用可操作的 API 模拟
「**持续暂停 + 存储积压满设定拍数 → 隔离该优先级 → 拒收新存储帧 / 丢弃积压腾位 →
连续无暂停满恢复拍数 → 恢复收发**」的完整决策闭环。所有帧的拒收、丢弃、发送都有编号级记录。

启动后打开 **<http://localhost:8000/docs>** 即可在 Swagger UI 中设置参数、提交帧、推进拍数。

---

## 1. 模型与规则

- **单出口、逐拍推进**：每拍最多发送一帧。
- **两级帧**：
  - `storage` 存储帧：受存储级 PFC 暂停与隔离状态约束；
  - `management` 管理帧：严格优先，不受 PFC 暂停影响。
- **调度顺序**：每拍先取管理队列队首；管理队列为空时，若处于正常态且存储级未暂停，
  才取存储队列队首。同级严格按入队顺序 FIFO（与帧编号大小无关）。
- **共享总缓存**：`buffer_capacity` 是两级占用合计的硬上限，任何时刻
  `storage_queued + management_queued <= buffer_capacity`。
- **触发隔离**：正常态下，某一拍同时满足「存储级暂停生效」且「存储队列有积压」时，
  触发等待拍数 `trigger_progress += 1`；任一条件不满足则清零。累计满 `trigger_ticks`
  拍即在**拍末**进入 `isolated`。
  - **暂停续延 / 续期不打断连续性**：在暂停未中断时再次调用暂停接口是「续延」，
    剩余拍数累加，已等待的触发拍数沿用。
  - 显式恢复或限时暂停用尽会打断连续性，等待计数清零。
- **隔离处置**：
  - 隔离态提交的新存储帧一律拒收（记录 `rejected / isolated`，HTTP 200，帧记录可查）；
  - 仅隔离态允许调用丢弃接口，按 FIFO 丢弃最老 N 帧或按编号丢弃积压存储帧，
    记录 `dropped / isolated_backlog_reclaim`，释放缓存；
  - **隔离前绝不丢弃已接收帧**（丢弃接口在正常态返回 409）。
- **恢复**：隔离态下逐拍观察，某拍存储级无暂停则 `recovery_progress += 1`，
  暂停生效则立即清零；连续满 `recovery_ticks` 拍后拍末回到 `normal`，
  下一拍起恢复存储帧收发。**恢复观察期内再次暂停，恢复时间重新计算。**
- **拍内顺序**（离散事件约定）：① 拍号 +1、判定本拍暂停是否生效 →
  ② 调度发送至多一帧 → ③ 限时暂停倒计时 → ④ 触发/恢复状态机迁移。
  因此状态在拍末切换，恢复完成后的下一拍才发送存储帧。

> 说明：帧提交接口对「策略拒收」返回 HTTP 200 且帧记录 `status="rejected"`，
> 保证演练流程不中断、拒收可查询；帧编号重复等调用错误返回 409。

## 2. 用 Docker Compose 启动（推荐）

```bash
# 在仓库根目录（含 docker-compose.yml）
docker compose up --build -d

# 查看日志 / 健康状态
docker compose logs -f pfc-drill
docker compose ps

# 打开 Swagger 文档
#   http://localhost:8000/docs
#   http://localhost:8000/redoc
#   http://localhost:8000/health

# 停止
docker compose down
```

镜像基于 `python:3.11-slim-bookworm`，依赖见 `requirements.txt`（已锁定实测版本），
容器以非 root 用户运行并带 `HEALTHCHECK`。

在容器内运行核心自测（含「暂停续期沿用拍数」「恢复中再次暂停」两个必测场景）：

```bash
docker compose --profile selftest run --rm selftest
```

## 3. 本地开发与测试（无 Docker 时）

需要 Python 3.11+，安装依赖：

```bash
python3 -m pip install -r requirements.txt          # 运行服务
python3 -m pip install -r requirements-dev.txt     # 可选：pytest / httpx / pyyaml
```

启动服务：

```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
# 或：python3 -m uvicorn app.main:app --port 8000
```

自测：

```bash
python3 scripts/self_test.py            # 核心状态机 77 项断言，仅用标准库
python3 -m pytest tests/ -q             # FastAPI 接口层 13 项测试（需 requirements-dev）
python3 scripts/api_smoke.py http://127.0.0.1:8000   # 对运行中的服务做 54 项 HTTP 冒烟
python3 scripts/handover_smoke.py http://127.0.0.1:8000  # 连推中重置交接 11 项 HTTP 断言
```

## 4. API 一览

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/` | 重定向到 `/docs` |
| GET | `/health` | 健康检查 |
| GET | `/config` | 读取当前参数 |
| PUT | `/config` | 设置 `buffer_capacity` / `trigger_ticks` / `recovery_ticks`（返回完整快照） |
| POST | `/reset` | 重置会话（可在 body 带 `config` 同时写入参数；**当前拍结束后生效**，连推剩余拍被跳过） |
| POST | `/frames` | 提交单帧 `{number, kind}`，`kind` 为 `storage` / `management` |
| POST | `/frames/batch` | 批量提交 `{frames: [...]}` |
| GET | `/frames` | 帧记录，可按 `kind` / `status` / `number` 过滤 |
| GET | `/frames/{number}` | 单帧完整记录 |
| POST | `/storage/pause` | 设定/续延存储级暂停 `{duration_ticks?: n}`；省略/null = 无限暂停 |
| POST | `/storage/resume` | 显式解除存储级暂停 |
| POST | `/tick?count=1` | 推进拍（默认 1 拍，可连推最多 1000 拍），返回每拍报告与快照；被重置中止时带 `aborted=true` |
| POST | `/isolation/discard-storage` | 隔离态丢弃积压：`{count?: n}`（最老 N）或 `{numbers: [...]}`；都省略 = 全部 |
| GET | `/state` | 隔离状态、暂停状态、两级占用、队列编号、计时进度、计数、上一拍报告 |
| GET | `/events?limit=200` | 事件时间线（暂停、发送、拒收、丢弃、触发、恢复、重置等） |

### 连推与重置的交接

- **重置在当前拍结束后生效**：`POST /tick?count=N` 连推期间发起 `POST /reset`，重置
  不会等整批跑完——当前这一拍迁移完成后立即生效，连推剩余的拍被跳过；重置立刻返回
  第 0 拍快照。
- **被中止的推进仍完整回报**：HTTP 200，字段为
  `advanced`（已完成的拍数）、`reports`（已完成的各拍报告）、
  `state`（重置前的状态快照），并附 `aborted: true`、`abort_reason: "session_reset"`。
- **重置时排队的旧推进请求被取消**：重置前已到达、还在等批次锁的 `/tick`
  返回 `advanced=0`、`reports=[]`、`aborted=true` 与该旧会话的重置前快照，
  绝不给新会话加拍。
- **重置后立即可复用帧号**：重置回包一到即可用旧会话用过的帧号提交新帧、推进新会话，
  无需等待旧推进回包。
- **无重置时**：多个推进请求依次整批执行（不交叉），回包保持原格式
  `{advanced, reports, state}`，`aborted` 字段不出现。

帧记录字段：`number, kind, submit_seq, status(queued|sent|rejected|dropped),
submitted_tick, resolved_tick, reason, detail`。
拒收原因：`isolated`（隔离中拒收存储帧）、`buffer_full`（总缓存满）；
丢弃原因：`isolated_backlog_reclaim`。

入参字段名做了兼容：帧编号接受 `number|id|frame_number|frame_id|frame_no`；
帧级别接受 `kind|type|class|traffic_class|priority|level`，值支持
`storage/存储`、`management/管理/mgmt/control` 等写法。

## 5. 演练操作手册（curl 全流程）

```bash
BASE=http://localhost:8000

# 0) 干净开局：总缓存 8 帧，触发需 3 拍，恢复需 3 拍
curl -s -X POST "$BASE/reset" -H 'Content-Type: application/json' \
  -d '{"config":{"buffer_capacity":8,"trigger_ticks":3,"recovery_ticks":3}}' >/dev/null

# 1) 提交带编号的存储帧与管理帧
for n in 1 2 3 4; do
  curl -s -X POST "$BASE/frames" -H 'Content-Type: application/json' \
    -d "{\"number\":$n,\"kind\":\"storage\"}" >/dev/null
done
curl -s -X POST "$BASE/frames" -H 'Content-Type: application/json' \
  -d '{"number":100,"kind":"management"}'

# 2) 设定存储级暂停 2 拍，逐拍推进（前 2 拍等待进度 1->2，暂停在第 2 拍末用尽）
curl -s -X POST "$BASE/storage/pause" -H 'Content-Type: application/json' -d '{"duration_ticks":2}'
curl -s -X POST "$BASE/tick" | python3 -m json.tool   # report.trigger_progress = 1
curl -s -X POST "$BASE/tick" | python3 -m json.tool   # report.trigger_progress = 2

# 3) 续延暂停 5 拍 —— 已等的 2 拍沿用；第 3 个条件拍（总第 3 拍）触发隔离
curl -s -X POST "$BASE/storage/pause" -H 'Content-Type: application/json' -d '{"duration_ticks":5}'
curl -s -X POST "$BASE/tick" | python3 -m json.tool   # isolation_after = isolated
curl -s "$BASE/state" | python3 -m json.tool

# 4) 隔离中：新存储帧被拒收；丢弃最老积压 #1 腾位
curl -s -X POST "$BASE/frames" -H 'Content-Type: application/json' \
  -d '{"number":5,"kind":"storage"}'                  # status=rejected, reason=isolated
curl -s -X POST "$BASE/isolation/discard-storage" -H 'Content-Type: application/json' \
  -d '{"count":1}'                                    # discarded_numbers=[1]

# 5) 管理帧不受存储占位影响：下一拍严格优先发送 #100
curl -s -X POST "$BASE/tick" | python3 -m json.tool   # report.sent.number = 100

# 6) 恢复观察：解除暂停，连续 2 拍无暂停（进度 1->2，未满 3）
curl -s -X POST "$BASE/storage/resume"
curl -s -X POST "$BASE/tick" >/dev/null
curl -s -X POST "$BASE/tick" | python3 -c 'import sys,json; print(json.load(sys.stdin)["reports"][0]["recovery_progress"])'

# 7) 恢复中再次暂停 -> 恢复计数清零；重新解除后连续 3 拍才恢复
curl -s -X POST "$BASE/storage/pause" -H 'Content-Type: application/json' -d '{"duration_ticks":3}'
curl -s -X POST "$BASE/tick" | python3 -c 'import sys,json; r=json.load(sys.stdin)["reports"][0]; print(r["recovery_progress"], r["isolation_after"])'
curl -s -X POST "$BASE/storage/resume" >/dev/null
curl -s -X POST "$BASE/tick" >/dev/null
curl -s -X POST "$BASE/tick" >/dev/null
curl -s -X POST "$BASE/tick" | python3 -c 'import sys,json; r=json.load(sys.stdin)["reports"][0]; print(r["recovery_progress"], r["isolation_after"])'  # 3 isolated->normal

# 8) 恢复后下一拍发送剩余最老存储帧 #2
curl -s -X POST "$BASE/tick" | python3 -m json.tool

# 9) 查记录：拒收 / 丢弃 / 发送
curl -s "$BASE/frames?status=rejected" | python3 -m json.tool
curl -s "$BASE/frames?status=dropped"  | python3 -m json.tool
curl -s "$BASE/frames?status=sent"     | python3 -m json.tool
curl -s "$BASE/events?limit=500"       | python3 -m json.tool
```

### 连推中取消（值班员场景）

```bash
BASE=http://localhost:8000
curl -s -X POST "$BASE/reset" -H 'Content-Type: application/json' \
  -d '{"config":{"buffer_capacity":8,"trigger_ticks":3,"recovery_ticks":3}}' >/dev/null
for n in 1 2 3; do curl -s -X POST "$BASE/frames" -H 'Content-Type: application/json' \
  -d "{\"number\":$n,\"kind\":\"storage\"}" >/dev/null; done
curl -s -X POST "$BASE/storage/pause" -H 'Content-Type: application/json' -d '{"duration_ticks":9}' >/dev/null

# 连推 1000 拍（终端 A）；趁它还在跑，终端 B 执行重置
curl -s -X POST "$BASE/tick?count=1000" | python3 -m json.tool
# 终端 B：
curl -s -X POST "$BASE/reset" -H 'Content-Type: application/json' \
  -d '{"config":{"buffer_capacity":8,"trigger_ticks":3,"recovery_ticks":3}}' | python3 -m json.tool
# 终端 A 的回包示例：advanced=已完成拍数（小于 1000），aborted=true，
# abort_reason="session_reset"，state 为重置前快照（tick=advanced）。
# 重置回包 tick=0；随后即可复用帧号 1 提交新帧，并推进新会话。
```

## 6. 目录结构

```
.
├── Dockerfile                # python:3.11-slim + 锁定依赖 + 非 root + healthcheck
├── docker-compose.yml        # pfc-drill 服务 + 可选 selftest profile
├── requirements.txt          # 运行时依赖（锁定并实测）
├── requirements-dev.txt      # 测试依赖
├── .dockerignore / .gitignore
├── app/
│   ├── sim.py                # 纯标准库核心：状态机、队列、准入、记录、事件
│   ├── models.py             # Pydantic 请求模型与入参归一化
│   └── main.py               # FastAPI 路由、异常映射、线程锁
├── scripts/
│   ├── self_test.py          # 核心自测（77 项断言，含两个必测场景）
│   ├── api_smoke.py          # 对运行中服务的 HTTP 端到端冒烟（54 项断言）
│   └── handover_smoke.py     # 连推中重置 + 重置后复用帧号 HTTP 并发验证（11 项断言）
├── tests/
│   ├── test_api.py           # TestClient 接口测试（9 项）
│   └── test_tick_reset_handover.py  # 连推/重置交接并发测试（4 项）
├── README.md
└── DELIVERY.md               # 交付核对：已实现 / 已验证 / 待补事项
```

## 7. 设计边界

- 本演练为**单会话内存态**，面向单机单出口的教学/值班推演；`/reset` 或重启即清空，
  不做持久化、多租户与鉴权（本地演练工具）。
- 暂停时长以「拍」为单位（离散仿真），不映射真实墙钟；每拍语义见第 1 节。
- 关于「管理帧绝不因存储占位被拒收」与「总缓存硬上限」「隔离前不丢帧」三条约束，
  在标准演练流程（暂停满拍触发隔离 → 隔离态丢弃回收 → 管理帧收发）中完全成立；
  唯一数学上不可同时满足的对抗序列是「正常态下存储帧把共享缓存 100% 占满、
  且隔离尚未触发时立即到达一个管理帧」。当前实现对该边角按总容量硬上限记
  `buffer_full` 拒收并留痕；彻底消除可加 `management_reserved` 预留配额，
  详见 `DELIVERY.md` 的待补事项。
