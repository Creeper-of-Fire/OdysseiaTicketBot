"""自治层配置 schema(对应 per-guild toml 的 `[governance]` / `[notification]` 段)。

本模块**不 import discord**,纯 pydantic,漂流瓶(scope="bottle")与未来的
许愿区(scope="wish")共用同一份 schema。

两条设计原则:

1. **全部字段自带安全默认值**。线上只写了 3 个必填顶层字段的旧 toml 在重新
   上传之前也能无缝加载 —— 缺 `[governance]` / `[notification]` 段不报错,
   不会因为一次功能升级把整个服务器的功能打瘫。
2. **边界错误在配置加载阶段 fail-loud**(pydantic ValidationError)。像
   `report_k_min = 1` 这种能被单人恶意利用的错配,必须在加载时炸掉,
   而不是等运行期真的有人被 1 票封禁才发现。
"""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator, model_validator


class PolicyConfig(BaseModel):
    """动态调控公式参数(对应 toml 的 `[governance.policy]`)。

    所有公式都在 governance/policy.py 里无状态计算,这里只管「参数合法」。
    """

    # 1) 举报下架动态阈值 K = clamp(min(round(k0 + alpha*ln(1+lambda)), cap_by_U), k_min, k_max)
    report_k0: float = 1.0
    report_alpha: float = Field(default=1.2, ge=0.0)
    report_active_user_ratio: float = Field(default=0.25, ge=0.0)
    # 硬约束 >= 2:防止「1 人一票」就能把别人封掉。
    report_k_min: int = Field(default=2, ge=2, description="举报下架阈值下界,硬约束 >= 2")
    report_k_max: int = Field(default=5, ge=2, description="举报下架阈值上界")

    # 2) 每日发瓶上限 Q_release = clamp(round(r_max - delta*ln(1+B/b0)), r_min, r_max)
    release_daily_min: int = Field(default=1, ge=1)
    release_daily_max: int = Field(default=3, ge=1)
    release_decay: float = Field(default=1.2, ge=0.0)
    sea_scale_b0: float = Field(default=20.0, gt=0.0, description="海里基准规模 B0,必须 > 0")

    # 3) 单人同时在海活跃上限 A_max = clamp(round(a_max - a_decay*ln(1+B/b0)), a_min, a_max)
    active_released_min: int = Field(default=2, ge=1)
    active_released_max: int = Field(default=5, ge=1)
    active_released_decay: float = Field(default=1.5, ge=0.0)

    # 4) 每日打捞上限 Q_draw = clamp(ceil(draw_ratio*B), draw_min, draw_max)
    draw_daily_min: int = Field(default=3, ge=1)
    draw_daily_max: int = Field(default=15, ge=1)
    draw_sea_ratio: float = Field(default=0.5, ge=0.0)

    # 5) 单人同时持有有效上限 H_eff = clamp(max(1, ceil(held_sea_ratio*B)), 1, max_held_per_user)
    held_sea_ratio: float = Field(default=0.25, ge=0.0)

    # 6) 每日基础举报额 Q_report_base = clamp(ceil(report_quota_sea_ratio*B), q_min, q_max)
    report_daily_min: int = Field(default=2, ge=1)
    report_daily_max: int = Field(default=5, ge=1)
    report_quota_sea_ratio: float = Field(default=0.2, ge=0.0)

    # 7) 宏观异常激增检测(相对窗口日均值)
    anomaly_spike_ratio: float = Field(default=3.0, gt=0.0)
    anomaly_min_reports: int = Field(default=5, ge=1)
    anomaly_min_dms: int = Field(default=20, ge=1)
    alert_cooldown_minutes: int = Field(default=120, ge=1)

    @model_validator(mode="after")
    def _check_min_max_pairs(self) -> "PolicyConfig":
        """min / max 必须成对自洽,否则 clamp(值, min, max) 会算出荒谬结果。"""
        pairs = (
            ("report_k_min", "report_k_max"),
            ("release_daily_min", "release_daily_max"),
            ("active_released_min", "active_released_max"),
            ("draw_daily_min", "draw_daily_max"),
            ("report_daily_min", "report_daily_max"),
        )
        for lo_name, hi_name in pairs:
            lo = getattr(self, lo_name)
            hi = getattr(self, hi_name)
            if lo > hi:
                raise ValueError(f"{lo_name}={lo} 不能大于 {hi_name}={hi}")
        return self


class GovernanceConfig(BaseModel):
    """治理总配置(对应 toml 的 `[governance]`)。"""

    # 风纪委员身份组 ID(中层管理);顶层 bot 管理员自动享有同等权限。
    moderator_role_ids: list[int] = Field(default_factory=list)
    # 发瓶与举报的最低入服天数门槛,0 = 关闭。
    min_member_days: int = Field(default=0, ge=0)
    # 活跃度统计滑动窗口(天)。
    activity_window_days: int = Field(default=7, ge=1, le=30)
    # 违规累计与案卷(含举报人 ID)留档滚动窗口(天)。
    rolling_window_days: int = Field(default=30, ge=7, le=365)
    # 阶梯功能禁言天数:按滚动窗口内有效违规次数递增,超出长度取最后一项。
    penalty_days: list[int] = Field(default_factory=lambda: [1, 3, 7, 30])
    # 有效违规达到此次数 → 异常告警 @风纪委员。
    escalate_violation_count: int = Field(default=3, ge=1)
    # 举报人近 rolling_window_days 天内参与「误判翻案」达到此次数 → 自动暂停举报权。
    false_report_mute_threshold: int = Field(default=2, ge=1)
    false_report_mute_days: int = Field(default=7, ge=1)

    policy: PolicyConfig = Field(default_factory=PolicyConfig)

    @field_validator("penalty_days")
    @classmethod
    def _penalty_days_must_be_non_empty_positive(cls, value: list[int]) -> list[int]:
        """空列表会让 compute_penalty_days 在 idx=-1 时炸在运行期;0 天等于不罚。"""
        if not value:
            raise ValueError("penalty_days 不能为空列表(至少要有一档禁言天数)")
        bad = [days for days in value if days < 1]
        if bad:
            raise ValueError(f"penalty_days 每一项都必须 >= 1,收到非法项 {bad}")
        return value


class NotificationConfig(BaseModel):
    """通知目标(对应 toml 的 `[notification]`)。

    三个 ID 都是「0 = 只写运行日志」。目标可以是普通文字频道 / 子区 / 论坛帖子,
    解析逻辑在 governance/notifier.py,**绝不限死 discord.TextChannel**。
    """

    alert_channel_id: int = Field(default=0, ge=0, description="异常告警目标,0 = 仅日志")
    audit_channel_id: int = Field(default=0, ge=0, description="常规静默留档目标,0 = 仅日志")
    mention_role_id: int = Field(default=0, ge=0, description="异常告警时 @ 的风纪身份组,0 = 不 @")
