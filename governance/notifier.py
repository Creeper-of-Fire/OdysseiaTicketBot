"""通用 Messageable 通道解析 + Embed 卡片静默留档 / @风纪异常告警。

**硬要求:绝不限死 `discord.TextChannel`。** 通知目标可以是普通文字频道、
子区、论坛帖子,甚至语音频道的聊天区 —— 解析顺序为
`guild.get_channel_or_thread` → `bot.get_channel` → `await bot.fetch_channel`,
最后只用 `isinstance(ch, discord.abc.Messageable)` 判定「能不能发消息」。

通知形态统一为结构化 `discord.Embed` 卡片(对齐 role_bot 假封禁与荣誉过期提醒风格):
- 常规留档:静默发送 Embed 卡片(全程不 @ 任何人);
- 异常告警:发送 Embed 卡片,配置了 `mention_role_id` 时在消息 `content` 里精确 @ 该身份组。

发送失败**只记日志,绝不抛**:通知是旁路,绝不阻断业务主流程。
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Sequence

import discord

from .config_models import NotificationConfig

logger = logging.getLogger(__name__)

# Discord Embed 单 field 上限 1024,description 上限 4096。
_FIELD_MAX = 1024
_SNAPSHOT_MAX = 980


def _truncate(text: str, limit: int = _FIELD_MAX) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


async def resolve_messageable(
    bot: discord.Client,
    guild: discord.Guild | None,
    channel_id: int,
) -> discord.abc.Messageable | None:
    """把 channel_id 解析成任何「能发消息」的通道;拿不到 / 不支持时返回 None。"""
    if channel_id <= 0:
        return None

    ch = None
    if guild is not None:
        # 文字频道 + 子区 + 论坛帖子都在这条路径里
        ch = guild.get_channel_or_thread(channel_id)
    if ch is None:
        ch = bot.get_channel(channel_id)
    if ch is None:
        try:
            ch = await bot.fetch_channel(channel_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
            logger.warning("无法拉取通知目标 channel_id=%s: %s", channel_id, e)
            return None

    if not isinstance(ch, discord.abc.Messageable):
        logger.warning(
            "channel_id=%s 类型 %s 不支持发送消息,已跳过", channel_id, type(ch).__name__,
        )
        return None
    return ch


def build_notice_embed(
    *,
    title: str,
    color: discord.Color,
    description: str | None = None,
    lines: Sequence[str] | None = None,
    fields: Sequence[tuple[str, str, bool]] | None = None,
    content_snapshot: str | None = None,
    reporter_ids: Sequence[str] | None = None,
    footer: str | None = None,
) -> discord.Embed:
    """构造结构化的治理留档 / 告警 / 处罚 Embed 卡片。

    举报人 ID 只出现在风纪留档卡片里,绝不进当事人的私信卡片。
    """
    desc_parts: list[str] = []
    if description:
        desc_parts.append(description)
    if lines:
        desc_parts.extend(lines)
    embed = discord.Embed(
        title=title[:256],
        description=_truncate("\n".join(desc_parts), 4000) if desc_parts else None,
        color=color,
        timestamp=datetime.now(timezone.utc),
    )
    for name, value, inline in fields or ():
        embed.add_field(name=name[:256], value=_truncate(str(value)), inline=inline)
    if content_snapshot:
        snapshot = _truncate(content_snapshot, _SNAPSHOT_MAX)
        embed.add_field(
            name="原文快照", value=_truncate(f"> {snapshot}"), inline=False,
        )
    if reporter_ids:
        reporters_text = ", ".join(f"<@{rid}>" for rid in reporter_ids)
        embed.add_field(
            name=f"举报人 ({len(reporter_ids)})",
            value=_truncate(reporters_text),
            inline=False,
        )
    if footer:
        embed.set_footer(text=footer[:2048])
    return embed


def _log_summary(
    title: str,
    lines: Sequence[str] | None,
    fields: Sequence[tuple[str, str, bool]] | None,
    reporter_ids: Sequence[str] | None = None,
) -> str:
    parts = [title]
    for name, value, _ in fields or ():
        parts.append(f"{name}={value}".replace("\n", " "))
    for line in lines or ():
        parts.append(line.replace("\n", " "))
    if reporter_ids:
        parts.append("reporters=" + ",".join(reporter_ids))
    return " | ".join(parts)


async def _send_embed(
    channel: discord.abc.Messageable,
    *,
    embed: discord.Embed,
    allowed_mentions: discord.AllowedMentions,
    content: str | None = None,
) -> None:
    try:
        await channel.send(
            content=content,
            embed=embed,
            allowed_mentions=allowed_mentions,
        )
    except discord.HTTPException as e:
        logger.warning("治理通知发送失败(%s: %s)", type(e).__name__, e)
    except Exception:
        logger.exception("治理通知发送时出现非预期异常")


async def send_audit(
    bot: discord.Client,
    guild: discord.Guild | None,
    cfg: NotificationConfig,
    *,
    title: str,
    lines: Sequence[str] | None = None,
    fields: Sequence[tuple[str, str, bool]] | None = None,
    description: str | None = None,
    content_snapshot: str | None = None,
    reporter_ids: Sequence[str] | None = None,
    color: discord.Color | None = None,
    footer: str | None = None,
) -> None:
    """常规静默留档(自动下架拉黑 / 手动拉黑 / 移出黑名单 / 误判撤销 / 手动下架)。

    始终写 logger.info;配置了 audit_channel_id 才发 Embed 卡片,且全程不 @ 任何人。
    """
    logger.info("[治理留档] %s", _log_summary(title, lines, fields, reporter_ids))

    if cfg.audit_channel_id <= 0:
        return
    channel = await resolve_messageable(bot, guild, cfg.audit_channel_id)
    if channel is None:
        return
    embed = build_notice_embed(
        title=title,
        color=color or discord.Color.orange(),
        description=description,
        lines=lines,
        fields=fields,
        content_snapshot=content_snapshot,
        reporter_ids=reporter_ids,
        footer=footer,
    )
    await _send_embed(
        channel, embed=embed, allowed_mentions=discord.AllowedMentions.none(),
    )


async def send_alert(
    bot: discord.Client,
    guild: discord.Guild | None,
    cfg: NotificationConfig,
    *,
    title: str,
    lines: Sequence[str] | None = None,
    fields: Sequence[tuple[str, str, bool]] | None = None,
    description: str | None = None,
    color: discord.Color | None = None,
    footer: str | None = None,
) -> None:
    """异常告警(累犯升级 / 举报人误报达阈值 / 宏观单日突增)。

    始终写 logger.warning;发送结构化 Embed 卡片,mention_role_id > 0 时
    只在 content 里精确 @ 这一个身份组(everyone / users 一律关掉)。
    """
    logger.warning("[治理告警] %s", _log_summary(title, lines, fields))

    if cfg.alert_channel_id <= 0:
        return
    channel = await resolve_messageable(bot, guild, cfg.alert_channel_id)
    if channel is None:
        return

    embed = build_notice_embed(
        title=title,
        color=color or discord.Color.red(),
        description=description,
        lines=lines,
        fields=fields,
        footer=footer,
    )
    if cfg.mention_role_id > 0:
        content = f"<@&{cfg.mention_role_id}>"
        allowed = discord.AllowedMentions(
            everyone=False,
            users=False,
            roles=[discord.Object(id=cfg.mention_role_id)],
        )
    else:
        content = None
        allowed = discord.AllowedMentions.none()

    await _send_embed(channel, content=content, embed=embed, allowed_mentions=allowed)
