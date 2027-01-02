"""QQ ingress package for the Russian roulette plugin.

Importing this subpackage registers the single QQ group-@ entry matcher.  The
matcher owns no policy: it delegates to the deep QQ adapter installed by the
application composition root and does nothing at all while that adapter is
absent.  Roulette ``roulette_enabled`` defaults to ``false``, so failing closed
is the contract default rather than a degraded mode.

The package itself stays minimal on purpose: :mod:`.adapter` is the one deep
module for the whole QQ lane, and :mod:`.keyboard` / :mod:`.parser` /
:mod:`.renderer` stay focused on their single pure concern.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from nonebot import on_message
from nonebot.adapters.qq import Bot as QQBot  # noqa: TC002 - NoneBot DI 注解
from nonebot.adapters.qq.event import (
    GroupAtMessageCreateEvent,  # noqa: TC002 - NoneBot DI 注解
)
from nonebot.typing import T_State  # noqa: TC002 - NoneBot DI 注解

from . import adapter, keyboard, parser, renderer
from .adapter import (
    DeliveryOutcome,
    QQMessageSender,
    RouletteQQAdapter,
    SendNotAcceptedError,
    build_qq_message,
)
from .keyboard import build_keyboard, keyboard_from_spec
from .parser import parse_command
from .renderer import render_reply

if TYPE_CHECKING:
    from ..command_service import RouletteCommandService
    from ..runtime import RouletteRuntime


class _QQState:
    """Process-local adapter slot; a new adapter atomically replaces it."""

    __slots__ = ("adapter",)

    def __init__(self) -> None:
        self.adapter: RouletteQQAdapter | None = None


_state = _QQState()


def install_roulette_qq_adapter(
    *,
    service: RouletteCommandService,
    runtime: RouletteRuntime,
) -> RouletteQQAdapter:
    """Install the deep QQ adapter over the real service and runtime owner.

    Both collaborators are required keyword arguments on purpose: authority is
    never fabricated here, and a missing runtime can never degrade into an
    always-true gate.
    """

    installed = RouletteQQAdapter(service=service, runtime=runtime)
    _state.adapter = installed
    return installed


def clear_roulette_qq_adapter() -> None:
    """Stop distributing new roulette commands (shutdown or disable)."""

    _state.adapter = None


def get_roulette_qq_adapter() -> RouletteQQAdapter | None:
    """Return the installed adapter; ``None`` means the matcher fails closed."""

    return _state.adapter


roulette_qq = on_message(priority=2, block=False)


@roulette_qq.handle()
async def handle_roulette_qq(
    bot: QQBot,
    event: GroupAtMessageCreateEvent,
    state: T_State,
) -> None:
    """Delegate one QQ group-@ message; otherwise do nothing at all."""

    installed = _state.adapter
    if installed is None:
        return
    await installed.handle(bot, event, state=state)


__all__ = [
    "DeliveryOutcome",
    "QQMessageSender",
    "RouletteQQAdapter",
    "SendNotAcceptedError",
    "adapter",
    "build_keyboard",
    "build_qq_message",
    "clear_roulette_qq_adapter",
    "get_roulette_qq_adapter",
    "handle_roulette_qq",
    "install_roulette_qq_adapter",
    "keyboard",
    "keyboard_from_spec",
    "parse_command",
    "parser",
    "render_reply",
    "renderer",
    "roulette_qq",
]
