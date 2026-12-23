# Porabot - Ubuntu Server Deployment Guide

## Prerequisites

- Ubuntu 20.04/22.04 LTS server
- Docker and Docker Compose installed
- Git or project files transferred to server

---

## Step 1: Transfer Project to Server

```bash
# Option A: Clone from GitHub
git clone https://github.com/samoilovda/porabot.git /opt/porabot
cd /opt/porabot

# Option B: Copy existing project
rsync -avz --exclude='.env' . user@server:/opt/porabot/
```

---

## Step 2: Create Environment File

Create `/opt/porabot/.env` on the server:

```bash
nano /opt/porabot/.env
```

Add your configuration:

```bash
BOT_TOKEN=your_telegram_bot_token_here
ADMIN_ID=your_admin_user_id_here
ALLOWED_USERS=[admin_id]
TZ=Europe/Moscow  # or your server timezone
DATABASE_URL=sqlite+aiosqlite:////app/data/porabot.db
SCHEDULER_DB_URL=sqlite:////app/data/jobs.sqlite
```

**Important:** Replace `your_telegram_bot_token_here` and `your_admin_user_id_here` with actual values!

**Important:** `DATABASE_URL`/`SCHEDULER_DB_URL` use **four** slashes after the
scheme (`sqlite+aiosqlite:////app/...`), not three — the extra slash is what
makes the path absolute inside the container (`/app/data/...`), matching
where `docker-compose.yml`'s `./data:/app/data` volume is mounted. This is
also what `docker-compose.yml` itself sets via its own `environment:` block,
which overrides `.env` when you run through `docker compose up`. But if you
ever run the image directly (`docker run --env-file .env ...`, no compose)
instead, `.env` is all that's read — a three-slash relative path there would
put the database outside the mounted volume, invisible to
`docker compose up -d --build` and lost on the next container recreate.

**Optional:** starting lists for the owner's health diary (training program and
food buttons) are read from `health_defaults.json` next to the database
(`/app/data/health_defaults.json` in the container; override with
`HEALTH_DEFAULTS_FILE`). Format: `docs/health_defaults.example.json`. The file is
private: never commit it. It must be readable by the container user. Without it
the lists start empty and are filled in the chat.

---

## Step 3: Create Data Directory

```bash
mkdir -p /opt/porabot/data
chmod 755 /opt/porabot/data
```

---

## Step 4: Build and Run with Docker

```bash
cd /opt/porabot
docker compose up -d --build
```

---

## Step 5: Verify Deployment

```bash
# Check container status
docker ps

# View logs
docker logs porabot --tail=50

# Expected output should show:
# - Database initialized.
# - Scheduler started.
# - Starting polling...
```

---

## Step 6: Monitor the Bot

```bash
# Live logs
docker compose logs -f porabot

# Check resource usage
docker stats porabot
```

---

## Step 7: Restart Commands

```bash
# Graceful restart
docker compose restart porabot

# Stop and rebuild (after code changes)
docker compose down
docker compose up -d --build
```

---

## Troubleshooting

### If container keeps restarting:

```bash
# Check exit code
docker inspect porabot --format='{{.State.ExitCode}}'

# View full error logs
docker logs porabot 2>&1 | grep -i "error\|exception"
```

### Common Issues:

| Issue | Solution |
|-------|----------|
| `sqlite3 database is locked` | Check if another process holds the DB connection |
| `Unauthorized` errors | Verify BOT_TOKEN is valid and not banned |
| Memory issues | Increase server RAM or optimize bot usage |

---

## Optional: Systemd Service Wrapper

For production, create a systemd service for easier management:

```bash
sudo nano /etc/systemd/system/porabot.service
```

Add this content:

```ini
[Unit]
Description=Porabot Telegram Bot
After=network.target docker.service

[Service]
Type=simple
User=root
WorkingDirectory=/opt/porabot
Environment="PATH=/usr/local/bin:/usr/bin"
ExecStart=/usr/bin/docker compose -f /opt/porabot/docker-compose.yml up -d
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
```

Then:

```bash
sudo systemctl daemon-reload
sudo systemctl enable porabot
sudo systemctl start porabot
sudo systemctl status porabot
```

---

## Security Recommendations

1. **Never commit `.env` to Git** - Add it to `.gitignore`
2. **Use strong BOT_TOKEN** from @BotFather
3. **For a closed bot**, set `ALLOWED_USERS` to the trusted Telegram user
   IDs. In `bot/__main__.py`, import `WhitelistMiddleware` from
   `bot.middlewares.whitelist` and enable its commented registration before
   `DatabaseMiddleware`. Setting `ALLOWED_USERS` alone leaves Telegram bot
   access open. The middleware also allows `ADMIN_ID`.
4. **Regular backups** of `/opt/porabot/data/` directory (see below)
5. **Keep privacy mode ON** in @BotFather (`/setprivacy` → Enable, the
   default for a new bot). Porabot only works in private DMs — if
   someone adds it to a group, `PrivateChatOnlyMiddleware`
   (`bot/middlewares/private_chat_only.py`) refuses every update from
   that chat, but with privacy mode off the bot still RECEIVES (and has
   to reject) every single message in the group, not just ones
   mentioning/replying to it. Disabling privacy mode is only needed if
   you later add a feature that genuinely reads group messages.

---

## Backups

`data/` holds two SQLite databases with WAL mode enabled — a plain `cp`/`rsync`
of the live file can capture it mid-write and produce a torn, unrecoverable
copy. `scripts/backup.sh` uses SQLite's own online backup API instead
(`sqlite3 <file> ".backup <dest>"`), safe to run against a database the bot
is actively writing to:

```bash
cd /opt/porabot
./scripts/backup.sh              # data/ -> backups/, 7-day retention
./scripts/backup.sh data backups 30   # explicit paths + 30-day retention
```

Requires the `sqlite3` CLI on the host (`apt install sqlite3`). For daily
automated backups, add a cron entry:

```bash
0 3 * * * cd /opt/porabot && ./scripts/backup.sh >> /var/log/porabot-backup.log 2>&1
```

---

## Optional: .ics Feed and Mini App (Web Server)

The bot can also run a small HTTP server, alongside long polling, for two
optional features:

- the per-user `.ics` calendar feed
- the Telegram Mini App (progress heatmap / habit scores) and the owner's
  gym screen at `/miniapp/gym`

This is **off by default**. Opening an HTTP port is a deliberate choice, not
something that should happen automatically after an upgrade. To turn it on,
add to `/opt/porabot/.env`:

```bash
WEB_SERVER_ENABLED=true
PUBLIC_BASE_URL=https://porabot.example.com
MINI_APP_URL=https://porabot.example.com/miniapp   # only if you use the Mini App
# MINI_APP_OWNER_ONLY=true   # default: only ADMIN_ID sees the Mini App, the .ics feed and their API
```

`MINI_APP_OWNER_ONLY` (default `true`): the Mini App buttons and the `.ics`
feed button are shown to `ADMIN_ID` only, and the server answers the Mini
App API (403) and the feed (404) for nobody else. Set it to `false` to open
them to every user. The gym screen (`<MINI_APP_URL>/gym`, button "🏋️ Gym
screen" in the health diary) is the owner's either way. Its "Technique"
buttons open `https://fit.samoilov.icu/#<exercise>` in the external browser.

`WEB_SERVER_HOST` defaults to `127.0.0.1` — the process binds to localhost
only, on the assumption that something else (a reverse proxy) terminates TLS
and is the actual public listener. Do **not** set it to `0.0.0.0` unless you
understand the implications: it makes the bot listen on every network
interface, without TLS, and Telegram requires `https://` for `PUBLIC_BASE_URL`
and `MINI_APP_URL` anyway — an in-app WebView refuses to load `http://`.

The straightforward way to expose it publicly:

1. Put a reverse proxy (nginx, Caddy, Traefik) in front, terminating TLS,
   forwarding to `127.0.0.1:${WEB_SERVER_PORT}` (default `8080`).
2. Point `PUBLIC_BASE_URL` (and `MINI_APP_URL`, if used) at the proxy's
   public HTTPS URL.
3. If running via `docker compose` and the proxy runs on the same Docker
   network, add a `ports:` section to the `bot` service in
   `docker-compose.yml` (there is none by default, so the container's port
   is not published to the host) — or better, put the proxy on the same
   Docker network and skip publishing the port to the host entirely.
4. Set `TRUSTED_PROXY=true` only if clients can reach the backend solely
   through a proxy you control that overwrites `X-Forwarded-For` with the
   actual client IP. The rate limiter uses the last address in that
   header when proxy trust is enabled. Keep the default `false` in other
   deployments to use the TCP peer address.

Treat Mini App `X-Telegram-Init-Data` as a credential. Serve the API over
HTTPS and exclude this header from proxy and application logs and traces.
The current API accepts signed init data for up to 24 hours after its
Telegram auth timestamp, and the deployment has no setting to shorten
that lifetime or revoke individual values.

Configure the proxy to redact calendar feed URLs under `/ics/` in its
access logs or disable proxy access logging for that route. Each feed URL
contains the credential for its calendar.

If `WEB_SERVER_ENABLED` is unset or `false`, the `.ics` feed and Mini App
links are never generated and no HTTP socket is opened — this only affects
those two optional features, not core reminders/habits functionality.

---

## Health Monitoring

`docker-compose.yml` defines a `healthcheck` that fails if `bot/__main__.py`
hasn't updated its heartbeat file in the last 150 seconds — this catches a
polling loop that's hung (deadlocked, stuck on a call that never times out),
which `restart: always` alone can't: it only reacts to the process exiting,
and a hung-but-alive process never does. Check current health with:

```bash
docker inspect --format='{{.State.Health.Status}}' porabot
```

---

## Update Bot After Code Changes

The production server updates itself from `main`: see [`deploy/README.md`](deploy/README.md). On any other installation: `git pull origin main && docker compose up -d --build`.

---

## Logs Location

- Docker logs: `docker logs porabot`
- Database files: `/opt/porabot/data/`
- Audit log (if enabled): `/opt/porabot/audit_log.txt`

---

**Deployment complete! Your bot should now run stably on Ubuntu server.** 🚀
