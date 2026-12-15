# Working on Ticket Genie

- See [README.md](README.md) for the layout and test commands.
- Get the owner's approval before deploying, applying a production migration, or making destructive changes.
- Use synthetic fixtures and isolated test credentials. Keep logins, session cookies, ntfy topics, action tokens and provider keys out of Git, prompts and logs. Never run verification against live recipients.
- Scrapers may read listings and performance pages. Never call reserve or RSVP links. Keep the scrape safeguards, initial date baselines and Back cooldown unless the owner changes the requirements.
