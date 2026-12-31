"""Plan usage plugin: status line, usage tool, saved measurements and budget guard."""

from __future__ import annotations

import json

from harness import run_plan_usage, scenario

NOW = "2026-10-08T08:00:00Z"
SEVEN_DAY_WINDOW = {
    "kind": "seven_day",
    "percentUsed": 38,
    "resetsAt": "2026-10-10T15:00:00Z",
}
FIVE_HOUR_WINDOW = {
    "kind": "five_hour",
    "percentUsed": 60,
    "resetsAt": "2026-10-08T10:30:00Z",
}


def _guard_file(*, mode: str) -> dict[str, str]:
    return {
        "/cfg/budget-guard.json": json.dumps(
            {
                "enabled": True,
                "fiveHourCapPercent": 60,
                "weeklyCapPercent": 65,
                "mode": mode,
            }
        )
    }


@scenario("plan-usage", "Reading usage in a session")
def test_reading_usage_in_a_session() -> None:
    out = run_plan_usage(
        now=NOW,
        rate_limits=[SEVEN_DAY_WINDOW],
        calls=["mcp__plan-usage__usage"],
    )

    assert "usage" in out["tools"]
    assert out["status"] == ["7d 38%/67% ↺2d 7h"]
    usage_text = out["calls"][0]["result"]
    assert "38% used" in usage_text
    assert "67% of the window elapsed" in usage_text
    assert "2d 7h" in usage_text


@scenario("plan-usage", "Measurement saved")
def test_measurement_saved() -> None:
    windows = [FIVE_HOUR_WINDOW, SEVEN_DAY_WINDOW]
    out = run_plan_usage(now=NOW, rate_limits=windows)

    saved = json.loads(out["written"]["/cfg/plan-usage.json"])
    assert saved["recordedAt"] == "2026-10-08T08:00:00.000Z"
    assert saved["rateLimits"] == windows

    failed = run_plan_usage(
        now=NOW,
        rate_limits=[SEVEN_DAY_WINDOW],
        calls=["Bash"],
        fail_write=True,
    )
    assert failed["status"] == ["7d 38%/67% ↺2d 7h"]
    assert failed["written"] == {}
    assert failed["calls"] == [{"result": "ran"}]


@scenario("plan-usage", "Cap reached")
def test_cap_reached() -> None:
    out = run_plan_usage(
        now=NOW,
        rate_limits=[FIVE_HOUR_WINDOW, SEVEN_DAY_WINDOW],
        files=_guard_file(mode="wrap-up"),
        calls=["Bash", "mcp__lachesis__add_note"],
    )

    ordinary, note = out["calls"]
    assert ordinary["result"] == "ran"
    context = "\n".join(ordinary["context"])
    assert "Finish the change in hand" in context
    assert "Do not start new work" in context
    assert note == {"result": "ran"}

    weekly = run_plan_usage(
        now=NOW,
        rate_limits=[
            {**FIVE_HOUR_WINDOW, "percentUsed": 10},
            {**SEVEN_DAY_WINDOW, "percentUsed": 65},
        ],
        files=_guard_file(mode="wrap-up"),
        calls=["Bash"],
    )
    assert "7-day window" in "\n".join(weekly["calls"][0]["context"])

    below = run_plan_usage(
        now=NOW,
        rate_limits=[
            {**FIVE_HOUR_WINDOW, "percentUsed": 59},
            {**SEVEN_DAY_WINDOW, "percentUsed": 64},
        ],
        files=_guard_file(mode="wrap-up"),
        calls=["Bash"],
    )
    assert below["calls"] == [{"result": "ran"}]


@scenario("plan-usage", "Cap reached in stop mode")
def test_cap_reached_in_stop_mode() -> None:
    out = run_plan_usage(
        now=NOW,
        rate_limits=[FIVE_HOUR_WINDOW, SEVEN_DAY_WINDOW],
        files=_guard_file(mode="stop"),
        calls=[
            "Bash",
            "mcp__lachesis__list_notes",
            "mcp__plan-usage__usage",
            "mcp__lachesis__add_note",
            "mcp__lachesis__report_usage",
            "mcp__lachesis__report_fuel",
            "mcp__lachesis__read_fuel",
        ],
    )

    ordinary, other_lachesis, usage, *exempt = out["calls"]
    assert "deny" in ordinary
    assert "deny" in other_lachesis
    assert "deny" not in usage and "60% used" in usage["result"]
    assert exempt == [{"result": "ran"}] * 4


@scenario("plan-usage", "Guard off")
def test_guard_off() -> None:
    out = run_plan_usage(
        now=NOW,
        rate_limits=[
            {**FIVE_HOUR_WINDOW, "percentUsed": 100},
            {**SEVEN_DAY_WINDOW, "percentUsed": 100},
        ],
        calls=["Bash"],
    )

    assert out["calls"] == [{"result": "ran"}]
