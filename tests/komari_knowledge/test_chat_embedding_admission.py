"""Admission checks at the knowledge embedding and chat-injection seams.

The permanent regression drives the real chat core, the real prompt builder,
the actual public ``komari_knowledge.search_knowledge`` wrapper and the actual
``KnowledgeEngine`` built through its public constructor. Only the external
SDK/DB/embedding boundaries are substituted.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from komari_bot.db import versioned_keyword_index as versioned_keyword_index_module
from komari_bot.plugins.komari_chat.services.dsh_chat_service import (
    ChatSubmissionAdmissionError,
)
from komari_bot.plugins.komari_knowledge import engine as engine_module
from tests.db.hybrid_retrieval_support import FakePool
from tests.group_admission.chat_admission_support import (
    ScriptedAdjudicate,
    install_scripted_adjudicate,
)
from tests.komari_knowledge.knowledge_engine_support import (
    build_knowledge_engine,
    configured_schema,
)

if TYPE_CHECKING:
    from komari_bot.plugins.komari_knowledge.config_schema import DynamicConfigSchema
    from komari_bot.plugins.komari_knowledge.engine import KnowledgeEngine

_EMBEDDING = [0.1, 0.2, 0.3]
_KNOWLEDGE_CONTENT = "知识命中"
_KNOWLEDGE_ROW = {
    "id": 7,
    "category": "general",
    "content": _KNOWLEDGE_CONTENT,
    "similarity": 0.9,
}


def _config(**overrides: Any) -> DynamicConfigSchema:
    values: dict[str, Any] = {
        "knowledge_enabled": True,
        "query_rewrite_rules": {},
        "total_limit": 5,
        "layer1_limit": 0,
        "layer2_limit": 2,
        "similarity_threshold": 0.5,
    }
    values.update(overrides)
    return configured_schema(**values)


class _DriverStub:
    """NoneBot driver substitute for loading the real public wrapper module."""

    def on_startup(self, callback: Any) -> Any:
        return callback

    def on_shutdown(self, callback: Any) -> Any:
        return callback


def _load_public_wrapper(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Execute the real package entry module without plugin-startup side effects."""
    import nonebot

    monkeypatch.setattr(nonebot, "get_driver", lambda: _DriverStub())
    package_dir = (
        Path(__file__).resolve().parents[2]
        / "komari_bot"
        / "plugins"
        / "komari_knowledge"
    )
    package_name = "komari_bot.plugins.komari_knowledge"
    previous_package = sys.modules.get(package_name)
    spec = importlib.util.spec_from_file_location(
        package_name,
        package_dir / "__init__.py",
        submodule_search_locations=[str(package_dir)],
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[package_name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        if previous_package is None:
            sys.modules.pop(package_name, None)
        else:
            sys.modules[package_name] = previous_package
    return module


@pytest.fixture
def actual_wrapper(monkeypatch: pytest.MonkeyPatch) -> Any:
    return _load_public_wrapper(monkeypatch)


async def _build_engine(
    *,
    embedding_calls: list[str],
    config: Any = None,
    pool: FakePool | None = None,
    keyword_index_rows: Any = None,
) -> KnowledgeEngine:
    async def _embed(text: str) -> list[float]:
        embedding_calls.append(text)
        return list(_EMBEDDING)

    resolved_pool = pool if pool is not None else FakePool()
    if keyword_index_rows is not None:
        resolved_pool.keyword_index_rows = list(keyword_index_rows)
    engine = build_knowledge_engine(
        pool=resolved_pool,
        config=config or _config(),
        embed=_embed,
    )
    await engine.initialize()
    return engine


async def test_engine_guard_false_skips_embedding_and_vector_query() -> None:
    embedding_calls: list[str] = []
    pool = FakePool()
    engine = await _build_engine(embedding_calls=embedding_calls, pool=pool)
    guard_calls: list[str] = []

    def _deny() -> bool:
        guard_calls.append("called")
        return False

    hits = await engine.search("你好", limit=3, embedding_guard=_deny)

    assert hits == []
    assert guard_calls == ["called"]
    assert embedding_calls == []
    assert pool.vector_queries == []


async def test_engine_guard_exception_fails_closed() -> None:
    embedding_calls: list[str] = []
    pool = FakePool()
    engine = await _build_engine(embedding_calls=embedding_calls, pool=pool)

    def _raise() -> bool:
        raise RuntimeError("admission unavailable")  # noqa: TRY003

    hits = await engine.search("你好", limit=3, embedding_guard=_raise)

    assert hits == []
    assert embedding_calls == []
    assert pool.vector_queries == []


async def test_supplied_query_vector_needs_no_embedding_guard() -> None:
    embedding_calls: list[str] = []
    pool = FakePool()
    engine = await _build_engine(embedding_calls=embedding_calls, pool=pool)
    guard_calls: list[str] = []

    def _guard() -> bool:
        guard_calls.append("called")
        return False

    hits = await engine.search(
        "你好",
        limit=3,
        query_vec=[1.0, 0.0, 0.0],
        embedding_guard=_guard,
    )

    assert hits == []
    assert guard_calls == []
    assert embedding_calls == []
    assert len(pool.vector_queries) == 1


async def test_rewrite_invalidated_vector_rechecks_guard() -> None:
    embedding_calls: list[str] = []
    pool = FakePool()
    engine = await _build_engine(
        embedding_calls=embedding_calls,
        pool=pool,
        config=_config(query_rewrite_rules={"你好": "改写过"}),
    )
    guard_calls: list[str] = []

    def _deny() -> bool:
        guard_calls.append("called")
        return False

    hits = await engine.search(
        "你好",
        limit=3,
        query_vec=[1.0, 0.0, 0.0],
        embedding_guard=_deny,
    )

    assert hits == []
    assert guard_calls == ["called"]
    assert embedding_calls == []
    assert pool.vector_queries == []


async def test_keyword_only_fill_never_embeds() -> None:
    embedding_calls: list[str] = []
    pool = FakePool(
        keyword_rows=[_KNOWLEDGE_ROW],
    )
    engine = await _build_engine(
        embedding_calls=embedding_calls,
        pool=pool,
        keyword_index_rows=[{"id": 7, "keywords": ["你好"]}],
        config=_config(layer1_limit=1, layer2_limit=2, total_limit=1),
    )
    guard_calls: list[str] = []

    def _guard() -> bool:
        guard_calls.append("called")
        return False

    hits = await engine.search("你好", limit=1, embedding_guard=_guard)

    assert [hit.id for hit in hits] == [7]
    assert hits[0].source == "keyword"
    assert guard_calls == []
    assert embedding_calls == []
    assert pool.vector_queries == []


async def test_denied_vector_keeps_keyword_results() -> None:
    embedding_calls: list[str] = []
    pool = FakePool(keyword_rows=[_KNOWLEDGE_ROW])
    engine = await _build_engine(
        embedding_calls=embedding_calls,
        pool=pool,
        keyword_index_rows=[{"id": 7, "keywords": ["你好"]}],
        config=_config(layer1_limit=1, layer2_limit=1, total_limit=2),
    )
    guard_calls: list[str] = []

    def _deny() -> bool:
        guard_calls.append("called")
        return False

    hits = await engine.search("你好", limit=2, embedding_guard=_deny)

    assert [hit.id for hit in hits] == [7]
    assert guard_calls == ["called"]
    assert embedding_calls == []
    assert pool.vector_queries == []


async def test_public_wrapper_forwards_embedding_guard(
    monkeypatch: pytest.MonkeyPatch,
    actual_wrapper: Any,
) -> None:
    embedding_calls: list[str] = []
    pool = FakePool()
    engine = await _build_engine(embedding_calls=embedding_calls, pool=pool)
    monkeypatch.setattr(engine_module.state, "engine", engine)
    guard_calls: list[str] = []

    def _deny() -> bool:
        guard_calls.append("called")
        return False

    hits = await actual_wrapper.search_knowledge(
        "你好",
        limit=3,
        embedding_guard=_deny,
    )

    assert hits == []
    assert guard_calls == ["called"]
    assert embedding_calls == []
    assert pool.vector_queries == []


async def test_independent_knowledge_caller_without_guard_still_embeds(
    monkeypatch: pytest.MonkeyPatch,
    actual_wrapper: Any,
) -> None:
    embedding_calls: list[str] = []
    pool = FakePool(vector_rows=[_KNOWLEDGE_ROW])
    engine = await _build_engine(embedding_calls=embedding_calls, pool=pool)
    monkeypatch.setattr(engine_module.state, "engine", engine)

    hits = await actual_wrapper.search_knowledge("你好", limit=3)

    assert [hit.id for hit in hits] == [7]
    assert embedding_calls == ["你好"]
    assert len(pool.vector_queries) == 1


async def _run_chat_knowledge_turn(
    monkeypatch: pytest.MonkeyPatch,
    *,
    state_after_recall: str,
) -> SimpleNamespace:
    from tests.group_admission import test_chat_seam_admission as seam
    from tests.komari_chat.hindsight_recall_support import (
        FakeHindsightMemory,
        FakeRecallSession,
    )

    admission = ScriptedAdjudicate("admitted")
    install_scripted_adjudicate(monkeypatch, admission)
    actual_wrapper = _load_public_wrapper(monkeypatch)
    embedding_calls: list[str] = []
    pool = FakePool(vector_rows=[_KNOWLEDGE_ROW])
    engine = await _build_engine(embedding_calls=embedding_calls, pool=pool)
    monkeypatch.setattr(engine_module.state, "engine", engine)

    generate_calls: list[Any] = []
    knowledge_calls: list[dict[str, Any]] = []

    async def _knowledge(**kwargs: Any) -> Any:
        knowledge_calls.append(kwargs)
        return await actual_wrapper.search_knowledge(**kwargs)

    seam._patch_recall_core(
        monkeypatch,
        generate_calls=generate_calls,
        knowledge_search=_knowledge,
    )
    config = seam.mh.get_config()
    config.knowledge_enabled = True
    config.knowledge_limit = 3
    original_recall = FakeRecallSession.recall

    async def _recall(self: Any, query: str) -> Any:
        response = await original_recall(self, query)
        admission.set_state(state_after_recall)
        return response

    monkeypatch.setattr(FakeRecallSession, "recall", _recall)
    memory = FakeHindsightMemory()
    submission_error: ChatSubmissionAdmissionError | None = None
    try:
        result = await seam._run_recall_core(seam._recall_handler(memory))
    except ChatSubmissionAdmissionError as exc:
        result = None
        submission_error = exc
    return SimpleNamespace(
        result=result,
        submission_error=submission_error,
        generate_calls=generate_calls,
        embedding_calls=embedding_calls,
        pool=pool,
        memory=memory,
        knowledge_calls=knowledge_calls,
    )


@pytest.mark.parametrize("state_after_recall", ["restricted", "failed"])
async def test_chat_knowledge_after_recall_loss_never_embeds(
    monkeypatch: pytest.MonkeyPatch,
    state_after_recall: str,
) -> None:
    run = await _run_chat_knowledge_turn(
        monkeypatch,
        state_after_recall=state_after_recall,
    )

    assert len(run.memory.recall_calls) == 1
    assert "你好" in run.memory.recall_calls[0]
    assert run.embedding_calls == []
    assert run.pool.vector_queries == []
    assert run.result is None
    assert run.submission_error is not None
    task_data = run.generate_calls[0].task_data
    assert task_data["knowledge"] == []


async def test_chat_knowledge_after_recall_admitted_embeds_and_injects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _run_chat_knowledge_turn(
        monkeypatch,
        state_after_recall="admitted",
    )

    assert len(run.memory.recall_calls) == 1
    assert "你好" in run.memory.recall_calls[0]
    assert run.knowledge_calls, "automatic knowledge lookup was not invoked"
    assert run.embedding_calls == ["你好"]
    assert len(run.pool.vector_queries) == 1
    task_data = run.generate_calls[0].task_data
    assert _KNOWLEDGE_CONTENT in json.dumps(task_data, ensure_ascii=False)


async def test_revocation_during_async_keyword_refresh_blocks_embedding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """异步索引刷新期间撤权：向量化前的最后一次准入必须失败关闭。"""
    scripted = ScriptedAdjudicate("admitted")
    install_scripted_adjudicate(monkeypatch, scripted)

    clock = {"now": monotonic()}
    monkeypatch.setattr(
        versioned_keyword_index_module,
        "monotonic",
        lambda: clock["now"],
    )

    def _revoke_during_refresh() -> None:
        scripted.set_state("restricted")

    pool = FakePool(on_version_check=_revoke_during_refresh)
    embedding_calls: list[str] = []
    engine = await _build_engine(
        embedding_calls=embedding_calls,
        pool=pool,
        keyword_index_rows=[{"id": 7, "keywords": ["你好"]}],
        config=_config(layer1_limit=1),
    )
    monkeypatch.setattr(engine_module.state, "engine", engine)
    clock["now"] += 2.0
    guard_calls: list[str] = []

    def _live_guard() -> bool:
        guard_calls.append("called")
        return scripted.state == "admitted"

    hits = await engine.search("你好", limit=3, embedding_guard=_live_guard)

    assert hits == []
    assert pool.version_polls == 2, "撤权应发生在一次真实的索引版本轮询之后"
    assert guard_calls == ["called"]
    assert embedding_calls == []
    assert pool.vector_queries == []
