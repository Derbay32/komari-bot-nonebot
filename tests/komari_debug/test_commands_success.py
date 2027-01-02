""".debug 命令成功与失败路径测试。

覆盖：
- favor get 成功（显示好感度信息）
- favor set 成功（显示 before/after/stage）
- favor get/set 异常失败消息
- bind set 成功输出
- bind del 成功/不存在输出
- bind list 有绑定/无绑定
- bind 异常失败消息
- reply 成功流程（生成报告，不发送普通聊天）
- reply 额外参数（多于需要的参数）
- reply 空测试文本
- reply 错误后发送诊断报告
- summary 成功流程（先发图片再发诊断）
- summary CapabilityNotSupportedError
- summary 空总结要求
- 严格多余参数检查
"""

from __future__ import annotations

import sys
from importlib import import_module
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from nonebot.adapters.onebot.v11 import (
    Adapter,
    Bot,
    GroupMessageEvent,
    Message,
    PrivateMessageEvent,
)
from nonebot.adapters.onebot.v11.event import Sender

from komari_bot.onebot.onebot_messages import plain_text_message

if TYPE_CHECKING:
    from nonebug import App


# ─── helpers ──────────────────────────────────────────────────


def _create_onebot_bot(ctx: Any) -> Bot:
    adapter = ctx.create_adapter(base=Adapter)
    return cast("Bot", ctx.create_bot(base=Bot, adapter=adapter, self_id="669293859"))


def _build_private_event(
    plain_text: str,
    *,
    user_id: int = 42,
) -> PrivateMessageEvent:
    message = Message(plain_text)
    return PrivateMessageEvent.model_construct(
        time=1,
        self_id=669293859,
        post_type="message",
        sub_type="friend",
        user_id=user_id,
        message_type="private",
        message_id=1,
        message=message,
        original_message=message,
        raw_message=plain_text,
        font=14,
        sender=Sender.model_construct(user_id=user_id, nickname="tester", card=""),
        to_me=True,
        reply=None,
    )


def _build_group_event(
    plain_text: str,
    *,
    user_id: int = 42,
    group_id: int = 12345,
) -> GroupMessageEvent:
    message = Message(plain_text)
    return GroupMessageEvent.model_construct(
        time=1,
        self_id=669293859,
        post_type="message",
        sub_type="normal",
        user_id=user_id,
        message_type="group",
        message_id=1,
        group_id=group_id,
        message=message,
        original_message=message,
        raw_message=plain_text,
        font=14,
        sender=Sender.model_construct(user_id=user_id, nickname="tester", card=""),
        to_me=True,
        reply=None,
    )


SU_ID = 42  # 在 conftest.py 中配置为 superuser


# ─── module fixtures ──────────────────────────────────────────


@pytest.fixture
def debug_commands(app: App) -> Any:
    """加载 komari_debug.commands 模块（使用 fake plugin stubs）。"""
    del app
    module_name = "komari_bot.plugins.komari_debug.commands"
    sys.modules.pop(module_name, None)
    return import_module(module_name)


# ─── favor get 成功 ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_favor_get_shows_favorability_data(
    app: App,
    debug_commands: Any,
) -> None:
    """验证 .debug favor get 成功时显示数值、阶段和更新时间。"""
    async with app.test_matcher(debug_commands.debug_favor_get) as ctx:
        bot = _create_onebot_bot(ctx)
        event = _build_private_event(".debug favor get 42", user_id=SU_ID)
        ctx.receive_event(bot, event)
        ctx.should_pass_permission(matcher=debug_commands.debug_favor_get)
        ctx.should_pass_rule(matcher=debug_commands.debug_favor_get)
        ctx.should_call_send(
            event,
            plain_text_message(
                "📊 用户 42 好感度:\n"
                "  数值: 0\n"
                "  阶段: 疏离戒备（1/4）\n"
                "  更新时间: 2026-06-07T00:00:00+00:00"
            ),
            bot=bot,
        )
        ctx.should_finished()


@pytest.mark.asyncio
async def test_favor_get_rejects_missing_user_id(
    app: App,
    debug_commands: Any,
) -> None:
    """缺少用户 ID 时提示用法。"""
    async with app.test_matcher(debug_commands.debug_favor_get) as ctx:
        bot = _create_onebot_bot(ctx)
        event = _build_private_event(".debug favor get", user_id=SU_ID)
        ctx.receive_event(bot, event)
        ctx.should_pass_permission(matcher=debug_commands.debug_favor_get)
        ctx.should_pass_rule(matcher=debug_commands.debug_favor_get)
        ctx.should_call_send(
            event,
            "❌ 请提供有效的用户 ID（正整数）\n用法: .debug favor get <用户ID>",
            bot=bot,
        )
        ctx.should_finished()


@pytest.mark.asyncio
async def test_favor_get_exception_shows_error_message(
    app: App,
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """get_user_favorability 抛异常时显示错误消息。"""

    async def _raise_error(*_args: object, **_kwargs: object) -> object:
        msg = "数据库连接失败"
        raise RuntimeError(msg)

    monkeypatch.setattr(debug_commands, "get_user_favorability", _raise_error)

    async with app.test_matcher(debug_commands.debug_favor_get) as ctx:
        bot = _create_onebot_bot(ctx)
        event = _build_private_event(".debug favor get 42", user_id=SU_ID)
        ctx.receive_event(bot, event)
        ctx.should_pass_permission(matcher=debug_commands.debug_favor_get)
        ctx.should_pass_rule(matcher=debug_commands.debug_favor_get)
        ctx.should_call_send(
            event,
            plain_text_message("❌ 查询失败\n错误码: favor_get_failed"),
            bot=bot,
        )
        ctx.should_finished()


@pytest.mark.asyncio
async def test_group_favor_get_sends_only_receipt_and_hides_error_body(
    app: App,
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error_canary = "favor-storage-error-canary"
    private_messages: list[str] = []

    async def _raise_error(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError(error_canary)

    async def _fake_private_message(
        _bot: object,
        _user_id: int,
        message: object,
    ) -> bool:
        private_messages.append(str(message))
        return True

    monkeypatch.setattr(debug_commands, "get_user_favorability", _raise_error)
    monkeypatch.setattr(debug_commands, "send_private_message", _fake_private_message)
    monkeypatch.setattr(
        debug_commands.uuid,
        "uuid4",
        lambda: SimpleNamespace(hex="d" * 32),
    )

    async with app.test_matcher(debug_commands.debug_favor_get) as ctx:
        bot = _create_onebot_bot(ctx)
        event = _build_group_event(".debug favor get 42", user_id=SU_ID)
        ctx.receive_event(bot, event)
        ctx.should_pass_permission(matcher=debug_commands.debug_favor_get)
        ctx.should_pass_rule(matcher=debug_commands.debug_favor_get)
        ctx.should_call_send(
            event,
            plain_text_message(
                "🔒 调试请求已处理\n"
                "请求 ID: debug-favor-get-dddddddddddd\n"
                "执行状态: 失败\n"
                "完整结果: 已私聊"
            ),
            bot=bot,
        )
        ctx.should_finished()

    assert len(private_messages) == 1
    assert "favor_get_failed" in private_messages[0]
    assert error_canary not in private_messages[0]


# ─── favor set 成功 ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_favor_set_shows_before_after_and_stage(
    app: App,
    debug_commands: Any,
) -> None:
    """验证 .debug favor set 成功时显示 before/after/阶段/更新时间。"""
    async with app.test_matcher(debug_commands.debug_favor_set) as ctx:
        bot = _create_onebot_bot(ctx)
        event = _build_private_event(".debug favor set 42 200", user_id=SU_ID)
        ctx.receive_event(bot, event)
        ctx.should_pass_permission(matcher=debug_commands.debug_favor_set)
        ctx.should_pass_rule(matcher=debug_commands.debug_favor_set)
        ctx.should_call_send(
            event,
            plain_text_message(
                "✅ 用户 42 好感度已设置:\n"
                "  before: 0\n"
                "  after:  200\n"
                "  阶段:    普通熟人（2/4）\n"
                "  更新时间: 2026-06-07T00:00:00+00:00"
            ),
            bot=bot,
        )
        ctx.should_finished()


@pytest.mark.asyncio
async def test_favor_set_rejects_insufficient_args(
    app: App,
    debug_commands: Any,
) -> None:
    """参数不足时提示正确用法。"""
    async with app.test_matcher(debug_commands.debug_favor_set) as ctx:
        bot = _create_onebot_bot(ctx)
        event = _build_private_event(".debug favor set 42", user_id=SU_ID)
        ctx.receive_event(bot, event)
        ctx.should_pass_permission(matcher=debug_commands.debug_favor_set)
        ctx.should_pass_rule(matcher=debug_commands.debug_favor_set)
        ctx.should_call_send(
            event,
            "❌ 参数不足\n用法: .debug favor set <用户ID> <0-400>",
            bot=bot,
        )
        ctx.should_finished()


@pytest.mark.asyncio
async def test_favor_set_rejects_invalid_user_id(
    app: App,
    debug_commands: Any,
) -> None:
    """无效用户 ID 时给出明确错误。"""
    async with app.test_matcher(debug_commands.debug_favor_set) as ctx:
        bot = _create_onebot_bot(ctx)
        event = _build_private_event(".debug favor set abc 200", user_id=SU_ID)
        ctx.receive_event(bot, event)
        ctx.should_pass_permission(matcher=debug_commands.debug_favor_set)
        ctx.should_pass_rule(matcher=debug_commands.debug_favor_set)
        ctx.should_call_send(
            event,
            "❌ 用户 ID 必须为正整数\n用法: .debug favor set <用户ID> <0-400>",
            bot=bot,
        )
        ctx.should_finished()


@pytest.mark.asyncio
async def test_favor_set_rejects_out_of_range_value(
    app: App,
    debug_commands: Any,
) -> None:
    """越界值被拒绝。"""
    async with app.test_matcher(debug_commands.debug_favor_set) as ctx:
        bot = _create_onebot_bot(ctx)
        event = _build_private_event(".debug favor set 42 999", user_id=SU_ID)
        ctx.receive_event(bot, event)
        ctx.should_pass_permission(matcher=debug_commands.debug_favor_set)
        ctx.should_pass_rule(matcher=debug_commands.debug_favor_set)
        ctx.should_call_send(
            event,
            "❌ 好感度值必须为 0-400 的整数\n用法: .debug favor set <用户ID> <0-400>",
            bot=bot,
        )
        ctx.should_finished()


@pytest.mark.asyncio
async def test_favor_set_exception_shows_error(
    app: App,
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """set_user_favorability 抛异常时显示失败消息。"""

    async def _raise_error(*_args: object, **_kwargs: object) -> object:
        msg = "事务冲突"
        raise RuntimeError(msg)

    monkeypatch.setattr(debug_commands, "set_user_favorability", _raise_error)

    async with app.test_matcher(debug_commands.debug_favor_set) as ctx:
        bot = _create_onebot_bot(ctx)
        event = _build_private_event(".debug favor set 42 200", user_id=SU_ID)
        ctx.receive_event(bot, event)
        ctx.should_pass_permission(matcher=debug_commands.debug_favor_set)
        ctx.should_pass_rule(matcher=debug_commands.debug_favor_set)
        ctx.should_call_send(
            event,
            plain_text_message("❌ 设置失败\n错误码: favor_set_failed"),
            bot=bot,
        )
        ctx.should_finished()


@pytest.mark.asyncio
async def test_favor_set_strict_extra_args_ignored_by_split(
    app: App,
    debug_commands: Any,
) -> None:
    """多余参数在 maxsplit=1 下被归入第2部分，不影响主解析。"""
    async with app.test_matcher(debug_commands.debug_favor_set) as ctx:
        bot = _create_onebot_bot(ctx)
        # "42 200 extra stuff" → parts[0]="42", parts[1]="200 extra stuff"
        # _parse_favor_value("200 extra stuff") 会失败
        event = _build_private_event(
            ".debug favor set 42 200 extra stuff", user_id=SU_ID
        )
        ctx.receive_event(bot, event)
        ctx.should_pass_permission(matcher=debug_commands.debug_favor_set)
        ctx.should_pass_rule(matcher=debug_commands.debug_favor_set)
        ctx.should_call_send(
            event,
            "❌ 好感度值必须为 0-400 的整数\n用法: .debug favor set <用户ID> <0-400>",
            bot=bot,
        )
        ctx.should_finished()


# ─── bind set 成功 ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_bind_set_success(
    app: App,
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 .debug bind set 在群上下文中成功输出。"""

    async def _fake_basic_result(**_kwargs: object) -> str:
        return "binding-result"

    monkeypatch.setattr(
        debug_commands, "_build_basic_command_result", _fake_basic_result
    )

    async with app.test_matcher(debug_commands.debug_bind_set) as ctx:
        bot = _create_onebot_bot(ctx)
        event = _build_group_event(".debug bind set 42 泉此方", user_id=SU_ID)
        ctx.receive_event(bot, event)
        ctx.should_pass_permission(matcher=debug_commands.debug_bind_set)
        ctx.should_pass_rule(matcher=debug_commands.debug_bind_set)
        ctx.should_call_send(event, "binding-result", bot=bot)
        ctx.should_finished()


@pytest.mark.asyncio
async def test_bind_set_rejects_missing_character_name(
    app: App,
    debug_commands: Any,
) -> None:
    """角色名为空时拒绝。"""
    async with app.test_matcher(debug_commands.debug_bind_set) as ctx:
        bot = _create_onebot_bot(ctx)
        event = _build_group_event(".debug bind set 42", user_id=SU_ID)
        ctx.receive_event(bot, event)
        ctx.should_pass_permission(matcher=debug_commands.debug_bind_set)
        ctx.should_pass_rule(matcher=debug_commands.debug_bind_set)
        ctx.should_call_send(
            event,
            "❌ 参数不足\n用法: .debug bind set <用户ID> <角色名>",
            bot=bot,
        )
        ctx.should_finished()


@pytest.mark.asyncio
async def test_bind_set_rejects_empty_character_name(
    app: App,
    debug_commands: Any,
) -> None:
    """角色名为空白时拒绝。"""
    async with app.test_matcher(debug_commands.debug_bind_set) as ctx:
        bot = _create_onebot_bot(ctx)
        event = _build_group_event(".debug bind set 42    ", user_id=SU_ID)
        ctx.receive_event(bot, event)
        ctx.should_pass_permission(matcher=debug_commands.debug_bind_set)
        ctx.should_pass_rule(matcher=debug_commands.debug_bind_set)
        ctx.should_call_send(
            event,
            "❌ 参数不足\n用法: .debug bind set <用户ID> <角色名>",
            bot=bot,
        )
        ctx.should_finished()


@pytest.mark.asyncio
async def test_bind_set_exception_shows_error(
    app: App,
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """群级 set_group_character_name 抛异常时显示失败消息。"""
    manager_stub = SimpleNamespace()
    manager_stub.set_group_character_name = _make_async_raise(RuntimeError("存储失败"))
    monkeypatch.setattr(debug_commands, "get_binding_manager", lambda: manager_stub)

    async def _fake_basic_result(**_kwargs: object) -> str:
        return "binding-error-result"

    monkeypatch.setattr(
        debug_commands, "_build_basic_command_result", _fake_basic_result
    )

    async with app.test_matcher(debug_commands.debug_bind_set) as ctx:
        bot = _create_onebot_bot(ctx)
        event = _build_group_event(".debug bind set 42 泉此方", user_id=SU_ID)
        ctx.receive_event(bot, event)
        ctx.should_pass_permission(matcher=debug_commands.debug_bind_set)
        ctx.should_pass_rule(matcher=debug_commands.debug_bind_set)
        ctx.should_call_send(event, "binding-error-result", bot=bot)
        ctx.should_finished()


# ─── bind del 成功 ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_bind_del_success(
    app: App,
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """clear_group_character_name 返回 True 时显示已删除。"""
    manager_stub = SimpleNamespace()
    manager_stub.clear_group_character_name = _make_async_return(return_value=True)
    monkeypatch.setattr(debug_commands, "get_binding_manager", lambda: manager_stub)

    async def _fake_basic_result(**_kwargs: object) -> str:
        return "binding-delete-result"

    monkeypatch.setattr(
        debug_commands, "_build_basic_command_result", _fake_basic_result
    )

    async with app.test_matcher(debug_commands.debug_bind_del) as ctx:
        bot = _create_onebot_bot(ctx)
        event = _build_group_event(".debug bind del 42", user_id=SU_ID)
        ctx.receive_event(bot, event)
        ctx.should_pass_permission(matcher=debug_commands.debug_bind_del)
        ctx.should_pass_rule(matcher=debug_commands.debug_bind_del)
        ctx.should_call_send(event, "binding-delete-result", bot=bot)
        ctx.should_finished()


@pytest.mark.asyncio
async def test_bind_del_not_found(
    app: App,
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """clear_group_character_name 返回 False 时显示不存在。"""
    manager_stub = SimpleNamespace()
    manager_stub.clear_group_character_name = _make_async_return(return_value=False)
    monkeypatch.setattr(debug_commands, "get_binding_manager", lambda: manager_stub)

    async def _fake_basic_result(**_kwargs: object) -> str:
        return "binding-delete-missing-result"

    monkeypatch.setattr(
        debug_commands, "_build_basic_command_result", _fake_basic_result
    )

    async with app.test_matcher(debug_commands.debug_bind_del) as ctx:
        bot = _create_onebot_bot(ctx)
        event = _build_group_event(".debug bind del 999", user_id=SU_ID)
        ctx.receive_event(bot, event)
        ctx.should_pass_permission(matcher=debug_commands.debug_bind_del)
        ctx.should_pass_rule(matcher=debug_commands.debug_bind_del)
        ctx.should_call_send(event, "binding-delete-missing-result", bot=bot)
        ctx.should_finished()


@pytest.mark.asyncio
async def test_bind_del_rejects_missing_user_id(
    app: App,
    debug_commands: Any,
) -> None:
    """缺少用户 ID 时提示用法。"""
    async with app.test_matcher(debug_commands.debug_bind_del) as ctx:
        bot = _create_onebot_bot(ctx)
        event = _build_group_event(".debug bind del", user_id=SU_ID)
        ctx.receive_event(bot, event)
        ctx.should_pass_permission(matcher=debug_commands.debug_bind_del)
        ctx.should_pass_rule(matcher=debug_commands.debug_bind_del)
        ctx.should_call_send(
            event,
            "❌ 请提供有效的用户 ID（正整数）\n用法: .debug bind del <用户ID>",
            bot=bot,
        )
        ctx.should_finished()


@pytest.mark.asyncio
async def test_bind_del_exception_shows_error(
    app: App,
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """clear_group_character_name 抛异常时显示失败消息。"""
    manager_stub = SimpleNamespace()
    manager_stub.clear_group_character_name = _make_async_raise(
        RuntimeError("存储失败")
    )
    monkeypatch.setattr(debug_commands, "get_binding_manager", lambda: manager_stub)

    async def _fake_basic_result(**_kwargs: object) -> str:
        return "binding-delete-error-result"

    monkeypatch.setattr(
        debug_commands, "_build_basic_command_result", _fake_basic_result
    )

    async with app.test_matcher(debug_commands.debug_bind_del) as ctx:
        bot = _create_onebot_bot(ctx)
        event = _build_group_event(".debug bind del 42", user_id=SU_ID)
        ctx.receive_event(bot, event)
        ctx.should_pass_permission(matcher=debug_commands.debug_bind_del)
        ctx.should_pass_rule(matcher=debug_commands.debug_bind_del)
        ctx.should_call_send(event, "binding-delete-error-result", bot=bot)
        ctx.should_finished()


# ─── bind list 成功 ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_bind_list_with_bindings(
    app: App,
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """群内列表只返回安全回执，并把明细交给独立私聊投影。"""
    bindings = {"42": "泉此方", "10086": "柊镜"}
    list_calls: list[str] = []

    def _list_onebot_group_bindings(*, group_id: str) -> dict[str, str]:
        list_calls.append(group_id)
        return bindings

    manager_stub = SimpleNamespace(
        list_onebot_group_bindings=_list_onebot_group_bindings
    )
    private_messages: list[str] = []

    async def _fake_private_message(
        _bot: object,
        _user_id: int,
        message: object,
    ) -> bool:
        private_messages.append(str(message))
        return True

    monkeypatch.setattr(debug_commands, "get_binding_manager", lambda: manager_stub)
    monkeypatch.setattr(debug_commands, "send_private_message", _fake_private_message)
    monkeypatch.setattr(
        debug_commands.uuid,
        "uuid4",
        lambda: SimpleNamespace(hex="e" * 32),
    )

    async with app.test_matcher(debug_commands.debug_bind_list) as ctx:
        bot = _create_onebot_bot(ctx)
        event = _build_group_event(".debug bind list", user_id=SU_ID)
        ctx.receive_event(bot, event)
        ctx.should_pass_permission(matcher=debug_commands.debug_bind_list)
        ctx.should_pass_rule(matcher=debug_commands.debug_bind_list)
        ctx.should_call_send(
            event,
            plain_text_message(
                "🔒 调试请求已处理\n"
                "请求 ID: debug-bind-list-eeeeeeeeeeee\n"
                "执行状态: 成功\n"
                "完整结果: 已私聊"
            ),
            bot=bot,
        )
        ctx.should_finished()

    assert list_calls == ["12345"]
    assert len(private_messages) == 1


@pytest.mark.asyncio
async def test_bind_list_empty(
    app: App,
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无绑定时显示提示。"""
    manager_stub = SimpleNamespace()

    def _empty_list(*, group_id: str) -> dict[str, str]:
        del group_id
        return {}

    manager_stub.list_onebot_group_bindings = _empty_list
    monkeypatch.setattr(debug_commands, "get_binding_manager", lambda: manager_stub)

    async def _fake_private_message(
        _bot: object,
        _user_id: int,
        _message: object,
    ) -> bool:
        return True

    monkeypatch.setattr(debug_commands, "send_private_message", _fake_private_message)
    monkeypatch.setattr(
        debug_commands.uuid,
        "uuid4",
        lambda: SimpleNamespace(hex="f" * 32),
    )

    async with app.test_matcher(debug_commands.debug_bind_list) as ctx:
        bot = _create_onebot_bot(ctx)
        event = _build_group_event(".debug bind list", user_id=SU_ID)
        ctx.receive_event(bot, event)
        ctx.should_pass_permission(matcher=debug_commands.debug_bind_list)
        ctx.should_pass_rule(matcher=debug_commands.debug_bind_list)
        ctx.should_call_send(
            event,
            plain_text_message(
                "🔒 调试请求已处理\n"
                "请求 ID: debug-bind-list-ffffffffffff\n"
                "执行状态: 成功\n"
                "完整结果: 已私聊"
            ),
            bot=bot,
        )
        ctx.should_finished()


@pytest.mark.asyncio
async def test_bind_list_exception_shows_error(
    app: App,
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """list_onebot_group_bindings 抛异常时显示失败消息。"""
    manager_stub = SimpleNamespace()

    def _raise_list_error(*, group_id: str) -> dict[str, str]:
        del group_id
        raise RuntimeError("存储失败")

    manager_stub.list_onebot_group_bindings = _raise_list_error
    monkeypatch.setattr(debug_commands, "get_binding_manager", lambda: manager_stub)
    private_messages: list[str] = []

    async def _fake_private_message(
        _bot: object,
        _user_id: int,
        message: object,
    ) -> bool:
        private_messages.append(str(message))
        return True

    monkeypatch.setattr(debug_commands, "send_private_message", _fake_private_message)
    monkeypatch.setattr(
        debug_commands.uuid,
        "uuid4",
        lambda: SimpleNamespace(hex="g" * 32),
    )

    async with app.test_matcher(debug_commands.debug_bind_list) as ctx:
        bot = _create_onebot_bot(ctx)
        event = _build_group_event(".debug bind list", user_id=SU_ID)
        ctx.receive_event(bot, event)
        ctx.should_pass_permission(matcher=debug_commands.debug_bind_list)
        ctx.should_pass_rule(matcher=debug_commands.debug_bind_list)
        ctx.should_call_send(
            event,
            plain_text_message(
                "🔒 调试请求已处理\n"
                "请求 ID: debug-bind-list-gggggggggggg\n"
                "执行状态: 失败\n"
                "完整结果: 已私聊"
            ),
            bot=bot,
        )
        ctx.should_finished()


@pytest.mark.asyncio
async def test_bind_list_rejects_extra_arguments(
    app: App,
    debug_commands: Any,
) -> None:
    """bind list 不接受任何额外参数。"""
    async with app.test_matcher(debug_commands.debug_bind_list) as ctx:
        bot = _create_onebot_bot(ctx)
        event = _build_group_event(".debug bind list extra", user_id=SU_ID)
        ctx.receive_event(bot, event)
        ctx.should_pass_permission(matcher=debug_commands.debug_bind_list)
        ctx.should_pass_rule(matcher=debug_commands.debug_bind_list)
        ctx.should_call_send(
            event,
            "❌ 参数过多\n用法: .debug bind list [--public]",
            bot=bot,
        )
        ctx.should_finished()


@pytest.mark.asyncio
async def test_group_bind_list_sends_full_details_only_to_superuser_private_chat(
    app: App,
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bindings = {"42": "binding-canary-konata", "10086": "binding-canary-kagami"}

    def _list_bindings(*, group_id: str) -> dict[str, str]:
        del group_id
        return bindings

    manager_stub = SimpleNamespace(list_onebot_group_bindings=_list_bindings)
    private_messages: list[tuple[int, str]] = []

    async def _fake_private_message(
        _bot: object,
        user_id: int,
        message: object,
    ) -> bool:
        private_messages.append((user_id, str(message)))
        return True

    monkeypatch.setattr(debug_commands, "get_binding_manager", lambda: manager_stub)
    monkeypatch.setattr(debug_commands, "send_private_message", _fake_private_message)
    monkeypatch.setattr(
        debug_commands.uuid,
        "uuid4",
        lambda: SimpleNamespace(hex="a" * 32),
    )

    async with app.test_matcher(debug_commands.debug_bind_list) as ctx:
        bot = _create_onebot_bot(ctx)
        event = _build_group_event(".debug bind list", user_id=SU_ID)
        ctx.receive_event(bot, event)
        ctx.should_pass_permission(matcher=debug_commands.debug_bind_list)
        ctx.should_pass_rule(matcher=debug_commands.debug_bind_list)
        ctx.should_call_send(
            event,
            plain_text_message(
                "🔒 调试请求已处理\n"
                "请求 ID: debug-bind-list-aaaaaaaaaaaa\n"
                "执行状态: 成功\n"
                "完整结果: 已私聊"
            ),
            bot=bot,
        )
        ctx.should_finished()

    assert private_messages[0][0] == SU_ID
    assert "binding-canary-konata" in private_messages[0][1]
    assert "binding-canary-kagami" in private_messages[0][1]


@pytest.mark.asyncio
async def test_group_bind_list_public_mode_shows_only_redacted_count(
    app: App,
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bindings = {"42": "binding-public-canary"}

    def _list_bindings(*, group_id: str) -> dict[str, str]:
        del group_id
        return bindings

    manager_stub = SimpleNamespace(list_onebot_group_bindings=_list_bindings)

    async def _fake_private_message(
        _bot: object,
        _user_id: int,
        message: object,
    ) -> bool:
        assert "binding-public-canary" in str(message)
        return True

    monkeypatch.setattr(debug_commands, "get_binding_manager", lambda: manager_stub)
    monkeypatch.setattr(debug_commands, "send_private_message", _fake_private_message)
    monkeypatch.setattr(
        debug_commands.uuid,
        "uuid4",
        lambda: SimpleNamespace(hex="b" * 32),
    )

    async with app.test_matcher(debug_commands.debug_bind_list) as ctx:
        bot = _create_onebot_bot(ctx)
        event = _build_group_event(".debug bind list --public", user_id=SU_ID)
        ctx.receive_event(bot, event)
        ctx.should_pass_permission(matcher=debug_commands.debug_bind_list)
        ctx.should_pass_rule(matcher=debug_commands.debug_bind_list)
        ctx.should_call_send(
            event,
            plain_text_message(
                "🔒 调试请求已处理\n"
                "请求 ID: debug-bind-list-bbbbbbbbbbbb\n"
                "执行状态: 成功\n"
                "完整结果: 已私聊\n"
                "公开脱敏摘要: 已发送\n"
                "公开摘要: 共 1 条绑定，明细已隐藏"
            ),
            bot=bot,
        )
        ctx.should_finished()


@pytest.mark.asyncio
async def test_group_bind_list_error_reason_is_private(
    app: App,
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error_canary = "binding-storage-error-canary"

    def _raise_list_error(*, group_id: str) -> dict[str, str]:
        del group_id
        raise RuntimeError(error_canary)

    manager_stub = SimpleNamespace(list_onebot_group_bindings=_raise_list_error)
    private_messages: list[str] = []

    async def _fake_private_message(
        _bot: object,
        _user_id: int,
        message: object,
    ) -> bool:
        private_messages.append(str(message))
        return True

    monkeypatch.setattr(debug_commands, "get_binding_manager", lambda: manager_stub)
    monkeypatch.setattr(debug_commands, "send_private_message", _fake_private_message)
    monkeypatch.setattr(
        debug_commands.uuid,
        "uuid4",
        lambda: SimpleNamespace(hex="c" * 32),
    )

    async with app.test_matcher(debug_commands.debug_bind_list) as ctx:
        bot = _create_onebot_bot(ctx)
        event = _build_group_event(".debug bind list", user_id=SU_ID)
        ctx.receive_event(bot, event)
        ctx.should_pass_permission(matcher=debug_commands.debug_bind_list)
        ctx.should_pass_rule(matcher=debug_commands.debug_bind_list)
        ctx.should_call_send(
            event,
            plain_text_message(
                "🔒 调试请求已处理\n"
                "请求 ID: debug-bind-list-cccccccccccc\n"
                "执行状态: 失败\n"
                "完整结果: 已私聊"
            ),
            bot=bot,
        )
        ctx.should_finished()

    assert error_canary not in private_messages[0]
    assert "bind_list_failed" in private_messages[0]


# ─── reply 成功流程 ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reply_success_calls_generate_debug_reply_and_sends_report(
    app: App,
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """成功 reply 应调用 generate_debug_reply 并发送诊断报告（仅合并转发）。"""
    spy = SimpleNamespace(generate_called=False, build_report_called=False)

    async def _fake_generate_debug_reply(**kwargs: object) -> SimpleNamespace:
        spy.generate_called = True
        spy.generate_kwargs = kwargs
        # TSK-200：debug 命令自己持有 debug 前缀的请求 ID 并显式下传。
        request_trace_id = kwargs.get("request_trace_id")
        assert isinstance(request_trace_id, str)
        assert request_trace_id.startswith("debug-reply-")
        return SimpleNamespace(
            reply="测试回复内容",
            reply_to_message_id=None,
            favorability_delta=5,
            favorability_reason="测试",
            request_id=request_trace_id,
            image_failure_summary=None,
            admission_denied=False,
        )

    async def _fake_deliver_report(**kwargs: object) -> None:
        spy.build_report_called = True
        spy.report_kwargs = kwargs

    monkeypatch.setattr(
        debug_commands, "generate_debug_reply", _fake_generate_debug_reply
    )
    monkeypatch.setattr(debug_commands, "_deliver_debug_report", _fake_deliver_report)

    async with app.test_matcher(debug_commands.debug_reply) as ctx:
        bot = _create_onebot_bot(ctx)
        event = _build_group_event(".debug reply 你好世界", user_id=SU_ID)
        ctx.receive_event(bot, event)
        ctx.should_pass_permission(matcher=debug_commands.debug_reply)
        ctx.should_pass_rule(matcher=debug_commands.debug_reply)
        ctx.should_finished()

    assert spy.generate_called
    assert spy.build_report_called
    assert spy.report_kwargs["result_type"] == "reply"
    assert spy.report_kwargs["succeeded"] is True
    assert spy.report_kwargs["public_requested"] is False
    # 命令持有的请求 ID 与干跑结果一致，且显式传给报告渲染。
    assert spy.report_kwargs["request_id"] == spy.generate_kwargs["request_trace_id"]
    assert spy.report_kwargs["request_id"].startswith("debug-reply-")
    assert "collector" not in spy.report_kwargs
    assert "collector" not in spy.generate_kwargs
    # 聊天顶层入口只接收原始事件，不再接收预解析的图片或引用上下文。
    assert spy.generate_kwargs["event"] is not None
    assert "image_urls" not in spy.generate_kwargs
    assert "reply_context" not in spy.generate_kwargs


@pytest.mark.asyncio
async def test_debug_report_group_receipt_never_contains_diagnostic_canaries(
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request_id = "debug-reply-safe-receipt"
    event = _build_group_event(".debug reply secret", user_id=SU_ID)
    captured = SimpleNamespace(report_kwargs=None, receipt=None)

    async def _fake_build_report(**kwargs: object) -> object:
        captured.report_kwargs = kwargs
        return debug_commands.DiagnosticDeliveryResult(
            private_delivered=True,
            public_delivered=None,
        )

    async def _fake_group_text(
        _bot: object,
        group_id: int,
        text: str,
    ) -> bool:
        assert group_id == event.group_id
        captured.receipt = text
        return True

    monkeypatch.setattr(
        debug_commands,
        "build_and_send_diagnostic_report",
        _fake_build_report,
    )
    monkeypatch.setattr(debug_commands, "send_group_text", _fake_group_text)

    await debug_commands._deliver_debug_report(
        bot=cast("Any", SimpleNamespace()),
        event=event,
        request_id=request_id,
        result_type="reply",
        succeeded=False,
        public_requested=False,
        error="error-receipt-canary",
        final_result_info={"reply_text": "reply-receipt-canary"},
    )

    assert captured.report_kwargs["user_id"] == SU_ID
    assert captured.report_kwargs["public_group_id"] is None
    assert captured.report_kwargs["request_id"] == request_id
    assert "collector" not in captured.report_kwargs
    assert "extra_info" not in captured.report_kwargs
    assert captured.receipt == (
        "🔒 调试请求已处理\n"
        "请求 ID: debug-reply-safe-receipt\n"
        "执行状态: 失败\n"
        "完整结果: 已私聊"
    )
    assert "error-receipt-canary" not in captured.receipt
    assert "user-receipt-canary" not in captured.receipt
    assert "reply-receipt-canary" not in captured.receipt


# ─── 报告投递的准入边界 ───────────────────────────────────────


@pytest.mark.asyncio
async def test_debug_report_success_suppressed_when_group_restricted(
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """受限群不产生成功诊断报告，也不发群回执。"""
    from tests.group_admission.chat_admission_support import (
        ScriptedAdjudicate,
        install_scripted_adjudicate,
    )

    scripted = ScriptedAdjudicate("restricted")
    install_scripted_adjudicate(monkeypatch, scripted)
    bot = _SummaryFakeBot()

    await debug_commands._deliver_debug_report(
        bot=cast("Any", bot),
        event=_build_group_event(".debug reply secret", user_id=SU_ID),
        request_id="debug-reply-restricted-success",
        result_type="reply",
        succeeded=True,
        public_requested=True,
        final_result_info={"reply_text": "不应外发"},
    )

    assert scripted.calls != []
    assert bot.api_calls == []


@pytest.mark.asyncio
async def test_debug_report_failure_keeps_private_diagnostics_but_drops_receipt(
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """受限群的失败诊断仍私聊 SUPERUSER，但群内回执被丢弃。"""
    from tests.group_admission.chat_admission_support import (
        ScriptedAdjudicate,
        install_scripted_adjudicate,
    )

    scripted = ScriptedAdjudicate("restricted")
    install_scripted_adjudicate(monkeypatch, scripted)
    bot = _SummaryFakeBot()

    await debug_commands._deliver_debug_report(
        bot=cast("Any", bot),
        event=_build_group_event(".debug reply secret", user_id=SU_ID),
        request_id="debug-reply-restricted-failure",
        result_type="reply",
        succeeded=False,
        public_requested=False,
        error="debug_reply_failed",
    )

    assert scripted.calls != []
    assert bot.api_calls == ["send_private_forward_msg"]


@pytest.mark.asyncio
async def test_debug_report_success_delivers_private_report_and_receipt(
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """获准群的成功诊断报告照常私聊，并照常发群回执。"""
    from tests.group_admission.chat_admission_support import (
        ScriptedAdjudicate,
        install_scripted_adjudicate,
    )

    scripted = ScriptedAdjudicate("admitted")
    install_scripted_adjudicate(monkeypatch, scripted)
    bot = _SummaryFakeBot()

    await debug_commands._deliver_debug_report(
        bot=cast("Any", bot),
        event=_build_group_event(".debug reply secret", user_id=SU_ID),
        request_id="debug-reply-admitted",
        result_type="reply",
        succeeded=True,
        public_requested=False,
        final_result_info={"reply_text": "正常外发"},
    )

    assert bot.api_calls == ["send_private_forward_msg", "send_group_msg"]


# ─── reply 异常流程 ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reply_exception_sends_error_report(
    app: App,
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """generate_debug_reply 抛异常时发送失败诊断报告。"""
    spy = SimpleNamespace(build_report_called=False)

    async def _fake_generate_debug_reply(**_kwargs: object) -> SimpleNamespace:
        msg = "LLM 服务不可用"
        raise RuntimeError(msg)

    async def _fake_deliver_report(**kwargs: object) -> None:
        spy.build_report_called = True
        spy.report_kwargs = kwargs

    monkeypatch.setattr(
        debug_commands, "generate_debug_reply", _fake_generate_debug_reply
    )
    monkeypatch.setattr(debug_commands, "_deliver_debug_report", _fake_deliver_report)

    async with app.test_matcher(debug_commands.debug_reply) as ctx:
        bot = _create_onebot_bot(ctx)
        event = _build_group_event(".debug reply 你好", user_id=SU_ID)
        ctx.receive_event(bot, event)
        ctx.should_pass_permission(matcher=debug_commands.debug_reply)
        ctx.should_pass_rule(matcher=debug_commands.debug_reply)
        ctx.should_finished()

    assert spy.build_report_called
    assert spy.report_kwargs["succeeded"] is False
    assert spy.report_kwargs["error"] == "debug_reply_failed"


# ─── summary：顶层接缝、受限静默与结构化错误码 ────────────────


class _SummaryFakeBot:
    """记录平台调用的 Bot 替身（报告与图片投递都经 call_api）。"""

    def __init__(self) -> None:
        self.self_id = "669293859"
        self.type = "OneBot V11"
        self.api_calls: list[str] = []

    async def call_api(self, api: str, **_kwargs: object) -> dict[str, object]:
        self.api_calls.append(api)
        return {"message_id": 1}


async def _allow_superuser(_bot: object, _event: object) -> bool:
    return True


def _summary_result(**overrides: object) -> SimpleNamespace:
    base: dict[str, object] = {
        "summary_text": "",
        "filtered_message_count": 0,
        "selection": None,
        "image_base64": "",
        "image_pages_base64": (),
        "image_truncated": False,
        "filter_label": "无",
        "time_range": "无",
        "history_fetch": None,
        "admission_denied": False,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.mark.asyncio
async def test_summary_uses_top_level_entry_without_explicit_config(
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """.debug summary 只调用顶层执行入口，不自行读取或窄化总结配置。"""
    captured: dict[str, object] = {}

    async def _fake_execute(**kwargs: object) -> SimpleNamespace:
        captured.update(kwargs)
        return _summary_result(summary_text="总结正文")

    async def _noop_report(**_kwargs: object) -> None:
        return None

    monkeypatch.setattr(debug_commands, "SUPERUSER", _allow_superuser)
    monkeypatch.setattr(debug_commands, "execute_group_summary", _fake_execute)
    monkeypatch.setattr(debug_commands, "_deliver_debug_report", _noop_report)

    await debug_commands.handle_debug_summary(
        cast("Any", _SummaryFakeBot()),
        _build_group_event(".debug summary 总结一下", user_id=SU_ID),
        "总结一下",
    )

    assert "config" not in captured
    assert captured["user_request"] == "总结一下"
    assert not hasattr(debug_commands, "_summary_config_mgr")
    assert not hasattr(debug_commands, "_cast_summary_config")


@pytest.mark.asyncio
async def test_summary_success_sends_image_before_report(
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """summary 成功时必须先发送图片，再发送诊断报告。"""
    order: list[str] = []
    event = _build_group_event(".debug summary --public 总结一下", user_id=SU_ID)

    async def _fake_execute(**kwargs: object) -> SimpleNamespace:
        assert kwargs["user_request"] == "总结一下"
        request_trace_id = kwargs.get("request_trace_id")
        assert isinstance(request_trace_id, str)
        assert request_trace_id.startswith("debug-summary-")
        order.append("execute")
        return _summary_result(
            image_base64="image-data",
            image_pages_base64=("image-data",),
            filtered_message_count=12,
            filter_label="最近消息",
            time_range="07-11 22:00 - 07-11 23:00",
        )

    async def _fake_private_message(
        _bot: object,
        user_id: int,
        message: object,
    ) -> bool:
        assert user_id == SU_ID
        assert "base64://image-data" in str(message)
        order.append("image")
        return True

    async def _fake_report(**kwargs: object) -> None:
        assert kwargs["succeeded"] is True
        assert kwargs["public_requested"] is True
        assert kwargs["private_artifact_delivered"] is True
        report_request_id = kwargs["request_id"]
        assert isinstance(report_request_id, str)
        assert report_request_id.startswith("debug-summary-")
        assert "collector" not in kwargs
        order.append("report")

    monkeypatch.setattr(debug_commands, "SUPERUSER", _allow_superuser)
    monkeypatch.setattr(debug_commands, "execute_group_summary", _fake_execute)
    monkeypatch.setattr(debug_commands, "send_private_message", _fake_private_message)
    monkeypatch.setattr(
        debug_commands,
        "_deliver_debug_report",
        _fake_report,
    )

    await debug_commands.handle_debug_summary(
        cast("Any", _SummaryFakeBot()),
        event,
        "--public 总结一下",
    )

    # 先执行总结（持有 debug-summary 请求 ID），再私聊图片，最后报告。
    assert order == ["execute", "image", "report"]


@pytest.mark.asyncio
async def test_summary_admission_denied_is_completely_silent(
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """准入拒绝终态：零私聊图片、零私聊报告、零群回执、零公开摘要。"""
    sent: list[object] = []

    async def _fake_execute(**_kwargs: object) -> SimpleNamespace:
        return _summary_result(admission_denied=True)

    async def _record_send(*args: object, **_kwargs: object) -> bool:
        sent.append(args)
        return True

    monkeypatch.setattr(debug_commands, "SUPERUSER", _allow_superuser)
    monkeypatch.setattr(debug_commands, "execute_group_summary", _fake_execute)
    monkeypatch.setattr(debug_commands, "send_private_message", _record_send)
    monkeypatch.setattr(debug_commands, "send_group_text", _record_send)
    monkeypatch.setattr(
        debug_commands, "build_and_send_diagnostic_report", _record_send
    )

    bot = _SummaryFakeBot()
    await debug_commands.handle_debug_summary(
        cast("Any", bot),
        _build_group_event(".debug summary --public 总结一下", user_id=SU_ID),
        "--public 总结一下",
    )

    assert sent == []
    assert bot.api_calls == []


async def _run_summary_with_revocation(
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
    *,
    revoke_after_execute: bool,
    revoke_after_first_page: bool,
    pages: tuple[str, ...],
) -> tuple[list[str], list[dict[str, object]]]:
    """驱动真实 ``handle_debug_summary``，按脚本在渲染后/分页中途撤销准入。"""
    from tests.group_admission.chat_admission_support import (
        ScriptedAdjudicate,
        install_scripted_adjudicate,
    )

    scripted = ScriptedAdjudicate("admitted")
    install_scripted_adjudicate(monkeypatch, scripted)
    private_sends: list[str] = []
    reports: list[dict[str, object]] = []

    async def _fake_execute(**_kwargs: object) -> SimpleNamespace:
        if revoke_after_execute:
            scripted.set_state("restricted")
        return _summary_result(
            image_base64=pages[0],
            image_pages_base64=pages,
            filtered_message_count=12,
            filter_label="最近消息",
            time_range="07-11 22:00 - 07-11 23:00",
        )

    async def _record_private(
        _bot: object,
        _user_id: int,
        message: object,
    ) -> bool:
        private_sends.append(str(message))
        if revoke_after_first_page and len(private_sends) == 1:
            scripted.set_state("restricted")
        return True

    async def _record_report(**kwargs: object) -> None:
        reports.append(dict(kwargs))

    monkeypatch.setattr(debug_commands, "SUPERUSER", _allow_superuser)
    monkeypatch.setattr(debug_commands, "execute_group_summary", _fake_execute)
    monkeypatch.setattr(debug_commands, "send_private_message", _record_private)
    monkeypatch.setattr(debug_commands, "_deliver_debug_report", _record_report)

    await debug_commands.handle_debug_summary(
        cast("Any", _SummaryFakeBot()),
        _build_group_event(".debug summary --public 总结一下", user_id=SU_ID),
        "--public 总结一下",
    )
    return private_sends, reports


@pytest.mark.asyncio
async def test_summary_image_send_stops_after_post_render_revocation(
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """渲染后准入撤销：零私聊图片、零私聊报告（ADR-0012 逐效果裁决）。"""
    private_sends, reports = await _run_summary_with_revocation(
        debug_commands,
        monkeypatch,
        revoke_after_execute=True,
        revoke_after_first_page=False,
        pages=("page-a", "page-b"),
    )

    assert private_sends == []
    assert reports == []


@pytest.mark.asyncio
async def test_summary_image_send_stops_mid_pagination_revocation(
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """分页中途准入撤销：停止剩余图片页并零私聊报告。"""
    private_sends, reports = await _run_summary_with_revocation(
        debug_commands,
        monkeypatch,
        revoke_after_execute=False,
        revoke_after_first_page=True,
        pages=("page-a", "page-b", "page-c"),
    )

    assert len(private_sends) == 1
    assert "page-a" in private_sends[0]
    assert reports == []


def _incomplete_history_error() -> Exception:
    from komari_bot.plugins.group_history_summary.history_service import (
        HistoryFetchMetadata,
        HistoryIncompleteError,
    )

    return HistoryIncompleteError(
        HistoryFetchMetadata(
            status="partial",
            requested_count=100,
            retrieved_item_count=40,
            missing_count=60,
            completed_batches=1,
            failed_batch=2,
            failure_code="history_unavailable",
        )
    )


def _structured_summary_errors() -> list[tuple[Exception, str]]:
    from komari_bot.plugins.group_history_summary import (
        CapabilityNotSupportedError,
        SummaryBusyError,
        SummaryGenerationError,
        SummaryServiceUnavailableError,
        SummaryTaskConfigError,
    )

    return [
        (SummaryBusyError("忙"), "summary_busy"),
        (CapabilityNotSupportedError(), "capability_not_supported"),
        (_incomplete_history_error(), "history_incomplete"),
        (
            SummaryServiceUnavailableError("锁服务不可用"),
            "summary_service_unavailable",
        ),
        (SummaryTaskConfigError(), "invalid_summary_task_config"),
        (SummaryGenerationError("internal_upstream_canary"), "summary_generation_failed"),
    ]


@pytest.mark.parametrize(
    ("error", "expected_code"),
    _structured_summary_errors(),
    ids=lambda value: getattr(value, "code", None) or type(value).__name__,
)
@pytest.mark.asyncio
async def test_summary_maps_structured_errors_to_distinct_codes(
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    expected_code: str,
) -> None:
    """每个总结业务异常都有清晰区分的安全错误码，且不泄漏异常正文。"""
    captured: dict[str, object] = {}

    async def _fake_execute(**_kwargs: object) -> SimpleNamespace:
        raise error

    async def _fake_report(**kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(debug_commands, "SUPERUSER", _allow_superuser)
    monkeypatch.setattr(debug_commands, "execute_group_summary", _fake_execute)
    monkeypatch.setattr(debug_commands, "_deliver_debug_report", _fake_report)

    await debug_commands.handle_debug_summary(
        cast("Any", _SummaryFakeBot()),
        _build_group_event(".debug summary 总结一下", user_id=SU_ID),
        "总结一下",
    )

    assert captured["succeeded"] is False
    assert captured["error"] == expected_code
    code = cast("str", captured["error"])
    assert code.isascii() and code.islower()
    assert all(char.isalnum() or char == "_" for char in code)
    assert type(error).__name__ not in code
    if str(error):
        assert str(error) not in code


# ─── summary 异常流程 ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_summary_exception_sends_error_report(
    app: App,
    debug_commands: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """execute_group_summary 抛未知异常时发送失败诊断报告。"""
    spy = SimpleNamespace(build_report_called=False)

    async def _fake_execute(**_kwargs: object) -> None:
        msg = "API 超时"
        raise RuntimeError(msg)

    async def _fake_deliver_report(**kwargs: object) -> None:
        spy.build_report_called = True
        spy.report_kwargs = kwargs

    monkeypatch.setattr(debug_commands, "execute_group_summary", _fake_execute)
    monkeypatch.setattr(debug_commands, "_deliver_debug_report", _fake_deliver_report)

    async with app.test_matcher(debug_commands.debug_summary) as ctx:
        bot = _create_onebot_bot(ctx)
        event = _build_group_event(".debug summary 总结一下", user_id=SU_ID)
        ctx.receive_event(bot, event)
        ctx.should_pass_permission(matcher=debug_commands.debug_summary)
        ctx.should_pass_rule(matcher=debug_commands.debug_summary)
        ctx.should_finished()

    assert spy.build_report_called
    assert spy.report_kwargs["succeeded"] is False
    assert spy.report_kwargs["error"] == "debug_summary_failed"


# ─── spy helpers ──────────────────────────────────────────────


def _make_async_return(return_value: object) -> Any:
    async def _fn(*_args: object, **_kwargs: object) -> object:
        return return_value

    return _fn


def _make_async_raise(exception: Exception) -> Any:
    async def _fn(*_args: object, **_kwargs: object) -> object:
        raise exception

    return _fn
