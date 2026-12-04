"""PFC 单出口暂停-隔离-恢复演练的 FastAPI 应用。

启动（Docker Compose）：``docker compose up --build``，然后打开 http://localhost:8000/docs
本地开发：``uvicorn app.main:app --reload --port 8000``
"""

from __future__ import annotations

import threading
from typing import Literal, Optional

from fastapi import Body, FastAPI, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse

from app.models import (
    BatchFramesIn,
    ConfigIn,
    DiscardIn,
    FrameIn,
    PauseIn,
    ResetIn,
)
from app.sim import (
    Config,
    ConfigConflictError,
    DrillError,
    DuplicateFrameError,
    InvalidOperationError,
    Simulation,
)

sim = Simulation()


class SessionRuntime:
    """协调 ``POST /tick`` 连推与 ``POST /reset`` 的交接。

    设计要点：

    * **拍级状态锁** ``lock``：单拍内状态迁移原子；连推时每拍结束后释放，
      因此重置可以插进两拍之间，在**当前拍结束之后**生效。
    * **批次锁** ``batch_lock``：无重置时，一个连推请求整批持锁，多个推进请求
      严格依次执行（不会交叉加拍），回包保持原格式。
    * **会话时代号** ``epoch``：每次重置落库后 +1。推进请求在进入时记录自己的
      epoch，之后一旦发现 epoch 变化即中止，保证旧请求绝不会给新会话加拍。
    * **重置意向** ``reset_waiters``：重置请求一到达就计数（不等待长批次），推进
      循环在每拍前检查并立即中止；重置随后按批次顺序取得状态锁，抓取重置前快照、
      清空会话、递增 epoch，最后返回第 0 拍快照。计数在 epoch 递增时回落，因此
      早于重置落库到达的推进请求一律作废，晚于重置落库到达的请求正常排队。
    """

    def __init__(self, simulation: Simulation) -> None:
        self.sim = simulation
        # 拍级状态锁（可重入，供单步操作与每拍迁移使用）。
        self.lock = threading.RLock()
        # 连推批次锁：保证无重置时推进请求依次执行、不交叉；重置也在此排队，
        # 从而「当前拍结束后」才落地。
        self._batch_lock = threading.Lock()
        # 协调锁：只保护 epoch / 重置意向 / 重置前快照，临界区极短。
        # 用可重入锁：判定函数可能在同一调用链里再次读取协调状态。
        # 锁序约定：先 ``lock``（拍级状态锁）再 ``_ctl``；``_batch_lock`` 最外层。
        self._ctl = threading.RLock()
        self._epoch = 0
        # 尚未落库的重置请求数：>0 表示有重置在途，推进循环必须中止剩余拍。
        self._reset_waiters = 0
        # 重置串行锁：多个并发重置按到达顺序逐个落库。
        self._reset_lock = threading.Lock()
        # 每个旧会话（epoch）在重置前的状态快照，供被取消的旧推进请求回报。
        self._pre_reset_snapshots: dict[int, dict] = {}

    # ------------------------------------------------------------------ reset
    def reset(self, new_config: Optional[Config] = None) -> dict:
        """请求并执行重置；等待当前拍结束后生效，返回第 0 拍快照。

        先登记重置意向（不持有拍级状态锁，因此不会等整个连推批次跑完）；
        正在连推的请求会在下一拍前看到意向并中止，重置随后取得批次锁与拍级锁，
        在「当前拍结束后」清空会话并返回第 0 拍快照。
        """
        with self._ctl:
            self._reset_waiters += 1
        applied = False
        try:
            with self._reset_lock:
                with self._batch_lock:
                    with self.lock:
                        # 拍级锁在手：当前拍已结束，且不会再开始新的一拍。
                        pre_reset = self.sim.snapshot()
                        self.sim.reset(new_config)
                        with self._ctl:
                            old_epoch = self._epoch
                            self._epoch += 1
                            self._pre_reset_snapshots[old_epoch] = pre_reset
                            # 只保留最近 256 份快照；重置频率极低，避免无界增长。
                            if len(self._pre_reset_snapshots) > 256:
                                for key in sorted(self._pre_reset_snapshots)[:-256]:
                                    del self._pre_reset_snapshots[key]
                            # 落库完成即撤销意向：此后到达的推进请求属于新会话。
                            self._reset_waiters -= 1
                            applied = True
                        return self.sim.snapshot()
        finally:
            if not applied:
                with self._ctl:
                    self._reset_waiters -= 1

    # ------------------------------------------------------------------ ticks
    def arrival_token(self) -> tuple[int, bool]:
        """在请求**到达时**记录会话时代号与重置意向（由 HTTP 中间件调用）。

        在异步中间件里取号，早于同步路由进入线程池，能可靠区分「重置前已在排队
        的旧推进请求」，即使线程池繁忙导致路由启动延后也不会误判。
        """
        with self._ctl:
            return self._epoch, self._reset_waiters > 0

    def advance(self, count: int, token: Optional[tuple[int, bool]] = None) -> dict:
        """推进 ``count`` 拍；若期间发生重置则中止并回报已完成部分。"""
        my_epoch, reset_at_arrival = token if token is not None else self.arrival_token()
        if reset_at_arrival:
            # 请求到达时重置已在意向中：属于旧会话的排队请求，直接取消。
            return self._aborted(0, [], None, my_epoch)

        with self._batch_lock:
            with self._ctl:
                reset_waiting = self._reset_waiters > 0 or self._epoch != my_epoch
            if reset_waiting:
                return self._aborted(0, [], None, my_epoch)

            reports: list[dict] = []
            last_snapshot: Optional[dict] = None
            aborted = False
            for _ in range(count):
                # 拍前检查：重置意向已置位或会话已换代 -> 跳过剩余拍。
                with self._ctl:
                    stop = self._reset_waiters > 0 or self._epoch != my_epoch
                if stop:
                    aborted = True
                    break
                with self.lock:
                    # 抢到拍级锁后再确认一次，避免重置在上一次检查之后插队。
                    with self._ctl:
                        stop = self._reset_waiters > 0 or self._epoch != my_epoch
                    if stop:
                        aborted = True
                        break
                    report = self.sim.advance_tick()
                    reports.append(report.to_dict())
                    last_snapshot = self.sim.snapshot()

            if aborted:
                return self._aborted(len(reports), reports, last_snapshot, my_epoch)
            # 无重置的正常完成：保持原回包格式（advanced / reports / state）。
            return {
                "advanced": len(reports),
                "reports": reports,
                "state": last_snapshot,
            }

    def _aborted(
        self,
        advanced: int,
        reports: list[dict],
        last_snapshot: Optional[dict],
        my_epoch: int,
    ) -> dict:
        return {
            "advanced": advanced,
            "reports": reports,
            "state": self._abort_snapshot(last_snapshot, my_epoch),
            "aborted": True,
            "abort_reason": "session_reset",
        }

    def _abort_snapshot(self, last_snapshot: Optional[dict], my_epoch: int) -> dict:
        """被中止请求应看到的「重置前」快照。

        已跑过的拍直接取最后一拍后的快照（它停在重置之前）；一拍照都没跑的排队
        请求取该会话被重置时的快照，绝不暴露新会话的状态。
        """
        if last_snapshot is not None:
            return last_snapshot
        # 锁序：先拍级状态锁再协调锁；只做读取，复制字典避免外部修改。
        with self.lock:
            with self._ctl:
                if self._epoch != my_epoch:
                    pre = self._pre_reset_snapshots.get(my_epoch)
                    if pre is not None:
                        return pre
                return self.sim.snapshot()


runtime = SessionRuntime(sim)
# 兼容原路由写法：单步操作的原子锁即拍级状态锁。
lock = runtime.lock

app = FastAPI(
    title="PFC 单出口：暂停 / 隔离 / 恢复演练",
    version="1.0.0",
    description=(
        "面向值班员的单出口离散拍演练：设置总缓存帧数与触发/恢复拍数，"
        "提交带编号的存储帧与管理帧，设定或续延存储级 PFC 暂停，逐拍推进，"
        "观察「持续暂停+积压满拍数 → 隔离 → 回收存储积压 → 连续无暂停满恢复拍数 → 恢复」全过程。\n\n"
        "**核心规则**\n"
        "- 每拍最多发一帧；管理帧严格优先，同级按入队顺序 FIFO。\n"
        "- 两级占用合计始终不超过总缓存帧数。\n"
        "- 隔离前不得丢弃已接收帧；隔离后拒收新存储帧，并可丢弃积压存储帧腾位。\n"
        "- 暂停续延沿用已等待拍数；恢复观察期内再次暂停则恢复计时清零重算。\n"
        "- 所有帧的拒收 / 丢弃 / 发送均有记录，可经 `GET /frames` 与 `GET /events` 查询。\n\n"
        "**连推与重置的交接**\n"
        "- `POST /reset` 在当前拍结束后生效，跳过连推剩余的拍；重置立即返回第 0 拍快照。\n"
        "- 被中止的 `/tick` 回包带 `aborted=true`、`abort_reason=\"session_reset\"`、"
        "`advanced`（已完成拍数）、`reports`（已完成各拍报告）与重置前 `state` 快照。\n"
        "- 重置时仍在排队的旧推进请求同样被取消（`advanced=0`），不会给新会话加拍。\n"
        "- 重置返回后即可复用帧号并推进新会话，无需等待旧回包；无重置时多个推进请求依次执行，"
        "回包格式不变（`advanced` / `reports` / `state`）。"
    ),
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
    tags_metadata=[
        {"name": "配置与会话", "description": "设置演练参数、重置会话、健康检查"},
        {"name": "帧提交", "description": "提交带编号的存储帧 / 管理帧（单个或批量）"},
        {"name": "PFC 暂停", "description": "存储级暂停的设定、续延与显式恢复"},
        {"name": "拍推进", "description": "逐拍调度与状态机推进"},
        {"name": "隔离处置", "description": "隔离态丢弃积压存储帧腾位"},
        {"name": "查询", "description": "隔离状态、两级占用、帧记录与事件时间线"},
    ],
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def _capture_tick_arrival(request, call_next):
    """为推进请求在**到达时**取会话时代号，作为旧请求判废依据。

    中间件是异步代码、早于同步路由进入线程池执行；线程池繁忙时排队的请求也能
    正确识别自己属于哪一个会话，避免把「重置前排队」误当成新会话的推进。
    """
    if request.method == "POST" and request.url.path == "/tick":
        request.state.tick_token = runtime.arrival_token()
    return await call_next(request)


@app.exception_handler(DrillError)
async def _drill_error_handler(_request, exc: DrillError) -> JSONResponse:
    # 编号冲突、状态不允许、配置冲突统一以 409 返回，错误体带 code 便于脚本判断。
    code = type(exc).__name__
    return JSONResponse(status_code=409, content={"detail": str(exc), "code": code})


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.get("/health", tags=["配置与会话"], summary="健康检查")
def health() -> dict:
    with lock:
        return {
            "status": "ok",
            "service": "pfc-egress-drill",
            "version": app.version,
            "tick": sim.tick,
            "isolation": sim.isolation.value,
        }


# --------------------------------------------------------------------- config
@app.get("/config", tags=["配置与会话"], summary="读取当前演练参数")
def get_config() -> dict:
    with lock:
        return sim.config.__dict__.copy()


@app.put("/config", tags=["配置与会话"], summary="设置总缓存帧数、触发拍数、恢复拍数")
def put_config(cfg: ConfigIn) -> dict:
    with lock:
        sim.update_config(
            buffer_capacity=cfg.buffer_capacity,
            trigger_ticks=cfg.trigger_ticks,
            recovery_ticks=cfg.recovery_ticks,
        )
        return sim.snapshot()


@app.post(
    "/reset",
    tags=["配置与会话"],
    summary="重置整个演练会话（可附带新参数；当前拍结束后生效）",
)
def reset_session(body: Optional[ResetIn] = Body(default=None)) -> dict:
    new_config = None
    if body is not None and body.config is not None:
        c = body.config
        new_config = Config(
            buffer_capacity=c.buffer_capacity,
            trigger_ticks=c.trigger_ticks,
            recovery_ticks=c.recovery_ticks,
        )
    # 重置在当前拍结束后生效：连推中的请求会中止剩余拍，排队的旧推进请求被取消。
    return runtime.reset(new_config)


# --------------------------------------------------------------------- frames
@app.post("/frames", tags=["帧提交"], summary="提交一个带编号的存储帧或管理帧")
def submit_frame(frame: FrameIn) -> dict:
    """帧被策略拒收时 HTTP 仍为 200，响应体 ``status="rejected"`` 且带 ``reason``，

    这样演练流程不会因拒收而中断，且拒收帧同样进入 ``GET /frames`` 记录。
    帧编号重复属于调用方错误，返回 409。
    """
    with lock:
        record = sim.submit_frame(frame.number, frame.kind)
        return record.to_dict()


@app.post("/frames/batch", tags=["帧提交"], summary="批量提交带编号的帧")
def submit_batch(batch: BatchFramesIn) -> dict:
    numbers = [f.number for f in batch.frames]
    if len(set(numbers)) != len(numbers):
        raise DuplicateFrameError("批量请求内存在重复帧编号")
    with lock:
        for number in numbers:
            if number in sim.frames:
                raise DuplicateFrameError(f"帧编号 {number} 已存在")
        results = [sim.submit_frame(f.number, f.kind).to_dict() for f in batch.frames]
    return {
        "results": results,
        "submitted": len(results),
        "accepted": sum(1 for r in results if r["status"] in ("queued",)),
        "rejected": sum(1 for r in results if r["status"] == "rejected"),
    }


# --------------------------------------------------------------------- pause
@app.post("/storage/pause", tags=["PFC 暂停"], summary="设定或续延存储级暂停")
def set_storage_pause(req: Optional[PauseIn] = Body(default=None)) -> dict:
    duration = req.duration_ticks if req is not None else None
    with lock:
        pause = sim.set_pause(duration)
        return {"pause": pause, "state": sim.snapshot()}


@app.post("/storage/resume", tags=["PFC 暂停"], summary="显式解除存储级暂停")
def resume_storage() -> dict:
    with lock:
        pause = sim.resume_pause()
        return {"pause": pause, "state": sim.snapshot()}


# ---------------------------------------------------------------------- tick
@app.post(
    "/tick",
    tags=["拍推进"],
    summary="推进一拍（可带 count 连推多拍；被重置中止时标记 aborted）",
    responses={
        200: {
            "description": "正常完成返回 advanced / reports / state；连推中遇重置返回同字段的子集并附加 aborted=true"
        }
    },
)
def advance_tick(
    request: Request,
    count: int = Query(default=1, ge=1, le=1000, description="连续推进的拍数，默认 1（逐拍演练）"),
) -> dict:
    # 连推时每拍结束释放拍级锁，使重置能在拍间插队并在当前拍结束后生效；
    # 若被重置中止，响应带 aborted=true、已完成拍数、各拍报告与重置前快照。
    return runtime.advance(count, token=getattr(request.state, "tick_token", None))


# ----------------------------------------------------------------- isolation
@app.post(
    "/isolation/discard-storage",
    tags=["隔离处置"],
    summary="丢弃积压存储帧腾位（仅隔离态允许）",
)
def discard_storage(req: DiscardIn) -> dict:
    with lock:
        discarded = sim.discard_storage(count=req.count, numbers=req.numbers)
        return {
            "discarded_numbers": discarded,
            "discarded_count": len(discarded),
            "state": sim.snapshot(),
        }


# -------------------------------------------------------------------- query
@app.get("/state", tags=["查询"], summary="查询隔离状态、两级占用与计时进度")
def get_state() -> dict:
    with lock:
        return sim.snapshot()


@app.get("/frames", tags=["查询"], summary="查询各帧的拒收 / 丢弃 / 发送记录")
def list_frames(
    kind: Optional[Literal["storage", "management"]] = Query(default=None, description="按级别过滤"),
    status: Optional[Literal["queued", "sent", "rejected", "dropped"]] = Query(
        default=None, description="按状态过滤"
    ),
    number: Optional[int] = Query(default=None, description="按帧编号精确查询"),
) -> dict:
    with lock:
        records = sim.frame_records(kind=kind, status=status, number=number)
        return {"frames": records, "count": len(records)}


@app.get("/frames/{number}", tags=["查询"], summary="查询单个帧的完整记录")
def get_frame(number: int) -> dict:
    with lock:
        record = sim.get_frame(number)
        if record is None:
            raise InvalidOperationError(f"帧编号 #{number} 不存在")
        return record.to_dict()


@app.get("/events", tags=["查询"], summary="查询演练事件时间线")
def list_events(limit: int = Query(default=200, ge=1, le=5000)) -> dict:
    with lock:
        events = sim.events_tail(limit)
        return {"events": events, "returned": len(events), "total": len(sim.events)}
