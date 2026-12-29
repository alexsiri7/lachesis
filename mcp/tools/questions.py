"""Lachesis MCP tool implementations — asking the author questions."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, get_args

import db
import github
import notify
from backlog_rules import NEEDS_AUTHOR_LABEL

from .repos import _require_user_id, normalize_repo
from .requirements import _resolve_repo

logger = logging.getLogger(__name__)

NEEDS_AUTHOR_COLOR = "fbca04"

# Only these kinds may settle by default: the others decide what a project should be.
DEFAULTABLE_KINDS: tuple[db.QuestionKind, ...] = ("clarification", "improvement")
DEFAULT_WAIT_DAYS = 3.0
DEFAULT_ANSWERER = "default"
CLOSED_ANSWERER = "system"

# ntfy turns a message over 4096 bytes into an attachment; the full question
# stays in its record and on any issue it names.
_QUESTION_MAX_CHARS = 1000


def _clip(question: str) -> str:
    if len(question) <= _QUESTION_MAX_CHARS:
        return question
    return question[:_QUESTION_MAX_CHARS].rsplit(" ", 1)[0] + "..."


def _comment_body(question: str, context: str, options: list[str]) -> str:
    parts = [question]
    if context:
        parts.append(context)
    if options:
        parts.append("Options:\n" + "\n".join(f"- {option}" for option in options))
    return "\n\n".join(parts)


async def _tell_author(
    user_id: str,
    repo: str,
    question: str,
    kind: db.QuestionKind,
    blocked: list[int],
    issue: int | None,
) -> None:
    title = f"{kind.replace('_', ' ').capitalize()} question on {repo}"
    if blocked:
        title += " blocking " + ", ".join(f"#{number}" for number in blocked)
    linked = blocked[0] if blocked else issue
    await notify.send(
        user_id,
        title=title,
        body=_clip(question),
        click=f"https://github.com/{repo}/issues/{linked}" if linked is not None else None,
        tags=["question"],
    )


def _waits_on(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return *entries* as ``{"repo": "owner/repo", "issue": n}``, duplicates dropped."""
    waiting: dict[tuple[str, int], dict[str, Any]] = {}
    for entry in entries:
        if not isinstance(entry, dict) or "repo" not in entry or "issue" not in entry:
            raise ValueError(f"each waits_on entry must be {{repo, issue}}, got {entry!r}")
        number = entry["issue"]
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            raise ValueError(f"waits_on issue must be a positive integer, got {number!r}")
        repo = normalize_repo(str(entry["repo"]))
        waiting.setdefault((repo.lower(), number), {"repo": repo, "issue": number})
    return list(waiting.values())


async def ask_question(
    repo: str,
    question: str,
    kind: db.QuestionKind,
    asker: str,
    blocks: list[int] | None = None,
    waits_on: list[dict[str, Any]] | None = None,
    context: str = "",
    options: list[str] | None = None,
    capability: str | None = None,
    spec_change: int | None = None,
    milestone: str | None = None,
    issue: int | None = None,
    default: str | None = None,
    wait_days: float = DEFAULT_WAIT_DAYS,
) -> dict[str, Any]:
    """Record a question for the author and mark every issue it *blocks* as waiting.

    A clarification or improvement question may carry a *default* answer, taken
    when *wait_days* pass with no answer (see ``settle_expired_defaults``). Every
    other kind decides what a project should be and must wait for the author, so
    a default for it is refused.

    Each blocked issue gets the question as a comment, then the question is
    recorded, then the author is sent a push (best effort, never raises), then
    each blocked issue is labelled ``needs-author``. That order keeps an issue
    from ever being labelled without both its question comment and its record;
    a failure part-way is raised and leaves what already landed.

    A ``budget`` question blocks nothing, so work continues within the existing
    cap: it is refused with *blocks*, and its *context* must say what the extra
    spend would deliver.

    *waits_on* names issues in other repositories, as ``{"repo", "issue"}``, the
    question waits on: once every one is closed, ``settle_closed_questions``
    answers it and releases the issues it blocks. Each must exist, checked before
    anything is posted. An issue in the question's own repository is refused: that
    is a dependency, recorded with ``add_dependency``.

    Returns ``{"id", "comments": [{"issue", "url"}, ...]}``.
    """
    question = question.strip()
    asker = asker.strip()
    context = context.strip()
    options = [option.strip() for option in options or [] if option.strip()]
    blocked = list(dict.fromkeys(blocks or []))
    waiting = _waits_on(waits_on or [])
    if not question:
        raise ValueError("question must not be empty")
    if not asker:
        raise ValueError("asker must not be empty")
    if kind not in get_args(db.QuestionKind):
        raise ValueError(
            f"kind must be one of {', '.join(get_args(db.QuestionKind))}, got {kind!r}"
        )
    if kind == "budget" and blocked:
        raise ValueError("a budget question blocks no issue; name the work it delivers in context")
    if kind == "budget" and not context:
        raise ValueError("a budget question's context must say what the extra spend would deliver")
    if default is not None:
        default = default.strip()
        if not default:
            raise ValueError("default must not be empty; omit it to wait for the author")
        if kind not in DEFAULTABLE_KINDS:
            raise ValueError(
                f"a {kind} question cannot carry a default: it decides what the project "
                "should be and waits for the author. Only clarification and improvement "
                "questions settle by default."
            )
        if not wait_days > 0:
            raise ValueError(f"wait_days must be positive, got {wait_days!r}")
    user_id = _require_user_id()
    repo = await _resolve_repo(repo, require_registered=True)
    for waited in waiting:
        if waited["repo"].lower() == repo.lower():
            raise ValueError(
                f"a question waits on issues in other repositories; #{waited['issue']} is in "
                f"{repo!r}, so record it with add_dependency instead of asking"
            )
    for waited in waiting:
        if await github.get_issue(waited["repo"], waited["issue"]) is None:
            raise FileNotFoundError(f"Issue #{waited['issue']} not found in {waited['repo']!r}")

    body = _comment_body(question, context, options)
    if default is not None:
        body += f"\n\nUnless answered within {wait_days:g} days, the default is taken: {default}"
    comments: list[dict[str, Any]] = []
    for number in blocked:
        url = await github.create_issue_comment(repo, number, body)
        if url is None:
            raise FileNotFoundError(f"Issue #{number} not found in {repo!r}")
        comments.append({"issue": number, "url": url})

    row = db.record_question(
        user_id,
        repo,
        question,
        kind,
        asker,
        context=context,
        options=options,
        capability=capability,
        spec_change=spec_change,
        milestone=milestone,
        issue=issue,
        blocks=blocked,
        waits_on=waiting,
        default_answer=default,
        wait=timedelta(days=wait_days) if default is not None else None,
    )

    await _tell_author(user_id, repo, question, kind, blocked, issue)

    if blocked:
        await github.ensure_label(repo, NEEDS_AUTHOR_LABEL, NEEDS_AUTHOR_COLOR)
        for number in blocked:
            await github.add_labels(repo, number, [NEEDS_AUTHOR_LABEL])
    return {"id": row["id"], "comments": comments}


async def ask_author(
    repo: str,
    number: int,
    question: str,
    asker: str = "agent",
    default: str | None = None,
    wait_days: float = DEFAULT_WAIT_DAYS,
) -> dict[str, Any]:
    """Ask a clarification question blocking issue *number*; see ``ask_question``.

    Returns ``{"url"}`` of the question comment.
    """
    result = await ask_question(
        repo,
        question,
        "clarification",
        asker,
        blocks=[number],
        issue=number,
        default=default,
        wait_days=wait_days,
    )
    return {"url": result["comments"][0]["url"]}


async def answer_question(
    repo: str,
    id: int,
    answer: str,
    answerer: str,
    outcome: db.OutcomeKind = "none",
) -> dict[str, Any]:
    """Answer open question *id*, posting *answer* on every issue it blocks.

    A question settled by its default may be answered again: the new answer
    replaces the default.

    The answer is posted on each blocked issue, then recorded with its answerer,
    time and outcome, then ``needs-author`` is removed from each blocked issue no
    other open question still blocks. That order keeps an issue from ever losing
    the label without the answer on it; a failure part-way is raised and leaves
    what already landed.

    Returns ``{"id", "outcome", "comments": [{"issue", "url"}, ...], "released"}``.
    """
    answer = answer.strip()
    answerer = answerer.strip()
    if not answer:
        raise ValueError("answer must not be empty")
    if not answerer:
        raise ValueError("answerer must not be empty")
    if outcome not in get_args(db.OutcomeKind):
        raise ValueError(
            f"outcome must be one of {', '.join(get_args(db.OutcomeKind))}, got {outcome!r}"
        )
    user_id = _require_user_id()
    repo = await _resolve_repo(repo, require_registered=True)
    question = db.get_question(user_id, repo, id)
    if question is None:
        raise FileNotFoundError(f"Question {id} not found in {repo!r}")
    if question["answered_at"] is not None and question["outcome"] != db.DEFAULTED:
        raise ValueError(f"Question {id} in {repo!r} is already answered")

    comments: list[dict[str, Any]] = []
    for number in question["blocks"]:
        url = await github.create_issue_comment(repo, number, answer, automated=False)
        if url is None:
            raise FileNotFoundError(f"Issue #{number} not found in {repo!r}")
        comments.append({"issue": number, "url": url})

    answered = db.answer_question(user_id, repo, id, answer, answerer, outcome)

    for number in answered["released"]:
        await github.remove_label(repo, number, NEEDS_AUTHOR_LABEL)
    return {
        "id": id,
        "outcome": outcome,
        "comments": comments,
        "released": answered["released"],
    }


def _default_note(default: str) -> str:
    return f"No answer came within the wait, so the default was taken: {default}"


async def settle_expired_defaults(user_id: str) -> list[dict[str, Any]]:
    """Answer each open question whose wait has passed with its default.

    For each, the default is posted on every issue it blocks as a note that the
    default was taken, then recorded as the answer with answerer ``default`` and
    outcome ``defaulted``, then ``needs-author`` is removed from each issue no other
    open question still blocks — the same order as ``answer_question``. Called on
    every read of the open questions, so it never raises: a question that fails to
    settle is logged and left for the next read.

    Returns the questions settled, each with ``released``.
    """
    try:
        expired = db.list_expired_defaults(user_id)
    except Exception:
        logger.warning("settle_expired_defaults: could not read the questions", exc_info=True)
        return []
    settled: list[dict[str, Any]] = []
    for question in expired:
        repo = question["repo_name"]
        default = question["default_answer"]
        try:
            for number in question["blocks"]:
                await github.create_issue_comment(repo, number, _default_note(default))
            answered = db.answer_question(
                user_id, repo, question["id"], default, DEFAULT_ANSWERER, db.DEFAULTED
            )
            for number in answered["released"]:
                await github.remove_label(repo, number, NEEDS_AUTHOR_LABEL)
        except Exception:
            logger.warning(
                "settle_expired_defaults: question %s in %s did not settle",
                question["id"],
                repo,
                exc_info=True,
            )
            continue
        settled.append(answered)
    return settled


def _closed_note(blocks: list[int]) -> str:
    return "Every issue this question blocked was closed: " + ", ".join(
        f"#{number}" for number in blocks
    )


def _waited_note(waits_on: list[dict[str, Any]]) -> str:
    return "Every issue this question waited on was closed: " + ", ".join(
        f"{waited['repo']}#{waited['issue']}" for waited in waits_on
    )


async def _all_closed(issues: list[tuple[str, int]]) -> bool:
    for repo, number in issues:
        issue = await github.get_issue(repo, number)
        if issue is None or issue["state"] != "closed":
            return False
    return True


# Settlement runs on every read of the open questions, so its GitHub reads go out
# together: one after another, a growing backlog outlasts get_dashboard's deadline.
_QUESTION_READS_IN_FLIGHT = 8


async def _read_each[T](
    questions: list[dict[str, Any]], read: Callable[[dict[str, Any]], Awaitable[T]]
) -> list[T | BaseException]:
    """Run *read* on every question concurrently, in question order; a read that raises gives
    its exception."""
    limit = asyncio.Semaphore(_QUESTION_READS_IN_FLIGHT)

    async def bounded(question: dict[str, Any]) -> T:
        async with limit:
            return await read(question)

    return await asyncio.gather(*(bounded(q) for q in questions), return_exceptions=True)


async def _closed_side(question: dict[str, Any]) -> Literal["blocks", "waits_on"] | None:
    """Which of the question's issue lists is all closed, its blocked issues read first."""
    repo = question["repo_name"]
    if question["blocks"] and await _all_closed([(repo, number) for number in question["blocks"]]):
        return "blocks"
    if question["waits_on"] and await _all_closed(
        [(w["repo"], w["issue"]) for w in question["waits_on"]]
    ):
        return "waits_on"
    return None


async def settle_closed_questions(user_id: str) -> list[dict[str, Any]]:
    """Answer each open question whose blocked, or waited-on, issues are all closed.

    When every issue it blocks is closed, the answer says so and nothing is posted
    on them. Otherwise, when every issue it waits on is closed, the answer says that
    and is first posted on each issue it blocks, as ``settle_expired_defaults`` does.
    Either answer has answerer ``system`` and outcome ``none``, and ``needs-author``
    is removed from each issue no other open question still blocks, as
    ``answer_question`` does. A question that blocks no issue and waits on none, or
    one whose issues are still open or not found, stays open. The questions' issues
    are read concurrently before any is answered. Called on every read of the open
    questions, so it never raises: a question that fails is logged and left for the
    next read.

    Returns the questions answered, each with ``released``.
    """
    try:
        waiting = [
            question
            for question in db.list_open_questions(user_id)
            if question["blocks"] or question["waits_on"]
        ]
    except Exception:
        logger.warning("settle_closed_questions: could not read the questions", exc_info=True)
        return []
    sides = await _read_each(waiting, _closed_side)
    settled: list[dict[str, Any]] = []
    for question, side in zip(waiting, sides, strict=True):
        repo = question["repo_name"]
        blocks = question["blocks"]
        try:
            if isinstance(side, BaseException):
                raise side
            if side == "blocks":
                note = _closed_note(blocks)
            elif side == "waits_on":
                note = _waited_note(question["waits_on"])
                for number in blocks:
                    await github.create_issue_comment(repo, number, note)
            else:
                continue
            answered = db.answer_question(
                user_id, repo, question["id"], note, CLOSED_ANSWERER, "none"
            )
            for number in answered["released"]:
                await github.remove_label(repo, number, NEEDS_AUTHOR_LABEL)
        except Exception:
            logger.warning(
                "settle_closed_questions: question %s in %s was not checked",
                question["id"],
                repo,
                exc_info=True,
            )
            continue
        settled.append(answered)
    return settled


def _is_automated(body: str) -> bool:
    # The archon checks cover the factory's comments until it stamps AUTOMATED_MARKER itself.
    return (
        github.AUTOMATED_MARKER in body
        or "<!-- archon:" in body
        or body.lstrip().startswith("archon-ship finished")
    )


def _first_answer(
    comments: list[dict[str, Any]], author: str, asked_at: datetime, answered: set[str]
) -> dict[str, Any] | None:
    return next(
        (
            comment
            for comment in comments
            if comment["author"] == author
            and datetime.fromisoformat(comment["created_at"]) > asked_at
            and not _is_automated(comment["body"])
            and comment["body"].strip() not in answered
        ),
        None,
    )


async def _comments_on_blocked(question: dict[str, Any]) -> dict[int, list[dict[str, Any]] | None]:
    repo = question["repo_name"]
    return {number: await github.list_issue_comments(repo, number) for number in question["blocks"]}


async def take_answers_from_issues(user_id: str) -> list[dict[str, Any]]:
    """Answer each open question the author has answered by commenting on an issue it blocks.

    The author's account is the one the server's token belongs to. Of the comments
    made on its blocked issues after the question was asked, the earliest the author
    wrote that is neither automated (see ``_is_automated``) nor an answer already
    recorded for another question on that issue is recorded as its answer,
    with answerer ``author`` and outcome ``none``; then ``needs-author`` is removed
    from each issue no other open question still blocks, as ``answer_question``
    does, without posting the answer again. The blocked issues' comments are read
    concurrently before any question is answered. Called on every read of the open
    questions, so it never raises: a question that fails is logged and left for the
    next read.

    Returns the questions answered, each with ``released``.
    """
    try:
        waiting = [question for question in db.list_open_questions(user_id) if question["blocks"]]
        if not waiting:
            return []
        author = await github.get_token_login()
    except Exception:
        logger.warning("take_answers_from_issues: could not read the questions", exc_info=True)
        return []
    comments_by_question = await _read_each(waiting, _comments_on_blocked)
    answered: list[dict[str, Any]] = []
    for question, comments_by_issue in zip(waiting, comments_by_question, strict=True):
        repo = question["repo_name"]
        try:
            if isinstance(comments_by_issue, BaseException):
                raise comments_by_issue
            candidates = []
            for number, comments in comments_by_issue.items():
                if not comments:
                    continue
                comment = _first_answer(
                    comments,
                    author,
                    question["created_at"],
                    db.answers_on_issue(user_id, repo, number),
                )
                if comment is not None:
                    candidates.append(comment)
            if not candidates:
                continue
            first = min(candidates, key=lambda c: datetime.fromisoformat(c["created_at"]))
            recorded = db.answer_question(
                user_id, repo, question["id"], first["body"].strip(), "author", "none"
            )
            for number in recorded["released"]:
                await github.remove_label(repo, number, NEEDS_AUTHOR_LABEL)
        except Exception:
            logger.warning(
                "take_answers_from_issues: question %s in %s was not checked",
                question["id"],
                repo,
                exc_info=True,
            )
            continue
        answered.append(recorded)
    return answered


_settling: dict[str, asyncio.Task[None]] = {}


async def settle_open_questions(user_id: str) -> None:
    """Settle every open question that is due, before the queue is read.

    The author's answers on the blocked issues are taken first, so closing an issue
    never records the closed note over the author's own answer; questions whose
    issues are all closed settle before expired defaults, so no default is posted
    on a closed issue. Never raises.

    Settling posts on issues before recording that it did, so a second settlement
    running alongside the first would post again, and one cut midway would post
    again on the next read: a caller joins the settlement already running for the
    user, and a caller cancelled while waiting leaves it to finish.
    """
    running = _settling.get(user_id)
    if running is None:
        running = asyncio.create_task(_settle(user_id))
        _settling[user_id] = running
        running.add_done_callback(lambda _: _settling.pop(user_id, None))
    await asyncio.shield(running)


async def _settle(user_id: str) -> None:
    await take_answers_from_issues(user_id)
    await settle_closed_questions(user_id)
    await settle_expired_defaults(user_id)


async def list_open_questions() -> list[dict[str, Any]]:
    """Return the open questions across every registered repository, oldest first.

    Questions the author has answered on an issue they block, those whose blocked
    or waited-on issues are all closed, and those whose wait for a default has passed,
    are settled first, so they are not listed. Each is its record — kind, what it is
    about, the issues it ``blocks`` and ``waits_on``, any ``default_answer`` and
    ``default_after`` — with ``waiting_hours``: whole hours since it was asked.
    """
    user_id = _require_user_id()
    await settle_open_questions(user_id)
    now = datetime.now(UTC)
    return [
        {**row, "waiting_hours": int((now - row["created_at"]).total_seconds() // 3600)}
        for row in db.list_open_questions(user_id)
    ]


async def list_defaulted_questions(since_hours: int = 24) -> list[dict[str, Any]]:
    """Return the questions settled by their default in the last *since_hours*, oldest first.

    Expired defaults are settled first, so the list is current. Each is its record,
    the default being its ``answer``.
    """
    if since_hours < 1:
        raise ValueError(f"since_hours must be at least 1, got {since_hours}")
    user_id = _require_user_id()
    await settle_expired_defaults(user_id)
    since = datetime.now(UTC) - timedelta(hours=since_hours)
    return db.list_defaulted_questions(user_id, since)


async def search_answered_questions(repo: str, text: str) -> list[dict[str, Any]]:
    """Return the answered questions in *repo* matching *text*, newest answer first.

    Each carries its answer, answerer, ``answered_at`` and outcome.
    """
    text = text.strip()
    if not text:
        raise ValueError("text must not be empty")
    user_id = _require_user_id()
    repo = await _resolve_repo(repo, require_registered=True)
    return db.search_answered_questions(user_id, repo, text)


async def answer_author(repo: str, number: int, answer: str) -> dict[str, Any]:
    """Answer the open question blocking issue *number*; see ``answer_question``.

    Refused unless the issue is waiting on the author, or when several open
    questions block it, since one answer cannot say which it settles. An issue
    labelled ``needs-author`` with no open question behind it — by hand on GitHub,
    or left labelled by a failed answer — gets the answer and loses the label
    directly.

    Returns ``{"url"}`` of the answer comment on *number*.
    """
    if not answer.strip():
        raise ValueError("answer must not be empty")
    user_id = _require_user_id()
    repo = await _resolve_repo(repo, require_registered=True)
    issue = await github.get_issue(repo, number)
    if issue is None:
        raise FileNotFoundError(f"Issue #{number} not found in {repo!r}")
    if NEEDS_AUTHOR_LABEL not in issue["labels"]:
        raise ValueError(f"Issue #{number} in {repo!r} is not waiting on the author")
    open_ids = db.open_questions_blocking(user_id, repo, number)
    if len(open_ids) > 1:
        raise ValueError(
            f"Issue #{number} in {repo!r} is blocked by questions "
            f"{', '.join(map(str, open_ids))}; answer each with answer_question"
        )
    if open_ids:
        result = await answer_question(repo, open_ids[0], answer, "author")
        return {"url": next(c["url"] for c in result["comments"] if c["issue"] == number)}
    return await _answer_unrecorded(repo, number, answer)


async def _answer_unrecorded(repo: str, number: int, answer: str) -> dict[str, Any]:
    """Post *answer* on issue *number* and remove its ``needs-author`` label.

    Either both land or neither does: if the answer cannot be posted, the label
    is put back before the failure is raised. If putting it back fails too, a
    ``RuntimeError`` names both failures.
    """
    await github.remove_label(repo, number, NEEDS_AUTHOR_LABEL)
    try:
        url = await github.create_issue_comment(repo, number, answer, automated=False)
        if url is None:
            raise FileNotFoundError(f"Issue #{number} not found in {repo!r}")
    except Exception as failure:
        try:
            await github.add_labels(repo, number, [NEEDS_AUTHOR_LABEL])
        except Exception as restore_failure:
            raise RuntimeError(
                f"Answer to #{number} in {repo!r} failed ({failure!r}) and putting the "
                f"needs-author label back also failed ({restore_failure!r})"
            ) from failure
        raise
    return {"url": url}
