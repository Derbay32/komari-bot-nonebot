"""Neutral chat generation result shared by DSH generation and fulfillment."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .image_failure import ImageFailureSummary


@dataclass(frozen=True)
class ReplyResult:
    """A generated chat candidate plus runtime facts owned outside the model.

    ``image_failure_summary`` is the safe aggregate used by the notification
    boundary for native image failures. No remote memory target is carried: a
    confirmed delivery merges the reply into the group's own conversation
    segment instead of freezing a per-reply retain target.

    ``admission_denied`` is the explicit group-admission denial terminal
    (ADR-0012): the generation seams that stop on a revoked policy set it so
    callers never have to reinterpret an empty body as a silent refusal.
    """

    content: str
    favorability_delta: int | None = None
    favorability_reason: str | None = None
    image_failure_summary: ImageFailureSummary | None = None
    admission_denied: bool = False


__all__ = ["ReplyResult"]
