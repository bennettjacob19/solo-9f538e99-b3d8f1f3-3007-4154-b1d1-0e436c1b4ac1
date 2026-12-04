# 交付说明：PFC 单出口暂停 / 隔离 / 恢复演练

## 一、交付物清单（均在 `/workspace`）

| 文件 | 说明 |
| --- | --- |
| `app/sim.py` | 纯标准库核心：配置、帧/队列/记录/事件、暂停计时、隔离与恢复状态机、准入与丢弃、拍推进、快照查询 |
| `app/models.py` | Pydantic 请求模型；字段名与帧类型的宽松别名兼容（`id/type/class/...`、中文「存储/管理」等） |
| `app/main.py` | FastAPI 路由（12 个路径）、中文 Swagger（`/docs`）、统一 409 业务错误、连推/重置交接协调（`SessionRuntime`）、线程锁、CORS |
| `Dockerfile` | `python:3.11-slim-bookworm`，先装依赖再拷代码，非 root 用户，`HEALTHCHECK`，`uvicorn app.main:app` |
| `docker-compose.yml` | `pfc-drill`（端口 8000、健康检查、`restart`）+ 可选 `selftest` profile |
| `requirements.txt` | 运行时依赖锁定组合（FastAPI 0.115.6 / Pydantic 2.10.4 / Uvicorn 0.34.0 等，已按该组合实测） |
| `requirements-dev.txt` | 测试依赖（httpx、pytest、PyYAML） |
| `scripts/self_test.py` | 核心状态机自测，**77 项断言**，仅标准库；容器内可跑 |
| `scripts/api_smoke.py` | 对运行中服务的 HTTP 端到端冒烟，**54 项断言**，仅标准库 urllib |
| `scripts/handover_smoke.py` | 真实 HTTP 并发验证连推中重置、重置后复用帧号，**11 项断言**，仅标准库 |
| `tests/test_api.py` | FastAPI TestClient 接口测试，**9 个用例** |
| `tests/test_tick_reset_handover.py` | 连推/重置交接并发测试，**4 个用例**（可注入单拍延时稳定复现拍间插队） |
| `README.md` | 启动、API、curl 全流程手册、语义与边界 |
| `.dockerignore` / `.gitignore` | 构建上下文与 Git 忽略规则 |

启动方式（交付环境）：

```bash
cd /workspace
docker compose up --build -d
# 浏览器打开 http://localhost:8000/docs
docker compose --profile selftest run --rm selftest   # 容器内跑核心自测
```

## 二、已实现（对照需求逐条）

1. **从 /docs 设置总缓存帧数、触发和恢复所需拍数**
   - `PUT /config`（Swagger 可直接 Try it out，默认 8/3/3），字段 `buffer_capacity`、
     `trigger_ticks`、`recovery_ticks`，带 1..100000 校验；`GET /config` 回读。
   - 容量下调到小于当前两级占用时返回 409 且不改配置；`POST /reset` 可带新参数干净开局。
2. **提交带编号的存储帧和管理帧**
   - `POST /frames`（单帧）与 `POST /frames/batch`（批量）；编号会话内唯一（重复 409）；
     每帧有 `submit_seq`、提交拍号与完整记录；兼容多种字段名/中英文类型写法。
3. **给存储级设定或续延暂停**
   - `POST /storage/pause {"duration_ticks": n}`：未暂停=设定 N 拍；暂停中=续延
     （剩余拍数累加）；省略/null=无限暂停；`POST /storage/resume` 显式解除。
   - 暂停只作用于存储级，管理帧不受影响。
4. **逐拍推进**
   - `POST /tick`（默认 1 拍，`?count=N` 可连推），每拍返回结构化报告
     （本拍是否暂停、发送了哪一帧、两侧积压、触发/恢复进度、状态前后值、事件类型）。
5. **持续暂停且有帧积压满设定拍数才触发隔离；续期沿用已等拍数**
   - 触发条件严格为「该拍暂停生效 **且** 存储队列非空」，连续计数达到
     `trigger_ticks` 才在拍末进入 `isolated`；暂停中断（恢复/限时用尽）清零。
   - 续延不重置 `trigger_progress`：自测用「2 拍等待 + 暂停用尽后续延 + 第 3 拍触发」
     与「有效暂停中续延、第 4 拍（trigger=4）如期触发」两个序列证明沿用。
6. **隔离时拒收新存储帧**
   - 隔离态下 `POST /frames` 的 storage 帧一律记录 `rejected / isolated`，不占缓存；
     HTTP 200 + 帧记录，便于演练连续进行；`GET /frames?status=rejected` 可查。
7. **可丢弃积压存储帧腾位**
   - `POST /isolation/discard-storage` 支持 `count`（最老 N，FIFO）、`numbers`（指定编号）、
     省略=全部；逐帧记录 `dropped / isolated_backlog_reclaim` 与事件；返回丢弃编号和最新快照。
8. **管理帧不能因存储帧占位被拒收**
   - 调度上管理帧严格优先（每拍先取管理队首）；准入上两级共享容量但管理帧在有余位时
     无条件入队；隔离态经丢弃回收后管理帧必然有槽位，冒烟与自测覆盖
     「存储占 5/6 → 丢弃 1 帧 → 管理帧 #100 入队 → 下一拍优先发送」。
9. **两级占用合计不得超限**
   - 入队前硬检查 `storage + management < capacity`（满则 `buffer_full` 拒收留痕）；
     所有自测序列在每步断言 `total <= capacity` 且队列长度与计数一致。
10. **隔离前不得丢弃已接收的帧**
    - 丢弃接口仅 `isolated` 可用，正常态调用返回 409 `InvalidOperationError`；
      自测断言触发隔离时刻 `dropped` 记录为 0，且正常态丢弃被拒、帧仍 `queued`。
11. **连续无暂停满恢复拍数才恢复；中途又暂停重新计算**
    - 隔离态逐拍计数 `recovery_progress`，暂停生效即清零并发 `recovery_progress_reset`
      事件；满 `recovery_ticks` 拍拍末回到 `normal` 并发 `isolation_recovered`；
      恢复窗口内存储帧继续扣留，恢复后下一拍才发送。
    - 必测序列（trigger=2/recovery=3）：t2 隔离 → 恢复 → t3/t4 进度 1/2 →
      t5 再次暂停清零 → 重新恢复 → t6/t7/t8 进度 1/2/3 在 t8 恢复 → t9 发送 #1，全程断言。
12. **每拍最多发一帧，管理帧优先，同级按入队顺序**
    - 自测用提交顺序 `#5,#2,#M1,#9,#M2`（编号乱序）验证发送顺序
      `[M1,M2,#5,#2,#9]`，并逐拍核对唯一发送帧与 `resolved_tick`。
13. **可查隔离状态、两级占用和各帧拒收/丢弃/发送记录**
    - `GET /state`（状态、暂停模式/剩余、占用与 free、两队编号、进度、计数、上一拍报告）、
      `GET /frames`（过滤/单帧）、`GET /events`（时间线）、`GET /health`、`GET /config`。
14. **Docker Compose 启动**
    - 提供 `Dockerfile` + `docker-compose.yml`（含健康检查与可选自测服务），
      `docker compose up --build` 即发布 8000 端口与 `/docs`。
15. **连推与重置的交接（本轮修复）**
    - `POST /reset` 在**当前拍结束后**生效：`POST /tick?count=N` 连推期间到达的重置，
      使正在跑的那一拍完成后立即中止，跳过剩余拍，不再等整批跑完。
    - 被中止的推进返回 HTTP 200：`advanced`=已完成拍数、`reports`=已完成各拍报告、
      `state`=重置前状态快照，并附 `aborted=true` / `abort_reason="session_reset"`。
    - 重置返回第 0 拍快照后，旧会话帧号可立即复用、新会话可立即推进，无需等旧回包。
    - 重置时仍在排队的旧推进请求被取消（HTTP 200，`advanced=0`、`reports=[]`、
      `aborted=true`、旧会话重置前快照），不会給新会话加拍。
    - 无重置时多个推进请求整批依次执行（不交叉），回包格式保持
      `{advanced, reports, state}`，不出现 `aborted` 字段。
    - 实现位置：`app/main.py` 的 `SessionRuntime`（拍级状态锁 + 批次锁 + 会话时代号
      epoch + 重置意向计数），`/tick` 经 HTTP 中间件在到达时取号。

## 三、已验证（本环境实际执行）

> 说明：当前执行环境是任务容器本身，**没有 docker 二进制/守护进程，且无 root、
> 用户命名空间被禁**（`docker: command not found`、`unshare -U` Operation not permitted），
> 因此无法在本沙箱内真正执行 `docker compose build/up`。为保证交付质量，
> 已用与 `requirements.txt` 完全一致的锁定组合在本机真实启动 Uvicorn 并完成全部测试。

| 验证项 | 命令 | 结果 |
| --- | --- | --- |
| 核心状态机自测（含两个必测场景） | `python3 scripts/self_test.py` | **77 项断言全部通过，exit 0**，5 个场景 |
| FastAPI 接口测试 | `PYTHONPATH=/tmp/pylibs:/workspace python3 -m pytest tests/ -q`（FastAPI 0.115.6 / Pydantic 2.10.4） | **13 passed**（原 9 项 + 本轮交接 4 项；仅 1 条 TestClient/anyio 弃用告警，与业务无关） |
| 真实服务 HTTP 端到端冒烟 | 启动 `uvicorn app.main:app --port 8000` 后 `python3 scripts/api_smoke.py` | **54 项断言全部通过，exit 0**，覆盖续期触发、隔离拒收、丢弃、管理优先、恢复中再暂停、记录查询（原回包格式未变） |
| 连推中重置 HTTP 并发验证 | 同上服务执行 `python3 scripts/handover_smoke.py`（5 次重复） | **11 项断言 ×5 次全部通过，exit 0**；实测旧连推完成 322 拍后中止（`aborted=true`），重置在 0.13s 返回（整批 0.15s），重置后立即复用帧号 |
| 交接并发单元测试稳定性 | `pytest tests/test_tick_reset_handover.py` 连跑 15 次 | **4 passed ×15**，无失败、无挂起 |
| 排队旧推进取消（真实 HTTP 手工探针） | 两个并发 `/tick` + 期间 `/reset`（3 次） | 第一个返回 `aborted=true`、`advanced>0`；第二个返回 `aborted=true`、`advanced=0`、`reports=[]`，`state` 为**旧会话**重置前快照（tick 与第一个相同），新会话最终 tick=0（未被加拍） |
| Swagger / OpenAPI | `curl http://127.0.0.1:8000/docs`、`/openapi.json` | `/docs` HTTP 200 且标题为「PFC 单出口：暂停 / 隔离 / 恢复演练 - Swagger UI」；`/openapi.json` 200，12 个路径，PUT /config 请求体 Schema 正常 |
| Compose 文件 | PyYAML 解析 `docker-compose.yml` | 两个服务（`pfc-drill`、`selftest` profile）、端口/构建/健康检查/命令均正确；引用文件全部存在 |
| 依赖可复现安装 | `pip install --target /tmp/pylibs-req -r requirements.txt` | 成功，导入 fastapi 0.115.6 / pydantic 2.10.4 |
| 语法编译 | `python3 -m compileall app scripts tests` | 通过 |
| 容器健康检查命令 | 执行 Dockerfile HEALTHCHECK 中的 urllib 一行命令访问 `/health` | exit 0 |
| 修复的一个真实缺陷 | 首跑发现 `app/main.py` 漏导入 `ConfigIn`（`from __future__ import annotations` 下注解延迟求值，导致 PUT /config 被误判为 query、`/openapi.json` 生成失败） | 已补导入；重跑全部测试与 OpenAPI 校验通过 |
| 本轮修复的真实缺陷 | 并发测试首跑挂起：重置意向判定在持有协调锁时提前 `return`，随后 `_abort_snapshot` 再次进入同一非重入锁导致自锁；且快照函数锁序与重置相反 | 已改为在锁内只计算布尔值、锁外返回，协调锁用可重入锁并明确「先拍级锁、后协调锁」的锁序；重跑 15 次并发测试与 5 次 HTTP 并发验证均通过 |

自测覆盖的关键时序（必测两项均有断言级证据，输出可复跑）：

- **暂停续期沿用拍数**：`self_test.py` 场景 2 的 2a/2b；HTTP 冒烟与 `tests/test_api.py::test_full_http_flow_renewal_and_repause` 同样覆盖。
- **恢复中再次暂停重算**：`self_test.py` 场景 4（t5 清零、t8 恢复、t9 发帧）；HTTP 冒烟步骤 7；接口测试同一全流程用例。

## 四、待补 / 已知边界

1. **Docker Compose 实际构建与启动未在当前沙箱执行**（环境无 Docker 引擎且无权限）。
   交付文件按标准 Compose 编写，应用已用锁定依赖在原生 Uvicorn 上完成等价验证；
   在具备 Docker 的交付机上执行 `docker compose up --build -d` 即可，
   若构建网络需要镜像源，可在 Docker daemon 配置 PyPI/基础镜像加速。
2. **单会话内存态**：无持久化、无鉴权、无多用户隔离；定位为单出口演练/教学工具，
   `/reset` 或容器重启即回到初始状态。如需多会话可加会话 ID 与存储后端。
3. **管理帧绝对准入的对抗边角**：三条硬约束（两级合计 ≤ 容量、隔离前不丢已接收帧、
   管理帧绝不因存储占位被拒收）在「正常态下存储帧恰好占满全部缓存、且隔离尚未触发
   （触发需连续 N 拍）时立即到达管理帧」这一序列下数学上不可同时满足。当前实现按
   总容量硬上限把该管理帧记为 `buffer_full` 拒收并留痕（不破坏容量与不丢帧两条不变量）；
   标准值班流程（设暂停 → 满拍触发隔离 → 丢弃回收 → 管理帧收发）不触发该边角，
   且隔离态丢弃路径已保证管理帧腾位。若要求任意序列下管理帧无条件准入，建议下一步加
   `management_reserved` 预留配额（或隔离态管理帧到达时按策略最小回收最老存储积压并留痕）。
4. 暂停以**离散拍数**计量，未映射真实毫秒/秒；如需墙钟 PFC 时长可在拍模型外加时间轴。
5. 接口对帧类型/字段名做了宽松兼容，若后续对接严格客户端，建议以 OpenAPI schema
   中的 `number` / `kind`（`storage` | `management`）为准。
6. **连推中重置的边界**：重置在「已开始的这一拍迁移结束后」生效（单拍内不可打断）；
   若未来给单拍加入真实墙钟延时，重置的返回会等待该拍结束。客户端先超时断开的连推
   仍会在服务端按规则完成或中止，但回包已无接收方。

## 五、交付前核对记录（本轮）

- **实际改动**：
  - `app/main.py`：新增 `SessionRuntime`（拍级状态锁、连推批次锁、会话时代号 `epoch`、
    重置意向计数 `_reset_waiters`、重置前快照缓存）；`/reset` 改为经 `SessionRuntime`
    执行并在当前拍后生效，返回第 0 拍快照；`/tick` 改为逐拍持锁、拍间检查重置意向，
    被中止时返回 `advanced / reports / state / aborted / abort_reason`；新增 HTTP 中间件
    在 `/tick` 到达时取号；Swagger 描述与 `/tick`、`/reset` summary 补充交接语义。
  - `tests/test_tick_reset_handover.py`：新增 4 个并发用例（连推中重置中止、重置后立即
    复用帧号、排队旧推进取消、无重置时顺序执行且回包格式不变）。
  - `scripts/handover_smoke.py`：新增 11 项真实 HTTP 并发断言。
  - `README.md` / `DELIVERY.md`：补充交接语义、验证结果与待补事项。
  - `app/sim.py`、`app/models.py`、Dockerfile、docker-compose.yml、依赖锁定文件未改动。
- **复测命令与结果**（本机 Python 3.11.2，FastAPI 0.115.6 / Pydantic 2.10.4，
  与 `requirements.txt` 锁定一致）：`self_test.py` 77/77；`pytest tests/ -q` 13 passed
  （交接用例连跑 15 次稳定）；`api_smoke.py` 54/54，回包格式未变；`handover_smoke.py`
  11/11 连跑 5 次通过；`/docs` 200、`/openapi.json` 12 个路径正常。
- **未执行**：未执行 git commit（用户未要求）；所有改动位于 `/workspace` 工作树。
- `__pycache__` 等本地产物已被 `.gitignore` / `.dockerignore` 覆盖。

## 六、待补事项（本轮新增）

1. **Docker Compose 实际构建/启动仍未在本沙箱执行**：环境无 `docker` 二进制与守护进程
   （`docker: command not found`），已在与锁定依赖一致的原生 Uvicorn 上完成等价验证；
   交付机上执行 `docker compose up --build -d` 后可从 `/docs` 演示。
2. **重置的「当前拍」边界**：连推中重置在**已开始的这一拍迁移结束后**生效（单拍内不可
   打断），因此被中止请求的 `advanced` 至少为发起重置时已完成的拍数。若某单拍耗时极长
   （例如未来加入真实墙钟延时），重置的返回会等待该拍结束；当前离散仿真单拍是毫秒级。
   被取消的排队旧请求返回 HTTP 200 + 完整报告（而非 409/499），便于脚本统一处理，
   调用方按 `aborted` 字段区分即可。
3. **长连推与 HTTP 超时**：`count` 上限 1000；若客户端先超时断开，服务端仍会按规则
   完成或中止该批次，其回包不再有接收方。生产化可加客户端取消/断连感知。
4. 其余原有边界（单会话内存态、管理帧绝对准入的对抗边角、离散拍不映射墙钟）保持不变。
