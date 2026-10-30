# Splitwise MCP

An MCP server for Splitwise that runs in one Docker container. It doesn't use
Splitwise API keys. The container runs Chromium with a small extension, you
sign in to Splitwise once in that browser, and the extension makes each API
call from a `secure.splitwise.com` tab using the browser's own session.

```
MCP client ──HTTP /mcp──▶ MCP server (Python, :8000)
                              │ WebSocket (127.0.0.1:8765, in-container)
                              ▼
                         Chromium + "Splitwise MCP Bridge" extension
                              │ fetch('/api/v3.0/…') inside a Splitwise tab
                              ▼                  (session cookie + CSRF token)
                         secure.splitwise.com
         You ──noVNC :6080──▶ Chromium's screen (to sign in)
```

The Splitwise web app talks to the same `/api/v3.0/` endpoints as the
official API. The extension calls them from inside the page, so requests look
like the web app's own. Writes send the page's `X-CSRF-Token`, and the
password and session cookie never leave the browser.

## Tools

| Read | Write |
| --- | --- |
| `bridge_status`: extension connected? signed in? | `create_expense`: equal split by default, or exact `shares` |
| `get_current_user` | `update_expense` |
| `list_groups`, `get_group` | `delete_expense` / `restore_expense` |
| `list_friends`, `get_balance_summary` | `record_payment` (settle up) |
| `list_expenses`, `get_expense` | `add_comment` / `delete_comment` |
| `list_comments`, `list_notifications` | `create_group`, `add_user_to_group`, `remove_user_from_group` |
| `list_categories`, `list_currencies` | `add_friend` |
| `api_get`: raw call to any `get_*` endpoint | |

Splits are calculated in cents. Leftover cents go to the first people in the
split, so the shares always add up to the cost.

## Deploy on TrueNAS SCALE

1. Push this repo to GitHub (`gwystylain/splitwise-mcp`). The workflow in
   `.github/workflows/build.yml` runs the tests and publishes
   `ghcr.io/gwystylain/splitwise-mcp:latest`.
2. Create the dataset directory, e.g. `/mnt/HDDs/Applications/splitwise-mcp/data`.
3. Apps → Discover Apps → Custom App → **Install via YAML**, paste
   `truenas.yaml`, and fill in the `REPLACE_ME_*` values.
4. Open `http://<truenas>:6080/`, enter the VNC password, and sign in to
   Splitwise in the Chromium window. Tick "remember me". The login is stored
   in `/data/chrome-profile`, so it survives restarts and image updates.
5. Check that it works: the `bridge_status` tool should report
   `extension_connected: true` and `logged_in: true`. You can also check
   `http://<truenas>:8770/health`.

If Splitwise ever signs the browser out, tools fail with a "not signed in"
message pointing at the noVNC page. Sign in again there.

## Connect a client

Claude Code:

```bash
claude mcp add --transport http splitwise http://<truenas>:8770/mcp --header "Authorization: Bearer <MCP_AUTH_TOKEN>"
```

Claude Desktop (`claude_desktop_config.json`), through `mcp-remote`:

```json
{
  "mcpServers": {
    "splitwise": {
      "command": "npx",
      "args": ["mcp-remote", "http://<truenas>:8770/mcp", "--allow-http",
               "--header", "Authorization: Bearer <MCP_AUTH_TOKEN>"]
    }
  }
}
```

## Run locally

```bash
docker compose up -d --build
```

The MCP endpoint is at `http://localhost:8770/mcp` and the browser view at
`http://localhost:6080/`. Put `MCP_AUTH_TOKEN` and `VNC_PASSWORD` in a `.env`
file next to `docker-compose.yml`.

Tests:

```bash
pip install -r requirements.txt pytest
```

```bash
pytest -q
```

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `MCP_AUTH_TOKEN` | empty (no auth) | Bearer token required on `/mcp` |
| `VNC_PASSWORD` | empty (no password) | noVNC password. x11vnc uses only the first 8 characters |
| `NOVNC_URL` | empty | Shown in "not signed in" errors |
| `MCP_PORT` | `8000` | MCP port inside the container |
| `BRIDGE_TIMEOUT` | `45` | Seconds to wait for the browser to answer a request |
| `LOG_LEVEL` | `INFO` | Server log level |

## Security notes

- Anyone who can reach port 8770 with the token, or port 6080 with the VNC
  password, can act as you on Splitwise. Keep both on your LAN or VPN.
- The extension's WebSocket listens on `127.0.0.1` inside the container only.
- Chromium runs with `--no-sandbox` as an unprivileged user (uid 568). This is
  the usual setup for Chromium in a container, and the browser only ever
  visits Splitwise.

## Layout

```
extension/         MV3 extension: WebSocket client + in-tab fetch
splitwise_mcp/     MCP server (bridge, client, split math, tools)
docker/            entrypoint, supervisord config, Chromium/VNC launchers
tests/             pytest suite (fake extension over the real bridge)
truenas.yaml       TrueNAS Custom App definition
```
