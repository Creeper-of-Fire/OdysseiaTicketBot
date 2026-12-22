from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import discord

from complaint.config.models import ComplaintConfig
from complaint.services.archive_guard import ArchivePermissionError
from complaint.services.channel_service import (
    parse_ticket_from_name,
    render_notify_message,
    transfer_complaint_channel,
)
from complaint.ui.embeds import (
    build_archive_confirm_embed,
    build_archive_success_embed,
    build_error_embed,
    build_notify_embed,
    build_success_embed,
    build_summon_embed,
    build_summon_user_embed,
    build_type_select_embed,
)
from complaint.ui.i18n import normalize_locale, t
from complaint.ui.modals import ComplaintFormModal
from complaint.ui.ticket_actions import open_resolution, open_schedule
from utility.helpers import try_get_member
from utility.message import send_message
from utility.paginated_view import PaginatedView
from utility.permison import is_admin_check

if TYPE_CHECKING:
    from complaint.ComplaintCog import ComplaintCog

logger = logging.getLogger(__name__)


def _format_type_name(type_config, locale: str = "zh") -> str:
    """格式化投诉类型显示名。"""
    if type_config is None:
        return t(locale, "common.unknown_type")
    prefix = f"{type_config.emoji} " if type_config.emoji else ""
    return f"{prefix}{type_config.localized_label(locale)}"


def _is_current_handler(interaction: discord.Interaction, cog: "ComplaintCog") -> bool:
    """检查用户是否属于当前工单类型的处理组。"""
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return False
    if not isinstance(interaction.channel, discord.TextChannel):
        return False

    meta = cog.channel_manager.get_channel_meta(interaction.guild.id, interaction.channel.id)
    if meta is None:
        return False

    cfg = cog.get_config(interaction.guild.id)
    current_type = cfg.get_complaint_type(meta.type_id)
    current_role_ids = set(cfg.get_type_target_role_ids(current_type))
    if not current_role_ids:
        return False

    user_role_ids = {role.id for role in interaction.user.roles}
    return not user_role_ids.isdisjoint(current_role_ids)


def _can_submit_type(
    config: ComplaintConfig,
    type_config,
    user: discord.User | discord.Member | None,
) -> bool:
    """检查用户能否在入口面板看到并提交该投诉类型。

    规则：`submitter_role_groups` 留空 = 所有人可见（默认）；
    非空 = 只有持有其中任一身份组角色的成员可见。

    与 `_is_current_handler`（工单建好后谁能处理）是两个正交维度。
    """
    role_ids = set(config.get_type_submitter_role_ids(type_config))
    if not role_ids:
        return True
    # 拿不到 roles（DM / 非 Member）时按无权处理——受限类型不外泄。
    user_roles = {role.id for role in getattr(user, "roles", [])}
    return not user_roles.isdisjoint(role_ids)


def _can_handle_ticket(interaction: discord.Interaction, cog: "ComplaintCog") -> bool:
    """全局管理员或当前工单处理组都能动工单按钮。

    在主面板频道(非工单 channel)调用时,只有全局 admin 能用——_is_current_handler
    自动返回 False,符合"主面板召唤按钮 = admin 专属"的语义。
    """
    if is_admin_check(interaction):
        return True
    if interaction.guild and interaction.channel:
        return _is_current_handler(interaction, cog)
    return False


# ===== 入口面板 =====

class EntryView(discord.ui.View):
    """入口面板的持久化 View。"""

    def __init__(self, cog: ComplaintCog, locale: str = "zh"):
        super().__init__(timeout=None)
        self.cog = cog
        self.locale = normalize_locale(locale)
        custom_id = "complaint:entry" if self.locale == "zh" else f"complaint:entry:{self.locale}"
        button = discord.ui.Button(
            label=t(self.locale, "entry.button"),
            style=discord.ButtonStyle.primary,
            custom_id=custom_id,
            row=0,
        )
        button.callback = self._btn_submit
        self.add_item(button)

    async def _btn_submit(self, interaction: discord.Interaction):
        if not interaction.guild:
            await interaction.response.send_message(
                t(self.locale, "common.not_in_guild"), ephemeral=True,
            )
            return
        cfg = self.cog.get_config(interaction.guild.id)
        if not cfg.types:
            await interaction.response.send_message(
                t(self.locale, "entry.no_types"), ephemeral=True,
            )
            return

        view = TypeSelectView(self.cog, cfg, self.locale, interaction.user)
        await view.start(interaction, ephemeral=True)


# ===== 类型选择 =====

class TypeSelectView(PaginatedView):
    """投诉类型选择面板，选完后需确认才弹出表单。"""

    def __init__(
        self,
        cog: ComplaintCog,
        config: ComplaintConfig,
        locale: str = "zh",
        user: discord.User | discord.Member | None = None,
    ):
        super().__init__(
            all_items_provider=lambda: [
                ct for ct in config.types if _can_submit_type(config, ct, user)
            ],
            items_per_page=25,
            timeout=120,
        )
        self.cog = cog
        self._config = config
        self._user = user
        self.locale = normalize_locale(locale)
        self._selected_type_id: str | None = None

    async def _rebuild_view(self):
        self.clear_items()
        page_items = self.get_page_items()

        # 类型选择下拉框
        if page_items:
            options = [
                discord.SelectOption(
                    label=ct.localized_label(self.locale),
                    description=(ct.localized_description(self.locale)[:100] or None),
                    value=ct.id,
                    emoji=ct.emoji or None,
                    default=(ct.id == self._selected_type_id),
                )
                for ct in page_items
            ]
            self._select = discord.ui.Select(
                placeholder=t(
                    self.locale,
                    "type_select.reselect" if self._selected_type_id else "type_select.placeholder",
                ),
                options=options,
            )
            self._select.callback = self._on_select
            self.add_item(self._select)

        # 确认按钮
        confirm_btn = discord.ui.Button(
            label=t(self.locale, "type_select.confirm"),
            style=discord.ButtonStyle.success, row=1,
            disabled=not self._selected_type_id,
        )
        confirm_btn.callback = self._on_confirm
        self.add_item(confirm_btn)

        # 取消按钮
        cancel_btn = discord.ui.Button(
            label=t(self.locale, "type_select.cancel"),
            style=discord.ButtonStyle.secondary, row=1,
        )
        cancel_btn.callback = self._on_cancel
        self.add_item(cancel_btn)

        self._add_pagination_buttons(row=2)

        # Embed
        if self._selected_type_id:
            type_config = self._config.get_complaint_type(self._selected_type_id)
            if type_config:
                group_labels = []
                for gid in type_config.target_role_groups:
                    group = self._config.role_groups.get(gid)
                    if group:
                        group_labels.append(group.localized_label(self.locale))
                separator = ", " if self.locale == "en" else "、"
                groups_text = separator.join(group_labels) if group_labels else t(
                    self.locale, "type_select.no_groups",
                )
                detail = type_config.localized_description(self.locale)
                detail_description = type_config.localized_detail_description(self.locale)
                if detail_description:
                    detail += f"\n\n{detail_description}"
                type_label = type_config.localized_label(self.locale)
                if type_config.emoji:
                    type_label = f"{type_config.emoji} {type_label}"
                self.embed = discord.Embed(
                    title=type_label,
                    description=(
                        f"{detail}\n\n"
                        f"{t(self.locale, 'type_select.visible_groups_line', groups=groups_text)}\n\n"
                        f"{t(self.locale, 'type_select.click_confirm')}"
                    ),
                    color=0xFEE75C,
                )
                return
        # 传入过滤后的类型列表——否则受限类型的名称与说明会照常出现在
        # 面板里，等于没隐藏。
        self.embed = build_type_select_embed(self._config, self.locale, self.all_items)

    async def _on_select(self, interaction: discord.Interaction):
        if self._select.values:
            self._selected_type_id = self._select.values[0]
        await self.update_view(interaction)

    async def _on_confirm(self, interaction: discord.Interaction):
        if not interaction.guild:
            return
        if not self._selected_type_id:
            await interaction.response.edit_message(view=None)
            return
        cfg = self.cog.get_config(interaction.guild.id)
        type_config = cfg.get_complaint_type(self._selected_type_id)
        if not type_config:
            await interaction.response.send_message(
                t(self.locale, "type_select.not_found"), ephemeral=True,
            )
            return
        # 防绕过：select 的 value 完全来自客户端 payload，只在列表里过滤不够。
        # 必须在确认时按**当前**角色重新校验（面板打开后角色可能已变）。
        if not _can_submit_type(cfg, type_config, interaction.user):
            await interaction.response.send_message(
                t(self.locale, "type_select.no_permission"), ephemeral=True,
            )
            return
        modal = ComplaintFormModal(self.cog, type_config, self.locale)
        await interaction.response.send_modal(modal)

    async def _on_cancel(self, interaction: discord.Interaction):
        await interaction.response.edit_message(
            embed=build_success_embed(t(self.locale, "type_select.cancelled"), self.locale),
            view=None,
        )

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        logger.error("TypeSelectView 交互错误 (item=%s): %s", item, error, exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    t(self.locale, "common.operation_error"), ephemeral=True,
                )
            else:
                await interaction.edit_original_response(
                    embed=build_error_embed(
                        t(self.locale, "common.operation_error_detail", error=error),
                        self.locale,
                    ),
                    view=None,
                )
        except Exception:
            logger.error("TypeSelectView 无法回复交互", exc_info=True)


# ===== 管理面板 =====

@asynccontextmanager
async def _manual_action(cog: ComplaintCog, interaction: discord.Interaction, locale: str):
    """确认时再检查，避免旧面板和自动关闭同时操作同一工单。"""
    manager = cog.channel_manager
    lock = manager.ticket_lock(interaction.channel_id)
    meta = manager.get_channel_meta(interaction.guild_id, interaction.channel_id)
    if lock.locked() or (meta and meta.scheduled_close):
        key = "schedule.busy" if lock.locked() else "schedule.cancel_first"
        await interaction.response.send_message(t(locale, key), ephemeral=True)
        yield False
        return
    async with lock:
        yield True


class ManagePanelView(discord.ui.View):
    """频道管理面板的持久化 View。"""

    def __init__(self, cog: ComplaintCog, locale: str = "zh"):
        super().__init__(timeout=None)
        self.cog = cog
        self.locale = normalize_locale(locale)
        suffix = "" if self.locale == "zh" else f":{self.locale}"
        self._add_button(
            t(self.locale, "manage.summon_role"),
            discord.ButtonStyle.primary,
            f"complaint:manage{suffix}_summon",
            self._btn_summon,
        )
        self._add_button(
            t(self.locale, "manage.summon_user"),
            discord.ButtonStyle.primary,
            f"complaint:manage{suffix}_summon_user",
            self._btn_summon_user,
        )
        self._add_button(
            t(self.locale, "manage.transfer"),
            discord.ButtonStyle.secondary,
            f"complaint:manage{suffix}_transfer",
            self._btn_transfer,
        )
        self._add_button(
            t(self.locale, "manage.resolution"),
            discord.ButtonStyle.primary,
            f"complaint:manage{suffix}_resolution",
            self._btn_resolution,
            row=1,
        )
        self._add_button(
            t(self.locale, "manage.schedule"),
            discord.ButtonStyle.secondary,
            f"complaint:manage{suffix}_schedule",
            self._btn_schedule,
            row=1,
        )
        self._add_button(
            t(self.locale, "manage.close"),
            discord.ButtonStyle.danger,
            f"complaint:manage{suffix}_close",
            self._btn_close,
            row=1,
        )

    def _add_button(
        self,
        label: str,
        style: discord.ButtonStyle,
        custom_id: str,
        callback,
        row: int = 0,
    ) -> None:
        button = discord.ui.Button(
            label=label, style=style, custom_id=custom_id, row=row,
        )
        button.callback = callback
        self.add_item(button)

    async def _btn_summon(self, interaction: discord.Interaction):
        # 召唤身份组威力太大——临时收回放权，仅 admin 可用。
        if not is_admin_check(interaction):
            await interaction.response.send_message(
                t(self.locale, "manage.admin_only"), ephemeral=True,
            )
            return

        cfg = self.cog.get_config(interaction.guild.id)
        view = SummonSelectView(self.cog, cfg, interaction.guild)
        await view.start(interaction, ephemeral=True)

    async def _btn_summon_user(self, interaction: discord.Interaction):
        if not _can_handle_ticket(interaction, self.cog):
            await interaction.response.send_message(
                t(self.locale, "manage.admin_or_handler"), ephemeral=True,
            )
            return

        view = SummonUserSelectView(self.cog)
        await interaction.response.send_message(
            embed=build_summon_user_embed(), view=view, ephemeral=True,
        )

    async def _btn_transfer(self, interaction: discord.Interaction):
        if not interaction.guild or not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.send_message(
                t(self.locale, "manage.use_in_ticket"), ephemeral=True,
            )
            return

        meta = self.cog.channel_manager.get_channel_meta(interaction.guild.id, interaction.channel.id)
        if meta is None:
            await interaction.response.send_message(
                t(self.locale, "manage.not_ticket_channel"), ephemeral=True,
            )
            return

        if not _can_handle_ticket(interaction, self.cog):
            await interaction.response.send_message(
                t(self.locale, "manage.transfer_admin_or_handler"), ephemeral=True,
            )
            return

        lock = self.cog.channel_manager.ticket_lock(interaction.channel.id)
        if lock.locked() or meta.scheduled_close:
            key = "schedule.busy" if lock.locked() else "schedule.cancel_first"
            await interaction.response.send_message(t(self.locale, key), ephemeral=True)
            return

        cfg = self.cog.get_config(interaction.guild.id)
        view = TransferTypeSelectView(self.cog, cfg, meta.type_id, interaction.guild)
        await view.start(interaction, ephemeral=True)

    async def _btn_schedule(self, interaction: discord.Interaction):
        await open_schedule(self.cog, interaction, self.locale)

    async def _btn_resolution(self, interaction: discord.Interaction):
        await open_resolution(self.cog, interaction, self.locale)

    async def _btn_close(self, interaction: discord.Interaction):
        if not interaction.channel or not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.send_message(
                t(self.locale, "common.use_in_text_channel"), ephemeral=True,
            )
            return

        if not interaction.guild:
            await interaction.response.send_message(
                t(self.locale, "common.not_in_guild"), ephemeral=True,
            )
            return

        meta = self.cog.channel_manager.get_channel_meta(interaction.guild.id, interaction.channel.id)
        if meta is None:
            await interaction.response.send_message(
                t(self.locale, "manage.not_ticket_channel"), ephemeral=True,
            )
            return

        # 关闭工单临时收回放权，仅 admin 可用——观察运作中是否会出现痛点。
        if not is_admin_check(interaction):
            await interaction.response.send_message(
                t(self.locale, "manage.close_admin_only"), ephemeral=True,
            )
            return

        lock = self.cog.channel_manager.ticket_lock(interaction.channel.id)
        if lock.locked() or meta.scheduled_close:
            key = "schedule.busy" if lock.locked() else "schedule.cancel_first"
            await interaction.response.send_message(t(self.locale, key), ephemeral=True)
            return

        await interaction.response.send_message(
            embed=build_archive_confirm_embed(
                operator_mention=interaction.user.mention,
                locale=self.locale,
            ),
            view=ArchiveConfirmView(self.cog, self.locale),
            ephemeral=False,
        )


# ===== 召唤选择 =====

class SummonSelectView(PaginatedView):
    """召唤身份组的两步确认面板。"""

    def __init__(self, cog: ComplaintCog, config: ComplaintConfig, guild: discord.Guild):
        super().__init__(
            all_items_provider=lambda: [
                (gid, rg) for gid, rg in config.role_groups.items() if rg.role_ids
            ],
            items_per_page=25,
            timeout=60,
        )
        self.cog = cog
        self._config = config
        self._guild = guild
        self._selected_group_id: str | None = None

    async def _rebuild_view(self):
        self.clear_items()
        page_items = self.get_page_items()

        if page_items:
            options = []
            for group_id, rg in page_items:
                role_names = []
                for rid in rg.role_ids:
                    role = self._guild.get_role(rid)
                    role_names.append(role.name if role else f"（未知角色 {rid}）")
                desc = "、".join(role_names)
                options.append(discord.SelectOption(
                    label=rg.label,
                    value=group_id,
                    description=desc[:100],
                    default=(group_id == self._selected_group_id),
                ))
            self._select = discord.ui.Select(
                placeholder="重新选择" if self._selected_group_id else "选择要召唤的身份组...",
                options=options,
            )
            self._select.callback = self._on_select
            self.add_item(self._select)

        confirm_btn = discord.ui.Button(
            label="✅ 确认召唤", style=discord.ButtonStyle.success, row=1,
            disabled=not self._selected_group_id,
        )
        confirm_btn.callback = self._on_confirm
        self.add_item(confirm_btn)

        cancel_btn = discord.ui.Button(
            label="❌ 取消", style=discord.ButtonStyle.secondary, row=1,
        )
        cancel_btn.callback = self._on_cancel
        self.add_item(cancel_btn)

        self._add_pagination_buttons(row=2)

        # Embed
        if self._selected_group_id:
            group = self._config.role_groups.get(self._selected_group_id)
            if group:
                role_lines = []
                for rid in group.role_ids:
                    role = self._guild.get_role(rid)
                    role_lines.append(f"- {role.mention}" if role else f"- ~~未知角色 <@&{rid}>~~")
                roles_text = "\n".join(role_lines)
                self.embed = discord.Embed(
                    title=f"📢 召唤 **{group.label}**",
                    description=(
                        f"以下角色将被添加到频道并发送通知：\n\n"
                        f"{roles_text}\n\n"
                        "点击 **确认召唤** 完成操作。"
                    ),
                    color=0xFEE75C,
                )
                return
        self.embed = build_summon_embed()

    async def _on_select(self, interaction: discord.Interaction):
        if self._select.values and self._select.values[0] != "none":
            self._selected_group_id = self._select.values[0]
        await self.update_view(interaction)

    async def _on_confirm(self, interaction: discord.Interaction):
        if not interaction.guild or not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.edit_message(view=None)
            return
        if not self._selected_group_id:
            await interaction.response.edit_message(view=None)
            return

        cfg = self.cog.get_config(interaction.guild.id)
        group = cfg.role_groups.get(self._selected_group_id)
        if not group:
            await interaction.response.send_message("身份组不存在。", ephemeral=True)
            return

        await interaction.response.defer()

        channel = interaction.channel
        added = []
        missing = []
        forbidden = []
        for role_id in group.role_ids:
            role = interaction.guild.get_role(role_id)
            if not role:
                missing.append(role_id)
                continue
            try:
                await channel.set_permissions(
                    role,
                    view_channel=True,
                    send_messages=True,
                    read_message_history=True,
                    attach_files=True,
                    reason=f"召唤身份组：{group.label}",
                )
                added.append(role.mention)
            except discord.Forbidden as e:
                # 已知错误：BOT 缺少频道权限。转译给操作者，并把异常原文记入日志。
                # 其余异常不捕获，直接上抛，由本类 on_error 记录堆栈并反馈给操作者。
                forbidden.append((role, e))

        if forbidden:
            logger.error(
                "召唤身份组 %s 设置频道权限被拒（guild=%s channel=%s 操作者=%s）：%s",
                group.label,
                interaction.guild.id,
                channel.id,
                interaction.user,
                "; ".join(f"{r} (id={r.id}): {e!r}" for r, e in forbidden),
            )
        if missing:
            logger.warning(
                "召唤身份组 %s 跳过（角色不存在，guild=%s channel=%s 操作者=%s）：%s",
                group.label,
                interaction.guild.id,
                channel.id,
                interaction.user,
                ", ".join(f"id={rid}" for rid in missing),
            )

        if added:
            role_names = []
            for role_id in group.role_ids:
                role = interaction.guild.get_role(role_id)
                if role:
                    role_names.append(role.name)
            await send_message(
                channel,
                content=f"📢 **{group.label}** 已获权访问本频道（{', '.join(role_names)}）",
                allowed_mentions=discord.AllowedMentions.none(),
            )

        parts = []
        if added:
            parts.append(f"已成功召唤 {len(added)} 个角色。")
        if forbidden:
            parts.append(
                "以下角色召唤失败（机器人权限不足，无法调整频道权限，请联系管理员）："
                + "、".join(r.mention for r, _ in forbidden)
                + "。"
            )
        if missing:
            parts.append(
                "以下角色已不存在，未召唤："
                + "、".join(f"<@&{rid}>" for rid in missing)
                + "。"
            )
        if not parts:
            parts.append("身份组中没有可用的角色。")

        await interaction.edit_original_response(
            embed=build_success_embed("".join(parts)) if added else build_error_embed("".join(parts)),
            view=None,
        )

    async def _on_cancel(self, interaction: discord.Interaction):
        await interaction.response.edit_message(
            embed=build_success_embed("已取消召唤身份组。"), view=None,
        )

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        logger.error("SummonSelectView 交互错误 (item=%s): %s", item, error, exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("操作出错，请重试。", ephemeral=True)
            else:
                await interaction.edit_original_response(
                    embed=build_error_embed(f"操作出错：{error}"), view=None,
                )
        except Exception:
            logger.error("SummonSelectView 无法回复交互", exc_info=True)


# ===== 召唤用户 =====

class SummonUserSelectView(discord.ui.View):
    """召唤用户的两步确认面板：先选人，再点确认。"""

    def __init__(self, cog: ComplaintCog):
        super().__init__(timeout=60)
        self.cog = cog

        self._select = discord.ui.UserSelect(
            placeholder="选择要召唤的用户...",
            max_values=10,
            row=0,
        )
        self._select.callback = self._on_select
        self.add_item(self._select)

    async def _on_select(self, interaction: discord.Interaction):
        lines = [f"{u.mention} ({u.name})" for u in self._select.values]
        names = "\n".join(lines)
        await interaction.response.edit_message(
            embed=discord.Embed(
                title="👤 召唤用户",
                description=f"已选择：{names}\n\n点击 **确认召唤** 完成操作。",
                color=0x5865F2,
            ),
            view=self,
        )

    @discord.ui.button(
        label="✅ 确认召唤",
        style=discord.ButtonStyle.success,
        row=1,
    )
    async def _btn_confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.guild or not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.edit_message(view=None)
            return

        await interaction.response.defer()

        channel = interaction.channel
        added = []
        not_in_guild = []
        forbidden = []

        for user in self._select.values:
            member = await try_get_member(interaction.guild, user.id)
            if member is None:
                not_in_guild.append(user)
                continue

            try:
                await channel.set_permissions(
                    member,
                    view_channel=True,
                    send_messages=True,
                    read_message_history=True,
                    attach_files=True,
                    reason=f"召唤用户：{member}",
                )
                added.append(member.mention)
            except discord.Forbidden as e:
                # 已知错误：BOT 缺少频道权限。转译给操作者，并把异常原文记入日志。
                # 其余异常不捕获，直接上抛，由本类 on_error 记录堆栈并反馈给操作者。
                forbidden.append((member, e))

        if forbidden:
            logger.error(
                "召唤用户设置频道权限被拒（guild=%s channel=%s 操作者=%s）：%s",
                interaction.guild.id,
                channel.id,
                interaction.user,
                "; ".join(f"{m} (id={m.id}): {e!r}" for m, e in forbidden),
            )
        if not_in_guild:
            logger.warning(
                "召唤用户跳过（不在本服务器，guild=%s channel=%s 操作者=%s）：%s",
                interaction.guild.id,
                channel.id,
                interaction.user,
                ", ".join(f"{u} (id={u.id})" for u in not_in_guild),
            )

        if added:
            await send_message(
                channel,
                content=f"👤 已召唤用户：{' '.join(added)}",
                allowed_mentions=discord.AllowedMentions(users=True, everyone=False),
            )

        parts = []
        if added:
            parts.append(f"已成功召唤 {len(added)} 位用户。")
        if forbidden:
            parts.append(
                "以下用户召唤失败（机器人权限不足，无法调整频道权限，请联系管理员）："
                + "、".join(f"{m.mention}" for m, _ in forbidden)
                + "。"
            )
        if not_in_guild:
            parts.append(
                "以下用户不在本服务器，未召唤："
                + "、".join(f"{u.mention}（{u.name}）" for u in not_in_guild)
                + "。"
            )
        if not parts:
            parts.append("未选择任何用户。")

        await interaction.edit_original_response(
            embed=build_success_embed("".join(parts)) if added else build_error_embed("".join(parts)),
            view=None,
        )

    @discord.ui.button(
        label="❌ 取消",
        style=discord.ButtonStyle.secondary,
        row=1,
    )
    async def _btn_cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(
            embed=build_success_embed("已取消召唤用户。"), view=None,
        )

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        logger.error("SummonUserSelectView 交互错误 (item=%s): %s", item, error, exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("操作出错，请重试。", ephemeral=True)
            else:
                await interaction.edit_original_response(
                    embed=build_error_embed(f"操作出错：{error}"), view=None,
                )
        except Exception:
            logger.error("SummonUserSelectView 无法回复交互", exc_info=True)


# ===== 转接工单 =====

class TransferTypeSelectView(PaginatedView):
    """将当前投诉频道转接到其他投诉类型。"""

    def __init__(self, cog: ComplaintCog, config: ComplaintConfig, current_type_id: str, guild: discord.Guild):
        super().__init__(
            all_items_provider=lambda: [
                ct for ct in config.types if ct.id != current_type_id
            ],
            items_per_page=25,
            timeout=60,
        )
        self.cog = cog
        self._config = config
        self.current_type_id = current_type_id
        self._guild = guild
        self._selected_type_id: str | None = None
        self._confirmed = False

    async def _rebuild_view(self):
        self.clear_items()
        page_items = self.get_page_items()

        if page_items:
            options = [
                discord.SelectOption(
                    label=ct.label,
                    value=ct.id,
                    description=ct.description[:100] if ct.description else None,
                    emoji=ct.emoji or None,
                    default=(ct.id == self._selected_type_id),
                )
                for ct in page_items
            ]
            self._select = discord.ui.Select(
                placeholder="重新选择" if self._selected_type_id else "选择转接目标类型...",
                options=options,
            )
            self._select.callback = self._on_select
            self.add_item(self._select)

        confirm_btn = discord.ui.Button(
            label="✅ 确认转接", style=discord.ButtonStyle.success, row=1,
            disabled=not self._selected_type_id,
        )
        confirm_btn.callback = self._on_confirm
        self.add_item(confirm_btn)

        cancel_btn = discord.ui.Button(
            label="❌ 取消", style=discord.ButtonStyle.secondary, row=1,
        )
        cancel_btn.callback = self._on_cancel
        self.add_item(cancel_btn)

        self._add_pagination_buttons(row=2)

        # Embed
        if self._selected_type_id:
            target_type = self._config.get_complaint_type(self._selected_type_id)
            if target_type:
                current_type = self._config.get_complaint_type(self.current_type_id)
                old_role_ids = set(self._config.get_type_target_role_ids(current_type))
                new_role_ids = set(self._config.get_type_target_role_ids(target_type))
                added = new_role_ids - old_role_ids
                removed = old_role_ids - new_role_ids

                desc_parts = [f"将当前工单转接到：**{_format_type_name(target_type)}**\n"]
                if added:
                    lines = []
                    for rid in sorted(added):
                        role = self._guild.get_role(rid)
                        lines.append(role.mention if role else f"<@&{rid}>")
                    desc_parts.append(f"**新增处理组**：{' '.join(lines)}\n")
                if removed:
                    lines = []
                    for rid in sorted(removed):
                        role = self._guild.get_role(rid)
                        lines.append(role.mention if role else f"<@&{rid}>")
                    desc_parts.append(f"**移除处理组**：{' '.join(lines)}\n")
                desc_parts.append("\n确认后会移除旧处理组权限，并将新处理组加入当前频道。")
                self.embed = discord.Embed(
                    title="🔀 确认转接工单",
                    description="".join(desc_parts),
                    color=0xFEE75C,
                )
                return

        current_type = self._config.get_complaint_type(self.current_type_id)
        self.embed = discord.Embed(
            title="🔀 转接工单",
            description=(
                f"当前工单类型：**{_format_type_name(current_type)}**\n\n"
                "请选择要转接到的投诉类型。\n"
                "转接后将移除旧处理组权限，并授予新处理组权限。"
            ),
            color=0xFEE75C,
        )

    async def _on_select(self, interaction: discord.Interaction):
        if self._select.values:
            self._selected_type_id = self._select.values[0]
        await self.update_view(interaction)

    async def _on_confirm(self, interaction: discord.Interaction):
        if self._confirmed:
            if not interaction.response.is_done():
                await interaction.response.defer(ephemeral=True)
            return

        if not interaction.guild or not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.edit_message(view=None)
            return

        if not self._selected_type_id:
            await interaction.response.edit_message(view=None)
            return

        meta = self.cog.channel_manager.get_channel_meta(interaction.guild.id, interaction.channel.id)
        if meta is None:
            await interaction.response.send_message("当前频道不是投诉频道。", ephemeral=True)
            return

        if not _can_handle_ticket(interaction, self.cog):
            await interaction.response.send_message(
                "仅管理员或当前工单处理组可处理此工单。",
                ephemeral=True,
            )
            return

        async with _manual_action(self.cog, interaction, meta.locale) as allowed:
            if allowed:
                self._confirmed = True
                await self._transfer(interaction, meta)

    async def _transfer(self, interaction: discord.Interaction, meta):
        cfg = self.cog.get_config(interaction.guild.id)
        current_type = cfg.get_complaint_type(meta.type_id)

        await interaction.response.defer()
        try:
            old_type, new_type = await transfer_complaint_channel(
                cog=self.cog,
                guild=interaction.guild,
                channel=interaction.channel,
                operator=interaction.user,
                full_config=cfg,
                new_type_id=self._selected_type_id,
            )
        except RuntimeError as error:
            await interaction.edit_original_response(
                embed=build_error_embed(str(error)),
                view=None,
            )
            return
        except discord.Forbidden:
            await interaction.edit_original_response(
                embed=build_error_embed("机器人权限不足，无法调整频道权限。"),
                view=None,
            )
            return
        except Exception as error:
            logger.error("转接工单失败: %s", error, exc_info=error)
            await interaction.edit_original_response(
                embed=build_error_embed(f"转接失败：{error}"),
                view=None,
            )
            return

        await interaction.channel.send(
            embed=discord.Embed(
                title="🔀 工单转接通知",
                description=(
                    f"工单已由 **{interaction.user.display_name}** 转接。\n"
                    f"**原类型**：{_format_type_name(old_type or current_type)}\n"
                    f"**新类型**：{_format_type_name(new_type)}"
                ),
                color=0xFEE75C,
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )

        # 向新类型的通知频道发送转接通知
        if new_type.notify_channel_id and new_type.notify_message:
            try:
                ticket_number = parse_ticket_from_name(interaction.channel.name)
                complainant = await try_get_member(interaction.guild, meta.complainant_id)
                if complainant and ticket_number is not None:
                    notify_content = render_notify_message(
                        notify_message=new_type.notify_message,
                        full_config=cfg,
                        guild=interaction.guild,
                        type_config=new_type,
                        ticket_number=ticket_number,
                        complainant=complainant,
                        channel=interaction.channel,
                    )
                    notify_target = interaction.guild.get_channel(new_type.notify_channel_id)
                    if notify_target is None:
                        notify_target = await interaction.guild.fetch_channel(new_type.notify_channel_id)
                    if isinstance(notify_target, (discord.TextChannel, discord.Thread)):
                        await send_message(
                            notify_target,
                            content=notify_content,
                            embed=build_notify_embed(
                                type_label=new_type.label,
                                type_emoji=new_type.emoji,
                                ticket_number=ticket_number,
                                channel_mention=interaction.channel.mention,
                                complainant_name=complainant.display_name,
                            ),
                            allowed_mentions=discord.AllowedMentions(roles=True, users=True, everyone=False),
                        )
            except Exception:
                logger.warning("转接工单 %s 通知发送失败", self._selected_type_id, exc_info=True)

        await interaction.edit_original_response(
            embed=build_success_embed(
                f"已将工单从 **{_format_type_name(old_type or current_type)}** "
                f"转接为 **{_format_type_name(new_type)}**。"
            ),
            view=None,
        )

    async def _on_cancel(self, interaction: discord.Interaction):
        await interaction.response.edit_message(
            embed=build_success_embed("已取消转接工单。"),
            view=None,
        )

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        logger.error("TransferTypeSelectView 交互错误 (item=%s): %s", item, error, exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("操作出错，请重试。", ephemeral=True)
            else:
                await interaction.edit_original_response(
                    embed=build_error_embed(f"操作出错：{error}"),
                    view=None,
                )
        except Exception:
            logger.error("TransferTypeSelectView 无法回复交互", exc_info=True)


# ===== 二次确认（表单提交前）=====

def _add_view_button(
    view: discord.ui.View,
    label: str,
    style: discord.ButtonStyle,
    custom_id: str,
    callback,
    row: int = 0,
) -> discord.ui.Button:
    button = discord.ui.Button(label=label, style=style, custom_id=custom_id, row=row)
    button.callback = callback
    view.add_item(button)
    return button


class ConfirmProceedView(discord.ui.View):
    """表单提交前的二次确认面板。"""

    def __init__(
        self,
        cog: ComplaintCog,
        type_id: str,
        user_id: int,
        locale: str = "zh",
    ):
        super().__init__(timeout=120)
        self.cog = cog
        self.type_id = type_id
        self._user_id = user_id
        self.locale = normalize_locale(locale)
        _add_view_button(
            self,
            t(self.locale, "confirm.submit"),
            discord.ButtonStyle.success,
            "complaint:confirm_proceed",
            self._btn_proceed,
        )
        _add_view_button(
            self,
            t(self.locale, "confirm.cancel"),
            discord.ButtonStyle.secondary,
            "complaint:confirm_cancel",
            self._btn_cancel,
        )

    async def on_timeout(self):
        self.cog._pending_forms.pop((self._user_id, self.type_id), None)

    async def _btn_proceed(self, interaction: discord.Interaction):
        if not interaction.guild:
            await interaction.response.send_message(
                t(self.locale, "common.not_in_guild"), ephemeral=True,
            )
            return

        cfg = self.cog.get_config(interaction.guild.id)
        type_config = cfg.get_complaint_type(self.type_id)
        if not type_config:
            await interaction.response.send_message(
                t(self.locale, "confirm.type_missing"), ephemeral=True,
            )
            return

        form_data = self.cog._pending_forms.pop((interaction.user.id, self.type_id), {})
        await self.cog._do_create_channel(
            interaction, type_config, form_data, self.locale,
        )

    async def _btn_cancel(self, interaction: discord.Interaction):
        self.cog._pending_forms.pop((self._user_id, self.type_id), None)
        await interaction.response.edit_message(
            embed=build_success_embed(t(self.locale, "confirm.cancelled"), self.locale),
            view=None,
        )


# ===== 归档确认 =====

class ArchiveConfirmView(discord.ui.View):
    """归档确认的持久化 View。"""

    def __init__(self, cog: ComplaintCog, locale: str = "zh"):
        super().__init__(timeout=None)
        self.cog = cog
        self.locale = normalize_locale(locale)
        suffix = "" if self.locale == "zh" else f":{self.locale}"
        _add_view_button(
            self,
            t(self.locale, "archive.confirm"),
            discord.ButtonStyle.danger,
            f"complaint:archive_confirm{suffix}",
            self._btn_archive,
        )
        _add_view_button(
            self,
            t(self.locale, "archive.cancel"),
            discord.ButtonStyle.secondary,
            f"complaint:archive_cancel{suffix}",
            self._btn_cancel,
        )

    async def _btn_archive(self, interaction: discord.Interaction):
        if not interaction.guild or not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.send_message(
                t(self.locale, "common.use_in_text_channel"), ephemeral=True,
            )
            return

        # 归档流程统一 admin 专属（与「关闭频道」保持一致）——避免 handler 跳过 admin 启动直接确认。
        if not is_admin_check(interaction):
            await interaction.response.send_message(
                t(self.locale, "archive.admin_only"), ephemeral=True,
            )
            return

        async with _manual_action(self.cog, interaction, self.locale) as allowed:
            if allowed:
                await self._archive(interaction)

    async def _archive(self, interaction: discord.Interaction):
        channel = interaction.channel
        meta = self.cog.channel_manager.get_channel_meta(interaction.guild.id, channel.id)
        await interaction.response.defer()

        # 归档要导出全部消息并上传归档文件，耗时较长。先给操作者一条临时消息
        # （ephemeral：只对点击者可见，不打扰频道里的其他人），让按钮的响应可见。
        try:
            await interaction.followup.send(
                t(self.locale, "archive.in_progress"), ephemeral=True,
            )
        except Exception:
            logger.warning("归档中提示消息发送失败 (guild=%s channel=%s)", interaction.guild.id, channel.id, exc_info=True)

        guild_id = interaction.guild.id
        try:
            archive_url = await self.cog._get_archive_service(guild_id).archive_ticket(
                channel, meta, interaction.user, self.locale,
            )
        except ArchivePermissionError as e:
            # 归档频道权限不足：明确指出缺哪些权限，便于管理员自助修复。
            await interaction.edit_original_response(
                embed=build_error_embed(
                    t(
                        self.locale,
                        "archive.no_permission",
                        channel_id=e.channel_id,
                        permissions="、".join(e.missing),
                    ),
                    self.locale,
                ),
            )
            return
        except Exception as e:
            await interaction.edit_original_response(
                embed=build_error_embed(
                    t(self.locale, "archive.failed", error=e), self.locale,
                ),
            )
            return

        try:
            await interaction.edit_original_response(
                embed=build_archive_success_embed(archive_url, self.locale),
                view=DeleteChannelView(self.cog, self.locale),
            )
        except Exception:
            logger.warning("归档成功 (%s)，但更新交互消息失败", archive_url)

    async def _btn_cancel(self, interaction: discord.Interaction):
        await interaction.response.edit_message(
            embed=build_success_embed(t(self.locale, "archive.cancelled"), self.locale),
            view=None,
        )


# ===== 删除频道（持久化）=====

class DeleteChannelView(discord.ui.View):
    """归档后删除频道的持久化 View。"""

    def __init__(self, cog: ComplaintCog, locale: str = "zh"):
        super().__init__(timeout=None)
        self.cog = cog
        self.locale = normalize_locale(locale)
        suffix = "" if self.locale == "zh" else f":{self.locale}"
        _add_view_button(
            self,
            t(self.locale, "archive.delete"),
            discord.ButtonStyle.danger,
            f"complaint:archive_delete{suffix}",
            self._btn_delete,
        )
        _add_view_button(
            self,
            t(self.locale, "archive.delete_cancel"),
            discord.ButtonStyle.secondary,
            f"complaint:archive_delete_cancel{suffix}",
            self._btn_cancel,
        )

    async def _btn_delete(self, interaction: discord.Interaction):
        if not interaction.guild or not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.send_message(
                t(self.locale, "common.use_in_text_channel"), ephemeral=True,
            )
            return

        # 归档流程统一 admin 专属（与「关闭频道」保持一致）。
        if not is_admin_check(interaction):
            await interaction.response.send_message(
                t(self.locale, "archive.delete_admin_only"), ephemeral=True,
            )
            return

        await interaction.response.edit_message(
            view=DeleteConfirmView(self.cog, interaction.channel, self.locale),
        )

    async def _btn_cancel(self, interaction: discord.Interaction):
        await interaction.response.edit_message(
            embed=build_success_embed(t(self.locale, "archive.delete_cancelled"), self.locale),
            view=None,
        )


# ===== 删除确认 =====

class DeleteConfirmView(discord.ui.View):
    """删除频道的倒计时确认面板，5 秒后自动执行删除。"""

    def __init__(
        self,
        cog: ComplaintCog,
        channel: discord.TextChannel,
        locale: str = "zh",
    ):
        super().__init__(timeout=60)
        self.cog = cog
        self.channel = channel
        self.locale = normalize_locale(locale)
        self._cancelled = asyncio.Event()
        suffix = "" if self.locale == "zh" else f":{self.locale}"
        self._confirm_button = _add_view_button(
            self,
            t(self.locale, "delete.confirm"),
            discord.ButtonStyle.danger,
            f"complaint:delete_confirm{suffix}",
            self._btn_confirm,
        )
        _add_view_button(
            self,
            t(self.locale, "archive.delete_cancel"),
            discord.ButtonStyle.secondary,
            f"complaint:delete_cancel{suffix}",
            self._btn_cancel,
        )

    async def _btn_confirm(self, interaction: discord.Interaction):
        # 归档流程统一 admin 专属（与「关闭频道」保持一致）。
        if not is_admin_check(interaction):
            await interaction.response.send_message(
                t(self.locale, "delete.admin_only"), ephemeral=True,
            )
            return

        async with _manual_action(self.cog, interaction, self.locale) as allowed:
            if allowed:
                await self._countdown(interaction)

    async def _countdown(self, interaction: discord.Interaction):
        self.remove_item(self._confirm_button)
        countdown = 5
        await interaction.response.edit_message(
            embed=build_success_embed(
                t(self.locale, "delete.countdown", seconds=countdown), self.locale,
            ),
            view=self,
        )

        for i in range(countdown - 1, 0, -1):
            await asyncio.sleep(1)
            if self._cancelled.is_set():
                return
            try:
                await interaction.edit_original_response(
                    embed=build_success_embed(
                        t(self.locale, "delete.countdown", seconds=i), self.locale,
                    ),
                )
            except Exception:
                logger.warning("删除倒计时更新消息失败 (channel=%s)", self.channel.id)
                return

        await asyncio.sleep(1)
        if self._cancelled.is_set():
            return
        try:
            await self.cog.delete_ticket(self.channel, reason="投诉频道已归档 - 手动删除")
        except Exception as e:
            logger.error("删除频道 %s 失败: %s", self.channel.id, e, exc_info=True)
            try:
                await interaction.edit_original_response(
                    embed=build_error_embed(
                        t(self.locale, "delete.failed", error=e), self.locale,
                    ),
                )
            except Exception:
                logger.warning("删除频道失败且无法通知用户 (channel=%s)", self.channel.id)

    async def _btn_cancel(self, interaction: discord.Interaction):
        self._cancelled.set()
        await interaction.response.edit_message(
            embed=build_success_embed(t(self.locale, "archive.delete_cancelled"), self.locale),
            view=DeleteChannelView(self.cog, self.locale),
        )
