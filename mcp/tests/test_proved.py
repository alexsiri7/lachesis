"""Tests for mcp/proved.py, and of the proved program against plain copies of its rules."""

from __future__ import annotations

import hashlib
import random
from collections.abc import Iterator
from itertools import product
from pathlib import Path

import pytest

import proved

_FOUND = [
    proved.found(closed=closed, by_commit=by_commit, merged=merged)
    for closed, by_commit, merged in product((False, True), repeat=3)
]
_SIZES = [1, 2, 3, 5, 8, 13, 21]
_RANDOM_CASES = 5_000

Runs = list[tuple[int, bool]]


def _done_cases() -> Iterator[list[str]]:
    """Every list of up to three issues, then longer random ones, mostly landed."""
    words = [proved.UNREAD, proved.GONE, *_FOUND]
    for length in range(4):
        yield from (list(case) for case in product(words, repeat=length))
    rng = random.Random(0)
    for _ in range(_RANDOM_CASES):
        yield rng.choices(words, [1, 9, 1, 1, 1, 1, 1, 90, 90, 90], k=rng.randint(4, 40))


def _trust_cases() -> Iterator[Runs]:
    """Every list of up to five runs at three sizes, then longer random ones at all sizes,
    in spells that are mostly clean or mostly failing, at sizes near each other."""
    few = list(product((1, 3, 21), (True, False)))
    for length in range(6):
        yield from (list(case) for case in product(few, repeat=length))
    rng = random.Random(0)
    for _ in range(_RANDOM_CASES):
        length = rng.randint(1, 60)
        runs: Runs = []
        while len(runs) < length:
            failing = rng.choice((0.02, 0.1, 0.3, 0.6))
            low = rng.randrange(len(_SIZES))
            near = _SIZES[low : low + rng.randint(1, 4)]
            for _ in range(rng.randint(3, 15)):
                runs.append((rng.choice(near), rng.random() >= failing))
        yield runs[:length]


def _plain_done(case: list[str]) -> bool:
    landed = [word[0] == "F" and word[1] == "1" and "1" in word[2:] for word in case]
    return any(landed) and all(
        ok or word == proved.GONE for ok, word in zip(landed, case, strict=True)
    )


def _plain_trust(runs: Runs) -> int | None:
    """Trust comes after five clean runs in a row at a size or larger, covers smaller sizes,
    and drops to the largest smaller size that holds once two of the last five runs it
    covers failed."""

    def holds(size: int, past: Runs) -> bool:
        return [ok for at, ok in past if at <= size][-5:].count(False) < 2

    level: int | None = None
    start = 0
    for end in range(1, len(runs) + 1):
        past = runs[:end]
        if level is not None and not holds(level, past):
            level = max(
                (size for size in _SIZES if size < level and holds(size, past)), default=None
            )
            start = end
        for size in _SIZES:
            last = [ok for at, ok in runs[start:end] if at >= size][-5:]
            if (level is None or size > level) and last == [True] * 5 and holds(size, past):
                level = size
    return level


def test_done_follows_the_rule() -> None:
    answers = [(case, proved.is_done(case)) for case in _done_cases()]

    assert {done for _, done in answers} == {True, False}
    assert [case for case, done in answers if done != _plain_done(case)] == []


def test_trust_level_follows_the_rule() -> None:
    answers = [(runs, proved.trust_level(runs)) for runs in _trust_cases()]

    assert {level for _, level in answers} == {None, *_SIZES}
    assert [runs for runs, level in answers if level != _plain_trust(runs)] == []


def test_the_program_is_the_one_its_checksum_names() -> None:
    recorded = proved.PROGRAM.with_suffix(".sha256").read_text().split()[0]

    assert hashlib.sha256(proved.PROGRAM.read_bytes()).hexdigest() == recorded


def test_a_dead_worker_is_replaced() -> None:
    assert proved.is_done(["F101"])
    assert proved._worker is not None
    proved._worker.kill()
    proved._worker.wait()

    assert proved.is_done(["F101"])


def test_a_request_the_worker_refuses_raises_and_the_next_one_is_answered() -> None:
    with pytest.raises(proved.ProvedRulesError):
        proved.trust_level([(4, True)])

    assert proved.is_done(["F101"])


def test_works_says_when_the_program_cannot_run(monkeypatch: pytest.MonkeyPatch) -> None:
    assert proved.works()

    monkeypatch.setattr(proved, "_worker", None)
    monkeypatch.setattr(proved, "PROGRAM", Path("/bin/false"))
    assert not proved.works()

    monkeypatch.setattr(proved, "PROGRAM", Path("/nonexistent"))
    assert not proved.works()
