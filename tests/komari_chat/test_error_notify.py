"""聊天回复失败通知迁移的用户可观察契约。"""

from __future__ import annotations

import asyncio
from importlib import import_module
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar

import pytest

from komari_bot.decision.jev import DecisionResult
from komari_bot.onebot import (
    GroupTaskFailureNotification,
    ImageFailureDiagnostic,
    image_failure_reason_code,
)
from komari_bot.plugins.komari_chat.services.image_failure import (
    ImageFailureSummary,
)
from tests.komari_chat.handler_test_support import (
    build_handler,
    chat_result,
    scripted_dispatch,
)
from tests.komari_chat.hindsight_recall_support import FakeHindsightMemory

if TYPE_CHECKING:
    from komari_bot.context.redis_store import MessageSchema
    from komari_bot.decision.engine_protocol import DecisionEngineProtocol
    from komari_bot.plugins.komari_chat.handlers.message_handler import (
        ConversationFlushGetter,
        DshChatServiceProtocol,
        ProactiveReservationProtocol,
    )

message_handler_module = import_module(
    "komari_bot.plugins.komari_chat.handlers.message_handler"
)
shared_notify_module = import_module("komari_bot.onebot.group_failure_notify")
proactive_reservation_module = import_module(
    "komari_bot.plugins.komari_chat.services.proactive_reservation"
)
ReservationDenied = proactive_reservation_module.ReservationDenied
ReservationDeniedReason = proactive_reservation_module.ReservationDeniedReason

MessageHandler = message_handler_module.MessageHandler
ReplyFailureInfo = message_handler_module.ReplyFailureInfo

GROUP_ERROR_TEXT = "啊、啊呜……对不起，脑袋里刚才突然乱成一团了……"


class _FakeBot:
    """记录群消息与私聊投递，并可注入边界失败。"""

    self_id = "bot-1"
    type = "OneBot V11"

    def __init__(
        self,
        *,
        group_error: BaseException | None = None,
        private_error_user_ids: set[int] | None = None,
    ) -> None:
        self.group_error = group_error
        self.private_error_user_ids = private_error_user_ids or set()
        self.call_api_calls: list[dict[str, object]] = []
        self.send_private_msg_calls: list[dict[str, object]] = []

    async def call_api(self, api: str, **kwargs: object) -> dict[str, object]:
        self.call_api_calls.append({"api": api, **kwargs})
        if self.group_error is not None:
            raise self.group_error
        return {"message_id": 1}

    async def send_private_msg(
        self,
        *,
        user_id: int,
        message: str,
    ) -> None:
        self.send_private_msg_calls.append({"user_id": user_id, "message": message})
        if user_id in self.private_error_user_ids:
            msg = "模拟私聊投递失败"
            raise RuntimeError(msg)


class _FakeEvent:
    group_id = 12345
    message_id = 99999


class _FakeRedis:
    """只模拟 Redis NX 可观察语义，不暴露命令调用细节。"""

    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self._keys: set[str] = set()

    async def set(
        self,
        key: str,
        _value: str,
        *,
        nx: bool,
        ex: int,
    ) -> bool | None:
        del nx, ex
        if self.error is not None:
            raise self.error
        if key in self._keys:
            return None
        self._keys.add(key)
        return True


class _FakeRedisManager:
    def __init__(self, redis: _FakeRedis) -> None:
        self.redis = redis
        self.pushed: list[MessageSchema] = []

    async def get_buffer(self, group_id: str, limit: int = 10) -> list[MessageSchema]:
        del group_id, limit
        return []

    async def push_message(self, group_id: str, message: MessageSchema) -> None:
        del group_id
        self.pushed.append(message)


def _build_handler(
    redis: _FakeRedis | None = None,
    *,
    proactive_reservation: ProactiveReservationProtocol | None = None,
    decision_engine: DecisionEngineProtocol | None = None,
    dsh_chat: DshChatServiceProtocol | None = None,
    conversation_flush_getter: ConversationFlushGetter | None = None,
) -> MessageHandler:
    return build_handler(
        redis=_FakeRedisManager(redis or _FakeRedis()),
        hindsight_memory=FakeHindsightMemory(),
        proactive_reservation=proactive_reservation,
        decision_engine=decision_engine,
        dsh_chat=dsh_chat,
        conversation_flush_getter=conversation_flush_getter,
    )


def _failure(
    *,
    reaction_sent: bool = True,
    reason_code: str = "EmptyReplyError",
    summary: str | None = "模型返回空回复",
    image_failure_summary: ImageFailureSummary | None = None,
) -> object:
    return ReplyFailureInfo(
        stage="generate",
        error_type=reason_code,
        summary=summary,
        request_trace_id="trace-abc",
        reaction_sent=reaction_sent,
        image_failure_summary=image_failure_summary,
    )


def _image_summary() -> ImageFailureSummary:
    return ImageFailureSummary(
        mode="delegated",
        all_images_unavailable=True,
        total_images=1,
        attempted_images=1,
        failed_images=1,
        error_types=("vision_failed",),
        stages=("vision",),
    )


def _configure_runtime(
    monkeypatch: pytest.MonkeyPatch,
    *,
    enabled: bool = True,
    superusers: set[str] | None = None,
) -> SimpleNamespace:
    config = SimpleNamespace(
        error_notify_enabled=enabled,
        bot_nickname="小鞠",
        bot_aliases=[],
        chat_enabled=True,
        proactive_enabled=True,
        face_reaction_enabled=False,
        face_reaction_id=None,
        context_messages_limit=10,
        context_max_utf8_bytes=24_000,
        context_max_estimated_tokens=6_000,
    )
    monkeypatch.setattr(message_handler_module, "get_context_config", lambda: config)
    monkeypatch.setattr(message_handler_module, "get_config", lambda: config)

    async def _not_superuser(_bot: object, _event: object) -> bool:
        return False

    monkeypatch.setattr(message_handler_module, "SUPERUSER", _not_superuser)
    driver = SimpleNamespace(config=SimpleNamespace(superusers=superusers or {"10001"}))
    monkeypatch.setattr(shared_notify_module, "get_driver", lambda: driver)
    return config


def _assert_group_reply(bot: _FakeBot) -> None:
    assert bot.call_api_calls == [
        {
            "api": "send_group_msg",
            "group_id": 12345,
            "message": [
                {"type": "reply", "data": {"id": "99999"}},
                {"type": "text", "data": {"text": GROUP_ERROR_TEXT}},
            ],
        }
    ]


@pytest.mark.asyncio
async def test_report_reply_failure_uses_shared_observable_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """聊天善后保留群引用文案与 SUPERUSER 安全诊断字段。"""
    _configure_runtime(monkeypatch)
    bot = _FakeBot()
    summary = (
        "模型连接失败 client_secret=hunter2 https://secret.invalid/prompt"
        "\nprompt=不应进入诊断卡"
    )

    await _build_handler().report_reply_failure(
        bot=bot,
        event=_FakeEvent(),
        failure=_failure(summary=summary),
        reason="platform_summon",
    )

    _assert_group_reply(bot)
    assert len(bot.send_private_msg_calls) == 1
    card = str(bot.send_private_msg_calls[0]["message"])
    assert "任务:" in card
    assert "群: 12345" in card
    assert "阶段: generate" in card
    assert "原因: EmptyReplyError" in card
    assert "trace: trace-abc" in card
    assert "摘要: 模型连接失败" in card
    assert "hunter2" not in card
    assert "secret.invalid" not in card
    assert "不应进入诊断卡" not in card


@pytest.mark.asyncio
async def test_group_reply_requires_reaction_but_private_card_does_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未贴生成中表情时不发群提示，但仍上报诊断。"""
    _configure_runtime(monkeypatch)
    bot = _FakeBot()

    await _build_handler().report_reply_failure(
        bot=bot,
        event=_FakeEvent(),
        failure=_failure(reaction_sent=False),
        reason="direct_call",
    )

    assert bot.call_api_calls == []
    assert len(bot.send_private_msg_calls) == 1


@pytest.mark.asyncio
async def test_notification_switch_is_read_at_each_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """动态开关只静默私聊，不影响每次失败对应的群回执。"""
    config = _configure_runtime(monkeypatch, enabled=False)
    handler = _build_handler()
    disabled_bot = _FakeBot()

    await handler.report_reply_failure(
        bot=disabled_bot,
        event=_FakeEvent(),
        failure=_failure(reason_code="DisabledError"),
        reason="platform_summon",
    )

    _assert_group_reply(disabled_bot)
    assert disabled_bot.send_private_msg_calls == []

    config.error_notify_enabled = True
    enabled_bot = _FakeBot()
    await handler.report_reply_failure(
        bot=enabled_bot,
        event=_FakeEvent(),
        failure=_failure(reason_code="EnabledError"),
        reason="platform_summon",
    )

    _assert_group_reply(enabled_bot)
    assert len(enabled_bot.send_private_msg_calls) == 1


@pytest.mark.asyncio
async def test_config_read_failure_only_mutes_private_notification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """运行时配置读取失败时仍保留群回执，并静默私聊诊断。"""

    def _raise_config_error() -> None:
        msg = "模拟运行时配置读取失败"
        raise RuntimeError(msg)

    monkeypatch.setattr(
        message_handler_module,
        "get_context_config",
        _raise_config_error,
    )
    bot = _FakeBot()

    await _build_handler().report_reply_failure(
        bot=bot,
        event=_FakeEvent(),
        failure=_failure(),
        reason="platform_summon",
    )

    _assert_group_reply(bot)
    assert bot.send_private_msg_calls == []


@pytest.mark.asyncio
async def test_shared_cooldown_deduplicates_same_reason_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同群同原因五分钟去重，不同原因互不串扰。"""
    _configure_runtime(monkeypatch)
    handler = _build_handler()
    bot = _FakeBot()

    for reason_code in ("TimeoutError", "TimeoutError", "EmptyReplyError"):
        await handler.report_reply_failure(
            bot=bot,
            event=_FakeEvent(),
            failure=_failure(reason_code=reason_code),
            reason="platform_summon",
        )

    assert len(bot.call_api_calls) == 3
    assert len(bot.send_private_msg_calls) == 2
    cards = [str(call["message"]) for call in bot.send_private_msg_calls]
    assert "原因: TimeoutError" in cards[0]
    assert "原因: EmptyReplyError" in cards[1]


@pytest.mark.asyncio
async def test_redis_failure_keeps_private_notification_fail_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Redis 冷却不可用时仍发送 SUPERUSER 私聊。"""
    _configure_runtime(monkeypatch)
    redis_error = RuntimeError("Redis 不可用")
    bot = _FakeBot()

    await _build_handler(_FakeRedis(error=redis_error)).report_reply_failure(
        bot=bot,
        event=_FakeEvent(),
        failure=_failure(),
        reason="platform_summon",
    )

    _assert_group_reply(bot)
    assert len(bot.send_private_msg_calls) == 1


@pytest.mark.asyncio
async def test_delivery_failures_do_not_escape_or_stop_other_private_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """群投递和单个私聊失败均不制造第二次业务故障。"""
    _configure_runtime(monkeypatch, superusers={"10001", "10002"})
    bot = _FakeBot(
        group_error=RuntimeError("群投递失败"),
        private_error_user_ids={10001},
    )

    await _build_handler().report_reply_failure(
        bot=bot,
        event=_FakeEvent(),
        failure=_failure(),
        reason="platform_summon",
    )

    assert [call["user_id"] for call in bot.send_private_msg_calls] == [10001, 10002]


@pytest.mark.asyncio
async def test_cancelled_error_from_delivery_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """任务取消不被聊天善后路径吞掉。"""
    _configure_runtime(monkeypatch)
    bot = _FakeBot(group_error=asyncio.CancelledError())

    with pytest.raises(asyncio.CancelledError):
        await _build_handler().report_reply_failure(
            bot=bot,
            event=_FakeEvent(),
            failure=_failure(),
            reason="platform_summon",
        )


@pytest.mark.asyncio
async def test_image_failure_summary_reuses_shared_notifier_with_no_group_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """全部失败图片汇总：不先发独立汇总卡再发失败卡——只经共享 notifier
    提交一次 SUPERUSER 图片汇总卡，group_text=None 无群消息；reason_code
    使用稳定的图片 reason_code，stage 与 summary 不进入卡片。"""
    _configure_runtime(monkeypatch)
    bot = _FakeBot()
    summary = _image_summary()

    await _build_handler().report_reply_failure(
        bot=bot,
        event=_FakeEvent(),
        failure=_failure(
            reaction_sent=False,
            reason_code="ImageUnderstandingFailureError",
            summary="图片理解失败（mode=delegated）",
            image_failure_summary=summary,
        ),
        reason="platform_summon",
    )

    assert bot.call_api_calls == []
    assert len(bot.send_private_msg_calls) == 1
    card = str(bot.send_private_msg_calls[0]["message"])
    # TSK-196 复审：图片卡严格白名单，不含“任务”行
    assert card.splitlines() == [
        "群: 12345",
        "trace: trace-abc",
        "图片模式: delegated",
        "失败阶段: vision",
        "失败数量: 1",
        "失败类型: vision_failed",
    ]
    assert "任务:" not in card
    # 白名单：不泄漏 message_id / URL / base64 / 正文 / 视觉描述
    assert "99999" not in card
    assert "https://" not in card
    assert "base64" not in card
    assert "data:image" not in card
    assert "一只猫" not in card


@pytest.mark.asyncio
async def test_image_failure_with_reaction_sends_group_apology_and_one_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """贴过表情的图片失败：群内固定错误文本 + 一条图片汇总卡（不是两条）。"""
    _configure_runtime(monkeypatch)
    bot = _FakeBot()

    await _build_handler().report_reply_failure(
        bot=bot,
        event=_FakeEvent(),
        failure=_failure(
            reaction_sent=True,
            reason_code="ImageUnderstandingFailureError",
            summary="图片理解失败（mode=delegated）",
            image_failure_summary=_image_summary(),
        ),
        reason="platform_summon",
    )

    _assert_group_reply(bot)
    assert len(bot.send_private_msg_calls) == 1
    card = str(bot.send_private_msg_calls[0]["message"])
    assert "图片模式: delegated" in card
    assert "失败类型: vision_failed" in card
    assert "任务:" not in card
    assert "阶段: generate" not in card
    assert "原因:" not in card


@pytest.mark.asyncio
async def test_invalid_image_summary_mapping_failure_keeps_group_apology(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TSK-196 复审：图片 summary→diagnostic 映射意外失败时，不吞掉
    reaction_sent=true 的群内固定道歉；fail-closed 静默 SU 图片卡，绝不把不合法
    summary 降级为可能泄漏的 generic 私聊摘要。"""
    _configure_runtime(monkeypatch)
    bot = _FakeBot()
    invalid_summary = ImageFailureSummary(
        mode="delegated",
        all_images_unavailable=True,
        total_images=1,
        attempted_images=1,
        failed_images=1,
        error_types=("vision_failed", "https://evil.example/path"),
        stages=("vision",),
    )

    await _build_handler().report_reply_failure(
        bot=bot,
        event=_FakeEvent(),
        failure=_failure(
            reaction_sent=True,
            reason_code="ImageUnderstandingFailureError",
            summary="图片理解失败（mode=delegated）",
            image_failure_summary=invalid_summary,
        ),
        reason="platform_summon",
    )

    # 群道歉恰一次，SU 私聊 0，不抛
    _assert_group_reply(bot)
    assert bot.send_private_msg_calls == []
    # 不合法摘要绝不降级为 generic 私聊摘要（fail-closed）
    assert all(
        "图片理解失败" not in str(call["message"])
        for call in bot.send_private_msg_calls
    )


@pytest.mark.asyncio
async def test_invalid_image_summary_mapping_failure_without_reaction_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TSK-196 复审：reaction_sent=false 时映射失败群/私聊均 0，不抛。"""
    _configure_runtime(monkeypatch)
    bot = _FakeBot()
    invalid_summary = ImageFailureSummary(
        mode="delegated",
        all_images_unavailable=True,
        total_images=1,
        attempted_images=1,
        failed_images=1,
        error_types=("vision_failed", "https://evil.example/path"),
        stages=("vision",),
    )

    await _build_handler().report_reply_failure(
        bot=bot,
        event=_FakeEvent(),
        failure=_failure(
            reaction_sent=False,
            image_failure_summary=invalid_summary,
        ),
        reason="platform_summon",
    )

    assert bot.call_api_calls == []
    assert bot.send_private_msg_calls == []


@pytest.mark.asyncio
async def test_image_failure_switch_off_mutes_private_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """error_notify_enabled=false 只静默 SUPERUSER 私聊；贴过表情的群回执仍发。"""
    _configure_runtime(monkeypatch, enabled=False)
    bot = _FakeBot()

    await _build_handler().report_reply_failure(
        bot=bot,
        event=_FakeEvent(),
        failure=_failure(
            reaction_sent=True,
            image_failure_summary=_image_summary(),
        ),
        reason="platform_summon",
    )

    _assert_group_reply(bot)
    assert bot.send_private_msg_calls == []


@pytest.mark.asyncio
async def test_image_failure_cooldown_dedupes_same_group_and_reason_across_tasks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一群+同一图片 reason_code 跨任务去重；不同 reason_code 不串扰。"""
    _configure_runtime(monkeypatch)
    handler = _build_handler()
    bot = _FakeBot()
    diagnostic = _image_summary()

    for _ in range(2):
        await handler.report_reply_failure(
            bot=bot,
            event=_FakeEvent(),
            failure=_failure(
                reaction_sent=False,
                image_failure_summary=diagnostic,
            ),
            reason="platform_summon",
        )

    assert len(bot.send_private_msg_calls) == 1

    other = ImageFailureSummary(
        mode="native",
        all_images_unavailable=True,
        total_images=2,
        attempted_images=2,
        failed_images=2,
        stages=("download", "vision"),
        error_types=("image_unavailable", "vision_failed"),
    )
    await handler.report_reply_failure(
        bot=bot,
        event=_FakeEvent(),
        failure=_failure(
            reaction_sent=False,
            image_failure_summary=other,
        ),
        reason="platform_summon",
    )
    assert len(bot.send_private_msg_calls) == 2


@pytest.mark.asyncio
async def test_image_failure_redis_fail_open_keeps_private_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Redis 冷却不可用仍发送图片汇总私聊。"""
    _configure_runtime(monkeypatch)
    bot = _FakeBot()

    await _build_handler(
        _FakeRedis(error=RuntimeError("Redis 不可用"))
    ).report_reply_failure(
        bot=bot,
        event=_FakeEvent(),
        failure=_failure(
            reaction_sent=False,
            image_failure_summary=_image_summary(),
        ),
        reason="platform_summon",
    )

    assert bot.call_api_calls == []
    assert len(bot.send_private_msg_calls) == 1
    card = str(bot.send_private_msg_calls[0]["message"])
    assert "图片模式: delegated" in card


@pytest.mark.asyncio
async def test_process_message_success_with_image_failures_notifies_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """成功任务带图片失败摘要：process_message 经共享 notifier 提交一次
    group_text=None 的 SUPERUSER 汇总（debug 路径绝不真实通知）。"""
    _configure_runtime(monkeypatch)
    appended: list[dict[str, object]] = []

    class _Orchestrator:
        async def append_group_message(self, **kwargs: object) -> bool:
            appended.append(kwargs)
            return True

        async def append_assistant_reply(self, **_kwargs: object) -> bool:
            msg = "未送达的回复不得写入角色历史"
            raise AssertionError(msg)

    notifications: list[GroupTaskFailureNotification] = []

    class _RecordingNotifier:
        def __init__(self, **kwargs: object) -> None:
            del kwargs

        async def notify(
            self,
            *,
            bot: object,
            notification: GroupTaskFailureNotification,
        ) -> None:
            del bot
            notifications.append(notification)

    monkeypatch.setattr(
        message_handler_module, "GroupTaskFailureNotifier", _RecordingNotifier
    )
    monkeypatch.setattr(
        message_handler_module,
        "RedisFailureNotificationCooldown",
        lambda _redis: object(),
    )

    summary = _image_summary()

    class _StaticDshChat:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        async def generate(self, **kwargs: object) -> Any:
            self.calls.append(kwargs)
            return chat_result("回复内容", image_failure_summary=summary)

    wired = _forced_dispatch()
    service = _StaticDshChat()
    handler = _build_handler(
        decision_engine=wired.engine,
        dsh_chat=service,
        conversation_flush_getter=lambda: _Orchestrator(),
    )

    bot = _FakeBot()
    event = _ProcessEvent()
    result = await handler.process_message(
        bot=bot,
        event=event,
        decision_dispatch=wired.dispatch,
        reply_allowed=True,
    )

    assert result is not None
    # TSK-224：合格消息并入群对话缓冲（不再单条同步提交 Hindsight）。
    assert len(appended) == 1
    assert len(notifications) == 1
    notification = notifications[0]
    assert notification.group_text is None
    assert notification.task_kind == "chat_reply"
    expected_diagnostic = ImageFailureDiagnostic(
        mode="delegated",
        failed_count=1,
        stages=("vision",),
        error_types=("vision_failed",),
    )
    assert notification.reason_code == image_failure_reason_code(expected_diagnostic)
    assert notification.image_diagnostic == expected_diagnostic
    assert notification.notify_superusers is True
    assert notification.group_id == 12345
    assert notification.message_id == 99999


class _ProcessEvent:
    """process_message 所需的最小事件替身（无图片、非 @ 触发）。"""

    user_id = 10000
    group_id = 12345
    message_id = 99999
    self_id = "bot-1"
    to_me = False
    reply = None
    sender = SimpleNamespace(nickname="测试用户", card="")
    message: ClassVar[list[object]] = []

    @staticmethod
    def get_plaintext() -> str:
        return "看图"


def _forced_dispatch() -> SimpleNamespace:
    """本次分发的真实载体：强制回复、已领取一次聊天交接。"""
    result = DecisionResult(
        decision_id="decision-img",
        status="success",
        reason_code="classified",
        route="chat",
        force_reply=True,
        effective_reply="required",
        retain_recent=True,
        memory_candidate=True,
    )
    dispatch, engine = scripted_dispatch(
        result=result,
        group_id="12345",
        message_id="99999",
        user_id="10000",
        text="看图",
    )
    return SimpleNamespace(dispatch=dispatch, engine=engine)


@pytest.mark.parametrize("status", ["cooldown", "rate_limited", "duplicate"])
async def test_normal_reservation_control_flow_is_not_a_failure(
    monkeypatch: pytest.MonkeyPatch,
    status: ReservationDeniedReason,
) -> None:
    """主动回复正常控制状态不产生失败诊断。"""
    _configure_runtime(monkeypatch, enabled=True)

    class _ReservationService:
        """租约形态 fake：正常频控拒绝返回真实 ReservationDenied 对象。"""

        @staticmethod
        async def reserve(group_id: str, reservation_id: str) -> ReservationDenied:
            return ReservationDenied(
                group_id=group_id,
                reservation_id=reservation_id,
                reason=status,
            )

    class _NeverDshChat:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        async def generate(self, **kwargs: object) -> Any:
            self.calls.append(kwargs)
            msg = "频控拒绝不得进入生成"
            raise AssertionError(msg)

    result = DecisionResult(
        decision_id="decision-reserve",
        status="success",
        reason_code="classified",
        route="chat",
        force_reply=False,
        effective_reply="optional",
        retain_recent=True,
        memory_candidate=True,
    )
    dispatch, engine = scripted_dispatch(
        result=result,
        group_id="12345",
        message_id="99999",
        user_id="10000",
        text="测试消息",
    )
    service = _NeverDshChat()
    handler = _build_handler(
        proactive_reservation=_ReservationService(),
        decision_engine=engine,
        dsh_chat=service,
    )
    bot = _FakeBot()

    pending = await handler.process_message(
        bot=bot,
        event=_ProcessEvent(),
        decision_dispatch=dispatch,
        reply_allowed=True,
    )

    assert pending is None
    assert service.calls == []
    assert bot.call_api_calls == []
    assert bot.send_private_msg_calls == []
