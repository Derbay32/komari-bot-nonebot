"""单行修订强类型表持久化共享深模块测试（TSK-245）。

通过 ``SingleRowTypedTableStorage`` 的公开接口验证会话桥接、生命周期、
模型解析与单行 CAS 语义；需要真实数据库语义的部分由
``KOMARI_TEST_POSTGRES_URL`` 门控并在与 nonebot 配置同库时执行。
"""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import types
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

import pytest
from sqlalchemy import delete

from komari_bot.config.single_row_storage import (
    SingleRowStorageMessages,
    SingleRowTypedTableStorage,
)
from komari_bot.config.typed_config import (
    TypedConfigModel,
    ensure_typed_config_model,
)
from komari_bot.plugins.user_data.config_schema import (
    DynamicConfigSchema as UserDataConfigSchema,
)
from tests.pg_support import reset_shared_orm_engine

POSTGRES_URL = os.getenv("KOMARI_TEST_POSTGRES_URL", "")
KEY = "user_data"


@dataclass(frozen=True, slots=True)
class _Snapshot:
    key: str
    data: dict[str, Any]
    revision: int
    updated_at: datetime


_MESSAGES = SingleRowStorageMessages(
    closed="测试存储已关闭",
    loop_guard="事件循环内禁止阻塞等待测试存储，请改用对应的 _async 方法",
    timeout="测试存储操作超时",
    unregistered_model="测试资源 {key} 未注册强类型表",
    missing_row="测试写入后未找到记录: {key}",
)


def _snapshot_from_entity(key: str, entity: TypedConfigModel) -> _Snapshot:
    return _Snapshot(
        key=key,
        data=entity.model_dump(mode="json"),
        revision=int(entity.revision),
        updated_at=entity.updated_at,
    )


def _write_values(
    model_cls: type[TypedConfigModel],
    payload: Any,
    field_names: set[str] | None,
) -> dict[str, Any]:
    del model_cls
    data = payload.model_dump()
    names = set(data) if field_names is None else set(field_names)
    return {name: data[name] for name in sorted(names)}


def _new_storage(*, timeout_seconds: float = 5.0) -> SingleRowTypedTableStorage[_Snapshot]:
    return SingleRowTypedTableStorage(
        messages=_MESSAGES,
        model_resolver=ensure_typed_config_model,
        snapshot_from_entity=_snapshot_from_entity,
        write_values=_write_values,
        timeout_seconds=timeout_seconds,
    )


def _entity(
    favorability: int = 7,
    *,
    revision: int = 1,
    updated_at: datetime | None = None,
) -> UserDataConfigSchema:
    entity = UserDataConfigSchema(initial_favorability=favorability)
    entity.revision = revision
    entity.updated_at = updated_at or datetime.now(UTC)
    return entity


def _payload(favorability: int = 11) -> UserDataConfigSchema:
    return UserDataConfigSchema(initial_favorability=favorability)


class _Scalars:
    def __init__(self, item: Any) -> None:
        self._item = item

    def first(self) -> Any:
        return self._item


class _Result:
    def __init__(self, item: Any) -> None:
        self._item = item

    def scalars(self) -> _Scalars:
        return _Scalars(self._item)


class _FakeSession:
    def __init__(
        self,
        *,
        get_results: list[Any] | None = None,
        execute_results: list[Any] | None = None,
        get_hook: Any = None,
    ) -> None:
        self._get_results = list(get_results or [])
        self._execute_results = list(execute_results or [])
        self._get_hook = get_hook
        self.get_calls: list[tuple[Any, Any]] = []
        self.executed: list[Any] = []
        self.commits = 0
        self.rollbacks = 0
        self.closes = 0
        self.expired: list[Any] = []

    async def get(self, model_cls: Any, pk: Any) -> Any:
        self.get_calls.append((model_cls, pk))
        if self._get_hook is not None:
            return await self._get_hook()
        if self._get_results:
            return self._get_results.pop(0)
        return None

    async def execute(self, statement: Any) -> Any:
        self.executed.append(statement)
        if self._execute_results:
            return self._execute_results.pop(0)
        return _Result(None)

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1

    async def close(self) -> None:
        self.closes += 1

    def expire(self, instance: Any) -> None:
        self.expired.append(instance)


def _patch_get_session(
    monkeypatch: pytest.MonkeyPatch,
    factory: Any,
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    try:
        import nonebot_plugin_orm
    except Exception:
        module: Any = types.ModuleType("nonebot_plugin_orm")
        monkeypatch.setitem(sys.modules, "nonebot_plugin_orm", module)
    else:
        module = nonebot_plugin_orm

    def _get_session(*args: Any, **kwargs: Any) -> Any:
        calls.append({"args": args, "kwargs": kwargs})
        return factory()

    monkeypatch.setattr(module, "get_session", _get_session, raising=False)
    return calls


class _LoopThread:
    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        loop_started = threading.Event()
        self.loop.call_soon_threadsafe(loop_started.set)
        if not loop_started.wait(timeout=1.0):
            msg = "测试事件循环未能及时启动"
            raise RuntimeError(msg)

    def stop(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=2)
        self.loop.close()


def _configured_database_url() -> str:
    from nonebot import get_driver

    return str(getattr(get_driver().config, "sqlalchemy_database_url", "") or "")


def _same_database(left: str, right: str) -> bool:
    left_parsed = urlparse(left)
    right_parsed = urlparse(right)
    return (
        left_parsed.hostname == right_parsed.hostname
        and (left_parsed.port or 5432) == (right_parsed.port or 5432)
        and left_parsed.path == right_parsed.path
    )


async def _reset_user_data_table() -> None:
    from nonebot import require

    require("nonebot_plugin_orm")
    from nonebot_plugin_orm import get_session

    model_cls = ensure_typed_config_model(KEY)
    assert model_cls is not None
    async with get_session() as session:
        await session.execute(delete(model_cls))
        await session.commit()


# ------------------------------ 会话桥接与生命周期 ------------------------------


@pytest.mark.asyncio
async def test_fetch_async_opens_app_session_and_closes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entity = _entity(7, revision=3)
    session = _FakeSession(get_results=[entity])
    calls = _patch_get_session(monkeypatch, lambda: session)
    storage = _new_storage()
    try:
        stored = await storage.fetch_async(KEY)
    finally:
        await storage.close_async()

    assert stored == _snapshot_from_entity(KEY, entity)
    assert session.get_calls == [(ensure_typed_config_model(KEY), 1)]
    assert session.commits == 0
    assert session.rollbacks == 0
    assert session.closes == 1
    assert calls == [{"args": (), "kwargs": {"expire_on_commit": False}}]


@pytest.mark.asyncio
async def test_app_session_rolls_back_and_closes_on_operation_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _boom() -> Any:
        msg = "模拟数据库故障"
        raise RuntimeError(msg)

    session = _FakeSession(get_hook=_boom)
    _patch_get_session(monkeypatch, lambda: session)
    storage = _new_storage()
    try:
        with pytest.raises(RuntimeError, match="模拟数据库故障"):
            await storage.fetch_async(KEY)
    finally:
        await storage.close_async()

    assert session.rollbacks == 1
    assert session.closes == 1
    assert session.commits == 0


def test_private_engine_fallback_uses_sqlalchemy_database_url_and_disposes_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import komari_bot.config.single_row_storage as shared_module

    monkeypatch.setenv(
        "SQLALCHEMY_DATABASE_URL",
        "postgresql+asyncpg://u:p@h:5432/db",
    )
    created_urls: list[str] = []
    disposed: list[object] = []
    sessions: list[_FakeSession] = []

    class _FakeEngine:
        def __init__(self, url: str) -> None:
            self.url = url
            created_urls.append(url)

        async def dispose(self) -> None:
            disposed.append(self)

    def _create_engine(url: str) -> Any:
        return _FakeEngine(url)

    def _sessionmaker(engine: Any, *, expire_on_commit: bool = True) -> Any:
        assert isinstance(engine, _FakeEngine)
        assert expire_on_commit is False

        def _factory() -> _FakeSession:
            session = _FakeSession()
            sessions.append(session)
            return session

        return _factory

    monkeypatch.setattr(shared_module, "create_async_engine", _create_engine)
    monkeypatch.setattr(shared_module, "async_sessionmaker", _sessionmaker)

    storage = _new_storage()
    try:
        assert storage.fetch(KEY) is None
    finally:
        storage.close()

    assert created_urls == ["postgresql+asyncpg://u:p@h:5432/db"]
    assert len(disposed) == 1
    assert len(sessions) == 1
    assert sessions[0].closes == 1


def test_private_engine_fallback_when_bound_loop_not_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import komari_bot.config.single_row_storage as shared_module

    monkeypatch.setenv(
        "SQLALCHEMY_DATABASE_URL",
        "postgresql+asyncpg://u:p@h:5432/db",
    )
    disposed: list[object] = []

    class _FakeEngine:
        async def dispose(self) -> None:
            disposed.append(self)

    def _create_engine(url: str) -> Any:
        del url
        return _FakeEngine()

    def _sessionmaker(engine: Any, *, expire_on_commit: bool = True) -> Any:
        del engine, expire_on_commit

        def _factory() -> _FakeSession:
            return _FakeSession()

        return _factory

    monkeypatch.setattr(shared_module, "create_async_engine", _create_engine)
    monkeypatch.setattr(shared_module, "async_sessionmaker", _sessionmaker)

    loop = asyncio.new_event_loop()
    storage = _new_storage()
    try:
        storage.bind_app_loop(loop)
        assert storage.fetch(KEY) is None
    finally:
        storage.close()
        loop.close()

    assert len(disposed) == 1


def test_sync_call_inside_running_loop_raises_exact_guard_message() -> None:
    storage = _new_storage()

    async def _caller() -> None:
        with pytest.raises(RuntimeError) as exc_info:
            storage.fetch(KEY)
        assert str(exc_info.value) == _MESSAGES.loop_guard

    try:
        asyncio.run(_caller())
    finally:
        storage.close()


def test_sync_bridge_dispatches_to_bound_app_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entity = _entity(7, revision=2)
    opened_on: list[int] = []

    def _factory() -> _FakeSession:
        opened_on.append(threading.get_ident())
        return _FakeSession(get_results=[entity])

    _patch_get_session(monkeypatch, _factory)
    runner = _LoopThread()
    storage = _new_storage()
    storage.bind_app_loop(runner.loop)
    try:
        stored = storage.fetch(KEY)
    finally:
        asyncio.run_coroutine_threadsafe(
            storage.close_async(), runner.loop
        ).result(timeout=2)
        runner.stop()
        storage.close()

    assert stored == _snapshot_from_entity(KEY, entity)
    assert opened_on == [runner.thread.ident]


def test_sync_bridge_timeout_cancels_operation_and_raises_exact_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operation_started = threading.Event()
    cancelled = threading.Event()

    async def _never_finishes() -> Any:
        operation_started.set()
        try:
            await asyncio.sleep(60)
            msg = "不应完成"
            raise AssertionError(msg)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    def _factory() -> _FakeSession:
        return _FakeSession(get_hook=_never_finishes)

    _patch_get_session(monkeypatch, _factory)
    runner = _LoopThread()
    storage = _new_storage(timeout_seconds=0.2)
    storage.bind_app_loop(runner.loop)
    try:
        with pytest.raises(RuntimeError) as exc_info:
            storage.fetch(KEY)
        assert str(exc_info.value) == _MESSAGES.timeout
        assert operation_started.is_set() is True
        assert cancelled.wait(timeout=1.0) is True
    finally:
        asyncio.run_coroutine_threadsafe(
            storage.close_async(), runner.loop
        ).result(timeout=2)
        runner.stop()
        storage.close()


@pytest.mark.asyncio
async def test_close_and_close_async_reject_subsequent_operations() -> None:
    storage = _new_storage()
    storage.close()
    assert storage.closed is True
    with pytest.raises(RuntimeError) as exc_info:
        storage.fetch(KEY)
    assert str(exc_info.value) == _MESSAGES.closed
    with pytest.raises(RuntimeError) as exc_info:
        await storage.insert_if_absent_async(key=KEY, payload=_payload())
    assert str(exc_info.value) == _MESSAGES.closed

    other = _new_storage()
    await other.close_async()
    await other.close_async()
    assert other.closed is True
    with pytest.raises(RuntimeError) as exc_info:
        await other.fetch_async(KEY)
    assert str(exc_info.value) == _MESSAGES.closed


def test_resolve_model_raises_configured_unregistered_message() -> None:
    storage = _new_storage()
    try:
        with pytest.raises(RuntimeError) as exc_info:
            storage.resolve_model("tsk245_missing_resource")
    finally:
        storage.close()
    assert str(exc_info.value) == "测试资源 tsk245_missing_resource 未注册强类型表"


@pytest.mark.asyncio
async def test_unregistered_model_error_propagates_through_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession()
    _patch_get_session(monkeypatch, lambda: session)
    storage = _new_storage()
    try:
        with pytest.raises(RuntimeError) as exc_info:
            await storage.fetch_async("tsk245_missing_resource")
    finally:
        await storage.close_async()
    assert str(exc_info.value) == "测试资源 tsk245_missing_resource 未注册强类型表"
    assert session.rollbacks == 1
    assert session.closes == 1


# ------------------------------ 单行 CAS 控制流 ------------------------------


@pytest.mark.asyncio
async def test_insert_if_absent_returns_existing_row_without_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entity = _entity(7, revision=4)
    session = _FakeSession(get_results=[entity])
    _patch_get_session(monkeypatch, lambda: session)
    storage = _new_storage()
    try:
        stored = await storage.insert_if_absent_async(key=KEY, payload=_payload(99))
    finally:
        await storage.close_async()

    assert stored == _snapshot_from_entity(KEY, entity)
    assert session.executed == []
    assert session.commits == 0
    assert session.rollbacks == 0


@pytest.mark.asyncio
async def test_insert_if_absent_missing_row_raises_configured_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession(get_results=[None, None])
    _patch_get_session(monkeypatch, lambda: session)
    storage = _new_storage()
    try:
        with pytest.raises(RuntimeError) as exc_info:
            await storage.insert_if_absent_async(key=KEY, payload=_payload())
    finally:
        await storage.close_async()

    assert str(exc_info.value) == _MESSAGES.row_missing_error(KEY)
    assert len(session.executed) == 1
    assert session.commits == 0
    assert session.rollbacks == 1
    assert session.closes == 1


@pytest.mark.asyncio
async def test_upsert_missing_row_raises_configured_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession(execute_results=[_Result(None)])
    _patch_get_session(monkeypatch, lambda: session)
    storage = _new_storage()
    try:
        with pytest.raises(RuntimeError) as exc_info:
            await storage.upsert_async(key=KEY, payload=_payload())
    finally:
        await storage.close_async()

    assert str(exc_info.value) == _MESSAGES.row_missing_error(KEY)
    assert session.commits == 0
    assert session.rollbacks == 1
    assert session.closes == 1


@pytest.mark.asyncio
async def test_cas_update_misses_commit_and_return_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession(
        execute_results=[
            _Result(None),
            _Result(None),
            _Result(None),
            _Result(None),
        ]
    )
    _patch_get_session(monkeypatch, lambda: session)
    storage = _new_storage()
    payload = _payload()
    try:
        assert (
            await storage.update_if_unchanged_async(
                key=KEY,
                payload=payload,
                expected_updated_at=datetime.now(UTC),
            )
            is None
        )
        assert (
            await storage.update_fields_if_revision_async(
                key=KEY,
                payload=payload,
                field_names={"initial_favorability"},
                expected_revision=1,
            )
            is None
        )
        assert (
            await storage.replace_if_revision_async(
                key=KEY,
                payload=payload,
                expected_revision=0,
            )
            is None
        )
        assert (
            await storage.replace_if_revision_async(
                key=KEY,
                payload=payload,
                expected_revision=2,
            )
            is None
        )
    finally:
        await storage.close_async()

    assert len(session.executed) == 4
    assert session.commits == 4
    assert session.rollbacks == 0
    assert session.closes == 4


@pytest.mark.asyncio
async def test_transactional_update_conflict_rolls_back_without_validator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    locked = _entity(7, revision=1)
    session = _FakeSession(execute_results=[_Result(locked)])
    _patch_get_session(monkeypatch, lambda: session)
    storage = _new_storage()
    validator_calls: list[_Snapshot] = []

    def _validator(snapshot: _Snapshot) -> Any:
        validator_calls.append(snapshot)
        return _payload(8)

    try:
        result = await storage.update_field_transactional_if_revision_async(
            key=KEY,
            field_name="initial_favorability",
            expected_revision=2,
            validator=_validator,
        )
    finally:
        await storage.close_async()

    assert result is None
    assert validator_calls == []
    assert len(session.executed) == 1
    assert session.rollbacks == 1
    assert session.commits == 0


@pytest.mark.asyncio
async def test_transactional_update_missing_row_rolls_back_without_validator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession(execute_results=[_Result(None)])
    _patch_get_session(monkeypatch, lambda: session)
    storage = _new_storage()
    validator_calls: list[_Snapshot] = []

    def _validator(snapshot: _Snapshot) -> Any:
        validator_calls.append(snapshot)
        return _payload(8)

    try:
        result = await storage.update_field_transactional_if_revision_async(
            key=KEY,
            field_name="initial_favorability",
            expected_revision=1,
            validator=_validator,
        )
    finally:
        await storage.close_async()

    assert result is None
    assert validator_calls == []
    assert session.rollbacks == 1
    assert session.commits == 0


@pytest.mark.asyncio
async def test_transactional_update_commits_committed_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    locked = _entity(7, revision=1)
    updated = _entity(8, revision=2)
    session = _FakeSession(execute_results=[_Result(locked), _Result(updated)])
    _patch_get_session(monkeypatch, lambda: session)
    storage = _new_storage()
    validator_calls: list[_Snapshot] = []

    def _validator(snapshot: _Snapshot) -> Any:
        validator_calls.append(snapshot)
        return _payload(snapshot.data["initial_favorability"] + 1)

    try:
        result = await storage.update_field_transactional_if_revision_async(
            key=KEY,
            field_name="initial_favorability",
            expected_revision=1,
            validator=_validator,
        )
    finally:
        await storage.close_async()

    assert result == _snapshot_from_entity(KEY, updated)
    assert validator_calls == [_snapshot_from_entity(KEY, locked)]
    assert session.expired == [locked]
    assert len(session.executed) == 2
    assert session.commits == 1
    assert session.rollbacks == 0


@pytest.mark.asyncio
async def test_transactional_update_validator_failure_rolls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    locked = _entity(7, revision=1)
    session = _FakeSession(execute_results=[_Result(locked)])
    _patch_get_session(monkeypatch, lambda: session)
    storage = _new_storage()

    def _validator(snapshot: _Snapshot) -> Any:
        del snapshot
        msg = "校验失败"
        raise ValueError(msg)

    try:
        with pytest.raises(ValueError, match="校验失败"):
            await storage.update_field_transactional_if_revision_async(
                key=KEY,
                field_name="initial_favorability",
                expected_revision=1,
                validator=_validator,
            )
    finally:
        await storage.close_async()

    assert len(session.executed) == 1
    assert session.commits == 0
    assert session.rollbacks == 1
    assert session.closes == 1


# ------------------------------ 真实 PostgreSQL 集成 ------------------------------


@pytest.mark.skipif(
    not POSTGRES_URL, reason="未设置 KOMARI_TEST_POSTGRES_URL，跳过集成测试"
)
@pytest.mark.asyncio
async def test_postgres_insert_if_absent_upsert_and_fetch() -> None:
    if not _same_database(POSTGRES_URL, _configured_database_url()):
        pytest.skip("KOMARI_TEST_POSTGRES_URL 与 nonebot sqlalchemy_database_url 不一致")
    await reset_shared_orm_engine()
    await _reset_user_data_table()
    storage = _new_storage()
    try:
        assert await storage.fetch_async(KEY) is None

        created = await storage.insert_if_absent_async(
            key=KEY, payload=_payload(11)
        )
        assert created.revision == 1
        assert created.data["initial_favorability"] == 11
        assert created.updated_at.tzinfo is not None

        existing = await storage.insert_if_absent_async(
            key=KEY, payload=_payload(99)
        )
        assert existing.revision == 1
        assert existing.data["initial_favorability"] == 11

        upserted = await storage.upsert_async(key=KEY, payload=_payload(22))
        assert upserted.revision == 2
        assert upserted.data["initial_favorability"] == 22

        fetched = await storage.fetch_async(KEY)
        assert fetched is not None
        assert fetched.revision == 2
        assert fetched.data == upserted.data
        assert fetched.updated_at == upserted.updated_at
    finally:
        await storage.close_async()
        await _reset_user_data_table()
        await reset_shared_orm_engine()


@pytest.mark.skipif(
    not POSTGRES_URL, reason="未设置 KOMARI_TEST_POSTGRES_URL，跳过集成测试"
)
@pytest.mark.asyncio
async def test_postgres_cas_updates_by_updated_at_and_revision() -> None:
    if not _same_database(POSTGRES_URL, _configured_database_url()):
        pytest.skip("KOMARI_TEST_POSTGRES_URL 与 nonebot sqlalchemy_database_url 不一致")
    await reset_shared_orm_engine()
    await _reset_user_data_table()
    storage = _new_storage()
    try:
        created = await storage.insert_if_absent_async(
            key=KEY, payload=_payload(5)
        )
        stale = created.updated_at - timedelta(seconds=1)

        assert (
            await storage.update_if_unchanged_async(
                key=KEY,
                payload=_payload(6),
                expected_updated_at=stale,
            )
            is None
        )

        hit = await storage.update_if_unchanged_async(
            key=KEY,
            payload=_payload(6),
            expected_updated_at=created.updated_at,
        )
        assert hit is not None
        assert hit.revision == 2
        assert hit.data["initial_favorability"] == 6
        assert hit.data["max_favorability_delta_per_reply"] == 5

        miss = await storage.update_fields_if_revision_async(
            key=KEY,
            payload=_payload(9),
            field_names={"initial_favorability"},
            expected_revision=1,
        )
        assert miss is None

        hit2 = await storage.update_fields_if_revision_async(
            key=KEY,
            payload=_payload(9),
            field_names={"initial_favorability"},
            expected_revision=2,
        )
        assert hit2 is not None
        assert hit2.revision == 3
        assert hit2.data["initial_favorability"] == 9
        assert hit2.data["max_favorability_delta_per_reply"] == 5

        fetched = await storage.fetch_async(KEY)
        assert fetched is not None
        assert fetched.revision == 3
        assert fetched.data["initial_favorability"] == 9
    finally:
        await storage.close_async()
        await _reset_user_data_table()
        await reset_shared_orm_engine()


@pytest.mark.skipif(
    not POSTGRES_URL, reason="未设置 KOMARI_TEST_POSTGRES_URL，跳过集成测试"
)
@pytest.mark.asyncio
async def test_postgres_replace_if_revision_and_transactional_row_lock() -> None:
    if not _same_database(POSTGRES_URL, _configured_database_url()):
        pytest.skip("KOMARI_TEST_POSTGRES_URL 与 nonebot sqlalchemy_database_url 不一致")
    await reset_shared_orm_engine()
    await _reset_user_data_table()
    storage = _new_storage()
    try:
        created = await storage.replace_if_revision_async(
            key=KEY, payload=_payload(1), expected_revision=0
        )
        assert created is not None
        assert created.revision == 1
        assert created.data["initial_favorability"] == 1

        duplicate = await storage.replace_if_revision_async(
            key=KEY, payload=_payload(2), expected_revision=0
        )
        assert duplicate is None

        wrong = await storage.replace_if_revision_async(
            key=KEY, payload=_payload(3), expected_revision=5
        )
        assert wrong is None

        replaced = await storage.replace_if_revision_async(
            key=KEY, payload=_payload(4), expected_revision=1
        )
        assert replaced is not None
        assert replaced.revision == 2
        assert replaced.data["initial_favorability"] == 4

        validator_calls: list[_Snapshot] = []

        def _validator(snapshot: _Snapshot) -> Any:
            validator_calls.append(snapshot)
            return _payload(snapshot.data["initial_favorability"] + 10)

        committed = await storage.update_field_transactional_if_revision_async(
            key=KEY,
            field_name="initial_favorability",
            expected_revision=2,
            validator=_validator,
        )
        assert committed is not None
        assert committed.revision == 3
        assert committed.data["initial_favorability"] == 14
        assert len(validator_calls) == 1
        assert validator_calls[0].revision == 2
        assert validator_calls[0].data["initial_favorability"] == 4

        conflict_calls: list[_Snapshot] = []

        def _unused_validator(snapshot: _Snapshot) -> Any:
            conflict_calls.append(snapshot)
            return _payload(100)

        conflict = await storage.update_field_transactional_if_revision_async(
            key=KEY,
            field_name="initial_favorability",
            expected_revision=2,
            validator=_unused_validator,
        )
        assert conflict is None
        assert conflict_calls == []

        fetched = await storage.fetch_async(KEY)
        assert fetched is not None
        assert fetched.revision == 3
        assert fetched.data["initial_favorability"] == 14
    finally:
        await storage.close_async()
        await _reset_user_data_table()
        await reset_shared_orm_engine()
