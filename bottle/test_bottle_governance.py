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
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import discord
from pydantic import ValidationError

from bottle.bottle_config import BottleConfig, BottleConfigError
from bottle.models import Bottle
from bottle.service import (
    BottleDataManager,
    BottleService,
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
