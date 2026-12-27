# Progress Reporting

## Purpose

Progress reporting answers what happened to the work: what landed, what was dropped, what stalled and what went wrong. It is read from GitHub rather than trusted from hand-kept fields, and it surfaces the failures and open questions that otherwise produce no signal. The unit of work is a spec change in a repository that uses specs, and a requirement file in one that does not.

## Requirements

### Requirement: Status is derived from the work

For every unit of work, the system SHALL derive a status from its issues and their pull requests: "done" when every issue closed with a merged pull request and, for a spec change, every scenario it adds or modifies passes on the default branch; "in-progress" when work has started but not finished; and none when it has no issues.

#### Scenario: Spec change fully built
- GIVEN merged spec change #152
- AND three issues naming #152, all closed with merged pull requests
- AND every scenario #152 adds or modifies passes on the default branch
- WHEN progress is reported
- THEN spec change #152 is "done"

#### Scenario: Built but not yet passing
- GIVEN every issue for spec change #170 closed with a merged pull request
- AND one of its scenarios is still expected to fail on the default branch
- WHEN progress is reported
- THEN #170 is "in-progress" and names the scenario still pending

### Requirement: Derived status says what it was read from

For a spec change, its issues SHALL be those whose reference block names it; for a requirement file, those linked to it. The system SHALL say where the derived status came from: the issues, no issues, or GitHub being unreadable, with the cause.

#### Scenario: Requirement file shipped but never updated
- GIVEN a requirement file recorded as "idea"
- AND all its linked issues closed with merged pull requests
- WHEN it is listed
- THEN its derived status is "done"

### Requirement: Scenario results are visible per capability

For each capability of a repository that uses specs, the system SHALL report every scenario's result from the latest default-branch CI run: passing, expected to fail, failing, or untested.

#### Scenario: Capability view
- GIVEN the latest default-branch run passed five backlog scenarios and one is expected to fail
- WHEN progress is reported
- THEN backlog shows five passing and one expected to fail, by name

### Requirement: Disagreement is reported, and author intent wins

When a requirement file's recorded status and its derived status differ, the system SHALL report both and flag it as diverged. Derivation SHALL NOT override a status the author set to express intent, such as cancelled or superseded. Spec changes carry no recorded status and SHALL NOT be reported as diverged.

#### Scenario: Diverged requirement file
- GIVEN recorded status "idea" and derived status "done"
- WHEN the requirement is listed
- THEN both values are shown and it is flagged as diverged

### Requirement: Dropped work is recognised

A spec change SHALL be reported as dropped when its pull request closed without merging, or when every issue naming it closed without a merged pull request. A requirement file SHALL be reported as dropped when cancelled or superseded.

#### Scenario: Spec change abandoned
- GIVEN a spec change whose pull request was closed unmerged
- WHEN progress is reported
- THEN it is in the dropped group

### Requirement: Activity and stalling are visible

Every unit of work SHALL carry the time its pull request or issues last moved, not the time a file was edited. It SHALL be reported as stalled when nothing has moved for a configurable number of days, defaulting to 14, unless it is done, dropped, or blocked by something that is itself still moving.

#### Scenario: Blocked behind stalled work
- GIVEN unit A is blocked by unit B
- AND neither has moved for 20 days
- WHEN progress is reported with the default threshold
- THEN both A and B are reported as stalled

### Requirement: Silent failures are named

The system SHALL report explicitly: issues closed with no merged pull request; a pull request failing checks, with since when; all issues closed while a requirement file is recorded in progress; and a unit with no issues, distinguishing one awaiting its own pull request from one that never had any.

#### Scenario: Merged spec change with no issues
- GIVEN a spec change that merged ten days ago
- AND no issue names it
- WHEN progress is reported
- THEN it is flagged as having no issues

### Requirement: Merged work is recognised however it was linked

An issue SHALL count as closed with a merged pull request when GitHub links a merged pull request to it, when a commit closed it, or when a comment on it by someone with write access to the repository names a pull request that merged. A linked number that is a pull request rather than an issue SHALL stand for that pull request.

#### Scenario: Issue closed by hand naming the merged pull request
- GIVEN issue 370 closed with no linked pull request
- AND the repository owner commented that merged pull request 384 delivered it
- WHEN progress is reported
- THEN issue 370 counts as closed with a merged pull request
- AND its unit is not flagged as closed without a merged pull request

#### Scenario: A pull request linked in place of an issue
- GIVEN a requirement file whose linked number 21 is a merged pull request
- WHEN it is listed
- THEN its derived status is "done"

### Requirement: Spec gaps are visible per capability

The system SHALL report each capability's open spec-gap issues, so that the distance between a spec and the code is visible without reading every issue.

#### Scenario: Audit results
- GIVEN three open spec-gap issues against the backlog capability
- WHEN progress is reported
- THEN the backlog capability shows three open spec gaps

### Requirement: Questions waiting on the author come first

The system SHALL report every open issue labelled `needs-author` across the registered repositories, oldest first, each with its repository, number, title, the question (the comment posted when it was marked), and how long it has waited. This list SHALL sit apart from the groups, because it is made of issues rather than units of work.

#### Scenario: A question overnight
- GIVEN the worker marked issue 160 as waiting on the author at 02:00
- WHEN the dashboard is requested at 08:00
- THEN issue 160 is listed as waiting on the author for six hours, with its question

### Requirement: One call answers the question

A single cross-repository call SHALL place every unit of work in exactly one group, tested in this order: dropped, awaiting merge, landed, needs attention, unreadable, never linked, stalled, diverged, in flight. Every group SHALL be present even when empty, and the summary SHALL give each group's count, counts by status, open spec gaps by repository and capability, and the number of questions waiting on the author.

#### Scenario: Morning check
- GIVEN work across three registered repositories, some using specs and some not
- WHEN the dashboard is requested once
- THEN it shows the questions waiting on the author, and what landed, what was dropped, what stalled, what needs attention and the open spec gaps, without further calls

### Requirement: Partial results are honest

When GitHub cannot be read for part of the request, the system SHALL name the affected repositories and the cause (rate limited, inaccessible, transient, or out of time when the request's own time limit ran out first), SHALL mark any count that may be short as a lower bound, and SHALL report unreadable units separately from units whose work has gone wrong.

#### Scenario: Rate limited on one repository
- GIVEN one registered repository is rate limited
- WHEN the dashboard is requested
- THEN that repository is named with cause "rate limited"
- AND the counts are identified as lower bounds

### Requirement: A web view shows the same picture

The system SHALL offer web pages showing the same cross-repository picture as the dashboard call: a page for each registered repository, with each unit's title, status and number of issues, grouped by status. A visitor who is not signed in SHALL be prompted to connect before any data is shown.

#### Scenario: Signed-out visit
- GIVEN a visitor who is not signed in
- WHEN they open the web view
- THEN they are asked to connect and no data is shown

### Requirement: The web view opens on a dashboard

The web view SHALL open on a dashboard with one card for each area: what waits on the author, what is next, factory runs, fuel and the sprint, models, milestones, audits, and projects. Each card SHALL show the area's current state in brief and SHALL lead to a page showing that area in full, and every page SHALL lead back to the dashboard. The dashboard SHALL be usable on a phone.

#### Scenario: Going into an area
- GIVEN the signed-in author opens the web view
- WHEN they follow the card of any area
- THEN they see that area's page
- AND the page leads back to the dashboard

### Requirement: The dashboard does not wait for GitHub

The dashboard SHALL open with what the system holds itself, the open questions, fuel, factory runs and the names of the projects, without waiting for GitHub. A card that needs GitHub SHALL fill in once it has been read, independently of the others, and a card that cannot be read SHALL say so.

#### Scenario: GitHub is down
- GIVEN an open question, reported fuel and a registered repository
- AND GitHub answers every request with an error
- WHEN the signed-in author opens the web view
- THEN the dashboard shows the question, the fuel and the project
- AND the areas read from GitHub say what could not be read

### Requirement: The web view has a page for each project

The dashboard SHALL list every registered repository with how many of its issues are open, in progress and waiting on the author, each leading to a page for that repository with its open questions, its backlog in computed order, its spec changes and spec gaps, and its requirement files. A repository that is not registered SHALL have no page.

#### Scenario: One project
- GIVEN two registered repositories, each with an open issue
- WHEN the signed-in author opens the first one's page from the dashboard
- THEN its issue is shown
- AND the other repository's issue is not

### Requirement: The web view shows factory runs

The web view SHALL show the runs reported in the last seven days, newest first, each with its repository, issue, kind of work, model and tokens, when it was reported and whether it was reworked or retried; and how many ran in the last 24 hours. The page may list only the newest hundred, and SHALL then say how many there were.

#### Scenario: Latest runs
- GIVEN a run reported on issue 12 and then one on issue 15
- WHEN the signed-in author opens the factory runs
- THEN the run on issue 15 is listed before the run on issue 12, each with its model and tokens
- AND the dashboard counts two runs in the last 24 hours

### Requirement: The web view shows fuel and the sprint

The web view SHALL show fuel as reading fuel returns it: for every registered Claude account, its use of the week, its reserve, what is usable, whether it is paused and whether it is within its pace, and when it resets; the overflow spent against the cap, or that overflow has not been reported; and the current sprint's budget, spending, what is left and when it ends. When no fuel has been reported, it SHALL say so.

#### Scenario: Two accounts on the page
- GIVEN the account factory reported 100 percent used and the account main 19 percent used of a 65 percent share
- AND overflow reported 0 dollars of a 10 dollar cap
- WHEN the signed-in author opens the web view
- THEN both accounts are shown with their use, reserve and usable allowance
- AND the overflow shows 0 of 10 dollars
- AND the sprint's budget, spending and end are shown

#### Scenario: No fuel reported
- GIVEN no fuel has been reported
- WHEN the signed-in author opens the web view
- THEN the fuel section says no fuel has been reported

### Requirement: The web view shows the Antigravity quota

The web view SHALL show, with the fuel, each Google Antigravity model group's use of its weekly and five-hour limits, the point where the factory stops, when each resets, whether the group is paused, and when the quota was last read. The dashboard's fuel card SHALL show the weekly use of the groups the factory has a registered model in.

#### Scenario: Gemini fuel
- GIVEN the Gemini Models group reported 95 percent left of its week, and a registered Gemini model
- WHEN the signed-in author opens the web view
- THEN the fuel card shows Gemini Models 5 percent used
- AND the fuel page shows both of its limits, with what is left and the floor kept for the author

### Requirement: The web view shows each model's record

The web view SHALL show every model on the scorecard, and every registered Antigravity model not yet run, those other than Claude first: what pays for its runs and, for each kind of work it ran, its runs, those merged without rework, retries, tokens, and the largest issue size it is trusted with. The dashboard's models card SHALL show the models other than Claude.

#### Scenario: A Gemini model's record
- GIVEN a registered Antigravity model with one triage run and another with none
- AND a Claude model with one implementation run
- WHEN the signed-in author opens the models page
- THEN the first model is shown with one triage run, and the second as not tried yet
- AND the Claude model is listed after both

### Requirement: The web view shows the backlog and what is next

The web view SHALL show each registered repository's backlog in its computed order, each issue with its number, title and tier, marking those in progress and those waiting on the author; and the issue next_issue would offer now, or the reason it would offer none. A repository whose backlog cannot be read SHALL be named with the cause.

#### Scenario: Next up
- GIVEN a registered repository with an interrupt issue 7 and an ordinary issue 3
- WHEN the signed-in author opens the web view
- THEN issue 7 is listed before issue 3 with its tier
- AND issue 7 is shown as next up

### Requirement: The web view shows milestones

The web view SHALL show every milestone that is active or verifying, with its goal, its spec changes and each one's status, how many of its issues are done, and the gaps reviewing it would report. Planned, done and dropped milestones SHALL be counted, not listed.

#### Scenario: Active milestone
- GIVEN an active milestone grouping spec change 5, with two issues of which one is closed with a merged pull request
- WHEN the signed-in author opens the web view
- THEN the milestone is shown with its goal, spec change 5, and one of two issues done

### Requirement: The site root leads a browser to the web view

A browser request for the site root SHALL be redirected to the web view, and from there to sign-in when the visitor is not signed in. Requests from MCP clients to the root SHALL keep their current behaviour.

#### Scenario: Browser at the root
- GIVEN a visitor who is not signed in
- WHEN their browser opens the site root
- THEN they are redirected to the web view and asked to sign in with Google
- AND no raw error is shown

#### Scenario: MCP client at the root
- GIVEN an MCP client without a token
- WHEN it calls the site root
- THEN it gets the same unauthorized response as today
