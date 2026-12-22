"""统一策略公式引擎 + 异常判定 + 透明文案渲染。

**硬要求:本模块不得 import discord。** 全部是 dataclass + 纯数学函数,
100% 可单测(见 governance/test_governance.py,里面有一条守卫专门盯这条约束)。

公式全部是**无状态前馈 / 负反馈**计算:输入一个活跃度快照,输出一组当前生效的
数值。没有积分项、没有历史误差累积 —— 对抗环境下闭环控制器会被拉偏甚至震荡,
而这里的每个数字都能被用户当场验算。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .config_models import GovernanceConfig, PolicyConfig

# 文案里的时间统一按中国社区时区渲染(与活跃度日桶的 UTC+8 口径一致)。
_CN_TZ = timezone(timedelta(hours=8))


# ============= 输入 / 输出结构 =============

@dataclass(frozen=True)
class ActivitySnapshot:
    """公式引擎的输入:某个 scope 的活跃度快照 + 当前海况。"""

    pool_size: int                  # B: 当前海里 available 瓶子数
    active_users_window: int        # U: 窗口内去重活跃人数
    observed_days: int              # 窗口内实际观测跨度天数([1, activity_window_days])
    total_draws_window: int         # 窗口内总打捞次数
    total_releases_window: int      # 窗口内总发瓶次数
    total_reports_window: int       # 窗口内总举报次数
    total_dms_window: int           # 窗口内总私信次数(仅计数,不存内容)
    draws_today: int                # 今日(UTC+8)打捞次数
    releases_today: int             # 今日发瓶次数
    reports_today: int              # 今日举报次数
    dms_today: int                  # 今日私信次数

    @property
    def avg_daily_draws(self) -> float:
        return self.total_draws_window / max(self.observed_days, 1)

    @property
    def avg_daily_releases(self) -> float:
        return self.total_releases_window / max(self.observed_days, 1)

    @property
    def avg_daily_reports(self) -> float:
        return self.total_reports_window / max(self.observed_days, 1)

    @property
    def avg_daily_dms(self) -> float:
        return self.total_dms_window / max(self.observed_days, 1)

    @property
    def daily_exposure_lambda(self) -> float:
        """单瓶日均期望曝光次数 lambda = D / max(B, 1)。"""
        return self.avg_daily_draws / max(self.pool_size, 1)


@dataclass(frozen=True)
class EffectivePolicy:
    """公式引擎的输出:此刻真正生效的数值。"""

    report_threshold: int           # K: 触发自动下架与处罚的去重举报人数
    daily_release_limit: int        # Q_release: 每日发瓶上限
    max_active_released: int        # A_max: 单人同时在海活跃上限(新发 + 激活沉睡)
    daily_draw_limit: int           # Q_draw: 每日打捞(抽看)上限
    max_held_effective: int         # H_eff: 单人同时持有(认领)有效上限
    daily_report_base_quota: int    # Q_report_base: 每日基础举报额(未扣个人误报)
    daily_exposure_lambda: float    # lambda = D / max(B, 1)


@dataclass(frozen=True)
class UserGovernanceStatus:
    """单个成员当前的治理状态 + 今日额度占用。

    个人状态文案的**唯一数据源**:UI 层不要自己再算一遍额度。
    """

    user_id: str
    is_banned: bool = False
    ban_until: datetime | None = None
    ban_reason: str | None = None
    is_report_muted: bool = False
    report_mute_until: datetime | None = None
    report_mute_reason: str | None = None
    # 入服天数;None = 调用方没提供(不拦)
    member_days: int | None = None
    releases_today: int = 0
    active_released: int = 0
    draws_today: int = 0
    held_count: int = 0
    reports_today: int = 0
    false_report_count: int = 0
    violation_count: int = 0


@dataclass(frozen=True)
class AnomalyAlert:
    """宏观异常告警(纯数据,发送由 notifier 负责)。"""

    kind: str        # "report_spike" | "dm_spike"
    title: str
    detail: str
    current: int
    baseline: float
    threshold: float


# ============= 公式 =============

def clamp(value: int, lo: int, hi: int) -> int:
    """把 value 夹进 [lo, hi]。"""
    return max(lo, min(value, hi))


def compute_effective_policy(
    snapshot: ActivitySnapshot,
    policy: PolicyConfig,
    *,
    max_held_hard_cap: int,
) -> EffectivePolicy:
    """按设计文档 4.3 的 6 条公式算出当前生效数值。

    max_held_hard_cap 是业务自己的硬上限(漂流瓶的 max_held_per_user):
    H_eff 只能在 [1, 硬上限] 之间浮动,动态收紧不能突破管理员配的死线。
    """
    pool_size = max(snapshot.pool_size, 0)
    lam = snapshot.daily_exposure_lambda

    # 1) 举报下架阈值 K
    k_raw = round(policy.report_k0 + policy.report_alpha * math.log1p(lam))
    if snapshot.active_users_window > 0:
        k_cap = max(
            policy.report_k_min,
            math.floor(policy.report_active_user_ratio * snapshot.active_users_window),
        )
        k_candidate = min(k_raw, k_cap)
    else:
        k_candidate = policy.report_k_min
    report_threshold = clamp(int(k_candidate), policy.report_k_min, policy.report_k_max)

    # 2) 每日发瓶上限(负反馈递减:海越大,单人每天能扔的越少)
    r_raw = round(
        policy.release_daily_max
        - policy.release_decay * math.log1p(pool_size / policy.sea_scale_b0)
    )
    daily_release_limit = clamp(int(r_raw), policy.release_daily_min, policy.release_daily_max)

    # 3) 单人同时在海活跃上限
    a_raw = round(
        policy.active_released_max
        - policy.active_released_decay * math.log1p(pool_size / policy.sea_scale_b0)
    )
    max_active_released = clamp(
        int(a_raw), policy.active_released_min, policy.active_released_max
    )

    # 4) 每日打捞上限
    daily_draw_limit = clamp(
        math.ceil(policy.draw_sea_ratio * pool_size),
        policy.draw_daily_min,
        policy.draw_daily_max,
    )

    # 5) 单人同时持有有效上限
    max_held_effective = clamp(
        max(1, math.ceil(policy.held_sea_ratio * pool_size)),
        1,
        max_held_hard_cap,
    )

    # 6) 每日基础举报额
    daily_report_base_quota = clamp(
        math.ceil(policy.report_quota_sea_ratio * pool_size),
        policy.report_daily_min,
        policy.report_daily_max,
    )

    return EffectivePolicy(
        report_threshold=report_threshold,
        daily_release_limit=daily_release_limit,
        max_active_released=max_active_released,
        daily_draw_limit=daily_draw_limit,
        max_held_effective=max_held_effective,
        daily_report_base_quota=daily_report_base_quota,
        daily_exposure_lambda=lam,
    )


def compute_user_report_quota(
    base_quota: int, false_report_count: int, is_report_muted: bool
) -> int:
    """个人有效举报额(恶意误报反噬)。

    被暂停举报权时直接归零;否则从基础额里按近 rolling_window_days 天的误报次数扣减。
    """
    if is_report_muted:
        return 0
    return max(0, base_quota - false_report_count)


def compute_penalty_days(violation_count: int, cfg: GovernanceConfig) -> tuple[int, bool]:
    """阶梯禁言天数 + 是否需要升级告警。

    violation_count >= 1,**包含本次新触发的违规**。超出 penalty_days 长度时取最后一项。
    """
    idx = min(max(violation_count - 1, 0), len(cfg.penalty_days) - 1)
    days = cfg.penalty_days[idx]
    should_escalate = violation_count >= cfg.escalate_violation_count
    return days, should_escalate


def detect_anomalies(snapshot: ActivitySnapshot, cfg: PolicyConfig) -> list[AnomalyAlert]:
    """宏观异常激增检测(纯函数,无冷却 —— 冷却在 ledger 里管)。"""
    alerts: list[AnomalyAlert] = []

    report_threshold = max(1.0, snapshot.avg_daily_reports) * cfg.anomaly_spike_ratio
    if (
        snapshot.reports_today >= cfg.anomaly_min_reports
        and snapshot.reports_today >= report_threshold
    ):
        alerts.append(
            AnomalyAlert(
                kind="report_spike",
                title="举报量异常激增",
                detail=(
                    f"今日举报 {snapshot.reports_today} 次,窗口日均 "
                    f"{snapshot.avg_daily_reports:.1f} 次(阈值 "
                    f"{report_threshold:.1f})。"
                ),
                current=snapshot.reports_today,
                baseline=snapshot.avg_daily_reports,
                threshold=report_threshold,
            )
        )

    dm_threshold = max(1.0, snapshot.avg_daily_dms) * cfg.anomaly_spike_ratio
    if (
        snapshot.dms_today >= cfg.anomaly_min_dms
        and snapshot.dms_today >= dm_threshold
    ):
        alerts.append(
            AnomalyAlert(
                kind="dm_spike",
                title="私信量异常激增",
                detail=(
                    f"今日漂流瓶私信 {snapshot.dms_today} 条,窗口日均 "
                    f"{snapshot.avg_daily_dms:.1f} 条(阈值 {dm_threshold:.1f})。"
                    "bot 只统计数量,不存内容。"
                ),
                current=snapshot.dms_today,
                baseline=snapshot.avg_daily_dms,
                threshold=dm_threshold,
            )
        )

    return alerts


# ============= 透明文案 =============

def _fmt_dt(dt: datetime | None) -> str:
    """渲染成中国时区的精确时间戳(本模块不能 import discord,没有动态时间戳)。"""
    if dt is None:
        return "—"
    return dt.astimezone(_CN_TZ).strftime("%Y-%m-%d %H:%M(UTC+8)")


def _penalty_ladder_text(cfg: GovernanceConfig) -> str:
    steps = " → ".join(
        f"第 {i + 1} 次 {days} 天" for i, days in enumerate(cfg.penalty_days)
    )
    return f"{steps}(超出档位后按最后一档)"


def format_public_policy(
    snapshot: ActivitySnapshot,
    effective: EffectivePolicy,
    cfg: GovernanceConfig,
    *,
    max_held_hard_cap: int,
) -> str:
    """公开规则文案:海况 + 当前生效数值 + 阶梯罚则 + 申诉指引。

    规则不透明是这套系统要解决的核心问题之一 —— 用户必须能当场看到
    「现在到底是几个举报会下架」「我今天还能发几个」。
    """
    window = cfg.activity_window_days
    member_gate = (
        f"发瓶 / 举报需入服满 {cfg.min_member_days} 天"
        if cfg.min_member_days > 0
        else "发瓶 / 举报无入服天数门槛"
    )
    return "\n".join(
        [
            "【全局实时规则与海况】",
            f"🌊 海里现有 {snapshot.pool_size} 个瓶子 · 近 {window} 天活跃 "
            f"{snapshot.active_users_window} 人",
            f"🎣 窗口日均打捞 {snapshot.avg_daily_draws:.1f} 次 · "
            f"单瓶日均曝光 λ={effective.daily_exposure_lambda:.2f} 次",
            f"✉️ 近 {window} 天私信 {snapshot.total_dms_window} 条(只计数,不看内容)",
            "",
            "【当前生效数值】",
            f"🚩 举报下架:同一瓶子被 {effective.report_threshold} 个不同成员举报即自动下架",
            f"📮 每日发瓶上限:{effective.daily_release_limit} 个",
            f"🌊 单人同时在海上限:{effective.max_active_released} 个(新发 + 激活沉睡合计)",
            f"🎣 每日打捞上限:{effective.daily_draw_limit} 次",
            f"🤝 单人同时持有上限:{effective.max_held_effective} 个"
            f"(配置硬上限 {max_held_hard_cap})",
            f"🚩 每日基础举报额:{effective.daily_report_base_quota} 次"
            "(个人额度会因误报被扣减)",
            f"🕐 {member_gate}",
            f"⚖️ 阶梯功能禁言:{_penalty_ladder_text(cfg)}",
            "",
            "被功能禁言后,请通过本服务器既有的投诉渠道申诉;bot 不设独立申诉系统。",
        ]
    )


def format_user_status(
    status: UserGovernanceStatus,
    effective: EffectivePolicy,
    cfg: GovernanceConfig,
) -> str:
    """个人状态文案:当前状态 + 今日剩余额度 + 近 rolling_window_days 天记录。

    举报额度如果因为误报被扣减,**必须把算式明文写出来**,否则用户只会看到
    「额度变少了」却不知道为什么。
    """
    window = cfg.rolling_window_days

    if status.is_banned:
        state_line = (
            f"🚫 功能禁言中,解除时间 {_fmt_dt(status.ban_until)}\n"
            f"   原因:{status.ban_reason or '未填写'}\n"
            f"   申诉:请通过本服务器既有的投诉渠道提交。"
        )
    elif status.is_report_muted:
        state_line = (
            f"⚠️ 举报权暂停中,恢复时间 {_fmt_dt(status.report_mute_until)}\n"
            f"   原因:{status.report_mute_reason or '未填写'}"
        )
    else:
        state_line = "✅ 状态正常"

    if (
        cfg.min_member_days > 0
        and status.member_days is not None
        and status.member_days < cfg.min_member_days
    ):
        state_line += (
            f"\n⏳ 入服仅 {status.member_days} 天,发瓶 / 举报需满 "
            f"{cfg.min_member_days} 天。"
        )

    release_left = max(0, effective.daily_release_limit - status.releases_today)
    sea_left = max(0, effective.max_active_released - status.active_released)
    draw_left = max(0, effective.daily_draw_limit - status.draws_today)
    held_left = max(0, effective.max_held_effective - status.held_count)

    base_quota = effective.daily_report_base_quota
    personal_quota = compute_user_report_quota(
        base_quota, status.false_report_count, status.is_report_muted
    )
    report_left = max(0, personal_quota - status.reports_today)
    if status.false_report_count > 0:
        quota_text = (
            f"基础 {base_quota} - 近 {window} 天误报扣减 {status.false_report_count} "
            f"= 个人上限 {personal_quota},今日剩余 {report_left}"
        )
    else:
        quota_text = f"个人上限 {personal_quota},今日剩余 {report_left}"

    return "\n".join(
        [
            "【我的当前状态与剩余额度】",
            state_line,
            "",
            f"📮 今日发瓶:剩余 {release_left} / 上限 {effective.daily_release_limit}",
            f"🌊 同时在海:当前 {status.active_released} / 上限 {effective.max_active_released}"
            f"(还能再放 {sea_left})",
            f"🎣 今日打捞:剩余 {draw_left} / 上限 {effective.daily_draw_limit}",
            f"🤝 同时持有:当前 {status.held_count} / 上限 {effective.max_held_effective}"
            f"(还能再认领 {held_left})",
            f"🚩 今日举报:{quota_text}",
            "",
            f"📄 近 {window} 天有效违规 {status.violation_count} 次 · "
            f"误报 {status.false_report_count} 次",
        ]
    )
