# Access

## Purpose

Lachesis is reached by MCP clients and a web browser on behalf of one author's account, and by the author's unattended scripts. Access has to be secure and has to survive the server restarting, which it does often.

## Requirements

### Requirement: Clients authenticate with OAuth

MCP clients and the web view SHALL authenticate through OAuth 2.1 with Google sign-in, or, for MCP clients, with a factory token. Requests without valid authentication SHALL be refused.

#### Scenario: Unauthenticated call
- GIVEN a client with no valid token
- WHEN it calls any tool
- THEN the call is refused and the client is directed to authenticate

### Requirement: Sessions survive restarts

After the server restarts, previously issued tokens that have not expired or been revoked SHALL keep working without the author re-authenticating. Expired access tokens SHALL be refreshed automatically from stored refresh tokens, including when the client has been idle.

#### Scenario: Deploy overnight
- GIVEN a client authenticated yesterday
- WHEN the server is redeployed and the client calls a tool this morning
- THEN the call succeeds without a new sign-in

### Requirement: Factory tokens let scripts act for the author

The author SHALL be able to create a named factory token, which is returned once and never again, and which an MCP client MAY present as its bearer token to act as the author until it is revoked. The system SHALL store only a hash of it.

#### Scenario: A script reports with its token
- GIVEN the author created the factory token cron
- WHEN a client presents it and calls read_fuel
- THEN the call succeeds as the author

### Requirement: Factory tokens are listed and revoked by name

The author SHALL be able to list factory tokens by name, creation and last use, without their values, and to revoke one by name, after which it SHALL be refused.

#### Scenario: Revoked token
- GIVEN the author revoked the factory token cron
- WHEN a client presents it and calls read_fuel
- THEN the call is refused

### Requirement: Only Google sign-in manages factory tokens

Only an author authenticated through Google sign-in SHALL be able to create or revoke factory tokens.

#### Scenario: A token cannot mint tokens
- GIVEN a client authenticated with a factory token
- WHEN it tries to create a factory token
- THEN it is refused

### Requirement: Only the author's account is admitted

The system SHALL admit one Google account only: the configured author account. It SHALL refuse a sign-in by any other account, a sign-in with an email address Google has not verified, and a token that names another account. While no author account is configured, it SHALL refuse every sign-in and every token.

#### Scenario: Another Google account
- GIVEN an MCP client is connecting
- WHEN someone signs in with a Google account that is not the author's
- THEN the sign-in is refused and the client receives no authorization code

#### Scenario: No author account configured
- GIVEN a token that is accepted while the author account is configured
- WHEN it is presented to a server with no author account configured
- THEN it is refused

### Requirement: The author approves each client

When an MCP client asks for authorization, the system SHALL show a page giving the name the client registered and the host that will receive access. It SHALL go on to Google sign-in only once the author approves on that page, and SHALL complete the sign-in only in the browser that approved. A denial SHALL be returned to the client as an error, without a code.

#### Scenario: Client approved
- GIVEN a client registered with a name and a redirect address
- WHEN it asks for authorization
- THEN the page shown gives its name and the host of that address
- AND approving leads to Google sign-in

#### Scenario: Another browser finishes the sign-in
- GIVEN the author approved a client in one browser
- WHEN the sign-in is completed in another browser
- THEN it is refused and the client receives no authorization code

#### Scenario: Client denied
- GIVEN a client's approval page
- WHEN the author denies it
- THEN the client is told access was denied and receives no authorization code

### Requirement: Access is sent only to registered addresses

A client SHALL register one to five redirect addresses. The system SHALL refuse to authorize a client for an address it did not register, or for one that is neither https nor on the local machine; where allowed redirect hosts are configured, an https address on another machine SHALL be on one of them. Registration, approval and token requests with a body over 16 KB SHALL be refused.

#### Scenario: Unregistered redirect address
- GIVEN a registered client
- WHEN it asks for authorization with a redirect address it did not register
- THEN the request is refused

#### Scenario: Redirect address without https
- GIVEN a client registered with an http address on another machine
- WHEN it asks for authorization with that address
- THEN no approval page is shown and the request is refused

#### Scenario: Oversized registration
- GIVEN a registration request with a body over 16 KB
- WHEN it is sent
- THEN it is refused

### Requirement: Authorization codes work once and briefly

An authorization code SHALL be exchanged for tokens only within ten minutes, by the client and with the redirect address it was issued for, and with a PKCE verifier matching the S256 challenge of the authorization request. A request without a challenge SHALL be refused. An attempt to exchange a code SHALL use it up, whether or not it succeeds.

#### Scenario: Code exchanged twice
- GIVEN a client exchanged its authorization code for tokens
- WHEN the same code is presented again
- THEN it is refused

#### Scenario: Wrong PKCE verifier
- GIVEN a client holding an authorization code
- WHEN the code is presented with a verifier that does not match its challenge
- THEN no tokens are issued
- AND the code no longer works with the right verifier

#### Scenario: Code left too long
- GIVEN an authorization code issued more than ten minutes ago
- WHEN it is presented with the right verifier
- THEN it is refused

### Requirement: Reusing a replaced refresh token ends the session

Using a refresh token SHALL replace it with a new one, and a replaced token SHALL be refused. If a replaced token that has not expired is presented, the system SHALL also revoke the session's current refresh token, so the client has to sign in again once its access token expires. The token replaced last SHALL NOT cause this within 60 seconds of its replacement, so that a client's retry does not end its session.

#### Scenario: Retry straight after a refresh
- GIVEN a client has just replaced its refresh token
- WHEN it presents the replaced token again within 60 seconds
- THEN the replaced token is refused
- AND the new refresh token still works

#### Scenario: Replaced token reused later
- GIVEN a refresh token replaced more than 60 seconds ago
- WHEN it is presented again
- THEN it is refused
- AND the session's current refresh token no longer works

### Requirement: Web sessions end

A web session SHALL last seven days. Once it has ended, or the author has signed out in that browser, the web view SHALL require a new sign-in in that browser before it shows any data.

#### Scenario: Signing out
- GIVEN the author is signed in to the web view
- WHEN they sign out and open the web view again in that browser
- THEN they are asked to sign in and no data is shown

#### Scenario: Session a week old
- GIVEN the author signed in to the web view more than seven days ago
- WHEN they open it in that browser
- THEN they are asked to sign in and no data is shown
