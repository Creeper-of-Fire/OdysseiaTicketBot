"""bottle 系统 toml 配置 schema。

每个 guild 一份 `data/bottle_{guild_id}.toml`。

**必填 / 可选的分工**(向后兼容是硬要求):

- 原有 3 个顶层字段**保持必填、无 default**。缺字段 → pydantic ValidationError
  抛到 cog setup → 该 guild 功能禁用(维持「未配置 = 禁用」的语义)。
- 治理相关的新字段**全部自带安全默认值**。线上只写了 3 个必填字段的旧 toml
  在重新上传之前也能无缝加载,不会因为一次功能升级把整个服务器打瘫。

sea_lifetime_days 是海里寿命:发布后超过这么多天没被捞走的瓶子沉入 dormant 池,
许愿者可以一键重新投放回海。
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from governance.config_models import GovernanceConfig, NotificationConfig


# 天数的**唯一**上界常量。两个地方必须同界,否则会出现「toml 能配但 modal 发不出去」
# 或「modal 能填但 service 拒绝」的错位:
# - BottleConfig 的 claim_deadline_days_default 字段(le=MAX_DAYS,超界配置直接拒绝加载)
# - PublishModal 的 TextInput max_length(len(str(MAX_DAYS)))
# - BottleService.release() 的天数校验(1 ~ MAX_DAYS)
# 放在配置层是因为 service / panel 都要用它,而 service 本来就 import 本模块(不会循环 import)。
MAX_DAYS = 3650

# 漂流瓶私信末尾附带的中性提醒。刻意不写具体版规 / 罚则 —— bot 不替服务器立法,
# 只提示「遇到骚扰请走既有投诉渠道」。
DEFAULT_DM_SAFETY_NOTICE = (
    "如在私信中遇到辱骂或骚扰,请保留截图并通过本服务器既有投诉渠道反馈。"
)


class BottleConfigError(Exception):
    """该 guild 的 bottle toml 缺失 / 解析失败 / 校验失败。由 cog 层捕获并包装后抛出。"""


class BottleConfig(BaseModel):
    """单 guild bottle 配置。

    面板位置不配置:bot 通过 `interaction.channel_id` 自动知道交互来自哪个面板,
    因此允许在任意频道发任意数量的 panel。
    """

    # 单人同时持有的瓶子上限(claimed 池子里)。
    # bot 不猜这个值,admin 必须主动配置。
    max_held_per_user: int = Field(..., ge=1, description="单人同时持有的瓶子上限")

    # 发布 modal 的默认值:认领后多久不完成回海里。
    # 用户在 modal 里可以临时覆盖(下面 panel.py 实现)。
    # 注意:这个值只是 modal 的预填默认值,由 panel.py 读出来传给 release();
    # service 层不会用它们覆盖调用方传进来的天数。
    claim_deadline_days_default: int = Field(
        ..., ge=1, le=MAX_DAYS, description="认领后默认完成时限(天)"
    )

    # 海里寿命:超过这么多天没被捞走的瓶子沉入 dormant 池(由 recycle_stale 执行)。
    sea_lifetime_days: int = Field(..., ge=1, le=MAX_DAYS, description="海里寿命(天):超过这么多天没被捞走的瓶子沉入沉睡池")

    # ---- 以下全部可选,带默认值,旧 3 字段 toml 无缝兼容 ----

    # 漂流瓶私信末尾附带的中性提醒;空字符串 = 不附带。
    dm_safety_notice: str = Field(
        default=DEFAULT_DM_SAFETY_NOTICE,
        description="私信末尾附带的中性安全提醒,留空字符串表示不附带",
    )

    # 社区自治与动态调控(风纪委员 / 入服门槛 / 阶梯禁言 / 公式参数)。
    governance: GovernanceConfig = Field(
        default_factory=GovernanceConfig, description="社区自治与动态调控配置"
    )

    # 通知目标(频道 / 子区 / 论坛帖子 ID;0 = 仅运行日志)。
    notification: NotificationConfig = Field(
        default_factory=NotificationConfig, description="风纪通知目标"
    )
