# Ticket Genie mute website

Invited recipients sign in with a Pocket ID passkey, see their muted shows grouped by ticket site, and unmute them. The site uses the existing Supabase `list_my_mutes()` and `unmute_my_show(p_site, p_show_id)` RPCs.

Use Node 24.15 or a later Node 24 release.

## Local development

```sh
cd web
npm ci
npm run dev:mock
npm test
```

Mock mode uses synthetic data and simulates the Pocket ID round trip in the browser. No external service is contacted. Use `?scenario=empty`, `flaky`, `down`, `denied`, `unmute-error`, `expired-session`, `slow`, `signin-error`, or `cancelled` to exercise alternate states.

## Configure the sign-in providers

1. Create a confidential Pocket ID client for Ticket Genie. Restrict it to a dedicated group and add only approved recipients.
2. In Supabase Auth Providers, add an OIDC provider named `custom:pocket-id` with the Pocket ID issuer `https://auth.ethanw.dev`. Request only the `openid` scope and enable **Allow users without email** for this provider. Enter the client ID and secret in Supabase and register the callback supplied by Supabase in Pocket ID. The Pocket ID callback is a Supabase URL, and Supabase then returns the browser to the website.
3. Set the Supabase Site URL and allowlist entry to `https://ticketgenie.ethanw.dev/`. Confirm that the intended Pocket ID account can complete first sign-in with the selected Supabase signup policy. If first-use provisioning requires enabling signups, disable email and other unused sign-in providers and rely on the Pocket ID client group to restrict enrollment.
4. After the approved user first signs in, link their Supabase Auth UUID to their active Ticket Genie recipient. The mute RPCs deny unmapped or inactive users. Check access with an allowed, a disallowed, and an unmapped account before cutover.

The app uses PKCE and exchanges the returned code in the same browser and origin that started sign-in. Pocket ID's client secret stays in Supabase. No SMTP is required for this flow.

## Build the static site

Copy `.env.example` to the ignored `.env.local` and replace the placeholders.

- `VITE_SUPABASE_URL` is the project's Auth and API URL.
- `VITE_SUPABASE_PUBLISHABLE_KEY` must begin with `sb_publishable_`. The build rejects other key types before bundling.
- `VITE_AUTH_REDIRECT_URL` defaults to `https://ticketgenie.ethanw.dev/`. For testing, set it to the exact same-origin callback served by the test site and add it to the test project's allowlist.

```sh
npm run build
npm run preview
```

Publish the static files in `web/dist/` only after approval. The production build omits mock client code. For local preview of a real-provider build, use a localhost callback override and the exact corresponding preview origin.
