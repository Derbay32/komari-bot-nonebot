"""群聊历史总结执行器（TSK-206 / TSK-257）。

Python 冻结预算与历史限制，执行一个 ``TaskKind.SUMMARY`` DSH 任务；模型通过
受限历史工具读取结构化数据，并通过 ``final_summary`` 提交最终正文。Python 继续
负责群锁、能力检查、准入、结果校验、渲染与调用方输出。

TSK-257：执行编排、DSH 总结任务会话驱动与单调用方文本投影（分段、时间范围与
部分覆盖提示）合并为单一可实例化深模块 ``GroupSummaryExecutor``。DSH 宿主、
分布式群锁、群内角色名解析、历史能力/拉取适配器与图片渲染全部经构造函数显式
注入；单实现透传历史提供者与半装配准入检查器已删除。全部受治理效果（前置检查、
平台历史读取、DSH 准入与历史回调、最终总结提交、图片渲染）统一按 ADR-0012 在
效果前经群聊准入顶层裁决入口同步裁决。
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol, cast

from nonebot import logger

from komari_bot.agent import (
    AgentHostError,
    AgentTaskRequest,
    AgentTaskResult,
    JsonValue,
    TaskKind,
)

from .admission_gate import (
    SummaryAdmissionDeniedError,
    effect_business_admitted,
    ensure_effect_admitted,
)
from .group_lock import GroupSummaryLockLostError, group_summary_lock_manager
from .history_service import (
    HistoryFetcher,
    HistoryFetchMetadata,
    HistoryIncompleteError,
    NameResolver,
    check_group_history_supported,
    fetch_group_history_messages,
)
from .history_tools import (
    SummaryToolResult,
    execute_recent_tool,
    execute_topic_tool,
    execute_user_tool,
)
from .image_renderer import SummaryImageRenderResult, render_summary_image_pages_base64
from .summary_candidate import SummaryCandidate, SummarySelection
from .summary_task_data import (
    FrozenSummaryTaskConfig,
    SummaryTaskConfigError,
    SummaryTaskData,
    freeze_summary_task_config,
)

if TYPE_CHECKING:
    from collections.abc import Coroutine

    from nonebot.adapters.onebot.v11 import Bot

    from komari_bot.agent import AgentCallbackRequest

    from .config_schema import DynamicConfigSchema

TASK_ID_PATTERN = re.compile(r"[A-Za-z0-9_.:-]{1,128}")

SUMMARY_TITLE = "小鞠的总结时间到！"
EMPTY_HISTORY_TEXT = "可用的文本记录太少，没法总结……"
DEFAULT_SUMMARY_TEXT = "本次聊天记录信息较少，暂无可提炼的有效总结。"

HostGetter = Callable[[], "SummaryTaskHost"]
HistoryCapabilityChecker = Callable[["Bot"], Awaitable[bool]]
ImageRenderer = Callable[..., SummaryImageRenderResult]
HistoryPageGate = Callable[[], Awaitable[None]]


class SummaryTaskHost(Protocol):
    """注入的 DSH 宿主接缝（生产实现为 ``AgentHost``）。"""

    async def execute(
        self,
        request: Any,
        callbacks: dict[str, Any],
    ) -> AgentTaskResult: ...


class SummaryLease(Protocol):
    """注入的群总结租约接缝（生产实现为 ``GroupSummaryLease``）。"""

    async def run[T](self, operation: Coroutine[Any, Any, T]) -> T: ...

    async def close(self) -> None: ...


class SummaryLockManager(Protocol):
    """注入的群总结分布式锁接缝（生产实现为 ``GroupSummaryLockManager``）。"""

    async def try_acquire(
        self,
        *,
        group_id: str,
        redis_db: int,
        ttl_seconds: int,
    ) -> SummaryLease | None: ...


class SummaryBusyError(Exception):
    """同群已有总结任务运行中。"""


class CapabilityNotSupportedError(Exception):
    """当前 OneBot 实现不支持获取群聊记录。"""


class SummaryServiceUnavailableError(RuntimeError):
    """群总结分布式锁服务暂不可用或执行中失去租约。"""


class SummaryGenerationError(RuntimeError):
    """The DSH summary task failed for a fixed, already-safe reason."""

    code = "summary_generation_failed"

    def __init__(self, code: str | None = None) -> None:
        if code is not None:
            self.code = code
        super().__init__(self.code)


class _SummaryToolArgumentError(RuntimeError):
    """Trusted internal page arguments are invalid (never model-correctable)."""

    code = "invalid_summary_tool_arguments"


@dataclass(frozen=True, slots=True)
class _SummaryGeneration:
    """A verified final tool submission plus the frozen Python selection."""

    summary_text: str
    selection: SummarySelection | None


@dataclass(slots=True)
class SummaryExecutionResult:
    """总结执行结构化的返回结果。

    ``admission_denied`` 是显式准入拒绝终态：受限时无正文、无图片、无历史
    元数据，调用方必须直接安静退出，绝不发布任何群输出。
    """

    summary_text: str
    filtered_message_count: int
    selection: SummarySelection | None
    image_base64: str
    image_pages_base64: tuple[str, ...]
    image_truncated: bool
    filter_label: str
    time_range: str
    history_fetch: HistoryFetchMetadata | None
    admission_denied: bool = False


def denied_summary_result() -> SummaryExecutionResult:
    """构造准入拒绝终态结果（无正文、无图片、无历史元数据）。"""
    return SummaryExecutionResult(
        summary_text="",
        filtered_message_count=0,
        selection=None,
        image_base64="",
        image_pages_base64=(),
        image_truncated=False,
        filter_label="无",
        time_range="无",
        history_fetch=None,
        admission_denied=True,
    )


def _summary_text_to_lines(summary_text: str) -> list[str]:
    """将总结正文转换为图片渲染行（保留既有空行折叠规则）。

    最终提交总是暂存非空 stripped 正文，因此 ``DEFAULT_SUMMARY_TEXT`` 分支只是
    防御性兜底：保留既有投影行为，避免空正文产出空白图片。
    """
    lines = [line.strip() for line in summary_text.splitlines()]
    normalized = [line for line in lines if line]
    return normalized or [DEFAULT_SUMMARY_TEXT]


def _format_time_range(start_ts: int, end_ts: int) -> str:
    """按既有本地时区格式投影历史时间范围。"""
    start_str = (
        datetime.fromtimestamp(start_ts, tz=UTC).astimezone().strftime("%m-%d %H:%M")
    )
    end_str = datetime.fromtimestamp(end_ts, tz=UTC).astimezone().strftime("%m-%d %H:%M")
    return f"{start_str} - {end_str}"


def _format_partial_history_notice(metadata: HistoryFetchMetadata | None) -> str:
    """保留允许的部分历史缺页提示。"""
    if metadata is None or metadata.status != "partial":
        return ""
    failed_batch = metadata.failed_batch or metadata.completed_batches + 1
    missing_suffix = (
        f"，约缺 {metadata.missing_count} 条记录" if metadata.missing_count > 0 else ""
    )
    return (
        f"⚠ 历史第 {failed_batch} 批读取失败{missing_suffix}；"
        f"以下基于已取回的 {metadata.retrieved_item_count} 条记录。"
    )


def _default_host_getter() -> SummaryTaskHost:
    from komari_bot.plugins.komari_agent import get_agent_host

    return get_agent_host()


def _default_name_resolver(
    *,
    group_id: str,
    user_id: str,
    fallback_nickname: str | None = None,
) -> str:
    """惰性解析群作用域角色名，避免 import 期绑定插件加载顺序耦合。"""
    from komari_bot.plugins.character_binding import get_character_name

    return get_character_name(
        group_id=group_id,
        user_id=user_id,
        fallback_nickname=fallback_nickname,
    )


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_recent_arguments(data: Mapping[str, object]) -> dict[str, object] | None:
    if not set(data) <= {"count", "include_bot_replies"}:
        return None
    count = data.get("count")
    if not _is_int(count):
        return None
    payload: dict[str, object] = {"count": count}
    if "include_bot_replies" in data:
        include = data["include_bot_replies"]
        if not isinstance(include, bool):
            return None
        payload["include_bot_replies"] = include
    return payload


def _validate_user_arguments(data: Mapping[str, object]) -> dict[str, object] | None:
    if not set(data) <= {"count", "user_id", "display_name", "scan_limit"}:
        return None
    count = data.get("count")
    if not _is_int(count):
        return None
    payload: dict[str, object] = {"count": count}
    for name in ("user_id", "display_name"):
        if name in data:
            value = data[name]
            if not isinstance(value, str):
                return None
            payload[name] = value
    if "scan_limit" in data:
        scan_limit = data["scan_limit"]
        if not _is_int(scan_limit):
            return None
        payload["scan_limit"] = scan_limit
    return payload


def _validate_topic_arguments(data: Mapping[str, object]) -> dict[str, object] | None:
    if not set(data) <= {"count", "keywords", "scan_limit"}:
        return None
    count = data.get("count")
    keywords = data.get("keywords")
    if not _is_int(count) or not isinstance(keywords, list):
        return None
    if any(not isinstance(item, str) for item in keywords):
        return None
    payload: dict[str, object] = {"count": count, "keywords": list(keywords)}
    if "scan_limit" in data:
        scan_limit = data["scan_limit"]
        if not _is_int(scan_limit):
            return None
        payload["scan_limit"] = scan_limit
    return payload


def _validate_page_arguments(data: Mapping[str, object]) -> tuple[int, int]:
    if set(data) != {"generation", "offset"}:
        raise _SummaryToolArgumentError
    generation = data.get("generation")
    offset = data.get("offset")
    if not _is_int(generation) or not _is_int(offset):
        raise _SummaryToolArgumentError
    return cast("int", generation), cast("int", offset)


def _invalid_arguments(candidate: SummaryCandidate) -> JsonValue:
    return cast(
        "JsonValue",
        {
            "error": "invalid_arguments",
            "generation": candidate.generation,
        },
    )


class _SummaryHistoryOperations:
    """任务私有历史操作：绑定受信任的 bot/群/角色名与平台拉取适配器。"""

    __slots__ = (
        "_bot",
        "_bot_self_id",
        "_config",
        "_group_id",
        "_history_fetcher",
        "_name_resolver",
    )

    def __init__(
        self,
        *,
        bot: Bot,
        group_id: str,
        bot_self_id: str,
        config: FrozenSummaryTaskConfig,
        name_resolver: NameResolver,
        history_fetcher: HistoryFetcher,
    ) -> None:
        self._bot = bot
        self._group_id = group_id
        self._bot_self_id = bot_self_id
        self._config = config
        self._name_resolver = name_resolver
        self._history_fetcher = history_fetcher

    async def fetch_recent(
        self,
        arguments: Mapping[str, object],
    ) -> SummaryToolResult:
        return await execute_recent_tool(
            bot=self._bot,
            group_id=self._group_id,
            bot_self_id=self._bot_self_id,
            batch_size=self._config.fetch_batch_size,
            min_summary_count=self._config.limits.min_count,
            max_summary_count=self._config.limits.max_count,
            history_min_coverage_ratio=self._config.history_min_coverage_ratio,
            arguments=arguments,
            name_resolver=self._name_resolver,
            history_fetcher=self._history_fetcher,
        )

    async def fetch_user(self, arguments: Mapping[str, object]) -> SummaryToolResult:
        return await execute_user_tool(
            bot=self._bot,
            group_id=self._group_id,
            bot_self_id=self._bot_self_id,
            batch_size=self._config.fetch_batch_size,
            min_summary_count=self._config.limits.min_count,
            max_summary_count=self._config.limits.max_count,
            summary_tool_scan_limit=self._config.limits.scan_limit,
            history_min_coverage_ratio=self._config.history_min_coverage_ratio,
            arguments=arguments,
            name_resolver=self._name_resolver,
            history_fetcher=self._history_fetcher,
        )

    async def fetch_topic(self, arguments: Mapping[str, object]) -> SummaryToolResult:
        return await execute_topic_tool(
            bot=self._bot,
            group_id=self._group_id,
            bot_self_id=self._bot_self_id,
            batch_size=self._config.fetch_batch_size,
            min_summary_count=self._config.limits.min_count,
            max_summary_count=self._config.limits.max_count,
            summary_tool_scan_limit=self._config.limits.scan_limit,
            history_min_coverage_ratio=self._config.history_min_coverage_ratio,
            arguments=arguments,
            name_resolver=self._name_resolver,
            history_fetcher=self._history_fetcher,
        )


class GroupSummaryExecutor:
    """一次群聊总结的完整生命周期（能力、群锁、DSH 任务、渲染与投影）。

    依赖全部经构造函数显式注入；缺省值的宿主解析保持惰性，历史能力与平台
    拉取、角色名解析与图片渲染都有可确定的生产默认，同时允许测试替换。
    """

    __slots__ = (
        "_history_capability_checker",
        "_history_fetcher",
        "_history_page_gate",
        "_host_getter",
        "_image_renderer",
        "_lock_manager",
        "_name_resolver",
    )

    def __init__(
        self,
        *,
        host_getter: HostGetter | None = None,
        lock_manager: SummaryLockManager | None = None,
        name_resolver: NameResolver | None = None,
        history_capability_checker: HistoryCapabilityChecker | None = None,
        history_fetcher: HistoryFetcher | None = None,
        image_renderer: ImageRenderer | None = None,
        history_page_gate: HistoryPageGate | None = None,
    ) -> None:
        self._host_getter = host_getter or _default_host_getter
        self._lock_manager = lock_manager or group_summary_lock_manager
        self._name_resolver = name_resolver or _default_name_resolver
        self._history_capability_checker = (
            history_capability_checker or check_group_history_supported
        )
        self._history_fetcher = history_fetcher or fetch_group_history_messages
        self._image_renderer = image_renderer or render_summary_image_pages_base64
        self._history_page_gate = history_page_gate

    async def execute(
        self,
        *,
        bot: Bot,
        group_id: str,
        bot_self_id: str,
        user_request: str,
        config: DynamicConfigSchema,
        requested_count: int | None = None,
        request_trace_id: str | None = None,
        history_capability_confirmed: bool = False,
    ) -> SummaryExecutionResult:
        """执行一次群聊总结。

        ``history_capability_confirmed`` 允许已完成能力检查的调用方（正常
        handler）复用同一结论。``request_trace_id`` 只用于普通运行日志。

        Raises:
            SummaryBusyError: 同群已有总结任务运行中
            CapabilityNotSupportedError: 当前 OneBot 实现不支持群历史 API
            HistoryIncompleteError: 群历史读取失败且完整度低于配置阈值
            SummaryServiceUnavailableError: 分布式锁服务不可用或租约丢失
            SummaryTaskConfigError: 总结预算或历史限制无法冻结
        """
        try:
            return await self._execute_locked(
                bot=bot,
                group_id=group_id,
                bot_self_id=bot_self_id,
                user_request=user_request,
                config=config,
                requested_count=requested_count,
                request_trace_id=request_trace_id,
                history_capability_confirmed=history_capability_confirmed,
            )
        except SummaryAdmissionDeniedError:
            # 准入拒绝为正常控制流：不记错误、不发正常失败通知/retry，瞬时
            # 任务终止且恢复后不复活。
            return denied_summary_result()

    async def _execute_locked(
        self,
        *,
        bot: Bot,
        group_id: str,
        bot_self_id: str,
        user_request: str,
        config: DynamicConfigSchema,
        requested_count: int | None,
        request_trace_id: str | None,
        history_capability_confirmed: bool,
    ) -> SummaryExecutionResult:
        """前置裁决目标群，取得群租约后在租约内执行完整任务。"""
        # 能力探测、分布式群锁与 DSH 任务之前先按目标群 BUSINESS 裁决一次。
        ensure_effect_admitted(group_id=group_id)
        trace_id = request_trace_id or f"group-summary-{uuid.uuid4().hex[:12]}"
        frozen = freeze_summary_task_config(config, requested_count=requested_count)
        try:
            lease = await self._lock_manager.try_acquire(
                group_id=group_id,
                redis_db=frozen.redis_db,
                ttl_seconds=frozen.lock_ttl_seconds,
            )
        except Exception as exc:
            logger.error(
                "[GroupHistorySummary] 分布式锁获取失败: error_type={}",
                type(exc).__name__,
            )
            error = SummaryServiceUnavailableError("群总结服务暂时不可用，请稍后重试")
            raise error from None

        if lease is None:
            raise SummaryBusyError("在、在看了……等、等会！")

        try:
            try:
                return await lease.run(
                    self._run_summary(
                        bot=bot,
                        group_id=group_id,
                        bot_self_id=bot_self_id,
                        user_request=user_request,
                        config=frozen,
                        history_capability_confirmed=history_capability_confirmed,
                        request_trace_id=trace_id,
                    )
                )
            except GroupSummaryLockLostError:
                error = SummaryServiceUnavailableError(
                    "群总结任务租约已失效，请稍后重试"
                )
                raise error from None
        finally:
            await lease.close()

    async def _run_summary(
        self,
        *,
        bot: Bot,
        group_id: str,
        bot_self_id: str,
        user_request: str,
        config: FrozenSummaryTaskConfig,
        history_capability_confirmed: bool,
        request_trace_id: str,
    ) -> SummaryExecutionResult:
        """在已持有群租约时执行能力检查、DSH 总结、校验与渲染。"""
        is_supported = history_capability_confirmed
        if not is_supported:
            is_supported = await self._history_capability_checker(bot)
        if not is_supported:
            logger.error(
                "[GroupHistorySummary] 当前 Onebot/Napcat 实现尚未支持获取群聊记录能力"
            )
            raise CapabilityNotSupportedError

        logger.info("[GroupHistorySummary] 开始执行总结，trace_id={}", request_trace_id)

        generation = await self._generate(
            bot=bot,
            group_id=group_id,
            bot_self_id=bot_self_id,
            user_request=user_request,
            request_trace_id=request_trace_id,
            config=config,
        )
        selection = generation.selection
        history_fetch = selection.history_fetch if selection is not None else None
        partial_notice = _format_partial_history_notice(history_fetch)

        if selection is None or not selection.messages:
            logger.info("[GroupHistorySummary] 没有可用的历史消息")
            empty_text = (
                f"{partial_notice}\n{EMPTY_HISTORY_TEXT}"
                if partial_notice
                else EMPTY_HISTORY_TEXT
            )
            return SummaryExecutionResult(
                summary_text=empty_text,
                filtered_message_count=0,
                selection=selection,
                image_base64="",
                image_pages_base64=(),
                image_truncated=False,
                filter_label="无",
                time_range="无",
                history_fetch=history_fetch,
            )

        result_summary_text = (
            f"{partial_notice}\n{generation.summary_text}"
            if partial_notice
            else generation.summary_text
        )
        body_lines = _summary_text_to_lines(result_summary_text)
        filter_label = selection.source
        time_range = _format_time_range(
            selection.messages[0].timestamp,
            selection.messages[-1].timestamp,
        )
        subtitle = f"{filter_label} {len(selection.messages)} 条 | {time_range}"
        # TSK-229：图片渲染为不可分瞬时效果；渲染前按目标群 BUSINESS 裁决，
        # 受限即抛 SummaryAdmissionDeniedError 终止本任务（正常控制流）。
        ensure_effect_admitted(group_id=group_id)
        image_render = await asyncio.to_thread(
            self._image_renderer,
            title=SUMMARY_TITLE,
            subtitle=subtitle,
            body_lines=body_lines,
            layout_params=config.layout_params,
        )
        image_pages = image_render.images_base64

        return SummaryExecutionResult(
            summary_text=result_summary_text,
            filtered_message_count=len(selection.messages),
            selection=selection,
            image_base64=image_pages[0] if image_pages else "",
            image_pages_base64=image_pages,
            image_truncated=image_render.truncated,
            filter_label=filter_label,
            time_range=time_range,
            history_fetch=history_fetch,
        )

    async def _generate(
        self,
        *,
        bot: Bot,
        group_id: str,
        bot_self_id: str,
        user_request: str,
        request_trace_id: str,
        config: FrozenSummaryTaskConfig,
    ) -> _SummaryGeneration:
        """驱动一次 ``TaskKind.SUMMARY`` 任务并校验最终提交。"""
        if TASK_ID_PATTERN.fullmatch(request_trace_id) is None:
            raise SummaryGenerationError("invalid_trace_id")

        candidate = SummaryCandidate(bot_self_id=bot_self_id)
        operations = _SummaryHistoryOperations(
            bot=bot,
            group_id=group_id,
            bot_self_id=bot_self_id,
            config=config,
            name_resolver=self._name_resolver,
            history_fetcher=self._history_fetcher,
        )
        denied = False
        incomplete: HistoryFetchMetadata | None = None

        async def _call_operations(
            operation: Awaitable[SummaryToolResult],
        ) -> SummaryToolResult:
            nonlocal incomplete
            try:
                return await operation
            except HistoryIncompleteError as exc:
                # Retain only the safe metadata, never the exception/traceback.
                incomplete = exc.metadata
                raise

        def _mark_denied() -> None:
            nonlocal denied
            denied = True

        def _admitted() -> bool:
            if not _business_allowed():
                _mark_denied()
                return False
            return True

        def _business_allowed() -> bool:
            try:
                return effect_business_admitted(group_id=group_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                return False

        async def admission(_request: AgentCallbackRequest) -> JsonValue:
            return {"allow": _admitted()}

        async def fetch_recent(request: AgentCallbackRequest) -> JsonValue:
            payload = _validate_recent_arguments(request.data)
            if payload is None:
                return _invalid_arguments(candidate)
            try:
                result = await _call_operations(operations.fetch_recent(payload))
            except SummaryAdmissionDeniedError:
                _mark_denied()
                raise
            candidate.replace_selection(result)
            return cast("JsonValue", candidate.descriptor())

        async def fetch_user(request: AgentCallbackRequest) -> JsonValue:
            payload = _validate_user_arguments(request.data)
            if payload is None:
                return _invalid_arguments(candidate)
            try:
                result = await _call_operations(operations.fetch_user(payload))
            except SummaryAdmissionDeniedError:
                _mark_denied()
                raise
            candidate.replace_selection(result)
            return cast("JsonValue", candidate.descriptor())

        async def fetch_topic(request: AgentCallbackRequest) -> JsonValue:
            payload = _validate_topic_arguments(request.data)
            if payload is None:
                return _invalid_arguments(candidate)
            try:
                result = await _call_operations(operations.fetch_topic(payload))
            except SummaryAdmissionDeniedError:
                _mark_denied()
                raise
            candidate.replace_selection(result)
            return cast("JsonValue", candidate.descriptor())

        async def history_page(request: AgentCallbackRequest) -> JsonValue:
            generation, offset = _validate_page_arguments(request.data)
            if self._history_page_gate is not None:
                await self._history_page_gate()
            if not _admitted():
                raise SummaryAdmissionDeniedError
            return cast("JsonValue", candidate.page(generation, offset))

        async def final_summary(request: AgentCallbackRequest) -> JsonValue:
            if not _admitted():
                raise SummaryAdmissionDeniedError
            receipt = candidate.submit_final(request.data)
            return cast("JsonValue", receipt.to_dict())

        task = AgentTaskRequest(
            task_id=request_trace_id,
            kind=TaskKind.SUMMARY,
            task_data=cast(
                "Mapping[str, JsonValue]",
                SummaryTaskData(
                    trace_id=request_trace_id,
                    user_request=user_request,
                    limits=config.limits,
                ).to_dict(),
            ),
            budget=config.budget.to_agent_budget(),
        )
        try:
            result: AgentTaskResult = await self._host_getter().execute(
                task,
                {
                    "admission": admission,
                    "summary.fetch_recent": fetch_recent,
                    "summary.fetch_user": fetch_user,
                    "summary.fetch_topic": fetch_topic,
                    "summary.history_page": history_page,
                    "summary.final_summary": final_summary,
                },
            )
        except asyncio.CancelledError:
            raise
        except AgentHostError as exc:
            # Admission denial is the highest-precedence normal termination;
            # a captured incomplete-history metadata turns the terminal host
            # failure back into the original domain result.
            if denied:
                raise SummaryAdmissionDeniedError from None
            metadata = incomplete
            if metadata is not None:
                raise HistoryIncompleteError(metadata) from None
            raise SummaryGenerationError(exc.code) from None

        metadata = incomplete
        if metadata is not None:
            raise HistoryIncompleteError(metadata) from None
        summary_text = candidate.verify_host_result(result.result)
        return _SummaryGeneration(
            summary_text=summary_text,
            selection=candidate.selection,
        )


async def execute_group_summary(
    *,
    bot: Bot,
    group_id: str,
    bot_self_id: str,
    user_request: str,
    config: DynamicConfigSchema,
    requested_count: int | None = None,
    request_trace_id: str | None = None,
    history_capability_confirmed: bool = False,
) -> SummaryExecutionResult:
    """无状态执行入口：按生产默认为一次请求构造执行器并执行。

    仅供尚未迁移到顶层插件导出面的调用方（``komari_debug``）与既有测试使用；
    新代码应直接持有 ``GroupSummaryExecutor`` 实例。
    """
    return await GroupSummaryExecutor().execute(
        bot=bot,
        group_id=group_id,
        bot_self_id=bot_self_id,
        user_request=user_request,
        config=config,
        requested_count=requested_count,
        request_trace_id=request_trace_id,
        history_capability_confirmed=history_capability_confirmed,
    )


__all__ = [
    "EMPTY_HISTORY_TEXT",
    "SUMMARY_TITLE",
    "CapabilityNotSupportedError",
    "GroupSummaryExecutor",
    "HistoryIncompleteError",
    "SummaryBusyError",
    "SummaryExecutionResult",
    "SummaryGenerationError",
    "SummaryLockManager",
    "SummaryServiceUnavailableError",
    "SummaryTaskConfigError",
    "denied_summary_result",
    "execute_group_summary",
]
