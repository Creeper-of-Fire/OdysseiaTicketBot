"""漂流瓶治理集成 unittest(标准库,不需要 pytest)。

跑法(仓库根目录):`python -m unittest bottle/test_bottle_governance.py -v`

覆盖设计文档第 8 节第 2 项:旧 toml / 旧 JSON 向后兼容、完整治理闭环、
权限边界。所有数据都落在 `tempfile.TemporaryDirectory()` 里,
**绝不碰真实 data/ 目录**。
"""

from __future__ import annotations

import asyncio
import json
import logging
import tempfile
import unittest
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import discord
from pydantic import ValidationError

from bottle.bottle_config import BottleConfig, BottleConfigError
from bottle.models import Bottle
from bottle.panel import DrawBottleView
from bottle.service import (
    BottleDataManager,
    BottleService,
    compute_densities,
    HeldLimitReached,
    MemberTooNewError,
    PermissionDenied,
    QuotaExceededError,
    ReportNotAllowedError,
    UserBannedError,
)
from governance.activity import KIND_DM, ActivityDataManager
from governance.ledger import LedgerDataManager
from shared.config.toml_manager import TomlConfigManager
from utility.permison import is_admin_check

UTC = timezone.utc
GUILD_ID = 424242

# 一个绝对不可能是 bot 管理员的用户 ID(权限边界测试用)
_RANDOM_USER_ID = 987654321987654321


def _base_cfg(**overrides) -> dict:
    raw = {
        "max_held_per_user": 3,
        "claim_deadline_days_default": 7,
        "sea_lifetime_days": 30,
    }
    raw.update(overrides)
    return raw


class _BottleGovernanceTestBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self._managers: list = []

    def _new_managers(self):
        """建三个数据管理器并登记,tearDown 时优雅收尾后台落盘任务。"""
        managers = (
            BottleDataManager(data_dir=self.tmp),
            ActivityDataManager(data_dir=self.tmp),
            LedgerDataManager(data_dir=self.tmp),
        )
        self._managers.extend(managers)
        return managers

    async def asyncTearDown(self):
        """临时目录删除前把节流落盘任务收尾,避免「物理写入失败」噪音。"""
        for manager in self._managers:
            task = getattr(manager, "_save_task", None)
            if task is None or task.done():
                continue
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    def make_service(self, **overrides) -> BottleService:
        cfg = BottleConfig.model_validate(_base_cfg(**overrides))
        bottle_dm, activity_dm, ledger_dm = self._new_managers()
        return BottleService(
            bottle_dm, GUILD_ID, cfg,
            activity_manager=activity_dm, ledger_manager=ledger_dm,
        )

    async def _release(self, svc: BottleService, author_id: str, title: str = "标题") -> Bottle:
        return await svc.release(
            author_id=author_id, title=title, content="内容", claim_deadline_days=7,
        )


# ==================================================================
# 一、向后兼容
# ==================================================================

class TestBackwardCompatibility(_BottleGovernanceTestBase):
    def test_old_three_field_toml_loads(self):
        """线上只有 3 个必填字段的 toml 必须无缝加载,治理段全走安全默认值。"""
        (self.tmp / f"bottle_{GUILD_ID}.toml").write_text(
            "max_held_per_user = 3\n"
            "claim_deadline_days_default = 7\n"
            "sea_lifetime_days = 30\n",
            encoding="utf-8",
        )
        manager = TomlConfigManager(
            data_dir=self.tmp,
            filename_pattern="bottle_{guild_id}.toml",
            model_class=BottleConfig,
            doc_path=self.tmp / "doc.md",
        )
        cfg = manager.load(GUILD_ID)
        self.assertEqual(cfg.max_held_per_user, 3)
        self.assertGreaterEqual(cfg.governance.policy.report_k_min, 2)
        self.assertEqual(cfg.governance.penalty_days, [1, 3, 7, 30])
        self.assertEqual(cfg.notification.audit_channel_id, 0)
        self.assertTrue(cfg.dm_safety_notice)

    def test_missing_required_field_still_fails_loud(self):
        """缺必填字段必须仍然抛错 —— 维持「未配置 = 禁用」语义。"""
        with self.assertRaises(ValidationError):
            BottleConfig.model_validate({"max_held_per_user": 3})

    def test_old_bottle_data_json_loads(self):
        """旧 bottle_data.json 没有 reports / removed_by_report_at,必须无缝反序列化。"""
        legacy = {
            str(GUILD_ID): {
                "available": [
                    {
                        "id": "11111111-1111-1111-1111-111111111111",
                        "author_id": "u1",
                        "title": "老瓶子",
                        "content": "内容",
                        "created_at": "2026-12-01T00:00:00+00:00",
                        "claim_deadline_days": 7,
                    }
                ]
            }
        }
        (self.tmp / "bottle_data.json").write_text(
            json.dumps(legacy, ensure_ascii=False), encoding="utf-8",
        )
        manager = self._new_managers()[0]
        pool = manager.ensure_guild(GUILD_ID)
        self.assertEqual(len(pool.available), 1)
        bottle = pool.available[0]
        self.assertEqual(bottle.reports, [])
        self.assertIsNone(bottle.removed_by_report_at)


# ==================================================================
# 二、额度与门槛
# ==================================================================

class TestQuotas(_BottleGovernanceTestBase):
    async def test_daily_release_limit(self):
        svc = self.make_service()
        _, eff = await svc.get_policy_snapshot()
        for i in range(eff.daily_release_limit):
            await self._release(svc, "u1", f"t{i}")
        with self.assertRaises(QuotaExceededError):
            await self._release(svc, "u1", "超额")

    async def test_active_released_limit(self):
        """在海数量上限:即使每日额度没用完,也不能超过同时在海上限。"""
        svc = self.make_service(
            governance={
                "policy": {
                    "active_released_min": 2,
                    "active_released_max": 2,
                    "release_daily_min": 1,
                    "release_daily_max": 10,
                    "release_decay": 0.0,
                }
            }
        )
        await self._release(svc, "u1", "t1")
        await self._release(svc, "u1", "t2")
        with self.assertRaises(QuotaExceededError) as ctx:
            await self._release(svc, "u1", "t3")
        self.assertIn("在海", str(ctx.exception))

    async def test_member_days_gate(self):
        svc = self.make_service(governance={"min_member_days": 7})
        fresh = datetime.now(UTC) - timedelta(days=1)
        with self.assertRaises(MemberTooNewError):
            await svc.release(
                author_id="u1", title="t", content="c",
                claim_deadline_days=7, member_joined_at=fresh,
            )
        # 够天数就能发
        old = datetime.now(UTC) - timedelta(days=30)
        await svc.release(
            author_id="u1", title="t", content="c",
            claim_deadline_days=7, member_joined_at=old,
        )
        # 调用方没提供 joined_at 时不拦(拿不到数据不等于不合规)
        await svc.release(
            author_id="u2", title="t", content="c", claim_deadline_days=7,
        )

    async def test_revive_respects_active_limit(self):
        """沉睡激活受在海上限截断,剩下的必须如实报告。"""
        svc = self.make_service(
            governance={
                "policy": {
                    "active_released_min": 2,
                    "active_released_max": 2,
                }
            }
        )
        now = datetime.now(UTC)
        pool = svc._pool()
        for i in range(3):
            pool.dormant.append(
                Bottle(
                    author_id="u1", title=f"d{i}", content="c",
                    claim_deadline_days=7, created_at=now - timedelta(days=40),
                    dormant_at=now - timedelta(days=10 - i),
                )
            )
        result = await svc.revive_all(author_id="u1")
        self.assertEqual(result.revived, 2)
        self.assertEqual(result.remaining_dormant, 1)

        # 在海已经满了 → 直接拒绝,而不是静默什么都不做
        pool = svc._pool()
        pool.dormant.append(
            Bottle(
                author_id="u1", title="d9", content="c",
                claim_deadline_days=7, created_at=now, dormant_at=now,
            )
        )
        with self.assertRaises(QuotaExceededError):
            await svc.revive_all(author_id="u1")

    async def test_revive_without_dormant_is_noop(self):
        svc = self.make_service()
        result = await svc.revive_all(author_id="nobody")
        self.assertEqual((result.revived, result.remaining_dormant), (0, 0))

    async def test_draw_browsing_is_unlimited_and_empty_sea_not_counted(self):
        """打捞 / 再捞一个(抽看浏览)不限次数,可以把海里瓶子全过完;海空时不记活跃度。"""
        svc = self.make_service()
        empty = await svc.draw_bottle(user_id="u1")
        self.assertIsNone(empty.bottle)
        self.assertEqual(empty.drawable, 0)
        counts = await svc._user_today_counts("u1")
        self.assertEqual(counts["draws"], 0)

        for i in range(6):
            await self._release(svc, f"author{i}", f"t{i}")

        seen: set[str] = set()
        for _ in range(6):
            res = await svc.draw_bottle(user_id="u1", exclude_ids=seen)
            self.assertIsNotNone(res.bottle)
            seen.add(res.bottle.id)
        self.assertEqual(len(seen), 6)
        # 全部过完之后再捞返回空
        exhausted = await svc.draw_bottle(user_id="u1", exclude_ids=seen)
        self.assertIsNone(exhausted.bottle)
        counts = await svc._user_today_counts("u1")
        self.assertEqual(counts["draws"], 6)

    async def test_dynamic_held_limit(self):
        """动态持有上限 H_eff = clamp(ceil(0.25*B), 1, max_held_per_user)。"""
        svc = self.make_service()
        for i in range(4):
            await self._release(svc, f"author{i}", f"t{i}")
        _, eff = await svc.get_policy_snapshot()
        self.assertEqual(eff.max_held_effective, 1)

        bottles = [b for _, b in svc.list_bottles() if _ == "available"]
        await svc.claim(claimer_id="u1", bottle_id=bottles[0].id)
        with self.assertRaises(HeldLimitReached):
            await svc.claim(claimer_id="u1", bottle_id=bottles[1].id)

    async def test_claim_never_reclaims_existing(self):
        """动态上限只拦新认领,已经认领在手的瓶子不会被回收。"""
        svc = self.make_service()
        for i in range(12):
            await self._release(svc, f"author{i}", f"t{i}")
        _, eff = await svc.get_policy_snapshot()
        self.assertEqual(eff.max_held_effective, 3)

        bottles = [b for name, b in svc.list_bottles() if name == "available"]
        claimed_ids = []
        for b in bottles[:3]:
            claimed = await svc.claim(claimer_id="u1", bottle_id=b.id)
            claimed_ids.append(claimed.id)

        # 第 4 个被动态上限拦住
        with self.assertRaises(HeldLimitReached):
            await svc.claim(claimer_id="u1", bottle_id=bottles[3].id)

        # 已经认领在手的 3 个一个都没被回收
        mine = await svc.get_my_claimed("u1")
        self.assertEqual(sorted(b.id for b in mine["claimed"]), sorted(claimed_ids))


# ==================================================================
# 三、举报 → 自动下架 → 封禁 → 撤销 → 误报反噬
# ==================================================================

def _report_cfg() -> dict:
    return _base_cfg(
        governance={
            "moderator_role_ids": [999],
            "penalty_days": [1, 3, 7, 30],
            "escalate_violation_count": 3,
            "false_report_mute_threshold": 2,
            "false_report_mute_days": 7,
            "policy": {"report_daily_min": 5, "report_daily_max": 5},
        }
    )


class TestReportClosedLoop(_BottleGovernanceTestBase):
    def make_report_service(self, **policy_overrides) -> BottleService:
        raw = _report_cfg()
        if policy_overrides:
            raw["governance"]["policy"].update(policy_overrides)
        cfg = BottleConfig.model_validate(raw)
        bottle_dm, activity_dm, ledger_dm = self._new_managers()
        return BottleService(
            bottle_dm, GUILD_ID, cfg,
            activity_manager=activity_dm, ledger_manager=ledger_dm,
        )

    async def test_self_report_and_duplicate_report_rejected(self):
        svc = self.make_report_service()
        bottle = await self._release(svc, "author")
        with self.assertRaises(ReportNotAllowedError):
            await svc.report_bottle(
                reporter_id="author", bottle_id=bottle.id, reason="自己举报自己",
            )
        await svc.report_bottle(reporter_id="r1", bottle_id=bottle.id, reason="辱骂")
        with self.assertRaises(ReportNotAllowedError):
            await svc.report_bottle(reporter_id="r1", bottle_id=bottle.id, reason="再举报")

    async def test_reported_bottle_is_not_drawn_again_by_reporter(self):
        svc = self.make_report_service()
        bottle = await self._release(svc, "author")
        result = await svc.report_bottle(
            reporter_id="r1", bottle_id=bottle.id, reason="辱骂",
        )
        self.assertFalse(result.triggered_removal)
        self.assertEqual(result.current_reports, 1)
        self.assertEqual(result.threshold, 2)

        # 已举报的瓶子不会再出现在该用户面前(与「还能捞到几个」共用同一判据)
        self.assertEqual(
            svc.count_available_for(exclude_author_id="r1", reported_by_id="r1"), 0
        )
        self.assertIsNone(
            await svc.pick_random_available(
                exclude_author_id="r1", reported_by_id="r1",
            )
        )

    async def test_threshold_triggers_removal_and_ban(self):
        svc = self.make_report_service()
        bottle = await self._release(svc, "author", "违规瓶子")
        await svc.report_bottle(reporter_id="r1", bottle_id=bottle.id, reason="辱骂")
        result = await svc.report_bottle(
            reporter_id="r2", bottle_id=bottle.id, reason="辱骂",
        )

        self.assertTrue(result.triggered_removal)
        self.assertIsNotNone(result.case)
        self.assertIsNotNone(result.ban)
        self.assertEqual(result.current_reports, 2)
        self.assertEqual(result.case.threshold_k, 2)

        # 瓶子已从所有池子彻底下架移除(不再挂在列表或保留 DM 回复入口);
        # 原文快照与举报人完整保留在案卷留档中。
        self.assertIsNone(svc.find_bottle(bottle.id))
        self.assertIsNotNone(result.bottle.removed_by_report_at)

        # 案卷留档了原文与完整举报人列表
        self.assertEqual(len(result.case.reporters), 2)
        self.assertEqual(result.case.content, "内容")

        # 封禁原因绝不能泄露举报人 ID(这段文案会进作者 DM)
        for record in result.case.reporters:
            self.assertNotIn(record.reporter_id, result.ban.reason)

        # 第一次违规 → 阶梯第一档
        self.assertEqual(result.case.penalty_days, 1)
        self.assertFalse(result.should_escalate)

    async def test_banned_user_is_blocked_everywhere(self):
        svc = self.make_report_service()
        bottle = await self._release(svc, "author")
        other = await self._release(svc, "someone-else")
        await svc.report_bottle(reporter_id="r1", bottle_id=bottle.id, reason="辱骂")
        await svc.report_bottle(reporter_id="r2", bottle_id=bottle.id, reason="辱骂")

        with self.assertRaises(UserBannedError):
            await svc.release(
                author_id="author", title="t", content="c", claim_deadline_days=7,
            )
        with self.assertRaises(UserBannedError):
            await svc.claim(claimer_id="author", bottle_id=other.id)
        with self.assertRaises(UserBannedError):
            await svc.draw_bottle(user_id="author")
        with self.assertRaises(UserBannedError):
            await svc.report_bottle(
                reporter_id="author", bottle_id=other.id, reason="x",
            )
        with self.assertRaises(UserBannedError):
            await svc.revive_all(author_id="author")

        # 禁言提示必须含到期时间 / 原因 / 申诉指引
        ban = await svc.get_ban("author")
        self.assertIsNotNone(ban)
        with self.assertRaises(UserBannedError) as ctx:
            await svc.draw_bottle(user_id="author")
        message = str(ctx.exception)
        self.assertIn("拉黑", message)
        self.assertIn(ban.reason, message)
        self.assertIn("投诉渠道", message)

    async def test_revoke_restores_author_and_deducts_reporter_quota(self):
        svc = self.make_report_service()
        bottle = await self._release(svc, "author")
        await svc.report_bottle(reporter_id="r1", bottle_id=bottle.id, reason="辱骂")
        result = await svc.report_bottle(
            reporter_id="r2", bottle_id=bottle.id, reason="辱骂",
        )
        case_id = result.case.case_id

        # 撤销前:作者有污点
        self.assertEqual(
            svc.ledger.count_active_violations(
                GUILD_ID, svc.scope, "author",
                now=datetime.now(UTC), window_days=30,
            ),
            1,
        )

        revoke = await svc.revoke_case(
            case_id=case_id, actor_id="mod", as_false_positive=True,
        )
        self.assertIsNotNone(revoke)
        self.assertIsNotNone(revoke.lifted_ban)
        self.assertIsNone(await svc.get_ban("author"))
        self.assertEqual(
            svc.ledger.count_active_violations(
                GUILD_ID, svc.scope, "author",
                now=datetime.now(UTC), window_days=30,
            ),
            0,
        )
        self.assertEqual(
            svc.ledger.count_false_reports(
                GUILD_ID, svc.scope, "r1",
                now=datetime.now(UTC), window_days=30,
            ),
            1,
        )

        # 作者立刻恢复:可以继续发瓶
        await self._release(svc, "author", "恢复后")

        # 举报人个人额度立刻减少(基础 5 - 误报 1 = 4)
        status = await svc.get_user_status("r1")
        self.assertEqual(status.false_report_count, 1)
        self.assertEqual(status.reports_today, 1)
        self.assertIsNone(await svc.ledger.get_report_mute(GUILD_ID, svc.scope, "r1"))

    async def test_second_false_report_triggers_report_mute(self):
        svc = self.make_report_service()
        first = await self._release(svc, "author", "第一个")
        await svc.report_bottle(reporter_id="r1", bottle_id=first.id, reason="辱骂")
        r1 = await svc.report_bottle(reporter_id="r2", bottle_id=first.id, reason="辱骂")
        await svc.revoke_case(case_id=r1.case.case_id, actor_id="mod")

        # 撤销之后作者恢复,再犯一次
        second = await self._release(svc, "author", "第二个")
        await svc.report_bottle(reporter_id="r1", bottle_id=second.id, reason="辱骂")
        r2 = await svc.report_bottle(reporter_id="r2", bottle_id=second.id, reason="辱骂")
        self.assertEqual(r2.case.penalty_days, 1)  # 污点已清零,重新从第一档算

        revoke = await svc.revoke_case(case_id=r2.case.case_id, actor_id="mod")
        self.assertEqual([m.user_id for m in revoke.newly_muted], ["r1", "r2"])

        # 被暂停举报权之后,举报直接被拒
        third = await self._release(svc, "author", "第三个")
        with self.assertRaises(ReportNotAllowedError):
            await svc.report_bottle(reporter_id="r1", bottle_id=third.id, reason="x")

    async def test_report_quota_exhausted(self):
        svc = self.make_report_service(report_daily_min=1, report_daily_max=1)
        a = await self._release(svc, "author", "a")
        b = await self._release(svc, "author", "b")
        await svc.report_bottle(reporter_id="r1", bottle_id=a.id, reason="辱骂")
        with self.assertRaises(ReportNotAllowedError):
            await svc.report_bottle(reporter_id="r1", bottle_id=b.id, reason="辱骂")

    async def test_escalation_on_repeat_offender(self):
        """累犯不撤销:违规次数累加 → 阶梯加罚,到阈值触发 escalate。"""
        svc = self.make_report_service()
        # 先把 3 个瓶子一次发完(封禁只拦作者发瓶,不拦别人举报他已有的瓶子)
        bottles = [await self._release(svc, "author", f"b{i}") for i in range(3)]

        for i, bottle in enumerate(bottles):
            await svc.report_bottle(
                reporter_id="r1", bottle_id=bottle.id, reason="辱骂",
            )
            res = await svc.report_bottle(
                reporter_id="r2", bottle_id=bottle.id, reason="辱骂",
            )
            self.assertEqual(res.case.penalty_days, [1, 3, 7][i])
            self.assertEqual(res.should_escalate, i >= 2)

        # 三笔违规都还挂着(未撤销),单一真相源计数 = 3
        self.assertEqual(
            svc.ledger.count_active_violations(
                GUILD_ID, svc.scope, "author",
                now=datetime.now(UTC), window_days=30,
            ),
            3,
        )

    async def test_expire_bottle_accepts_moderator(self):
        svc = self.make_report_service()
        bottle = await self._release(svc, "author")
        with self.assertRaises(PermissionDenied):
            await svc.expire_bottle(bottle_id=bottle.id)
        await svc.expire_bottle(bottle_id=bottle.id, actor_is_moderator=True)
        self.assertEqual(
            [name for name, b in svc.list_bottles() if b.id == bottle.id], ["expired"]
        )

    async def test_remove_bottle_deletes_from_any_pool(self):
        """真正的下架:从所有池子(含 expired)彻底移除,find_bottle 返回 None。"""
        svc = self.make_report_service()
        active = await self._release(svc, "author", "活跃瓶")
        expired = await self._release(svc, "author", "已过期瓶")
        await svc.expire_bottle(bottle_id=expired.id, actor_is_admin=True)

        with self.assertRaises(PermissionDenied):
            await svc.remove_bottle(bottle_id=active.id)

        removed_active = await svc.remove_bottle(
            bottle_id=active.id, actor_is_moderator=True,
        )
        self.assertEqual(removed_active.id, active.id)
        self.assertIsNone(svc.find_bottle(active.id))

        # 已经在 expired 池里的恶劣瓶子也能被风纪彻底移除
        removed_expired = await svc.remove_bottle(
            bottle_id=expired.id, actor_is_moderator=True,
        )
        self.assertEqual(removed_expired.id, expired.id)
        self.assertIsNone(svc.find_bottle(expired.id))

    async def test_search_bottles_includes_expired_with_active_first(self):
        svc = self.make_report_service()
        keep = await self._release(svc, "author", "保留")
        drop = await self._release(svc, "author", "已过期")
        await svc.expire_bottle(bottle_id=drop.id, actor_is_admin=True)

        found = svc.search_bottles("")
        ids = [b.id for _, b in found]
        self.assertEqual(ids[0], keep.id)  # 非 expired 排在前面
        self.assertIn(drop.id, ids)        # expired 也能被搜到并彻底下架
        self.assertEqual(len(svc.search_bottles("保留")), 1)
        self.assertEqual(
            [b.id for _, b in svc.search_bottles("", include_expired=False)],
            [keep.id],
        )


# ==================================================================
# 四、私信计数与异常
# ==================================================================

class TestDmCounting(_BottleGovernanceTestBase):
    async def test_record_dm_only_counts_and_detects_spike(self):
        svc = self.make_service()
        now = datetime.now(UTC)
        # 造 6 天历史,每天 5 条
        for offset in range(1, 7):
            for _ in range(5):
                await svc.activity.record(
                    guild_id=GUILD_ID, scope=svc.scope, user_id="u1",
                    kind=KIND_DM, window_days=7, now=now - timedelta(days=offset),
                )
        anomalies = []
        for _ in range(25):
            anomalies = await svc.record_dm("u1")
        self.assertIn("dm_spike", {a.kind for a in anomalies})

        snapshot, _ = await svc.get_policy_snapshot()
        self.assertEqual(snapshot.dms_today, 25)
        self.assertEqual(snapshot.total_dms_window, 55)

    async def test_cold_start_dm_does_not_alert(self):
        svc = self.make_service()
        anomalies = await svc.record_dm("u1")
        self.assertEqual(anomalies, [])


# ==================================================================
# 五、权限边界
# ==================================================================

class _FakeBot:
    def __init__(self):
        self.logger = logging.getLogger("test-bottle-cog")

    def get_guild(self, guild_id: int):
        return None


def _interaction(user_id: int, role_ids: list[int]):
    user = MagicMock(spec=discord.Member)
    user.id = user_id
    user.roles = [SimpleNamespace(id=rid) for rid in role_ids]
    return SimpleNamespace(user=user)


class TestPermissionBoundary(_BottleGovernanceTestBase):
    def setUp(self):
        super().setUp()
        from bottle.BottleSystemCog import BottleSystemCog

        (self.tmp / f"bottle_{GUILD_ID}.toml").write_text(
            "max_held_per_user = 3\n"
            "claim_deadline_days_default = 7\n"
            "sea_lifetime_days = 30\n"
            "\n[governance]\n"
            "moderator_role_ids = [999]\n",
            encoding="utf-8",
        )
        # 构造 cog 会触发三个 get_instance() 单例,它们只**读**真实 data/(不写)。
        # 真实 bottle_data.json 是旧格式,加载必然报 error —— 这里临时静音,
        # 免得测试输出被一屏无关的校验详情淹没。
        cog_logger = logging.getLogger("test-bottle-cog")
        previous_level = cog_logger.level
        cog_logger.setLevel(logging.CRITICAL)
        self.addCleanup(lambda: cog_logger.setLevel(previous_level))

        cog = BottleSystemCog(_FakeBot())
        # 立刻把三个数据管理器换成临时目录实例:此后任何写操作都落不到真实 data/。
        bottle_dm, activity_dm, ledger_dm = self._new_managers()
        cog._data_manager = bottle_dm
        cog._activity_manager = activity_dm
        cog._ledger_manager = ledger_dm
        cog.toml_manager = TomlConfigManager(
            data_dir=self.tmp,
            filename_pattern="bottle_{guild_id}.toml",
            model_class=BottleConfig,
            doc_path=self.tmp / "doc.md",
        )
        self.cog = cog

    def test_plain_member_cannot_moderate(self):
        interaction = _interaction(_RANDOM_USER_ID, [1, 2, 3])
        self.assertFalse(self.cog.can_moderate(interaction, GUILD_ID))

    def test_moderator_role_can_moderate_but_not_edit_toml(self):
        interaction = _interaction(_RANDOM_USER_ID, [1, 999])
        self.assertTrue(self.cog.can_moderate(interaction, GUILD_ID))
        # 风纪委员不是顶层管理员 → 改不了 toml(上传 / 下载 / 哈希命令都挂 @is_admin())
        self.assertFalse(is_admin_check(interaction))

    def test_unconfigured_guild_cannot_moderate(self):
        interaction = _interaction(_RANDOM_USER_ID, [999])
        with self.assertRaises(BottleConfigError):
            self.cog.service_for(GUILD_ID + 1)
        self.assertFalse(self.cog.can_moderate(interaction, GUILD_ID + 1))

    def test_service_for_injects_governance_managers(self):
        svc = self.cog.service_for(GUILD_ID)
        self.assertIs(svc.activity, self.cog._activity_manager)
        self.assertIs(svc.ledger, self.cog._ledger_manager)
        self.assertEqual(svc.scope, "bottle")


# ==================================================================
# 六、回归测试(审查发现的关键 UI / 状态流转边界)
# ==================================================================

class TestReviewRegressions(_BottleGovernanceTestBase):
    async def test_banned_user_blocked_in_lifecycle_methods(self):
        """submit / reject / complete / abandon / withdraw 在 service 层同样统一拦截禁言。"""
        svc = self.make_service()
        b1 = await svc.release(author_id="author", title="t1", content="c1", claim_deadline_days=7)
        await svc.claim(claimer_id="claimer", bottle_id=b1.id)
        await svc.manual_ban(target_user_id="claimer", days=1, reason="禁言", actor_id="mod")
        with self.assertRaises(UserBannedError):
            await svc.submit_completion(claimer_id="claimer", bottle_id=b1.id)
        with self.assertRaises(UserBannedError):
            await svc.abandon(claimer_id="claimer", bottle_id=b1.id)

        await svc.unban_user(target_user_id="claimer")
        await svc.submit_completion(claimer_id="claimer", bottle_id=b1.id)
        await svc.manual_ban(target_user_id="author", days=1, reason="禁言", actor_id="mod")
        with self.assertRaises(UserBannedError):
            await svc.reject_completion(author_id="author", bottle_id=b1.id)
        with self.assertRaises(UserBannedError):
            await svc.complete(completer_id="author", bottle_id=b1.id)
        with self.assertRaises(UserBannedError):
            await svc.withdraw(author_id="author", bottle_id=b1.id)

    async def test_public_config_button_sends_ephemeral_without_editing_public_panel(self):
        """点击公开面板「⚙️ 规则与管理」必须 defer(ephemeral=True, thinking=True) + followup.send,绝不覆写公开面板。"""
        from unittest.mock import AsyncMock
        from bottle.panel import BottlePanelView

        svc = self.make_service()
        cog = SimpleNamespace(
            bot=SimpleNamespace(add_dynamic_items=lambda *a, **kw: None),
            service_for=lambda gid: svc,
            can_moderate=lambda interaction, gid: False,
        )
        panel = BottlePanelView(cog)

        fake_msg = SimpleNamespace(id=777, edit=AsyncMock())
        interaction = SimpleNamespace(
            guild_id=GUILD_ID,
            user=SimpleNamespace(id=12345, joined_at=None, roles=[]),
            message=SimpleNamespace(id=999999),  # 公开面板原消息
            response=SimpleNamespace(
                defer=AsyncMock(),
                edit_message=AsyncMock(),
                send_message=AsyncMock(),
                is_done=lambda: True,
            ),
            followup=SimpleNamespace(send=AsyncMock(return_value=fake_msg)),
            edit_original_response=AsyncMock(),
        )

        await panel.config_help_button.callback(interaction)

        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        interaction.followup.send.assert_awaited_once()
        interaction.edit_original_response.assert_not_awaited()
        interaction.response.edit_message.assert_not_awaited()

    async def test_governance_show_stores_real_message_not_callback_response(self):
        """私人面板内 edit_message 切换后,view.message 必须保存真实的 interaction.message(可 .edit),而非 InteractionCallbackResponse。"""
        from unittest.mock import AsyncMock
        from bottle.governance_panel import _show

        callback_resp = object()  # 模拟无 .edit() 的 InteractionCallbackResponse
        private_msg = SimpleNamespace(id=888, edit=AsyncMock())
        view = discord.ui.View()
        interaction = SimpleNamespace(
            guild_id=GUILD_ID,
            message=private_msg,
            response=SimpleNamespace(
                is_done=lambda: False,
                edit_message=AsyncMock(return_value=callback_resp),
            ),
        )

        await _show(interaction, view, [discord.Embed(title="x")])
        self.assertIs(view.message, private_msg)
        self.assertTrue(hasattr(view.message, "edit"))

    async def test_publish_confirm_passes_member_joined_at(self):
        """PublishConfirmView.confirm 必须把 interaction.user.joined_at 透传给 service.release。"""
        from unittest.mock import AsyncMock
        from bottle.panel import PublishConfirmView

        svc = self.make_service(governance={"min_member_days": 7})
        cog = SimpleNamespace(service_for=lambda gid: svc)
        view = PublishConfirmView(
            cog, GUILD_ID, title="新人发瓶", content="内容", claim_deadline_days=7,
        )
        newcomer_joined_at = datetime.now(UTC) - timedelta(days=2)
        interaction = SimpleNamespace(
            guild_id=GUILD_ID,
            user=SimpleNamespace(id=55555, joined_at=newcomer_joined_at),
            response=SimpleNamespace(
                edit_message=AsyncMock(),
                send_message=AsyncMock(),
            ),
        )

        await view.confirm.callback(interaction)

        # 新人不足 7 天必须被拒绝,海里保持为空
        self.assertEqual(svc.get_counts()["available"], 0)
        edit_kwargs = interaction.response.edit_message.await_args.kwargs
        self.assertIn("发布失败", edit_kwargs["embed"].title)
        self.assertIn("入服满 7 天", edit_kwargs["embed"].description)

    def test_case_label_has_no_raw_mention(self):
        """SelectOption.label 不能渲染 <@id> mention,不能包含原始 <@ 文本。"""
        from bottle.governance_panel import _case_label
        from governance.ledger import ViolationCase

        now = datetime.now(UTC)
        case = ViolationCase(
            target_id="b1",
            author_id="123456789",
            title="测试标题",
            content="内容",
            reporters=[],
            threshold_k=2,
            penalty_days=1,
            ban_until=now + timedelta(days=1),
            created_at=now,
            retention_until=now + timedelta(days=30),
        )
        label = _case_label(case)
        self.assertNotIn("<@", label)
        self.assertIn("生效中", label)

    async def test_remove_bottle_view_shows_preview_before_confirm(self):
        """下架瓶子下拉选完后必须先渲染完整正文预览,绝不直接下架。"""
        from unittest.mock import AsyncMock
        from bottle.governance_panel import ModRemoveBottleView

        svc = self.make_service()
        bottle = await svc.release(
            author_id="999", title="违规标题", content="这是一段需要风纪预览的正文",
            claim_deadline_days=7,
        )
        cog = SimpleNamespace(
            service_for=lambda gid: svc,
            can_moderate=lambda interaction, gid: True,
        )
        view = ModRemoveBottleView(
            cog, GUILD_ID, "mod1", [("available", bottle)], keyword="",
        )
        interaction = SimpleNamespace(
            guild_id=GUILD_ID,
            user=SimpleNamespace(id=111),
            data={"custom_id": "remove:pick", "values": [bottle.id]},
            response=SimpleNamespace(edit_message=AsyncMock()),
        )

        await view.interaction_check(interaction)

        # 选完瓶子不能直接下架,且编辑消息中必须带完整正文预览
        self.assertIsNotNone(svc.find_bottle(bottle.id))
        edit_kwargs = interaction.response.edit_message.await_args.kwargs
        embeds = edit_kwargs["embeds"]
        self.assertEqual(len(embeds), 2)
        self.assertIn("这是一段需要风纪预览的正文", embeds[1].fields[0].value)
        self.assertIn("<@999>", embeds[1].description)

    async def test_member_manage_paginates_blacklist_without_dumping_into_embed(self):
        """成员管理用 PaginatedView 分页展示黑名单:每页 10 人 + 翻页按钮,正文绝不堆全员名单。"""
        from unittest.mock import AsyncMock
        from bottle.governance_panel import MemberManageSelectView

        svc = self.make_service()
        for i in range(15):
            await svc.manual_ban(
                target_user_id=str(10000 + i), days=3, reason=f"理由{i}", actor_id="mod1",
            )
        cog = SimpleNamespace(
            service_for=lambda gid: svc,
            can_moderate=lambda interaction, gid: True,
        )
        view = MemberManageSelectView(cog, GUILD_ID, "mod1")
        private_msg = SimpleNamespace(id=555, edit=AsyncMock())
        interaction = SimpleNamespace(
            guild_id=GUILD_ID,
            guild=None,
            message=private_msg,
            response=SimpleNamespace(
                is_done=lambda: False,
                edit_message=AsyncMock(),
            ),
        )

        await view.show(interaction)

        custom_ids = [getattr(c, "custom_id", None) for c in view.children]
        self.assertIn("member:pick_banned", custom_ids)
        self.assertIn("member:pick", custom_ids)
        self.assertIn("page_next", custom_ids)
        banned_select = next(
            c for c in view.children if getattr(c, "custom_id", None) == "member:pick_banned"
        )
        self.assertEqual(len(banned_select.options), 10)
        self.assertEqual(view.total_pages, 2)
        # Embed 正文只写总数与简短引导,绝不把全员名单塞进正文(防超字限)
        embed = interaction.response.edit_message.await_args.kwargs["embeds"][0]
        self.assertIn("15 人", embed.title)
        self.assertNotIn("<@10000>", embed.description)


# ==================================================================
# 六、语义密度加权 + 打捞行为统计
# ==================================================================

class TestSemanticWeighting(_BottleGovernanceTestBase):
    """语义密度加权抽样 + exposures / skips / claims 三个计数。"""

    # ---- 纯函数:密度计算 ----

    def test_compute_densities_separates_similar_from_distinct(self):
        """同类向量密度显著高于异类;N<=1 时全 0(单个瓶子没有「同类」,不该被降权)。

        输入是已 L2 归一化的向量(余弦 = 点积),前三个互相高度相似、
        后两个与所有向量正交。
        """
        vectors = [
            [1.0, 0.0, 0.0],
            [0.9, 0.436, 0.0],
            [0.8, 0.6, 0.0],
            [0.0, 0.0, 1.0],
            [0.0, 1.0, 0.0],
        ]
        dens = compute_densities(vectors, 0.5)
        self.assertEqual(len(dens), 5)
        self.assertGreater(min(dens[:3]), max(dens[3:]))
        # v3 与所有向量正交 → 密度恒 0;v4 与 v2 余弦 0.6 > theta,故不是 0。
        self.assertEqual(dens[3], 0.0)
        self.assertEqual(compute_densities([[1.0, 0.0]], 0.5), [0.0])
        self.assertEqual(compute_densities([], 0.5), [])

    def test_compute_densities_identical_vectors_at_theta_zero(self):
        """theta=0 时完全相同的向量互相满相似,密度 = (1-0)/2。"""
        dens = compute_densities([[1.0, 0.0], [1.0, 0.0]], 0.0)
        self.assertAlmostEqual(dens[0], 0.5)
        self.assertAlmostEqual(dens[1], 0.5)

    def test_compute_densities_theta_truncates_orthogonal(self):
        """theta 高于所有相似度时密度全 0 —— 阈值截断是真的在起作用。"""
        vectors = [[1.0, 0.0], [0.6, 0.8], [0.0, 1.0]]
        self.assertEqual(compute_densities(vectors, 0.99), [0.0, 0.0, 0.0])

    # ---- 向后兼容 ----

    def test_old_json_without_new_fields_loads(self):
        """旧 bottle_data.json 没有 exposures / skips / claims / density 也能加载。"""
        old = {
            str(GUILD_ID): {
                "available": [
                    {
                        "id": "old-1",
                        "author_id": "author",
                        "title": "旧瓶子",
                        "content": "旧内容",
                        "claim_deadline_days": 7,
                        "created_at": "2026-12-01T00:00:00+00:00",
                    }
                ]
            }
        }
        (self.tmp / "bottle_data.json").write_text(json.dumps(old), encoding="utf-8")
        dm = BottleDataManager(data_dir=self.tmp)
        bottle = dm.ensure_guild(GUILD_ID).available[0]
        self.assertEqual(bottle.exposures, 0)
        self.assertEqual(bottle.skips, 0)
        self.assertEqual(bottle.claims, 0)
        self.assertEqual(bottle.density, 0.0)

    def test_default_weighting_config(self):
        """旧 3 字段 toml 无缝加载,weighting 走安全默认值。"""
        cfg = BottleConfig.model_validate(_base_cfg())
        self.assertTrue(cfg.weighting.enabled)
        self.assertEqual(cfg.weighting.theta, 0.50)
        self.assertEqual(cfg.weighting.alpha, 200.0)
        self.assertEqual(cfg.weighting.floor, 0.05)

    # ---- 权重 ----

    async def test_density_zero_keeps_uniform_weight(self):
        """没跑过 recompute_density 的池子权重恒 1 —— 行为与加权前完全一致。"""
        svc = self.make_service()
        await svc.release(author_id="a1", title="t", content="c", claim_deadline_days=7)
        self.assertEqual(svc._weight_of(svc._pool().available[0]), 1.0)

    async def test_weight_of_respects_floor(self):
        """密度极大时权重被 floor 兜住,不会把瓶子彻底抽不到。"""
        svc = self.make_service()
        await svc.release(author_id="a1", title="t", content="c", claim_deadline_days=7)
        bottle = svc._pool().available[0]
        bottle.density = 10.0
        # 1 / (1 + 200 * 10) = 0.0005 < floor 0.05
        self.assertAlmostEqual(svc._weight_of(bottle), 0.05)

    async def test_weight_of_disabled_returns_one(self):
        svc = self.make_service(weighting={"enabled": False})
        await svc.release(author_id="a1", title="t", content="c", claim_deadline_days=7)
        bottle = svc._pool().available[0]
        bottle.density = 10.0
        self.assertEqual(svc._weight_of(bottle), 1.0)

    # ---- 重算 ----

    async def test_recompute_density_writes_back(self):
        # 集成测试要真模型:项目 venv 没装 onnxruntime / 模型文件缺失时跳过,
        # 不能因为环境不全让整个测试套件红。
        from bottle.embedding import is_available
        if not is_available():
            self.skipTest("BGE 模型不可用(缺依赖或模型文件)")

        svc = self.make_service()
        for i in range(3):
            await svc.release(
                author_id=f"a{i}", title="求u妈妈收留", content="只吃pg不碰agy",
                claim_deadline_days=7,
            )
        await svc.release(
            author_id="a9", title="今天天气不错", content="随便写点什么",
            claim_deadline_days=7,
        )
        # 只有 3 个变化:那个「今天天气不错」与谁都不相似(低于 theta),密度算出来
        # 是 0,和默认值一样,不算变化 —— changed 统计的是「密度真的变了」的瓶子。
        self.assertEqual(await svc.recompute_density(), 3)
        dens = {b.title: b.density for b in svc._pool().available}
        self.assertGreater(dens["求u妈妈收留"], dens["今天天气不错"])
        self.assertEqual(dens["今天天气不错"], 0.0)

    async def test_recompute_density_disabled_is_noop(self):
        svc = self.make_service(weighting={"enabled": False})
        await svc.release(author_id="a1", title="t", content="c", claim_deadline_days=7)
        self.assertEqual(await svc.recompute_density(), 0)

    # ---- 抽样 ----

    async def test_weighted_draw_reduces_dense_bottle(self):
        """统计:高密度瓶子的被抽概率显著低于均匀随机。

        密度直接手写(不走 recompute)让断言完全可控。
        理论值:0.109 / (0.109 + 5*0.549) ≈ 3.8%,均匀是 16.7%。
        """
        svc = self.make_service()
        dense = await svc.release(
            author_id="a1", title="求u妈妈收留", content="只吃pg不碰agy",
            claim_deadline_days=7,
        )
        for i in range(5):
            await svc.release(
                author_id=f"a{i + 2}", title=f"随手{i}", content=f"今天天气不错{i}",
                claim_deadline_days=7,
            )
        for b in svc._pool().available:
            b.density = 0.0408 if b.id == dense.id else 0.0041

        counts = Counter()
        for _ in range(2000):
            res = await svc.draw_bottle(user_id="reader")
            counts[res.bottle.id] += 1
        # 断言放宽到均匀的一半(8.3%),给随机性留足余量
        self.assertLess(counts[dense.id] / 2000, 0.083)

    async def test_weighted_draw_keeps_candidate_count(self):
        """加权只改概率,不改候选集 —— drawable 必须与 count_available_for 同口径。"""
        svc = self.make_service()
        for i in range(4):
            await svc.release(
                author_id=f"a{i}", title=f"t{i}", content=f"c{i}", claim_deadline_days=7,
            )
        res = await svc.draw_bottle(user_id="reader")
        self.assertEqual(
            res.drawable,
            svc.count_available_for(exclude_author_id="reader") - 1,
        )

    # ---- 计数 ----

    async def test_draw_increments_exposures(self):
        svc = self.make_service()
        await svc.release(author_id="a1", title="t", content="c", claim_deadline_days=7)
        await svc.draw_bottle(user_id="reader")
        await svc.draw_bottle(user_id="reader")
        self.assertEqual(svc._pool().available[0].exposures, 2)

    async def test_inv_weight_accumulators_track_current_weight(self):
        """逆权重累加器 = Σ 1/w;降权瓶子的等效曝光必须大于它的原始曝光。"""
        svc = self.make_service()
        bottle = await svc.release(
            author_id="a1", title="t", content="c", claim_deadline_days=7,
        )
        pool = svc._pool()
        pool.available[0].density = 0.0408  # 权重 ≈ 1/(1+200*0.0408) ≈ 0.109

        await svc.draw_bottle(user_id="reader")
        self.assertTrue(await svc.record_skip(bottle_id=bottle.id))

        b = pool.available[0]
        w = svc._weight_of(b)
        self.assertEqual(b.exposures, 1)
        self.assertEqual(b.skips, 1)
        self.assertAlmostEqual(b.inv_weight_exposures, 1.0 / w)
        self.assertAlmostEqual(b.inv_weight_skips, 1.0 / w)
        # 去权重后等效曝光 > 原始曝光(被降权的瓶子在等权世界里本该被抽更多次)
        self.assertGreater(b.inv_weight_exposures, b.exposures)
        # 权重 1.0(未降权)时两者相等 —— 累加器不引入额外偏差
        pool.available[0].density = 0.0
        await svc.draw_bottle(user_id="reader")
        self.assertAlmostEqual(pool.available[0].inv_weight_exposures, 1.0 / w + 1.0)

    async def test_claim_increments_claims(self):
        svc = self.make_service()
        bottle = await svc.release(
            author_id="a1", title="t", content="c", claim_deadline_days=7,
        )
        await svc.claim(claimer_id="reader", bottle_id=bottle.id)
        self.assertEqual(svc._pool().claimed[0].claims, 1)

    async def test_record_skip_counts_and_tolerates_missing(self):
        svc = self.make_service()
        bottle = await svc.release(
            author_id="a1", title="t", content="c", claim_deadline_days=7,
        )
        self.assertTrue(await svc.record_skip(bottle_id=bottle.id))
        self.assertEqual(svc._pool().available[0].skips, 1)
        # 认领后不在海里 → False 且不抛(跳过已经发生,统计没记上不该让 UI 报错)
        await svc.claim(claimer_id="reader", bottle_id=bottle.id)
        self.assertFalse(await svc.record_skip(bottle_id=bottle.id))
        self.assertEqual(svc._pool().claimed[0].skips, 1)

# ==================================================================
# 七、正向反应按钮(纯统计采集阶段)
# ==================================================================


class TestReactionConfig(_BottleGovernanceTestBase):
    """配置层:[[reactions]] 默认值 / 边界校验 / 向后兼容。"""

    def test_old_three_field_toml_gets_default_reactions(self):
        """旧 3 字段 toml 无缝加载,自动拥有默认「💖 暖心」+「😂 欢乐」。"""
        (self.tmp / f"bottle_{GUILD_ID}.toml").write_text(
            "max_held_per_user = 3\n"
            "claim_deadline_days_default = 7\n"
            "sea_lifetime_days = 30\n",
            encoding="utf-8",
        )
        manager = TomlConfigManager(
            data_dir=self.tmp,
            filename_pattern="bottle_{guild_id}.toml",
            model_class=BottleConfig,
            doc_path=self.tmp / "doc.md",
        )
        cfg = manager.load(GUILD_ID)
        self.assertEqual(
            [(r.key, r.label) for r in cfg.reactions],
            [("warm", "💖 暖心"), ("funny", "😂 欢乐")],
        )

    def test_old_json_without_reaction_fields_loads(self):
        """旧 bottle_data.json 没有 reactions / inv_weight_reactions → 空字典。"""
        legacy = {
            str(GUILD_ID): {
                "available": [
                    {
                        "id": "22222222-2222-2222-2222-222222222222",
                        "author_id": "u1",
                        "title": "老瓶子",
                        "content": "内容",
                        "created_at": "2026-12-01T00:00:00+00:00",
                        "claim_deadline_days": 7,
                    }
                ]
            }
        }
        (self.tmp / "bottle_data.json").write_text(
            json.dumps(legacy, ensure_ascii=False), encoding="utf-8",
        )
        bottle = self._new_managers()[0].ensure_guild(GUILD_ID).available[0]
        self.assertEqual(bottle.reactions, {})
        self.assertEqual(bottle.inv_weight_reactions, {})

    def test_empty_reactions_means_disabled(self):
        """reactions = [] 合法(表示关闭反应按钮)。"""
        cfg = BottleConfig.model_validate(_base_cfg(reactions=[]))
        self.assertEqual(cfg.reactions, [])

    def test_custom_three_to_five_reactions_allowed(self):
        for count in (3, 4, 5):
            with self.subTest(count=count):
                cfg = BottleConfig.model_validate(_base_cfg(reactions=[
                    {"key": f"k{i}", "label": f"按钮 {i}"} for i in range(count)
                ]))
                self.assertEqual(len(cfg.reactions), count)

    def test_more_than_five_reactions_rejected(self):
        with self.assertRaises(ValidationError):
            BottleConfig.model_validate(_base_cfg(reactions=[
                {"key": f"k{i}", "label": f"按钮 {i}"} for i in range(6)
            ]))

    def test_duplicate_key_rejected(self):
        with self.assertRaises(ValidationError):
            BottleConfig.model_validate(_base_cfg(reactions=[
                {"key": "warm", "label": "A"},
                {"key": "warm", "label": "B"},
            ]))

    def test_invalid_key_rejected(self):
        for bad in ("", "   ", "暖心", "warm key", "warm!", "a" * 33):
            with self.subTest(key=bad):
                with self.assertRaises(ValidationError):
                    BottleConfig.model_validate(
                        _base_cfg(reactions=[{"key": bad, "label": "L"}])
                    )

    def test_empty_or_overlong_label_rejected(self):
        for bad in ("", "   ", "x" * 81):
            with self.subTest(label=bad):
                with self.assertRaises(ValidationError):
                    BottleConfig.model_validate(
                        _base_cfg(reactions=[{"key": "warm", "label": bad}])
                    )


class TestReactionRecording(_BottleGovernanceTestBase):
    """业务层:record_reaction 口径 + record_skip 与正向反馈的联动。"""

    async def test_record_reaction_dedupes_per_key(self):
        svc = self.make_service()
        bottle = await self._release(svc, "author")
        target = svc._pool().available[0]
        w = svc._weight_of(target)

        self.assertTrue(await svc.record_reaction(
            bottle_id=bottle.id, user_id="u1", reaction_key="warm"))
        self.assertTrue(await svc.record_reaction(
            bottle_id=bottle.id, user_id="u2", reaction_key="warm"))
        # 同一用户重复点同一 key:幂等返回 False,逆权重不重复累加
        self.assertFalse(await svc.record_reaction(
            bottle_id=bottle.id, user_id="u1", reaction_key="warm"))

        self.assertEqual(target.reactions["warm"], ["u1", "u2"])
        self.assertAlmostEqual(target.inv_weight_reactions["warm"], 2.0 / w)

    async def test_same_user_can_react_to_different_keys(self):
        svc = self.make_service()
        bottle = await self._release(svc, "author")
        target = svc._pool().available[0]
        w = svc._weight_of(target)

        self.assertTrue(await svc.record_reaction(
            bottle_id=bottle.id, user_id="u1", reaction_key="warm"))
        self.assertTrue(await svc.record_reaction(
            bottle_id=bottle.id, user_id="u1", reaction_key="funny"))

        self.assertEqual(target.reactions, {"warm": ["u1"], "funny": ["u1"]})
        self.assertAlmostEqual(target.inv_weight_reactions["warm"], 1.0 / w)
        self.assertAlmostEqual(target.inv_weight_reactions["funny"], 1.0 / w)

    async def test_inv_weight_reaction_uses_current_weight(self):
        svc = self.make_service()
        bottle = await self._release(svc, "author")
        target = svc._pool().available[0]
        target.density = 0.0408
        w = svc._weight_of(target)
        self.assertLess(w, 1.0)

        self.assertTrue(await svc.record_reaction(
            bottle_id=bottle.id, user_id="u1", reaction_key="warm"))
        self.assertAlmostEqual(target.inv_weight_reactions["warm"], 1.0 / w)

    async def test_record_reaction_rejects_unknown_key_self_and_missing_bottle(self):
        svc = self.make_service()
        bottle = await self._release(svc, "author")
        target = svc._pool().available[0]

        # 未配置的 key(配置热更新后旧视图上的按钮仍可能被点)→ False 不抛
        self.assertFalse(await svc.record_reaction(
            bottle_id=bottle.id, user_id="u1", reaction_key="not-configured"))
        # 作者自点(防御性保护)
        self.assertFalse(await svc.record_reaction(
            bottle_id=bottle.id, user_id="author", reaction_key="warm"))
        self.assertEqual(target.reactions, {})
        self.assertEqual(target.inv_weight_reactions, {})

        # 瓶子已不在 available(被认领 / 撤回 / 下架)
        await svc.claim(claimer_id="u1", bottle_id=bottle.id)
        self.assertFalse(await svc.record_reaction(
            bottle_id=bottle.id, user_id="u2", reaction_key="warm"))
        self.assertEqual(svc._pool().claimed[0].reactions, {})

    async def test_record_skip_ignores_user_who_already_reacted(self):
        svc = self.make_service()
        bottle = await self._release(svc, "author")
        target = svc._pool().available[0]
        w = svc._weight_of(target)

        # 未表态用户:正常累加 skips / inv_weight_skips
        self.assertTrue(await svc.record_skip(bottle_id=bottle.id, user_id="silent"))
        self.assertEqual(target.skips, 1)
        self.assertAlmostEqual(target.inv_weight_skips, 1.0 / w)

        # 已对该瓶子点过任一正向反应的用户:不冲抵,直接返回 False
        self.assertTrue(await svc.record_reaction(
            bottle_id=bottle.id, user_id="fan", reaction_key="funny"))
        self.assertFalse(await svc.record_skip(bottle_id=bottle.id, user_id="fan"))
        self.assertEqual(target.skips, 1)
        self.assertAlmostEqual(target.inv_weight_skips, 1.0 / w)

        # 不传 user_id:保持旧行为
        self.assertTrue(await svc.record_skip(bottle_id=bottle.id))
        self.assertEqual(target.skips, 2)

    async def test_weight_of_ignores_reactions(self):
        """纯统计采集阶段:反应记录绝不影响抽样权重。"""
        svc = self.make_service()
        bottle = await self._release(svc, "author")
        target = svc._pool().available[0]
        before = svc._weight_of(target)

        await svc.record_reaction(
            bottle_id=bottle.id, user_id="u1", reaction_key="warm")
        await svc.record_reaction(
            bottle_id=bottle.id, user_id="u2", reaction_key="funny")

        self.assertEqual(svc._weight_of(target), before)
        self.assertEqual(target.density, 0.0)


class _FakeDrawCog:
    """DrawBottleView 只用到 service_for,其余 cog 行为不在本组测试范围内。"""

    def __init__(self, svc: BottleService):
        self._svc = svc

    def service_for(self, guild_id: int) -> BottleService:
        return self._svc


class _FakeResponse:
    def __init__(self):
        self._done = False
        self.deferred = False
        self.sent: list[str] = []

    def is_done(self) -> bool:
        return self._done

    async def defer(self, **kwargs):
        self._done = True
        self.deferred = True

    async def send_message(self, content=None, **kwargs):
        self._done = True
        self.sent.append(content)

    async def edit_message(self, **kwargs):
        self._done = True


class _FakeInteraction:
    def __init__(self, user_id: str):
        # id 刻意保留字符串:UI 一律走 str(interaction.user.id),不要求是 snowflake
        self.user = SimpleNamespace(id=user_id)
        self.response = _FakeResponse()
        self.edits: list[dict] = []

    async def edit_original_response(self, **kwargs):
        self.edits.append(kwargs)


class TestDrawBottleViewReactions(_BottleGovernanceTestBase):
    """UI 层:按钮排布 / 点击行为 / 状态联动。"""

    async def _make_view(self, reactions=None):
        overrides = {} if reactions is None else {"reactions": reactions}
        svc = self.make_service(**overrides)
        first = await self._release(svc, "a1", "瓶子一")
        await self._release(svc, "a2", "瓶子二")
        view = DrawBottleView(_FakeDrawCog(svc), GUILD_ID, first.id)
        return svc, view, first

    async def test_default_two_reactions_sit_in_first_row(self):
        svc, view, _ = await self._make_view()
        rows = view.to_components()
        self.assertEqual([len(row["components"]) for row in rows], [5])
        self.assertEqual(
            [c["label"] for c in rows[0]["components"]],
            ["🤝 认领", "🎣 再捞一个", "💖 暖心", "😂 欢乐", "🚩 举报"],
        )
        self.assertEqual(
            [b.custom_id for b in view._reaction_buttons],
            ["bottle:react:warm", "bottle:react:funny"],
        )

    async def test_lock_reported_disables_buttons_and_wraps_row(self):
        svc, view, _ = await self._make_view()
        view._lock_reported("reader")
        self.assertTrue(view.claim.disabled)
        self.assertTrue(view.report.disabled)
        self.assertTrue(all(b.disabled for b in view._reaction_buttons))
        self.assertFalse(view.redraw.disabled)
        # 第一行满 5 个,「返回主界面」自动折到第二行 —— 不能因此抛异常
        rows = view.to_components()
        self.assertEqual([len(row["components"]) for row in rows], [5, 1])

    async def test_three_reactions_go_to_second_row(self):
        svc, view, _ = await self._make_view([
            {"key": "warm", "label": "💖 暖心"},
            {"key": "funny", "label": "😂 欢乐"},
            {"key": "useful", "label": "🛠 实用"},
        ])
        rows = view.to_components()
        self.assertEqual([len(row["components"]) for row in rows], [3, 3])
        self.assertEqual(
            [c["label"] for c in rows[0]["components"]],
            ["🤝 认领", "🎣 再捞一个", "🚩 举报"],
        )
        self.assertEqual(
            [c["label"] for c in rows[1]["components"]],
            ["💖 暖心", "😂 欢乐", "🛠 实用"],
        )

    async def test_zero_reactions_keeps_three_fixed_buttons(self):
        svc, view, _ = await self._make_view([])
        rows = view.to_components()
        self.assertEqual([len(row["components"]) for row in rows], [3])
        self.assertEqual(
            [c["label"] for c in rows[0]["components"]],
            ["🤝 认领", "🎣 再捞一个", "🚩 举报"],
        )
        self.assertEqual(view._reaction_buttons, [])

    async def test_reaction_click_records_and_advances_without_skip(self):
        svc, view, first = await self._make_view()
        # 模拟「按钮被置灰」的锁定态,验证翻页后恢复
        view.claim.disabled = True
        view.report.disabled = True
        for button in view._reaction_buttons:
            button.disabled = True

        interaction = _FakeInteraction("reader")
        await view._reaction_buttons[0].callback(interaction)

        target = next(b for b in svc._pool().available if b.id == first.id)
        self.assertEqual(target.reactions["warm"], ["reader"])
        self.assertEqual(target.skips, 0)
        self.assertEqual(target.inv_weight_skips, 0.0)
        self.assertNotEqual(view.bottle_id, first.id)
        self.assertIn(view.bottle_id, view.seen_ids)
        self.assertFalse(view.claim.disabled)
        self.assertFalse(view.report.disabled)
        self.assertTrue(all(not b.disabled for b in view._reaction_buttons))
        self.assertEqual(len(interaction.edits), 1)

    async def test_redraw_click_records_skip_with_user_id(self):
        svc, view, first = await self._make_view()
        interaction = _FakeInteraction("reader")
        await view.redraw.callback(interaction)

        target = next(b for b in svc._pool().available if b.id == first.id)
        self.assertEqual(target.skips, 1)
        self.assertNotEqual(view.bottle_id, first.id)

    async def test_redraw_after_reaction_does_not_count_skip(self):
        """UI 必须把 user_id 传给 record_skip,否则这个保护形同虚设。"""
        svc, view, first = await self._make_view()
        await svc.record_reaction(
            bottle_id=first.id, user_id="reader", reaction_key="warm")

        interaction = _FakeInteraction("reader")
        await view.redraw.callback(interaction)

        target = next(b for b in svc._pool().available if b.id == first.id)
        self.assertEqual(target.skips, 0)
        self.assertNotEqual(view.bottle_id, first.id)

    async def test_reaction_click_on_last_bottle_finishes_view(self):
        svc = self.make_service()
        only = await self._release(svc, "a1", "唯一的瓶子")
        view = DrawBottleView(_FakeDrawCog(svc), GUILD_ID, only.id)

        interaction = _FakeInteraction("reader")
        await view._reaction_buttons[0].callback(interaction)

        self.assertTrue(view._resolved)
        back = [c for c in view.children if c.label == "◀ 返回主界面"]
        self.assertEqual(len(back), 1)
        self.assertFalse(back[0].disabled)
        self.assertTrue(
            all(c.disabled for c in view.children if c is not back[0])
        )


# ==================================================================
# 七、给普通用户看的文案必须带名字
# ==================================================================
# Discord 网页端有时不把 <@id> 渲染成名字、只显示数字 ID,用户就对应不上人。
# 所以普通用户界面(打捞卡片 / 我发的 / 我捞的)在 mention 后面用括号再写一遍名字。
# 风纪与管理员面板、审计告警卡片刻意保持纯 mention,不在本组测试范围内。


class _FakeGuild:
    """只实现 resolve_display_names 用到的 get_member。"""

    def __init__(self, members: dict):
        self._members = members

    def get_member(self, uid: int):
        name = self._members.get(uid)
        return SimpleNamespace(display_name=name) if name else None


class _FakeClient:
    """只实现 get_user / fetch_user;fetch_user 可以配置成抛错或慢。"""

    def __init__(self, cached=None, fetched=None, fetch_error=None, fetch_delay=0.0):
        self._cached = cached or {}
        self._fetched = fetched or {}
        self._fetch_error = fetch_error
        self._fetch_delay = fetch_delay
        self.fetch_calls: list = []

    def get_user(self, uid: int):
        name = self._cached.get(uid)
        return SimpleNamespace(display_name=name) if name else None

    async def fetch_user(self, uid: int):
        self.fetch_calls.append(uid)
        if self._fetch_delay:
            await asyncio.sleep(self._fetch_delay)
        if self._fetch_error is not None:
            raise self._fetch_error
        name = self._fetched.get(uid)
        if name is None:
            raise RuntimeError(f"未知用户 {uid}")
        return SimpleNamespace(display_name=name)


def _ctx(client=None, guild=None):
    """resolve_display_names 只读 interaction 的 client / guild 两个属性。"""
    return SimpleNamespace(client=client, guild=guild)


class TestUserDisplay(unittest.IsolatedAsyncioTestCase):
    """user_display 的解析顺序与渲染口径。"""

    def test_label_without_name_is_bare_mention(self):
        from utility.user_display import user_label

        self.assertEqual(user_label("123"), "<@123>")
        self.assertEqual(user_label("123", {}), "<@123>")
        self.assertEqual(user_label("123", {"456": "别人"}), "<@123>")

    def test_label_appends_name_in_parentheses(self):
        from utility.user_display import user_label

        self.assertEqual(user_label("123", {"123": "火之蔓族"}), "<@123>(火之蔓族)")

    def test_label_escapes_markdown_in_nickname(self):
        """昵称是用户自己填的,不能让它改掉卡片排版。"""
        from utility.user_display import user_label

        self.assertEqual(
            user_label("123", {"123": "*粗体*_斜体_"}), r"<@123>(\*粗体\*\_斜体\_)"
        )

    async def test_guild_nickname_wins_over_cache_and_fetch(self):
        from utility.user_display import resolve_display_names

        client = _FakeClient(cached={1: "全局名"}, fetched={1: "fetch 来的名"})
        guild = _FakeGuild({1: "服务器昵称"})
        names = await resolve_display_names(_ctx(client, guild), ["1"])

        self.assertEqual(names, {"1": "服务器昵称"})
        self.assertEqual(client.fetch_calls, [])  # 走缓存就绝不发请求

    async def test_client_cache_wins_over_fetch(self):
        from utility.user_display import resolve_display_names

        client = _FakeClient(cached={1: "全局名"}, fetched={1: "fetch 来的名"})
        names = await resolve_display_names(_ctx(client, _FakeGuild({})), ["1"])

        self.assertEqual(names, {"1": "全局名"})
        self.assertEqual(client.fetch_calls, [])

    async def test_fetch_only_when_nothing_cached(self):
        from utility.user_display import resolve_display_names

        client = _FakeClient(fetched={1: "许愿者", 2: "认领者"})
        names = await resolve_display_names(_ctx(client, _FakeGuild({})), ["1", "2"])

        self.assertEqual(names, {"1": "许愿者", "2": "认领者"})
        self.assertEqual(sorted(client.fetch_calls), [1, 2])

    async def test_fetch_failure_degrades_to_no_name(self):
        """解析失败绝不能抛:调用方是渲染路径,抛了面板就打不开。"""
        from utility.user_display import resolve_display_names

        client = _FakeClient(fetch_error=RuntimeError("API 炸了"))
        names = await resolve_display_names(_ctx(client, _FakeGuild({})), ["1"])

        self.assertEqual(names, {})

    async def test_fetch_timeout_degrades_to_no_name(self):
        """详情页没 defer(3 秒响应限制),慢请求必须被截断而不是把交互拖死。"""
        from unittest.mock import patch

        from utility import user_display

        client = _FakeClient(fetched={1: "许愿者"}, fetch_delay=1.0)
        with patch.object(user_display, "_FETCH_TIMEOUT", 0.05):
            names = await user_display.resolve_display_names(
                _ctx(client, _FakeGuild({})), ["1"]
            )

        self.assertEqual(names, {})

    async def test_skips_invalid_and_duplicate_ids(self):
        from utility.user_display import resolve_display_names

        client = _FakeClient(fetched={1: "许愿者"})
        names = await resolve_display_names(
            _ctx(client, _FakeGuild({})), ["1", "1", None, "", "不是数字"]
        )

        self.assertEqual(names, {"1": "许愿者"})
        self.assertEqual(client.fetch_calls, [1])  # 去重后只发一次

    async def test_missing_client_and_guild_return_empty(self):
        """测试里的假交互 / DM 上下文没有 client 和 guild,必须安全返回空表。"""
        from utility.user_display import resolve_display_names

        self.assertEqual(await resolve_display_names(_ctx(), ["1"]), {})
        self.assertEqual(
            await resolve_display_names(_ctx(None, _FakeGuild({1: "昵称"})), ["1"]),
            {"1": "昵称"},
        )


class TestUserFacingStatusShowsNames(unittest.IsolatedAsyncioTestCase):
    """普通用户界面的三处渲染:我发的 / 我捞的 / 打捞卡片。"""

    def _bottle(self, **overrides):
        data = dict(author_id="100", title="标题", content="内容", claim_deadline_days=7)
        data.update(overrides)
        return Bottle(**data)

    def test_released_status_shows_claimer_name(self):
        """我发的:瓶子被捞走后,认领者必须带名字。"""
        from bottle.panel import _released_status

        bottle = self._bottle(claimer_id="200")
        short, detail = _released_status(bottle, "claimed", {"200": "认领者"})

        self.assertIn("<@200>(认领者)", detail)

    def test_claimed_status_shows_author_name_while_holding(self):
        """我捞的:认领中(未提交)也必须看得到许愿者是谁 —— 这条以前完全没有对方信息。"""
        from bottle.panel import _claimed_status

        bottle = self._bottle()
        short, detail = _claimed_status(bottle, "claimed", "200", {"100": "许愿者"})

        self.assertEqual(short, "🤝 我认领中")
        self.assertIn("<@100>(许愿者)", detail)

    def test_claimed_status_shows_author_name_when_pending_confirm(self):
        from bottle.panel import _claimed_status

        bottle = self._bottle(submitted_at=datetime.now(UTC))
        short, detail = _claimed_status(bottle, "claimed", "200", {"100": "许愿者"})

        self.assertEqual(short, "⏳ 待确认")
        self.assertIn("<@100>(许愿者)", detail)

    def test_claimed_status_shows_author_name_when_completed(self):
        from bottle.panel import _claimed_status

        bottle = self._bottle(claimer_id="200")
        short, detail = _claimed_status(bottle, "completed", "200", {"100": "许愿者"})

        self.assertEqual(short, "✅ 已完成")
        self.assertIn("<@100>(许愿者)", detail)

    def test_draw_embed_shows_author_name(self):
        from bottle.panel import _draw_embed

        embed = _draw_embed(self._bottle(), 3, {"100": "许愿者"})
        field = next(f for f in embed.fields if f.name == "发布者")

        self.assertEqual(field.value, "<@100>(许愿者)")

    def test_without_names_everything_stays_bare_mention(self):
        """解析不到名字时退回纯 mention,不能编造也不能炸。"""
        from bottle.panel import _claimed_status, _draw_embed, _released_status

        bottle = self._bottle(claimer_id="200")
        self.assertIn("<@200>", _released_status(bottle, "claimed")[1])
        self.assertIn("<@100>", _claimed_status(bottle, "claimed", "200")[1])
        self.assertNotIn("(", _draw_embed(bottle, 3).fields[0].value)


class _FakePanelInteraction:
    """列表 / 详情视图渲染用的假交互:带 client / guild(名字解析要走它们)。"""

    def __init__(self, client, guild, user_id: str = "100"):
        self.client = client
        self.guild = guild
        self.user = SimpleNamespace(id=user_id)
        self.message = SimpleNamespace(id=1)
        self.edits: list = []
        self.response = SimpleNamespace(
            is_done=lambda: False, edit_message=self._edit_message,
        )

    async def _edit_message(self, **kwargs):
        self.edits.append(kwargs)
        return SimpleNamespace(id=1)


class TestPanelViewsResolveNames(_BottleGovernanceTestBase):
    """端到端:视图必须真的把解析出来的名字传进渲染函数(纯函数测试守不住这条链路)。"""

    async def test_list_view_option_description_carries_peer_name(self):
        """我发的列表:下拉框不解析 mention,对方名字只能写在说明行。"""
        from bottle.panel import BottleListView

        svc = self.make_service()
        bottle = await self._release(svc, "100", "瓶子一")
        await svc.claim(claimer_id="200", bottle_id=bottle.id)

        view = BottleListView(
            _FakeDrawCog(svc), GUILD_ID,
            user_id="100", mode="released", scope="todo", page=0,
        )
        interaction = _FakePanelInteraction(
            _FakeClient(cached={200: "认领者"}), _FakeGuild({})
        )
        await view.show(interaction)

        select = next(c for c in view.children if isinstance(c, discord.ui.Select))
        self.assertEqual(select.options[0].description, "认领者:认领者")

    async def test_list_view_omits_description_when_name_unknown(self):
        """解析不到名字就不给说明行 —— 只放数字 ID 等于没加。"""
        from bottle.panel import BottleListView

        svc = self.make_service()
        bottle = await self._release(svc, "100", "瓶子一")
        await svc.claim(claimer_id="200", bottle_id=bottle.id)

        view = BottleListView(
            _FakeDrawCog(svc), GUILD_ID,
            user_id="100", mode="released", scope="todo", page=0,
        )
        interaction = _FakePanelInteraction(
            _FakeClient(fetch_error=RuntimeError("API 炸了")), _FakeGuild({})
        )
        await view.show(interaction)

        select = next(c for c in view.children if isinstance(c, discord.ui.Select))
        self.assertIsNone(select.options[0].description)

    async def test_detail_view_embed_carries_peer_name(self):
        """我捞的详情:认领中也要看得到许愿者是谁。"""
        from bottle.panel import BottleDetailView

        svc = self.make_service()
        bottle = await self._release(svc, "100", "瓶子一")
        await svc.claim(claimer_id="200", bottle_id=bottle.id)

        view = BottleDetailView(
            _FakeDrawCog(svc), GUILD_ID,
            user_id="200", mode="claimed", scope="todo", page=0, bottle_id=bottle.id,
        )
        interaction = _FakePanelInteraction(
            _FakeClient(cached={100: "许愿者"}), _FakeGuild({}), user_id="200"
        )
        await view.show(interaction)

        embed = interaction.edits[0]["embeds"][0]
        self.assertIn("<@100>(许愿者)", embed.description)


if __name__ == "__main__":
    unittest.main(verbosity=2)
