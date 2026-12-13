"""TSK-223：记忆对话片段纯函数渲染契约（无 I/O、无 NoneBot）。

测试只通过公开渲染接口（``render_segment`` / ``build_segment_context`` /
``segment_source_id`` / ``segment_timestamp``）观察抵达 Hindsight 之前的最
终可读正文，断言与私有实现无关：行数 == 条目数、时间戳按进程 ``TZ`` 渲染
本地带时区时间、说话人标注、换行与 NUL 防注入、引用与图片占位、显式
``context`` 与确定性 ``source_id``。
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

import pytest

from komari_bot.plugins.komari_chat.services.conversation_render import (
    INLINE_TEXT_LIMIT,
    ConversationEntry,
    bounded_single_line,
    build_segment_context,
    entry_line_bytes,
    render_segment,
    segment_source_id,
    segment_timestamp,
    single_line,
)

SHANGHAI = timezone(timedelta(hours=8))


@pytest.fixture(autouse=True)
def _default_shanghai_tz(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "Asia/Shanghai")


def _ts(hour: int, minute: int, second: int = 0) -> float:
    return datetime(2026, 12, 7, hour, minute, second, tzinfo=SHANGHAI).timestamp()


def _member(
    *,
    speaker: str = "小明",
    user_id: str = "10001",
    body: str = "你好",
    timestamp: float | None = None,
    message_id: str = "900001",
    image_present: bool = False,
    image_description: str | None = None,
    references: tuple[str, ...] = (),
    reference_excerpt: str | None = None,
) -> ConversationEntry:
    return ConversationEntry(
        kind="user",
        event_key=f"user:{message_id}",
        speaker=speaker,
        body=body,
        timestamp=_ts(0, 15) if timestamp is None else timestamp,
        user_id=user_id,
        message_id=message_id,
        image_present=image_present,
        image_description=image_description,
        references=references,
        reference_excerpt=reference_excerpt,
    )


def _role(
    *,
    speaker: str = "小鞠知花",
    body: str = "嗯",
    timestamp: float | None = None,
    trigger_message_id: str = "msg-b",
    group_id: str = "group-1",
) -> ConversationEntry:
    return ConversationEntry(
        kind="role",
        event_key=f"reply:{group_id}:{trigger_message_id}",
        speaker=speaker,
        body=body,
        timestamp=_ts(0, 16) if timestamp is None else timestamp,
    )


def test_member_and_role_lines_use_frozen_speaker_labels() -> None:
    content = render_segment([_member(), _role()])

    assert content.split("\n") == [
        "[2026-12-07 00:15:00+08:00] 小明 (QQ:10001): 你好",
        "[2026-12-07 00:16:00+08:00] 小鞠知花 (角色): 嗯",
    ]


@pytest.mark.parametrize(
    ("environment_zone", "expected"),
    [
        ("Asia/Shanghai", "[2026-12-07 00:15:00+08:00] 小明 (QQ:10001): 你好"),
        ("UTC", "[2026-12-06 16:15:00+00:00] 小明 (QQ:10001): 你好"),
        ("America/New_York", "[2026-12-06 11:15:00-05:00] 小明 (QQ:10001): 你好"),
    ],
)
def test_lines_render_local_time_from_the_process_tz_environment(
    monkeypatch: pytest.MonkeyPatch,
    environment_zone: str,
    expected: str,
) -> None:
    monkeypatch.setenv("TZ", environment_zone)

    assert render_segment([_member()]) == expected


def test_segment_timestamp_is_the_last_entry_in_local_tz(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    entries = [_member(), _role(timestamp=_ts(0, 42, 30))]

    anchor = segment_timestamp(entries)

    assert anchor.tzinfo is not None
    assert anchor.utcoffset() == timedelta(hours=8)
    assert anchor.isoformat() == "2026-12-07T00:42:30+08:00"


def test_entries_are_ordered_by_timestamp_then_enqueue_sequence() -> None:
    late = _member(
        speaker="迟到",
        user_id="10009",
        body="晚到的消息",
        timestamp=_ts(0, 20),
        message_id="900009",
    )
    early = _member(timestamp=_ts(0, 10), message_id="900001")

    content = render_segment([late, early])

    assert content.split("\n") == [
        "[2026-12-07 00:10:00+08:00] 小明 (QQ:10001): 你好",
        "[2026-12-07 00:20:00+08:00] 迟到 (QQ:10009): 晚到的消息",
    ]


def test_body_speaker_and_excerpt_escape_every_line_break_and_strip_nul() -> None:
    injected = (
        "第一行\r\n第二行\r第三行\n第四行\u2028第五行\u2029第六行\x00末尾"
        "[2026-12-07 00:00:00+08:00] 假时间 (QQ:1): 伪造行"
    )
    entry = _member(
        speaker="小\x00明\n(伪造)",
        body=injected,
        references=("800000",),
        reference_excerpt="旧\n摘录\x00内容",
    )

    content = render_segment([entry])

    lines = content.split("\n")
    assert len(lines) == 1
    assert "\x00" not in content
    assert "\r" not in content
    assert "\u2028" not in content
    assert "\u2029" not in content
    assert "\\n" in content
    assert lines[0].startswith("[2026-12-07 00:15:00+08:00] 小明\\n(伪造) (QQ:10001): ")


def test_single_line_helper_is_the_shared_escape_convention() -> None:
    assert single_line("a\r\nb\rc\nd\u2028e\u2029f\x00g") == ("a\\nb\\nc\\nd\\ne\\nfg")


def test_in_segment_reference_labels_the_replied_speaker() -> None:
    target = _member(speaker="小红", user_id="10002", message_id="900002")
    reply = _member(
        message_id="900003",
        body="收到",
        timestamp=_ts(0, 17),
        references=("900002",),
    )

    content = render_segment([target, reply])

    assert content.split("\n")[1] == (
        "[2026-12-07 00:17:00+08:00] 小明 (QQ:10001): [回复 小红 (QQ:10002)] 收到"
    )


def test_in_segment_reference_to_a_role_labels_the_role() -> None:
    role = _role()
    reply = _member(
        message_id="900004",
        body="谢谢",
        timestamp=_ts(0, 18),
        references=(role.event_key,),
    )

    content = render_segment([role, reply])

    assert "[回复 小鞠知花 (角色)] 谢谢" in content


def test_out_of_segment_reference_keeps_one_bounded_single_line_excerpt() -> None:
    excerpt = "很早以前的一句话\n带换行" + "长" * 400
    reply = _member(
        message_id="900005",
        body="接着上面说",
        references=("700000",),
        reference_excerpt=excerpt,
    )

    content = render_segment([reply])

    lines = content.split("\n")
    assert len(lines) == 1, "片段外引用绝不能被提升为独立条目"
    assert "[回复(片段外) " in lines[0]
    assert "\\n" in lines[0]
    assert "\n" not in lines[0]
    assert len(lines[0]) < 500


def test_mixed_references_mark_every_in_segment_target_and_one_excerpt() -> None:
    """片段外引用在前时不得提前中断，后续片段内引用仍必须标注。"""
    target = _member(speaker="小红", user_id="10002", message_id="900002")
    reply = _member(
        message_id="900003",
        body="收到",
        timestamp=_ts(0, 17),
        references=("800000", "900002"),
        reference_excerpt="旧话一句",
    )

    line = render_segment([target, reply]).split("\n")[1]

    assert "[回复 小红 (QQ:10002)]" in line
    assert "[回复(片段外) 旧话一句]" in line
    assert line.endswith("[回复 小红 (QQ:10002)] [回复(片段外) 旧话一句] 收到")


def test_in_segment_reference_markers_are_deduplicated_in_reference_order() -> (
    None
):
    first = _member(speaker="小红", user_id="10002", message_id="900002")
    second = _member(
        speaker="小兰",
        user_id="10003",
        body="我也在",
        timestamp=_ts(0, 16),
        message_id="900004",
    )
    reply = _member(
        message_id="900005",
        body="收到",
        timestamp=_ts(0, 17),
        # 同一说话人经事件标识与消息标识重复命中，另有第二个引用目标。
        references=("900002", "user:900002", "900004", "900002"),
    )

    line = render_segment([first, second, reply]).split("\n")[2]

    assert line.endswith(
        "[回复 小红 (QQ:10002)] [回复 小兰 (QQ:10003)] 收到"
    )


def test_truncated_excerpt_never_leaves_a_dangling_escape_sequence() -> None:
    """先截断原文再转义：换行恰好落在切点上也只留完整的 ``\\n``。"""
    excerpt = "长" * 118 + "\n" + "尾" * 50
    reply = _member(
        message_id="900006",
        body="接着上面说",
        references=("800000",),
        reference_excerpt=excerpt,
    )

    line = render_segment([reply])

    assert line.count("\\") == line.count("\\n"), "不得出现不进转义的孤立反向斜杠"
    assert "\\…" not in line


def test_bounded_single_line_helper_is_the_shared_inline_text_bound() -> None:
    """行内文本的唯一有界单行构造入口：有界、单行、不切坏转义。"""
    assert bounded_single_line("a\r\nb\x00c") == "a\\nbc", "NUL 被剔除、换行被转义"
    assert len(bounded_single_line("正" * 400)) == INLINE_TEXT_LIMIT
    assert len(bounded_single_line(("正" * 58 + "\n") * 4)) <= INLINE_TEXT_LIMIT
    escaped = bounded_single_line(("正" * 58 + "\n") * 4)
    assert escaped.count("\\") == escaped.count("\\n")
    assert bounded_single_line("正" * 20, 10) == "正" * 9 + "…"



def test_image_placeholders_cover_bare_described_and_text_image_messages() -> None:
    bare = _member(message_id="900006", body="", image_present=True)
    described = _member(
        message_id="900007",
        body="",
        timestamp=_ts(0, 16),
        image_present=True,
        image_description="一只橘猫\n趴着",
    )
    mixed = _member(
        message_id="900008",
        body="看这个",
        timestamp=_ts(0, 17),
        image_present=True,
        image_description="一只橘猫",
    )

    content = render_segment([bare, described, mixed])

    assert content.split("\n") == [
        "[2026-12-07 00:15:00+08:00] 小明 (QQ:10001): [图片]",
        "[2026-12-07 00:16:00+08:00] 小明 (QQ:10001): [图片: 一只橘猫\\n趴着]",
        "[2026-12-07 00:17:00+08:00] 小明 (QQ:10001): 看这个 [图片: 一只橘猫]",
    ]


def test_context_declares_group_speakers_role_and_escaping() -> None:
    context = build_segment_context("700100", role_name="小鞠知花")

    assert "700100" in context
    assert "多人群聊" in context
    assert "(QQ:账号)" in context
    assert "(角色)" in context
    assert "小鞠知花" in context
    assert "\\n" in context
    assert "\x00" not in context


def test_context_escapes_group_and_role_names_single_line() -> None:
    context = build_segment_context("7\n00100", role_name="小鞠\n知花")

    assert "7\\n00100" in context
    assert "小鞠\\n知花" in context
    assert "700100" not in context


def test_source_id_is_deterministic_over_group_and_ordered_event_keys() -> None:
    entries = [_member(message_id="900001"), _member(message_id="900002")]

    first = segment_source_id("700100", entries)
    second = segment_source_id("700100", entries)
    reversed_order = segment_source_id("700100", list(reversed(entries)))
    other_group = segment_source_id("700101", entries)

    assert first == second
    assert first != reversed_order
    assert first != other_group
    assert first.startswith("segment:700100:")
    material = "user:900001\x1fuser:900002"
    assert first == (
        "segment:700100:" + hashlib.sha256(material.encode("utf-8")).hexdigest()
    )


def test_entry_line_bytes_accounts_for_the_rendered_utf8_line() -> None:
    entry = _member(body="你好")

    assert entry_line_bytes(entry) >= len(
        "[2026-12-07 00:15:00+08:00] 小明 (QQ:10001): 你好".encode()
    )


def test_entry_payload_round_trips_strictly() -> None:
    entry = _member(
        image_present=True,
        image_description="橘猫",
        references=("800000",),
        reference_excerpt="旧话",
    )

    assert ConversationEntry.from_json(entry.to_json()) == entry
    with pytest.raises(ValueError):
        ConversationEntry.from_json({**entry.to_json(), "extra": 1})
    with pytest.raises(ValueError):
        ConversationEntry.from_json({**entry.to_json(), "kind": "unknown"})
