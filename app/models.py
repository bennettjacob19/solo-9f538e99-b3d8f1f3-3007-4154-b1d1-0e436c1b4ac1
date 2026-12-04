"""FastAPI 请求 / 响应模型与宽松的入参归一化。"""

from __future__ import annotations

from typing import List, Optional

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

from app.sim import Kind


_STORAGE_TOKENS = {
    "storage", "store", "st", "s", "pfc", "storage_frame", "storage_priority",
    "存储", "存储帧", "存储级", "存储优先级",
}
_MANAGEMENT_TOKENS = {
    "management", "mgmt", "m", "ctrl", "control", "control_frame", "manager",
    "management_frame", "管理", "管理帧", "管理级", "管理优先级", "控制帧",
}


def normalize_kind(raw: object) -> str:
    """把多种写法归一化为 ``storage`` / ``management``。

    支持枚举、英文别名（type/class/priority 等字段名在路由层用 alias 兼容）、
    中文「存储/管理」以及包含关键字的描述串。
    """
    if isinstance(raw, Kind):
        return raw.value
    if not isinstance(raw, str):
        raise ValueError(f"帧级别必须是字符串，收到 {type(raw).__name__}")
    text = raw.strip()
    low = text.lower()
    if low in _STORAGE_TOKENS or text in _STORAGE_TOKENS:
        return Kind.STORAGE.value
    if low in _MANAGEMENT_TOKENS or text in _MANAGEMENT_TOKENS:
        return Kind.MANAGEMENT.value
    # 包含式兜底（顺序很重要：先判存储专有词，再判管理词）
    if "存储" in text or "storage" in low or "store" in low:
        return Kind.STORAGE.value
    if "管理" in text or "控制" in text or "management" in low or "mgmt" in low or "control" in low or "ctrl" in low:
        return Kind.MANAGEMENT.value
    raise ValueError(
        f"无法识别帧级别 {raw!r}：请使用 storage（存储帧）或 management（管理帧）"
    )


class ConfigIn(BaseModel):
    """演练参数：总缓存帧数 + 触发拍数 + 恢复拍数。"""

    model_config = ConfigDict(extra="ignore")

    buffer_capacity: int = Field(
        8, ge=1, le=100_000, description="总缓存帧数：存储级与管理级两级占用合计的硬上限"
    )
    trigger_ticks: int = Field(
        3, ge=1, le=100_000, description="存储级持续暂停且有积压，连续满多少拍触发隔离"
    )
    recovery_ticks: int = Field(
        3, ge=1, le=100_000, description="隔离后连续无暂停满多少拍才恢复收发"
    )


class FrameIn(BaseModel):
    """一帧：带业务编号与级别。编号在会话内唯一。"""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    number: int = Field(
        ...,
        ge=-10**12,
        le=10**12,
        validation_alias=AliasChoices("number", "id", "frame_number", "frame_id", "frame_no"),
        description="帧编号（会话内唯一；拒收/丢弃/发送记录都按编号追踪）",
        examples=[1],
    )
    kind: str = Field(
        ...,
        validation_alias=AliasChoices(
            "kind", "type", "class", "traffic_class", "priority", "level", "frame_kind"
        ),
        description="帧级别：storage=存储帧（受 PFC 暂停/隔离约束）；management=管理帧（严格优先）",
        examples=["storage"],
    )

    @field_validator("kind", mode="before")
    @classmethod
    def _normalize_kind(cls, value: object) -> str:
        return normalize_kind(value)


class BatchFramesIn(BaseModel):
    """批量提交帧；按数组顺序处理，编号不得重复。"""

    model_config = ConfigDict(extra="ignore")

    frames: List[FrameIn] = Field(..., min_length=1, max_length=2000)


class PauseIn(BaseModel):
    """存储级暂停设定 / 续延。"""

    model_config = ConfigDict(extra="ignore")

    duration_ticks: Optional[int] = Field(
        default=None,
        ge=1,
        le=100_000,
        validation_alias=AliasChoices(
            "duration_ticks", "duration", "ticks", "pause_ticks", "pause_duration", "add_ticks"
        ),
        description=(
            "本次设定或续延的拍数。省略 / null = 无限暂停（直到 POST /storage/resume）；"
            "已在暂停时再次调用表示续延，剩余拍数累加且触发等待拍数沿用"
        ),
        examples=[5],
    )


class DiscardIn(BaseModel):
    """隔离态丢弃存储积压的请求。"""

    model_config = ConfigDict(extra="ignore")

    count: Optional[int] = Field(
        default=None, ge=1, le=100_000, description="丢弃最老的 N 个队列内存储帧；省略且不指定 numbers 时丢弃全部"
    )
    numbers: Optional[List[int]] = Field(
        default=None, description="按编号指定丢弃的队列内存储帧（按队列顺序移除并留痕）"
    )


class ResetIn(BaseModel):
    """重置会话；可选地同时写入新参数。"""

    model_config = ConfigDict(extra="ignore")

    config: Optional[ConfigIn] = None
