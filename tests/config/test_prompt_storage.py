"""Prompt 存储辅助逻辑测试。

TSK-191：共享 loader 不再把缺失数据库值与代码默认正文合并；旧默认机制
被删除（AC8），冷启动缺值/部分行/空白字段/跨资源字段由公开 loader 的
完整性契约测试覆盖（见 ``tests/config/test_prompt_loader_contract.py``）。
本文件只保留与合并语义无关的存储/传输/缓存机制测试，以及字段白名单来自
resource_id 对应强类型 Schema 的契约测试（AC3）。

TSK-191 新契约（本文件测试输入的唯一形态）：

- 测试资源对象（``_Resource``）只有 ``resource_id`` / ``display_name``，
  不携带 ``defaults``；
- ``PromptTemplateLoader`` 构造不再接受 ``defaults`` 参数；
- 直接测试 ``validate_prompt_values`` 时必须传资源对象（不能传空 dict 猜
  资源），字段集由 ``ensure_typed_prompt_model(resource.resource_id)``
  从强类型 Schema 派生；
- 白名单校验优先走资源感知的公开 seam（``save_prompt_values`` 等），并
  用 ``CROSS_RESOURCE_FOREIGN_FIELDS`` 证明 A 资源字段在 B 资源被拒绝
  （不是三资源字段的全局 union）。
"""

from __future__ import annotations

import asyncio
import sys
import types
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

import pytest

from komari_bot.config import prompt_storage
from komari_bot.config.prompt_storage import (
    PromptStorage,
    PromptTemplateLoader,
    StoredPrompt,
    save_prompt_values,
    validate_prompt_values,
)
from tests.config.prompt_field_contract import (
    CROSS_RESOURCE_FOREIGN_FIELDS,
    PROMPT_RESOURCE_IDS,
    prompt_display_name,
    prompt_marker_values,
    prompt_resource_field_names,
)


@dataclass(frozen=True, slots=True)
class _Resource:
    """TSK-191 契约下的 Prompt 资源对象：只有 resource_id/display_name。

    不再携带 ``defaults``（AC8）。旧实现访问 ``resource.defaults`` 才
    能工作，因此把本资源传给 ``save_prompt_values`` /
    ``validate_prompt_values`` 的用例是 TSK-191 的可解释 RED。
    """

    resource_id: str
    display_name: str


def _resource(resource_id: str) -> Any:
    """按 TSK-191 契约构造资源对象。

    返回 ``Any``：生产签名按新契约实现前，避免 pyright 按旧
    ``PromptResourceProtocol``（含 defaults）报类型错误。
    """
    return _Resource(
        resource_id=resource_id,
        display_name=prompt_display_name(resource_id),
    )


class _FakePromptStorage:
    def __init__(self, stored: StoredPrompt | None = None) -> None:
        self.stored = stored
        self.saved: dict[str, str] | None = None

    def fetch(self, resource_id: str) -> StoredPrompt | None:
        del resource_id
        return self.stored

    def upsert(
        self,
        *,
        resource_id: str,
        prompt_data: dict[str, str],
    ) -> StoredPrompt:
        del resource_id
        self.saved = prompt_data
        self.stored = StoredPrompt(
            resource_id="test_prompt",
            prompt_data=dict(prompt_data),
            revision=1,
            updated_at=datetime.now(UTC),
        )
        return self.stored


class _ScriptedStorage:
    """以存储对象为缝的 loader 测试替身。

    每次 ``fetch`` 顺序消费脚本；脚本元素为 ``StoredPrompt | None | 异常``。
    """

    def __init__(self, steps: list[StoredPrompt | None | BaseException]) -> None:
        self._steps = list(steps)
        self.calls = 0
        self.callback: object | None = None

    def register_invalidator(self, _resource_id: str, callback: object) -> None:
        self.callback = callback

    def fetch(self, resource_id: str) -> StoredPrompt | None:
        del resource_id
        step = self._steps[min(self.calls, len(self._steps) - 1)]
        self.calls += 1
        if isinstance(step, BaseException):
            raise step
        return step

    async def fetch_async(self, resource_id: str) -> StoredPrompt | None:
        del resource_id
        step = self._steps[min(self.calls, len(self._steps) - 1)]
        self.calls += 1
        if isinstance(step, BaseException):
            raise step
        return step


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
    """最小 AsyncSession 替身，用于公开 PromptStorage 异步入口的校验测试。"""

    def __init__(self, *, execute_result: Any = None) -> None:
        self._execute_result = execute_result
        self.executed: list[Any] = []
        self.commits = 0
        self.rollbacks = 0
        self.closes = 0

    async def get(self, model_cls: Any, pk: Any) -> Any:
        del model_cls, pk
        return None

    async def execute(self, statement: Any) -> Any:
        self.executed.append(statement)
        return self._execute_result

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1

    async def close(self) -> None:
        self.closes += 1


def _patch_get_session(
    monkeypatch: pytest.MonkeyPatch,
    session: _FakeSession,
) -> None:
    try:
        import nonebot_plugin_orm
    except Exception:
        module: Any = types.ModuleType("nonebot_plugin_orm")
        monkeypatch.setitem(sys.modules, "nonebot_plugin_orm", module)
    else:
        module = nonebot_plugin_orm
    monkeypatch.setattr(
        module,
        "get_session",
        lambda *_args, **_kwargs: session,
        raising=False,
    )


def _schema_entity(**overrides: str) -> Any:
    from komari_bot.plugins.komari_decision.prompt_schema import (
        KomariDecisionPromptSchema,
    )

    values = prompt_marker_values("komari_decision")
    values.update(overrides)
    entity = KomariDecisionPromptSchema(**values)
    entity.revision = 2
    entity.updated_at = datetime.now(UTC)
    return entity


def _stored(
    prompt_data: dict[str, str],
    *,
    revision: int = 1,
    resource_id: str = "komari_decision",
) -> StoredPrompt:
    return StoredPrompt(
        resource_id=resource_id,
        prompt_data=dict(prompt_data),
        revision=revision,
        updated_at=datetime.now(UTC),
    )


def _complete_row(
    resource_id: str = "komari_decision",
    **overrides: str,
) -> dict[str, str]:
    """该资源 Schema 完整的 marker 行（机制测试输入，不复制 seed/正文）。"""
    row = prompt_marker_values(resource_id)
    row.update(overrides)
    return row


def _loader(
    *,
    resource_id: str = "komari_decision",
    display_name: str = "Komari Chat Prompt",
) -> PromptTemplateLoader:
    """构造无 ``defaults`` 参数的 loader（TSK-191 后统一形态，AC8）。

    当前实现仍把 ``defaults`` 声明为必填参数；用 ``cast(Any, ...)`` 只按
    新契约调用，实现移除参数后即为完全合法的直接构造。
    """
    constructor = cast("Any", PromptTemplateLoader)
    return constructor(
        resource_id=resource_id,
        display_name=display_name,
        log_prefix="[Test]",
    )


def test_validate_prompt_values_uses_schema_field_set_not_defaults() -> None:
    """AC3(TSK-191)：字段白名单来自 resource_id 对应强类型 Schema。

    新契约签名 ``validate_prompt_values(resource, values)``：传资源对象
    而不是空 dict 猜资源，字段集由 ``ensure_typed_prompt_model(
    resource.resource_id)`` 决定。旧实现以 defaults 键集作白名单且资源
    无 ``defaults`` 属性，因此本用例是 TSK-191 的可解释 RED。
    """
    resource = _resource("komari_decision")
    field_name = sorted(prompt_resource_field_names(resource.resource_id))[0]

    assert validate_prompt_values(resource, {field_name: "新值\n"}) == {
        field_name: "新值"
    }


def test_validate_prompt_values_rejects_unknown_and_blank_fields() -> None:
    """未知字段、空白字段、非法 UTF-8 一律拒绝，并放行超过原预算的合法长文案。"""
    resource = _resource("komari_decision")
    field_name = sorted(prompt_resource_field_names(resource.resource_id))[0]
    long_prompt = "字" * 20_000

    assert validate_prompt_values(resource, {field_name: "新值"}) == {
        field_name: "新值"
    }
    assert validate_prompt_values(resource, {field_name: f"{long_prompt}\n"}) == {
        field_name: long_prompt
    }
    with pytest.raises(ValueError, match="未知提示词字段"):
        validate_prompt_values(resource, {"unknown": "新值"})
    with pytest.raises(ValueError, match="非空字符串"):
        validate_prompt_values(resource, {field_name: "   "})
    with pytest.raises(ValueError, match="无效 Unicode"):
        validate_prompt_values(resource, {field_name: "非法\ud800代理"})


@pytest.mark.parametrize("resource_id", PROMPT_RESOURCE_IDS)
def test_save_prompt_values_accepts_complete_schema_payload_per_resource(
    monkeypatch: pytest.MonkeyPatch,
    resource_id: str,
) -> None:
    """AC3(TSK-191)：写入白名单来自资源 Schema；无 defaults 时完整载荷可写。

    三个资源一起验证；旧实现以 defaults 键集作白名单且资源无 defaults，
    因此本用例是 TSK-191 的可解释 RED。
    """
    resource = _resource(resource_id)
    fake_storage = _FakePromptStorage()
    monkeypatch.setattr(prompt_storage, "get_prompt_storage", lambda: fake_storage)

    values = prompt_marker_values(resource_id)
    saved = save_prompt_values(resource, values)

    assert saved.prompt_data == values
    assert fake_storage.saved == values


@pytest.mark.parametrize(
    ("resource_id", "foreign_field"),
    sorted(CROSS_RESOURCE_FOREIGN_FIELDS.items()),
)
def test_save_prompt_values_rejects_cross_resource_field(
    monkeypatch: pytest.MonkeyPatch,
    resource_id: str,
    foreign_field: str,
) -> None:
    """AC3(TSK-191)：A 资源字段注入 B 资源写入必须拒绝，且不落库。

    白名单是 resource_id 对应 Schema，不是三个资源字段的全局 union。
    旧实现资源无 ``defaults`` 属性，因此本用例是 TSK-191 的可解释 RED。
    """
    resource = _resource(resource_id)
    fake_storage = _FakePromptStorage()
    monkeypatch.setattr(prompt_storage, "get_prompt_storage", lambda: fake_storage)

    values = prompt_marker_values(resource_id)
    values[foreign_field] = "跨资源字段值"

    with pytest.raises(ValueError, match="未知提示词字段"):
        save_prompt_values(resource, values)
    assert fake_storage.saved is None, "拒绝的载荷不得落入存储"


def test_prompt_template_loader_falls_back_to_cache_on_storage_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC5：成功加载后存储读取失败时回退最后有效缓存（同步路径）。"""
    clock = {"now": 1000.0}
    monkeypatch.setattr(prompt_storage, "monotonic", lambda: clock["now"])

    v1 = _complete_row(role_description="PG 值")
    storage = _ScriptedStorage([_stored(v1), RuntimeError("PG 故障")])
    monkeypatch.setattr(prompt_storage, "get_prompt_storage", lambda: storage)
    loader = _loader()

    assert loader.get_template() == v1
    clock["now"] += 2.0
    assert loader.get_template() == v1
    assert storage.calls == 2


@pytest.mark.asyncio
async def test_async_prompt_loader_uses_cache_and_notification_invalidation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """缓存命中零 SQL；本进程写入失效回调后重读。"""
    v1 = _complete_row(role_description="PG 值 1")
    v2 = _complete_row(role_description="PG 值 2")
    storage = _ScriptedStorage([_stored(v1, revision=1), _stored(v2, revision=2)])
    monkeypatch.setattr(prompt_storage, "get_prompt_storage", lambda: storage)
    loader = _loader()

    results = [await loader.get_template_async() for _ in range(100)]
    assert storage.calls == 1
    assert all(result == v1 for result in results)

    callback = cast("Any", storage.callback)
    callback()
    assert await loader.get_template_async() == v2
    assert storage.calls == 2


@pytest.mark.asyncio
async def test_async_prompt_loader_does_not_block_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _SlowStorage:
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        def register_invalidator(
            self, _resource_id: str, _callback: object
        ) -> None:
            return

        async def fetch_async(
            self, resource_id: str
        ) -> StoredPrompt | None:
            del resource_id
            self.started.set()
            await self.release.wait()
            return _stored(_complete_row())

    storage = _SlowStorage()
    monkeypatch.setattr(prompt_storage, "get_prompt_storage", lambda: storage)
    loader = _loader()

    operation = asyncio.create_task(loader.get_template_async())
    await storage.started.wait()
    ticker_ran = False

    async def _tick() -> None:
        nonlocal ticker_ran
        await asyncio.sleep(0)
        ticker_ran = True

    await _tick()
    assert ticker_ran is True
    assert operation.done() is False
    storage.release.set()
    assert await operation == _complete_row()


@pytest.mark.asyncio
async def test_sync_prompt_loader_rejects_running_event_loop() -> None:
    loader = _loader()

    with pytest.raises(RuntimeError, match="禁止同步读取 Prompt"):
        loader.get_template()


def test_prompt_loader_refetches_after_staleness_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """缓存 1 秒陈限：界内命中缓存，超界重新读取并接受新值。"""
    clock = {"now": 1000.0}
    monkeypatch.setattr(prompt_storage, "monotonic", lambda: clock["now"])

    v1 = _complete_row(role_description="第一版")
    v2 = _complete_row(role_description="第二版")
    storage = _ScriptedStorage([_stored(v1, revision=1), _stored(v2, revision=2)])
    monkeypatch.setattr(prompt_storage, "get_prompt_storage", lambda: storage)
    loader = _loader()

    assert loader.get_template() == v1
    assert storage.calls == 1
    assert loader.get_template() == v1
    assert storage.calls == 1

    clock["now"] += 2.0
    assert loader.get_template() == v2
    assert storage.calls == 2


def test_prompt_storage_has_no_legacy_unchanged_mutation_entrypoints() -> None:
    dead_suffix = "if_unchanged"
    assert not hasattr(PromptStorage, f"update_{dead_suffix}")
    assert not hasattr(PromptStorage, f"update_{dead_suffix}_async")


def test_sync_operations_inside_event_loop_raise_exact_message() -> None:
    storage = PromptStorage()

    async def _caller() -> None:
        with pytest.raises(RuntimeError) as exc_info:
            storage.fetch("komari_decision")
        assert str(exc_info.value) == (
            "事件循环内禁止阻塞等待 Prompt 存储，请改用对应的 _async 方法"
        )

    try:
        asyncio.run(_caller())
    finally:
        storage.close()


def test_closed_storage_rejects_new_operations_with_exact_message() -> None:
    storage = PromptStorage()
    storage.close()

    with pytest.raises(RuntimeError) as exc_info:
        storage.fetch("komari_decision")
    assert str(exc_info.value) == "Prompt 存储已关闭"


@pytest.mark.asyncio
async def test_unregistered_prompt_resource_uses_exact_error_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession()
    _patch_get_session(monkeypatch, session)
    storage = PromptStorage()
    try:
        with pytest.raises(RuntimeError) as exc_info:
            await storage.fetch_async("tsk246_missing_prompt")
    finally:
        storage.close()

    assert str(exc_info.value) == (
        "Prompt 资源 tsk246_missing_prompt 未注册强类型 Prompt 表"
    )
    assert session.rollbacks == 1
    assert session.closes == 1


@pytest.mark.asyncio
async def test_prompt_write_rejects_unknown_and_missing_fields_exactly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession()
    _patch_get_session(monkeypatch, session)
    storage = PromptStorage()
    notified: list[str] = []
    storage.register_invalidator("komari_decision", lambda: notified.append("x"))
    values = prompt_marker_values("komari_decision")
    missing_fields = sorted(prompt_resource_field_names("komari_decision"))
    try:
        with pytest.raises(ValueError) as unknown_exc:
            await storage.upsert_async(
                resource_id="komari_decision",
                prompt_data={**values, "unknown_field": "x"},
            )
        assert str(unknown_exc.value) == "存在未知提示词字段: unknown_field"

        partial = dict(values)
        removed = missing_fields[-1]
        del partial[removed]
        with pytest.raises(ValueError) as missing_exc:
            await storage.upsert_async(
                resource_id="komari_decision",
                prompt_data=partial,
            )
        assert str(missing_exc.value) == f"提示词写入缺少字段: {removed}"

        with pytest.raises(ValueError) as update_exc:
            await storage.update_field_if_revision_async(
                resource_id="komari_decision",
                field_name="unknown_field",
                value="x",
                expected_revision=1,
            )
        assert str(update_exc.value) == "存在未知提示词字段: unknown_field"
    finally:
        storage.close()

    assert session.executed == []
    assert session.commits == 0
    assert notified == []


@pytest.mark.asyncio
async def test_invalidators_fire_only_on_successful_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession(execute_result=_Result(_schema_entity()))
    _patch_get_session(monkeypatch, session)
    storage = PromptStorage()
    notified: list[str] = []
    storage.register_invalidator(
        "komari_decision", lambda: notified.append("callback")
    )
    values = prompt_marker_values("komari_decision")
    try:
        assert await storage.fetch_async("komari_decision") is None
        assert notified == []

        stored = await storage.upsert_async(
            resource_id="komari_decision",
            prompt_data=values,
        )
        assert stored.revision == 2
        assert notified == ["callback"]

        notified.clear()
        missed = await storage.update_field_if_revision_async(
            resource_id="komari_decision",
            field_name="role_description",
            value="新值",
            expected_revision=1,
        )
        assert missed is not None
        assert notified == ["callback"]

        notified.clear()
        update_session = _FakeSession(execute_result=_Result(None))
        _patch_get_session(monkeypatch, update_session)
        assert (
            await storage.update_field_if_revision_async(
                resource_id="komari_decision",
                field_name="role_description",
                value="新值",
                expected_revision=99,
            )
            is None
        )
        assert notified == []
        assert update_session.commits == 1

        replace_session = _FakeSession(execute_result=_Result(None))
        _patch_get_session(monkeypatch, replace_session)
        assert (
            await storage.replace_if_revision_async(
                resource_id="komari_decision",
                prompt_data=values,
                expected_revision=99,
            )
            is None
        )
        assert notified == []
        assert replace_session.commits == 1
    finally:
        storage.close()


@pytest.mark.asyncio
async def test_invalidator_exceptions_are_isolated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession(execute_result=_Result(_schema_entity()))
    _patch_get_session(monkeypatch, session)
    storage = PromptStorage()
    notified: list[str] = []

    def _boom() -> None:
        msg = "回调故障"
        raise RuntimeError(msg)

    storage.register_invalidator("komari_decision", _boom)
    storage.register_invalidator(
        "komari_decision", lambda: notified.append("after")
    )
    try:
        stored = await storage.upsert_async(
            resource_id="komari_decision",
            prompt_data=prompt_marker_values("komari_decision"),
        )
        assert stored.revision == 2
    finally:
        storage.close()
    assert notified == ["after"]


def test_close_prompt_storage_if_created_does_not_create_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompt_storage.close_prompt_storage_if_created()
    created: list[PromptStorage] = []

    class _TrackingStorage(PromptStorage):
        def __init__(self) -> None:
            super().__init__()
            created.append(self)

    monkeypatch.setattr(prompt_storage, "PromptStorage", _TrackingStorage)

    prompt_storage.close_prompt_storage_if_created()
    prompt_storage.close_prompt_storage_if_created()

    assert created == []


def test_close_prompt_storage_if_created_closes_and_clears_storage() -> None:
    prompt_storage.close_prompt_storage_if_created()
    storage = prompt_storage.get_prompt_storage()
    try:
        assert storage.closed is False
        prompt_storage.close_prompt_storage_if_created()

        assert storage.closed is True
        fresh = prompt_storage.get_prompt_storage()
        try:
            assert fresh is not storage
            assert fresh.closed is False
        finally:
            prompt_storage.close_prompt_storage_if_created()
    finally:
        prompt_storage.close_prompt_storage_if_created()
