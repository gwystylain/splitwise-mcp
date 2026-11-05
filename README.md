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

To make an expense repeat, pass `repeat_interval` (`weekly`, `fortnightly`,
`monthly` or `yearly`) to `create_expense` or `update_expense`. Splitwise keeps
the schedule on its own side, so nothing here needs to be running when a copy
is due. Set `repeat_interval` to `never` to stop it.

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

## Remote access (claude.ai on web, desktop and mobile)

claude.ai reaches MCP servers from Anthropic's cloud, so the server needs a
public HTTPS address, and it signs in with OAuth instead of a fixed token.
Setting `PUBLIC_URL` turns on a built-in OAuth server whose only sign-in is
a page asking for `MCP_LOGIN_PASSWORD`. `MCP_AUTH_TOKEN` keeps working for
LAN clients.

1. Add a reverse proxy host for port 8770 only. Never proxy port 6080
   (noVNC). With Nginx Proxy Manager:
   - **Details:** domain `splitwise.example.com`, scheme `http`, forward
     host `<truenas IP>`, port `8770`. Turn on Block Common Exploits. Leave
     Cache Assets off.
   - **SSL:** Let's Encrypt certificate, Force SSL, HTTP/2, HSTS.
   - **Advanced:** paste the block below. It keeps the long-lived MCP
     response streams from being buffered or cut off.
     ```nginx
     proxy_buffering off;
     proxy_cache off;
     proxy_read_timeout 1h;
     proxy_send_timeout 1h;
     ```
2. Set `PUBLIC_URL=https://splitwise.example.com` (no trailing slash) and a
   long `MCP_LOGIN_PASSWORD` on the app, and restart it.
3. Check `https://splitwise.example.com/.well-known/oauth-authorization-server`
   returns JSON.
4. In claude.ai: Settings → Connectors → Add custom connector → URL
   `https://splitwise.example.com/mcp`. Leave the OAuth client ID and secret
   empty. Click Connect, enter the password on the sign-in page, and the
   connector is ready in every Claude app on your account.

Signed-in apps stay connected across restarts. Their registrations and token
hashes are kept in `/data/oauth.json`. To sign every app out, stop the app,
delete that file, and start it again.

## Auto-record Interac e-Transfers

When an Interac e-Transfer is auto-deposited into your account, the server
can record it in Splitwise as a payment to you, unless the sender already
recorded it.

Every 5 minutes it reads your Gmail over IMAP and looks for emails like
"You've received $363.88 from Jane Marie Doe and it has been
automatically deposited". It opens the mailbox read-only, so nothing is
marked read or moved. Each email waits `ETRANSFER_DELAY_MINUTES` (default
30) so the sender has time to record the payment first. Then:

1. **Check it's really from Interac.** The email must come from
   `notify@payments.interac.ca` and pass Gmail's DMARC check. A spoofed
   "you've received" email could otherwise wipe someone's debt.
2. **Match the sender to a friend.** Every word of the friend's Splitwise
   name must appear in the sender's name, so "Jane Doe" matches "Jane
   Marie Doe". If no friend or more than one friend matches, the email
   is skipped. For names that don't match, set `ETRANSFER_ALIASES`, e.g.
   `{"J Doe": 1234567}`.
3. **Skip it if already recorded.** If that friend has a payment to you for
   the same amount dated within the 3 days before the email, nothing
   changes.
4. **Otherwise record the payment.** It goes in the group whose balance it
   settles exactly, or else the only group they owe you in, or else no
   group. Set `ETRANSFER_GROUP_ID` to always use one group; then only that
   group's members can match.

It only acts on emails that arrive after the first time it runs, so turning
it on doesn't sweep up past transfers. Set `ETRANSFER_LOOKBACK_DAYS` before
the first run to include some. Ask Claude to run the `recent_etransfers`
tool to see what it recorded, skipped and why. Processed emails are
remembered in `/data/etransfers.json`.

Setup (Gmail):

1. Turn on 2-Step Verification for your Google account, then create an app
   password at https://myaccount.google.com/apppasswords.
2. Set `ETRANSFER_IMAP_USER` (your Gmail address) and
   `ETRANSFER_IMAP_PASSWORD` (the app password) on the app, then restart.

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
| `PUBLIC_URL` | empty (LAN only) | Public HTTPS address; turns on OAuth sign-in |
| `MCP_LOGIN_PASSWORD` | empty | Sign-in page password. Required when `PUBLIC_URL` is set |
| `ETRANSFER_IMAP_USER` / `ETRANSFER_IMAP_PASSWORD` | empty (off) | Mailbox to watch for Interac auto-deposits; a Gmail app password |
| `ETRANSFER_DELAY_MINUTES` | `30` | Wait before recording, so the sender can record it first |
| `ETRANSFER_POLL_MINUTES` | `5` | How often to check mail |
| `ETRANSFER_ALIASES` | empty | JSON map from sender name to Splitwise user ID |
| `ETRANSFER_GROUP_ID` | empty (pick per transfer) | Record every payment in this group; only its members can match |
| `ETRANSFER_LOOKBACK_DAYS` | `0` | On the first run, also act on emails from this many days back |
| `ETRANSFER_IMAP_HOST` / `ETRANSFER_IMAP_FOLDER` | `imap.gmail.com` / `[Gmail]/All Mail` | For other mail providers |
| `VNC_PASSWORD` | empty (no password) | noVNC password. x11vnc uses only the first 8 characters |
| `NOVNC_URL` | empty | Shown in "not signed in" errors |
| `MCP_PORT` | `8000` | MCP port inside the container |
| `BRIDGE_TIMEOUT` | `45` | Seconds to wait for the browser to answer a request |
| `LOG_LEVEL` | `INFO` | Server log level |

## Security notes

- Anyone who can reach port 8770 with the token, or port 6080 with the VNC
  password, can act as you on Splitwise. Only expose port 8770, and only
  through HTTPS with `PUBLIC_URL` and a strong `MCP_LOGIN_PASSWORD` set.
- The sign-in page locks out an IP after 5 wrong passwords, and all
  sign-ins after 20, for 15 minutes.
- OAuth access tokens last 24 hours and refresh tokens 180 days. Refresh
  tokens rotate each time they're used.
- The extension's WebSocket listens on `127.0.0.1` inside the container only.
- Chromium runs with `--no-sandbox` as an unprivileged user (uid 568). This is
  the usual setup for Chromium in a container, and the browser only ever
  visits Splitwise.

## Layout

```
extension/         MV3 extension: WebSocket client + in-tab fetch
splitwise_mcp/     MCP server (bridge, client, split math, tools, OAuth sign-in,
                   e-Transfer watcher)
docker/            entrypoint, supervisord config, Chromium/VNC launchers
tests/             pytest suite (fake extension over the real bridge)
truenas.yaml       TrueNAS Custom App definition
```
