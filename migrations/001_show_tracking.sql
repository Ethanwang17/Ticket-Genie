-- Show tracking: one row per show for its whole life, in the existing
-- *_all_shows tables. Replaces the wipe-and-rewrite *_current_shows tables
-- (kept for now, no longer written) and the in-memory 6-hour cooldown.
--
-- Columns:
--   status          'listed' while the site lists it, 'gone' once it has been
--                   missing from several trusted scrapes for a while
--   last_seen_at    last scrape that listed it
--   missing_scans   trusted scrapes in a row that did not list it
--   missing_since   when it first went missing (null while listed)
--   alert_pending   an alert is due and has not been delivered yet
--   last_alerted_at when the last alert for it went out (null = never)
--
-- Safe to run while the old code is running: it only adds columns with
-- defaults, and the old code never reads them.

begin;

alter table houseseats_all_shows
  add column if not exists status text not null default 'gone',
  add column if not exists last_seen_at timestamptz,
  add column if not exists missing_scans integer not null default 0,
  add column if not exists missing_since timestamptz,
  add column if not exists alert_pending boolean not null default false,
  add column if not exists last_alerted_at timestamptz;

alter table fillaseat_all_shows
  add column if not exists status text not null default 'gone',
  add column if not exists last_seen_at timestamptz,
  add column if not exists missing_scans integer not null default 0,
  add column if not exists missing_since timestamptz,
  add column if not exists alert_pending boolean not null default false,
  add column if not exists last_alerted_at timestamptz;

alter table houseseats_all_shows
  drop constraint if exists houseseats_all_shows_status_check,
  add constraint houseseats_all_shows_status_check check (status in ('listed', 'gone'));
alter table fillaseat_all_shows
  drop constraint if exists fillaseat_all_shows_status_check,
  add constraint fillaseat_all_shows_status_check check (status in ('listed', 'gone'));

-- Every show already in the history has been alerted when it first appeared,
-- so nothing is announced again after the switch.
update houseseats_all_shows set last_alerted_at = coalesce(first_seen_date, now()) where last_alerted_at is null;
update fillaseat_all_shows  set last_alerted_at = coalesce(first_seen_date, now()) where last_alerted_at is null;

-- Shows listed right now start as 'listed'. A show in current_shows but
-- missing from the history (shouldn't happen) is added so nothing is lost.
insert into houseseats_all_shows (id, name, url, image_url, last_alerted_at)
  select c.id, c.name, c.url, c.image_url, now() from houseseats_current_shows c
  on conflict (id) do nothing;
insert into fillaseat_all_shows (id, name, url, image_url, last_alerted_at)
  select c.id, c.name, c.url, c.image_url, now() from fillaseat_current_shows c
  on conflict (id) do nothing;

update houseseats_all_shows a set status = 'listed', last_seen_at = now()
  from houseseats_current_shows c where c.id = a.id;
update fillaseat_all_shows a set status = 'listed', last_seen_at = now()
  from fillaseat_current_shows c where c.id = a.id;

commit;
