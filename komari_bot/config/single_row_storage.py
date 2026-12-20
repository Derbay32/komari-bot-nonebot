"""单行修订强类型表持久化共享深模块。

每个强类型配置 / Prompt 资源对应一张单行表（主键 ``id=1``、CAS 修订号
``revision``、写入时间 ``updated_at``）。本模块统一承载：

- nonebot-plugin-orm 应用会话与一次性私有引擎会话桥接；
- 跨线程同步桥（绑定应用事件循环后 ``run_coroutine_threadsafe``，未绑定
  或循环未运行时使用一次性事件循环与一次性引擎）及事件循环内阻塞保护；
- 生命周期状态（绑定循环、关闭、关闭态拒绝后续操作）；
- 单行原子 CAS SQL 操作，统一显式 UTC ``updated_at``。

各存储门面（``ConfigStorage`` / ``PromptStorage``）只保留自身领域职责
（配置的 JSONB 序列化与 revision 轮询、Prompt 的字段校验与缓存失效），
通过构造参数注入模型解析器、快照转换器与写入载荷构造器，复用本模块的
全部持久化逻辑与错误消息模板。
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Coroutine
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from komari_bot.config.typed_config import TypedConfigModel
from komari_bot.db.orm_config import get_orm_database_url

type _SessionOperation[T] = Callable[[AsyncSession], Coroutine[Any, Any, T]]
type _ModelResolver = Callable[[str], type[TypedConfigModel] | None]
type _SnapshotBuilder[SnapshotT] = Callable[[str, TypedConfigModel], SnapshotT]
type _PayloadWriter = Callable[
    [type[TypedConfigModel], Any, set[str] | None], dict[str, Any]
]
type _WriteValidator[SnapshotT] = Callable[[SnapshotT], Any]
type _AppLoopCallback = Callable[[asyncio.AbstractEventLoop], None]
type _ClosedSyncCallback = Callable[[asyncio.AbstractEventLoop | None], None]
type _ClosedAsyncCallback = Callable[[], Coroutine[Any, Any, None]]

DEFAULT_STORAGE_TIMEOUT_SECONDS = 5.0
"""同步桥等待跨线程操作完成的默认超时秒数。"""


@dataclass(frozen=True, slots=True)
class SingleRowStorageMessages:
    """存储门面专属的错误消息模板。

    ``unregistered_model`` 与 ``missing_row`` 使用 ``{key}`` 占位符，调用
    ``format(key=...)`` 还原各资源类别既有的精确中文错误文案。
    """

    closed: str
    loop_guard: str
    timeout: str
    unregistered_model: str
    missing_row: str

    def unregistered_model_error(self, key: str) -> str:
        """返回未注册模型的错误消息。"""
        return self.unregistered_model.format(key=key)

    def row_missing_error(self, key: str) -> str:
        """返回写入后缺失记录的错误消息。"""
        return self.missing_row.format(key=key)


def _utcnow() -> datetime:
    """返回带时区的当前 UTC 时间。"""
    return datetime.now(UTC)


async def _run_session_operation[T](
    session: AsyncSession,
    operation: _SessionOperation[T],
) -> T:
    """在单个会话上执行操作，异常回滚，结束始终关闭会话。"""
    try:
        return await operation(session)
    except BaseException:
        with suppress(Exception):
            await session.rollback()
        raise
    finally:
        await session.close()


def _build_revision_update_statement(
    model_cls: type[TypedConfigModel],
    expected_revision: int,
    values: dict[str, Any],
) -> Any:
    """构造按修订号 CAS 更新整行并返回新行的 UPDATE 语句。"""
    table = model_cls.__table__
    return (
        update(model_cls)
        .where(
            table.c.id == 1,
            table.c.revision == expected_revision,
        )
        .values(
            revision=table.c.revision + 1,
            updated_at=_utcnow(),
            **values,
        )
        .returning(model_cls)
    )


class SingleRowTypedTableStorage[SnapshotT]:
    """单行修订强类型表的共享持久化深模块。"""

    def __init__(
        self,
        *,
        messages: SingleRowStorageMessages,
        model_resolver: _ModelResolver,
        snapshot_from_entity: _SnapshotBuilder[SnapshotT],
        write_values: _PayloadWriter,
        timeout_seconds: float | None = None,
        on_app_loop_bound: _AppLoopCallback | None = None,
        on_closed_sync: _ClosedSyncCallback | None = None,
        on_closed_async: _ClosedAsyncCallback | None = None,
    ) -> None:
        self._messages = messages
        self._model_resolver = model_resolver
        self._snapshot_from_entity = snapshot_from_entity
        self._write_values = write_values
        self._timeout_seconds = (
            DEFAULT_STORAGE_TIMEOUT_SECONDS
            if timeout_seconds is None
            else timeout_seconds
        )
        self._on_app_loop_bound = on_app_loop_bound
        self._on_closed_sync = on_closed_sync
        self._on_closed_async = on_closed_async
        self._state_lock = threading.RLock()
        self._closed = False
        self._app_loop: asyncio.AbstractEventLoop | None = None

    # ------------------------------ 生命周期 ------------------------------

    def bind_app_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """绑定应用事件循环，供同步桥跨线程提交使用。"""
        with self._state_lock:
            if self._closed or (self._app_loop is loop and loop.is_closed()):
                return
            self._app_loop = loop
            if self._on_app_loop_bound is not None:
                self._on_app_loop_bound(loop)

    def close(self) -> None:
        """同步关闭存储并拒绝后续操作；首个关闭者独占收束回调。"""
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            loop = self._app_loop
            self._app_loop = None
        if self._on_closed_sync is not None:
            self._on_closed_sync(loop)

    async def close_async(self) -> None:
        """异步关闭存储并等待可选后台任务收束；首个关闭者独占收束回调。"""
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            self._app_loop = None
        if self._on_closed_async is not None:
            await self._on_closed_async()

    @property
    def closed(self) -> bool:
        """是否已关闭。"""
        return self._closed

    def _require_open(self) -> None:
        with self._state_lock:
            if self._closed:
                msg = self._messages.closed
                raise RuntimeError(msg)

    # ------------------------------ 模型解析 ------------------------------

    def resolve_model(self, key: str) -> type[TypedConfigModel]:
        """解析资源对应的强类型表模型；未注册时按配置消息失败。"""
        model_cls = self._model_resolver(key)
        if model_cls is None:
            msg = self._messages.unregistered_model_error(key)
            raise RuntimeError(msg)
        return model_cls

    # ------------------------------ 会话桥接 ------------------------------

    @staticmethod
    def open_app_session() -> AsyncSession:
        """打开 nonebot-plugin-orm 应用会话（永不负责销毁共享引擎）。"""
        from nonebot_plugin_orm import get_session

        return get_session(expire_on_commit=False)

    async def _run_on_app_session[T](self, operation: _SessionOperation[T]) -> T:
        session = self.open_app_session()
        return await _run_session_operation(session, operation)

    async def _run_on_private_engine[T](self, operation: _SessionOperation[T]) -> T:
        """在一次性事件循环上用一次性引擎执行单步操作。

        URL 统一读取 nonebot-plugin-orm 权威的 ``SQLALCHEMY_DATABASE_URL``。
        """
        engine = create_async_engine(get_orm_database_url())
        factory = async_sessionmaker(engine, expire_on_commit=False)
        session = factory()
        try:
            return await _run_session_operation(session, operation)
        finally:
            await engine.dispose()

    def _run_sync[T](self, operation: _SessionOperation[T]) -> T:
        """同步入口：线程上桥接异步实现，事件循环内禁用。"""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            msg = self._messages.loop_guard
            raise RuntimeError(msg)

        app_loop = self._app_loop
        if app_loop is not None and app_loop.is_running():
            future = asyncio.run_coroutine_threadsafe(
                self._run_on_app_session(operation), app_loop
            )
            try:
                return future.result(timeout=self._timeout_seconds)
            except FutureTimeoutError as exc:
                future.cancel()
                msg = self._messages.timeout
                raise RuntimeError(msg) from exc
        return asyncio.run(self._run_on_private_engine(operation))

    # ------------------------------ 单行 SQL 操作 ------------------------------

    async def _execute_returning_snapshot(
        self,
        session: AsyncSession,
        key: str,
        statement: Any,
    ) -> SnapshotT | None:
        """执行 RETURNING 语句并返回提交后的快照；无行时提交并返回 ``None``。"""
        result = await session.execute(statement)
        entity = result.scalars().first()
        if entity is None:
            await session.commit()
            return None
        stored = self._snapshot_from_entity(key, entity)
        await session.commit()
        return stored

    def _fetch_op(self, key: str) -> _SessionOperation[SnapshotT | None]:
        async def operation(session: AsyncSession) -> SnapshotT | None:
            model_cls = self.resolve_model(key)
            entity = await session.get(model_cls, 1)
            if entity is None:
                return None
            return self._snapshot_from_entity(key, entity)

        return operation

    def _insert_if_absent_op(
        self, *, key: str, payload: Any
    ) -> _SessionOperation[SnapshotT]:
        async def operation(session: AsyncSession) -> SnapshotT:
            model_cls = self.resolve_model(key)
            entity = await session.get(model_cls, 1)
            if entity is not None:
                return self._snapshot_from_entity(key, entity)
            statement = (
                postgres_insert(model_cls)
                .values(
                    id=1,
                    revision=1,
                    updated_at=_utcnow(),
                    **self._write_values(model_cls, payload, None),
                )
                .on_conflict_do_nothing(index_elements=["id"])
            )
            await session.execute(statement)
            entity = await session.get(model_cls, 1)
            if entity is None:
                msg = self._messages.row_missing_error(key)
                raise RuntimeError(msg)
            stored = self._snapshot_from_entity(key, entity)
            await session.commit()
            return stored

        return operation

    def _upsert_op(self, *, key: str, payload: Any) -> _SessionOperation[SnapshotT]:
        async def operation(session: AsyncSession) -> SnapshotT:
            model_cls = self.resolve_model(key)
            table = model_cls.__table__
            values = self._write_values(model_cls, payload, None)
            statement = (
                postgres_insert(model_cls)
                .values(id=1, revision=1, updated_at=_utcnow(), **values)
                .on_conflict_do_update(
                    index_elements=["id"],
                    set_={
                        **values,
                        "revision": table.c.revision + 1,
                        "updated_at": _utcnow(),
                    },
                )
                .returning(model_cls)
            )
            result = await session.execute(statement)
            entity = result.scalars().first()
            if entity is None:
                msg = self._messages.row_missing_error(key)
                raise RuntimeError(msg)
            stored = self._snapshot_from_entity(key, entity)
            await session.commit()
            return stored

        return operation

    def _update_if_unchanged_op(
        self,
        *,
        key: str,
        payload: Any,
        expected_updated_at: datetime,
    ) -> _SessionOperation[SnapshotT | None]:
        async def operation(session: AsyncSession) -> SnapshotT | None:
            model_cls = self.resolve_model(key)
            table = model_cls.__table__
            statement = (
                update(model_cls)
                .where(
                    table.c.id == 1,
                    table.c.updated_at == expected_updated_at,
                )
                .values(
                    revision=table.c.revision + 1,
                    updated_at=_utcnow(),
                    **self._write_values(model_cls, payload, None),
                )
                .returning(model_cls)
            )
            return await self._execute_returning_snapshot(session, key, statement)

        return operation

    def _update_fields_if_revision_op(
        self,
        *,
        key: str,
        payload: Any,
        field_names: set[str],
        expected_revision: int,
    ) -> _SessionOperation[SnapshotT | None]:
        async def operation(session: AsyncSession) -> SnapshotT | None:
            model_cls = self.resolve_model(key)
            statement = _build_revision_update_statement(
                model_cls,
                expected_revision,
                self._write_values(model_cls, payload, field_names),
            )
            return await self._execute_returning_snapshot(session, key, statement)

        return operation

    def _replace_if_revision_op(
        self,
        *,
        key: str,
        payload: Any,
        expected_revision: int,
    ) -> _SessionOperation[SnapshotT | None]:
        async def operation(session: AsyncSession) -> SnapshotT | None:
            model_cls = self.resolve_model(key)
            values = self._write_values(model_cls, payload, None)
            if expected_revision == 0:
                statement = (
                    postgres_insert(model_cls)
                    .values(id=1, revision=1, updated_at=_utcnow(), **values)
                    .on_conflict_do_nothing(index_elements=["id"])
                    .returning(model_cls)
                )
            else:
                statement = _build_revision_update_statement(
                    model_cls, expected_revision, values
                )
            return await self._execute_returning_snapshot(session, key, statement)

        return operation

    def _update_field_transactional_if_revision_op(
        self,
        *,
        key: str,
        field_name: str,
        expected_revision: int,
        validator: _WriteValidator[SnapshotT],
    ) -> _SessionOperation[SnapshotT | None]:
        async def operation(session: AsyncSession) -> SnapshotT | None:
            model_cls = self.resolve_model(key)
            table = model_cls.__table__
            locked_result = await session.execute(
                select(model_cls).where(table.c.id == 1).with_for_update()
            )
            entity = locked_result.scalars().first()
            if entity is None or int(entity.revision) != expected_revision:
                await session.rollback()
                return None

            current_stored = self._snapshot_from_entity(key, entity)
            new_payload = validator(current_stored)

            session.expire(entity)
            statement = (
                update(model_cls)
                .where(
                    table.c.id == 1,
                    table.c.revision == expected_revision,
                )
                .values(
                    revision=expected_revision + 1,
                    updated_at=_utcnow(),
                    **self._write_values(model_cls, new_payload, {field_name}),
                )
                .returning(model_cls)
                .execution_options(populate_existing=True)
            )
            result = await session.execute(statement)
            updated_entity = result.scalars().first()
            if updated_entity is None:
                await session.rollback()
                return None
            stored = self._snapshot_from_entity(key, updated_entity)
            await session.commit()
            return stored

        return operation

    # ------------------------------ 公共 API ------------------------------

    def fetch(self, key: str) -> SnapshotT | None:
        """读取单行快照；记录缺失时返回 ``None``。"""
        self._require_open()
        return self._run_sync(self._fetch_op(key))

    async def fetch_async(self, key: str) -> SnapshotT | None:
        """异步读取单行快照；记录缺失时返回 ``None``。"""
        self._require_open()
        return await self._run_on_app_session(self._fetch_op(key))

    def insert_if_absent(self, *, key: str, payload: Any) -> SnapshotT:
        """仅在记录不存在时初始化；已存在时返回既有快照且不提交。"""
        self._require_open()
        return self._run_sync(self._insert_if_absent_op(key=key, payload=payload))

    async def insert_if_absent_async(self, *, key: str, payload: Any) -> SnapshotT:
        """异步执行只插入不覆盖的单行初始化。"""
        self._require_open()
        return await self._run_on_app_session(
            self._insert_if_absent_op(key=key, payload=payload)
        )

    def upsert(self, *, key: str, payload: Any) -> SnapshotT:
        """写入单行；已存在时整行覆盖并递增修订号。"""
        self._require_open()
        return self._run_sync(self._upsert_op(key=key, payload=payload))

    async def upsert_async(self, *, key: str, payload: Any) -> SnapshotT:
        """异步写入单行；已存在时整行覆盖并递增修订号。"""
        self._require_open()
        return await self._run_on_app_session(self._upsert_op(key=key, payload=payload))

    def update_if_unchanged(
        self,
        *,
        key: str,
        payload: Any,
        expected_updated_at: datetime,
    ) -> SnapshotT | None:
        """仅当写入时间未被修改时更新整行。"""
        self._require_open()
        return self._run_sync(
            self._update_if_unchanged_op(
                key=key,
                payload=payload,
                expected_updated_at=expected_updated_at,
            )
        )

    async def update_if_unchanged_async(
        self,
        *,
        key: str,
        payload: Any,
        expected_updated_at: datetime,
    ) -> SnapshotT | None:
        """异步仅当写入时间未被修改时更新整行。"""
        self._require_open()
        return await self._run_on_app_session(
            self._update_if_unchanged_op(
                key=key,
                payload=payload,
                expected_updated_at=expected_updated_at,
            )
        )

    def update_fields_if_revision(
        self,
        *,
        key: str,
        payload: Any,
        field_names: set[str],
        expected_revision: int,
    ) -> SnapshotT | None:
        """仅当修订号匹配时原子更新指定字段。"""
        self._require_open()
        return self._run_sync(
            self._update_fields_if_revision_op(
                key=key,
                payload=payload,
                field_names=field_names,
                expected_revision=expected_revision,
            )
        )

    async def update_fields_if_revision_async(
        self,
        *,
        key: str,
        payload: Any,
        field_names: set[str],
        expected_revision: int,
    ) -> SnapshotT | None:
        """异步仅当修订号匹配时原子更新指定字段。"""
        self._require_open()
        return await self._run_on_app_session(
            self._update_fields_if_revision_op(
                key=key,
                payload=payload,
                field_names=field_names,
                expected_revision=expected_revision,
            )
        )

    async def replace_if_revision_async(
        self,
        *,
        key: str,
        payload: Any,
        expected_revision: int,
    ) -> SnapshotT | None:
        """仅当修订号匹配时替换整行；``0`` 表示仅允许首次创建。"""
        self._require_open()
        return await self._run_on_app_session(
            self._replace_if_revision_op(
                key=key,
                payload=payload,
                expected_revision=expected_revision,
            )
        )

    async def update_field_transactional_if_revision_async(
        self,
        *,
        key: str,
        field_name: str,
        expected_revision: int,
        validator: _WriteValidator[SnapshotT],
    ) -> SnapshotT | None:
        """在单事务行锁内核对修订、执行校验并原子递增更新单字段。"""
        self._require_open()
        return await self._run_on_app_session(
            self._update_field_transactional_if_revision_op(
                key=key,
                field_name=field_name,
                expected_revision=expected_revision,
                validator=validator,
            )
        )
