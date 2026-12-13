"""聊天插件入口编排测试（ADR-0026 同步两态直发）。

入口只负责：门禁 → 判定载体 → 用户封禁 → 调用消息处理器 → 提供发送前
准入的 OneBot 发送窄接缝。回复履约工作流、后台恢复 worker 与共享 PG
连接池依赖已全部删除。
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import nonebot.plugin
import pytest
from nonebot.adapters.onebot.v11 import ActionFailed
from nonebot.exception import NetworkError

if TYPE_CHECKING:
    from collections.abc import Callable

    from nonebug import App


def _install_allowed_entry_dependencies(
    chat_module: Any,
    monkeypatch: pytest.MonkeyPatch,
    handler: object,
) -> SimpleNamespace:
    config = SimpleNamespace(
        chat_enabled=True,
        group_whitelist=[],
        error_notify_enabled=False,
        face_reaction_enabled=False,
        face_reaction_id="",
    )

    class _BanPlugin:
        class BanServiceUnavailableError(Exception):
            pass

        @staticmethod
        async def is_event_banned(
            _bot: object,
            _event: object,
            _scope: str,
        ) -> bool:
            return False

    monkeypatch.setattr(chat_module, "get_config", lambda: config)
    monkeypatch.setattr(chat_module, "_get_or_build_handler", lambda: handler)

    def _adjudicate_allowed(_groups: object) -> object:
        return SimpleNamespace(
            qualification=chat_module.AdmissionQualification.BUSINESS
        )

    monkeypatch.setattr(chat_module, "adjudicate", _adjudicate_allowed)
    monkeypatch.setattr(chat_module, "user_ban_plugin", _BanPlugin())
    return _install_dispatch(chat_module, monkeypatch)


class _EntryBot:
    """记录 OneBot API 调用并按顺序返回受控结果。"""

    def __init__(self, outcomes: list[object]) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict[str, object]] = []

    async def call_api(self, api: str, **kwargs: object) -> object:
        self.calls.append({"api": api, **kwargs})
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _pending_reply(
    *,
    reply: str = "测试回复",
    reply_to_message_id: str | None = None,
    request_trace_id: str = "test-trace",
    reaction_sent: bool = False,
) -> SimpleNamespace:
    return SimpleNamespace(
        reply=reply,
        reply_to_message_id=reply_to_message_id,
        message=SimpleNamespace(group_id="114514"),
        request_trace_id=request_trace_id,
        reason="platform_summon",
        reaction_sent=reaction_sent,
        decision_payload={"reply_action": "replied"},
    )


def _action_failed(message: str) -> ActionFailed:
    return ActionFailed(
        status="failed",
        retcode=100,
        data=None,
        message=message,
    )


@pytest.fixture
def chat_module(app: App, monkeypatch: pytest.MonkeyPatch) -> Any:
    del app
    original_require = nonebot.plugin.require

    def _require(plugin_name: str) -> object:
        if plugin_name in {"komari_memory", "komari_decision"}:
            return SimpleNamespace(get_plugin_manager=lambda: None)
        return original_require(plugin_name)

    monkeypatch.setattr(nonebot.plugin, "require", _require)
    decision_package_name = "komari_bot.plugins.komari_decision"
    if decision_package_name not in sys.modules:
        decision_package = types.ModuleType(decision_package_name)
        decision_package.__path__ = [  # type: ignore[attr-defined]
            str(
                Path(__file__).resolve().parents[2]
                / "komari_bot"
                / "plugins"
                / "komari_decision"
            )
        ]
        decision_package.get_decision_engine = lambda: None  # type: ignore[attr-defined]
        decision_package.get_decision_dispatch = (  # type: ignore[attr-defined]
            lambda *_args, **_kwargs: None
        )
        sys.modules[decision_package_name] = decision_package

    module_name = "komari_bot.plugins.komari_chat._entry_under_test"
    module_path = (
        Path(__file__).resolve().parents[2]
        / "komari_bot"
        / "plugins"
        / "komari_chat"
        / "__init__.py"
    )
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    if spec is None or spec.loader is None:
        msg = "无法加载聊天插件入口"
        raise RuntimeError(msg)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _install_dispatch(
    chat_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> SimpleNamespace:
    """入口共享载体替身：本文件只验证入口编排，不覆盖判定语义。"""
    dispatch = SimpleNamespace(request=SimpleNamespace(platform_summoned=False))
    monkeypatch.setattr(
        chat_module,
        "get_decision_dispatch",
        lambda *_args, **_kwargs: dispatch,
        raising=False,
    )
    return dispatch


# ── 导出面与生命周期：履约工作流与共享 PG 依赖已彻底移除 ─────────


def test_top_level_export_surface_only_exposes_debug_reply(
    chat_module: Any,
) -> None:
    """ADR-0026：插件的跨插件暴露面只剩 ``generate_debug_reply``。"""
    assert chat_module.__all__ == ["generate_debug_reply"]


def test_entry_no_longer_depends_on_reply_fulfillment_or_shared_pool(
    chat_module: Any,
) -> None:
    """入口不再持有履约工作流、运维服务或共享 ORM 连接池依赖。"""
    removed_symbols = (
        "_reply_fulfillment",
        "_reply_fulfillment_components",
        "_reply_fulfillment_ops",
        "_reply_fulfillment_ops_components",
        "_reply_fulfillment_worker_task",
        "_handler_workflow",
        "_resolve_fulfillment_components",
        "_resolve_ops_components",
        "_get_or_build_reply_fulfillment",
        "_get_recovery_senders",
        "_get_superusers",
        "_get_reply_fulfillment_config",
        "_reply_fulfillment_worker",
        "_start_reply_fulfillment_worker",
        "_stop_reply_fulfillment_worker",
        "get_reply_fulfillment_ops_service",
        "get_shared_orm_connection_pool",
        "build_reply_fulfillment_workflow",
        "build_reply_fulfillment_ops_service",
        "ReplyFulfillmentOpsConflictError",
        "ReplyFulfillmentOpsNotFoundError",
        "ReplyFulfillmentOpsValidationError",
    )
    for symbol in removed_symbols:
        assert not hasattr(chat_module, symbol), f"入口不应再保留履约符号 {symbol}"


def test_lifecycle_hooks_only_cover_conversation_flush(chat_module: Any) -> None:
    """片段刷盘钩子保留；履约后台恢复 worker 的启停钩子已删除。"""
    lifespan = chat_module.driver._lifespan
    assert chat_module._start_conversation_flush_worker in lifespan._startup_funcs
    assert chat_module._stop_conversation_flush_worker in lifespan._shutdown_funcs

    def _own(hooks: list[Any]) -> set[str]:
        return {
            str(getattr(hook, "__name__", ""))
            for hook in hooks
            if getattr(hook, "__module__", None) == chat_module.__name__
        }

    assert _own(lifespan._startup_funcs) == {"_start_conversation_flush_worker"}
    assert _own(lifespan._shutdown_funcs) == {"_stop_conversation_flush_worker"}


# ── 入口门禁 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_admission_gate_controls_group_message_processing(
    chat_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = SimpleNamespace(process=False, dispatch=None, send_reply=None)
    config = SimpleNamespace(chat_enabled=True)

    def _adjudicate_allowed(_groups: object) -> object:
        return SimpleNamespace(
            qualification=chat_module.AdmissionQualification.BUSINESS
        )

    class _BanPlugin:
        class BanServiceUnavailableError(Exception):
            pass

        @staticmethod
        async def is_event_banned(
            _bot: object,
            _event: object,
            _scope: str,
        ) -> bool:
            return False

    class _Handler:
        @staticmethod
        async def process_message(
            _bot: object,
            _event: object,
            **kwargs: object,
        ) -> None:
            calls.process = True
            calls.dispatch = kwargs.get("decision_dispatch")
            calls.send_reply = kwargs.get("send_reply")

    monkeypatch.setattr(chat_module, "get_config", lambda: config)
    monkeypatch.setattr(chat_module, "_get_or_build_handler", lambda: _Handler())
    monkeypatch.setattr(chat_module, "adjudicate", _adjudicate_allowed)
    monkeypatch.setattr(chat_module, "user_ban_plugin", _BanPlugin())
    dispatch = _install_dispatch(chat_module, monkeypatch)

    await chat_module.handle_group_message(
        cast("Any", object()),
        cast("Any", SimpleNamespace(group_id=114514)),
        {},
    )

    assert calls.process
    assert calls.dispatch is dispatch
    assert callable(calls.send_reply), "入口必须把发送窄接缝交给消息处理器"


def test_handler_rebuilds_when_decision_engine_changes(
    chat_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = SimpleNamespace(redis=object())
    memory = SimpleNamespace()
    engine_ref = SimpleNamespace(value=object())
    built_engines: list[object] = []
    built_reservations: list[object] = []

    class _Handler:
        def __init__(
            self,
            *,
            redis: object,
            hindsight_memory: object,
            decision_engine: object,
            proactive_reservation: object,
            **_kwargs: object,
        ) -> None:
            self.redis = redis
            self.hindsight_memory = hindsight_memory
            self.decision_engine = decision_engine
            self.proactive_reservation = proactive_reservation
            built_engines.append(decision_engine)
            built_reservations.append(proactive_reservation)

    monkeypatch.setattr(
        chat_module,
        "context_plugin",
        SimpleNamespace(get_context_store=lambda: redis),
    )
    monkeypatch.setattr(
        chat_module,
        "memory_plugin",
        SimpleNamespace(get_hindsight_memory=lambda: memory),
    )
    monkeypatch.setattr(
        chat_module,
        "get_decision_engine",
        lambda: engine_ref.value,
    )
    monkeypatch.setattr(chat_module, "MessageHandler", _Handler)
    monkeypatch.setattr(chat_module, "_handler", None)

    first = chat_module._get_or_build_handler()
    engine_ref.value = object()
    second = chat_module._get_or_build_handler()

    assert first is not second
    assert built_engines == [first.decision_engine, second.decision_engine]
    # 主动回复预占服务由入口从同一 Redis 客户端直接构建，不再经履约工作流
    assert len(built_reservations) == 2
    assert built_reservations[0] is not None


@pytest.mark.asyncio
async def test_handler_is_reused_for_same_runtime_components(
    chat_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一 Redis / Memory / 引擎组合只构建一次消息处理器。"""
    redis = SimpleNamespace(redis=object())
    memory = SimpleNamespace()
    engine = object()
    built: list[int] = []

    class _Handler:
        def __init__(
            self,
            *,
            redis: object,
            hindsight_memory: object,
            decision_engine: object,
            **_kwargs: object,
        ) -> None:
            built.append(1)
            self.redis = redis
            self.hindsight_memory = hindsight_memory
            self.decision_engine = decision_engine

    monkeypatch.setattr(
        chat_module,
        "context_plugin",
        SimpleNamespace(get_context_store=lambda: redis),
    )
    monkeypatch.setattr(
        chat_module,
        "memory_plugin",
        SimpleNamespace(get_hindsight_memory=lambda: memory),
    )
    monkeypatch.setattr(chat_module, "get_decision_engine", lambda: engine)
    monkeypatch.setattr(chat_module, "MessageHandler", _Handler)
    monkeypatch.setattr(chat_module, "_handler", None)

    assert chat_module._get_or_build_handler() is chat_module._get_or_build_handler()
    assert built == [1]


# ── 发送窄接缝：两态直发（真实 OneBotReplySender） ──────────────


async def _drive_entry(
    chat_module: Any,
    monkeypatch: pytest.MonkeyPatch,
    *,
    bot: object,
    pending: object,
    environment: dict[str, object] | None = None,
) -> SimpleNamespace:
    """驱动入口一次消息处理，返回接缝观测结果与失败上报记录。"""
    observed = SimpleNamespace(
        results=[],
        reported=[],
        pending=pending,
        environment=environment or {},
    )

    class _Handler:
        @staticmethod
        async def process_message(
            _bot: object,
            _event: object,
            **kwargs: object,
        ) -> object:
            send_reply = cast("Callable[[Any], Any]", kwargs["send_reply"])
            result = await send_reply(observed.pending)
            observed.results.append(result)
            if result is None or result.state != "delivered":
                return None
            return SimpleNamespace(**vars(observed.pending))

        @staticmethod
        async def report_reply_failure(**kwargs: object) -> None:
            observed.reported.append(kwargs["failure"])

    _install_allowed_entry_dependencies(chat_module, monkeypatch, _Handler())
    monkeypatch.setattr(chat_module, "logger", _LoggerStub())
    await chat_module.handle_group_message(
        cast("Any", bot),
        cast("Any", SimpleNamespace(group_id=114514, message_id=99)),
        {},
    )
    return observed


class _LoggerStub:
    def exception(self, *_args: object, **_kwargs: object) -> None:
        return None

    def debug(self, *_args: object, **_kwargs: object) -> None:
        return None

    def warning(self, *_args: object, **_kwargs: object) -> None:
        return None

    def info(self, *_args: object, **_kwargs: object) -> None:
        return None


@pytest.mark.asyncio
async def test_entry_sends_rich_reply_and_reports_delivered(
    chat_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """富文本发送成功：接缝返回已送达并携带平台消息 ID。"""
    bot = _EntryBot([{"message_id": 7788}])
    observed = await _drive_entry(
        chat_module,
        monkeypatch,
        bot=bot,
        pending=_pending_reply(reply_to_message_id="9"),
    )

    assert len(bot.calls) == 1
    assert bot.calls[0]["api"] == "send_group_msg"
    assert len(observed.results) == 1
    assert observed.results[0].state == "delivered"
    assert observed.results[0].platform_message_id == "7788"
    assert observed.reported == []


@pytest.mark.asyncio
async def test_entry_falls_back_to_plain_text_after_action_failed(
    chat_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """富文本被平台明确拒绝后降级纯文本再试一次并成功送达。"""
    bot = _EntryBot([_action_failed("富文本失败"), {"message_id": "plain-1"}])
    observed = await _drive_entry(
        chat_module,
        monkeypatch,
        bot=bot,
        pending=_pending_reply(reply_to_message_id="9"),
    )

    assert len(bot.calls) == 2
    plain = cast("list[Any]", bot.calls[1]["message"])
    assert plain[0].type == "text"
    assert observed.results[0].state == "delivered"
    assert observed.results[0].platform_message_id == "plain-1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcomes", "expected_type", "expected_calls"),
    [
        ([_action_failed("一"), _action_failed("二")], "ActionFailed", 2),
        ([TimeoutError("超时")], "TimeoutError", 1),
        ([NetworkError("OneBot V11", "网络中断")], "NetworkError", 1),
        ([RuntimeError("未知故障")], "RuntimeError", 1),
    ],
)
async def test_entry_maps_every_send_failure_to_not_delivered(
    chat_module: Any,
    monkeypatch: pytest.MonkeyPatch,
    outcomes: list[object],
    expected_type: str,
    expected_calls: int,
) -> None:
    """两次 ActionFailed / 超时 / NetworkError / 未知异常统一按发送失败翻译。"""
    bot = _EntryBot(outcomes)
    observed = await _drive_entry(
        chat_module,
        monkeypatch,
        bot=bot,
        pending=_pending_reply(reply_to_message_id="9"),
    )

    assert len(bot.calls) == expected_calls
    result = observed.results[0]
    assert result.state == "not_delivered"
    assert result.error_type == expected_type
    assert result.error_summary is not None


@pytest.mark.asyncio
async def test_entry_drops_reply_when_pre_send_admission_denied(
    chat_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """发送前群准入受限：安静丢弃，不发送、不进入失败上报。

    入口门禁获准（消息进入处理器），但发送前逐效果裁决受限：接缝返回
    ``None``，不发出任何群消息，也不把「准入受限」误报为发送失败。
    """
    import komari_bot.plugins.group_admission as admission_pkg
    from komari_bot.plugins.group_admission.contracts import (
        AdmissionQualification,
        AdmissionResult,
    )

    pending = _pending_reply(reply_to_message_id="9")
    observed = SimpleNamespace(results=[], reported=[])
    bot = _EntryBot([{"message_id": 7788}])

    class _Handler:
        @staticmethod
        async def process_message(
            _bot: object,
            _event: object,
            **kwargs: object,
        ) -> object:
            send_reply = cast("Callable[[Any], Any]", kwargs["send_reply"])
            observed.results.append(await send_reply(pending))
            return None

        @staticmethod
        async def report_reply_failure(**kwargs: object) -> None:
            observed.reported.append(kwargs["failure"])

    _install_allowed_entry_dependencies(chat_module, monkeypatch, _Handler())
    monkeypatch.setattr(
        admission_pkg,
        "adjudicate",
        lambda *_args, **_kwargs: AdmissionResult(
            qualification=AdmissionQualification.REJECTED,
            effective_revision=1,
            reason_code="policy_restricted",
        ),
    )

    await chat_module.handle_group_message(
        cast("Any", bot),
        cast("Any", SimpleNamespace(group_id=114514, message_id=99)),
        {},
    )

    assert observed.results == [None], "受限时接缝必须返回 None（安静丢弃）"
    assert bot.calls == [], "受限时不得发出群消息"
    assert observed.reported == [], "准入受限不是发送失败，不得上报失败"


@pytest.mark.asyncio
async def test_entry_does_not_send_when_handler_returns_no_reply(
    chat_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """处理器未产出回复（未触发/频控/封禁）时不进入发送。"""
    bot = _EntryBot([])
    sent: list[object] = []

    class _Handler:
        @staticmethod
        async def process_message(
            _bot: object,
            _event: object,
            **_kwargs: object,
        ) -> None:
            sent.append("processed")

    _install_allowed_entry_dependencies(chat_module, monkeypatch, _Handler())

    await chat_module.handle_group_message(
        cast("Any", bot),
        cast("Any", SimpleNamespace(group_id=114514, message_id=99)),
        {},
    )

    assert sent == ["processed"]
    assert bot.calls == []


@pytest.mark.asyncio
async def test_llm_cq_literal_is_sent_as_one_plain_text_segment(
    chat_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cq_literal = "[CQ:reply,id=1][CQ:at,qq=all][CQ:image,file=evil]"
    bot = _EntryBot([{}])
    observed = await _drive_entry(
        chat_module,
        monkeypatch,
        bot=bot,
        pending=_pending_reply(reply=cq_literal, reply_to_message_id="9"),
    )

    assert len(bot.calls) == 1
    message = cast("list[dict[str, object]]", bot.calls[0]["message"])
    assert message[0] == {"type": "reply", "data": {"id": "9"}}
    assert message[1] == {"type": "text", "data": {"text": cq_literal}}
    assert observed.results[0].state == "delivered"


@pytest.mark.asyncio
async def test_entry_reports_unexpected_orchestration_failure(
    chat_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """处理器抛出未预期异常时，入口仍走既有的 process 阶段失败善后。"""
    reported: list[Any] = []

    class _Handler:
        @staticmethod
        async def process_message(
            _bot: object,
            _event: object,
            **_kwargs: object,
        ) -> None:
            msg = "模拟未预期编排异常"
            raise RuntimeError(msg)

        @staticmethod
        async def report_reply_failure(**kwargs: object) -> None:
            reported.append(kwargs["failure"])

    _install_allowed_entry_dependencies(chat_module, monkeypatch, _Handler())
    monkeypatch.setattr(chat_module, "logger", _LoggerStub())

    await chat_module.handle_group_message(
        cast("Any", _EntryBot([])),
        cast("Any", SimpleNamespace(group_id=114514, message_id=99)),
        {},
    )

    assert len(reported) == 1
    assert reported[0].stage == "process"
    assert reported[0].error_type == "RuntimeError"
    assert reported[0].reaction_sent is False


@pytest.mark.asyncio
async def test_entry_logs_decision_payload_after_delivery(
    chat_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """送达后入口输出判定日志（payload 来自处理器返回的已送达回复）。"""
    logged: list[object] = []

    class _Handler:
        @staticmethod
        async def process_message(
            _bot: object,
            _event: object,
            **kwargs: object,
        ) -> object:
            send_reply = cast("Callable[[Any], Any]", kwargs["send_reply"])
            pending = _pending_reply(reply_to_message_id="9")
            await send_reply(pending)
            return pending

        @staticmethod
        def _log_decision(payload: object) -> None:
            logged.append(payload)

    _install_allowed_entry_dependencies(chat_module, monkeypatch, _Handler())

    await chat_module.handle_group_message(
        cast("Any", _EntryBot([{"message_id": 1}])),
        cast("Any", SimpleNamespace(group_id=114514, message_id=99)),
        {},
    )

    assert logged == [{"reply_action": "replied"}]


@pytest.mark.asyncio
async def test_entry_keeps_delivered_reply_when_decision_logging_fails(
    chat_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """已送达后的判定日志失败：只记安全诊断，绝不补发群内错误文本。

    入口只有在同步发送与三项后置动作全部成功后才拿到 ``pending_reply``；
    此后的判定日志属于送达后尽力而为的观测，失败不得回流到
    ``report_reply_failure``（那会把成功送达误报成失败并二次发群）。
    """
    from komari_bot.plugins.komari_chat.handlers.message_handler import (
        GROUP_ERROR_TEXT,
    )

    observed = SimpleNamespace(reported=[], logged=[])
    bot = _EntryBot([{"message_id": 7788}])

    class _Handler:
        @staticmethod
        async def process_message(
            _bot: object,
            _event: object,
            **kwargs: object,
        ) -> object:
            send_reply = cast("Callable[[Any], Any]", kwargs["send_reply"])
            pending = _pending_reply(reply_to_message_id="9")
            result = await send_reply(pending)
            assert result is not None and result.state == "delivered"
            return pending

        @staticmethod
        def _log_decision(payload: object) -> None:
            observed.logged.append(payload)
            msg = "模拟判定日志写入失败"
            raise RuntimeError(msg)

        @staticmethod
        async def report_reply_failure(**kwargs: object) -> None:
            observed.reported.append(kwargs["failure"])

    _install_allowed_entry_dependencies(chat_module, monkeypatch, _Handler())
    monkeypatch.setattr(chat_module, "logger", _LoggerStub())

    await chat_module.handle_group_message(
        cast("Any", bot),
        cast("Any", SimpleNamespace(group_id=114514, message_id=99)),
        {},
    )

    assert observed.logged == [{"reply_action": "replied"}]
    assert observed.reported == [], "已送达后的日志失败不得上报回复失败"
    assert len(bot.calls) == 1, "已送达回复不得因日志失败被再次发送"
    sent_texts = [
        cast("dict[str, Any]", segment)["data"]["text"]
        for call in bot.calls
        for segment in cast("list[dict[str, Any]]", call["message"])
        if cast("dict[str, Any]", segment)["type"] == "text"
    ]
    assert GROUP_ERROR_TEXT not in sent_texts


# ── 片段刷盘生命周期（保留） ──────────────────────────────────


class _FakeAsyncio:
    """受控的 asyncio 命名空间：记录 create_task、门控 sleep。

    monkeypatch 到 ``chat_module.asyncio`` 只替换被测模块的引用，
    不触碰全局 asyncio 模块，避免干扰 pytest-asyncio 的事件循环。
    每次 sleep 挂起在一个独立 Event 上，由测试逐个放行或直接取消任务。
    """

    CancelledError = asyncio.CancelledError

    def __init__(self) -> None:
        self.sleep_calls: list[float] = []
        self.created_tasks: list[asyncio.Task[None]] = []
        self._sleep_gates: list[asyncio.Event] = []

    async def sleep(self, seconds: float) -> None:
        """记录请求的等待间隔并挂起，直到测试放行或任务被取消。"""
        self.sleep_calls.append(seconds)
        gate = asyncio.Event()
        self._sleep_gates.append(gate)
        await gate.wait()

    def release_next_sleep(self) -> None:
        """放行当前挂起的那一拍 sleep（worker 串行，同一时刻至多一拍）。"""
        self._sleep_gates[-1].set()

    def create_task(self, coro: Any) -> asyncio.Task[None]:
        task = asyncio.create_task(coro)
        self.created_tasks.append(task)
        return task


async def _wait_for(
    predicate: Callable[[], bool],
    max_wait: float = 5.0,
) -> None:
    """轮询等待条件成立，避免依赖真实 wall-clock 长等待。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_wait
    while not predicate():
        if loop.time() > deadline:
            msg = "等待 worker 节拍超时"
            raise AssertionError(msg)
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_conversation_flush_loop_starts_and_flushes_on_shutdown(
    chat_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TSK-223：生命周期并列启动片段刷盘循环，关闭时先停循环再预算内刷盘。"""
    lifespan = chat_module.driver._lifespan
    assert chat_module._start_conversation_flush_worker in lifespan._startup_funcs
    assert chat_module._stop_conversation_flush_worker in lifespan._shutdown_funcs

    fake_asyncio = _FakeAsyncio()
    monkeypatch.setattr(chat_module, "asyncio", fake_asyncio)
    started: list[int] = []
    flushed: list[float] = []

    class _Orchestrator:
        async def run_forever(self) -> None:
            started.append(1)
            await asyncio.Event().wait()

        async def shutdown_flush(self, timeout_seconds: float = 5.0) -> None:
            flushed.append(timeout_seconds)

    orchestrator = _Orchestrator()
    monkeypatch.setattr(
        chat_module,
        "get_conversation_flush_orchestrator",
        lambda: orchestrator,
    )

    state = chat_module._conversation_flush_state
    await chat_module._start_conversation_flush_worker()
    task = state.worker_task
    assert task is not None
    await _wait_for(lambda: started == [1])
    assert not task.done()

    await chat_module._start_conversation_flush_worker()
    assert len(fake_asyncio.created_tasks) == 1

    state.orchestrator = orchestrator
    chat_module.conversation_runtime.set_conversation_flush_orchestrator(orchestrator)
    await chat_module._stop_conversation_flush_worker()

    assert state.worker_task is None
    assert state.orchestrator is None
    assert chat_module.conversation_runtime.get_conversation_flush_orchestrator() is None
    assert flushed == [5.0]
    assert task.cancelled()


@pytest.mark.asyncio
async def test_conversation_flush_loop_waits_quietly_without_context_store(
    chat_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """上下文 Redis 未就绪时安静跳过，不构建编排器也不报错。"""
    fake_asyncio = _FakeAsyncio()
    monkeypatch.setattr(chat_module, "asyncio", fake_asyncio)
    state = chat_module._conversation_flush_state
    state.orchestrator = None
    state.components = None
    errors_logged: list[int] = []
    monkeypatch.setattr(
        chat_module,
        "logger",
        SimpleNamespace(exception=lambda *_args, **_kwargs: errors_logged.append(1)),
    )

    class _Store:
        @staticmethod
        def get_context_store() -> object | None:
            return None

    monkeypatch.setattr(chat_module, "context_plugin", _Store())

    assert chat_module.get_conversation_flush_orchestrator() is None

    await chat_module._start_conversation_flush_worker()
    await _wait_for(lambda: len(fake_asyncio.sleep_calls) == 1)
    assert fake_asyncio.sleep_calls == [5]
    assert errors_logged == []

    await chat_module._stop_conversation_flush_worker()
    assert fake_asyncio.sleep_calls == [5]


@pytest.mark.asyncio
async def test_conversation_flush_seam_stays_closed_after_shutdown(
    chat_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """关闭流程开始后接缝持续返回 None，只在下一个启动周期才能重建。"""

    class _Redis:
        async def execute_command(self, *_args: object) -> object:
            return []

    class _Store:
        redis = _Redis()

    monkeypatch.setattr(
        chat_module,
        "context_plugin",
        SimpleNamespace(get_context_store=lambda: _Store()),
    )
    state = chat_module._conversation_flush_state
    state.orchestrator = None
    state.components = None
    chat_module.conversation_runtime.mark_conversation_flush_open()

    orchestrator = chat_module.get_conversation_flush_orchestrator()
    assert orchestrator is not None
    assert (
        chat_module.conversation_runtime.get_conversation_flush_orchestrator()
        is orchestrator
    )

    await chat_module._stop_conversation_flush_worker()

    assert chat_module.get_conversation_flush_orchestrator() is None, (
        "关闭竞态中的本次后置写入必须拿到 None 并安静跳过，而不是写入已收束实例"
    )
    assert chat_module.conversation_runtime.get_conversation_flush_orchestrator() is None
    assert state.orchestrator is None

    chat_module.conversation_runtime.mark_conversation_flush_open()
    rebuilt = chat_module.get_conversation_flush_orchestrator()
    assert rebuilt is not None
    assert rebuilt is not orchestrator
    await chat_module._stop_conversation_flush_worker()
