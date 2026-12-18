# Catch The Train (@CatchTheTrainBot)

Telegram bot for drive + BART commuters. It tells you when to leave home (morning)
and the office (evening), and nudges you on your office days when it's time to go.

Trains come from BART's Legacy API. Drive and walk times are the minutes each user
enters during setup.

**There are two ways to use it:**

| | What you do | Who it's for |
|---|---|---|
| **[Use the hosted bot](#option-1-use-the-hosted-bot)** | Open [@CatchTheTrainBot](https://t.me/CatchTheTrainBot) in Telegram and send `/start`. Nothing to install. | Anyone who just wants the alerts |
| **[Host your own copy](#option-2-host-your-own-copy)** | Create your own bot with @BotFather and run this code on your machine or a server. | Developers, or if the hosted bot is full |

---

# Option 1: Use the hosted bot

Open **[t.me/CatchTheTrainBot](https://t.me/CatchTheTrainBot)** in Telegram and send `/start`.
That's it: no account, install or API key needed. Each user sets up their own commute
in chat and gets their own alerts.

## Setup
Send `/start`. The bot asks for:
1. Home station(s): where you drive and park, up to 3 (e.g. `Union City, Warm Springs`)
2. Office station
3. Drive time from home to each home station
4. Walk from parking to the platform, and from the platform to the office
5. Commute days (`tue`, `tue,thu`, `mon-fri`)
6. Morning and evening alert windows (e.g. `7:30-9:30`, `5-6:30`)

Stations can be given by code or name (`civic center`, `CIVC`). Typos and ambiguous
names get a "Did you mean…?" reply with one-tap buttons.

| Command | Meaning |
|---|---|
| `/tooffice` | Buttons: **Next available** / **Next 4 options** — when to leave home |
| `/tooffice 9:45` | Must reach office by 9:45 |
| `/tohome` | Buttons: **Next available** / **Next 4 options** — when to leave the office |
| `/tohome 6:15` | Leaving the office at 6:15 PM |
| `/park UCTY` | Set where the car is parked |
| `/alerts` | Alert status; `/alerts off` / `/alerts on` |
| `/settings` | Show your commute; tap a setting to change it |
| `/setup` | Go through all the questions again |
| `/cancel` | Stop the setup questions without saving |
| `/forget` | Delete your data |

## Time-to-leave alerts
On your commute days, the bot sends **⏰ Leave home in N min** about the alert
lead time (default 10 min) before each leave-by time in your window:

- **Morning**: leave-home times inside your morning window.
- **Evening**: leave-office times inside your evening window, routed to the
  station where your car is parked.

Each alert has **🚗 I'm leaving** and **🔕 Not today** buttons. Either one stops
that direction's alerts for the day. If you ignore an alert, you get another one
for the next train. "I'm leaving" in the morning also records which station the
car is at, so evening plans route you back to it. If a user blocks the bot, their
alerts are turned off.

## How the math works
- **To office**: leave home = train departure − parking-to-platform walk − buffer − drive time.
  Options from each home station are compared, and ones beaten by another that lets
  you leave later for the same or earlier arrival are dropped.
- **To home**: leave office = train departure − office-to-platform walk − buffer;
  home ETA = train arrival + walk to car + drive time.

---

# Option 2: Host your own copy

Skip this section if you're using the hosted bot. Hosting your own copy means running a
**separate bot** under your own Telegram token; it doesn't share users or data with
@CatchTheTrainBot. Your users talk to your bot, and everything above works the same.

## Run it on your machine
1. **Telegram**: message @BotFather → `/newbot` → copy the token.
2. **BART** (optional): register your own key at api.bart.gov (defaults to the public key).
3. `cp .env.example .env`, set `TELEGRAM_TOKEN`, then `make venv && make run`.

| Env var | Default | Meaning |
|---|---|---|
| `TELEGRAM_TOKEN` | required | Bot token from @BotFather |
| `BART_KEY` | BART's public key | BART API key |
| `DB_PATH` | `catchthetrain.db` | SQLite file with all users' data. BART's GTFS timetable is cached as `google_transit.zip` in the same directory |
| `MAX_USERS` | `50` | New sign-ups are refused beyond this many users |

Only run one copy per bot token: Telegram lets only one process poll at a time.
The bot keeps running only while your machine is on; to keep it up 24/7, deploy it to a server (below).

## Deploy to a server (Raspberry Pi / any Debian-style Linux)
`deploy/deploy.sh <host>` installs and runs the bot as a systemd service over ssh. `<host>` is
anything `ssh` accepts (an alias from `~/.ssh/config`, `user@hostname`, ...).

Requirements:
- On your machine: `ssh`, `rsync`, and a local `.env` with `TELEGRAM_TOKEN` set. `sqlite3` is needed only for `--seed-db`.
- On the server: systemd, Python 3.10+ with `venv`, `rsync`, and a login with passwordless `sudo`.

```bash
deploy/deploy.sh myserver              # rerunnable: code, venv, unit, restart
deploy/deploy.sh myserver --seed-db    # first deploy only: also copy your local catchthetrain.db
```
| Piece | Location on the server |
|---|---|
| Code + venv | `/opt/catchthetrain` (owner: `catchthetrain` system user, created by the script) |
| Secrets | `/etc/catchthetrain/env` (mode 600, root; created from your local `.env` once, never overwritten) |
| Database | `/var/lib/catchthetrain/catchthetrain.db` |
| Service | `catchthetrain.service`, enabled at boot, logs in the journal |

Day-to-day:
```bash
ssh myserver journalctl -u catchthetrain -f      # logs
ssh myserver sudo systemctl restart catchthetrain
ssh myserver sudo systemctl stop catchthetrain   # stop (do this before running the bot anywhere else)
```

### Shipping a code change
From the repo root:
```bash
make test && deploy/deploy.sh myserver
```
Tests run first; the deploy is skipped if any fail. It syncs the code, reinstalls into the venv,
restarts the service and prints `active` / `enabled`. Secrets and the database are left alone.

Then check the server and try it in Telegram (tests don't cover Telegram or BART):
```bash
ssh myserver journalctl -u catchthetrain -n 30 --no-pager   # startup errors
ssh myserver journalctl -u catchthetrain -f                 # follow live while testing
```
- Don't `make run` locally while the server's copy is running (two pollers on one token give `409 Conflict`).
  To test locally, `ssh myserver sudo systemctl stop catchthetrain` first, then redeploy afterwards.
- New or changed env var: edit `/etc/catchthetrain/env` on the server (`ssh myserver sudo nano /etc/catchthetrain/env`),
  then `ssh myserver sudo systemctl restart catchthetrain`. The deploy script never rewrites that file.

Back up `catchthetrain.db` to keep users' settings.

### Optional: log BART's live feed during the evening rush
To measure how far live predictions drift from the timetable, a separate logger saves BART's
GTFS-Realtime TripUpdates feed (`https://api.bart.gov/gtfsrt/tripupdate.aspx`, no key) once a minute,
17:00–19:59 Pacific, Mon–Fri. It's a systemd timer plus a oneshot service, running as `catchthetrain`
and independent of the bot.
```bash
deploy/deploy.sh bravo --feedlog                          # install + enable the timer (rerunnable)
ssh bravo systemctl list-timers catchthetrain-feedlog.timer
ssh bravo journalctl -u catchthetrain-feedlog --since today
```
Once enabled, plain `deploy/deploy.sh bravo` runs keep the timer's unit files up to date.
To stop logging: `ssh bravo sudo systemctl disable --now catchthetrain-feedlog.timer`.

- Snapshots are raw protobuf: `/var/lib/catchthetrain/feedlog/YYYY-MM-DD/HHMMSS.pb` (Pacific time, ~20 KB each,
  ~3.5 MB per day). Each run deletes day folders older than 30 days.
- Settings, in `deploy/catchthetrain-feedlog.service` / `.timer`: `FEEDLOG_DIR`, `FEEDLOG_KEEP_DAYS`, and
  `FEEDLOG_DAYS` (weekdays, Monday = 0, default `0-4`). Change commute days in both `FEEDLOG_DAYS` and the timer's `OnCalendar`.
  The timer's schedule ends in `America/Los_Angeles`, so it works whatever the server's time zone is.
  `--only-in-window` makes the service skip runs outside the window anyway.
- Network errors are logged as warnings. That minute is skipped and the run exits 0.
- Manual one-off: `python -m catchthetrain.feedlog --dir ./feedlog`.

Analyse a day (predicted − scheduled minutes per train, for eastbound Civic Center departures and Union City
arrivals from Bay Fair). Decoding needs the optional extra:
```bash
rsync -a bravo:/var/lib/catchthetrain/feedlog/ ./feedlog/     # the folder is readable by root/catchthetrain only; use sudo rsync if needed
pip install -e '.[feedlog]'
python -m catchthetrain.feedanalyze feedlog/2026-12-18                      # fetches BART's current static GTFS
python -m catchthetrain.feedanalyze feedlog/2026-12-18 --gtfs google_transit.zip
```
Use the static GTFS that was current on the logged day. BART republishes it when schedules change.

## How it works
```
 Telegram  ◄── long polling (outbound HTTPS only) ──  bot process (Raspberry Pi / VM)
                                                        ├─ handlers: commands, buttons, setup wizard
                                                        ├─ alert job: every minute, per user
                                                        ├─ planner  ──► BART schedule API + GTFS / GTFS-Realtime
                                                        └─ SQLite: one row per user (settings + today's state)
```
- **Polling, not webhooks**: the bot asks Telegram for new messages, so it needs no
  public IP, open port or TLS certificate.
- **Per-user settings** (`Profile`): home stations with a drive time for each, office
  station, walks, buffer, commute days, and morning/evening alert windows. Collected
  by a chat wizard and stored as JSON in SQLite.
- **Alerts cost nothing outside their windows**: the alert job runs every minute, but
  only users on a commute day and inside an alert window get a BART lookup. A user
  stops being checked for the rest of that window once they tap **I'm leaving** or
  **Not today**.
- **Live predictions**: itineraries come from BART's Legacy `sched.aspx` timetable. For
  trains in the next ~90 min, each leg is matched to its trip in BART's static GTFS and
  its times replaced with the predicted timestamps from BART's GTFS-Realtime feed (the
  same predictions bart.gov shows). Cancelled trains and transfers that no longer
  connect are dropped; late trains are still offered after their timetable time. The
  feed is cached for 20 s and shared by all users; if it or the timetable is
  unavailable, plans use the timetable. See `docs/bart-api-investigation.md`.

## Layout
```
catchthetrain/
  __main__.py   entry point: wires everything together
  config.py     bot-wide env config (token, BART key, DB path, user cap)
  profile.py    a user's commute settings + answer parsers
  settings.py   setup wizard questions and the /settings summary
  stations.py   BART station catalog, lookup by code or name
  bart.py       BART Legacy API client: schedule itineraries (with legs) + live departures
  gtfs.py       BART static GTFS timetable: trip matching, one-transfer search, daily refresh
  realtime.py   GTFS-Realtime TripUpdates client with a short shared cache
  predict.py    lays predictions over planned trips (cancellations, missed transfers, eBART)
  planner.py    leave-by calculations for both directions
  alerts.py     which alert windows are open, and when an alert is due
  state.py      SQLite store: profiles, car location, today's alert progress
  bot.py        commands, buttons, wizard, alert job, message formatting
  feedlog.py    standalone GTFS-Realtime snapshot logger (systemd timer)
  feedanalyze.py  per-train predicted-vs-timetable report from logged snapshots
tests/
deploy/         deploy script, systemd units (bot, feed logger timer)
```
