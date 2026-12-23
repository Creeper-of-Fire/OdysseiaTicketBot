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

import re

from pydantic import BaseModel, Field, field_validator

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


class WeightingConfig(BaseModel):
    """语义密度加权(对应 toml 的 `[weighting]`)。

    打捞抽样时按瓶子语义密度降权:**同类越多越相似,权重越低**。
    不做内容审查,也不改变池子构成 —— 只调 "被抽到的概率"。

    权重公式:w = max(1 / (1 + alpha * density), floor)

    三个参数的分工(缺一不可),默认值来自 BGE-small-zh 在生产 203 瓶上的实测:
    - theta 是**截断线**,决定谁能计入密度。BGE 的相似度分布窄且整体偏高
      (u 妈类内 p50=0.614 / 跨类 p50=0.417 / 跨类 p90=0.516),theta=0.50
      正好把跨类几乎全部截断到 0。**太小(0.30)跨类大量计入、抑制弱;
      太大(0.60)连同类也被截断、抑制同样变弱** —— 它有最优区间,不是越大越好。
    - alpha 决定「压到多快」:越大越接近极限,但过大时连普通瓶子的权重
      也被压低,两类差距反而缩小(实测 alpha 过大后抽样概率会回升)。
    - floor 是硬下限,给被降权的瓶子留活路。**floor 过高会让两类权重趋同、
      抑制效果归零**(实测 alpha 极大时 floor>=0.25 就完全失效),
      所以它必须远低于普通瓶子的自然权重。

    ⚠️ theta 的取值强依赖 embedding 模型:换模型必须重新标定,不能沿用。

    全部字段带默认值:线上只写了 3 个必填字段的旧 toml 无缝兼容。
    """

    enabled: bool = Field(default=True, description="是否启用语义密度加权")
    theta: float = Field(
        default=0.50, ge=0.0, le=1.0,
        description="相似度截断线:低于它的邻居不计入密度(依赖 embedding 模型,换模型要重标定)",
    )
    alpha: float = Field(
        default=200.0, ge=0.0,
        description="降权强度:越大同类瓶子权重越低",
    )
    floor: float = Field(
        default=0.05, ge=0.0, le=1.0,
        description="权重硬下限,必须远低于普通瓶子的自然权重",
    )


# 反应按钮统计键的合法字符集:ASCII 字母 / 数字 / 下划线 / 短横线,1~32 位。
# 刻意只放 ASCII —— key 是统计口径的稳定标识,不带 emoji / 中文,
# 「改按钮文案不拆断历史数据」这件事因此不依赖任何编码细节。
_REACTION_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

# 单个反应按钮文案的长度上界(去首尾空白后),与 Discord 按钮 label 上限一致。
_MAX_REACTION_LABEL_LEN = 80

# 单张打捞卡片最多挂几个反应按钮。1~2 个并排放第一行,3~5 个独占第二行。
_MAX_REACTIONS = 5


class ReactionButtonConfig(BaseModel):
    """打捞卡片上的一个正向反应按钮(对应 toml 的 `[[reactions]]`)。

    key 与 label 刻意分开:key 是**统计键**(按 key 存 / 聚合用户),label 只是按钮
    上显示的文案。改 label 不会拆断历史数据,改 key 才会 —— 所以 key 必须稳定。
    """

    key: str = Field(..., description="稳定的统计键(改 label 不会拆断历史数据)")
    label: str = Field(..., description="按钮显示文案(可含 Unicode emoji)")

    @field_validator("key")
    @classmethod
    def _check_key(cls, value: str) -> str:
        key = value.strip()
        if not key:
            raise ValueError("reactions.key 不能为空")
        if not _REACTION_KEY_RE.fullmatch(key):
            raise ValueError(
                "reactions.key 只能由 ASCII 字母、数字、下划线、短横线组成,长度 1~32"
            )
        return key

    @field_validator("label")
    @classmethod
    def _check_label(cls, value: str) -> str:
        label = value.strip()
        if not 1 <= len(label) <= _MAX_REACTION_LABEL_LEN:
            raise ValueError(
                "reactions.label 去除首尾空白后长度必须在 "
                f"1~{_MAX_REACTION_LABEL_LEN} 之间"
            )
        return label


def _default_reactions() -> list[ReactionButtonConfig]:
    """默认的两个正向反馈按钮 —— 旧 3 字段 toml 缺省时自动拥有。"""
    return [
        ReactionButtonConfig(key="warm", label="💖 暖心"),
        ReactionButtonConfig(key="funny", label="😂 欢乐"),
    ]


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

    # 语义密度加权(打捞抽样权重)。全部带默认值,旧 toml 无缝兼容。
    weighting: WeightingConfig = Field(
        default_factory=WeightingConfig, description="语义密度加权配置"
    )

    # 打捞卡片上的正向反应按钮(纯统计采集阶段:只记录,不参与抽样权重)。
    # 空列表 = 关闭反应按钮(打捞卡片退回「认领 / 再捞一个 / 举报」三个按钮)。
    reactions: list[ReactionButtonConfig] = Field(
        default_factory=_default_reactions,
        description="打捞卡片上的正向反应按钮(最多 5 个,[] = 关闭)",
    )

    @field_validator("reactions")
    @classmethod
    def _check_reactions(
        cls, value: list[ReactionButtonConfig]
    ) -> list[ReactionButtonConfig]:
        """反应按钮整体校验:数量上界 + key 不重复。

        两者都 fail-loud:配错在上传 toml 时就被拒绝,而不是等到运行期才发现
        有两个按钮共用一个统计键(那会让统计口径静默错乱)。
        """
        if len(value) > _MAX_REACTIONS:
            raise ValueError(
                f"reactions 最多 {_MAX_REACTIONS} 个按钮,收到 {len(value)} 个"
            )
        seen: set[str] = set()
        for item in value:
            if item.key in seen:
                raise ValueError(f"reactions.key 不能重复:{item.key}")
            seen.add(item.key)
        return value
