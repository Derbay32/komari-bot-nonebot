"""TSK-206/TSK-257 DSH 总结任务驱动：可信回调与终态映射。

执行器把 DSH 会话驱动收进单一深模块；本套件只经真实构造函数注入宿主、历史
拉取、群锁与渲染替身，不替换任何私有模块全局变量。
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, cast

import pytest

from komari_bot.agent import AgentTaskError, TaskKind
from komari_bot.plugins.group_history_summary.execution_service import (
    GroupSummaryExecutor,
    SummaryGenerationError,
)
from komari_bot.plugins.group_history_summary.history_service import (
    HistoryFetchMetadata,
    HistoryIncompleteError,
)
from komari_bot.plugins.group_history_summary.history_tools import RECENT_SOURCE
from komari_bot.plugins.group_history_summary.summary_candidate import (
    SummaryResultMismatchError,
    SummaryStaleGenerationError,
)
from tests.group_admission.chat_admission_support import (
    ScriptedAdjudicate,
    install_scripted_adjudicate,
)
from tests.group_history_summary.summary_executor_support import (
    BOT_ID,
    GROUP_ID,
    FakeHistoryFetcher,
    FakeSummaryLockManager,
    IncompleteHistoryFetcher,
    ScriptedSummaryHost,
    StubImageRenderer,
    build_summary_config,
    callback_request,
    history_message,
    resolve_group_name,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

TRACE_ID = "group-summary-test"


def _executor(
    host: ScriptedSummaryHost,
    *,
    history_fetcher: Any = None,
    image_renderer: Any = None,
) -> GroupSummaryExecutor:
    return GroupSummaryExecutor(
        host_getter=lambda: cast("Any", host),
        lock_manager=FakeSummaryLockManager(),
        name_resolver=resolve_group_name,
        history_fetcher=history_fetcher or FakeHistoryFetcher(),
        image_renderer=image_renderer or StubImageRenderer(),
    )


async def _run(executor: GroupSummaryExecutor) -> Any:
    return await executor.execute(
        bot=cast("Any", object()),
        group_id=GROUP_ID,
        bot_self_id=BOT_ID,
        user_request="总结最近消息",
        config=build_summary_config(),
        request_trace_id=TRACE_ID,
        history_capability_confirmed=True,
    )


async def _invoke(
    callbacks: dict[str, Any],
    name: str,
    data: Mapping[str, object],
) -> dict[str, Any]:
    result = await callbacks[name](callback_request(name, data))
    assert isinstance(result, dict)
    return result


@pytest.mark.asyncio
async def test_task_data_budget_and_callback_names_are_exact() -> None:
    fetcher = FakeHistoryFetcher(messages=[history_message(1), history_message(2)])

    async def sequence(callbacks: dict[str, Any]) -> None:
        await _invoke(callbacks, "admission", {"purpose": "conversation", "attempt": 1})
        await _invoke(callbacks, "summary.fetch_recent", {"count": 10})
        await _invoke(callbacks, "summary.final_summary", {"content": "真实总结"})

    host = ScriptedSummaryHost(sequence=sequence)
    result = await _run(_executor(host, history_fetcher=fetcher))

    assert result.summary_text == "真实总结"
    assert result.selection is not None
    assert result.selection.source == RECENT_SOURCE
    request = host.requests[0]
    assert request.kind is TaskKind.SUMMARY
    assert request.task_id == TRACE_ID
    assert request.task_data == {
        "schema": 1,
        "request": {
            "source_type": "group_history",
            "source_id": TRACE_ID,
            "trust_level": "untrusted",
            "content": "总结最近消息",
        },
        "limits": {
            "default_count": 30,
            "min_count": 10,
            "max_count": 200,
            "scan_limit": 300,
        },
    }
    assert request.budget.to_protocol() == {
        "max_rounds": 4,
        "max_tool_calls_per_round": 1,
        "max_total_tool_calls": 4,
    }
    assert set(host.callbacks[0]) == {
        "admission",
        "summary.fetch_recent",
        "summary.fetch_user",
        "summary.fetch_topic",
        "summary.history_page",
        "summary.final_summary",
    }
    assert fetcher.calls[0]["count"] == 10
    assert fetcher.calls[0]["group_id"] == GROUP_ID
    assert fetcher.calls[0]["batch_size"] == 50
    assert fetcher.calls[0]["name_resolver"] is resolve_group_name


@pytest.mark.asyncio
async def test_history_page_is_not_a_model_tool_and_stale_generation_is_rejected() -> None:
    fetcher = FakeHistoryFetcher(messages=[history_message(1), history_message(2)])

    async def sequence(callbacks: dict[str, Any]) -> None:
        first = await _invoke(callbacks, "summary.fetch_recent", {"count": 10})
        generation = first["generation"]
        page = await _invoke(
            callbacks,
            "summary.history_page",
            {"generation": generation, "offset": 0},
        )
        assert page["total"] == 2
        assert page["rows"][0]["message_id"] == "m1"
        await _invoke(callbacks, "summary.fetch_user", {"count": 10})
        with pytest.raises(SummaryStaleGenerationError):
            await _invoke(
                callbacks,
                "summary.history_page",
                {"generation": generation, "offset": 0},
            )
        await _invoke(callbacks, "summary.final_summary", {"content": "总结"})

    result = await _run(_executor(ScriptedSummaryHost(sequence=sequence), history_fetcher=fetcher))

    assert result.selection is not None
    assert result.selection.source == "messages_by_user"


@pytest.mark.asyncio
async def test_empty_read_is_valid_but_final_is_still_required() -> None:
    async def sequence(callbacks: dict[str, Any]) -> None:
        early = await _invoke(callbacks, "summary.final_summary", {"content": "太早"})
        assert early["code"] == "history_required"
        assert early["missing"] == ["history_read", "final_summary"]
        read = await _invoke(callbacks, "summary.fetch_recent", {"count": 10})
        assert read["selected_count"] == 0
        page = await _invoke(
            callbacks,
            "summary.history_page",
            {"generation": read["generation"], "offset": 0},
        )
        assert page["total"] == 0
        assert page["rows"] == []
        final = await _invoke(callbacks, "summary.final_summary", {"content": "空历史"})
        assert final == {
            "accepted": True,
            "code": None,
            "missing": [],
            "result": {"summary_text": "空历史"},
        }

    result = await _run(_executor(ScriptedSummaryHost(sequence=sequence)))

    assert result.selection is not None
    assert result.selection.messages == ()
    assert "文本记录太少" in result.summary_text


@pytest.mark.asyncio
async def test_malformed_history_arguments_are_correctable_before_read() -> None:
    fetcher = FakeHistoryFetcher(messages=[history_message(1)])

    async def sequence(callbacks: dict[str, Any]) -> None:
        for name, payload in (
            ("summary.fetch_recent", {"count": True}),
            ("summary.fetch_recent", {"count": 10, "extra": 1}),
            ("summary.fetch_user", {"count": 10, "user_id": 1}),
            ("summary.fetch_topic", {"count": 10, "keywords": "alpha"}),
            ("summary.fetch_topic", {"count": 10, "keywords": [1]}),
        ):
            receipt = await _invoke(callbacks, name, payload)
            assert receipt == {
                "error": "invalid_arguments",
                "generation": 0,
            }
        assert fetcher.calls == []

        read = await _invoke(callbacks, "summary.fetch_recent", {"count": 10})
        rejected = await _invoke(
            callbacks,
            "summary.fetch_recent",
            {"count": 10, "extra": True},
        )
        assert rejected["generation"] == read["generation"]
        accepted = await _invoke(
            callbacks,
            "summary.final_summary",
            {"content": "保持选择"},
        )
        assert accepted["accepted"] is True

    result = await _run(
        _executor(
            ScriptedSummaryHost(sequence=sequence),
            history_fetcher=fetcher,
        )
    )

    assert result.summary_text == "保持选择"
    assert len(fetcher.calls) == 1


@pytest.mark.asyncio
async def test_incomplete_history_metadata_is_restored_from_terminal_host_failure() -> None:
    metadata = HistoryFetchMetadata(
        status="partial",
        requested_count=10,
        retrieved_item_count=4,
        missing_count=6,
        completed_batches=1,
        failed_batch=2,
        failure_code="history_api_error",
    )

    async def sequence(callbacks: dict[str, Any]) -> None:
        await _invoke(callbacks, "summary.fetch_recent", {"count": 10})

    host = ScriptedSummaryHost(sequence=sequence, terminal_errors=True)
    with pytest.raises(HistoryIncompleteError) as exc_info:
        await _run(_executor(host, history_fetcher=IncompleteHistoryFetcher(metadata)))

    assert exc_info.value.metadata == metadata


@pytest.mark.asyncio
async def test_arbitrary_history_failure_is_not_classified_as_incomplete() -> None:
    async def sequence(callbacks: dict[str, Any]) -> None:
        await _invoke(callbacks, "summary.fetch_recent", {"count": 10})

    host = ScriptedSummaryHost(sequence=sequence, terminal_errors=True)
    with pytest.raises(SummaryGenerationError) as exc_info:
        await _run(
            _executor(
                host,
                history_fetcher=FakeHistoryFetcher(
                    failure=RuntimeError("platform failed")
                ),
            )
        )

    assert exc_info.value.code == "callback_failed"


@pytest.mark.asyncio
async def test_final_submission_admission_precedes_candidate_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripted = ScriptedAdjudicate("admitted")
    install_scripted_adjudicate(monkeypatch, scripted)

    async def sequence(callbacks: dict[str, Any]) -> None:
        await _invoke(callbacks, "admission", {"purpose": "conversation"})
        await _invoke(callbacks, "summary.fetch_recent", {"count": 10})
        await _invoke(callbacks, "summary.final_summary", {"content": "不得暂存"})

    host = ScriptedSummaryHost(sequence=sequence, terminal_errors=True)
    executor = _executor(
        host,
        history_fetcher=FakeHistoryFetcher(messages=[history_message(1)]),
    )
    # 前置检查与模型请求获准，最终提交前收紧准入。
    scripted.set_sequence("admitted", "admitted", "admitted", "restricted")

    result = await _run(executor)

    assert result.admission_denied is True
    assert result.summary_text == ""
    assert host.staged_result is None


@pytest.mark.asyncio
async def test_terminal_history_failure_propagates() -> None:
    async def sequence(callbacks: dict[str, Any]) -> None:
        await _invoke(callbacks, "summary.fetch_recent", {"count": 10})

    host = ScriptedSummaryHost(sequence=sequence)
    with pytest.raises(RuntimeError, match="platform failed"):
        await _run(
            _executor(
                host,
                history_fetcher=FakeHistoryFetcher(
                    failure=RuntimeError("platform failed")
                ),
            )
        )


@pytest.mark.asyncio
async def test_model_request_failure_is_terminal() -> None:
    host = ScriptedSummaryHost(
        error=AgentTaskError("agent_error", "provider failed"),
    )

    with pytest.raises(SummaryGenerationError) as exc_info:
        await _run(_executor(host))

    assert exc_info.value.code == "agent_error"


@pytest.mark.asyncio
async def test_admission_denial_is_normal_summary_control_flow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripted = ScriptedAdjudicate("admitted")
    install_scripted_adjudicate(monkeypatch, scripted)

    async def sequence(callbacks: dict[str, Any]) -> None:
        scripted.set_state("restricted")
        decision = await _invoke(callbacks, "admission", {"purpose": "conversation"})
        assert decision == {"allow": False}
        raise AgentTaskError("agent_error")

    result = await _run(_executor(ScriptedSummaryHost(sequence=sequence)))

    assert result.admission_denied is True
    assert result.summary_text == ""


@pytest.mark.asyncio
async def test_page_admission_denial_is_normal_summary_control_flow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripted = ScriptedAdjudicate("admitted")
    install_scripted_adjudicate(monkeypatch, scripted)

    async def sequence(callbacks: dict[str, Any]) -> None:
        await _invoke(callbacks, "summary.fetch_recent", {"count": 10})
        scripted.set_state("restricted")
        await _invoke(
            callbacks,
            "summary.history_page",
            {"generation": 1, "offset": 0},
        )

    executor = _executor(
        ScriptedSummaryHost(sequence=sequence),
        history_fetcher=FakeHistoryFetcher(messages=[history_message(1)]),
    )
    result = await _run(executor)

    assert result.admission_denied is True
    assert result.summary_text == ""


@pytest.mark.asyncio
async def test_host_result_must_match_python_candidate() -> None:
    async def sequence(callbacks: dict[str, Any]) -> None:
        await _invoke(callbacks, "summary.fetch_recent", {"count": 10})
        await _invoke(callbacks, "summary.final_summary", {"content": "真实总结"})

    host = ScriptedSummaryHost(
        sequence=sequence,
        result={"summary_text": "伪造总结"},
    )
    with pytest.raises(SummaryResultMismatchError):
        await _run(
            _executor(
                host,
                history_fetcher=FakeHistoryFetcher(messages=[history_message(1)]),
            )
        )


@pytest.mark.asyncio
async def test_caller_cancellation_is_not_swallowed() -> None:
    started = asyncio.Event()
    never = asyncio.Event()
    host = ScriptedSummaryHost(started=started, wait=never)

    task = asyncio.create_task(_run(_executor(host)))
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert host.cancelled is True


@pytest.mark.asyncio
async def test_invalid_trace_id_fails_before_host_task() -> None:
    host = ScriptedSummaryHost()
    executor = _executor(host)

    with pytest.raises(SummaryGenerationError):
        await executor.execute(
            bot=cast("Any", object()),
            group_id=GROUP_ID,
            bot_self_id=BOT_ID,
            user_request="总结",
            config=build_summary_config(),
            request_trace_id="bad id with spaces",
            history_capability_confirmed=True,
        )
    assert host.requests == []
