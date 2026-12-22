"""Check that the proved worker answers as today's Python does.

Usage: python compare.py WORKER
       python compare.py --self-test

The self-test puts plain Python copies of the rules, below, in the worker's place.
"""

from __future__ import annotations

import random
import subprocess
import sys
from collections.abc import Callable, Iterator
from itertools import pairwise, product
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))

from derive import IssueFacts, PullFacts, derive  # noqa: E402
from tools.scorecard import trust_level  # noqa: E402

FOUND = [f"F{bits:03b}" for bits in range(8)]
SIZES = [1, 2, 3, 5, 8, 13, 21]
RANDOM_CASES = 20_000
Runs = list[tuple[int, bool]]


def done_cases() -> Iterator[list[str]]:
    """Every list of up to four issues, then longer random ones, mostly landed."""
    for length in range(5):
        for unknown in "UG":
            # derive() is told of one failure for the whole read, so no list mixes U and G.
            words = [unknown, *FOUND]
            yield from (list(case) for case in product(words, repeat=length))
    rng = random.Random(0)
    for _ in range(RANDOM_CASES):
        words = [rng.choice("UG"), *FOUND]
        weights = [1, 1, 1, 1, 1, 1, 30, 30, 30]
        yield rng.choices(words, weights, k=rng.randint(5, 40))


def trust_cases() -> Iterator[Runs]:
    """Every list of up to five runs at three sizes, then longer random ones at all sizes.
    The random ones go through spells, mostly clean or mostly failing, at sizes near each other."""
    few = list(product((1, 3, 21), (True, False)))
    for length in range(6):
        yield from (list(case) for case in product(few, repeat=length))
    rng = random.Random(0)
    for _ in range(RANDOM_CASES):
        length = rng.randint(1, 60)
        runs: Runs = []
        while len(runs) < length:
            failing = rng.choice((0.02, 0.1, 0.3, 0.6))
            low = rng.randrange(len(SIZES))
            near = SIZES[low : low + rng.randint(1, 4)]
            for _ in range(rng.randint(3, 15)):
                runs.append((rng.choice(near), rng.random() >= failing))
        yield runs[:length]


def _pull(merged: bool) -> PullFacts:
    return {
        "number": 500,
        "state": "MERGED" if merged else "OPEN",
        "merged": merged,
        "updated_at": None,
        "merged_at": "2026-08-20T10:00:00Z" if merged else None,
        "merge_commit": None,
        "is_draft": False,
        "checks": [],
    }


def _issue(number: int, word: str) -> IssueFacts:
    closed, by_commit, merged = (bit == "1" for bit in word[1:])
    return {
        "number": number,
        "state": "CLOSED" if closed else "OPEN",
        "updated_at": None,
        "closed_at": None,
        "labels": [],
        "closed_by_commit": by_commit,
        "blocked_by": [],
        "pulls": [_pull(False), _pull(True)] if merged else [_pull(False)],
    }


def python_done(case: list[str]) -> str:
    numbers = list(range(1, len(case) + 1))
    facts = {n: _issue(n, w) for n, w in zip(numbers, case, strict=True) if w[0] == "F"}
    failure = "transient" if "U" in case else None
    done = derive(None, numbers, facts, on_pr_branch=False, failure=failure)["status"] == "done"
    return "1" if done else "0"


def python_trust(runs: Runs) -> str:
    return str(trust_level(runs) or "-")


def plain_done(case: list[str]) -> bool:
    landed = [word[0] == "F" and word[1] == "1" and "1" in word[2:] for word in case]
    return any(landed) and all(ok or word == "G" for ok, word in zip(landed, case, strict=True))


def levels(runs: Runs) -> list[int]:
    """The level after each run, or 0 for none. It looks back over the runs, without streaks."""

    def holds(size: int, past: Runs) -> bool:
        return [ok for at, ok in past if at <= size][-5:].count(False) < 2

    level, start, found = 0, 0, []
    for end in range(1, len(runs) + 1):
        past = runs[:end]
        if level and not holds(level, past):
            level, start = 0, end
        for size in SIZES:
            last = [ok for at, ok in runs[start:end] if at >= size][-5:]
            if size > level and len(last) == 5 and all(last) and holds(size, past):
                level = size
        found.append(level)
    return found


def plain_answer(request: str) -> str:
    rule, *words = request.split(" ")
    if rule == "done":
        return "1" if plain_done(words) else "0"
    found = levels([(int(word[:-1]), word[-1] == "+") for word in words])
    return str(found[-1] or "-") if found else "-"


def disagreements(ask: Callable[[str], str]) -> int:
    wrong: list[str] = []

    def check(request: str, python: str) -> str:
        answer = ask(request)
        if answer != python:
            wrong.append(f"{request}: the worker says {answer!r}, and Python {python!r}")
        return answer

    done = [check(" ".join(["done", *case]), python_done(case)) for case in done_cases()]
    print(f"done: {len(done)} cases, {done.count('1')} of them done")
    count = reached = lost = standing = 0
    for runs in trust_cases():
        words = [f"{size}{'+' if clean else '-'}" for size, clean in runs]
        answer = check(" ".join(["trust", *words]), python_trust(runs))
        found = levels(runs)
        count += 1
        reached += any(found)
        lost += any(before and not after for before, after in pairwise(found))
        standing += answer != "-"
    print(f"trust: {count} cases, {reached} reach trust, {lost} lose it, {standing} end with it")
    print(f"{len(wrong)} disagreements")
    for line in wrong[:10]:
        print("  ", line)
    return len(wrong)


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    if sys.argv[1] == "--self-test":
        sys.exit(bool(disagreements(plain_answer)))
    with subprocess.Popen(
        [sys.argv[1]], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1
    ) as worker:
        assert worker.stdin and worker.stdout
        reader, writer = worker.stdout, worker.stdin

        def ask(request: str) -> str:
            writer.write(request + "\n")
            return reader.readline().removesuffix("\n")

        wrong = disagreements(ask)
        writer.close()
        code = worker.wait()
    if code:
        print(f"the worker ended with exit code {code}")
    sys.exit(bool(wrong or code))


if __name__ == "__main__":
    main()
