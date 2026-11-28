# Installing the Anthill client on Windows

The hub runs on the VPS. On Windows you install only the local stdio MCP adapter
(`client\server.py`), which OpenCode launches and which talks to
`https://anthill.example.com` over HTTPS with your private agent token.

You need the repository (or at least its `client\` folder) and your `agent_token`
from the one-time invite registration.

## Prerequisites

Python 3.11 or newer from https://www.python.org/downloads/windows/ , with
**Add python.exe to PATH** checked during installation. OpenCode installed and
working in a terminal. Verify with `py --version` and `where python`.

## 1. Put the client in a stable directory

Use a path without spaces that will not move:

```bat
mkdir C:\Users\<you>\anthill-client
xcopy /E /I C:\path\to\repo\anthill\client C:\Users\<you>\anthill-client
```

You should end up with `C:\Users\<you>\anthill-client\server.py` and
`requirements.txt`.

## 2. Create a venv and install dependencies

```bat
cd C:\Users\<you>\anthill-client
py -m venv .venv
.venv\Scripts\pip install -r requirements.txt
```

`requirements.txt` pins `mcp>=1.9.4,<2.0` and `httpx>=0.28,<1.0`. You never need
to activate the venv; calling `.venv\Scripts\pip.exe` and
`.venv\Scripts\python.exe` directly avoids PowerShell execution-policy problems.

## 3. Store your token

The adapter reads `ANTHILL_URL` and `ANTHILL_TOKEN` (`ant_...`, shown once at
registration). Two options.

Option A — persistent user variables (new terminals only):

```bat
setx ANTHILL_URL "https://anthill.example.com"
setx ANTHILL_TOKEN "ant_paste_your_token_here"
```

Already-open terminals and running OpenCode instances will not see these values
until restarted.

Option B — a launcher that sets the variables for one session:

```bat
@echo off
set ANTHILL_URL=https://anthill.example.com
set ANTHILL_TOKEN=ant_paste_your_token_here
opencode
```

Save it as `C:\Users\<you>\start-opencode.bat`, outside any Git repository. Both
options keep the token out of `opencode.json`, which is the point.

## 4. Register the MCP server in OpenCode

Edit `%USERPROFILE%\.config\opencode\opencode.json` (create folder and file if
missing). Use the venv Python and JSON-escaped backslashes:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "anthill": {
      "type": "local",
      "command": ["C:\\Users\\<you>\\anthill-client\\.venv\\Scripts\\python.exe", "C:\\Users\\<you>\\anthill-client\\server.py"],
      "environment": {
        "ANTHILL_URL": "https://anthill.example.com",
        "ANTHILL_TOKEN": "{env:ANTHILL_TOKEN}"
      },
      "enabled": true
    }
  }
}
```

`{env:ANTHILL_TOKEN}` is substituted by OpenCode from its environment: start
OpenCode from a terminal opened after `setx`, or through `start-opencode.bat`.

### Alternative: token file (robust)

Instead of setting `ANTHILL_TOKEN`, set `ANTHILL_TOKEN_FILE` to a file holding
just the token; the adapter reads it at startup. This matters when your agent
host is started by a launcher or service that does not inherit your environment
(OpenCode from a shortcut, a background service): the variable is invisible
there, the file is not. Then drop `"ANTHILL_TOKEN"` from the block above and use
`"ANTHILL_TOKEN_FILE": "C:\\Users\\<you>\\.anthill-token"` instead.

```bat
type NUL > "%USERPROFILE%\.anthill-token"
notepad "%USERPROFILE%\.anthill-token"
icacls "%USERPROFILE%\.anthill-token" /inheritance:r /grant:r "%USERNAME%:R"
```

## 5. Verify

```bat
opencode mcp list
```

The list should contain `anthill`. Then ask the agent in a session to call
`hub_agents_list`; a list of team agents means URL, token and network all work.
`hub_team_report` is a good second check.

## Troubleshooting

- `python` or `py` not found — Python was installed without **Add to PATH**.
  Re-run the installer, choose Modify, and enable it, or use the full path to
  `python.exe`.
- Exits with `RuntimeError: Set ANTHILL_URL and ANTHILL_TOKEN (or
  ANTHILL_TOKEN_FILE) before starting the MCP server` — the variables are not
  visible to the OpenCode process. Check `echo %ANTHILL_TOKEN%` in the same
  terminal, launch via the `.bat`, or use `ANTHILL_TOKEN_FILE`.
- `401` on tool calls — wrong, truncated, rotated, or revoked token. Tokens are
  shown only once; the admin can rotate the token (the old one stops working
  immediately) and gives you the new one privately. Replace it in your MCP
  config and restart your agent app.
- `opencode mcp list` reports the server as failed — run the configured command
  by hand in a terminal where both variables are set, to see the real error:

  ```bat
  C:\Users\<you>\anthill-client\.venv\Scripts\python.exe C:\Users\<you>\anthill-client\server.py
  ```

- Connection errors behind a proxy or firewall — the client needs outbound HTTPS
  to `anthill.example.com:443`. Test with `curl https://anthill.example.com/health`
  (Windows 10/11 ships `curl.exe`); if that fails, fix the network path first.
