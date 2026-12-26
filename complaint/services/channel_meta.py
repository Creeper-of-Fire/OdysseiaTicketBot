from __future__ import annotations

import asyncio
from weakref import WeakValueDictionary

from pydantic import BaseModel, Field

from utility.base_data_manager import AsyncGuildDataManager


class ScheduledClose(BaseModel):
    due_at: int = Field(gt=0)  # UTC Unix 秒
    operator_id: int = Field(gt=0)
    # 提交定时弹窗时的 Discord 交互 ID。旧计划没有可靠起点，只监听新发言。
    created_id: int | None = Field(default=None, gt=0)


class ComplaintChannelMeta(BaseModel):
    """投诉频道的元数据，关联频道与投诉人和类型。"""

    complainant_id: int
    type_id: str
    form_data: dict[str, str] = {}
    # 工单创建时使用的界面语言；旧数据缺省为中文。
    locale: str = "zh"
    scheduled_close: ScheduledClose | None = None


class GuildComplaintData(BaseModel):
    """单个服务器的投诉频道注册表。"""

    channels: dict[str, ComplaintChannelMeta] = Field(default_factory=dict)


class ComplaintChannelManager(AsyncGuildDataManager[GuildComplaintData]):
    """管理投诉频道的注册、查询和移除。"""
    DATA_FILENAME = "complaint_channels"
    GUILD_MODEL = GuildComplaintData

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._ticket_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()

    def ticket_lock(self, channel_id: int) -> asyncio.Lock:
        """同一工单的定时、手动归档、删除和转接互斥。"""
        return self._ticket_locks.setdefault(channel_id, asyncio.Lock())

    async def set_schedule(
        self, meta: ComplaintChannelMeta, schedule: ScheduledClose | None,
    ) -> None:
        """调用方已持有工单锁。写盘失败时保留原计划，不能误报取消成功。"""
        async with self._lock:
            previous = meta.scheduled_close
            meta.scheduled_close = schedule
            try:
                await asyncio.to_thread(
                    self._write_to_file_sync, self._serialize_data(), raise_on_error=True,
                )
            except Exception:
                meta.scheduled_close = previous
                raise

    def register_channel(
        self, guild_id: int, channel_id: int, meta: ComplaintChannelMeta,
    ) -> None:
        """注册一个新的投诉频道及其元数据。"""
        guild = self.ensure_guild(guild_id)
        guild.channels[str(channel_id)] = meta

    def get_channel_meta(
        self, guild_id: int, channel_id: int,
    ) -> ComplaintChannelMeta | None:
        """获取指定频道的元数据，不存在则返回 None。"""
        guild = self.get_guild(guild_id)
        if guild is None:
            return None
        return guild.channels.get(str(channel_id))

    def remove_channel(self, guild_id: int, channel_id: int) -> None:
        """移除指定频道的注册记录。"""
        guild = self.get_guild(guild_id)
        if guild is not None:
            guild.channels.pop(str(channel_id), None)
