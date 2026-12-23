# Inbox Manager

Multi-account IMAP → Telegram bot. Watches several personal mailboxes, forwards
each matching incoming mail to Telegram as a compact notice with a **Show email**
button (the full `.html` loads on demand), keeps a per-mailbox history, and
optionally cleans the mailbox. Everything is managed from an **inline-button
interface inside the bot**. Same code runs on Windows and Raspberry Pi / a VPS.

Telegram becomes your searchable archive — a small, private CRM for mail.

> **Multi-tenant.** Admins (from `config.json`) plus partners granted at runtime by approval; each partner has their own isolated mailboxes, filters and proxies, and admins get a **👑 Партнёры** panel. Mailboxes auto-spread across IPs under a per-IP cap (the free server IP fills first, proxies take the overflow, freed direct slots backfill), with a fast-retry-then-cooldown reconnect whose next attempt time shows in the bot. Unknown providers aren't a dead end: the bot asks for the IMAP server (`domain:host:port[:starttls]`) during add and, once a login succeeds, remembers it in a shared directory (admin-managed via **🗄 Серверы**; partners contribute but can't browse it). A practical cheat-sheet in Russian — access, proxies, servers, deploy, backups, diagnostics — lives in [`СПРАВКА.md`](СПРАВКА.md).

## What's inside

| File | Role |
|------|------|
| `main.py` | entrypoint — starts bot + mail worker + heartbeat |
| `src/config.py` | reads `config.json` |
| `src/crypto.py` | encrypts mailbox passwords at rest (Fernet) |
| `src/storage.py` | SQLite: accounts, filters, keywords, email history, archive, traffic, settings |
| `src/imap_client.py` | IMAP connect / IDLE / fetch / delete / baseline / proxy |
| `src/html_export.py` | saves an email as a standalone `.html` |
| `src/telegram_bot.py` | the bot: inline menus, wizards, filters, history, archive |
| `src/worker.py` | per-account IDLE loop, compact delivery, heartbeat/alerts/healthcheck |
| `gui.py` | optional local web GUI (Flask): add mailboxes / keywords / proxy, test connection |

## Setup

### Windows (easiest — batch files)

Double-click **`install.bat`** once. It finds Python, creates the `.venv`,
installs the dependencies, and makes `config.json` from the example. Then:

- **`start_bot.bat`** — run the Telegram bot + mail worker (this is the main thing)
- **`start_gui.bat`** — open the optional web GUI

### Manual (any OS)

```powershell
cd "D:\AI Gen\Inbox Manager"
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy config.example.json config.json
```

Then edit `config.json`:

- `telegram.bot_token` — from @BotFather
- `telegram.allowed_user_ids` — **your** Telegram numeric id(s). The bot ignores
  everyone else. Get yours from @userinfobot.
- `defaults.delete_mode` — `permanent` (default), `trash`, or `off`.
- `defaults.healthcheck_url` — optional healthchecks.io ping URL (see Monitoring).

Run:

```powershell
python main.py
```

On Raspberry Pi / a VPS it's the same, with `python3` and
`source .venv/bin/activate`. For 24/7 use a systemd service (see Deploy).

## Using the bot

Send **`/start`** (or any text) to open the main page. Everything is driven by
buttons; only you (the allowed user) can use it.

- **🏠 Main page** — mailbox counts (total / enabled / connected) + navigation.
- **➕ Add mailbox** — a wizard. Paste one `mail:pass`, many lines, or a `.txt`
  file. The password is normalised (anything after a space is dropped) and the
  message with passwords is deleted from the chat. Each mailbox's IMAP login is
  tested; only working ones are added. Then pick a filter and optional extra
  keywords. Host is auto-detected for t-online / web.de / gmx and others.
- **🧩 Filters** — named sets of senders you can reuse. Create, rename,
  add/remove senders, delete. Each mailbox gets **one filter + its own extra
  keywords**; matching is a case-insensitive substring of sender+subject over the
  union of both. No keywords at all = forward everything.
- **📬 Mailboxes** — per mailbox: its filter + extra words, how many emails were
  caught, and how long ago the last one arrived. Tap a mailbox for details:
  `login:password` (tap to copy), delete-mode toggle (permanent → trash → off),
  change filter, view emails, or move to archive.
- **📖 View emails** — list of caught emails (date · sender · subject, 10 per
  page). Tap one to get its `.html`; **All emails** sends them all as files.
- **🗄 Archive** — mailboxes you removed are kept **7 days** and can be restored
  (restoring resumes from now). Expired ones are purged automatically.

When a new mail is caught the bot sends a **compact notice** — mailbox / from /
subject with a **📖 Show email** button — instead of dumping the raw file. The
full HTML loads only when you tap the button.

### Fallback commands

The inline menu is the main way to use the bot, but these still work:

```
/add <email> <password> [host] [port]   add mailbox
/del <email>                             remove mailbox
/list                                    list mailboxes
/on <email>  /off <email>                enable / disable
/mode <email> <permanent|trash|off>      deletion after forwarding
/kw_add <email> <keyword>                add a sender/subject keyword
/kw_del <email> <keyword>                remove a keyword
/kw_list <email>                         show keywords
/status                                  connection state per mailbox
/traffic                                 traffic usage (estimate)
```

## Email history

Every caught email is stored (metadata + the `.html` on disk), capped at
**200 per mailbox** — older ones (and their files) are dropped automatically.
Storage is idempotent per message UID, so a retry never creates duplicates.

## Web GUI (optional)

```powershell
python gui.py
```

A small Flask server on `127.0.0.1:8765`, same database as the bot. Handy for
pasting many `mail:pass` lines, managing per-account keywords and proxies, and
**Проверить подключение** (IMAP login test). Filters, email history and the
archive live in the bot, not the GUI. Only your own machine can reach it.

## Security notes

- Passwords are stored encrypted with a key in `secret.key` (or the
  `INBOX_MANAGER_KEY` env var). `secret.key`, `config.json` and `data/` are
  git-ignored. Keep that key off shared backups.
- `permanent` deletion cannot be undone. The local `.html` copy (and Telegram)
  keep the content, but the mailbox copy is gone. Test with `trash` first if unsure.
- Free German providers often require IMAP to be enabled in the webmail settings
  first (web.de/gmx: "POP3/IMAP"; t-online: mail password). 2FA accounts need an
  app password.

## Proxy (optional)

Works with or without a proxy. Left disabled, all IMAP goes out directly. To
route IMAP through a **SOCKS5** proxy, set it in `config.json`:

```json
"proxy": { "enabled": true, "type": "socks5",
           "host": "1.2.3.4", "port": 1080, "user": "", "password": "" }
```

Or manage proxies in the web GUI (stored in the DB, overrides `config.json`):
paste `ip:port` or `ip:port:login:pass`, pick the active one, and check that the
proxy is reachable *and* that port 993 works through it. Use a **stable IP** (a
VPS, a VPN endpoint, or a sticky SOCKS5 session) — **not** a rotating residential
proxy: IDLE holds one long-lived TCP connection, and rotating IPs break it and
can get a mailbox locked. On a German VPS you don't need a proxy at all — the
VPS's own static IP is the exit.

## Reliability (IDLE, baseline, keepalive)

- **IDLE** (push): the server notifies instantly on new mail — reaction ~5–10 s
  with almost no idle traffic. `idle_timeout_seconds` (default 300) is how long one
  IDLE is held before renewing (which also detects a dead connection).
- **Baseline**: on first watch of a mailbox the current `UIDNEXT` is recorded;
  only mail newer than that is ever forwarded or deleted, so the existing archive
  is never touched. Restoring from archive resets the baseline (resume from now).
- **Keepalive**: TCP `SO_KEEPALIVE` is on.
- **No lost mail / no duplicates**: every cycle (and after any reconnect) fetches
  UNSEEN; deletion happens only after a successful send; history is idempotent per
  UID. A message that keeps failing to forward is skipped (logged), not looped.

## Monitoring (heartbeat, alerts, dead-man switch)

Three layers, tuned so a healthy system never pings your phone:

1. **Silent "alive" message** — one message per user, *edited* every
   `heartbeat_interval_seconds` (default 300) with `🟢 на связи: 2/2 · время`.
   Editing sends no notification. Pin it.
2. **Failure alerts** — a real message only when a mailbox stays down longer than
   `down_alert_seconds` (default 180), and a recovery message when it's back.
3. **External dead-man switch** — set `healthcheck_url` to a free
   [healthchecks.io](https://healthchecks.io) ping URL; the app pings it each
   cycle, and if the pings stop (server rebooted / process died) healthchecks.io
   alerts you. It also pings `<url>/fail` when mailboxes exist but none connects.

## Traffic stats

`/traffic` in the bot and the **Трафик** panel in the web GUI show bytes down/up
and message counts (today / total / per mailbox). Figures are an estimate from
message sizes; real traffic through a proxy is ~10–30% higher and a pay-per-GB
proxy counts both directions (≈ ×2).

## Deploy (24/7 on a VPS / Raspberry Pi)

Use a German VPS (Ubuntu 22.04 LTS, smallest tier is plenty) so the static German
IP is the IMAP exit (no proxy needed). Clone/copy the folder, make the venv,
fill `config.json`, and run under **systemd** so it restarts on boot and on crash.
Keep `secret.key` and `config.json` safe and off public repos.
