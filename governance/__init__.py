"""跨功能通用自治与动态调控层。

按 `guild_id + scope` 隔离:漂流瓶用 scope="bottle",未来的许愿区用 scope="wish"。

**本包 `__init__` 刻意只再导出纯逻辑模块(config_models / policy)**:
`governance.policy` 硬性要求「不得 import discord」,而 `import governance.policy`
会先执行本文件 —— 一旦在这里把 notifier / activity / ledger 拉进来,
「policy 不依赖 discord」这条约束就被 import 图悄悄破坏了。
需要 activity / ledger / notifier 的调用方请显式 import 对应子模块。
"""

from .config_models import GovernanceConfig, NotificationConfig, PolicyConfig
from .policy import (
    ActivitySnapshot,
    AnomalyAlert,
    EffectivePolicy,
    UserGovernanceStatus,
    clamp,
    compute_effective_policy,
    compute_penalty_days,
    compute_user_report_quota,
    detect_anomalies,
    format_public_policy,
    format_user_status,
)

__all__ = [
    "ActivitySnapshot",
    "AnomalyAlert",
    "EffectivePolicy",
    "GovernanceConfig",
    "NotificationConfig",
    "PolicyConfig",
    "UserGovernanceStatus",
    "clamp",
    "compute_effective_policy",
    "compute_penalty_days",
    "compute_user_report_quota",
    "detect_anomalies",
    "format_public_policy",
    "format_user_status",
]
