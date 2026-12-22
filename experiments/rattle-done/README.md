# Rattle trial: when is a requirement done?

An experiment, not part of the service. A small [Rattle](https://github.com/anthropics/rattle)
program proves one rule of `mcp/derive.py`, and `compare.py` checks that the Python agrees with it.

## The rule

A requirement is done exactly when

- at least one linked issue has landed, and
- every linked issue has either landed or is confirmed gone.

An issue has landed when it is closed, and a commit closed it or a linked pull request merged.
An issue that a GitHub failure may have left unread is neither, so it always rules out done.

## The checker's text format

Standard input has one requirement per line, its issues separated by single spaces. An empty line
is a requirement that links no issues.

| Word | Meaning |
|---|---|
| `U` | Unread: GitHub failed, and this issue did not come back |
| `G` | Gone: GitHub answered, and the issue no longer exists |
| `F` and three bits, such as `F101` | Found: closed, closed by a commit, has a merged pull request |

Standard output has one line per requirement: `1` for done, `0` for not done. A malformed word
makes the program exit with a status other than 0.

## Comparing

    python compare.py PATH_TO_CHECKER

`python compare.py --self-test` runs the comparison against a plain Python copy of the rule, which
needs no Rattle.

## Running the proof

`src/main.rt` has the program, and `is_done` carries the contract. `specs/Lib.antt` states the rule,
and `proofs/` proves that `is_done` follows it. Reading and printing are proved memory safe, not
correct, and nothing here proves the Python, which `compare.py` only tests.

You need [Bazelisk](https://github.com/bazelbuild/bazelisk) installed as `bazel`, and Rattle's
repository cloned as `rattle` beside this one, at commit `3237c14`, with its compiler built as its
README says. `MODULE.bazel` has that path. Then, from this folder:

    bazel build //:done
    python compare.py bazel-bin/done

The build fails unless every proof checks. The first one also proves Rattle's standard library, which
takes several minutes and up to 23 GB of memory with 8 threads.
