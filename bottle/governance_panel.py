"""「⚙️ 规则与管理」面板:公开只读规则 + 个人额度 + 风纪日常操作 + 管理员配置提示。

三层权限(每次点击都**重新校验**,渲染时的可见性只是提示,不是门禁):

- **普通成员**:全局实时规则 + 本人状态与剩余额度。
- **风纪委员**(`cog.can_moderate`):额外看到风纪概况 + 近期案卷 / 成员管理(查询与拉黑)/ 下架瓶子(含完整预览)。
- **顶层管理员**(`is_admin_check`):额外看到「📦 TOML 配置说明」。

交互约定:
- 绝不在下拉框选人后立刻弹 Modal —— 一律先展示该成员或瓶子的完整预览信息,由风纪确认后再点按钮执行。
- 视图切换前必须先 stop() 旧视图(同 bottle/panel.py)。
- 禁用组件一律 `for child in self.children: child.disabled = True` —— discord.py 的 ui.View 没有 disable_all_items()。
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Optional

import discord
from discord import ui

from governance.policy import format_public_policy, format_user_status
from utility.paginated_view import PaginatedView
from utility.permison import is_admin_check

from .bottle_config import BottleConfigError
from .panel import (
    _PANEL_TIMEOUT,
    _disable_and_edit_on_timeout,
    _ephemeral_kwargs,
    _format_dt,
    _report,
    error_feedback,
)
from .service import MANUAL_BAN_MAX_DAYS, MANUAL_BAN_MIN_DAYS

if TYPE_CHECKING:
    from .BottleSystemCog import BottleSystemCog

logger = logging.getLogger(__name__)

# Discord 下拉框最多 25 个选项;分页视图每页固定 10 条(与 BottleListView 同架构,
# 永远不往 Embed 正文堆全员名单,也永远不因为 25 条截断丢掉后面的记录)。
_MAX_SELECT_OPTIONS = 25
_ITEMS_PER_PAGE = 10

_TOML_HELP_TEXT = (
    "📦 **漂流瓶配置管理**\n\n"
    "以下命令都在「漂流瓶管理」命令组下:\n"
    "• 「上传配置」— 上传新的 toml(需要 SHA-256 校验)\n"
    "• 「下载配置」— 下载当前 toml + 教程\n"
    "• 「查看配置哈希」— 查看当前 SHA-256\n\n"
    "完整字段说明见「下载配置」附带的教程文档。"
)

_NO_MOD_PERMISSION = "❌ **权限不足**\n这个操作需要**风纪委员**或**管理员**权限。"

_POOL_LABELS = {
    "available": "海里",
    "claimed": "认领中",
    "completed": "已完成",
    "dormant": "沉睡",
    "expired": "已过期",
}


# ============= 公共工具 =============

def _joined_at(interaction: discord.Interaction):
    """取交互者的入服时间(拿不到就 None,service 不会因此拦人)。"""
    return getattr(interaction.user, "joined_at", None)


async def _show(
    interaction: discord.Interaction,
    view: ui.View,
    embeds: list[discord.Embed],
) -> None:
    """在**已有私人 ephemeral 消息**里切换视图(首次从公开面板打开必须走 view.send)。

    discord.py 2.7.1 中 `interaction.response.edit_message()` / `send_message()`
    返回的是 `InteractionCallbackResponse`(没有 `.edit()` 方法),不能赋给 `view.message`,
    否则 on_timeout 会抛 AttributeError:
    - 已 defer 时走 `edit_original_response`,其返回值是 `InteractionMessage`(可 edit);
    - 未 defer 且来自私人消息按钮时,先 `edit_message`,再存 `interaction.message`。
    """
    if interaction.response.is_done():
        view.message = await interaction.edit_original_response(  # type: ignore[attr-defined]
            embeds=embeds, view=view,
        )
        return
    if interaction.message is not None:
        await interaction.response.edit_message(embeds=embeds, view=view)
        view.message = interaction.message  # type: ignore[attr-defined]
        return
    await interaction.response.send_message(
        embeds=embeds, view=view, **_ephemeral_kwargs(interaction),
    )
    view.message = await interaction.original_response()  # type: ignore[attr-defined]


def _case_state_label(case) -> str:
    if case.revoked_as_false_positive:
        return "已撤销(误判)"
    return "已撤销" if case.revoked else "生效中"


def _case_label(case) -> str:
    # SelectOption.label 不解析 <@id> mention,改用中文状态标签。
    return f"{case.title} · {_case_state_label(case)} · {case.case_id[:8]}"[:100]


def _case_detail_embed(case) -> discord.Embed:
    """案卷详情:**完整举报人 ID + 理由 + 时间**。

    这份内容只给风纪 / 管理员看 —— 被拉黑者拿到的任何文案都不含举报人信息。
    """
    embed = discord.Embed(
        title=f"📋 案卷 {case.case_id[:8]}",
        description=(
            f"**瓶子**:{case.title}\n"
            f"**作者**:<@{case.author_id}>\n"
            f"**瓶子 ID**:{case.target_id}\n"
            f"**触发阈值**:{case.threshold_k} 人\n"
            f"**拉黑时长**:{case.penalty_days} 天,到期 {_format_dt(case.ban_until)}\n"
            f"**建档**:{_format_dt(case.created_at)}\n"
            f"**留档至**:{_format_dt(case.retention_until)}\n"
            f"**状态**:{_case_state_label(case)}"
        ),
        color=discord.Color.orange(),
    )
    snapshot = case.content
    if len(snapshot) > 1000:
        snapshot = snapshot[:999] + "…"
    embed.add_field(name="原文快照", value=f"> {snapshot}"[:1024], inline=False)

    reporters = "\n".join(
        f"• <@{r.reporter_id}> — {r.reason} · {_format_dt(r.reported_at)}"
        for r in case.reporters
    ) or "(无)"
    embed.add_field(
        name=f"举报人({len(case.reporters)})", value=reporters[:1024], inline=False,
    )
    embed.set_footer(text=f"案卷 ID: {case.case_id}")
    return embed


def _bottle_preview_embed(pool: str, bottle) -> discord.Embed:
    """风纪下架前的瓶子完整预览卡片。"""
    state = _POOL_LABELS.get(pool, pool)
    if pool == "claimed" and bottle.submitted_at is not None:
        state = "待确认"
    elif pool == "expired" and bottle.withdrawn_at is not None:
        state = "已撤回"

    lines = [
        f"**标题**:{bottle.title}",
        f"**作者**:<@{bottle.author_id}>",
        f"**当前状态**:{state}",
        f"**发布时间**:{_format_dt(bottle.created_at)}",
    ]
    if bottle.claimer_id:
        lines.append(f"**当前认领者**:<@{bottle.claimer_id}>")
    if bottle.reports:
        lines.append(f"**当前已收举报**:{len(bottle.reports)} 人")

    embed = discord.Embed(
        title="🔎 瓶子预览(请确认后再下架)",
        description="\n".join(lines),
        color=discord.Color.orange(),
    )
    content = bottle.content or "(空)"
    if len(content) > 1000:
        content = content[:999] + "…"
    embed.add_field(name="正文内容", value=f"> {content}"[:1024], inline=False)
    embed.set_footer(text=f"瓶子 ID: {bottle.id}")
    return embed


# ============= 主视图 =============

class BottleGovernanceView(ui.View):
    """「⚙️ 规则与管理」主视图(所有人可进,内容按权限分层)。"""

    def __init__(self, cog: "BottleSystemCog", guild_id: int, user_id: str):
        super().__init__(timeout=_PANEL_TIMEOUT)
        self.cog = cog
        self.guild_id = guild_id
        self.user_id = user_id
        self.message: Optional[discord.Message] = None
        self._is_moderator = False
        self._is_admin = False

    # ----- 渲染 -----

    def _add_items(self) -> None:
        self.clear_items()
        self.add_item(ui.Button(
            label="🔄 刷新", style=discord.ButtonStyle.secondary,
            custom_id="gov:refresh", row=0,
        ))
        if self._is_moderator:
            self.add_item(ui.Button(
                label="📋 近期案卷", style=discord.ButtonStyle.primary,
                custom_id="gov:cases", row=1,
            ))
            self.add_item(ui.Button(
                label="👤 成员管理", style=discord.ButtonStyle.primary,
                custom_id="gov:members", row=1,
            ))
            self.add_item(ui.Button(
                label="🗑️ 下架瓶子", style=discord.ButtonStyle.danger,
                custom_id="gov:remove", row=1,
            ))
        if self._is_admin:
            self.add_item(ui.Button(
                label="📦 TOML 配置说明", style=discord.ButtonStyle.secondary,
                custom_id="gov:toml", row=2,
            ))

    async def _build_embeds(self, interaction: discord.Interaction) -> list[discord.Embed]:
        svc = self.cog.service_for(self.guild_id)
        snapshot, effective = await svc.get_policy_snapshot()
        gov = svc.config.governance

        public_embed = discord.Embed(
            title="⚙️ 漂流瓶规则与管理",
            description=format_public_policy(
                snapshot, effective, gov, max_held_hard_cap=svc.config.max_held_per_user,
            ),
            color=discord.Color.blurple(),
        )
        status = await svc.get_user_status(
            self.user_id, member_joined_at=_joined_at(interaction),
        )
        status_embed = discord.Embed(
            title="👤 我的状态与额度",
            description=format_user_status(status, effective, gov),
            color=discord.Color.red() if status.is_banned else discord.Color.green(),
        )
        embeds = [public_embed, status_embed]

        if self._is_moderator:
            overview = await svc.get_moderation_overview()
            embeds.append(discord.Embed(
                title="🛡️ 风纪概况",
                description=(
                    f"当前黑名单人数:**{overview['active_bans']}** 人\n"
                    f"举报权暂停中:**{overview['report_mutes']}** 人\n"
                    f"留档中的案卷:**{overview['cases']}** 宗\n"
                    f"滚动窗口:{gov.rolling_window_days} 天"
                ),
                color=discord.Color.dark_red(),
            ))
        return embeds

    async def send(self, interaction: discord.Interaction) -> None:
        """首次发送一条新的 ephemeral 面板(从公开面板按钮进入时调用,已 defer thinking=True)。"""
        self._is_moderator = self.cog.can_moderate(interaction, self.guild_id)
        self._is_admin = is_admin_check(interaction)
        self._add_items()
        embeds = await self._build_embeds(interaction)
        self.message = await interaction.followup.send(
            embeds=embeds, view=self, **_ephemeral_kwargs(interaction),
        )

    async def show(self, interaction: discord.Interaction) -> None:
        """接管当前私人 ephemeral 消息(调用方必须已经 stop() 掉旧视图)。"""
        self._is_moderator = self.cog.can_moderate(interaction, self.guild_id)
        self._is_admin = is_admin_check(interaction)
        self._add_items()
        await _show(interaction, self, await self._build_embeds(interaction))

    async def _rebuild(self, interaction: discord.Interaction) -> None:
        """刷新:同一个视图实例重画(不换视图,不需要 stop)。"""
        self._is_moderator = self.cog.can_moderate(interaction, self.guild_id)
        self._is_admin = is_admin_check(interaction)
        self._add_items()
        await _show(interaction, self, await self._build_embeds(interaction))

    # ----- 路由(每次点击都重新校验权限) -----

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        custom_id = (interaction.data or {}).get("custom_id") or ""
        try:
            if custom_id == "gov:refresh":
                await self._rebuild(interaction)
                return False
            if custom_id == "gov:toml":
                if not is_admin_check(interaction):
                    await _report(interaction, _NO_MOD_PERMISSION)
                    return False
                await interaction.response.send_message(
                    _TOML_HELP_TEXT, **_ephemeral_kwargs(interaction),
                )
                return False
            if custom_id in ("gov:cases", "gov:members", "gov:remove"):
                if not self.cog.can_moderate(interaction, self.guild_id):
                    await _report(interaction, _NO_MOD_PERMISSION)
                    return False
                await self._open_sub(interaction, custom_id)
                return False
        except Exception as e:
            await _report(
                interaction,
                error_feedback(e, f"规则面板操作失败 guild={self.guild_id} id={custom_id}"),
            )
            return False

        logger.warning("BottleGovernanceView 收到未识别的 custom_id=%r", custom_id)
        await _report(interaction, "❌ 这个按钮已经失效,请重新打开面板。")
        return False

    async def _open_sub(self, interaction: discord.Interaction, custom_id: str) -> None:
        if custom_id == "gov:remove":
            await interaction.response.send_modal(
                SearchBottleModal(self.cog, self.guild_id, self.user_id)
            )
            return
        self.stop()
        if custom_id == "gov:cases":
            view: ui.View = CaseListView(self.cog, self.guild_id, self.user_id)
        else:
            view = MemberManageSelectView(self.cog, self.guild_id, self.user_id)
        await view.show(interaction)  # type: ignore[attr-defined]

    async def on_timeout(self):
        await _disable_and_edit_on_timeout(self, self.message, "BottleGovernanceView")


# ============= 近期案卷 =============

class CaseListView(PaginatedView):
    """近期留档案卷分页列表(复用 PaginatedView,每页 10 条,支持翻页与跳页)。"""

    def __init__(self, cog: "BottleSystemCog", guild_id: int, user_id: str, page: int = 0):
        super().__init__(
            all_items_provider=self._provide_items,
            items_per_page=_ITEMS_PER_PAGE,
            timeout=_PANEL_TIMEOUT,
        )
        self.cog = cog
        self.guild_id = guild_id
        self.user_id = user_id
        self.page = page

    async def _provide_items(self) -> list:
        svc = self.cog.service_for(self.guild_id)
        return await svc.list_recent_cases(limit=None)

    async def _rebuild_view(self) -> None:
        self.clear_items()
        page_cases = self.get_page_items()
        if page_cases:
            self.add_item(ui.Select(
                placeholder="选一宗案卷查看详情",
                options=[
                    discord.SelectOption(label=_case_label(c), value=c.case_id)
                    for c in page_cases
                ],
                custom_id="case:pick",
                row=0,
            ))
        self.add_item(ui.Button(
            label="◀ 返回", style=discord.ButtonStyle.secondary,
            custom_id="case:back", row=3,
        ))
        self._add_pagination_buttons(row=4)

        self.embed = discord.Embed(
            title=f"📋 近期案卷 · 共 {len(self.all_items)} 宗",
            description=(
                "在下面的下拉框里选一宗查看原文快照与举报人记录。"
                if self.all_items
                else "当前没有留档中的案卷。"
            ),
            color=discord.Color.orange(),
        )

    async def show(self, interaction: discord.Interaction) -> None:
        await self._update_data()
        await self._rebuild_view()
        await _show(interaction, self, self.embeds_to_send)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        custom_id = (interaction.data or {}).get("custom_id") or ""
        try:
            if not self.cog.can_moderate(interaction, self.guild_id):
                await _report(interaction, _NO_MOD_PERMISSION)
                return False
            if custom_id.startswith("page_"):
                await self._handle_pagination(interaction)
                return False
            if custom_id == "case:back":
                self.stop()
                await BottleGovernanceView(
                    self.cog, self.guild_id, self.user_id
                ).show(interaction)
                return False
            if custom_id == "case:pick":
                values = (interaction.data or {}).get("values") or []
                case_id = values[0] if values else None
                if not case_id:
                    await _report(interaction, "❌ 没有选中任何案卷。")
                    return False
                self.stop()
                await CaseDetailView(
                    self.cog, self.guild_id, self.user_id, case_id
                ).show(interaction)
                return False
        except Exception as e:
            await _report(
                interaction, error_feedback(e, f"案卷列表操作失败 guild={self.guild_id}"),
            )
            return False
        await _report(interaction, "❌ 这个按钮已经失效,请重新打开面板。")
        return False

    async def on_timeout(self):
        await _disable_and_edit_on_timeout(self, self.message, "CaseListView")


class CaseDetailView(ui.View):
    """案卷详情 + 误判撤销(二次确认)/ 提前移出黑名单。"""

    def __init__(
        self, cog: "BottleSystemCog", guild_id: int, user_id: str, case_id: str
    ):
        super().__init__(timeout=_PANEL_TIMEOUT)
        self.cog = cog
        self.guild_id = guild_id
        self.user_id = user_id
        self.case_id = case_id
        self.message: Optional[discord.Message] = None
        self._confirming = False

    def _add_items(self, case) -> None:
        self.clear_items()
        if not case.revoked:
            if self._confirming:
                self.add_item(ui.Button(
                    label="✅ 确认误判撤销并移出黑名单", style=discord.ButtonStyle.danger,
                    custom_id="detail:revoke_confirm", row=0,
                ))
                self.add_item(ui.Button(
                    label="↩️ 取消", style=discord.ButtonStyle.secondary,
                    custom_id="detail:revoke_cancel", row=0,
                ))
            else:
                self.add_item(ui.Button(
                    label="⚠️ 误判撤销并移出黑名单", style=discord.ButtonStyle.danger,
                    custom_id="detail:revoke", row=0,
                ))
        self.add_item(ui.Button(
            label="🔓 提前移出黑名单", style=discord.ButtonStyle.primary,
            custom_id="detail:unban", row=1,
        ))
        self.add_item(ui.Button(
            label="◀ 返回", style=discord.ButtonStyle.secondary,
            custom_id="detail:back", row=1,
        ))

    async def show(self, interaction: discord.Interaction) -> None:
        svc = self.cog.service_for(self.guild_id)
        case = await svc.get_case(self.case_id)
        if case is None:
            self.stop()
            await CaseListView(self.cog, self.guild_id, self.user_id).show(interaction)
            return
        self._add_items(case)
        embeds = [_case_detail_embed(case)]
        if self._confirming:
            involved = ", ".join(f"<@{r.reporter_id}>" for r in case.reporters) or "无"
            embeds.append(discord.Embed(
                title="⚠️ 二次确认",
                description=(
                    "撤销后:作者污点清零、立刻解除该案卷带来的拉黑,"
                    "**所有举报人都会被记一次误报**;"
                    "误报达阈值的举报人会被自动暂停举报权。\n"
                    f"涉及的举报人:{involved}"
                ),
                color=discord.Color.red(),
            ))
        await _show(interaction, self, embeds)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        custom_id = (interaction.data or {}).get("custom_id") or ""
        try:
            if not self.cog.can_moderate(interaction, self.guild_id):
                await _report(interaction, _NO_MOD_PERMISSION)
                return False
            if custom_id == "detail:back":
                self.stop()
                await CaseListView(self.cog, self.guild_id, self.user_id).show(interaction)
                return False
            if custom_id == "detail:revoke":
                self._confirming = True
                await self.show(interaction)
                return False
            if custom_id == "detail:revoke_cancel":
                self._confirming = False
                await self.show(interaction)
                return False
            if custom_id == "detail:revoke_confirm":
                await self._revoke(interaction)
                return False
            if custom_id == "detail:unban":
                await self._unban(interaction)
                return False
        except Exception as e:
            await _report(
                interaction, error_feedback(e, f"案卷详情操作失败 case={self.case_id}"),
            )
            return False
        await _report(interaction, "❌ 这个按钮已经失效,请重新打开面板。")
        return False

    async def _revoke(self, interaction: discord.Interaction) -> None:
        # 先 defer 解除 3 秒限制:后续会连发 DM + 留档 + 可能的异常告警。
        await interaction.response.defer()
        svc = self.cog.service_for(self.guild_id)
        result = await svc.revoke_case(
            case_id=self.case_id, actor_id=str(interaction.user.id), as_false_positive=True,
        )
        self._confirming = False
        if result is None:
            await _report(interaction, "❌ 这宗案卷已经不在留档期内了。")
            return
        await self.cog.notify_revoke(self.guild_id, result, str(interaction.user.id))
        await self.show(interaction)
        involved = ", ".join(f"<@{r.reporter_id}>" for r in result.case.reporters) or "无"
        muted = (
            "、".join(f"<@{m.user_id}>" for m in result.newly_muted)
            if result.newly_muted
            else "无"
        )
        await _report(
            interaction,
            f"✅ 已撤销案卷并将作者移出黑名单。涉及的举报人:{involved};"
            f"本次被自动暂停举报权:{muted}。",
        )

    async def _unban(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        svc = self.cog.service_for(self.guild_id)
        case = await svc.get_case(self.case_id)
        if case is None:
            await _report(interaction, "❌ 这宗案卷已经不在留档期内了。")
            return
        lifted = await svc.unban_user(target_user_id=case.author_id)
        await self.cog.notify_unban(
            self.guild_id, case.author_id, str(interaction.user.id), lifted,
        )
        await self.show(interaction)
        await _report(
            interaction,
            "✅ 已提前移出黑名单(案卷污点保留)。" if lifted else "ℹ️ 该作者当前不在黑名单中。",
        )

    async def on_timeout(self):
        await _disable_and_edit_on_timeout(self, self.message, "CaseDetailView")


# ============= 成员管理(先查看记录,再手动点击拉黑 / 移出黑名单) =============

class MemberManageSelectView(PaginatedView):
    """成员管理入口(复用 PaginatedView):分页黑名单下拉筛选 + 全服成员搜索。

    - 正文**绝不堆砌全员清单**(防超字限),只显示当前黑名单人数与简短提示;
    - Row 0(有黑名单时):当前页的黑名单成员下拉框(每页 10 条,支持翻页 / 跳页);
    - Row 1:全服成员选择器,用于查任意成员记录或手动拉黑;
    - Row 3:返回按钮;Row 4:PaginatedView 翻页按钮;
    - 两条路径都先进入 MemberDetailView 查看完整记录,绝不选完直接弹操作窗。
    """

    def __init__(self, cog: "BottleSystemCog", guild_id: int, user_id: str, page: int = 0):
        super().__init__(
            all_items_provider=self._provide_items,
            items_per_page=_ITEMS_PER_PAGE,
            timeout=_PANEL_TIMEOUT,
        )
        self.cog = cog
        self.guild_id = guild_id
        self.user_id = user_id
        self.page = page
        self._guild: Optional[discord.Guild] = None

    async def _provide_items(self) -> list:
        svc = self.cog.service_for(self.guild_id)
        return await svc.list_active_bans(limit=None)

    def _display_name(self, user_id: str) -> str:
        guild = self._guild
        if guild is not None and user_id.isdigit():
            member = guild.get_member(int(user_id))
            if member is not None:
                return member.display_name
        return f"用户 {user_id}"

    async def _rebuild_view(self) -> None:
        self.clear_items()
        page_bans = self.get_page_items()
        if page_bans:
            options = []
            for ban in page_bans:
                name = self._display_name(ban.user_id)
                label = f"🚫 {name} · {ban.reason}"[:100]
                options.append(discord.SelectOption(
                    label=label,
                    value=ban.user_id,
                    description=f"ID: {ban.user_id}"[:100],
                ))
            self.add_item(ui.Select(
                placeholder=f"从黑名单中选择成员(第 {self.page + 1}/{max(self.total_pages, 1)} 页)",
                options=options,
                custom_id="member:pick_banned",
                row=0,
            ))

        self.add_item(ui.UserSelect(
            placeholder="或搜索任意成员(查记录 / 手动拉黑)",
            custom_id="member:pick",
            row=1 if page_bans else 0,
        ))
        self.add_item(ui.Button(
            label="◀ 返回", style=discord.ButtonStyle.secondary,
            custom_id="member:back", row=3,
        ))
        self._add_pagination_buttons(row=4)

        if self.all_items:
            desc = (
                "上方下拉框按页筛选当前黑名单成员（查看记录或移出黑名单）；\n"
                "下方也可直接搜索服务器内任意成员。"
            )
        else:
            desc = "当前黑名单为空。可在下方选择任意成员查看记录或拉黑。"

        self.embed = discord.Embed(
            title=f"👤 成员管理 · 黑名单 {len(self.all_items)} 人",
            description=desc,
            color=discord.Color.blurple(),
        )

    async def show(self, interaction: discord.Interaction) -> None:
        self._guild = interaction.guild
        await self._update_data()
        await self._rebuild_view()
        await _show(interaction, self, self.embeds_to_send)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        self._guild = interaction.guild
        custom_id = (interaction.data or {}).get("custom_id") or ""
        try:
            if not self.cog.can_moderate(interaction, self.guild_id):
                await _report(interaction, _NO_MOD_PERMISSION)
                return False
            if custom_id.startswith("page_"):
                await self._handle_pagination(interaction)
                return False
            if custom_id == "member:back":
                self.stop()
                await BottleGovernanceView(
                    self.cog, self.guild_id, self.user_id
                ).show(interaction)
                return False
            if custom_id in ("member:pick", "member:pick_banned"):
                values = (interaction.data or {}).get("values") or []
                target_id = values[0] if values else None
                if not target_id:
                    await _report(interaction, "❌ 没有选中任何成员。")
                    return False
                self.stop()
                await MemberDetailView(
                    self.cog, self.guild_id, self.user_id, target_id
                ).show(interaction)
                return False
        except Exception as e:
            await _report(
                interaction, error_feedback(e, f"成员管理操作失败 guild={self.guild_id}"),
            )
            return False
        await _report(interaction, "❌ 这个按钮已经失效,请重新打开面板。")
        return False

    async def on_timeout(self):
        await _disable_and_edit_on_timeout(self, self.message, "MemberManageSelectView")


class MemberDetailView(ui.View):
    """展示成员完整风纪记录,由风纪确认后再点「🔨 拉黑」或「🔓 移出黑名单」。"""

    def __init__(
        self, cog: "BottleSystemCog", guild_id: int, user_id: str, target_id: str
    ):
        super().__init__(timeout=_PANEL_TIMEOUT)
        self.cog = cog
        self.guild_id = guild_id
        self.user_id = user_id
        self.target_id = target_id
        self.message: Optional[discord.Message] = None

    async def _build(self) -> tuple[list[discord.Embed], bool]:
        svc = self.cog.service_for(self.guild_id)
        record = await svc.get_user_record(self.target_id)
        gov = svc.config.governance
        if record.ban:
            ban_text = (
                f"🚫 黑名单中,解除时间 {_format_dt(record.ban.until)}\n"
                f"原因:{record.ban.reason}"
            )
        else:
            ban_text = "✅ 正常(未拉黑)"
        if record.report_mute:
            mute_text = (
                f"⚠️ 举报权暂停中,恢复时间 {_format_dt(record.report_mute.until)}\n"
                f"原因:{record.report_mute.reason}"
            )
        else:
            mute_text = "✅ 举报权正常"

        cases_text = "\n".join(
            f"• {_format_dt(c.created_at)} · {c.title} · {_case_state_label(c)}"
            for c in record.cases[:10]
        ) or "(无)"
        embed = discord.Embed(
            title="👤 成员风纪记录",
            description=(
                f"**对象**:<@{self.target_id}>\n\n"
                f"**黑名单状态**\n{ban_text}\n\n"
                f"**举报权**\n{mute_text}\n\n"
                f"**近 {gov.rolling_window_days} 天**:"
                f"有效违规 {record.violation_count} 次 · "
                f"误报 {record.false_report_count} 次"
            ),
            color=discord.Color.red() if record.ban else discord.Color.blurple(),
        )
        embed.add_field(
            name=f"案卷({len(record.cases)})", value=cases_text[:1024], inline=False,
        )
        return [embed], record.ban is not None

    async def show(self, interaction: discord.Interaction) -> None:
        embeds, is_banned = await self._build()
        self.clear_items()
        self.add_item(ui.Button(
            label="🔨 拉黑", style=discord.ButtonStyle.danger,
            custom_id="memberdetail:ban", row=0,
        ))
        self.add_item(ui.Button(
            label="🔓 移出黑名单", style=discord.ButtonStyle.primary,
            custom_id="memberdetail:unban", row=0, disabled=not is_banned,
        ))
        self.add_item(ui.Button(
            label="🔄 刷新", style=discord.ButtonStyle.secondary,
            custom_id="memberdetail:refresh", row=1,
        ))
        self.add_item(ui.Button(
            label="◀ 返回", style=discord.ButtonStyle.secondary,
            custom_id="memberdetail:back", row=1,
        ))
        await _show(interaction, self, embeds)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        custom_id = (interaction.data or {}).get("custom_id") or ""
        try:
            if not self.cog.can_moderate(interaction, self.guild_id):
                await _report(interaction, _NO_MOD_PERMISSION)
                return False
            if custom_id == "memberdetail:back":
                self.stop()
                await MemberManageSelectView(
                    self.cog, self.guild_id, self.user_id
                ).show(interaction)
                return False
            if custom_id == "memberdetail:refresh":
                await self.show(interaction)
                return False
            if custom_id == "memberdetail:ban":
                if self.target_id == str(interaction.user.id):
                    await _report(interaction, "❌ 不能拉黑自己。")
                    return False
                await interaction.response.send_modal(
                    ManualBanModal(self.cog, self.guild_id, self.target_id)
                )
                return False
            if custom_id == "memberdetail:unban":
                await interaction.response.defer()
                svc = self.cog.service_for(self.guild_id)
                lifted = await svc.unban_user(target_user_id=self.target_id)
                await self.cog.notify_unban(
                    self.guild_id, self.target_id, str(interaction.user.id), lifted,
                )
                await self.show(interaction)
                await _report(
                    interaction,
                    "✅ 已移出黑名单。" if lifted else "ℹ️ 该成员当前不在黑名单中。",
                )
                return False
        except Exception as e:
            await _report(
                interaction, error_feedback(e, f"成员记录操作失败 target={self.target_id}"),
            )
            return False
        await _report(interaction, "❌ 这个按钮已经失效,请重新打开面板。")
        return False

    async def on_timeout(self):
        await _disable_and_edit_on_timeout(self, self.message, "MemberDetailView")


class ManualBanModal(ui.Modal, title="加入漂流瓶黑名单"):
    """填拉黑天数与理由。可选携带 remove_bottle_id 实现「下架并拉黑作者」一步完成。"""

    days_input = ui.Label(
        text=f"拉黑天数({MANUAL_BAN_MIN_DAYS}~{MANUAL_BAN_MAX_DAYS})",
        component=ui.TextInput(max_length=3, placeholder="例如 7"),
    )
    reason_input = ui.Label(
        text="拉黑理由(会写进留档与当事人提示)",
        component=ui.TextInput(style=discord.TextStyle.paragraph, max_length=200),
    )

    def __init__(
        self,
        cog: "BottleSystemCog",
        guild_id: int,
        target_user_id: str,
        *,
        remove_bottle_id: str | None = None,
        parent_remove_view: "ModRemoveBottleView | None" = None,
    ):
        super().__init__(timeout=300)
        self.cog = cog
        self.guild_id = guild_id
        self.target_user_id = target_user_id
        self.remove_bottle_id = remove_bottle_id
        self._parent_remove_view = parent_remove_view

    async def on_submit(self, interaction: discord.Interaction):
        if not self.cog.can_moderate(interaction, self.guild_id):
            await interaction.response.send_message(
                _NO_MOD_PERMISSION, **_ephemeral_kwargs(interaction),
            )
            return
        try:
            days = int(self.days_input.component.value)
        except ValueError:
            await interaction.response.send_message(
                "❌ 天数格式错误:请填写整数。", **_ephemeral_kwargs(interaction),
            )
            return
        reason = self.reason_input.component.value.strip() or "风纪手动拉黑"

        await interaction.response.defer(**_ephemeral_kwargs(interaction))
        removed_bottle = None
        try:
            svc = self.cog.service_for(self.guild_id)
            if self.remove_bottle_id is not None:
                removed_bottle = await svc.remove_bottle(
                    bottle_id=self.remove_bottle_id, actor_is_moderator=True,
                )
            ban = await svc.manual_ban(
                target_user_id=self.target_user_id,
                days=days,
                reason=reason,
                actor_id=str(interaction.user.id),
            )
        except BottleConfigError:
            await interaction.followup.send(
                "❌ 本服务器漂流瓶未配置或配置非法。", **_ephemeral_kwargs(interaction),
            )
            return
        except Exception as e:
            await interaction.followup.send(
                error_feedback(e, f"拉黑操作失败 guild={self.guild_id}"),
                **_ephemeral_kwargs(interaction),
            )
            return

        if removed_bottle is not None:
            await self.cog.notify_audit(
                self.guild_id,
                title="🗑️ 漂流瓶彻底下架",
                color=discord.Color.orange(),
                fields=[
                    ("操作者", f"<@{interaction.user.id}> (`{interaction.user.id}`)", False),
                    ("作者", f"<@{removed_bottle.author_id}> (`{removed_bottle.author_id}`)", False),
                    ("涉及瓶子", f"{removed_bottle.title} (`{removed_bottle.id[:8]}`)", False),
                ],
                content_snapshot=removed_bottle.content,
                footer=f"瓶子 ID: {removed_bottle.id}",
            )
            parent = self._parent_remove_view
            if parent is not None:
                for child in parent.children:
                    child.disabled = True
                if parent.message is not None:
                    try:
                        await parent.message.edit(
                            embeds=[discord.Embed(
                                title="✅ 已下架并拉黑作者",
                                description=(
                                    f"瓶子「{removed_bottle.title}」已彻底移除。\n"
                                    f"作者 <@{self.target_user_id}> 已加入黑名单,解除时间 {_format_dt(ban.until)}。"
                                ),
                                color=discord.Color.green(),
                            )],
                            view=parent,
                        )
                    except discord.HTTPException:
                        logger.debug("更新下架预览消息失败", exc_info=True)

        await self.cog.notify_manual_ban(
            self.guild_id, ban, str(interaction.user.id), reason,
        )
        prefix = f"✅ 已彻底下架瓶子「{removed_bottle.title}」并" if removed_bottle else "✅ 已"
        await interaction.followup.send(
            f"{prefix}将 <@{self.target_user_id}> 加入黑名单,解除时间 {_format_dt(ban.until)}。",
            **_ephemeral_kwargs(interaction),
        )


# ============= 风纪下架瓶子(含完整预览 + 彻底移出池子) =============

class SearchBottleModal(ui.Modal, title="搜索要下架的瓶子"):
    """输关键词(留空则列出最近 25 个瓶子,活跃池优先)。"""

    keyword_input = ui.Label(
        text="关键词(可留空)",
        component=ui.TextInput(
            max_length=50, required=False, placeholder="标题 / 内容 / 瓶子 ID",
        ),
    )

    def __init__(self, cog: "BottleSystemCog", guild_id: int, user_id: str):
        super().__init__(timeout=300)
        self.cog = cog
        self.guild_id = guild_id
        self.user_id = user_id

    async def on_submit(self, interaction: discord.Interaction):
        if not self.cog.can_moderate(interaction, self.guild_id):
            await interaction.response.send_message(
                _NO_MOD_PERMISSION, **_ephemeral_kwargs(interaction),
            )
            return
        keyword = (self.keyword_input.component.value or "").strip()
        await interaction.response.defer(**_ephemeral_kwargs(interaction))
        try:
            svc = self.cog.service_for(self.guild_id)
            found = svc.search_bottles(keyword, limit=_MAX_SELECT_OPTIONS)
        except Exception as e:
            await interaction.followup.send(
                error_feedback(e, f"搜索瓶子失败 guild={self.guild_id}"),
                **_ephemeral_kwargs(interaction),
            )
            return
        view = ModRemoveBottleView(self.cog, self.guild_id, self.user_id, found, keyword)
        await view.send(interaction)


class ModRemoveBottleView(ui.View):
    """下拉选瓶子 → 完整预览内容 → 确认彻底下架(或下架并拉黑作者)。"""

    def __init__(
        self,
        cog: "BottleSystemCog",
        guild_id: int,
        user_id: str,
        found: list,
        keyword: str,
    ):
        super().__init__(timeout=_PANEL_TIMEOUT)
        self.cog = cog
        self.guild_id = guild_id
        self.user_id = user_id
        self.found = found
        self.keyword = keyword
        self.message: Optional[discord.Message] = None
        self._selected_id: Optional[str] = None

    def _selected_entry(self):
        if not self._selected_id:
            return None
        return next(((p, b) for p, b in self.found if b.id == self._selected_id), None)

    def _build_components(self) -> None:
        self.clear_items()
        selected = self._selected_entry()
        if self.found:
            self.add_item(ui.Select(
                placeholder="选一个瓶子预览内容",
                options=[
                    discord.SelectOption(
                        label=f"{b.title} · {_POOL_LABELS.get(pool, pool)} · {b.id[:8]}"[:100],
                        value=b.id,
                        default=(b.id == self._selected_id),
                    )
                    for pool, b in self.found
                ],
                custom_id="remove:pick",
                row=0,
            ))
            self.add_item(ui.Button(
                label="🗑️ 确认下架", style=discord.ButtonStyle.danger,
                custom_id="remove:confirm", row=1, disabled=(selected is None),
            ))
            can_ban_author = (
                selected is not None and selected[1].author_id != self.user_id
            )
            self.add_item(ui.Button(
                label="🔨 下架并拉黑作者", style=discord.ButtonStyle.danger,
                custom_id="remove:confirm_and_ban", row=1, disabled=not can_ban_author,
            ))
        self.add_item(ui.Button(
            label="◀ 返回", style=discord.ButtonStyle.secondary,
            custom_id="remove:back", row=2,
        ))

    def _build_embeds(self) -> list[discord.Embed]:
        if self.found:
            desc = (
                f"关键词:{self.keyword or '(空,列出最近 25 个)'} · 命中 {len(self.found)} 个\n"
                "先在下拉框选一个瓶子预览完整正文,确认后再点下架(将从所有池子彻底移除)。"
            )
        else:
            desc = f"关键词:{self.keyword or '(空)'} 没有命中任何瓶子。"
        embeds = [discord.Embed(
            title="🗑️ 下架瓶子", description=desc, color=discord.Color.red(),
        )]
        selected = self._selected_entry()
        if selected is not None:
            embeds.append(_bottle_preview_embed(*selected))
        return embeds

    async def send(self, interaction: discord.Interaction) -> None:
        self._build_components()
        self.message = await interaction.followup.send(
            embeds=self._build_embeds(),
            view=self,
            **_ephemeral_kwargs(interaction),
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        custom_id = (interaction.data or {}).get("custom_id") or ""
        try:
            if not self.cog.can_moderate(interaction, self.guild_id):
                await _report(interaction, _NO_MOD_PERMISSION)
                return False
            if custom_id == "remove:back":
                self.stop()
                await BottleGovernanceView(
                    self.cog, self.guild_id, self.user_id
                ).show(interaction)
                return False
            if custom_id == "remove:pick":
                values = (interaction.data or {}).get("values") or []
                self._selected_id = values[0] if values else None
                self._build_components()
                await interaction.response.edit_message(
                    embeds=self._build_embeds(), view=self,
                )
                return False
            if custom_id == "remove:confirm":
                await self._confirm_remove(interaction)
                return False
            if custom_id == "remove:confirm_and_ban":
                await self._open_remove_and_ban_modal(interaction)
                return False
        except Exception as e:
            await _report(
                interaction, error_feedback(e, f"下架瓶子失败 guild={self.guild_id}"),
            )
            return False
        await _report(interaction, "❌ 这个按钮已经失效,请重新打开面板。")
        return False

    async def _confirm_remove(self, interaction: discord.Interaction) -> None:
        if not self._selected_id:
            await _report(interaction, "❌ 先在下拉框里选一个瓶子预览。")
            return
        await interaction.response.defer()
        try:
            svc = self.cog.service_for(self.guild_id)
            bottle = await svc.remove_bottle(
                bottle_id=self._selected_id, actor_is_moderator=True,
            )
        except Exception as e:
            await _report(
                interaction, error_feedback(e, f"风纪下架失败 guild={self.guild_id}"),
            )
            return
        await self.cog.notify_audit(
            self.guild_id,
            title="🗑️ 漂流瓶彻底下架",
            color=discord.Color.orange(),
            fields=[
                ("操作者", f"<@{interaction.user.id}> (`{interaction.user.id}`)", False),
                ("作者", f"<@{bottle.author_id}> (`{bottle.author_id}`)", False),
                ("涉及瓶子", f"{bottle.title} (`{bottle.id[:8]}`)", False),
            ],
            content_snapshot=bottle.content,
            footer=f"瓶子 ID: {bottle.id}",
        )
        for child in self.children:
            child.disabled = True
        self.message = await interaction.edit_original_response(
            embeds=[discord.Embed(
                title="✅ 已彻底下架",
                description=(
                    f"瓶子「{bottle.title}」已从所有池子移除(原文已静默留档),"
                    "任何列表不再显示且关联私信回复按钮已失效。"
                ),
                color=discord.Color.green(),
            )],
            view=self,
        )

    async def _open_remove_and_ban_modal(self, interaction: discord.Interaction) -> None:
        selected = self._selected_entry()
        if selected is None:
            await _report(interaction, "❌ 先在下拉框里选一个瓶子预览。")
            return
        _, bottle = selected
        if bottle.author_id == str(interaction.user.id):
            await _report(interaction, "❌ 不能拉黑自己。")
            return
        await interaction.response.send_modal(
            ManualBanModal(
                self.cog,
                self.guild_id,
                bottle.author_id,
                remove_bottle_id=bottle.id,
                parent_remove_view=self,
            )
        )

    async def on_timeout(self):
        await _disable_and_edit_on_timeout(self, self.message, "ModRemoveBottleView")
