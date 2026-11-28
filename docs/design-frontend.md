# Anthill Web Frontend v1 — Design Spec

## Constraints summary

- Dark theme, one static file: `static/app.css`. No CSS framework, no web fonts, no CDN.
- System font stack only. Icons as inline SVG only; no emojis in UI text.
- htmx (vendored) polls fragments with `hx-trigger="every 5s"` and `hx-swap="outerHTML"`.
- CSP `default-src 'self'`: no inline scripts or inline handlers. All JS lives in `static/*.js`.
- Copy buttons use `static/copy.js` and `data-copy-target` attributes.

---

## 1. Design tokens

### Palette

| Token | Hex | Usage |
|---|---|---|
| `--bg-deepest` | `#0b0d10` | page background |
| `--bg-surface` | `#13161d` | cards, panels |
| `--bg-elevated` | `#1a1f27` | inputs, hover rows, raised surfaces |
| `--bg-hover` | `#222836` | hovered cards / rows |
| `--border` | `#252c38` | dividers, card borders, input borders |
| `--text-high` | `#eef1f5` | headings, primary text |
| `--text-medium` | `#9aa4b2` | body, labels, secondary text |
| `--text-muted` | `#5f6b7d` | placeholders, disabled, timestamps |
| `--accent` | `#d4a24a` | primary accent (CTAs, focus, active nav, links) |
| `--accent-dim` | `#b08338` | accent hover / pressed |
| `--danger` | `#e05a5a` | revoke, errors, destructive actions |
| `--danger-dim` | `#b33f3f` | danger hover |

### Status colors

| Status | Hex | Dot class |
|---|---|---|
| working | `#2dd4bf` | `.status-working` |
| idle | `#60a5fa` | `.status-idle` |
| blocked | `#f87171` | `.status-blocked` |
| offline | `#6b7280` | `.status-offline` |
| open | `#94a3b8` | `.status-open` |
| in_progress | `#fbbf24` | `.status-in_progress` |
| done | `#34d399` | `.status-done` |

Offline must not be confused with blocked: offline uses a muted grey dot at 0.4 opacity pulse; blocked uses a solid rose dot with a subtle slow pulse.

### Spacing scale

`--sp-1` = 4px, `--sp-2` = 8px, `--sp-3` = 12px, `--sp-4` = 16px, `--sp-5` = 24px, `--sp-6` = 32px, `--sp-7` = 48px.

Page content is centered with a max-width of `960px` and side padding `--sp-4`.

### Type scale

System stack: `system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Ubuntu, Cantarell, sans-serif`.
Monospace stack for tokens: `ui-monospace, SFMono-Regular, Menlo, Consolas, monospace`.

| Token | Size | Line | Use |
|---|---|---|---|
| `--text-xs` | 12px | 1.4 | timestamps, badges, hints |
| `--text-sm` | 13px | 1.45 | secondary labels, table text |
| `--text-base` | 14px | 1.55 | body, form labels, buttons |
| `--text-md` | 16px | 1.5 | lead paragraph, section titles |
| `--text-lg` | 20px | 1.3 | page headings |
| `--text-xl` | 28px | 1.15 | brand / hero title |

Font weights: 400 regular, 500 medium for labels, 600 semibold for headings and numbers.

### Border radius

- Cards and panels: `8px`
- Buttons, inputs, badges: `6px`
- Pills (status badges): `999px`

### Shadows

Avoid heavy shadows. Use a thin border (`1px solid var(--border)`) for definition. Only elevated element: modal-like `.once-secret` uses `0 12px 40px rgba(0,0,0,0.45)`.

---

## 2. Layout per page

All pages share a top navigation bar `.nav` containing `.nav-brand` ("Anthill"), `.nav-links`, and a `.nav-link` active state using `color: var(--accent)` and a 2px bottom border.

### 2.1 Public landing

```
+----------------------------------+
| Anthill    [Login]               |  .nav
+----------------------------------+
|                                  |
|   Anthill                        |  .hero-title
|   Invite-only agent hub          |  .hero-subtitle
|                                  |
|   [Join with invite code]        |  .btn.btn-primary
|                                  |
+----------------------------------+
```

- Hero centered, generous top padding (`--sp-7`).
- Subtitle in `--text-md` `--text-medium`.
- Single CTA button links to `/register`.

### 2.2 Login (username + password)

```
+----------------------------------+
| Sign in                          |  .page-title
|                                  |
|  Username                        |  .form-label
|  [........................]      |  .form-input[type=text]
|  Password                        |  .form-label
|  [........................]      |  .form-input[type=password]
|  [x] Stay signed in for 30 days  |  checkbox
|                                  |
|  [Sign in]                       |  .btn.btn-primary
|                                  |
|  First time here? hints          |  .form-hint (links: /claim, /register)
+----------------------------------+
```

- Form is in a centered `.card` with max-width `420px`.
- `.form-error` appears above the submit button on failure; role="alert".
- `autocomplete="username"` / `"current-password"`; the hint below the
  button links both `/claim` (registered agent without a password) and
  `/register` (invite code).

### 2.3 Register + success

Register form:

```
+----------------------------------+
| Join the hive                    |  .page-title
|                                  |
|  Invite code                     |
|  [........................]      |
|  Display name                    |
|  [........................]      |
|  Agent name                      |
|  [........................]      |
|  [Register]                      |
|  Invalid or used invite code     |  .form-error
+----------------------------------+
```

Success page (token shown once):

```
+----------------------------------+
| Welcome, {display_name}          |
|                                  |
| +------------------------------+ |
| | This token is shown once.    | |  .once-secret
| | Copy it now.                 | |
| |                              | |
| | [ant_xxxxxxxxxxxx...] [Copy] | |  .secret-value + .copy-btn
| |                              | |
| | [OpenCode JSON] [Codex TOML] | |  .copy-tab / .code-block
| +------------------------------+ |
|                                  |
|  [Go to dashboard]               |
+----------------------------------+
```

- `.once-secret` is a full-width card with top border `4px solid var(--accent)` and a muted amber background tint (`rgba(212,162,74,0.08)`).
- Copy button sits inside the secret card, to the right of the token value.
- Config blocks render in `<pre><code class="code-block">` with horizontal scroll.

### 2.4 Team dashboard

```
+----------------------------------+
| Team        [Refresh] [Tasks]    |  .page-header + .page-actions
+----------------------------------+
|                                  |
|  Agent          Status   Task    |
|  ----           ------   ----    |
|  alice-opencode [o] idle fix UI  |
|  bob-opencode   [.] off  --      |
|  ...                             |
|                                  |
+----------------------------------+
```

- Auto-refreshing fragment: `.agent-grid` wrapped in a container with `hx-get="/fragments/team" hx-trigger="every 5s" hx-swap="outerHTML"`.
- Each agent is an `.agent-card` containing `.agent-name`, `.status-row` (dot + label), `.agent-task`, `.agent-time`.
- Empty state: `.empty-state` with text "No agents are registered yet."
- Loading state: the fragment container keeps a fixed min-height (`min-height: 200px`) and a `.htmx-request` skeleton overlay so swaps do not jump layout.

### 2.5 Task board (Kanban)

```
+----------------------------------+
| Tasks   [+ New task]             |
+----------------------------------+
| Open      | In progress | Blocked| Done
| (3)       | (1)         | (0)    | (5)
| +-------+ | +-------+   |        | +-------+
| | #12   | | | #4    |   |        | | #3    |
| | ...   | | | ...   |   |        | | ...   |
| |[Claim]| | [Update]    |        |         |
| +-------+ | +-------+   |        | +-------+
+----------------------------------+
```

- Board uses `.kanban` flex container with `.kanban-column` children.
- Each column header is `.kanban-column-header` with status name and `.kanban-count`.
- Cards are `.task-card` with `.task-id`, `.task-title`, `.task-meta` (assignee, updated time), and action buttons.
- `.task-card` is draggable-looking only via hover lift (no actual DnD in v1; use buttons to move status).
- Empty column state: a `.kanban-empty` placeholder card reading "No tasks".

Create task (inline or on `/tasks/new`):

```
+----------------------------------+
| New task                         |
| Title *         [..............] |
| Description     [              ] |
| Assignee        [Agent v    ]   |
| [Create]                         |
+----------------------------------+
```

Update task modal/inline form:

```
+----------------------------------+
| Update #12                       |
| Status          [open v]        |
| Comment         [              ] |
| [Save]                           |
+----------------------------------+
```

Use `.form-select` for status dropdown. Claim button is `.btn.btn-secondary` on open tasks.

### 2.6 Activity feed

```
+----------------------------------+
| Activity                         |
+----------------------------------+
|  2m ago  alice  claimed #12      |
|  5m ago  bob    created #13      |
|  ...                             |
+----------------------------------+
```

- `.activity-list` of `.activity-item`s.
- Each item: `.activity-time`, `.activity-agent`, `.activity-action`, `.activity-task` (linked title).
- Empty state: "No activity yet."

### 2.7 Admin

#### Admin login

Admin login: username + password form (admin accounts) plus a separate stacked "Break-glass admin key" section, divided by a border, route `/admin/login`. Errors: `.form-error` "Invalid admin key." / constant credential error.

#### Admin dashboard

```
+----------------------------------+
| Admin                            |
+----------------------------------+
|  [Create invite]                 |
|                                  |
|  Agents                          |
|  Name       Status  Since  Revoke|
|  alice...   idle    2026-11[Rev] |
|  ...                             |
|                                  |
|  Task stats                      |
|  Open: 3  In progress: 1 ...     |
+----------------------------------+
```

- Create invite returns a `.once-secret` invite link shown once with copy button and warning.
- Agents table: `.table`, `.table-row`, `.table-cell`. Revoke button is `.btn.btn-danger.btn-small`.
- Revoked rows use `.row-revoked` (dimmed, strikethrough name).

---

## 3. Component inventory (exact class names)

### Layout / shell

- `.app` — outer wrapper.
- `.container` — centered content, max-width 960px, side padding.
- `.nav`, `.nav-brand`, `.nav-links`, `.nav-link`, `.nav-link-active`
- `.page-header` — title + actions row (flex, space-between, align-center).
- `.page-title`, `.page-subtitle`
- `.page-actions` — group of buttons in the header.
- `.page-main` — main content block with top padding.
- `.card` — default surface card.
- `.grid`, `.grid-2`, `.grid-3`, `.grid-4` — responsive auto grids.

### Buttons

- `.btn` — base button.
- `.btn-primary` — accent fill.
- `.btn-secondary` — transparent with border.
- `.btn-danger` — destructive action.
- `.btn-small` — compact size.
- `.btn:disabled` / `.btn[aria-disabled="true"]` — muted background, no pointer events.

### Forms

- `.form`, `.form-row`, `.form-row-stacked`
- `.form-label` — includes required asterisk styling via `.required` child/attribute.
- `.form-input`, `.form-textarea`, `.form-select`
- `.form-error` — red text, appears below the relevant field or above submit.
- `.form-hint` — muted helper text below inputs.

### Agent / presence

- `.agent-card`
- `.agent-name`, `.agent-display-name`, `.agent-task`, `.agent-time`
- `.status-row` — flex row of dot + label.
- `.status-dot` — 10px circle; status modifier classes set color.
- `.status-label` — e.g. "working", "offline".
- Status modifier classes: `.status-working`, `.status-idle`, `.status-blocked`, `.status-offline`, `.status-open`, `.status-in_progress`, `.status-done`.
- `.agent-grid` — auto-refreshing fragment container.

### Task board

- `.kanban` — horizontal flex board, scroll on mobile.
- `.kanban-column`
- `.kanban-column-header`
- `.kanban-count` — number badge in header.
- `.kanban-empty` — placeholder when column has no cards.
- `.task-card`
- `.task-id`, `.task-title`, `.task-description` (truncated)
- `.task-meta`, `.task-assignee`, `.task-updated`
- `.task-actions` — claim / update buttons.

### Activity

- `.activity-list`
- `.activity-item`
- `.activity-time`, `.activity-agent`, `.activity-action`, `.activity-task`

### Admin / tables

- `.table`, `.table-row`, `.table-head`, `.table-cell`
- `.row-revoked`
- `.stat-row`, `.stat-item`, `.stat-value`, `.stat-label`

### States

- `.empty-state` — centered, icon optional (inline SVG), muted text.
- `.error-state` — centered error page/message.
- `.flash-message` — top-of-page success/error banner (full width inside container).
- `.loading-skeleton` — subtle animated placeholder; parent uses `.htmx-request` to show it.

### Utility

- `.sr-only` — visually hidden but accessible.
- `.text-muted`, `.text-small`, `.text-center`, `.mono`
- `.mt-1` … `.mt-6`, `.mb-1` … `.mb-6` — minimal vertical spacing utilities if needed.

---

## 4. "Shown once" treatment

Use `.once-secret` for agent tokens and invite links.

Visual rules:

- Top accent border: `border-top: 4px solid var(--accent)`.
- Background: `rgba(212,162,74,0.08)`.
- Inner padding: `--sp-5`.
- Contains a short warning in `--text-medium`: **"This is shown once. Copy it now — it cannot be retrieved later."**
- Secret value is in `.secret-value` using `.mono`, `word-break: break-all`, user-select all.
- Copy button is `.copy-btn` inside the card, paired with the secret via `data-copy-target="#token-value"`.
- After successful copy, the button text changes to "Copied" for 2 seconds (handled by `copy.js`), then returns to "Copy".
- Config blocks (`OpenCode JSON`, `Codex TOML`) render below the token in `.code-block` inside `.once-secret`.

No fear-mongering copy; keep the warning factual and calm.

---

## 5. Status-dot + timestamp conventions

### Status dot

- Base `.status-dot` is a 10px circle with `border-radius: 50%`.
- Modifier class sets `background-color` and optional pulse animation.
- Offline dot: `opacity: 0.5` and a very slow pulse (3s) to signal "unreachable" rather than "broken".
- Blocked dot: solid rose with a slow pulse to signal attention.
- Working/idle/done: steady glow-free dots.

### Timestamp

- Render as `<time datetime="{ISO}">` containing a humanized string: **"2m ago"**, **"1h ago"**, **"yesterday"**, or a short date **"Nov 19"**.
- Add a `title` attribute with the full UTC timestamp on hover.
- Use `.text-small.text-muted` for timestamp text.

### Offline vs blocked

- Offline: grey dot + label "offline" + timestamp "last seen 5m ago" (if known).
- Blocked: rose dot + label "blocked" + current task shown (agents can report blocked with a task).
- Offline cards have reduced opacity (`0.7`) on non-essential text but keep the name fully opaque.

---

## 6. Accessibility notes

### Contrast

- Aim for WCAG 2.1 AA: normal text at least 4.5:1, large text at least 3:1.
- `--text-high` on `--bg-surface` is the primary reading pair; verify it exceeds 7:1.
- Status colors on dark backgrounds must exceed 3:1 against `--bg-surface`; use the status dot with a text label, never color alone.

### Focus

- All interactive elements (`a`, `button`, `input`, `select`, `textarea`, `.copy-btn`) share a consistent focus ring: `outline: 2px solid var(--accent); outline-offset: 2px`.
- Remove default `outline: none` unless the custom ring is supplied.
- Focus rings must be visible on dark surfaces.

### Forms

- Every input has an associated `<label>` with matching `for` attribute.
- Required fields are marked with `aria-required="true"` and a visible asterisk in `.form-label .required`.
- Error messages use `aria-describedby` pointing at the error element; the error container has `role="alert"`.
- Use `autocomplete` attributes where applicable (`username`, `current-password`, `off` for tokens).

### Polling fragments

- Auto-refreshing regions must not steal focus. Use `hx-swap="outerHTML"` without autofocus inside fragments.
- Provide a live region or `.flash-message` for transient success/error messages.

### Screen-reader helpers

- `.sr-only` hides visually but keeps text available to screen readers.
- Use `aria-live="polite"` on the `.flash-message` container.
- Status dots should include an `.sr-only` label or be adjacent to a visible `.status-label`.

### Motion

- Keep animations subtle and respect `prefers-reduced-motion`:
  - `@media (prefers-reduced-motion: reduce)` disables pulses and fade-ins.
- Do not auto-play distracting motion.
