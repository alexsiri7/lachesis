# Model Routing

## Purpose

Not every kind of work, nor every size of it, needs the most capable model. The factory decides which models are good enough for which kinds of work, from evidence it gathers itself, and keeps revising that as models change. Trust is earned on low-risk work first and lost on failure. When Claude is chosen, the factory also decides which of its accounts pays for the run.

## Requirements

### Requirement: A scorecard per model and kind of work

The system SHALL keep, for each model, kind of work and issue size, the number of runs, how many merged without rework, retries, later audit findings against that work, tokens, cost, and tokens and cost per point delivered. Kinds of work SHALL include triage, summarising, audit, review, tests, implementation and spec work. Models SHALL include each Claude model on the allowance (such as Opus, Sonnet and Haiku) and each model reached through overflow. The scorecard SHALL be readable.

#### Scenario: Reading the scorecard
- GIVEN runs by two models on triage and implementation
- WHEN the scorecard is read
- THEN each model, kind and size shows runs, merged without rework, retries, audit findings, tokens, cost and cost per point

### Requirement: Reviews are scored apart from audits

A review of a pull request and an audit of a codebase SHALL be different kinds of work, each with its own runs and its own trust, review coming after audit in risk. A review run SHALL be reported on the pull request it reviewed, and SHALL count as merged once that pull request is merged or closed.

#### Scenario: Reviews do not count as audits
- GIVEN a model with five clean reviews of pull requests that have since merged
- WHEN the scorecard is read
- THEN it is trusted for review
- AND it has no audit runs and is not trusted for audit

#### Scenario: Review of an open pull request
- GIVEN a model with five reviews of pull requests that are still open
- WHEN the scorecard is read
- THEN none of them counts as merged, and it is not trusted for review

### Requirement: Routing picks the cheapest trusted model

For each run the system SHALL choose the model with the lowest cost per point among those trusted for its kind of work at its size and within the fuel available. The most capable Claude model SHALL be trusted for every kind and size by default; every other model, smaller Claude models included, SHALL earn trust. Implementation and spec work SHALL use the most capable Claude model until another model earns trust for that kind and size.

#### Scenario: Cheap model for triage
- GIVEN a model trusted for triage that costs less than Claude
- WHEN a triage run is routed
- THEN that model is chosen

#### Scenario: Smaller model for small work
- GIVEN Sonnet trusted for implementation up to 3 points, at a lower cost per point than Opus
- WHEN a 2-point implementation run is routed
- THEN Sonnet is chosen
- AND a 5-point implementation run is routed to Opus

### Requirement: Routing names the account

When a run is routed to Claude, the system SHALL name the account to use: among the accounts that are not paused, are within their pace and have allowance the run may use as described in fuel, the one with the most such allowance left, the primary account winning a tie. When no account qualifies, the run SHALL be routed as fuel describes for overflow.

#### Scenario: Two accounts available
- GIVEN the factory account with 10 percent of its allowance usable
- AND the account main with 30 percent usable and not paused
- WHEN an implementation run is routed
- THEN Claude on the account main is chosen

#### Scenario: Shared account paused
- GIVEN the account main is paused
- AND the factory account has allowance usable
- WHEN an implementation run is routed
- THEN Claude on the factory account is chosen

### Requirement: Trust is earned and lost

A model SHALL become trusted for a kind of work at a size after five consecutive runs of that kind at that size or larger that merged without rework and drew no audit finding; trust at a size covers every smaller size.

#### Scenario: Earning trust
- GIVEN a model with four clean triage runs in a row
- WHEN its fifth triage run merges cleanly with no audit finding
- THEN it is trusted for triage

### Requirement: Trust is lost on repeated failure

A model SHALL lose trust at a size after two failures in its last five runs of that kind at that size or smaller, where a failure is rework, a retry or an audit finding. It SHALL stay trusted up to the largest smaller size where that is not so, if there is one. Trust at the sizes it lost SHALL be earned again by new runs. Failures at a size larger than it is trusted for SHALL NOT lose it any trust.

#### Scenario: Losing trust
- GIVEN a model trusted for tests at a size
- WHEN two of its last five test runs at that size needed rework
- THEN it is no longer trusted for tests at that size

#### Scenario: Failing large work keeps small work
- GIVEN a model trusted for tests up to 5 points
- WHEN two of its last five test runs needed rework, both at 5 points
- THEN it is trusted for tests up to 3 points

#### Scenario: Failing small work loses large work
- GIVEN a model trusted for tests up to 5 points
- WHEN two of its last five test runs needed rework, both at 1 point
- THEN it is not trusted for tests at any size

### Requirement: New models trial from the lowest risk up

New models SHALL trial on triage and summarising before any other kind, and SHALL trial on a kind only once trusted on a lower-risk one. So that a trial takes days rather than weeks, a model SHALL trial on any size up to 5 points of a kind from the start, and above that on one size over the largest it is trusted at.

#### Scenario: Trying common sizes at once
- GIVEN a model trusted for triage with no implementation runs
- WHEN a 5-point implementation run is routed
- THEN the model may run it on trial

#### Scenario: Stepping up a size
- GIVEN a model trusted for implementation up to 5 points
- WHEN it is next trialled on work larger than that
- THEN the trial is an 8-point issue, not a 13-point one

### Requirement: A trial is checked by a trusted model

Work done on trial SHALL be reviewed by a model trusted for review, never by one on trial, so a review SHALL never itself be a trial. An implementation run on Antigravity SHALL be planned and reviewed by Claude: it SHALL be routed only while a Claude account can take that part, and the answer SHALL name that account. An emergency SHALL NOT be an implementation trial.

#### Scenario: A review is never a trial
- GIVEN a model trusted for triage and not for review
- WHEN a review run is routed
- THEN the model does not run it

#### Scenario: Claude reviews a trial
- GIVEN an Antigravity model that may trial implementation and a Claude account with allowance
- WHEN a 3-point implementation run is routed
- THEN the Antigravity model runs it on trial
- AND the answer names the Claude account that plans and reviews it

#### Scenario: No trial without its reviewer
- GIVEN an Antigravity model that may trial implementation and no Claude account with allowance the run may use
- WHEN a 3-point implementation run is routed
- THEN the Antigravity model does not run it

### Requirement: Trials that keep failing stop

A model SHALL NOT be tried on a kind of work while three of its last five judged runs of that kind failed, until a week has passed since the last of them.

#### Scenario: A failing model stops being tried
- GIVEN a model whose last three implementation trials all failed
- WHEN an implementation run it could otherwise trial is routed
- THEN a trusted model runs it

### Requirement: A run is routed at its issue's size

When a run is routed for an issue with no size given, the system SHALL use the size stored for that issue.

#### Scenario: Stored size used
- GIVEN an issue sized at 3 points
- WHEN an implementation run is routed for that issue without giving a size
- THEN it is routed as a 3-point run

### Requirement: Trials are budgeted

Each sprint SHALL set aside a trial share of its budget, 10 percent unless the author sets another, for runs by models not yet trusted for the kind and size they run. Trials SHALL be planned like any other work and SHALL NOT exceed the trial share. A trial that fails SHALL be redone by a trusted model within the same sprint.

#### Scenario: Trial share respected
- GIVEN a sprint budget of 100 units with the default trial share
- WHEN the sprint is planned
- THEN no more than 10 units go to trial runs

#### Scenario: Failed trial redone
- GIVEN a trial implementation run by Haiku that needed rework
- WHEN the rework is routed
- THEN a model trusted for that kind and size does it

### Requirement: Only trials paid from the sprint's budget spend the trial share

A run by a Claude model SHALL NOT count against the trial share: the factory runs its workflows' own Claude models on the allowance, so those runs are the allowance's work, whatever model id they report. A run on Google Antigravity SHALL NOT count against it either, as it spends the author's Antigravity plan, not the sprint's budget.

#### Scenario: Claude runs are not trials
- GIVEN a sprint whose only runs are by Claude models, reported as concrete ids such as claude-sonnet-5
- WHEN its trial spend is read
- THEN it is zero

### Requirement: Antigravity takes trials and the work it is trusted for

The author SHALL be able to register Google Antigravity models the factory may route work to. A registered Antigravity model SHALL trial like any new model, outside the trial share: a spent trial share SHALL NOT stop its trials, while a failed trial on the issue SHALL. A trusted Antigravity model SHALL run work of a size it is trusted at ahead of any Claude model and of Requesty overflow, so that the plan's quota is used.

#### Scenario: Antigravity model trialled
- GIVEN an Antigravity model registered with no runs yet
- WHEN a 1-point triage run is routed
- THEN the Antigravity model runs it on trial

#### Scenario: Antigravity trials outside the trial share
- GIVEN an Antigravity model registered with no runs yet and a sprint whose trial share is spent
- WHEN a 1-point triage run is routed
- THEN the Antigravity model runs it on trial

#### Scenario: Trusted Antigravity model goes first
- GIVEN an Antigravity model trusted for triage at 1 point and a Claude account with allowance
- WHEN a 1-point triage run is routed
- THEN the Antigravity model runs it

#### Scenario: Antigravity when Claude is short
- GIVEN an Antigravity model trusted for triage and no Claude account with allowance the run may use
- WHEN a triage run is routed
- THEN the Antigravity model runs it

### Requirement: Claude keeps emergencies and unsized work

An emergency, or a run with no size, SHALL stay with Claude while a Claude account has allowance the run may use, and otherwise go to a trusted Antigravity model ahead of Requesty overflow.

#### Scenario: Claude keeps unsized work and emergencies
- GIVEN an Antigravity model trusted for triage and a Claude account with allowance
- WHEN a triage run is routed with no size, or as an emergency
- THEN Claude runs it

### Requirement: Antigravity quota is reported

The factory SHALL be able to report the Antigravity plan's quota as agy shows it: for each model group, the percent left of its weekly and five-hour limits and when each resets. read_fuel SHALL show it, a limit past its reset counting as full.

#### Scenario: Antigravity quota reported
- GIVEN the factory reports 81 percent of the Gemini group's weekly limit left
- WHEN fuel is read
- THEN the Gemini group shows 81 percent left of its weekly limit, not paused

### Requirement: Antigravity waits at its quota floor

The Antigravity plan is the author's own. While a group's weekly limit is at or below the weekly floor (20 percent unless the author sets another) or its five-hour limit at or below the five-hour floor (10 percent unless the author sets another), no model of that group SHALL be routed, until that limit resets.

#### Scenario: Antigravity paused at its floor
- GIVEN a registered Gemini model with no runs yet and its group's five-hour limit reported at 8 percent left
- WHEN a 1-point triage run is routed
- THEN the Gemini model is not chosen, and the answer says its group is paused until the five-hour limit resets
