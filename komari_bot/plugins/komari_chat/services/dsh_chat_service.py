"""One DSH-backed text chat generation service for chat and debug.

Identity, admission, reservation, deduplication, notification, fulfillment and
post-delivery promises stay in Python. This module prepares bounded data,
performs exactly one automatic recall, runs one DSH task, and validates the
returned business result against the private Python candidate.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, cast

from nonebot import logger

from komari_bot.agent import (
    AgentHost,
    AgentHostError,
    AgentTaskBudget,
    AgentTaskRequest,
    TaskKind,
)

from .admission_gate import effect_business_admitted
from .chat_candidate import (
    ChatCandidate,
    ChatResultMismatchError,
    ChatSubmissionReceipt,
)
from .chat_query_tools import ChatQueryTools
from .chat_recall_query import RecallQueryBudgetError, build_automatic_recall_query
from .chat_result import ReplyResult
from .chat_task_data import ChatQueryCapabilities, ChatTaskData, build_chat_task_data
from .image_downloader import ImageDownloadPolicy
from .image_failure import (
    IMAGE_INPUT_FAILED_CODE,
    IMAGE_MODEL_FAILED_CODE,
    INVALID_IMAGE_INPUT_CODE,
    ImageFailureSummary,
    ImageUnderstandingFailureError,
)
from .native_image import (
    ImageChunkAdmissionError,
    NativeImageContractError,
    NativeImageInput,
)

if TYPE_CHECKING:
    from komari_bot.agent import AgentCallbackHandler, AgentCallbackRequest, JsonValue
    from komari_bot.context.redis_store import MessageSchema
    from komari_bot.plugins.komari_memory import HindsightRecallSession

    from .native_image import ImageDownloader
    from .reply_context import ReplyContext

class ChatConfigLike(Protocol):
    """Trusted config facts read once at task start."""

    knowledge_enabled: bool
    knowledge_limit: int
    agent_max_rounds: int
    agent_max_tool_calls_per_round: int
    agent_max_total_tool_calls: int
    vision_image_download_max_count: int
    vision_image_download_max_bytes: int
    vision_image_download_total_max_bytes: int
    vision_image_download_max_pixels: int
    vision_image_download_concurrency: int
    vision_image_download_connect_timeout_seconds: float
    vision_image_download_read_timeout_seconds: float
    vision_image_download_total_timeout_seconds: float


class UserDataConfigLike(Protocol):
    """Trusted user-data cap read once at task start."""

    max_favorability_delta_per_reply: int


KnowledgeSearch = Callable[..., Awaitable[Sequence[object]]]
UidSearch = Callable[[str], Awaitable[Sequence[object]]]
FavorabilityGetter = Callable[[str], Awaitable[object]]
GroupBindingsGetter = Callable[[str], Mapping[str, str]]
HostGetter = Callable[[], AgentHost]
AvailabilityGetter = Callable[[], bool]
SearchWebCall = Callable[..., Awaitable[str]]
FetchPageCall = Callable[..., Awaitable[str]]

MAX_DSH_BUDGET_VALUE = 1_000


class DshChatError(RuntimeError):
    """Base fixed-code failure at the DSH chat boundary."""

    code = "dsh_chat_failed"

    def __init__(self, code: str | None = None) -> None:
        if code is not None:
            self.code = code
        super().__init__(self.code)


class ChatTaskBudgetError(DshChatError):
    """The configured three-value chat budget cannot be frozen."""

    code = "invalid_chat_budget"


class ChatFavorabilityReadError(DshChatError):
    """Reading the task's current favorability failed."""

    code = "favorability_read_failed"


class ImageTransportTaskError(DshChatError):
    """A malformed image descriptor or chunk contract failed the task."""

    code = INVALID_IMAGE_INPUT_CODE


class ChatSubmissionAdmissionError(DshChatError):
    """Group admission was revoked immediately before a submission effect."""

    code = "submission_admission_denied"


@dataclass(frozen=True, slots=True)
class ChatTaskBudget:
    """The three existing chat budget values frozen at task start."""

    rounds: int
    per_round: int
    total: int

    @classmethod
    def from_config(cls, config: object) -> ChatTaskBudget:
        chat_config = cast("ChatConfigLike", config)
        try:
            values = (
                chat_config.agent_max_rounds,
                chat_config.agent_max_tool_calls_per_round,
                chat_config.agent_max_total_tool_calls,
            )
        except AttributeError:
            raise ChatTaskBudgetError from None
        if not all(
            isinstance(value, int)
            and not isinstance(value, bool)
            and 1 <= value <= MAX_DSH_BUDGET_VALUE
            for value in values
        ):
            raise ChatTaskBudgetError
        return cls(rounds=values[0], per_round=values[1], total=values[2])

    def to_agent_budget(self) -> AgentTaskBudget:
        return AgentTaskBudget(
            max_rounds=self.rounds,
            max_tool_calls_per_round=self.per_round,
            max_total_tool_calls=self.total,
        )


@dataclass(frozen=True, slots=True)
class FrozenChatTaskConfig:
    """All chat configuration primitives copied before the first awaited effect."""

    budget: ChatTaskBudget
    bot_nickname: str
    knowledge_enabled: bool
    knowledge_limit: int
    max_favorability_delta: int
    capabilities: ChatQueryCapabilities
    image_policy: ImageDownloadPolicy


class DshChatService:
    """Task-scoped generation through the production shared ``AgentHost``."""

    def __init__(
        self,
        *,
        host_getter: HostGetter | None = None,
        knowledge_search: KnowledgeSearch | None = None,
        uid_search: UidSearch | None = None,
        favorability_getter: FavorabilityGetter | None = None,
        group_bindings_getter: GroupBindingsGetter | None = None,
        search_available_getter: AvailabilityGetter | None = None,
        fetch_available_getter: AvailabilityGetter | None = None,
        search_web: SearchWebCall | None = None,
        fetch_page: FetchPageCall | None = None,
        image_downloader_factory: (
            Callable[[ImageDownloadPolicy], ImageDownloader] | None
        ) = None,
    ) -> None:
        self._host_getter = host_getter or _default_host_getter
        self._knowledge_search = knowledge_search or _default_knowledge_search
        self._uid_search = uid_search or _default_uid_search
        self._favorability_getter = favorability_getter or _default_favorability
        self._group_bindings_getter = group_bindings_getter or _default_group_bindings
        self._search_available_getter = (
            search_available_getter or _default_search_available
        )
        self._fetch_available_getter = (
            fetch_available_getter or _default_fetch_available
        )
        self._search_web = search_web or _default_search_web
        self._fetch_page = fetch_page or _default_fetch_page
        self._image_downloader_factory = image_downloader_factory

    async def generate(
        self,
        *,
        message: MessageSchema,
        recent_messages: Sequence[MessageSchema],
        reply_context: ReplyContext | None,
        recall_session: HindsightRecallSession,
        request_trace_id: str,
        config: ChatConfigLike,
        bot_nickname: str,
        caller_is_superuser: bool = False,
        image_urls: Sequence[str] | None = None,
    ) -> ReplyResult:
        """Generate one text chat candidate and verify the host result."""
        del caller_is_superuser
        if not _task_id_is_valid(request_trace_id):
            raise DshChatError("invalid_trace_id") from None
        if not effect_business_admitted(group_id=message.group_id):
            return ReplyResult(content="", admission_denied=True)

        frozen = _freeze_chat_task_config(
            config,
            bot_nickname=bot_nickname,
            search_available=self._search_available_getter,
            fetch_available=self._fetch_available_getter,
        )
        recall_query = build_automatic_recall_query(
            current=message,
            recent=recent_messages,
            quote=reply_context,
        )

        # Re-evaluate admission immediately before the automatic recall effect.
        if not effect_business_admitted(group_id=message.group_id):
            return ReplyResult(content="", admission_denied=True)

        # Automatic recall is never skipped for an image-only trigger. Native
        # image preparation replaces the old TSK-203 fail-closed seam here.
        recall_response = await recall_session.recall(recall_query)

        quoted_sources = list(reply_context.image_sources) if reply_context else []
        current_sources = list(image_urls or [])
        image_input = NativeImageInput(
            quoted_sources=quoted_sources,
            current_sources=current_sources,
            policy=frozen.image_policy,
            admission_guard=lambda: effect_business_admitted(
                group_id=message.group_id
            ),
            request_trace_id=request_trace_id,
            downloader=(
                self._image_downloader_factory(frozen.image_policy)
                if self._image_downloader_factory is not None
                else None
            ),
        )
        failure_summary: ImageFailureSummary | None = None
        transport_error_code: str | None = None
        task_data: ChatTaskData | None = None
        # ADR-0012：任务开始后任何一次逐效果裁决拒绝都把终态定为准入拒绝；
        # DSH 侧只能以固定的任务/回调错误码结束，因此必须在本地记住“曾经
        # 被拒”，才能把撤销与真实技术失败分开（同 ``GroupSummaryExecutor``）。
        denied = False

        def _admitted() -> bool:
            nonlocal denied
            try:
                allow = effect_business_admitted(group_id=message.group_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                allow = False
            if not allow:
                denied = True
            return allow
        try:
            try:
                descriptors = await image_input.prepare()
            except ImageChunkAdmissionError:
                return ReplyResult(content="", admission_denied=True)
            except NativeImageContractError:
                await image_input.aclose()
                raise ImageTransportTaskError(INVALID_IMAGE_INPUT_CODE) from None
            if image_input.all_downloads_failed:
                failure_summary = image_input.failure_summary()
                descriptors = ()
            else:
                favorability = await self._load_favorability(message.user_id)
                knowledge_results, uid_knowledge_results = await self._load_knowledge(
                    message=message,
                    recent_messages=recent_messages,
                    reply_context=reply_context,
                    config=frozen,
                )
                group_bindings = self._load_group_bindings(message.group_id)
                task_data = build_chat_task_data(
                    current=message,
                    recent=recent_messages,
                    quote=reply_context,
                    memory_results=list(
                        getattr(recall_response, "results", None) or []
                    ),
                    knowledge_results=knowledge_results,
                    uid_knowledge_results=uid_knowledge_results,
                    favorability=favorability,
                    bot_nickname=frozen.bot_nickname,
                    max_favorability_delta=frozen.max_favorability_delta,
                    group_bindings=group_bindings,
                    images=descriptors,
                    capabilities=frozen.capabilities,
                )

                candidate = ChatCandidate(
                    max_favorability_delta=frozen.max_favorability_delta
                )

                trusted_trace_id = request_trace_id

                async def query_search_web(
                    query: str,
                    *,
                    request_trace_id: str | None = None,
                ) -> str:
                    del request_trace_id
                    return await self._search_web(
                        query,
                        request_trace_id=trusted_trace_id,
                    )

                async def query_fetch_page(
                    urls: list[str],
                    *,
                    request_trace_id: str | None = None,
                ) -> str:
                    del request_trace_id
                    return await self._fetch_page(
                        urls,
                        request_trace_id=trusted_trace_id,
                    )

                query_tools = ChatQueryTools(
                    group_id=message.group_id,
                    request_trace_id=request_trace_id,
                    knowledge_limit=frozen.knowledge_limit,
                    capabilities=frozen.capabilities,
                    recall_session=recall_session,
                    admission=_admitted,
                    knowledge_search=self._knowledge_search,
                    search_web=query_search_web,
                    fetch_page=query_fetch_page,
                )

                async def admission(_request: AgentCallbackRequest) -> JsonValue:
                    return {"allow": _admitted()}

                async def submit_final_response(
                    request: AgentCallbackRequest,
                ) -> JsonValue:
                    if not _admitted():
                        raise ChatSubmissionAdmissionError
                    return _receipt_payload(
                        candidate.submit_final_response(request.data)
                    )

                async def submit_favorability(
                    request: AgentCallbackRequest,
                ) -> JsonValue:
                    if not _admitted():
                        raise ChatSubmissionAdmissionError
                    return _receipt_payload(
                        candidate.submit_favorability(request.data)
                    )

                async def read_image_chunk(
                    request: AgentCallbackRequest,
                ) -> JsonValue:
                    return cast(
                        "JsonValue",
                        await cast("NativeImageInput", image_input).read_chunk(
                            request.data
                        ),
                    )

                host = self._host_getter()
                task = AgentTaskRequest(
                    task_id=request_trace_id,
                    kind=TaskKind.CHAT,
                    task_data=cast(
                        "dict[str, JsonValue]", task_data.to_dict()
                    ),
                    budget=frozen.budget.to_agent_budget(),
                )
                callbacks: dict[str, AgentCallbackHandler] = {
                    "admission": admission,
                    "chat.read_image_chunk": read_image_chunk,
                    "chat.submit_final_response": submit_final_response,
                    "chat.submit_favorability": submit_favorability,
                }
                callbacks.update(query_tools.callbacks())
                try:
                    result = await host.execute(task, callbacks)
                except AgentHostError as exc:
                    # 准入拒绝是最高优先级的正常终止：DSH 只能回报固定任务/
                    # 回调错误码，因此本地“曾被拒绝”标志优先于错误码分类。
                    if denied or exc.code == "admission_denied":
                        return ReplyResult(content="", admission_denied=True)
                    logger.debug(
                        "[KomariChat] DSH 任务失败: trace_id={} code={}",
                        request_trace_id,
                        exc.code,
                    )
                    if exc.code == IMAGE_MODEL_FAILED_CODE:
                        failure_summary = image_input.failure_summary(
                            model_failed=True
                        )
                    elif exc.code == IMAGE_INPUT_FAILED_CODE:
                        failure_summary = image_input.failure_summary(
                            processing_failed=True
                        )
                    elif exc.code == INVALID_IMAGE_INPUT_CODE:
                        transport_error_code = INVALID_IMAGE_INPUT_CODE
                    else:
                        raise
                else:
                    content, delta, reason = candidate.verify_host_result(
                        result.result
                    )
                    logger.info(
                        "[KomariChat] DSH chat generated: trace_id={} recent={} memory={} knowledge={} uid_knowledge={} images={} content_chars={}",
                        request_trace_id,
                        len(task_data.recent),
                        len(task_data.memory),
                        len(task_data.knowledge),
                        len(task_data.uid_knowledge),
                        len(descriptors),
                        len(content),
                    )
                    partial_summary = (
                        image_input.failure_summary()
                        if image_input.download_failures > 0
                        else None
                    )
                    return ReplyResult(
                        content=content,
                        favorability_delta=delta,
                        favorability_reason=reason,
                        image_failure_summary=partial_summary,
                    )
        finally:
            await image_input.aclose()
            # The safe summary and fixed code above are the only facts allowed
            # to survive. Rebind every URL-bearing local in this frame before a
            # failure can unwind through it.
            image_input = None  # type: ignore[assignment]
            image_urls = None
            reply_context = None
            quoted_sources = []
            current_sources = []
            descriptors = ()
            recall_query = ""
            task_data = None
            task = None

        if failure_summary is not None:
            raise ImageUnderstandingFailureError(failure_summary) from None
        if transport_error_code is not None:
            raise ImageTransportTaskError(transport_error_code) from None
        raise DshChatError("image_transport_incomplete") from None

    async def _load_favorability(self, user_id: str) -> object:
        try:
            return await self._favorability_getter(user_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            raise ChatFavorabilityReadError from None

    async def _load_knowledge(
        self,
        *,
        message: MessageSchema,
        recent_messages: Sequence[MessageSchema],
        reply_context: ReplyContext | None,
        config: FrozenChatTaskConfig,
    ) -> tuple[list[object], list[tuple[str, object]]]:
        knowledge_results: list[object] = []
        if bool(config.knowledge_enabled):
            try:
                knowledge_results = list(await self._knowledge_search(
                    query=message.content,
                    limit=int(config.knowledge_limit),
                    embedding_guard=lambda: effect_business_admitted(
                        group_id=message.group_id
                    ),
                    raw_query=True,
                ))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug(
                    "[KomariChat] automatic knowledge lookup failed: error_type={}",
                    type(exc).__name__,
                )

        uid_results: list[tuple[str, object]] = []
        for uid in _uid_candidates(
            current=message,
            recent_messages=recent_messages,
            reply_context=reply_context,
        ):
            try:
                hits = list(await self._uid_search(uid))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug(
                    "[KomariChat] UID knowledge lookup failed: error_type={}",
                    type(exc).__name__,
                )
                continue
            uid_results.extend((uid, hit) for hit in hits)
        return knowledge_results, uid_results

    def _load_group_bindings(self, group_id: str) -> Mapping[str, str]:
        try:
            return self._group_bindings_getter(group_id)
        except Exception as exc:
            logger.debug(
                "[KomariChat] group binding lookup failed: error_type={}",
                type(exc).__name__,
            )
            return {}


def _freeze_chat_task_config(
    config: ChatConfigLike,
    *,
    bot_nickname: str,
    search_available: AvailabilityGetter,
    fetch_available: AvailabilityGetter,
) -> FrozenChatTaskConfig:
    try:
        budget = ChatTaskBudget.from_config(config)
        knowledge_enabled = bool(config.knowledge_enabled)
        knowledge_limit = config.knowledge_limit
        image_policy = ImageDownloadPolicy.from_config(config)
    except AttributeError:
        raise ChatTaskBudgetError from None
    if not isinstance(bot_nickname, str):
        raise ChatTaskBudgetError from None
    if (
        isinstance(knowledge_limit, bool)
        or not isinstance(knowledge_limit, int)
        or knowledge_limit < 0
    ):
        raise ChatTaskBudgetError from None
    try:
        raw_cap = cast(
            "UserDataConfigLike", _user_data_config()
        ).max_favorability_delta_per_reply
    except Exception:
        raise ChatFavorabilityReadError from None
    if isinstance(raw_cap, bool) or not isinstance(raw_cap, int) or raw_cap < 0:
        raise ChatFavorabilityReadError from None
    return FrozenChatTaskConfig(
        budget=budget,
        bot_nickname=bot_nickname,
        knowledge_enabled=knowledge_enabled,
        knowledge_limit=knowledge_limit,
        max_favorability_delta=raw_cap,
        capabilities=ChatQueryCapabilities(
            knowledge=knowledge_enabled,
            search=_safe_availability(search_available),
            fetch=_safe_availability(fetch_available),
        ),
        image_policy=image_policy,
    )


def _safe_availability(getter: AvailabilityGetter) -> bool:
    try:
        return bool(getter())
    except Exception:
        return False


def _receipt_payload(receipt: ChatSubmissionReceipt) -> JsonValue:
    return cast("JsonValue", receipt.to_dict())


def _task_id_is_valid(value: str) -> bool:
    import re

    return (
        isinstance(value, str)
        and 1 <= len(value) <= 128
        and re.fullmatch(r"[A-Za-z0-9_.:-]+", value) is not None
    )


def _uid_candidates(
    *,
    current: MessageSchema,
    recent_messages: Sequence[MessageSchema],
    reply_context: ReplyContext | None,
) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()

    def add(value: str | None) -> None:
        if value and value not in seen:
            seen.add(value)
            ordered.append(value)

    for message in recent_messages:
        if message.group_id == current.group_id and not message.is_bot:
            add(message.user_id)
    if (
        reply_context is not None
        and reply_context.source_side == "user"
        and reply_context.user_id
    ):
        add(reply_context.user_id)
    add(current.user_id)
    return ordered


def _default_host_getter() -> AgentHost:
    from komari_bot.plugins import komari_agent

    return komari_agent.get_agent_host()


async def _default_knowledge_search(
    query: str,
    limit: int | None = None,
    *,
    embedding_guard: Callable[[], bool] | None = None,
    raw_query: bool = False,
) -> Sequence[object]:
    from komari_bot.plugins import komari_knowledge

    return await komari_knowledge.search_knowledge(
        query,
        limit,
        embedding_guard=embedding_guard,
        raw_query=raw_query,
    )


async def _default_uid_search(uid: str) -> Sequence[object]:
    from komari_bot.plugins import komari_knowledge

    return await komari_knowledge.search_by_keyword(uid)


async def _default_favorability(user_id: str) -> object:
    from komari_bot.plugins import user_data

    return await user_data.get_user_favorability(user_id)


def _default_group_bindings(group_id: str) -> Mapping[str, str]:
    from komari_bot.plugins import character_binding

    manager = character_binding.get_binding_manager()
    return manager.list_onebot_group_bindings(group_id=group_id)


def _user_data_config() -> object:
    from komari_bot.plugins import user_data

    return user_data.get_config()


def _default_search_available() -> bool:
    from komari_bot.plugins import komari_search

    return komari_search.is_search_available()


def _default_fetch_available() -> bool:
    from komari_bot.plugins import komari_search

    return komari_search.is_fetch_available()


async def _default_search_web(query: str, *, request_trace_id: str) -> str:
    from komari_bot.plugins import komari_search

    return await komari_search.search_web(
        query,
        request_trace_id=request_trace_id,
    )


async def _default_fetch_page(urls: list[str], *, request_trace_id: str) -> str:
    from komari_bot.plugins import komari_search

    return await komari_search.fetch_page(
        urls,
        request_trace_id=request_trace_id,
    )


__all__ = [
    "ChatFavorabilityReadError",
    "ChatResultMismatchError",
    "ChatSubmissionAdmissionError",
    "ChatTaskBudget",
    "ChatTaskBudgetError",
    "DshChatError",
    "DshChatService",
    "FrozenChatTaskConfig",
    "ImageTransportTaskError",
    "RecallQueryBudgetError",
]
