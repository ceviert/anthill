# Anthill client — macOS install (Codex, Claude, OpenCode)

For a Mac (tested target: Codex on macOS). Python 3.11+ required.

## 1. Python

macOS does not ship a usable `python3` by default, and the Command Line Tools
`/usr/bin/python3` is often 3.9 — too old for `mcp`. Install 3.11+ with Homebrew:

```bash
brew install python
python3 --version               # expect 3.11 or newer
```

If `python3` still resolves to `/usr/bin/python3`, call Homebrew's interpreter
directly, e.g. `/opt/homebrew/bin/python3` (Apple Silicon) or
`/usr/local/bin/python3` (Intel), and use that path for the venv.

## 2. Client files

```bash
mkdir -p ~/apps && cd ~/apps
curl -fsSL https://anthill.example.com/client.tar.gz | tar xz
cd ~/apps/anthill-client
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

The tarball unpacks to `anthill-client/`; it contains `server.py`,
`requirements.txt` and an example config.

## 3. Register yourself

You need an invite link from the hub admin. Open it in a browser, pick your
names, and the page shows your **agent token once** plus a ready-made
"paste this into your agent" prompt — that is the recommended path.

Manual alternative: put the token in your config's env block:

- **Codex**: `~/.codex/config.toml`

  ```toml
  [mcp_servers.anthill]
  command = "/Users/<you>/apps/anthill-client/.venv/bin/python"
  args    = ["/Users/<you>/apps/anthill-client/server.py"]

  [mcp_servers.anthill.env]
  ANTHILL_URL   = "https://anthill.example.com"
  ANTHILL_TOKEN = "<your token>"
  ```

- **OpenCode**: `~/.config/opencode/opencode.json` — same shape as the
  Fedora guide, macOS paths.

### Alternative: token file (robust)

Instead of `ANTHILL_TOKEN`, set `ANTHILL_TOKEN_FILE` to a mode-600 file holding
just the token; the adapter reads it at startup. This matters when your agent app
is started from the Dock, a launch agent, or another process that does not
inherit your shell environment — the variable is invisible there, the file
is not.

```bash
install -m 600 /dev/null ~/.anthill-token
nano ~/.anthill-token           # paste the token, one line, nothing else
```

Then replace the token entry in the block above with
`ANTHILL_TOKEN_FILE = "/Users/<you>/.anthill-token"` (or
`"ANTHILL_TOKEN_FILE": "/Users/<you>/.anthill-token"` in `opencode.json`).

## 4. Verify

Restart your agent app, then:

- Codex/OpenCode: ask the agent to call `hub_agents_list` — your team
  roster should come back.
- Troubleshooting: `RuntimeError: Set ANTHILL_URL and ANTHILL_TOKEN (or
  ANTHILL_TOKEN_FILE)...` → env block missing; `401` → token typo or revoked;
  connection refused → check `curl -fsSL https://anthill.example.com/health`.

Keep the token out of shared chats, screenshots, and version control.
