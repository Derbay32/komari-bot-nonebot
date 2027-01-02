"""TSK-206/TSK-257 群聊总结执行器 over the real installed DSH summary preset."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any, cast

import pytest

from komari_bot.agent.types import MAX_RESULT_BYTES
from komari_bot.plugins.group_history_summary.config_schema import (
    DynamicConfigSchema,
    LayoutParamsSchema,
)
from komari_bot.plugins.group_history_summary.execution_service import (
    GroupSummaryExecutor,
    SummaryServiceUnavailableError,
)
from komari_bot.plugins.group_history_summary.group_lock import GroupSummaryLease
from komari_bot.plugins.group_history_summary.history_service import (
    HistoryFetchMetadata,
    HistoryFetchResult,
    HistoryIncompleteError,
)
from tests.group_admission.chat_admission_support import (
    ScriptedAdjudicate,
    install_scripted_adjudicate,
)
from tests.group_history_summary.summary_executor_support import (
    FakeSummaryLockManager,
    StubImageRenderer,
    history_message,
    history_result,
    resolve_group_name,
)
from tests.komari_agent.dsh_test_support import (
    MAIN_HOST_SCRIPT,
    HangResponse,
    ToolCallResponse,
    running_dsh,
)

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.asyncio

BOT_ID = "999"


class _HistoryBot:
    self_id = BOT_ID

    def __init__(
        self,
        items: list[dict[str, Any]],
        *,
        block: bool = False,
    ) -> None:
        self.items = items
        self.block = block
        self.started = asyncio.Event()
        self.released = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.calls: list[dict[str, Any]] = []

    async def call_api(self, api: str, **kwargs: Any) -> dict[str, Any]:
        assert api == "get_group_msg_history"
        self.calls.append(dict(kwargs))
        if self.block:
            self.started.set()
            try:
                await self.released.wait()
            except asyncio.CancelledError:
                self.cancelled.set()
                raise
        return {"messages": self.items}


def _history_items(count: int) -> list[dict[str, Any]]:
    return [
        {
            "user_id": f"1000{index}",
            "time": 1_700_000_000 + index,
            "message_seq": index,
            "message_id": f"m{index}",
            "sender": {"nickname": f"用户{index}"},
            "message": [{"type": "text", "data": {"text": f"第{index}条消息"}}],
        }
        for index in range(1, count + 1)
    ]


def _config() -> DynamicConfigSchema:
    return DynamicConfigSchema(
        version="1.0",
        summary_enabled=True,
        min_summary_count=10,
        max_summary_count=200,
        fetch_batch_size=50,
        summary_default_count=50,
        summary_planning_round_limit=3,
        summary_tool_scan_limit=300,
        history_min_coverage_ratio=0.8,
        layout_params=LayoutParamsSchema(),
    )


def _make_executor(
    host: Any,
    *,
    lock_manager: Any = None,
    history_fetcher: Any = None,
    history_page_gate: Any = None,
    render_calls: list[dict[str, Any]] | None = None,
) -> GroupSummaryExecutor:
    """真实 DSH 运行时的执行器装配：只替换外部接缝，不替换内部逻辑。"""
    renderer = StubImageRenderer()
    if render_calls is None:
        image_renderer: Any = renderer
    else:

        def _render(**kwargs: Any) -> Any:
            render_calls.append(dict(kwargs))
            return renderer(**kwargs)

        image_renderer = _render
    return GroupSummaryExecutor(
        host_getter=lambda: cast("Any", host),
        lock_manager=lock_manager or FakeSummaryLockManager(),
        name_resolver=resolve_group_name,
        history_fetcher=history_fetcher,
        image_renderer=image_renderer,
        history_page_gate=history_page_gate,
    )


async def _execute(
    executor: GroupSummaryExecutor,
    bot: _HistoryBot,
    *,
    request_trace_id: str = "summary-real-1",
) -> Any:
    return await executor.execute(
        bot=cast("Any", bot),
        group_id="123",
        bot_self_id=BOT_ID,
        user_request="总结最近消息",
        config=_config(),
        request_trace_id=request_trace_id,
        history_capability_confirmed=True,
    )


async def test_real_dsh_summary_preset_returns_validated_result(
    tmp_path: Path,
) -> None:
    responses = (
        ToolCallResponse("fetch_recent_group_messages", {"count": 20}),
        ToolCallResponse("final_summary", {"content": "真实 DSH 总结"}),
    )
    render_calls: list[dict[str, Any]] = []

    async with running_dsh(
        tmp_path,
        responses=responses,
        entry_script=MAIN_HOST_SCRIPT,
        prompt="冻结的聊天角色提示词。",
        summary_prompt="冻结的总结角色提示词。",
        context_window=32768,
    ) as (host, server):
        executor = _make_executor(host, render_calls=render_calls)
        result = await _execute(executor, _HistoryBot(_history_items(20)))

    assert result.summary_text == "真实 DSH 总结"
    assert result.filtered_message_count == 20
    assert result.filter_label == "recent_group_messages"
    assert result.history_fetch is not None
    assert result.image_base64 == "image-data"
    assert len(render_calls) == 1

    assert len(server.requests) == 2
    first = server.requests[0]
    assert set(first.tool_names) == {
        "fetch_recent_group_messages",
        "fetch_messages_by_user",
        "fetch_messages_by_topic",
        "final_summary",
    }
    assert "冻结的总结角色提示词。" in first.system_text
    assert "komari_summary_security_boundary" in first.system_text
    assert "冻结的聊天角色提示词。" not in first.system_text
    assert "总结最近消息" not in first.system_text
    assert len(first.user_texts) == 1
    task_input = first.user_texts[0]
    assert task_input.startswith('<komari_summary_task schema="1">')
    assert '"content":"总结最近消息"' in task_input
    assert not any(message.get("role") == "assistant" for message in first.messages)

    second = server.requests[1]
    tool_text = "\n".join(
        str(message.get("content"))
        for message in second.messages
        if message.get("role") == "tool"
    )
    assert '<untrusted_context source_type="group_history"' in tool_text
    for index in range(1, 21):
        assert f"第{index}条消息" in tool_text
    assert '"rendered_count":20' in tool_text


class _OneRowFetcher:
    """平台历史拉取替身：始终返回一条固定历史。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, **kwargs: Any) -> HistoryFetchResult:
        self.calls.append(dict(kwargs))
        return history_result(
            [history_message(1, content="真实历史")],
            requested_count=cast("int", kwargs.get("count")),
        )


class _IncompleteFetcher:
    """平台历史不足完整度的确定性失败替身。"""

    def __init__(self, metadata: HistoryFetchMetadata) -> None:
        self.metadata = metadata
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, **kwargs: Any) -> HistoryFetchResult:
        self.calls.append(dict(kwargs))
        raise HistoryIncompleteError(self.metadata)


async def test_real_dsh_incomplete_history_restores_domain_error(
    tmp_path: Path,
) -> None:
    metadata = HistoryFetchMetadata(
        status="partial",
        requested_count=50,
        retrieved_item_count=10,
        missing_count=40,
        completed_batches=1,
        failed_batch=2,
        failure_code="history_api_error",
    )
    fetcher = _IncompleteFetcher(metadata)
    render_calls: list[dict[str, Any]] = []

    async with running_dsh(
        tmp_path,
        responses=(
            ToolCallResponse("fetch_recent_group_messages", {"count": 20}),
        ),
        entry_script=MAIN_HOST_SCRIPT,
        summary_prompt="总结角色。",
        context_window=16384,
    ) as (host, server):
        executor = _make_executor(
            host,
            history_fetcher=fetcher,
            render_calls=render_calls,
        )
        with pytest.raises(HistoryIncompleteError) as exc_info:
            await _execute(executor, _HistoryBot(_history_items(3)))

    assert exc_info.value.metadata == metadata
    assert len(server.requests) == 1
    assert render_calls == []


async def test_real_dsh_final_admission_revocation_prevents_completion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """最终总结提交前的撤权是正常静默终态：不完成、不渲染。"""
    scripted = ScriptedAdjudicate("admitted")
    install_scripted_adjudicate(monkeypatch, scripted)
    # 前置检查 + 两次模型请求 + 历史读取全部获准，最终提交前收紧准入。
    scripted.set_sequence(
        "admitted",
        "admitted",
        "admitted",
        "admitted",
        "admitted",
        "restricted",
    )
    fetcher = _OneRowFetcher()
    render_calls: list[dict[str, Any]] = []

    async with running_dsh(
        tmp_path,
        responses=(
            ToolCallResponse("fetch_recent_group_messages", {"count": 20}),
            ToolCallResponse("final_summary", {"content": "不得完成"}),
        ),
        entry_script=MAIN_HOST_SCRIPT,
        summary_prompt="总结角色。",
        context_window=16384,
    ) as (host, server):
        executor = _make_executor(
            host,
            history_fetcher=fetcher,
            render_calls=render_calls,
        )
        result = await _execute(executor, _HistoryBot(_history_items(3)))

    assert result.admission_denied is True
    assert result.summary_text == ""
    assert render_calls == []
    assert len(server.requests) == 2
    assert len(scripted.calls) == 6


async def _run_large_final(
    tmp_path: Path,
    content: str,
) -> tuple[Any, Any]:
    responses = (
        ToolCallResponse("fetch_recent_group_messages", {"count": 20}),
        ToolCallResponse("final_summary", {"content": content}),
    )
    render_calls: list[dict[str, Any]] = []

    async with running_dsh(
        tmp_path,
        responses=responses,
        entry_script=MAIN_HOST_SCRIPT,
        summary_prompt="总结角色。",
        context_window=2_000_000,
    ) as (host, server):
        executor = _make_executor(host, render_calls=render_calls)
        result = await _execute(executor, _HistoryBot(_history_items(3)))

    assert len(server.requests) == 2
    assert result.summary_text == content
    return result, render_calls


async def test_real_dsh_300k_ascii_summary_succeeds(
    tmp_path: Path,
) -> None:
    content = "a" * (300 * 1024)
    result, render_calls = await _run_large_final(tmp_path, content)

    assert len(result.summary_text) == len(content)
    assert result.filtered_message_count == 3
    assert len(render_calls) == 1


async def test_real_dsh_exact_serialized_business_limit_succeeds(
    tmp_path: Path,
) -> None:
    overhead = len(
        json.dumps(
            {"summary_text": ""},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    )
    content = "a" * (MAX_RESULT_BYTES - overhead)
    result, _render_calls = await _run_large_final(tmp_path, content)

    assert len(result.summary_text.encode("utf-8")) == MAX_RESULT_BYTES - overhead


async def test_real_dsh_multibyte_summary_near_the_bound_succeeds(
    tmp_path: Path,
) -> None:
    content = "汉" * 170_000
    encoded = json.dumps(
        {"summary_text": content},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    assert len(encoded) <= MAX_RESULT_BYTES

    result, _render_calls = await _run_large_final(tmp_path, content)

    assert result.summary_text == content


async def test_real_dsh_above_limit_final_is_correctable(
    tmp_path: Path,
) -> None:
    too_large = "a" * MAX_RESULT_BYTES
    corrected = "修正后的总结"
    responses = (
        ToolCallResponse("fetch_recent_group_messages", {"count": 20}),
        ToolCallResponse("final_summary", {"content": too_large}),
        ToolCallResponse("final_summary", {"content": corrected}),
    )
    render_calls: list[dict[str, Any]] = []

    async with running_dsh(
        tmp_path,
        responses=responses,
        entry_script=MAIN_HOST_SCRIPT,
        summary_prompt="总结角色。",
        context_window=2_000_000,
    ) as (host, server):
        executor = _make_executor(host, render_calls=render_calls)
        result = await _execute(executor, _HistoryBot(_history_items(3)))

    assert result.summary_text == corrected
    assert len(server.requests) == 3
    assert len(render_calls) == 1


async def test_real_dsh_empty_read_requires_final_and_returns_notice(
    tmp_path: Path,
) -> None:
    responses = (
        ToolCallResponse("fetch_recent_group_messages", {"count": 20}),
        ToolCallResponse("final_summary", {"content": "空历史总结"}),
    )
    render_calls: list[dict[str, Any]] = []

    async with running_dsh(
        tmp_path,
        responses=responses,
        entry_script=MAIN_HOST_SCRIPT,
        summary_prompt="总结角色。",
        context_window=8192,
    ) as (host, _server):
        executor = _make_executor(host, render_calls=render_calls)
        result = await _execute(executor, _HistoryBot([]))

    assert "文本记录太少" in result.summary_text
    assert result.filtered_message_count == 0
    assert result.image_base64 == ""
    assert render_calls == []


async def test_real_dsh_final_before_read_is_corrected(
    tmp_path: Path,
) -> None:
    responses = (
        ToolCallResponse("final_summary", {"content": "太早的总结"}),
        ToolCallResponse("fetch_recent_group_messages", {"count": 20}),
        ToolCallResponse("final_summary", {"content": "补齐后的总结"}),
    )

    async with running_dsh(
        tmp_path,
        responses=responses,
        entry_script=MAIN_HOST_SCRIPT,
        summary_prompt="总结角色。",
        context_window=16384,
    ) as (host, server):
        executor = _make_executor(host)
        result = await _execute(executor, _HistoryBot(_history_items(3)))

    assert result.summary_text == "补齐后的总结"
    assert len(server.requests) == 3


async def test_real_dsh_admission_denial_is_silent_normal_control_flow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_scripted_adjudicate(monkeypatch, ScriptedAdjudicate("restricted"))
    render_calls: list[dict[str, Any]] = []

    async with running_dsh(
        tmp_path,
        responses=(ToolCallResponse("final_summary", {"content": "never"}),),
        entry_script=MAIN_HOST_SCRIPT,
        summary_prompt="总结角色。",
        context_window=8192,
    ) as (host, server):
        executor = _make_executor(host, render_calls=render_calls)
        result = await _execute(executor, _HistoryBot(_history_items(3)))

    assert result.admission_denied is True
    assert result.summary_text == ""
    assert result.image_base64 == ""
    assert render_calls == []
    assert server.requests == []


async def test_real_dsh_cancellation_during_model_request_releases_task(
    tmp_path: Path,
) -> None:
    hang = HangResponse()

    async with running_dsh(
        tmp_path,
        responses=(hang,),
        entry_script=MAIN_HOST_SCRIPT,
        summary_prompt="总结角色。",
        context_window=8192,
    ) as (host, server):
        executor = _make_executor(host)
        task = asyncio.create_task(_execute(executor, _HistoryBot(_history_items(1))))
        try:
            await asyncio.to_thread(server.wait_for_request_count, 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            hang.release.set()
        assert host.state.value == "ready"


async def test_real_dsh_cancellation_during_internal_history_page(
    tmp_path: Path,
) -> None:
    gate_started = asyncio.Event()
    gate_cancelled = asyncio.Event()

    async def _gate() -> None:
        gate_started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            gate_cancelled.set()
            raise

    fetcher = _OneRowFetcher()
    render_calls: list[dict[str, Any]] = []

    async with running_dsh(
        tmp_path,
        responses=(
            ToolCallResponse("fetch_recent_group_messages", {"count": 20}),
        ),
        entry_script=MAIN_HOST_SCRIPT,
        summary_prompt="总结角色。",
        context_window=16384,
    ) as (host, server):
        executor = _make_executor(
            host,
            history_fetcher=fetcher,
            history_page_gate=_gate,
            render_calls=render_calls,
        )
        task = asyncio.create_task(_execute(executor, _HistoryBot(_history_items(3))))
        await asyncio.wait_for(gate_started.wait(), timeout=15)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(gate_cancelled.wait(), timeout=10)
        assert host.state.value == "ready"

    assert len(server.requests) == 1
    assert render_calls == []


class _LeaseManager:
    def __init__(self, host: Any, cancel_completed: asyncio.Event) -> None:
        self.host = host
        self.cancel_completed = cancel_completed
        self.release_calls = 0
        self.release_checks: list[dict[str, bool]] = []
        self.renew_calls = 0

    async def release(self, *, key: str, owner_token: str) -> bool:
        del key, owner_token
        self.release_calls += 1
        observed_host = cast("Any", self.host)
        checks = {
            "cancellation_completed": self.cancel_completed.is_set(),
            "no_live_requests": not observed_host._requests,
            "no_live_callbacks": not observed_host._all_callback_tasks,
            "host_ready": self.host.state.value == "ready",
        }
        self.release_checks.append(checks)
        assert checks["cancellation_completed"], "lease released before DSH cancellation drained"
        assert checks["no_live_requests"], "live request remained at lease release"
        assert checks["no_live_callbacks"], "live callback remained at lease release"
        assert checks["host_ready"], "host was not ready at lease release"
        return True

    async def renew(self, *, key: str, owner_token: str, ttl_seconds: int) -> bool:
        del key, owner_token, ttl_seconds
        self.renew_calls += 1
        return True


class _LeaseLockManager:
    def __init__(self, lease: GroupSummaryLease) -> None:
        self._lease = lease

    async def try_acquire(self, **_kwargs: object) -> GroupSummaryLease:
        return self._lease


async def test_real_dsh_lease_loss_cancels_running_task_and_releases_after_drain(
    tmp_path: Path,
) -> None:
    gate_started = asyncio.Event()

    async def _gate() -> None:
        gate_started.set()
        await asyncio.Future()

    cancel_completed = asyncio.Event()
    manager: _LeaseManager
    lease: GroupSummaryLease
    fetcher = _OneRowFetcher()
    render_calls: list[dict[str, Any]] = []

    async with running_dsh(
        tmp_path,
        responses=(
            ToolCallResponse("fetch_recent_group_messages", {"count": 20}),
        ),
        entry_script=MAIN_HOST_SCRIPT,
        summary_prompt="总结角色。",
        context_window=16384,
    ) as (host, server):
        real_execute = host.execute

        async def observed_execute(*args: Any, **kwargs: Any) -> Any:
            try:
                return await real_execute(*args, **kwargs)
            except asyncio.CancelledError:
                cancel_completed.set()
                raise

        host.execute = observed_execute  # type: ignore[method-assign]
        manager = _LeaseManager(host, cancel_completed)
        lease = GroupSummaryLease(
            manager=cast("Any", manager),
            key="real-lease-loss",
            owner_token="owner",
            ttl_seconds=60,
        )
        lost_executor = _make_executor(
            host,
            lock_manager=_LeaseLockManager(lease),
            history_fetcher=fetcher,
            history_page_gate=_gate,
            render_calls=render_calls,
        )
        task = asyncio.create_task(_execute(lost_executor, _HistoryBot(_history_items(3))))
        await asyncio.wait_for(gate_started.wait(), timeout=15)
        lease._lost_event.set()
        with pytest.raises(SummaryServiceUnavailableError):
            await task

        assert manager.release_calls == 1
        assert manager.release_checks == [
            {
                "cancellation_completed": True,
                "no_live_requests": True,
                "no_live_callbacks": True,
                "host_ready": True,
            }
        ]
        assert host.state.value == "ready"

        server.enqueue(
            ToolCallResponse("fetch_recent_group_messages", {"count": 20}),
            ToolCallResponse("final_summary", {"content": "恢复后的总结"}),
        )
        recovered_executor = _make_executor(
            host,
            history_fetcher=fetcher,
            render_calls=render_calls,
        )
        result = await _execute(
            recovered_executor,
            _HistoryBot(_history_items(3)),
            request_trace_id="summary-recovered-1",
        )

    assert result.summary_text == "恢复后的总结"
    assert result.filtered_message_count == 1
    assert len(server.requests) == 3
    assert render_calls != []


async def test_real_dsh_cancellation_during_history_read_releases_task(
    tmp_path: Path,
) -> None:
    responses = (
        ToolCallResponse("fetch_recent_group_messages", {"count": 20}),
    )
    bot = _HistoryBot(_history_items(20), block=True)

    async with running_dsh(
        tmp_path,
        responses=responses,
        entry_script=MAIN_HOST_SCRIPT,
        summary_prompt="总结角色。",
        context_window=8192,
    ) as (host, server):
        executor = _make_executor(host)
        task = asyncio.create_task(_execute(executor, bot))
        await asyncio.wait_for(bot.started.wait(), timeout=15)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(bot.cancelled.wait(), timeout=10)
        assert bot.cancelled.is_set()
        assert host.state.value == "ready"
        server.enqueue(
            ToolCallResponse("fetch_recent_group_messages", {"count": 20}),
            ToolCallResponse("final_summary", {"content": "取消后恢复"}),
        )
        recovered = await _execute(
            executor,
            _HistoryBot(_history_items(3)),
            request_trace_id="summary-recovered-2",
        )
        assert recovered.summary_text == "取消后恢复"
        assert host.state.value == "ready"
