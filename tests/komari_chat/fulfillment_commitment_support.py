"""Shared doubles for the three delivered-reply commitments (TSK-225).

A confirmed delivery now applies exactly three effects: the proactive
confirmation, the favorability adjustment and the assistant reply history.
The history effect merges the reply into the group's own conversation
segment, so the memory side effect is observed at the narrow orchestrator
seam (``append_assistant_reply``) rather than at a Hindsight client.

These helpers keep the frozen payload shapes and the buffer double in one
place; every assertion still targets real production return values.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

#: 默认回复链最小引用标识（与默认待发送回复的引用目标一致）。
DEFAULT_REPLY_TO_MESSAGE_ID = "message-1"


def assistant_history_payload(
    *,
    group_id: str = "group-1",
    bot_nickname: str = "小鞠",
    reply_content: str = "回复正文",
    reply_timestamp: float = 2.0,
    reply_to_message_id: str | None = DEFAULT_REPLY_TO_MESSAGE_ID,
) -> dict[str, Any]:
    """One structurally valid persisted ``assistant_reply_history`` payload."""
    return {
        "group_id": group_id,
        "bot_nickname": bot_nickname,
        "reply_content": reply_content,
        "reply_timestamp": reply_timestamp,
        "reply_to_message_id": reply_to_message_id,
    }


def legacy_assistant_history_payload(
    *,
    group_id: str = "group-1",
    bot_nickname: str = "小鞠",
    reply_content: str = "回复正文",
    reply_timestamp: float = 2.0,
) -> dict[str, Any]:
    """A payload frozen before the optional reply-target hint existed."""
    return {
        "group_id": group_id,
        "bot_nickname": bot_nickname,
        "reply_content": reply_content,
        "reply_timestamp": reply_timestamp,
    }


def standard_payloads(
    *,
    group_id: str = "group-1",
    history: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """The always-applicable payload set (no proactive confirmation)."""
    return {
        "favorability_adjustment": {
            "user_id": "user-1",
            "delta": 1,
            "reason": "正常互动",
        },
        "assistant_reply_history": history
        if history is not None
        else assistant_history_payload(group_id=group_id),
    }


@dataclass
class ConversationOrchestratorDouble:
    """Conversation-buffer double at the orchestrator seam.

    ``error`` simulates a Redis failure: the production
    ``append_assistant_reply`` propagates it so the commitment can back off
    and retry instead of silently dropping the reply.
    """

    error: BaseException | None = None
    appends: list[dict[str, Any]] = field(default_factory=list)
    _accepted: set[str] = field(default_factory=set)

    async def append_assistant_reply(self, **kwargs: Any) -> bool:
        self.appends.append(kwargs)
        if self.error is not None:
            raise self.error
        fulfillment_id = str(kwargs["fulfillment_id"])
        if fulfillment_id in self._accepted:
            return False
        self._accepted.add(fulfillment_id)
        return True


__all__ = [
    "DEFAULT_REPLY_TO_MESSAGE_ID",
    "ConversationOrchestratorDouble",
    "assistant_history_payload",
    "legacy_assistant_history_payload",
    "standard_payloads",
]
