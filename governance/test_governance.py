"""governance 通用自治层的 unittest(标准库,不需要 pytest)。

跑法(仓库根目录):`python -m unittest governance/test_governance.py -v`

覆盖设计文档第 8 节第 1 项的全部要求:
公式单调性与夹紧 / report_k_min < 2 fail-loud / observed_days 冷启动不稀释 /
7 天滚动清理 / 误报扣减与自动举报冷却 / 阶梯封禁与 escalate /
案卷到期清理与误判撤销 / 宏观异常与冷却 / resolve_messageable 全频道类型 /
文案含完整核心数字与误报扣减明文。
"""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import discord
from pydantic import ValidationError

from governance import config_models, policy
from governance.activity import (
    KIND_DM,
    KIND_DRAW,
    KIND_RELEASE,
    KIND_REPORT,
    ActivityDataManager,
)
from governance.config_models import GovernanceConfig, NotificationConfig, PolicyConfig
from governance.ledger import (
    LedgerDataManager,
    ReportRecord,
    ScopeLedger,
    BanRecord,
)
from governance.notifier import resolve_messageable, send_alert, send_audit
from governance.policy import (
    ActivitySnapshot,
    UserGovernanceStatus,
    clamp,
    compute_effective_policy,
    compute_penalty_days,
    compute_user_report_quota,
    detect_anomalies,
    format_public_policy,
    format_user_status,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
UTC = timezone.utc

# 只匹配真正的 import 语句(docstring 里提到模块名不算)。
_DISCORD_IMPORT_RE = re.compile(r"^\s*(?:import\s+discord\b|from\s+discord\b)", re.MULTILINE)
_SUBMODULE_IMPORT_RE = re.compile(
    r"^\s*from\s+\.(?:notifier|activity|ledger)\b", re.MULTILINE
)


def _snapshot(**overrides) -> ActivitySnapshot:
    base = dict(
        pool_size=10,
        active_users_window=8,
        observed_days=7,
        total_draws_window=70,
        total_releases_window=20,
        total_reports_window=3,
        total_dms_window=50,
        draws_today=5,
        releases_today=1,
        reports_today=0,
        dms_today=2,
    )
    base.update(overrides)
    return ActivitySnapshot(**base)


# ==================================================================
# 一、公式:单调性 + 上下界夹紧
# ==================================================================

class TestEffectivePolicy(unittest.TestCase):
    """冷 / 常 / 热三种海况下,6 个公式都必须落在配置夹紧区间内。"""

    def setUp(self):
        self.policy = PolicyConfig()
        self.hard_cap = 3

    def _eff(self, snap: ActivitySnapshot):
        return compute_effective_policy(snap, self.policy, max_held_hard_cap=self.hard_cap)

    def test_cold_start_uses_most_generous_bounds(self):
        """冷启动:海里没瓶子、没人活跃 —— 阈值取下界,发瓶 / 在海取上界。"""
        eff = self._eff(
            _snapshot(
                pool_size=0, active_users_window=0, observed_days=1,
                total_draws_window=0, total_releases_window=0,
                total_reports_window=0, total_dms_window=0,
            )
        )
        self.assertEqual(eff.report_threshold, self.policy.report_k_min)
        self.assertEqual(eff.daily_release_limit, self.policy.release_daily_max)
        self.assertEqual(eff.max_active_released, self.policy.active_released_max)
        self.assertEqual(eff.daily_draw_limit, self.policy.draw_daily_min)
        self.assertEqual(eff.max_held_effective, 1)
        self.assertEqual(eff.daily_report_base_quota, self.policy.report_daily_min)
        self.assertEqual(eff.daily_exposure_lambda, 0.0)

    def test_normal_sea(self):
        """常温海况:B=10、D=10/天、U=8。"""
        eff = self._eff(_snapshot())
        self.assertEqual(eff.daily_exposure_lambda, 1.0)
        self.assertGreaterEqual(eff.report_threshold, self.policy.report_k_min)
        self.assertLessEqual(eff.report_threshold, self.policy.report_k_max)
        self.assertEqual(eff.daily_draw_limit, 5)          # ceil(0.5 * 10)
        self.assertEqual(eff.max_held_effective, 3)        # ceil(0.25*10)=3,再夹到硬上限 3
        self.assertEqual(eff.daily_report_base_quota, 2)   # ceil(0.2*10)=2

    def test_hot_sea_shrinks_per_user_limits(self):
        """热海况:海越大,单人每日发瓶 / 在海上限越小,打捞与持有顶到上界。"""
        eff = self._eff(
            _snapshot(
                pool_size=200, active_users_window=100, observed_days=7,
                total_draws_window=700,
            )
        )
        self.assertEqual(eff.daily_release_limit, self.policy.release_daily_min)
        self.assertEqual(eff.max_active_released, self.policy.active_released_min)
        self.assertEqual(eff.daily_draw_limit, self.policy.draw_daily_max)
        self.assertEqual(eff.max_held_effective, self.hard_cap)
        self.assertEqual(eff.daily_report_base_quota, self.policy.report_daily_max)

    def test_release_and_active_limits_are_monotone_non_increasing(self):
        """B 增大时 Q_release / A_max 只能持平或下降(负反馈,不能反弹)。"""
        prev_release = prev_active = None
        for pool_size in range(0, 400, 7):
            eff = self._eff(_snapshot(pool_size=pool_size))
            if prev_release is not None:
                self.assertLessEqual(eff.daily_release_limit, prev_release)
                self.assertLessEqual(eff.max_active_released, prev_active)
            prev_release, prev_active = eff.daily_release_limit, eff.max_active_released

    def test_report_threshold_is_monotone_in_exposure(self):
        """曝光 lambda 越高,举报阈值 K 只能持平或上升。"""
        prev = None
        for draws in range(0, 5000, 50):
            eff = self._eff(
                _snapshot(pool_size=10, active_users_window=100, total_draws_window=draws)
            )
            if prev is not None:
                self.assertGreaterEqual(eff.report_threshold, prev)
            prev = eff.report_threshold

    def test_report_threshold_capped_by_active_users(self):
        """活跃人数少时 K 被 beta*U 压到下界;人多时才放开到 k_max。"""
        hot_exposure = dict(pool_size=1, observed_days=1, total_draws_window=1000)
        few = self._eff(_snapshot(active_users_window=4, **hot_exposure))
        many = self._eff(_snapshot(active_users_window=100, **hot_exposure))
        self.assertEqual(few.report_threshold, self.policy.report_k_min)
        self.assertEqual(many.report_threshold, self.policy.report_k_max)

    def test_all_outputs_stay_inside_configured_bounds(self):
        """扫一遍极端输入,任何输出都不许越出 [min, max] / [1, 硬上限]。"""
        for pool_size in (0, 1, 3, 20, 77, 1000):
            for users in (0, 1, 5, 50, 500):
                for draws in (0, 1, 999, 100000):
                    eff = self._eff(
                        _snapshot(
                            pool_size=pool_size, active_users_window=users,
                            total_draws_window=draws, observed_days=7,
                        )
                    )
                    self.assertTrue(
                        self.policy.report_k_min <= eff.report_threshold <= self.policy.report_k_max
                    )
                    self.assertTrue(
                        self.policy.release_daily_min
                        <= eff.daily_release_limit
                        <= self.policy.release_daily_max
                    )
                    self.assertTrue(
                        self.policy.active_released_min
                        <= eff.max_active_released
                        <= self.policy.active_released_max
                    )
                    self.assertTrue(
                        self.policy.draw_daily_min <= eff.daily_draw_limit <= self.policy.draw_daily_max
                    )
                    self.assertTrue(1 <= eff.max_held_effective <= self.hard_cap)
                    self.assertTrue(
                        self.policy.report_daily_min
                        <= eff.daily_report_base_quota
                        <= self.policy.report_daily_max
                    )

    def test_clamp_helper(self):
        self.assertEqual(clamp(5, 2, 4), 4)
        self.assertEqual(clamp(1, 2, 4), 2)
        self.assertEqual(clamp(3, 2, 4), 3)


# ==================================================================
# 二、配置校验:边界错误必须 fail-loud
# ==================================================================

class TestConfigValidation(unittest.TestCase):
    def test_report_k_min_below_two_rejected(self):
        """report_k_min < 2 会让单个恶意账号一票封人,必须加载期就炸。"""
        with self.assertRaises(ValidationError):
            PolicyConfig(report_k_min=1)

    def test_min_greater_than_max_rejected(self):
        for kwargs in (
            {"report_k_min": 4, "report_k_max": 3},
            {"release_daily_min": 5, "release_daily_max": 3},
            {"active_released_min": 9, "active_released_max": 5},
            {"draw_daily_min": 20, "draw_daily_max": 15},
            {"report_daily_min": 6, "report_daily_max": 5},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValidationError):
                    PolicyConfig(**kwargs)

    def test_daily_minimums_must_be_at_least_one(self):
        for kwargs in (
            {"release_daily_min": 0},
            {"active_released_min": 0},
            {"draw_daily_min": 0},
            {"report_daily_min": 0},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValidationError):
                    PolicyConfig(**kwargs)

    def test_sea_scale_b0_must_be_positive(self):
        with self.assertRaises(ValidationError):
            PolicyConfig(sea_scale_b0=0.0)
        with self.assertRaises(ValidationError):
            PolicyConfig(sea_scale_b0=-1.0)

    def test_penalty_days_must_be_non_empty_positive(self):
        with self.assertRaises(ValidationError):
            GovernanceConfig(penalty_days=[])
        with self.assertRaises(ValidationError):
            GovernanceConfig(penalty_days=[1, 0, 3])
        with self.assertRaises(ValidationError):
            GovernanceConfig(penalty_days=[-2])

    def test_window_bounds(self):
        with self.assertRaises(ValidationError):
            GovernanceConfig(activity_window_days=0)
        with self.assertRaises(ValidationError):
            GovernanceConfig(activity_window_days=31)
        with self.assertRaises(ValidationError):
            GovernanceConfig(rolling_window_days=6)
        with self.assertRaises(ValidationError):
            GovernanceConfig(rolling_window_days=366)

    def test_defaults_are_safe(self):
        cfg = GovernanceConfig()
        self.assertGreaterEqual(cfg.policy.report_k_min, 2)
        self.assertEqual(cfg.penalty_days, [1, 3, 7, 30])
        self.assertEqual(cfg.moderator_role_ids, [])
        self.assertEqual(cfg.min_member_days, 0)
        notif = NotificationConfig()
        self.assertEqual(notif.alert_channel_id, 0)
        self.assertEqual(notif.audit_channel_id, 0)
        self.assertEqual(notif.mention_role_id, 0)


# ==================================================================
# 三、个人额度 / 阶梯罚则 / 异常判定 / 文案
# ==================================================================

class TestQuotaAndPenalty(unittest.TestCase):
    def test_false_reports_deduct_personal_quota(self):
        self.assertEqual(compute_user_report_quota(5, 0, False), 5)
        self.assertEqual(compute_user_report_quota(5, 2, False), 3)
        self.assertEqual(compute_user_report_quota(2, 9, False), 0)

    def test_report_mute_zeroes_quota(self):
        self.assertEqual(compute_user_report_quota(5, 0, True), 0)

    def test_penalty_ladder_and_escalation(self):
        cfg = GovernanceConfig()  # [1, 3, 7, 30], escalate=3
        self.assertEqual(compute_penalty_days(1, cfg), (1, False))
        self.assertEqual(compute_penalty_days(2, cfg), (3, False))
        self.assertEqual(compute_penalty_days(3, cfg), (7, True))
        self.assertEqual(compute_penalty_days(4, cfg), (30, True))
        # 超出档位长度取最后一项
        self.assertEqual(compute_penalty_days(99, cfg), (30, True))

    def test_penalty_days_handles_zero_or_negative_count(self):
        cfg = GovernanceConfig()
        self.assertEqual(compute_penalty_days(0, cfg), (1, False))


class TestAnomalyDetection(unittest.TestCase):
    def test_report_spike_detected(self):
        alerts = detect_anomalies(
            _snapshot(reports_today=12, total_reports_window=7, observed_days=7),
            PolicyConfig(),
        )
        kinds = {a.kind for a in alerts}
        self.assertIn("report_spike", kinds)

    def test_dm_spike_detected(self):
        alerts = detect_anomalies(
            _snapshot(dms_today=60, total_dms_window=7, observed_days=7),
            PolicyConfig(),
        )
        self.assertIn("dm_spike", {a.kind for a in alerts})

    def test_no_alert_below_absolute_minimum(self):
        """冷启动没历史均值时,不能因为「今天 3 条 > 0 均值」就报激增。"""
        alerts = detect_anomalies(
            _snapshot(reports_today=3, dms_today=5, total_reports_window=0, total_dms_window=0),
            PolicyConfig(),
        )
        self.assertEqual(alerts, [])

    def test_no_alert_when_today_is_normal(self):
        alerts = detect_anomalies(
            _snapshot(reports_today=6, total_reports_window=70, observed_days=7),
            PolicyConfig(),
        )
        self.assertEqual(alerts, [])


class TestTransparentText(unittest.TestCase):
    def setUp(self):
        self.cfg = GovernanceConfig()
        self.snap = _snapshot()
        self.eff = compute_effective_policy(
            self.snap, self.cfg.policy, max_held_hard_cap=3
        )

    def test_public_policy_contains_core_numbers(self):
        text = format_public_policy(
            self.snap, self.eff, self.cfg, max_held_hard_cap=3
        )
        for needle in (
            str(self.snap.pool_size),
            str(self.snap.active_users_window),
            f"{self.eff.report_threshold} 个不同成员",
            f"每日发瓶上限:{self.eff.daily_release_limit}",
            f"每日打捞上限:{self.eff.daily_draw_limit}",
            f"单人同时持有上限:{self.eff.max_held_effective}",
            f"每日基础举报额:{self.eff.daily_report_base_quota}",
            "申诉",
        ):
            self.assertIn(needle, text)

    def test_user_status_shows_false_report_deduction_explicitly(self):
        status = UserGovernanceStatus(
            user_id="u1",
            releases_today=1,
            active_released=2,
            draws_today=1,
            held_count=1,
            reports_today=0,
            false_report_count=2,
            violation_count=1,
        )
        text = format_user_status(status, self.eff, self.cfg)
        base = self.eff.daily_report_base_quota
        self.assertIn(
            f"基础 {base} - 近 {self.cfg.rolling_window_days} 天误报扣减 2 = 个人上限 "
            f"{max(0, base - 2)}",
            text,
        )
        self.assertIn("今日发瓶:剩余", text)
        self.assertIn("同时在海:当前 2", text)
        self.assertIn("今日打捞:剩余", text)
        self.assertIn("同时持有:当前 1", text)

    def test_user_status_shows_ban_and_mute(self):
        now = datetime.now(UTC)
        banned = UserGovernanceStatus(
            user_id="u1",
            is_banned=True,
            ban_until=now + timedelta(days=1),
            ban_reason="辱骂",
        )
        text = format_user_status(banned, self.eff, self.cfg)
        self.assertIn("功能禁言中", text)
        self.assertIn("辱骂", text)
        self.assertIn("投诉渠道", text)

        muted = UserGovernanceStatus(
            user_id="u1",
            is_report_muted=True,
            report_mute_until=now + timedelta(days=7),
            report_mute_reason="误报",
        )
        self.assertIn("举报权暂停中", format_user_status(muted, self.eff, self.cfg))

    def test_user_status_mentions_member_days_gate(self):
        cfg = GovernanceConfig(min_member_days=7)
        status = UserGovernanceStatus(user_id="u1", member_days=2)
        text = format_user_status(status, self.eff, cfg)
        self.assertIn("入服仅 2 天", text)


class TestPolicyHasNoDiscordDependency(unittest.TestCase):
    """设计文档硬要求:policy / config_models 不得 import discord。"""

    def test_source_has_no_discord_import(self):
        """只认真正的 import 语句 —— docstring 里写「不得 import discord」不算。"""
        for module in (policy, config_models):
            src = Path(module.__file__).read_text(encoding="utf-8")
            self.assertIsNone(
                _DISCORD_IMPORT_RE.search(src),
                f"{module.__name__} 不许 import discord",
            )

    def test_package_init_does_not_pull_discord(self):
        """__init__ 一旦 import notifier / activity / ledger,policy 就被间接拖上 discord。"""
        src = (REPO_ROOT / "governance" / "__init__.py").read_text(encoding="utf-8")
        self.assertIsNone(_SUBMODULE_IMPORT_RE.search(src))

    def test_fresh_interpreter_import_does_not_load_discord(self):
        code = "import sys, governance.policy; assert 'discord' not in sys.modules, 'discord 被拉进来了'"
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)


# ==================================================================
# 四、活跃度:UTC+8 日桶 / 冷启动 / 滚动清理
# ==================================================================

class _TempManagerMixin:
    """临时目录 + 后台节流落盘任务的优雅收尾。"""

    def _init_tmp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._managers: list = []

    def _track(self, manager):
        self._managers.append(manager)
        return manager

    async def asyncTearDown(self):
        for manager in self._managers:
            task = getattr(manager, "_save_task", None)
            if task is None or task.done():
                continue
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass


class TestActivityManager(_TempManagerMixin, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._init_tmp()
        self.manager = self._track(ActivityDataManager(data_dir=self._tmp.name))
        self.now = datetime(2026, 12, 23, 4, 0, tzinfo=UTC)  # UTC+8 = 12-23 12:00

    async def test_day_bucket_uses_utc_plus_8(self):
        """UTC 16:30 已经是北京时间次日 00:30 —— 今日额度必须按 UTC+8 重置。"""
        await self.manager.record(
            guild_id=1, scope="bottle", user_id="u1", kind=KIND_DRAW,
            now=datetime(2026, 12, 23, 16, 30, tzinfo=UTC),
        )
        days = self.manager.data["1"].scopes["bottle"].days
        self.assertIn("2026-12-24", days)
        self.assertNotIn("2026-12-23", days)

    async def test_rolling_window_prunes_old_buckets_on_write(self):
        old = self.now - timedelta(days=10)
        await self.manager.record(
            guild_id=1, scope="bottle", user_id="u1", kind=KIND_DRAW, now=old,
        )
        self.assertEqual(len(self.manager.data["1"].scopes["bottle"].days), 1)
        await self.manager.record(
            guild_id=1, scope="bottle", user_id="u1", kind=KIND_DRAW, now=self.now,
        )
        days = self.manager.data["1"].scopes["bottle"].days
        self.assertEqual(list(days), ["2026-12-23"])

    async def test_rolling_window_prunes_old_buckets_on_read(self):
        await self.manager.record(
            guild_id=1, scope="bottle", user_id="u1", kind=KIND_DRAW,
            now=self.now - timedelta(days=10),
        )
        snap = await self.manager.snapshot(
            guild_id=1, scope="bottle", pool_size=3, now=self.now,
        )
        self.assertEqual(snap.total_draws_window, 0)
        self.assertEqual(self.manager.data["1"].scopes["bottle"].days, {})

    async def test_file_never_holds_more_than_window_days(self):
        """按时间顺序写入 12 天的事件:最后一次对账之后,文件里最多只剩 7 天。"""
        for offset in reversed(range(0, 12)):
            await self.manager.record(
                guild_id=1, scope="bottle", user_id="u1", kind=KIND_RELEASE,
                now=self.now - timedelta(days=offset),
            )
        await self.manager.snapshot(guild_id=1, scope="bottle", pool_size=0, now=self.now)
        await self.manager.force_save()
        raw = json.loads(Path(self.manager.file_path).read_text(encoding="utf-8"))
        days = raw["1"]["scopes"]["bottle"]["days"]
        self.assertEqual(len(days), 7)
        self.assertIn("2026-12-23", days)
        self.assertNotIn("2026-12-16", days)

    async def test_cold_start_observed_days_does_not_dilute_average(self):
        """只有 1 天数据时 observed_days 必须是 1,否则日均被稀释成 1/7。"""
        await self.manager.record(
            guild_id=1, scope="bottle", user_id="u1", kind=KIND_DRAW, now=self.now,
        )
        snap = await self.manager.snapshot(
            guild_id=1, scope="bottle", pool_size=5, now=self.now,
        )
        self.assertEqual(snap.observed_days, 1)
        self.assertEqual(snap.avg_daily_draws, 1.0)

    async def test_observed_days_reflects_real_span(self):
        for offset in (4, 0):
            await self.manager.record(
                guild_id=1, scope="bottle", user_id="u1", kind=KIND_DRAW,
                now=self.now - timedelta(days=offset),
            )
        snap = await self.manager.snapshot(
            guild_id=1, scope="bottle", pool_size=5, now=self.now,
        )
        self.assertEqual(snap.observed_days, 5)

    async def test_snapshot_aggregates_and_dedupes_active_users(self):
        await self.manager.record(
            guild_id=1, scope="bottle", user_id="u1", kind=KIND_DRAW, now=self.now,
        )
        await self.manager.record(
            guild_id=1, scope="bottle", user_id="u1", kind=KIND_RELEASE, now=self.now,
        )
        await self.manager.record(
            guild_id=1, scope="bottle", user_id="u2", kind=KIND_REPORT, now=self.now,
        )
        await self.manager.record(
            guild_id=1, scope="bottle", user_id="u2", kind=KIND_DM, now=self.now,
        )
        snap = await self.manager.snapshot(
            guild_id=1, scope="bottle", pool_size=4, now=self.now,
        )
        self.assertEqual(snap.active_users_window, 2)
        self.assertEqual(snap.total_draws_window, 1)
        self.assertEqual(snap.total_releases_window, 1)
        self.assertEqual(snap.total_reports_window, 1)
        self.assertEqual(snap.total_dms_window, 1)
        self.assertEqual(snap.draws_today, 1)
        self.assertEqual(snap.dms_today, 1)

    async def test_scopes_are_isolated(self):
        await self.manager.record(
            guild_id=1, scope="bottle", user_id="u1", kind=KIND_DRAW, now=self.now,
        )
        await self.manager.record(
            guild_id=1, scope="wish", user_id="u1", kind=KIND_DRAW, now=self.now,
        )
        bottle = await self.manager.snapshot(
            guild_id=1, scope="bottle", pool_size=0, now=self.now,
        )
        wish = await self.manager.snapshot(
            guild_id=1, scope="wish", pool_size=0, now=self.now,
        )
        self.assertEqual(bottle.total_draws_window, 1)
        self.assertEqual(wish.total_draws_window, 1)
        await self.manager.record(
            guild_id=1, scope="wish", user_id="u1", kind=KIND_DRAW, now=self.now,
        )
        bottle = await self.manager.snapshot(
            guild_id=1, scope="bottle", pool_size=0, now=self.now,
        )
        self.assertEqual(bottle.total_draws_window, 1)

    async def test_user_today_counts(self):
        await self.manager.record(
            guild_id=1, scope="bottle", user_id="u1", kind=KIND_DRAW, now=self.now,
        )
        await self.manager.record(
            guild_id=1, scope="bottle", user_id="u1", kind=KIND_DRAW, now=self.now,
        )
        await self.manager.record(
            guild_id=1, scope="bottle", user_id="u2", kind=KIND_DRAW, now=self.now,
        )
        counts = await self.manager.user_today_counts(
            guild_id=1, scope="bottle", user_id="u1", now=self.now,
        )
        self.assertEqual(counts, {"draws": 2, "releases": 0, "reports": 0})

    async def test_unknown_kind_rejected(self):
        with self.assertRaises(ValueError):
            await self.manager.record(
                guild_id=1, scope="bottle", user_id="u1", kind="nope", now=self.now,
            )


# ==================================================================
# 五、账本:过期对账 / 案卷 / 误判撤销 / 误报反噬 / 告警冷却
# ==================================================================

class TestLedger(_TempManagerMixin, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._init_tmp()
        self.ledger = self._track(LedgerDataManager(data_dir=self._tmp.name))
        self.now = datetime(2026, 12, 23, 4, 0, tzinfo=UTC)

    async def _add_case(self, *, author_id="author", reporters=("r1", "r2"), now=None):
        now = now or self.now
        return await self.ledger.add_case(
            1, "bottle",
            target_id="bottle-1",
            author_id=author_id,
            title="标题",
            content="原文快照",
            reporters=[
                ReportRecord(reporter_id=rid, reason="辱骂", reported_at=now)
                for rid in reporters
            ],
            threshold_k=2,
            penalty_days=1,
            ban_until=now + timedelta(days=1),
            now=now,
        )

    async def test_ban_is_pruned_after_expiry(self):
        await self.ledger.set_ban(
            1, "bottle", user_id="u1",
            until=self.now + timedelta(days=1), reason="辱骂", now=self.now,
        )
        self.assertIsNotNone(
            await self.ledger.get_ban(1, "bottle", "u1", now=self.now)
        )
        self.assertIsNone(
            await self.ledger.get_ban(1, "bottle", "u1", now=self.now + timedelta(days=2))
        )

    async def test_report_mute_is_pruned_after_expiry(self):
        await self.ledger.set_report_mute(
            1, "bottle", user_id="u1",
            until=self.now + timedelta(days=7), reason="误报", now=self.now,
        )
        self.assertIsNotNone(
            await self.ledger.get_report_mute(1, "bottle", "u1", now=self.now)
        )
        self.assertIsNone(
            await self.ledger.get_report_mute(
                1, "bottle", "u1", now=self.now + timedelta(days=8)
            )
        )

    async def test_expired_case_is_pruned_and_reporters_dropped(self):
        """案卷到期后自动消失 —— 举报人 ID 的临时留档随之撤销。"""
        old = self.now - timedelta(days=60)
        await self._add_case(now=old)
        self.assertEqual(len(await self.ledger.list_cases(1, "bottle", now=old)), 1)
        self.assertEqual(await self.ledger.list_cases(1, "bottle", now=self.now), [])

    async def test_retention_covers_long_bans(self):
        """retention_until 至少覆盖到封禁到期 + 7 天,长封禁的案卷不会提前蒸发。"""
        now = self.now
        case = await self.ledger.add_case(
            1, "bottle",
            target_id="b", author_id="author", title="t", content="c",
            reporters=[], threshold_k=2, penalty_days=300,
            ban_until=now + timedelta(days=300), now=now,
        )
        self.assertGreaterEqual(case.retention_until, now + timedelta(days=307))

    async def test_revoke_false_positive_clears_stain_and_counts_reporters(self):
        case = await self._add_case()
        await self.ledger.set_ban(
            1, "bottle", user_id="author",
            until=self.now + timedelta(days=1), reason="辱骂", case_id=case.case_id,
            now=self.now,
        )
        self.assertEqual(
            self.ledger.count_active_violations(
                1, "bottle", "author", now=self.now, window_days=30
            ),
            1,
        )

        outcome = await self.ledger.revoke_case(
            1, "bottle", case_id=case.case_id, actor_id="mod",
            as_false_positive=True, now=self.now,
        )
        self.assertIsNotNone(outcome)
        self.assertTrue(outcome.case.revoked)
        self.assertTrue(outcome.case.revoked_as_false_positive)
        self.assertIsNotNone(outcome.lifted_ban)
        self.assertIsNone(await self.ledger.get_ban(1, "bottle", "author", now=self.now))
        self.assertEqual(
            self.ledger.count_active_violations(
                1, "bottle", "author", now=self.now, window_days=30
            ),
            0,
        )
        for rid in ("r1", "r2"):
            self.assertEqual(
                self.ledger.count_false_reports(
                    1, "bottle", rid, now=self.now, window_days=30
                ),
                1,
            )

    async def test_revoke_without_false_positive_does_not_count_reporters(self):
        case = await self._add_case()
        await self.ledger.revoke_case(
            1, "bottle", case_id=case.case_id, actor_id="mod",
            as_false_positive=False, now=self.now,
        )
        self.assertEqual(
            self.ledger.count_false_reports(
                1, "bottle", "r1", now=self.now, window_days=30
            ),
            0,
        )

    async def test_revoke_unknown_case_returns_none(self):
        self.assertIsNone(
            await self.ledger.revoke_case(
                1, "bottle", case_id="nope", actor_id="mod",
                as_false_positive=True, now=self.now,
            )
        )

    async def test_false_report_escalation_mutes_reporter_at_threshold(self):
        """误报达阈值 → 自动暂停举报权;未达阈值不动。"""
        first = await self._add_case(reporters=("r1",))
        await self.ledger.revoke_case(
            1, "bottle", case_id=first.case_id, actor_id="mod",
            as_false_positive=True, now=self.now,
        )
        muted = await self.ledger.escalate_false_reporters(
            1, "bottle", reporter_ids=["r1"], threshold=2, mute_days=7, now=self.now,
        )
        self.assertEqual(muted, [])

        second = await self._add_case(reporters=("r1",), now=self.now + timedelta(days=1))
        await self.ledger.revoke_case(
            1, "bottle", case_id=second.case_id, actor_id="mod",
            as_false_positive=True, now=self.now + timedelta(days=1),
        )
        muted = await self.ledger.escalate_false_reporters(
            1, "bottle", reporter_ids=["r1"], threshold=2, mute_days=7,
            now=self.now + timedelta(days=1),
        )
        self.assertEqual([m.user_id for m in muted], ["r1"])
        self.assertIsNotNone(
            await self.ledger.get_report_mute(
                1, "bottle", "r1", now=self.now + timedelta(days=1)
            )
        )

    async def test_set_ban_never_shortens_existing_ban(self):
        await self.ledger.set_ban(
            1, "bottle", user_id="u1",
            until=self.now + timedelta(days=10), reason="长封", now=self.now,
        )
        record = await self.ledger.set_ban(
            1, "bottle", user_id="u1",
            until=self.now + timedelta(days=1), reason="短封", now=self.now,
        )
        self.assertEqual(record.until, self.now + timedelta(days=10))

    async def test_lift_ban_keeps_case_stain(self):
        case = await self._add_case()
        await self.ledger.set_ban(
            1, "bottle", user_id="author",
            until=self.now + timedelta(days=1), reason="辱骂", case_id=case.case_id,
            now=self.now,
        )
        lifted = await self.ledger.lift_ban(1, "bottle", "author", now=self.now)
        self.assertIsNotNone(lifted)
        self.assertEqual(
            self.ledger.count_active_violations(
                1, "bottle", "author", now=self.now, window_days=30
            ),
            1,
        )

    async def test_alert_cooldown_prevents_repeat(self):
        first = await self.ledger.should_send_alert(
            1, "bottle", "report_spike", cooldown_minutes=120, now=self.now,
        )
        second = await self.ledger.should_send_alert(
            1, "bottle", "report_spike", cooldown_minutes=120,
            now=self.now + timedelta(minutes=60),
        )
        third = await self.ledger.should_send_alert(
            1, "bottle", "report_spike", cooldown_minutes=120,
            now=self.now + timedelta(minutes=121),
        )
        self.assertTrue(first)
        self.assertFalse(second)
        self.assertTrue(third)

    async def test_alert_cooldown_keys_are_independent(self):
        self.assertTrue(
            await self.ledger.should_send_alert(
                1, "bottle", "report_spike", cooldown_minutes=120, now=self.now
            )
        )
        self.assertTrue(
            await self.ledger.should_send_alert(
                1, "bottle", "dm_spike", cooldown_minutes=120, now=self.now
            )
        )

    async def test_list_cases_is_newest_first(self):
        old = await self._add_case(now=self.now - timedelta(days=2))
        new = await self._add_case(now=self.now)
        cases = await self.ledger.list_cases(1, "bottle", now=self.now)
        self.assertEqual([c.case_id for c in cases], [new.case_id, old.case_id])

    def test_naive_datetime_is_rejected(self):
        with self.assertRaises(ValidationError):
            BanRecord(
                user_id="u1",
                until=datetime(2026, 12, 24),
                reason="x",
                created_at=datetime.now(UTC),
            )
        with self.assertRaises(ValidationError):
            ReportRecord(
                reporter_id="r1", reason="x", reported_at=datetime(2026, 12, 24),
            )
        with self.assertRaises(ValidationError):
            ScopeLedger(alert_cooldowns={"k": datetime(2026, 12, 24)})


# ==================================================================
# 六、通知:任何可发送频道类型 + 静默 / @风纪 + 失败不阻断
# ==================================================================

class _FakeGuild:
    def __init__(self, channels: dict[int, object] | None = None):
        self._channels = channels or {}

    def get_channel_or_thread(self, channel_id: int):
        return self._channels.get(channel_id)


class _FakeBot:
    def __init__(self, cached=None, fetched=None, fetch_error=None):
        self._cached = cached or {}
        self._fetched = fetched
        self._fetch_error = fetch_error
        self.fetch_calls = 0

    def get_channel(self, channel_id: int):
        return self._cached.get(channel_id)

    async def fetch_channel(self, channel_id: int):
        self.fetch_calls += 1
        if self._fetch_error is not None:
            raise self._fetch_error
        return self._fetched


def _channel(spec=discord.TextChannel):
    ch = MagicMock(spec=spec)
    ch.send = AsyncMock()
    return ch


class TestNotifier(unittest.IsolatedAsyncioTestCase):
    async def test_channel_id_zero_returns_none(self):
        bot = _FakeBot()
        self.assertIsNone(await resolve_messageable(bot, None, 0))
        self.assertIsNone(await resolve_messageable(bot, None, -5))
        self.assertEqual(bot.fetch_calls, 0)

    async def test_guild_text_channel(self):
        ch = _channel()
        guild = _FakeGuild({111: ch})
        self.assertIs(await resolve_messageable(_FakeBot(), guild, 111), ch)

    async def test_guild_thread(self):
        """子区 / 论坛帖子必须能解析到,不能被 TextChannel 判定挡掉。"""
        thread = _channel(discord.Thread)
        guild = _FakeGuild({222: thread})
        self.assertIs(await resolve_messageable(_FakeBot(), guild, 222), thread)

    async def test_bot_cache_fallback(self):
        ch = _channel()
        bot = _FakeBot(cached={333: ch})
        self.assertIs(await resolve_messageable(bot, _FakeGuild(), 333), ch)
        self.assertEqual(bot.fetch_calls, 0)

    async def test_fetch_channel_fallback(self):
        ch = _channel()
        bot = _FakeBot(fetched=ch)
        self.assertIs(await resolve_messageable(bot, _FakeGuild(), 444), ch)
        self.assertEqual(bot.fetch_calls, 1)

    async def test_fetch_failure_returns_none(self):
        bot = _FakeBot(fetch_error=discord.NotFound(MagicMock(), "nope"))
        self.assertIsNone(await resolve_messageable(bot, _FakeGuild(), 555))

    async def test_non_messageable_channel_is_skipped(self):
        """分类频道不能发消息 —— 必须跳过,而不是抛异常。"""
        category = _channel(discord.CategoryChannel)
        bot = _FakeBot(fetched=category)
        self.assertIsNone(await resolve_messageable(bot, _FakeGuild(), 666))

    async def test_audit_send_is_silent(self):
        ch = _channel()
        guild = _FakeGuild({1: ch})
        cfg = NotificationConfig(audit_channel_id=1)
        await send_audit(
            _FakeBot(), guild, cfg,
            title="自动下架封禁",
            lines=["作者 <@9>"],
            content_snapshot="很长的原文" * 400,
            reporter_ids=["r1", "r2"],
        )
        ch.send.assert_awaited_once()
        kwargs = ch.send.await_args.kwargs
        allowed = kwargs["allowed_mentions"]
        self.assertFalse(allowed.everyone)
        self.assertFalse(allowed.users)
        self.assertFalse(allowed.roles)
        self.assertIn("<@r1>", kwargs["content"])
        self.assertIn("原文快照", kwargs["content"])
        self.assertLessEqual(len(kwargs["content"]), 1900)

    async def test_audit_without_channel_only_logs(self):
        cfg = NotificationConfig()
        await send_audit(_FakeBot(), None, cfg, title="仅日志")

    async def test_alert_mentions_only_configured_role(self):
        ch = _channel()
        guild = _FakeGuild({2: ch})
        cfg = NotificationConfig(alert_channel_id=2, mention_role_id=777)
        await send_alert(_FakeBot(), guild, cfg, title="累犯升级", lines=["用户 <@9>"])
        kwargs = ch.send.await_args.kwargs
        self.assertTrue(kwargs["content"].startswith("<@&777>"))
        allowed = kwargs["allowed_mentions"]
        self.assertFalse(allowed.everyone)
        self.assertFalse(allowed.users)
        self.assertEqual([r.id for r in allowed.roles], [777])

    async def test_alert_without_mention_role_is_silent(self):
        ch = _channel()
        guild = _FakeGuild({2: ch})
        cfg = NotificationConfig(alert_channel_id=2)
        await send_alert(_FakeBot(), guild, cfg, title="异常")
        kwargs = ch.send.await_args.kwargs
        self.assertNotIn("<@&", kwargs["content"])
        self.assertFalse(kwargs["allowed_mentions"].roles)

    async def test_send_failure_never_raises(self):
        ch = _channel()
        ch.send.side_effect = discord.HTTPException(MagicMock(), "boom")
        guild = _FakeGuild({3: ch})
        cfg = NotificationConfig(audit_channel_id=3, alert_channel_id=3, mention_role_id=5)
        await send_audit(_FakeBot(), guild, cfg, title="留档")
        await send_alert(_FakeBot(), guild, cfg, title="告警")


if __name__ == "__main__":
    unittest.main(verbosity=2)
