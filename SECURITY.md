# Security policy

## Reporting a vulnerability

Please do **not** open a public issue for security problems. Report them privately through
GitHub's [private vulnerability reporting](https://docs.github.com/en/code-security/security-advisories/guidance-on-reporting-and-writing-information-about-vulnerabilities/privately-reporting-a-security-vulnerability)
on this repository (Security tab, "Report a vulnerability"), or contact the repository owner
directly through their GitHub profile. Include the affected endpoint or module, steps to
reproduce and the impact. Never include real tokens or personal data in a report.

## Secret handling

- All secrets are environment variables (see [.env.example](.env.example)); in production
  they are set as Sensitive variables in Vercel. `.env` is git-ignored and excluded from
  Vercel uploads.
- Secrets are read as `SecretStr` and never logged or returned by the API; database URLs
  are logged only in password-redacted form, and audit records pass through redaction.
- Owner API calls use `Authorization: Bearer <API_AUTH_SECRET>`, compared in constant time,
  and must be made server-to-server, never from a browser.
- The Telegram webhook checks `X-Telegram-Bot-Api-Secret-Token`; the automation tick accepts
  only `CRON_SECRET` or a separate `AUTOMATION_PINGER_SECRET`, and refuses secrets in the
  query string.
- The development identity header (`X-Dev-User-Email`) is honoured only in
  development/test with `DEV_AUTH_ENABLED=true`, and never on a Vercel deployment.
- Google OAuth uses PKCE, single-use state and an account allow-list; a grant from any other
  account is rejected and revoked.

## Data stored encrypted or hashed

| Data | Protection |
| --- | --- |
| Google OAuth credentials (access and refresh tokens) | Encrypted at rest with Fernet (`GOOGLE_TOKEN_ENCRYPTION_KEY`; comma-separated keys allow rotation) |
| OAuth PKCE code verifier | Encrypted at rest with the same key |
| OAuth state | Stored as a hash, single use, short TTL |
| Telegram link codes | Stored as a hash, single use, short TTL |

Gmail message bodies are never stored (only metadata and importance flags); external text
from email, Classroom, Calendar and documents is treated as untrusted data and not kept in
the stored conversation. Writes to external systems require the owner's approval.
