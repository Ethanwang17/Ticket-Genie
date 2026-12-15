# Ticket Genie

Ticket Genie watches the members-only House Seats and FillASeat sites for Las Vegas show tickets and sends an alert when a show is new, relisted, or adds dates. It only reads listing and performance pages. It never reserves tickets.

## Features

- Alerts over self-hosted [ntfy](https://ntfy.sh) or Pushover, with the show image, dates and a link, plus a shared Discord channel as a backup
- Per-person mutes: tap **Mute this show** on an ntfy alert, and review or undo mutes on a small invite-only website
- A delivery queue with independent retries for each destination
- Guards against false alerts from empty or partial scrapes, and backoff after rejected logins
- Heartbeat monitoring for each bot

## How it works

1. Two Python bots poll every few minutes during the scrape window (6 AM to 5 PM Pacific by default).
2. Supabase (PostgreSQL) stores show and performance history. A show's first date check is a silent baseline.
3. Each new event is queued once per destination. A worker delivers it and retries failures.
4. Mute buttons call a Supabase Edge Function with a signed, expiring token. The website signs in through OIDC.

| Path | Contents |
| --- | --- |
| `house_seats_bot.py`, `fill_a_seat_bot.py` | The two site scrapers (`run_bots.py` starts both) |
| `show_tracker.py`, `performances.py` | Event detection |
| `notifications.py`, `alerts.py` | Queue delivery and alert formatting |
| `migrations/` | Database schema |
| `supabase/functions/mute-show/` | Mute endpoint |
| `web/` | Mute website ([setup](web/README.md)) |

## Running it

The [Dockerfile](Dockerfile) packages both bots. You need your own memberships, Discord bot and channel settings, and a Supabase project with the migrations applied. All settings come from environment variables, including:

| Variable | Purpose |
| --- | --- |
| `SUPABASE_URL`, `SUPABASE_SERVICE_KEY` | Database |
| `ALERT_DELIVERY_MODE` | `queue` for ntfy and Pushover delivery; `legacy` is the older Discord DM path |
| `NOTIFICATION_MUTE_SECRET` | Signs mute buttons (32 bytes or more; same value on the Edge Function) |
| `SCRAPE_START_HOUR`, `SCRAPE_END_HOUR` | Scrape window in Pacific time |

## Development

Use Python 3.11 in a virtual environment.

```sh
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

| Suite | Run from the repo root |
| --- | --- |
| Python | `python -m unittest discover -v` |
| PostgreSQL migrations and queue | `PGBIN="$(pg_config --bindir)" bash tests/run_postgres_checks.sh` |
| Mute endpoint | `deno test --allow-env=NOTIFICATION_MUTE_SECRET,SUPABASE_URL,SUPABASE_SERVICE_ROLE_KEY supabase/functions/mute-show/` |
| Website (Node.js 24) | `cd web && npm ci && npm test` |
