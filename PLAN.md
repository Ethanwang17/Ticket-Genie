# Notification redesign

## Release scope

The owner tests first using a dedicated test recipient. Dad is the only recipient in the subsequent live pilot. The operator manages invites and delivery destinations for later recipients. New recipients get events detected after activation, including future changes to known listings. Dad starts with an empty mute list.

Public ntfy is the primary channel for the pilot. Send one actionable notification per show alert and group newly found dates for one show within a detection batch. Include the ticket site, reason, title, date labels when available, listing link, and optional image. Pace large batches. Pushover runs in parallel during the pilot and is disabled for ticket alerts once ntfy proves reliable.

The shared Discord channel remains an independent backup. Queue mode sends one Discord post per event, with independent retry tracking. Retire show-alert DMs, blacklist commands, and button handling for both bots. Skip blacklist import and keep legacy tables through the rollback window. Uptime Kuma monitoring is independent of the ticket alert cutover.

The launch default is both sites and all three alert types (New, Back, New dates). A mute applies to all types and personal delivery channels for a show on one site until undone. Launch the invite-only website for listing and undoing mutes. Defer additional settings, keyword mutes, alert history, and a listing browser. Keep existing scrape hours, detection rules, and date baselines.

## Work and ownership

| Phase | Owner | Dependency and completion |
| --- | --- | --- |
| 1. Documentation and contracts | Codex | Commit the shared baseline in the integration worktree. |
| 2. Backend | Codex | Add schema and transactional enqueue, wire both trackers, implement the delivery worker and providers, implement the mute endpoint and Auth access, and retire the Discord blacklist flow. Verify against isolated services. |
| 3. Website | Claude Code if approved | Branch from the phase 1 baseline in a separate Orca worktree. Work under `web/` against mocks while phase 2 proceeds. Connect to isolated Supabase after Auth and the mute interface are available. |
| 4. Integration and review | Codex | Review and integrate the website, then run the release checks. Request a focused Security Engineer review if approved. Bring in another reviewer or QA specialist only for a distinct need. |
| 5. Pilot and rollout | Codex | Present the release commit, migration order, validation and rollback steps for approval. Seek separate approval for the later self-hosted cutover. |

Codex owns the integration worktree, database, bot code, backend tests, and shared docs. The frontend writer owns only their own worktree. Pin review requests to a commit. Use an isolated checkout if a reviewer needs to write. Share the base commit, allowed paths, contract, and acceptance criteria with any approved agent. Codex verifies the result before integrating it.

## Detection and queue contract

- An event has an immutable occurrence ID, ticket site (`houseseats` or `fillaseat`), string show ID, reason (`new`, `back`, or `dates`), UTC detection time, title, listing URL, optional image URL, and date labels. Date events also hold the exact performance IDs assigned to the batch. The same detection keeps its identity through retries. A later return gets a new occurrence ID.
- An atomic Supabase operation persists the event and destination jobs before acknowledging the corresponding source pending state. Use the occurrence ID for idempotency and protect against overlapping bot containers acknowledging or enqueueing the same source work. Preserve the current Back cooldown and initial date baselines. The current tracker infers the reason from `last_alerted_at`, so persist the reason explicitly and distinguish queueing from provider acceptance.
- Store destinations and credentials server-side. Create at most one job per event and destination. Resolve eligible recipients at event detection time using the activation cutoff. Immediately before sending or retrying, check recipient and destination activity and whether the show is muted. Shared Discord is a separate destination and ignores personal mutes.
- Delivery jobs move through pending, claimed, and terminal states. Claim atomically with an expiring lease and fence updates by claim ownership. Retry transient failures with bounded backoff and honor provider retry guidance. Stop retrying expired alerts or permanent errors and surface persistent failures to the operator. Provider acceptance completes only its own job. An ambiguous timeout after provider acceptance can still cause a duplicate.

## Mute action

The ntfy HTTP action sends an HTTPS `POST` to the `mute-show` Supabase Edge Function with a JSON body containing `token`. The signed token carries an action scope, recipient, site, show ID, expiry, and unique action ID. Validate signature, claims, expiry, and active recipient before writing. The token is the only authorization for this endpoint and carries no browser session or provider credentials.

In one transaction consume the action ID and upsert the mute under the unique recipient/site/show key. A repeat of a successfully used action returns success without changing state, including after an unmute. An invalid or expired action cannot mutate state. Use a successful 2xx response for accepted actions and non-2xx for rejected or failed requests. Keep tokens in request bodies and out of logs. Rotate a leaked public topic and revoke its outstanding actions.

## Website and Auth

The following is the v1 frontend wire contract. Codex owns the Supabase implementation and grants. The browser uses the publishable key and the user's session. No service credentials are exposed. A dedicated Pocket ID client group gates sign-in. The operator links each approved user's Supabase Auth UUID to an active recipient. Use the same-origin website callback on the Supabase redirect allowlist.

| Use | Browser operation | Result |
| --- | --- | --- |
| Sign in | Supabase OAuth via `custom:pocket-id`, with PKCE | The website exchanges the return code for a session and cleans callback parameters. A failed or cancelled sign-in can be retried. |
| List mutes | Authenticated Supabase RPC `list_my_mutes()` | Array of rows with `site`, `show_id` (string), `show_name` (string or null), and `muted_at` (UTC timestamp). Show the ID if a display name is unavailable. |
| Unmute | Authenticated Supabase RPC `unmute_my_show(p_site, p_show_id)` | Success for removal or an already absent mute. Refresh the list after success. Suppressed alerts are not replayed. |

The database resolves recipient ownership from the authenticated user and enforces it with row-level security. RPCs take no recipient ID. Access for inactive or unmapped accounts is denied. Keep provider data, event delivery state, and unrelated scraper tables out of browser grants. The page handles loading, empty list, request errors, and sign-out. The website and the notification button write to the same mute store.

## Verification and cutover

- Verify both sites, all reasons, same show ID across sites, per-recipient and per-channel isolation, later activation with no backlog, and differing outcomes across providers. Exercise queue replay, overlapping workers, partial failures, lease recovery, performance batches, and retry counts.
- Verify rejected and expired tokens, duplicate taps, replay after unmute, and account isolation with two synthetic recipients. Verify Pocket ID sign-in, browser callback, and denied access in isolated Supabase and on Safari. On Dad's iPhone, verify locked-screen delivery over cellular, title and image, listing tap, mute button, unmute, and independent Discord backup.
- Before production, record the release commit and activation cutoff. Apply the additive migration first. Drain legacy pending items and switch routing with one active delivery path. On rollback, stop the new worker and reconcile outstanding jobs against legacy pending state before restoring the previous path. Keep legacy tables so rollback does not require dropping data.
- Pilot with Pushover running in parallel. Use one week as a starting checkpoint and extend if the live sample is too sparse. Review accepted and failed deliveries and real phone behavior with Dad before disabling ticket Pushover.
- After the workflow is finalized, switch the destination to authenticated self-hosted ntfy over HTTPS with per-recipient topic access and the iOS upstream relay. Check delivery on cellular before retiring the public topic. Recipient identity, mutes, and website access carry forward.

## Backend setup for the pilot candidate

Apply `migrations/003_notifications.sql` to the isolated Supabase database after the existing migrations. Configure the dedicated Pocket ID client and the Supabase custom OIDC provider separately when approved. Deploy the `mute-show` Edge Function with gateway JWT verification disabled for that function only. It authenticates its signed action token. Set the same random `NOTIFICATION_MUTE_SECRET` (at least 32 bytes) on the function and Python deployment. Use the automatically supplied function service role key server-side.

Provision the Auth account and a linked `notification_recipients` row. Configure an ntfy destination with `{"topic":"<random topic>"}` and a Pushover destination with `{"user_key":"<recipient key>"}`. Use the existing site-specific Pushover app token environment variables. For self-hosting, the ntfy destination also accepts `base_url` and `access_token`. Configuration values stay in server-only storage. Keep the recipient inactive until setup is complete and set `activated_at` when enabling them. The migration creates the shared Discord destination using the bots' existing channel configuration. Increment `mute_version` when replacing a leaked topic to invalidate old action tokens.

`ALERT_DELIVERY_MODE=queue` enables the new routing and delivery worker. The default `legacy` keeps the current routing available for cutover and rollback. Never run legacy and queue routing together. Queue jobs expire six hours after detection and have a maximum of eight provider attempts. Inspect `notification_deliveries` for failed, pending, or expired jobs. The disposable database integration checks are in `tests/notifications.sql`.

## Phase 5 pilot runbook

**Status: prepared for review.** The backend at `c40bc69a65317561743a2b070246642f6f43a7d8` passed isolated end-to-end checks with simulated delivery providers. The website now uses Pocket ID. Hosted Pocket ID sign-in and the Supabase PKCE exchange passed on December 10, 2026 using a local test runner while the website remained undeployed. Pin the integration revision before release. GitHub `main` and the current production deployment point to `d2f32e68d2d43ba58292703d7626ea8f407960c1`. See the verified production baseline below for the exact rollback image. Build the bot, function, and website from the pinned candidate so all three use the same contract.

### Production baseline verified December 9, 2026

- Coolify runs one `ticket-genie` container in legacy mode, built from `main` with the repository Dockerfile. The running image matches the last successful Coolify deployment. Its local tag is `m0ss48go4k0o8kccwgs0gswo:d2f32e68d2d43ba58292703d7626ea8f407960c1` and its Docker image ID is `sha256:74948df15f54528c7dd3cedb3a2875f5df1a16d64e5ebe41328897bfff64cd5c`. No registry copy was configured. Preserve or export this image before cutover and verify it is still present before starting queue mode. Restore legacy runtime settings with the image. [Coolify rollbacks](https://coolify.io/docs/applications/deployments/rollbacks)
- **Coolify currently has auto-deploy enabled** for the production app, despite the older vault note. It tracks `main` at `HEAD`. Keep auto-deploy enabled for normal releases. Pause it temporarily during the pilot cutover using the sequence below.
- The runtime had zero restarts since the current container started. Both bots logged recent completed cycles, and their Discord, Pushover, Supabase, and heartbeat variables are set. The scrape window is 6 AM–5 PM Pacific. All four legacy show/performance pending counts were zero at inspection. Recheck at the cutover. The mute signing secret was absent.
- The running service role could query the legacy show and performance tables with the expected columns from migrations 001 and 002. The queue tables and `mute-show` endpoint were absent. Hosted Auth reported email sign-in enabled and public signup enabled. No dedicated mute website appeared in Coolify.

### Hosted Supabase prerequisites verified December 9, 2026

- **Recovery point unavailable.** The production project is on the Free plan. Its dashboard shows no scheduled backups and no point-in-time recovery. No matching external dump was found in the homelab backup paths checked. The owner chose to proceed without a database backup. The pilot can roll back the bot image and routing, but cannot rely on restoring a pre-migration database snapshot. [Supabase backup guidance](https://supabase.com/docs/guides/platform/backups)
- **Custom SMTP is off.** Pocket ID sign-in does not require it.
- **Production redirect configured.** The Auth Site URL and exact allowlisted return URL are both `https://ticketgenie.ethanw.dev/`, the website's default `VITE_AUTH_REDIRECT_URL`. [Supabase redirect guidance](https://supabase.com/docs/guides/auth/redirect-urls)

### Pocket ID sign-in setup

Pocket ID at `https://auth.ethanw.dev` exposes its public OIDC discovery document. Supabase supports custom OIDC sign-in on the Free plan. Use `https://ticketgenie.ethanw.dev/` for the static site route and production auth callback. [Supabase custom providers](https://supabase.com/docs/guides/auth/custom-oauth-providers) · [Pocket ID client setup](https://pocket-id.org/docs/setup/connect-an-app)

The confidential Pocket ID client is restricted to the dedicated Ticket Genie group. The owner is the sole Pocket ID group member during the owner test. Supabase has the `custom:pocket-id` provider and its exact Pocket ID callback is registered. The original unused client secret was revoked. The provider requests `openid` only and allows users without email, so an unverified address cannot block sign-in. A live PKCE exchange produced an authenticated Supabase session with a Pocket ID identity. The token-exchange test session was revoked. After the owner test passes, switch group access to Dad, verify his first sign-in and link his Supabase Auth UUID to his recipient record. Activate the recipient at the pilot cutoff so the existing mute policies apply. If first sign-in needs OAuth user provisioning, disable email and unused providers and restrict enrollment with the Pocket ID client group. Supabase continues to issue the website session. Pocket ID passkey sign-in removes the need for SMTP in the Ticket Genie sign-in flow.

### Before approval

- Confirm the static host for `ticketgenie.ethanw.dev`, Pocket ID access for Dad, and when he can check his iPhone. Recommended cutover window is shortly before the 6 AM Pacific scrape window opens, with the operator available to watch both bots' first cycles.
- Verify the production Supabase migration state and service role grants during the approved preflight. Record the current Coolify image, branch/ref, runtime settings, and restart behavior. Review any existing consumers of the legacy tables because migration 003 removes browser-role access to those tables.
- Record the operator and rollback owner. Prepare the exact Coolify source ref, website callback, and Supabase project selection before making changes. Keep emails, topic names, provider keys, and secrets in private operations storage. Keep the Pocket ID client secret server-side in Supabase.

### Owner test before Dad’s pilot

Keep the running bots on legacy routing while the owner verifies the redesign. Use a dedicated owner recipient and an unlisted ntfy test topic. Use synthetic events, a targeted test sender, and an isolated database where possible. Never start a second scraper against production. If the test needs the actual public website and hosted mute endpoint, get approval for that limited rollout first and verify access rules before provisioning the test recipient.

The owner signs in with Pocket ID, receives a test alert while the phone is locked on cellular, opens the listing, and uses **Mute this show**. Verify the mute appears on the website, unmute works, and replay of the original action does not restore the mute. Verify test delivery, settings, and cleanup. Then disable the test recipient and start Dad's pilot only after the owner approves the result. Dad's Pocket ID account exists, but he has no notification recipient or group access during the owner test. Switch group membership from the owner to Dad only after the owner test passes.

On December 10, 2026, the owner confirmed a plain ntfy alert on the iPhone lock screen. The limited rollout applied migration 003, published the Pocket ID website and signed mute endpoint, and activated the owner recipient with automatic ntfy delivery disabled. Browser sign-in, a signed synthetic mute, website unmute, and replay protection passed against the hosted project. The owner confirmed both a plain alert and an actionable show alert sent back-to-back appeared on the locked iPhone. Mute and unmute passed. A final alert built from a current House Seats listing confirmed the show name, image, performance dates, listing link, and mute button. Earlier show alerts appeared only after opening ntfy, consistent with the intermittent iOS push issue ntfy reported. Keep Pushover and Discord during Dad’s pilot. The owner recipient is still active, its automatic ntfy destination is disabled, and no test mutes or queue jobs remained at the end of testing. Dad’s setup and the bot cutover still require approval. [ntfy Firebase delivery issue](https://github.com/binwiederhier/ntfy/issues/2249)

### Private ntfy trial

The homelab ntfy service at `https://ntfy.ethanw.dev` has a dedicated owner test topic, with anonymous access denied, a read-only subscriber, and a separate write-only publisher. Verified these permissions from public HTTPS. The standard iPhone app uses the ntfy.sh relay for wake-ups. The owner confirmed a plain test and a full House Seats alert with image, dates, listing link, and the mute action on a locked iPhone. Keep Dad’s delivery on the existing setup during this test.

### Dad’s December 19 setup

Before meeting Dad, test the complete two-button alert on the owner’s private ntfy topic. Tap the notification body to open the listing, test **Mute this show**, then open the website with **Manage muted shows** and unmute the show. Repeat the used mute action and confirm the show stays unmuted. The new website button and unmute confirmation passed automated tests and still need a device check.

Send two separately labeled alerts to the owner’s private topic and try the buttons on the older lock-screen alert after the newer one arrives. The ntfy iOS app uses one category for all alert actions, and the server assigns different action IDs to each alert. If an older button opens its listing without applying the mute, open the original message inside the ntfy app and use its buttons there. Confirm the result in **Muted shows** because the iOS HTTP action gives no success feedback. Mute actions expire after seven days. [ntfy iOS alert categories](https://github.com/binwiederhier/ntfy-ios/blob/main/ntfy/Utils/NotificationContent.swift) · [ntfy iOS tap handling](https://github.com/binwiederhier/ntfy-ios/blob/main/ntfy/App/AppDelegate.swift)

When Dad is available and the owner approves setup, give Dad his own read-only access to a private ntfy topic and use a separate write-only account for Ticket Genie. Check anonymous denial and confirm the existing Pushover destination before cutover. Have Dad subscribe in ntfy, enable Lock Screen notifications, and sign in to Ticket Genie once from the iPhone. Link his Pocket ID session’s Supabase account to his inactive recipient, then proceed with the cutover below. Activating Dad at cutover excludes earlier alerts. Keep Pushover and Discord during the pilot.

### Approved cutover sequence

1. **Pause Coolify auto-deploy.** After the owner test passes and cutover is approved and before pushing or merging the pilot candidate to `main`, turn off auto-deploy for Ticket Genie. Verify it is off and no Ticket Genie deployment is queued or running. Keep it paused through the manual stop/start and release verification.
2. **Verify Supabase migration 003 while legacy delivery runs.** The migration was applied during the owner test. If it is absent from the target project, confirm 001 and 002 are present before applying it. Verify the queue tables, service-role RPC access, anonymous denial of mute and delivery data, and healthy legacy scrapes. Pause if migration or permissions checks fail.
3. **Prepare the function, website, and Dad’s account.** Deploy only `mute-show` with its scoped token check and function-specific JWT bypass. Set matching `NOTIFICATION_MUTE_SECRET` in the function and the bot service. Recheck the dedicated Pocket ID client, the Supabase custom OIDC provider, and the exact website redirect. Verify the candidate's signup configuration and that uninvited or unmapped accounts are denied. Build and publish the static site with the production URL, publishable key, and exact callback. Confirm Dad's Pocket ID group membership and link his Supabase Auth UUID to an inactive recipient after his first sign-in. Set up his private ntfy topic and Pushover destination. Verify authenticated read and write permissions separately. Keep the existing Pushover app tokens during the pilot. Send no backlog and import no blacklist. A synthetic setup notification requires the pilot approval. [Supabase function deployment](https://supabase.com/docs/guides/functions/deploy) · [Redirect allowlist](https://supabase.com/docs/guides/auth/redirect-urls)
4. **Drain and stop legacy delivery.** During the final legacy cycle, confirm both show and performance pending counts reach zero. If actionable items remain, resolve them on the legacy path or explicitly record their disposition. Stop the old Coolify workload and independently confirm that both old bot processes have exited. Recheck the pending counts after stop. Use a stop/start transition so Coolify cannot overlap old and queue-mode processes.
5. **Set the cutoff and start queue mode.** Activate Dad’s recipient with the recorded UTC cutoff before allowing the new worker to claim deliveries. Confirm the two personal destinations and the shared Discord destination are enabled. Start the pinned release with `ALERT_DELIVERY_MODE=queue` in Coolify. Check the running image and one active bot workload, both bot logins and heartbeats, no show-alert DMs, and no registered blacklist commands after Discord command sync. Keep the 6 AM–5 PM Pacific scrape window.
6. **Check the first deliveries.** Correlate each observed alert with its event and individual provider outcomes. Have Dad confirm one actionable ntfy notification per show alert on a locked phone over cellular, the dates and optional image, and the listing tap. Verify Pushover and Discord independently. Test **Mute this show** on a known show, confirm it appears in the website after signing in with Pocket ID in Safari, and unmute it in Safari. A repeated tap on the used button should leave the show unmuted. Record any untested alert types and extend the pilot to cover them. Keep live notification details out of shared logs.
7. **Restore auto-deploy for `main`.** After the running release matches the approved candidate, both bots' heartbeats recover, ntfy, Pushover, and Discord delivery are verified, and Dad completes the iPhone Pocket ID and mute/unmute checks, confirm `main` points to the approved production revision. Turn auto-deploy back on and verify the setting without a test push. Continue the one-week pilot with auto-deploy enabled.

### Pilot decision and rollback

Review the first active scrape window and check delivery outcomes daily for a week. Track pending age, retries, failures, and expiry by provider, along with duplicate or missing alerts reported by Dad. Treat provider acceptance as evidence of a send attempt accepted by the service. Use Dad’s checks for arrival on the phone. Extend the pilot if live alert volume or reason coverage is too sparse. Ask for a separate decision before disabling ticket Pushover. Retain Discord and Uptime Kuma. Decide separately when to use the self-hosted ntfy service for Dad after the private owner test passes.

If required components fail before the switch, leave legacy routing running. After cutover, roll back for lost fallback coverage, incorrect recipient isolation, or missing heartbeats across two expected check-ins with no quick recovery. During the pilot, a problem specific to ntfy can be contained by pausing Dad’s ntfy destination after approval while Pushover and Discord continue. Verify and record any queued jobs affected by the pause because a disabled destination can cause claimed jobs to be skipped.

For a full rollback, stop the queue-mode workload first and confirm the worker and both scrapers have stopped. Snapshot queue and source pending counts, plus each affected event’s ID, site, reason, performance IDs, and provider states. Check any interrupted claims against available provider evidence. Legacy delivery has no per-destination replay state, so do not bulk-reset source pending flags. Keep accepted, muted, and expired events out of replay. Record current events with no accepted delivery for individual reconciliation, with a controlled resend only when its destination and need can be verified. Record uncertain deliveries separately because replay can duplicate them. Resume the verified previous Coolify image using legacy delivery. Check both heartbeats and the next legacy alert. Retain the migration, events, mutes, and legacy tables for investigation and a later retry.

If cutover stops or rolls back before verification, keep auto-deploy paused while `main` contains a release that should not deploy. Restore it after the running release and `main` are both verified as approved for production.
