"""Pure budget and pace gate for starting work and planning a sprint."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

HoldReason = Literal["budget_spent", "over_pace"]


def fits(estimate: int | None, left_tokens: int) -> bool:
    """Whether work estimated at *estimate* fits *left_tokens*.

    Work with no estimate fits while any budget is left: with no history every
    estimate is missing, and leaving it out would stall all work.
    """
    return left_tokens > 0 and (estimate or 0) <= left_tokens


def over_pace(budget: Mapping[str, Any] | None) -> bool:
    """Whether *budget* is reported and spending is ahead of today's pace.

    An unknown pace (``within_pace`` is ``None``) holds nothing.
    """
    return budget is not None and budget["within_pace"] is False


def hold_reason(budget: Mapping[str, Any] | None, estimate: int | None) -> HoldReason | None:
    """Why work estimated at *estimate* may not start under *budget*, or ``None``.

    A missing budget holds nothing. Otherwise checks run in order: no budget left
    (``budget_spent``), spending ahead of pace (``over_pace``), and an estimate larger
    than what is left (``budget_spent``).
    """
    if budget is None:
        return None
    left_tokens: int = budget["left_tokens"]
    if left_tokens <= 0:
        return "budget_spent"
    if over_pace(budget):
        return "over_pace"
    if not fits(estimate, left_tokens):
        return "budget_spent"
    return None
