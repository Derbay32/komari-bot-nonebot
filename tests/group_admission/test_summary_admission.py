"""TSK-229/TSK-206/TSK-257 群历史总结逐效果准入红/绿基线。

每个用例通过真实业务 seam 驱动：``history_tools.fetch_history_window`` 的平台
读取、``GroupSummaryExecutor`` 的 DSH 准入/历史回调/最终提交/图片渲染，以及
handler 的逐条群输出。受限时下游 Fake 不得执行，准入拒绝保持正常静默控制流并
以显式 ``admission_denied`` 终态返回。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from komari_bot.agent import AgentTaskError
from komari_bot.plugins.group_history_summary.admission_gate import (
    SummaryAdmissionDeniedError,
)
from komari_bot.plugins.group_history_summary.execution_service import (
    GroupSummaryExecutor,
)
from komari_bot.plugins.group_history_summary.history_tools import fetch_history_window
from tests.group_admission.chat_admission_support import (
    ScriptedAdjudicate,
    install_scripted_adjudicate,
    result_for_state,
)
from tests.group_history_summary.summary_executor_support import (
    FakeHistoryFetcher,
    FakeSummaryLockManager,
    ScriptedSummaryHost,
    StubImageRenderer,
    build_summary_config,
    callback_request,
    history_message,
    resolve_group_name,
)

if TYPE_CHECKING:
    from komari_bot.plugins.group_history_summary.history_service import HistoryMessage

pytestmark = pytest.mark.group_admission_acceptance

GROUP_ID = "100"


class _FakeBot:
    """OneBot Fake：仅实现 ``get_group_msg_history`` 平台读取。"""

    self_id = "999"

    def __init__(self) -> None:
        self.history_reads: list[Any] = []

    async def call_api(self, api: str, **kwargs: Any) -> dict[str, Any]:
        if api == "get_group_msg_history":
            self.history_reads.append(kwargs.get("group_id"))
            return {"messages": self._history_items()}
        raise AssertionError(f"unexpected api: {api}")  # noqa: TRY003

    @staticmethod
    def _history_items() -> list[dict[str, Any]]:
        return [
            {
                "user_id": "1001",
                "time": 1,
                "message_seq": 1,
                "message_id": "m1",
                "message": [{"type": "text", "data": {"text": "hello"}}],
                "raw_message": "hello",
                "sender": {"nickname": "moe"},
            }
        ]


class _RecordingBot:
    """debug 报告投递用的记录型 OneBot Fake。"""

    self_id = "12345"

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_api(self, api: str, **kwargs: Any) -> bool:
        self.calls.append((api, dict(kwargs)))
        return True


def _message(seq: int = 1) -> HistoryMessage:
    return history_message(seq, nickname="moe", content="hello")


def _executor(
    host: ScriptedSummaryHost,
    *,
    lock_manager: Any = None,
    history_fetcher: Any = None,
    image_renderer: Any = None,
) -> GroupSummaryExecutor:
    return GroupSummaryExecutor(
        host_getter=lambda: cast("Any", host),
        lock_manager=lock_manager or FakeSummaryLockManager(),
        name_resolver=resolve_group_name,
        history_fetcher=history_fetcher or FakeHistoryFetcher(),
        image_renderer=image_renderer or StubImageRenderer(),
    )


async def _execute(
    executor: GroupSummaryExecutor,
    bot: Any,
) -> tuple[Any, Any]:
    try:
        result = await executor.execute(
            bot=cast("Any", bot),
            group_id=GROUP_ID,
            bot_self_id="999",
            user_request="总结最近消息",
            config=build_summary_config(),
            request_trace_id="summary-admission",
            history_capability_confirmed=True,
        )
    except Exception as exc:
        return None, exc
    else:
        return result, None


def _fetcher(messages: list[HistoryMessage] | None = None) -> FakeHistoryFetcher:
    return FakeHistoryFetcher(messages=messages or [_message()])


# ---------------------------------------------------------------------------
# AC-1/AC-4: 获准全链路 + 群锁释放
# ---------------------------------------------------------------------------


async def test_summary_admitted_pipeline_and_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """获准后渲染执行一次，租约释放（绿意图锁定）。"""
    scripted = ScriptedAdjudicate("admitted")
    install_scripted_adjudicate(monkeypatch, scripted)
    host = ScriptedSummaryHost(summary_text="今天的总结文字")
    renderer = StubImageRenderer(pages=("page-a",))
    lock = FakeSummaryLockManager()
    executor = _executor(
        host,
        lock_manager=lock,
        history_fetcher=_fetcher(),
        image_renderer=renderer,
    )

    result, exc = await _execute(executor, _FakeBot())

    assert exc is None
    assert result is not None
    assert result.image_base64 == "page-a"
    assert result.admission_denied is False
    assert len(renderer.calls) == 1
    assert GROUP_ID in lock.released
    assert lock.running == set()
    assert scripted.calls != []
    assert host.requests != []


# ---------------------------------------------------------------------------
# AC-1 anchor: 平台历史读取受限
# ---------------------------------------------------------------------------


async def test_history_read_restricted_blocks_platform_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """summary.history_read: 平台读取前裁决，受限时不得 get_group_msg_history。"""
    scripted = ScriptedAdjudicate("restricted")
    install_scripted_adjudicate(monkeypatch, scripted)
    bot = _FakeBot()

    with pytest.raises(SummaryAdmissionDeniedError):
        await fetch_history_window(
            bot=cast("Any", bot),
            group_id=GROUP_ID,
            count=10,
            batch_size=50,
            name_resolver=resolve_group_name,
        )

    assert bot.history_reads == []
    assert scripted.calls != []


# ---------------------------------------------------------------------------
# AC-1 anchor: 前置检查受限（能力/群锁/DSH 任务之前）
# ---------------------------------------------------------------------------


async def test_precheck_restricted_skips_lock_and_model_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """前置检查受限：不取群锁、不发模型请求、不渲染、不通知。"""
    scripted = ScriptedAdjudicate("restricted")
    install_scripted_adjudicate(monkeypatch, scripted)
    host = ScriptedSummaryHost()
    renderer = StubImageRenderer()
    lock = FakeSummaryLockManager()
    executor = _executor(
        host,
        lock_manager=lock,
        history_fetcher=_fetcher(),
        image_renderer=renderer,
    )

    result, exc = await _execute(executor, _FakeBot())

    assert exc is None
    assert result is not None
    assert result.admission_denied is True
    assert result.summary_text == ""
    assert host.requests == []
    assert lock.released == []
    assert renderer.calls == []
    assert scripted.calls != []


# ---------------------------------------------------------------------------
# AC-1 anchor: DSH 模型请求受限 = 正常静默控制流
# ---------------------------------------------------------------------------


class _ModelRequestDenyingHost(ScriptedSummaryHost):
    """Fake host：仅驱动模型请求准入回调并模拟准入终止。"""

    def __init__(self, scripted: ScriptedAdjudicate) -> None:
        self.scripted = scripted

        async def _sequence(callbacks: dict[str, Any]) -> None:
            self.scripted.set_state("restricted")
            decision = await callbacks["admission"](
                callback_request("admission", {"purpose": "conversation", "attempt": 1})
            )
            assert decision == {"allow": False}
            raise AgentTaskError("agent_error")

        super().__init__(sequence=_sequence)


async def test_model_request_admission_denied_is_normal_control_flow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """summary.dsh_model_request: 模型请求准入受限时终止且不渲染/不通知。"""
    scripted = ScriptedAdjudicate("admitted")
    install_scripted_adjudicate(monkeypatch, scripted)
    host = _ModelRequestDenyingHost(scripted)
    renderer = StubImageRenderer()
    executor = _executor(
        host,
        history_fetcher=_fetcher(),
        image_renderer=renderer,
    )

    result, exc = await _execute(executor, _FakeBot())

    assert exc is None
    assert result is not None
    assert result.admission_denied is True
    assert result.summary_text == ""
    assert result.image_base64 == ""
    assert renderer.calls == []
    assert host.requests != []
    assert scripted.calls != []


# ---------------------------------------------------------------------------
# AC-1 anchor: 图片渲染受限
# ---------------------------------------------------------------------------


async def test_image_render_restricted_blocks_render(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """summary.image_render: DSH 成功后图片渲染受限则不渲染。"""
    scripted = ScriptedAdjudicate("admitted")
    install_scripted_adjudicate(monkeypatch, scripted)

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

    host = ScriptedSummaryHost(sequence=_restrict_before_render)
    renderer = StubImageRenderer()
    executor = _executor(
        host,
        history_fetcher=_fetcher(),
        image_renderer=renderer,
    )

    result, exc = await _execute(executor, _FakeBot())

    assert exc is None
    assert result is not None
    assert result.admission_denied is True
    assert result.summary_text == ""
    assert renderer.calls == []
    assert scripted.calls != []


# ---------------------------------------------------------------------------
# AC-5: 准入拒绝不进入失败通知
# ---------------------------------------------------------------------------


async def test_summary_denial_does_not_trigger_failure_notification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC5: 准入拒绝不进入 GroupTaskFailureNotifier/总结失败通知与 retry。"""
    from komari_bot.onebot.group_failure_notify import GroupTaskFailureNotifier

    scripted = ScriptedAdjudicate("restricted")
    install_scripted_adjudicate(monkeypatch, scripted)

    async def _fail_notify(*args: Any, **kwargs: Any) -> None:
        del args, kwargs
        raise AssertionError(  # noqa: TRY003
            "准入拒绝不得进入 GroupTaskFailureNotifier/总结失败通知"
        )

    monkeypatch.setattr(GroupTaskFailureNotifier, "notify", _fail_notify)
    executor = _executor(
        ScriptedSummaryHost(),
        history_fetcher=_fetcher(),
    )

    result, ns_exc = await _execute(executor, _FakeBot())

    assert ns_exc is None, "准入拒绝是正常控制流: 不得以异常/失败通知收口"
    assert result is not None
    assert result.admission_denied is True
    assert not result.image_base64
    assert scripted.calls != []


# ---------------------------------------------------------------------------
# AC-6: debug 完整私聊诊断（SUPERUSER 运维类别）不受群限制; 群公开结果受目标群 BUSINESS
# ---------------------------------------------------------------------------


async def test_debug_public_restricted_blocks_group_keeps_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from komari_bot.plugins.komari_debug.reporting import (
        build_and_send_diagnostic_report,
    )

    scripted = ScriptedAdjudicate("restricted")
    install_scripted_adjudicate(monkeypatch, scripted)
    bot = _RecordingBot()

    await build_and_send_diagnostic_report(
        bot=cast("Any", bot),
        user_id=999,
        request_id="debug-summary-1",
        result_type="summary",
        succeeded=True,
        public_group_id=int(GROUP_ID),
    )

    group_sends = [c for c in bot.calls if c[0].startswith("send_group_")]
    assert group_sends == [], "群公开结果(public_group_id)受限时不得发送"
    assert any(c[0] == "send_private_forward_msg" for c in bot.calls), (
        "完整私聊诊断仍须投递给 SUPERUSER(运维类别不受群限制)"
    )
    assert scripted.calls != [], "debug 群公开结果前未调用 adjudicate"


# ---------------------------------------------------------------------------
# 强制补项 AC-1: handler 层 per-send 群输出门控（摘要.group_output）
# ---------------------------------------------------------------------------


class _GroupSendingBot:
    """记录型群发送 bot：仅实现 ``send(event, message)``。"""

    def __init__(self) -> None:
        self.sent: list[Any] = []

    async def send(self, event: Any, message: Any) -> None:
        del event
        self.sent.append(message)


def _build_output_result(
    *,
    image_base64: str,
    image_pages: tuple[str, ...],
    admission_denied: bool = False,
) -> Any:
    """构造一个真实 SummaryExecutionResult（供 handler 输出 seam 使用）。"""
    from komari_bot.plugins.group_history_summary.execution_service import (
        SummaryExecutionResult,
    )

    return SummaryExecutionResult(
        summary_text="今天的总结文字",
        filtered_message_count=5,
        selection=None,
        image_base64=image_base64,
        image_pages_base64=image_pages,
        image_truncated=False,
        filter_label="最近消息",
        time_range="08-01 00:00 - 08-02 00:00",
        history_fetch=None,
        admission_denied=admission_denied,
    )


async def test_handler_group_output_restricted_blocks_per_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """handler 逐条群输出门控：第一条获准发送，第二条受限即丢弃（摘要.group_output）。"""
    from komari_bot.plugins.group_history_summary.__init__ import (
        _send_group_summary_outputs,
    )

    scripted = ScriptedAdjudicate("admitted")
    # 两条图片分段：第一条获准、第二条受限 -> 只发送第一条。
    scripted.set_sequence("admitted", "restricted")
    install_scripted_adjudicate(monkeypatch, scripted)

    bot = _GroupSendingBot()
    event = SimpleNamespace(group_id=int(GROUP_ID))
    result = _build_output_result(
        image_base64="page-a",
        image_pages=("page-a", "page-b"),
    )

    await _send_group_summary_outputs(
        bot=cast("Any", bot), event=cast("Any", event), result=result
    )

    assert len(bot.sent) == 1, "per-send 门控应只放行获准的那一条分段"
    assert "page-a" in str(bot.sent[0]), "获准分段应被发送"
    assert "page-b" not in "".join(str(m) for m in bot.sent), (
        "受限分段不得发送（不复活、不退出其余获准分段）"
    )
    assert len(scripted.calls) == 2, "per-send 门控应在每条分段前各裁决一次"
    _, intent_a = scripted.calls[0]
    assert getattr(intent_a, "value", "business") == "business"


async def test_handler_group_output_skips_admission_denied_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """准入拒绝终态：受限群不发无正文消息，也不再逐页裁决。"""
    from komari_bot.plugins.group_history_summary.__init__ import (
        _send_group_summary_outputs,
    )

    scripted = ScriptedAdjudicate("admitted")
    install_scripted_adjudicate(monkeypatch, scripted)
    bot = _GroupSendingBot()
    event = SimpleNamespace(group_id=int(GROUP_ID))
    result = _build_output_result(
        image_base64="",
        image_pages=(),
        admission_denied=True,
    )

    await _send_group_summary_outputs(
        bot=cast("Any", bot), event=cast("Any", event), result=result
    )

    assert bot.sent == []
    assert scripted.calls == []


# ---------------------------------------------------------------------------
# AC-1 anchor: 正式入口消费准入拒绝终态（不是仅私有输出 seam）
# ---------------------------------------------------------------------------


class _SendRecordingBot:
    """记录 ``send`` 与 self_id 的最小 OneBot 替身。"""

    self_id = "999"

    def __init__(self) -> None:
        self.sent: list[Any] = []

    async def send(self, event: Any, message: Any) -> None:
        del event
        self.sent.append(message)


async def test_formal_summary_entry_sends_nothing_on_admission_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """正式 handler 入口消费 admission_denied 终态：零 bot.send。"""
    import komari_bot.plugins.group_history_summary as summary_module
    from komari_bot.plugins.group_history_summary.execution_service import (
        denied_summary_result,
    )

    scripted = ScriptedAdjudicate("admitted")
    install_scripted_adjudicate(monkeypatch, scripted)
    # 正式入口的初始门禁直接 import 了包级 adjudicate 符号，单独锁定为获准，
    # 使本用例真正走到执行入口而不是在门禁处空转。
    monkeypatch.setattr(
        summary_module, "adjudicate", lambda *_a, **_k: result_for_state("admitted")
    )
    monkeypatch.setattr(
        summary_module,
        "config_manager",
        SimpleNamespace(get=build_summary_config),
    )

    async def _supported(_bot: object) -> bool:
        return True

    execute_calls: list[dict[str, object]] = []

    async def _denied_execute(**kwargs: object) -> Any:
        execute_calls.append(dict(kwargs))
        return denied_summary_result()

    class _Dispatch:
        async def claim_handoff(self, route: str) -> bool:
            assert route == "summary"
            return True

    class _SummaryHit:
        status = "success"
        route = "summary"

    async def _evaluate(*_args: object, **_kwargs: object) -> tuple[object, object]:
        return _Dispatch(), _SummaryHit()

    monkeypatch.setattr(summary_module, "check_group_history_supported", _supported)
    monkeypatch.setattr(summary_module, "execute_group_summary", _denied_execute)
    monkeypatch.setattr(summary_module, "_evaluate_summary_candidate", _evaluate)
    monkeypatch.setattr(summary_module, "_stop_both_paths", lambda: None)

    bot = _SendRecordingBot()
    event = SimpleNamespace(
        group_id=int(GROUP_ID),
        user_id=42,
        message_id=1,
        get_plaintext=lambda: "总结一下",
    )

    await summary_module.handle_group_history_summary(
        cast("Any", bot), cast("Any", event), {}
    )

    assert execute_calls != [], "用例必须真的走到总结执行入口"
    assert bot.sent == [], "准入拒绝终态不得发出任何群消息"
