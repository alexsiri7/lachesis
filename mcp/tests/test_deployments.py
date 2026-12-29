"""Unit tests for mcp/deployments.py — production deployment filtering and verdict reduction."""

from __future__ import annotations

import inspect
import subprocess
import sys
from pathlib import Path

from deployments import (
    DEPLOYMENT_SCAN_LIMIT,
    deployment_verdict,
    is_production_deployment,
    production_deployments,
    single_deployment_verdict,
)

_MCP_DIR = Path(__file__).resolve().parent.parent


def _deploy(deployment_id: int = 1, *, production: bool = True, task: str = "deploy") -> dict:
    return {
        "id": deployment_id,
        "task": task,
        "environment": "production" if production else "preview",
        "production_environment": production,
    }


def test_deployment_rules_are_synchronous_and_import_no_io_modules() -> None:
    for fn in (
        is_production_deployment,
        production_deployments,
        single_deployment_verdict,
        deployment_verdict,
    ):
        assert not inspect.iscoroutinefunction(fn)
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, deployments; "
            "bad = sorted({'db', 'github', 'httpx'} & set(sys.modules)); "
            "assert not bad, bad",
        ],
        cwd=_MCP_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr


def test_production_deployments_filters_and_caps_at_scan_limit() -> None:
    items = [
        _deploy(1, production=False),
        _deploy(2, task="deploy:migrations"),
        *(_deploy(i) for i in range(3, 10)),
    ]

    filtered = production_deployments(items)

    assert [d["id"] for d in filtered] == list(range(3, 3 + DEPLOYMENT_SCAN_LIMIT))


def test_single_deployment_verdict_skips_inactive_and_non_terminal_statuses() -> None:
    statuses = [
        {"state": "inactive"},
        {"state": "in_progress"},
        {"state": "success", "log_url": "https://example/log"},
    ]
    assert single_deployment_verdict(statuses) == {
        "state": "success",
        "url": "https://example/log",
    }


def test_single_deployment_verdict_falls_back_to_target_url_and_maps_error_to_failure() -> None:
    assert single_deployment_verdict([{"state": "error", "target_url": "https://example/err"}]) == {
        "state": "failure",
        "url": "https://example/err",
    }


def test_single_deployment_verdict_reports_pending_when_no_terminal_status() -> None:
    assert single_deployment_verdict([{"state": "in_progress"}]) == {
        "state": "pending",
        "url": None,
    }
    assert single_deployment_verdict([]) == {"state": "pending", "url": None}


def test_deployment_verdict_returns_none_for_empty_list() -> None:
    assert deployment_verdict([]) is None


def test_deployment_verdict_lets_success_beat_a_sibling_failure() -> None:
    verdict = deployment_verdict(
        [
            [{"state": "failure", "log_url": "https://example/fail"}],
            [{"state": "success", "log_url": "https://example/ok"}],
        ]
    )
    assert verdict == {"state": "success", "url": "https://example/ok"}


def test_deployment_verdict_reports_pending_and_prefers_failure_over_pending() -> None:
    assert deployment_verdict([[{"state": "queued"}]]) == {"state": "pending", "url": None}
    assert deployment_verdict(
        [
            [{"state": "in_progress"}],
            [{"state": "failure", "target_url": "https://example/fail"}],
        ]
    ) == {"state": "failure", "url": "https://example/fail"}
    assert deployment_verdict(
        [
            [{"state": "failure", "target_url": "https://example/fail"}],
            [{"state": "in_progress"}],
        ]
    ) == {"state": "failure", "url": "https://example/fail"}


def test_deployment_verdict_withholds_failure_and_pending_when_a_sibling_is_unreadable() -> None:
    failed = [{"state": "failure", "log_url": "https://example/fail"}]
    assert deployment_verdict([failed, None]) is None
    assert deployment_verdict([[{"state": "in_progress"}], None]) is None


def test_deployment_verdict_reports_success_past_an_unreadable_sibling() -> None:
    assert deployment_verdict([None, [{"state": "success", "log_url": "https://example/ok"}]]) == {
        "state": "success",
        "url": "https://example/ok",
    }
