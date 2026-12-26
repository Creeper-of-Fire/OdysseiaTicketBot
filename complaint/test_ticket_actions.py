"""离线自测：python -m unittest complaint.test_ticket_actions"""

import asyncio
import logging
import tempfile
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
from pydantic import ValidationError

from complaint.ComplaintCog import ComplaintCog
from complaint.config.models import ComplaintConfig, RoleGroupConfig
from complaint.services.channel_meta import ComplaintChannelManager, ComplaintChannelMeta, ScheduledClose
from complaint.ui.ticket_actions import CancelScheduleView, ResolutionModal, ScheduleModal
from complaint.ui.views import ArchiveConfirmView, DeleteChannelView, ManagePanelView, TransferTypeSelectView


class TicketActionsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.enterContext(patch("utility.base_data_manager.DATA_DIR", folder.name))
        self.enterContext(patch("utility.permison.ADMIN_USER_IDS", {8}))
        self.enterContext(patch("utility.permison.SUPER_ADMIN_USER_IDS", set()))
        self.enterContext(patch("utility.permison.ADMIN_ROLE_IDS", set()))
        self.manager = ComplaintChannelManager()
        self.meta = ComplaintChannelMeta(complainant_id=7, type_id="test")
        self.manager.register_channel(1, 2, self.meta)
        self.cfg = ComplaintConfig.model_validate({
            "guild": {"archive_channel_id": 99},
            "types": [{"id": "test", "label": "测试", "archive_channel_id": 3}],
        })
        self.admin = SimpleNamespace(id=8, mention="<@8>")
        self.guild = SimpleNamespace(
            id=1, name="Test", unavailable=False, me=object(), filesize_limit=8_000_000,
            fetch_member=AsyncMock(return_value=self.admin),
        )
        self.channel = Mock(spec=discord.TextChannel, id=2, guild=self.guild, category=None)
        self.channel.name = "工单-42"
        self.channel.mention = "<#2>"
        self.archive = SimpleNamespace(id=3, guild=self.guild, send=AsyncMock())
        self.archive.permissions_for = Mock(return_value=discord.Permissions.all())
        self.archive.send.return_value = SimpleNamespace(id=5, attachments=[object()], jump_url="link")
        self.guild.fetch_channel = AsyncMock(side_effect={2: self.channel, 3: self.archive}.__getitem__)
        self.message = SimpleNamespace(
            id=10, author=SimpleNamespace(id=7, name="user", bot=False), content="test transcript",
            guild=self.guild, channel=self.channel, webhook_id=None,
            created_at=datetime.now(timezone.utc), type=discord.MessageType.default,
            embeds=[], attachments=[], stickers=[], poll=None,
        )
        self.channel.history.side_effect = self.history
        self.bot = Mock(logger=logging.getLogger("ticket-test"))
        self.bot.get_guild.return_value = self.guild
        self.bot.fetch_user = AsyncMock()
        self.bot.is_ready.return_value = True
        with patch.object(ComplaintChannelManager, "get_instance", return_value=self.manager), \
                patch("complaint.ComplaintCog.TomlConfigManager") as config:
            config.return_value.load.return_value = self.cfg
            self.cog = ComplaintCog(self.bot)
        self.panel = ManagePanelView(self.cog)

    async def history(self, **kwargs):
        if "after" not in kwargs or self.message.id > kwargs["after"].id:
            yield self.message

    def reply(self, message_id=101, author_id=7, **changes):
        data = vars(self.message).copy()
        data.update(id=message_id, author=SimpleNamespace(id=author_id, bot=False, name="sender"))
        data.update(changes)
        return SimpleNamespace(**data)

    def interaction(self, uid=8):
        return SimpleNamespace(
            id=100, guild=self.guild, guild_id=1, channel=self.channel, channel_id=2,
            user=SimpleNamespace(id=uid, mention=f"<@{uid}>"), client=self.bot, response=AsyncMock(),
            edit_original_response=AsyncMock(), followup=AsyncMock(),
        )

    async def schedule(self, choice="60", custom=""):
        event = self.interaction()
        await self.panel._btn_schedule(event)
        modal = event.response.send_modal.await_args.args[0]
        self.assertIsInstance(modal, ScheduleModal)
        modal._refresh(event, [
            {"type": 3, "custom_id": modal.delay.custom_id, "values": [choice]},
            {"type": 4, "custom_id": modal.minutes.custom_id, "value": custom},
        ], {})
        await modal.on_submit(event)
        return event

    async def preview(self, body="本次处理结果 @everyone"):
        event = self.interaction()
        await self.panel._btn_resolution(event)
        modal = event.response.send_modal.await_args.args[0]
        self.assertIsInstance(modal, ResolutionModal)
        modal._refresh(event, [{"type": 4, "custom_id": modal.body.custom_id, "value": body}], {})
        await modal.on_submit(event)
        kwargs = event.response.send_message.await_args.kwargs
        self.assertTrue(kwargs["ephemeral"])
        return kwargs.get("view")

    async def due(self):
        plan = ScheduledClose(due_at=int(time.time()) - 1, operator_id=8)
        await self.manager.set_schedule(self.meta, plan)
        return plan

    def test_panels_and_config(self):
        ids = set()
        for locale in ("zh", "en"):
            panel = ManagePanelView(self.cog, locale)
            self.assertTrue(panel.is_persistent())
            self.assertEqual([len(row["components"]) for row in panel.to_components()], [3, 3])
            ids.update(button.custom_id for button in panel.children)
            modal = ScheduleModal(self.cog, self.meta, locale, 90)
            options = modal.to_dict()["components"][0]["component"]["options"]
            self.assertEqual(options[0]["value"], "90")
            self.assertFalse(any(int(o["value"]) < 90 for o in options[:-1]))
        self.assertEqual(len(ids), 12)
        self.assertIn("complaint:manage_close", ids)
        self.assertEqual(self.cfg.global_.scheduled_close_min_minutes, 30)
        self.assertTrue(self.cfg.global_.scheduled_close_cancel_on_reply)
        with self.assertRaises(ValidationError):
            ComplaintConfig.model_validate({"global": {"scheduled_close_cancel_on_reply": "false"}})
        self.assertIsNone(self.meta.scheduled_close)
        for value in (0, -1, True, 1.5):
            with self.assertRaises(ValidationError):
                ComplaintConfig.model_validate({"global": {"scheduled_close_min_minutes": value}})

    async def test_admin_and_ticket_required(self):
        for button in (self.panel._btn_schedule, self.panel._btn_resolution):
            event = self.interaction(7)
            await button(event)
            event.response.send_modal.assert_not_awaited()
            self.assertTrue(event.response.send_message.await_args.kwargs["ephemeral"])
        self.manager.remove_channel(1, 2)
        event = self.interaction()
        await self.panel._btn_resolution(event)
        event.response.send_modal.assert_not_awaited()

    async def test_minimum_rechecked_and_custom_delay(self):
        self.cfg.global_.scheduled_close_min_minutes = 61
        for args in [("60", ""), ("custom", "60"), ("custom", "-2"), ("120", "90")]:
            await self.schedule(*args)
            self.assertIsNone(self.meta.scheduled_close)
        before = time.time()
        await self.schedule("custom", "61")
        self.assertGreaterEqual(self.meta.scheduled_close.due_at, before + 61 * 60)
        self.assertIn("<t:", self.channel.send.await_args.args[0])
        await self.cog.check_scheduled_closes()
        self.guild.fetch_channel.assert_not_awaited()

    async def test_restart_cancel_and_stale_button(self):
        await self.schedule()
        self.manager = self.cog.channel_manager = ComplaintChannelManager()
        self.meta = self.manager.get_channel_meta(1, 2)
        event = self.interaction()
        await self.panel._btn_schedule(event)
        view = event.response.send_message.await_args.kwargs["view"]
        self.assertIsInstance(view, CancelScheduleView)
        await view._cancel(self.interaction(7))
        self.assertIsNotNone(self.meta.scheduled_close)
        await view._cancel(self.interaction())
        self.assertIsNone(ComplaintChannelManager().get_channel_meta(1, 2).scheduled_close)
        replacement = await self.due()
        await view._cancel(self.interaction())
        self.assertIs(self.meta.scheduled_close, replacement)

    async def test_write_failure_keeps_old_plan(self):
        plan = await self.due()
        with patch("utility.base_data_manager.os.replace", side_effect=OSError("disk full")), \
                self.assertLogs(level="ERROR"):
            await CancelScheduleView(self.cog, self.meta, "zh")._cancel(self.interaction())
            await self.cog.check_scheduled_closes()
        self.assertIs(self.meta.scheduled_close, plan)
        self.assertEqual(ComplaintChannelManager().get_channel_meta(1, 2).scheduled_close, plan)
        self.channel.delete.assert_not_awaited()

    async def test_schedule_blocks_manual_archive(self):
        await self.due()
        event = self.interaction()
        await ArchiveConfirmView(self.cog)._btn_archive(event)
        self.assertTrue(event.response.send_message.await_args.kwargs["ephemeral"])
        self.archive.send.assert_not_awaited()

    async def test_reply_cancels_once_and_only_pings_handlers(self):
        self.cfg.types[0].target_role_groups = ["team"]
        self.cfg.role_groups["team"] = RoleGroupConfig(label="处理组", role_ids=[1, 12, 12, 13, 14])
        self.guild.get_role = {
            1: SimpleNamespace(id=1, mention="@everyone", mentionable=True),
            12: SimpleNamespace(id=12, mention="<@&12>", mentionable=True),
            13: SimpleNamespace(id=13, mention="<@&13>", mentionable=False),
        }.get
        self.channel.permissions_for.return_value = discord.Permissions.none()
        await self.schedule()
        self.assertIn("自动取消", self.channel.send.await_args.args[0])
        self.channel.send.reset_mock()
        await asyncio.gather(
            self.cog.on_message(self.reply(type=discord.MessageType.reply)),
            self.cog.on_message(self.reply(102)),
        )
        self.assertIsNone(self.meta.scheduled_close)
        self.assertIsNone(ComplaintChannelManager().get_channel_meta(1, 2).scheduled_close)
        self.channel.send.assert_awaited_once()
        notice = self.channel.send.await_args
        self.assertIn("已自动取消", notice.args[0])
        self.assertIn("<@&12>", notice.args[0])
        self.assertNotIn(self.message.content, notice.args[0])
        self.assertEqual(notice.kwargs["allowed_mentions"].to_dict(), {"parse": [], "roles": [12]})
        self.channel.delete.assert_not_awaited()

    async def test_attachment_reply_falls_back_to_operator_in_english(self):
        self.meta.locale = "en"
        self.meta.scheduled_close = ScheduledClose.model_validate({"due_at": 10000, "operator_id": 8})
        listener = dict(self.cog.get_listeners())["on_message"]
        await listener(self.reply(content="", attachments=[object()]))
        self.assertIsNone(self.meta.scheduled_close)
        notice = self.channel.send.await_args
        self.assertIn("<@8>", notice.args[0])
        self.assertIn("cancelled", notice.args[0])
        self.assertEqual(notice.kwargs["allowed_mentions"].to_dict(), {"parse": [], "users": [8]})

    async def test_only_new_messages_from_this_complainant_in_this_ticket(self):
        await self.schedule()
        plan = self.meta.scheduled_close
        self.assertEqual(plan.created_id, 100)
        self.channel.send.reset_mock()
        for message in (
            self.reply(99), self.reply(100), self.reply(author_id=8), self.reply(author_id=42),
            self.reply(author=SimpleNamespace(id=7, bot=True)), self.reply(webhook_id=56),
            self.reply(type=discord.MessageType.pins_add), self.reply(guild=None),
            self.reply(channel=Mock(spec=discord.Thread, id=2)),
            self.reply(channel=Mock(spec=discord.TextChannel, id=99)), self.reply(guild=SimpleNamespace(id=9)),
        ):
            await self.cog.on_message(message)
        self.assertIs(self.meta.scheduled_close, plan)
        self.channel.send.assert_not_awaited()

    async def test_reply_during_setup_waits_and_stale_reply_ignores_replacement(self):
        async with self.manager.ticket_lock(2):
            pending = asyncio.create_task(self.cog.on_message(self.reply()))
            await asyncio.sleep(0)
            await self.manager.set_schedule(
                self.meta, ScheduledClose(due_at=500, operator_id=8, created_id=100),
            )
        await pending
        self.assertIsNone(self.meta.scheduled_close)
        async with self.manager.ticket_lock(2):
            stale = asyncio.create_task(self.cog.on_message(self.reply()))
            await asyncio.sleep(0)
            replacement = ScheduledClose(due_at=501, operator_id=8, created_id=105)
            await self.manager.set_schedule(self.meta, replacement)
        await stale
        self.assertIs(self.meta.scheduled_close, replacement)
        self.channel.send.assert_awaited_once()

    async def test_reply_and_scheduler_race_notify_once(self):
        await self.schedule()
        self.meta.scheduled_close.due_at = 1
        self.message = self.reply()
        self.channel.send.reset_mock()
        await asyncio.gather(self.cog.check_scheduled_closes(), self.cog.on_message(self.message))
        self.channel.send.assert_awaited_once()
        self.assertIn("已自动取消", self.channel.send.await_args.args[0])
        self.archive.send.assert_not_awaited()
        self.channel.delete.assert_not_awaited()

    async def test_missed_reply_before_later_admin_post_survives_restart(self):
        await self.schedule()
        self.meta.scheduled_close.due_at = 1
        await self.manager.force_save()
        self.cog.channel_manager = ComplaintChannelManager()
        self.channel.send.reset_mock()

        async def history(**kwargs):
            if "after" in kwargs:
                self.assertEqual(kwargs["after"].id, 100)
                self.assertEqual(kwargs["before"].id, 102)
                yield self.reply(101)
            else:
                yield self.reply(102, author_id=8)

        self.channel.history.side_effect = history
        await self.cog.check_scheduled_closes()
        self.assertIsNone(ComplaintChannelManager().get_channel_meta(1, 2).scheduled_close)
        self.assertIn("已自动取消", self.channel.send.await_args.args[0])
        self.archive.send.assert_not_awaited()
        self.channel.delete.assert_not_awaited()

    async def test_disabled_keeps_original_auto_close(self):
        self.cfg.global_.scheduled_close_cancel_on_reply = False
        await self.schedule()
        self.assertNotIn("自动取消", self.channel.send.await_args.args[0])
        self.message.id = 101
        await self.cog.on_message(self.message)
        self.meta.scheduled_close.due_at = 1
        await self.cog.check_scheduled_closes()
        self.archive.send.assert_awaited_once()
        self.channel.delete.assert_awaited_once()

    async def test_no_reply_since_scheduling_allows_close(self):
        await self.schedule()
        self.meta.scheduled_close.due_at = 1
        self.message.id = 99  # 投诉人的旧消息
        admin_post = self.reply(102, author_id=8)

        async def history(**kwargs):
            if "after" in kwargs:
                yield self.reply(101, author_id=8)
            elif kwargs.get("limit") == 1:
                yield admin_post
            else:
                yield self.message
                yield admin_post

        self.channel.history.side_effect = history
        await self.cog.check_scheduled_closes()
        self.archive.send.assert_awaited_once()
        self.channel.delete.assert_awaited_once()

    async def test_reply_save_failure_does_not_claim_cancellation(self):
        await self.schedule()
        plan = self.meta.scheduled_close
        with patch("utility.base_data_manager.os.replace", side_effect=OSError("disk full")), \
                self.assertLogs(level="ERROR"):
            await self.cog.on_message(self.reply())
        self.assertIs(self.meta.scheduled_close, plan)
        self.assertIn("保存失败", self.channel.send.await_args.args[0])

    async def test_failed_notification_cannot_restore_schedule(self):
        await self.schedule()
        self.channel.send.side_effect = OSError("offline")
        with self.assertLogs(level="ERROR"):
            await self.cog.on_message(self.reply())
        self.assertIsNone(ComplaintChannelManager().get_channel_meta(1, 2).scheduled_close)
        self.channel.delete.assert_not_awaited()

    async def test_manual_archive_still_waits_for_delete_confirmation(self):
        event = self.interaction()
        await ArchiveConfirmView(self.cog)._btn_archive(event)
        self.archive.send.assert_awaited_once()
        self.assertIsInstance(event.edit_original_response.await_args.kwargs["view"], DeleteChannelView)
        self.channel.delete.assert_not_awaited()

    async def test_old_modal_cannot_replace_a_schedule(self):
        event = self.interaction()
        await self.panel._btn_schedule(event)
        modal = event.response.send_modal.await_args.args[0]
        await self.schedule()
        plan = self.meta.scheduled_close
        await modal.on_submit(self.interaction())
        self.assertIs(self.meta.scheduled_close, plan)
        self.channel.send.assert_awaited_once()

    async def test_old_snapshot_cannot_close_a_rescheduled_ticket(self):
        old = await self.due()
        await self.manager.set_schedule(self.meta, None)
        replacement = await self.due()
        await self.cog._run_scheduled_close(1, 2, old)
        self.assertIs(self.meta.scheduled_close, replacement)
        self.guild.fetch_channel.assert_not_awaited()

    async def test_scheduler_lifecycle(self):
        self.bot.is_ready.return_value = False
        await self.due()
        await self.cog.cog_load()
        await asyncio.sleep(0)
        self.assertTrue(self.cog.check_scheduled_closes.is_running())
        await self.cog.cog_unload()
        self.assertFalse(self.cog.check_scheduled_closes.is_running())
        self.guild.fetch_channel.assert_not_awaited()

    async def test_real_export_then_delete_once_after_restart(self):
        await self.due()
        self.cog.channel_manager = ComplaintChannelManager()
        order = []
        async def upload(**kwargs):
            order.append("archive")
            self.assertIn(b"test transcript", kwargs["file"].fp.read())
            self.assertIn("42", kwargs["embed"].title)
            return self.archive.send.return_value
        self.archive.send.side_effect = upload
        self.channel.delete.side_effect = lambda **kwargs: order.append("delete")
        await asyncio.gather(self.cog.check_scheduled_closes(), self.cog.check_scheduled_closes())
        self.assertEqual(order, ["archive", "delete"])
        self.assertIsNone(self.cog.channel_manager.get_channel_meta(1, 2))
        self.assertIsNone(ComplaintChannelManager().get_channel_meta(1, 2))
        self.guild.fetch_member.assert_awaited_once_with(8)

    async def test_missing_attachment_never_deletes_or_retries(self):
        await self.due()
        self.archive.send.return_value.attachments = []
        with self.assertLogs(level="ERROR"):
            await self.cog.check_scheduled_closes()
        await self.cog.check_scheduled_closes()
        self.archive.send.assert_awaited_once()
        self.channel.delete.assert_not_awaited()
        self.channel.send.assert_awaited_once()
        self.assertIsNone(self.meta.scheduled_close)

    async def test_unreadable_history_and_revoked_admin(self):
        await self.due()
        self.message.content = ""
        with self.assertLogs(level="ERROR"):
            await self.cog.check_scheduled_closes()
        await self.due()
        self.guild.fetch_member.return_value = SimpleNamespace(id=7)
        with self.assertLogs(level="ERROR"):
            await self.cog.check_scheduled_closes()
        self.archive.send.assert_not_awaited()
        self.channel.delete.assert_not_awaited()

    async def test_empty_history_never_deletes(self):
        async def empty_history(**kwargs):
            for message in ():
                yield message
        self.channel.history.side_effect = empty_history
        await self.due()
        with self.assertLogs(level="ERROR"):
            await self.cog.check_scheduled_closes()
        self.archive.send.assert_not_awaited()
        self.channel.delete.assert_not_awaited()

    async def test_deletion_failure_leaves_ticket_registered_without_retry(self):
        await self.due()
        self.channel.delete.side_effect = discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden"), "Missing permissions",
        )
        with self.assertLogs(level="ERROR"):
            await self.cog.check_scheduled_closes()
        await self.cog.check_scheduled_closes()
        self.archive.send.assert_awaited_once()
        self.channel.delete.assert_awaited_once()
        self.assertIsNone(ComplaintChannelManager().get_channel_meta(1, 2).scheduled_close)

    async def test_archive_cannot_be_sent_to_the_ticket_itself(self):
        self.cfg.types[0].archive_channel_id = 2
        await self.due()
        with self.assertLogs(level="ERROR"):
            await self.cog.check_scheduled_closes()
        self.channel.delete.assert_not_awaited()
        self.assertNotIn("file", self.channel.send.await_args.kwargs)

    async def test_message_during_upload_keeps_channel(self):
        self.cfg.global_.scheduled_close_cancel_on_reply = False
        await self.due()
        async def upload(**kwargs):
            self.message = self.reply(20)
            return self.archive.send.return_value
        self.archive.send.side_effect = upload
        with self.assertLogs(level="ERROR"):
            await self.cog.check_scheduled_closes()
        self.archive.send.assert_awaited_once()
        self.channel.delete.assert_not_awaited()

    async def test_reply_during_upload_notifies_and_keeps_channel(self):
        await self.due()
        async def upload(**kwargs):
            self.message = self.reply(20)
            return self.archive.send.return_value
        self.archive.send.side_effect = upload
        await self.cog.check_scheduled_closes()
        self.archive.send.assert_awaited_once()
        self.channel.delete.assert_not_awaited()
        self.assertIn("已自动取消", self.channel.send.await_args.args[0])

    async def test_preview_is_private_bound_and_sends_once(self):
        self.assertIsNone(await self.preview("  "))
        view = await self.preview()
        self.bot.fetch_user.assert_not_awaited()
        self.assertFalse(await view.interaction_check(self.interaction(7)))
        await asyncio.gather(view._send(self.interaction()), view._send(self.interaction()))
        self.bot.fetch_user.assert_awaited_once_with(7)
        send = self.bot.fetch_user.return_value.send
        send.assert_awaited_once()
        self.assertEqual(send.await_args.kwargs["embed"].description, "本次处理结果 @everyone")
        self.assertEqual(send.await_args.kwargs["allowed_mentions"].to_dict(), {"parse": []})
        self.channel.send.assert_not_awaited()
        self.channel.delete.assert_not_awaited()

    async def test_preview_cancel_or_permission_lost(self):
        view = await self.preview()
        await view._cancel(self.interaction())
        await view._send(self.interaction())
        view = await self.preview()
        with patch("utility.permison.ADMIN_USER_IDS", set()):
            await view._send(self.interaction())
        self.bot.fetch_user.assert_not_awaited()

    async def test_dm_forbidden_stays_private(self):
        view = await self.preview()
        event = self.interaction()
        self.bot.fetch_user.return_value.send.side_effect = discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden"), "Cannot send messages to this user",
        )
        await view._send(event)
        self.assertIn("关闭了私信", event.edit_original_response.await_args.kwargs["content"])
        self.channel.send.assert_not_awaited()
        self.channel.delete.assert_not_awaited()

    async def test_forwarded_message_allowed_in_scheduled_close(self):
        await self.due()
        self.message.content = ""
        self.message.system_content = ""
        self.message.message_snapshots = [object()]
        await self.cog.check_scheduled_closes()
        self.archive.send.assert_awaited_once()
        self.channel.delete.assert_awaited_once()

    async def test_schedule_blocks_close_early_and_transfer_confirm_stays_retryable(self):
        await self.due()
        close_event = self.interaction()
        await self.panel._btn_close(close_event)
        self.assertTrue(close_event.response.send_message.await_args.kwargs["ephemeral"])
        self.assertIsNone(close_event.response.send_message.await_args.kwargs.get("view"))

        view = TransferTypeSelectView(self.cog, self.cfg, "test", self.guild)
        view._selected_type_id = "test"
        blocked = self.interaction()
        await view._on_confirm(blocked)
        self.assertFalse(view._confirmed)
        self.assertTrue(blocked.response.send_message.await_args.kwargs["ephemeral"])

    async def test_resolution_dm_not_blocked_by_ticket_lock(self):
        async with self.manager.ticket_lock(2):
            view = await self.preview()
            await view._send(self.interaction())
        self.bot.fetch_user.return_value.send.assert_awaited_once()
