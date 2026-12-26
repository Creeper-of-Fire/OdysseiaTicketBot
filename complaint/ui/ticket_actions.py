"""工单的定时关闭和处理结果私信。"""

from __future__ import annotations

import logging
import math
import time
from typing import TYPE_CHECKING

import aiohttp
import discord
from discord import ui

from complaint.services.channel_meta import ComplaintChannelMeta, ScheduledClose
from complaint.ui.i18n import t
from utility.permison import is_admin_check

if TYPE_CHECKING:
    from complaint.ComplaintCog import ComplaintCog

logger = logging.getLogger(__name__)


async def _admin_ticket(
    cog: ComplaintCog, interaction: discord.Interaction, locale: str,
    *, expected: ComplaintChannelMeta | None = None, check_lock: bool = True,
) -> ComplaintChannelMeta | None:
    """按钮、弹窗提交和最终确认都需要重新检查，不能依赖面板可见性。"""
    if not is_admin_check(interaction):
        key = "manage.admin_only"
    elif not interaction.guild or not isinstance(interaction.channel, discord.TextChannel):
        key = "manage.use_in_ticket"
    elif check_lock and cog.channel_manager.ticket_lock(interaction.channel.id).locked():
        key = "schedule.busy"
    else:
        meta = cog.channel_manager.get_channel_meta(interaction.guild.id, interaction.channel.id)
        if meta and (expected is None or expected is meta):
            return meta
        key = "manage.not_ticket_channel"
    await interaction.response.send_message(t(locale, key), ephemeral=True)
    return None


async def open_schedule(cog: ComplaintCog, interaction: discord.Interaction, locale: str):
    meta = await _admin_ticket(cog, interaction, locale)
    if not meta:
        return
    if meta.scheduled_close:
        await interaction.response.send_message(
            t(locale, "schedule.pending", due=meta.scheduled_close.due_at),
            view=CancelScheduleView(cog, meta, locale), ephemeral=True,
        )
        return
    minimum = cog.get_config(interaction.guild.id).global_.scheduled_close_min_minutes
    await interaction.response.send_modal(ScheduleModal(cog, meta, locale, minimum))


class ScheduleModal(ui.Modal):
    def __init__(self, cog: ComplaintCog, meta: ComplaintChannelMeta, locale: str, minimum: int):
        super().__init__(title=t(locale, "schedule.title"), timeout=300)
        self.cog, self.meta, self.locale = cog, meta, locale
        options = []
        for minutes in sorted({minimum, 15, 30, 60, 120, 360, 720, 1440, 2880, 4320, 10080}):
            if minutes < minimum:
                continue
            key, count = ("schedule.hours", minutes // 60) if minutes % 60 == 0 else ("schedule.minutes", minutes)
            options.append(discord.SelectOption(label=t(locale, key, count=count), value=str(minutes)))
        options.append(discord.SelectOption(label=t(locale, "schedule.custom"), value="custom"))
        self.delay = ui.Select(options=options)
        self.minutes = ui.TextInput(required=False, max_length=8, placeholder=str(minimum))
        self.add_item(ui.Label(
            text=t(locale, "schedule.delay"), component=self.delay,
            description=t(locale, "schedule.hint", minimum=minimum),
        ))
        self.add_item(ui.Label(text=t(locale, "schedule.custom"), component=self.minutes))

    async def on_submit(self, interaction: discord.Interaction):
        meta = await _admin_ticket(self.cog, interaction, self.locale, expected=self.meta)
        if not meta:
            return
        if meta.scheduled_close:
            await interaction.response.send_message(
                t(self.locale, "schedule.pending", due=meta.scheduled_close.due_at), ephemeral=True,
            )
            return
        minimum = self.cog.get_config(interaction.guild.id).global_.scheduled_close_min_minutes
        choice = self.delay.values[0] if self.delay.values else ""
        custom = self.minutes.value.strip()
        value = custom if choice == "custom" else choice
        if (choice != "custom" and custom) or not value.isdecimal() or int(value) < minimum:
            await interaction.response.send_message(
                t(self.locale, "schedule.invalid", minimum=minimum), ephemeral=True,
            )
            return
        plan = ScheduledClose(
            due_at=math.ceil(time.time()) + int(value) * 60, operator_id=interaction.user.id,
            created_id=interaction.id,
        )
        await _save_schedule(self.cog, interaction, meta, plan, self.locale)


class CancelScheduleView(ui.View):
    def __init__(self, cog: ComplaintCog, meta: ComplaintChannelMeta, locale: str):
        super().__init__(timeout=180)
        self.cog, self.meta, self.locale = cog, meta, locale
        self.plan = meta.scheduled_close
        cancel = ui.Button(label=t(locale, "schedule.cancel"), style=discord.ButtonStyle.danger)
        cancel.callback = self._cancel
        self.add_item(cancel)

    async def _cancel(self, interaction: discord.Interaction):
        meta = await _admin_ticket(self.cog, interaction, self.locale, expected=self.meta)
        if not meta:
            return
        if meta.scheduled_close is not self.plan:
            await interaction.response.edit_message(content=t(self.locale, "schedule.stale"), view=None)
            return
        await _save_schedule(self.cog, interaction, meta, None, self.locale)


async def _save_schedule(
    cog: ComplaintCog, interaction: discord.Interaction, meta: ComplaintChannelMeta,
    plan: ScheduledClose | None, locale: str,
):
    manager = cog.channel_manager
    async with manager.ticket_lock(interaction.channel.id):
        # 取消时直接更新原来的私有确认消息，避免留下可再次点击的过期按钮。
        if plan:
            await interaction.response.defer(ephemeral=True, thinking=True)
        else:
            await interaction.response.defer()
        try:
            await manager.set_schedule(meta, plan)
        except Exception:
            logger.exception("定时关闭写入失败 (channel=%s)", interaction.channel.id)
            await interaction.edit_original_response(content=t(locale, "schedule.save_failed"))
            return
        notice = t(locale, "schedule.created", due=plan.due_at) if plan else t(locale, "schedule.cancelled")
        if plan and cog.get_config(interaction.guild.id).global_.scheduled_close_cancel_on_reply:
            notice += "\n" + t(locale, "schedule.reply_hint")
        try:
            await interaction.channel.send(notice)
        except (discord.HTTPException, aiohttp.ClientError, OSError):
            notice += "\n" + t(locale, "schedule.notice_failed")
        await interaction.edit_original_response(content=notice, view=None)


async def open_resolution(cog: ComplaintCog, interaction: discord.Interaction, locale: str):
    meta = await _admin_ticket(cog, interaction, locale, check_lock=False)
    if meta:
        await interaction.response.send_modal(ResolutionModal(cog, meta, locale))


class ResolutionModal(ui.Modal):
    def __init__(self, cog: ComplaintCog, meta: ComplaintChannelMeta, locale: str):
        super().__init__(title=t(locale, "manage.resolution"), timeout=300)
        self.cog, self.meta, self.locale = cog, meta, locale
        self.body = ui.TextInput(style=discord.TextStyle.paragraph, max_length=1800)
        self.add_item(ui.Label(text=t(locale, "resolution.body"), component=self.body))

    async def on_submit(self, interaction: discord.Interaction):
        meta = await _admin_ticket(self.cog, interaction, self.locale, expected=self.meta, check_lock=False)
        if not meta:
            return
        body = self.body.value.strip()
        if not body:
            await interaction.response.send_message(t(self.locale, "resolution.empty"), ephemeral=True)
            return
        embed = discord.Embed(
            title=t(self.locale, "resolution.title", ticket=interaction.channel.name),
            description=body, color=0x57F287,
        )
        embed.set_footer(text=interaction.guild.name)
        await interaction.response.send_message(
            t(self.locale, "resolution.preview", uid=meta.complainant_id),
            embed=embed, view=ResolutionPreview(self.cog, meta, self.locale, interaction.user.id, embed),
            allowed_mentions=discord.AllowedMentions.none(), ephemeral=True,
        )


class ResolutionPreview(ui.View):
    def __init__(
        self, cog: ComplaintCog, meta: ComplaintChannelMeta, locale: str,
        author_id: int, embed: discord.Embed,
    ):
        super().__init__(timeout=180)
        self.cog, self.meta, self.locale = cog, meta, locale
        self.author_id, self.recipient_id = author_id, meta.complainant_id
        self.embed = embed
        send = ui.Button(label=t(locale, "resolution.send"), style=discord.ButtonStyle.primary)
        send.callback = self._send
        self.add_item(send)
        cancel = ui.Button(label=t(locale, "archive.cancel"), style=discord.ButtonStyle.secondary)
        cancel.callback = self._cancel
        self.add_item(cancel)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id or self.is_finished():
            await interaction.response.send_message(t(self.locale, "resolution.expired"), ephemeral=True)
            return False
        return True

    async def _cancel(self, interaction: discord.Interaction):
        self.stop()
        await interaction.response.edit_message(
            content=t(self.locale, "resolution.cancelled"), embed=None, view=None,
        )

    async def _send(self, interaction: discord.Interaction):
        meta = await _admin_ticket(self.cog, interaction, self.locale, expected=self.meta, check_lock=False)
        if not meta:
            return
        # 在第一次网络等待前消费此预览，连点也只投递一次。
        if self.is_finished() or meta.complainant_id != self.recipient_id:
            await interaction.response.send_message(t(self.locale, "resolution.expired"), ephemeral=True)
            return
        self.stop()
        await interaction.response.defer()
        try:
            recipient = await interaction.client.fetch_user(self.recipient_id)
            await recipient.send(embed=self.embed, allowed_mentions=discord.AllowedMentions.none())
            result = "resolution.sent"
        except discord.Forbidden:
            result = "resolution.forbidden"
        except discord.NotFound:
            result = "resolution.missing"
        except (discord.HTTPException, aiohttp.ClientError, OSError):
            result = "resolution.failed"
        logger.info(
            "工单私信 %s (channel=%s operator=%s recipient=%s)",
            result, interaction.channel.id, self.author_id, self.recipient_id,
        )
        await interaction.edit_original_response(content=t(self.locale, result), view=None)
