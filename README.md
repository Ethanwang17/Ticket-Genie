# Ticket Genie

Ticket Genie watches the members-only House Seats and FillASeat sites for Las Vegas ticket listings. It alerts when a show first appears, returns, or adds performance dates. The bots only read listings and performance pages. They never reserve tickets.

## Current behavior

The Python bots poll every few minutes during the configured scrape window, 6 AM to 5 PM Pacific by default. Supabase stores show and performance history. The first date check for a show establishes a baseline. Ticket alerts currently go to a Discord channel, Discord DMs with a blacklist, and Pushover. Bot heartbeats are monitored separately.

## Planned notification redesign

The redesign makes ntfy the primary channel, adds permanent per-recipient show mutes, and provides an invite-only website to review and undo mutes. Pushover runs during the pilot, and the shared Discord channel remains a backup. See [PLAN.md](PLAN.md) for release scope, contracts, and rollout.

## Development

Use Python 3.11 and an isolated virtual environment.

```sh
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m unittest discover -v
```

`run_bots.py` is the runtime entry point. The [Dockerfile](Dockerfile) packages both bots. A live run requires membership credentials, Discord bot and channel settings, and a configured Supabase project. Configure secrets through the environment. Use isolated service credentials and test destinations when testing integrations. The existing migrations are in [migrations/](migrations/).

Read [AGENTS.md](AGENTS.md) for repository conventions and [CLAUDE.md](CLAUDE.md) for the frontend handoff.
