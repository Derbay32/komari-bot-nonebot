"""TSK-267: the deep QQ adapter's ingress guards and pure projection.

Everything here runs without PostgreSQL and without a fake command service: the
adapter holds the *real* ``RouletteCommandService`` (whose store is provably
never reached on a rejected path) and the *real* ``RouletteRuntime`` owner.

Covered here:

* the five ingress guards that must reject before any store read (event type,
  identity, real admission handoff token, token↔event binding, parse);
* the front-door business gate for a command that needs no observation read;
* the pure frozen-receipt payload projection and the ADR-0013 button fields;
* the closed ``DeliveryOutcome`` set and the typed pre-network refusal.

Every per-effect recheck (R5/R6/R8/R9/R10/R11/R12), the pinned delivery order
and the nine delivery exit paths run against real PostgreSQL transactions in
``test_tsk278_adapter_pg.py``.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from komari_bot.plugins.komari_roulette.qq import (
    clear_roulette_qq_adapter,
    get_roulette_qq_adapter,
    handle_roulette_qq,
    install_roulette_qq_adapter,
)
from komari_bot.plugins.komari_roulette.qq.adapter import (
    DeliveryOutcome,
    RouletteQQAdapter,
    SendNotAcceptedError,
    build_qq_message,
)

from .tsk278_support import (
    APP_ID,
    GROUP_OPENID,
    FakeQQBot,
    admission_state,
    assert_no_keyboard_segment,
    business_token,
    has_keyboard_segment,
    make_c2c_event,
    make_direct_event,
    make_group_at_event,
    make_plain_group_event,
    message_keyboard_payload,
    message_markdown_content,
    projection,
    receipt,
    unreachable_service,
    unstarted_runtime,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

#: A frozen keyboard spec with one touchable group command button.
_ONE_BUTTON_SPEC = json.dumps(
    {"rows": [[{"label": "🔫开枪", "data": "/轮盘 开枪"}]]},
    ensure_ascii=False,
)


def _adapter() -> RouletteQQAdapter:
    """Adapter over the real service and the real (idle) runtime owner."""

    return RouletteQQAdapter(
        service=unreachable_service(),
        runtime=unstarted_runtime(),
    )


async def _handle(
    event: object,
    *,
    state: dict[str, Any] | None = None,
    adapter: RouletteQQAdapter | None = None,
) -> DeliveryOutcome | None:
    return await (adapter or _adapter()).handle(
        FakeQQBot(), event, state=state
    )


# ---------------------------------------------------------------------------
# R1: strict event eligibility
# ---------------------------------------------------------------------------


async def test_plain_group_message_is_ignored() -> None:
    assert await _handle(make_plain_group_event("/轮盘 开枪")) is None


async def test_c2c_message_is_ignored() -> None:
    assert await _handle(make_c2c_event("/轮盘 开枪")) is None


async def test_guild_direct_message_is_ignored() -> None:
    assert await _handle(make_direct_event("/轮盘 开枪")) is None


async def test_blank_inbound_message_id_is_ignored() -> None:
    assert await _handle(make_group_at_event("/轮盘 开枪", message_id="")) is None


async def test_blank_group_openid_is_ignored() -> None:
    event = make_group_at_event("/轮盘 开枪", group_openid="")
    assert await _handle(event) is None


async def test_blank_member_openid_is_ignored() -> None:
    event = make_group_at_event("/轮盘 开枪", member_openid=" ")
    assert await _handle(event) is None


# ---------------------------------------------------------------------------
# R2/R3: the real admission handoff token and its identity binding
# ---------------------------------------------------------------------------


async def test_missing_state_is_silent() -> None:
    assert await _handle(make_group_at_event("/轮盘 开枪")) is None


async def test_empty_state_is_silent() -> None:
    assert await _handle(make_group_at_event("/轮盘 开枪"), state={}) is None


@pytest.mark.parametrize(
    "scope",
    [
        pytest.param("binding", id="binding"),
        pytest.param("binding_challenge", id="binding-challenge"),
    ],
)
async def test_non_business_scope_token_never_authorizes(scope: str) -> None:
    """绑定/绑定挑战 token 不得当作业务令牌使用。"""

    assert (
        await _handle(
            make_group_at_event("/轮盘 开枪"),
            state=admission_state(token=business_token(scope=scope)),
        )
        is None
    )


@pytest.mark.parametrize(
    "token_kwargs",
    [
        pytest.param({"app_id": "other-app"}, id="wrong-app"),
        pytest.param({"group_openid": "other-group"}, id="wrong-group"),
        pytest.param({"member_openid": "member-9"}, id="wrong-member"),
        pytest.param({"qq_message_id": "msg-9"}, id="wrong-message"),
    ],
)
async def test_identity_mismatch_token_never_authorizes(
    token_kwargs: dict[str, Any],
) -> None:
    """token 与事件必须同源：app/group/member/message 任一不符即静默拒绝。"""

    assert (
        await _handle(
            make_group_at_event("/轮盘 开枪"),
            state=admission_state(token=business_token(**token_kwargs)),
        )
        is None
    )


# ---------------------------------------------------------------------------
# Parse guard
# ---------------------------------------------------------------------------


async def test_non_roulette_text_is_ignored() -> None:
    assert await _handle(
        make_group_at_event("你好"), state=admission_state()
    ) is None


# ---------------------------------------------------------------------------
# R5: the front door for a command that needs no observation read
# ---------------------------------------------------------------------------


async def test_stopped_runtime_never_reaches_the_store() -> None:
    """The runtime switch off ⇒ no domain read, no write, no send.

    ``/轮盘 开局`` needs no observation pre-read, so the front-door gate is the
    first authority point: the real service must never be entered (its store
    raises an assertion if it is) and the adapter reports no delivery.
    """

    assert (
        await _handle(
            make_group_at_event("/轮盘 开局"), state=admission_state()
        )
        is None
    )


# ---------------------------------------------------------------------------
# Pure projection: the frozen receipt is the only payload source
# ---------------------------------------------------------------------------


def test_build_qq_message_uses_the_frozen_body() -> None:
    frozen = receipt(reply=projection("> 冻结正文。"))
    message = build_qq_message(frozen)

    assert message_markdown_content(message) == frozen.reply.body
    assert_no_keyboard_segment(message)


def test_build_qq_message_with_frozen_keyboard_carries_the_real_segment() -> None:
    frozen = receipt(reply=projection("> 测试。", keyboard_spec=_ONE_BUTTON_SPEC))
    message = build_qq_message(frozen)

    assert has_keyboard_segment(message) is True
    # ADR-0013: assert on the *real* SDK serialized payload (the model the
    # adapter hands to ``post_group_messages``), never on a test-only helper
    # projection or a truthiness check.
    payload = message_keyboard_payload(message)
    rows = payload["content"]["rows"]
    assert [
        [button["render_data"]["label"] for button in row["buttons"]]
        for row in rows
    ] == [["🔫开枪"]]
    button = rows[0]["buttons"][0]
    assert button["render_data"]["label"] == "🔫开枪"
    assert button["render_data"]["visited_label"] == "🔫开枪"
    assert button["render_data"]["style"] == 0
    assert button["action"]["type"] == 2
    assert button["action"]["permission"]["type"] == 2
    assert button["action"]["data"] == "/轮盘 开枪"
    assert button["action"]["unsupport_tips"] == "当前客户端不支持此按钮。"
    assert button["action"]["reply"] is False
    assert button["action"]["enter"] is False


def test_build_qq_message_with_empty_rows_carries_no_keyboard() -> None:
    """TSK-266 1F: no buttons means no keyboard field on the wire."""

    frozen = receipt(reply=projection("> 无按钮正文。", keyboard_spec='{"rows": []}'))
    assert_no_keyboard_segment(build_qq_message(frozen))


@pytest.mark.parametrize(
    "spec",
    [
        pytest.param(None, id="missing"),
        pytest.param(7, id="not-a-string"),
        pytest.param("[]", id="bare-list"),
        pytest.param('{"buttons": []}', id="legacy-buttons-form"),
    ],
)
def test_build_qq_message_rejects_an_unusable_frozen_spec(spec: Any) -> None:
    """A missing or wrongly shaped frozen keyboard spec is a ``TypeError``.

    The payload is never retrofitted from the live configuration: a spec that is
    absent, not text, a bare list or the legacy ``{"buttons": ...}`` form fails
    the build instead of being reinterpreted.
    """

    with pytest.raises(TypeError):
        build_qq_message(receipt(reply=projection("> 测试。", keyboard_spec=spec)))


@pytest.mark.parametrize(
    "spec",
    [
        pytest.param("", id="empty"),
        pytest.param("{not-json", id="malformed-json"),
    ],
)
def test_build_qq_message_rejects_an_undecodable_frozen_spec(spec: str) -> None:
    """Undecodable JSON is a build failure too (absorbed by the delivery)."""

    with pytest.raises(ValueError):
        build_qq_message(receipt(reply=projection("> 测试。", keyboard_spec=spec)))


# ---------------------------------------------------------------------------
# Closed outcome set + typed pre-network refusal
# ---------------------------------------------------------------------------


def test_delivery_outcomes_are_exactly_four() -> None:
    assert {member.value for member in DeliveryOutcome} == {
        "delivered",
        "not_delivered",
        "unknown",
        "no_claim",
    }


def test_send_not_accepted_is_a_runtime_error() -> None:
    assert issubclass(SendNotAcceptedError, RuntimeError)


# ---------------------------------------------------------------------------
# Installed matcher surface (the package stays minimal and fails closed)
# ---------------------------------------------------------------------------


async def test_installed_matcher_fails_closed_before_any_install() -> None:
    clear_roulette_qq_adapter()
    try:
        event = make_group_at_event("/轮盘 开局")
        await handle_roulette_qq(FakeQQBot(), event, admission_state())
        assert get_roulette_qq_adapter() is None
    finally:
        clear_roulette_qq_adapter()


async def test_install_and_clear_round_trip() -> None:
    service = unreachable_service()
    runtime = unstarted_runtime()
    try:
        installed = install_roulette_qq_adapter(service=service, runtime=runtime)
        assert get_roulette_qq_adapter() is installed
        clear_roulette_qq_adapter()
        assert get_roulette_qq_adapter() is None
    finally:
        clear_roulette_qq_adapter()


# ---------------------------------------------------------------------------
# Fixture-free isolation helper (kept for symmetry with the PG suite)
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
async def _cleared_after_each_test() -> AsyncIterator[None]:
    yield
    clear_roulette_qq_adapter()


def test_default_token_matches_the_default_event() -> None:
    """The shared fixtures really line up (no silently mismatched identity)."""

    token = business_token()
    assert token.app_id == APP_ID
    assert token.group_openid == GROUP_OPENID
    assert token.scope == "business"
