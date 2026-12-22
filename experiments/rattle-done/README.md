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
