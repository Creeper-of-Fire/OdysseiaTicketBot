"""bottle panel + 所有 ephemeral views / modals。

设计:
- BottlePanelView:常驻,timeout=None,只放 1 个用户入口按钮 + 1 个 admin 配置提示按钮。
- BottleEntryView:用户点入口后 bot 发的 ephemeral 私人面板,所有操作从这里进。
- BottleListView(PaginatedView):「我发的」/「我捞的」列表,待办 + 已结束两级。
- BottleDetailView:列表里选中某个瓶子后的详情 + 该状态下可用的操作。
- DrawBottleView:盲抽结果(认领 / 跳过 / 再捞一个)。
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
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Optional

import discord
from discord import ui

from utility.paginated_view import PaginatedView
from utility.permison import is_admin_check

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
    interaction: discord.Interaction, target_user_id: str, text: str
) -> bool:
    """给目标用户发 DM;成功返回 True,任何失败都返回 False(绝不抛)。

    通知失败不能影响已经成功的业务操作,也不能当内部错误处理 —— 用户只需要
    知道「已记录但没通知上」。discord.Forbidden / discord.NotFound 都是
    discord.HTTPException 子类,「对方关私信」「对方退服」都走同一条降级路径。
    """
    try:
        target = await interaction.client.fetch_user(int(target_user_id))
        await target.send(text)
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


def _dm_text(action: str, bottle: Bottle, actor: discord.abc.User) -> str:
    """三条 A 类 DM 的正文(拼装风格同 MessageModal:开头说明来源 + 结尾署名)。"""
    who = f"{actor.mention}({actor.display_name})"
    head = {
        "submit": f"💌 你在漂流瓶里许的愿「{bottle.title}」被 {who} 标记为做完了。",
        "reject": f"💌 你认领的心愿「{bottle.title}」被 {who} 打回了。",
        "complete": f"💌 你认领的心愿「{bottle.title}」已被 {who} 确认完成。",
    }[action]
    return f"{head}\n\n到服务器里打开漂流瓶面板就能处理。\n\n—— 来自漂流瓶"


def _released_status(bottle: Bottle, pool: str) -> tuple[str, str]:
    """许愿者视角的 (短标签, 详情文案)。纯展示语义,权限判定一律走 can_*。"""
    if pool == "available":
        return "🌊 海里", "还没人捞"
    if pool == "claimed":
        who = f"<@{bottle.claimer_id}>" if bottle.claimer_id else "某人"
        if bottle.submitted_at is not None:
            return "⏳ 待确认", f"{who} 说做完了 · {_rel_dt(bottle.submitted_at)}"
        return "🤝 认领中", f"被 {who} 认领 · {_rel_dt(bottle.claimed_at)}"
    if pool == "completed":
        return "✅ 已完成", "已完成"
    if bottle.withdrawn_at is not None:
        return "🗑️ 已撤回", "你已撤回"
    return "🗑️ 已过期", "管理员已过期"


def _claimed_status(bottle: Bottle, pool: str, user_id: str) -> tuple[str, str]:
    """认领者视角的 (短标签, 详情文案)。纯展示语义,权限判定一律走 can_*。

    「曾认领」只在瓶子尘埃落定后出现(completed / expired 池),措辞刻意不猜
    「超时回海」还是「你放弃了」—— 契约里没有字段记录原因,猜就是编造真相。
    """
    if pool == "claimed":
        if bottle.submitted_at is not None:
            return "⏳ 待确认", f"已提交,等 <@{bottle.author_id}> 确认"
        return "🤝 我认领中", f"我认领中 · {_rel_dt(bottle.claimed_at)}"
    if pool == "completed" and bottle.claimer_id == user_id:
        return "✅ 已完成", f"<@{bottle.author_id}> 已确认"
    return "🕓 曾认领", "已经不在你手上了"


def _draw_embed(bottle: Bottle, counts: dict[str, int]) -> discord.Embed:
    """打捞结果 embed(首次打捞与「再捞一个」共用)。"""
    embed = discord.Embed(
        title=f"🎣 捡到一个瓶子: {bottle.title}",
        description=bottle.content,
        color=discord.Color.blue(),
    )
    embed.add_field(name="发布者", value=f"<@{bottle.author_id}>", inline=True)
    embed.add_field(
        name="认领时限", value=f"{bottle.claim_deadline_days} 天", inline=True,
    )
    embed.add_field(name="海里库存", value=f"还有 {counts['available']} 个瓶子", inline=True)
    embed.set_footer(text=f"ID: {bottle.id}")
    return embed


# ============= 常驻 Panel View =============

class BottlePanelView(ui.View):
    """常驻 panel 视图(timeout=None)。

    2 个按钮:
    - 🌊 我的漂流瓶:所有用户入口,点开一条 ephemeral 私人面板
    - ⚙️ 配置:给 admin 的 toml 命令提示
    """

    def __init__(self, cog: "BottleSystemCog"):
        super().__init__(timeout=None)
        self.cog = cog

    @ui.button(
        label="🌊 我的漂流瓶",
        style=discord.ButtonStyle.primary,
        custom_id="bottle:open_panel",
    )
    async def open_panel_button(self, interaction: discord.Interaction, _: ui.Button):
        await send_private_panel(interaction, self.cog, interaction.guild_id)

    @ui.button(
        label="⚙️ 配置",
        style=discord.ButtonStyle.secondary,
        custom_id="bottle:config_help",
    )
    async def config_help_button(self, interaction: discord.Interaction, _: ui.Button):
        """给 admin 提示 toml 配置命令;非管理员点了只会看到拒绝提示。"""
        if interaction.guild_id is None:
            await interaction.response.send_message("❌ 只能在服务器中使用。", ephemeral=True)
            return
        # 判据与命令侧一致:走 utility.permison 的 is_admin_check(基于 config 的
        # ADMIN_USER_IDS / ADMIN_ROLE_IDS / SUPER_ADMIN_USER_IDS),不用 Discord 权限位。
        # 之前用 guild_permissions.manage_channels,有 admin 身份但没该权限位的人被挡住。
        if not is_admin_check(interaction):
            await interaction.response.send_message(
                "❌ **权限不足**\n这个按钮需要**管理员**权限。", ephemeral=True,
            )
            return
        # 刻意只写本地名:命令前缀会改,本地名不会(AGENTS.md 命令命名约定)。
        await interaction.response.send_message(
            (
                "📦 **漂流瓶配置管理**\n\n"
                "以下命令都在「漂流瓶管理」命令组下:\n"
                "• 「上传配置」— 上传新的 toml(需要 SHA-256 校验)\n"
                "• 「下载配置」— 下载当前 toml + 教程\n"
                "• 「查看配置哈希」— 查看当前 SHA-256\n\n"
                "完整字段说明见「下载配置」附带的教程文档。"
            ),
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

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """补齐 user_id / message 引用(cog 只传 (cog, guild_id) 时用得到)。"""
        if self.user_id is None:
            self.user_id = str(interaction.user.id)
        if self.message is None:
            self.message = interaction.message
        return True

    async def _rebuild(self) -> None:
        """重新统计「我发的 / 我捞的」数量(每次进出面板都刷新)。"""
        if self.user_id is None:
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
            bottle = await svc.pick_random_available(exclude_author_id=self.user_id)
            counts = svc.get_counts()
        except Exception as e:
            await _report(
                interaction, error_feedback(e, f"打捞失败 guild={self.guild_id}"),
            )
            return

        if bottle is None:
            await _report(interaction, "🌊 海里目前没有瓶子。")
            return

        self.stop()
        view = DrawBottleView(self.cog, self.guild_id, bottle.id)
        await _take_over(interaction, view, [_draw_embed(bottle, counts)])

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
    「我捞的」只来自 get_my_claimed 的 claimed / completed / expired 三个池,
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
        done_pools = ("completed", "expired")

        self._done_count = sum(len(groups.get(k, [])) for k in done_pools)

        items: list[tuple[Bottle, str]] = []
        for key in todo_pools if self.scope == "todo" else done_pools:
            for b in groups.get(key, []):
                # 我捞的 · 待办:只留我现在真的持有的
                if self.mode == "claimed" and key == "claimed" and b.claimer_id != self.user_id:
                    continue
                items.append((b, key))
        return items

    def _status(self, bottle: Bottle, pool: str) -> tuple[str, str]:
        if self.mode == "released":
            return _released_status(bottle, pool)
        return _claimed_status(bottle, pool, self.user_id)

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
                label = f"{bottle.title} · {self._status(bottle, pool)[0]}"
                # discord SelectOption.label 上限 100 字符
                options.append(discord.SelectOption(label=label[:100], value=bottle.id))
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
        await self._update_data()
        await self._rebuild_view()
        await _take_over(interaction, self, self.embeds_to_send)

    # ----- 交互路由 -----

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        custom_id = (interaction.data or {}).get("custom_id") or ""
        try:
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

    def _build_embed(self, bottle: Bottle, pool: str) -> discord.Embed:
        if self.mode == "released":
            head = f"📮「{bottle.title}」"
            short, detail = _released_status(bottle, pool)
        else:
            head = f"🎣「{bottle.title}」"
            short, detail = _claimed_status(bottle, pool, self.user_id)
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
        embed = self._build_embed(*found)
        self._add_buttons(*found)
        await _take_over(interaction, self, [embed])

    # ----- 交互路由 -----

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        custom_id = (interaction.data or {}).get("custom_id") or ""
        try:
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
            notified = await _send_dm(
                interaction, target_id, _dm_text(action, done, interaction.user),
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
        await interaction.response.send_modal(MessageModal(target_user_id=target_id))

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
            )
        except Exception as e:
            self._disable()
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
        self._disable()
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
        self._disable()
        await interaction.response.edit_message(
            embed=discord.Embed(
                title="已取消", description="瓶子未投放。",
                color=discord.Color.greyple(),
            ),
            view=self,
        )

    async def on_timeout(self):
        await _disable_and_edit_on_timeout(self, self.message, "PublishConfirmView")


# ============= 打捞 View(认领 / 跳过 / 再捞一个) =============

class DrawBottleView(ui.View):
    """打捞到的瓶子 ephemeral view:认领 / 跳过 / 再捞一个。

    跳过只锁住当前瓶子(认领 / 跳过置灰),保留「再捞一个」——否则用户跳过一个瓶子
    就只能回面板重新打捞,而且很可能重复捞到同一个。
    """

    def __init__(self, cog: "BottleSystemCog", guild_id: int, bottle_id: str):
        super().__init__(timeout=_PANEL_TIMEOUT)
        self.cog = cog
        self.guild_id = guild_id
        self.bottle_id = bottle_id
        self.seen_ids: set[str] = {bottle_id}  # 本 view 已展示过的瓶子,再捞时排除
        self._resolved = False  # view 已终结:认领完成 / 海里空了 / 出错
        self._skipped = False   # 当前瓶子已被跳过
        self.message: Optional[discord.Message] = None

    def _disable(self):
        for child in self.children:
            child.disabled = True
        self._resolved = True

    def _lock_current(self):
        """跳过当前瓶子:认领 / 跳过置灰,「再捞一个」保持可用。"""
        self.claim.disabled = True
        self.skip.disabled = True
        self._skipped = True

    @ui.button(label="🤝 认领", style=discord.ButtonStyle.success)
    async def claim(self, interaction: discord.Interaction, _: ui.Button):
        if self._resolved or self._skipped:
            await interaction.response.send_message("这个操作已经处理过了。", ephemeral=True)
            return
        try:
            bottle = await self.cog.service_for(self.guild_id).claim(
                claimer_id=str(interaction.user.id),
                bottle_id=self.bottle_id,
            )
        except Exception as e:
            self._disable()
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

        self._disable()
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

    @ui.button(label="⏭️ 跳过", style=discord.ButtonStyle.secondary)
    async def skip(self, interaction: discord.Interaction, _: ui.Button):
        if self._resolved or self._skipped:
            await interaction.response.send_message("这个操作已经处理过了。", ephemeral=True)
            return
        self._lock_current()
        await interaction.response.edit_message(
            embed=discord.Embed(
                title="⏭️ 已跳过",
                description="瓶子仍在海里,别人可能捞到。\n想换一个可以点「🎣 再捞一个」。",
                color=discord.Color.greyple(),
            ),
            view=self,
        )

    @ui.button(label="🎣 再捞一个", style=discord.ButtonStyle.primary)
    async def redraw(self, interaction: discord.Interaction, _: ui.Button):
        if self._resolved:
            await interaction.response.send_message("这个操作已经处理过了。", ephemeral=True)
            return
        await interaction.response.defer()
        try:
            svc = self.cog.service_for(self.guild_id)
            bottle = await svc.pick_random_available(
                exclude_author_id=str(interaction.user.id),
                exclude_ids=self.seen_ids,
            )
            counts = svc.get_counts()
        except Exception as e:
            await _report(
                interaction, error_feedback(e, f"再捞一个失败 guild={self.guild_id}"),
            )
            return

        if bottle is None:
            self._disable()
            await interaction.edit_original_response(
                embed=discord.Embed(
                    title="🌊 海里已经没有瓶子了",
                    description="本轮已看过海里现有的全部瓶子。",
                    color=discord.Color.greyple(),
                ),
                view=self,
            )
            return

        self.bottle_id = bottle.id
        self.seen_ids.add(bottle.id)
        self._skipped = False
        self.claim.disabled = False
        self.skip.disabled = False
        await interaction.edit_original_response(
            embed=_draw_embed(bottle, counts), view=self,
        )

    async def on_timeout(self):
        await _disable_and_edit_on_timeout(self, self.message, "DrawBottleView")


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

    def __init__(self, target_user_id: str):
        super().__init__(timeout=300)
        self.target_user_id = target_user_id

    async def on_submit(self, interaction: discord.Interaction):
        content = self.message_input.component.value.strip()
        if not content:
            await interaction.response.send_message("❌ 消息内容不能为空。", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        # 取对方用户对象
        try:
            target = await interaction.client.fetch_user(int(self.target_user_id))
        except (ValueError, discord.NotFound):
            await interaction.followup.send(
                "❌ 找不到对方(可能已不在服务器,或 ID 无效)。", ephemeral=True
            )
            return
        except Exception as e:
            await interaction.followup.send(
                error_feedback(e, f"拉取用户信息失败 target={self.target_user_id}"),
                ephemeral=True,
            )
            return

        # 拼 DM 内容——开头说明来源 + 原文
        sender = interaction.user
        dm_text = (
            f"💌 你在漂流瓶里收到一条来自 {sender.mention}({sender.display_name}) 的消息:\n\n"
            f"{content}\n\n"
            f"—— 来自漂流瓶"
        )
        try:
            await target.send(dm_text)
        except discord.Forbidden:
            await interaction.followup.send(
                f"❌ 无法送达 DM 给 {target.mention}。\n\n"
                f"可能原因:\n"
                f"• 对方在 discord 设置里**关闭了**'允许来自服务器成员的私信'\n"
                f"• 你不是对方的好友(对方可能开启了'仅好友可私信')\n\n"
                f"请联系对方调整隐私设置后再试。",
                ephemeral=True,
            )
            return
        except Exception as e:
            await interaction.followup.send(
                error_feedback(e, f"DM 发送失败 target={self.target_user_id}"),
                ephemeral=True,
            )
            return

        await interaction.followup.send(
            f"✅ 已 DM 给 {target.mention}。",
            ephemeral=True,
        )
