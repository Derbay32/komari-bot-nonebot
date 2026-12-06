"""TSK-224 记忆候选入缓冲的片段外只读引用摘录（纯函数，无 I/O）。

群对话缓冲的一份片段以可读对白提交（ADR-0025 §5）：若一条发言引用了
片段内已有发言，渲染器直接标注回复目标说话人；若引用的是片段外早期消息
（或引用链无法在本片段内解析），行内只附一段简短、有界、单行的只读摘录
（``被引用者: 正文``）。被引用消息因此不成为独立的记忆候选条目，也不新增
任何平台读取：只沿冻结 ``DecisionRequest`` 里已取到的显式引用边遍历。

遍历规则与旧单条候选证据一致：只沿显式引用边，跳过跨群节点、晚于
``received_at`` 的节点、缺失节点与循环引用；本模块不记录未解析引用，
摘录只服务渲染，不承担证据完整性声明。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .conversation_render import INLINE_TEXT_LIMIT, bounded_single_line

if TYPE_CHECKING:
    from komari_bot.decision.jev import DecisionMessage, DecisionRequest

#: 单条被引用发言正文的字符上限。
REFERENCE_BODY_LIMIT = 80
#: 被引用说话人称呼的字符上限。
REFERENCE_NAME_LIMIT = 40
#: 整条摘录（多条引用拼接后）的字符上限：与行内渲染共用同一个限额，
#: 避免构造后再被渲染层二次截断。
REFERENCE_EXCERPT_LIMIT = INLINE_TEXT_LIMIT
#: 多条引用摘录之间的分隔符。
REFERENCE_EXCERPT_JOINER = " / "
#: 纯图无描述的被引用消息占位。
REFERENCE_IMAGE_PLACEHOLDER = "[图片]"


def _reference_line(message: DecisionMessage) -> str:
    """一条被引用发言的单行摘录：``被引用者: 正文``。"""
    sender = bounded_single_line(
        message.display_name or message.sender_id, REFERENCE_NAME_LIMIT
    )
    if not sender:
        sender = bounded_single_line(message.sender_id, REFERENCE_NAME_LIMIT)
    body = bounded_single_line(message.text, REFERENCE_BODY_LIMIT)
    if not body and message.image_present:
        body = REFERENCE_IMAGE_PLACEHOLDER
    return f"{sender}: {body}" if body else sender


def _reachable_references(
    request: DecisionRequest,
) -> list[DecisionMessage]:
    """只沿显式引用边收集片段外可读节点（顺序稳定、无循环、不跨群/未来）。"""
    target = request.target
    lookup: dict[str, DecisionMessage] = {}
    for message in request.known_references:
        lookup.setdefault(message.message_id, message)

    reached: list[DecisionMessage] = []
    visited: set[str] = set()
    path: set[str] = {target.message_id}

    def _walk(message_id: str) -> None:
        if not message_id or message_id in path or message_id in visited:
            return
        message = lookup.get(message_id)
        if message is None:
            return
        if message.group_id != target.group_id:
            return
        if message.timestamp > request.received_at:
            return
        visited.add(message_id)
        path.add(message_id)
        reached.append(message)
        for reference_id in message.reference_ids:
            _walk(reference_id)
        path.remove(message_id)

    for reference_id in target.reference_ids:
        _walk(reference_id)
    return reached


def build_reference_excerpt(request: DecisionRequest) -> str | None:
    """构造片段外引用只读摘录；没有可读引用时返回 ``None``。

    摘录只读、有界、单行：整条最多 ``REFERENCE_EXCERPT_LIMIT`` 字符（与行内
    渲染共用同一限额），禁含换行与 NUL，绝不包含平台 URL、媒体载荷或凭证。
    """
    if not request.target.reference_ids:
        return None
    lines = [
        line for line in map(_reference_line, _reachable_references(request)) if line
    ]
    if not lines:
        return None
    excerpt = bounded_single_line(
        REFERENCE_EXCERPT_JOINER.join(lines), REFERENCE_EXCERPT_LIMIT
    )
    return excerpt or None


__all__ = [
    "REFERENCE_BODY_LIMIT",
    "REFERENCE_EXCERPT_JOINER",
    "REFERENCE_EXCERPT_LIMIT",
    "REFERENCE_IMAGE_PLACEHOLDER",
    "REFERENCE_NAME_LIMIT",
    "build_reference_excerpt",
]
