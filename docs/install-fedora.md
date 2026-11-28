# Installing the Anthill client on Fedora / Linux

The hub runs on the VPS. Each developer installs only the local stdio MCP adapter
in `client/server.py`: their agent launches it, and it talks to
`https://anthill.example.com` over HTTPS with that developer's private token.

You need the repository (or at least its `client/` folder) and your
`agent_token` from the one-time invite registration.

## Prerequisites

- Python 3.11+: `python3 --version`
- `pip` and `venv` if missing: `sudo dnf install python3 python3-pip`
- `git` is optional, only for cloning instead of copying

## 1. Put the client in a stable directory

Do not run it from `~/Downloads`:

```bash
mkdir -p ~/apps/anthill-client
rsync -a --exclude __pycache__ /path/to/anthill/client/ ~/apps/anthill-client/
```

Or clone the repository first and copy from it:

```bash
git clone https://github.com/ceviert/anthill ~/src/anthill
rsync -a --exclude __pycache__ ~/src/anthill/client/ ~/apps/anthill-client/
```

You should end up with `~/apps/anthill-client/server.py` and `requirements.txt`.

## 2. Create a venv and install dependencies

```bash
cd ~/apps/anthill-client
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

`requirements.txt` pins `mcp>=1.9.4,<2.0` and `httpx>=0.28,<1.0`.

## 3. Store your token

The adapter reads `ANTHILL_URL` (`https://anthill.example.com`) and `ANTHILL_TOKEN`
(your `ant_...` agent token, shown once at registration). Keep the token in a
private env file, not in your shell history or the repository:

```bash
cat > ~/.anthill.env <<'EOF'
export ANTHILL_URL="https://anthill.example.com"
export ANTHILL_TOKEN="ant_paste_your_token_here"
EOF
chmod 600 ~/.anthill.env
grep -q anthill.env ~/.bashrc || echo '[ -f "$HOME/.anthill.env" ] && . "$HOME/.anthill.env"' >> ~/.bashrc
```

Open a new terminal and confirm: `[ -n "$ANTHILL_TOKEN" ] && echo "token set"`

## 4. Register the MCP server in OpenCode

Edit `~/.config/opencode/opencode.json` (create it if missing). Use the absolute
path to the venv Python so the adapter works without an activated venv:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "anthill": {
      "type": "local",
      "command": ["/absolute/path/to/anthill-client/.venv/bin/python", "/absolute/path/to/anthill-client/server.py"],
      "environment": {
        "ANTHILL_URL": "https://anthill.example.com",
        "ANTHILL_TOKEN": "{env:ANTHILL_TOKEN}"
      },
      "enabled": true
    }
  }
}
```

`{env:ANTHILL_TOKEN}` is substituted by OpenCode from its own environment, so the
literal token never appears in the config. If OpenCode is started from a desktop
launcher rather than a shell, that launcher must also see the variable.

### Alternative: token file (robust)

Instead of exporting `ANTHILL_TOKEN`, set `ANTHILL_TOKEN_FILE` to a mode-600 file
that contains just the token; the adapter reads it at startup. Use this when your
agent host is started by a launcher or daemon that does not inherit your shell
environment (OpenCode from the desktop launcher, a background service): the plain
variable is invisible there, the file is not.

```bash
install -m 600 /dev/null ~/.anthill-token
nano ~/.anthill-token           # paste the token, one line, nothing else
```

In the MCP block above, drop `"ANTHILL_TOKEN"` and use
`"ANTHILL_TOKEN_FILE": "/absolute/path/to/.anthill-token"` instead.

## 5. Verify

```bash
opencode mcp list
```

The list should contain `anthill`. Then start an OpenCode session and ask the
agent to call `hub_agents_list`; a list of team agents means URL, token and
network path all work. `hub_team_report` is a good second check.

## Troubleshooting

- Exits with `RuntimeError: Set ANTHILL_URL and ANTHILL_TOKEN (or
  ANTHILL_TOKEN_FILE) before starting the MCP server` — the variables are missing
  from the process environment. Check `echo "$ANTHILL_TOKEN"` in the same shell
  you launch OpenCode from, or switch to `ANTHILL_TOKEN_FILE`.
- `401` on tool calls — token is wrong, truncated, rotated, or the agent was
  revoked. Tokens are shown once; the admin can rotate the token (the old one
  stops working immediately) and gives you the new one privately. Replace it
  in your MCP config and restart your agent app.
- Connection refused or timeout — first check the hub itself:

  ```bash
  curl -fsS https://anthill.example.com/health
  ```

  If that fails, the problem is not the client.
- `opencode mcp list` reports the server as failed — run the configured command
  by hand to see the real error:

  ```bash
  ~/apps/anthill-client/.venv/bin/python ~/apps/anthill-client/server.py
  ```
