"""PFC 单出口演练核心模型（纯 Python 标准库，不依赖 FastAPI）。

语义约定（离散拍驱动，所有状态迁移都在 :meth:`Simulation.advance_tick` 内完成）：

* 单出口每拍最多发送一帧；管理帧（management）严格优先，同级按入队顺序 FIFO。
* 存储级（storage）受 PFC 暂停控制：暂停生效期间存储帧不发送；管理帧不受影响。
* 两级共享总缓存 ``buffer_capacity``，任意时刻
  ``len(storage_queue) + len(management_queue) <= buffer_capacity``。
* 正常态（normal）下，某一拍同时满足「存储级持续暂停」与「存储队列有积压」时，
  触发等待拍数 +1；否则清零。累计满 ``trigger_ticks`` 拍即进入隔离态（isolated）。
  续延/续期暂停不打断连续性，已等待拍数沿用；显式恢复或限时暂停用尽会打断连续性。
* 隔离态下：新提交的存储帧一律拒收并留痕；可通过 :meth:`discard_storage`
  丢弃积压存储帧腾位（隔离前禁止丢弃任何已接收帧）。
* 隔离态下逐拍观察恢复条件：连续 ``recovery_ticks`` 拍「存储级无暂停」才回到正常态；
  观察期内再次暂停，恢复计数立即清零重算。状态在拍末迁移，恢复后的下一拍起恢复发送。
"""

from __future__ import annotations

import itertools
from collections import deque
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Deque, Dict, List, Optional


class Kind(str, Enum):
    """帧级别 / 优先级。"""

    STORAGE = "storage"
    MANAGEMENT = "management"


class FrameStatus(str, Enum):
    """帧的最终/当前处置状态。"""

    QUEUED = "queued"
    SENT = "sent"
    REJECTED = "rejected"
    DROPPED = "dropped"


class IsolationState(str, Enum):
    NORMAL = "normal"
    ISOLATED = "isolated"


# 拒收 / 丢弃原因码（同时写入帧记录与事件）
REASON_ISOLATED = "isolated"
REASON_BUFFER_FULL = "buffer_full"
REASON_ISOLATED_RECLAIM = "isolated_backlog_reclaim"


class DrillError(Exception):
    """演练业务错误基类（API 层映射为 409）。"""


class DuplicateFrameError(DrillError):
    """帧编号重复。"""


class InvalidOperationError(DrillError):
    """当前状态不允许该操作（例如隔离前丢弃帧）。"""


class ConfigConflictError(DrillError):
    """配置与当前占用冲突（例如把总容量调到小于现占用）。"""


def kind_cn(kind: str) -> str:
    return "存储" if kind == Kind.STORAGE.value else "管理"


@dataclass
class Config:
    """演练参数（均可在 /docs 通过 PUT /config 设置）。"""

    buffer_capacity: int = 8
    trigger_ticks: int = 3
    recovery_ticks: int = 3


@dataclass
class FrameRecord:
    """一帧的完整记录：编号、级别、入队序号与处置轨迹。"""

    number: int
    kind: str
    submit_seq: int
    status: str = FrameStatus.QUEUED.value
    submitted_tick: int = 0
    resolved_tick: Optional[int] = None
    reason: Optional[str] = None
    detail: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Event:
    """演练时间线事件。"""

    seq: int
    tick: int
    type: str
    message: str
    data: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class TickReport:
    """单拍推进报告。"""

    tick: int
    paused: bool
    isolation_before: str
    isolation_after: str
    sent: Optional[Dict[str, Any]]
    sent_kind: Optional[str]
    storage_backlog: int
    management_backlog: int
    trigger_progress: int
    recovery_progress: int
    pause_remaining_after: Optional[int]
    event_types: List[str]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class Simulation:
    """单出口演练会话（内存态、单会话；加锁由 API 层负责）。"""

    def __init__(self, config: Optional[Config] = None) -> None:
        self.config = config or Config()
        self._reset_state()

    # ------------------------------------------------------------------ state
    def _reset_state(self) -> None:
        self.tick: int = 0
        self.isolation: IsolationState = IsolationState.NORMAL
        self.storage_q: Deque[FrameRecord] = deque()
        self.management_q: Deque[FrameRecord] = deque()
        self.frames: Dict[int, FrameRecord] = {}
        self.events: List[Event] = []
        self._event_seq: int = 0
        self._submit_seq: int = 0
        # 暂停剩余拍数：None=无限暂停（直到显式恢复）；0=未暂停；>0=有限剩余拍数
        self.pause_remaining: Optional[int] = 0
        self.trigger_progress: int = 0
        self.recovery_progress: int = 0
        self.isolated_since_tick: Optional[int] = None
        self.last_tick: Optional[TickReport] = None

    def reset(self, config: Optional[Config] = None) -> None:
        """清空全部帧、事件、拍数与状态，可附带新配置。"""
        new_config = config or self.config
        self._reset_state()
        self.config = new_config
        self._emit(
            "session_reset",
            "演练会话已重置",
            config=asdict(self.config),
        )

    def update_config(
        self, *, buffer_capacity: int, trigger_ticks: int, recovery_ticks: int
    ) -> Config:
        total = self.occupancy()["total"]
        if buffer_capacity < total:
            raise ConfigConflictError(
                f"新总缓存帧数 {buffer_capacity} 小于当前两级占用合计 {total}；"
                "请先逐拍发送或在隔离态丢弃积压，或调用 POST /reset 重置会话"
            )
        self.config = Config(
            buffer_capacity=buffer_capacity,
            trigger_ticks=trigger_ticks,
            recovery_ticks=recovery_ticks,
        )
        self._emit(
            "config_updated",
            "演练参数已更新",
            config=asdict(self.config),
            occupancy_total=total,
        )
        return self.config

    # ----------------------------------------------------------------- events
    def _emit(self, event_type: str, message: str, **data: Any) -> Event:
        self._event_seq += 1
        event = Event(
            seq=self._event_seq, tick=self.tick, type=event_type, message=message, data=data
        )
        self.events.append(event)
        return event

    # ------------------------------------------------------------------ pause
    def pause_active(self) -> bool:
        return self.pause_remaining is None or self.pause_remaining > 0

    def pause_status(self) -> Dict[str, Any]:
        if self.pause_remaining is None:
            mode = "indefinite"
        elif self.pause_remaining > 0:
            mode = "timed"
        else:
            mode = "inactive"
        return {
            "active": self.pause_active(),
            "mode": mode,
            "remaining_ticks": self.pause_remaining,
        }

    def set_pause(self, duration_ticks: Optional[int] = None) -> Dict[str, Any]:
        """设定或续延存储级暂停。

        * ``duration_ticks`` 为 None：设定为无限暂停，直到 :meth:`resume_pause`。
        * 正整数：若当前未暂停则设定该拍数；若已在暂停（含有限剩余）则**续延**
          （剩余拍数累加）。续延不重置触发等待计数。
        """
        if duration_ticks is None:
            self.pause_remaining = None
            self._emit(
                "pause_set",
                "存储级 PFC 暂停已设定为无限持续，直到显式恢复",
                duration_added=None,
                pause=self.pause_status(),
            )
            return self.pause_status()

        if duration_ticks < 1:
            raise InvalidOperationError("暂停拍数必须为正整数；无限暂停请省略 duration_ticks")
        current = self.pause_remaining
        base = 0 if current is None else current
        self.pause_remaining = base + duration_ticks
        if base > 0:
            message = (
                f"存储级暂停续延 {duration_ticks} 拍，当前剩余 {self.pause_remaining} 拍；"
                "触发隔离的已等待拍数沿用，不重新计时"
            )
            renewed = True
        else:
            message = f"存储级 PFC 暂停已设定，持续 {duration_ticks} 拍"
            renewed = False
        self._emit(
            "pause_set",
            message,
            duration_added=duration_ticks,
            renewed=renewed,
            pause=self.pause_status(),
        )
        return self.pause_status()

    def resume_pause(self) -> Dict[str, Any]:
        was_active = self.pause_active()
        self.pause_remaining = 0
        if was_active:
            self._emit(
                "pause_resumed",
                "存储级 PFC 暂停已显式解除；隔离恢复观察自下一拍起要求连续无暂停",
                pause=self.pause_status(),
            )
        return self.pause_status()

    # ----------------------------------------------------------------- frames
    def submit_frame(self, number: int, kind: str) -> FrameRecord:
        """提交一帧；返回带最终/当前状态的帧记录（拒收也会留记录）。"""
        try:
            kind_enum = Kind(kind)
        except ValueError as exc:
            raise InvalidOperationError(
                f"无法识别帧级别 {kind!r}，只支持 storage（存储帧）/ management（管理帧）"
            ) from exc

        if number in self.frames:
            raise DuplicateFrameError(f"帧编号 {number} 已存在，帧编号在会话内必须唯一")

        self._submit_seq += 1
        record = FrameRecord(
            number=number,
            kind=kind_enum.value,
            submit_seq=self._submit_seq,
            submitted_tick=self.tick,
        )
        self.frames[number] = record

        total = self.occupancy()["total"]

        # 隔离态：新存储帧无条件拒收（即使仍有空位）。
        if kind_enum is Kind.STORAGE and self.isolation is IsolationState.ISOLATED:
            record.status = FrameStatus.REJECTED.value
            record.resolved_tick = self.tick
            record.reason = REASON_ISOLATED
            record.detail = "存储优先级处于隔离态，按策略拒收新存储帧"
            self._emit(
                "frame_rejected",
                f"存储帧 #{number} 被拒收：存储级已隔离",
                number=number,
                kind=kind_enum.value,
                reason=REASON_ISOLATED,
                tick=self.tick,
            )
            return record

        # 两级合计硬上限：任何帧入队前都必须满足容量。
        if total >= self.config.buffer_capacity:
            record.status = FrameStatus.REJECTED.value
            record.resolved_tick = self.tick
            record.reason = REASON_BUFFER_FULL
            record.detail = (
                f"两级占用合计 {total}/{self.config.buffer_capacity}，总缓存已满，"
                "无法入队（隔离态可先丢弃积压存储帧腾位）"
            )
            self._emit(
                "frame_rejected",
                f"{kind_cn(kind_enum.value)}帧 #{number} 被拒收：总缓存已满 "
                f"({total}/{self.config.buffer_capacity})",
                number=number,
                kind=kind_enum.value,
                reason=REASON_BUFFER_FULL,
                occupancy_total=total,
                capacity=self.config.buffer_capacity,
            )
            return record

        queue = self.storage_q if kind_enum is Kind.STORAGE else self.management_q
        queue.append(record)
        self._emit(
            "frame_submitted",
            f"提交{kind_cn(kind_enum.value)}帧 #{number} 并入{kind_cn(kind_enum.value)}队列",
            number=number,
            kind=kind_enum.value,
            submit_seq=record.submit_seq,
            queue_length=len(queue),
            occupancy_total=self.occupancy()["total"],
        )
        return record

    def discard_storage(
        self,
        count: Optional[int] = None,
        numbers: Optional[List[int]] = None,
    ) -> List[int]:
        """丢弃积压存储帧腾位。仅隔离态允许；默认丢弃最老的全部存储积压。"""
        if self.isolation is not IsolationState.ISOLATED:
            raise InvalidOperationError(
                "仅在存储优先级隔离态允许丢弃积压存储帧；隔离触发前不得丢弃已接收的帧"
            )

        targets: List[FrameRecord] = []
        if numbers:
            for number in numbers:
                record = self.frames.get(number)
                if record is None:
                    raise InvalidOperationError(f"帧编号 #{number} 不存在")
                if record.kind != Kind.STORAGE.value:
                    raise InvalidOperationError(f"帧 #{number} 是管理帧，不能作为存储积压丢弃")
                if record.status != FrameStatus.QUEUED.value:
                    raise InvalidOperationError(
                        f"帧 #{number} 当前状态为 {record.status}，不是队列中的积压存储帧"
                    )
                targets.append(record)
        else:
            if count is not None and count < 1:
                raise InvalidOperationError("丢弃数量 count 必须为正整数")
            limit = len(self.storage_q) if count is None else min(count, len(self.storage_q))
            targets = list(itertools.islice(self.storage_q, limit))

        discarded_numbers: List[int] = []
        for record in targets:
            try:
                self.storage_q.remove(record)
            except ValueError:
                continue
            record.status = FrameStatus.DROPPED.value
            record.resolved_tick = self.tick
            record.reason = REASON_ISOLATED_RECLAIM
            record.detail = "隔离处置：丢弃积压存储帧以释放缓存"
            discarded_numbers.append(record.number)

        if discarded_numbers:
            self._emit(
                "frame_discarded",
                f"隔离处置丢弃 {len(discarded_numbers)} 个积压存储帧：{discarded_numbers}",
                numbers=discarded_numbers,
                reason=REASON_ISOLATED_RECLAIM,
                storage_backlog=len(self.storage_q),
                occupancy_total=self.occupancy()["total"],
            )
        return discarded_numbers

    # ------------------------------------------------------------------ ticks
    def advance_tick(self) -> TickReport:
        """推进一拍，返回本拍报告。"""
        self.tick += 1
        tick = self.tick
        paused = self.pause_active()
        isolation_before = self.isolation.value
        event_types: List[str] = []

        # 1) 调度发送：每拍至多一帧；管理帧严格优先；同级 FIFO（deque 即入队序）。
        candidate: Optional[FrameRecord] = None
        if self.management_q:
            candidate = self.management_q[0]
        elif (
            self.storage_q
            and self.isolation is IsolationState.NORMAL
            and not paused
        ):
            candidate = self.storage_q[0]

        sent_dict: Optional[Dict[str, Any]] = None
        sent_kind: Optional[str] = None
        if candidate is not None:
            if candidate.kind == Kind.MANAGEMENT.value:
                self.management_q.popleft()
            else:
                self.storage_q.popleft()
            candidate.status = FrameStatus.SENT.value
            candidate.resolved_tick = tick
            sent_dict = candidate.to_dict()
            sent_kind = candidate.kind
            event = self._emit(
                "frame_sent",
                f"第 {tick} 拍发送{kind_cn(candidate.kind)}帧 #{candidate.number}"
                f"（入队序号 {candidate.submit_seq}）",
                number=candidate.number,
                kind=candidate.kind,
                submit_seq=candidate.submit_seq,
            )
            event_types.append(event.type)

        # 2) 限时暂停倒计时：本拍仍按「暂停生效」参与判定，拍末消耗一拍。
        if self.pause_remaining is not None and self.pause_remaining > 0:
            self.pause_remaining -= 1
            if self.pause_remaining == 0:
                event = self._emit(
                    "pause_expired",
                    f"第 {tick} 拍：存储级限时暂停拍数用尽，下一拍起暂停解除",
                )
                event_types.append(event.type)

        # 3) 隔离触发 / 恢复状态机（拍末迁移）。
        storage_backlog = len(self.storage_q)
        if self.isolation is IsolationState.NORMAL:
            if paused and storage_backlog > 0:
                self.trigger_progress += 1
            else:
                if self.trigger_progress > 0:
                    reason = "pause_released" if not paused else "no_storage_backlog"
                    event = self._emit(
                        "trigger_progress_reset",
                        f"第 {tick} 拍：触发等待拍数清零（{reason}），"
                        "暂停连续性中断，已等待拍数不沿用",
                        reason=reason,
                    )
                    event_types.append(event.type)
                self.trigger_progress = 0

            if self.trigger_progress >= self.config.trigger_ticks:
                self.isolation = IsolationState.ISOLATED
                self.isolated_since_tick = tick
                self.recovery_progress = 0
                event = self._emit(
                    "isolation_triggered",
                    f"第 {tick} 拍：存储级持续暂停且有积压已满 "
                    f"{self.config.trigger_ticks} 拍，触发隔离；"
                    "此后拒收新存储帧，并可丢弃积压存储帧腾位",
                    trigger_progress=self.trigger_progress,
                    trigger_ticks=self.config.trigger_ticks,
                    storage_backlog=storage_backlog,
                )
                event_types.append(event.type)
        else:
            if not paused:
                self.recovery_progress += 1
            else:
                if self.recovery_progress > 0:
                    event = self._emit(
                        "recovery_progress_reset",
                        f"第 {tick} 拍：恢复观察期内存储级再次暂停，"
                        "恢复拍数重新计算",
                    )
                    event_types.append(event.type)
                self.recovery_progress = 0

            if self.recovery_progress >= self.config.recovery_ticks:
                self.isolation = IsolationState.NORMAL
                self.isolated_since_tick = None
                self.trigger_progress = 0
                self.recovery_progress = 0
                event = self._emit(
                    "isolation_recovered",
                    f"第 {tick} 拍：连续无暂停满 {self.config.recovery_ticks} 拍，"
                    "解除隔离，恢复存储帧收发（下一拍起存储队列可发送）",
                    recovery_ticks=self.config.recovery_ticks,
                )
                event_types.append(event.type)

        report = TickReport(
            tick=tick,
            paused=paused,
            isolation_before=isolation_before,
            isolation_after=self.isolation.value,
            sent=sent_dict,
            sent_kind=sent_kind,
            storage_backlog=len(self.storage_q),
            management_backlog=len(self.management_q),
            trigger_progress=self.trigger_progress,
            recovery_progress=self.recovery_progress,
            pause_remaining_after=self.pause_remaining,
            event_types=event_types,
        )
        self.last_tick = report
        return report

    def advance_ticks(self, count: int) -> List[TickReport]:
        return [self.advance_tick() for _ in range(count)]

    # ---------------------------------------------------------------- queries
    def occupancy(self) -> Dict[str, int]:
        storage = len(self.storage_q)
        management = len(self.management_q)
        return {
            "storage": storage,
            "management": management,
            "total": storage + management,
            "capacity": self.config.buffer_capacity,
            "free": self.config.buffer_capacity - storage - management,
        }

    def frame_records(
        self,
        kind: Optional[str] = None,
        status: Optional[str] = None,
        number: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        records = list(self.frames.values())
        if kind is not None:
            records = [f for f in records if f.kind == kind]
        if status is not None:
            records = [f for f in records if f.status == status]
        if number is not None:
            records = [f for f in records if f.number == number]
        records.sort(key=lambda f: f.submit_seq)
        return [f.to_dict() for f in records]

    def get_frame(self, number: int) -> Optional[FrameRecord]:
        return self.frames.get(number)

    def events_tail(self, limit: int = 200) -> List[Dict[str, Any]]:
        return [e.to_dict() for e in self.events[-limit:]]

    def counters(self) -> Dict[str, Any]:
        by_status = {s.value: 0 for s in FrameStatus}
        sent_by_kind = {Kind.STORAGE.value: 0, Kind.MANAGEMENT.value: 0}
        rejected_reasons: Dict[str, int] = {}
        dropped_reasons: Dict[str, int] = {}
        for frame in self.frames.values():
            by_status[frame.status] = by_status.get(frame.status, 0) + 1
            if frame.status == FrameStatus.SENT.value:
                sent_by_kind[frame.kind] = sent_by_kind.get(frame.kind, 0) + 1
            if frame.status == FrameStatus.REJECTED.value and frame.reason:
                rejected_reasons[frame.reason] = rejected_reasons.get(frame.reason, 0) + 1
            if frame.status == FrameStatus.DROPPED.value and frame.reason:
                dropped_reasons[frame.reason] = dropped_reasons.get(frame.reason, 0) + 1
        return {
            "submitted_total": len(self.frames),
            "by_status": by_status,
            "sent_by_kind": sent_by_kind,
            "rejected_by_reason": rejected_reasons,
            "dropped_by_reason": dropped_reasons,
        }

    def snapshot(self) -> Dict[str, Any]:
        return {
            "tick": self.tick,
            "config": asdict(self.config),
            "isolation": {
                "state": self.isolation.value,
                "isolated_since_tick": self.isolated_since_tick,
                "trigger_progress": self.trigger_progress,
                "recovery_progress": self.recovery_progress,
                "trigger_required_ticks": self.config.trigger_ticks,
                "recovery_required_ticks": self.config.recovery_ticks,
            },
            "pause": self.pause_status(),
            "occupancy": self.occupancy(),
            "queues": {
                "storage": [f.number for f in self.storage_q],
                "management": [f.number for f in self.management_q],
            },
            "counters": self.counters(),
            "last_tick": self.last_tick.to_dict() if self.last_tick else None,
            "events_total": len(self.events),
        }
