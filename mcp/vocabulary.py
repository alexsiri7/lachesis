"""Shared vocabulary and listing record types used across db, github, routing and due_work."""

from __future__ import annotations

from typing import Literal, TypedDict

AuditKind = Literal["architecture", "security", "clean-code", "tests", "requirements", "north-star"]

CLAUDE = "claude"
ANTIGRAVITY = "antigravity"
ANTIGRAVITY_PREFIX = f"{ANTIGRAVITY}/"


def is_antigravity(model: str) -> bool:
    """Whether *model* runs on Google Antigravity: reported as ``antigravity/<agy model>``."""
    return model.startswith(ANTIGRAVITY_PREFIX)


def is_claude(model: str) -> bool:
    return CLAUDE in model.lower() and not is_antigravity(model)


class IssueSummary(TypedDict):
    """One issue or pull request as the /issues listing reports it."""

    number: int
    title: str
    url: str
    body: str
    state: Literal["open", "closed"]
    labels: list[str]
    is_pull_request: bool
    merged: bool
    created_at: str | None
    updated_at: str | None
    closed_at: str | None
    state_reason: str | None
