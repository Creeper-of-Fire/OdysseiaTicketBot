"""功能禁言 + 举报权暂停 + 30 天滚动案卷账本(per-guild + scope 隔离)。

文件:`data/governance_ledger.json`,继承 AsyncGuildDataManager。

三条关键约定:

1. **所有时间字段必须 tz-aware UTC**,naive datetime 在模型层直接拒绝
   (同 bottle/models.py 的做法)—— 不做「当作 UTC」的猜测兜底,那会掩盖数据问题。
2. **单一真相源计数**:违规次数 / 误报次数永远从 cases 现算,绝不另存计数器。
   另存一份就等于两套真相,撤销案卷时必然对不上。
3. **对账式过期**:每次读 / 写都跑一遍 prune —— 过期封禁、过期举报冷却、
   超过 retention_until 的旧案卷(含举报人 ID)自动消失,不需要后台任务。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from pydantic import BaseModel, Field, field_validator

from utility.base_data_manager import AsyncGuildDataManager

logger = logging.getLogger(__name__)

# 封禁来源
SOURCE_AUTO_REPORT = "auto_report"
SOURCE_MANUAL = "manual"


def _reject_naive(value: datetime | None, field_name: str) -> datetime | None:
    if value is not None and (value.tzinfo is None or value.tzinfo.utcoffset(value) is None):
        raise ValueError(
            f"时间字段 {field_name} 必须是 tz-aware datetime,"
            f"收到 naive 时间戳 {value.isoformat()!r}。"
        )
    return value


class ReportRecord(BaseModel):
    """案卷里的单条举报(**仅风纪 / 管理员可见,绝不向被封禁者展示**)。"""

    reporter_id: str
    reason: str
    reported_at: datetime

    @field_validator("reported_at")
    @classmethod
    def _check_reported_at(cls, value: datetime) -> datetime:
        return _reject_naive(value, "reported_at")


class BanRecord(BaseModel):
    """一条生效中的功能禁言。"""

    user_id: str
    until: datetime
    reason: str
    source: str = SOURCE_AUTO_REPORT
    case_id: str | None = None
    created_at: datetime
    created_by: str  # "system" 或风纪 user_id

    @field_validator("until", "created_at")
    @classmethod
    def _check_times(cls, value: datetime) -> datetime:
        return _reject_naive(value, "ban time")


class ReportMuteRecord(BaseModel):
    """举报权暂停(恶意误报反噬)。"""

    user_id: str
    until: datetime
    reason: str
    created_at: datetime

    @field_validator("until", "created_at")
    @classmethod
    def _check_times(cls, value: datetime) -> datetime:
        return _reject_naive(value, "report mute time")


class ViolationCase(BaseModel):
    """一宗违规案卷(滚动窗口内临时留档,到期自动撤销举报人 ID)。"""

    case_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    target_id: str          # bottle_id
    author_id: str
    title: str
    content: str            # 原文快照,防止后续找不到原文
    reporters: list[ReportRecord] = Field(default_factory=list)
    threshold_k: int
    penalty_days: int
    ban_until: datetime
    created_at: datetime
    retention_until: datetime
    revoked: bool = False
    revoked_as_false_positive: bool = False
    revoked_by: str | None = None
    revoked_at: datetime | None = None

    @field_validator("ban_until", "created_at", "retention_until", "revoked_at")
    @classmethod
    def _check_times(cls, value: datetime | None) -> datetime | None:
        return _reject_naive(value, "case time")


class ScopeLedger(BaseModel):
    """单个 scope 的完整账本。"""

    active_bans: dict[str, BanRecord] = Field(default_factory=dict)
    report_mutes: dict[str, ReportMuteRecord] = Field(default_factory=dict)
    cases: list[ViolationCase] = Field(default_factory=list)
    alert_cooldowns: dict[str, datetime] = Field(default_factory=dict)

    @field_validator("alert_cooldowns")
    @classmethod
    def _check_cooldowns(cls, value: dict[str, datetime]) -> dict[str, datetime]:
        for key, dt in value.items():
            _reject_naive(dt, f"alert_cooldowns[{key}]")
        return value


class GuildLedger(BaseModel):
    """单 guild 的所有 scope。"""

    scopes: dict[str, ScopeLedger] = Field(default_factory=dict)


@dataclass(frozen=True)
class RevokeOutcome:
    """一次误判撤销的结果:案卷 + 是否连带解除了封禁。"""

    case: ViolationCase
    lifted_ban: BanRecord | None


class LedgerDataManager(AsyncGuildDataManager[GuildLedger]):
    """禁言 / 举报冷却 / 案卷账本管理器。"""

    DATA_FILENAME = "governance_ledger.json"
    GUILD_MODEL = GuildLedger

    def __init__(self, data_dir: str | os.PathLike[str] | None = None, logger=None):
        """data_dir 仅供测试注入临时目录;生产走默认的 data/。

        传了 data_dir 就跳过基类构造里那次「读默认 data/ 目录」的加载 ——
        测试不该去碰真实数据文件(哪怕只是只读)。
        """
        self._defer_initial_load = data_dir is not None
        super().__init__(logger=logger)
        self._op_lock = asyncio.Lock()
        if data_dir is not None:
            self.file_path = os.path.join(str(data_dir), self.DATA_FILENAME)
            os.makedirs(str(data_dir), exist_ok=True)
            self.load_data()

    def load_data(self) -> None:
        """同步加载;任何读取 / 解析 / 校验失败都丢弃并记 error,不抛。

        丢弃意味着所有封禁记录消失 —— 必须是 error 级日志,不能静默。
        """
        if getattr(self, "_defer_initial_load", False):
            self._defer_initial_load = False
            self.data = {}
            return
        if not os.path.exists(self.file_path):
            self.data = {}
            return
        try:
            with open(self.file_path, "r", encoding="utf-8") as f:
                content = f.read()
            if not content.strip():
                raise ValueError("文件为空(可能是写入中断)")
            raw = json.loads(content)
            if not isinstance(raw, dict):
                raise ValueError(f"顶层必须是 dict,实际是 {type(raw).__name__}")
            self.data = self._adapter.validate_python(raw)
        except Exception as e:
            self.logger.error(
                "治理账本文件 %s 无法加载(%s: %s),已丢弃并按空数据启动。",
                self.file_path, type(e).__name__, e,
            )
            self.data = {}

    # ----- 内部工具 -----

    def _scope_ledger(self, guild_id: int, scope: str) -> ScopeLedger:
        guild = self.ensure_guild(guild_id)
        if scope not in guild.scopes:
            guild.scopes[scope] = ScopeLedger()
        return guild.scopes[scope]

    @staticmethod
    def _prune(scope_ledger: ScopeLedger, now: datetime, rolling_window_days: int) -> None:
        """对账式过期:封禁 / 举报冷却 / 案卷 / 告警冷却一起清。"""
        for user_id in [
            uid for uid, ban in scope_ledger.active_bans.items() if ban.until <= now
        ]:
            del scope_ledger.active_bans[user_id]

        for user_id in [
            uid for uid, mute in scope_ledger.report_mutes.items() if mute.until <= now
        ]:
            del scope_ledger.report_mutes[user_id]

        scope_ledger.cases = [
            case for case in scope_ledger.cases if case.retention_until > now
        ]

        # 告警冷却记录本身没有 until,按滚动窗口回收,避免无限增长。
        stale_before = now - timedelta(days=max(int(rolling_window_days), 1))
        for key in [
            k for k, sent_at in scope_ledger.alert_cooldowns.items() if sent_at <= stale_before
        ]:
            del scope_ledger.alert_cooldowns[key]

    async def _locked_scope(
        self, guild_id: int, scope: str, now: datetime | None, rolling_window_days: int
    ) -> ScopeLedger:
        """进入锁 + 先 prune 再返回 scope 账本。所有读写都必须走这里。"""
        now = now or datetime.now(timezone.utc)
        async with self._op_lock:
            scope_ledger = self._scope_ledger(guild_id, scope)
            self._prune(scope_ledger, now, rolling_window_days)
            return scope_ledger

    # ----- 封禁 -----

    async def get_ban(
        self, guild_id: int, scope: str, user_id: str, *, now: datetime | None = None,
        rolling_window_days: int = 30,
    ) -> BanRecord | None:
        scope_ledger = await self._locked_scope(guild_id, scope, now, rolling_window_days)
        return scope_ledger.active_bans.get(user_id)

    async def list_active_bans(
        self, guild_id: int, scope: str, *, now: datetime | None = None,
        rolling_window_days: int = 30, limit: int | None = None,
    ) -> list[BanRecord]:
        """按拉黑时间倒序返回当前生效中的黑名单记录(先做对账清理)。"""
        scope_ledger = await self._locked_scope(guild_id, scope, now, rolling_window_days)
        bans = sorted(
            scope_ledger.active_bans.values(),
            key=lambda b: b.created_at,
            reverse=True,
        )
        return bans[:limit] if limit is not None else bans

    async def set_ban(
        self,
        guild_id: int,
        scope: str,
        *,
        user_id: str,
        until: datetime,
        reason: str,
        source: str = SOURCE_AUTO_REPORT,
        case_id: str | None = None,
        created_by: str = "system",
        now: datetime | None = None,
        rolling_window_days: int = 30,
    ) -> BanRecord:
        """写入 / 覆盖一条功能禁言。

        已有更晚的封禁时**不缩短**(取 until 的较大值)—— 阶梯加罚不能反过来
        变成提前解禁。
        """
        now = now or datetime.now(timezone.utc)
        async with self._op_lock:
            scope_ledger = self._scope_ledger(guild_id, scope)
            self._prune(scope_ledger, now, rolling_window_days)
            existing = scope_ledger.active_bans.get(user_id)
            effective_until = until
            if existing is not None and existing.until > until:
                effective_until = existing.until
            record = BanRecord(
                user_id=user_id,
                until=effective_until,
                reason=reason,
                source=source,
                case_id=case_id,
                created_at=now,
                created_by=created_by,
            )
            scope_ledger.active_bans[user_id] = record
            await self.save_data()
            return record

    async def lift_ban(
        self, guild_id: int, scope: str, user_id: str, *, now: datetime | None = None,
        rolling_window_days: int = 30,
    ) -> BanRecord | None:
        """提前解封(保留案卷污点)。返回被解除的那条记录,没有则 None。"""
        now = now or datetime.now(timezone.utc)
        async with self._op_lock:
            scope_ledger = self._scope_ledger(guild_id, scope)
            self._prune(scope_ledger, now, rolling_window_days)
            record = scope_ledger.active_bans.pop(user_id, None)
            if record is not None:
                await self.save_data()
            return record

    # ----- 举报权冷却 -----

    async def get_report_mute(
        self, guild_id: int, scope: str, user_id: str, *, now: datetime | None = None,
        rolling_window_days: int = 30,
    ) -> ReportMuteRecord | None:
        scope_ledger = await self._locked_scope(guild_id, scope, now, rolling_window_days)
        return scope_ledger.report_mutes.get(user_id)

    async def set_report_mute(
        self,
        guild_id: int,
        scope: str,
        *,
        user_id: str,
        until: datetime,
        reason: str,
        now: datetime | None = None,
        rolling_window_days: int = 30,
    ) -> ReportMuteRecord:
        now = now or datetime.now(timezone.utc)
        async with self._op_lock:
            scope_ledger = self._scope_ledger(guild_id, scope)
            self._prune(scope_ledger, now, rolling_window_days)
            record = ReportMuteRecord(
                user_id=user_id, until=until, reason=reason, created_at=now,
            )
            scope_ledger.report_mutes[user_id] = record
            await self.save_data()
            return record

    # ----- 案卷 -----

    async def add_case(
        self,
        guild_id: int,
        scope: str,
        *,
        target_id: str,
        author_id: str,
        title: str,
        content: str,
        reporters: list[ReportRecord],
        threshold_k: int,
        penalty_days: int,
        ban_until: datetime,
        now: datetime | None = None,
        rolling_window_days: int = 30,
    ) -> ViolationCase:
        """建案卷。retention_until = max(创建 + 滚动窗口, 封禁到期 + 7 天)。"""
        now = now or datetime.now(timezone.utc)
        retention_until = max(
            now + timedelta(days=max(int(rolling_window_days), 1)),
            ban_until + timedelta(days=7),
        )
        case = ViolationCase(
            target_id=target_id,
            author_id=author_id,
            title=title,
            content=content,
            reporters=list(reporters),
            threshold_k=threshold_k,
            penalty_days=penalty_days,
            ban_until=ban_until,
            created_at=now,
            retention_until=retention_until,
        )
        async with self._op_lock:
            scope_ledger = self._scope_ledger(guild_id, scope)
            self._prune(scope_ledger, now, rolling_window_days)
            scope_ledger.cases.append(case)
            await self.save_data()
            return case

    async def list_cases(
        self, guild_id: int, scope: str, *, now: datetime | None = None,
        rolling_window_days: int = 30, limit: int | None = None,
    ) -> list[ViolationCase]:
        """按创建时间倒序返回留档中的案卷。"""
        scope_ledger = await self._locked_scope(guild_id, scope, now, rolling_window_days)
        cases = sorted(scope_ledger.cases, key=lambda c: c.created_at, reverse=True)
        return cases[:limit] if limit is not None else cases

    async def get_case(
        self, guild_id: int, scope: str, case_id: str, *, now: datetime | None = None,
        rolling_window_days: int = 30,
    ) -> ViolationCase | None:
        scope_ledger = await self._locked_scope(guild_id, scope, now, rolling_window_days)
        return next((c for c in scope_ledger.cases if c.case_id == case_id), None)

    async def revoke_case(
        self,
        guild_id: int,
        scope: str,
        *,
        case_id: str,
        actor_id: str,
        as_false_positive: bool,
        now: datetime | None = None,
        rolling_window_days: int = 30,
    ) -> RevokeOutcome | None:
        """撤销案卷(污点清零)+ 连带解除该案卷带来的封禁。

        as_false_positive=True 时,案卷里所有举报人都会被计入误报
        (count_false_reports 是单一真相源,这里只改标记)。
        """
        now = now or datetime.now(timezone.utc)
        async with self._op_lock:
            scope_ledger = self._scope_ledger(guild_id, scope)
            self._prune(scope_ledger, now, rolling_window_days)
            case = next((c for c in scope_ledger.cases if c.case_id == case_id), None)
            if case is None:
                return None
            case.revoked = True
            case.revoked_as_false_positive = as_false_positive
            case.revoked_by = actor_id
            case.revoked_at = now

            lifted: BanRecord | None = None
            ban = scope_ledger.active_bans.get(case.author_id)
            if ban is not None and ban.case_id == case_id:
                lifted = scope_ledger.active_bans.pop(case.author_id)
            await self.save_data()
            return RevokeOutcome(case=case, lifted_ban=lifted)

    # ----- 单一真相源计数(纯内存读,不加锁) -----

    @staticmethod
    def _count_active_violations(
        scope_ledger: ScopeLedger, user_id: str, now: datetime, window_days: int,
    ) -> int:
        since = now - timedelta(days=max(int(window_days), 1))
        return sum(
            1
            for case in scope_ledger.cases
            if case.author_id == user_id and not case.revoked and case.created_at >= since
        )

    @staticmethod
    def _count_false_reports(
        scope_ledger: ScopeLedger, user_id: str, now: datetime, window_days: int,
    ) -> int:
        since = now - timedelta(days=max(int(window_days), 1))
        return sum(
            1
            for case in scope_ledger.cases
            if case.revoked_as_false_positive
            and case.created_at >= since
            and any(r.reporter_id == user_id for r in case.reporters)
        )

    def count_active_violations(
        self, guild_id: int, scope: str, user_id: str, *, now: datetime, window_days: int,
    ) -> int:
        """滚动窗口内该作者**未撤销**的案卷数。"""
        return self._count_active_violations(
            self._scope_ledger(guild_id, scope), user_id, now, window_days
        )

    def count_false_reports(
        self, guild_id: int, scope: str, user_id: str, *, now: datetime, window_days: int,
    ) -> int:
        """滚动窗口内该用户参与且被翻案成误报的举报次数。"""
        return self._count_false_reports(
            self._scope_ledger(guild_id, scope), user_id, now, window_days
        )

    async def overview(
        self, guild_id: int, scope: str, *, now: datetime | None = None,
        rolling_window_days: int = 30,
    ) -> dict[str, int]:
        """风纪概况:先跑一遍对账清理,再返回当前生效的各类记录数量。"""
        scope_ledger = await self._locked_scope(guild_id, scope, now, rolling_window_days)
        return {
            "active_bans": len(scope_ledger.active_bans),
            "report_mutes": len(scope_ledger.report_mutes),
            "cases": len(scope_ledger.cases),
        }

    # ----- 误报反噬(自动暂停举报权) -----

    async def escalate_false_reporters(
        self,
        guild_id: int,
        scope: str,
        *,
        reporter_ids: list[str],
        threshold: int,
        mute_days: int,
        now: datetime | None = None,
        rolling_window_days: int = 30,
    ) -> list[ReportMuteRecord]:
        """误判翻案后对涉及的举报人计数,达阈值且不在冷却中的自动暂停举报权。

        返回**本次新产生**的冷却记录(已经在冷却中的不重复写,也不重复告警)。
        """
        now = now or datetime.now(timezone.utc)
        newly_muted: list[ReportMuteRecord] = []
        async with self._op_lock:
            scope_ledger = self._scope_ledger(guild_id, scope)
            self._prune(scope_ledger, now, rolling_window_days)
            for reporter_id in dict.fromkeys(reporter_ids):
                count = self._count_false_reports(
                    scope_ledger, reporter_id, now, rolling_window_days
                )
                if count < threshold or reporter_id in scope_ledger.report_mutes:
                    continue
                record = ReportMuteRecord(
                    user_id=reporter_id,
                    until=now + timedelta(days=max(int(mute_days), 1)),
                    reason=(
                        f"近 {rolling_window_days} 天参与误判翻案 {count} 次,"
                        "举报权自动暂停"
                    ),
                    created_at=now,
                )
                scope_ledger.report_mutes[reporter_id] = record
                newly_muted.append(record)
            if newly_muted:
                await self.save_data()
            return newly_muted

    # ----- 告警冷却 -----

    async def should_send_alert(
        self,
        guild_id: int,
        scope: str,
        alert_key: str,
        *,
        cooldown_minutes: int,
        now: datetime | None = None,
        rolling_window_days: int = 30,
    ) -> bool:
        """同一种异常在冷却期内不重复 @风纪。返回 True 表示这次可以发。"""
        now = now or datetime.now(timezone.utc)
        async with self._op_lock:
            scope_ledger = self._scope_ledger(guild_id, scope)
            self._prune(scope_ledger, now, rolling_window_days)
            last = scope_ledger.alert_cooldowns.get(alert_key)
            if last is not None and now - last < timedelta(minutes=max(int(cooldown_minutes), 1)):
                return False
            scope_ledger.alert_cooldowns[alert_key] = now
            await self.save_data()
            return True
