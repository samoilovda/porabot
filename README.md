# Porabot

A personal Telegram bot for scheduling reminders and tracking habits. The defining feature: create a task in one natural-language phrase in **Russian, English, Spanish, or Portuguese** — no wizard, no menu, just send the text and the bot works out when you mean.

<img src="docs/demo.gif" width="440" alt="A chat with the bot: tasks created from single phrases in English and Russian, then a reminder arrives and is marked done">

*The replies are the bot's own, recorded by [`scripts/demo`](scripts/demo) with a stand-in for the Telegram server; the chat window is drawn for the README, and the waiting is cut out.*

Also available in: [Русский](README.ru.md) · [Español](README.es.md)

---

## Features

### Natural-language task creation

Type a phrase; the bot parses time and extracts the task description:

| Input | Result |
|---|---|
| `вечером принять лекарство` | reminder at 19:00 today — "принять лекарство" |
| `завтра в 10 утра позвонить маме` | tomorrow 10:00 — "позвонить маме" |
| `in 15 minutes check the oven` | 15 minutes from now — "check the oven" |
| `mañana a las 9 tomar vitaminas` | tomorrow 09:00 — "tomar vitaminas" |
| `каждый день в 9 тренировка` | daily recurring at 09:00 — "тренировка" |
| `встреча 12.11 в 14:30` | 12 November 14:30 — "встреча" (DD.MM; DD/MM unless the interface is English) |
| `каждый понедельник в 9 планёрка` | weekly on Mondays at 09:00 — "планёрка" |
| `оплатить интернет 5 числа каждого месяца` | monthly on the 5th (asks for the time) — "оплатить интернет" |
| `каждые 2 дня поливать цветы` | every 2 days (asks for the time) — "поливать цветы" |

Recognized repeats: every day / morning / evening, weekdays, weekends, every week, named weekdays and lists of them ("по вторникам и четвергам", "every Tuesday and Thursday", "cada lunes", "toda segunda"), every N days/weeks/months, a day of every month. A repeat word the parser can't model ("каждый раз…") makes the bot ask for confirmation instead of silently saving a one-off. A date without a clock time asks for the hour.

### Reminders

- **One-time and recurring** — daily, weekly, or any `RRULE`-expressible pattern, plus **repeat after completion** (e.g. "every 14 days after completion" or toggled in the repeat builder) where the next occurrence is scheduled from the day you mark it done
- **Advance pre-reminders** — optional early ping before the due time (e.g. "15 min before", "за 30 мин", or via task settings: 5m / 15m / 30m / 1h / 1d); also exported as `VALARM` in the `.ics` feed
- **Media attachments & forwarding** — forward messages (with or without captions) or send a photo, document, video, or audio directly to attach it to the reminder and receive it back when the reminder fires
- **Focus timer (25 min)** — one-tap `🎯 Focus 25m` button on reminder notifications and task cards starts a persistent focus timer, pauses nagging while you work, and checks in when time is up (Done / +25m / +15m / Snooze)
- **Nagging mode** — follow-up every 5 minutes, capped at a per-task repeat limit (default 3)
- **Snooze** — 15/30 min, 1/2 hours, a day, morning/afternoon/evening/night, or a custom time; snoozing one occurrence of a recurring task keeps the series' own next occurrence and shows "snoozed until …" in the list (the confirmation also names the next scheduled repeat when it comes before the snoozed time; deleting, pausing, or changing the repeat rule drops the snooze; it survives a restart). The morning brief shows the snoozed time, and Done on the snoozed habit notification credits its original cycle. A postponed habit cycle and its next repeat can both send at the same time.
- **Reply from the notification** — Telegram doesn't let bots add buttons to the phone notification, so reply to a reminder with text instead (the notification's Reply field works): `+` / `done` / `готово` / `hecho` / `feito` marks it done, `+30` (or `15`, `1h`, `2h`, `snooze`) snoozes it. The reply applies to the quoted reminder, or, if nothing is quoted, to the last reminder sent within the past 3 hours; the bot answers with a short confirmation. Any other text still creates a task.
- **Nagging counter** — each follow-up says which one it is ("2 of 3")
- **Quiet hours** — configurable sleep window; regular reminders and the missed-task digest are deferred/suppressed, while daily briefs and habit reports still arrive on schedule but silently (no sound/vibration)
- **Missed-task recovery** — a once-a-day digest (default 10:00) of overdue tasks with "done all" or "snooze all" buttons that open a preview of exactly the tasks the digest listed (tasks closed or edited since are skipped and counted); after downtime, undelivered reminders are caught up automatically. "Today" shows overdue tasks from the last 7 days; older ones stay under Filter → Overdue and stop counting toward the active-task limit after 30 days

### Habits

- **Fixed-time mode** — habit fires at a specific clock time on its schedule (daily, or e.g. "каждый понедельник в 9" / weekdays / weekly); the streak follows the habit's own rule, so a Mon–Fri habit keeps its streak over the weekend, and a cycle stays completable until the next occurrence
- **Fluid mode** — habit is due any time within a local calendar day; streak is day-based; an hour planned for today is shown in the habit list and card ("today at 18:30"), otherwise "anytime today"
- **Presets** — common habit templates selectable at creation
- **Streaks** — `habit_streak_current` / `habit_streak_best` maintained per habit; fluid habits track `fluid_streak_current` / `fluid_streak_best` separately
- **Undo** — reverts the last completion and restores the streak to the value it had before (via `habit_undo_pending` flag)
- **"Not today"** — logs the cycle as `not_today` (distinct from an auto-detected `missed`); like a missed cycle, it resets the current streak
- **Habit sweeper** — background minutely job writes a `missed` event for every elapsed cycle of the habit's rule (within a 7-day window), whether or not a notification was ever sent — bot downtime or a blocked bot no longer collapses several missed days into one
- **Weekly and monthly reports** — aggregated done / not-today / missed rates per habit, sent at a user-configured weekday and time

### Task management

- **Tags and priority** — `#tag` and `!priority` inline in the task text, extracted automatically
- **Search and quick filters** — `/find <text>`, plus one-tap filters for today / this week / overdue / recurring / by tag
- **Data export** — one-tap JSON export of every task, habit, and habit event
- **Read-only calendar feed** — a personal, revocable `.ics` URL to subscribe to in Google/Apple Calendar
- **Mini App progress view** — a small Telegram Mini App showing habit scores and a completion heatmap; deliberate "not today" skips are counted and shown separately from missed cycles. Shown to `ADMIN_ID` only unless `MINI_APP_OWNER_ONLY=false`
- **Owner's health diary** — food, water, sleep, gym and activity logged by phrase, voice note or button (`bench 60 3x8`, `walk 40 min`, a spoken "had buckwheat for lunch" with ✅ Right / ✏️ Fix / ✖️ Cancel), with day and week summaries, a short weekly summary sent on Sunday evening (morning exercise, gym days, working weights before → after, sleep, water, food, empty days; also on the week screen), meal-plan product buttons, a one-tap morning exercise habit, body weight, and a gym walk-through of a training program (plan, last result, short input like `50 12 12 10`) whose lists are edited right in the chat, plus a gym screen in the Mini App (tabs of the program, big ± buttons for weight and reps, a 90-second rest timer with vibration, technique links) that writes the same records; exists only for `ADMIN_ID`, is parsed by local rules (voice is recognised by a speech-to-text service on the bot's own server, `STT_URL`; cloud hosts are refused), and is covered by the data export, "Clear all" and backups

### General

- **Four languages** — full i18n in Russian, English, Spanish, Portuguese (`bot/lexicon/ru.py`, `en.py`, `es.py`, `pt.py`); natural-language time parsing works in all four, even when a sentence mixes languages
- **Timezone-aware** — all times stored in UTC; displayed in user's local timezone; DST transitions handled correctly
- **Morning and evening briefs** — daily summary at configurable times, with shorter previews when needed to fit a Telegram message
- **Per-user settings** — timezone, language, quiet hours (with a separate weekend window and a habits-can-wake-me exception), nagging limit, reports schedule

---

## Engineering decisions worth noting

1. **Everything in UTC, converted on display.** `execution_time` is stored as naive UTC in SQLite. Conversion to local wall-clock time happens only when rendering messages. The scheduler's `reconcile_jobs_with_db` recomputes the next RRULE occurrence in the user's local timezone so a bot restart across a DST transition does not shift the clock time of daily reminders. DST correctness is covered by dedicated tests (`test_dst_recurring_reminder.py`, `test_reconcile_dst_next_occurrence.py`).

2. **Persistent APScheduler with startup reconciliation.** Jobs survive restarts via `SQLAlchemyJobStore`. On boot, `reconcile_jobs_with_db` scans every `pending` reminder: if its job is absent from the store (overdue after downtime) it schedules a catch-up job within 1 minute. `last_fired_at` prevents re-delivering notifications the user already received.

3. **Idempotent habit-event log.** `HabitEvent` has a `UNIQUE(reminder_id, cycle_key)` constraint. `cycle_key` is `due:<unix_ts>` for fixed habits and `day:<YYYY-MM-DD>` for fluid ones. `HabitEventDAO.record()` checks for an existing row first; on concurrent-tap races it uses `SAVEPOINT` (`begin_nested`) instead of a session-level `rollback()` — rolling back the whole session would have silently discarded all other pending changes in the same Unit of Work.

4. **`forbidden_strikes` against infinite retry.** Every `TelegramForbiddenError` (user blocked the bot) increments `forbidden_strikes`. Once it reaches `FORBIDDEN_STRIKES_LIMIT = 3`, the reminder is excluded from reconciliation and nagging stops — the bot does not hammer a delivery address that will never accept messages.

5. **Habit sweeper decoupled from notification delivery.** Missed cycles are detected by `habit_sweeper.py` from live DB state every minute, not by hooking into the moment the notification fires. Every elapsed occurrence of the habit's rule (within a 7-day window) is checked, so missed cycles are recorded even if the bot was down, the user had blocked it, or nagging was disabled. When a user unblocks the bot, their `forbidden_strikes` are reset and their reminders are rescheduled.

6. **DAO layer + composition root.** All DB access goes through typed DAO classes (`ReminderDAO`, `UserDAO`, `HabitEventDAO`). `bot/__main__.py` is the composition root: it wires infrastructure (DB engine, scheduler, bot, session factory) but contains zero business logic.

7. **NLP parser offloaded to thread pool.** Natasha's `DatesExtractor` is not reentrant; a module-level `threading.Lock` serialises all Natasha calls. The synchronous parse pipeline runs via `loop.run_in_executor` so the asyncio event loop is never blocked.

---

## Test coverage

A full regression suite (`python -m pytest -q`) runs on every push and PR; see `ci.yml`'s `test` job for the exact command. The count changes with every PR, so it isn't pinned here — run `python -m pytest --collect-only -q` for the current number.

Tests follow the regression style: each test was written to fail on the specific bug it guards, then the fix was applied. Test files live in `tests/`, mirroring the layout of `bot/`.

CI (`ci.yml`) runs the full suite on every push to `main` and gates deployment — the server (`deploy/`) only picks up a commit if the whole suite passed on it.

---

## UI development checks

The Mini App stays plain JavaScript/CSS and needs no build step. Frontend test tools are development dependencies:

```bash
npm ci
npm test
```

Use Node 22 or newer and an installed Chromium/Chrome browser. Tests find `/usr/bin/chromium` or `/usr/bin/google-chrome`; set `CHROMIUM_PATH` for another location. The tests use synthetic Telegram data and intercepted HTTP responses, including keyboard navigation, 320px layout, enlarged text, dark theme and API failures. They do not send Telegram messages. CI runs these alongside pytest.

The October UI/UX implementation and migration notes are recorded in [the completion report](docs/plans/2026-10-18-ui-ux-implementation.md). Stages A–D cover reliable editing, persistent list navigation, the Mini App and daily habits. Weekly targets and undated inbox items remain separate follow-up stages.

## Process artifacts

Formal self-audit rounds are part of this repository's history and are kept visible on purpose — they are evidence of the development process. Earlier rounds (`AUDIT.md`, `REWORK_PLAN.md`, `REWORK_PLAN_2.md`) were removed once fully applied; the two most recent are still present:

- [`REWORK_PLAN_5.md`](docs/audits/REWORK_PLAN_5.md) — full-codebase audit (composition root, scheduler, DAOs, handlers, webserver, parser, infra, tests), phases 1–4
- [`REWORK_PLAN_6.md`](docs/audits/REWORK_PLAN_6.md) — follow-up full-codebase audit, phases 1–3, 19 findings each fixed in its own commit with a regression test

---

## Setup and run

### Docker Compose (recommended)

```bash
cp .env.example .env
# fill in BOT_TOKEN and ADMIN_ID
docker compose up -d
```

SQLite databases are persisted in `./data/`.

### Local run

```bash
python3 -m venv .venv && source .venv/bin/activate

# natasha → yargy → pymorphy2 → docopt chain fails against setuptools ≥ 81
pip install "setuptools<81" wheel
pip install -r requirements.txt

python -m bot
```

For a fully reproducible install use the pinned lock file:

```bash
pip install "setuptools<81" wheel
pip install -r requirements.lock
```

If `docopt` still fails to build with `AttributeError: install_layout`, you are on the system Python of Debian/Ubuntu, which patches `distutils`. Use a compatible fork instead (Docker is not affected):

```bash
pip install "setuptools<81" wheel docopt-ng
grep -v '^docopt==' requirements.lock > /tmp/porabot-lock.txt
pip install --no-deps -r /tmp/porabot-lock.txt
```

### Environment variables

| Variable | Required | Description |
|---|---|---|
| `BOT_TOKEN` | ✅ | Telegram Bot API token |
| `ADMIN_ID` | ✅ | Your Telegram user ID |
| `ALLOWED_USERS` | — | JSON array of whitelisted user IDs |
| `TZ` | — | Default timezone (e.g. `Europe/Moscow`) |
| `DATABASE_URL` | — | SQLite URL; default `sqlite+aiosqlite:///porabot.db` |
| `SCHEDULER_DB_URL` | — | APScheduler jobstore URL; default `sqlite:///jobs.sqlite` |

---

## Known limitations

- **O(users) minutely jobs.** Four cron jobs (daily briefs, missed recovery, habit sweeper, habit reports) scan all users every minute. Intentional and acceptable for a personal bot; does not scale to thousands of users without additional indexing.
- **Timezone regions and fixed offsets have different behavior.** Choose an IANA region/city for automatic seasonal clock changes, or enter a fixed UTC offset such as `-3:30` or `+5:45`. The preview shows the current local time before applying it. Existing saved regions keep their behavior.
- **Whitelist is implemented but disabled by default.** `WhitelistMiddleware` exists in `bot/middlewares/whitelist.py`. Enable it in `bot/__main__.py` before deploying publicly.

---

## Origin

Built with AI-assisted development — the owner (a clinical psychologist) acts as operator and product designer; code is written in pair with AI agents under the owner's direction.

## License

[MIT](LICENSE)
