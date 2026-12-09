# Working on Ticket Genie

Read [PLAN.md](PLAN.md) before changing notification behavior. It records the approved product decisions, interface contracts, work ownership, and release checks.

- Codex leads engineering and owns integration. Assign each writing agent its own Orca Git worktree and record which paths it owns. Use one writer per worktree. Reviewers can work from a pinned diff or commit without write access.
- Get the owner's approval before launching or waking another agent or specialist bot, deploying, applying a production migration, or making destructive changes. Report changes and verification to the engineering lead for integration.
- Use synthetic fixtures and isolated test credentials. Keep membership logins, session cookies, ntfy topics, action tokens, and provider keys out of Git, prompts, and logs. The Home Stack vault holds private operational context. Use environment variables for runtime secrets.
- Scrapers may read listings and performance pages. Never call reserve or RSVP links. Preserve the 6 AM to 5 PM Pacific default window, scrape safeguards, initial date baselines, and Back cooldown unless the owner changes the requirements.

The two site entry points are `house_seats_bot.py` and `fill_a_seat_bot.py`. `show_tracker.py` and `performances.py` detect events. `alerts.py` and `bot_common.py` handle existing delivery and Discord behavior. `supabase_client.py` and `migrations/` own persistence. `run_bots.py` starts both bots. The planned website lives under `web/`.

Use Python 3.11 and run `python -m unittest discover -v` from the repository root after installing `requirements.txt`. Use a local or isolated test database for migration, concurrency, and row-level security checks. Never run verification against live recipients.
