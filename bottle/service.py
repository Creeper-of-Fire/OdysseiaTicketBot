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

from utility.base_data_manager import AsyncGuildDataManager
from .bottle_config import MAX_DAYS, BottleConfig
from .models import Bottle, GuildBottlePool

logger = logging.getLogger(__name__)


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

    def load_data(self) -> None:
        """同步加载数据文件;任何读取 / 解析 / 校验失败都丢弃并记 error,不抛。"""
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

    def __init__(self, data_manager: BottleDataManager, guild_id: int, config: BottleConfig):
        self.data_manager = data_manager
        self.guild_id = guild_id
        self.config = config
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
    ) -> list[Bottle]:
        """available 池里「捞得到」的候选(筛选逻辑的唯一实现)。

        pick_random_available(抽一个)与 count_available_for(数几个)共用它 ——
        「还能捞到几个」和「实际捞到的是不是这一批」必须是同一套判据,否则面板上
        显示的数量会和真捞出来的结果对不上。
        """
        excluded = set(exclude_ids) if exclude_ids else set()
        return [
            b for b in pool.available
            if b.author_id != exclude_author_id and b.id not in excluded
        ]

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
            now = datetime.now(timezone.utc)
            bottle = Bottle(
                author_id=author_id,
                title=title,
                content=content,
                created_at=now,
                claim_expires_at=None,
                claim_deadline_days=claim_deadline_days,
            )
            pool = self._pool()
            pool.available.append(bottle)
            await self.data_manager.save_data()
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
    ) -> Optional[Bottle]:
        """从 available 池子随机抽一个返回(不动池子,只让 UI DM 展示)。

        - exclude_author_id: 排除该用户发布的瓶子(打捞不该捞到自己的)。
        - exclude_ids: 排除指定瓶子 ID。

        返回的是 deep copy:调用方拿到的是快照,拿不到池内对象引用,
        因此看不到后续写操作的中间态。捞不到符合条件的瓶子时返回 None。

        多个用户可以同时被打捞到同一个瓶子——只有 claim() 才挪池子,做竞态检查。
        """
        async with self._lock:
            pool = self._pool()
            candidates = self._sea_candidates(pool, exclude_author_id, exclude_ids)
            if not candidates:
                return None
            return random.choice(candidates).model_copy(deep=True)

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

            # 4. 名额检查:该用户 claimed 池子的数量
            held = sum(1 for b in pool.claimed if b.claimer_id == claimer_id)
            if held >= self.config.max_held_per_user:
                raise HeldLimitReached(
                    f"你已持有 {held} 个瓶子,达到上限 {self.config.max_held_per_user}。"
                )

            # 5. 挪池子 + 写时间戳
            now = datetime.now(timezone.utc)
            pool.available.pop(idx)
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

    async def expire_bottle(self, *, bottle_id: str, actor_is_admin: bool) -> Bottle:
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
        if not actor_is_admin:
            raise PermissionDenied("手动过期需要管理员权限。")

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
    ) -> int:
        """该用户此刻「还能捞到几个」(同步,无锁,与 get_counts 一致)。

        判据与 pick_random_available 共用 _sea_candidates —— 「可捞数量」的唯一
        真相源在这里,UI 层不要自己再算一遍(自己算必然和真捞的结果对不上)。
        """
        return len(self._sea_candidates(self._pool(), exclude_author_id, exclude_ids))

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

    async def revive_all(self, *, author_id: str) -> int:
        """把该许愿者的**所有** dormant 瓶子重新投放回海(dormant → available)。

        为什么必须重写 created_at:recycle_stale 的沉睡判据就是
        `created_at + sea_lifetime_days < now`,瓶子之所以躺在 dormant 池,正是因为
        created_at 已经超期。不刷新它,瓶子刚回到 available 就会被下一轮 recycle_stale
        立刻再沉下去,「一键重新投放」等于什么都没做。
        重新投放 = 寿命从激活时刻重新算 —— 这是产品语义,不是 bug,不要"修"掉它。

        全程在实例级 asyncio.Lock 内完成「读 → 校验 → 写」+ save_data()。
        没有沉睡瓶子时返回 0,不抛异常、不写盘(避免每次点按钮都触发一次落盘)。

        Returns:
            激活的瓶子数量(该用户没有沉睡瓶子时为 0)。
        """
        async with self._lock:
            pool = self._pool()
            mine = [b for b in pool.dormant if b.author_id == author_id]
            if not mine:
                return 0

            now = datetime.now(timezone.utc)
            pool.dormant = [b for b in pool.dormant if b.author_id != author_id]
            for b in mine:
                b.dormant_at = None
                b.created_at = now
                pool.available.append(b)
            await self.data_manager.save_data()

        logger.info(
            "guild %s 用户 %s 重新投放 %d 个沉睡瓶子回海",
            self.guild_id, author_id, len(mine),
        )
        return len(mine)
