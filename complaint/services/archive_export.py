# 本文件的 DCE 风格 HTML 归档实现源自 Molilili001 的 Odysseia-Court 项目
# https://github.com/Molilili001/Odysseia-Court
#
# MIT License
#
# Copyright (c) 2026 Molilili001
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

from __future__ import annotations

import asyncio
import base64
import html as html_escape
import io
import logging
import re
import zipfile
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable

import discord

logger = logging.getLogger(__name__)


IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
"""被视为图片的文件扩展名集合。"""


def _is_image_filename(name: str) -> bool:
    """根据文件扩展名判断是否为图片。"""
    name = (name or "").lower()
    return any(name.endswith(ext) for ext in IMAGE_EXTS)


def is_image_attachment(att: discord.Attachment) -> bool:
    """判断附件是否为图片（优先检查 content_type，回退到扩展名）。"""
    ct = (att.content_type or "").lower()
    if ct.startswith("image/"):
        return True
    return _is_image_filename(att.filename)


def sanitize_filename(name: str) -> str:
    """清理文件名，移除不安全字符。"""
    name = (name or "file").strip()
    name = re.sub(r"[^a-zA-Z0-9._-]+", "_", name)
    name = name.strip("._")
    return name or "file"


def fmt_dt(dt: datetime | None) -> str:
    """格式化 datetime 为可读字符串，None 返回空字符串。"""
    if not dt:
        return ""
    # 参照截图风格：2026/03/22 13:06（Windows 环境不支持 %-m）
    return dt.strftime("%Y/%m/%d %H:%M")


_URL_RE = re.compile(r'(https?://[^\s<>"]+)')


def _safe_bytes_to_data_url(mime: str, data: bytes) -> str:
    """将字节编码为 data URI（base64），用于 HTML 内嵌资源。"""
    b64 = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{b64}"


def render_discord_markdown(text: str) -> str:
    """轻量渲染：更像 DiscordChatExporter 的导出效果。

    重点：
    - 先 HTML escape
    - 支持 ``` 代码块、`inline code`
    - 支持粗体/斜体/删除线/下划线（简单正则，非完整 markdown 解析）
    - 自动链接
    - 换行 -> <br>

    注：这是“足够好”的渲染，不追求 100% 兼容 Discord markdown。
    """

    if not text:
        return ""

    # 先处理 code block
    raw = text
    chunks: list[str] = []
    parts = raw.split("```")
    for i, part in enumerate(parts):
        if i % 2 == 1:
            # code block
            code_html = html_escape.escape(part)
            chunks.append(f"<pre class='codeblock'><code>{code_html}</code></pre>")
        else:
            s = html_escape.escape(part)

            # inline code
            s = re.sub(r"`([^`]+)`", lambda m: f"<code class='inline'>{m.group(1)}</code>", s)
            # bold / underline / italic / strike (very naive)
            s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
            s = re.sub(r"__([^_]+)__", r"<u>\1</u>", s)
            s = re.sub(r"\*([^*]+)\*", r"<em>\1</em>", s)
            s = re.sub(r"~~([^~]+)~~", r"<del>\1</del>", s)

            # quote lines
            lines = s.split("\n")
            q_lines: list[str] = []
            for ln in lines:
                if ln.startswith("&gt; "):
                    q_lines.append(f"<blockquote>{ln[5:]}</blockquote>")
                else:
                    q_lines.append(ln)
            s = "\n".join(q_lines)

            # auto-link
            s = _URL_RE.sub(r"<a href='\1' target='_blank' rel='noreferrer'>\1</a>", s)

            s = s.replace("\n", "<br>")
            chunks.append(s)

    return "".join(chunks)


@dataclass
class UserStats:
    """归档中每用户的统计信息。"""

    user_id: int
    display_name: str
    global_name: str | None
    name: str
    discriminator: str
    message_count: int


@dataclass
class ArchiveBuildResult:
    """归档构建结果。"""

    mode: str  # 'html' | 'zip'
    filename: str
    data: bytes
    warnings: list[str]
    user_stats: list[UserStats]


def _build_html(
    *,
    archive_title: str,
    header_html: str,
    message_blocks: Iterable[str],
) -> str:
    """将标题、头部和消息块组装为完整的 HTML 文档。"""
    css = """
    :root { --bg: #313338; --panel: #2b2d31; --text: #dbdee1; --muted: #949ba4; --link: #00a8fc; }
    body { margin:0; background: var(--bg); color: var(--text); font-family: system-ui, -apple-system, Segoe UI, Roboto, Arial, sans-serif; }
    a { color: var(--link); text-decoration: none; }
    a:hover { text-decoration: underline; }
    .wrap { max-width: 1100px; margin: 0 auto; padding: 24px; }
    .header { background: var(--panel); border-radius: 10px; padding: 18px 20px; margin-bottom: 18px; }
    .header h1 { margin: 0 0 10px 0; font-size: 18px; }
    .header .meta { color: var(--muted); font-size: 13px; line-height: 1.5; white-space: pre-wrap; }

    .msg { display: flex; gap: 14px; padding: 10px 8px; border-radius: 8px; }
    .msg:hover { background: rgba(255,255,255,0.03); }
    .avatar { width: 40px; height: 40px; border-radius: 50%; flex: 0 0 auto; background: #1f2328; object-fit: cover; }
    .content { flex: 1 1 auto; min-width: 0; }
    .line1 { display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; }
    .author { color: #f2f3f5; font-weight: 700; }
    .ts { color: var(--muted); font-size: 12px; }
    .text { margin-top: 3px; font-size: 14px; line-height: 1.35; word-wrap: break-word; }

    .attachments { margin-top: 6px; display: flex; flex-direction: column; gap: 8px; }
    .img { max-width: 600px; border-radius: 6px; border: 1px solid rgba(255,255,255,0.08); }
    .file { color: var(--muted); font-size: 13px; }

    .embeds { margin-top: 8px; display: flex; flex-direction: column; gap: 8px; }
    .embed { max-width: 520px; background: rgba(0,0,0,0.22); border-left: 4px solid rgba(255,255,255,0.12); border-radius: 6px; padding: 10px 12px; }
    .embed-title { font-weight: 700; margin-bottom: 6px; }
    .embed-desc { font-size: 13px; line-height: 1.35; }
    .embed-fields { margin-top: 8px; display: flex; flex-direction: column; gap: 6px; }
    .embed-field .name { color: var(--muted); font-size: 12px; font-weight: 700; }
    .embed-field .value { font-size: 13px; line-height: 1.35; }
    .embed-image { margin-top: 8px; }
    .embed-image img { max-width: 100%; border-radius: 6px; border: 1px solid rgba(255,255,255,0.08); }
    .embed-footer { margin-top: 8px; color: var(--muted); font-size: 12px; }

    code.inline { background: rgba(0,0,0,0.35); padding: 2px 4px; border-radius: 4px; }
    pre.codeblock { background: rgba(0,0,0,0.35); padding: 10px; border-radius: 8px; overflow-x: auto; }
    blockquote { margin: 8px 0; padding: 8px 10px; border-left: 4px solid rgba(255,255,255,0.15); background: rgba(0,0,0,0.20); border-radius: 6px; }
    """

    body = "\n".join(message_blocks)
    return f"""<!doctype html>
<html lang='zh-CN'>
<head>
  <meta charset='utf-8'>
  <meta name='viewport' content='width=device-width, initial-scale=1'>
  <title>{html_escape.escape(archive_title)}</title>
  <style>{css}</style>
</head>
<body>
  <div class='wrap'>
    <div class='header'>
      {header_html}
    </div>
    <div class='messages'>
      {body}
    </div>
  </div>
</body>
</html>"""


async def build_archive(
    *,
    channel: discord.TextChannel,
    header_lines: list[str],
    guild_filesize_limit: int,
    media_budget_bytes: int,
    single_image_max_bytes: int,
    archive_title: str,
    require_history: bool = False,
) -> ArchiveBuildResult:
    """导出频道为 DCE 风格 HTML（优先单文件，超限则 ZIP）。

    仅保证：
    - Discord 图片附件离线可看（在 size 允许时）
    - 外链仅记录 URL
    - 非图片附件仅记录 URL
    """

    warnings: list[str] = []
    limit = max(1, int(guild_filesize_limit * 0.95))
    configured_media_budget = max(0, int(media_budget_bytes))
    # media_budget/single_image_max 为 0 时表示不限制，保持完整离线归档能力。
    media_budget = configured_media_budget
    single_image_max = max(0, int(single_image_max_bytes))
    offline_bytes_used = 0
    skipped_budget = 0
    skipped_oversize = 0

    messages: list[discord.Message] = []
    async for m in channel.history(limit=None, oldest_first=True):
        messages.append(m)

    # 缺少历史权限时 Discord 可能返回空列表，缺少消息内容权限则可能只有空壳。
    # 自动删除前宁可退回人工检查，也不能把只有模板的 HTML 当成有效记录。
    if require_history:
        if not messages:
            raise RuntimeError("未读取到工单历史，已停止定时关闭")
        for m in messages:
            if (
                not m.author.bot
                and m.type in (discord.MessageType.default, discord.MessageType.reply)
                and not (
                    m.content
                    or m.attachments
                    or m.embeds
                    or m.stickers
                    or m.poll
                    or getattr(m, "message_snapshots", None)
                )
            ):
                raise RuntimeError("存在无法读取内容的用户消息，已停止定时关闭")

    # 收集每用户消息计数
    user_msg_counts: dict[int, int] = {}
    user_objects: dict[int, discord.abc.User] = {}
    for m in messages:
        uid = getattr(m.author, "id", None)
        if uid is None:
            continue
        user_msg_counts[uid] = user_msg_counts.get(uid, 0) + 1
        user_objects.setdefault(uid, m.author)
    user_stats_list = [
        UserStats(
            user_id=uid,
            display_name=getattr(user_objects[uid], "display_name", str(user_objects[uid])),
            global_name=getattr(user_objects[uid], "global_name", None),
            name=getattr(user_objects[uid], "name", str(user_objects[uid])),
            discriminator=getattr(user_objects[uid], "discriminator", "0"),
            message_count=count,
        )
        for uid, count in sorted(user_msg_counts.items(), key=lambda x: x[1], reverse=True)
    ]

    # 下载图片附件（Discord attachment），用于离线保存
    images: list[tuple[str, str, bytes]] = []  # (key, mime, data)

    # 下载用户头像（用于离线保存，避免 CDN 过期导致裂图）
    avatars: list[tuple[str, str, bytes]] = []  # (key, mime, data)
    avatar_keys: set[str] = set()

    def guess_mime(filename: str, content_type: str | None) -> str:
        if content_type and content_type.startswith("image/"):
            return content_type
        fn = filename.lower()
        if fn.endswith(".png"):
            return "image/png"
        if fn.endswith(".jpg") or fn.endswith(".jpeg"):
            return "image/jpeg"
        if fn.endswith(".gif"):
            return "image/gif"
        if fn.endswith(".webp"):
            return "image/webp"
        return "application/octet-stream"

    def guess_avatar_mime(url: str) -> str:
        u = (url or "").lower()
        if ".png" in u:
            return "image/png"
        if ".jpg" in u or ".jpeg" in u:
            return "image/jpeg"
        if ".webp" in u:
            return "image/webp"
        if ".gif" in u:
            return "image/gif"
        return "image/png"

    async def download_avatar_for(author: discord.abc.User) -> None:
        nonlocal offline_bytes_used, skipped_budget

        try:
            url = getattr(getattr(author, "display_avatar", None), "url", None)
            author_id = getattr(author, "id", None)
            if not url or author_id is None:
                return
            key = f"av_{int(author_id)}"
            if key in avatar_keys:
                return
            avatar_keys.add(key)

            if media_budget > 0 and offline_bytes_used >= media_budget:
                skipped_budget += 1
                return

            data = await author.display_avatar.read()
            size = len(data)
            if media_budget > 0 and offline_bytes_used + size > media_budget:
                skipped_budget += 1
                return

            offline_bytes_used += size
            avatars.append((key, guess_avatar_mime(str(url)), data))
        except Exception:
            logger.debug("头像下载失败 (author_id=%s)，不影响归档主体", getattr(author, "id", "?"))
            return

    def _attachment_too_large_before_download(att: discord.Attachment) -> bool:
        size = int(getattr(att, "size", 0) or 0)
        return bool(single_image_max and size and size > single_image_max)

    def _attachment_exceeds_budget_before_download(att: discord.Attachment) -> bool:
        size = int(getattr(att, "size", 0) or 0)
        if media_budget > 0 and offline_bytes_used >= media_budget:
            return True
        return bool(media_budget > 0 and size and offline_bytes_used + size > media_budget)

    for m in messages:
        # 收集头像
        try:
            await download_avatar_for(m.author)
        except Exception:
            logger.debug("收集头像异常 (message=%s)", m.id)

        for att in m.attachments:
            if not is_image_attachment(att):
                continue
            if _attachment_too_large_before_download(att):
                skipped_oversize += 1
                continue
            if _attachment_exceeds_budget_before_download(att):
                skipped_budget += 1
                continue

            try:
                data = await att.read()
            except Exception:
                warnings.append(f"图片下载失败：{att.url}")
                continue

            data_size = len(data)
            if single_image_max and data_size > single_image_max:
                skipped_oversize += 1
                continue
            if media_budget > 0 and offline_bytes_used + data_size > media_budget:
                skipped_budget += 1
                continue

            key = f"{m.id}_{sanitize_filename(att.filename)}"
            images.append((key, guess_mime(att.filename, att.content_type), data))
            offline_bytes_used += data_size

    if skipped_oversize:
        warnings.append(f"{skipped_oversize} 个图片资源超过单张离线上限，已仅保留原始链接。")
    if skipped_budget:
        warnings.append(f"{skipped_budget} 个图片/头像资源超过离线保存预算，已仅保留 CDN/原始链接。")

    # -------- 构造消息块（两种模式共用：inline / assets） --------

    def render_embed_html(e: discord.Embed) -> str:
        color_value: int | None = None
        try:
            if e.color:
                color_value = int(e.color.value)
        except Exception:
            logger.debug("Embed color 解析失败")
            color_value = None

        border = f"#{color_value:06x}" if isinstance(color_value, int) else "rgba(255,255,255,0.12)"

        title = (getattr(e, "title", None) or "").strip()
        url = (getattr(e, "url", None) or "").strip()
        title_html = html_escape.escape(title)
        if url and title_html:
            safe_url = html_escape.escape(url, quote=True)
            title_html = f"<a href='{safe_url}' target='_blank' rel='noreferrer'>{title_html}</a>"

        desc = (getattr(e, "description", None) or "").strip()
        desc_html = render_discord_markdown(desc)

        field_blocks: list[str] = []
        for f in getattr(e, "fields", []) or []:
            n = html_escape.escape(str(getattr(f, "name", "")))
            v = render_discord_markdown(str(getattr(f, "value", "")))
            if not n and not v:
                continue
            field_blocks.append(
                f"<div class='embed-field'><div class='name'>{n}</div><div class='value'>{v}</div></div>"
            )
        fields_html = "" if not field_blocks else f"<div class='embed-fields'>{''.join(field_blocks)}</div>"

        image_url = ""
        thumb_url = ""
        try:
            image_url = (e.image.url or "") if getattr(e, "image", None) else ""
        except Exception:
            logger.debug("Embed image URL 提取失败")
            image_url = ""
        try:
            thumb_url = (e.thumbnail.url or "") if getattr(e, "thumbnail", None) else ""
        except Exception:
            logger.debug("Embed thumbnail URL 提取失败")
            thumb_url = ""

        media_url = image_url or thumb_url
        image_html = ""
        if media_url:
            safe_media_url = html_escape.escape(str(media_url), quote=True)
            image_html = f"<div class='embed-image'><img src='{safe_media_url}' /></div>"

        footer_parts: list[str] = []
        try:
            author_name = (e.author.name or "") if getattr(e, "author", None) else ""
            if author_name:
                footer_parts.append(str(author_name))
        except Exception:
            logger.debug("Embed author 提取失败")
        try:
            footer_text = (e.footer.text or "") if getattr(e, "footer", None) else ""
            if footer_text:
                footer_parts.append(str(footer_text))
        except Exception:
            logger.debug("Embed footer 提取失败")
        try:
            if getattr(e, "timestamp", None):
                footer_parts.append(fmt_dt(e.timestamp))
        except Exception:
            pass

        footer_html = ""
        if footer_parts:
            footer_html = f"<div class='embed-footer'>{html_escape.escape('｜'.join(footer_parts))}</div>"

        parts: list[str] = []
        if title_html:
            parts.append(f"<div class='embed-title'>{title_html}</div>")
        if desc_html:
            parts.append(f"<div class='embed-desc'>{desc_html}</div>")
        if fields_html:
            parts.append(fields_html)
        if image_html:
            parts.append(image_html)
        if footer_html:
            parts.append(footer_html)

        inner = "".join(parts) or "<div class='embed-desc'>(空 Embed)</div>"
        return f"<div class='embed' style='border-left-color: {border};'>{inner}</div>"

    def build_message_blocks(*, image_src: dict[str, str], avatar_src: dict[str, str]) -> list[str]:
        blocks: list[str] = []
        for m in messages:
            author = m.author
            author_id = getattr(author, "id", None)
            display_name = getattr(author, "display_name", str(author))
            name_text = f"{display_name}（{author_id}）" if author_id is not None else str(display_name)
            name = html_escape.escape(name_text)
            avatar_key = f"av_{int(author_id)}" if author_id is not None else None
            avatar = avatar_src.get(avatar_key) if avatar_key else None
            if not avatar:
                avatar = getattr(getattr(author, "display_avatar", None), "url", "")
            avatar_html = f"<img class='avatar' src='{avatar}' />" if avatar else "<div class='avatar'></div>"

            ts = m.created_at.strftime("%Y/%m/%d %H:%M")
            text = m.content or m.system_content or ""
            content_html = render_discord_markdown(text)

            embed_lines: list[str] = []
            for e in m.embeds:
                try:
                    embed_lines.append(render_embed_html(e))
                except Exception:
                    logger.debug("Embed 渲染失败 (message=%s)", m.id)
                    continue
            embeds_html = "" if not embed_lines else "<div class='embeds'>" + "".join(embed_lines) + "</div>"

            attach_lines: list[str] = []
            # 图片附件
            for att in m.attachments:
                if is_image_attachment(att):
                    key = f"{m.id}_{sanitize_filename(att.filename)}"
                    src = image_src.get(key) or html_escape.escape(att.url)
                    origin = html_escape.escape(att.url)
                    attach_lines.append(
                        (
                            "<div class='att'>"
                            f"<a href='{origin}' target='_blank' rel='noreferrer'><img class='img' src='{src}' /></a>"
                            f"<div class='file'>🔗 <a href='{origin}' target='_blank' rel='noreferrer'>原图链接</a></div>"
                            "</div>"
                        )
                    )
                else:
                    # 非图片仅记录 URL
                    url = html_escape.escape(att.url)
                    fn = html_escape.escape(att.filename)
                    attach_lines.append(f"<div class='file'>📎 <a href='{url}' target='_blank' rel='noreferrer'>{fn}</a></div>")

            attachments_html = "" if not attach_lines else "<div class='attachments'>" + "".join(attach_lines) + "</div>"

            blocks.append(
                """
<div class='msg'>
  {avatar_html}
  <div class='content'>
    <div class='line1'><span class='author'>{name}</span><span class='ts'>{ts}</span></div>
    <div class='text'>{content_html}</div>
    {embeds_html}
    {attachments_html}
  </div>
</div>
""".format(
                    avatar_html=avatar_html,
                    name=name,
                    ts=ts,
                    content_html=content_html,
                    embeds_html=embeds_html,
                    attachments_html=attachments_html,
                )
            )
        return blocks

    header_html = f"<h1>📌 {html_escape.escape(archive_title)}</h1>" + "<div class='meta'>" + html_escape.escape("\n".join(header_lines)) + "</div>"

    # --- CPU 密集段的线程池封装 -------------------------------------------
    # 归档流程原本在 event loop 主线程里跑几十秒的纯 CPU 操作（逐条消息 .format、
    # 全文 join、base64 编码、zip 压缩）。event loop 被占满期间心跳协程排不上队，
    # Discord 连续 60 秒收不到心跳就会发 INVALID_SESSION 掐断连接（表现为
    # "Can't keep up" / "has stopped responding to the gateway"）。
    # 下面几个 helper 都是纯同步 CPU 函数，必须通过 asyncio.to_thread 在工作线程执行。

    def _encode_inline_assets_sync(
        imgs: list[tuple[str, str, bytes]],
        avs: list[tuple[str, str, bytes]],
    ) -> tuple[dict[str, str], dict[str, str]]:
        """把图片/头像编码成 data URI（纯 CPU，只能在工作线程跑）。"""
        image_src = {key: _safe_bytes_to_data_url(mime, data) for key, mime, data in imgs}
        avatar_src = {key: _safe_bytes_to_data_url(mime, data) for key, mime, data in avs}
        return image_src, avatar_src

    def _render_html_sync(*, image_src: dict[str, str], avatar_src: dict[str, str]) -> str:
        """渲染完整 HTML 文档（纯 CPU，只能在工作线程跑）。"""
        return _build_html(
            archive_title=archive_title,
            header_html=header_html,
            message_blocks=build_message_blocks(image_src=image_src, avatar_src=avatar_src),
        )

    def _build_zip_sync(html_bytes: bytes) -> bytes:
        """打包 ZIP（纯 CPU 压缩，只能在工作线程跑）。"""
        mem = io.BytesIO()
        with zipfile.ZipFile(mem, mode="w", compression=zipfile.ZIP_DEFLATED) as z:
            z.writestr("index.html", html_bytes)
            for key, _, data in images:
                z.writestr(f"assets/{key}", data)
            for key, _, data in avatars:
                z.writestr(f"assets/avatars/{key}", data)
        return mem.getvalue()

    # 优先：单文件 HTML（base64 内嵌图片）。但 base64 会额外膨胀约 33%，
    # 如果明显超过上传限制，就跳过这一步，避免在小内存 VPS 上制造无意义峰值。
    estimated_inline_media_bytes = int(offline_bytes_used * 4 / 3) + 512 * (len(images) + len(avatars))
    if estimated_inline_media_bytes <= limit:
        image_src_inline, avatar_src_inline = await asyncio.to_thread(_encode_inline_assets_sync, images, avatars)

        html_inline = await asyncio.to_thread(
            _render_html_sync,
            image_src=image_src_inline,
            avatar_src=avatar_src_inline,
        )
        html_inline_bytes = html_inline.encode("utf-8")

        if len(html_inline_bytes) <= limit:
            return ArchiveBuildResult(mode="html", filename=f"archive-{channel.id}.html", data=html_inline_bytes, warnings=warnings, user_stats=user_stats_list)

        del html_inline, html_inline_bytes, image_src_inline, avatar_src_inline
    elif images or avatars:
        warnings.append("离线资源较多：已跳过单文件内嵌，改用 ZIP 或链接降级以降低内存峰值。")

    if offline_bytes_used > limit and (images or avatars):
        warnings.append("离线资源体积超过上传限制：已跳过 ZIP 打包，仅保留 CDN/原始链接。")
        html_urls = await asyncio.to_thread(_render_html_sync, image_src={}, avatar_src={})
        return ArchiveBuildResult(mode="html", filename=f"archive-{channel.id}-urls.html", data=html_urls.encode("utf-8"), warnings=warnings, user_stats=user_stats_list)

    # 超限：ZIP（index.html + assets）
    image_src_assets: dict[str, str] = {key: f"assets/{key}" for key, _, _ in images}
    avatar_src_assets: dict[str, str] = {key: f"assets/avatars/{key}" for key, _, _ in avatars}
    html_assets = await asyncio.to_thread(
        _render_html_sync,
        image_src=image_src_assets,
        avatar_src=avatar_src_assets,
    )

    zip_bytes = await asyncio.to_thread(_build_zip_sync, html_assets.encode("utf-8"))
    if len(zip_bytes) <= limit:
        return ArchiveBuildResult(mode="zip", filename=f"archive-{channel.id}.zip", data=zip_bytes, warnings=warnings, user_stats=user_stats_list)

    # 仍超限：降级（不内嵌、不打包图片，仅保留 URL）
    warnings.append("归档文件过大：已降级为仅记录图片 URL（未离线保存）。")
    html_urls = await asyncio.to_thread(_render_html_sync, image_src={}, avatar_src={})
    return ArchiveBuildResult(mode="html", filename=f"archive-{channel.id}-urls.html", data=html_urls.encode("utf-8"), warnings=warnings, user_stats=user_stats_list)
