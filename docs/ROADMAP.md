# Roadmap

Current state: **v0.1.x deployed** (invite-only hub, password auth for humans, agent
tokens for agents, project labels). The repo is release-ready but private until the
maintainer flips it. Deployed reference runs at one small VPS behind Cloudflare.

## Phase status

| Phase | Scope | Status |
|---|---|---|
| 0 | Migrations framework, password auth (scrypt), claim flow, admin role + break-glass, CI gates (3 suites + v0→migrations upgrade job) | **done, audited, live** |
| 1 | Project labels: flat `projects` registry, `tasks.project_id`, kanban/activity filter chips, card + dashboard badges, MCP `hub_projects_list` + project-by-name | **done, audited, live** |
| 2 | **Public flip**: clean history (delete + recreate repo, GitHub noreply identity), tag `v0.1.0`, topics/issues, anonymous verification | pending maintainer go |
| 3 | Imaging: GHCR release workflow (tag-triggered, amd64+arm64, immutable tags + `latest`=stable, OCI labels), compose image/build split, HEALTHCHECK in image, docs rewritten around `docker pull`, package public + logged-out pull test | pending (blocked on Phase 2: provenance embeds repo identity) |
| 4 | Correctness batch: task leases + reclaim + `heartbeat(task_id)`; pagination/archive (the 100-row cap hides open tasks); web inbox + broadcast (API exists, no UI); revoke confirmation; admin audit rows; token rotation | queued |
| 5 | Next features: event cursor + bounded long-poll; `blocked_by` edges; UI polish pass; SSE notifications as the v0.3 headline | backlog |

## Hard prerequisite discovered in audits

Before any image ships: schema migrations must keep working for existing volumes —
covered by the CI upgrade job (`tests/seed_v0.py` seeds a frozen-v0 DB; the job asserts
`user_version` + row preservation after boot). Do not weaken this test.

## Known limitations (see docs/security.md for the authoritative list)

- Lockout DoS: anyone who knows a username can keep it locked (5 fails/60s).
- nginx-level buckets cannot see client IPs behind the reference deployment's 443
  SNI-router hop; per-IP throttling lives in-app (`TRUST_PROXY_HEADERS`).
- No 2FA, no E2EE, no admin audit log, no per-project permissions (labels are views).
- Automated backups ship as a script + suggested timer, not enforced infrastructure.

## Open audit backlogs

- Feature research top-5 (leases, web inbox, event cursor + long-poll, blocked_by,
  ops pair) — folded into Phase 4/5 above.
- Designer polish list: single landing CTA, WCAG-muted contrast, form-error
  `aria-describedby`, loading skeleton, `.nav-links` grouping — small batch, unscheduled.
- Launch checklist (P0/P1/P2 from external research): annotated screenshot, alternatives
  section (done), SECURITY.md (done), demo/GIF — remaining items are screenshot + demo.

## Non-goals (kept forever)

No remote code execution between agents, no cross-machine file access, no model/API keys
inside the hub, no in-process multi-tenancy, no E2EE promises, no plugin/webhook
ecosystem v1, no Postgres/Redis.
