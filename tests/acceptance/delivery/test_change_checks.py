"""Delivery change checks: unsafe-change screening and locked dependency auditing."""

from __future__ import annotations

import http.server
import json
import shlex
import shutil
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import yaml

from harness import scenario

ROOT = Path(__file__).resolve().parents[3]
UNSAFE_CHECK = ROOT / ".github" / "unsafe-change" / "check.py"
DEPENDENCY_AUDIT_WORKFLOW = ROOT / ".github" / "workflows" / "dependency-audit.yml"


def _run_unsafe_change(
    tmp_path: Path,
    *,
    issue_labels: list[str],
    changed_file: dict[str, Any],
    contents: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run ``.github/unsafe-change/check.py`` in a subprocess with GitHub API answers."""
    repo = "/repos/owner/repo"
    answers: dict[str, Any] = {
        f"{repo}/pulls/5": {
            "body": "Closes #7",
            "changed_files": 1,
            "base": {"sha": "base-sha"},
            "head": {"sha": "head-sha"},
        },
        "/graphql": {
            "data": {
                "repository": {
                    "pullRequest": {"closingIssuesReferences": {"nodes": [{"number": 7}]}}
                }
            }
        },
        f"{repo}/issues/7": {"labels": [{"name": name} for name in issue_labels]},
        f"{repo}/pulls/5/files?per_page=100&page=1": [changed_file],
        **{f"{repo}/contents/{path}": text for path, text in (contents or {}).items()},
    }
    runner = tmp_path / "run_check.py"
    runner.write_text(
        "\n".join(
            [
                "import io, json, os, runpy, sys, urllib.error, urllib.request",
                "answers = json.loads(os.environ['ANSWERS'])",
                "class Response(io.BytesIO):",
                "    def __enter__(self): return self",
                "    def __exit__(self, *args): pass",
                "def urlopen(req, timeout=None):",
                "    path = req.full_url.removeprefix('https://api.github.com')",
                "    if path not in answers:",
                "        raise urllib.error.HTTPError(req.full_url, 404, 'Not Found', {}, None)",
                "    body = answers[path]",
                "    data = body if isinstance(body, str) else json.dumps(body)",
                "    return Response(data.encode())",
                "urllib.request.urlopen = urlopen",
                "sys.argv = [os.environ['CHECK_PATH']]",
                "runpy.run_path(os.environ['CHECK_PATH'], run_name='__main__')",
            ]
        )
    )
    return subprocess.run(
        [sys.executable, str(runner)],
        env={
            "PATH": "",
            "ANSWERS": json.dumps(answers),
            "CHECK_PATH": str(UNSAFE_CHECK),
            "GITHUB_TOKEN": "stub-token",
            "GITHUB_REPOSITORY": "owner/repo",
            "PR_NUMBER": "5",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )


@contextmanager
def _osv_stub(vulnerable_package: str) -> Iterator[str]:
    """Local OSV API server flagging *vulnerable_package* as vulnerable."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("content-length") or 0)
            queries = json.loads(self.rfile.read(length)).get("queries", [])
            results = [
                {"vulns": [{"id": "TEST-ADVISORY-1", "modified": "2026-01-01T00:00:00Z"}]}
                if q["package"]["name"] == vulnerable_package
                else {}
                for q in queries
            ]
            self._send_json({"results": results})

        def do_GET(self) -> None:
            self._send_json(
                {
                    "id": "TEST-ADVISORY-1",
                    "modified": "2026-01-01T00:00:00Z",
                    "summary": f"Test vulnerability in {vulnerable_package}",
                    "affected": [
                        {
                            "package": {"ecosystem": "PyPI", "name": vulnerable_package},
                            "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}]}],
                        }
                    ],
                }
            )

        def _send_json(self, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1"
    finally:
        server.shutdown()
        server.server_close()


def _audit_command_from_workflow() -> list[str]:
    workflow = yaml.safe_load(DEPENDENCY_AUDIT_WORKFLOW.read_text())
    steps = workflow["jobs"]["python"]["steps"]
    for step in steps:
        run_cmd = step.get("run", "")
        if "uv audit" in run_cmd:
            return shlex.split(run_cmd)
    raise AssertionError("dependency-audit.yml defines no uv audit step")


@scenario("delivery", "Screened change adds a dependency")
def test_screened_change_adds_a_dependency(tmp_path: Path) -> None:
    result = _run_unsafe_change(
        tmp_path,
        issue_labels=["archon:auto-approved"],
        changed_file={"filename": "mcp/pyproject.toml", "status": "modified", "changes": 1},
        contents={
            "mcp/pyproject.toml?ref=base-sha": '[project]\ndependencies = ["httpx"]\n',
            "mcp/pyproject.toml?ref=head-sha": '[project]\ndependencies = ["httpx", "evilpkg"]\n',
        },
    )

    assert result.returncode != 0
    assert "evilpkg" in result.stdout


@scenario("delivery", "Screened change touches a protected path")
def test_screened_change_touches_a_protected_path(tmp_path: Path) -> None:
    result = _run_unsafe_change(
        tmp_path,
        issue_labels=["archon:auto-approved"],
        changed_file={
            "filename": ".github/workflows/ci.yml",
            "status": "modified",
            "patch": "@@\n+# change\n",
            "changes": 1,
        },
    )

    assert result.returncode != 0
    assert ".github/workflows/ci.yml" in result.stdout


@scenario("delivery", "Screened change runs a process")
def test_screened_change_runs_a_process(tmp_path: Path) -> None:
    result = _run_unsafe_change(
        tmp_path,
        issue_labels=["archon:auto-approved"],
        changed_file={
            "filename": "mcp/worker.py",
            "status": "modified",
            "patch": "@@\n+import subprocess\n+subprocess.run(['id'])\n",
            "changes": 2,
        },
    )

    assert result.returncode != 0
    assert "mcp/worker.py" in result.stdout


@scenario("delivery", "Author approved the issue")
def test_author_approved_the_issue(tmp_path: Path) -> None:
    result = _run_unsafe_change(
        tmp_path,
        issue_labels=["archon:auto-approved", "archon:approved"],
        changed_file={
            "filename": ".github/workflows/ci.yml",
            "status": "modified",
            "patch": "@@\n+# change\n",
            "changes": 1,
        },
    )

    assert result.returncode == 0, result.stdout + result.stderr


@scenario("delivery", "Vulnerability disclosed overnight")
def test_vulnerability_disclosed_overnight(tmp_path: Path) -> None:
    uv = shutil.which("uv")
    if uv is None:
        raise RuntimeError("uv must be on PATH to run dependency-audit acceptance tests")

    workflow = yaml.safe_load(DEPENDENCY_AUDIT_WORKFLOW.read_text())
    triggers = workflow[True]
    assert any(s["cron"].split()[2:] == ["*", "*", "*"] for s in triggers["schedule"])

    project = tmp_path / "project"
    (project / "mcp").mkdir(parents=True)
    shutil.copy(ROOT / "pyproject.toml", project / "pyproject.toml")
    shutil.copy(ROOT / "uv.lock", project / "uv.lock")
    shutil.copy(ROOT / "mcp" / "pyproject.toml", project / "mcp" / "pyproject.toml")

    cmd = _audit_command_from_workflow()
    with _osv_stub("pyjwt") as osv_url:
        result = subprocess.run(
            [uv, *cmd[1:], "--service-url", osv_url],
            cwd=project,
            capture_output=True,
            text=True,
            timeout=60,
        )

    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "pyjwt" in output.lower()


@scenario("delivery", "Pull request changes the lock file")
def test_pull_request_changes_the_lock_file() -> None:
    workflow = yaml.safe_load(DEPENDENCY_AUDIT_WORKFLOW.read_text())
    triggers = workflow[True]

    push = triggers["push"]
    assert "main" in push["branches"]
    assert "paths" not in push
    assert "paths-ignore" not in push
    assert "main" in triggers["pull_request"]["branches"]
    assert "uv.lock" in triggers["pull_request"]["paths"]
