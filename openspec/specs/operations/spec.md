# Operations

## Purpose

Lachesis runs unattended in production, where new versions are deployed without anyone watching. A deployment that cannot work must not replace one that does, and what the running system reports about its own faults must not give away what it protects.

## Requirements

### Requirement: Error reports leave out private data

When error monitoring is configured, the system SHALL report unhandled errors to it. A report SHALL NOT contain tokens, authorization codes, cookies or email addresses, nor the headers, query string or body of the request that failed.

#### Scenario: A sign-in request crashes
- GIVEN error monitoring is configured
- WHEN a token request carrying a refresh token, a code, a cookie and a bearer token fails with an unhandled error
- THEN the error is reported
- AND none of those values, nor the author's email address, is in what was sent

### Requirement: A deployment that cannot work says so

The system SHALL offer a readiness check that fails when no author account is configured or when its proved decision rules cannot run, so that the hosting platform can keep the previous deployment serving. When the database refuses connections, the readiness check SHALL still pass.

#### Scenario: Deployed without an author account
- GIVEN a new deployment with no author account configured
- WHEN its readiness is checked
- THEN the check fails and says the author account is not configured

#### Scenario: Decision rules cannot run
- GIVEN a new deployment whose decision rules program cannot run
- WHEN its readiness is checked
- THEN the check fails and says the rules do not run

### Requirement: Database availability is reported

The system SHALL offer a separate health check that reports whether its database is available, and that fails while it is not.

#### Scenario: Database unreachable
- GIVEN a correctly configured deployment whose database refuses connections
- WHEN both checks are made
- THEN the health check fails and reports the database as unavailable
- AND the readiness check passes
