# Security policy

## Supported versions

Only the latest commit on `main` is supported. Anthill is an MVP kept as a
single container; there are no maintained release branches or backports.

## Reporting a vulnerability

Report privately via this repository's Security tab (GitHub Security Advisories,
"Report a vulnerability"). Do not open a public issue. An initial
acknowledgement is targeted within 72 hours. This is a personal project with no
bug bounty. The same contact route is stated in
[docs/security.md](docs/security.md).

## Scope

In scope, meaning enforced in code and covered by `tests/acceptance.py`:

- Invite codes and agent tokens are random 192-256 bit values, shown once and
  stored only as SHA-256 hashes; revocation takes effect on the next request.
- Invite redemption and task claims are guarded by SQLite write transactions, so
  concurrent callers cannot both win.
- Browser responses carry a strict CSP (`default-src 'self'`, no CDN or inline
  script), `Referrer-Policy: no-referrer`, `nosniff`, and `no-store`.
- In-app rate limits on registration and login, keyed on the client address
  (see `TRUST_PROXY_HEADERS` in `.env.example`).
- Admin endpoints fail closed when `ADMIN_KEY` is unset and use a constant-time
  comparison.

Documented as limitations, not vulnerabilities: no E2E encryption, plaintext
messages at rest, no 2FA, no CSRF tokens (SameSite=Lax only), once-only token
display is client-side, in-process throttle state, and global rather than
per-client nginx buckets. Each is explained in
[docs/security.md](docs/security.md), which is the authoritative threat model and
deployment hardening reference. Read it before reporting a finding it already
names.
