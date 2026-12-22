"""「⚙️ 规则与管理」面板:公开只读规则 + 个人额度 + 风纪日常操作 + 管理员配置提示。

三层权限(每次点击都**重新校验**,渲染时的可见性只是提示,不是门禁):

- **普通成员**:全局实时规则 + 本人状态与剩余额度。
- **风纪委员**(`cog.can_moderate`):额外看到风纪概况 + 案卷 / 手动封禁 /
  查用户记录 / 下架瓶子。
- **顶层管理员**(`is_admin_check`):额外看到「📦 TOML 配置说明」。

视图切换铁律:新视图接管消息前必须先 stop() 旧视图(同 bottle/panel.py)。
禁用组件一律 `for child in self.children: child.disabled = True` ——
discord.py 的 ui.View **没有** disable_all_items()。
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Optional

import discord
from discord import ui

from governance.policy import format_public_policy, format_user_status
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

# Discord 下拉框最多 25 个选项。
_MAX_SELECT_OPTIONS = 25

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
    返回的是 `InteractionCallbackResponse`(没有 `.edit()` 方法!),不能赋给
    `view.message`,否则 on_timeout 会抛 AttributeError:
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

    这份内容只给风纪 / 管理员看 —— 被封禁者拿到的任何文案都不含举报人信息。
    """
    if case.revoked_as_false_positive:
        state = "已撤销(误判)"
    elif case.revoked:
        state = "已撤销"
    else:
        state = "生效中"

    embed = discord.Embed(
        title=f"📋 案卷 {case.case_id[:8]}",
        description=(
            f"**瓶子**:{case.title}\n"
            f"**作者**:<@{case.author_id}>\n"
            f"**瓶子 ID**:{case.target_id}\n"
            f"**触发阈值**:{case.threshold_k} 人\n"
            f"**封禁**:{case.penalty_days} 天,到期 {_format_dt(case.ban_until)}\n"
            f"**建档**:{_format_dt(case.created_at)}\n"
            f"**留档至**:{_format_dt(case.retention_until)}\n"
            f"**状态**:{state}"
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
                label="🔨 手动封禁", style=discord.ButtonStyle.danger,
                custom_id="gov:ban", row=1,
            ))
            self.add_item(ui.Button(
                label="🔍 查用户记录", style=discord.ButtonStyle.primary,
                custom_id="gov:lookup", row=2,
            ))
            self.add_item(ui.Button(
                label="🗑️ 下架瓶子", style=discord.ButtonStyle.danger,
                custom_id="gov:expire", row=2,
            ))
        if self._is_admin:
            self.add_item(ui.Button(
                label="📦 TOML 配置说明", style=discord.ButtonStyle.secondary,
                custom_id="gov:toml", row=3,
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
                    f"生效中的功能禁言:**{overview['active_bans']}** 人\n"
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
            if custom_id in ("gov:cases", "gov:ban", "gov:lookup", "gov:expire"):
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
        if custom_id == "gov:expire":
            await interaction.response.send_modal(
                SearchBottleModal(self.cog, self.guild_id, self.user_id)
            )
            return
        self.stop()
        if custom_id == "gov:cases":
            view: ui.View = CaseListView(self.cog, self.guild_id, self.user_id)
        elif custom_id == "gov:ban":
            view = ManualBanSelectView(self.cog, self.guild_id, self.user_id)
        else:
            view = UserLookupSelectView(self.cog, self.guild_id, self.user_id)
        await view.show(interaction)  # type: ignore[attr-defined]

    async def on_timeout(self):
        await _disable_and_edit_on_timeout(self, self.message, "BottleGovernanceView")


# ============= 近期案卷 =============

class CaseListView(ui.View):
    """近期留档案卷下拉框(按时间倒序,最多 25 条)。"""

    def __init__(self, cog: "BottleSystemCog", guild_id: int, user_id: str):
        super().__init__(timeout=_PANEL_TIMEOUT)
        self.cog = cog
        self.guild_id = guild_id
        self.user_id = user_id
        self.message: Optional[discord.Message] = None
        self._cases: list = []

    async def show(self, interaction: discord.Interaction) -> None:
        svc = self.cog.service_for(self.guild_id)
        self._cases = await svc.list_recent_cases(limit=_MAX_SELECT_OPTIONS)
        self.clear_items()
        if self._cases:
            self.add_item(ui.Select(
                placeholder="选一宗案卷",
                options=[
                    discord.SelectOption(label=_case_label(c), value=c.case_id)
                    for c in self._cases
                ],
                custom_id="case:pick",
                row=0,
            ))
        self.add_item(ui.Button(
            label="◀ 返回", style=discord.ButtonStyle.secondary,
            custom_id="case:back", row=1,
        ))
        embed = discord.Embed(
            title="📋 近期案卷",
            description=(
                f"留档中的案卷共 {len(self._cases)} 宗(按时间倒序,最多显示 25 条)。\n"
                "在下面的下拉框里选一宗查看详情。"
                if self._cases
                else "当前没有留档中的案卷。"
            ),
            color=discord.Color.orange(),
        )
        await _show(interaction, self, [embed])

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        custom_id = (interaction.data or {}).get("custom_id") or ""
        try:
            if not self.cog.can_moderate(interaction, self.guild_id):
                await _report(interaction, _NO_MOD_PERMISSION)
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
    """案卷详情 + 误判撤销(二次确认)/ 提前解封。"""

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
                    label="✅ 确认误判撤销并解封", style=discord.ButtonStyle.danger,
                    custom_id="detail:revoke_confirm", row=0,
                ))
                self.add_item(ui.Button(
                    label="↩️ 取消", style=discord.ButtonStyle.secondary,
                    custom_id="detail:revoke_cancel", row=0,
                ))
            else:
                self.add_item(ui.Button(
                    label="⚠️ 误判撤销并解封", style=discord.ButtonStyle.danger,
                    custom_id="detail:revoke", row=0,
                ))
        self.add_item(ui.Button(
            label="🔓 提前解封", style=discord.ButtonStyle.primary,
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
            # 不先 _report 再切换:两次响应会互相打架。直接回到列表,
            # 列表里「当前没有留档中的案卷」本身就是解释。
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
                    "撤销后:作者污点清零、立刻解除该案卷带来的封禁,"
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
            f"✅ 已撤销案卷并解封作者。涉及的举报人:{involved};"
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
            "✅ 已提前解封(案卷污点保留)。" if lifted else "ℹ️ 该作者当前没有生效中的封禁。",
        )

    async def on_timeout(self):
        await _disable_and_edit_on_timeout(self, self.message, "CaseDetailView")


# ============= 手动封禁 =============

class ManualBanSelectView(ui.View):
    """选一个成员 → 弹窗填天数与理由。"""

    def __init__(self, cog: "BottleSystemCog", guild_id: int, user_id: str):
        super().__init__(timeout=_PANEL_TIMEOUT)
        self.cog = cog
        self.guild_id = guild_id
        self.user_id = user_id
        self.message: Optional[discord.Message] = None

    async def show(self, interaction: discord.Interaction) -> None:
        self.clear_items()
        self.add_item(ui.UserSelect(
            placeholder="选择要封禁的成员", custom_id="ban:user", row=0,
        ))
        self.add_item(ui.Button(
            label="◀ 返回", style=discord.ButtonStyle.secondary,
            custom_id="ban:back", row=1,
        ))
        await _show(interaction, self, [discord.Embed(
            title="🔨 手动封禁",
            description=(
                "选一个成员,然后填封禁天数与理由。\n"
                f"天数范围 {MANUAL_BAN_MIN_DAYS} ~ {MANUAL_BAN_MAX_DAYS} 天。"
            ),
            color=discord.Color.red(),
        )])

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        custom_id = (interaction.data or {}).get("custom_id") or ""
        try:
            if not self.cog.can_moderate(interaction, self.guild_id):
                await _report(interaction, _NO_MOD_PERMISSION)
                return False
            if custom_id == "ban:back":
                self.stop()
                await BottleGovernanceView(
                    self.cog, self.guild_id, self.user_id
                ).show(interaction)
                return False
            if custom_id == "ban:user":
                values = (interaction.data or {}).get("values") or []
                target_id = values[0] if values else None
                if not target_id:
                    await _report(interaction, "❌ 没有选中任何成员。")
                    return False
                if target_id == str(interaction.user.id):
                    await _report(interaction, "❌ 不能封禁自己。")
                    return False
                await interaction.response.send_modal(
                    ManualBanModal(self.cog, self.guild_id, target_id)
                )
                return False
        except Exception as e:
            await _report(
                interaction, error_feedback(e, f"手动封禁选择失败 guild={self.guild_id}"),
            )
            return False
        await _report(interaction, "❌ 这个按钮已经失效,请重新打开面板。")
        return False

    async def on_timeout(self):
        await _disable_and_edit_on_timeout(self, self.message, "ManualBanSelectView")


class ManualBanModal(ui.Modal, title="手动封禁"):
    """填封禁天数与理由。discord.py 2.7.1 规范:ui.Label 包裹 ui.TextInput。"""

    days_input = ui.Label(
        text=f"封禁天数({MANUAL_BAN_MIN_DAYS}~{MANUAL_BAN_MAX_DAYS})",
        component=ui.TextInput(max_length=3, placeholder="例如 7"),
    )
    reason_input = ui.Label(
        text="封禁理由(会写进留档与被封者提示)",
        component=ui.TextInput(style=discord.TextStyle.paragraph, max_length=200),
    )

    def __init__(self, cog: "BottleSystemCog", guild_id: int, target_user_id: str):
        super().__init__(timeout=300)
        self.cog = cog
        self.guild_id = guild_id
        self.target_user_id = target_user_id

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
        reason = self.reason_input.component.value.strip() or "风纪手动封禁"

        await interaction.response.defer(**_ephemeral_kwargs(interaction))
        try:
            svc = self.cog.service_for(self.guild_id)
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
                error_feedback(e, f"手动封禁失败 guild={self.guild_id}"),
                **_ephemeral_kwargs(interaction),
            )
            return

        await self.cog.notify_manual_ban(
            self.guild_id, ban, str(interaction.user.id), reason,
        )
        await interaction.followup.send(
            f"✅ 已封禁 <@{self.target_user_id}>,解除时间 {_format_dt(ban.until)}。",
            **_ephemeral_kwargs(interaction),
        )


# ============= 查用户记录 =============

class UserLookupSelectView(ui.View):
    """选一个成员查看其风纪记录。"""

    def __init__(self, cog: "BottleSystemCog", guild_id: int, user_id: str):
        super().__init__(timeout=_PANEL_TIMEOUT)
        self.cog = cog
        self.guild_id = guild_id
        self.user_id = user_id
        self.message: Optional[discord.Message] = None

    async def show(self, interaction: discord.Interaction) -> None:
        self.clear_items()
        self.add_item(ui.UserSelect(
            placeholder="选择要查询的成员", custom_id="lookup:user", row=0,
        ))
        self.add_item(ui.Button(
            label="◀ 返回", style=discord.ButtonStyle.secondary,
            custom_id="lookup:back", row=1,
        ))
        await _show(interaction, self, [discord.Embed(
            title="🔍 查用户记录",
            description="选一个成员,查看其封禁状态、举报冷却、近 30 天案卷与误报次数。",
            color=discord.Color.blurple(),
        )])

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        custom_id = (interaction.data or {}).get("custom_id") or ""
        try:
            if not self.cog.can_moderate(interaction, self.guild_id):
                await _report(interaction, _NO_MOD_PERMISSION)
                return False
            if custom_id == "lookup:back":
                self.stop()
                await BottleGovernanceView(
                    self.cog, self.guild_id, self.user_id
                ).show(interaction)
                return False
            if custom_id == "lookup:user":
                values = (interaction.data or {}).get("values") or []
                target_id = values[0] if values else None
                if not target_id:
                    await _report(interaction, "❌ 没有选中任何成员。")
                    return False
                self.stop()
                await UserLookupDetailView(
                    self.cog, self.guild_id, self.user_id, target_id
                ).show(interaction)
                return False
        except Exception as e:
            await _report(
                interaction, error_feedback(e, f"查用户记录失败 guild={self.guild_id}"),
            )
            return False
        await _report(interaction, "❌ 这个按钮已经失效,请重新打开面板。")
        return False

    async def on_timeout(self):
        await _disable_and_edit_on_timeout(self, self.message, "UserLookupSelectView")


class UserLookupDetailView(ui.View):
    """某个成员的风纪记录 + 快捷封禁 / 解封。"""

    def __init__(
        self, cog: "BottleSystemCog", guild_id: int, user_id: str, target_id: str
    ):
        super().__init__(timeout=_PANEL_TIMEOUT)
        self.cog = cog
        self.guild_id = guild_id
        self.user_id = user_id
        self.target_id = target_id
        self.message: Optional[discord.Message] = None

    async def _build(self) -> list[discord.Embed]:
        svc = self.cog.service_for(self.guild_id)
        record = await svc.get_user_record(self.target_id)
        gov = svc.config.governance
        if record.ban:
            ban_text = (
                f"🚫 封禁中,解除时间 {_format_dt(record.ban.until)}\n"
                f"原因:{record.ban.reason}"
            )
        else:
            ban_text = "✅ 未封禁"
        if record.report_mute:
            mute_text = (
                f"⚠️ 举报权暂停中,恢复时间 {_format_dt(record.report_mute.until)}\n"
                f"原因:{record.report_mute.reason}"
            )
        else:
            mute_text = "✅ 举报权正常"

        def _case_state(c) -> str:
            if c.revoked_as_false_positive:
                return "已撤销(误判)"
            return "已撤销" if c.revoked else "生效中"

        cases_text = "\n".join(
            f"• {_format_dt(c.created_at)} · {c.title} · {_case_state(c)}"
            for c in record.cases[:10]
        ) or "(无)"
        embed = discord.Embed(
            title="🔍 成员风纪记录",
            description=(
                f"**对象**:<@{self.target_id}>\n\n"
                f"**封禁状态**\n{ban_text}\n\n"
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
        return [embed]

    async def show(self, interaction: discord.Interaction) -> None:
        self.clear_items()
        self.add_item(ui.Button(
            label="🔨 封禁", style=discord.ButtonStyle.danger,
            custom_id="lookupdetail:ban", row=0,
        ))
        self.add_item(ui.Button(
            label="🔓 解封", style=discord.ButtonStyle.primary,
            custom_id="lookupdetail:unban", row=0,
        ))
        self.add_item(ui.Button(
            label="◀ 返回", style=discord.ButtonStyle.secondary,
            custom_id="lookupdetail:back", row=1,
        ))
        await _show(interaction, self, await self._build())

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        custom_id = (interaction.data or {}).get("custom_id") or ""
        try:
            if not self.cog.can_moderate(interaction, self.guild_id):
                await _report(interaction, _NO_MOD_PERMISSION)
                return False
            if custom_id == "lookupdetail:back":
                self.stop()
                await UserLookupSelectView(
                    self.cog, self.guild_id, self.user_id
                ).show(interaction)
                return False
            if custom_id == "lookupdetail:ban":
                if self.target_id == str(interaction.user.id):
                    await _report(interaction, "❌ 不能封禁自己。")
                    return False
                await interaction.response.send_modal(
                    ManualBanModal(self.cog, self.guild_id, self.target_id)
                )
                return False
            if custom_id == "lookupdetail:unban":
                await interaction.response.defer()
                svc = self.cog.service_for(self.guild_id)
                lifted = await svc.unban_user(target_user_id=self.target_id)
                await self.cog.notify_unban(
                    self.guild_id, self.target_id, str(interaction.user.id), lifted,
                )
                await self.show(interaction)
                await _report(
                    interaction,
                    "✅ 已解封。" if lifted else "ℹ️ 该成员当前没有生效中的封禁。",
                )
                return False
        except Exception as e:
            await _report(
                interaction, error_feedback(e, f"用户记录操作失败 target={self.target_id}"),
            )
            return False
        await _report(interaction, "❌ 这个按钮已经失效,请重新打开面板。")
        return False

    async def on_timeout(self):
        await _disable_and_edit_on_timeout(self, self.message, "UserLookupDetailView")


# ============= 风纪下架瓶子 =============

class SearchBottleModal(ui.Modal, title="搜索要下架的瓶子"):
    """输关键词(留空则列出最近 25 个非 expired 瓶子)。"""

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
        view = ModExpireSelectView(self.cog, self.guild_id, self.user_id, found)
        await view.send(interaction, keyword)


class ModExpireSelectView(ui.View):
    """下拉选瓶子 → 确认手动下架(风纪委员可用)。"""

    def __init__(
        self, cog: "BottleSystemCog", guild_id: int, user_id: str, found: list
    ):
        super().__init__(timeout=_PANEL_TIMEOUT)
        self.cog = cog
        self.guild_id = guild_id
        self.user_id = user_id
        self.found = found
        self.message: Optional[discord.Message] = None
        self._selected_id: Optional[str] = None

    async def send(self, interaction: discord.Interaction, keyword: str) -> None:
        self.clear_items()
        if self.found:
            self.add_item(ui.Select(
                placeholder="选一个要下架的瓶子",
                options=[
                    discord.SelectOption(
                        label=f"{b.title} · {_POOL_LABELS.get(pool, pool)} · {b.id[:8]}"[:100],
                        value=b.id,
                    )
                    for pool, b in self.found
                ],
                custom_id="expire:pick",
                row=0,
            ))
            self.add_item(ui.Button(
                label="✅ 确认下架", style=discord.ButtonStyle.danger,
                custom_id="expire:confirm", row=1, disabled=True,
            ))
        self.add_item(ui.Button(
            label="◀ 返回", style=discord.ButtonStyle.secondary,
            custom_id="expire:back", row=1,
        ))
        if self.found:
            desc = (
                f"关键词:{keyword or '(空,列出最近 25 个)'} · 命中 {len(self.found)} 个\n"
                "选一个瓶子,再点「确认下架」。下架后瓶子不再参与打捞。"
            )
        else:
            desc = f"关键词:{keyword or '(空)'} 没有命中任何非过期瓶子。"
        self.message = await interaction.followup.send(
            embeds=[discord.Embed(
                title="🗑️ 下架瓶子", description=desc, color=discord.Color.red(),
            )],
            view=self,
            **_ephemeral_kwargs(interaction),
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        custom_id = (interaction.data or {}).get("custom_id") or ""
        try:
            if not self.cog.can_moderate(interaction, self.guild_id):
                await _report(interaction, _NO_MOD_PERMISSION)
                return False
            if custom_id == "expire:back":
                self.stop()
                await BottleGovernanceView(
                    self.cog, self.guild_id, self.user_id
                ).show(interaction)
                return False
            if custom_id == "expire:pick":
                values = (interaction.data or {}).get("values") or []
                self._selected_id = values[0] if values else None
                for child in self.children:
                    if getattr(child, "custom_id", None) == "expire:confirm":
                        child.disabled = self._selected_id is None
                await interaction.response.edit_message(view=self)
                return False
            if custom_id == "expire:confirm":
                await self._confirm(interaction)
                return False
        except Exception as e:
            await _report(
                interaction, error_feedback(e, f"下架瓶子失败 guild={self.guild_id}"),
            )
            return False
        await _report(interaction, "❌ 这个按钮已经失效,请重新打开面板。")
        return False

    async def _confirm(self, interaction: discord.Interaction) -> None:
        if not self._selected_id:
            await _report(interaction, "❌ 先在下拉框里选一个瓶子。")
            return
        await interaction.response.defer()
        try:
            svc = self.cog.service_for(self.guild_id)
            bottle = await svc.expire_bottle(
                bottle_id=self._selected_id, actor_is_moderator=True,
            )
        except Exception as e:
            await _report(
                interaction, error_feedback(e, f"风纪下架失败 guild={self.guild_id}"),
            )
            return
        await self.cog.notify_audit(
            self.guild_id,
            title="🗑️ 风纪手动下架瓶子",
            lines=[
                f"操作者:<@{interaction.user.id}>",
                f"作者:<@{bottle.author_id}>",
                f"瓶子:{bottle.title}({bottle.id})",
            ],
            content_snapshot=bottle.content,
        )
        for child in self.children:
            child.disabled = True
        self.message = await interaction.edit_original_response(
            embeds=[discord.Embed(
                title="✅ 已下架",
                description=f"瓶子「{bottle.title}」已挪进过期池。",
                color=discord.Color.green(),
            )],
            view=self,
        )

    async def on_timeout(self):
        await _disable_and_edit_on_timeout(self, self.message, "ModExpireSelectView")
