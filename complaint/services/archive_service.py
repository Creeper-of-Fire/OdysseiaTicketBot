from __future__ import annotations

import asyncio
import gc
import io
import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING

import discord

from .archive_export import build_archive
from .archive_guard import ARCHIVE_PERMISSIONS, ensure_permissions
from .channel_service import parse_ticket_from_name, ticket_display
from utility.command_naming import prefixed_name
from utility.message import resolve_sendable, send_message

if TYPE_CHECKING:
    from complaint.config.models import ComplaintConfig
    from .channel_meta import ComplaintChannelMeta

logger = logging.getLogger(__name__)


class ComplaintArchiveService:
    """投诉频道归档服务，负责生成归档文件并发送到归档频道。"""

    def __init__(self, config: ComplaintConfig):
        self._config = config
        self._semaphore = asyncio.Semaphore(config.global_.archive_concurrent_limit)

    async def archive_ticket(
        self,
        channel: discord.TextChannel,
        meta: ComplaintChannelMeta | None,
        operator: discord.Member | discord.User,
        locale: str,
        *,
        scheduled: bool = False,
    ) -> str:
        """手动和定时归档共用类型路由、工单编号和归档人。"""
        tmpl = self._config.templates
        kind = self._config.get_complaint_type(meta.type_id) if meta else None
        return await self.generate_and_send_archive(
            channel,
            type_id=meta.type_id if meta else None,
            type_label=kind.localized_label(locale) if kind else tmpl.localized_unknown_type_label(locale),
            type_emoji=kind.emoji if kind else tmpl.fallback_emoji,
            complainant_id=meta.complainant_id if meta else 0,
            form_data=meta.form_data if meta else {},
            ticket_number=parse_ticket_from_name(channel.name),
            operator=operator,
            scheduled=scheduled,
        )

    async def generate_and_send_archive(
        self,
        channel: discord.TextChannel,
        *,
        type_id: str | None = None,
        type_label: str,
        type_emoji: str,
        complainant_id: int,
        form_data: dict[str, str],
        ticket_number: int | None = None,
        operator: discord.Member | discord.User | None = None,
        scheduled: bool = False,
    ) -> str:
        """归档频道并发送到归档频道（不删除原频道）。

        严格保证：归档文件生成且成功发送到归档频道后才返回。

        Args:
            type_id: 投诉类型 ID。传入后按类型解析归档频道（类型级优先，回退到 guild 级）。
                     传 None 时直接使用 guild.archive_channel_id。

        Returns:
            归档消息的跳转链接。
        """
        guild = channel.guild
        archive_channel_id = self._config.get_effective_archive_channel_id(type_id) if type_id else self._config.guild.archive_channel_id
        if not archive_channel_id:
            raise RuntimeError(f"未配置归档频道，请先使用 /{prefixed_name('投诉管理')} 配置服务器")

        archive_channel = await resolve_sendable(
            None, guild, archive_channel_id,
        )
        if archive_channel is None:
            raise RuntimeError("归档频道不可用")
        if scheduled and (
            archive_channel.id == channel.id or getattr(archive_channel, "parent_id", None) == channel.id
        ):
            raise RuntimeError("不能将归档保存在即将删除的频道或其子区中")

        # 权限预检：归档文件要发消息 + 传附件，缺任一项都会 403。
        ensure_permissions(archive_channel, ARCHIVE_PERMISSIONS)

        header_lines = self._build_header_lines(
            channel=channel,
            type_label=type_label,
            type_emoji=type_emoji,
            complainant_id=complainant_id,
            form_data=form_data,
            ticket_number=ticket_number,
        )

        result = None
        try:
            # Phase 1: 生成归档（受并发信号量限制）
            async with self._semaphore:
                result = await build_archive(
                    channel=channel,
                    header_lines=header_lines,
                    guild_filesize_limit=int(guild.filesize_limit),
                    media_budget_bytes=self._media_budget_bytes(),
                    single_image_max_bytes=self._single_image_max_bytes(),
                    require_history=scheduled,
                    archive_title=f"投诉归档 - {type_label}" + (f" ({ticket_display(ticket_number)})" if ticket_number else ""),
                )

            # Phase 2: 严格验证归档生成结果
            if result is None:
                raise RuntimeError("归档生成失败：build_archive 返回 None")
            if not result.data:
                raise RuntimeError("归档生成失败：归档数据为空")
            if not result.mode:
                raise RuntimeError("归档生成失败：归档模式未知")

            # Phase 3: 发送到归档频道
            archive_title = f"{type_emoji} 投诉归档｜{type_label}"
            if ticket_number:
                archive_title += f" ({ticket_display(ticket_number)})"
            summary = discord.Embed(
                title=archive_title,
                description=f"已从 {channel.mention} 导出为 {result.mode.upper()}。",
                color=0x2B2D31,
            )
            summary.add_field(name="投诉人", value=f"<@{complainant_id}>", inline=True)
            summary.add_field(name="频道名称", value=channel.name, inline=True)
            category_name = channel.category.name if channel.category else "（无分类）"
            summary.add_field(name="所属分类", value=category_name, inline=True)
            summary.add_field(name="投诉类型", value=f"{type_emoji} {type_label}", inline=True)
            if ticket_number:
                summary.add_field(name="工单编号", value=ticket_display(ticket_number), inline=True)
            if operator:
                summary.add_field(name="归档人", value=operator.mention, inline=True)

            if result.user_stats:
                user_lines = []
                for us in result.user_stats:
                    name_part = us.global_name or us.name
                    user_lines.append(f"{us.message_count} 条 — @{us.display_name}（{name_part}#{us.discriminator}）")
                summary.add_field(
                    name="参与用户",
                    value="\n".join(user_lines)[:1024],
                    inline=False,
                )

            if form_data:
                desc_lines = []
                for key, value in form_data.items():
                    desc_lines.append(f"**{key}**：{value[:200]}")
                summary.add_field(
                    name="表单内容",
                    value="\n".join(desc_lines)[:1024],
                    inline=False,
                )

            if result.warnings:
                summary.add_field(
                    name="注意",
                    value="\n".join(result.warnings)[:1024],
                    inline=False,
                )

            ext = "zip" if result.mode == "zip" else "html"
            filename = f"complaint-{channel.id}-archive.{ext}"
            file = discord.File(fp=io.BytesIO(result.data), filename=filename)

            sent_msg = await send_message(
                archive_channel,
                embed=summary,
                file=file,
                allowed_mentions=discord.AllowedMentions.none(),
            )

            # Phase 4: 严格验证发送结果
            if sent_msg is None:
                raise RuntimeError("归档发送失败：Discord API 未返回消息对象")
            if not sent_msg.attachments:
                raise RuntimeError(
                    f"归档发送验证失败：已发送消息 (ID: {sent_msg.id}) 中未检测到附件"
                )

            logger.info(
                "归档发送验证通过：频道 %s 的归档已发送到 %s (消息 ID: %s, 附件数: %d)",
                channel.id, archive_channel.id, sent_msg.id, len(sent_msg.attachments),
            )
            return sent_msg.jump_url

        except RuntimeError:
            raise
        except Exception as e:
            logger.error("归档频道 %s 失败: %s", channel.id, e, exc_info=True)
            raise RuntimeError(f"归档失败: {e}")
        finally:
            result = None
            # gc.collect() 是同步阻塞调用，归档对象多时能卡住 event loop，
            # 影响心跳调度 —— 挪到工作线程执行。
            await asyncio.to_thread(gc.collect)

    def _build_header_lines(
        self,
        *,
        channel: discord.TextChannel,
        type_label: str,
        type_emoji: str,
        complainant_id: int,
        form_data: dict[str, str],
        ticket_number: int | None = None,
    ) -> list[str]:
        """构建归档摘要头部行。"""
        now = datetime.now(timezone.utc).strftime("%Y/%m/%d %H:%M UTC")
        lines = [
            f"投诉类型：{type_emoji} {type_label}",
            f"频道：{channel.name}（ID：{channel.id}）",
        ]
        if ticket_number:
            lines.append(f"工单编号：{ticket_display(ticket_number)}")
        lines += [
            f"投诉人：{complainant_id}",
            f"归档时间：{now}",
        ]
        if form_data:
            lines.append("")
            for key, value in form_data.items():
                lines.append(f"{key}：{value}")
        return lines

    def _media_budget_bytes(self) -> int:
        """将 media_budget_mb 转换为字节数，0 表示不限制。"""
        mb = self._config.global_.media_budget_mb
        return mb * 1024 * 1024 if mb > 0 else 0

    def _single_image_max_bytes(self) -> int:
        """将 single_image_max_mb 转换为字节数，0 表示不限制。"""
        mb = self._config.global_.single_image_max_mb
        return mb * 1024 * 1024 if mb > 0 else 0
