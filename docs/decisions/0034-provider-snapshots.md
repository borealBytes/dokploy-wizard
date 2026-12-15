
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
