# Ticket Genie mute website

A small static site where invited recipients sign in with an email magic link, see their muted shows grouped by ticket site, and unmute them. It follows the v1 contract in [PLAN.md](../PLAN.md#website-and-auth): `list_my_mutes()` and `unmute_my_show(p_site, p_show_id)`.

Built with Vite, vanilla JavaScript and `@supabase/supabase-js`. Use Node 24.15 or a later Node 24 release.

## Local development with synthetic data

```sh
cd web
npm install
npm run dev:mock      # http://localhost:5173, no network calls, no email sent
npm test              # unit and flow tests (Vitest + jsdom)
```

Mock mode (`.env.mock`) swaps in `src/mock-client.js`. After requesting a link, the "Check your email" screen shows **Open synthetic magic link** and **Open expired link**. Pick a scenario with `?scenario=`:

| Scenario | Behaviour |
| --- | --- |
| `default` | Four synthetic mutes on both sites, including the same show ID on each |
| `empty` | No mutes |
| `flaky` | The first list request fails and **Try again** recovers |
| `down` | The list request always fails |
| `denied` | Inactive or unmapped account (`42501`) |
| `unmute-error` | The first unmute fails with a row error |
| `expired-session` | The RPC rejects the JWT, so the page returns to sign-in |
| `slow` | 1.5 s responses to show the loading states |

Mock emails containing `uninvited` simulate an Auth rejection while showing the same confirmation as an invited address. Emails that contain `ratelimit` return a 429. The mock session lives in `sessionStorage`.

## Building against Supabase

Copy `.env.example` to `.env.local` (git-ignored) and set:

- `VITE_SUPABASE_URL` is the project URL.
- `VITE_SUPABASE_PUBLISHABLE_KEY` must be an `sb_publishable_...` key. Production builds reject other keys before bundling.
- `VITE_AUTH_REDIRECT_URL` is optional. It is the magic-link callback and defaults to the page's own URL. It must be in the project's Auth redirect allowlist.

```sh
npm run build         # outputs static files to web/dist/
npm run preview       # serve dist/ locally
```

`dist/` uses relative asset paths and can be hosted from any static host or sub-path. Live builds don't include the mock client. The project's Auth needs signups disabled, invited users only, the callback URL allowlisted, and SMTP configured.

## Behaviour notes

- Sign-in calls `signInWithOtp` with `shouldCreateUser: false`, so the page never creates accounts. The confirmation does not reveal invite status. The browser still makes a direct Supabase Auth request, whose response may distinguish unknown addresses.
- It uses the implicit flow, so a link requested on one device or browser still signs in when it's opened in another, such as from the iOS Mail app.
- Expired or already-used links (`error_code=otp_expired` in the callback) show a "send a new link" message. Auth parameters are removed from the address bar.
- RPC errors are mapped to states. `42501` shows the access-denied state. JWT errors sign out locally and return to sign-in. Anything else shows the unavailable state with **Try again**. A failed unmute shows a retryable error on that row.
- After a successful unmute the list is fetched again. Show names are rendered as text, and a missing name falls back to `Show ID <id>`.
