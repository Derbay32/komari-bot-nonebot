"""TSK-278/267: roulette needs the live QQ business recheck, not token presence.

The only authorized business entry is the real ``group_admission`` seam.  The
roulette side must not re-implement admission: the deep QQ adapter asks its
``RouletteRuntime`` owner, which reads ``runtime.accepting`` and then the real
``recheck_qq_effect(..., effect="business")`` twice (before and after the await).

Two cases, deliberately split:

* a store-free case proving a *revoked* policy blocks the command before the
  domain service is ever entered (the service is the real class whose store
  raises if it is touched);
* a real-PostgreSQL case proving an admitted command commits exactly one receipt
  and one send, and that revoking the policy after ingress denies the
  already-minted token without any write or send.

It lives next to the TSK-274 recheck suite so the shared seam stays the single
source of truth.
"""

from __future__ import annotations

from contextlib import suppress
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
from sqlalchemy import text

from komari_bot.plugins.character_binding import BindingTransaction
from komari_bot.plugins.komari_roulette.qq.adapter import (
    DeliveryOutcome,
    RouletteQQAdapter,
)
from tests.group_admission.management_support import prepare_control_plane
from tests.group_admission.qq_admission_support import (
    APP_ID,
    GROUP_ID,
    GROUP_OPENID,
    MEMBER_OPENID,
    QQ_MESSAGE_ID,
    QQProbeBot,
    install_qq_authority_adapter,
    make_group_at,
    require_qq_contract,
)
from tests.group_admission.registry_isolation_support import (
    registry_isolation_context,
)
from tests.group_admission.runtime_support import AdmissionStorageFake, stored_policy
from tests.komari_roulette.command_support import (
    PG_REQUIRED,
    CountingProjector,
    CountingRandom,
    service_for,
)
from tests.komari_roulette.tsk278_support import (
    ScriptedQQBot,
    admission_state,
    started_runtime,
    unreachable_service,
)
from tests.komari_roulette.tsk279_support import (
    Tsk279Harness,
    harness_fixture_body,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.group_admission_acceptance


def _business_token(package: Any) -> Any:
    return package.QQAdmissionToken(
        scope="business",
        app_id=APP_ID,
        group_openid=GROUP_OPENID,
        member_openid=MEMBER_OPENID,
        qq_message_id=QQ_MESSAGE_ID,
        group_id=GROUP_ID,
        member_qq=None,
        effective_policy_revision=1,
        connection_generation=0,
        claim=None,
        verified_session=None,
    )


async def test_revoked_admission_blocks_before_any_domain_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restricted group never reaches the real command service at all."""

    storage = AdmissionStorageFake(
        stored_policy(1, {"mode": "blacklist", "group_ids": [GROUP_ID]})
    )
    await prepare_control_plane(monkeypatch, storage)
    package = require_qq_contract(
        "QQAdmissionToken",
        "QQ_ADMISSION_STATE_KEY",
        "install_qq_authority",
        "recheck_qq_effect",
    )
    token = _business_token(package)
    state = {package.QQ_ADMISSION_STATE_KEY: token}
    runtime, _config = await started_runtime()

    async def resolve_group(_app_id: str, _group_openid: str) -> int:
        return GROUP_ID

    adapter = RouletteQQAdapter(service=unreachable_service(), runtime=runtime)
    with registry_isolation_context():
        install_qq_authority_adapter(resolve_group=resolve_group)
        try:
            bot = QQProbeBot(APP_ID)
            event = make_group_at(content="/轮盘 开局")
            # ``unreachable_service()`` raises if the domain store is touched, so a
            # silent ``None`` here proves the front door (R5) really denied.
            assert await adapter.handle(bot, event, state=state) is None
        finally:
            package.clear_qq_authority()
    await runtime.close()


@pytest.fixture
async def harness() -> AsyncIterator[Tsk279Harness]:
    async for current in harness_fixture_body():
        yield current


def _group_resolver(harness: Tsk279Harness) -> Any:
    """Build the canonical resolver from the real binding transaction."""

    async def resolve_group(app_id: str, group_openid: str) -> int | None:
        async with harness.session_factory() as session, session.begin():
            group = await BindingTransaction(session).resolve_group(
                app_id=app_id,
                group_openid=group_openid,
                lock=False,
            )
        if group is None:
            return None
        value = int(group.group_id)
        return value if value > 0 else None

    return resolve_group


async def _receipt_count(
    harness: Tsk279Harness,
    current: Any,
    message_id: str,
) -> int:
    async with harness.session_factory() as session:
        return int(
            await session.scalar(
                text(
                    "SELECT count(*) FROM komari_roulette_command_receipts "
                    "WHERE app_id = :app_id AND group_openid = :group_openid "
                    "AND inbound_msg_id = :msg"
                ),
                {
                    "app_id": current.app_id,
                    "group_openid": current.group_openid,
                    "msg": message_id,
                },
            )
            or 0
        )


@PG_REQUIRED
async def test_admitted_token_commits_and_revocation_denies_the_same_token(
    harness: Tsk279Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real admission + binding + PG: one admitted send, then a denied recheck."""

    from komari_bot.plugins import group_admission

    storage = AdmissionStorageFake(
        stored_policy(1, {"mode": "blacklist", "group_ids": []})
    )
    await prepare_control_plane(monkeypatch, storage)
    service = service_for(
        harness,
        projector=CountingProjector(metadata={"keyboard": '{"rows": []}'}),
        random_source=CountingRandom(),
    )
    runtime, _config = await started_runtime()
    adapter = RouletteQQAdapter(service=service, runtime=runtime)

    async with harness.scope("gate-pg") as current:
        numeric_group = 279501
        member_qq = 6_000_000_000 + int(uuid4().int % 1_000_000_000)
        await harness.binding_manager.bind_group_member(
            app_id=current.app_id,
            group_id=str(numeric_group),
            group_openid=current.group_openid,
            member_qq=str(member_qq),
            member_openid=current.member_openid,
            character_name="Seat 1",
            bot_self_id="tsk267-test-bot",
        )
        bot = QQProbeBot(current.app_id)
        with registry_isolation_context():
            install_qq_authority_adapter(resolve_group=_group_resolver(harness))
            try:
                admitted_event = make_group_at(
                    content="/轮盘 开局",
                    group_openid=current.group_openid,
                    member_openid=current.member_openid,
                    message_id="gate-pg-1",
                )
                admitted_token = await group_admission.qualify_qq_event(
                    bot, admitted_event
                )
                assert admitted_token is not None
                assert admitted_token.scope == "business"

                # Mint the second token *before* the revocation: the point is that
                # the recheck denies an already-valid token.
                denied_event = make_group_at(
                    content="/轮盘 开局",
                    group_openid=current.group_openid,
                    member_openid=current.member_openid,
                    message_id="gate-pg-2",
                )
                denied_token = await group_admission.qualify_qq_event(
                    bot, denied_event
                )
                assert denied_token is not None

                sender = ScriptedQQBot(current.app_id)
                assert (
                    await adapter.handle(
                        sender,
                        admitted_event,
                        state=admission_state(token=admitted_token),
                    )
                    is DeliveryOutcome.DELIVERED
                )
                assert (
                    await _receipt_count(harness, current, "gate-pg-1") == 1
                )
                assert len(sender.network_calls) == 1

                storage.deliver(
                    stored_policy(
                        2, {"mode": "blacklist", "group_ids": [numeric_group]}
                    )
                )
                denied_sender = ScriptedQQBot(current.app_id)
                assert (
                    await adapter.handle(
                        denied_sender,
                        denied_event,
                        state=admission_state(token=denied_token),
                    )
                    is None
                )
                assert (
                    await _receipt_count(harness, current, "gate-pg-2") == 0
                )
                assert denied_sender.calls == []
            finally:
                group_admission.clear_qq_authority()
                with suppress(Exception):
                    await runtime.close()
