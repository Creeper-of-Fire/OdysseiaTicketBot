"""bottle 系统 cog 入口。

启用流程(纯 lazy,不依赖 bot.guilds):
1. cog_load:注册常驻 BottlePanelView + 启动 recycle_loop 后台 task
2. service_for(guild_id) 是唯一入口:首次调用时 load toml + 建 BottleService + 缓存
   - 刻意不在 cog_load 里遍历 bot.guilds —— setup_hook 阶段 bot.guilds 必为空,
     eager 遍历等于永远空转(面板按钮全废 + 认领超时永不回海)
   - 配置缺失 / 解析失败 / 校验失败 → logger.exception(带完整路径 + pydantic 详情)
     + 抛 BottleConfigError(消息不含路径,由 panel 转成用户友好提示)
3. recycle_loop 每 60 秒遍历 config.GUILD_IDS,逐个 service_for() 做 recycle_stale
   (认领超时回海 + 海里超期沉入沉睡池,返回 RecycleResult)

用户入口:
- `/漂流瓶 面板`(不需要 manage_channels):发一条 ephemeral 的私人面板;
  面板内容由 panel.py 的入口视图提供,这里只负责调它

toml 命令:
- 上传配置 / 下载配置 / 查看配置哈希 走 shared/ 通用 handler
- 上传后只 _invalidate(guild_id) 清缓存,不 eager 重载 —— 首次上传的写盘发生在
  用户点「确认写入」之后,eager 加载必然落空;下次 service_for() 会重新读盘
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import tasks
from pydantic import ValidationError

import config
from shared.config.toml_command import (
    handle_toml_download,
    handle_toml_upload,
    handle_toml_view_hash,
)
from shared.config.toml_manager import TomlConfigManager
from utility.command_naming import prefixed_group
from utility.feature_cog import FeatureCog
from utility.permison import is_admin, is_admin_check

from governance.activity import ActivityDataManager
from governance.ledger import LedgerDataManager
from governance.notifier import build_notice_embed, send_alert, send_audit

from .bottle_config import BottleConfig, BottleConfigError
from .panel import BottlePanelView, error_feedback, send_private_panel
from .service import BottleDataManager, BottleService

if TYPE_CHECKING:
    from main import TicketBot

    from .models import Bottle

logger = logging.getLogger(__name__)

# 「手动过期」autocomplete 的池子状态标签。刻意不含 expired:过期池里的瓶子
# 已经没有"可过期"的动作,列出来只会让 admin 选中后吃报错 —— 许愿者已撤回的瓶子
# (expired 池里 withdrawn_at 非空)因此也一并被排除。
_AUTOCOMPLETE_STATE_LABELS = {
    "available": "海里",
    "claimed": "认领中",
    "completed": "已完成",
    "dormant": "沉睡",
}

# claimed 池里认领者已点「我做完了」(submitted_at 非空)、等许愿者确认的瓶子。
_PENDING_CONFIRM_LABEL = "待确认"

def _autocomplete_state_label(pool_name: str, bottle: "Bottle") -> str | None:
    """autocomplete 候选的状态标签;None = 这个池子不列(expired 池没有可过期的动作)。"""
    state = _AUTOCOMPLETE_STATE_LABELS.get(pool_name)
    if state is None:
        return None
    if pool_name == "claimed" and bottle.submitted_at is not None:
        return _PENDING_CONFIRM_LABEL
    return state


class BottleSystemCog(FeatureCog):
    """bottle 漂流瓶系统 cog。"""

    # ----- 配置管理 -----

    DATA_DIR = Path("data")
    FILENAME_PATTERN = "bottle_{guild_id}.toml"
    DOC_PATH = Path("docs") / "bottle-doc.md"

    def __init__(self, bot: "TicketBot"):
        super().__init__(bot)

        # 唯一的 per-guild 缓存:service 本身持有 config,不再单独存一份
        self._services: dict[int, BottleService] = {}
        # 已记录过"配置缺失 / 非法"完整堆栈的 guild,避免 60 秒一轮的 recycle_loop 刷屏
        self._unconfigured_guilds: set[int] = set()
        self._data_manager = BottleDataManager.get_instance(logger=self.logger)
        # 治理数据管理器:全 bot 单例,注入给每个 per-guild BottleService。
        # 按 guild_id + scope 隔离,未来许愿区接同一套基础设施时用 scope="wish"。
        self._activity_manager = ActivityDataManager.get_instance(logger=self.logger)
        self._ledger_manager = LedgerDataManager.get_instance(logger=self.logger)

        self.toml_manager = TomlConfigManager(
            data_dir=self.DATA_DIR,
            filename_pattern=self.FILENAME_PATTERN,
            model_class=BottleConfig,
            doc_path=self.DOC_PATH,
        )

    # ----- per-guild service(lazy,唯一入口) -----

    def service_for(self, guild_id: int) -> BottleService:
        """取该 guild 的 BottleService;首次调用时 load toml 并缓存。

        唯一入口。bot 重启后 setup_hook 阶段 bot.guilds 必为空,所以这里只按
        guild_id 读磁盘,不依赖 bot 端已知的 guild 列表。

        Raises:
            BottleConfigError: 该 guild 的 toml 缺失 / 解析失败 / 校验失败。
                消息刻意不含文件路径(会被 panel 回显给用户),完整路径与
                pydantic 校验详情只写日志。
        """
        svc = self._services.get(guild_id)
        if svc is not None:
            return svc

        try:
            cfg = self.toml_manager.load(guild_id)
        except (ValidationError, ValueError) as e:
            if guild_id not in self._unconfigured_guilds:
                self._unconfigured_guilds.add(guild_id)
                self.logger.exception(
                    "guild %s 漂流瓶 toml 缺失或非法(文件 %s): %s",
                    guild_id, self.toml_manager.path_for(guild_id), e,
                )
            else:
                self.logger.debug(
                    "guild %s 漂流瓶 toml 仍缺失或非法(已记录过完整堆栈,不重复)",
                    guild_id,
                )
            raise BottleConfigError(
                f"服务器 {guild_id} 的漂流瓶配置缺失或非法,请管理员先上传配置。"
            ) from e

        svc = BottleService(
            self._data_manager, guild_id, cfg,
            activity_manager=self._activity_manager,
            ledger_manager=self._ledger_manager,
        )
        self._services[guild_id] = svc
        self._unconfigured_guilds.discard(guild_id)
        self.logger.info(
            "guild %s 漂流瓶配置已加载(max_held=%d)", guild_id, cfg.max_held_per_user,
        )
        return svc

    # ----- 权限 helper -----

    def can_moderate(self, interaction: discord.Interaction, guild_id: int) -> bool:
        """风纪委员判定:持有 moderator_role_ids 任一角色,**或**顶层 bot 管理员。

        顶层管理员自动享有同等风纪权限 —— 两套判据取并集,不会出现
        「命令认身份组、面板认权限位」的两套真相。
        """
        try:
            cfg = self.service_for(guild_id).config
        except BottleConfigError:
            return False
        role_ids = set(cfg.governance.moderator_role_ids)
        user = interaction.user
        if role_ids and isinstance(user, discord.Member):
            if not role_ids.isdisjoint({role.id for role in user.roles}):
                return True
        return is_admin_check(interaction)

    # ----- 通知分发(供 panel.py / governance_panel.py 调用) -----

    def _guild(self, guild_id: int) -> discord.Guild | None:
        return self.bot.get_guild(guild_id)

    async def notify_audit(
        self,
        guild_id: int,
        *,
        title: str,
        lines: list[str] | None = None,
        fields: list[tuple[str, str, bool]] | None = None,
        description: str | None = None,
        content_snapshot: str | None = None,
        reporter_ids: list[str] | None = None,
        color: discord.Color | None = None,
        footer: str | None = None,
    ) -> None:
        """常规静默留档(始终写日志,配置了频道才发 Embed 卡片)。发送失败绝不抛。"""
        try:
            cfg = self.service_for(guild_id).config
        except BottleConfigError:
            self.logger.warning("guild %s 漂流瓶未配置,跳过治理留档", guild_id)
            return
        await send_audit(
            self.bot, self._guild(guild_id), cfg.notification,
            title=title, lines=lines, fields=fields, description=description,
            content_snapshot=content_snapshot, reporter_ids=reporter_ids,
            color=color, footer=footer,
        )

    async def notify_alert(
        self,
        guild_id: int,
        *,
        title: str,
        lines: list[str] | None = None,
        fields: list[tuple[str, str, bool]] | None = None,
        description: str | None = None,
        color: discord.Color | None = None,
        footer: str | None = None,
        alert_key: str | None = None,
    ) -> None:
        """异常告警(发 Embed 卡片);给了 alert_key 就走冷却,避免同一种异常反复 @风纪。"""
        try:
            svc = self.service_for(guild_id)
        except BottleConfigError:
            self.logger.warning("guild %s 漂流瓶未配置,跳过治理告警", guild_id)
            return
        cfg = svc.config
        if alert_key:
            allowed = await svc.ledger.should_send_alert(
                guild_id, svc.scope, alert_key,
                cooldown_minutes=cfg.governance.policy.alert_cooldown_minutes,
                rolling_window_days=cfg.governance.rolling_window_days,
            )
            if not allowed:
                self.logger.debug(
                    "guild %s 告警 %s 仍在冷却期,跳过", guild_id, alert_key,
                )
                return
        await send_alert(
            self.bot, self._guild(guild_id), cfg.notification,
            title=title, lines=lines, fields=fields, description=description,
            color=color, footer=footer,
        )

    async def notify_anomalies(self, guild_id: int, anomalies) -> None:
        """宏观异常(单日举报 / 私信突增)统一入口。"""
        for alert in anomalies:
            await self.notify_alert(
                guild_id,
                title=f"⚠️ {alert.title}",
                description=alert.detail,
                color=discord.Color.orange(),
                alert_key=alert.kind,
            )

    async def try_dm_user(
        self,
        user_id: str,
        text: str | None = None,
        *,
        embed: discord.Embed | None = None,
    ) -> bool:
        """给用户发 DM(支持 Embed 卡片);失败只记日志,绝不抛(通知失败不能回滚业务)。"""
        try:
            user = await self.bot.fetch_user(int(user_id))
            if embed is not None and text is not None:
                await user.send(content=text, embed=embed)
            elif embed is not None:
                await user.send(embed=embed)
            elif text is not None:
                await user.send(text)
        except (ValueError, discord.HTTPException) as e:
            self.logger.info(
                "治理 DM 发送失败 target=%s (%s: %s)", user_id, type(e).__name__, e,
            )
            return False
        except Exception:
            self.logger.exception("治理 DM 发送时出现非预期异常 target=%s", user_id)
            return False
        return True

    @staticmethod
    def _until_field_value(dt) -> str:
        return f"{discord.utils.format_dt(dt, style='F')}\n({discord.utils.format_dt(dt, style='R')})"

    async def notify_report_result(self, guild_id: int, result, actor_id: str) -> None:
        """举报后的通知分发(结构化 Embed 卡片)。

        自动下架 → 静默留档卡片 + DM 当事人卡片(**绝不含举报人 ID**);累犯达阈值 → @风纪告警卡片。
        """
        if result.triggered_removal and result.case is not None:
            case = result.case
            ban = result.ban
            until_val = self._until_field_value(ban.until) if ban is not None else "—"
            await self.notify_audit(
                guild_id,
                title="⛔ 漂流瓶自动下架与拉黑",
                color=discord.Color.red(),
                fields=[
                    ("成员", f"<@{case.author_id}> (`{case.author_id}`)", False),
                    ("涉及瓶子", f"{case.title} (`{case.target_id[:8]}`)", False),
                    ("拉黑时长", f"{case.penalty_days} 天", True),
                    ("解除时间", until_val, True),
                    ("触发阈值", f"{result.current_reports} / {case.threshold_k} 人", True),
                ],
                content_snapshot=case.content,
                reporter_ids=[r.reporter_id for r in case.reporters],
                footer=f"案卷 ID: {case.case_id}",
            )
            if ban is not None:
                dm_embed = build_notice_embed(
                    title="⛔ 漂流瓶自动下架与拉黑通知",
                    color=discord.Color.red(),
                    description="你发布的漂流瓶被多名社区成员举报，已自动下架并暂时暂停你使用漂流瓶功能。",
                    fields=[
                        ("涉及瓶子", case.title, False),
                        ("拉黑时长", f"{case.penalty_days} 天", True),
                        ("解除时间", until_val, True),
                        ("原因", ban.reason, False),
                        ("申诉方式", "如有异议，请通过本服务器既有的投诉渠道提交申诉。", False),
                    ],
                )
                await self.try_dm_user(case.author_id, embed=dm_embed)
            if result.should_escalate:
                await self.notify_alert(
                    guild_id,
                    title="⚠️ 漂流瓶累犯升级提醒",
                    color=discord.Color.red(),
                    fields=[
                        ("成员", f"<@{case.author_id}> (`{case.author_id}`)", False),
                        ("说明", "该成员在滚动窗口内的有效违规次数已达升级阈值，请风纪委员复核。", False),
                    ],
                    footer=f"案卷 ID: {case.case_id}",
                    alert_key=f"escalate:{case.author_id}",
                )
        await self.notify_anomalies(guild_id, list(result.anomalies))

    async def notify_manual_ban(self, guild_id: int, ban, actor_id: str, reason: str) -> None:
        """手动拉黑:静默留档卡片 + DM 当事人处罚卡片。"""
        until_val = self._until_field_value(ban.until)
        days = max(1, round((ban.until - ban.created_at).total_seconds() / 86400))
        await self.notify_audit(
            guild_id,
            title="⛔ 漂流瓶手动拉黑",
            color=discord.Color.red(),
            fields=[
                ("成员", f"<@{ban.user_id}> (`{ban.user_id}`)", False),
                ("操作者", f"<@{actor_id}> (`{actor_id}`)", False),
                ("时长", f"{days} 天", True),
                ("解除时间", until_val, True),
                ("原因", reason, False),
            ],
        )
        dm_embed = build_notice_embed(
            title="⛔ 漂流瓶拉黑通知",
            color=discord.Color.red(),
            description="你已被风纪委员加入漂流瓶黑名单（暂时暂停使用漂流瓶功能，不影响服务器其他频道发言）。",
            fields=[
                ("时长", f"{days} 天", True),
                ("解除时间", until_val, True),
                ("原因", ban.reason, False),
                ("申诉方式", "如有异议，请通过本服务器既有的投诉渠道提交申诉。", False),
            ],
        )
        await self.try_dm_user(ban.user_id, embed=dm_embed)

    async def notify_unban(
        self, guild_id: int, target_user_id: str, actor_id: str, lifted
    ) -> None:
        """提前移出黑名单:静默留档卡片 + DM 当事人卡片。lifted 为 None 表示本来就没在黑名单里。"""
        if lifted is None:
            return
        await self.notify_audit(
            guild_id,
            title="🔓 漂流瓶移出黑名单",
            color=discord.Color.green(),
            fields=[
                ("成员", f"<@{target_user_id}> (`{target_user_id}`)", False),
                ("操作者", f"<@{actor_id}> (`{actor_id}`)", False),
                ("说明", "已提前移出黑名单（案卷记录保留）", False),
            ],
        )
        dm_embed = build_notice_embed(
            title="✅ 已移出漂流瓶黑名单",
            color=discord.Color.green(),
            description="你已被风纪委员提前移出漂流瓶黑名单，现在可以正常使用漂流瓶功能了。",
        )
        await self.try_dm_user(target_user_id, embed=dm_embed)

    async def notify_revoke(self, guild_id: int, result, actor_id: str) -> None:
        """误判撤销:静默留档卡片 + DM 作者卡片 + 举报人误报达阈值告警卡片。"""
        case = result.case
        await self.notify_audit(
            guild_id,
            title="⚠️ 漂流瓶案卷误判撤销",
            color=discord.Color.orange(),
            fields=[
                ("成员", f"<@{case.author_id}> (`{case.author_id}`)", False),
                ("操作者", f"<@{actor_id}> (`{actor_id}`)", False),
                ("连带移出黑名单", "是" if result.lifted_ban is not None else "否", True),
            ],
            content_snapshot=case.content,
            reporter_ids=[r.reporter_id for r in case.reporters],
            footer=f"案卷 ID: {case.case_id}",
        )
        if result.lifted_ban is not None:
            dm_embed = build_notice_embed(
                title="✅ 漂流瓶举报已撤销",
                color=discord.Color.green(),
                description="针对你的漂流瓶举报经风纪核实已撤销为误判，你已移出黑名单且本次违规记录已清零。",
                fields=[("涉及瓶子", case.title, False)],
            )
            await self.try_dm_user(case.author_id, embed=dm_embed)
        for mute in result.newly_muted:
            await self.notify_alert(
                guild_id,
                title="⚠️ 举报人误报达阈值",
                color=discord.Color.orange(),
                fields=[
                    ("成员", f"<@{mute.user_id}> (`{mute.user_id}`)", False),
                    ("原因", mute.reason, False),
                    ("恢复时间", self._until_field_value(mute.until), False),
                ],
                alert_key=f"false_report:{mute.user_id}",
            )

    def _invalidate(self, guild_id: int) -> None:
        """toml 更新后清缓存,下次 service_for() 重新读盘。

        刻意不做 eager 重载:首次上传的写盘发生在用户点「确认写入」之后,
        这里 eager 加载必然落空。
        """
        self._services.pop(guild_id, None)
        # 配置变了,下次若仍然非法要重新完整记录一次
        self._unconfigured_guilds.discard(guild_id)

    # ----- lifecycle -----

    async def cog_load(self):
        """注册常驻 panel view + 启动后台回收 task。

        刻意不遍历 bot.guilds 做启用:setup_hook 阶段 bot.guilds 必为空,
        启用统一交给 service_for() 的 lazy 路径。
        """
        self.bot.add_view(BottlePanelView(self))
        self.logger.info("常驻漂流瓶面板 View 已注册")

        if not self.recycle_loop.is_running():
            self.recycle_loop.start()
        if not self.density_loop.is_running():
            self.density_loop.start()

    async def cog_unload(self):
        for name, loop in (
            ("recycle_loop", self.recycle_loop),
            ("density_loop", self.density_loop),
        ):
            if not loop.is_running():
                continue
            loop.cancel()
            # discord.py 2.7.1 的 tasks.Loop 没有 __await__,直接 `await loop` 会抛
            # TypeError;要等真正收尾只能 await 底层的 asyncio.Task。
            task = loop._task
            if task is None or task.done():
                continue
            try:
                await task
            except asyncio.CancelledError:
                pass  # cancel 之后的正常收尾
            except Exception:
                self.logger.exception("%s 停止时出错", name)

    @tasks.loop(seconds=60)
    async def recycle_loop(self):
        """每 60 秒遍历 config.GUILD_IDS 做 recycle_stale。"""
        for guild_id in sorted(config.GUILD_IDS):
            already_unconfigured = guild_id in self._unconfigured_guilds
            try:
                svc = self.service_for(guild_id)
            except BottleConfigError:
                if not already_unconfigured:
                    self.logger.info(
                        "guild %s 漂流瓶未配置或配置非法,本轮回收跳过"
                        "(同一份配置不再重复记录)",
                        guild_id,
                    )
                continue

            try:
                # 契约:recycle_stale() 返回 RecycleResult(认领超时回海 + 海里超期沉睡)。
                result = await svc.recycle_stale()
            except Exception:
                self.logger.exception(
                    "guild %s recycle 失败(ERROR:该 guild 本轮暂时跳过)", guild_id,
                )
                continue

            if result.reclaimed:
                self.logger.info(
                    "guild %s recycle: 认领超时回海 %d 个", guild_id, result.reclaimed,
                )
            if result.sunk:
                self.logger.info(
                    "guild %s recycle: 海里超期沉入沉睡池 %d 个", guild_id, result.sunk,
                )

    @recycle_loop.before_loop
    async def before_recycle_loop(self):
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=15)
    async def density_loop(self):
        """每 15 分钟重算各 guild 海里瓶子的语义密度(加权抽样用)。

        间隔固定 15 分钟、不做成配置:池子构成变化没那么快,而计算是 O(N²)
        的纯 Python —— 当前 203 瓶约 1-2 秒,涨到千级会跑几十秒,再频繁就
        得不偿失。真要调频率,改这里而不是加一个 admin 永远用不上的旋钮。

        某个 guild 失败只跳过本轮,不影响其他 guild。
        """
        for guild_id in sorted(config.GUILD_IDS):
            if guild_id in self._unconfigured_guilds:
                continue
            try:
                svc = self.service_for(guild_id)
            except BottleConfigError:
                # recycle_loop 已经记过「未配置」日志,这里不重复刷屏。
                continue
            if not svc.config.weighting.enabled:
                continue
            try:
                changed = await svc.recompute_density()
            except Exception:
                self.logger.exception(
                    "guild %s 密度重算失败(ERROR:该 guild 本轮暂时跳过)", guild_id,
                )
                continue
            if changed:
                self.logger.info(
                    "guild %s 密度重算: %d 个瓶子密度变化", guild_id, changed,
                )

    @density_loop.before_loop
    async def before_density_loop(self):
        await self.bot.wait_until_ready()

    # ----- slash commands -----

    # 两个组:用户入口「漂流瓶」下只有「面板」(人人可用),admin 运维命令在
    # 「漂流瓶管理」。组名走 prefixed_group(前缀轮子)。
    #
    # 权限一律走 utility.permison 的 is_admin / is_admin_check —— 项目的标准是基于
    # config 的 ADMIN_USER_IDS / ADMIN_ROLE_IDS / SUPER_ADMIN_USER_IDS,不是 Discord
    # 权限位。之前用 has_permissions(manage_channels=True) 和手写
    # guild_permissions.manage_channels,判据是另一套标准,结果在 ADMIN_USER_IDS 里
    # 但没有该权限位的人(比如项目作者)被挡住。
    #
    # 两个组都**不设** default_permissions:那个字段基于 Discord 权限位,和 is_admin()
    # 的判据不是一回事 —— 设了会让有 admin 身份但没该权限位的人在自动补全里根本
    # 看不到命令。权限完全由 is_admin 在运行时把关。
    bottle_group = prefixed_group(
        "漂流瓶",
        description="漂流瓶:打开你的心愿面板",
        guild_ids=[gid for gid in config.GUILD_IDS],
    )

    @bottle_group.command(
        name="面板",
        description="打开你自己的漂流瓶面板(仅你可见);管理员可发布公开入口",
    )
    @app_commands.rename(public="公开")
    @app_commands.describe(public="把公开入口面板发布到当前频道(管理员)")
    async def cmd_panel(self, interaction: discord.Interaction, public: bool = False):
        """默认发 ephemeral 私人面板;public=True 时(admin)往当前频道发常驻入口面板。

        「面板」本身人人可用,所以整体不能挂 @is_admin();公开分支用 is_admin_check()
        做同一套判定 —— 标准与 admin 组一致,不会出现「这里认权限位、那里认身份组」。
        """
        gid = interaction.guild_id
        if gid is None:
            await interaction.response.send_message("❌ 只能在服务器中使用。", ephemeral=True)
            return

        if not public:
            # 配置校验 / 视图构造 / 发送全在 panel.send_private_panel,这里不重复实现
            # (否则和常驻面板按钮那条路径就是两套真相)。
            await send_private_panel(interaction, self, gid)
            return

        if not is_admin_check(interaction):
            await interaction.response.send_message(
                "❌ **权限不足**\n发布公开入口面板需要**管理员**权限。", ephemeral=True,
            )
            return
        channel = interaction.channel
        if channel is None:
            await interaction.response.send_message("❌ 无法定位当前频道。", ephemeral=True)
            return

        # 发布前确认该 guild 配置可用,避免发出一个点了就报错的 panel
        try:
            self.service_for(gid)
        except BottleConfigError:
            await interaction.response.send_message(
                "❌ 当前服务器尚未配置漂流瓶功能,请管理员先上传配置。", ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            # 刻意不显示海里 / 已认领 / 已完成的计数:那是发布那一刻的快照,
            # 永不刷新,会误导用户(看到「海里 0」但实际有瓶子)
            embed = discord.Embed(
                title="🌊 心愿漂流瓶",
                description=(
                    "把你的心愿、求助或想找人一起做的事装进瓶子扔出去，等有缘人帮你实现。\n\n"
                    "**📌 怎么用**\n"
                    "• **🌊 我的漂流瓶** — 查看你发过和认领的瓶子，用来联系对方、标记或确认完成、撤回，以及把很久没人捞的旧瓶子重新扔回海里\n"
                    "• **📮 扔一个** — 写下你的心愿和希望完成的时间，放进海里\n"
                    "• **🎣 捞一个** — 随机看别人的瓶子；想帮忙就点「认领」，看到违规内容直接点「举报」\n"
                    "• **⚙️ 规则与管理** — 查看当前的数量限制和你的剩余额度（根据海况动态调整）\n\n"
                    "-# 瓶子会显示你的账号，方便互相联系，不是匿名树洞。\n"
                    "-# 认领后超过约定时间没完成会自动退回海里。\n"
                    "-# BOT 目前采取自助管理，遇到骂人、骚扰等违规内容请直接举报，多人举报会暂时把对方加入本 BOT 黑名单。"
                ),
                color=discord.Color.blue(),
            )
            view = BottlePanelView(self)
            await channel.send(embed=embed, view=view)
        except discord.Forbidden:
            await interaction.edit_original_response(content="❌ 没有权限在该频道发消息。")
            return
        except Exception as e:
            # 统一走 panel 的 error_feedback:业务错误回显业务文案,非预期异常只给
            # 错误标识 + logger.exception 完整堆栈,绝不回显 str(e)(会泄露内部细节)。
            await interaction.edit_original_response(
                content=error_feedback(e, f"发布公开面板失败 guild={gid}")
            )
            return
        await interaction.edit_original_response(content="✅ 公开入口面板已发布到当前频道。")

    bottle_admin_group = prefixed_group(
        "漂流瓶管理",
        description="漂流瓶运维:手动过期 / toml 配置",
        guild_ids=[gid for gid in config.GUILD_IDS],
    )

    @bottle_admin_group.command(
        name="手动过期",
        description="把指定瓶子直接挪进过期池(管理员操作,不可撤销)",
    )
    @app_commands.describe(bottle_id="瓶子 ID(输入时会自动列出候选)")
    @is_admin()
    async def cmd_expire_bottle(self, interaction: discord.Interaction, bottle_id: str):
        gid = interaction.guild_id
        if gid is None:
            await interaction.response.send_message("❌ 只能在服务器中使用。", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            svc = self.service_for(gid)
        except BottleConfigError:
            await interaction.edit_original_response(
                content="❌ 当前服务器尚未配置漂流瓶功能,请管理员先上传配置。"
            )
            return

        try:
            bottle = await svc.expire_bottle(bottle_id=bottle_id, actor_is_admin=True)
        except Exception as e:
            # 统一走 panel 的 error_feedback:业务错误回显业务文案;BottleDataCorrupted
            # (消息里是数据文件路径 / 解析细节)和非预期异常只给错误标识。
            # 原来的 except BottleError 会把 BottleDataCorrupted 的内部路径回显给 admin。
            await interaction.edit_original_response(
                content=error_feedback(e, f"手动过期失败 guild={gid} bottle={bottle_id}")
            )
            return

        await interaction.edit_original_response(
            content=f"✅ 瓶子「{bottle.title}」已挪进过期池。"
        )

    @cmd_expire_bottle.autocomplete("bottle_id")
    async def _autocomplete_bottle_id(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """从该 guild 的 available / claimed / completed / dormant 池子列候选;配置缺失 → 空列表。

        刻意不列 expired 池:那里的瓶子已经没有"可过期"的动作,列出来只会让 admin
        选中后吃「已经在过期池里」的报错 —— 许愿者已撤回的瓶子(withdrawn_at 非空)
        也在 expired 池里,一并被排除。claimed 池里 submitted_at 非空的标「待确认」,
        与「认领中」区分开。日志由 service_for() 负责:首次完整堆栈,重复只 debug。
        """
        gid = interaction.guild_id
        if gid is None:
            return []
        try:
            svc = self.service_for(gid)
        except BottleConfigError:
            return []

        needle = current.strip().lower()
        choices: list[app_commands.Choice[str]] = []
        for pool_name, b in svc.list_bottles():
            state = _autocomplete_state_label(pool_name, b)
            if state is None:
                continue  # expired 池(含已撤回):没有"可过期"的动作,列出来只会让 admin 吃报错
            if needle and needle not in b.title.lower() and needle not in b.id.lower():
                continue
            label = f"{b.title} · {state} · {b.id[:8]}"
            if len(label) > 100:  # discord Choice.name 上限 100 字符
                label = label[:99] + "…"
            choices.append(app_commands.Choice(name=label, value=b.id))
            if len(choices) >= 25:  # discord autocomplete 上限 25 条
                return choices
        return choices

    @bottle_admin_group.command(
        name="上传配置",
        description="上传修改后的 toml;本地有配置时必须把 SHA-256 粘到 hash_str 字段",
    )
    @app_commands.describe(
        toml_file="修改后的 toml 文件",
        hash_str="SHA-256 校验值(前 12 字符);首次上传可省",
    )
    @is_admin()
    async def cmd_upload_config(
        self,
        interaction: discord.Interaction,
        toml_file: discord.Attachment,
        hash_str: str | None = None,
    ):
        gid = interaction.guild_id
        await handle_toml_upload(
            interaction,
            manager=self.toml_manager,
            toml_file=toml_file,
            hash_str=hash_str,
            label="bottle",
            permission_check=None,
        )
        # 只清缓存,不 eager 重载:首次上传的写盘发生在用户点「确认写入」之后,
        # eager 加载必然落空;下次 service_for() 会重新读盘,两种时序都正确。
        if gid is not None:
            self._invalidate(gid)

    @bottle_admin_group.command(
        name="下载配置",
        description="下载当前 toml + 教程 doc;当前 SHA-256 前 12 字符在 embed 里显示",
    )
    @is_admin()
    async def cmd_download_config(self, interaction: discord.Interaction):
        await handle_toml_download(
            interaction,
            manager=self.toml_manager,
            label="bottle",
            permission_check=None,
        )

    @bottle_admin_group.command(
        name="查看配置哈希",
        description="查看当前 toml 的 SHA-256(上传时用来防止覆盖别人版本)",
    )
    @is_admin()
    async def cmd_view_hash(self, interaction: discord.Interaction):
        await handle_toml_view_hash(
            interaction,
            manager=self.toml_manager,
            label="bottle",
            permission_check=None,
        )



async def setup(bot: "TicketBot"):
    """cog setup hook。"""
    await bot.add_cog(BottleSystemCog(bot))
