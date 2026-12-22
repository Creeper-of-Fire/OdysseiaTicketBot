"""7 天滚动活跃度 & 今日个人额度统计(per-guild + scope 隔离)。

文件:`data/governance_activity.json`,继承 AsyncGuildDataManager。

三条关键约定:

1. **日桶按 UTC+8 自然日切**。中国社区的「今天」不是 UTC 的今天 —— 用 UTC 会让
   额度在北京时间早上 8 点重置,用户会以为额度被吞了。
2. **对账式滚动清理**:每次读 / 写都按 `window_days` 重新算 cutoff 并删掉超期日桶,
   文件永远只含最近 window_days 天。不依赖任何后台清理任务,漏跑也不会涨爆。
3. **实例级 asyncio.Lock**:基类的 ensure_guild / save_data 不加锁,并发写必须自己串行。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import date, datetime, timedelta, timezone

from pydantic import BaseModel, Field

from utility.base_data_manager import AsyncGuildDataManager

from .policy import ActivitySnapshot

logger = logging.getLogger(__name__)

# 中国社区时区:今日额度按 UTC+8 自然日重置。
CN_TZ = timezone(timedelta(hours=8))

# record() 认识的四种事件。刻意用短字符串而不是枚举:落盘后是可读 JSON。
KIND_DRAW = "draw"
KIND_RELEASE = "release"
KIND_REPORT = "report"
KIND_DM = "dm"

_KINDS = (KIND_DRAW, KIND_RELEASE, KIND_REPORT, KIND_DM)


class DailyActivityBucket(BaseModel):
    """单日活跃度桶(key 是 UTC+8 的 "YYYY-MM-DD")。"""

    active_users: list[str] = Field(default_factory=list)
    draws: int = 0
    releases: int = 0
    reports: int = 0
    dms: int = 0
    user_draws: dict[str, int] = Field(default_factory=dict)
    user_releases: dict[str, int] = Field(default_factory=dict)
    user_reports: dict[str, int] = Field(default_factory=dict)


class ScopeActivity(BaseModel):
    """单个 scope(漂流瓶 / 许愿区)的全部日桶。"""

    days: dict[str, DailyActivityBucket] = Field(default_factory=dict)


class GuildActivity(BaseModel):
    """单 guild 的所有 scope。"""

    scopes: dict[str, ScopeActivity] = Field(default_factory=dict)


class ActivityDataManager(AsyncGuildDataManager[GuildActivity]):
    """活跃度数据管理器。

    覆写基类 load_data 只为把「丢弃坏文件」记进项目 logger(基类用 print)。
    治理数据坏掉时按空数据启动:额度统计退化成冷启动,比整个功能拒绝加载代价小。
    """

    DATA_FILENAME = "governance_activity.json"
    GUILD_MODEL = GuildActivity

    def __init__(self, data_dir: str | os.PathLike[str] | None = None, logger=None):
        """data_dir 仅供测试注入临时目录;生产走默认的 data/。

        传了 data_dir 就跳过基类构造里那次「读默认 data/ 目录」的加载 ——
        测试不该去碰真实数据文件(哪怕只是只读)。
        """
        self._defer_initial_load = data_dir is not None
        super().__init__(logger=logger)
        # 基类 _lock 只保护后台落盘;业务「读 → 改 → 写」必须自己串行。
        self._op_lock = asyncio.Lock()
        if data_dir is not None:
            self.file_path = os.path.join(str(data_dir), self.DATA_FILENAME)
            os.makedirs(str(data_dir), exist_ok=True)
            self.load_data()

    def load_data(self) -> None:
        """同步加载;任何读取 / 解析 / 校验失败都丢弃并记 error,不抛。"""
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
                "治理活跃度文件 %s 无法加载(%s: %s),已丢弃并按空数据启动。",
                self.file_path, type(e).__name__, e,
            )
            self.data = {}

    # ----- 内部工具 -----

    def _scope_activity(self, guild_id: int, scope: str) -> ScopeActivity:
        guild = self.ensure_guild(guild_id)
        if scope not in guild.scopes:
            guild.scopes[scope] = ScopeActivity()
        return guild.scopes[scope]

    @staticmethod
    def _parse_day(key: str) -> date | None:
        try:
            return date.fromisoformat(key)
        except ValueError:
            return None

    @classmethod
    def _prune_days(cls, scope_activity: ScopeActivity, window_days: int, today: date) -> None:
        """删掉所有早于 cutoff 的日桶(含无法解析的脏 key)。"""
        window = max(int(window_days), 1)
        cutoff = today - timedelta(days=window - 1)
        for key in list(scope_activity.days):
            day = cls._parse_day(key)
            if day is None:
                logger.warning("治理活跃度出现无法解析的日桶 key=%r,已按过期清理", key)
                del scope_activity.days[key]
                continue
            if day < cutoff:
                del scope_activity.days[key]

    # ----- 写入 -----

    async def record(
        self,
        *,
        guild_id: int,
        scope: str,
        user_id: str,
        kind: str,
        window_days: int = 7,
        now: datetime | None = None,
    ) -> None:
        """记一次交互(打捞 / 发瓶 / 举报 / 私信)。

        私信只计数、**不存任何内容** —— 这是范围红线:不做私信审查。
        """
        if kind not in _KINDS:
            raise ValueError(f"未知的活跃度事件 kind={kind!r},只接受 {_KINDS}")
        now = now or datetime.now(timezone.utc)
        today = now.astimezone(CN_TZ).date()

        async with self._op_lock:
            scope_activity = self._scope_activity(guild_id, scope)
            self._prune_days(scope_activity, window_days, today)
            bucket = scope_activity.days.setdefault(today.isoformat(), DailyActivityBucket())
            if user_id and user_id not in bucket.active_users:
                bucket.active_users.append(user_id)
            if kind == KIND_DRAW:
                bucket.draws += 1
                bucket.user_draws[user_id] = bucket.user_draws.get(user_id, 0) + 1
            elif kind == KIND_RELEASE:
                bucket.releases += 1
                bucket.user_releases[user_id] = bucket.user_releases.get(user_id, 0) + 1
            elif kind == KIND_REPORT:
                bucket.reports += 1
                bucket.user_reports[user_id] = bucket.user_reports.get(user_id, 0) + 1
            else:  # KIND_DM
                bucket.dms += 1
            await self.save_data()

    # ----- 读取 -----

    async def snapshot(
        self,
        *,
        guild_id: int,
        scope: str,
        pool_size: int,
        window_days: int = 7,
        now: datetime | None = None,
    ) -> ActivitySnapshot:
        """算出公式引擎需要的活跃度快照(读之前先做一次对账清理)。"""
        now = now or datetime.now(timezone.utc)
        today = now.astimezone(CN_TZ).date()
        window = max(int(window_days), 1)

        async with self._op_lock:
            scope_activity = self._scope_activity(guild_id, scope)
            self._prune_days(scope_activity, window, today)
            buckets = scope_activity.days
            today_key = today.isoformat()
            today_bucket = buckets.get(today_key)

            active_users: set[str] = set()
            total_draws = total_releases = total_reports = total_dms = 0
            days: list[date] = []
            for key, bucket in buckets.items():
                day = self._parse_day(key)
                if day is not None:
                    days.append(day)
                active_users.update(bucket.active_users)
                total_draws += bucket.draws
                total_releases += bucket.releases
                total_reports += bucket.reports
                total_dms += bucket.dms

            # 实际观测跨度:最早到最晚有多少天。冷启动只有 1 天数据时不能除以 7,
            # 否则均值被稀释成 1/7,所有「激增」判定全部失灵。
            if days:
                span = (max(days) - min(days)).days + 1
            else:
                span = 1
            observed_days = max(1, min(span, window))

            return ActivitySnapshot(
                pool_size=max(int(pool_size), 0),
                active_users_window=len(active_users),
                observed_days=observed_days,
                total_draws_window=total_draws,
                total_releases_window=total_releases,
                total_reports_window=total_reports,
                total_dms_window=total_dms,
                draws_today=today_bucket.draws if today_bucket else 0,
                releases_today=today_bucket.releases if today_bucket else 0,
                reports_today=today_bucket.reports if today_bucket else 0,
                dms_today=today_bucket.dms if today_bucket else 0,
            )

    async def user_today_counts(
        self,
        *,
        guild_id: int,
        scope: str,
        user_id: str,
        window_days: int = 7,
        now: datetime | None = None,
    ) -> dict[str, int]:
        """该用户今日(UTC+8)已用掉的额度:{"draws": n, "releases": n, "reports": n}。"""
        now = now or datetime.now(timezone.utc)
        today = now.astimezone(CN_TZ).date()

        async with self._op_lock:
            scope_activity = self._scope_activity(guild_id, scope)
            self._prune_days(scope_activity, window_days, today)
            bucket = scope_activity.days.get(today.isoformat())
            if bucket is None:
                return {"draws": 0, "releases": 0, "reports": 0}
            return {
                "draws": bucket.user_draws.get(user_id, 0),
                "releases": bucket.user_releases.get(user_id, 0),
                "reports": bucket.user_reports.get(user_id, 0),
            }
