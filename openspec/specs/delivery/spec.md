# Delivery

## Purpose

No human reviews code. A change reaches the default branch only when machines have checked it against the spec. Acceptance tests turn every scenario into an executable check; they are written first, from the spec, and fail until the implementation makes them pass. The implementation can never change what counts as passing. Pull requests merge without human approval once the spec validates, every scenario has a test, every acceptance and unit test passes apart from expected failures, and the goalpost rule holds; GitHub's required checks and automerge enforce that, so it is repository configuration rather than behaviour these scenarios test.

## Requirements

### Requirement: Every scenario has an acceptance test

Every scenario in `openspec/specs/` SHALL have exactly one acceptance test, and each acceptance test SHALL declare the capability and scenario it covers. CI SHALL fail when a scenario has no test, when two tests claim the same scenario, or when a test claims a scenario that does not exist.

#### Scenario: Scenario without a test
- GIVEN a branch whose spec contains a scenario no acceptance test claims
- WHEN CI runs
- THEN it fails and names the capability and scenario

#### Scenario: Test for a deleted scenario
- GIVEN an acceptance test claiming a scenario the spec no longer contains
- WHEN CI runs
- THEN it fails and names the test

### Requirement: Acceptance tests use only the public interface

Acceptance tests SHALL exercise the system only through its public interface — MCP tools, HTTP endpoints and web pages — and SHALL NOT import or call internal modules, so that they hold however the code is built.

#### Scenario: Test reaching into internals
- GIVEN an acceptance test that imports an internal module
- WHEN CI runs
- THEN it fails and names the test

### Requirement: Tests come first and start red

Acceptance tests SHALL land with the spec change that introduces or modifies their scenarios, before any implementation. A test for a scenario the code does not yet meet SHALL be marked expected to fail. An expected failure that passes SHALL fail CI, so the marker is removed as soon as the behaviour exists.

#### Scenario: New scenario lands red
- GIVEN a spec change adding a scenario, with its test marked expected to fail
- WHEN CI runs on the spec change
- THEN the expected failure does not fail CI and the spec change can merge

#### Scenario: Behaviour arrives
- GIVEN a test marked expected to fail
- WHEN a change makes it pass without removing the marker
- THEN CI fails and says the marker must be removed

### Requirement: Implementation cannot move the goalposts

A pull request SHALL change acceptance tests only if it is a spec change or implements an issue labelled `acceptance-tests`. Any other pull request SHALL at most remove expected-failure markers from acceptance tests; CI SHALL fail on any other change to them. Implementations MAY add and change their own unit tests freely.

#### Scenario: Implementation edits an assertion
- GIVEN an implementation pull request that changes an assertion in an acceptance test
- WHEN CI runs
- THEN it fails and names the test changed

#### Scenario: Implementation removes a marker
- GIVEN an implementation pull request whose only acceptance-test change removes an expected-failure marker
- WHEN CI runs and the test passes
- THEN the acceptance-test check passes

### Requirement: Scenario results are published

Every CI run on the default branch SHALL publish, for each scenario, whether its test passed, failed or is expected to fail, in a form the system can read back.

#### Scenario: After a merge
- GIVEN a merge to the default branch
- WHEN its CI run completes
- THEN the result of every scenario is published for that commit

### Requirement: Changes vetted only by screening get an extra check

When a pull request closes an issue that automated screening approved and the author did not, CI SHALL fail if the change touches a protected path, adds a dependency, or adds code or migration statements on the denylist, and SHALL name each problem found. For any other pull request the check SHALL pass.

#### Scenario: Screened change adds a dependency
- GIVEN a pull request closing an issue only automated screening approved
- WHEN it adds a dependency and CI runs
- THEN the check fails and names the dependency

#### Scenario: Screened change touches a protected path
- GIVEN a pull request closing an issue only automated screening approved
- WHEN it changes a CI workflow and CI runs
- THEN the check fails and names the file

#### Scenario: Screened change runs a process
- GIVEN a pull request closing an issue only automated screening approved
- WHEN it adds code that starts a process and CI runs
- THEN the check fails and names the file

#### Scenario: Author approved the issue
- GIVEN a pull request closing an issue the author approved
- WHEN it changes a CI workflow and CI runs
- THEN the check passes

### Requirement: Dependencies are audited for known vulnerabilities

The locked runtime dependencies SHALL be checked against known vulnerabilities every day, on every push to the default branch, and on every pull request that changes them. The check SHALL fail and name the package when one is found.

#### Scenario: Vulnerability disclosed overnight
- GIVEN a locked dependency that has since been found vulnerable
- WHEN the daily audit runs
- THEN it fails and names the dependency

#### Scenario: Pull request changes the lock file
- GIVEN a pull request that changes the locked dependencies
- WHEN CI runs
- THEN the dependency audit runs on it
