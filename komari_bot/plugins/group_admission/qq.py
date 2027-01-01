"""QQ group admission contract and effect recheck seam.

The QQ adapter has a separate identity space from OneBot.  This module keeps
that distinction explicit and exposes one atomic authority adapter to the
binding and ban plugins; it never imports either plugin.

The whole external authority surface is installed in one assignment
(:func:`install_qq_authority`) and withdrawn in one (:func:`clear_qq_authority`),
so a reader always sees a complete authority or none at all.  Policy stays here:
no adapter member may interpret admission policy, and none of them may be
skipped, because that is exactly how a half-wired seam silently admits effects.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from nonebot.adapters.qq import Bot as QQBot
from nonebot.adapters.qq.event import GroupAtMessageCreateEvent

from . import runtime as _runtime_module
from .contracts import AdmissionIntent, AdmissionQualification

if TYPE_CHECKING:
    from nonebot.adapters import Bot, Event

type QQScope = Literal["business", "binding_challenge", "binding"]
type QQGroupResolver = Callable[[str, str], Awaitable[int | None]]
type QQInitialBindClaimer = Callable[[QQInitialBindRequest], Awaitable[QQBindClaim | None]]
type QQBindingSessionResolver = Callable[
    [str, str, str], Awaitable["QQVerifiedBindingSession | None"]
]
type QQBanChecker = Callable[[int, str], Awaitable[bool]]
type QQMemberResolver = Callable[[str, str, str], Awaitable[int | None]]
#: 同步纯新鲜度谓词：只读调用方自己的不可变记录，禁止 await 或 I/O。
type QQClaimValidator = Callable[[QQAdmissionToken], bool]
#: 同步纯新鲜度谓词：只读调用方自己的不可变记录，禁止 await 或 I/O。
type QQSessionValidator = Callable[[QQVerifiedBindingSession], bool]

QQ_ADMISSION_STATE_KEY = "komari_bot.group_admission.qq_admission"


@dataclass(frozen=True, slots=True, kw_only=True)
class QQBindClaim:
    session_code: str
    app_id: str
    group_openid: str
    member_openid: str
    qq_message_id: str
    connection_generation: int
    expires_at: datetime
    is_new: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class QQInitialBindRequest:
    app_id: str
    group_openid: str
    member_openid: str
    qq_message_id: str
    command: str


@dataclass(frozen=True, slots=True, kw_only=True)
class QQVerifiedBindingSession:
    session_code: str
    app_id: str
    group_openid: str
    member_openid: str
    qq_message_id: str
    group_id: int
    member_qq: int
    connection_generation: int
    expires_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class QQAdmissionToken:
    scope: QQScope
    app_id: str
    group_openid: str
    member_openid: str
    qq_message_id: str
    group_id: int | None
    member_qq: int | None
    effective_policy_revision: int | None
    connection_generation: int
    claim: QQBindClaim | None
    verified_session: QQVerifiedBindingSession | None


@dataclass(frozen=True, slots=True, kw_only=True)
class QQEffectDecision:
    allowed: bool
    effect: QQScope
    reason_code: str
    effective_policy_revision: int | None


@dataclass(frozen=True, slots=True, kw_only=True)
class QQAuthorityAdapter:
    """One atomic installation of every external QQ authority read.

    ``group_admission`` never imports the binding or ban plugin; this object is
    the whole dependency-inversion surface (ADR-0012).  Nothing here interprets
    policy: every member is a read the admission runtime is not allowed to
    perform itself, so the adapter can never grow an ``is_group_allowed``.

    ``is_command_banned`` is required: a missing ban checker must be an
    installation-time ``TypeError``, never a silent fail-open.  It is still
    called only for evidence-proven numeric QQ ids, so an unmapped member is
    never gated globally by ``openid``.

    ``claim_is_current`` and ``binding_session_is_current`` are synchronous pure
    freshness predicates over the caller's own immutable records.  They must not
    await or do I/O: their only job is to let the caller re-publish a fact it
    already owns after an awaited authority read, instead of a round-trip
    re-resolution.  Both are re-evaluated *after* the last ``await`` of an effect
    recheck, so a record invalidated while awaiting can never be admitted.
    """

    resolve_group: QQGroupResolver
    claim_initial_bind: QQInitialBindClaimer
    resolve_binding_session: QQBindingSessionResolver
    is_command_banned: QQBanChecker
    claim_is_current: QQClaimValidator
    binding_session_is_current: QQSessionValidator
    resolve_member: QQMemberResolver | None = None


# The single-slot QQ authority holder: readers observe the previous complete
# adapter or this one, never a half-wired surface.
@dataclass(slots=True)
class _QQAuthorityState:
    """The single-slot QQ authority holder (module-private PluginState).

    One mutable attribute is the whole atomicity: every reader resolves
    ``_state.adapter`` exactly once, so it observes either the previous whole
    adapter or the new whole adapter, never a half-wired surface.  Crossing
    ``importlib.reload`` keeps working because the slot is swapped in place
    instead of rebinding a module-level name through ``global``.
    """

    adapter: QQAuthorityAdapter | None = None


_state = _QQAuthorityState()


def install_qq_authority(adapter: QQAuthorityAdapter) -> None:
    """Atomically publish one complete QQ authority, replacing any previous.

    A single frozen-adapter assignment is the atomicity: no observer can see a
    half-wired surface.  ``None`` is rejected on purpose, so "no authority" can
    only be expressed through :func:`clear_qq_authority`.
    """
    if not isinstance(adapter, QQAuthorityAdapter):
        raise TypeError("install_qq_authority requires a QQAuthorityAdapter")  # noqa: TRY003
    _state.adapter = adapter


def clear_qq_authority() -> None:
    """Atomically withdraw every QQ authority; idempotent and fail-closed."""
    _state.adapter = None


def _now() -> datetime:
    return datetime.now(UTC)


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, str) and value.strip().isdigit() and int(value.strip()) > 0:
        return int(value.strip())
    return None


def _event_values(event: GroupAtMessageCreateEvent) -> tuple[str, str, str, str] | None:
    group_openid = getattr(event, "group_openid", None)
    author = getattr(event, "author", None)
    member_openid = getattr(author, "member_openid", None)
    message_id = getattr(event, "id", None)
    command = getattr(event, "content", None)
    if not (
        isinstance(group_openid, str)
        and isinstance(member_openid, str)
        and isinstance(message_id, str)
        and isinstance(command, str)
        and group_openid.strip()
        and member_openid.strip()
        and message_id.strip()
        and command.strip()
    ):
        return None
    return (
        group_openid.strip(),
        member_openid.strip(),
        message_id.strip(),
        command.strip(),
    )


def _qq_app_id(bot: object) -> str | None:
    if not isinstance(bot, QQBot):
        return None
    info = getattr(bot, "bot_info", None)
    app_id = getattr(info, "id", None)
    if not isinstance(app_id, str) or not app_id.strip():
        return None
    return app_id.strip()


async def _current_group(
    authority: QQAuthorityAdapter,
    app_id: str,
    group_openid: str,
) -> tuple[int | None, bool]:
    """Return (group id, resolver succeeded).  ``None`` is a real miss."""
    try:
        group_id = await authority.resolve_group(app_id, group_openid)
    except Exception:
        return None, False
    canonical = _positive_int(group_id)
    if group_id is not None and canonical is None:
        return None, False
    return canonical, True


def _policy_result(group_id: int) -> tuple[bool, int | None]:
    result = _runtime_module._runtime.adjudicate(
        [group_id], intent=AdmissionIntent.BUSINESS
    )
    return (
        result.qualification is AdmissionQualification.BUSINESS,
        result.effective_revision,
    )


async def _is_banned(
    authority: QQAuthorityAdapter,
    member_qq: int | None,
) -> bool | None:
    """Return ``None`` when the ban authority itself is unavailable.

    ``member_qq is None`` means no evidence-proven numeric QQ, so the member is
    never gated by ``openid``: that is ``False`` by design, not a fallback.
    """
    if member_qq is None:
        return False
    try:
        return await authority.is_command_banned(member_qq, "command")
    except Exception:
        return None


def _valid_verified_session(
    session: QQVerifiedBindingSession,
    *,
    app_id: str,
    group_openid: str,
    member_openid: str,
) -> bool:
    now = _now()
    return (
        session.app_id == app_id
        and session.group_openid == group_openid
        and session.member_openid == member_openid
        and _positive_int(session.group_id) is not None
        and _positive_int(session.member_qq) is not None
        and session.expires_at > now
    )


async def _qualify_mapped_group(
    authority: QQAuthorityAdapter,
    app_id: str,
    group_openid: str,
    member_openid: str,
    qq_message_id: str,
    group_id: int,
) -> QQAdmissionToken | None:
    member_qq: int | None = None
    member_resolver = authority.resolve_member
    if member_resolver is not None:
        try:
            member_qq = _positive_int(
                await member_resolver(app_id, group_openid, member_openid)
            )
        except Exception:
            return None
    admitted, revision = _policy_result(group_id)
    banned = await _is_banned(authority, member_qq)
    admitted_after, revision_after = _policy_result(group_id)
    if (
        not admitted
        or revision is None
        or banned is None
        or banned
        or not admitted_after
        or revision_after is None
    ):
        return None
    return QQAdmissionToken(
        scope="business",
        app_id=app_id,
        group_openid=group_openid,
        member_openid=member_openid,
        qq_message_id=qq_message_id,
        group_id=group_id,
        member_qq=member_qq,
        effective_policy_revision=revision_after,
        connection_generation=0,
        claim=None,
        verified_session=None,
    )


async def _qualify_verified_session(
    authority: QQAuthorityAdapter,
    app_id: str,
    group_openid: str,
    member_openid: str,
    qq_message_id: str,
) -> tuple[bool, QQAdmissionToken | None]:
    """Return whether a missing binding session may continue to challenge."""
    try:
        verified = await authority.resolve_binding_session(
            app_id,
            group_openid,
            member_openid,
        )
    except Exception:
        return False, None
    if verified is None:
        return True, None
    valid_session = _valid_verified_session(
        verified,
        app_id=app_id,
        group_openid=group_openid,
        member_openid=member_openid,
    )
    admitted, revision = _policy_result(verified.group_id)
    banned = await _is_banned(authority, verified.member_qq)
    admitted_after, revision_after = _policy_result(verified.group_id)
    if (
        not valid_session
        or not admitted
        or revision is None
        or banned is None
        or banned
        or not admitted_after
        or revision_after is None
    ):
        return False, None
    return (
        False,
        QQAdmissionToken(
            scope="binding",
            app_id=app_id,
            group_openid=group_openid,
            member_openid=member_openid,
            qq_message_id=qq_message_id,
            group_id=verified.group_id,
            member_qq=verified.member_qq,
            effective_policy_revision=revision_after,
            connection_generation=verified.connection_generation,
            claim=None,
            verified_session=verified,
        ),
    )


async def _qualify_challenge(
    authority: QQAuthorityAdapter,
    app_id: str,
    group_openid: str,
    member_openid: str,
    qq_message_id: str,
    command: str,
) -> QQAdmissionToken | None:
    if command != "/bind":
        return None
    revision = _runtime_module._runtime.get_state().effective_revision
    if revision is None:
        return None
    request = QQInitialBindRequest(
        app_id=app_id,
        group_openid=group_openid,
        member_openid=member_openid,
        qq_message_id=qq_message_id,
        command=command,
    )
    try:
        claim = await authority.claim_initial_bind(request)
    except Exception:
        return None
    revision = _runtime_module._runtime.get_state().effective_revision
    claim_valid = (
        claim is not None
        and claim.app_id == app_id
        and claim.group_openid == group_openid
        and claim.member_openid == member_openid
        and (not claim.is_new or claim.qq_message_id == qq_message_id)
        and claim.expires_at > _now()
        and claim.connection_generation >= 0
    )
    if revision is None or not claim_valid or claim is None:
        return None
    return QQAdmissionToken(
        scope="binding_challenge",
        app_id=app_id,
        group_openid=group_openid,
        member_openid=member_openid,
        qq_message_id=qq_message_id,
        group_id=None,
        member_qq=None,
        effective_policy_revision=revision,
        connection_generation=claim.connection_generation,
        claim=claim,
        verified_session=None,
    )


async def qualify_qq_event(
    bot: Bot,
    event: Event,
) -> QQAdmissionToken | None:
    """Qualify one native QQ group-at event through explicit authority seams."""
    if type(event) is not GroupAtMessageCreateEvent:
        return None
    app_id = _qq_app_id(bot)
    values = _event_values(event)
    authority = _state.adapter
    if app_id is None or values is None or authority is None:
        return None
    group_openid, member_openid, qq_message_id, command = values
    group_id, resolver_ok = await _current_group(authority, app_id, group_openid)
    if not resolver_ok:
        return None
    if group_id is not None:
        return await _qualify_mapped_group(
            authority,
            app_id,
            group_openid,
            member_openid,
            qq_message_id,
            group_id,
        )
    continue_to_challenge, token = await _qualify_verified_session(
        authority,
        app_id,
        group_openid,
        member_openid,
        qq_message_id,
    )
    if token is not None or not continue_to_challenge:
        return token
    return await _qualify_challenge(
        authority,
        app_id,
        group_openid,
        member_openid,
        qq_message_id,
        command,
    )


def get_qq_admission_token(state: object) -> QQAdmissionToken | None:
    """Read the preprocessor handoff token without consuming it."""
    if not isinstance(state, dict):
        return None
    token = state.get(QQ_ADMISSION_STATE_KEY)
    return token if isinstance(token, QQAdmissionToken) else None


def _freshness_holds[ValueT](
    predicate: Callable[[ValueT], bool],
    value: ValueT,
) -> bool:
    """Run one synchronous freshness predicate; any failure means "not current".

    The predicate belongs to the consuming plugin, so its failure must never
    escape an effect recheck: an unreadable freshness fact is a rejected
    effect, not an admitted one.
    """
    try:
        return bool(predicate(value))
    except Exception:
        return False


async def recheck_qq_effect(
    token: QQAdmissionToken,
    *,
    effect: QQScope,
) -> QQEffectDecision:
    """Re-read all authority needed immediately before a QQ-side effect.

    The installed adapter is captured once per call: an install that happens
    while this call is awaiting is observed by the next call, never halfway
    through this one.  Every branch performs each asynchronous cross-plugin read
    at most once and finishes with the synchronous admission decision, so the
    effect is always judged against the policy that is current at the moment of
    the effect (ADR-0012).
    """

    # Validation comes first: an unknown effect name must never be coerced into
    # a real scope, because that would recheck the wrong authority.
    match effect:
        case "binding_challenge" | "binding" | "business":
            scope: QQScope = effect
        case _:
            return QQEffectDecision(
                allowed=False,
                effect="business",
                reason_code="invalid_effect",
                effective_policy_revision=None,
            )

    def reject(reason: str) -> QQEffectDecision:
        return QQEffectDecision(
            allowed=False,
            effect=scope,
            reason_code=reason,
            effective_policy_revision=_runtime_module._runtime.get_state().effective_revision,
        )

    authority = _state.adapter
    if authority is None:
        return reject("authority_unavailable")
    if not isinstance(token, QQAdmissionToken) or token.scope != scope:
        return reject("scope_mismatch")
    match scope:
        case "binding_challenge":
            return await _recheck_challenge(authority, token, scope, reject)
        case "binding":
            return await _recheck_binding(authority, token, scope, reject)
        case "business":
            return await _recheck_business(authority, token, scope, reject)


def _policy_decision(effect: QQScope, group_id: int) -> QQEffectDecision:
    """Final synchronous admission step for one already-authorized effect."""
    admitted, revision = _policy_result(group_id)
    return QQEffectDecision(
        allowed=admitted,
        effect=effect,
        reason_code="policy_admitted" if admitted else "policy_restricted",
        effective_policy_revision=revision,
    )


async def _recheck_business(
    authority: QQAuthorityAdapter,
    token: QQAdmissionToken,
    effect: QQScope,
    reject: Callable[[str], QQEffectDecision],
) -> QQEffectDecision:
    group_id, resolver_ok = await _current_group(
        authority,
        token.app_id,
        token.group_openid,
    )
    if not resolver_ok or group_id is None:
        return reject("group_unavailable")
    if token.group_id != group_id:
        return reject("scope_mismatch")
    member_qq = token.member_qq
    member_resolver = authority.resolve_member
    if member_resolver is not None:
        try:
            member_qq = _positive_int(
                await member_resolver(
                    token.app_id,
                    token.group_openid,
                    token.member_openid,
                )
            )
        except Exception:
            return reject("member_unavailable")
    banned = await _is_banned(authority, member_qq)
    if banned is None:
        return reject("ban_unavailable")
    if banned:
        return reject("user_banned")
    return _policy_decision(effect, group_id)


async def _recheck_binding(  # noqa: PLR0911 — 每个失败分支都必须显式拒绝
    authority: QQAuthorityAdapter,
    token: QQAdmissionToken,
    effect: QQScope,
    reject: Callable[[str], QQEffectDecision],
) -> QQEffectDecision:
    """One pass: resolve session, formal group, ban, then sync freshness."""
    try:
        session = await authority.resolve_binding_session(
            token.app_id,
            token.group_openid,
            token.member_openid,
        )
    except Exception:
        return reject("binding_unavailable")
    if session is None or not _valid_verified_session(
        session,
        app_id=token.app_id,
        group_openid=token.group_openid,
        member_openid=token.member_openid,
    ):
        return reject("binding_expired")
    if (
        token.verified_session is not session
        or session.connection_generation != token.connection_generation
        or token.group_id != session.group_id
        or token.member_qq != session.member_qq
    ):
        return reject("scope_mismatch")
    formal_group_id, resolver_ok = await _current_group(
        authority,
        token.app_id,
        token.group_openid,
    )
    if not resolver_ok:
        return reject("group_unavailable")
    if formal_group_id is not None and formal_group_id != session.group_id:
        return reject("scope_mismatch")
    banned = await _is_banned(authority, session.member_qq)
    if banned is None:
        return reject("ban_unavailable")
    if banned:
        return reject("user_banned")
    # The freshness predicate is synchronous and free, but it must run after the
    # last await: cancelling, resetting or closing the owning coordinator while
    # the ban authority was in flight still has to reject this effect.  The TTL
    # is re-read at the same point, because the predicate only owns membership
    # and generation, not the wall clock.
    if not _freshness_holds(authority.binding_session_is_current, session):
        return reject("binding_expired")
    if session.expires_at <= _now():
        return reject("binding_expired")
    return _policy_decision(effect, session.group_id)


async def _recheck_challenge(
    authority: QQAuthorityAdapter,
    token: QQAdmissionToken,
    effect: QQScope,
    reject: Callable[[str], QQEffectDecision],
) -> QQEffectDecision:
    """One pass: local claim freshness, one group read, freshness again."""
    if not _freshness_holds(authority.claim_is_current, token):
        return reject("challenge_unavailable")
    claim = token.claim
    if claim is None or claim.expires_at <= _now():
        return reject("challenge_expired")
    group_id, resolver_ok = await _current_group(
        authority,
        token.app_id,
        token.group_openid,
    )
    if not resolver_ok:
        return reject("group_unavailable")
    revision = _runtime_module._runtime.get_state().effective_revision
    # Both facts are re-read after the group await: the freshness predicate can
    # only speak about membership and generation, so the TTL is checked here as
    # well, before the final synchronous policy decision.
    if (
        revision is None
        or not _freshness_holds(authority.claim_is_current, token)
        or claim.expires_at <= _now()
    ):
        return reject("challenge_expired")
    if group_id is not None:
        # A group mapped after the challenge was minted is judged by its current
        # policy: an unknown group may challenge, a restricted one may not.
        return _policy_decision(effect, group_id)
    return QQEffectDecision(
        allowed=True,
        effect=effect,
        reason_code="binding_challenge_allowed",
        effective_policy_revision=revision,
    )


__all__ = [
    "QQ_ADMISSION_STATE_KEY",
    "QQAdmissionToken",
    "QQAuthorityAdapter",
    "QQBindClaim",
    "QQEffectDecision",
    "QQInitialBindRequest",
    "QQVerifiedBindingSession",
    "clear_qq_authority",
    "get_qq_admission_token",
    "install_qq_authority",
    "qualify_qq_event",
    "recheck_qq_effect",
]
