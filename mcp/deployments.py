"""Pure rules for deciding what production deployments say about a commit.

Reads nothing itself: the caller fetches the commit's deployments and their
status lists from GitHub, passing ``None`` for any sibling deployment whose
statuses could not be read.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Literal, TypedDict

DEPLOYMENT_SCAN_LIMIT = 5
TERMINAL_STATES = frozenset({"success", "failure", "error"})

DeploymentState = Literal["success", "failure", "pending"]


class DeploymentVerdict(TypedDict):
    """What the production deployments for one commit currently say."""

    state: DeploymentState
    url: str | None


def is_production_deployment(deployment: Mapping[str, Any]) -> bool:
    """Whether *deployment* is a production deploy rather than a preview or auxiliary task."""
    return bool(deployment.get("production_environment")) and deployment.get("task") == "deploy"


def production_deployments(
    deployments: Sequence[Mapping[str, Any]], *, limit: int = DEPLOYMENT_SCAN_LIMIT
) -> list[Mapping[str, Any]]:
    """Return up to *limit* production deployments from *deployments*, preserving order."""
    return [d for d in deployments if is_production_deployment(d)][:limit]


def single_deployment_verdict(statuses: Sequence[Mapping[str, Any]]) -> DeploymentVerdict:
    """Reduce one deployment's status list to its verdict, skipping non-terminal states.

    GitHub appends ``inactive`` whenever a later deployment supersedes an older
    one, so non-terminal statuses are skipped rather than read as still moving;
    a deployment with no terminal status yet is ``pending``.
    """
    outcome = next((s for s in statuses if s.get("state") in TERMINAL_STATES), None)
    if outcome is None:
        return {"state": "pending", "url": None}
    url = outcome.get("log_url") or outcome.get("target_url")
    state: DeploymentState = "success" if outcome["state"] == "success" else "failure"
    return {"state": state, "url": url}


def deployment_verdict(
    status_lists: Sequence[Sequence[Mapping[str, Any]] | None],
) -> DeploymentVerdict | None:
    """Reduce sibling production deployments' status lists to one verdict.

    Each element is one deployment's status list, or ``None`` when its statuses
    could not be read.  A ``success`` anywhere wins over a sibling failure or an
    unreadable sibling, while an unreadable sibling withholds a failure or
    pending verdict because it could be hiding a successful retry.
    """
    verdict: DeploymentVerdict | None = None
    unreadable = False
    for statuses in status_lists:
        if statuses is None:
            unreadable = True
            continue
        current = single_deployment_verdict(statuses)
        if current["state"] == "success":
            return current
        if current["state"] == "failure" or verdict is None:
            verdict = current
    if unreadable:
        return None
    return verdict
