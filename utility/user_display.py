"""把 user_id 渲染成「@提及(名字)」的公共工具。

为什么需要:Discord 网页端有时不把 `<@id>` 渲染成名字、只显示一串数字 ID,用户就
对应不上是谁。所以给普通用户看的文案一律在 mention 后面用括号再显式写一遍名字。

刻意拆成两个函数:
- `resolve_display_names` 必须异步(要查缓存 / 发 API),而且要**批量**解析 —— 一次
  交互里可能有好几个瓶子、好几个举报人,逐个解析会把同一个人的请求发好几遍;
- `user_label` 必须同步 —— 渲染函数(`discord.Embed` 构造、状态文案)全是同步的,
  塞个 await 进去就得把整条渲染链改成异步。

合成一个函数的话,每个渲染点都要自己写 `refs.get(uid) or f"<@{uid}>"` 兜底,
反而把同一个真相摊到十几个地方。所以公共层只暴露这两个,调用方先解析一次、再纯渲染。

名字解析顺序(能走缓存就绝不发请求):
1. `guild.get_member(id).display_name` —— **服务器昵称优先**,用户在服务器里认的就是这个
2. `client.get_user(id).display_name` —— bot 缓存里的全局显示名
3. `await client.fetch_user(id).display_name` —— 缓存里都没有才发一次 API(带超时)

第 3 步刻意只用 fetch_user(全局名)而不追 fetch_member(服务器昵称):那要多一次 API,
两个串行请求叠起来会顶穿交互的 3 秒响应限制,而这一层只是锦上添花。

解析不到(账号已注销 / bot 无缓存且 API 失败 / 超时)就不进结果,`user_label` 退化成
裸 mention —— 名字是锦上添花,绝不能因为解析失败让面板渲染不出来,更不能抛异常。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Mapping
from typing import Any, Optional

import discord

logger = logging.getLogger(__name__)

# 单次 fetch_user 的超时。详情页切换走 interaction.response.edit_message(没 defer),
# 有 3 秒响应限制 —— 名字解析绝不能把整个交互拖到 "This interaction failed"。
# 多个 fetch 是并发的,所以整体耗时上限也是这个值,不是累加。
_FETCH_TIMEOUT = 1.5


def user_label(
    user_id: str, names: Optional[Mapping[str, str]] = None
) -> str:
    """渲染成 `<@id>(名字)`;names 里没有这个人时退化成裸 mention。

    名字里的 markdown 字符一律转义 —— 昵称是用户自己填的,不能让它改掉卡片的排版。
    """
    mention = f"<@{user_id}>"
    name = (names or {}).get(user_id)
    if not name:
        return mention
    return f"{mention}({discord.utils.escape_markdown(name)})"


async def resolve_display_names(
    interaction: Any,
    user_ids: Iterable[Optional[str]],
) -> dict[str, str]:
    """批量解析 user_id -> 显示名;解析不到的 user_id 不进结果。

    interaction 用 Any 而不是 discord.Interaction:测试里的假交互 / 自定义上下文都可能是
    只有 client 与 guild 两个属性的轻量对象,这里只读这两个属性。client / guild 拿不到
    (DM 上下文没有 guild)时能查多少查多少,查不到就整体返回空表。绝不抛异常:调用方是
    渲染路径,抛了就等于面板打不开。
    """
    client = getattr(interaction, "client", None)
    guild = getattr(interaction, "guild", None)

    names: dict[str, str] = {}
    pending: list[str] = []
    seen: set[str] = set()

    for raw in user_ids:
        if not raw or raw in seen or not raw.isdigit():
            continue
        seen.add(raw)
        uid = int(raw)

        member = guild.get_member(uid) if guild is not None else None
        name = getattr(member, "display_name", None)
        if name:
            names[raw] = name
            continue

        cached = client.get_user(uid) if client is not None else None
        name = getattr(cached, "display_name", None)
        if name:
            names[raw] = name
            continue

        if client is not None:
            pending.append(raw)

    if not pending:
        return names

    async def _fetch(raw: str) -> tuple[str, Optional[str]]:
        try:
            user = await asyncio.wait_for(
                client.fetch_user(int(raw)), timeout=_FETCH_TIMEOUT
            )
        except Exception as e:
            # 超时 / NotFound / 网络失败一律降级成"没有名字",不往上抛。
            logger.debug(
                "用户名字解析失败 user=%s (%s: %s)", raw, type(e).__name__, e
            )
            return raw, None
        return raw, getattr(user, "display_name", None) or None

    for raw, name in await asyncio.gather(*(_fetch(r) for r in pending)):
        if name:
            names[raw] = name
    return names
