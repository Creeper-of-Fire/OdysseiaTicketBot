"""bottle panel + 所有 ephemeral views / modals。

设计:
- BottlePanelView:常驻,timeout=None,只放 1 个用户入口按钮 + 1 个 admin 配置提示按钮。
- BottleEntryView:用户点入口后 bot 发的 ephemeral 私人面板,所有操作从这里进。
- BottleListView(PaginatedView):「我发的」/「我捞的」列表,待办 + 已结束两级。
- BottleDetailView:列表里选中某个瓶子后的详情 + 该状态下可用的操作。
- DrawBottleView:盲抽结果(认领 / 再捞一个 / 举报)。
- 所有视图切换都在同一条 ephemeral 消息里靠 edit_message 完成,不发新消息、不刷屏。

视图切换铁律:新视图接管消息前必须先 stop() 旧视图。旧视图的 timeout 任务还在跑,
不 stop 的话它超时时会用旧按钮覆盖新内容(已确认 discord.py 2.7.1:
InteractionResponse.edit_message 只解除 message 同步映射,不会停掉旧 view 的
timeout task)。View.stop() 不可逆,所以每次切换都新建目标视图,不复用实例。

权限判定一律调 service 的 can_*,UI 不自己判断(唯一真相源)。按钮「是否显示」由
can_* 决定;「状态怎么措辞」是纯展示语义,归 UI。

所有 callback 内部调 service,失败不能静默,反馈分两条路径:
- 业务错误(BottleError 子类)→ 直接把 service 给的业务文案回给用户;
- 非预期异常 → logger.exception 记完整堆栈,用户只看到「内部错误 + 错误标识」,
  绝不回显 str(e)(会泄露 toml 路径之类的内部细节)。

公开面板(BottlePanelView)是所有用户共享的消息:它的按钮只能发新的 ephemeral
消息 / modal,绝不能 edit_message / edit_original_response —— 那会把公共面板改成
某个人的私人内容。私人面板(BottleEntryView 起)才走 _take_over 接管当前消息,
两条路径不要混。

DM 里的「↩️ 回复」按钮用 ui.DynamicItem:注册的是正则模板而不是视图实例,所以
bot 重启后历史私信里的按钮仍然可用,也不会每发一条 DM 就在 ViewStore 里堆一个
视图实例。模板在 BottlePanelView 构造时注册一次(cog_load 唯一会构造它的地方),
不需要动 cog。

DM 上下文(interaction.guild_id is None)一律不传 ephemeral:discord.py 2.7.1 的
InteractionResponse.defer / send_message 只把 ephemeral 翻成 flags=64 原样发给
Discord,自己不做 DM 特判;DM 里本来就只有两个人,ephemeral 没有任何语义。
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Optional

import discord
from discord import ui

from utility.paginated_view import PaginatedView
from utility.user_display import resolve_display_names, user_label

from .bottle_config import MAX_DAYS, BottleConfigError
from .models import Bottle
from .service import BottleDataCorrupted, BottleError

if TYPE_CHECKING:
    from .BottleSystemCog import BottleSystemCog

logger = logging.getLogger(__name__)

# 每页放几个瓶子(产品所有者确认:每页 5 个 + 一个下拉框选中,
# 比「每页一个瓶子详情靠翻页切换」好管理)
_ITEMS_PER_PAGE = 5

# 私人面板 / 列表 / 详情 / 打捞视图的超时(秒)
_PANEL_TIMEOUT = 300.0

# 通知成功 / 失败给操作者看的话。通知失败绝不能回滚已经成功的业务操作,
# 也不当内部错误处理 —— 用户只需要知道「已记录但没通知上」。
_DM_NOTIFIED_TEXT = "✅ 已记录,已私信通知对方。"
_DM_FAILED_TEXT = (
    "✅ 已记录,但没能私信通知对方(对方可能关闭了私信)。"
    "你可以到服务器上主动联系。"
)

# 不发 DM 的操作(撤回 / 放弃)成功后的反馈
_DONE_TEXT = {
    "withdraw": "✅ 已撤回,瓶子不再接受认领。",
    "abandon": "✅ 已放弃,瓶子回到海里。",
}

# 公开面板(persistent view)的按钮 custom_id。persistent view 注册在 ViewStore 的
# None 索引下,custom_id 必须全局唯一,不能和私人面板(BottleEntryView)的撞。
_PUBLIC_PUBLISH_ID = "bottle:public_publish"
_PUBLIC_DRAW_ID = "bottle:public_draw"

# DM 回复按钮的 custom_id 模板。bottle_id 是 uuid4 的 36 字符形式,guild_id /
# peer_id 是 snowflake(最长 20 位),最坏长度 15+20+1+36+1+20 = 93 < 100
# (Discord custom_id 上限)。ViewStore.dispatch_dynamic_items 用 pattern.fullmatch
# 匹配整串,所以模板不会误吃 bottle:open_panel / act:complete 之类的其它 id。
_DM_REPLY_TEMPLATE = (
    r"bottle:dm_reply:(?P<guild_id>\d{1,20}):"
    r"(?P<bottle_id>[0-9a-fA-F-]{36}):(?P<peer_id>\d{1,20})"
)

# 终结态视图里「返回主界面」按钮的 custom_id。这些视图都是 ephemeral 非 persistent
# 的,custom_id 只需在同一条消息的组件里唯一。
_BACK_TO_ENTRY_ID = "bottle:back_to_entry"

# 私人面板「一键激活沉睡瓶子」按钮的 custom_id。
_REVIVE_DORMANT_ID = "bottle:revive_dormant"

# DM 回复按钮点击时按名字取 cog(interaction.client 是 bot,get_cog 来自
# commands.Bot)。用 get_cog 而不是模块级引用:cog 被 reload 后拿到的仍是当前实例。
_COG_NAME = "BottleSystemCog"


# ============= 工具函数 =============

def _format_dt(dt: Optional[datetime]) -> str:
    """渲染成 Discord 动态时间戳:绝对时间 + 相对时间。

    客户端按用户自己的时区显示,服务端容器 TZ 不参与——裸 strftime 的 UTC 会在
    UTC+8 用户那里差 8 小时。要求 dt 是 tz-aware(契约:所有时间字段是 tz-aware UTC)。
    """
    if dt is None:
        return "—"
    return f"{discord.utils.format_dt(dt, style='f')}({discord.utils.format_dt(dt, style='R')})"


def _rel_dt(dt: Optional[datetime]) -> str:
    """只渲染相对时间(列表 / 详情里的「N 天前」)。"""
    if dt is None:
        return "—"
    return discord.utils.format_dt(dt, style="R")


def new_error_id() -> str:
    """非预期异常的短标识,用户报障时用它对日志。"""
    return uuid.uuid4().hex[:8]


def internal_error_text(err_id: str) -> str:
    """非预期异常给用户看的统一文案——只带错误标识,不带任何内部细节。"""
    return f"❌ 内部错误,已记录到日志(错误标识 {err_id})。"


def error_feedback(exc: Exception, context: str) -> str:
    """把异常翻译成给用户看的反馈文案(调用方直接 send / 塞进 embed)。

    - 业务错误(BottleError 子类)→ service 给的业务文案,用户看得懂也用得上;
    - BottleDataCorrupted → 虽然是 BottleError 子类,但消息里是数据文件路径 /
      解析细节这类内部信息,按内部错误处理;
    - 其余非预期异常 → logger.exception 记完整堆栈,用户只拿到错误标识。
    """
    if isinstance(exc, BottleError) and not isinstance(exc, BottleDataCorrupted):
        return f"❌ {exc}"
    err_id = new_error_id()
    logger.exception("%s err_id=%s", context, err_id, exc_info=exc)
    return internal_error_text(err_id)


async def _disable_and_edit_on_timeout(
    view: ui.View, message: Optional[discord.Message], label: str
) -> None:
    """超时后禁用所有按钮并尝试编辑消息。

    不做这一步的话按钮看着可点、点了只得到 "This interaction failed"。
    消息已被删除时记 debug,不留静默 pass。
    """
    for child in view.children:
        child.disabled = True
    if message is None:
        return
    try:
        await message.edit(view=view)
    except discord.NotFound:
        logger.debug("%s 超时:消息已被删除,跳过编辑", label)
    except discord.HTTPException:
        logger.debug("%s 超时:消息编辑失败", label, exc_info=True)


async def _report(interaction: discord.Interaction, text: str) -> None:
    """给用户回一句反馈,不管这个 interaction 已经响应到哪一步。"""
    try:
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)
    except discord.HTTPException:
        logger.warning("反馈发送失败: %s", text, exc_info=True)


async def _take_over(
    interaction: discord.Interaction,
    new_view: ui.View,
    embeds: list[discord.Embed],
) -> None:
    """让 new_view 接管 interaction 所在的那条消息(同一条消息,不新发)。

    调用方必须已经 stop() 掉旧视图——见模块 docstring 的视图切换铁律。
    """
    new_view.message = interaction.message  # type: ignore[attr-defined]
    if interaction.response.is_done():
        await interaction.edit_original_response(embeds=embeds, view=new_view)
    else:
        await interaction.response.edit_message(embeds=embeds, view=new_view)


async def _send_dm(
    interaction: discord.Interaction,
    target_user_id: str,
    text: str,
    *,
    view: ui.View | None = None,
) -> bool:
    """给目标用户发 DM;成功返回 True,任何失败都返回 False(绝不抛)。

    通知失败不能影响已经成功的业务操作,也不能当内部错误处理 —— 用户只需要
    知道「已记录但没通知上」。discord.Forbidden / discord.NotFound 都是
    discord.HTTPException 子类,「对方关私信」「对方退服」都走同一条降级路径。

    view 用来挂 DM 里的常驻回复按钮。view 为 None 时刻意不传这个参数,而不是传
    None —— Messageable.send 的 view 默认值是 MISSING,传 None 会把空组件塞进
    消息 payload。
    """
    try:
        target = await interaction.client.fetch_user(int(target_user_id))
        if view is None:
            await target.send(text)
        else:
            await target.send(text, view=view)
    except (ValueError, discord.HTTPException) as e:
        logger.info(
            "漂流瓶 DM 发送失败 target=%s (%s: %s)",
            target_user_id, type(e).__name__, e,
        )
        return False
    except Exception:
        logger.exception("漂流瓶 DM 发送时出现非预期异常 target=%s", target_user_id)
        return False
    return True


async def _ban_guard(
    cog: "BottleSystemCog", guild_id: int, user_id: str
) -> str | None:
    """功能禁言统一拦截:被禁言则返回提示文案,否则 None。

    **唯一放行入口**是公开面板的「⚙️ 规则与管理」—— 被禁言的人要能只读看到
    自己为什么被禁、什么时候解封、怎么申诉。

    配置本身不可用时返回 None:那属于「配置缺失」错误,由后续流程统一报错,
    这里不冒充禁言。
    """
    try:
        svc = cog.service_for(guild_id)
    except BottleConfigError:
        return None
    ban = await svc.get_ban(user_id)
    if ban is None:
        return None
    return (
        "🚫 **你已被漂流瓶功能暂时拉黑**\n"
        f"解除时间:{_format_dt(ban.until)}\n"
        f"原因:{ban.reason}\n"
        "如有异议,请通过本服务器既有的投诉渠道申诉。"
    )


async def _record_dm(cog: "BottleSystemCog", guild_id: int, sender_id: str) -> None:
    """记一次私信(只计数)+ 触发 dm_spike 时推异常告警。失败只记日志。"""
    try:
        anomalies = await cog.service_for(guild_id).record_dm(sender_id)
    except Exception:
        logger.exception("记录漂流瓶私信计数失败 guild=%s", guild_id)
        return
    if anomalies:
        await cog.notify_anomalies(guild_id, anomalies)


async def _send_dm_with_notice(
    interaction: discord.Interaction,
    cog: "BottleSystemCog",
    guild_id: int,
    target_user_id: str,
    text: str,
    *,
    view: ui.View | None = None,
) -> bool:
    """发 DM 并在末尾附上 toml 里的中性安全提示;成功才记一次私信计数。

    提示文案刻意中性:bot 只提醒「遇到骚扰请走既有投诉渠道」,不替服务器编版规。
    """
    try:
        notice = (cog.service_for(guild_id).config.dm_safety_notice or "").strip()
    except BottleConfigError:
        notice = ""
    if notice:
        text = f"{text}\n\n———\n{notice}"
    ok = await _send_dm(interaction, target_user_id, text, view=view)
    if ok:
        await _record_dm(cog, guild_id, str(interaction.user.id))
    return ok


def _peer_ids(mode: str, bottles: Iterable[Bottle]) -> list[str]:
    """某个视角下真正会显示出来的「别人」——只解析这些,不给不需要的人发 API 请求。

    released(我发的):对方是认领者;claimed(我捞的):对方是许愿者。
    """
    if mode == "released":
        return [b.claimer_id for b in bottles if b.claimer_id]
    return [b.author_id for b in bottles]


def _ephemeral_kwargs(interaction: discord.Interaction) -> dict[str, bool]:
    """给 send_message / followup.send 用的 ephemeral 参数。

    DM 上下文(interaction.guild_id is None)不传 ephemeral:discord.py 2.7.1 不做
    DM 特判,ephemeral 只会翻成 flags=64 原样发给 Discord,而 DM 里本来就只有两个
    人,这个标志没有任何语义(见模块 docstring)。
    """
    return {} if interaction.guild_id is None else {"ephemeral": True}


def _dm_reply_view(guild_id: int, bottle_id: str, peer_id: int) -> ui.View:
    """DM 里的常驻回复按钮视图。

    timeout=None + 纯 DynamicItem:ViewStore.add_view 遇到纯动态视图时既不写
    _views 也不写 _synced_message_views,所以每条 DM 都不会在内存里留一个视图实例;
    按钮的派发完全靠 bot.add_dynamic_items 注册的正则模板。
    """
    view = ui.View(timeout=None)
    view.add_item(BottleDMReplyButton(guild_id, bottle_id, peer_id))
    return view


def _dm_text(action: str, bottle: Bottle, actor: discord.abc.User) -> str:
    """三条 A 类 DM 的正文(拼装风格同 MessageModal:开头说明来源 + 结尾署名)。"""
    who = f"{actor.mention}({actor.display_name})"
    head = {
        "submit": f"💌 你在漂流瓶里许的愿「{bottle.title}」被 {who} 标记为做完了。",
        "reject": f"💌 你认领的心愿「{bottle.title}」被 {who} 打回了。",
        "complete": f"💌 你认领的心愿「{bottle.title}」已被 {who} 确认完成。",
    }[action]
    return f"{head}\n\n到服务器里打开漂流瓶面板就能处理。\n\n—— 来自漂流瓶"


def _released_status(
    bottle: Bottle, pool: str, names: Optional[Mapping[str, str]] = None
) -> tuple[str, str]:
    """许愿者视角的 (短标签, 详情文案)。纯展示语义,权限判定一律走 can_*。"""
    if pool == "available":
        return "🌊 海里", "还没人捞"
    if pool == "claimed":
        who = user_label(bottle.claimer_id, names) if bottle.claimer_id else "某人"
        if bottle.submitted_at is not None:
            return "⏳ 待确认", f"{who} 说做完了 · {_rel_dt(bottle.submitted_at)}"
        return "🤝 认领中", f"被 {who} 认领 · {_rel_dt(bottle.claimed_at)}"
    if pool == "completed":
        return "✅ 已完成", "已完成"
    if pool == "dormant":
        # 必须显式分支:落到下面的 withdrawn_at 判断会显示「🗑️ 已过期 / 管理员已过期」,
        # 那是撒谎 —— 瓶子没被管理员动过,只是在海里超期了。
        return "💤 沉睡", f"海里超期沉睡了 · {_rel_dt(bottle.dormant_at)}"
    if bottle.withdrawn_at is not None:
        return "🗑️ 已撤回", "你已撤回"
    if bottle.removed_by_report_at is not None:
        # 社区举报自动下架是第三种来源,不能误报成「管理员已过期」。
        return "🚩 已下架", f"被社区举报下架 · {_rel_dt(bottle.removed_by_report_at)}"
    return "🗑️ 已过期", "管理员已过期"


def _claimed_status(
    bottle: Bottle,
    pool: str,
    user_id: str,
    names: Optional[Mapping[str, str]] = None,
) -> tuple[str, str]:
    """认领者视角的 (短标签, 详情文案)。纯展示语义,权限判定一律走 can_*。

    「曾认领」只在瓶子尘埃落定后出现(completed / dormant / expired 池),措辞刻意不猜
    「超时回海」还是「你放弃了」—— 契约里没有字段记录原因,猜就是编造真相。

    「我认领中」也带许愿者:捞到手里的瓶子必须随时看得到是谁许的愿,否则只能靠
    mention 渲染,网页端抽风时用户就对不上人了。
    """
    who = user_label(bottle.author_id, names)
    if pool == "claimed":
        if bottle.submitted_at is not None:
            return "⏳ 待确认", f"已提交,等 {who} 确认"
        return "🤝 我认领中", f"许愿者 {who} · 我认领中 · {_rel_dt(bottle.claimed_at)}"
    if pool == "completed" and bottle.claimer_id == user_id:
        return "✅ 已完成", f"{who} 已确认"
    return "🕓 曾认领", "已经不在你手上了"


def _draw_embed(
    bottle: Bottle, drawable: int, names: Optional[Mapping[str, str]] = None
) -> discord.Embed:
    """打捞结果 embed(首次打捞与「再捞一个」共用)。

    drawable 是「你还能捞到几个」,即 service.draw_bottle() 的 DrawResult.drawable ——
    不是全池 available 计数。后者含自己的瓶子、也含本轮已经看过的、还含你自己举报
    过的,数出来的数字用户实际捞不到,等于撒谎。口径的唯一真相源在 service,
    调用方把 service 的结论传进来,UI 不碰池子。
    """
    embed = discord.Embed(
        title=f"🎣 捡到一个瓶子: {bottle.title}",
        description=bottle.content,
        color=discord.Color.blue(),
    )
    embed.add_field(name="发布者", value=user_label(bottle.author_id, names), inline=True)
    embed.add_field(
        name="认领时限", value=f"{bottle.claim_deadline_days} 天", inline=True,
    )
    embed.add_field(
        name="还能捞到", value=f"海里还有 {drawable} 个别人的瓶子", inline=True,
    )
    embed.set_footer(text=f"ID: {bottle.id}")
    return embed


# ============= 可复用按钮 =============

class BottleDMReplyButton(ui.DynamicItem[ui.Button], template=_DM_REPLY_TEMPLATE):
    """漂流瓶私信里的常驻「↩️ 回复」按钮。

    custom_id 自带 guild_id / bottle_id / peer_id,点击时 discord.py 用模板
    fullmatch 命中 → View.from_message 重建视图 → from_custom_id → callback。
    所以 bot 重启后历史私信里的按钮照样能用,也不需要为每条 DM 注册视图实例。

    from_custom_id 刻意只做字符串解析:它抛异常会被 discord.py 的
    _log.exception 静默吞掉,用户只看到 "This interaction failed",没法 fail-loud。
    业务校验一律放 callback。

    3 秒响应限制覆盖 from_custom_id + interaction_check + callback 全程,所以
    callback 里只做同步校验(本地读盘 + 内存查找),不发任何网络请求,校验通过
    立刻 send_modal。
    """

    def __init__(self, guild_id: int, bottle_id: str, peer_id: int):
        super().__init__(
            ui.Button(
                label="↩️ 回复",
                style=discord.ButtonStyle.primary,
                custom_id=f"bottle:dm_reply:{guild_id}:{bottle_id}:{peer_id}",
            )
        )
        self.guild_id = guild_id
        self.bottle_id = bottle_id
        self.peer_id = peer_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: ui.Item,
        match: re.Match[str],
    ) -> "BottleDMReplyButton":
        """只解析 custom_id 里的三个字段,不做任何业务校验(理由见类 docstring)。"""
        return cls(int(match["guild_id"]), match["bottle_id"], int(match["peer_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        # 下面每一档校验都要给用户看得懂的提示:callback 抛异常同样会被 discord.py
        # 的 _log.exception 吞掉,静默返回就等于用户只看到 "This interaction failed"。
        if self.peer_id == interaction.user.id:
            await interaction.response.send_message(
                "❌ 不能给自己发私信。", **_ephemeral_kwargs(interaction),
            )
            return

        cog = interaction.client.get_cog(_COG_NAME)  # type: ignore[attr-defined]
        if cog is None:
            logger.warning("漂流瓶 DM 回复按钮点击时找不到 cog %s", _COG_NAME)
            await interaction.response.send_message(
                "❌ 漂流瓶功能当前不可用,请稍后再试。", **_ephemeral_kwargs(interaction),
            )
            return

        try:
            svc = cog.service_for(self.guild_id)
        except BottleConfigError:
            await interaction.response.send_message(
                "❌ 该服务器的漂流瓶配置已不可用,请到服务器里打开漂流瓶面板。",
                **_ephemeral_kwargs(interaction),
            )
            return

        ban_text = await _ban_guard(cog, self.guild_id, str(interaction.user.id))
        if ban_text:
            await interaction.response.send_message(
                ban_text, **_ephemeral_kwargs(interaction),
            )
            return

        if svc.find_bottle(self.bottle_id) is None:
            await interaction.response.send_message(
                "❌ 这个瓶子已经不在了,这个回复按钮失效了。",
                **_ephemeral_kwargs(interaction),
            )
            return

        await interaction.response.send_modal(
            MessageModal(
                cog=cog,
                target_user_id=str(self.peer_id),
                guild_id=self.guild_id,
                bottle_id=self.bottle_id,
            )
        )


class _BackToEntryButton(ui.Button):
    """终结态视图里的「◀ 返回主界面」。

    刻意用 Button 子类覆盖 callback 而不是 add_view:这些视图是 ephemeral 的非
    persistent 视图,靠 send_message / edit_message 时的 store_view 注册到
    message_id 索引。已确认 discord.py 2.7.1 的 View._scheduled_task 直接
    await item.callback(interaction),且 Item.callback 明确标注可被子类覆盖。
    """

    def __init__(self, cog: "BottleSystemCog", guild_id: int, user_id: str):
        super().__init__(
            label="◀ 返回主界面",
            style=discord.ButtonStyle.secondary,
            custom_id=_BACK_TO_ENTRY_ID,
        )
        self._cog = cog
        self._guild_id = guild_id
        self._user_id = user_id

    async def callback(self, interaction: discord.Interaction) -> None:
        # 视图切换铁律:新视图接管消息前必须先 stop() 旧视图;stop() 不可逆,
        # 所以每次都新建 BottleEntryView,不复用实例。
        view = self.view
        if view is not None:
            view.stop()
        panel = BottleEntryView(self._cog, self._guild_id, self._user_id)
        try:
            await panel.show(interaction)
        except Exception as e:
            await _report(
                interaction,
                error_feedback(e, f"返回漂流瓶主界面失败 guild={self._guild_id}"),
            )


class _ReviveDormantButton(ui.Button):
    """私人面板里的「💤 激活沉睡的瓶子(N)」。

    只有 count_dormant > 0 时才被 add_item,所以用动态 add_item 而不是 @ui.button
    装饰器 —— 装饰器是类属性,构造期就固定了,做不到「按数据决定有没有这个按钮」。
    """

    def __init__(self, panel: "BottleEntryView", count: int):
        super().__init__(
            label=f"💤 激活沉睡的瓶子({count} 个)",
            style=discord.ButtonStyle.success,
            custom_id=_REVIVE_DORMANT_ID,
        )
        self._panel = panel

    async def callback(self, interaction: discord.Interaction) -> None:
        panel = self._panel
        await interaction.response.defer()
        try:
            result = await panel.cog.service_for(panel.guild_id).revive_all(
                author_id=panel.user_id,
            )
        except Exception as e:
            await _report(
                interaction,
                error_feedback(e, f"激活沉睡瓶子失败 guild={panel.guild_id}"),
            )
            return

        # 面板本身没有换视图(还是同一个实例),所以不需要 stop();_rebuild 会先摘掉
        # 旧的激活按钮再按新数量重装,不会堆出重复按钮。
        try:
            await panel.show(interaction)
        except Exception as e:
            await _report(
                interaction,
                error_feedback(e, f"激活沉睡瓶子后刷新面板失败 guild={panel.guild_id}"),
            )
            return
        if result.remaining_dormant:
            await _report(
                interaction,
                f"✅ 已把 {result.revived} 个沉睡的瓶子重新扔回海里;"
                f"还有 {result.remaining_dormant} 个因为在海数量已达上限暂时留在海底。",
            )
        else:
            await _report(
                interaction, f"✅ 已把 {result.revived} 个沉睡的瓶子重新扔回海里。",
            )


def _add_back_button(
    view: ui.View, cog: "BottleSystemCog", guild_id: int, user_id: str
) -> None:
    """给终结态视图补一个仍然可用的「◀ 返回主界面」。

    必须在 _disable() 置灰之后调用 —— _disable() 遍历的是当前 children,先加就会
    被一起置灰。幂等:同一个视图里已经有一个就不再加(redraw 之后又终结的路径会
    走到两次)。
    """
    if any(isinstance(c, _BackToEntryButton) for c in view.children):
        return
    view.add_item(_BackToEntryButton(cog, guild_id, user_id))


# ============= 常驻 Panel View =============

class BottlePanelView(ui.View):
    """常驻 panel 视图(timeout=None)。

    4 个按钮:
    - 🌊 我的漂流瓶:所有用户入口,点开一条 ephemeral 私人面板
    - 📮 扔一个:直接弹发布 modal
    - 🎣 捞一个:直接捞一个瓶子,结果发成新的 ephemeral 消息
    - ⚙️ 配置:给 admin 的 toml 命令提示

    公开面板是所有人共享的消息,「扔一个 / 捞一个」只能发新的 ephemeral 消息或
    modal,绝不能 edit_message / edit_original_response(见模块 docstring)。
    """

    def __init__(self, cog: "BottleSystemCog"):
        super().__init__(timeout=None)
        self.cog = cog
        # DM 回复按钮的 DynamicItem 模板只需要注册一次,而 cog_load 里唯一会构造
        # 本视图的地方就在这,所以注册搭在构造上,不需要动 cog。
        # 注册失败只让历史 DM 里的回复按钮失效,不能连累整个漂流瓶 cog 起不来。
        try:
            cog.bot.add_dynamic_items(BottleDMReplyButton)
        except Exception:
            logger.exception("漂流瓶 DM 回复按钮模板注册失败,历史私信里的回复按钮将失效")

    @ui.button(
        label="🌊 我的漂流瓶",
        style=discord.ButtonStyle.primary,
        custom_id="bottle:open_panel",
    )
    async def open_panel_button(self, interaction: discord.Interaction, _: ui.Button):
        await send_private_panel(interaction, self.cog, interaction.guild_id)

    @ui.button(
        label="📮 扔一个",
        style=discord.ButtonStyle.success,
        custom_id=_PUBLIC_PUBLISH_ID,
    )
    async def public_publish_button(self, interaction: discord.Interaction, _: ui.Button):
        """公开面板的「扔一个」:弹 modal,不碰公共面板消息本身。"""
        if interaction.guild_id is None:
            await interaction.response.send_message("❌ 只能在服务器中使用。", ephemeral=True)
            return
        ban_text = await _ban_guard(
            self.cog, interaction.guild_id, str(interaction.user.id)
        )
        if ban_text:
            await interaction.response.send_message(ban_text, ephemeral=True)
            return
        try:
            modal = PublishModal(self.cog, interaction.guild_id)
        except BottleConfigError:
            await interaction.response.send_message(
                "❌ 本服务器漂流瓶未配置或配置非法,"
                "请管理员在「漂流瓶管理」命令组下运行「上传配置」。",
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(modal)

    @ui.button(
        label="🎣 捞一个",
        style=discord.ButtonStyle.primary,
        custom_id=_PUBLIC_DRAW_ID,
    )
    async def public_draw_button(self, interaction: discord.Interaction, _: ui.Button):
        """公开面板的「捞一个」:结果只能发新的 ephemeral 消息。

        硬约束:绝不能 edit_message / edit_original_response —— 公开面板是所有人
        共享的消息,改它等于把公共面板换成某个人的私人内容。所以这里 defer 之后
        一律走 followup.send,和 BottleEntryView.draw_button 的 _take_over 路径
        刻意不混。
        """
        if interaction.guild_id is None:
            await interaction.response.send_message("❌ 只能在服务器中使用。", ephemeral=True)
            return
        guild_id = interaction.guild_id
        user_id = str(interaction.user.id)

        await interaction.response.defer(ephemeral=True)
        ban_text = await _ban_guard(self.cog, guild_id, user_id)
        if ban_text:
            await interaction.followup.send(ban_text, ephemeral=True)
            return
        try:
            svc = self.cog.service_for(guild_id)
            result = await svc.draw_bottle(user_id=user_id)
        except Exception as e:
            await interaction.followup.send(
                error_feedback(e, f"公开面板打捞失败 guild={guild_id}"), ephemeral=True,
            )
            return

        if result.bottle is None:
            await interaction.followup.send("🌊 海里目前没有瓶子。", ephemeral=True)
            return

        view = DrawBottleView(self.cog, guild_id, result.bottle.id)
        names = await resolve_display_names(interaction, [result.bottle.author_id])
        # 存 message 引用:DrawBottleView.on_timeout 要靠它把按钮置灰
        view.message = await interaction.followup.send(
            embed=_draw_embed(result.bottle, result.drawable, names),
            view=view, ephemeral=True,
        )

    @ui.button(
        label="⚙️ 规则与管理",
        style=discord.ButtonStyle.secondary,
        custom_id="bottle:config_help",
    )
    async def config_help_button(self, interaction: discord.Interaction, _: ui.Button):
        """打开「⚙️ 规则与管理」面板(所有人可进,内容按权限分层)。

        custom_id 刻意保持 bottle:config_help 不变 —— 已经发出去的旧公开面板
        仍然能被正确派发,不需要重新发面板。

        这是**唯一**对被禁言用户放行的入口:他可以只读看到自己的禁言原因、
        到期时间与申诉指引。

        公开面板是所有人共享的消息,所以必须先 defer(ephemeral=True) 再编辑
        「本次交互的原始响应」—— 绝不能 edit_message 改公共面板本身。
        """
        if interaction.guild_id is None:
            await interaction.response.send_message("❌ 只能在服务器中使用。", ephemeral=True)
            return
        try:
            self.cog.service_for(interaction.guild_id)
        except BottleConfigError:
            await interaction.response.send_message(
                "❌ 本服务器漂流瓶未配置或配置非法,"
                "请管理员在「漂流瓶管理」命令组下运行「上传配置」。",
                ephemeral=True,
            )
            return

        # 公开面板是所有人共享的消息:必须 defer(ephemeral=True, thinking=True)
        # 再用 followup.send 发一条全新的 ephemeral 消息(同 send_private_panel)。
        # 绝不能 defer(thinking=False) + edit_original_response —— 那会把公共面板
        # 覆写成点击者的私人规则面板。
        from .governance_panel import BottleGovernanceView

        await interaction.response.defer(ephemeral=True, thinking=True)
        view = BottleGovernanceView(
            self.cog, interaction.guild_id, str(interaction.user.id)
        )
        try:
            await view.send(interaction)
        except Exception as e:
            await interaction.followup.send(
                error_feedback(e, f"打开规则面板失败 guild={interaction.guild_id}"),
                ephemeral=True,
            )


async def send_private_panel(
    interaction: discord.Interaction, cog: "BottleSystemCog", guild_id: Optional[int]
) -> None:
    """在一条 ephemeral 消息里打开私人面板(常驻面板按钮 / slash 命令共用入口)。

    cog 层的 slash 命令直接调它即可,不需要自己再做配置校验。
    """
    if guild_id is None:
        await interaction.response.send_message("❌ 只能在服务器中使用。", ephemeral=True)
        return
    try:
        cog.service_for(guild_id)
    except BottleConfigError:
        await interaction.response.send_message(
            "❌ 本服务器漂流瓶未配置或配置非法,"
            "请管理员在「漂流瓶管理」命令组下运行「上传配置」。",
            ephemeral=True,
        )
        return

    # /漂流瓶 面板 与公开面板「🌊 我的漂流瓶」共用这一个入口,禁言拦截也只写一次。
    ban_text = await _ban_guard(cog, guild_id, str(interaction.user.id))
    if ban_text:
        await interaction.response.send_message(ban_text, ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    view = BottleEntryView(cog, guild_id, str(interaction.user.id))
    try:
        await view.send(interaction)
    except Exception as e:
        await interaction.followup.send(
            error_feedback(e, f"打开漂流瓶面板失败 guild={guild_id}"), ephemeral=True,
        )


# ============= 私人面板(入口视图) =============

class BottleEntryView(ui.View):
    """ephemeral 私人面板:所有用户操作的入口。

    扔一个 / 捞一个 / 我发的 / 我捞的 都在这里;后两个切到列表视图,
    切换靠 edit_message 在同一条消息里完成。

    构造签名对齐 cog 的契约 `BottleEntryView(cog, guild_id)`:cog 的「漂流瓶」
    slash 命令只传这两个参数,并用 `send_message(view=view)` 只发组件(不带
    embed)。那种路径下 user_id 在首次交互时才从 interaction 补齐,初始消息只有
    按钮、没有计数;常驻面板按钮走 send_private_panel,带 embed + 计数。
    """

    def __init__(
        self,
        cog: "BottleSystemCog",
        guild_id: int,
        user_id: Optional[str] = None,
    ):
        super().__init__(timeout=_PANEL_TIMEOUT)
        self.cog = cog
        self.guild_id = guild_id
        self.user_id = user_id
        self.embed: Optional[discord.Embed] = None
        self.message: Optional[discord.Message] = None
        self._revive_button: Optional[_ReviveDormantButton] = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """补齐 user_id / message 引用(cog 只传 (cog, guild_id) 时用得到)+ 禁言拦截。"""
        if self.user_id is None:
            self.user_id = str(interaction.user.id)
        if self.message is None:
            self.message = interaction.message
        ban_text = await _ban_guard(self.cog, self.guild_id, str(interaction.user.id))
        if ban_text:
            await _report(interaction, ban_text)
            return False
        return True

    def _set_revive_button(self, dormant: int) -> None:
        """按 dormant 数量装卸「激活沉睡瓶子」按钮。

        先 remove 再 add:_rebuild 每次进出面板都会重跑,直接 add 会堆出重复按钮。
        数量为 0 时按钮干脆不存在 —— 没法激活的东西不给入口。
        """
        if self._revive_button is not None:
            self.remove_item(self._revive_button)
            self._revive_button = None
        if dormant <= 0:
            return
        self._revive_button = _ReviveDormantButton(self, dormant)
        self.add_item(self._revive_button)

    async def _rebuild(self) -> None:
        """重新统计「我发的 / 我捞的」数量 + 沉睡瓶子数量(每次进出面板都刷新)。"""
        if self.user_id is None:
            self._set_revive_button(0)
            self.embed = discord.Embed(
                title="🌊 我的漂流瓶",
                description="点下面的按钮开始。",
                color=discord.Color.blue(),
            )
            return
        svc = self.cog.service_for(self.guild_id)
        released = await svc.get_my_released(self.user_id)
        claimed = await svc.get_my_claimed(self.user_id)
        n = sum(len(v) for v in released.values())
        m = sum(len(v) for v in claimed.values())
        self._set_revive_button(svc.count_dormant(self.user_id))
        self.embed = discord.Embed(
            title="🌊 我的漂流瓶",
            description=f"我发的 {n} 个 · 我捞的 {m} 个",
            color=discord.Color.blue(),
        )

    async def send(self, interaction: discord.Interaction) -> None:
        """首次发送(调用方已经 defer 过)。"""
        await self._rebuild()
        self.message = await interaction.followup.send(
            embed=self.embed, view=self, ephemeral=True,
        )

    async def show(self, interaction: discord.Interaction) -> None:
        """接管当前消息(调用方必须已经 stop() 掉旧视图)。"""
        await self._rebuild()
        await _take_over(interaction, self, [self.embed])  # type: ignore[list-item]

    @ui.button(label="📮 扔一个", style=discord.ButtonStyle.success, custom_id="bottle:private_publish")
    async def publish_button(self, interaction: discord.Interaction, _: ui.Button):
        try:
            modal = PublishModal(self.cog, self.guild_id)
        except BottleConfigError:
            await interaction.response.send_message(
                "❌ 本服务器漂流瓶未配置或配置非法,"
                "请管理员在「漂流瓶管理」命令组下运行「上传配置」。",
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(modal)

    @ui.button(label="🎣 捞一个", style=discord.ButtonStyle.primary, custom_id="bottle:private_draw")
    async def draw_button(self, interaction: discord.Interaction, _: ui.Button):
        await interaction.response.defer()
        try:
            svc = self.cog.service_for(self.guild_id)
            # draw_bottle 内部已经做了禁言 + 每日打捞额度校验,并且**抽到才扣额度**;
            # 自己举报过的瓶子也不会再被捞到。
            result = await svc.draw_bottle(user_id=self.user_id)
        except Exception as e:
            await _report(
                interaction, error_feedback(e, f"打捞失败 guild={self.guild_id}"),
            )
            return

        if result.bottle is None:
            await _report(interaction, "🌊 海里目前没有瓶子。")
            return

        self.stop()
        view = DrawBottleView(self.cog, self.guild_id, result.bottle.id)
        names = await resolve_display_names(interaction, [result.bottle.author_id])
        await _take_over(
            interaction, view, [_draw_embed(result.bottle, result.drawable, names)]
        )

    @ui.button(label="📤 我发的", style=discord.ButtonStyle.secondary, custom_id="bottle:private_released")
    async def released_button(self, interaction: discord.Interaction, _: ui.Button):
        await self._open_list(interaction, "released")

    @ui.button(label="🎣 我捞的", style=discord.ButtonStyle.secondary, custom_id="bottle:private_claimed")
    async def claimed_button(self, interaction: discord.Interaction, _: ui.Button):
        await self._open_list(interaction, "claimed")

    async def _open_list(self, interaction: discord.Interaction, mode: str) -> None:
        await interaction.response.defer()
        self.stop()
        view = BottleListView(
            self.cog, self.guild_id,
            user_id=self.user_id, mode=mode, scope="todo", page=0,
        )
        try:
            await view.show(interaction)
        except Exception as e:
            await _report(
                interaction,
                error_feedback(
                    e, f"打开瓶子列表失败 guild={self.guild_id} mode={mode}",
                ),
            )

    async def on_timeout(self):
        await _disable_and_edit_on_timeout(self, self.message, "BottleEntryView")


# ============= 我的瓶子列表(待办 / 已结束) =============

class BottleListView(PaginatedView):
    """「我发的」/「我捞的」分页列表,每页 5 个瓶子 + 一个下拉框选中。

    - mode:released(许愿者视角) / claimed(认领者视角)
    - scope:todo(需要我行动) / done(已结束,二级)

    两个视角刻意不混在一个列表里:角色不同,状态措辞和可用操作都不同。
    「我捞的」只来自 get_my_claimed 的 claimed / completed / dormant / expired 四个池,
    天然不含 available;claimed 池里 claimer_id 不是我的(我超时回海后被别人
    认领)也过滤掉 —— 那已经不属于我了。
    """

    def __init__(
        self,
        cog: "BottleSystemCog",
        guild_id: int,
        *,
        user_id: str,
        mode: str,
        scope: str,
        page: int = 0,
    ):
        super().__init__(
            all_items_provider=self._provide_items,
            items_per_page=_ITEMS_PER_PAGE,
            timeout=_PANEL_TIMEOUT,
        )
        self.cog = cog
        self.guild_id = guild_id
        self.user_id = user_id
        self.mode = mode
        self.scope = scope
        self.page = page
        self._done_count = 0
        # 渲染要解析别人的名字,而 _rebuild_view 是基类约定好的无参签名(翻页也走它),
        # 拿不到 interaction —— 所以在这里存一份最新的,interaction_check 每次点击都刷新。
        self._interaction: Optional[discord.Interaction] = None

    # ----- 数据 -----

    async def _provide_items(self) -> list[tuple[Bottle, str]]:
        """分页数据源:[(bottle, pool_name), ...],顺序固定。"""
        svc = self.cog.service_for(self.guild_id)
        if self.mode == "released":
            groups = await svc.get_my_released(self.user_id)
            todo_pools = ("available", "claimed")
        else:
            groups = await svc.get_my_claimed(self.user_id)
            todo_pools = ("claimed",)
        # dormant 归「已结束」:沉睡的瓶子不需要逐个行动(主界面有一键激活),
        # 放在待办里会挤掉真正要处理的东西。
        done_pools = ("completed", "dormant", "expired")

        self._done_count = sum(len(groups.get(k, [])) for k in done_pools)

        items: list[tuple[Bottle, str]] = []
        for key in todo_pools if self.scope == "todo" else done_pools:
            for b in groups.get(key, []):
                # 我捞的 · 待办:只留我现在真的持有的
                if self.mode == "claimed" and key == "claimed" and b.claimer_id != self.user_id:
                    continue
                items.append((b, key))
        return items

    def _status(
        self, bottle: Bottle, pool: str, names: Optional[Mapping[str, str]] = None
    ) -> tuple[str, str]:
        if self.mode == "released":
            return _released_status(bottle, pool, names)
        return _claimed_status(bottle, pool, self.user_id, names)

    def _peer_text(
        self, bottle: Bottle, names: Optional[Mapping[str, str]] = None
    ) -> Optional[str]:
        """下拉框说明行里的对方:下拉框不解析 <@id>,只能写纯名字。

        解析不到名字就整行不给 —— 只放一串数字 ID 等于没加(用户抱怨的正是这个)。
        """
        peer_id = bottle.claimer_id if self.mode == "released" else bottle.author_id
        name = (names or {}).get(peer_id) if peer_id else None
        if not name:
            return None
        role = "认领者" if self.mode == "released" else "许愿者"
        return f"{role}:{name}"

    def _title(self) -> str:
        if self.mode == "released":
            head, todo_label = "📤 我发的心愿", "需要关注"
        else:
            head, todo_label = "🎣 我捞的心愿", "手头"
        if self.scope == "todo":
            return f"{head} · {todo_label} {len(self.all_items)} 个"
        return f"{head} · 已结束 {len(self.all_items)} 个"

    # ----- 渲染 -----

    async def _rebuild_view(self):
        self.clear_items()
        items: list[tuple[Bottle, str]] = self.get_page_items()  # type: ignore[assignment]
        # 本页会显示出来的「别人」的名字一次性解析(翻页 / 跳页也走这里)
        names = await resolve_display_names(
            self._interaction, _peer_ids(self.mode, [b for b, _ in items])
        )

        embed = discord.Embed(title=self._title(), color=discord.Color.blue())
        if not self.all_items:
            embed.description = (
                "还没有需要你处理的心愿。" if self.scope == "todo" else "还没有已结束的心愿。"
            )
        else:
            embed.description = "在下面的下拉框里选一个心愿查看详情。"
        self.embed = embed

        if items:
            options = []
            for bottle, pool in items:
                label = f"{bottle.title} · {self._status(bottle, pool, names)[0]}"
                # discord SelectOption.label 上限 100 字符
                option = discord.SelectOption(label=label[:100], value=bottle.id)
                peer = self._peer_text(bottle, names)
                if peer:
                    option.description = peer[:100]
                options.append(option)
            self.add_item(ui.Select(
                placeholder="选一个心愿",
                options=options,
                custom_id="bottle_pick",
                row=0,
            ))

        # 分页按钮固定占 row 4(PaginatedView 的约定),底部按钮放 row 3
        self._add_pagination_buttons(row=4)

        if self.scope == "todo":
            self.add_item(ui.Button(
                label=f"📜 已结束 {self._done_count} 个",
                style=discord.ButtonStyle.secondary,
                custom_id="bottle_done",
                row=3,
            ))
        self.add_item(ui.Button(
            label="◀ 返回",
            style=discord.ButtonStyle.secondary,
            custom_id="bottle_back",
            row=3,
        ))

    async def show(self, interaction: discord.Interaction) -> None:
        """接管当前消息(调用方必须已经 stop() 掉旧视图)。"""
        self._interaction = interaction
        await self._update_data()
        await self._rebuild_view()
        await _take_over(interaction, self, self.embeds_to_send)

    # ----- 交互路由 -----

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        self._interaction = interaction  # 翻页 / 跳页会走基类 update_view → _rebuild_view
        custom_id = (interaction.data or {}).get("custom_id") or ""
        try:
            ban_text = await _ban_guard(
                self.cog, self.guild_id, str(interaction.user.id)
            )
            if ban_text:
                await _report(interaction, ban_text)
                return False
            if custom_id.startswith("page_"):
                await self._handle_pagination(interaction)
                return False
            if custom_id == "bottle_pick":
                values = (interaction.data or {}).get("values") or []
                await self._open_detail(interaction, values[0] if values else None)
                return False
            if custom_id == "bottle_done":
                await self._switch(interaction, scope="done")
                return False
            if custom_id == "bottle_back":
                await self._back(interaction)
                return False
        except Exception as e:
            await _report(
                interaction,
                error_feedback(
                    e, f"瓶子列表操作失败 guild={self.guild_id} custom_id={custom_id}",
                ),
            )
            return False

        # 动态控件本身没有 callback:返回 True 会让 discord.py 找不到 callback,
        # 用户只看到 "This interaction failed"。这里明确拒绝,不留静默。
        logger.warning("BottleListView 收到未识别的 custom_id=%r", custom_id)
        await _report(interaction, "❌ 这个按钮已经失效,请重新打开面板。")
        return False

    async def _open_detail(
        self, interaction: discord.Interaction, bottle_id: Optional[str]
    ) -> None:
        if not bottle_id:
            await _report(interaction, "❌ 没有选中任何心愿。")
            return
        self.stop()
        view = BottleDetailView(
            self.cog, self.guild_id,
            user_id=self.user_id, mode=self.mode, scope=self.scope,
            page=self.page, bottle_id=bottle_id,
        )
        await view.show(interaction)

    async def _switch(self, interaction: discord.Interaction, *, scope: str) -> None:
        self.stop()
        view = BottleListView(
            self.cog, self.guild_id,
            user_id=self.user_id, mode=self.mode, scope=scope, page=0,
        )
        await view.show(interaction)

    async def _back(self, interaction: discord.Interaction) -> None:
        self.stop()
        if self.scope == "done":
            # 已结束是二级视图 → 回到上一级的待办
            view = BottleListView(
                self.cog, self.guild_id,
                user_id=self.user_id, mode=self.mode, scope="todo", page=0,
            )
            await view.show(interaction)
            return
        panel = BottleEntryView(self.cog, self.guild_id, self.user_id)
        await panel.show(interaction)

    async def on_timeout(self):
        await _disable_and_edit_on_timeout(self, self.message, "BottleListView")


# ============= 瓶子详情 =============

class BottleDetailView(ui.View):
    """单个瓶子的详情 + 该状态下可用的操作。

    按钮是否显示一律由 service.can_* 决定(唯一真相源),UI 不自己判权限。
    「联系」不是权限而是展示语义:只有真的存在对方、且这个状态该联系时才给。
    """

    def __init__(
        self,
        cog: "BottleSystemCog",
        guild_id: int,
        *,
        user_id: str,
        mode: str,
        scope: str,
        page: int,
        bottle_id: str,
    ):
        super().__init__(timeout=_PANEL_TIMEOUT)
        self.cog = cog
        self.guild_id = guild_id
        self.user_id = user_id
        self.mode = mode
        self.scope = scope
        self.page = page
        self.bottle_id = bottle_id
        self.message: Optional[discord.Message] = None
        self._bottle: Optional[Bottle] = None
        self._pool: Optional[str] = None

    def _locate(self) -> Optional[tuple[Bottle, str]]:
        """跨 4 个池子定位瓶子,返回 (bottle, pool_name)。"""
        svc = self.cog.service_for(self.guild_id)
        for pool_name, b in svc.list_bottles():
            if b.id == self.bottle_id:
                return b, pool_name
        return None

    def _build_embed(
        self, bottle: Bottle, pool: str, names: Optional[Mapping[str, str]] = None
    ) -> discord.Embed:
        if self.mode == "released":
            head = f"📮「{bottle.title}」"
            short, detail = _released_status(bottle, pool, names)
        else:
            head = f"🎣「{bottle.title}」"
            short, detail = _claimed_status(bottle, pool, self.user_id, names)
        embed = discord.Embed(
            title=head,
            description=f"{short} · {detail}\n\n> {bottle.content}",
            color=discord.Color.blue(),
        )
        embed.set_footer(text=f"ID: {bottle.id}")
        return embed

    def _add_buttons(self, bottle: Bottle, pool: str) -> None:
        svc = self.cog.service_for(self.guild_id)
        if self.mode == "released":
            if svc.can_complete(bottle.id, self.user_id):
                self.add_item(ui.Button(
                    label="✅ 确认完成", style=discord.ButtonStyle.success,
                    custom_id="act:complete", row=0,
                ))
            if svc.can_reject(bottle.id, self.user_id):
                self.add_item(ui.Button(
                    label="↩️ 打回", style=discord.ButtonStyle.secondary,
                    custom_id="act:reject", row=0,
                ))
            if pool in ("claimed", "completed") and bottle.claimer_id:
                self.add_item(ui.Button(
                    label="📩 联系他", style=discord.ButtonStyle.primary,
                    custom_id="act:contact", row=0,
                ))
            if svc.can_withdraw(bottle.id, self.user_id):
                self.add_item(ui.Button(
                    label="🗑️ 撤回", style=discord.ButtonStyle.danger,
                    custom_id="act:withdraw", row=0,
                ))
        else:
            if svc.can_submit(bottle.id, self.user_id):
                self.add_item(ui.Button(
                    label="✅ 我做完了", style=discord.ButtonStyle.success,
                    custom_id="act:submit", row=0,
                ))
            if svc.can_abandon(bottle.id, self.user_id):
                self.add_item(ui.Button(
                    label="↩️ 放弃", style=discord.ButtonStyle.secondary,
                    custom_id="act:abandon", row=0,
                ))
            if pool in ("claimed", "completed") and bottle.claimer_id == self.user_id:
                self.add_item(ui.Button(
                    label="📩 联系许愿者", style=discord.ButtonStyle.primary,
                    custom_id="act:contact", row=0,
                ))
        self.add_item(ui.Button(
            label="◀ 返回", style=discord.ButtonStyle.secondary,
            custom_id="act:back", row=0,
        ))

    async def show(self, interaction: discord.Interaction) -> None:
        """接管当前消息(调用方必须已经 stop() 掉旧视图)。"""
        found = self._locate()
        if found is None:
            await _report(interaction, "❌ 找不到这个瓶子,可能已经被处理掉了。")
            await self._back(interaction)
            return
        self._bottle, self._pool = found
        self.clear_items()
        names = await resolve_display_names(interaction, _peer_ids(self.mode, [found[0]]))
        embed = self._build_embed(*found, names)
        self._add_buttons(*found)
        await _take_over(interaction, self, [embed])

    # ----- 交互路由 -----

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        custom_id = (interaction.data or {}).get("custom_id") or ""
        try:
            ban_text = await _ban_guard(
                self.cog, self.guild_id, str(interaction.user.id)
            )
            if ban_text:
                await _report(interaction, ban_text)
                return False
            if custom_id.startswith("act:"):
                await self._handle(interaction, custom_id.split(":", 1)[1])
                return False
        except Exception as e:
            await _report(
                interaction,
                error_feedback(
                    e, f"瓶子详情操作失败 guild={self.guild_id} bottle={self.bottle_id}",
                ),
            )
            return False

        logger.warning("BottleDetailView 收到未识别的 custom_id=%r", custom_id)
        await _report(interaction, "❌ 这个按钮已经失效,请重新打开面板。")
        return False

    async def _handle(self, interaction: discord.Interaction, action: str) -> None:
        if action == "back":
            await self._back(interaction)
            return
        if action == "contact":
            await self._contact(interaction)
            return
        await self._act(interaction, action)

    async def _act(self, interaction: discord.Interaction, action: str) -> None:
        await interaction.response.defer()
        svc = self.cog.service_for(self.guild_id)
        bottle = self._bottle
        if bottle is None:
            await _report(interaction, "❌ 找不到这个瓶子。")
            return

        # DM 目标必须在操作前取:操作成功后瓶子可能已经挪池子 / 清空认领字段
        target_id: Optional[str] = None
        try:
            if action == "complete":
                target_id = bottle.claimer_id
                done = await svc.complete(
                    completer_id=self.user_id, bottle_id=self.bottle_id,
                )
            elif action == "reject":
                target_id = bottle.claimer_id
                done = await svc.reject_completion(
                    author_id=self.user_id, bottle_id=self.bottle_id,
                )
            elif action == "withdraw":
                done = await svc.withdraw(
                    author_id=self.user_id, bottle_id=self.bottle_id,
                )
            elif action == "submit":
                target_id = bottle.author_id
                done = await svc.submit_completion(
                    claimer_id=self.user_id, bottle_id=self.bottle_id,
                )
            elif action == "abandon":
                done = await svc.abandon(
                    claimer_id=self.user_id, bottle_id=self.bottle_id,
                )
            else:
                logger.warning("BottleDetailView 收到未知操作 %r", action)
                await _report(interaction, "❌ 这个按钮已经失效,请重新打开面板。")
                return
        except Exception as e:
            # 业务异常回显业务文案;非预期异常只给错误标识(不回显 str(e))。
            await _report(
                interaction,
                error_feedback(
                    e,
                    f"瓶子操作失败 guild={self.guild_id} "
                    f"bottle={self.bottle_id} action={action}",
                ),
            )
            await self._refresh(interaction)
            return

        if target_id:
            # service 层不发 DM,通知全部在 panel 层做;失败不回滚、不当内部错误
            notified = await _send_dm_with_notice(
                interaction, self.cog, self.guild_id, target_id,
                _dm_text(action, done, interaction.user),
                # 对方收到 DM 后可以直接点「↩️ 回复」,peer_id 是操作者
                view=_dm_reply_view(self.guild_id, done.id, interaction.user.id),
            )
            await _report(
                interaction, _DM_NOTIFIED_TEXT if notified else _DM_FAILED_TEXT,
            )
        else:
            await _report(interaction, _DONE_TEXT.get(action, "✅ 已记录。"))

        await self._refresh(interaction)

    async def _contact(self, interaction: discord.Interaction) -> None:
        bottle = self._bottle
        target_id = bottle.claimer_id if self.mode == "released" else (
            bottle.author_id if bottle else None
        )
        if not target_id:
            await _report(interaction, "❌ 这个瓶子没有可以联系的对象。")
            return
        if target_id == self.user_id:
            await _report(interaction, "❌ 不能给自己发 DM。")
            return
        await interaction.response.send_modal(
            MessageModal(
                cog=self.cog,
                target_user_id=target_id,
                guild_id=self.guild_id,
                bottle_id=self.bottle_id,
                bottle_title=bottle.title if bottle else None,
            )
        )

    async def _refresh(self, interaction: discord.Interaction) -> None:
        """操作后按新状态重建详情(瓶子可能已经挪池子,按钮集合会变)。"""
        self.stop()
        view = BottleDetailView(
            self.cog, self.guild_id,
            user_id=self.user_id, mode=self.mode, scope=self.scope,
            page=self.page, bottle_id=self.bottle_id,
        )
        await view.show(interaction)

    async def _back(self, interaction: discord.Interaction) -> None:
        self.stop()
        view = BottleListView(
            self.cog, self.guild_id,
            user_id=self.user_id, mode=self.mode, scope=self.scope, page=self.page,
        )
        await view.show(interaction)

    async def on_timeout(self):
        await _disable_and_edit_on_timeout(self, self.message, "BottleDetailView")


# ============= 发布 Modal =============

class PublishModal(ui.Modal, title="发布漂流瓶"):
    """发布 modal:标题 / 内容 / 认领时限天数。

    海里不再自动过期,所以只有这两个输入 + 一个天数;认领时限的预填值来自
    toml 的 claim_deadline_days_default,用户可以在 modal 里覆盖,下界 1 由
    pydantic / service 校验。
    """

    # discord.py 2.6+ 起 TextInput 的 label 参数已弃用,改成 ui.Label 顶层布局组件
    # 包裹(discord/ui/text_input.py 的 deprecated 标注;Modal._refresh 对 type 18
    # 递归回填,walk_children 能穿透到内部 TextInput)。取值路径随之变成
    # <label 实例>.component.value。Label.text 上限 45 字符,这里的文案都在范围内。
    title_input = ui.Label(text="标题", component=ui.TextInput(max_length=100))
    content_input = ui.Label(
        text="内容",
        component=ui.TextInput(style=discord.TextStyle.paragraph, max_length=500),
    )
    # max_length 必须覆盖 MAX_DAYS 的位数(3650 -> 4 位),否则 admin 在 toml 配
    # 1000+ 天时预填值超长,modal 直接发不出去。
    claim_deadline_days_input = ui.Label(
        text="认领后完成时限(天,覆盖 toml 默认)",
        component=ui.TextInput(max_length=len(str(MAX_DAYS))),
    )

    def __init__(self, cog: "BottleSystemCog", guild_id: int):
        super().__init__()
        self.cog = cog
        self.guild_id = guild_id

        # 天数预填值必须读 toml,不能写死在类属性里(admin 改了 toml 要真的生效)。
        # 已确认 discord.py 2.7.1 的行为(discord/ui/modal.py:_init_children):
        # super().__init__() 里 Modal._init_children() 把类属性 Item(Label 同样是 Item)
        # deepcopy 成实例属性并 setattr 到 self,所以下面改的是本实例的副本,
        # 不会污染类属性 / 其他 modal 实例。
        cfg = cog.service_for(guild_id).config
        self.claim_deadline_days_input.component.default = str(cfg.claim_deadline_days_default)

    async def on_submit(self, interaction: discord.Interaction):
        ban_text = await _ban_guard(self.cog, self.guild_id, str(interaction.user.id))
        if ban_text:
            await interaction.response.send_message(ban_text, ephemeral=True)
            return
        try:
            deadline = int(self.claim_deadline_days_input.component.value)
        except ValueError:
            await interaction.response.send_message("❌ 天数格式错误:请填写整数。", ephemeral=True)
            return
        if deadline < 1:
            await interaction.response.send_message("❌ 天数必须 >= 1。", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        # 二次确认 ephemeral
        embed = discord.Embed(
            title="📮 确认发布这个瓶子?",
            color=discord.Color.orange(),
        )
        embed.add_field(name="标题", value=self.title_input.component.value, inline=False)
        embed.add_field(name="内容", value=self.content_input.component.value, inline=False)
        embed.add_field(name="认领时限", value=f"{deadline} 天后", inline=True)
        view = PublishConfirmView(
            self.cog, self.guild_id,
            title=self.title_input.component.value,
            content=self.content_input.component.value,
            claim_deadline_days=deadline,
        )
        # 保存 message 引用:on_timeout 要靠它把按钮置灰
        view.message = await interaction.followup.send(embed=embed, view=view, ephemeral=True)


class PublishConfirmView(ui.View):
    """二次确认:确认发布 / 取消。"""

    def __init__(
        self,
        cog: "BottleSystemCog",
        guild_id: int,
        *,
        title: str,
        content: str,
        claim_deadline_days: int,
    ):
        super().__init__(timeout=120)
        self.cog = cog
        self.guild_id = guild_id
        self.title = title
        self.content = content
        self.claim_deadline_days = claim_deadline_days
        self._resolved = False
        self.message: Optional[discord.Message] = None

    def _disable(self):
        for child in self.children:
            child.disabled = True
        self._resolved = True

    def _finish(self, user_id: str) -> None:
        """进入终结态:置灰所有按钮,再补一个仍然可用的「返回主界面」。"""
        self._disable()
        _add_back_button(self, self.cog, self.guild_id, user_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        ban_text = await _ban_guard(self.cog, self.guild_id, str(interaction.user.id))
        if ban_text:
            await _report(interaction, ban_text)
            return False
        return True

    @ui.button(label="✅ 确认发布", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, _: ui.Button):
        if self._resolved:
            await interaction.response.send_message("这个操作已经处理过了。", ephemeral=True)
            return
        try:
            bottle = await self.cog.service_for(self.guild_id).release(
                author_id=str(interaction.user.id),
                title=self.title,
                content=self.content,
                claim_deadline_days=self.claim_deadline_days,
                member_joined_at=getattr(interaction.user, "joined_at", None),
            )
        except Exception as e:
            self._finish(str(interaction.user.id))
            await interaction.response.edit_message(
                embed=discord.Embed(
                    title="❌ 发布失败",
                    description=error_feedback(
                        e, f"发布瓶子失败 guild={self.guild_id}",
                    ),
                    color=discord.Color.red(),
                ),
                view=self,
            )
            return
        self._finish(str(interaction.user.id))
        await interaction.response.edit_message(
            embed=discord.Embed(
                title="✅ 投放成功",
                description=(
                    f"瓶子 **{bottle.title}** 已扔进海里。\n"
                    f"ID: `{bottle.id}`\n"
                    f"认领时限: {bottle.claim_deadline_days} 天"
                ),
                color=discord.Color.green(),
            ),
            view=self,
        )

    @ui.button(label="❌ 取消", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _: ui.Button):
        if self._resolved:
            await interaction.response.send_message("这个操作已经处理过了。", ephemeral=True)
            return
        self._finish(str(interaction.user.id))
        await interaction.response.edit_message(
            embed=discord.Embed(
                title="已取消", description="瓶子未投放。",
                color=discord.Color.greyple(),
            ),
            view=self,
        )

    async def on_timeout(self):
        await _disable_and_edit_on_timeout(self, self.message, "PublishConfirmView")


# ============= 打捞 View(认领 / 再捞一个 / 举报) =============

class DrawBottleView(ui.View):
    """打捞到的瓶子 ephemeral view:认领 / 再捞一个 / (反应按钮) / 举报。

    反应按钮是纯统计采集:点了只记一次正向反应(**不记 skip**),然后自动翻到
    下一个瓶子 —— 与「再捞一个」共用 _advance_to_next,行为口径完全一致。
    """

    def __init__(self, cog: "BottleSystemCog", guild_id: int, bottle_id: str):
        super().__init__(timeout=_PANEL_TIMEOUT)
        self.cog = cog
        self.guild_id = guild_id
        self.bottle_id = bottle_id
        self.seen_ids: set[str] = {bottle_id}  # 本 view 已展示过的瓶子,再捞时排除
        self._resolved = False  # view 已终结:认领完成 / 海里空了 / 出错
        self._reported = False  # 当前瓶子已被举报
        self.message: Optional[discord.Message] = None

        # 反应按钮:配置缺失 / 非法时兜底为空列表(退回三个固定按钮),
        # 绝不能因为读配置失败让整张打捞卡片构造不出来。
        try:
            reactions = list(cog.service_for(guild_id).config.reactions)
        except Exception:
            logger.warning(
                "读取漂流瓶反应按钮配置失败 guild=%s,本次打捞卡片不带反应按钮",
                guild_id, exc_info=True,
            )
            reactions = []

        # 按钮**必须**在 __init__ 里按视觉顺序 add_item:@ui.button 装饰器按钮在
        # __init__ 之前就注册好了,之后 add_item 的按钮只会排到「🚩 举报」后面。
        # 1~2 个反应按钮 → 并排在第一行「再捞一个」旁;3~5 个 → 独占第二行。
        reaction_row = 0 if len(reactions) <= 2 else 1

        self.claim = ui.Button(
            label="🤝 认领", style=discord.ButtonStyle.success, row=0,
        )
        self.claim.callback = self._on_claim
        self.add_item(self.claim)

        self.redraw = ui.Button(
            label="🎣 再捞一个", style=discord.ButtonStyle.primary, row=0,
        )
        self.redraw.callback = self._on_redraw
        self.add_item(self.redraw)

        self._reaction_buttons: list[ui.Button] = []
        for cfg in reactions:
            button = ui.Button(
                label=cfg.label,
                style=discord.ButtonStyle.secondary,
                custom_id=f"bottle:react:{cfg.key}",
                row=reaction_row,
            )
            button.callback = self._make_reaction_callback(cfg.key)
            self._reaction_buttons.append(button)
            self.add_item(button)

        self.report = ui.Button(
            label="🚩 举报", style=discord.ButtonStyle.danger, row=0,
        )
        self.report.callback = self._on_report
        self.add_item(self.report)

    def _make_reaction_callback(self, reaction_key: str):
        """给单个反应按钮造 callback(闭包捕获 key;discord.py 只传 interaction)。"""

        async def _callback(interaction: discord.Interaction) -> None:
            await self._on_react(interaction, reaction_key)

        return _callback

    def _disable(self):
        for child in self.children:
            child.disabled = True
        self._resolved = True

    def _finish(self, user_id: str) -> None:
        """进入终结态:置灰所有按钮,再补一个仍然可用的「返回主界面」。"""
        self._disable()
        _add_back_button(self, self.cog, self.guild_id, user_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        ban_text = await _ban_guard(self.cog, self.guild_id, str(interaction.user.id))
        if ban_text:
            await _report(interaction, ban_text)
            return False
        return True

    def _lock_reported(self, user_id: str) -> None:
        """举报成功:锁定当前瓶子,保留「再捞一个」+「返回主界面」。"""
        self.claim.disabled = True
        self.report.disabled = True
        for button in self._reaction_buttons:
            button.disabled = True
        self._reported = True
        _add_back_button(self, self.cog, self.guild_id, user_id)

    async def _on_claim(self, interaction: discord.Interaction) -> None:
        if self._resolved or self._reported:
            await interaction.response.send_message("这个操作已经处理过了。", ephemeral=True)
            return
        try:
            bottle = await self.cog.service_for(self.guild_id).claim(
                claimer_id=str(interaction.user.id),
                bottle_id=self.bottle_id,
            )
        except Exception as e:
            self._finish(str(interaction.user.id))
            await interaction.response.edit_message(
                embed=discord.Embed(
                    title="❌ 认领失败",
                    description=error_feedback(
                        e, f"认领瓶子失败 guild={self.guild_id} bottle={self.bottle_id}",
                    ),
                    color=discord.Color.red(),
                ),
                view=self,
            )
            return

        self._finish(str(interaction.user.id))
        await interaction.response.edit_message(
            embed=discord.Embed(
                title="✅ 认领成功",
                description=(
                    f"瓶子 **{bottle.title}** 已归你。\n"
                    f"认领时限: {_format_dt(bottle.claim_expires_at)}"
                ),
                color=discord.Color.green(),
            ),
            view=self,
        )

    async def _on_redraw(self, interaction: discord.Interaction) -> None:
        """「🎣 再捞一个」:记 skip(带 user_id)→ 翻到下一个瓶子。"""
        if self._resolved:
            await interaction.response.send_message("这个操作已经处理过了。", ephemeral=True)
            return
        await interaction.response.defer()
        user_id = str(interaction.user.id)
        try:
            svc = self.cog.service_for(self.guild_id)
            # 用户明确跳过当前瓶子:「再捞一个」是唯一干净的 skip 信号
            # (「返回主界面」和超时未操作的语义太脏,不记)。
            # 带 user_id:已经对该瓶子点过正向反应的用户不算 skip(判定在 service),
            # 免得热心用户重逢已点赞的瓶子时点「再捞一个」把正向反馈冲抵掉。
            # 记不上(瓶子已被别人认领走 / 已点过反应)不算错,绝不能因此阻断 redraw。
            await svc.record_skip(bottle_id=self.bottle_id, user_id=user_id)
        except Exception as e:
            # 出错也是终结态:留在一个只有「再捞一个」的半死视图上没意义。
            self._finish(user_id)
            await interaction.edit_original_response(
                embed=discord.Embed(
                    title="❌ 再捞一个失败",
                    description=error_feedback(
                        e, f"再捞一个失败 guild={self.guild_id}",
                    ),
                    color=discord.Color.red(),
                ),
                view=self,
            )
            return

        await self._advance_to_next(interaction, svc)

    async def _on_react(
        self, interaction: discord.Interaction, reaction_key: str
    ) -> None:
        """反应按钮:只记正向反应(**绝不记 skip**)→ 自动翻到下一个瓶子。"""
        if self._resolved or self._reported:
            await interaction.response.send_message("这个操作已经处理过了。", ephemeral=True)
            return
        await interaction.response.defer()
        user_id = str(interaction.user.id)
        try:
            svc = self.cog.service_for(self.guild_id)
            # 记不上(未配置的 key / 瓶子已被认领 / 作者自点 / 重复点)都不是错误,
            # service 一律返回 False —— 纯统计采集不该因为没记上就阻断翻页。
            await svc.record_reaction(
                bottle_id=self.bottle_id,
                user_id=user_id,
                reaction_key=reaction_key,
            )
        except Exception as e:
            self._finish(user_id)
            await interaction.edit_original_response(
                embed=discord.Embed(
                    title="❌ 记录反馈失败",
                    description=error_feedback(
                        e,
                        f"记录漂流瓶反应失败 guild={self.guild_id} key={reaction_key}",
                    ),
                    color=discord.Color.red(),
                ),
                view=self,
            )
            return

        await self._advance_to_next(interaction, svc)

    async def _advance_to_next(
        self, interaction: discord.Interaction, svc
    ) -> None:
        """抽下一个瓶子并刷新当前消息(「再捞一个」与反应按钮共用的唯一翻页实现)。

        抽空 / 出错都是终结态:置灰全部按钮 + 补一个仍可用的「◀ 返回主界面」。
        """
        user_id = str(interaction.user.id)
        try:
            # 口径统一在 service:排除自己的 + 本轮已看过的 + 自己举报过的;
            # 抽看 / 再捞一个不限次数,只记活跃度。
            result = await svc.draw_bottle(
                user_id=user_id, exclude_ids=self.seen_ids,
            )
        except Exception as e:
            self._finish(user_id)
            await interaction.edit_original_response(
                embed=discord.Embed(
                    title="❌ 捞下一个瓶子失败",
                    description=error_feedback(
                        e, f"捞下一个瓶子失败 guild={self.guild_id}",
                    ),
                    color=discord.Color.red(),
                ),
                view=self,
            )
            return

        if result.bottle is None:
            self._finish(user_id)
            await interaction.edit_original_response(
                embed=discord.Embed(
                    title="🌊 海里已经没有瓶子了",
                    description="本轮已看过海里现有的全部瓶子。",
                    color=discord.Color.greyple(),
                ),
                view=self,
            )
            return

        self.bottle_id = result.bottle.id
        self.seen_ids.add(result.bottle.id)
        self._reported = False
        self.claim.disabled = False
        self.report.disabled = False
        for button in self._reaction_buttons:
            button.disabled = False
        names = await resolve_display_names(interaction, [result.bottle.author_id])
        await interaction.edit_original_response(
            embed=_draw_embed(result.bottle, result.drawable, names), view=self,
        )

    async def _on_report(self, interaction: discord.Interaction) -> None:
        if self._resolved or self._reported:
            await interaction.response.send_message("这个操作已经处理过了。", ephemeral=True)
            return
        await interaction.response.send_modal(
            ReportBottleModal(
                self.cog, self.guild_id, self.bottle_id, parent_view=self,
            )
        )

    async def on_timeout(self):
        await _disable_and_edit_on_timeout(self, self.message, "DrawBottleView")


# ============= 举报 Modal =============

class ReportBottleModal(ui.Modal, title="举报这个瓶子"):
    """举报理由弹窗。至少 2 个字,防手滑误点。"""

    reason_input = ui.Label(
        text="举报理由(至少 2 个字)",
        component=ui.TextInput(
            style=discord.TextStyle.paragraph,
            min_length=2,
            max_length=200,
            placeholder="请简述这个瓶子哪里违规",
        ),
    )

    def __init__(
        self,
        cog: "BottleSystemCog",
        guild_id: int,
        bottle_id: str,
        parent_view: "DrawBottleView | None" = None,
    ):
        super().__init__(timeout=300)
        self.cog = cog
        self.guild_id = guild_id
        self.bottle_id = bottle_id
        self._parent = parent_view

    async def on_submit(self, interaction: discord.Interaction):
        reason = (self.reason_input.component.value or "").strip()
        if len(reason) < 2:
            await interaction.response.send_message(
                "❌ 举报理由至少 2 个字。", **_ephemeral_kwargs(interaction),
            )
            return

        await interaction.response.defer(**_ephemeral_kwargs(interaction))
        try:
            svc = self.cog.service_for(self.guild_id)
            result = await svc.report_bottle(
                reporter_id=str(interaction.user.id),
                bottle_id=self.bottle_id,
                reason=reason,
                member_joined_at=getattr(interaction.user, "joined_at", None),
            )
        except Exception as e:
            await interaction.followup.send(
                error_feedback(
                    e, f"举报失败 guild={self.guild_id} bottle={self.bottle_id}",
                ),
                **_ephemeral_kwargs(interaction),
            )
            return

        # 通知:自动下架 → DM 作者(**不含举报人 ID**)+ 静默留档 / 升级告警
        await self.cog.notify_report_result(
            self.guild_id, result, str(interaction.user.id),
        )

        # 锁定当前瓶子:认领 / 举报置灰,保留「再捞一个」与「返回主界面」
        view = self._parent
        if view is not None:
            view._lock_reported(str(interaction.user.id))
            if view.message is not None:
                try:
                    await view.message.edit(view=view)
                except discord.HTTPException:
                    logger.debug("举报后锁定打捞视图失败", exc_info=True)

        if result.triggered_removal:
            text = (
                f"✅ 举报已提交({result.current_reports}/{result.threshold})。"
                "该瓶子已达举报阈值,已被自动下架,作者已被处理。"
            )
        else:
            text = (
                f"✅ 举报已提交({result.current_reports}/{result.threshold})。"
                "感谢你帮社区把关。"
            )
        await interaction.followup.send(text, **_ephemeral_kwargs(interaction))


# ============= 联系对方的 DM Modal =============

class MessageModal(ui.Modal, title="发送私信"):
    """通过瓶子给对方发 DM 的 modal。

    DM 失败时友好的"对方可能关闭了私信"提示由 on_submit 完成。
    """

    # TextInput 的 label 参数在 discord.py 2.6+ 已弃用,改用 ui.Label 包裹。
    message_input = ui.Label(
        text="消息内容",
        component=ui.TextInput(
            style=discord.TextStyle.paragraph,
            max_length=1000,
            placeholder="说点什么吧～",
        ),
    )

    def __init__(
        self,
        cog: "BottleSystemCog",
        target_user_id: str,
        guild_id: int,
        bottle_id: str,
        bottle_title: str | None = None,
    ):
        super().__init__(timeout=300)
        self.cog = cog
        self.target_user_id = target_user_id
        # guild_id / bottle_id 只用来给对方 DM 挂「↩️ 回复」按钮:对方点一下
        # 就能直接弹这个 modal 回话,不用回服务器翻面板。
        self.guild_id = guild_id
        self.bottle_id = bottle_id
        # 存底 DM 里写「关于哪个心愿」用。由调用方从手里已有的 bottle 对象直接传,
        # 不在这里查 service —— 为一条存底引入配置加载 / 异常路径不划算。
        self.bottle_title = bottle_title

    async def on_submit(self, interaction: discord.Interaction):
        content = self.message_input.component.value.strip()
        if not content:
            await interaction.response.send_message(
                "❌ 消息内容不能为空。", **_ephemeral_kwargs(interaction),
            )
            return

        # 发送前先查功能禁言:被禁言的人不能再通过漂流瓶私信骚扰别人。
        ban_text = await _ban_guard(self.cog, self.guild_id, str(interaction.user.id))
        if ban_text:
            await interaction.response.send_message(
                ban_text, **_ephemeral_kwargs(interaction),
            )
            return

        # 这个 modal 有两种来源:服务器里点「联系」按钮、DM 里点「↩️ 回复」。
        # DM 上下文不传 ephemeral(见模块 docstring)。
        await interaction.response.defer(thinking=True, **_ephemeral_kwargs(interaction))

        # 取对方用户对象
        try:
            target = await interaction.client.fetch_user(int(self.target_user_id))
        except (ValueError, discord.NotFound):
            await interaction.followup.send(
                "❌ 找不到对方(可能已不在服务器,或 ID 无效)。",
                **_ephemeral_kwargs(interaction),
            )
            return
        except Exception as e:
            await interaction.followup.send(
                error_feedback(e, f"拉取用户信息失败 target={self.target_user_id}"),
                **_ephemeral_kwargs(interaction),
            )
            return

        # 拼 DM 内容——开头说明来源 + 原文
        sender = interaction.user
        dm_text = (
            f"💌 你在漂流瓶里收到一条来自 {sender.mention}({sender.display_name}) 的消息:\n\n"
            f"{content}\n\n"
            f"—— 来自漂流瓶"
        )
        # 末尾附上 toml 里的中性安全提醒(留空则不附)。
        try:
            notice = (self.cog.service_for(self.guild_id).config.dm_safety_notice or "").strip()
        except BottleConfigError:
            notice = ""
        if notice:
            dm_text = f"{dm_text}\n\n———\n{notice}"
        try:
            # peer_id 是发送者:对方点回复按钮时,校验「不能给自己发私信」用的就是它
            await target.send(
                dm_text,
                view=_dm_reply_view(self.guild_id, self.bottle_id, sender.id),
            )
        except discord.Forbidden:
            await interaction.followup.send(
                f"❌ 无法送达 DM 给 {target.mention}。\n\n"
                f"可能原因:\n"
                f"• 对方在 discord 设置里**关闭了**'允许来自服务器成员的私信'\n"
                f"• 你不是对方的好友(对方可能开启了'仅好友可私信')\n\n"
                f"请联系对方调整隐私设置后再试。",
                **_ephemeral_kwargs(interaction),
            )
            return
        except Exception as e:
            await interaction.followup.send(
                error_feedback(e, f"DM 发送失败 target={self.target_user_id}"),
                **_ephemeral_kwargs(interaction),
            )
            return

        # 成功反馈必须把原文带上:这条消息在 DM 里是持久的(ephemeral 状态由初始
        # defer 决定,DM 上下文又刻意不传),只留一句「已 DM 给 X」会让私信里堆满
        # 没有信息量的确认。带上原文后它变成「我发给谁、发了什么」的记录,留着有意义。
        # 长度安全:content 上限 1000(TextInput max_length)+ 前缀远小于 2000。
        await interaction.followup.send(
            f"✅ 已 DM 给 {target.mention}\n\n{content}",
            **_ephemeral_kwargs(interaction),
        )

        # 只计数,不存内容;触发 dm_spike 时推异常告警。
        await _record_dm(self.cog, self.guild_id, str(interaction.user.id))

        # 服务器上下文额外给自己 DM 一份存底:ephemeral 反馈会消失(客户端重启 /
        # 15 分钟),DM 里留一份才能回看「我给谁、就哪个心愿、发了什么」。
        # DM 上下文不做 —— 那里的反馈消息本身就是持久的,再发一条是重复。
        if interaction.guild_id is not None:
            about = f"(关于「{self.bottle_title}」)" if self.bottle_title else ""
            receipt = (
                f"📤 你给 {target.mention}({target.display_name}) "
                f"发了一条漂流瓶私信{about}:\n\n"
                f"{content}\n\n"
                f"—— 来自漂流瓶"
            )
            try:
                await sender.send(receipt)
            except Exception as e:
                # 存底失败不能影响已经成功的发送,也不当内部错误 —— 用户只需要知道
                # 消息送到了。记 info:这是预期内的降级(自己关了 bot 私信等)。
                logger.info(
                    "漂流瓶私信存底 DM 发送失败 sender=%s (%s: %s)",
                    sender.id, type(e).__name__, e,
                )
