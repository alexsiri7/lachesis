"""Lachesis MCP tool implementations — routing: which model runs each piece of work."""

from __future__ import annotations

import re
from collections import Counter
from datetime import UTC, datetime, timedelta
from types import EllipsisType
from typing import Any, get_args

import db
from settings import settings

from .fuel import antigravity_group, read
from .repos import _require_user_id
from .requirements import _resolve_repo
from .scorecard import TRIAL_KINDS, _kind_score, closed_issues, failed, merged, scorecard

CLAUDE = "claude"
ANTIGRAVITY = "antigravity"
ANTIGRAVITY_PREFIX = f"{ANTIGRAVITY}/"
# A new model may be tried at once on any size up to this, then one size above its trust.
TRIAL_UP_TO = 5
# Trials of a kind stop at this many failures in a model's last judged runs of it, for a week.
# Three would often stop a good model: about a quarter of any model's runs end unmerged.
_STOP_FAILURES, _STOP_WINDOW, _STOP_FOR = 4, 5, timedelta(days=7)
# A review is the trusted check on other work, trials included, so it is never itself a trial.
_NEVER_TRIALLED = ("review",)
# Claude plans and reviews these runs whichever model writes them, so they need its fuel too.
_CLAUDE_REVIEWS = ("implementation",)
_AGY_MODEL = re.compile(r"^[a-z0-9][a-z0-9.-]{0,63}$")


def is_claude(model: str) -> bool:
    return CLAUDE in model.lower() and not is_antigravity(model)


def is_antigravity(model: str) -> bool:
    """Whether *model* runs on Google Antigravity: reported as ``antigravity/<agy model>``."""
    return model.startswith(ANTIGRAVITY_PREFIX)


def check_agy_model(model: str) -> str:
    model = model.strip()
    if not _AGY_MODEL.match(model):
        raise ValueError(
            f"an Antigravity model is an agy model id like gemini-3.8-flash-low, got {model!r}"
        )
    return model


def prices(runs: list[dict[str, Any]]) -> dict[str, float]:
    """Return each overflow model's observed price in dollars per million tokens, from the
    *runs* that reported a cost. Models with no such run have no known price."""
    cost: dict[str, float] = {}
    tokens: dict[str, int] = {}
    for run in runs:
        if is_claude(run["model"]) or is_antigravity(run["model"]) or run["cost_usd"] is None:
            continue
        cost[run["model"]] = cost.get(run["model"], 0.0) + run["cost_usd"]
        tokens[run["model"]] = tokens.get(run["model"], 0) + run["tokens_in"] + run["tokens_out"]
    return {
        model: round(cost[model] / tokens[model] * 1_000_000, 4)
        for model in sorted(cost)
        if tokens[model] > 0
    }


def fuel_available(fuel: dict[str, Any], emergency: bool) -> tuple[bool, bool]:
    """Return whether the Claude allowance and the Requesty overflow may be used, from a
    :func:`fuel_status` result. Only an *emergency* may draw on the reserve.

    With no report the allowance is assumed available and the overflow cap unknown; once
    the reported week has reset, both start again.
    """
    overflow = fuel.get("overflow") or {"reported": False}
    if not overflow.get("reported", True):
        overflow_ok = False
    elif fuel["reported"] and not fuel["current"]:
        overflow_ok = overflow["cap_usd"] > 0
    else:
        overflow_ok = not overflow["at_cap"]
    if not fuel["reported"]:
        return True, overflow_ok
    if not fuel["current"]:
        return True, overflow_ok
    allowance = fuel["allowance"]
    if allowance["shorter_limit_in_force"] or allowance["used_percent"] >= 100:
        claude = False
    elif allowance["only_reserve_left"]:
        claude = emergency
    else:
        claude = True
    return claude, overflow_ok


def choose_account(
    accounts: list[dict[str, Any]], emergency: bool
) -> tuple[dict[str, Any] | None, bool]:
    """Return the Claude account a run should draw on, from :func:`accounts_status`, and
    whether some account was passed over only for being ahead of its pace.

    An account qualifies when no shorter limit is in force, its five-hour window has not
    paused it, and it has allowance the run may use: outside the reserve and within its
    pace, or for an *emergency* anything up to its share. Of those, the one with the most
    such allowance left, the primary winning a tie.
    """
    usable = "emergency_usable_percent" if emergency else "usable_percent"
    open_accounts = [
        account
        for account in accounts
        if not account["shorter_limit_in_force"] and not account["paused"] and account[usable] > 0
    ]
    paced = [a for a in open_accounts if emergency or a["within_pace"]]
    if not paced:
        return None, bool(open_accounts)
    return max(paced, key=lambda a: (a[usable], a["primary"])), False


def _trial(score: dict[str, Any], size: int | None) -> bool | None:
    """Return whether a model with *score* for a kind runs work of *size* there as a trial,
    False when it is trusted for it, None when it may not run it.

    With no *size* only kind trust counts. Otherwise a model trusted at *size* or larger
    runs it, and a trial takes any size up to TRIAL_UP_TO of a kind the model may trial,
    and above that one size over the largest it is trusted at.
    """
    if size is None:
        return False if score["trusted"] else None
    up_to = score["trusted_up_to"]
    if up_to is not None and size <= up_to:
        return False
    if size <= TRIAL_UP_TO:
        return True if score["may_trial"] else None
    return True if up_to == db.SIZES[db.SIZES.index(size) - 1] else None


def trials_stopped(
    runs: list[dict[str, Any]],
    closed: dict[str, set[int]],
    model: str,
    kind: str,
    now: datetime,
) -> bool:
    """Return whether *model* has failed too much at *kind* to be tried on it for now: 4 of
    its last 5 judged runs of the kind failed, the last of them within a week of *now*."""
    judged = [
        run
        for run in runs
        if run["model"] == model and run["kind"] == kind and (merged(run, closed) or failed(run))
    ][-_STOP_WINDOW:]
    return (
        sum(1 for run in judged if failed(run)) >= _STOP_FAILURES
        and now - judged[-1]["created_at"] < _STOP_FOR
    )


def ran_on_trial(runs: list[dict[str, Any]], index: int, closed: dict[str, set[int]]) -> bool:
    """Return whether the run at *index* of *runs* was a trial: by a model not trusted, on
    the runs before it, for its kind at its issue's size."""
    run = runs[index]
    if run["model"] == CLAUDE:
        return False
    earlier = [other for other in runs[:index] if other["model"] == run["model"]]
    if not earlier:
        return True
    [entry] = scorecard(earlier, closed)
    score = next(score for score in entry["kinds"] if score["kind"] == run["kind"])
    return _trial(score, run["size"]) is not False


def trial_tokens(runs: list[dict[str, Any]], closed: dict[str, set[int]], ids: set[int]) -> int:
    """Return the tokens of the runs among *runs* whose id is in *ids* that were trials
    the trial share pays for.

    A Claude run never counts: the factory takes only the account from a route through the
    allowance and runs the workflow's own Claude models, so its runs report concrete ids
    (``claude-sonnet-5``, ``claude-opus-5-5[1m]``) that are the allowance's ordinary work,
    not trials. An Antigravity run never counts either: it runs on the author's Antigravity
    plan, not on the sprint's budget."""
    return sum(
        run["tokens_in"] + run["tokens_out"]
        for index, run in enumerate(runs)
        if run["id"] in ids
        and not is_claude(run["model"])
        and not is_antigravity(run["model"])
        and ran_on_trial(runs, index, closed)
    )


def failed_trial(
    runs: list[dict[str, Any]], closed: dict[str, set[int]], repo: str, issue: int, kind: str
) -> bool:
    """Return whether the latest *kind* run on *issue* in *repo* was a trial that failed."""
    on_issue = [
        index
        for index, run in enumerate(runs)
        if run["repo_name"] == repo and run["issue"] == issue and run["kind"] == kind
    ]
    if not on_issue:
        return False
    return failed(runs[on_issue[-1]]) and ran_on_trial(runs, on_issue[-1], closed)


def options(
    kind: str,
    size: int | None,
    runs: list[dict[str, Any]],
    closed: dict[str, set[int]],
    claude_price: float,
    trusted_only: bool = False,
    antigravity: list[str] | None = None,
    agy_trusted_only: bool | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Return the models a *kind* run of *size* may use, cheapest first.

    The registered *antigravity* models (``antigravity/<id>``) are candidates too, with no
    observed price: they run on the owner's Antigravity plan, priced like Claude so that a
    trial wins a tie and Claude wins it otherwise. One with no runs yet may trial the
    trial kinds, like any new model.

    CLAUDE is trusted for every kind and size; any other model must earn trust, or be due
    a trial, as :func:`_trial` says, and with *trusted_only* must be trusted (an
    Antigravity model with *agy_trusted_only*, which defaults to *trusted_only*). An overflow
    model also needs an observed price; Claude models are priced at *claude_price*. The
    cost of a model is its tokens per point delivered on *kind* at its price, when every
    model has delivered points of *kind*, else its price per token. On a tie a trial goes
    before a trusted model, so that models earn trust, then Claude before overflow, and
    CLAUDE first. No model is on trial for a review, nor for a kind its trials are stopped
    for at *now* (:func:`trials_stopped`).
    """
    now = now or datetime.now(UTC)
    if agy_trusted_only is None:
        agy_trusted_only = trusted_only
    if kind in _NEVER_TRIALLED:
        trusted_only = agy_trusted_only = True

    def may_run(model: str, trial: bool | None, only_trusted: bool) -> bool:
        if not trial:
            return trial is False
        return not only_trusted and not trials_stopped(runs, closed, model, kind, now)

    known = prices(runs)
    scores = {
        entry["model"]: next(score for score in entry["kinds"] if score["kind"] == kind)
        for entry in scorecard(runs, closed)
    }
    found = [_option(CLAUDE, False, scores.get(CLAUDE), claude_price)]
    for model, score in scores.items():
        if model == CLAUDE or is_antigravity(model) or not (is_claude(model) or model in known):
            continue
        trial = _trial(score, size)
        if may_run(model, trial, trusted_only):
            found.append(_option(model, trial, score, known.get(model, claude_price)))
    for model in antigravity or []:
        score = scores.get(model)
        if score is None:
            score = {**_kind_score([], closed), "may_trial": kind in TRIAL_KINDS}
        trial = _trial(score, size)
        if may_run(model, trial, agy_trusted_only):
            found.append(_option(model, trial, score, claude_price))
    by_point = all(option["usd_per_point"] is not None for option in found)
    return sorted(
        found,
        key=lambda option: (
            option["usd_per_point"] if by_point else option["usd_per_million_tokens"],
            not option["trial"],
            not is_claude(option["model"]),
            option["model"] != CLAUDE,
            option["model"],
        ),
    )


def _option(
    model: str, trial: bool | None, score: dict[str, Any] | None, price: float
) -> dict[str, Any]:
    tokens_per_point = score["tokens_per_point"] if score is not None else None
    return {
        "model": model,
        "trial": bool(trial),
        "usd_per_million_tokens": price,
        "tokens_per_point": tokens_per_point,
        "usd_per_point": (
            None if tokens_per_point is None else round(tokens_per_point * price / 1_000_000, 6)
        ),
    }


def route(
    kind: str,
    runs: list[dict[str, Any]],
    closed: dict[str, set[int]],
    fuel: dict[str, Any],
    claude_price: float,
    emergency: bool,
    accounts: list[dict[str, Any]] | None = None,
    size: int | None = None,
    no_trials: str | None = None,
    antigravity: list[str] | None = None,
    agy_no_trials: str | None | EllipsisType = ...,
) -> dict[str, Any]:
    """Choose the model for a *kind* run of *size* from its :func:`options`: the cheapest
    overflow model when it costs less than every Claude model and overflow is available,
    else the cheapest Claude model on the allowance, else the cheapest overflow model,
    else none. With *no_trials*, the reason no trial may run, only trusted models do; an
    Antigravity model follows *agy_no_trials* instead when it is given (``None``: its
    trials may run), since its trials do not spend the sprint's trial share.

    With registered *accounts*, Claude is available only through an account
    :func:`choose_account` picks, and the choice names it as ``account``.

    Registered *antigravity* models take trials (``via`` ``antigravity``, within the trial
    share like any trial); of several that may, the one with the fewest runs of *kind*, by
    name on a tie, so that each gets measured. A trusted one runs work of a *size* it is
    trusted at ahead of Claude and overflow, to use the Antigravity plan's quota; an
    *emergency*, or a run with no size, it takes only when Claude cannot: when no account
    has allowance the run may use, or every one is ahead of its pace. ``model`` is then the
    agy model id, without the ``antigravity/`` prefix.

    An implementation run on Antigravity is still planned and reviewed by Claude: it needs a
    Claude account like any other, which the choice names as ``account``, and an *emergency*
    is never a trial of it."""
    if agy_no_trials is ...:
        agy_no_trials = no_trials
    ranked = options(
        kind,
        size,
        runs,
        closed,
        claude_price,
        trusted_only=no_trials is not None,
        antigravity=antigravity,
        agy_trusted_only=agy_no_trials is not None,
    )
    allowance = [option for option in ranked if is_claude(option["model"])]
    agy = [option for option in ranked if is_antigravity(option["model"])]
    overflow = [
        option
        for option in ranked
        if not is_claude(option["model"]) and not is_antigravity(option["model"])
    ]
    claude_available, overflow_available = fuel_available(fuel, emergency)
    account: dict[str, Any] | None = None
    held_by_pace = False
    if accounts:
        account, held_by_pace = choose_account(accounts, emergency)
        claude_available = account is not None
    if kind in _CLAUDE_REVIEWS:
        if not claude_available:
            agy = []
        elif emergency:
            agy = [option for option in agy if not option["trial"]]
    work = f"{kind} at {size} points" if size is not None else kind

    def choose(option: dict[str, Any] | None, via: str | None, reason: str) -> dict[str, Any]:
        why_none = agy_no_trials if via == ANTIGRAVITY else no_trials
        if why_none is not None:
            reason = f"{why_none}, so only a trusted model runs it; {reason}"
        model = option["model"] if option is not None else None
        if model is not None and via == ANTIGRAVITY:
            model = model.removeprefix(ANTIGRAVITY_PREFIX)
        return {
            "kind": kind,
            "size": size,
            "model": model,
            "trial": option["trial"] if option is not None else False,
            "via": via,
            "account": (
                account["name"]
                if account is not None
                and (via == "allowance" or (via == ANTIGRAVITY and kind in _CLAUDE_REVIEWS))
                else None
            ),
            "reason": reason,
            "claude_available": claude_available,
            "overflow_available": overflow_available,
            "claude_usd_per_million_tokens": claude_price,
            "candidates": [option for option in ranked if option["model"] != CLAUDE],
        }

    def standing(option: dict[str, Any]) -> str:
        return f"{option['model']} is {'on trial' if option['trial'] else 'trusted'} for {work}"

    agy_trusted = [option for option in agy if not option["trial"]]
    # Only a sized run: with no size a model trusted at 1 point would take work of any size.
    agy_first = agy_trusted if size is not None and not emergency else []
    if overflow_available and overflow and ranked[0] is overflow[0] and not agy_first:
        return choose(overflow[0], "requesty", f"{standing(overflow[0])} and cheaper than Claude")
    agy_trials = [option for option in agy if option["trial"]]
    if agy_trials:
        runs_of_kind = Counter(run["model"] for run in runs if run["kind"] == kind)
        least_run = min(agy_trials, key=lambda o: (runs_of_kind[o["model"]], o["model"]))
        return choose(least_run, ANTIGRAVITY, f"{standing(least_run)} on Antigravity")
    if agy_first:
        return choose(agy_first[0], ANTIGRAVITY, f"{standing(agy_first[0])} on Antigravity")
    if claude_available:
        best = allowance[0]
        if best["model"] == CLAUDE:
            reason = "Claude is trusted for every kind of work"
        else:
            reason = f"{standing(best)} and the cheapest on the allowance"
        if account is not None:
            reason += f"; account {account['name']} has the most allowance the run may use"
        return choose(best, "allowance", reason)
    if agy_trusted:
        short = (
            "every Claude account with allowance left is ahead of its pace"
            if held_by_pace
            else "no Claude account has allowance the run may use"
        )
        return choose(agy_trusted[0], ANTIGRAVITY, f"{standing(agy_trusted[0])}; {short}")
    if held_by_pace:
        return choose(
            None,
            None,
            "every Claude account with allowance left is ahead of its pace: wait until "
            "spending is back within the pace",
        )
    if overflow_available and overflow:
        return choose(
            overflow[0],
            "requesty",
            "the Claude allowance outside the reserve is spent or a shorter limit is in force; "
            "overflow through Requesty",
        )
    if overflow:
        return choose(
            None,
            None,
            "the Requesty cap is reached: ask a budget question, then continue with the fuel "
            "left or wait for the reset",
        )
    at_cap = (fuel.get("overflow") or {}).get("at_cap", False)
    if at_cap and not (fuel["reported"] and not fuel["current"]):
        return choose(
            None,
            None,
            f"no Claude account has allowance left for {work} and the Requesty cap is reached: "
            "ask a budget question, then wait for a reset",
        )
    return choose(
        None,
        None,
        f"no model trusted for {work} has fuel: wait for the Claude allowance to reset",
    )


async def route_run(
    kind: db.UsageKind,
    size: int | None = None,
    emergency: bool = False,
    repo: str | None = None,
    issue: int | None = None,
) -> dict[str, Any]:
    """Return the model for a run of *kind* on an issue of *size* points, derived from the
    scorecard, the observed prices and the latest fuel report. With no *size*, the stored
    size of the *issue* in *repo* is used; without one either, only trust for the kind
    counts. *emergency* lets the run draw on the reserve. No trial runs once
    the sprint's trials have spent its trial share, nor on the *issue* in *repo* the run
    is for when its last run of *kind* was a trial that failed: a trusted model redoes it."""
    from .sprints import current_budget, trial_share

    if kind not in get_args(db.UsageKind):
        raise ValueError(f"kind must be one of {', '.join(get_args(db.UsageKind))}, got {kind!r}")
    if size is not None:
        db.check_size(size)
    if (repo is None) != (issue is None):
        raise ValueError("repo and issue are given together, or neither")
    user_id = _require_user_id()
    runs = db.list_runs(user_id)
    closed = await closed_issues(runs)
    now = datetime.now(UTC)
    no_trials = None
    if repo is not None and issue is not None:
        repo = await _resolve_repo(repo, require_registered=True)
        if size is None:
            size = db.sizes_by_issue(user_id, repo).get((repo, issue))
        if failed_trial(runs, closed, repo, issue, kind):
            no_trials = f"a trial of {kind} failed on {repo}#{issue}"
    # Antigravity trials run on the author's Antigravity plan: only a failed trial on
    # this issue stops them, never the sprint's trial share.
    agy_no_trials = no_trials
    budget = current_budget(user_id, now)
    if no_trials is None and budget is not None:
        if trial_share(user_id, budget, runs, closed)["left_tokens"] <= 0:
            no_trials = "trials have spent the sprint's trial share"
    fuel = read(user_id, now)
    antigravity, paused = [], []
    for model in db.list_antigravity_models(user_id):
        group = antigravity_group(model, fuel["antigravity"]["groups"])
        if group is not None and group["paused"]:
            paused.append({"model": model, "group": group["group"], "until": group["paused_until"]})
        else:
            antigravity.append(ANTIGRAVITY_PREFIX + model)
    routed = route(
        kind,
        runs,
        closed,
        fuel,
        settings.claude_usd_per_million_tokens,
        emergency,
        fuel["accounts"],
        size,
        no_trials,
        antigravity,
        agy_no_trials,
    )
    if paused:
        routed["antigravity_paused"] = paused
    return routed


async def register_antigravity_models(models: list[str]) -> dict[str, Any]:
    """Set the Google Antigravity models the factory may route work to, replacing any set
    before, as ids that ``agy models`` lists. An empty list turns Antigravity routing off."""
    checked = sorted({check_agy_model(model) for model in models})
    return {"models": db.set_antigravity_models(_require_user_id(), checked)}


async def list_antigravity_models() -> dict[str, Any]:
    """Return the registered Google Antigravity models."""
    return {"models": db.list_antigravity_models(_require_user_id())}
