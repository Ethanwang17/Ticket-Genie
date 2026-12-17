-- Lets the bots notice a date that sold out and later got seats again.
-- missing_checks counts consecutive successful checks of the show page that
-- did not list this performance (see PerformanceTracker.record). Re-arming a
-- returned date also resets first_seen_at, which enqueue_notification uses for
-- the six hour expiry of date alerts, so the new alert is not born expired.
-- Safe to run while the old code runs.

begin;
alter table houseseats_performances add column if not exists missing_checks integer not null default 0;
alter table fillaseat_performances add column if not exists missing_checks integer not null default 0;
commit;
