# 漂流瓶社区自治与动态调控设计文档（兼许愿区通用基础层）

> 状态：已拍板，可直接按本文档实施
> 受众：开发者 / Worker Subagent（dev doc）
> 仓库：`odysseia_ticket_bot`

---

## 1. 背景与目标

当前 `bottle/`（漂流瓶）已出现辱骂类内容，存在三类缺口：

1. **绕过 Discord AutoMod**：内容经由 `PublishModal` 写入 JSON 后以 ephemeral 方式展示给捞瓶人，完全不经过频道消息，服务器原有词库过滤无效。
2. **零门槛与零处罚**：没有单人发瓶/打捞/在海数量限制，也没有社区举报与功能级封禁，管理员手动过期后违规者仍可立即继续发布。
3. **规则不透明、风纪缺工具**：用户看不到实时规则与个人剩余额度；日常风纪处置依赖顶层管理员输命令，而实际上应交由**中层管理中的风纪委员**在面板内快捷处理。

**长期目标（给 `pray/` 许愿区做铺垫）**：
把活跃度统计、动态公式引擎、透明文案生成、功能禁言与 30 天案卷留档、跨频道类型通知发送拆成顶层通用模块 `governance/`（按 `guild_id + scope` 隔离）。漂流瓶（`scope="bottle"`）先落地验证，未来重构 `pray/`（`scope="wish"`）时直接复用同一套基础设施。

### 1.1 明确不做（范围红线）

- ❌ **不做闭环 PID 控制器**：缺乏实时可观测误差信号且在对抗环境下积分项易被拉偏/震荡，改为**无状态前馈饱和/负反馈公式**。
- ❌ **不做私信内容审查/私信法庭**：私信辱骂走服务器既有版规与投诉体系（全服禁言期间本来就用不了 bot）；bot **只统计全局私信数量** + 在漂流瓶 DM 末尾附一句中性提醒文案，绝不臆造服务器具体版规或罚则。
- ❌ **不做独立申诉系统**：本 bot 已有 `complaint/` 投诉工单系统，被封禁用户直接被引导前往本服既有投诉渠道申诉。
- ❌ **绝不写死 `isinstance(channel, discord.TextChannel)`**：通知目标可以是普通文字频道、子区、论坛帖子或语音频道聊天，必须走 `guild.get_channel_or_thread` + `bot.fetch_channel` + `isinstance(ch, discord.abc.Messageable)`。
- ❌ **绝不搞全局单文件 TOML**：严格遵循 `shared/docs/toml-config-design.md` 的 per-guild 红线，配置全部落在 `data/bottle_{guild_id}.toml`。

---

## 2. 模块布局与文件清单

```text
odysseia_ticket_bot/
├── governance/                          # 新增：跨功能通用自治与动态调控层
│   ├── __init__.py
│   ├── config_models.py                 # GovernanceConfig / PolicyConfig / NotificationConfig
│   ├── policy.py                        # 纯数学公式引擎 + 异常判定 + 公开规则/个人状态文案渲染
│   ├── activity.py                      # 7 天滚动活跃度 & 今日个人额度统计 JSON（per-guild + scope）
│   ├── ledger.py                        # 功能禁言 + 举报冷却 + 30 天滚动案卷（原文快照 + 举报人留档）
│   ├── notifier.py                      # 通用 Messageable 通道解析 + 静默留档 / @风纪异常告警
│   └── test_governance.py               # 标准库 unittest（无需 pytest）
├── bottle/
│   ├── bottle_config.py                 # 嵌入 governance / notification / dm_safety_notice（带默认值，兼容旧 3 字段 toml）
│   ├── models.py                        # Bottle 新增 reports / removed_by_report_at（带默认，兼容旧 JSON）
│   ├── service.py                       # 接入 governance（动态配额校验、禁言全局拦截、举报凑票下架、沉睡按上限激活、DM 计数）
│   ├── governance_panel.py              # 新增：「⚙️ 规则与管理」面板（公开只读规则 + 个人额度状态 + 风纪管理操作 + 管理员配置提示）
│   ├── panel.py                         # DrawBottleView 加「🚩 举报」；全局禁言拦截；DM 附中性安全提示；复用 custom_id="bottle:config_help"
│   ├── BottleSystemCog.py               # 挂载 governance 服务、权限 helper、通知推送回调
│   └── test_bottle_governance.py        # 标准库 unittest 覆盖完整漂流瓶治理集成路径
└── docs/
    ├── bottle-governance-design.md      # 本设计文档（dev doc）
    └── bottle-doc.md                    # 同步更新管理员手册（禁止含任何代码级步骤）
```

---

## 3. 配置 Schema（per-guild TOML）

文件位置保持不变：`data/bottle_{guild_id}.toml`。

### 3.1 向后兼容策略

现有 3 个顶层字段**保持必填、无默认值**（缺失依然抛 `BottleConfigError`，维持未配置 guild 禁用语义）：
- `max_held_per_user: int`（`ge=1`）
- `claim_deadline_days_default: int`（`ge=1, le=MAX_DAYS`）
- `sea_lifetime_days: int`（`ge=1, le=MAX_DAYS`）

新增配置段**全部自带安全默认值**（`default_factory`），保证线上现有 3 字段的 `bottle_{guild_id}.toml` 在重新上传前无缝平滑升级，不会触发全服崩溃：

```toml
# 原有 3 个必填字段
max_held_per_user = 3
claim_deadline_days_default = 7
sea_lifetime_days = 30

# 新增可选：漂流瓶私信末尾附带的中性提醒文案（留空字符串 "" 表示不附带）
dm_safety_notice = "如在私信中遇到辱骂或骚扰，请保留截图并通过本服务器既有投诉渠道反馈。"

[governance]
# 风纪委员身份组 ID 列表（中层管理；顶层 bot 管理员自动享有同等风纪权限）
moderator_role_ids = []
# 发瓶与举报的最低入服天数门槛（0 = 关闭）
min_member_days = 0
# 活跃度统计滑动窗口（天）
activity_window_days = 7
# 违规累计与案卷（含举报人 ID）留档滚动窗口（天）
rolling_window_days = 30
# 阶梯功能禁言天数（按滚动窗口内有效违规次数递增；超出列表长度取最后一项）
penalty_days = [1, 3, 7, 30]
# 有效违规达到此次数时，触发异常告警 @风纪委员
escalate_violation_count = 3
# 举报人近 30 天内参与“误判翻案”达到此次数时，自动暂停举报权并告警风纪
false_report_mute_threshold = 2
false_report_mute_days = 7

[governance.policy]
# 1) 举报下架动态阈值 K = clamp(min(round(k0 + alpha * ln(1 + lambda)), cap_by_U), k_min, k_max)
report_k0 = 1.0
report_alpha = 1.2
report_active_user_ratio = 0.25   # beta: K 不超过 max(k_min, floor(beta * U))
report_k_min = 2                  # 硬约束 >= 2，防止 1 人一票恶意封人
report_k_max = 5

# 2) 每日发瓶上限 Q_release = clamp(round(r_max - delta * ln(1 + B / b0)), r_min, r_max)
release_daily_min = 1
release_daily_max = 3
release_decay = 1.2
sea_scale_b0 = 20.0               # 海里基准规模 B0

# 3) 单人同时在海活跃上限 A_max = clamp(round(a_max - a_decay * ln(1 + B / b0)), a_min, a_max)
active_released_min = 2
active_released_max = 5
active_released_decay = 1.5

# 4) 每日打捞（抽看）上限 Q_draw = clamp(ceil(draw_ratio * B), draw_min, draw_max)
draw_daily_min = 3
draw_daily_max = 15
draw_sea_ratio = 0.5

# 5) 单人同时持有有效上限 H_eff = clamp(max(1, ceil(held_sea_ratio * B)), 1, max_held_per_user)
held_sea_ratio = 0.25

# 6) 每日基础举报配额 Q_report_base = clamp(ceil(report_quota_sea_ratio * B), q_min, q_max)
report_daily_min = 2
report_daily_max = 5
report_quota_sea_ratio = 0.2

# 7) 宏观异常激增检测（相对 7 天日均值）
anomaly_spike_ratio = 3.0
anomaly_min_reports = 5
anomaly_min_dms = 20
alert_cooldown_minutes = 120

[notification]
# 异常告警目标（中层管理办公室频道 / 子区 / 论坛帖子 ID，0 = 仅写运行日志）
alert_channel_id = 0
# 常规封禁/封解静默留档目标（频道 / 子区 / 论坛帖子 ID，0 = 仅写运行日志）
audit_channel_id = 0
# 异常告警时 @ 的风纪委员身份组 ID（0 = 不 @）
mention_role_id = 0
```

### 3.2 Pydantic 校验约束（`governance/config_models.py`）

所有边界错误必须在配置加载阶段 fail-loud（抛 `ValidationError`）：
- `report_k_min >= 2` 且 `report_k_min <= report_k_max`
- `release_daily_min >= 1` 且 `release_daily_min <= release_daily_max`
- `active_released_min >= 1` 且 `active_released_min <= active_released_max`
- `draw_daily_min >= 1` 且 `draw_daily_min <= draw_daily_max`
- `report_daily_min >= 1` 且 `report_daily_min <= report_daily_max`
- `sea_scale_b0 > 0`
- `penalty_days` 非空且每项 `>= 1`
- `activity_window_days` 在 `[1, 30]`，`rolling_window_days` 在 `[7, 365]`

---

## 4. 统一策略公式模块（`governance/policy.py`）

**硬要求**：本模块不得 import `discord`，纯 dataclass/Pydantic + 数学函数，100% 可单测。

### 4.1 输入结构

```python
@dataclass(frozen=True)
class ActivitySnapshot:
    pool_size: int                  # B: 当前海里 available 瓶子数
    active_users_window: int        # U: 窗口内去重活跃人数
    observed_days: int              # 窗口内实际观测跨度天数（[1, activity_window_days]），防冷启动除以 7 失真
    total_draws_window: int         # 窗口内总打捞次数
    total_releases_window: int      # 窗口内总发瓶次数
    total_reports_window: int       # 窗口内总举报次数
    total_dms_window: int           # 窗口内总私信次数（仅计数，不存内容）
    draws_today: int                # 今日（UTC+8）打捞次数
    releases_today: int             # 今日发瓶次数
    reports_today: int              # 今日举报次数
    dms_today: int                  # 今日私信次数

    @property
    def avg_daily_draws(self) -> float:
        return self.total_draws_window / max(self.observed_days, 1)

    @property
    def avg_daily_releases(self) -> float:
        return self.total_releases_window / max(self.observed_days, 1)

    @property
    def avg_daily_reports(self) -> float:
        return self.total_reports_window / max(self.observed_days, 1)

    @property
    def avg_daily_dms(self) -> float:
        return self.total_dms_window / max(self.observed_days, 1)

    @property
    def daily_exposure_lambda(self) -> float:
        """单瓶日均期望曝光次数 lambda = D / max(B, 1)。"""
        return self.avg_daily_draws / max(self.pool_size, 1)
```

### 4.2 输出结构

```python
@dataclass(frozen=True)
class EffectivePolicy:
    report_threshold: int           # K: 触发自动下架与处罚的去重举报人数
    daily_release_limit: int        # Q_release: 每日发瓶上限
    max_active_released: int        # A_max: 单人同时在海活跃上限（新发 + 激活沉睡）
    daily_draw_limit: int           # Q_draw: 每日打捞（抽看）上限
    max_held_effective: int         # H_eff: 单人同时持有（认领）有效上限
    daily_report_base_quota: int    # Q_report_base: 每日基础举报额（未扣个人误报）
    daily_exposure_lambda: float    # lambda = D / max(B, 1)
```

### 4.3 核心公式

1. **举报下架阈值 $K$**：
   ```python
   lam = snapshot.daily_exposure_lambda
   k_raw = round(p.report_k0 + p.report_alpha * math.log1p(lam))
   if snapshot.active_users_window > 0:
       k_cap = max(p.report_k_min, math.floor(p.report_active_user_ratio * snapshot.active_users_window))
       k_candidate = min(k_raw, k_cap)
   else:
       k_candidate = p.report_k_min
   report_threshold = clamp(k_candidate, p.report_k_min, p.report_k_max)
   ```
2. **每日发瓶上限 $Q_{\text{release}}$**（负反馈递减）：
   ```python
   r_raw = round(p.release_daily_max - p.release_decay * math.log1p(B / p.sea_scale_b0))
   daily_release_limit = clamp(r_raw, p.release_daily_min, p.release_daily_max)
   ```
3. **单人同时在海活跃上限 $A_{\text{max}}$**（负反馈递减）：
   ```python
   a_raw = round(p.active_released_max - p.active_released_decay * math.log1p(B / p.sea_scale_b0))
   max_active_released = clamp(a_raw, p.active_released_min, p.active_released_max)
   ```
4. **每日打捞上限 $Q_{\text{draw}}$**：
   ```python
   daily_draw_limit = clamp(math.ceil(p.draw_sea_ratio * B), p.draw_daily_min, p.draw_daily_max)
   ```
5. **单人同时持有有效上限 $H_{\text{eff}}$**：
   ```python
   max_held_effective = clamp(max(1, math.ceil(p.held_sea_ratio * B)), 1, max_held_per_user)
   ```
6. **每日基础举报额 $Q_{\text{report\_base}}$**：
   ```python
   daily_report_base_quota = clamp(
       math.ceil(p.report_quota_sea_ratio * B), p.report_daily_min, p.report_daily_max
   )
   ```
7. **个人有效举报额（恶意误报反噬）**：
   ```python
   def compute_user_report_quota(
       base_quota: int, false_report_count: int, is_report_muted: bool
   ) -> int:
       if is_report_muted:
           return 0
       return max(0, base_quota - false_report_count)
   ```
8. **阶梯禁言天数与风纪升级**：
   ```python
   def compute_penalty_days(violation_count: int, cfg: GovernanceConfig) -> tuple[int, bool]:
       # violation_count >= 1（包含本次新触发的违规）
       idx = min(max(violation_count - 1, 0), len(cfg.penalty_days) - 1)
       days = cfg.penalty_days[idx]
       should_escalate = violation_count >= cfg.escalate_violation_count
       return days, should_escalate
   ```
9. **宏观异常检测（纯函数）**：
   - `detect_anomalies(snapshot: ActivitySnapshot, cfg: PolicyConfig) -> list[AnomalyAlert]`
   - 当 `reports_today >= anomaly_min_reports` 且 `reports_today >= max(1.0, avg_daily_reports) * anomaly_spike_ratio` → 返回 `AnomalyAlert(kind="report_spike", ...)`
   - 当 `dms_today >= anomaly_min_dms` 且 `dms_today >= max(1.0, avg_daily_dms) * anomaly_spike_ratio` → 返回 `AnomalyAlert(kind="dm_spike", ...)`

### 4.4 透明人话解释函数（同模块提供）

- `format_public_policy(snapshot: ActivitySnapshot, effective: EffectivePolicy, cfg: GovernanceConfig, *, max_held_hard_cap: int) -> str`
  - 清晰展示：海况（海里瓶子数 $B$、近 $W$ 天活跃人数 $U$、日均打捞 $D$、单瓶日曝光 $\lambda$、近 $W$ 天私信总数）+ 当前生效数值（举报下架需 `K` 人、发瓶上限、在海上限、打捞上限、同时持有上限、基础举报额、入服门槛、阶梯禁言档位与申诉指引）。
- `format_user_status(status: UserGovernanceStatus, effective: EffectivePolicy, cfg: GovernanceConfig) -> str`
  - 清晰展示本人当前状态（正常 / 功能禁言及精确时间戳 / 举报受限及精确时间戳 / 入服天数不足提示）、今日剩余额度（发瓶 `剩余/上限` + 在海 `当前/上限`、打捞 `剩余/上限` + 持有 `当前/上限`、举报 `剩余/个人上限`——若因误报被扣减，**必须显式写出** `基础 Z - 近30天误报扣减 m = 实际`）、以及近 30 天有效违规次数与误报次数。

---

## 5. 数据持久化与滚动清理

### 5.1 7 天滚动活跃度（`governance/activity.py`）

- 文件：`data/governance_activity.json`（继承 `AsyncGuildDataManager`，覆盖 `load_data` 记 error 日志丢弃坏文件，遵循 `BottleDataManager` 约定）。
- 结构：`guild_id -> scopes: dict[str, ScopeActivity]`
- `ScopeActivity`:
  - `days: dict[str, DailyActivityBucket]`（key 为 **UTC+8 日期字符串** `"YYYY-MM-DD"`，保证中国社区凌晨 0 点重置今日额度）
- `DailyActivityBucket`:
  - `active_users: list[str]`（去重保存当日交互过的 user_id）
  - `draws: int = 0`, `releases: int = 0`, `reports: int = 0`, `dms: int = 0`
  - `user_draws: dict[str, int] = {}`
  - `user_releases: dict[str, int] = {}`
  - `user_reports: dict[str, int] = {}`
- **对账式滚动清理**：每次读/写时计算 `cutoff_date = today_utc8 - timedelta(days=window_days - 1)`，删除所有 `date_key < cutoff_date` 的键。文件永远只含最近 `window_days`（默认 7）天数据。
- **并发安全**：`ActivityTracker` 持实例级 `asyncio.Lock`（或与 `GovernanceService` 共享 per-guild 锁）。

### 5.2 禁言与 30 天滚动案卷账本（`governance/ledger.py`）

- 文件：`data/governance_ledger.json`（同上，继承 `AsyncGuildDataManager`）。
- 所有时间字段**必须 tz-aware UTC**，加 `@field_validator` 拒绝 naive datetime（同 `bottle/models.py`）。
- 结构：`guild_id -> scopes: dict[str, ScopeLedger]`
- `ScopeLedger`:
  - `active_bans: dict[str, BanRecord]`（`user_id -> BanRecord`）
    - `user_id`, `until`, `reason`, `source` (`"auto_report"` | `"manual"`), `case_id: str | None`, `created_at`, `created_by: str` (`"system"` 或风纪 user_id)
  - `report_mutes: dict[str, ReportMuteRecord]`（`user_id -> ReportMuteRecord`）
    - `user_id`, `until`, `reason`, `created_at`
  - `cases: list[ViolationCase]`（30 天临时留档案卷）
    - `case_id: str` (uuid4)
    - `target_id: str` (bottle_id)
    - `author_id: str`
    - `title: str`
    - `content: str`（快照，防止后续找不到原文）
    - `reporters: list[ReportRecord]`（`reporter_id`, `reason`, `reported_at`——**仅风纪/管理员可见，绝不向被封禁者展示**）
    - `threshold_k: int`
    - `penalty_days: int`
    - `ban_until: datetime`
    - `created_at: datetime`
    - `retention_until: datetime`（`= max(created_at + rolling_window_days, ban_until + 7 days)`）
    - `revoked: bool = False`
    - `revoked_as_false_positive: bool = False`
    - `revoked_by: str | None = None`
    - `revoked_at: datetime | None = None`
  - `alert_cooldowns: dict[str, datetime]`（`alert_key -> last_sent_at`，防同异常重复 `@` 风纪）

- **对账式自动过期与留档撤销**：
  - `prune(now)` 在每次读写前执行：
    - 清理 `active_bans` 中 `until <= now` 的记录；
    - 清理 `report_mutes` 中 `until <= now` 的记录；
    - 清理 `cases` 中 `retention_until <= now` 的过期案卷（自动撤销临时留档的举报人 ID）。
- **单一真相源计数**（绝不另存冗余计数器）：
  - `count_active_violations(user_id, now, window_days)` = `cases` 中 `author_id == user_id and not revoked and created_at >= now - window_days` 的数量。
  - `count_false_reports(user_id, now, window_days)` = `cases` 中 `revoked_as_false_positive and created_at >= now - window_days and any(r.reporter_id == user_id for r in reporters)` 的数量。

### 5.3 `Bottle` 模型扩展（`bottle/models.py`）

新增两个向后兼容字段（均有默认值，旧 `bottle_data.json` 可无缝反序列化）：
- `reports: list[BottleReportRecord] = Field(default_factory=list)`
  - `BottleReportRecord`: `reporter_id: str`, `reason: str`, `reported_at: datetime`（tz-aware UTC）
- `removed_by_report_at: datetime | None = None`（tz-aware UTC）
  - `expired` 池现在有 3 种来源：
    1. `withdrawn_at is not None` → 许愿者撤回
    2. `removed_by_report_at is not None` → 社区举报自动下架
    3. 均为空 → 管理员/风纪手动过期
  - `_released_status` 同步展示 `🚩 已下架`（社区举报已下架），不再误报为“管理员已过期”。

---

## 6. 通知通道模块（`governance/notifier.py`）

### 6.1 兼容全部可发送频道类型（硬要求）

```python
async def resolve_messageable(
    bot: discord.Client,
    guild: discord.Guild | None,
    channel_id: int,
) -> discord.abc.Messageable | None:
    if channel_id <= 0:
        return None
    ch = None
    if guild is not None:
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
        logger.warning("channel_id=%s 类型 %s 不支持发送消息，已跳过", channel_id, type(ch).__name__)
        return None
    return ch
```

### 6.2 通知分发规则

- **常规静默留档**（自动下架封禁、手动封禁、提前解封、误判撤销解封）：
  - 始终写 `logger.info(...)`；
  - 若 `notification.audit_channel_id > 0`：发送到该目标，`allowed_mentions=discord.AllowedMentions.none()`，附带原文快照（截断至安全长度 ≤ 1000）与举报人 ID 列表。
- **异常告警**（累犯达到 `escalate_violation_count`、举报人误报达到 `false_report_mute_threshold`、宏观单日举报/私信突增）：
  - 始终写 `logger.warning(...)`；
  - 若 `notification.alert_channel_id > 0`：发送到该目标；若 `mention_role_id > 0`，`content = f"<@&{mention_role_id}>"` 且 `allowed_mentions = discord.AllowedMentions(everyone=False, users=False, roles=[discord.Object(id=mention_role_id)])`，否则 `allowed_mentions = discord.AllowedMentions.none()`。
  - 发送异常时捕获 `discord.HTTPException` 记日志，绝不阻断业务状态写盘。

---

## 7. 漂流瓶交互与业务集成

### 7.1 功能禁言全局统一拦截

用户处于 `active_bans` 生效期内：
- **所有业务交互统一拦截**并直接回复清晰提示（到期时间 + 原因 + 引导走本服既有投诉渠道申诉）：
  - `/漂流瓶 面板`（非公开）
  - 公开面板：`🌊 我的漂流瓶`、`📮 扔一个`、`🎣 捞一个`
  - 私人面板 / 列表 / 详情 / 打捞 / 发布确认中的所有操作按钮
  - DM 回复按钮（`BottleDMReplyButton`）与 `MessageModal.on_submit`
- **唯一放行入口**：公开面板上的 `⚙️ 规则与管理` 按钮（可只读查看自己的禁言原因、到期时间、近 30 天记录与申诉说明）。

### 7.2 权限分层

- **普通成员**：公开只读规则 + 本人状态与剩余额度。
- **风纪委员**（`can_moderate(interaction, cfg)`：持有 `cfg.governance.moderator_role_ids` 中任一角色，**或** `is_admin_check(interaction)`）：额外看到风纪概况与日常风纪按钮。
- **顶层管理员**（`is_admin_check(interaction)`）：额外看到 `📦 TOML 配置说明` 按钮，且拥有 `/漂流瓶管理 上传配置 / 下载配置 / 查看配置哈希 / 手动过期` 命令权限。

### 7.3 各操作额度与门槛接入（`bottle/service.py`）

新增业务异常子类（均继承 `BottleError`，由 `error_feedback` 直接给用户友好文案）：
- `UserBannedError(BottleError)`
- `MemberTooNewError(BottleError)`
- `QuotaExceededError(BottleError)`
- `ReportNotAllowedError(BottleError)`

各入口校验：
1. **发布 `release()`**：检查禁言 → 入服天数（`member_joined_at` 可选传入，若 `min_member_days > 0` 且不足则抛 `MemberTooNewError`）→ 今日发瓶数 `< daily_release_limit` → 当前 `available` 中本人瓶子数 `< max_active_released` → 写入瓶子并记录 `record_release`。
2. **激活沉睡 `revive_all()`**：检查禁言 → 计算当前在海剩余空位 `slots = max(0, max_active_released - my_available_count)` → 若 `slots == 0` 抛 `QuotaExceededError` 提示当前在海已达上限；否则最多激活 `slots` 个（按 `dormant_at` 最早优先），返回 `ReviveResult(revived, remaining_dormant)`（注意：调用方和提示文案同步更新）。
3. **打捞 `pick_random_available()`**：
   - 自动排除 `exclude_author_id`、本轮 `exclude_ids`、以及**当前用户已经举报过的瓶子**（`any(r.reporter_id == user_id for r in b.reports)`）——`count_available_for` 与 `_sea_candidates` 必须共用同一过滤逻辑！
   - 打捞入口（`draw_bottle` 新方法或在 `pick_random_available` 传入 `actor_id` / `consume_quota=True`）：先检查禁言 → 检查今日打捞 `< daily_draw_limit` → 抽到瓶子后才扣 1 次打捞额度（海里没瓶子不扣！）。
4. **认领 `claim()`**：检查禁言 → 使用动态有效上限 `max_held_effective`（`<= max_held_per_user`）校验当前持有数（只限新认领，绝不回收已认领）。
5. **举报 `report_bottle()`**：
   - 检查禁言 → 入服天数 → 未在举报冷却 & 个人有效举报额剩余 `> 0` → 瓶子在 `available` → 不能举报自己 → 不能重复举报同一瓶子；
   - 追加 `BottleReportRecord` + 记 `record_report`；
   - 若 `len(bottle.reports) >= effective.report_threshold`：
     - 瓶子从 `available` 挪进 `expired`，设 `removed_by_report_at = now`；
     - 在 `ledger` 建案卷 `ViolationCase`（带原文快照与完整举报人列表）并按阶梯写 `active_bans`；
     - 返回结构化 `ReportResult(triggered_removal=True, case=..., ban=..., should_escalate=..., anomalies=...)`，由调用层执行：DM 通知作者（不含举报人 ID）+ 推送静默留档/异常告警。
   - 若未达到阈值：返回 `ReportResult(triggered_removal=False, current_reports=..., threshold=..., anomalies=...)`，并照常检测宏观异常。
6. **私信发送（`MessageModal` / 状态变更 DM）**：
   - `MessageModal` 发送前检查发送者未被功能禁言；
   - 成功发给对方时在末尾附带 `cfg.dm_safety_notice`（非空时附加）；
   - 调用 `service.record_dm(sender_id)` 仅计数，若触发 `dm_spike` 异常则推告警。

### 7.4 UI 交互细节（`bottle/panel.py` + `bottle/governance_panel.py`）

1. **`DrawBottleView` 新增「🚩 举报」按钮**：
   - 点按钮弹 `ReportBottleModal`（1 个 `ui.Label` 包裹 `ui.TextInput`，填写举报理由，最多 200 字，必填至少 2 字，防手滑误点）；
   - 提交成功后锁定当前瓶子（认领 / 跳过 / 举报置灰），保留「🎣 再捞一个」和「◀ 返回主界面」，并给清晰反馈。
2. **公开面板 `BottlePanelView` 第 4 按钮**：
   - **保留 `custom_id="bottle:config_help"`**（兼容已发出的旧公开面板消息，无需重新发面板），label 更新为 `⚙️ 规则与管理`；
   - 点击发送 ephemeral `BottleGovernanceView`（`bottle/governance_panel.py`）。
3. **`BottleGovernanceView`（三层视图，全部遵守 `stop()` 旧视图铁律）**：
   - **主视图**：展示【全局实时规则与海况】+【我的当前状态与剩余额度】+（风纪/管理员可见）【风纪概况】；
     - 所有人：`🔄 刷新`
     - 风纪/管理员：`📋 近期案卷`、`🔨 手动封禁`、`🔍 查用户记录`、`🗑️ 下架瓶子`
     - 顶层管理员：`📦 TOML 配置说明`
   - **近期案卷视图（`CaseListView` → `CaseDetailView`）**：
     - 下拉框选近期留档案卷（按时间倒序，分页或前 25 条）；
     - 详情展示：案卷 ID、作者、瓶子标题与原文快照、触发阈值、封禁到期时间、是否已撤销、**完整举报人 ID 列表 + 各自理由 + 时间**；
     - 按钮：`⚠️ 误判撤销并解封`（二次确认 → 撤销污点 + 解封作者 + 计入举报人误报；若有举报人触发自动举报冷却，自动推送异常告警；向风纪回显涉及的举报人列表）、`🔓 提前解封`（保留污点仅提前解除封禁）、`◀ 返回`。
   - **手动封禁视图（`ManualBanSelectView` + `ManualBanModal`）**：
     - `ui.UserSelect` 选目标成员 → 弹窗填封禁天数（`1 ~ 365`）与理由 → 写封禁 + 静默留档 + 尝试 DM 通知被封者。
   - **查用户记录视图（`UserLookupSelectView` + `UserLookupDetailView`）**：
     - `ui.UserSelect` 选成员 → 展示其封禁状态、举报冷却状态、近 30 天违规案卷摘要、误报次数，附带快捷 `🔨 封禁` / `🔓 解封` 按钮。
   - **下架瓶子视图（`SearchBottleModal` + `ModExpireSelectView`）**：
     - 弹窗输关键词（留空列出最近 25 个非 expired 瓶子）→ 下拉选瓶子 → 确认手动下架（调用 `expire_bottle` 并允许风纪委员权限）。
   - **禁止使用 `self.disable_all_items()`**（discord.py `ui.View` 无此方法，必须 `for child in self.children: child.disabled = True`）。
   - **所有 Modal 均用 `ui.Label` 包裹 `ui.TextInput`**（遵循 `bottle/panel.py` 的 discord.py 2.7.1 规范）。

---

## 8. 测试与验收标准

使用标准库 `unittest`（`.venv` 未安装 `pytest`），全部命令在 `odysseia_ticket_bot/` 根目录通过 `.venv\Scripts\python.exe` 运行：

1. `python -m unittest governance/test_governance.py -v`
   - 公式单调性与上下界夹紧（冷/常/热场景下 $K$、$Q_{\text{release}}$、$A_{\text{max}}$、$Q_{\text{draw}}$、$H_{\text{eff}}$、$Q_{\text{report\_base}}$）
   - `report_k_min < 2` 校验失败（fail-loud）
   - `observed_days` 冷启动不稀释均值；7 天滚动窗口自动清理旧日桶
   - 恶意误报扣减个人举报额 + 误报达阈值自动触发举报权冷却
   - 阶梯封禁天数计算 + 累犯触发 `escalate`
   - 案卷留档到期自动清理（撤销举报人 ID）；`revoke(as_false_positive=True)` 准确扣除作者污点并累加举报人误报数
   - 宏观异常激增判定与冷却防重复
   - `resolve_messageable` 兼容 `TextChannel`、`Thread`（`get_channel_or_thread`）、`fetch_channel` fallback 与 `channel_id=0`
   - `format_public_policy` 与 `format_user_status` 含完整核心数字与误报扣减明文
2. `python -m unittest bottle/test_bottle_governance.py -v`
   - 旧 3 字段 `bottle_{guild_id}.toml` 无缝加载（向后兼容）
   - 旧 `bottle_data.json`（不含 `reports` / `removed_by_report_at`）无缝加载
   - 完整闭环：发瓶 → 达每日上限/在海上限拦截 → 沉睡激活受在海上限截断 → 达每日打捞上限拦截（海空不扣） → 动态持有上限拦截 → 多人举报（重复举报拒绝、自举报拒绝、已举报瓶子不再被该用户捞到） → 凑够 $K$ 票自动下架 + 自动封禁 → 禁言期间全部业务操作被统一拒绝 → 风纪误判撤销后作者立刻恢复、污点清零、举报人个人额度立刻减少 → 再次误判触发举报冷却
   - 权限边界：普通成员无法执行风纪操作；`moderator_role_ids` 风纪委员可以执行风纪操作但不能改 TOML
3. `python utility/test_command_naming.py` — 必须全部通过（命名守卫 A + B）。
4. 更新管理员手册 `docs/bottle-doc.md`：说明新功能、新 TOML 字段、风纪委员与规则面板用法，**严禁出现任何代码级操作指引**（`AGENTS.md` Lesson 4）。
