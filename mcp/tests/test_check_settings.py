"""Tests for mcp/check_settings.py — the Dockerfile startup key-strength check."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

MCP_DIR = Path(__file__).resolve().parent.parent


def _run_check(secret_key: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "SECRET_KEY": secret_key}
    return subprocess.run(
        [sys.executable, "check_settings.py"],
        cwd=MCP_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize("secret_key", ["", "changeme", "a" * 31])
def test_refuses_weak_secret_key(secret_key: str) -> None:
    result = _run_check(secret_key)
    assert result.returncode == 1
    assert result.stderr.strip() == "SECRET_KEY must be at least 32 bytes"
    assert result.stdout == ""


def test_accepts_32_byte_secret_key() -> None:
    result = _run_check("a" * 32)
    assert result.returncode == 0
    assert result.stderr == ""
    assert result.stdout == ""
