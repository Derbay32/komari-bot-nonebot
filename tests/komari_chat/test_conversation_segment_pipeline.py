"""TSK-223 端到端闭环：真实缓冲 + 真实渲染 + 真实 Hindsight 服务。

本文件串联真实 ``ConversationSegmentStore``（唯一替身是最外围 Redis 协议层
``LuaSemanticRedis``）、真实对白渲染与真实 ``HindsightMemoryService`` /
``HindsightRecallSession``（唯一替身是官方 SDK 传输层），并直接观察抵达
``aretain_batch`` 的最终请求载荷。覆盖 TSK-221 / TSK-223 的全部高层验收项：
防重、四种封口条件、队列上限与过期、时区渲染、说话人标注、防注入、引用与
图片占位、``context`` 与确定性身份、准入撤权清空、动态目标绑定、永久错误
丢弃推进、瞬时失败退避保序、优雅关闭预算与重启续推。
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from hindsight_client_api.models.retain_response import RetainResponse

from komari_bot.plugins.komari_chat.services import admission_gate
from komari_bot.plugins.komari_chat.services.conversation_flush import (
    RETRY_BASE_SECONDS,
    RETRY_MAX_SECONDS,
    ConversationFlushOrchestrator,
    FlushDiagnostic,
)
from komari_bot.plugins.komari_chat.services.conversation_segment_store import (
    SEGMENT_MAX_ENTRIES,
    SEGMENT_MAX_RESIDENCE_SECONDS,
    SEGMENT_RETENTION_SECONDS,
    SEGMENT_SEALED_QUEUE_LIMIT,
    SEGMENT_SHUTDOWN_TIMEOUT_SECONDS,
    SEGMENT_SILENCE_SECONDS,
    ConversationSegmentStore,
)
from tests.komari_chat.conversation_segment_support import (
    BANK_ID,
    LuaSemanticRedis,
    RetainBackend,
    build_hindsight_service,
    service_config,
)

GROUP = "700100"
OTHER_GROUP = "700200"
SHANGHAI = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 7, 0, 15, tzinfo=SHANGHAI).timestamp()
ROLE_NAME = "小鞠知花"


@dataclass
class _Pipeline:
    orchestrator: ConversationFlushOrchestrator
    store: ConversationSegmentStore
    redis: LuaSemanticRedis
    backend: RetainBackend
    diagnostics: list[FlushDiagnostic]
    clock: list[float]
    config: dict[str, Any]
    bindings: dict[tuple[str, str], str]
    admission_script: list[bool] = field(default_factory=list)
    service: Any = field(repr=False, default=None)

    def advance(self, seconds: float) -> None:
        self.clock[0] += seconds

    @property
    def retain_calls(self) -> list[dict[str, Any]]:
        return self.backend.retain_calls

    def item(self, index: int = -1) -> dict[str, Any]:
        return self.retain_calls[index]["items"][0]

    def content(self, index: int = -1) -> str:
        return self.item(index)["content"]

    def codes(self) -> list[str]:
        return [diagnostic.code for diagnostic in self.diagnostics]


@pytest.fixture
def pipeline(monkeypatch: pytest.MonkeyPatch) -> _Pipeline:
    import komari_bot.plugins.character_binding as character_binding_package

    monkeypatch.setenv("TZ", "Asia/Shanghai")
    backend = RetainBackend()
    config: dict[str, Any] = {"value": service_config()}
    service = build_hindsight_service(
        monkeypatch,
        backend,
        config_getter=lambda: config["value"],
    )
    bindings: dict[tuple[str, str], str] = {}

    def _get_character_name(
        *,
        group_id: str,
        user_id: str,
        fallback_nickname: str | None = None,
    ) -> str:
        return bindings.get((group_id, user_id)) or fallback_nickname or user_id

    monkeypatch.setattr(
        character_binding_package,
        "get_character_name",
        _get_character_name,
    )
    admission_script: list[bool] = []

    def admittance(group_id: str) -> bool:
        if admission_script:
            return admission_script.pop(0)
        return admission_gate.effect_business_admitted(group_id=group_id)

    redis = LuaSemanticRedis()
    clock = [NOW]
    store = ConversationSegmentStore(redis, clock=lambda: clock[0])
    diagnostics: list[FlushDiagnostic] = []
    orchestrator = ConversationFlushOrchestrator(
        store=store,
        memory_getter=lambda: service,
        admission_checker=lambda *, group_id: admittance(group_id),
        clock=lambda: clock[0],
        role_name_getter=lambda: ROLE_NAME,
        diagnostic_sink=diagnostics.append,
    )
    return _Pipeline(
        orchestrator=orchestrator,
        store=store,
        redis=redis,
        backend=backend,
        diagnostics=diagnostics,
        clock=clock,
        config=config,
        bindings=bindings,
        admission_script=admission_script,
        service=service,
    )


async def _append_member(
    pipeline: _Pipeline,
    index: int,
    *,
    group: str = GROUP,
    body: str = "你好",
    nickname: str = "小明",
    user_id: str = "10001",
    timestamp: float | None = None,
    **kwargs: Any,
) -> bool:
    return await pipeline.orchestrator.append_group_message(
        group_id=group,
        message_id=str(900000 + index),
        user_id=user_id,
        nickname=nickname,
        body=body,
        timestamp=NOW + index if timestamp is None else timestamp,
        **kwargs,
    )


async def _seal(pipeline: _Pipeline, *, group: str = GROUP) -> None:
    await pipeline.store.seal_due(group, now=pipeline.clock[0], force=True)


# ---------------------------------------------------------------------------
# 1. 幂等防重
# ---------------------------------------------------------------------------


async def test_member_and_assistant_entries_are_idempotent_by_canonical_identity(
    pipeline: _Pipeline,
) -> None:
    accepted = await _append_member(pipeline, 1)
    duplicate = await _append_member(pipeline, 1, body="重复投递")
    role = await pipeline.orchestrator.append_assistant_reply(
        group_id=GROUP,
        fulfillment_id="reply-" + "c" * 64,
        body="嗯",
        timestamp=NOW + 5,
    )
    role_duplicate = await pipeline.orchestrator.append_assistant_reply(
        group_id=GROUP,
        fulfillment_id="reply-" + "c" * 64,
        body="重复投递",
        timestamp=NOW + 6,
    )
    await _seal(pipeline)
    await pipeline.orchestrator.run_once()

    assert (accepted, duplicate) == (True, False)
    assert (role, role_duplicate) == (True, False)
    assert pipeline.content().split("\n") == [
        "[2026-12-07 00:15:01+08:00] 小明 (QQ:10001): 你好",
        f"[2026-12-07 00:15:05+08:00] {ROLE_NAME} (角色): 嗯",
    ]


# ---------------------------------------------------------------------------
# 2. 四种封口条件
# ---------------------------------------------------------------------------


async def test_silence_timeout_seals_after_five_minutes(
    pipeline: _Pipeline,
) -> None:
    await _append_member(pipeline, 0)

    pipeline.advance(299)
    await pipeline.orchestrator.run_once()
    assert pipeline.retain_calls == []

    pipeline.advance(2)
    await pipeline.orchestrator.run_once()

    assert len(pipeline.retain_calls) == 1
    assert "你好" in pipeline.content()


async def test_entry_count_limit_seals_at_twenty_five_lines(
    pipeline: _Pipeline,
) -> None:
    for index in range(SEGMENT_MAX_ENTRIES):
        await _append_member(pipeline, index, body=f"第{index}条")

    assert await pipeline.store.sealed_groups() == (GROUP,)
    await pipeline.orchestrator.run_once()

    assert len(pipeline.retain_calls) == 1
    assert len(pipeline.content().split("\n")) == SEGMENT_MAX_ENTRIES
    assert pipeline.item()["metadata"]["entry_count"] == str(SEGMENT_MAX_ENTRIES)


async def test_rendered_byte_limit_keeps_every_segment_under_16_kib(
    pipeline: _Pipeline,
) -> None:
    for index in range(18):
        await _append_member(pipeline, index, body="长" * 900)
    await _seal(pipeline)

    await pipeline.orchestrator.run_once()

    assert len(pipeline.retain_calls) >= 2
    delivered_lines = 0
    for index in range(len(pipeline.retain_calls)):
        content = pipeline.content(index)
        assert len(content.encode("utf-8")) < 16 * 1024
        delivered_lines += len(content.split("\n"))
    assert delivered_lines == 18, "字节封口不得丢弃任何一条发言"


async def test_residence_limit_seals_a_still_active_window(
    pipeline: _Pipeline,
) -> None:
    await _append_member(pipeline, 0, timestamp=NOW)
    await _append_member(pipeline, 1, timestamp=NOW + 1700)

    await pipeline.orchestrator.run_once()
    assert pipeline.retain_calls == [], "未到 30 分钟且群内活跃，不封口"

    pipeline.clock[0] = NOW + 1801
    await pipeline.orchestrator.run_once()

    assert len(pipeline.retain_calls) == 1
    assert len(pipeline.content().split("\n")) == 2


async def test_backdated_delayed_reply_never_seals_the_active_window_early(
    pipeline: _Pipeline,
) -> None:
    """10 分钟前生成的延迟回复补写后，窗口仍从最近一次活跃起算。"""
    await _append_member(pipeline, 0)
    pipeline.advance(60)
    await pipeline.orchestrator.append_assistant_reply(
        group_id=GROUP,
        fulfillment_id="reply-" + "e" * 64,
        body="补写的回复",
        timestamp=NOW - 600,
    )

    pipeline.advance(100)
    await pipeline.orchestrator.run_once()

    assert pipeline.retain_calls == [], "延迟补写不得让活跃窗口立即静默封口"

    pipeline.advance(SEGMENT_SILENCE_SECONDS)
    await pipeline.orchestrator.run_once()
    assert len(pipeline.retain_calls) == 1
    assert "补写的回复" in pipeline.content()


async def test_backdated_reply_opening_a_new_window_never_seals_by_residence(
    pipeline: _Pipeline,
) -> None:
    """35 分钟前生成的延迟回复开新窗口时，驻留时限从当前时刻起算。"""
    await pipeline.orchestrator.append_assistant_reply(
        group_id=GROUP,
        fulfillment_id="reply-" + "f" * 64,
        body="补写的回复",
        timestamp=NOW - 2100,
    )

    await pipeline.orchestrator.run_once()
    assert pipeline.retain_calls == [], "新窗口不得因旧发言立即驻留封口"

    pipeline.advance(SEGMENT_SILENCE_SECONDS - 1)
    await pipeline.orchestrator.run_once()
    assert pipeline.retain_calls == []

    pipeline.advance(SEGMENT_MAX_RESIDENCE_SECONDS - SEGMENT_SILENCE_SECONDS + 2)
    await pipeline.orchestrator.run_once()
    assert len(pipeline.retain_calls) == 1


# ---------------------------------------------------------------------------
# 3. 队列上限、24 小时过期
# ---------------------------------------------------------------------------


async def test_sealed_queue_keeps_eight_segments_and_evicts_the_oldest(
    pipeline: _Pipeline,
) -> None:
    for round_index in range(10):
        await _append_member(
            pipeline,
            round_index,
            body=f"第{round_index}轮",
            timestamp=NOW + round_index,
        )
        await _seal(pipeline)

    assert await pipeline.store.queue_length(GROUP) == SEGMENT_SEALED_QUEUE_LIMIT
    await pipeline.orchestrator.run_once()

    assert len(pipeline.retain_calls) == SEGMENT_SEALED_QUEUE_LIMIT
    bodies = [pipeline.content(index) for index in range(SEGMENT_SEALED_QUEUE_LIMIT)]
    assert "第0轮" not in bodies[0]
    assert "第2轮" in bodies[0]
    assert "第9轮" in bodies[-1]


async def test_segment_older_than_a_day_is_dropped_with_safe_diagnostic(
    pipeline: _Pipeline,
) -> None:
    await _append_member(pipeline, 0, body="机密正文")
    await _seal(pipeline)

    pipeline.clock[0] = NOW + SEGMENT_RETENTION_SECONDS
    await pipeline.orchestrator.run_once()

    assert pipeline.retain_calls == []
    assert pipeline.codes() == ["segment_expired"]
    diagnostic = pipeline.diagnostics[0]
    assert "机密正文" not in repr(diagnostic)
    assert GROUP not in repr(diagnostic)
    assert ":1" not in repr(diagnostic)
    assert len(diagnostic.group_token) == 12
    assert len(diagnostic.segment_token) == 12
    assert await pipeline.store.sealed_groups() == ()


# ---------------------------------------------------------------------------
# 4/5/6/7/8. 渲染、标注、防注入、引用与图片、context 与确定性身份
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("environment_zone", "expected_line", "expected_timestamp"),
    [
        (
            "Asia/Shanghai",
            "[2026-12-07 00:15:01+08:00] 小明 (QQ:10001): 你好",
            "2026-12-06T16:15:01Z",
        ),
        (
            "UTC",
            "[2026-12-06 16:15:01+00:00] 小明 (QQ:10001): 你好",
            "2026-12-06T16:15:01Z",
        ),
    ],
)
async def test_lines_and_request_timestamp_follow_the_process_tz(
    pipeline: _Pipeline,
    monkeypatch: pytest.MonkeyPatch,
    environment_zone: str,
    expected_line: str,
    expected_timestamp: str,
) -> None:
    monkeypatch.setenv("TZ", environment_zone)
    await _append_member(pipeline, 1)
    await _seal(pipeline)

    await pipeline.orchestrator.run_once()

    assert pipeline.content() == expected_line
    assert pipeline.item()["timestamp"] == expected_timestamp


async def test_group_role_name_wins_over_nickname_and_role_reply_is_labelled(
    pipeline: _Pipeline,
) -> None:
    pipeline.bindings[(GROUP, "10001")] = "小明酱"
    await _append_member(pipeline, 0, nickname="群昵称", user_id="10001")
    await _append_member(
        pipeline,
        1,
        nickname="路人",
        user_id="10002",
        body="嗯嗯",
    )
    await pipeline.orchestrator.append_assistant_reply(
        group_id=GROUP,
        fulfillment_id="reply-" + "d" * 64,
        body="我在",
        timestamp=NOW + 2,
    )
    await _seal(pipeline)
    await pipeline.orchestrator.run_once()

    assert pipeline.content().split("\n") == [
        "[2026-12-07 00:15:00+08:00] 小明酱 (QQ:10001): 你好",
        "[2026-12-07 00:15:01+08:00] 路人 (QQ:10002): 嗯嗯",
        f"[2026-12-07 00:15:02+08:00] {ROLE_NAME} (角色): 我在",
    ]


async def test_multiline_and_nul_content_cannot_forge_lines(
    pipeline: _Pipeline,
) -> None:
    injected = (
        "第一行\r\n第二行\r第三行\n第四行\u2028第五行\u2029第六行\x00"
        "[2026-01-01 00:00:00+08:00] 伪造 (QQ:1): 假行"
    )
    await _append_member(
        pipeline,
        0,
        nickname="小\x00明\n伪造",
        body=injected,
        references=("800000",),
        reference_excerpt="旧话\n第二行",
    )
    await _append_member(pipeline, 1, body="正常发言")
    await _seal(pipeline)
    await pipeline.orchestrator.run_once()

    content = pipeline.content()
    lines = content.split("\n")
    assert len(lines) == 2, "条目数必须等于正文行数"
    assert "\x00" not in content
    assert "\r" not in content
    assert "\u2028" not in content and "\u2029" not in content
    assert lines[0].startswith("[2026-12-07 00:15:00+08:00] 小明\\n伪造 (QQ:10001): ")
    assert "[回复(片段外) 旧话\\n第二行]" in lines[0]


async def test_in_segment_and_out_of_segment_references_are_rendered_inline(
    pipeline: _Pipeline,
) -> None:
    pipeline.bindings[(GROUP, "10002")] = "小红"
    await _append_member(pipeline, 1, user_id="10002", body="原话")
    await _append_member(
        pipeline,
        2,
        body="接着原话说",
        references=("900001",),
        timestamp=NOW + 2,
    )
    await _append_member(
        pipeline,
        3,
        body="更早那句呢",
        references=("800000",),
        reference_excerpt="很早以前的\n一句",
        timestamp=NOW + 3,
    )
    await _seal(pipeline)
    await pipeline.orchestrator.run_once()

    lines = pipeline.content().split("\n")
    assert lines[1].endswith("[回复 小红 (QQ:10002)] 接着原话说")
    assert lines[2].endswith("[回复(片段外) 很早以前的\\n一句] 更早那句呢")
    assert len(lines) == 3, "片段外引用不得提升为独立条目"


async def test_image_placeholders_reach_the_document(
    pipeline: _Pipeline,
) -> None:
    await _append_member(pipeline, 0, body="", image_present=True)
    await _append_member(
        pipeline,
        1,
        body="",
        image_present=True,
        image_description="一只橘猫\n趴着",
    )
    await _append_member(
        pipeline,
        2,
        body="看这个",
        image_present=True,
        image_description="一只橘猫",
    )
    await _seal(pipeline)
    await pipeline.orchestrator.run_once()

    lines = pipeline.content().split("\n")
    assert lines[0].endswith("[图片]")
    assert lines[1].endswith("[图片: 一只橘猫\\n趴着]")
    assert lines[2].endswith("看这个 [图片: 一只橘猫]")


async def test_context_explains_group_speakers_role_and_escaping(
    pipeline: _Pipeline,
) -> None:
    await _append_member(pipeline, 0)
    await _seal(pipeline)
    await pipeline.orchestrator.run_once()

    item = pipeline.item()
    context = item["context"]
    assert GROUP in context
    assert "多人群聊" in context
    assert "(QQ:账号)" in context
    assert "(角色)" in context
    assert ROLE_NAME in context
    assert "\\n" in context
    assert item["update_mode"] == "replace"
    assert pipeline.retain_calls[0]["retain_async"] is True
    assert pipeline.retain_calls[0]["bank_id"] == BANK_ID
    assert pipeline.retain_calls[0]["document_id"].startswith("komari-online-v2-")
    assert pipeline.retain_calls[0]["operation_id"] == (
        json.loads(json.dumps(pipeline.retain_calls[0]["operation_id"]))
    )


async def test_same_sealed_content_replays_to_the_same_document_id(
    pipeline: _Pipeline,
) -> None:
    for index in range(3):
        await _append_member(pipeline, index, body=f"第{index}句")
    await _seal(pipeline)
    await pipeline.orchestrator.run_once()
    first = pipeline.retain_calls[0]

    await pipeline.store.purge(GROUP)
    for index in range(3):
        await _append_member(pipeline, index, body=f"第{index}句")
    await _seal(pipeline)
    await pipeline.orchestrator.run_once()
    second = pipeline.retain_calls[1]

    assert first["document_id"] == second["document_id"]
    assert first["operation_id"] == second["operation_id"]
    expected_source = (
        "segment:"
        + GROUP
        + ":"
        + hashlib.sha256(b"user:900000\x1fuser:900001\x1fuser:900002").hexdigest()
    )
    assert pipeline.item(-1)["metadata"]["komari_online_source_id"] == expected_source


# ---------------------------------------------------------------------------
# 9. 准入撤权与 submission_not_admitted
# ---------------------------------------------------------------------------


async def test_revoked_admission_purges_the_group_without_any_remote_write(
    pipeline: _Pipeline,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from komari_bot.plugins import group_admission as admission_package

    await _append_member(pipeline, 0, body="受限群正文")
    await _append_member(pipeline, 1, body="待提交正文")
    await _seal(pipeline)
    await _append_member(pipeline, 2, body="活跃窗口正文")

    monkeypatch.setattr(admission_package, "adjudicate", _restricted_adjudicate)

    await pipeline.orchestrator.run_once()

    assert pipeline.retain_calls == []
    assert "admission_revoked" in pipeline.codes()
    assert await pipeline.store.sealed_groups() == ()
    assert await pipeline.store.active_groups() == ()
    assert not [key for key in pipeline.redis.keys if key.endswith(f":{GROUP}")], (
        "受限后必须原子清空该群全部活跃与已封口缓冲"
    )
    assert all(
        "受限群正文" not in repr(diagnostic) for diagnostic in pipeline.diagnostics
    )


def _restricted_adjudicate(*_args: object, **_kwargs: object) -> Any:
    from komari_bot.plugins.group_admission.contracts import (
        AdmissionQualification,
        AdmissionResult,
    )

    return AdmissionResult(
        qualification=AdmissionQualification.REJECTED,
        effective_revision=1,
        reason_code="policy_restricted",
    )


async def test_default_admission_checker_is_the_shared_business_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from komari_bot.plugins.komari_chat.services import conversation_flush

    assert hasattr(admission_gate, "effect_business_admitted")
    calls: list[str] = []

    def _deny(*, group_id: str) -> bool:
        calls.append(group_id)
        return False

    monkeypatch.setattr(conversation_flush, "effect_business_admitted", _deny)
    redis = LuaSemanticRedis()
    store = ConversationSegmentStore(redis, clock=lambda: NOW)
    orchestrator = ConversationFlushOrchestrator(
        store=store,
        memory_getter=lambda: None,
        clock=lambda: NOW,
        role_name_getter=lambda: ROLE_NAME,
        diagnostic_sink=lambda _diagnostic: None,
    )
    await orchestrator.append_group_message(
        group_id=GROUP,
        message_id="900001",
        user_id="10001",
        nickname="小明",
        body="你好",
        timestamp=NOW,
    )
    await store.seal_due(GROUP, now=NOW, force=True)

    await orchestrator.run_once()

    assert calls == [GROUP]
    assert await store.sealed_groups() == ()


async def test_submission_not_admitted_purges_the_group_buffer(
    pipeline: _Pipeline,
) -> None:
    await _append_member(pipeline, 0, body="发送前被拒正文")
    await _seal(pipeline)
    await _append_member(pipeline, 1, body="活跃窗口正文")
    # 预检获准（第一次裁决），提交前守卫拒绝（第二次裁决）。
    pipeline.admission_script.extend([True, False])

    await pipeline.orchestrator.run_once()

    assert pipeline.retain_calls == []
    assert pipeline.codes() == ["submission_not_admitted"]
    assert await pipeline.store.sealed_groups() == ()
    assert await pipeline.store.active_groups() == ()


# ---------------------------------------------------------------------------
# 10. 动态目标绑定
# ---------------------------------------------------------------------------


async def test_transient_failure_then_target_rotation_delivers_to_new_target(
    pipeline: _Pipeline,
) -> None:
    pipeline.backend.retain_error = RuntimeError("lost connection")
    await _append_member(pipeline, 0, body="切换前正文")
    await _seal(pipeline)

    await pipeline.orchestrator.run_once()
    assert len(pipeline.retain_calls) == 1
    head = await pipeline.store.head(GROUP)
    assert head is not None
    assert head.attempt_count == 1
    assert "retry_scheduled" in pipeline.codes()

    pipeline.backend.retain_error = None
    pipeline.backend.bank_id = "rotated-bank"
    pipeline.config["value"] = service_config(hindsight_bank_id="rotated-bank")
    pipeline.advance(RETRY_BASE_SECONDS + 1)
    await pipeline.orchestrator.run_once()

    assert len(pipeline.retain_calls) == 2
    call = pipeline.retain_calls[-1]
    assert call["bank_id"] == "rotated-bank"
    rotated_fingerprint = hashlib.sha256(
        json.dumps(
            {
                "bank_id": "rotated-bank",
                "base_url": "https://hindsight.example.invalid",
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    assert (
        call["items"][0]["metadata"]["komari_online_target_fingerprint"]
        == rotated_fingerprint
    )
    assert await pipeline.store.sealed_groups() == ()


# ---------------------------------------------------------------------------
# 11. 永久错误丢弃并继续推进
# ---------------------------------------------------------------------------


async def test_document_conflict_drops_one_segment_and_keeps_progressing(
    pipeline: _Pipeline,
) -> None:
    await _append_member(pipeline, 0, body="冲突段正文")
    await _seal(pipeline)
    await _append_member(pipeline, 1, body="后续段正文")
    await _seal(pipeline)

    reads: list[int] = []

    def _conflict_on_first_read() -> None:
        reads.append(1)
        if len(reads) > 1:
            pipeline.backend.document = None

    pipeline.backend.document = SimpleNamespace(
        id="komari-online-v2-conflict",
        bank_id=BANK_ID,
        original_text="另一份正文",
        document_metadata={},
    )
    pipeline.backend.on_document = _conflict_on_first_read
    await pipeline.orchestrator.run_once()

    assert pipeline.codes() == ["segment_dropped"]
    assert pipeline.diagnostics[0].error_code == "document_conflict"
    assert "冲突段正文" not in repr(pipeline.diagnostics)
    assert len(pipeline.retain_calls) == 1, "丢弃永久冲突段后必须继续推进下一段"
    assert "后续段正文" in pipeline.content()
    assert await pipeline.store.queue_length(GROUP) == 0


async def test_corrupt_sealed_payload_is_dropped_and_next_segment_delivered(
    pipeline: _Pipeline,
) -> None:
    await _append_member(pipeline, 0, body="正常段正文")
    await _seal(pipeline)
    sealed_key = pipeline.store.keys_for(GROUP)[3]
    pipeline.redis.lists[sealed_key].insert(0, '{"segment_id":')

    await pipeline.orchestrator.run_once()

    assert pipeline.codes()[0] == "payload_invalid"
    assert len(pipeline.retain_calls) == 1
    assert "正常段正文" in pipeline.content()
    assert await pipeline.store.sealed_groups() == ()


# ---------------------------------------------------------------------------
# 12. 瞬时失败指数退避保序
# ---------------------------------------------------------------------------


async def test_transient_failure_backs_off_exponentially_and_keeps_head_order(
    pipeline: _Pipeline,
) -> None:
    pipeline.backend.retain_error = RuntimeError("lost connection")
    await _append_member(pipeline, 0, body="第一段")
    await _seal(pipeline)
    await _append_member(pipeline, 1, body="第二段")
    await _seal(pipeline)
    head_before = await pipeline.store.head(GROUP)
    assert head_before is not None
    second = pipeline.redis.lists[pipeline.store.keys_for(GROUP)[3]][1]

    await pipeline.orchestrator.run_once()
    head = await pipeline.store.head(GROUP)
    assert head is not None
    assert head.segment_id == head_before.segment_id
    assert head.attempt_count == 1
    assert head.next_attempt_at == NOW + RETRY_BASE_SECONDS

    await pipeline.orchestrator.run_once()
    assert len(pipeline.retain_calls) == 1, "退避未到期不得重试"

    pipeline.clock[0] = NOW + RETRY_BASE_SECONDS + 1
    await pipeline.orchestrator.run_once()
    head = await pipeline.store.head(GROUP)
    assert head is not None
    assert head.segment_id == head_before.segment_id, "群内严格 FIFO 保序"
    assert head.attempt_count == 2
    assert head.next_attempt_at == pipeline.clock[0] + RETRY_BASE_SECONDS * 2
    assert pipeline.redis.lists[pipeline.store.keys_for(GROUP)[3]][1] == second

    for _ in range(8):
        pipeline.clock[0] = (await pipeline.store.head(GROUP)).next_attempt_at + 1  # type: ignore[union-attr]
        await pipeline.orchestrator.run_once()
    head = await pipeline.store.head(GROUP)
    assert head is not None
    assert head.next_attempt_at - pipeline.clock[0] <= RETRY_MAX_SECONDS
    assert head.attempt_count > 2


# ---------------------------------------------------------------------------
# 13. 优雅关闭与重启续推
# ---------------------------------------------------------------------------


def test_shutdown_budget_defaults_to_five_seconds() -> None:
    assert SEGMENT_SHUTDOWN_TIMEOUT_SECONDS == 5.0
    default = (
        inspect.signature(ConversationFlushOrchestrator.shutdown_flush)
        .parameters["timeout_seconds"]
        .default
    )
    assert default == 5.0


async def test_shutdown_flush_seals_and_delivers_within_the_budget(
    pipeline: _Pipeline,
) -> None:
    await _append_member(pipeline, 0, body="关闭前正文")

    await pipeline.orchestrator.shutdown_flush()

    assert len(pipeline.retain_calls) == 1
    assert "关闭前正文" in pipeline.content()
    assert await pipeline.store.active_groups() == ()
    assert await pipeline.store.sealed_groups() == ()


async def test_shutdown_budget_exhaustion_leaves_sealed_work_for_the_next_start(
    pipeline: _Pipeline,
) -> None:
    async def _never_returns(_kwargs: dict[str, Any]) -> Any:
        await asyncio.sleep(30)

    pipeline.backend.retain_handler = _never_returns
    await _append_member(pipeline, 0, body="重启后续推正文")

    await pipeline.orchestrator.shutdown_flush(timeout_seconds=0.05)

    assert pipeline.codes()[-1] == "shutdown_budget_exhausted"
    assert await pipeline.store.active_groups() == (), "关闭必须封口活跃窗口"
    assert await pipeline.store.sealed_groups() == (GROUP,)

    restarted = ConversationFlushOrchestrator(
        store=ConversationSegmentStore(pipeline.redis, clock=lambda: pipeline.clock[0]),
        memory_getter=lambda: pipeline.service,
        admission_checker=lambda **_kwargs: True,
        clock=lambda: pipeline.clock[0],
        role_name_getter=lambda: ROLE_NAME,
        diagnostic_sink=pipeline.diagnostics.append,
    )
    pipeline.backend.retain_handler = None
    await restarted.run_once()

    assert len(pipeline.retain_calls) == 2, "首轮尝试被预算取消后由新实例续推"
    assert "重启后续推正文" in pipeline.content()
    assert await pipeline.store.sealed_groups() == ()


async def test_sealing_append_wakes_the_background_loop_immediately(
    pipeline: _Pipeline,
) -> None:
    """追加触及即时封口阈值时非阻塞唤醒后台循环，不等固定扫描节奏。"""
    delivered = asyncio.Event()

    async def _record(kwargs: dict[str, Any]) -> Any:
        delivered.set()
        return RetainResponse.model_validate(
            {
                "success": True,
                "bank_id": BANK_ID,
                "items_count": 1,
                "async": True,
                "operation_id": kwargs["operation_id"],
            }
        )

    pipeline.backend.retain_handler = _record
    orchestrator = ConversationFlushOrchestrator(
        store=ConversationSegmentStore(
            pipeline.redis,
            clock=lambda: pipeline.clock[0],
        ),
        memory_getter=lambda: pipeline.service,
        admission_checker=lambda **_kwargs: True,
        clock=lambda: pipeline.clock[0],
        role_name_getter=lambda: ROLE_NAME,
        diagnostic_sink=pipeline.diagnostics.append,
        scan_interval_seconds=3600.0,
    )
    loop_task = asyncio.create_task(orchestrator.run_forever())
    try:
        await asyncio.sleep(0)
        for index in range(SEGMENT_MAX_ENTRIES):
            await orchestrator.append_group_message(
                group_id=OTHER_GROUP,
                message_id=str(800000 + index),
                user_id="10001",
                nickname="小明",
                body=f"第{index}条",
                timestamp=NOW + index,
            )
        await asyncio.wait_for(delivered.wait(), timeout=1.0)
        assert await pipeline.store.sealed_groups() == ()
    finally:
        loop_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loop_task
