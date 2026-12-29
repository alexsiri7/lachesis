"""Unit tests for mcp/budget_gate.py — pure budget and pace checks."""

from __future__ import annotations

import pytest

from budget_gate import fits, hold_reason, over_pace


def _budget(left_tokens: int, *, within_pace: bool | None = True) -> dict[str, int | bool | None]:
    return {"left_tokens": left_tokens, "within_pace": within_pace}


# ---------------------------------------------------------------------------
# fits
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("estimate", "left_tokens", "expected"),
    [
        (None, 1, True),
        (None, 0, False),
        (None, -10, False),
        (0, 1, True),
        (100, 100, True),
        (101, 100, False),
        (10, 0, False),
        (10, -5, False),
    ],
)
def test_fits(estimate: int | None, left_tokens: int, expected: bool) -> None:
    assert fits(estimate, left_tokens) is expected


# ---------------------------------------------------------------------------
# over_pace
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("budget", "expected"),
    [
        (None, False),
        (_budget(100, within_pace=True), False),
        (_budget(100, within_pace=None), False),
        (_budget(100, within_pace=False), True),
        (_budget(0, within_pace=False), True),
    ],
)
def test_over_pace(budget: dict[str, int | bool | None] | None, expected: bool) -> None:
    assert over_pace(budget) is expected


# ---------------------------------------------------------------------------
# hold_reason
# ---------------------------------------------------------------------------


def test_no_budget_holds_nothing() -> None:
    assert hold_reason(None, None) is None
    assert hold_reason(None, 10_000) is None


@pytest.mark.parametrize("estimate", [None, 0, 50])
def test_nothing_left_holds_as_budget_spent(estimate: int | None) -> None:
    assert hold_reason(_budget(0), estimate) == "budget_spent"
    assert hold_reason(_budget(-1), estimate) == "budget_spent"


@pytest.mark.parametrize("estimate", [None, 50, 100])
def test_over_pace_holds_when_budget_is_left(estimate: int | None) -> None:
    assert hold_reason(_budget(100, within_pace=False), estimate) == "over_pace"


def test_unknown_pace_holds_nothing_on_its_own() -> None:
    assert hold_reason(_budget(100, within_pace=None), None) is None
    assert hold_reason(_budget(100, within_pace=None), 50) is None
    assert hold_reason(_budget(100, within_pace=None), 101) == "budget_spent"
    assert hold_reason(_budget(0, within_pace=None), None) == "budget_spent"


def test_missing_estimate_allowed_when_budget_left_and_not_over_pace() -> None:
    assert hold_reason(_budget(1, within_pace=True), None) is None


def test_estimate_fit_boundary() -> None:
    assert hold_reason(_budget(100), 100) is None
    assert hold_reason(_budget(100), 101) == "budget_spent"


def test_precedence_when_several_hold_reasons_apply() -> None:
    # Nothing left beats over pace (and oversized estimate).
    assert hold_reason(_budget(0, within_pace=False), None) == "budget_spent"
    assert hold_reason(_budget(0, within_pace=False), 500) == "budget_spent"
    # Over pace beats an estimate larger than what is left when tokens remain.
    assert hold_reason(_budget(100, within_pace=False), 500) == "over_pace"
