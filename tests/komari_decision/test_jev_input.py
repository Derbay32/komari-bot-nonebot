"""TSK-250 验收 —— 判定输入纯函数的直接单元测试。

``jev_input`` 只做纯输入工作：普通正文过滤、HMAC 代号和引用图遍历。这些用例
直接驱动公开函数，不经过判定引擎、数据库或 Redis：

- ``judge_ordinary_message``：空正文、纯符号、整段重复与 50 码点边界；
- ``DecisionPseudonymizer``：盐长度、稳定代号与作用域隔离；
- ``ReferenceResolver``：多跳链、共享节点去重、循环、跨群/身份/未来节点拒绝、
  已知引用池、缺失与不可读、单一时钟截止、图片描述脱敏与守卫撤销。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from komari_bot.decision.jev import DecisionMessage, EventIdentity
from komari_bot.plugins.komari_decision.services.jev_input import (
    MAX_TARGET_CODEPOINTS,
    AdmissionRevokedError,
    DecisionPseudonymizer,
    ExecutionGuard,
    FrozenDecisionInput,
    ReferenceReader,
    ReferenceResolver,
    TaskRevokedError,
    judge_ordinary_message,
)

NOW = datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC)
CUTOFF = NOW
MEDIA_PAYLOAD = "iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAAA"


def unique_body(length: int) -> str:
    """生成 ``length`` 个互不相同的 CJK 码点（不会被整段重复规则命中）。"""
    return "".join(chr(0x4E00 + index) for index in range(length))


# ------------------------------ 普通正文过滤 ------------------------------


@pytest.mark.parametrize(
    "text",
    ["", "   ", "\n\t  \n"],
    ids=["empty", "spaces", "whitespace"],
)
def test_empty_body_is_filtered(text: str) -> None:
    """AC：空正文或只有空白在过滤阶段终结。"""
    verdict = judge_ordinary_message(text=text, aliases=[])

    assert verdict.filtered is True
    assert verdict.reason == "filtered"


@pytest.mark.parametrize(
    "text",
    ["!!!???", "。。。！？", "🎉🎉🎉", "----"],
    ids=["ascii-symbols", "cjk-punctuation", "emoji", "dashes"],
)
def test_pure_symbol_body_is_filtered(text: str) -> None:
    """AC：没有任何字母数字的正文在过滤阶段终结。"""
    assert judge_ordinary_message(text=text, aliases=[]).filtered is True


@pytest.mark.parametrize(
    "text",
    ["abcabcabc", "重复重复重复", "123123123", "ababab", "12" * 3],
    ids=["letters", "cjk", "digits", "two-unit", "digit-pairs"],
)
def test_whole_body_repetition_is_filtered(text: str) -> None:
    """AC：整段正文是同一片段连续三次以上的完全重复时过滤（数字同样适用）。"""
    assert judge_ordinary_message(text=text, aliases=[]).filtered is True


@pytest.mark.parametrize(
    "text",
    ["abcabcxyz", "今天天气不错", "今天值班吗？", "12 apples"],
    ids=["partial-repeat", "cjk-sentence", "question", "mixed"],
)
def test_partial_repetition_is_not_filtered(text: str) -> None:
    """AC：局部重复不是整段重复，长度合格就继续判定。"""
    verdict = judge_ordinary_message(text=text, aliases=[])

    assert verdict.filtered is False
    assert verdict.reason == ""


def test_exactly_max_codepoints_is_not_filtered() -> None:
    """AC：恰好 50 码点不因长度过滤。"""
    body = unique_body(MAX_TARGET_CODEPOINTS)

    assert len(body) == MAX_TARGET_CODEPOINTS
    assert judge_ordinary_message(text=body, aliases=[]).filtered is False


def test_one_past_max_codepoints_is_filtered_without_alias() -> None:
    """AC：51 码点且没有称呼命中时按长度过滤。"""
    body = unique_body(MAX_TARGET_CODEPOINTS + 1)

    assert judge_ordinary_message(text=body, aliases=[]).filtered is True


def test_alias_exception_allows_over_length_body() -> None:
    """AC：称呼名单命中提供长度例外（不代表获得回应资格）。"""
    body = "小鞠" + "啊" * (MAX_TARGET_CODEPOINTS - 1)
    assert len(body) == MAX_TARGET_CODEPOINTS + 1

    assert judge_ordinary_message(text=body, aliases=["小鞠"]).filtered is False
    assert judge_ordinary_message(text=body, aliases=["小鞠知花"]).filtered is True


def test_length_check_uses_stripped_body() -> None:
    """AC：长度按去掉首尾空白后的码点计算。"""
    body = "  " + unique_body(MAX_TARGET_CODEPOINTS) + "  "

    assert judge_ordinary_message(text=body, aliases=[]).filtered is False


# ------------------------------ HMAC 代号 ------------------------------


@pytest.mark.parametrize("length", [0, 31, 33, 64])
def test_pseudonymizer_requires_32_byte_salt(length: int) -> None:
    """AC：代号盐必须是 32 字节。"""
    with pytest.raises(ValueError, match="32"):
        DecisionPseudonymizer(b"k" * length)


def test_pseudonymizer_is_deterministic_and_scoped() -> None:
    """AC：代号稳定，并按协议、账号、群与成员/消息隔离。"""
    pseudonymizer = DecisionPseudonymizer(b"k" * 32)

    def speaker(**overrides: str) -> str:
        values = {
            "protocol": "onebot_v11",
            "account_id": "acct-1",
            "group_id": "group-1",
            "sender_id": "user-1",
        }
        values.update(overrides)
        return pseudonymizer.speaker(**values)

    baseline = speaker()
    assert baseline == speaker()
    assert baseline.startswith("speaker-")
    assert speaker(group_id="group-2") != baseline
    assert speaker(account_id="acct-2") != baseline
    assert speaker(protocol="qq_official") != baseline
    assert speaker(sender_id="user-2") != baseline


def test_pseudonymizer_never_leaks_raw_identifiers() -> None:
    """AC：代号不包含任何原始平台标识。"""
    pseudonymizer = DecisionPseudonymizer(b"k" * 32)

    alias = pseudonymizer.speaker(
        protocol="onebot_v11",
        account_id="acct-raw-9",
        group_id="group-raw-9",
        sender_id="user-raw-9",
    )
    message_alias = pseudonymizer.message(
        protocol="onebot_v11",
        account_id="acct-raw-9",
        group_id="group-raw-9",
        message_id="message-raw-9",
    )

    assert alias.startswith("speaker-")
    assert message_alias.startswith("msg-")
    for raw in ("acct-raw-9", "group-raw-9", "user-raw-9", "message-raw-9"):
        assert raw not in alias
        assert raw not in message_alias


def test_message_aliases_are_scoped_and_stable() -> None:
    """AC：消息代号同样稳定，并按协议/账号/群隔离。"""
    pseudonymizer = DecisionPseudonymizer(b"k" * 32)

    baseline = pseudonymizer.message(
        protocol="onebot_v11",
        account_id="acct-1",
        group_id="group-1",
        message_id="m-1",
    )
    assert baseline == pseudonymizer.message(
        protocol="onebot_v11",
        account_id="acct-1",
        group_id="group-1",
        message_id="m-1",
    )
    assert baseline != pseudonymizer.message(
        protocol="onebot_v11",
        account_id="acct-1",
        group_id="group-2",
        message_id="m-1",
    )


# ------------------------------ 引用图 ------------------------------

IDENTITY = EventIdentity(
    protocol="onebot_v11",
    account_id="acct-ref",
    group_id="group-ref",
    message_id="target",
)
PSEUDONYMIZER = DecisionPseudonymizer(b"r" * 32)


def make_message(
    message_id: str,
    *,
    text: str | None = None,
    reference_ids: tuple[str, ...] = (),
    group_id: str = IDENTITY.group_id,
    timestamp: datetime = NOW,
    image_present: bool = False,
    image_description: str | None = None,
    sender_id: str = "user-1",
) -> DecisionMessage:
    """构造一条判定消息（默认与测试身份同群、时间不晚于截止）。"""
    return DecisionMessage(
        message_id=message_id,
        group_id=group_id,
        sender_id=sender_id,
        text=text if text is not None else f"正文-{message_id}",
        timestamp=timestamp,
        reference_ids=reference_ids,
        image_present=image_present,
        image_description=image_description,
    )


def alias_for(message_id: str) -> str:
    """与解析器一致的稳定消息代号，用于断言缺失引用标记。"""
    return PSEUDONYMIZER.message(
        protocol=IDENTITY.protocol,
        account_id=IDENTITY.account_id,
        group_id=IDENTITY.group_id,
        message_id=message_id,
    )


class RecordingReader:
    """记录补取顺序的引用读取器；未登记的消息返回 ``None``。"""

    def __init__(self, messages: dict[str, DecisionMessage]) -> None:
        self._messages = messages
        self.calls: list[str] = []

    async def __call__(
        self, identity: EventIdentity, message_id: str
    ) -> DecisionMessage | None:
        del identity
        self.calls.append(message_id)
        return self._messages.get(message_id)


def reader_from(messages: dict[str, DecisionMessage]) -> RecordingReader:
    return RecordingReader(messages)


async def resolve(
    *,
    target: DecisionMessage,
    reader: ReferenceReader,
    recent: list[DecisionMessage] | None = None,
    known_references: list[DecisionMessage] | None = None,
    deadline: float | None = None,
    guard: ExecutionGuard | None = None,
    cutoff: datetime = CUTOFF,
) -> FrozenDecisionInput:
    loop = asyncio.get_running_loop()

    async def _allow() -> None:
        return None

    return await ReferenceResolver(
        identity=IDENTITY,
        reader=reader,
        guard=guard or _allow,
        pseudonymizer=PSEUDONYMIZER,
        deadline=loop.time() + 1.0 if deadline is None else deadline,
        cutoff=cutoff,
        clock=loop.time,
    ).resolve(
        target=target,
        recent=recent or [],
        known_references=known_references or [],
    )


def conversation(state: dict[str, Any]) -> dict[str, Any]:
    return state["untrusted_group_conversation"]


def messages_by_alias(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return conversation(state)["messages"]


@pytest.mark.asyncio
async def test_multi_hop_reference_chain_is_resolved_once() -> None:
    """AC：多层引用链都被补取，每层只序列化一次。"""
    reader = reader_from(
        {
            "ref-1": make_message("ref-1", reference_ids=("ref-2",)),
            "ref-2": make_message("ref-2"),
        }
    )
    target = make_message("target", reference_ids=("ref-1",))

    frozen = await resolve(target=target, reader=reader)

    assert frozen.references.complete is True
    assert frozen.references.resolved_count == 2
    assert frozen.references.missing_count == 0
    assert frozen.references.cycle_count == 0
    rendered = messages_by_alias(frozen.state)
    assert rendered[alias_for("ref-1")]["references"] == [alias_for("ref-2")]
    assert rendered[alias_for("ref-2")]["references"] == []
    assert conversation(frozen.state)["target"] == alias_for("target")


@pytest.mark.asyncio
async def test_shared_dag_node_is_reused_without_cycle() -> None:
    """AC：共享引用节点复用同一次补取，不被误判为循环。"""
    reader = reader_from(
        {
            "left": make_message("left", reference_ids=("shared",)),
            "right": make_message("right", reference_ids=("shared",)),
            "shared": make_message("shared"),
        }
    )
    target = make_message("target", reference_ids=("left", "right"))

    frozen = await resolve(target=target, reader=reader)

    assert frozen.references.complete is True
    assert frozen.references.cycle_count == 0
    assert frozen.references.resolved_count == 3
    assert reader.calls.count("shared") == 1


@pytest.mark.asyncio
async def test_direct_self_reference_is_a_cycle() -> None:
    """AC：目标直接引用自己按循环处理，且不再补取。"""
    reader = reader_from({})
    target = make_message("target", reference_ids=("target",))

    frozen = await resolve(target=target, reader=reader)

    assert frozen.references.cycle_count == 1
    assert frozen.references.complete is False
    assert frozen.references.resolved_count == 0
    assert reader.calls == []


@pytest.mark.asyncio
async def test_indirect_reference_cycle_is_detected() -> None:
    """AC：间接指回活动路径的引用按循环处理。"""
    reader = reader_from(
        {
            "a": make_message("a", reference_ids=("b",)),
            "b": make_message("b", reference_ids=("a",)),
        }
    )
    target = make_message("target", reference_ids=("a",))

    frozen = await resolve(target=target, reader=reader)

    assert frozen.references.cycle_count == 1
    assert frozen.references.complete is False
    assert frozen.references.resolved_count == 2


@pytest.mark.parametrize(
    "returned",
    [
        make_message("ref-1", group_id="other-group"),
        make_message("another-id"),
        make_message("ref-1", timestamp=CUTOFF + timedelta(seconds=1)),
    ],
    ids=["cross-group", "mismatched-id", "future-cutoff"],
)
@pytest.mark.asyncio
async def test_unacceptable_reference_is_marked_missing(
    returned: DecisionMessage,
) -> None:
    """AC：跨群、身份不符或未来节点只记缺失，不保留返回正文。"""
    reader = reader_from({"ref-1": returned})
    target = make_message("target", reference_ids=("ref-1",))

    frozen = await resolve(target=target, reader=reader)

    assert frozen.references.complete is False
    assert frozen.references.missing_count == 1
    assert frozen.references.resolved_count == 0
    rendered = messages_by_alias(frozen.state)
    assert alias_for("ref-1") not in rendered
    assert rendered[alias_for("target")]["unresolved_references"] == [
        alias_for("ref-1")
    ]


@pytest.mark.asyncio
async def test_known_reference_pool_only_enters_when_referenced() -> None:
    """AC：调用方自带原文只进入查找池；没有显式引用边触达就不提交。"""
    pooled = make_message("known-1")
    reader = reader_from({})
    target = make_message("target")

    frozen = await resolve(target=target, reader=reader, known_references=[pooled])

    assert alias_for("known-1") not in messages_by_alias(frozen.state)
    assert reader.calls == []

    referenced = await resolve(
        target=make_message("target-2", reference_ids=("known-1",)),
        reader=reader,
        known_references=[pooled],
    )

    assert alias_for("known-1") in messages_by_alias(referenced.state)
    assert referenced.references.complete is True
    assert reader.calls == []


@pytest.mark.asyncio
async def test_missing_reference_is_marked_without_aborting() -> None:
    """AC：不可读引用只留稳定缺失标记，不让单点故障变成判定失败。"""
    reader = reader_from({})
    target = make_message("target", reference_ids=("ref-1", "ref-2"))

    frozen = await resolve(target=target, reader=reader)

    assert frozen.references.complete is False
    assert frozen.references.missing_count == 2
    rendered = messages_by_alias(frozen.state)
    assert rendered[alias_for("target")]["unresolved_references"] == [
        alias_for("ref-1"),
        alias_for("ref-2"),
    ]


@pytest.mark.asyncio
async def test_reference_chain_shares_one_monotonic_deadline() -> None:
    """AC：整条引用链共享一个截止；到期后不再发起剩余补取。"""
    loop = asyncio.get_running_loop()

    target = make_message("target", reference_ids=("ref-1", "ref-2"))
    calls: list[str] = []
    messages = {"ref-1": make_message("ref-1")}

    async def counting_reader(
        identity: EventIdentity, message_id: str
    ) -> DecisionMessage | None:
        del identity
        calls.append(message_id)
        await asyncio.sleep(0.2)
        return messages.get(message_id)

    frozen = await resolve(
        target=target,
        reader=counting_reader,
        deadline=loop.time() + 0.05,
    )

    assert frozen.references.timed_out is True
    assert frozen.references.complete is False
    assert calls == ["ref-1"]


@pytest.mark.asyncio
async def test_image_description_is_sanitized_but_presence_is_kept() -> None:
    """AC：图片描述按媒体字段脱敏；``present`` 与普通描述保持原样。"""
    reader = reader_from(
        {
            "ref-1": make_message(
                "ref-1",
                image_present=True,
                image_description=f"data:image/png;base64,{MEDIA_PAYLOAD}",
            )
        }
    )
    target = make_message(
        "target",
        reference_ids=("ref-1",),
        image_present=True,
        image_description="一张值班表的截图",
    )

    frozen = await resolve(target=target, reader=reader)

    rendered = messages_by_alias(frozen.state)
    target_images = rendered[alias_for("target")]["images"]
    assert target_images == {
        "present": True,
        "known_description": "一张值班表的截图",
    }
    referenced_images = rendered[alias_for("ref-1")]["images"]
    assert referenced_images["present"] is True
    assert referenced_images["known_description"] == "[已移除媒体内容]"
    assert MEDIA_PAYLOAD not in str(frozen.state)


@pytest.mark.parametrize("error", [AdmissionRevokedError, TaskRevokedError])
@pytest.mark.asyncio
async def test_guard_revocation_propagates(
    error: type[Exception],
) -> None:
    """AC：引用补取前的守卫撤销按原异常传播，不被当作缺失。"""

    async def guard() -> None:
        raise error

    reader = reader_from({"ref-1": make_message("ref-1")})
    target = make_message("target", reference_ids=("ref-1",))

    with pytest.raises(error):
        await resolve(target=target, reader=reader, guard=guard)

    assert reader.calls == []


@pytest.mark.asyncio
async def test_recent_window_is_part_of_the_timeline() -> None:
    """AC：近期窗口与目标一起构成时间线；近期正文只登记一次。"""
    reader = reader_from({})
    recent = make_message("recent-1")
    target = make_message("target")

    frozen = await resolve(target=target, reader=reader, recent=[recent])

    rendered = messages_by_alias(frozen.state)
    assert conversation(frozen.state)["timeline"] == [
        alias_for("recent-1"),
        alias_for("target"),
    ]
    assert alias_for("recent-1") in rendered
    assert frozen.references.complete is True
    assert reader.calls == []
