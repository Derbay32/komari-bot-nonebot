"""Short-lived QQ binding evidence coordinator.

The coordinator owns temporary challenge authority.  It deliberately receives
all storage and clock dependencies from the plugin entry point and never owns
the shared ORM engine.
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from komari_bot.plugins.group_admission import (
    AdmissionQualification,
    QQAdmissionToken,
    QQAuthorityAdapter,
    QQBindClaim,
    QQEffectDecision,
    QQInitialBindRequest,
    QQVerifiedBindingSession,
    adjudicate,
    clear_qq_authority,
    get_runtime_state,
    install_qq_authority,
    recheck_qq_effect,
)

from .reply_evidence import (
    ReplyEvidence,
    ReplyEvidenceCollector,
    register_evidence_receiver,
    set_runtime_collectors,
)

GroupResolver = Callable[[str, str], Awaitable[int | None]]
MemberResolver = Callable[[str, str, str], Awaitable[int | None]]
Clock = Callable[[], datetime]


@dataclass(slots=True)
class _BindingRecord:
    request: QQInitialBindRequest
    claim: QQBindClaim
    collector: ReplyEvidenceCollector
    verified: QQVerifiedBindingSession | None = None
    evidence: ReplyEvidence | None = None


class QQBindingCoordinator:
    """Own one generation of QQ binding challenges and accepted evidence."""

    def __init__(
        self,
        *,
        collectors: Sequence[ReplyEvidenceCollector],
        group_resolver: GroupResolver,
        clock: Clock,
        member_resolver: MemberResolver | None = None,
        ban_checker: Callable[[int, str], Awaitable[bool]] | None = None,
    ) -> None:
        self._collectors = tuple(collectors)
        self._collectors_by_app: Mapping[str, ReplyEvidenceCollector] = {
            collector.app_id: collector for collector in self._collectors
        }
        if len(self._collectors_by_app) != len(self._collectors):
            raise ValueError("duplicate QQ collector app_id")  # noqa: TRY003
        self._group_resolver = group_resolver
        self._member_resolver = member_resolver
        self._ban_checker = ban_checker
        self._clock = clock
        self._generation = 0
        self._active = False
        self._counter = 0
        self._records: dict[tuple[str, str, str], _BindingRecord] = {}
        self._claims: dict[str, _BindingRecord] = {}
        self._locks: dict[tuple[str, str, str], asyncio.Lock] = {}

    def _now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None:
            raise ValueError("clock must return a timezone-aware datetime")  # noqa: TRY003
        return value.astimezone(UTC)

    def _key(self, request: QQInitialBindRequest) -> tuple[str, str, str]:
        return (request.app_id, request.group_openid, request.member_openid)

    def _lock_for(self, key: tuple[str, str, str]) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    def _record_current(self, record: _BindingRecord) -> bool:
        return (
            self._active
            and record.claim.connection_generation == self._generation
            and record.claim.expires_at > self._now()
            and self._claims.get(record.claim.session_code) is record
        )

    async def start(self) -> None:
        if self._active:
            return
        ban_checker = self._ban_checker
        if ban_checker is None:
            # A missing ban authority is a wiring error, not a fail-open mode.
            raise ValueError("ban_checker is required")  # noqa: TRY003
        self._active = True
        set_runtime_collectors(self._collectors)
        install_qq_authority(
            QQAuthorityAdapter(
                resolve_group=self._group_resolver,
                claim_initial_bind=self.claim_initial_bind,
                resolve_binding_session=self.resolve_verified_binding_session,
                is_command_banned=ban_checker,
                claim_is_current=self._claim_is_current,
                binding_session_is_current=self._binding_session_is_current,
                resolve_member=self._member_resolver,
            )
        )
        register_evidence_receiver(self.accept_reply_evidence)

    async def close(self) -> None:
        should_reset = self._active or bool(self._records) or bool(self._claims)
        self._active = False
        if should_reset:
            self.reset_generation()
        clear_qq_authority()
        register_evidence_receiver(None)
        set_runtime_collectors(())

    def reset_generation(self) -> None:
        self._generation += 1
        self._records.clear()
        self._claims.clear()
        for collector in self._collectors:
            collector.reset_connection()

    async def cancel(self, session_code: str) -> None:
        record = self._claims.pop(str(session_code), None)
        if record is None:
            return
        self._records.pop(self._key(record.request), None)
        record.collector.cancel_session(record.claim.session_code)

    async def claim_initial_bind(
        self,
        request: QQInitialBindRequest,
    ) -> QQBindClaim | None:
        generation = self._generation
        collector = self._collectors_by_app.get(request.app_id)
        if (
            not self._active
            or request.command.strip() != "/bind"
            or collector is None
            or not request.group_openid
            or not request.member_openid
            or not request.qq_message_id
        ):
            return None
        key = self._key(request)
        async with self._lock_for(key):
            if not self._active or generation != self._generation:
                return None
            # One authority read, inside the lock: the lock is the last step
            # before the mutation, so a pre-lock probe would add nothing but a
            # second cross-plugin round trip.
            if not await self._claim_authority(request):
                return None
            if not self._active or generation != self._generation:
                return None
            return self._claim_initial_bind_locked(
                request=request,
                collector=collector,
                key=key,
                generation=generation,
            )

    async def _claim_authority(
        self,
        request: QQInitialBindRequest,
    ) -> bool:
        """Ask group_admission whether an initial /bind claim may be opened.

        ``group_admission`` is the only interpreter of the admission policy
        (ADR-0012); this coordinator only supplies the group mapping it already
        owns.  An unmapped group may challenge only while an effective policy
        revision exists.
        """
        try:
            mapped_group_id = await self._group_resolver(
                request.app_id,
                request.group_openid,
            )
        except Exception:
            return False
        if mapped_group_id is None:
            return get_runtime_state().effective_revision is not None
        decision = adjudicate([mapped_group_id])
        return (
            decision.qualification is AdmissionQualification.BUSINESS
            and decision.effective_revision is not None
        )

    def _claim_initial_bind_locked(
        self,
        *,
        request: QQInitialBindRequest,
        collector: ReplyEvidenceCollector,
        key: tuple[str, str, str],
        generation: int,
    ) -> QQBindClaim | None:
        existing = self._records.get(key)
        if existing is not None and self._record_current(existing):
            return QQBindClaim(
                session_code=existing.claim.session_code,
                app_id=existing.claim.app_id,
                group_openid=existing.claim.group_openid,
                member_openid=existing.claim.member_openid,
                qq_message_id=existing.claim.qq_message_id,
                connection_generation=existing.claim.connection_generation,
                expires_at=existing.claim.expires_at,
                is_new=False,
            )
        if existing is not None:
            self._records.pop(key, None)
            self._claims.pop(existing.claim.session_code, None)
            collector.cancel_session(existing.claim.session_code)

        self._counter += 1
        session_code = f"qq274-{generation}-{self._counter}-{secrets.token_hex(4)}"
        claim = QQBindClaim(
            session_code=session_code,
            app_id=request.app_id,
            group_openid=request.group_openid,
            member_openid=request.member_openid,
            qq_message_id=request.qq_message_id,
            connection_generation=generation,
            expires_at=self._now() + timedelta(minutes=10),
            is_new=True,
        )
        collector.open_session(
            session_code=claim.session_code,
            group_openid=request.group_openid,
            member_openid=request.member_openid,
            original_command=request.command,
            qq_message_id=request.qq_message_id,
        )
        record = _BindingRecord(request=request, claim=claim, collector=collector)
        self._records[key] = record
        self._claims[claim.session_code] = record
        return claim

    def _claim_is_current(self, token: QQAdmissionToken) -> bool:
        """Synchronous pure freshness predicate for one challenge claim.

        Reads only this coordinator's own immutable records; it must never await
        or do I/O (``QQAuthorityAdapter.claim_is_current`` contract).  It is what
        replaces the former cross-plugin re-resolution round trip: freshness of a
        claim this coordinator already owns is a local fact.
        """
        claim = token.claim
        if claim is None:
            return False
        record = self._claims.get(claim.session_code)
        if record is None or not self._record_current(record):
            return False
        return (
            record.claim is claim
            and claim.is_new
            and token.qq_message_id == claim.qq_message_id
            and token.app_id == claim.app_id
            and token.group_openid == claim.group_openid
            and token.member_openid == claim.member_openid
            and token.connection_generation == self._generation
        )

    def _binding_session_is_current(
        self,
        session: QQVerifiedBindingSession,
    ) -> bool:
        """Synchronous pure freshness predicate for one verified session."""
        record = self._claims.get(session.session_code)
        return (
            record is not None
            and record.verified is session
            and self._record_current(record)
        )

    async def accept_reply_evidence(
        self,
        evidence: ReplyEvidence,
    ) -> QQAdmissionToken | None:
        generation = self._generation
        record = self._claims.get(evidence.session_code)
        if not self._active or record is None or not self._record_current(record):
            return None
        if (
            evidence.app_id != record.claim.app_id
            or evidence.group_openid != record.claim.group_openid
            or evidence.member_openid != record.claim.member_openid
            or evidence.qq_message_id != record.claim.qq_message_id
            or evidence.connection_generation != self._generation
            or evidence.original_command.strip() != "/bind"
        ):
            return None
        identity = self._evidence_identity(evidence)
        if identity is None:
            return None
        group_id, member_qq = identity
        revision = await self._authorize_evidence(
            record=record,
            generation=generation,
            group_id=group_id,
            member_qq=member_qq,
        )
        if revision is None:
            return None
        if not self._active or not self._record_current(record):
            return None
        verified = QQVerifiedBindingSession(
            session_code=record.claim.session_code,
            app_id=record.claim.app_id,
            group_openid=record.claim.group_openid,
            member_openid=record.claim.member_openid,
            qq_message_id=record.claim.qq_message_id,
            group_id=group_id,
            member_qq=member_qq,
            connection_generation=self._generation,
            expires_at=record.claim.expires_at,
        )
        record.evidence = evidence
        record.verified = verified
        return QQAdmissionToken(
            scope="binding",
            app_id=verified.app_id,
            group_openid=verified.group_openid,
            member_openid=verified.member_openid,
            qq_message_id=evidence.qq_message_id,
            group_id=verified.group_id,
            member_qq=verified.member_qq,
            effective_policy_revision=revision,
            connection_generation=verified.connection_generation,
            claim=None,
            verified_session=verified,
        )

    @staticmethod
    def _evidence_identity(evidence: ReplyEvidence) -> tuple[int, int] | None:
        try:
            group_id = int(str(evidence.group_id).strip())
            member_qq = int(str(evidence.member_qq).strip())
        except (TypeError, ValueError):
            return None
        if group_id <= 0 or member_qq <= 0:
            return None
        return group_id, member_qq

    async def _authorize_evidence(  # noqa: PLR0911 — 每个失败分支都必须显式拒绝
        self,
        *,
        record: _BindingRecord,
        generation: int,
        group_id: int,
        member_qq: int,
    ) -> int | None:
        """Re-read admission authority for evidence in the ADR-0012 order.

        The mapped group must not conflict, the group must be admitted, the ban
        authority gets one read, and the admission decision is the last
        synchronous step after that await.
        """
        ban_checker = self._ban_checker
        if ban_checker is None:
            return None
        try:
            mapped_group_id = await self._group_resolver(
                record.claim.app_id,
                record.claim.group_openid,
            )
        except Exception:
            return None
        if (
            (mapped_group_id is not None and mapped_group_id != group_id)
            or not self._active
            or generation != self._generation
        ):
            return None
        decision = adjudicate([group_id])
        if (
            decision.qualification is not AdmissionQualification.BUSINESS
            or decision.effective_revision is None
        ):
            return None
        try:
            banned = await ban_checker(member_qq, "command")
        except Exception:
            return None
        if banned:
            return None
        decision = adjudicate([group_id])
        if (
            not self._active
            or generation != self._generation
            or decision.qualification is not AdmissionQualification.BUSINESS
            or decision.effective_revision is None
        ):
            return None
        return decision.effective_revision

    async def resolve_verified_binding_session(
        self,
        app_id: str,
        group_openid: str,
        member_openid: str,
    ) -> QQVerifiedBindingSession | None:
        record = self._records.get((app_id, group_openid, member_openid))
        if record is None or record.verified is None or not self._record_current(record):
            return None
        return record.verified

    async def recheck(
        self,
        token: QQAdmissionToken,
        *,
        effect: str,
    ) -> QQEffectDecision:
        """Delegate one effect recheck to the shared admission authority.

        The coordinator only contributes liveness: while it is closed nothing may
        be admitted.  Claim/session freshness is already part of the atomic
        adapter, so this is a single pass, not a coordinator pre-check followed by
        the same check again inside ``group_admission``.
        """
        scope: Literal["business", "binding_challenge", "binding"]
        match effect:
            case "business" | "binding_challenge" | "binding":
                scope = effect
            case _:
                scope = "business"
        if not self._active:
            return QQEffectDecision(
                allowed=False,
                effect=scope,
                reason_code="coordinator_closed",
                effective_policy_revision=None,
            )
        return await recheck_qq_effect(token, effect=scope)


__all__ = ["QQBindingCoordinator"]
