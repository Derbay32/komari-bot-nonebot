"""GroupSummaryExecutor 测试接缝替身（测试专用，不承载生产语义）。

TSK-257 起群聊总结执行器把 DSH 宿主、分布式群锁、群内角色名解析、历史能力与
平台拉取适配器、图片渲染全部改为构造函数显式注入。本模块只提供最小可复用的
替身，替代原先三份复制的假锁脚手架与私有模块全局变量改写。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from komari_bot.agent import AgentTaskError, AgentTaskResult, JsonValue
from komari_bot.plugins.group_history_summary.config_schema import (
    DynamicConfigSchema,
    LayoutParamsSchema,
)
from komari_bot.plugins.group_history_summary.history_service import (
    HistoryFetchMetadata,
    HistoryFetchResult,
    HistoryIncompleteError,
    HistoryMessage,
)
from komari_bot.plugins.group_history_summary.image_renderer import (
    SummaryImageRenderResult,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Mapping

GROUP_ID = "123"
BOT_ID = "999"


def history_message(
    seq: int,
    *,
    user_id: str = "1001",
    nickname: str = "阿明",
    content: str | None = None,
    reply_to: str | None = None,
) -> HistoryMessage:
    """构造一条确定性群历史消息。"""
    return HistoryMessage(
        user_id=user_id,
        nickname=nickname,
        content=f"消息{seq}" if content is None else content,
        timestamp=seq,
        message_seq=seq,
        message_id=f"m{seq}",
        reply_to_message_id=reply_to,
    )


def history_result(
    messages: list[HistoryMessage],
    *,
    metadata: HistoryFetchMetadata | None = None,
    requested_count: int | None = None,
) -> HistoryFetchResult:
    """构造一次完整（或指定元数据的）平台历史读取结果。"""
    count = requested_count if requested_count is not None else len(messages)
    return HistoryFetchResult(
        messages=list(messages),
        metadata=metadata
        or HistoryFetchMetadata(
            status="complete",
            requested_count=count,
            retrieved_item_count=len(messages),
            missing_count=0,
            completed_batches=1,
        ),
    )


def build_summary_config(**overrides: Any) -> DynamicConfigSchema:
    """构造一份冻结预算与历史限制已知的总结配置。"""
    defaults: dict[str, Any] = {
        "version": "1.0",
        "summary_enabled": True,
        "min_summary_count": 10,
        "max_summary_count": 200,
        "fetch_batch_size": 50,
        "summary_default_count": 30,
        "summary_planning_round_limit": 3,
        "summary_tool_scan_limit": 300,
        "history_min_coverage_ratio": 0.8,
        "layout_params": LayoutParamsSchema(),
    }
    defaults.update(overrides)
    return DynamicConfigSchema(**defaults)


class FakeSummaryLease:
    """内存租约：``run`` 直接执行操作，``close`` 记录释放。"""

    def __init__(self, manager: FakeSummaryLockManager, group_id: str) -> None:
        self._manager = manager
        self._group_id = group_id

    async def run[T](self, operation: Coroutine[Any, Any, T]) -> T:
        return await operation

    async def close(self) -> None:
        self._manager.released.append(self._group_id)
        self._manager.running.discard(self._group_id)


class FakeSummaryLockManager:
    """内存假群锁：复用既有 running/释放语义，断言不泄漏。"""

    def __init__(self) -> None:
        self.running: set[str] = set()
        self.released: list[str] = []

    async def try_acquire(
        self,
        *,
        group_id: str,
        redis_db: int,
        ttl_seconds: int,
    ) -> FakeSummaryLease | None:
        assert redis_db >= 0
        assert ttl_seconds > 0
        if group_id in self.running:
            return None
        self.running.add(group_id)
        return FakeSummaryLease(self, group_id)


class FailingSummaryLockManager:
    """分布式锁后端不可用替身（fail-closed）。"""

    async def try_acquire(self, **_kwargs: object) -> None:
        raise ConnectionError


class FakeHistoryFetcher:
    """平台历史拉取替身：返回固定消息/完整度，或抛出给定失败。"""

    def __init__(
        self,
        *,
        messages: list[HistoryMessage] | None = None,
        metadata: HistoryFetchMetadata | None = None,
        failure: BaseException | None = None,
    ) -> None:
        self.messages = list(messages or [])
        self.metadata = metadata
        self.failure = failure
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, **kwargs: Any) -> HistoryFetchResult:
        self.calls.append(dict(kwargs))
        if self.failure is not None:
            raise self.failure
        return history_result(
            self.messages,
            metadata=self.metadata,
            requested_count=cast("int", kwargs.get("count")),
        )


class IncompleteHistoryFetcher:
    """平台历史不足完整度的确定性失败替身。"""

    def __init__(self, metadata: HistoryFetchMetadata) -> None:
        self.metadata = metadata
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, **kwargs: Any) -> HistoryFetchResult:
        self.calls.append(dict(kwargs))
        raise HistoryIncompleteError(self.metadata)


class StubImageRenderer:
    """图片渲染替身：记录调用参数并返回固定分页。"""

    def __init__(
        self,
        *,
        pages: tuple[str, ...] = ("image-data",),
        truncated: bool = False,
    ) -> None:
        self.pages = pages
        self.truncated = truncated
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> SummaryImageRenderResult:
        self.calls.append(dict(kwargs))
        line_count = len(kwargs.get("body_lines") or ())
        return SummaryImageRenderResult(
            images_base64=self.pages,
            truncated=self.truncated,
            total_line_count=line_count,
            rendered_line_count=line_count,
        )


def resolve_group_name(
    *,
    group_id: str,
    user_id: str,
    fallback_nickname: str | None = None,
) -> str:
    """确定性群内角色名解析替身（保留群作用域入参）。"""
    del group_id, user_id
    return f"角色-{fallback_nickname}"


def callback_request(name: str, data: Mapping[str, object]) -> Any:
    """构造一个可信回调请求载荷（与真实宿主 request 形状一致）。"""
    return SimpleNamespace(name=name, data=data)


class ScriptedSummaryHost:
    """替身 DSH 宿主：按脚本驱动可信总结回调并返回任务结果。"""

    def __init__(
        self,
        *,
        summary_text: str = "今天讨论了测试。",
        count: int = 10,
        sequence: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        result: Mapping[str, Any] | None = None,
        error: BaseException | None = None,
        terminal_errors: bool = False,
        wait: asyncio.Event | None = None,
        started: asyncio.Event | None = None,
        cancellation_observed: asyncio.Event | None = None,
    ) -> None:
        self.summary_text = summary_text
        self.count = count
        self.sequence = sequence
        self.result = result
        self.error = error
        self.terminal_errors = terminal_errors
        self.wait = wait
        self.started = started
        self.cancellation_observed = cancellation_observed
        self.requests: list[Any] = []
        self.callbacks: list[dict[str, Any]] = []
        self.cancelled = False
        self.staged_result: dict[str, Any] | None = None

    async def execute(self, request: Any, callbacks: dict[str, Any]) -> AgentTaskResult:
        self.requests.append(request)
        self.callbacks.append(dict(callbacks))
        observed = self._observed_callbacks(callbacks)
        if self.started is not None:
            self.started.set()
        try:
            if self.wait is not None:
                await self.wait.wait()
            if self.error is not None:
                raise self.error
            try:
                if self.sequence is not None:
                    await self.sequence(observed)
                else:
                    await self._default_flow(observed)
            except Exception:
                if not self.terminal_errors:
                    raise
                raise AgentTaskError("callback_failed") from None
        except asyncio.CancelledError:
            self.cancelled = True
            if self.cancellation_observed is not None:
                self.cancellation_observed.set()
            raise
        payload = self.result
        if payload is None:
            payload = (
                self.staged_result
                if self.staged_result is not None
                else self._default_result()
            )
        return AgentTaskResult(
            task_id=request.task_id,
            kind=request.kind,
            result=cast("Mapping[str, JsonValue]", payload),
        )

    def _observed_callbacks(
        self,
        callbacks: dict[str, Any],
    ) -> dict[str, Any]:
        """记录本次任务真正暂存的最终正文（宿主回显的是暂存结果）。"""
        final_summary = callbacks.get("summary.final_summary")
        if final_summary is None:
            return dict(callbacks)

        async def _observe_final(request: Any) -> Any:
            receipt = await final_summary(request)
            if isinstance(receipt, dict) and isinstance(receipt.get("result"), dict):
                self.staged_result = cast("dict[str, Any]", receipt["result"])
            return receipt

        observed = dict(callbacks)
        observed["summary.final_summary"] = _observe_final
        return observed

    async def _default_flow(self, callbacks: dict[str, Any]) -> None:
        await callbacks["admission"](
            callback_request("admission", {"purpose": "conversation", "attempt": 1})
        )
        await callbacks["summary.fetch_recent"](
            callback_request("summary.fetch_recent", {"count": self.count})
        )
        await callbacks["summary.final_summary"](
            callback_request("summary.final_summary", {"content": self.summary_text})
        )

    def _default_result(self) -> dict[str, Any]:
        return {"summary_text": self.summary_text}
