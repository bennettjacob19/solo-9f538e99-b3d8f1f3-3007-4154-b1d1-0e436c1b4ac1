"""PFC 单出口暂停-隔离-恢复演练的 FastAPI 应用。

启动（Docker Compose）：``docker compose up --build``，然后打开 http://localhost:8000/docs
本地开发：``uvicorn app.main:app --reload --port 8000``
"""

from __future__ import annotations

import threading
from typing import Literal, Optional

from fastapi import Body, FastAPI, Query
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
# 同步核心 + 同步路由（线程池执行），用可重入锁保证一次演练操作的原子性。
lock = threading.RLock()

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
        "- 所有帧的拒收 / 丢弃 / 发送均有记录，可经 `GET /frames` 与 `GET /events` 查询。"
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


@app.post("/reset", tags=["配置与会话"], summary="重置整个演练会话（可附带新参数）")
def reset_session(body: Optional[ResetIn] = Body(default=None)) -> dict:
    with lock:
        new_config = None
        if body is not None and body.config is not None:
            c = body.config
            new_config = Config(
                buffer_capacity=c.buffer_capacity,
                trigger_ticks=c.trigger_ticks,
                recovery_ticks=c.recovery_ticks,
            )
        sim.reset(new_config)
        return sim.snapshot()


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
@app.post("/tick", tags=["拍推进"], summary="推进一拍（可带 count 连推多拍）")
def advance_tick(
    count: int = Query(default=1, ge=1, le=1000, description="连续推进的拍数，默认 1（逐拍演练）"),
) -> dict:
    with lock:
        reports = [report.to_dict() for report in sim.advance_ticks(count)]
        return {
            "advanced": len(reports),
            "reports": reports,
            "state": sim.snapshot(),
        }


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
