"""Google Antigravity as a second capacity source: trials, and the work it is trusted for."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from harness import Lachesis, scenario

REPO = "owner/repo"
AGY = "gemini-3.8-flash-low"
NOW = datetime.now(UTC)


async def _ok(lachesis: Lachesis, tool: str, arguments: dict[str, Any]) -> Any:
    result = await lachesis.call_tool(tool, arguments)
    assert not result.is_error, result.text
    return result.json()


def _issue(number: int) -> dict[str, Any]:
    stamp = (NOW - timedelta(hours=2)).isoformat()
    return {
        "number": number,
        "id": 1000 + number,
        "node_id": f"I_{number}",
        "title": f"Issue {number}",
        "body": "",
        "state": "closed",
        "labels": [],
        "assignees": [],
        "html_url": f"https://github.com/{REPO}/issues/{number}",
        "created_at": stamp,
        "updated_at": stamp,
        "closed_at": stamp,
        "state_reason": "completed",
    }


async def _factory(lachesis: Lachesis, *, claude_used_percent: float) -> None:
    await _ok(lachesis, "register_repo", {"repo": REPO})
    await _ok(
        lachesis,
        "register_account",
        {"name": "factory", "share_percent": 100, "primary": True},
    )
    await _ok(
        lachesis,
        "report_fuel",
        {
            "account": "factory",
            "weekly_used_percent": claude_used_percent,
            "weekly_resets_at": (NOW + timedelta(days=3)).isoformat(),
            "overflow_spent_usd": 0,
            "overflow_cap_usd": 0,
        },
    )
    lachesis.github.on("GET", f"/repos/{REPO}/pulls", json=[])
    registered = await _ok(lachesis, "register_antigravity_models", {"models": [AGY]})
    assert registered["models"] == [AGY]


async def _clean_triage_runs(lachesis: Lachesis, count: int) -> None:
    """*count* clean, merged triage runs by the Antigravity model on 1-point issues."""
    items = {}
    for number in range(100, 100 + count):
        items[number] = _issue(number)
        lachesis.github.on("GET", f"/repos/{REPO}/issues/{number}", json=items[number])
    lachesis.github.on("GET", f"/repos/{REPO}/issues", json=list(items.values()))
    for number in items:
        await _ok(lachesis, "size_issue", {"repo": REPO, "issue": number, "size": 1})
        await _ok(
            lachesis,
            "report_usage",
            {
                "repo": REPO,
                "issue": number,
                "model": f"antigravity/{AGY}",
                "kind": "triage",
                "tokens_in": 50,
                "tokens_out": 50,
                "account": "factory",
            },
        )


@scenario("model-routing", "Antigravity model trialled")
async def test_antigravity_model_trialled(lachesis: Lachesis) -> None:
    await _factory(lachesis, claude_used_percent=10)
    lachesis.github.on("GET", f"/repos/{REPO}/issues", json=[])

    routed = await _ok(lachesis, "route_run", {"kind": "triage", "size": 1})

    assert routed["via"] == "antigravity"
    assert routed["model"] == AGY
    assert routed["trial"] is True
    assert routed["account"] is None


@scenario("model-routing", "Antigravity trials outside the trial share")
async def test_antigravity_trials_outside_the_trial_share(lachesis: Lachesis) -> None:
    await _factory(lachesis, claude_used_percent=10)
    # An overflow model's trial runs reported every token the sprint spent: the share is gone.
    items = {number: _issue(number) for number in range(200, 203)}
    for number, item in items.items():
        lachesis.github.on("GET", f"/repos/{REPO}/issues/{number}", json=item)
    lachesis.github.on("GET", f"/repos/{REPO}/issues", json=list(items.values()))
    for number in items:
        await _ok(lachesis, "size_issue", {"repo": REPO, "issue": number, "size": 1})
        await _ok(
            lachesis,
            "report_usage",
            {
                "repo": REPO,
                "issue": number,
                "model": "deepseek/deepseek-chat",
                "kind": "triage",
                "tokens_in": 10**12,
                "tokens_out": 0,
                "cost_usd": 0.01,
                "account": "factory",
            },
        )
    sprint = await _ok(lachesis, "read_sprint", {})
    assert sprint["trial_spent_tokens"] >= sprint["trial_budget_tokens"]

    routed = await _ok(lachesis, "route_run", {"kind": "triage", "size": 1})

    assert routed["via"] == "antigravity"
    assert routed["model"] == AGY
    assert routed["trial"] is True


@scenario("model-routing", "Trusted Antigravity model goes first")
async def test_trusted_antigravity_model_goes_first(lachesis: Lachesis) -> None:
    await _factory(lachesis, claude_used_percent=10)
    await _clean_triage_runs(lachesis, 5)

    routed = await _ok(lachesis, "route_run", {"kind": "triage", "size": 1})

    assert routed["via"] == "antigravity"
    assert routed["model"] == AGY
    assert routed["trial"] is False


@scenario("model-routing", "Claude keeps unsized work and emergencies")
async def test_claude_keeps_unsized_work_and_emergencies(lachesis: Lachesis) -> None:
    await _factory(lachesis, claude_used_percent=10)
    await _clean_triage_runs(lachesis, 5)

    for arguments in ({"kind": "triage"}, {"kind": "triage", "size": 1, "emergency": True}):
        routed = await _ok(lachesis, "route_run", arguments)

        assert routed["via"] == "allowance"
        assert routed["model"] == "claude"


@scenario("model-routing", "Antigravity when Claude is short")
async def test_antigravity_when_claude_is_short(lachesis: Lachesis) -> None:
    await _factory(lachesis, claude_used_percent=100)
    await _clean_triage_runs(lachesis, 5)

    routed = await _ok(lachesis, "route_run", {"kind": "triage", "size": 1})

    assert routed["via"] == "antigravity"
    assert routed["model"] == AGY
    assert routed["trial"] is False


@scenario("model-routing", "Claude reviews a trial")
async def test_claude_reviews_a_trial(lachesis: Lachesis) -> None:
    await _factory(lachesis, claude_used_percent=10)
    await _clean_triage_runs(lachesis, 5)

    routed = await _ok(lachesis, "route_run", {"kind": "implementation", "size": 3})

    assert (routed["via"], routed["model"]) == ("antigravity", AGY)
    assert routed["trial"] is True
    assert routed["account"] == "factory"


@scenario("model-routing", "No trial without its reviewer")
async def test_no_trial_without_its_reviewer(lachesis: Lachesis) -> None:
    await _factory(lachesis, claude_used_percent=100)
    await _clean_triage_runs(lachesis, 5)

    routed = await _ok(lachesis, "route_run", {"kind": "implementation", "size": 3})

    assert routed["via"] != "antigravity"
    assert routed["model"] != AGY


async def test_registration_checks_model_ids_and_turns_off(lachesis: Lachesis) -> None:
    bad = await lachesis.call_tool(
        "register_antigravity_models", {"models": ["x; rm -rf /"]}
    )
    assert bad.is_error
    await _ok(lachesis, "register_antigravity_models", {"models": [AGY, AGY]})
    assert (await _ok(lachesis, "list_antigravity_models", {}))["models"] == [AGY]
    await _ok(lachesis, "register_antigravity_models", {"models": []})
    assert (await _ok(lachesis, "list_antigravity_models", {}))["models"] == []


async def test_no_antigravity_registered_routes_as_before(lachesis: Lachesis) -> None:
    await _ok(
        lachesis,
        "register_account",
        {"name": "factory", "share_percent": 100, "primary": True},
    )
    lachesis.github.on("GET", f"/repos/{REPO}/issues", json=[])

    routed = await _ok(lachesis, "route_run", {"kind": "triage", "size": 1})

    assert routed["via"] == "allowance"
    assert routed["model"] == "claude"


def _buckets(gemini_weekly: float, gemini_five_hour: float) -> list[dict[str, Any]]:
    def bucket(group: str, window: str, left: float, hours: int) -> dict[str, Any]:
        resets_at = (NOW + timedelta(hours=hours)).isoformat()
        return {
            "group": group,
            "window": window,
            "remaining_percent": left,
            "resets_at": resets_at,
        }

    return [
        bucket("Gemini Models", "weekly", gemini_weekly, 100),
        bucket("Gemini Models", "5h", gemini_five_hour, 3),
        bucket("Claude and GPT models", "weekly", 100, 160),
        bucket("Claude and GPT models", "5h", 100, 4),
    ]


@scenario("model-routing", "Antigravity quota reported")
async def test_antigravity_quota_reported(lachesis: Lachesis) -> None:
    await _factory(lachesis, claude_used_percent=10)

    await _ok(lachesis, "report_antigravity_fuel", {"buckets": _buckets(81, 68)})
    fuel = await _ok(lachesis, "read_fuel", {})

    [gemini] = [
        g for g in fuel["antigravity"]["groups"] if g["group"] == "Gemini Models"
    ]
    [weekly] = [limit for limit in gemini["limits"] if limit["window"] == "weekly"]
    assert weekly["remaining_percent"] == 81
    assert gemini["paused"] is False


@scenario("model-routing", "Antigravity paused at its floor")
async def test_antigravity_paused_at_its_floor(lachesis: Lachesis) -> None:
    await _factory(lachesis, claude_used_percent=10)
    lachesis.github.on("GET", f"/repos/{REPO}/issues", json=[])
    await _ok(
        lachesis, "register_antigravity_models", {"models": ["gemini-4-neon-high"]}
    )
    await _ok(lachesis, "report_antigravity_fuel", {"buckets": _buckets(81, 8)})

    routed = await _ok(lachesis, "route_run", {"kind": "triage", "size": 1})

    assert routed["via"] != "antigravity"
    [paused] = routed["antigravity_paused"]
    assert (paused["model"], paused["group"]) == ("gemini-4-neon-high", "Gemini Models")
    assert paused["until"] == _buckets(81, 8)[1]["resets_at"]
