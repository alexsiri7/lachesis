"""Stand-in for Claude Code: runs the plan-usage plugin hooks through Node."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = Path(__file__).with_name("claude_code.mjs")
_PLUGIN = _ROOT / "plugins" / "plan-usage" / "hooks" / "register.ts"


def run_plan_usage(
    *,
    now: str,
    rate_limits: list[dict[str, Any]],
    calls: list[str] | None = None,
    files: dict[str, str] | None = None,
    env: dict[str, str] | None = None,
    cost: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run the plan-usage plugin's hooks against scripted usage, files and tool calls."""
    node = shutil.which("node")
    if node is None:
        raise RuntimeError("node must be on PATH to run plan-usage acceptance tests")

    payload = {
        "env": env or {"CLAUDE_CONFIG_DIR": "/cfg"},
        "files": files or {},
        "now": now,
        "usage": {
            "rateLimits": rate_limits,
            "context": context or {},
            **({"cost": cost} if cost is not None else {}),
        },
        "calls": calls or [],
    }
    result = subprocess.run(
        [node, str(_SCRIPT), str(_PLUGIN), json.dumps(payload)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"plan-usage runner failed (exit {result.returncode}): {result.stderr.strip()}"
        )
    return json.loads(result.stdout)
