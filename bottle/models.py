"""bottle 数据模型。

设计原则:
- 状态不是字段,是位置(物理位置 = 当前所在的池子)。
- 5 个池子:available(海里) / claimed(被捞走) / completed / dormant(沉睡) / expired。
- 不引入 state pattern / discriminated union,纯 list-of-bottle。
- 「待确认」不是新池子:瓶子仍在 claimed 池,用 submitted_at 非空表示
  (认领流程内的标记,不改变位置)。
- expired 池有两种来源,用 withdrawn_at 区分:非空 = 许愿者撤回,空 = 管理员手动过期。
- dormant = 海里超期沉睡:发布后超过 sea_lifetime_days 没人捞走的瓶子沉到这里,
  不可捞、别人看不见,只有许愿者能一键重新投放回海。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from pydantic import BaseModel, Field, field_validator


def _new_id() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    """当前 UTC 时间(tz-aware)。Python 3.12+ 已弃用 datetime.utcnow()。"""
    return datetime.now(timezone.utc)


# 所有时间字段必须 tz-aware,否则跟 now() 比较会直接抛 TypeError。
_TIME_FIELDS = (
    "created_at",
    "claimed_at",
    "submitted_at",
    "completed_at",
    "withdrawn_at",
    "claim_expires_at",
    "dormant_at",
    "removed_by_report_at",
)


def _reject_naive_datetime(value: datetime | None, field_name: str) -> datetime | None:
    """时间字段必须是 tz-aware。

    naive 时间戳说明数据文件来自旧版本或被写坏 —— 这里明确报错,
    不做"当作 UTC"的猜测兜底(那会掩盖数据问题)。
    """
    if value is not None and (value.tzinfo is None or value.tzinfo.utcoffset(value) is None):
        raise ValueError(
            f"时间字段 {field_name} 必须是 tz-aware datetime,"
            f"收到 naive 时间戳 {value.isoformat()!r}。"
        )
    return value


class BottleReportRecord(BaseModel):
    """单条社区举报(挂在 Bottle 上,凑够阈值触发自动下架)。

    reporter_id **只给风纪 / 管理员看**,绝不能出现在给被封禁者的任何文案里。
    """

    reporter_id: str
    reason: str
    reported_at: datetime

    @field_validator("reported_at")
    @classmethod
    def _check_reported_at(cls, value: datetime) -> datetime:
        return _reject_naive_datetime(value, "reported_at")


class Bottle(BaseModel):
    """单条瓶子记录。

    时间戳(全部 tz-aware UTC):
    - created_at: 由 release() 写入,创建时间。
    - claimed_at / claim_expires_at: 由 claim() 写入,前者认领时间,
      后者认领超时回海里的时间。
    - submitted_at: 由 submit_completion() 写入(认领者点「我做完了」),
      由 reject_completion() / 回海逻辑清空。瓶子仍在 claimed 池。
    - completed_at: 由 complete() 写入。
    - withdrawn_at: 由 withdraw() 写入(许愿者撤回)。expired 池里靠它区分
      「许愿者撤回」与「管理员手动过期」。
    - dormant_at: 由 recycle_stale() 写入(海里超期沉入 dormant 池);
      由 revive_all() 清空(许愿者重新投放回海)。

    海里不是无限期漂流:发布后超过 sea_lifetime_days 没人捞走的瓶子会沉入 dormant 池
    (不可捞、别人看不见),而不是静默消失 —— 瓶子还在,许愿者可以一键重新投放回海。

    claim_deadline_days: 发布时用户填的认领时限(天),claim() 据此算 claim_expires_at。
    previous_claimers: 认领超时回海 / 认领者主动放弃时把当时的 claimer_id 追加进来,
        保留认领历史(回海后 claimer_id 会被清空,没有这个字段历史就被静默丢弃了)。

    并发安全由 BottleService 实例级 asyncio.Lock 保证 —— "读 → 校验 → 写" 全程在锁内。
    AsyncGuildDataManager 的 ensure_guild / save_data 本身不持有任何锁。
    """

    id: str = Field(default_factory=_new_id)
    author_id: str
    title: str
    content: str

    claimer_id: str | None = None
    created_at: datetime = Field(default_factory=_now)
    claimed_at: datetime | None = None
    submitted_at: datetime | None = None
    completed_at: datetime | None = None
    withdrawn_at: datetime | None = None
    claim_expires_at: datetime | None = None
    dormant_at: datetime | None = None
    claim_deadline_days: int = Field(..., ge=1)
    previous_claimers: list[str] = Field(default_factory=list)

    # ---- 社区举报(向后兼容:旧 bottle_data.json 没有这两个键) ----

    # 该瓶子收到的全部举报。带 default_factory,旧数据反序列化不会整体失败。
    reports: list[BottleReportRecord] = Field(default_factory=list)

    # 被社区举报凑票自动下架的时间;None = 不是举报下架的。
    # expired 池因此有 3 种来源:withdrawn_at 非空 = 许愿者撤回;
    # removed_by_report_at 非空 = 社区举报下架;都为空 = 管理员 / 风纪手动过期。
    removed_by_report_at: datetime | None = None

    @field_validator(*_TIME_FIELDS)
    @classmethod
    def _check_time_fields(cls, value: datetime | None) -> datetime | None:
        return _reject_naive_datetime(value, "bottle time")


class GuildBottlePool(BaseModel):
    """单 guild 的 5 个池子。

    dormant 刻意用 default_factory 而不是必填:生产数据文件里没有这个键,
    做成必填会让已有数据整体校验失败被丢弃。
    """

    available: list[Bottle] = Field(default_factory=list)
    claimed: list[Bottle] = Field(default_factory=list)
    completed: list[Bottle] = Field(default_factory=list)
    dormant: list[Bottle] = Field(default_factory=list)
    expired: list[Bottle] = Field(default_factory=list)
