# Proved rules

Two rules of Lachesis, written in [Rattle](https://github.com/anthropics/rattle) with a proof that
the code does what `specs/` says. The build fails unless every proof checks. The program built here
is `mcp/bin/rules`.

| Rule | Code | Stated in | Used by |
|---|---|---|---|
| Is a requirement done? | `is_done` in `src/done.rt` | `specs/Done.antt` | `derive` in `mcp/derive.py` |
| Up to which size is a model trusted? | `trust_level` in `src/trust.rt` | `specs/Trust.antt` | `scorecard` in `mcp/tools/scorecard.py` |

What is proved:

- `is_done` says yes exactly when some linked issue has landed, and every linked issue has landed or
  is gone.
- `trust_level` always finishes, and gives what replaying the runs one by one gives. The size it
  gives is one of the seven, and fewer than 2 of the last 5 runs at sizes up to it failed.

Reading requests and printing answers are only proved memory safe. `mcp/proved.py` runs the program
and asks it, and nothing here proves that Python. `mcp/tests/test_proved.py` compares the program's
answers with plain Python copies of both rules.

## Requests

The program reads one request per line, and answers each at once with one line, until its input
ends. A malformed request gets no answer: the program prints a message to stderr and exits with 2.

It is static, and needs Linux on an x86-64 processor with AVX2 (x86-64-v3). It doesn't check for
one, so expect an illegal instruction to kill it on an older processor. `/ping` then fails, so
Railway keeps the deployment that was already serving.

    done F101 G
    trust 3+ 5- 1+

`done` lists the linked issues of one requirement, and the answer is `1` or `0`:

| Word | Meaning |
|---|---|
| `U` | Unread: GitHub failed, and this issue did not come back |
| `G` | Gone: GitHub answered, and the issue no longer exists |
| `F` and three bits, such as `F101` | Found: closed, closed by a commit, has a merged pull request |

`trust` lists judged runs, oldest first: the size of the issue (1, 2, 3, 5, 8, 13 or 21), then `+`
for a clean run or `-` for a failed one. The answer is the size trust stands at, or `-` for none.

## Changing a rule

You need Linux on x86-64, [Bazelisk](https://github.com/bazelbuild/bazelisk) installed as `bazel`,
and Rattle's repository cloned as `rattle` beside this one, at commit `3237c14`, with its compiler
built as its README says. `MODULE.bazel` has that path. Then, from this folder:

1. Edit the statement in `specs/` first, then the code in `src/`, and the plain copy
   in `mcp/tests/test_proved.py`.
2. Prove it, by editing `proofs/` until this passes:

       bazel build //:rules

   The first build also proves Rattle's standard library, which takes several minutes and up to 23 GB
   of memory with 8 threads. Never add `proved = False` to `BUILD.bazel` for a program you deploy.
3. Replace the program and its checksum:

       install -m 755 bazel-bin/rules ../mcp/bin/rules
       (cd ../mcp/bin && sha256sum rules > rules.sha256)

4. Run the tests, from `mcp/`:

       uv run pytest tests/test_proved.py

To check that `mcp/bin/rules` was built from this source, build it and compare the checksum: the
same source gives the same bytes.
