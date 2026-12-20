"""TSK-223 记忆对话片段后台刷盘编排器（封口、准入复查、提交与退避）。

一轮 ``run_once()`` 先按时间条件（静默 5 分钟 / 距首条 30 分钟）封口所有
活跃群，再按群串行处理已封口队列的队头：24 小时过期丢弃 → 提交前复查来源
群准入 → 动态绑定当前生效的 Hindsight 目标（``target_fingerprint``）→ 以
实时准入守卫提交 → 成功后按段身份 CAS 弹出队头。瞬时不可用按指数退避保留
队头（群内严格 FIFO 保序），永久错误（``document_conflict``、载荷非法）丢弃
该片段并继续推进，准入撤权或 ``submission_not_admitted`` 原子清空整群缓冲。

跨插件边界（ADR-0006）：只消费 ``komari_memory`` / ``komari_context`` /
``character_binding`` / ``group_admission`` 的顶层暴露面；本 module 不被其他
插件反向 import。诊断只记录安全码与群号哈希，绝不记录消息正文或凭据。
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from nonebot import logger

from komari_bot.plugins import komari_memory as komari_memory_package
from komari_bot.plugins.komari_memory import (
    HindsightRetainRequest,
    HindsightUnavailableError,
)

from .admission_gate import effect_business_admitted
from .conversation_render import (
    ConversationEntry,
    build_segment_context,
    ordered_entries,
    render_segment,
    segment_source_id,
    segment_timestamp,
    single_line,
)
from .conversation_segment_store import (
    SEGMENT_RETENTION_SECONDS,
    SEGMENT_SHUTDOWN_TIMEOUT_SECONDS,
    ConversationSegmentStore,
    SealedSegment,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Sequence
    from typing import Any

    from komari_bot.plugins.komari_memory import HindsightMemoryService

#: 后台刷盘固定扫描节奏（静默边界为主边界，扫描只作兜底）。
FLUSH_SCAN_INTERVAL_SECONDS = 15.0
#: 瞬时失败退避基数与上限（指数退避，保序保留队头）。
RETRY_BASE_SECONDS = 30.0
RETRY_MAX_SECONDS = 600.0
#: 单轮扫描每群最多推进的片段数，避免一次扫描被单群拖住。
MAX_SEGMENTS_PER_SCAN = 8
#: 非保留元数据：只标记来源类型与段规模，不含正文。
SEGMENT_SOURCE_TYPE = "chat_conversation_segment"
SEGMENT_SCHEMA_VERSION = "1"

_SubmitStatus = Literal["delivered", "dropped", "retry", "purged"]


@dataclass(frozen=True, slots=True)
class FlushDiagnostic:
    """一条安全刷盘诊断：只有错误码、群号哈希与片段标识哈希。"""

    code: str
    group_token: str
    segment_token: str = ""
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class _SubmitOutcome:
    status: _SubmitStatus
    error_code: str | None = None


def group_token(group_id: str) -> str:
    """群号脱敏标识：诊断里只允许出现哈希前缀。"""
    return hashlib.sha256(group_id.encode("utf-8")).hexdigest()[:12]


def segment_token(segment_id: str) -> str:
    """片段标识脱敏：片段标识内嵌群号，诊断只暴露其哈希前缀。"""
    return hashlib.sha256(segment_id.encode("utf-8")).hexdigest()[:12]


def segment_metadata(
    group_id: str,
    entries: Sequence[ConversationEntry],
) -> dict[str, str]:
    """片段段的必要非保留元数据（不含正文、无保留前缀）。"""
    return {
        "source_type": SEGMENT_SOURCE_TYPE,
        "schema_version": SEGMENT_SCHEMA_VERSION,
        "group_id": single_line(group_id).strip(),
        "entry_count": str(len(entries)),
    }


def build_segment_retain_request(
    segment: SealedSegment,
    *,
    group_id: str,
    target_fingerprint: str,
    role_name: str,
) -> HindsightRetainRequest:
    """按当前生效目标动态构造 v2 ``HindsightRetainRequest``。

    ``source_id`` 只由群标识与片段内有序规范事件标识派生，因此同一不可变
    已封口片段在重放或重启续推时产出完全相同的 ``document_id``。
    """
    entries = ordered_entries(segment.entries)
    return HindsightRetainRequest.create(
        target_fingerprint=target_fingerprint,
        source_id=segment_source_id(group_id, entries),
        content=render_segment(entries),
        timestamp=segment_timestamp(entries),
        metadata=segment_metadata(group_id, entries),
        context=build_segment_context(group_id, role_name=role_name),
    )


def _log_diagnostic(diagnostic: FlushDiagnostic) -> None:
    logger.warning(
        "[KomariChat] 记忆对话片段: code={} group={} segment={} error={}",
        diagnostic.code,
        diagnostic.group_token,
        diagnostic.segment_token,
        diagnostic.error_code,
    )


def _default_role_name() -> str:
    """角色昵称（``komari_context`` 顶层配置），缺失时回退占位名。"""
    from komari_bot.plugins import komari_context as komari_context_package

    try:
        config = komari_context_package.get_context_config()
    except Exception:
        return ""
    return str(getattr(config, "bot_nickname", "") or "")


def _default_memory_getter() -> HindsightMemoryService | None:
    return komari_memory_package.get_hindsight_memory()


class ConversationFlushOrchestrator:
    """按群串行提交已封口记忆对话片段的后台编排器。"""

    def __init__(
        self,
        *,
        store: ConversationSegmentStore,
        memory_getter: Callable[[], HindsightMemoryService | None] | None = None,
        admission_checker: Callable[..., bool] | None = None,
        clock: Callable[[], float] = time.time,
        role_name_getter: Callable[[], str] | None = None,
        diagnostic_sink: Callable[[FlushDiagnostic], None] | None = None,
        scan_interval_seconds: float = FLUSH_SCAN_INTERVAL_SECONDS,
    ) -> None:
        self._store = store
        self._memory_getter = memory_getter or _default_memory_getter
        self._admission_checker = admission_checker or effect_business_admitted
        self._clock = clock
        self._role_name_getter = role_name_getter or _default_role_name
        self._diagnostic_sink = diagnostic_sink or _log_diagnostic
        self._scan_interval_seconds = scan_interval_seconds
        self._wake = asyncio.Event()

    # -- 写入入口（供 TSK-224/225 复用） ------------------------------------

    async def append_group_message(
        self,
        *,
        group_id: str,
        message_id: str,
        user_id: str,
        nickname: str | None,
        body: str,
        timestamp: float,
        image_present: bool = False,
        image_description: str | None = None,
        references: Sequence[str] = (),
        reference_excerpt: str | None = None,
    ) -> bool:
        """把一条合格群成员消息并入该群活跃片段（按消息 ID 幂等）。"""
        entry = ConversationEntry(
            kind="user",
            event_key=f"user:{message_id}",
            speaker=self._frozen_member_name(
                group_id=group_id,
                user_id=user_id,
                nickname=nickname,
            ),
            body=body,
            timestamp=timestamp,
            user_id=user_id,
            message_id=message_id,
            image_present=image_present,
            image_description=image_description,
            references=tuple(references),
            reference_excerpt=reference_excerpt,
        )
        return await self._append(group_id, entry)

    async def append_assistant_reply(
        self,
        *,
        group_id: str,
        trigger_message_id: str,
        body: str,
        timestamp: float,
        role_name: str | None = None,
        references: Sequence[str] = (),
    ) -> bool:
        """把一条已送达的角色回复并入该群活跃片段（按事件键幂等）。

        ADR-0026：送达后写入改为请求内尽力执行，不再有履约链重试；事件键为
        ``reply:{group}/{触发消息}``，同一条已送达回复重复并入返回 ``False``。
        """
        entry = ConversationEntry(
            kind="role",
            event_key=f"reply:{group_id}:{trigger_message_id}",
            speaker=role_name or self._role_name() or "角色",
            body=body,
            timestamp=timestamp,
            references=tuple(references),
        )
        return await self._append(group_id, entry)

    def notify(self) -> None:
        """非阻塞唤醒后台循环（追加触及即时封口阈值时调用）。"""
        self._wake.set()

    # -- 后台循环 ----------------------------------------------------------

    async def run_forever(self) -> None:
        """固定扫描节奏 + 即时唤醒的后台刷盘循环（由插件生命周期驱动）。"""
        while True:
            self._wake.clear()
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._diagnose("scan_failed", None, error_code=type(exc).__name__)
            try:
                await asyncio.wait_for(
                    self._wake.wait(),
                    timeout=self._scan_interval_seconds,
                )
            except TimeoutError:
                continue

    async def run_once(self) -> None:
        """单轮扫描：先按时间封口，再按群串行推进队头。"""
        now = self._clock()
        for group_id in await self._store.active_groups():
            await self._store.seal_due(group_id, now=now)
        await self._flush_all(max_segments=MAX_SEGMENTS_PER_SCAN)

    async def shutdown_flush(
        self,
        timeout_seconds: float = SEGMENT_SHUTDOWN_TIMEOUT_SECONDS,
    ) -> None:
        """优雅退出：预算内强制封口并尽力刷盘，超出预算则保留 Redis 片段。"""
        try:
            async with asyncio.timeout(timeout_seconds):
                now = self._clock()
                for group_id in await self._store.active_groups():
                    await self._store.seal_due(group_id, now=now, force=True)
                await self._flush_all(max_segments=None, ignore_backoff=True)
        except TimeoutError:
            self._diagnose("shutdown_budget_exhausted", None)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._diagnose("shutdown_failed", None, error_code=type(exc).__name__)

    # -- 内部实现 ----------------------------------------------------------

    async def _append(self, group_id: str, entry: ConversationEntry) -> bool:
        try:
            # 活跃窗口的计时基准是本编排器的当前时钟；``entry.timestamp`` 是
            # 发言自身的事件时间，只用于渲染排序与请求锚点。
            outcome = await self._store.append(group_id, entry, now=self._clock())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._diagnose("append_failed", group_id, error_code=type(exc).__name__)
            if entry.kind == "role":
                # 已确认送达的角色回复属于持久承诺：故障必须上抛由承诺退避
                # 重试，不能当作「本次不入缓冲」静默丢弃。
                raise
            return False
        if outcome.sealed:
            self.notify()
        return outcome.appended

    async def _flush_all(
        self,
        *,
        max_segments: int | None,
        ignore_backoff: bool = False,
    ) -> None:
        for group_id in await self._store.sealed_groups():
            await self._flush_group(
                group_id,
                max_segments=max_segments,
                ignore_backoff=ignore_backoff,
            )

    async def _flush_group(
        self,
        group_id: str,
        *,
        max_segments: int | None,
        ignore_backoff: bool = False,
    ) -> None:
        progressed = 0
        while max_segments is None or progressed < max_segments:
            segment = await self._store.head(group_id)
            if segment is None:
                return
            if segment.payload_error is not None:
                await self._store.pop_head(group_id, segment)
                self._diagnose(
                    "payload_invalid",
                    group_id,
                    segment,
                    error_code=segment.payload_error,
                )
                progressed += 1
                continue

            now = self._clock()
            if now - segment.sealed_at >= SEGMENT_RETENTION_SECONDS:
                await self._store.pop_head(group_id, segment)
                self._diagnose("segment_expired", group_id, segment)
                progressed += 1
                continue
            if not ignore_backoff and now < segment.next_attempt_at:
                return
            if not self._admitted(group_id):
                await self._store.purge(group_id)
                self._diagnose("admission_revoked", group_id, segment)
                return

            outcome = await self._submit(group_id, segment)
            match outcome.status:
                case "delivered":
                    await self._store.pop_head(group_id, segment)
                    progressed += 1
                case "dropped":
                    await self._store.pop_head(group_id, segment)
                    self._diagnose(
                        "segment_dropped",
                        group_id,
                        segment,
                        error_code=outcome.error_code,
                    )
                    progressed += 1
                case "purged":
                    await self._store.purge(group_id)
                    self._diagnose(
                        "submission_not_admitted",
                        group_id,
                        segment,
                        error_code=outcome.error_code,
                    )
                    return
                case _:
                    await self._defer(group_id, segment, outcome.error_code)
                    return

    async def _submit(
        self,
        group_id: str,
        segment: SealedSegment,
    ) -> _SubmitOutcome:
        service = self._memory_getter()
        if service is None:
            return _SubmitOutcome("retry", "service_unavailable")
        try:
            async with service.open_session() as session:
                request = build_segment_retain_request(
                    segment,
                    group_id=group_id,
                    target_fingerprint=session.target_fingerprint,
                    role_name=self._role_name(),
                )
                await session.retain(
                    request,
                    submission_guard=lambda: self._admitted(group_id),
                )
        except asyncio.CancelledError:
            raise
        except HindsightUnavailableError as exc:
            return _classify_unavailable(exc.reason_code)
        except ValueError:
            return _SubmitOutcome("dropped", "invalid_payload")
        except Exception as exc:
            return _SubmitOutcome("retry", type(exc).__name__)
        return _SubmitOutcome("delivered")

    async def _defer(
        self,
        group_id: str,
        segment: SealedSegment,
        error_code: str | None,
    ) -> None:
        attempt_count = segment.attempt_count + 1
        delay = min(
            RETRY_BASE_SECONDS * (2 ** (attempt_count - 1)),
            RETRY_MAX_SECONDS,
        )
        await self._store.defer_head(
            group_id,
            segment,
            attempt_count=attempt_count,
            next_attempt_at=self._clock() + delay,
        )
        self._diagnose(
            "retry_scheduled",
            group_id,
            segment,
            error_code=error_code,
        )

    def _admitted(self, group_id: str) -> bool:
        try:
            return bool(self._admission_checker(group_id=group_id))
        except asyncio.CancelledError:
            raise
        except Exception:
            return False

    def _role_name(self) -> str:
        try:
            return self._role_name_getter()
        except Exception:
            return ""

    @staticmethod
    def _frozen_member_name(
        *,
        group_id: str,
        user_id: str,
        nickname: str | None,
    ) -> str:
        """入缓冲时刻固化群角色名快照，未绑定时回退群昵称。"""
        from komari_bot.plugins import character_binding as character_binding_package

        try:
            name = character_binding_package.get_character_name(
                group_id=group_id,
                user_id=user_id,
                fallback_nickname=nickname,
            )
        except Exception:
            return nickname or user_id
        return name or nickname or user_id

    def _diagnose(
        self,
        code: str,
        group_id: str | None,
        segment: SealedSegment | None = None,
        *,
        error_code: str | None = None,
    ) -> None:
        diagnostic = FlushDiagnostic(
            code=code,
            group_token=group_token(group_id) if group_id else "",
            segment_token=(
                segment_token(segment.segment_id)
                if segment is not None and segment.segment_id
                else ""
            ),
            error_code=error_code,
        )
        try:
            self._diagnostic_sink(diagnostic)
        except asyncio.CancelledError:
            raise
        except Exception:
            return


#: 后台循环在编排器未就绪或单轮异常后的安静等待间隔（秒）。
_FLUSH_WORKER_WAIT_SECONDS = 5.0


def _default_context_store_getter() -> Any | None:
    """惰性读取上下文插件持有的 store，避免模块加载期跨插件依赖。"""
    from komari_bot.plugins import komari_context as komari_context_package

    return komari_context_package.get_context_store()


def _default_orchestrator_factory(redis_client: Any) -> ConversationFlushOrchestrator:
    return ConversationFlushOrchestrator(
        store=ConversationSegmentStore(redis_client),
    )


class ConversationFlushRuntime:
    """记忆对话片段刷盘运行时的单一行生命周期拥有者。

    独占缓存的编排器实例、组件指纹（上下文 store 身份）、``closing`` 关闭
    闸门与后台 worker 任务句柄。关闭流程开始后接缝持续返回 ``None`` 且不再
    重建，直到下一次显式 ``mark_open()`` / ``start()`` 启动周期。
    """

    def __init__(
        self,
        *,
        context_store_getter: Callable[[], Any | None] | None = None,
        orchestrator_factory: (
            Callable[[Any], ConversationFlushOrchestrator] | None
        ) = None,
        sleep: Callable[[float], Awaitable[object]] | None = None,
        create_task: (
            Callable[[Coroutine[Any, Any, None]], asyncio.Task[None]] | None
        ) = None,
    ) -> None:
        self._context_store_getter = context_store_getter or _default_context_store_getter
        self._orchestrator_factory = (
            orchestrator_factory or _default_orchestrator_factory
        )
        self._sleep: Callable[[float], Awaitable[object]] = sleep or asyncio.sleep
        self._create_task: Callable[
            [Coroutine[Any, Any, None]], asyncio.Task[None]
        ] = create_task or asyncio.create_task
        self._orchestrator: ConversationFlushOrchestrator | None = None
        self._components: tuple[Any, ...] | None = None
        self._closing = False
        self._worker_task: asyncio.Task[None] | None = None

    def mark_open(self) -> None:
        """新启动周期开始：清除上一轮关闭标记，允许接缝重新构建编排器。"""
        self._closing = False

    def reset(self) -> None:
        """清空缓存状态（测试隔离与显式重置；运行中的 worker 须先 ``stop()``）。"""
        self._orchestrator = None
        self._components = None
        self._closing = False
        self._worker_task = None

    def get_orchestrator(self) -> ConversationFlushOrchestrator | None:
        """构建/复用编排器；未就绪或正在关闭时安静返回 ``None``。"""
        if self._closing:
            return None
        context_store = self._context_store_getter()
        if context_store is None:
            return None
        redis_client = getattr(context_store, "redis", None)
        if redis_client is None:
            return None
        components = (context_store,)
        if self._orchestrator is None or self._components != components:
            self._orchestrator = self._orchestrator_factory(redis_client)
            self._components = components
        return self._orchestrator

    async def _worker_loop(self) -> None:
        """固定扫描节奏的后台刷盘循环，异常单轮隔离后重试等待。"""
        while True:
            orchestrator = self.get_orchestrator()
            if orchestrator is None:
                # 上下文 Redis 未就绪或正在关闭：安静等待，不报错也不抢跑刷盘。
                await self._sleep(_FLUSH_WORKER_WAIT_SECONDS)
                continue
            try:
                await orchestrator.run_forever()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("[KomariChat] 记忆对话片段刷盘循环失败")
                await self._sleep(_FLUSH_WORKER_WAIT_SECONDS)

    async def start(self) -> None:
        """开启新周期并幂等启动单个后台刷盘任务。"""
        self.mark_open()
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = self._create_task(self._worker_loop())

    async def stop(self) -> None:
        """先停止常规循环，立即关闭接缝，再在预算内强制封口并尽力刷盘。"""
        task = self._worker_task
        self._worker_task = None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

        orchestrator = self._orchestrator
        self._orchestrator = None
        self._components = None
        self._closing = True
        if orchestrator is None:
            return
        await orchestrator.shutdown_flush(
            timeout_seconds=SEGMENT_SHUTDOWN_TIMEOUT_SECONDS
        )


_default_runtime = ConversationFlushRuntime()


def get_conversation_flush_runtime() -> ConversationFlushRuntime:
    """返回本进程唯一的刷盘运行时控制器。"""
    return _default_runtime


def get_conversation_flush_orchestrator() -> ConversationFlushOrchestrator | None:
    """进程级窄接缝：返回当前编排器，未就绪或正在关闭时返回 ``None``。"""
    return _default_runtime.get_orchestrator()


def _classify_unavailable(reason_code: str) -> _SubmitOutcome:
    """按安全失败码区分「永久丢弃」「清空整群」与「退避保留队头」。"""
    match reason_code:
        case "submission_not_admitted":
            return _SubmitOutcome("purged", reason_code)
        case "document_conflict":
            return _SubmitOutcome("dropped", reason_code)
        case _:
            return _SubmitOutcome("retry", reason_code)


__all__ = [
    "FLUSH_SCAN_INTERVAL_SECONDS",
    "MAX_SEGMENTS_PER_SCAN",
    "RETRY_BASE_SECONDS",
    "RETRY_MAX_SECONDS",
    "SEGMENT_SCHEMA_VERSION",
    "SEGMENT_SOURCE_TYPE",
    "ConversationFlushOrchestrator",
    "ConversationFlushRuntime",
    "FlushDiagnostic",
    "build_segment_retain_request",
    "get_conversation_flush_orchestrator",
    "get_conversation_flush_runtime",
    "group_token",
    "segment_metadata",
    "segment_token",
]
