"""Check that derive() calls a requirement done exactly when the proved Rattle checker does."""

from __future__ import annotations

import random
import subprocess
import sys
from collections.abc import Iterator
from itertools import product
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "mcp"))

from derive import IssueFacts, PullFacts, derive  # noqa: E402

FOUND = [f"F{bits:03b}" for bits in range(8)]
RANDOM_CASES = 20_000


def cases() -> Iterator[list[str]]:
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


def python_says(case: list[str]) -> bool:
    numbers = list(range(1, len(case) + 1))
    facts = {n: _issue(n, w) for n, w in zip(numbers, case, strict=True) if w[0] == "F"}
    failure = "transient" if "U" in case else None
    return derive(None, numbers, facts, on_pr_branch=False, failure=failure)["status"] == "done"


def rule(case: list[str]) -> bool:
    landed = [word[0] == "F" and word[1] == "1" and "1" in word[2:] for word in case]
    return any(landed) and all(ok or word == "G" for ok, word in zip(landed, case, strict=True))


def checker_says(checker: str, all_cases: list[list[str]]) -> list[bool]:
    text = "".join(" ".join(case) + "\n" for case in all_cases)
    run = subprocess.run([checker], input=text, capture_output=True, text=True, check=True)
    lines = run.stdout.splitlines()
    if len(lines) != len(all_cases) or set(lines) - {"0", "1"}:
        sys.exit(f"the checker gave {len(lines)} lines for {len(all_cases)} cases")
    return [line == "1" for line in lines]


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    all_cases = list(cases())
    if sys.argv[1] == "--self-test":
        expected = [rule(case) for case in all_cases]
    else:
        expected = checker_says(sys.argv[1], all_cases)
    wrong = [
        case
        for case, answer in zip(all_cases, expected, strict=True)
        if python_says(case) != answer
    ]
    print(f"{len(all_cases)} cases, {sum(expected)} done, {len(wrong)} disagreements")
    for case in wrong[:10]:
        print("  ", " ".join(case))
    sys.exit(bool(wrong))


if __name__ == "__main__":
    main()
