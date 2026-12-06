"""TSK-223 komari_chat 内部窄接缝：记忆对话片段刷盘编排器的进程级引用。

``komari_chat`` 包入口在生命周期启动时构建并登记编排器，关闭时先清空登记再
在预算内尽力刷盘。聊天入口（TSK-224/225）只通过本 module 取得编排器并调用
``append_group_message`` / ``append_assistant_reply`` / ``notify``，不 import
包入口（避免循环依赖），也不接触 Redis 客户端或 Hindsight 会话。

未就绪时返回 ``None``：调用方必须把它当成「本次不入缓冲」而非失败。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .conversation_flush import ConversationFlushOrchestrator


class _RuntimeState:
    """本进程内唯一的编排器引用（插件生命周期独占写入）。"""

    def __init__(self) -> None:
        self.orchestrator: ConversationFlushOrchestrator | None = None


_state = _RuntimeState()


def set_conversation_flush_orchestrator(
    orchestrator: ConversationFlushOrchestrator | None,
) -> None:
    """登记/清空编排器；只有插件生命周期与包入口调用。"""
    _state.orchestrator = orchestrator


def get_conversation_flush_orchestrator() -> ConversationFlushOrchestrator | None:
    """返回当前编排器；上下文 Redis 未就绪时为 ``None``。"""
    return _state.orchestrator


def clear_conversation_flush_orchestrator() -> None:
    """清空登记（关闭流程第一步，避免新消息写入正在收束的实例）。"""
    _state.orchestrator = None


__all__ = [
    "clear_conversation_flush_orchestrator",
    "get_conversation_flush_orchestrator",
    "set_conversation_flush_orchestrator",
]
