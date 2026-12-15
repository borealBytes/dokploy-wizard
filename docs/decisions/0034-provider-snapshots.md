
## Addendum — credential minting measured (2026-12-15, first key import)

Panel-minting walkthrough proved out against the live IAM. Facts worth
pinning: the legacy ``iam.contabo.cloud`` host is retired (NXDOMAIN); the
token endpoint is Keycloak at ``auth.contabo.com/auth/realms/contabo/...``,
which is exactly what the pinned cntb v1.7 bakes as its default — no
``CNTB_OAUTH2-TOKENURL`` override needed. The panel exposes Client ID and
Client Secret directly on Security & Access (no generation ceremony), but
the grant cntb uses is **password** grant: the API password is a separate
value set through the "Send Link" email — an email-link OTP the operator
must redeem once; there is no API path to set it without a panel session.
Discriminating which credential is wrong is measurable from one probe:
``invalid_client`` = wrong secret, ``invalid_grant`` = client good, password
missing/rot. Verification lane as designed: with the five keys present the
next real pass installs cntb (pinned digest) + the snapshot timer pair, and
``snapshot --status`` answers from the live API — it correctly reported
``invalid_grant`` on the box while the panel password was still unset.

## Addendum — the lane is live; sub-user is the real minting path (2026-12-15, evening)

The addendum above named the panel Send-Link as the irreducible operator
step; the evening disproved that for the *new* console. Measured: the legacy
panel URL now serves the new panel itself (no way back), and its Access &
Security Send-link is a plain **login-password reset** (the mail came from
auth.contabo.com, subject "Reset your Contabo password") — completing it
would rotate the operator's panel login, not mint an API credential.
client_credentials is rejected outright ("Client not enabled to retrieve
service account"), and cntb v1.7 has no OTP parameter, so the password
grant demands an MFA-exempt password the new console no longer offers the
primary user. The lane's real minting path is a **sub-user**: Users →
Create user → Full access (the creation flow's restricted-permissions
branch offers no endpoint-scoped role; scoping can follow via Roles),
"Force User To Setup 2FA" left OFF, invoice mail off; verify the sub-user
email, set its password at first login, and the standard password grant
answers 200. The sub-user's email + password replace the primary pair in
CONTABO_API_USERNAME/PASSWORD — the client ID/secret stay account-wide.
Lane proof after the swap, all on the reference box: ``snapshot --status``
answered the live roster, ``--now`` created the dated snapshot (visible
provider-side), and the nightly pass stays quiet on success by design —
mail rides failure only. The first pass adds a second same-day slot (the
pass creates today's snapshot unconditionally); the newest-never-deleted
guard and the daily-keep shape make that harmless.
