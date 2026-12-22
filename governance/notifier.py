"""通用 Messageable 通道解析 + 静默留档 / @风纪异常告警。

**硬要求:绝不限死 `discord.TextChannel`。** 通知目标可以是普通文字频道、
子区、论坛帖子,甚至语音频道的聊天区 —— 所以解析顺序是
`guild.get_channel_or_thread` → `bot.get_channel` → `await bot.fetch_channel`,
最后只用 `isinstance(ch, discord.abc.Messageable)` 判定「能不能发消息」。

发送失败**只记日志,绝不抛**:通知是旁路,业务状态已经写盘了,
因为一条留档发不出去就把整个操作回滚是本末倒置。
"""

from __future__ import annotations

import logging

import discord

from .config_models import NotificationConfig

logger = logging.getLogger(__name__)

# 原文快照截断长度(设计文档要求 <= 1000)与消息总长安全上限(Discord 单条 2000)。
_SNAPSHOT_MAX = 1000
_MESSAGE_MAX = 1900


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


def _compose(title: str, lines: list[str]) -> str:
    body = "\n".join([f"**{title}**", *lines]) if lines else f"**{title}**"
    return body


def build_audit_body(
    *,
    title: str,
    lines: list[str] | None = None,
    content_snapshot: str | None = None,
    reporter_ids: list[str] | None = None,
) -> str:
    """拼静默留档正文:原文快照(截断到 1000)+ 举报人 ID 列表。

    举报人 ID 只出现在这条**风纪侧**消息里,绝不进被封禁者的 DM。
    """
    parts = [_compose(title, list(lines or []))]
    if content_snapshot:
        snapshot = content_snapshot
        if len(snapshot) > _SNAPSHOT_MAX:
            snapshot = snapshot[: _SNAPSHOT_MAX - 1] + "…"
        parts.append(f"原文快照:\n> {snapshot}")
    if reporter_ids:
        parts.append("举报人 ID:" + ", ".join(f"<@{rid}>" for rid in reporter_ids))
    return "\n".join(parts)


async def _send(
    channel: discord.abc.Messageable,
    *,
    content: str,
    allowed_mentions: discord.AllowedMentions,
) -> None:
    try:
        await channel.send(content=content[:_MESSAGE_MAX], allowed_mentions=allowed_mentions)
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
    lines: list[str] | None = None,
    content_snapshot: str | None = None,
    reporter_ids: list[str] | None = None,
) -> None:
    """常规静默留档(自动下架封禁 / 手动封禁 / 提前解封 / 误判撤销)。

    始终写 logger.info;配置了 audit_channel_id 才真的发消息,且全程不 @ 任何人。
    """
    body = build_audit_body(
        title=title,
        lines=lines,
        content_snapshot=content_snapshot,
        reporter_ids=reporter_ids,
    )
    logger.info("[治理留档] %s", body.replace("\n", " | "))

    if cfg.audit_channel_id <= 0:
        return
    channel = await resolve_messageable(bot, guild, cfg.audit_channel_id)
    if channel is None:
        return
    await _send(channel, content=body, allowed_mentions=discord.AllowedMentions.none())


async def send_alert(
    bot: discord.Client,
    guild: discord.Guild | None,
    cfg: NotificationConfig,
    *,
    title: str,
    lines: list[str] | None = None,
) -> None:
    """异常告警(累犯升级 / 举报人误报达阈值 / 宏观单日突增)。

    始终写 logger.warning;mention_role_id > 0 时只 @ 这一个身份组
    (everyone / users 一律关掉,避免把告警变成全服广播)。
    """
    body = _compose(title, list(lines or []))
    logger.warning("[治理告警] %s", body.replace("\n", " | "))

    if cfg.alert_channel_id <= 0:
        return
    channel = await resolve_messageable(bot, guild, cfg.alert_channel_id)
    if channel is None:
        return

    if cfg.mention_role_id > 0:
        prefix = f"<@&{cfg.mention_role_id}>"
        content = f"{prefix}\n{body}"[:_MESSAGE_MAX]
        allowed = discord.AllowedMentions(
            everyone=False,
            users=False,
            roles=[discord.Object(id=cfg.mention_role_id)],
        )
    else:
        content = body[:_MESSAGE_MAX]
        allowed = discord.AllowedMentions.none()

    await _send(channel, content=content, allowed_mentions=allowed)
