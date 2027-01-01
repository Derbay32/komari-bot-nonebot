"""TSK-206/TSK-257 群聊总结执行器：能力、租约、DSH 结果与文本/图片投影。

TSK-257 起执行编排、DSH 会话驱动与单调用方文本投影合并为单一
``GroupSummaryExecutor``；本套件只经执行器构造函数注入替身，不再改写任何私有
模块全局变量。
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from komari_bot.agent import AgentTaskError
from komari_bot.plugins.group_history_summary.execution_service import (
    CapabilityNotSupportedError,
    GroupSummaryExecutor,
    SummaryBusyError,
    SummaryGenerationError,
    SummaryServiceUnavailableError,
)
from komari_bot.plugins.group_history_summary.group_lock import (
    GroupSummaryLockLostError,
)
from komari_bot.plugins.group_history_summary.history_service import (
    HistoryFetchMetadata,
)
from tests.group_admission.chat_admission_support import (
    ScriptedAdjudicate,
    install_scripted_adjudicate,
)
from tests.group_history_summary.summary_executor_support import (
    BOT_ID,
    FailingSummaryLockManager,
    FakeHistoryFetcher,
    FakeSummaryLease,
    FakeSummaryLockManager,
    ScriptedSummaryHost,
    StubImageRenderer,
    build_summary_config,
    callback_request,
    history_message,
    resolve_group_name,
)

if TYPE_CHECKING:
    from collections.abc import Coroutine

GROUP_ID = "123"


async def _supported(_bot: object) -> bool:
    return True


async def _unsupported(_bot: object) -> bool:
    return False


def _executor(
    *,
    host: ScriptedSummaryHost,
    lock_manager: Any = None,
    history_fetcher: Any = None,
    image_renderer: Any = None,
    history_capability_checker: Any = None,
) -> GroupSummaryExecutor:
    return GroupSummaryExecutor(
        host_getter=lambda: cast("Any", host),
        lock_manager=lock_manager or FakeSummaryLockManager(),
        name_resolver=resolve_group_name,
        history_capability_checker=history_capability_checker or _supported,
        history_fetcher=history_fetcher or FakeHistoryFetcher(),
        image_renderer=image_renderer or StubImageRenderer(),
    )


async def _run(
    executor: GroupSummaryExecutor,
    *,
    group_id: str = GROUP_ID,
    requested_count: int | None = None,
    request_trace_id: str | None = None,
    history_capability_confirmed: bool = False,
) -> Any:
    return await executor.execute(
        bot=cast("Any", SimpleNamespace()),
        group_id=group_id,
        bot_self_id=BOT_ID,
        user_request="总结",
        config=build_summary_config(),
        requested_count=requested_count,
        request_trace_id=request_trace_id,
        history_capability_confirmed=history_capability_confirmed,
    )


@pytest.mark.asyncio
async def test_capability_is_checked_before_task_creation() -> None:
    host = ScriptedSummaryHost()
    executor = _executor(host=host, history_capability_checker=_unsupported)

    with pytest.raises(CapabilityNotSupportedError):
        await _run(executor)

    assert host.requests == []


@pytest.mark.asyncio
async def test_confirmed_capability_is_not_checked_twice() -> None:
    host = ScriptedSummaryHost()

    async def _fail_capability_check(_bot: object) -> bool:
        raise AssertionError

    executor = _executor(host=host, history_capability_checker=_fail_capability_check)

    result = await _run(executor, history_capability_confirmed=True)

    assert result.filtered_message_count == 0
    assert len(host.requests) == 1


@pytest.mark.asyncio
async def test_busy_group_does_not_start_a_dsh_task() -> None:
    host = ScriptedSummaryHost()
    lock = FakeSummaryLockManager()
    lock.running.add(GROUP_ID)
    executor = _executor(host=host, lock_manager=lock)

    with pytest.raises(SummaryBusyError):
        await _run(executor)

    assert host.requests == []


@pytest.mark.asyncio
async def test_lock_backend_failure_is_fail_closed_before_capability() -> None:
    host = ScriptedSummaryHost()
    capability_checked: list[object] = []

    async def _track_capability(bot: object) -> bool:
        capability_checked.append(bot)
        return True

    executor = _executor(
        host=host,
        lock_manager=FailingSummaryLockManager(),
        history_capability_checker=_track_capability,
    )

    with pytest.raises(SummaryServiceUnavailableError):
        await _run(executor)

    assert capability_checked == []
    assert host.requests == []


@pytest.mark.asyncio
async def test_non_empty_selection_renders_existing_output_fields() -> None:
    messages = [
        history_message(100, content="hello"),
        history_message(200, user_id="1002", nickname="小红", content="world"),
    ]
    host = ScriptedSummaryHost(summary_text="今天讨论了 hello 和 world。")
    renderer = StubImageRenderer(pages=("page-a", "page-b"), truncated=True)
    fetcher = FakeHistoryFetcher(messages=messages)
    executor = _executor(
        host=host,
        history_fetcher=fetcher,
        image_renderer=renderer,
    )

    result = await _run(executor, requested_count=30, request_trace_id="e2e-trace")

    assert result.summary_text == "今天讨论了 hello 和 world。"
    assert result.filtered_message_count == 2
    assert result.filter_label == "recent_group_messages"
    assert result.image_base64 == "page-a"
    assert result.image_pages_base64 == ("page-a", "page-b")
    assert result.image_truncated is True
    assert result.admission_denied is False
    assert result.selection is not None
    assert any("今天讨论了" in line for line in renderer.calls[0]["body_lines"])
    assert renderer.calls[0]["title"] == "小鞠的总结时间到！"
    assert renderer.calls[0]["subtitle"].startswith("recent_group_messages 2 条 | ")
    request = host.requests[0]
    assert request.task_id == "e2e-trace"
    assert request.task_data["limits"]["default_count"] == 30
    assert fetcher.calls[0]["count"] == 10


@pytest.mark.asyncio
async def test_empty_selection_returns_deterministic_notice_without_image() -> None:
    host = ScriptedSummaryHost(summary_text="空历史的模型文本")
    renderer = StubImageRenderer()
    executor = _executor(host=host, image_renderer=renderer)

    result = await _run(executor)

    assert "文本记录太少" in result.summary_text
    assert result.summary_text != "空历史的模型文本"
    assert result.filtered_message_count == 0
    assert result.filter_label == "无"
    assert result.time_range == "无"
    assert result.image_base64 == ""
    assert renderer.calls == []


@pytest.mark.asyncio
async def test_allowed_partial_history_keeps_notice_metadata_and_image() -> None:
    metadata = HistoryFetchMetadata(
        status="partial",
        requested_count=50,
        retrieved_item_count=40,
        missing_count=10,
        completed_batches=2,
        failed_batch=3,
        failure_code="history_api_error",
    )
    host = ScriptedSummaryHost(summary_text="总结内容")
    renderer = StubImageRenderer()
    executor = _executor(
        host=host,
        history_fetcher=FakeHistoryFetcher(
            messages=[history_message(1)],
            metadata=metadata,
        ),
        image_renderer=renderer,
    )

    result = await _run(executor)

    assert result.history_fetch is metadata
    assert result.summary_text.startswith("⚠ 历史第 3 批读取失败")
    assert any("约缺 10 条记录" in line for line in renderer.calls[0]["body_lines"])


@pytest.mark.asyncio
async def test_complete_history_never_carries_partial_notice() -> None:
    metadata = HistoryFetchMetadata(
        status="complete",
        requested_count=10,
        retrieved_item_count=10,
        missing_count=0,
        completed_batches=1,
    )
    host = ScriptedSummaryHost(summary_text="完整历史的总结")
    executor = _executor(
        host=host,
        history_fetcher=FakeHistoryFetcher(
            messages=[history_message(1)],
            metadata=metadata,
        ),
    )

    result = await _run(executor)

    assert result.summary_text == "完整历史的总结"
    assert "⚠" not in result.summary_text


@pytest.mark.asyncio
async def test_blank_lines_are_folded_out_of_rendered_body() -> None:
    host = ScriptedSummaryHost(summary_text="  第一行 \n\n 第二行  \n")
    renderer = StubImageRenderer()
    executor = _executor(
        host=host,
        history_fetcher=FakeHistoryFetcher(messages=[history_message(1)]),
        image_renderer=renderer,
    )

    await _run(executor)

    assert renderer.calls[0]["body_lines"] == ["第一行", "第二行"]


@pytest.mark.asyncio
async def test_time_range_uses_local_minute_precision_in_subtitle() -> None:
    host = ScriptedSummaryHost(summary_text="时间范围")
    renderer = StubImageRenderer()
    executor = _executor(
        host=host,
        history_fetcher=FakeHistoryFetcher(
            messages=[history_message(0), history_message(3600)]
        ),
        image_renderer=renderer,
    )

    result = await _run(executor)

    pattern = r"\d{2}-\d{2} \d{2}:\d{2} - \d{2}-\d{2} \d{2}:\d{2}"
    assert re.fullmatch(pattern, result.time_range)
    assert renderer.calls[0]["subtitle"] == (
        f"recent_group_messages 2 条 | {result.time_range}"
    )


@pytest.mark.asyncio
async def test_image_rendering_runs_outside_event_loop_thread() -> None:
    host = ScriptedSummaryHost(summary_text="渲染线程")
    observed_thread: list[int] = []

    def _render(**_kwargs: Any) -> Any:
        observed_thread.append(threading.get_ident())
        return StubImageRenderer()()

    executor = _executor(
        host=host,
        history_fetcher=FakeHistoryFetcher(messages=[history_message(1)]),
        image_renderer=_render,
    )
    event_loop_thread_id = threading.get_ident()

    result = await _run(executor)

    assert result.image_base64 == "image-data"
    assert observed_thread[0] != event_loop_thread_id


@pytest.mark.asyncio
async def test_precheck_denial_skips_capability_lock_and_dsh_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """前置检查受限：不探测能力、不取群锁、不创建 DSH 任务、不渲染。"""
    install_scripted_adjudicate(monkeypatch, ScriptedAdjudicate("restricted"))
    host = ScriptedSummaryHost()
    lock = FakeSummaryLockManager()
    renderer = StubImageRenderer()
    capability_checked: list[object] = []

    async def _track_capability(bot: object) -> bool:
        capability_checked.append(bot)
        return True

    executor = _executor(
        host=host,
        lock_manager=lock,
        image_renderer=renderer,
        history_capability_checker=_track_capability,
    )

    result = await _run(executor)

    assert result.admission_denied is True
    assert result.summary_text == ""
    assert result.image_base64 == ""
    assert result.selection is None
    assert capability_checked == []
    assert lock.running == set()
    assert lock.released == []
    assert host.requests == []
    assert renderer.calls == []


@pytest.mark.asyncio
async def test_render_admission_denial_is_silent_normal_control_flow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """图片渲染前撤权：任务正常终止，不渲染、不发正常失败通知。"""
    scripted = ScriptedAdjudicate("admitted")
    install_scripted_adjudicate(monkeypatch, scripted)
    renderer = StubImageRenderer()

    async def _restrict_before_render(callbacks: dict[str, Any]) -> None:
        await callbacks["admission"](
            callback_request("admission", {"purpose": "conversation"})
        )
        await callbacks["summary.fetch_recent"](
            callback_request("summary.fetch_recent", {"count": 10})
        )
        await callbacks["summary.final_summary"](
            callback_request("summary.final_summary", {"content": "不得渲染"})
        )
        scripted.set_state("restricted")

    executor = _executor(
        host=ScriptedSummaryHost(sequence=_restrict_before_render),
        history_fetcher=FakeHistoryFetcher(messages=[history_message(1)]),
        image_renderer=renderer,
    )

    result = await _run(executor)

    assert result.admission_denied is True
    assert result.summary_text == ""
    assert result.filtered_message_count == 0
    assert result.selection is None
    assert result.image_base64 == ""
    assert renderer.calls == []


@pytest.mark.asyncio
async def test_generation_failure_propagates_without_render() -> None:
    renderer = StubImageRenderer()
    host = ScriptedSummaryHost(error=AgentTaskError("agent_error"))
    executor = _executor(
        host=host,
        history_fetcher=FakeHistoryFetcher(messages=[history_message(1)]),
        image_renderer=renderer,
    )

    with pytest.raises(SummaryGenerationError) as exc_info:
        await _run(executor)

    assert exc_info.value.code == "agent_error"
    assert renderer.calls == []


@pytest.mark.asyncio
async def test_lease_loss_cancels_dsh_task_and_releases_lock() -> None:
    started = asyncio.Event()
    never = asyncio.Event()
    host = ScriptedSummaryHost(wait=never, started=started)
    release_check = asyncio.Event()

    class _LostLease(FakeSummaryLease):
        async def run[T](self, operation: Coroutine[Any, Any, T]) -> T:
            task = asyncio.create_task(operation)
            await started.wait()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            raise GroupSummaryLockLostError

        async def close(self) -> None:
            release_check.set()
            await super().close()

    class _LostLockManager(FakeSummaryLockManager):
        async def try_acquire(self, **_kwargs: object) -> _LostLease:
            return _LostLease(self, "lost-group")

    executor = _executor(host=host, lock_manager=_LostLockManager())

    with pytest.raises(SummaryServiceUnavailableError):
        await _run(executor, group_id="lost-group")

    await release_check.wait()
    assert host.cancelled is True


@pytest.mark.asyncio
async def test_caller_cancellation_propagates_and_releases_lease() -> None:
    never = asyncio.Event()
    started = asyncio.Event()
    host = ScriptedSummaryHost(wait=never, started=started)
    lock = FakeSummaryLockManager()
    executor = _executor(host=host, lock_manager=lock)

    task = asyncio.create_task(_run(executor, group_id="cancel-group"))
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert host.cancelled is True
    assert lock.running == set()
    assert lock.released == ["cancel-group"]
