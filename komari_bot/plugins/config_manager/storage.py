"""config_manager 的 PostgreSQL 强类型配置存储层。

每个动态配置资源对应一张 ``TypedConfigModel`` 单行表（主键 ``id=1``、
CAS 修订号 ``revision``、写入时间 ``updated_at``），由 Alembic 迁移统一
建表。本模块保留配置领域职责：

- JSONB 列与 Python 值的写入载荷序列化；
- 应用事件循环上按可用性与陈旧时间轮询各配置表 ``revision`` 并分发
  不可变快照（跨进程变更传播，不使用 asyncpg LISTEN/NOTIFY）；
- 单例生命周期与关闭时精确取消并等待轮询任务。

会话桥接、生命周期的关闭态门禁、模型解析与单行 CAS SQL 均由共享深模块
``komari_bot.config.single_row_storage`` 统一实现，本门面只做参数映射与
配置专属的轮询转发。
"""

from __future__ import annotations

import asyncio
import threading
from contextlib import suppress
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING, Any, ClassVar

from nonebot import logger
from sqlalchemy import literal, select, union_all
from sqlalchemy.types import JSON as SQLAlchemyJSON  # noqa: N811

from komari_bot.config.single_row_storage import (
    SingleRowStorageMessages,
    SingleRowTypedTableStorage,
)
from komari_bot.config.typed_config import (
    TypedConfigModel,
    ensure_typed_config_model,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from pydantic import BaseModel
    from sqlalchemy.ext.asyncio import AsyncSession

_CONFIG_WATCH_MIN_INTERVAL_SECONDS = 0.05
_CONFIG_WATCH_RETRY_SECONDS = 1.0

_CONFIG_STORAGE_MESSAGES = SingleRowStorageMessages(
    closed="配置存储已关闭",
    loop_guard="事件循环内禁止阻塞等待配置存储，请改用对应的 _async 方法",
    timeout="配置存储操作超时",
    unregistered_model="配置资源 {key} 未注册强类型配置表",
    missing_row="配置初始化后未找到记录: {key}",
)


@dataclass(frozen=True, slots=True)
class StoredConfig:
    """已存储的插件配置快照（不含存储专用字段）。"""

    plugin_name: str
    config_data: dict[str, Any]
    revision: int
    updated_at: datetime


@dataclass(slots=True)
class _ConfigWatcher:
    """一个进程内配置快照订阅。"""

    callback: Callable[[StoredConfig], None]
    max_staleness_seconds: float
    last_checked_at: float = 0.0


def _stored_config_from_model(
    plugin_name: str, entity: TypedConfigModel
) -> StoredConfig:
    """把单行表实体转换为不可变配置快照。"""
    return StoredConfig(
        plugin_name=plugin_name,
        config_data=entity.model_dump(mode="json"),
        revision=int(entity.revision),
        updated_at=entity.updated_at,
    )


def _write_values(
    model_cls: type[TypedConfigModel],
    config: BaseModel,
    field_names: set[str] | None,
) -> dict[str, Any]:
    """按列类型挑选写入值：JSONB 列写 JSON 值，其余列写 Python 值。"""
    python_data = config.model_dump()
    json_data = config.model_dump(mode="json")
    names = set(python_data) if field_names is None else set(field_names)
    table = model_cls.__table__
    values: dict[str, Any] = {}
    for name in sorted(names):
        column = table.c[name]
        if isinstance(column.type, SQLAlchemyJSON):
            values[name] = json_data[name]
        else:
            values[name] = python_data[name]
    return values


class _ConfigTableStorage(SingleRowTypedTableStorage[StoredConfig]):
    """把共享存储的生命周期钩子桥接到配置轮询任务。"""

    def __init__(self, owner: ConfigStorage, *, timeout_seconds: float) -> None:
        super().__init__(
            messages=_CONFIG_STORAGE_MESSAGES,
            model_resolver=ensure_typed_config_model,
            snapshot_from_entity=_stored_config_from_model,
            write_values=_write_values,
            timeout_seconds=timeout_seconds,
        )
        self._owner = owner

    def _loop_is_stale(self, loop: asyncio.AbstractEventLoop) -> bool:
        """拒绝把已关闭的同一事件循环再次绑定为应用循环。"""
        return self._app_loop is loop and loop.is_closed()

    def _on_app_loop_bound(self, loop: asyncio.AbstractEventLoop) -> None:
        """绑定应用事件循环后启动 revision 轮询任务。"""
        self._owner._start_watch_task(loop)

    def _on_closed_sync(self, loop: asyncio.AbstractEventLoop | None) -> None:
        """同步关闭时丢弃 watcher 引用，并向已绑定循环调度任务取消。"""
        self._owner._handle_storage_closed_sync(loop)

    async def _on_closed_async(self) -> None:
        """异步关闭时取消并等待轮询任务退出。"""
        await self._owner._handle_storage_closed_async()


class ConfigStorage:
    """PostgreSQL 强类型配置存储门面。"""

    def __init__(self, *, timeout_seconds: float = 5.0) -> None:
        self._table = _ConfigTableStorage(
            self, timeout_seconds=timeout_seconds
        )
        self._watcher_lock = threading.RLock()
        self._watch_loop: asyncio.AbstractEventLoop | None = None
        self._watchers: dict[str, list[_ConfigWatcher]] = {}
        self._pending_watch_names: set[str] = set()
        self._last_known_revisions: dict[str, int] = {}
        self._watch_event: asyncio.Event | None = None
        self._watch_task: asyncio.Task[None] | None = None

    # ------------------------------ 生命周期 ------------------------------

    def bind_app_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """绑定应用事件循环并启动 revision 轮询任务。"""
        self._table.bind_app_loop(loop)

    async def close_async(self) -> None:
        """停止轮询任务并等待其退出。"""
        await self._table.close_async()

    def close(self) -> None:
        """同步标记关闭并取消已绑定的轮询任务（无法在此等待）。"""
        self._table.close()

    @property
    def closed(self) -> bool:
        """是否已关闭。"""
        return self._table.closed

    def _start_watch_task(self, loop: asyncio.AbstractEventLoop) -> None:
        with self._watcher_lock:
            self._watch_loop = loop
            if self._watch_task is not None and not self._watch_task.done():
                return
            self._watch_event = asyncio.Event()
            self._watch_task = loop.create_task(
                self._watch_config_changes(),
                name="komari-config-revision-watcher",
            )

    def _handle_storage_closed_sync(
        self, loop: asyncio.AbstractEventLoop | None
    ) -> None:
        with self._watcher_lock:
            task = self._watch_task
            self._watch_task = None
            self._watch_event = None
            self._watch_loop = None
        if task is not None and loop is not None:
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(task.cancel)

    async def _handle_storage_closed_async(self) -> None:
        with self._watcher_lock:
            task = self._watch_task
            self._watch_task = None
            self._watch_event = None
            self._watch_loop = None
        if task is not None:
            task.cancel()
            with suppress(BaseException):
                await task

    # ------------------------------ 快照订阅 ------------------------------

    def register_watcher(
        self,
        plugin_name: str,
        callback: Callable[[StoredConfig], None],
        *,
        max_staleness_seconds: float,
    ) -> None:
        """订阅配置变更；由轮询任务按陈旧时间与 revision 变化分发快照。"""
        watcher = _ConfigWatcher(
            callback=callback,
            max_staleness_seconds=max(0.1, float(max_staleness_seconds)),
        )
        with self._watcher_lock:
            self._watchers.setdefault(plugin_name, []).append(watcher)
            event = self._watch_event
            loop = self._watch_loop
        if event is not None and loop is not None and loop.is_running():
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(event.set)

    def _collect_due_watch_names(self) -> set[str]:
        now = monotonic()
        with self._watcher_lock:
            names = set(self._pending_watch_names)
            self._pending_watch_names.clear()
            for plugin_name, watchers in self._watchers.items():
                if any(
                    now - watcher.last_checked_at
                    >= watcher.max_staleness_seconds
                    for watcher in watchers
                ):
                    names.add(plugin_name)
        return names

    def _next_watch_timeout(self) -> float:
        now = monotonic()
        with self._watcher_lock:
            remaining = [
                watcher.max_staleness_seconds - (now - watcher.last_checked_at)
                for watchers in self._watchers.values()
                for watcher in watchers
            ]
        if not remaining:
            return _CONFIG_WATCH_RETRY_SECONDS
        return max(_CONFIG_WATCH_MIN_INTERVAL_SECONDS, min(remaining))

    async def _detect_revision_changes(self, session: AsyncSession) -> set[str]:
        with self._watcher_lock:
            watched = sorted(self._watchers)
        queries = []
        for plugin_name in watched:
            model_cls = ensure_typed_config_model(plugin_name)
            if model_cls is None:
                continue
            table = model_cls.__table__
            queries.append(
                select(
                    literal(plugin_name).label("plugin_name"),
                    table.c.revision.label("revision"),
                )
            )
        if not queries:
            return set()
        result = await session.execute(union_all(*queries))
        changed: set[str] = set()
        for row in result:
            revision = int(row.revision)
            last_known = self._last_known_revisions.get(row.plugin_name)
            if last_known is None or last_known == revision:
                self._last_known_revisions[row.plugin_name] = revision
                continue
            self._last_known_revisions[row.plugin_name] = revision
            changed.add(str(row.plugin_name))
        return changed

    async def _refresh_watchers(
        self,
        session: AsyncSession,
        plugin_names: set[str],
    ) -> None:
        if not plugin_names:
            return
        snapshots: dict[str, StoredConfig] = {}
        for plugin_name in sorted(plugin_names):
            model_cls = ensure_typed_config_model(plugin_name)
            if model_cls is None:
                continue
            entity = await session.get(model_cls, 1)
            if entity is None:
                continue
            snapshots[plugin_name] = _stored_config_from_model(
                plugin_name, entity
            )
        checked_at = monotonic()
        with self._watcher_lock:
            watcher_snapshots = {
                plugin_name: tuple(self._watchers.get(plugin_name, ()))
                for plugin_name in plugin_names
            }
            for watchers in watcher_snapshots.values():
                for watcher in watchers:
                    watcher.last_checked_at = checked_at

        for plugin_name, watchers in watcher_snapshots.items():
            snapshot = snapshots.get(plugin_name)
            if snapshot is None:
                continue
            for watcher in watchers:
                try:
                    watcher.callback(snapshot)
                except Exception as exc:
                    logger.warning(
                        "配置快照订阅回调失败: plugin={}, error={}",
                        plugin_name,
                        type(exc).__name__,
                    )

    async def _watch_config_changes(self) -> None:
        """轮询各配置表 revision，并按陈旧时间分发快照。"""
        while not self._table.closed:
            try:
                session = self._table.open_app_session()
                try:
                    changed = await self._detect_revision_changes(session)
                    if changed:
                        with self._watcher_lock:
                            self._pending_watch_names.update(
                                changed & set(self._watchers)
                            )
                    due = self._collect_due_watch_names()
                    await self._refresh_watchers(session, due)
                finally:
                    await session.close()

                with self._watcher_lock:
                    event = self._watch_event
                if event is None:
                    return
                event.clear()
                with suppress(TimeoutError):
                    await asyncio.wait_for(
                        event.wait(),
                        timeout=self._next_watch_timeout(),
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not self._table.closed:
                    logger.warning(
                        "配置变更轮询暂时中断，将自动重试: error={}",
                        type(exc).__name__,
                    )
                    await asyncio.sleep(_CONFIG_WATCH_RETRY_SECONDS)

    # ------------------------------ 公共 API ------------------------------

    def fetch(self, plugin_name: str) -> StoredConfig | None:
        """按插件名读取配置快照。"""
        return self._table.fetch(plugin_name)

    async def fetch_async(self, plugin_name: str) -> StoredConfig | None:
        """按插件名异步读取配置快照。"""
        return await self._table.fetch_async(plugin_name)

    def insert_if_absent(
        self,
        *,
        plugin_name: str,
        config: BaseModel,
    ) -> StoredConfig:
        """仅在配置不存在时初始化，否则返回并发写入的现有快照。"""
        return self._table.insert_if_absent(key=plugin_name, payload=config)

    async def insert_if_absent_async(
        self,
        *,
        plugin_name: str,
        config: BaseModel,
    ) -> StoredConfig:
        """异步执行只插入不覆盖的配置初始化。"""
        return await self._table.insert_if_absent_async(
            key=plugin_name, payload=config
        )

    def update_if_unchanged(
        self,
        *,
        plugin_name: str,
        config: BaseModel,
        expected_updated_at: datetime,
    ) -> StoredConfig | None:
        """仅在记录未被其他写入修改时更新整份配置。"""
        return self._table.update_if_unchanged(
            key=plugin_name,
            payload=config,
            expected_updated_at=expected_updated_at,
        )

    async def update_if_unchanged_async(
        self,
        *,
        plugin_name: str,
        config: BaseModel,
        expected_updated_at: datetime,
    ) -> StoredConfig | None:
        """记录未变化时异步更新整份配置。"""
        return await self._table.update_if_unchanged_async(
            key=plugin_name,
            payload=config,
            expected_updated_at=expected_updated_at,
        )

    def update_fields_if_revision(
        self,
        *,
        plugin_name: str,
        config: BaseModel,
        field_names: set[str],
        expected_revision: int,
    ) -> StoredConfig | None:
        """仅在修订号匹配时原子更新指定字段。"""
        return self._table.update_fields_if_revision(
            key=plugin_name,
            payload=config,
            field_names=field_names,
            expected_revision=expected_revision,
        )

    async def update_fields_if_revision_async(
        self,
        *,
        plugin_name: str,
        config: BaseModel,
        field_names: set[str],
        expected_revision: int,
    ) -> StoredConfig | None:
        """异步原子更新指定字段，并校验修订号。"""
        return await self._table.update_fields_if_revision_async(
            key=plugin_name,
            payload=config,
            field_names=field_names,
            expected_revision=expected_revision,
        )

    async def update_field_transactional_if_revision_async(
        self,
        *,
        plugin_name: str,
        field_name: str,
        expected_revision: int,
        validator: Callable[[StoredConfig], BaseModel],
    ) -> StoredConfig | None:
        """在单事务行锁内核对修订、基于当期兄弟字段校验并原子递增更新。"""
        return await self._table.update_field_transactional_if_revision_async(
            key=plugin_name,
            field_name=field_name,
            expected_revision=expected_revision,
            validator=validator,
        )


class _StorageState:
    storage: ClassVar[ConfigStorage | None] = None
    lock: ClassVar[threading.RLock] = threading.RLock()


def get_config_storage() -> ConfigStorage:
    """获取全局配置存储。"""
    if _StorageState.storage is None:
        with _StorageState.lock:
            if _StorageState.storage is None:
                _StorageState.storage = ConfigStorage()
    assert _StorageState.storage is not None
    return _StorageState.storage


async def close_config_storage_if_created() -> None:
    """关闭已创建的全局配置存储，不在关闭阶段创建新实例。"""
    with _StorageState.lock:
        storage = _StorageState.storage
        if storage is None:
            return
        _StorageState.storage = None
    await storage.close_async()
