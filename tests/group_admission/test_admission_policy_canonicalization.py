"""``komari_bot.admission_policy`` canonical 与运行时一致性纯单测。

锁定共享包 ``komari_bot/admission_policy.py`` 的纯函数契约及其与
``komari_bot.plugins.group_admission.policy`` 的语义一致性（无 DB、
无 NoneBot 依赖）。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest

from komari_bot.admission_policy import (
    POLICY_FILE_INVALID,
    PolicyCanonicalizationError,
    canonicalize_policy,
    policy_fingerprint,
)
from komari_bot.plugins.group_admission.policy import (
    PolicyCompilationError,
    compile_policy,
    policy_admits,
)

pytestmark = pytest.mark.group_admission_acceptance

CANARY_GROUP_A = 123456789
CANARY_GROUP_B = 987654321
CANARY_GROUP_C = 555000111
CANARY_LEAK_MARKER = "canary-invalid-policy-marker-9f4e"

VALID_POLICY: dict[str, Any] = {
    "mode": "blacklist",
    "group_ids": [CANARY_GROUP_A, CANARY_GROUP_B],
}

VALID_MATRIX: tuple[tuple[str, list[int]], ...] = (
    ("blacklist", []),
    ("blacklist", [CANARY_GROUP_A]),
    ("blacklist", [CANARY_GROUP_B, CANARY_GROUP_A, CANARY_GROUP_B]),
    ("whitelist", []),
    ("whitelist", [CANARY_GROUP_C]),
    ("whitelist", [CANARY_GROUP_A, CANARY_GROUP_B, CANARY_GROUP_C]),
)
_VALID_MATRIX_IDS = [f"{mode}-{index}" for index, (mode, _) in enumerate(VALID_MATRIX)]

INVALID_MATRIX: tuple[dict[str, Any], ...] = (
    {"mode": "open", "group_ids": []},
    {"mode": "blacklist", "group_ids": [True]},
    {"mode": "blacklist", "group_ids": [-1]},
    {"mode": "whitelist", "group_ids": ["123"]},
    {"mode": "whitelist", "group_ids": [0]},
    {"mode": "blacklist"},
    {"mode": "blacklist", "group_ids": [], "extra": None},
)

ASSOCIATED_MATRIX: tuple[frozenset[int], ...] = (
    frozenset(),
    frozenset({CANARY_GROUP_A}),
    frozenset({CANARY_GROUP_A, CANARY_GROUP_B}),
    frozenset({CANARY_GROUP_C, 999}),
)


def _oracle_fingerprint(policy: dict[str, Any]) -> str:
    canonical = {
        "mode": policy["mode"],
        "group_ids": sorted(set(policy["group_ids"])),
    }
    serialized = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _expected_admission(
    mode: str,
    group_ids: set[int],
    associated: frozenset[int],
) -> bool:
    if not group_ids:
        return True
    if mode == "blacklist":
        return not group_ids.intersection(associated)
    return associated.issubset(group_ids)


def test_canonicalize_blacklist_keeps_exact_shape() -> None:
    """合法 blacklist 载荷 canonical 后恰好是两键形态。"""
    assert canonicalize_policy(VALID_POLICY) == {
        "mode": "blacklist",
        "group_ids": [CANARY_GROUP_A, CANARY_GROUP_B],
    }


def test_canonicalize_whitelist_accepts_mode() -> None:
    """whitelist 模式同样是合法闭集成员。"""
    payload = {"mode": "whitelist", "group_ids": [CANARY_GROUP_A]}
    assert canonicalize_policy(payload) == {
        "mode": "whitelist",
        "group_ids": [CANARY_GROUP_A],
    }


def test_canonicalize_deduplicates_and_sorts_group_ids() -> None:
    """重复与乱序群号被去重并升序排序。"""
    payload = {
        "mode": "blacklist",
        "group_ids": [CANARY_GROUP_B, CANARY_GROUP_A, CANARY_GROUP_B],
    }
    assert canonicalize_policy(payload)["group_ids"] == [
        CANARY_GROUP_A,
        CANARY_GROUP_B,
    ]


def test_canonicalize_empty_group_ids_is_valid() -> None:
    """空群名单（黑/白同义全放行）是合法 canonical 形态。"""
    for mode in ("blacklist", "whitelist"):
        payload = {"mode": mode, "group_ids": []}
        assert canonicalize_policy(payload) == {"mode": mode, "group_ids": []}


@pytest.mark.parametrize(
    "payload",
    [
        {"mode": "allowall", "group_ids": []},
        {"mode": None, "group_ids": []},
        {"mode": "blacklist"},
        {"group_ids": []},
        {"mode": "blacklist", "group_ids": [], "extra": 1},
        {"mode": "blacklist", "group_ids": [True]},
        {"mode": "blacklist", "group_ids": [False]},
        {"mode": "blacklist", "group_ids": [0]},
        {"mode": "blacklist", "group_ids": [-CANARY_GROUP_A]},
        {"mode": "blacklist", "group_ids": [str(CANARY_GROUP_A)]},
        {"mode": "blacklist", "group_ids": [float(CANARY_GROUP_A)]},
        {"mode": "blacklist", "group_ids": [None]},
        {"mode": "blacklist", "group_ids": [CANARY_GROUP_A, 0]},
        {"mode": "blacklist", "group_ids": "123"},
    ],
    ids=[
        "mode-not-closed",
        "mode-none",
        "missing-group-ids",
        "missing-mode",
        "extra-key",
        "bool-true-masquerade",
        "bool-false-masquerade",
        "zero-group-id",
        "negative-group-id",
        "string-group-id",
        "float-group-id",
        "none-element",
        "mixed-invalid-element",
        "ids-not-a-list",
    ],
)
def test_canonicalize_rejects_invalid_payloads(payload: object) -> None:
    """全部非法形态统一抛 PolicyCanonicalizationError。"""
    with pytest.raises(PolicyCanonicalizationError):
        canonicalize_policy(payload)


@pytest.mark.parametrize(
    "payload",
    [None, [], "policy", 42, ("blacklist", [])],
)
def test_canonicalize_rejects_non_object_payloads(payload: object) -> None:
    """非对象载荷（列表/字符串/标量）一律拒绝。"""
    with pytest.raises(PolicyCanonicalizationError):
        canonicalize_policy(payload)


def test_canonicalization_error_carries_closed_code_only() -> None:
    """异常消息含 closed code POLICY_FILE_INVALID 且不回显输入值。"""
    leak_payload: dict[str, Any] = {
        "mode": "blacklist",
        "group_ids": [CANARY_LEAK_MARKER],
    }
    with pytest.raises(PolicyCanonicalizationError) as exc_info:
        canonicalize_policy(leak_payload)
    message = str(exc_info.value)
    assert POLICY_FILE_INVALID in message
    assert CANARY_LEAK_MARKER not in message
    assert str(CANARY_GROUP_B) not in message


def test_fingerprint_matches_oracle_of_canonical_form() -> None:
    """fingerprint 等于 canonical 紧凑 JSON 的 SHA-256 hex oracle。"""
    fingerprint = policy_fingerprint(VALID_POLICY)
    assert fingerprint == _oracle_fingerprint(VALID_POLICY)
    assert len(fingerprint) == 64
    int(fingerprint, 16)


def test_fingerprint_is_deterministic_for_same_input() -> None:
    """同输入两次调用产出完全一致。"""
    assert policy_fingerprint(VALID_POLICY) == policy_fingerprint(dict(VALID_POLICY))


def test_fingerprint_ignores_group_id_order_and_duplicates() -> None:
    """顺序不同/含重复的等价策略得到同一 fingerprint。"""
    ordered = policy_fingerprint(
        {"mode": "whitelist", "group_ids": [CANARY_GROUP_A, CANARY_GROUP_B]}
    )
    shuffled = policy_fingerprint(
        {"mode": "whitelist", "group_ids": [CANARY_GROUP_B, CANARY_GROUP_A]}
    )
    duplicated = policy_fingerprint(
        {
            "mode": "whitelist",
            "group_ids": [CANARY_GROUP_B, CANARY_GROUP_A, CANARY_GROUP_A],
        }
    )
    assert ordered == shuffled == duplicated


def test_fingerprint_distinguishes_content_and_mode() -> None:
    """群号或 mode 任一不同则 fingerprint 必然不同。"""
    base = policy_fingerprint(VALID_POLICY)
    other_group = policy_fingerprint({"mode": "blacklist", "group_ids": [CANARY_GROUP_C]})
    other_mode = policy_fingerprint(
        {"mode": "whitelist", "group_ids": list(VALID_POLICY["group_ids"])}
    )
    assert base != other_group
    assert base != other_mode


def test_fingerprint_serialization_matches_reference_convention() -> None:
    """规范化范式与 reply_fulfillment payload_hash 同构：sort_keys+紧凑分隔符。"""
    expected = hashlib.sha256(
        json.dumps(
            {"mode": "blacklist", "group_ids": [CANARY_GROUP_A]},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    assert policy_fingerprint({"mode": "blacklist", "group_ids": [CANARY_GROUP_A]}) == (
        expected
    )


def test_fingerprint_rejects_invalid_payload() -> None:
    """非法载荷不做指纹——先过 canonical 关。"""
    with pytest.raises(PolicyCanonicalizationError):
        policy_fingerprint({"mode": "blacklist", "group_ids": [-1]})


@pytest.mark.parametrize(("mode", "raw_ids"), VALID_MATRIX, ids=_VALID_MATRIX_IDS)
def test_both_surfaces_agree_on_canonical_form(
    mode: str,
    raw_ids: list[int],
) -> None:
    """共享包 canonical 输出与运行时编译产物表达同一策略。"""
    payload: dict[str, Any] = {"mode": mode, "group_ids": raw_ids}
    compiled = compile_policy(dict(payload))
    canonical = canonicalize_policy(dict(payload))

    assert canonical == {
        "mode": mode,
        "group_ids": sorted(set(raw_ids)),
    }
    assert canonical["mode"] == compiled.mode
    assert set(canonical["group_ids"]) == set(compiled.group_ids)


@pytest.mark.parametrize(("mode", "raw_ids"), VALID_MATRIX, ids=_VALID_MATRIX_IDS)
@pytest.mark.parametrize(
    "associated", ASSOCIATED_MATRIX, ids=["empty", "single", "pair", "superset"]
)
def test_admission_truth_matches_between_surfaces(
    mode: str,
    raw_ids: list[int],
    associated: frozenset[int],
) -> None:
    """运行时裁决与共享包 canonical 形态独立推导的真值逐组合相等。"""
    compiled = compile_policy({"mode": mode, "group_ids": raw_ids})
    runtime_truth = policy_admits(compiled, associated)
    shared_payload = canonicalize_policy({"mode": mode, "group_ids": raw_ids})
    shared_truth = _expected_admission(
        str(shared_payload["mode"]),
        set(shared_payload["group_ids"]),
        associated,
    )
    assert runtime_truth is shared_truth


@pytest.mark.parametrize("payload", INVALID_MATRIX)
def test_invalid_payload_rejected_by_both_surfaces(payload: dict[str, Any]) -> None:
    """非法输入在共享包与运行时编译两侧必须同时被拒。"""
    with pytest.raises(PolicyCanonicalizationError):
        canonicalize_policy(dict(payload))
    with pytest.raises(PolicyCompilationError):
        compile_policy(dict(payload))


def test_shared_error_is_value_error_subclass() -> None:
    """PolicyCanonicalizationError 与既有 PolicyCompilationError 同族（ValueError）。"""
    for error_type in (PolicyCanonicalizationError, PolicyCompilationError):
        assert issubclass(error_type, ValueError)
