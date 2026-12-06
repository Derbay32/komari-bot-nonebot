"""Unit tests for the versioned task envelope and closed frame kinds."""

from __future__ import annotations

import json

import pytest

from komari_bot.agent import (
    AgentCallbackRequest,
    AgentControlRequest,
    AgentControlResult,
    AgentProtocolError,
    AgentTaskBudget,
    AgentTaskRequest,
    ControlOperation,
    JsonValue,
    ProtocolPayloadTooLargeError,
    TaskKind,
    callback_data_limit,
    control_args_limit,
    json_payload,
)
from komari_bot.agent.protocol import (
    ReadyFrame,
    decode_server_frame,
    encode_callback_result_error,
    encode_control,
    encode_frame,
    encode_request,
)
from komari_bot.agent.types import (
    MAX_CALLBACK_DATA_BYTES,
    MAX_CONTROL_ARGS_BYTES,
    MAX_CONTROL_RESULT_BYTES,
    MAX_FINAL_SUMMARY_CALLBACK_BYTES,
    MAX_PROMPT_CONTROL_ARGS_BYTES,
    MAX_RESULT_BYTES,
)


def _request() -> AgentTaskRequest:
    return AgentTaskRequest(
        task_id="task-1",
        kind=TaskKind.CHAT,
        task_data={"message": "hello"},
        budget=AgentTaskBudget(max_rounds=3, max_tool_calls_per_round=4, max_total_tool_calls=8),
    )


def test_ready_frame_round_trips() -> None:
    frame = decode_server_frame(
        b'{"v":1,"kind":"ready","id":"ready","payload":{"state":"ready","protocol_version":1,'
        b'"host_version":"0.1.0","bindings":{"chat":true,"summary":false}}}\n'
    )
    assert isinstance(frame, ReadyFrame)
    assert frame.state == "ready"
    assert frame.bindings == {TaskKind.CHAT: True, TaskKind.SUMMARY: False}


def test_unknown_kind_fails_closed() -> None:
    with pytest.raises(AgentProtocolError, match="unknown_frame_kind"):
        decode_server_frame(b'{"v":1,"kind":"management","id":"x","payload":{}}\n')


def test_unknown_envelope_field_fails_closed() -> None:
    with pytest.raises(AgentProtocolError, match="invalid_envelope"):
        decode_server_frame(
            b'{"v":1,"kind":"result","id":"x","payload":{"ok":true,"result":{}},"extra":1}\n'
        )


def test_late_or_unknown_callback_fields_fail_closed() -> None:
    with pytest.raises(AgentProtocolError, match="invalid_callback_payload"):
        decode_server_frame(
            b'{"v":1,"kind":"callback","id":"cb-1","payload":{"request_id":"r1","task_id":"t1","name":"admission"}}\n'
        )


def test_oversized_frame_is_rejected_before_use() -> None:
    with pytest.raises(AgentProtocolError):
        encode_frame("cancel", "x", {"reason": "a" * (1024 * 1024)})


def test_task_request_serializes_closed_shape() -> None:
    encoded = encode_request("req-1", _request())
    parsed = json.loads(encoded)
    assert parsed["kind"] == "request"
    assert parsed["payload"]["kind"] == "chat"
    assert parsed["payload"]["task_data"] == {"message": "hello"}
    assert "messages" not in parsed["payload"]
    assert "tools" not in parsed["payload"]
    assert "credentials" not in parsed["payload"]


def test_task_budget_rejects_non_integer_and_out_of_bounds() -> None:
    with pytest.raises(TypeError):
        AgentTaskBudget(max_rounds=True, max_tool_calls_per_round=4, max_total_tool_calls=8)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="between 1 and"):
        AgentTaskBudget(max_rounds=0, max_tool_calls_per_round=4, max_total_tool_calls=8)


def test_task_data_rejects_non_json_values() -> None:
    with pytest.raises(TypeError):
        AgentTaskRequest(
            task_id="task-1",
            kind=TaskKind.CHAT,
            task_data={"callback": object()},  # type: ignore[dict-item]
            budget=AgentTaskBudget(max_rounds=3, max_tool_calls_per_round=4, max_total_tool_calls=8),
        )


def test_callback_error_is_sanitized_to_a_stable_code() -> None:
    encoded = encode_callback_result_error("cb-1", "Not a Safe Code")
    parsed = json.loads(encoded)
    assert parsed["payload"]["error"]["code"] == "callback_failed"
    assert "Not a Safe Code" not in encoded.decode()


def _task_for_kind(kind: TaskKind) -> AgentTaskRequest:
    return AgentTaskRequest(
        task_id=f"task-{kind.value}",
        kind=kind,
        task_data={"schema": 1},
        budget=AgentTaskBudget(max_rounds=3, max_tool_calls_per_round=4, max_total_tool_calls=8),
    )


def test_named_final_summary_callback_ceiling_is_bounded_and_kind_scoped() -> None:
    assert MAX_FINAL_SUMMARY_CALLBACK_BYTES == MAX_RESULT_BYTES + 1024
    assert callback_data_limit("summary.final_summary", TaskKind.SUMMARY) == MAX_FINAL_SUMMARY_CALLBACK_BYTES
    assert callback_data_limit("summary.final_summary", TaskKind.CHAT) == MAX_CALLBACK_DATA_BYTES
    assert callback_data_limit("summary.history_page", TaskKind.SUMMARY) == MAX_CALLBACK_DATA_BYTES
    assert callback_data_limit("chat.submit_final_response", TaskKind.CHAT) == MAX_CALLBACK_DATA_BYTES


def test_callback_request_data_uses_the_trusted_named_ceiling() -> None:
    summary_task = _task_for_kind(TaskKind.SUMMARY)
    chat_task = _task_for_kind(TaskKind.CHAT)
    larger_than_generic = "x" * (MAX_CALLBACK_DATA_BYTES + 1)

    accepted = AgentCallbackRequest(
        name="summary.final_summary",
        data={"content": larger_than_generic},
        task=summary_task,
    )
    assert len(str(accepted.data["content"])) == MAX_CALLBACK_DATA_BYTES + 1

    with pytest.raises(ValueError):
        AgentCallbackRequest(
            name="summary.final_summary",
            data={"content": "x" * (MAX_FINAL_SUMMARY_CALLBACK_BYTES + 1)},
            task=summary_task,
        )

    with pytest.raises(ValueError):
        AgentCallbackRequest(
            name="chat.submit_final_response",
            data={"content": larger_than_generic},
            task=chat_task,
        )


def test_control_args_limit_widens_only_prompt_put_and_headroom_covers_readback() -> None:
    assert MAX_CONTROL_ARGS_BYTES == 64 * 1024
    assert MAX_PROMPT_CONTROL_ARGS_BYTES == 512 * 1024
    assert MAX_CONTROL_RESULT_BYTES == 516 * 1024
    assert control_args_limit(ControlOperation.PROMPT_PUT) == MAX_PROMPT_CONTROL_ARGS_BYTES
    for op in ControlOperation:
        if op is not ControlOperation.PROMPT_PUT:
            assert control_args_limit(op) == MAX_CONTROL_ARGS_BYTES

    base_args: dict[str, JsonValue] = {"kind": "chat", "value": "", "expectedEtag": "etag-1"}
    overhead = len(json_payload(base_args))
    max_prompt = "a" * (MAX_PROMPT_CONTROL_ARGS_BYTES - overhead)
    max_args: dict[str, JsonValue] = {"kind": "chat", "value": max_prompt, "expectedEtag": "etag-1"}
    assert len(json_payload(max_args)) == MAX_PROMPT_CONTROL_ARGS_BYTES

    req = AgentControlRequest(operation=ControlOperation.PROMPT_PUT, args=max_args)
    encoded = encode_control("ctl-max", req)
    assert encoded.endswith(b"\n")

    with pytest.raises(ProtocolPayloadTooLargeError) as exc_info:
        AgentControlRequest(
            operation=ControlOperation.PROMPT_PUT,
            args={"kind": "chat", "value": f"{max_prompt}a", "expectedEtag": "etag-1"},
        )
    assert isinstance(exc_info.value, ValueError)

    small_over = "a" * (MAX_CONTROL_ARGS_BYTES + 1)
    for op, args in (
        (ControlOperation.PROVIDERS_PUT, {"provider": "p", "profile": {"note": small_over}, "expectedEtag": "e"}),
        (ControlOperation.CREDENTIAL_PUT, {"provider": "p", "value": small_over, "expectedEtag": "e"}),
        (ControlOperation.BINDING_PUT, {"kind": "chat", "provider": "p", "model": small_over, "expectedEtag": "e"}),
    ):
        with pytest.raises(ProtocolPayloadTooLargeError):
            AgentControlRequest(operation=op, args=args)

    # 512 KiB prompt wrapped in control result JSON fits inside 516 KiB headroom.
    max_prompt_only = "a" * MAX_PROMPT_CONTROL_ARGS_BYTES
    result_payload: dict[str, JsonValue] = {
        "prompt": {"kind": "chat", "value": max_prompt_only},
        "etag": "etag-2",
        "bindings": {"chat": True, "summary": False},
    }
    frame_envelope: dict[str, JsonValue] = {
        "v": 1,
        "kind": "control_result",
        "id": "ctl-read",
        "payload": {"ok": True, "result": result_payload},
    }
    frame_bytes = json_payload(frame_envelope)
    decoded = decode_server_frame(frame_bytes + b"\n")
    assert getattr(decoded, "ok", False) is True
    wrapped = AgentControlResult(value=result_payload)
    assert wrapped.value["prompt"] == {"kind": "chat", "value": max_prompt_only}

    over_result_payload: dict[str, JsonValue] = {
        "prompt": {"kind": "chat", "value": "a" * MAX_CONTROL_RESULT_BYTES}
    }
    over_frame_envelope: dict[str, JsonValue] = {
        "v": 1,
        "kind": "control_result",
        "id": "ctl-over",
        "payload": {"ok": True, "result": over_result_payload},
    }
    over_frame_bytes = json_payload(over_frame_envelope)
    with pytest.raises(AgentProtocolError, match="control_result_too_large"):
        decode_server_frame(over_frame_bytes + b"\n")
