"""bottle 业务层。

操作单 guild 的 5 池子(available / claimed / completed / dormant / expired)。

并发模型:所有写操作(release / claim / submit_completion / reject_completion /
complete / abandon / withdraw / expire_bottle / recycle_stale / revive_all)的
"读 → 校验 → 写" 全程在 BottleService 实例级 asyncio.Lock 内完成。
注意 AsyncGuildDataManager 的 ensure_guild / save_data **不持有任何锁**(基类只在
后台落盘任务里用 self._lock),所以并发安全必须由 service 自己保证。

权限 / 状态判定只有一份实现:私有 `_check_*` 返回结构化结论,
`can_*`(bool,UI 层的唯一真相源)与各写操作都复用它 —— UI / service 不会各判各的。

对外只暴露意图清晰的方法 + 1 个回收入口。recycle_loop 在 cog 持有,不在 service 里。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import NoReturn, Optional

from governance.activity import (
    KIND_DM,
    KIND_DRAW,
    KIND_RELEASE,
    KIND_REPORT,
    ActivityDataManager,
)
from governance.ledger import (
    SOURCE_AUTO_REPORT,
    SOURCE_MANUAL,
    BanRecord,
    LedgerDataManager,
    ReportMuteRecord,
    ReportRecord,
    ViolationCase,
)
from governance.policy import (
    ActivitySnapshot,
    AnomalyAlert,
    EffectivePolicy,
    UserGovernanceStatus,
    compute_effective_policy,
    compute_penalty_days,
    compute_user_report_quota,
    detect_anomalies,
)
from utility.base_data_manager import AsyncGuildDataManager
from .bottle_config import MAX_DAYS, BottleConfig
from .embedding import embed_texts
from .models import Bottle, BottleReportRecord, GuildBottlePool

logger = logging.getLogger(__name__)

# 治理数据按 guild_id + scope 隔离;漂流瓶固定用这个 scope,
# 未来许愿区接同一套基础设施时用 scope="wish"。
GOVERNANCE_SCOPE = "bottle"

# 手动封禁天数范围(面板弹窗与服务层共用同一个界,避免「能填但被拒」)。
MANUAL_BAN_MIN_DAYS = 1
MANUAL_BAN_MAX_DAYS = 365

# 治理文案里的时间统一按中国社区时区渲染(与活跃度日桶口径一致)。
_CN_TZ = timezone(timedelta(hours=8))


def _fmt_cn(dt: datetime) -> str:
    return dt.astimezone(_CN_TZ).strftime("%Y-%m-%d %H:%M(UTC+8)")


# 池子的**唯一**遍历顺序。凡是"遍历所有池子"的地方(list_bottles,以及经由它的
# _locate / get_counts)都从这里取,不各自硬编码一份元组 —— 加池子时漏改一处
# 就等于多一套真相。
_POOL_NAMES = ("available", "claimed", "completed", "dormant", "expired")

# 管理员手动过期能作用的池子:除 expired 外全部。expired 里的瓶子已经没有
# "可过期"的动作,再挪一次只会让 admin 以为操作生效了。
_EXPIRABLE_POOL_NAMES = tuple(name for name in _POOL_NAMES if name != "expired")

# 许愿者可以撤回的池子(语义白名单,不是遍历):available / claimed / dormant
# 的瓶子都还捏在许愿者手里;completed 已完成、expired 已撤回过,一律 _BAD_STATE。
_WITHDRAWABLE_POOL_NAMES = ("available", "claimed", "dormant")


# ============= 语义密度(纯函数,无 discord / 无 IO,可单测) =============


def compute_densities(vectors: list[list[float]], theta: float) -> list[float]:
    """对一组 **L2 归一化**向量算语义密度:Σ_j max(0, sim_ij - theta) / N。

    密度同时含两个信息 ——「有多少邻居」和「邻居多像」,所以它天然处理
    「同类被分成好几个小簇」的情况:不需要聚类、不需要 k、不需要阈值判定,
    只要簇内相似,密度就高。

    输入必须已经 L2 归一化(embed_texts 保证),这样余弦 = 点积。
    用 numpy 矩阵乘法而不是纯 Python 双重循环:203 瓶 × 512 维在纯 Python 下
    要几秒,矩阵乘法是毫秒级;池子涨到千级时差距会拉到一个数量级以上。

    N <= 1 时全 0(单个瓶子没有「同类」可言,不该被降权)。
    """
    n = len(vectors)
    if n <= 1:
        return [0.0] * n

    import numpy as np

    matrix = np.asarray(vectors, dtype=np.float32)
    sim = matrix @ matrix.T
    np.fill_diagonal(sim, 0.0)
    excess = np.clip(sim - theta, 0.0, None)
    return (excess.sum(axis=1) / n).tolist()


# ============= 错误类型 =============

class BottleError(Exception):
    """bottle 业务错误基类。"""


class BottleNotFound(BottleError):
    """瓶子不在预期池子 / ID 不存在。"""


class SelfClaimNotAllowed(BottleError):
    """不能认领自己发布的瓶子。"""


class HeldLimitReached(BottleError):
    """用户同时持有瓶子上限达到 max_held_per_user。"""


class PermissionDenied(BottleError):
    """权限不足(含 expire_bottle 的 actor_is_admin=False)。"""


class InvalidBottleArgument(BottleError):
    """参数非法(天数越界等)。"""


class InvalidBottleState(BottleError):
    """瓶子当前状态不允许该操作(重复提交 / 未提交就打回 / 撤回已完成的 / 撤回已撤回的)。"""


class BottleDataCorrupted(BottleError):
    """数据文件损坏 / 内存状态不一致。"""


class UserBannedError(BottleError):
    """用户处于功能禁言期,任何业务操作统一被拒。"""


class MemberTooNewError(BottleError):
    """入服天数不足(发瓶 / 举报门槛)。"""


class QuotaExceededError(BottleError):
    """触达动态额度上限(每日发瓶 / 在海数量 / 每日打捞)。"""


class ReportNotAllowedError(BottleError):
    """当前不允许举报(自举报 / 重复举报 / 举报权暂停 / 额度用尽)。"""


# ============= 判定结论(私有) =============

# `_check_*` 的结论。can_*(bool)与写操作(抛异常)共用同一份判定,
# 判定只实现一次,不存在两套真相。
_ALLOW = "allow"
_NOT_FOUND = "not_found"   # 瓶子不存在 / 不在预期池子 → BottleNotFound
_BAD_STATE = "bad_state"   # 位置对但状态标记不允许 → InvalidBottleState
_DENIED = "denied"         # 身份不匹配 → PermissionDenied


@dataclass(frozen=True)
class _Verdict:
    """一次判定的结论 + 命中位置(写操作用它挪池子,免得二次查找)。"""

    reason: str
    pool_name: str | None = None
    bottle: Bottle | None = None

    @property
    def ok(self) -> bool:
        return self.reason == _ALLOW


# ============= recycle 结果(公开) =============

@dataclass(frozen=True)
class RecycleResult:
    """一次 recycle_stale() 的结果。

    两个计数刻意分开:它们是两种不同的事件(认领超时回海 vs 海里超期沉睡),
    合成一个数字会让日志 / 运维看不出到底发生了什么。
    """

    reclaimed: int  # 认领超时回海的数量
    sunk: int       # 海里超期沉入 dormant 的数量


@dataclass(frozen=True)
class ReviveResult:
    """一次 revive_all() 的结果。

    激活受「单人同时在海上限」约束,可能只激活一部分 —— 剩下的仍在沉睡池,
    调用方必须把 remaining_dormant 如实告诉用户,不能只报「已激活 N 个」。
    """

    revived: int
    remaining_dormant: int


@dataclass(frozen=True)
class DrawResult:
    """一次 draw_bottle() 的结果。

    bottle 为 None 表示海里没有该用户能捞的瓶子(此时**不扣**打捞额度)。
    drawable 是「除了刚捞到的这个,还能捞到几个」。
    """

    bottle: Bottle | None
    drawable: int


@dataclass(frozen=True)
class ReportResult:
    """一次 report_bottle() 的结果。

    triggered_removal=True 时 case / ban 非空,由调用层负责:
    DM 通知作者(**不含举报人 ID**)+ 推送静默留档 / 异常告警。
    """

    triggered_removal: bool
    current_reports: int
    threshold: int
    bottle: Bottle
    author_id: str
    case: ViolationCase | None = None
    ban: BanRecord | None = None
    should_escalate: bool = False
    anomalies: tuple[AnomalyAlert, ...] = ()


@dataclass(frozen=True)
class UserRecord:
    """风纪面板「查用户记录」的数据。"""

    user_id: str
    ban: BanRecord | None
    report_mute: ReportMuteRecord | None
    cases: list[ViolationCase]
    violation_count: int
    false_report_count: int


@dataclass(frozen=True)
class RevokeResult:
    """一次误判撤销的结果。

    newly_muted 是本次因为误报达到阈值而被自动暂停举报权的举报人 ——
    调用层据此推送异常告警。
    """

    case: ViolationCase
    lifted_ban: BanRecord | None
    newly_muted: list[ReportMuteRecord]


# ============= DataManager =============

class BottleDataManager(AsyncGuildDataManager[GuildBottlePool]):
    """bot 全局单例,管理 `data/bottle_data.json` (Dict[guild_id, GuildBottlePool])。

    覆写基类 load_data 只为把"丢弃"这件事记进项目 logger(基类用 print,不走 logger)。

    加载失败(读取失败 / 空文件 / JSON 解析失败 / pydantic 校验失败,含 schema 演进
    产生的旧格式)一律**丢弃当前数据、按空池子启动,不抛异常**。

    为什么不做 fail-loud:`data/` 整个目录有 CoreCog 每 12 小时的 zip 备份兜底
    (BACKUP_CHANNEL_ID 频道 + `/获取数据备份` 命令),旧格式数据没有迁移价值,
    真需要时从备份人工恢复即可。让整个漂流瓶功能因为一份旧数据拒绝加载,代价大于收益。

    但丢弃必须留 error 日志 —— 瓶子数据整体消失是重大事件,不能悄悄发生。
    """

    DATA_FILENAME = "bottle_data"
    GUILD_MODEL = GuildBottlePool

    def __init__(self, data_dir: str | os.PathLike[str] | None = None, logger=None):
        """data_dir 仅供测试注入临时目录;生产走默认的 data/。

        传了 data_dir 就跳过基类构造里那次「读默认 data/ 目录」的加载 ——
        测试不该去碰真实数据文件(哪怕只是只读)。
        """
        self._defer_initial_load = data_dir is not None
        super().__init__(logger=logger)
        if data_dir is not None:
            self.file_path = os.path.join(str(data_dir), f"{self.DATA_FILENAME}.json")
            os.makedirs(str(data_dir), exist_ok=True)
            self.load_data()

    def load_data(self) -> None:
        """同步加载数据文件;任何读取 / 解析 / 校验失败都丢弃并记 error,不抛。"""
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
            raw_dict = json.loads(content)
            if not isinstance(raw_dict, dict):
                raise ValueError(
                    f"顶层必须是 dict(guild_id → 池子),实际是 {type(raw_dict).__name__}"
                )
            raw_dict = self._migrate_raw_data(raw_dict)
            self.data = self._adapter.validate_python(raw_dict)
        except Exception as e:
            # 丢弃而不是抛:见类 docstring。日志必须是 error —— 整体消失不能静默。
            self.logger.error(
                "瓶子数据文件 %s 无法加载(%s: %s),已丢弃并按空数据启动。"
                "如需恢复,从 BACKUP_CHANNEL_ID 频道的 12h 备份 zip 里取回该文件。",
                self.file_path, type(e).__name__, e,
            )
            self.data = {}


# ============= Service =============

class BottleService:
    """单 guild 的 bottle 业务层。"""

    def __init__(
        self,
        data_manager: BottleDataManager,
        guild_id: int,
        config: BottleConfig,
        *,
        activity_manager: ActivityDataManager | None = None,
        ledger_manager: LedgerDataManager | None = None,
    ):
        self.data_manager = data_manager
        self.guild_id = guild_id
        self.config = config
        self.scope = GOVERNANCE_SCOPE
        # 治理数据管理器支持注入(测试用临时目录实例),默认走全局单例。
        self.activity = activity_manager or ActivityDataManager.get_instance()
        self.ledger = ledger_manager or LedgerDataManager.get_instance()
        # per-guild 实例级锁(BottleService 本身是 per-guild 实例)。
        # 基类的 ensure_guild / save_data 不加锁,所以写操作必须自己串行化。
        self._lock = asyncio.Lock()

    def _pool(self) -> GuildBottlePool:
        return self.data_manager.ensure_guild(self.guild_id)

    @staticmethod
    def _validate_days(value: int, field_name: str) -> None:
        """校验天数参数:必须是 1 ~ MAX_DAYS 的整数,否则抛 InvalidBottleArgument。"""
        if isinstance(value, bool) or not isinstance(value, int):
            raise InvalidBottleArgument(
                f"{field_name} 必须是整数,收到 {value!r}。"
            )
        if not 1 <= value <= MAX_DAYS:
            raise InvalidBottleArgument(
                f"{field_name} 必须是 1 ~ {MAX_DAYS} 之间的整数,收到 {value}。"
            )

    def _require_claimed_fields(self, bottle: Bottle) -> None:
        """claimed 池里的瓶子必须同时有 claimer_id 和 claim_expires_at。

        两者由 claim() 同一批写入,缺任何一个都是数据不一致:
        - claimer_id is None → UI 会显示「认领: None」、get_my_claimed 谁都匹配不到,
          却还能继续流转;
        - claim_expires_at is None → recycle_stale 无法判断超时,瓶子会永远卡在 claimed 池。

        一律抛 BottleDataCorrupted,绝不静默跳过。recycle_stale / claim / complete /
        submit_completion / reject_completion / abandon 共用这一个判定,避免各写一遍。
        """
        if bottle.claim_expires_at is None:
            raise BottleDataCorrupted(
                f"guild {self.guild_id} claimed 池子里瓶子 {bottle.id} 的 claim_expires_at 为 None,"
                f"数据不一致,拒绝静默跳过。请人工检查 data/bottle_data.json。"
            )
        if bottle.claimer_id is None:
            raise BottleDataCorrupted(
                f"guild {self.guild_id} claimed 池子里瓶子 {bottle.id} 的 claimer_id 为 None,"
                f"数据不一致(UI 会显示「认领: None」,认领历史也匹配不到任何人),"
                f"拒绝静默跳过。请人工检查 data/bottle_data.json。"
            )

    @staticmethod
    def _sea_candidates(
        pool: GuildBottlePool,
        exclude_author_id: str | None,
        exclude_ids: Collection[str] | None,
        reported_by_id: str | None = None,
    ) -> list[Bottle]:
        """available 池里「捞得到」的候选(筛选逻辑的唯一实现)。

        pick_random_available / draw_bottle(抽一个)与 count_available_for(数几个)
        共用它 —— 「还能捞到几个」和「实际捞到的是不是这一批」必须是同一套判据,
        否则面板上显示的数量会和真捞出来的结果对不上。

        reported_by_id:该用户**已经举报过**的瓶子不再出现在他面前 ——
        否则「我举报过的瓶子又被我捞到」会让人误以为举报没生效。
        """
        excluded = set(exclude_ids) if exclude_ids else set()
        return [
            b for b in pool.available
            if b.author_id != exclude_author_id
            and b.id not in excluded
            and not (
                reported_by_id is not None
                and any(r.reporter_id == reported_by_id for r in b.reports)
            )
        ]

    def _weight_of(self, bottle: Bottle) -> float:
        """打捞抽样权重:w = max(1 / (1 + alpha * density), floor)。

        density = 0(旧数据 / 刚发布 / 权重关闭)时 w = 1,等价于均匀随机,
        所以没跑过 recompute_density 的池子行为和加权前完全一致。
        """
        cfg = self.config.weighting
        if not cfg.enabled:
            return 1.0
        return max(1.0 / (1.0 + cfg.alpha * bottle.density), cfg.floor)

    def _return_to_sea(self, bottle: Bottle) -> None:
        """把 claimed 池里的瓶子放回海里,保留认领历史。

        recycle_stale(认领超时回海)与 abandon(认领者主动放弃)共用这一段:
        两者产出的状态必须完全一致,不能各写一遍。

        submitted_at 一并清空 —— 回海的瓶子是「没人做」,不该带着「已提交」标记。
        """
        if bottle.claimer_id is not None:
            bottle.previous_claimers.append(bottle.claimer_id)
        bottle.claimer_id = None
        bottle.claimed_at = None
        bottle.claim_expires_at = None
        bottle.submitted_at = None

    # ----- 治理:禁言 / 门槛 / 动态额度 -----

    @property
    def _gov(self):
        return self.config.governance

    async def _record_activity(self, user_id: str, kind: str) -> None:
        """记一次治理活跃度。

        统计写盘失败只记日志、绝不回滚已经成功的业务操作 —— 瓶子已经发出去了,
        因为计数没写上就把它撤回是本末倒置。
        """
        try:
            await self.activity.record(
                guild_id=self.guild_id,
                scope=self.scope,
                user_id=user_id,
                kind=kind,
                window_days=self._gov.activity_window_days,
            )
        except Exception:
            logger.exception(
                "guild %s 记录治理活跃度失败 kind=%s user=%s",
                self.guild_id, kind, user_id,
            )

    async def _policy(self) -> tuple[ActivitySnapshot, EffectivePolicy]:
        """当前活跃度快照 + 此刻生效的数值(公式引擎的唯一入口)。"""
        pool = self._pool()
        snapshot = await self.activity.snapshot(
            guild_id=self.guild_id,
            scope=self.scope,
            pool_size=len(pool.available),
            window_days=self._gov.activity_window_days,
        )
        effective = compute_effective_policy(
            snapshot, self._gov.policy, max_held_hard_cap=self.config.max_held_per_user,
        )
        return snapshot, effective

    async def get_policy_snapshot(self) -> tuple[ActivitySnapshot, EffectivePolicy]:
        """对外暴露:全局政策快照(规则面板 / 测试用)。"""
        return await self._policy()

    async def get_ban(self, user_id: str) -> BanRecord | None:
        """该用户当前生效的功能禁言(没有则 None)。"""
        return await self.ledger.get_ban(
            self.guild_id, self.scope, user_id,
            rolling_window_days=self._gov.rolling_window_days,
        )

    async def _require_not_banned(self, user_id: str) -> None:
        """功能黑名单全局统一拦截(唯一实现,所有业务入口共用)。"""
        ban = await self.get_ban(user_id)
        if ban is None:
            return
        raise UserBannedError(
            f"你已被漂流瓶功能暂时拉黑,解除时间:{_fmt_cn(ban.until)}。\n"
            f"原因:{ban.reason}\n"
            f"如有异议,请通过本服务器既有的投诉渠道申诉。"
        )

    def _require_member_days(self, user_id: str, member_joined_at: datetime | None) -> None:
        """入服天数门槛。调用方没提供 joined_at 时不拦(拿不到数据不等于不合规)。"""
        need = self._gov.min_member_days
        if need <= 0 or member_joined_at is None:
            return
        days = (datetime.now(timezone.utc) - member_joined_at).days
        if days < need:
            raise MemberTooNewError(
                f"你入服才 {max(days, 0)} 天,发瓶 / 举报需要入服满 {need} 天。"
            )

    async def _user_today_counts(self, user_id: str) -> dict[str, int]:
        return await self.activity.user_today_counts(
            guild_id=self.guild_id,
            scope=self.scope,
            user_id=user_id,
            window_days=self._gov.activity_window_days,
        )

    async def _detect_anomalies(self) -> list[AnomalyAlert]:
        snapshot, _ = await self._policy()
        return detect_anomalies(snapshot, self._gov.policy)

    async def get_user_status(
        self, user_id: str, *, member_joined_at: datetime | None = None
    ) -> UserGovernanceStatus:
        """个人状态与剩余额度的**唯一数据源**(UI 不要自己再算一遍)。"""
        now = datetime.now(timezone.utc)
        pool = self._pool()
        counts = await self._user_today_counts(user_id)
        ban = await self.get_ban(user_id)
        mute = await self.ledger.get_report_mute(
            self.guild_id, self.scope, user_id,
            rolling_window_days=self._gov.rolling_window_days,
        )
        member_days = None
        if member_joined_at is not None:
            member_days = max(0, (now - member_joined_at).days)
        return UserGovernanceStatus(
            user_id=user_id,
            is_banned=ban is not None,
            ban_until=ban.until if ban else None,
            ban_reason=ban.reason if ban else None,
            is_report_muted=mute is not None,
            report_mute_until=mute.until if mute else None,
            report_mute_reason=mute.reason if mute else None,
            member_days=member_days,
            releases_today=counts["releases"],
            active_released=sum(1 for b in pool.available if b.author_id == user_id),
            draws_today=counts["draws"],
            held_count=sum(1 for b in pool.claimed if b.claimer_id == user_id),
            reports_today=counts["reports"],
            false_report_count=self.ledger.count_false_reports(
                self.guild_id, self.scope, user_id,
                now=now, window_days=self._gov.rolling_window_days,
            ),
            violation_count=self.ledger.count_active_violations(
                self.guild_id, self.scope, user_id,
                now=now, window_days=self._gov.rolling_window_days,
            ),
        )

    async def record_dm(self, sender_id: str) -> list[AnomalyAlert]:
        """记一次漂流瓶私信(**只计数,不存内容**),返回本次触发的宏观异常。"""
        await self._record_activity(sender_id, KIND_DM)
        return await self._detect_anomalies()

    # ----- 判定(唯一真相源) -----

    def _locate(self, bottle_id: str) -> tuple[str, Bottle] | None:
        """跨 5 个池子定位瓶子,返回 (池子名, 池内引用);找不到返回 None。"""
        for pool_name, b in self.list_bottles():
            if b.id == bottle_id:
                return pool_name, b
        return None

    def _check_complete(self, bottle_id: str, user_id: str) -> _Verdict:
        """确认完成的判定:瓶子在 claimed 池 且 author_id == user_id。

        **不要求 submitted_at 非空** —— 许愿者有最终决定权,认领者线下做完私信告诉他,
        他可以直接确认。
        """
        located = self._locate(bottle_id)
        if located is None:
            return _Verdict(_NOT_FOUND)
        pool_name, b = located
        if pool_name != "claimed":
            return _Verdict(_NOT_FOUND)
        if b.author_id != user_id:
            return _Verdict(_DENIED, pool_name, b)
        return _Verdict(_ALLOW, pool_name, b)

    def _check_submit(self, bottle_id: str, user_id: str) -> _Verdict:
        """「我做完了」的判定:瓶子在 claimed 池 且 claimer_id == user_id 且 submitted_at 为空。

        顺序:位置 → 状态(submitted_at)→ 权限。
        """
        located = self._locate(bottle_id)
        if located is None:
            return _Verdict(_NOT_FOUND)
        pool_name, b = located
        if pool_name != "claimed":
            return _Verdict(_NOT_FOUND)
        if b.submitted_at is not None:
            return _Verdict(_BAD_STATE, pool_name, b)
        if b.claimer_id != user_id:
            return _Verdict(_DENIED, pool_name, b)
        return _Verdict(_ALLOW, pool_name, b)

    def _check_reject(self, bottle_id: str, user_id: str) -> _Verdict:
        """「打回」的判定:瓶子在 claimed 池 且 author_id == user_id 且 submitted_at 非空。

        顺序:位置 → 状态(submitted_at)→ 权限。
        """
        located = self._locate(bottle_id)
        if located is None:
            return _Verdict(_NOT_FOUND)
        pool_name, b = located
        if pool_name != "claimed":
            return _Verdict(_NOT_FOUND)
        if b.submitted_at is None:
            return _Verdict(_BAD_STATE, pool_name, b)
        if b.author_id != user_id:
            return _Verdict(_DENIED, pool_name, b)
        return _Verdict(_ALLOW, pool_name, b)

    def _check_withdraw(self, bottle_id: str, user_id: str) -> _Verdict:
        """「撤回」的判定:瓶子在 available / claimed / dormant 池 且 author_id == user_id。

        completed 池的不能撤回(已完成的不要让它消失);expired 池的不能重复撤回。
        dormant 池可以撤回:沉在海底的心愿也是「我不想要这个心愿了」,许愿者有最终决定权。
        顺序:位置 → 权限(expired / completed 一律 _BAD_STATE)。
        """
        located = self._locate(bottle_id)
        if located is None:
            return _Verdict(_NOT_FOUND)
        pool_name, b = located
        if pool_name not in _WITHDRAWABLE_POOL_NAMES:
            return _Verdict(_BAD_STATE, pool_name, b)
        if b.author_id != user_id:
            return _Verdict(_DENIED, pool_name, b)
        return _Verdict(_ALLOW, pool_name, b)

    def _check_abandon(self, bottle_id: str, user_id: str) -> _Verdict:
        """「放弃」的判定:瓶子在 claimed 池 且 claimer_id == user_id 且 submitted_at 为空。

        顺序:位置 → 状态(submitted_at)→ 权限。

        已经点过「我做完了」的瓶子不能放弃:提交完又放弃会让许愿者白等一场,
        而认领者又没有「撤回自己的提交」的入口(只有许愿者能打回)。
        认领者要么等许愿者确认 / 打回,要么私信说明。
        """
        located = self._locate(bottle_id)
        if located is None:
            return _Verdict(_NOT_FOUND)
        pool_name, b = located
        if pool_name != "claimed":
            return _Verdict(_NOT_FOUND)
        if b.submitted_at is not None:
            return _Verdict(_BAD_STATE, pool_name, b)
        if b.claimer_id != user_id:
            return _Verdict(_DENIED, pool_name, b)
        return _Verdict(_ALLOW, pool_name, b)

    def _reject(self, verdict: _Verdict, action: str, bottle_id: str) -> NoReturn:
        """把判定结论翻译成对外异常(唯一映射,写操作共用)。"""
        if verdict.reason == _NOT_FOUND:
            raise BottleNotFound(f"瓶子 {bottle_id} 不存在或不在预期池子,无法{action}。")
        if verdict.reason == _BAD_STATE:
            raise InvalidBottleState(f"瓶子 {bottle_id} 当前状态不允许{action}。")
        raise PermissionDenied(f"你没有权限{action}瓶子 {bottle_id}。")

    def can_complete(self, bottle_id: str, user_id: str) -> bool:
        """该用户能否确认完成这个瓶子(UI 的唯一真相源)。

        条件:瓶子在 claimed 池 且 bottle.author_id == user_id。
        不抛异常,查不到返回 False。complete() 与 panel 的 _can_complete 都复用它,
        避免 UI / service 各判各的。
        """
        return self._check_complete(bottle_id, user_id).ok

    def can_submit(self, bottle_id: str, user_id: str) -> bool:
        """该用户能否点「我做完了」(UI 的唯一真相源)。

        条件:瓶子在 claimed 池 且 claimer_id == user_id 且 submitted_at 为空。
        不抛异常,查不到返回 False。submit_completion() 复用它。
        """
        return self._check_submit(bottle_id, user_id).ok

    def can_reject(self, bottle_id: str, user_id: str) -> bool:
        """该用户能否「打回」(UI 的唯一真相源)。

        条件:瓶子在 claimed 池 且 author_id == user_id 且 submitted_at 非空。
        不抛异常,查不到返回 False。reject_completion() 复用它。
        """
        return self._check_reject(bottle_id, user_id).ok

    def can_withdraw(self, bottle_id: str, user_id: str) -> bool:
        """该用户能否「撤回」这个瓶子(UI 的唯一真相源)。

        条件:瓶子在 available / claimed / dormant 池 且 author_id == user_id。
        completed / expired 池的瓶子一律 False。不抛异常,查不到返回 False。
        withdraw() 复用它。
        """
        return self._check_withdraw(bottle_id, user_id).ok

    def can_abandon(self, bottle_id: str, user_id: str) -> bool:
        """该用户能否「放弃」这个瓶子(UI 的唯一真相源)。

        条件:瓶子在 claimed 池 且 claimer_id == user_id 且 submitted_at 为空
        (已点「我做完了」的不能放弃)。
        不抛异常,查不到返回 False。abandon() 复用它。
        """
        return self._check_abandon(bottle_id, user_id).ok

    # ----- 发布 -----

    async def release(
        self,
        *,
        author_id: str,
        title: str,
        content: str,
        claim_deadline_days: int,
        member_joined_at: datetime | None = None,
    ) -> Bottle:
        """创建瓶子并放入 available 池子。

        claim_deadline_days 是发布时用户填的认领时限,会写进 Bottle.claim_deadline_days,
        之后 claim() 用它算 claim_expires_at。service 层**不会**用 toml 的
        claim_deadline_days_default 覆盖调用方传进来的值 —— 那个值只是 modal 的预填默认值。

        瓶子漂在 available 池,直到被认领 / 撤回 / 管理员过期 / 超期沉入 dormant
        (海里寿命由 toml 的 sea_lifetime_days 决定,由 recycle_stale 执行)。

        Raises:
            InvalidBottleArgument: claim_deadline_days 不在 1 ~ 3650 之间。
        """
        self._validate_days(claim_deadline_days, "claim_deadline_days")

        async with self._lock:
            # 校验顺序:禁言 → 入服天数 → 今日发瓶额度 → 在海数量上限
            await self._require_not_banned(author_id)
            self._require_member_days(author_id, member_joined_at)

            pool = self._pool()
            _, effective = await self._policy()
            counts = await self._user_today_counts(author_id)
            if counts["releases"] >= effective.daily_release_limit:
                raise QuotaExceededError(
                    f"今天已经扔了 {counts['releases']} 个瓶子,"
                    f"达到今日上限 {effective.daily_release_limit} 个,明天再来吧。"
                )
            mine = sum(1 for b in pool.available if b.author_id == author_id)
            if mine >= effective.max_active_released:
                raise QuotaExceededError(
                    f"你同时在海里的瓶子已有 {mine} 个,"
                    f"达到当前上限 {effective.max_active_released} 个。"
                )

            now = datetime.now(timezone.utc)
            bottle = Bottle(
                author_id=author_id,
                title=title,
                content=content,
                created_at=now,
                claim_expires_at=None,
                claim_deadline_days=claim_deadline_days,
            )
            pool.available.append(bottle)
            await self.data_manager.save_data()
            await self._record_activity(author_id, KIND_RELEASE)
        logger.info(
            "guild %s 用户 %s 投放瓶子 %s title=%r claim_deadline=%dd",
            self.guild_id, author_id, bottle.id, title, claim_deadline_days,
        )
        return bottle

    # ----- 打捞 -----

    async def pick_random_available(
        self,
        *,
        exclude_author_id: str | None = None,
        exclude_ids: Collection[str] | None = None,
        reported_by_id: str | None = None,
    ) -> Optional[Bottle]:
        """从 available 池子随机抽一个返回(不动池子,只让 UI DM 展示)。

        - exclude_author_id: 排除该用户发布的瓶子(打捞不该捞到自己的)。
        - exclude_ids: 排除指定瓶子 ID。

        返回的是 deep copy:调用方拿到的是快照,拿不到池内对象引用,
        因此看不到后续写操作的中间态。捞不到符合条件的瓶子时返回 None。

        多个用户可以同时被打捞到同一个瓶子——只有 claim() 才挪池子,做竞态检查。

        抽样口径与 draw_bottle 一致(共用 _weight_of),但**不记 exposures**:
        本方法当前只有测试调用,不是真实打捞入口,不该污染曝光统计。
        """
        async with self._lock:
            pool = self._pool()
            candidates = self._sea_candidates(
                pool, exclude_author_id, exclude_ids, reported_by_id,
            )
            if not candidates:
                return None
            weights = [self._weight_of(c) for c in candidates]
            picked = random.choices(candidates, weights=weights, k=1)[0]
            return picked.model_copy(deep=True)

    async def draw_bottle(
        self, *, user_id: str, exclude_ids: Collection[str] | None = None
    ) -> DrawResult:
        """打捞入口:禁言校验 → 抽瓶子 → 记入活跃度统计(抽看 / 再捞一个不限次数)。

        海里没有该用户能捞的瓶子时返回 DrawResult(None, 0) 且不记活跃度。
        「据为己有」的限制在 claim() 的动态持有上限,不卡浏览海里全部瓶子的体验。

        抽样按语义密度加权(见 _weight_of),候选集本身不变 —— 所以
        drawable(还能捞几个)不受加权影响,口径与 count_available_for 一致。

        抽中后 exposures +1 并落盘:这是「瓶子被怎么对待」的唯一真相源,
        曝光 / 跳过 / 认领三个计数缺一不可(没有分母,skip 率无从算起)。
        save_data 有 3 秒节流,不会每次打捞都写磁盘。

        Raises:
            UserBannedError: 处于功能禁言期。
        """
        async with self._lock:
            await self._require_not_banned(user_id)

            pool = self._pool()
            candidates = self._sea_candidates(
                pool, user_id, exclude_ids, reported_by_id=user_id,
            )
            if not candidates:
                return DrawResult(bottle=None, drawable=0)

            weights = [self._weight_of(c) for c in candidates]
            bottle = random.choices(candidates, weights=weights, k=1)[0]
            bottle.exposures += 1
            # 逆权重累加:还原成「所有瓶子等权」时的等效曝光(分析用,见 models 注释)
            bottle.inv_weight_exposures += 1.0 / self._weight_of(bottle)
            drawable = sum(1 for c in candidates if c.id != bottle.id)
            await self.data_manager.save_data()
            await self._record_activity(user_id, KIND_DRAW)
            return DrawResult(bottle=bottle.model_copy(deep=True), drawable=drawable)

    async def record_reaction(
        self, *, bottle_id: str, user_id: str, reaction_key: str
    ) -> bool:
        """记一次正向反应(打捞卡片上的反应按钮)。返回是否记上了。

        纯统计采集阶段:只记录,**不改抽样权重**(_weight_of 不读 reactions)。

        以下情况一律返回 False 且**不抛异常**:
        - reaction_key 不在当前 toml 配置的 reactions 里(配置热更新后旧视图上的
          按钮仍可能被点,抛错等于让用户吃一个内部错误);
        - 瓶子已不在海里(被认领 / 撤回 / 下架),口径同 record_skip;
        - 作者给自己点(防御性保护:打捞本来就不该抽到自己的瓶子);
        - 该用户已经点过同一个 key(幂等:不重复累加逆权重,也不触发写盘)。

        同一个用户点不同 key 会分别记录 —— 各 key 独立去重。
        """
        allowed = {cfg.key for cfg in self.config.reactions}
        if reaction_key not in allowed:
            return False

        async with self._lock:
            for bottle in self._pool().available:
                if bottle.id != bottle_id:
                    continue
                if bottle.author_id == user_id:
                    return False
                users = bottle.reactions.setdefault(reaction_key, [])
                if user_id in users:
                    return False
                users.append(user_id)
                bottle.inv_weight_reactions[reaction_key] = (
                    bottle.inv_weight_reactions.get(reaction_key, 0.0)
                    + 1.0 / self._weight_of(bottle)
                )
                await self.data_manager.save_data()
                return True
        return False

    async def record_skip(self, *, bottle_id: str, user_id: str | None = None) -> bool:
        """记一次「明确跳过」(UI 的「再捞一个」按钮)。返回是否记上了。

        只有「再捞一个」算 skip ——「返回主界面」和超时未操作的语义太脏
        (可能只是去吃饭了),记进来只会污染 skip 率。

        瓶子已不在海里(被别人认领 / 撤回 / 过期)时返回 False,**不抛异常**:
        跳过是一个已经发生的用户行为,统计没记上不该让 UI 报错。

        逆权重用**当前**权重(简化版):skip 跟曝光之间隔不了多久,跨不过一次
        15 分钟的权重重算,误差可以忽略;要精确就得把曝光时的权重存进 view 再传回来。

        user_id 可选(向后兼容现有调用方 / 测试):传了就先看该用户是否已经对
        这个瓶子点过任意正向反应 —— 点过就不算 skip,直接返回 False,免得热心
        用户重逢已点赞的瓶子时点「再捞一个」把自己的正向反馈冲抵掉。
        """
        async with self._lock:
            for bottle in self._pool().available:
                if bottle.id == bottle_id:
                    if user_id is not None and any(
                        user_id in users for users in bottle.reactions.values()
                    ):
                        return False
                    bottle.skips += 1
                    bottle.inv_weight_skips += 1.0 / self._weight_of(bottle)
                    await self.data_manager.save_data()
                    return True
        return False

    async def recompute_density(self) -> int:
        """重算海里全部瓶子的语义密度并写回,返回密度发生变化的瓶子数。

        三段式:锁内快照 → 锁外计算 → 锁内写回。embedding 推理 + 相似度矩阵
        都必须放锁外(那会把打捞 / 认领全卡住)。

        权重关闭时直接返回 0,不做任何计算和写盘。
        embedding 模型不可用时同样返回 0,**保持原有密度不变** —— 宁可沿用
        上一轮的权重,也不要因为一次加载失败把全部密度清零(那等于突然关掉
        加权,而且没人会知道)。embed_texts 内部已经记过 error 日志。
        """
        cfg = self.config.weighting
        if not cfg.enabled:
            return 0

        async with self._lock:
            snapshot = [
                (b.id, f"{b.title} {b.content}") for b in self._pool().available
            ]
        if len(snapshot) <= 1:
            return 0

        vectors = await asyncio.to_thread(
            embed_texts, [text for _, text in snapshot],
        )
        if vectors is None:
            return 0
        densities = await asyncio.to_thread(compute_densities, vectors, cfg.theta)
        index = {bid: i for i, (bid, _) in enumerate(snapshot)}

        changed = 0
        async with self._lock:
            for bottle in self._pool().available:
                i = index.get(bottle.id)
                if i is None:
                    continue
                if abs(bottle.density - densities[i]) > 1e-9:
                    bottle.density = densities[i]
                    changed += 1
            if changed:
                await self.data_manager.save_data()
        return changed

    # ----- 认领 -----

    async def claim(self, *, claimer_id: str, bottle_id: str) -> Bottle:
        """认领:竞态检查 + 自领检查 + 名额检查 + 挪池子。

        全流程(读 → 校验 → 写)在实例级 asyncio.Lock 内完成,同一 guild 的认领严格串行。

        校验顺序:存在(available) → author != claimer → held < max

        Raises:
            BottleNotFound: 瓶子不在 available(已被抢或根本不存在)。
            SelfClaimNotAllowed: 认领自己发布的瓶子。
            HeldLimitReached: 用户同时持有瓶子上限达到 max_held_per_user。
            BottleDataCorrupted: claimed 池里存在 claimer_id / claim_expires_at 为 None 的瓶子。
        """
        async with self._lock:
            await self._require_not_banned(claimer_id)
            pool = self._pool()

            # 1. 竞态检查:瓶子必须还在 available 池子
            idx = next((i for i, b in enumerate(pool.available) if b.id == bottle_id), None)
            if idx is None:
                raise BottleNotFound(f"瓶子 {bottle_id} 不在海里,可能已被抢走或根本不存在。")

            bottle = pool.available[idx]

            # 2. 不能认领自己发布的瓶子
            if bottle.author_id == claimer_id:
                raise SelfClaimNotAllowed("不能认领自己发布的瓶子。")

            # 3. 名额检查前先校验 claimed 池本身:池里有数据不一致的瓶子时,
            #    这次认领的结果不可信(名额统计基于 claimer_id),fail-loud 拒绝继续。
            #    校验在挪池子之前,抛异常时池子不会被改一半。
            for b in pool.claimed:
                self._require_claimed_fields(b)

            # 4. 名额检查:该用户 claimed 池子的数量。
            #    用动态上限 H_eff(<= max_held_per_user),只拦新认领,
            #    绝不回收已经认领在手的瓶子。
            _, effective = await self._policy()
            held = sum(1 for b in pool.claimed if b.claimer_id == claimer_id)
            if held >= effective.max_held_effective:
                raise HeldLimitReached(
                    f"你已持有 {held} 个瓶子,达到当前上限 {effective.max_held_effective} 个"
                    f"(配置硬上限 {self.config.max_held_per_user})。"
                )

            # 5. 挪池子 + 写时间戳
            now = datetime.now(timezone.utc)
            pool.available.pop(idx)
            # 累计认领次数(回海后再认领会累加)—— 与 exposures / skips 一起
            # 构成「瓶子被怎么对待」的三元组,认领率 / skip 率都从这里算。
            bottle.claims += 1
            bottle.claimer_id = claimer_id
            bottle.claimed_at = now
            bottle.claim_expires_at = now + timedelta(days=bottle.claim_deadline_days)
            pool.claimed.append(bottle)
            await self.data_manager.save_data()

        logger.info(
            "guild %s 用户 %s 认领瓶子 %s claim_deadline=%s",
            self.guild_id, claimer_id, bottle.id, bottle.claim_expires_at.isoformat(),
        )
        return bottle

    # ----- 做完了(待确认) -----

    async def submit_completion(self, *, claimer_id: str, bottle_id: str) -> Bottle:
        """认领者点「我做完了」:写 submitted_at,瓶子**仍留在 claimed 池**。

        「待确认」不是新池子,是 claimed 池里 submitted_at 非空的状态。
        本方法不发 DM —— 通知由 UI 层负责。

        权限 / 状态判定复用 can_submit()(唯一真相源)。

        Raises:
            BottleNotFound: 瓶子不存在或不在 claimed。
            InvalidBottleState: 已经提交过(重复提交)。
            PermissionDenied: 调用者不是当前认领者。
            BottleDataCorrupted: 目标瓶子的 claimer_id / claim_expires_at 为 None。
        """
        async with self._lock:
            await self._require_not_banned(claimer_id)
            self._pool()
            verdict = self._check_submit(bottle_id, claimer_id)
            if not verdict.ok:
                self._reject(verdict, "提交完成", bottle_id)
            bottle = verdict.bottle
            self._require_claimed_fields(bottle)
            bottle.submitted_at = datetime.now(timezone.utc)
            await self.data_manager.save_data()

        logger.info(
            "guild %s 用户 %s 提交完成瓶子 %s,待作者确认",
            self.guild_id, claimer_id, bottle.id,
        )
        return bottle

    async def reject_completion(self, *, author_id: str, bottle_id: str) -> Bottle:
        """许愿者「打回」:清空 submitted_at,瓶子回到认领中(**仍留在 claimed 池**)。

        本方法不发 DM —— 通知由 UI 层负责。

        权限 / 状态判定复用 can_reject()(唯一真相源)。

        Raises:
            BottleNotFound: 瓶子不存在或不在 claimed。
            InvalidBottleState: 认领者还没提交(没有可打回的东西)。
            PermissionDenied: 调用者不是作者。
            BottleDataCorrupted: 目标瓶子的 claimer_id / claim_expires_at 为 None。
        """
        async with self._lock:
            await self._require_not_banned(author_id)
            self._pool()
            verdict = self._check_reject(bottle_id, author_id)
            if not verdict.ok:
                self._reject(verdict, "打回", bottle_id)
            bottle = verdict.bottle
            self._require_claimed_fields(bottle)
            bottle.submitted_at = None
            await self.data_manager.save_data()

        logger.info(
            "guild %s 用户 %s 打回瓶子 %s 的完成提交",
            self.guild_id, author_id, bottle.id,
        )
        return bottle

    # ----- 完成 -----

    async def complete(self, *, completer_id: str, bottle_id: str) -> Bottle:
        """作者确认完成(只有瓶子作者能完成)。

        **不要求 submitted_at 非空**:许愿者有最终决定权,认领者线下做完私信告诉他,
        他可以直接确认。

        认领字段(claimer_id / claimed_at / claim_expires_at)一律保留 —— completed 池子
        要展示"谁认领的、什么时候认领的",进入 completed 后 claim_expires_at 不再被
        recycle_stale 读取,但保留原值不清理。

        权限判定复用 can_complete()(唯一真相源)——UI 层的 _can_complete 也调它,
        两边不会各判各的。

        Raises:
            BottleNotFound: 瓶子不在 claimed。
            PermissionDenied: 调用者不是作者。
            BottleDataCorrupted: 目标瓶子的 claimer_id / claim_expires_at 为 None。
        """
        async with self._lock:
            await self._require_not_banned(completer_id)
            pool = self._pool()

            verdict = self._check_complete(bottle_id, completer_id)
            if not verdict.ok:
                self._reject(verdict, "确认完成", bottle_id)
            bottle = verdict.bottle
            self._require_claimed_fields(bottle)

            idx = next(i for i, b in enumerate(pool.claimed) if b.id == bottle_id)
            bottle.completed_at = datetime.now(timezone.utc)
            pool.completed.append(pool.claimed.pop(idx))
            await self.data_manager.save_data()

        logger.info(
            "guild %s 用户 %s 完成瓶子 %s",
            self.guild_id, completer_id, bottle.id,
        )
        return bottle

    # ----- 放弃(认领者) -----

    async def abandon(self, *, claimer_id: str, bottle_id: str) -> Bottle:
        """认领者主动放弃:回海(挪回 available),保留认领历史。

        回海逻辑与 recycle_stale 的超时回海共用 _return_to_sea(),两者产出状态完全一致。

        权限判定复用 can_abandon()(唯一真相源)。

        Raises:
            BottleNotFound: 瓶子不存在或不在 claimed。
            PermissionDenied: 调用者不是当前认领者。
            BottleDataCorrupted: 目标瓶子的 claimer_id / claim_expires_at 为 None。
        """
        async with self._lock:
            await self._require_not_banned(claimer_id)
            pool = self._pool()

            verdict = self._check_abandon(bottle_id, claimer_id)
            if not verdict.ok:
                self._reject(verdict, "放弃", bottle_id)
            bottle = verdict.bottle
            self._require_claimed_fields(bottle)

            idx = next(i for i, b in enumerate(pool.claimed) if b.id == bottle_id)
            pool.claimed.pop(idx)
            self._return_to_sea(bottle)
            pool.available.append(bottle)
            await self.data_manager.save_data()

        logger.info(
            "guild %s 用户 %s 放弃瓶子 %s,已回海",
            self.guild_id, claimer_id, bottle.id,
        )
        return bottle

    # ----- 撤回(许愿者) -----

    async def withdraw(self, *, author_id: str, bottle_id: str) -> Bottle:
        """许愿者撤回自己的心愿:挪到 expired 池并写 withdrawn_at。

        available / claimed / dormant 都能撤回;completed 的不能撤回(已完成的不要让它消失),
        expired 的不能重复撤回。

        expired 池因此有两种来源,靠 withdrawn_at 区分:非空 = 许愿者撤回,
        空 = 管理员手动过期。

        认领字段(claimer_id / claimed_at / claim_expires_at / submitted_at)保持原样:
        认领过的人仍能在「我认领的」里看到这段历史。

        权限 / 状态判定复用 can_withdraw()(唯一真相源)。

        Raises:
            BottleNotFound: 瓶子 ID 不存在。
            InvalidBottleState: 瓶子在 completed / expired 池。
            PermissionDenied: 调用者不是作者。
        """
        async with self._lock:
            await self._require_not_banned(author_id)
            pool = self._pool()

            verdict = self._check_withdraw(bottle_id, author_id)
            if not verdict.ok:
                self._reject(verdict, "撤回", bottle_id)
            bottle = verdict.bottle

            lst = getattr(pool, verdict.pool_name)
            idx = next(i for i, b in enumerate(lst) if b.id == bottle_id)
            lst.pop(idx)
            bottle.withdrawn_at = datetime.now(timezone.utc)
            pool.expired.append(bottle)
            await self.data_manager.save_data()

        logger.info(
            "guild %s 用户 %s 撤回瓶子 %s (from %s)",
            self.guild_id, author_id, bottle.id, verdict.pool_name,
        )
        return bottle

    # ----- 手动过期(管理员) -----

    async def expire_bottle(
        self,
        *,
        bottle_id: str,
        actor_is_admin: bool = False,
        actor_is_moderator: bool = False,
    ) -> Bottle:
        """管理员手动过期:从 available / claimed / completed / dormant 拿出,挪到 expired。

        actor_is_admin 必须由调用方显式传 True —— 这个参数存在的意义就是让"误调用"
        在 service 层直接抛错,而不是静默成功。

        已经在 expired 池子里的瓶子不再重复处理,但要给准确错误:瓶子明明存在,
        回一句「不存在」会误导 admin(他会以为 ID 抄错了)。

        Raises:
            PermissionDenied: actor_is_admin 不是 True。
            BottleNotFound: 除 expired 外的四个池子都找不到,且 expired 里也没有
                (消息区分「不存在」与「已经在过期池里」)。
        """
        if not (actor_is_admin or actor_is_moderator):
            raise PermissionDenied("手动下架需要管理员或风纪委员权限。")

        async with self._lock:
            pool = self._pool()
            for attr in _EXPIRABLE_POOL_NAMES:
                lst = getattr(pool, attr)
                idx = next((i for i, b in enumerate(lst) if b.id == bottle_id), None)
                if idx is not None:
                    bottle = lst.pop(idx)
                    pool.expired.append(bottle)
                    await self.data_manager.save_data()
                    logger.info(
                        "guild %s 瓶子 %s 已挪到 expired (from %s)",
                        self.guild_id, bottle_id, attr,
                    )
                    return bottle

            # 可过期的池子都没有 → 再查一次 expired:那里没有"可过期"的动作,
            # 报「不存在」会让 admin 以为 ID 错了。
            if any(b.id == bottle_id for b in pool.expired):
                raise BottleNotFound(
                    f"瓶子 {bottle_id} 已经在过期池里,无需再次过期。"
                )
            raise BottleNotFound(f"瓶子 {bottle_id} 不存在。")

    async def remove_bottle(
        self,
        *,
        bottle_id: str,
        actor_is_admin: bool = False,
        actor_is_moderator: bool = False,
    ) -> Bottle:
        """真正的下架:从所有池子(含 expired)彻底移除指定瓶子。

        与 expire_bottle 的区别:
        - expire_bottle 只是挪进 expired 池,作者与原认领者仍能在「已结束」里看到原文,
          且历史私信里的「回复」按钮仍能找到这个瓶子;
        - remove_bottle 会把瓶子从所有池子彻底移除,不再展示在任何人的列表里,
          关联 DM 回复按钮也会立刻失效(原文快照由调用层写进留档)。

        Raises:
            PermissionDenied: 非管理员也非风纪委员。
            BottleNotFound: 5 个池子都找不到该瓶子。
        """
        if not (actor_is_admin or actor_is_moderator):
            raise PermissionDenied("下架瓶子需要管理员或风纪委员权限。")

        async with self._lock:
            pool = self._pool()
            for attr in _POOL_NAMES:
                lst = getattr(pool, attr)
                idx = next((i for i, b in enumerate(lst) if b.id == bottle_id), None)
                if idx is not None:
                    bottle = lst.pop(idx)
                    await self.data_manager.save_data()
                    logger.info(
                        "guild %s 瓶子 %s 已彻底下架移除 (from %s)",
                        self.guild_id, bottle_id, attr,
                    )
                    return bottle
            raise BottleNotFound(f"瓶子 {bottle_id} 不存在。")

    # ----- 查询 -----

    async def get_my_released(self, user_id: str) -> dict[str, list[Bottle]]:
        """按池子分组返回用户(author_id)发布的所有瓶子。

        纯读操作,内部无 await,不拿锁;返回的是池内对象引用,调用方只读不写。
        """
        pool = self._pool()
        return {
            "available": [b for b in pool.available if b.author_id == user_id],
            "claimed": [b for b in pool.claimed if b.author_id == user_id],
            "completed": [b for b in pool.completed if b.author_id == user_id],
            "dormant": [b for b in pool.dormant if b.author_id == user_id],
            "expired": [b for b in pool.expired if b.author_id == user_id],
        }

    async def get_my_claimed(self, user_id: str) -> dict[str, list[Bottle]]:
        """按池子分组返回用户认领过 / 正在认领的瓶子(claimed + completed + dormant + expired)。

        匹配条件是 claimer_id == user_id **或** user_id in previous_claimers:
        认领超时回海后 claimer_id 会被清空,previous_claimers 保留这段历史,
        否则用户的认领记录会被静默丢弃。

        纯读操作,内部无 await,不拿锁;返回的是池内对象引用,调用方只读不写。
        """

        def _mine(b: Bottle) -> bool:
            return b.claimer_id == user_id or user_id in b.previous_claimers

        pool = self._pool()
        return {
            "claimed": [b for b in pool.claimed if _mine(b)],
            "completed": [b for b in pool.completed if _mine(b)],
            "dormant": [b for b in pool.dormant if _mine(b)],
            "expired": [b for b in pool.expired if _mine(b)],
        }

    def list_bottles(self) -> list[tuple[str, Bottle]]:
        """返回 [(pool_name, bottle), ...],pool_name 的取值见 _POOL_NAMES。

        纯读操作,同步,无锁;返回的是池内引用,调用方只读不写。
        跨层调用(cog 的 autocomplete 等)走这里,不要再去碰 _pool()。
        """
        pool = self._pool()
        return [
            (pool_name, bottle)
            for pool_name in _POOL_NAMES
            for bottle in getattr(pool, pool_name)
        ]

    def find_bottle(self, bottle_id: str) -> Optional[Bottle]:
        """跨 5 个池子查找瓶子(同步,无锁)。

        返回的是池内对象引用,调用方只读不写。
        """
        located = self._locate(bottle_id)
        return located[1] if located is not None else None

    def get_counts(self) -> dict[str, int]:
        """5 个池子的数量(同步,无锁)。"""
        counts = {pool_name: 0 for pool_name in _POOL_NAMES}
        for pool_name, _ in self.list_bottles():
            counts[pool_name] += 1
        return counts

    def count_available_for(
        self,
        *,
        exclude_author_id: str | None = None,
        exclude_ids: Collection[str] | None = None,
        reported_by_id: str | None = None,
    ) -> int:
        """该用户此刻「还能捞到几个」(同步,无锁,与 get_counts 一致)。

        判据与 pick_random_available 共用 _sea_candidates —— 「可捞数量」的唯一
        真相源在这里,UI 层不要自己再算一遍(自己算必然和真捞的结果对不上)。
        """
        return len(
            self._sea_candidates(
                self._pool(), exclude_author_id, exclude_ids, reported_by_id,
            )
        )

    def count_dormant(self, user_id: str) -> int:
        """该用户(author_id)沉在 dormant 池里的瓶子数量(同步,无锁)。"""
        return sum(1 for b in self._pool().dormant if b.author_id == user_id)

    # ----- 回收(后台 task 调) -----

    async def recycle_stale(self) -> RecycleResult:
        """回收两件事:认领超时回海(claimed → available)+ 海里超期沉睡(available → dormant)。

        认领超时回海:捡了别人的心愿却没完成,瓶子回海给新机会(保护许愿者)。
        回海逻辑与 abandon() 共用 _return_to_sea():把当前 claimer_id 追加进
        previous_claimers(保留认领历史),清空 claimer_id / claimed_at /
        claim_expires_at / submitted_at。

        海里超期沉睡:created_at + sea_lifetime_days 已过 → 挪进 dormant 池并写
        dormant_at。沉睡的瓶子不可捞、别人看不见,只有许愿者能 revive_all 重新投放。
        判定只看 created_at:本轮刚回海的瓶子如果发布已久,也会在同一趟里被沉下去 ——
        瓶子不会丢(许愿者能一键激活),这比让它在海里多漂一个 loop 周期更确定。

        claimed 池里出现 claim_expires_at is None / claimer_id is None → 数据不一致,
        抛 BottleDataCorrupted(不静默跳过,否则这个瓶子会永远卡在 claimed 池子,
        或者在 UI 上显示「认领: None」却继续流转)。校验在动数据之前完成,
        抛异常时池子不会被改一半。

        Returns:
            RecycleResult(reclaimed=回海数量, sunk=沉入 dormant 的数量)。两者都为 0 时
            不写盘。重复调用幂等:沉下去的瓶子已经不在 available,回海的瓶子
            claim_expires_at 已清空。

        Raises:
            BottleDataCorrupted: claimed 池子里有 claim_expires_at / claimer_id 为 None 的瓶子。
        """
        async with self._lock:
            pool = self._pool()
            now = datetime.now(timezone.utc)
            reclaimed = 0
            sunk = 0

            # 先整体校验,再动数据:避免中途抛异常留下改了一半的池子
            for b in pool.claimed:
                self._require_claimed_fields(b)

            # claimed 里超时 → 挪回 available(保留认领历史)
            still_claimed: list[Bottle] = []
            for b in pool.claimed:
                if b.claim_expires_at < now:
                    self._return_to_sea(b)
                    pool.available.append(b)
                    reclaimed += 1
                else:
                    still_claimed.append(b)
            pool.claimed = still_claimed

            # available 里超期 → 沉入 dormant
            sea_lifetime = timedelta(days=self.config.sea_lifetime_days)
            still_available: list[Bottle] = []
            for b in pool.available:
                if b.created_at + sea_lifetime < now:
                    b.dormant_at = now
                    pool.dormant.append(b)
                    sunk += 1
                else:
                    still_available.append(b)
            pool.available = still_available

            if reclaimed or sunk:
                await self.data_manager.save_data()
                logger.info(
                    "guild %s recycle: %d 个认领超时的瓶子回海,%d 个海里超期的瓶子沉入沉睡池",
                    self.guild_id, reclaimed, sunk,
                )
            return RecycleResult(reclaimed=reclaimed, sunk=sunk)

    async def revive_all(self, *, author_id: str) -> ReviveResult:
        """把该许愿者的**所有** dormant 瓶子重新投放回海(dormant → available)。

        为什么必须重写 created_at:recycle_stale 的沉睡判据就是
        `created_at + sea_lifetime_days < now`,瓶子之所以躺在 dormant 池,正是因为
        created_at 已经超期。不刷新它,瓶子刚回到 available 就会被下一轮 recycle_stale
        立刻再沉下去,「一键重新投放」等于什么都没做。
        重新投放 = 寿命从激活时刻重新算 —— 这是产品语义,不是 bug,不要"修"掉它。

        全程在实例级 asyncio.Lock 内完成「读 → 校验 → 写」+ save_data()。
        没有沉睡瓶子时返回 0,不抛异常、不写盘(避免每次点按钮都触发一次落盘)。

        激活受「单人同时在海上限」约束:最多激活 slots 个(按 dormant_at 最早优先),
        剩下的仍留在沉睡池;slots == 0 时抛 QuotaExceededError。

        Returns:
            ReviveResult(revived=本次激活数量, remaining_dormant=仍沉睡的数量)。
        """
        async with self._lock:
            await self._require_not_banned(author_id)

            pool = self._pool()
            mine = [b for b in pool.dormant if b.author_id == author_id]
            if not mine:
                return ReviveResult(revived=0, remaining_dormant=0)

            _, effective = await self._policy()
            active = sum(1 for b in pool.available if b.author_id == author_id)
            slots = max(0, effective.max_active_released - active)
            if slots == 0:
                raise QuotaExceededError(
                    f"你同时在海里的瓶子已有 {active} 个,"
                    f"达到当前上限 {effective.max_active_released} 个,"
                    "没有空位再激活沉睡的瓶子了。"
                )

            # 按沉睡时间最早优先激活:老瓶子先回海,避免永远沉在底下。
            mine.sort(key=lambda b: (b.dormant_at or b.created_at))
            to_revive = mine[:slots]
            remaining = len(mine) - len(to_revive)
            revive_ids = {b.id for b in to_revive}

            now = datetime.now(timezone.utc)
            pool.dormant = [b for b in pool.dormant if b.id not in revive_ids]
            for b in to_revive:
                b.dormant_at = None
                b.created_at = now
                pool.available.append(b)
            await self.data_manager.save_data()

        logger.info(
            "guild %s 用户 %s 重新投放 %d 个沉睡瓶子回海(仍有 %d 个沉睡)",
            self.guild_id, author_id, len(to_revive), remaining,
        )
        return ReviveResult(revived=len(to_revive), remaining_dormant=remaining)

    # ----- 社区举报 -----

    async def report_bottle(
        self,
        *,
        reporter_id: str,
        bottle_id: str,
        reason: str,
        member_joined_at: datetime | None = None,
    ) -> ReportResult:
        """举报一个海里的瓶子;凑够 K 个**不同成员**的举报即自动下架 + 阶梯封禁。

        举报人 ID 会写进案卷留档(仅风纪 / 管理员可见),**绝不进入给作者的文案**。

        Raises:
            UserBannedError: 举报者处于功能禁言期。
            MemberTooNewError: 入服天数不足。
            ReportNotAllowedError: 自举报 / 重复举报 / 举报权暂停 / 今日额度用尽。
            BottleNotFound: 瓶子不在海里(已被认领 / 下架 / 根本不存在)。
        """
        now = datetime.now(timezone.utc)
        async with self._lock:
            await self._require_not_banned(reporter_id)
            self._require_member_days(reporter_id, member_joined_at)

            pool = self._pool()
            idx = next(
                (i for i, b in enumerate(pool.available) if b.id == bottle_id), None
            )
            if idx is None:
                raise BottleNotFound(f"瓶子 {bottle_id} 不在海里,无法举报。")
            bottle = pool.available[idx]

            if bottle.author_id == reporter_id:
                raise ReportNotAllowedError("不能举报自己发布的瓶子。")
            if any(r.reporter_id == reporter_id for r in bottle.reports):
                raise ReportNotAllowedError("你已经举报过这个瓶子了。")

            _, effective = await self._policy()
            mute = await self.ledger.get_report_mute(
                self.guild_id, self.scope, reporter_id,
                rolling_window_days=self._gov.rolling_window_days,
            )
            false_count = self.ledger.count_false_reports(
                self.guild_id, self.scope, reporter_id,
                now=now, window_days=self._gov.rolling_window_days,
            )
            personal_quota = compute_user_report_quota(
                effective.daily_report_base_quota, false_count, mute is not None,
            )
            counts = await self._user_today_counts(reporter_id)
            if counts["reports"] >= personal_quota:
                if personal_quota <= 0:
                    raise ReportNotAllowedError(
                        "你的举报权当前不可用"
                        + (f"(原因:{mute.reason})" if mute is not None else "(误报扣减)")
                        + "。"
                    )
                raise ReportNotAllowedError(
                    f"今天的举报额度用完了(个人上限 {personal_quota} 次,"
                    f"已用 {counts['reports']} 次)。"
                )

            bottle.reports.append(
                BottleReportRecord(
                    reporter_id=reporter_id, reason=reason, reported_at=now,
                )
            )
            await self._record_activity(reporter_id, KIND_REPORT)
            current_reports = len(bottle.reports)

            if current_reports < effective.report_threshold:
                await self.data_manager.save_data()
                anomalies = await self._detect_anomalies()
                logger.info(
                    "guild %s 用户 %s 举报瓶子 %s(%d/%d)",
                    self.guild_id, reporter_id, bottle_id,
                    current_reports, effective.report_threshold,
                )
                return ReportResult(
                    triggered_removal=False,
                    current_reports=current_reports,
                    threshold=effective.report_threshold,
                    bottle=bottle,
                    author_id=bottle.author_id,
                    anomalies=tuple(anomalies),
                )

            # ---- 凑够 K 票:彻底下架移出池子 + 建案卷留档原文 + 阶梯拉黑 ----
            # 真正移出海里(不再塞进 expired 池让违规内容继续挂在用户列表或保留 DM 回复入口);
            # 原文快照完整保留在 30 天滚动案卷与风纪静默留档中供申诉核对。
            pool.available.pop(idx)
            bottle.removed_by_report_at = now

            prior = self.ledger.count_active_violations(
                self.guild_id, self.scope, bottle.author_id,
                now=now, window_days=self._gov.rolling_window_days,
            )
            violation_count = prior + 1  # 含本次新触发的这一笔
            penalty_days, should_escalate = compute_penalty_days(
                violation_count, self._gov,
            )
            ban_until = now + timedelta(days=penalty_days)

            case = await self.ledger.add_case(
                self.guild_id, self.scope,
                target_id=bottle.id,
                author_id=bottle.author_id,
                title=bottle.title,
                content=bottle.content,
                reporters=[
                    ReportRecord(
                        reporter_id=r.reporter_id,
                        reason=r.reason,
                        reported_at=r.reported_at,
                    )
                    for r in bottle.reports
                ],
                threshold_k=effective.report_threshold,
                penalty_days=penalty_days,
                ban_until=ban_until,
                now=now,
                rolling_window_days=self._gov.rolling_window_days,
            )
            # 封禁原因刻意**不含任何举报人信息** —— 这段文案会进作者的 DM。
            ban = await self.ledger.set_ban(
                self.guild_id, self.scope,
                user_id=bottle.author_id,
                until=ban_until,
                reason=(
                    f"你的漂流瓶「{bottle.title}」被 {current_reports} 位成员举报,"
                    "已被社区举报机制自动下架"
                ),
                source=SOURCE_AUTO_REPORT,
                case_id=case.case_id,
                created_by="system",
                now=now,
                rolling_window_days=self._gov.rolling_window_days,
            )
            await self.data_manager.save_data()
            anomalies = await self._detect_anomalies()
            logger.warning(
                "guild %s 瓶子 %s 被举报下架(作者 %s,第 %d 次违规,封禁 %d 天,案卷 %s)",
                self.guild_id, bottle_id, bottle.author_id,
                violation_count, penalty_days, case.case_id,
            )
            return ReportResult(
                triggered_removal=True,
                current_reports=current_reports,
                threshold=effective.report_threshold,
                bottle=bottle,
                author_id=bottle.author_id,
                case=case,
                ban=ban,
                should_escalate=should_escalate,
                anomalies=tuple(anomalies),
            )

    # ----- 风纪管理与查询 -----

    async def list_recent_cases(self, limit: int | None = 25) -> list[ViolationCase]:
        """近期留档案卷(按时间倒序);limit=None 返回全部供分页视图使用。"""
        return await self.ledger.list_cases(
            self.guild_id, self.scope,
            rolling_window_days=self._gov.rolling_window_days, limit=limit,
        )

    async def list_active_bans(self, limit: int | None = 25) -> list[BanRecord]:
        """当前生效中的黑名单成员(按拉黑时间倒序);limit=None 返回全部供分页视图使用。"""
        return await self.ledger.list_active_bans(
            self.guild_id, self.scope,
            rolling_window_days=self._gov.rolling_window_days, limit=limit,
        )

    async def get_moderation_overview(self) -> dict[str, int]:
        """风纪概况(生效封禁 / 举报冷却 / 留档案卷数量)。"""
        return await self.ledger.overview(
            self.guild_id, self.scope,
            rolling_window_days=self._gov.rolling_window_days,
        )

    async def get_case(self, case_id: str) -> ViolationCase | None:
        return await self.ledger.get_case(
            self.guild_id, self.scope, case_id,
            rolling_window_days=self._gov.rolling_window_days,
        )

    async def get_user_record(self, user_id: str) -> UserRecord:
        """风纪面板「查用户记录」:封禁 / 举报冷却 / 近 rolling_window_days 天案卷。"""
        now = datetime.now(timezone.utc)
        ban = await self.get_ban(user_id)
        mute = await self.ledger.get_report_mute(
            self.guild_id, self.scope, user_id,
            rolling_window_days=self._gov.rolling_window_days,
        )
        cases = [
            c
            for c in await self.ledger.list_cases(
                self.guild_id, self.scope,
                rolling_window_days=self._gov.rolling_window_days,
            )
            if c.author_id == user_id
        ]
        return UserRecord(
            user_id=user_id,
            ban=ban,
            report_mute=mute,
            cases=cases,
            violation_count=self.ledger.count_active_violations(
                self.guild_id, self.scope, user_id,
                now=now, window_days=self._gov.rolling_window_days,
            ),
            false_report_count=self.ledger.count_false_reports(
                self.guild_id, self.scope, user_id,
                now=now, window_days=self._gov.rolling_window_days,
            ),
        )

    async def manual_ban(
        self, *, target_user_id: str, days: int, reason: str, actor_id: str
    ) -> BanRecord:
        """风纪手动拉黑(不建案卷、不留举报人 ID)。"""
        if isinstance(days, bool) or not isinstance(days, int):
            raise InvalidBottleArgument(f"拉黑天数必须是整数,收到 {days!r}。")
        if not MANUAL_BAN_MIN_DAYS <= days <= MANUAL_BAN_MAX_DAYS:
            raise InvalidBottleArgument(
                f"拉黑天数必须是 {MANUAL_BAN_MIN_DAYS} ~ {MANUAL_BAN_MAX_DAYS} 之间的整数,"
                f"收到 {days}。"
            )
        now = datetime.now(timezone.utc)
        return await self.ledger.set_ban(
            self.guild_id, self.scope,
            user_id=target_user_id,
            until=now + timedelta(days=days),
            reason=reason,
            source=SOURCE_MANUAL,
            case_id=None,
            created_by=actor_id,
            now=now,
            rolling_window_days=self._gov.rolling_window_days,
        )

    async def unban_user(self, *, target_user_id: str) -> BanRecord | None:
        """提前解封(**保留案卷污点**)。返回被解除的记录,本来就没封则 None。"""
        return await self.ledger.lift_ban(
            self.guild_id, self.scope, target_user_id,
            rolling_window_days=self._gov.rolling_window_days,
        )

    async def revoke_case(
        self, *, case_id: str, actor_id: str, as_false_positive: bool = True
    ) -> RevokeResult | None:
        """误判撤销:撤销污点 + 解除该案卷带来的封禁 + 举报人误报反噬。"""
        now = datetime.now(timezone.utc)
        outcome = await self.ledger.revoke_case(
            self.guild_id, self.scope,
            case_id=case_id,
            actor_id=actor_id,
            as_false_positive=as_false_positive,
            now=now,
            rolling_window_days=self._gov.rolling_window_days,
        )
        if outcome is None:
            return None

        newly_muted: list[ReportMuteRecord] = []
        if as_false_positive:
            newly_muted = await self.ledger.escalate_false_reporters(
                self.guild_id, self.scope,
                reporter_ids=[r.reporter_id for r in outcome.case.reporters],
                threshold=self._gov.false_report_mute_threshold,
                mute_days=self._gov.false_report_mute_days,
                now=now,
                rolling_window_days=self._gov.rolling_window_days,
            )
        logger.info(
            "guild %s 风纪 %s 撤销案卷 %s(误判=%s,连带解封=%s,新增举报冷却=%d)",
            self.guild_id, actor_id, case_id, as_false_positive,
            outcome.lifted_ban is not None, len(newly_muted),
        )
        return RevokeResult(
            case=outcome.case,
            lifted_ban=outcome.lifted_ban,
            newly_muted=newly_muted,
        )

    def search_bottles(
        self, keyword: str = "", limit: int = 25, *, include_expired: bool = True
    ) -> list[tuple[str, Bottle]]:
        """按关键词搜瓶子(风纪下架用);留空则列最近的。

        默认 include_expired=True:连已经过期/撤回但仍挂在列表里的恶劣瓶子也能被风纪搜到并彻底下架。
        排序:非 expired 优先,同类按创建时间倒序。
        """
        needle = (keyword or "").strip().lower()
        found = [
            (pool_name, b)
            for pool_name, b in self.list_bottles()
            if (include_expired or pool_name != "expired")
            and (
                not needle
                or needle in b.title.lower()
                or needle in b.content.lower()
                or needle in b.id.lower()
            )
        ]
        found.sort(
            key=lambda item: (item[0] != "expired", item[1].created_at),
            reverse=True,
        )
        return found[:limit]
