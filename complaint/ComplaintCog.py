from __future__ import annotations

import asyncio
import logging
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config
from shared.config.toml_command import (
    handle_toml_download,
    handle_toml_upload,
    handle_toml_view_hash,
)
from shared.config.toml_manager import TomlConfigManager
from utility.command_naming import prefixed_group, prefixed_name
from utility.feature_cog import FeatureCog
from utility.helpers import try_get_member
from utility.message import resolve_sendable, send_message
from utility.permison import is_admin, is_admin_user
from .config.models import ComplaintConfig, ComplaintTypeConfig
from .services.archive_guard import ArchivePermissionError
from .services.archive_service import ComplaintArchiveService
from .services.channel_meta import ComplaintChannelManager, ComplaintChannelMeta, ScheduledClose
from .services.channel_service import create_complaint_channel, render_notify_message, ticket_display
from .services.counter_service import TicketCounterService
from .ui.embeds import (
    build_archive_confirm_embed,
    build_confirm_embed,
    build_entry_embed,
    build_error_embed,
    build_manage_panel_embed,
    build_notify_embed,
    build_success_embed,
)
from .ui.i18n import normalize_locale, t
from .ui.views import ArchiveConfirmView, ConfirmProceedView, DeleteChannelView, EntryView, ManagePanelView

if TYPE_CHECKING:
    from main import TicketBot

logger = logging.getLogger(__name__)


def _is_complainant_reply(message: discord.Message, complainant_id: int) -> bool:
    # 不依赖正文，纯附件、贴纸和转发也算发言。置顶等系统事件不算。
    return (
        message.author.id == complainant_id
        and not message.author.bot
        and message.webhook_id is None
        and message.type in (discord.MessageType.default, discord.MessageType.reply)
    )


async def _has_reply_since(
    channel: discord.TextChannel, complainant_id: int, after_id: int | None, latest: discord.Message,
) -> bool:
    if after_id is None or latest.id <= after_id:
        return False
    if _is_complainant_reply(latest, complainant_id):
        return True
    # 断线期间投诉人发言后可能还有其他人跟帖，不能只检查最后一条。
    async for message in channel.history(limit=None, after=discord.Object(id=after_id), before=latest):
        if _is_complainant_reply(message, complainant_id):
            return True
    return False


class ComplaintCog(FeatureCog):
    """投诉系统 Cog。"""

    def __init__(self, bot: TicketBot):
        super().__init__(bot)
        self._configs: dict[int, ComplaintConfig] = {}
        self._archive_services: dict[int, ComplaintArchiveService] = {}
        self._pending_forms: dict[tuple[int, str], dict[str, str]] = {}
        self._counter_service = TicketCounterService()
        self.channel_manager = ComplaintChannelManager.get_instance()
        self._closing_ticket = False

        # 配置管理：使用 shared/ 通用 toml_manager + handler
        self.manager = TomlConfigManager(
            data_dir=Path("data"),
            filename_pattern="complaint_{guild_id}.toml",
            model_class=ComplaintConfig,
            doc_path=Path("docs") / "投诉系统使用手册.md",
        )

        for locale in ("zh", "en"):
            bot.add_view(EntryView(self, locale))
            bot.add_view(ArchiveConfirmView(self, locale))
            bot.add_view(DeleteChannelView(self, locale))
            bot.add_view(ManagePanelView(self, locale))
        self.logger.info("投诉系统 Cog 已加载")

    async def cog_load(self):
        self.check_scheduled_closes.start()

    async def cog_unload(self):
        # 让正在写盘或归档的工单走完，避免重载后两个循环同时操作频道。
        loop = self.check_scheduled_closes
        if self._closing_ticket:
            loop.stop()
        else:
            loop.cancel()
        task = loop.get_task()
        if task and not task.done():
            try:
                await task
            except asyncio.CancelledError:
                pass

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if not message.guild or not isinstance(message.channel, discord.TextChannel):
            return
        guild_id, channel_id = message.guild.id, message.channel.id
        manager = self.channel_manager
        meta = manager.get_channel_meta(guild_id, channel_id)
        if not meta or not _is_complainant_reply(message, meta.complainant_id):
            return

        # 可能正处于设置定时的写盘或公告阶段。等锁后重新检查，不能吞掉这条回复。
        async with manager.ticket_lock(channel_id):
            if manager.get_channel_meta(guild_id, channel_id) is not meta:
                return
            plan = meta.scheduled_close
            if not plan or (plan.created_id is not None and message.id <= plan.created_id):
                return
            if not self.get_config(guild_id).global_.scheduled_close_cancel_on_reply:
                return
            try:
                await manager.set_schedule(meta, None)
            except Exception:
                self.logger.exception("回复取消定时关闭写入失败 (guild=%s channel=%s)", guild_id, channel_id)
                await message.channel.send(t(meta.locale, "schedule.save_failed"))
                return
            await self._notify_reply_cancelled(message.channel, meta, plan)

    async def _notify_reply_cancelled(
        self, channel: discord.TextChannel, meta: ComplaintChannelMeta, plan: ScheduledClose,
    ) -> None:
        """仅在工单内通知处理组，不转发投诉内容。此时计划已从磁盘移除。"""
        guild = channel.guild
        try:
            cfg = self.get_config(guild.id)
            role_ids = cfg.get_type_target_role_ids(cfg.get_complaint_type(meta.type_id))
            can_ping = guild.me is not None and channel.permissions_for(guild.me).mention_everyone
            roles = []
            for role_id in role_ids:
                role = guild.get_role(role_id)
                if role and role.id != guild.id and (role.mentionable or can_ping):
                    roles.append(role)
            allowed = discord.AllowedMentions.none()
            if roles:
                allowed.roles = roles
                target = " ".join(role.mention for role in roles)
            else:
                allowed.users = [discord.Object(id=plan.operator_id)]
                target = f"<@{plan.operator_id}>"
            await channel.send(
                f"{target} {t(meta.locale, 'schedule.reply_cancelled')}", allowed_mentions=allowed,
            )
        except Exception:
            self.logger.exception("已取消定时关闭，但通知失败 (guild=%s channel=%s)", guild.id, channel.id)

    @tasks.loop(seconds=15)
    async def check_scheduled_closes(self):
        if not self.bot.is_ready():
            return
        now = time.time()
        due = [
            (gid, cid, meta.scheduled_close)
            for gid, data in self.channel_manager.data.items()
            for cid, meta in data.channels.items()
            if meta.scheduled_close and meta.scheduled_close.due_at <= now
        ]
        for guild_id, channel_id, plan in due:
            self._closing_ticket = True
            try:
                await self._run_scheduled_close(int(guild_id), int(channel_id), plan)
            except Exception:
                self.logger.exception("定时关闭任务失败 (guild=%s channel=%s)", guild_id, channel_id)
            finally:
                self._closing_ticket = False

    async def _run_scheduled_close(
        self, guild_id: int, channel_id: int, plan: ScheduledClose,
    ) -> None:
        guild = self.bot.get_guild(guild_id)
        manager = self.channel_manager
        lock = manager.ticket_lock(channel_id)
        if not guild or guild.unavailable or lock.locked():
            return
        async with lock:
            meta = manager.get_channel_meta(guild_id, channel_id)
            if not meta or meta.scheduled_close is not plan or plan.due_at > time.time():
                return
            # 在任何外部操作前持久化消费任务。失败或执行中断后不重复归档、删除。
            await manager.set_schedule(meta, None)
            channel = None
            try:
                channel = await guild.fetch_channel(channel_id)
                if not isinstance(channel, discord.TextChannel) or channel.guild.id != guild_id:
                    raise RuntimeError("工单频道不匹配")
                latest = await anext(channel.history(limit=1), None)
                if not latest:
                    raise RuntimeError("无法读取工单历史")
                cancel_on_reply = self.get_config(guild_id).global_.scheduled_close_cancel_on_reply
                if cancel_on_reply and await _has_reply_since(
                    channel, meta.complainant_id, plan.created_id, latest,
                ):
                    await self._notify_reply_cancelled(channel, meta, plan)
                    return
                operator = await guild.fetch_member(plan.operator_id)
                if not is_admin_user(operator):
                    raise RuntimeError("设置定时的管理员已无权限")
                await self._get_archive_service(guild_id).archive_ticket(
                    channel, meta, operator, meta.locale, scheduled=True,
                )
                # 生成带附件的归档可能耗时较长，防止这期间的跟进消息丢失。
                current = await anext(channel.history(limit=1), None)
                if not current or current.id != latest.id:
                    if cancel_on_reply and current and await _has_reply_since(
                        channel, meta.complainant_id, latest.id, current,
                    ):
                        await self._notify_reply_cancelled(channel, meta, plan)
                        return
                    raise RuntimeError("归档期间工单消息发生变化")
                await self.delete_ticket(channel, reason=f"投诉工单定时关闭（管理员 {operator.id}）")
            except Exception:
                self.logger.exception("定时关闭已停止 (guild=%s channel=%s)", guild_id, channel_id)
                if isinstance(channel, discord.TextChannel) and channel.guild.id == guild_id:
                    await channel.send(t(meta.locale, "schedule.failed"))

    async def delete_ticket(self, channel: discord.TextChannel, *, reason: str) -> None:
        await channel.delete(reason=reason)
        self.channel_manager.remove_channel(channel.guild.id, channel.id)
        await self.channel_manager.force_save()

    def get_config(self, guild_id: int) -> ComplaintConfig:
        """按 guild_id 获取配置（延迟加载 + 缓存）。"""
        if guild_id not in self._configs:
            self._configs[guild_id] = self.manager.load(guild_id)
            self._archive_services[guild_id] = ComplaintArchiveService(self._configs[guild_id])
        return self._configs[guild_id]

    def _invalidate_config(self, guild_id: int) -> None:
        """清除缓存，下次访问时重新加载。"""
        self._configs.pop(guild_id, None)
        self._archive_services.pop(guild_id, None)

    def _get_archive_service(self, guild_id: int) -> ComplaintArchiveService:
        """按 guild_id 获取归档服务实例（依赖配置缓存）。"""
        self.get_config(guild_id)
        return self._archive_services[guild_id]

    # ================= 斜杠命令 =================

    complaint_group = prefixed_group(
        "投诉管理",
        description="投诉系统管理命令",
        guild_ids=[gid for gid in config.GUILD_IDS],
        default_permissions=discord.Permissions(manage_roles=True),
    )

    @complaint_group.command(name="发布入口面板", description="在当前频道发布投诉入口面板")
    @app_commands.rename(language="语言")
    @app_commands.describe(language="面板语言：中文 / English")
    @app_commands.choices(language=[
        app_commands.Choice(name="中文", value="zh"),
        app_commands.Choice(name="English", value="en"),
    ])
    @is_admin()
    async def cmd_post_entry(
        self,
        interaction: discord.Interaction,
        language: app_commands.Choice[str] | None = None,
    ):
        locale = normalize_locale(language.value if language else "zh")
        target = interaction.channel
        if target is None:
            await interaction.response.send_message(
                t(locale, "entry.no_channel"), ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await send_message(
                target,
                embed=build_entry_embed(locale),
                view=EntryView(self, locale),
            )
        except discord.Forbidden:
            await interaction.edit_original_response(
                content=t(locale, "entry.no_permission")
            )
            return
        except Exception as e:
            await interaction.edit_original_response(
                content=t(locale, "entry.post_failed", error=e)
            )
            return

        mention = target.mention if hasattr(target, "mention") else target.name
        await interaction.edit_original_response(
            content=t(locale, "entry.posted", channel=mention)
        )

    @complaint_group.command(name="重载配置", description="从 TOML 文件重新加载投诉配置")
    @is_admin()
    async def cmd_reload(self, interaction: discord.Interaction):
        if not interaction.guild:
            await interaction.response.send_message("请在服务器内使用。", ephemeral=True)
            return

        guild_id = interaction.guild.id
        self._invalidate_config(guild_id)
        try:
            cfg = self.get_config(guild_id)
        except Exception as e:
            await interaction.response.send_message(f"重载失败：{e}", ephemeral=True)
            return

        await interaction.response.send_message(
            f"✅ 配置已重新加载。{len(cfg.types)} 个投诉类型，"
            f"{len(cfg.role_groups)} 个身份组。",
            ephemeral=True,
        )

    @complaint_group.command(
        name="下载配置",
        description="下载 toml + doc + 当前 sha256（请妥善保管 .sha256 用于上传校验）",
    )
    @is_admin()
    async def cmd_download_config(self, interaction: discord.Interaction):
        await handle_toml_download(
            interaction,
            manager=self.manager,
            label="complaint",
            permission_check=None,  # is_admin() 装饰器已检查
        )

    @complaint_group.command(
        name="上传配置",
        description="上传修改后的 toml；本地有配置时必须输入 SHA-256（前 12 字符足够）",
    )
    @app_commands.rename(config_file="配置文件")
    @app_commands.describe(
        config_file="上传编辑后的 TOML 配置文件",
        hash_str="SHA-256 校验值（前 12 字符足够，完整也可以）；首次上传可省",
    )
    @is_admin()
    async def cmd_upload_config(
            self,
            interaction: discord.Interaction,
            config_file: discord.Attachment,
            hash_str: str | None = None,
    ):
        guild_id = interaction.guild.id if interaction.guild else 0
        await handle_toml_upload(
            interaction,
            manager=self.manager,
            toml_file=config_file,
            hash_str=hash_str,
            label="complaint",
            permission_check=None,
        )
        # 上传成功后失效缓存（让下次访问重新读文件）
        if guild_id:
            self._invalidate_config(guild_id)

    @complaint_group.command(
        name="查看配置哈希",
        description="查看当前 toml 的 SHA-256（上传时用来防止覆盖别人版本）",
    )
    @is_admin()
    async def cmd_view_hash(self, interaction: discord.Interaction):
        await handle_toml_view_hash(
            interaction,
            manager=self.manager,
            label="complaint",
            permission_check=None,
        )

    @complaint_group.command(name="重发管理面板", description="在当前投诉频道重新发送管理面板")
    @is_admin()
    async def cmd_resend_panel(self, interaction: discord.Interaction):
        if not interaction.guild or not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.send_message("请在服务器频道内使用。", ephemeral=True)
            return

        meta = self.channel_manager.get_channel_meta(interaction.guild.id, interaction.channel.id)
        if meta is None:
            await interaction.response.send_message("当前频道不是投诉频道。", ephemeral=True)
            return

        locale = normalize_locale(meta.locale)
        manage_view = ManagePanelView(self, locale)
        await send_message(
            interaction.channel,
            embed=build_manage_panel_embed(locale),
            view=manage_view,
        )
        self.bot.add_view(manage_view)
        await interaction.response.send_message(
            t(locale, "manage.resent"), ephemeral=True,
        )

    @complaint_group.command(name="强制归档", description="在当前投诉频道发起归档")
    @is_admin()
    async def cmd_force_archive(self, interaction: discord.Interaction):
        if not interaction.guild or not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.send_message("请在服务器频道内使用。", ephemeral=True)
            return

        channel = interaction.channel
        cfg = self.get_config(interaction.guild.id)
        if channel.category_id not in cfg.get_all_category_ids():
            await interaction.response.send_message("该频道不在投诉分类下，无法归档。", ephemeral=True)
            return

        meta = self.channel_manager.get_channel_meta(interaction.guild.id, channel.id)
        locale = normalize_locale(meta.locale if meta else "zh")
        await interaction.response.send_message(
            embed=build_archive_confirm_embed(
                operator_mention=interaction.user.mention,
                locale=locale,
            ),
            view=ArchiveConfirmView(self, locale),
        )

    @complaint_group.command(name="召唤", description="通过用户ID或@提及召唤用户到当前投诉频道")
    @app_commands.rename(用户="用户标识")
    @app_commands.describe(用户="用户ID、@提及，或逗号分隔的多个标识")
    @is_admin()
    async def cmd_summon(self, interaction: discord.Interaction, 用户: str):
        if not interaction.guild or not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.send_message("请在服务器频道内使用。", ephemeral=True)
            return

        meta = self.channel_manager.get_channel_meta(interaction.guild.id, interaction.channel.id)
        if meta is None:
            await interaction.response.send_message("当前频道不是投诉频道。", ephemeral=True)
            return

        raw_parts = [s.strip() for s in 用户.replace("，", ",").split(",") if s.strip()]
        parsed_ids: list[int] = []
        invalid: list[str] = []

        for raw in raw_parts:
            m = re.match(r"^<@!?(\d+)>$", raw)
            if m:
                parsed_ids.append(int(m.group(1)))
            elif raw.isdigit():
                parsed_ids.append(int(raw))
            else:
                invalid.append(raw)

        if not parsed_ids:
            msg = f"未识别到有效的用户ID。无法解析：{', '.join(invalid)}" if invalid else "未提供任何用户标识。"
            await interaction.response.send_message(msg, ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        channel = interaction.channel
        guild = interaction.guild
        added: list[str] = []
        not_found: list[int] = []
        forbidden: list[tuple[discord.Member, discord.Forbidden]] = []

        for uid in parsed_ids:
            member = await try_get_member(guild, uid)
            if not member:
                not_found.append(uid)
                continue

            try:
                await channel.set_permissions(
                    member,
                    view_channel=True,
                    send_messages=True,
                    read_message_history=True,
                    attach_files=True,
                    reason=f"召唤用户：{member}（by {interaction.user}）",
                )
                added.append(member.mention)
            except discord.Forbidden as e:
                # 已知错误：BOT 缺少频道权限。转译给操作者，并把异常原文记入日志。
                # 其余异常不捕获，直接上抛，由 discord.py 默认错误处理记录完整堆栈。
                forbidden.append((member, e))

        if forbidden:
            logger.error(
                "召唤用户设置频道权限被拒（guild=%s channel=%s 操作者=%s）：%s",
                guild.id,
                channel.id,
                interaction.user,
                "; ".join(f"{m} (id={m.id}): {e!r}" for m, e in forbidden),
            )
        if not_found:
            logger.warning(
                "召唤用户跳过（不在本服务器，guild=%s channel=%s 操作者=%s）：%s",
                guild.id,
                channel.id,
                interaction.user,
                ", ".join(f"id={uid}" for uid in not_found),
            )

        if added:
            await send_message(
                channel,
                content=f"👤 已召唤用户：{' '.join(added)}",
                allowed_mentions=discord.AllowedMentions(users=True, everyone=False),
            )

        parts: list[str] = []
        if added:
            parts.append(f"✅ 已成功召唤 {len(added)} 位用户。")
        if forbidden:
            parts.append(
                "⚠️ 以下用户召唤失败（机器人权限不足，无法调整频道权限，请联系管理员）："
                + "、".join(m.mention for m, _ in forbidden)
                + "。"
            )
        if not_found:
            parts.append(
                "⚠️ 以下用户不在本服务器，未召唤："
                + "、".join(f"`{uid}`" for uid in not_found)
                + "。"
            )
        if invalid:
            parts.append(f"❌ 无法解析：{', '.join(invalid)}")

        text = "\n".join(parts)
        await interaction.edit_original_response(
            embed=build_success_embed(text) if added else build_error_embed(text),
        )

    # ================= 表单 & 频道创建 =================

    async def handle_form_submit(
            self,
            interaction: discord.Interaction,
            *,
            type_config: ComplaintTypeConfig | None,
            form_data: dict[str, str],
            cfg: ComplaintConfig | None = None,
            locale: str = "zh",
    ) -> None:
        """处理表单提交：所有类型统一走二次确认，再创建频道。

        二次确认让用户在填完表单后有"反悔"的机会——之前 per-type 的
        requires_confirm 字段导致部分类型直接跳到创建，体验不一致。
        """
        if type_config is None:
            await interaction.response.send_message(
                t(locale, "confirm.internal_type_lost"), ephemeral=True,
            )
            return

        # modal 没传 cfg 时按需补取（防御性，正常路径 modal 已传）。
        if cfg is None and interaction.guild:
            cfg = self.get_config(interaction.guild.id)
        if cfg is None:
            await interaction.response.send_message(
                t(locale, "confirm.internal_config_lost"), ephemeral=True,
            )
            return
        self._pending_forms[(interaction.user.id, type_config.id)] = form_data
        embed = build_confirm_embed(cfg, type_config, locale)
        view = ConfirmProceedView(self, type_config.id, interaction.user.id, locale)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    async def _do_create_channel(
            self,
            interaction: discord.Interaction,
            type_config: ComplaintTypeConfig,
            form_data: dict[str, str],
            locale: str = "zh",
    ) -> None:
        """执行投诉频道创建：分配工单编号、创建频道、发送初始消息。"""
        if not interaction.guild:
            await interaction.response.send_message(
                t(locale, "common.not_in_guild"), ephemeral=True,
            )
            return

        if not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                t(locale, "create.member_error"), ephemeral=True,
            )
            return

        if interaction.response.is_done():
            await interaction.edit_original_response(content=t(locale, "create.creating"))
            followup = interaction.followup
        else:
            await interaction.response.defer(ephemeral=True, thinking=True)
            followup = interaction.followup

        cfg = self.get_config(interaction.guild.id)

        # --- 获取 ticket 编号 ---
        archive_channel_id = cfg.guild.archive_channel_id
        if not archive_channel_id:
            await followup.send(t(locale, "create.no_archive", command_name=prefixed_name('投诉管理')), ephemeral=True)
            return

        archive_channel = await resolve_sendable(
            self.bot, interaction.guild, archive_channel_id,
        )
        if archive_channel is None:
            await followup.send(t(locale, "create.archive_unavailable"), ephemeral=True)
            return

        try:
            reserved = await self._counter_service.reserve_number(
                interaction.guild.id, archive_channel,
            )
        except ArchivePermissionError as e:
            # 归档频道权限不足：明确告诉用户缺什么权限，而不是让异常逃逸。
            self.logger.warning(
                "归档频道 %s 权限不足：%s", e.channel_id, "、".join(e.missing),
            )
            await followup.send(
                t(
                    locale,
                    "create.archive_no_permission",
                    channel_id=e.channel_id,
                    permissions="、".join(e.missing),
                ),
                ephemeral=True,
            )
            return
        except discord.Forbidden:
            # 权限在预检与实际请求之间被改动，或 Discord 侧的其他 403。
            self.logger.warning("归档频道 %s 拒绝访问", archive_channel_id, exc_info=True)
            await followup.send(
                t(locale, "create.archive_forbidden", channel_id=archive_channel_id),
                ephemeral=True,
            )
            return
        except RuntimeError as e:
            await followup.send(str(e), ephemeral=True)
            return
        ticket_number = reserved.number

        # --- 创建频道 ---
        channel: discord.TextChannel | None = None
        try:
            channel = await create_complaint_channel(
                cog=self,
                guild=interaction.guild,
                complainant=interaction.user,
                type_config=type_config,
                form_data=form_data,
                full_config=cfg,
                ticket_number=ticket_number,
                locale=locale,
            )
        except Exception as e:
            self.logger.error("创建投诉频道失败: %s", e, exc_info=True)
            # 回滚占号：删除计数消息，编号可复用；同时删除可能已建出的频道和注册的元数据。
            await self._counter_service.release(reserved)
            if channel is not None:
                self.channel_manager.remove_channel(interaction.guild.id, channel.id)
                await self.channel_manager.save_data()
                try:
                    await channel.delete(reason="投诉频道创建失败，回滚")
                except Exception:
                    self.logger.warning("回滚投诉频道 %s 失败", channel.id, exc_info=True)
            try:
                await followup.send(t(locale, "create.failed", error=e), ephemeral=True)
            except Exception:
                pass
            return

        # --- 发送通知 ---
        if type_config.notify_channel_id and type_config.notify_message:
            try:
                await self._send_creation_notify(
                    guild=interaction.guild,
                    type_config=type_config,
                    full_config=cfg,
                    ticket_number=ticket_number,
                    complainant=interaction.user,
                    channel=channel,
                    locale=locale,
                )
            except Exception:
                self.logger.warning("工单 %s 通知发送失败", ticket_number, exc_info=True)

        try:
            await followup.send(
                t(
                    locale,
                    "create.success",
                    channel=channel.mention,
                    ticket=ticket_display(ticket_number),
                ),
                ephemeral=True,
            )
        except Exception:
            self.logger.warning("投诉频道 %s 已创建，但通知用户失败", channel.id)

    async def _send_creation_notify(
            self,
            *,
            guild: discord.Guild,
            type_config: ComplaintTypeConfig,
            full_config: ComplaintConfig,
            ticket_number: int,
            complainant: discord.Member,
            channel: discord.TextChannel,
            locale: str = "zh",
    ) -> None:
        """工单创建后向配置的频道/帖子发送通知。"""
        target = self.bot.get_channel(type_config.notify_channel_id)
        if target is None:
            try:
                target = await guild.fetch_channel(type_config.notify_channel_id)
            except Exception:
                target = None
        if not isinstance(target, (discord.TextChannel, discord.Thread)):
            self.logger.warning("通知目标频道 %s 不存在或类型不符", type_config.notify_channel_id)
            return

        rendered = render_notify_message(
            notify_message=type_config.notify_message,
            full_config=full_config,
            guild=guild,
            type_config=type_config,
            ticket_number=ticket_number,
            complainant=complainant,
            channel=channel,
            locale=locale,
        )
        embed = build_notify_embed(
            type_label=type_config.localized_label(locale),
            type_emoji=type_config.emoji,
            ticket_number=ticket_number,
            channel_mention=channel.mention,
            complainant_name=complainant.display_name,
            locale=locale,
        )
        await send_message(
            target,
            content=rendered,
            embed=embed,
            allowed_mentions=discord.AllowedMentions(roles=True, users=True, everyone=False),
        )


async def setup(bot):
    await bot.add_cog(ComplaintCog(bot))
