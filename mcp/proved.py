"""Asks the proved rules: whether a requirement is done, and how far a model is trusted.

Both are written and proved in Rattle, in ``proved/`` at the root of the repository, and
built into ``bin/rules``.  It stays running as a worker that answers one line per request.
"""

from __future__ import annotations

import hashlib
import select
import subprocess
import threading
from collections.abc import Iterable, Sequence
from pathlib import Path

PROGRAM = Path(__file__).resolve().parent / "bin" / "rules"
_ANSWER_TIMEOUT_SECONDS = 5.0

UNREAD = "U"
GONE = "G"

_lock = threading.Lock()
_worker: subprocess.Popen[bytes] | None = None


class ProvedRulesError(RuntimeError):
    """The worker could not answer."""


class _VerificationError(ProvedRulesError):
    """The proved rules binary did not match its recorded checksum."""


def found(*, closed: bool, by_commit: bool, merged: bool) -> str:
    """The word for an issue GitHub returned: whether it is closed, whether a commit closed
    it, and whether a linked pull request merged."""
    return f"F{closed:d}{by_commit:d}{merged:d}"


def is_done(issues: Iterable[str]) -> bool:
    """Whether a requirement linking *issues* is done: some issue has landed, and every one
    has landed or is gone.  Each is :data:`UNREAD`, :data:`GONE` or :func:`found`."""
    return _ask(" ".join(["done", *issues])) == "1"


def trust_level(judged: Sequence[tuple[int, bool]]) -> int | None:
    """The largest size trust stands at after the *judged* runs, or None.  Each is its size
    and True for a clean run, oldest first."""
    answer = _ask(
        " ".join(["trust", *(f"{size}{'+' if clean else '-'}" for size, clean in judged)])
    )
    return None if answer == "-" else int(answer)


def works() -> bool:
    """Whether the worker runs here and answers.  It needs a processor with AVX2, and dies
    on one without."""
    try:
        return is_done([found(closed=True, by_commit=True, merged=False)])
    except ProvedRulesError:
        return False


def _verify_program() -> None:
    """Verify ``PROGRAM`` against its sibling ``.sha256`` file before executing it."""
    checksum_path = PROGRAM.with_name(f"{PROGRAM.name}.sha256")
    try:
        lines = [
            line.strip()
            for line in checksum_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    except (OSError, UnicodeDecodeError) as exc:
        raise _VerificationError(
            f"cannot read proved rules checksum {checksum_path}: {exc}"
        ) from exc
    if len(lines) != 1:
        raise _VerificationError(f"invalid proved rules checksum file {checksum_path}")
    parts = lines[0].split(maxsplit=1)
    expected = parts[0].lower()
    if len(expected) != 64 or not all(ch in "0123456789abcdef" for ch in expected):
        raise _VerificationError(f"invalid proved rules checksum in {checksum_path}")
    if len(parts) == 2 and Path(parts[1].lstrip("*")).name != PROGRAM.name:
        raise _VerificationError(
            f"proved rules checksum {checksum_path} names {parts[1]!r}, expected {PROGRAM.name!r}"
        )
    try:
        with PROGRAM.open("rb") as handle:
            actual = hashlib.file_digest(handle, "sha256").hexdigest()
    except OSError as exc:
        raise _VerificationError(f"cannot read proved rules binary {PROGRAM}: {exc}") from exc
    if actual != expected:
        raise _VerificationError(
            f"proved rules checksum mismatch for {PROGRAM}: expected {expected}, got {actual}"
        )


def _ask(request: str) -> str:
    """Return the worker's answer, starting it if needed.  A worker that died since the last
    request is replaced once; one that fails twice on a request raises."""
    global _worker
    with _lock:
        for _ in range(2):
            try:
                if _worker is None:
                    _verify_program()
                    _worker = subprocess.Popen(
                        [PROGRAM], stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0
                    )
                return _exchange(_worker, request)
            except _VerificationError:
                raise
            except (OSError, ProvedRulesError) as exc:
                failure = exc
                _stop()
        raise ProvedRulesError(f"the proved rules gave no answer to {request[:200]!r}: {failure}")


def _exchange(worker: subprocess.Popen[bytes], request: str) -> str:
    assert worker.stdin is not None and worker.stdout is not None
    unsent = memoryview(f"{request}\n".encode())
    while unsent:
        unsent = unsent[worker.stdin.write(unsent) :]
    answer = b""
    while not answer.endswith(b"\n"):
        if not select.select([worker.stdout], [], [], _ANSWER_TIMEOUT_SECONDS)[0]:
            raise ProvedRulesError("timed out")
        part = worker.stdout.read(64)
        if not part:
            raise ProvedRulesError(f"the worker exited with {worker.wait()}")
        answer += part
    return answer.decode().removesuffix("\n")


def _stop() -> None:
    global _worker
    if _worker is not None:
        _worker.kill()
        _worker.wait()
        for stream in (_worker.stdin, _worker.stdout):
            if stream is not None:
                stream.close()
        _worker = None
