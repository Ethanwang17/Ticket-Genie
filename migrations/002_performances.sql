-- Performance dates per show, for "new dates" alerts (see performances.py).
-- One row per performance the bots have seen; IDs are the sites' own
-- (House Seats showEventid, FillASeat pid). starts_at is Las Vegas local time.
-- dates_checked_at on the *_all_shows tables drives the rotation that checks
-- a couple of show pages per cycle. Safe to run while the old code runs.

begin;

create table if not exists houseseats_performances (
  id text primary key,
  show_id text not null,
  starts_at timestamp,
  label text not null,
  first_seen_at timestamptz not null default now(),
  alert_pending boolean not null default false,
  last_alerted_at timestamptz
);
create index if not exists houseseats_performances_show_id_idx on houseseats_performances (show_id);
create index if not exists houseseats_performances_pending_idx on houseseats_performances (alert_pending) where alert_pending;
alter table houseseats_performances enable row level security;

create table if not exists fillaseat_performances (
  id text primary key,
  show_id text not null,
  starts_at timestamp,
  label text not null,
  first_seen_at timestamptz not null default now(),
  alert_pending boolean not null default false,
  last_alerted_at timestamptz
);
create index if not exists fillaseat_performances_show_id_idx on fillaseat_performances (show_id);
create index if not exists fillaseat_performances_pending_idx on fillaseat_performances (alert_pending) where alert_pending;
alter table fillaseat_performances enable row level security;

alter table houseseats_all_shows add column if not exists dates_checked_at timestamptz;
alter table fillaseat_all_shows add column if not exists dates_checked_at timestamptz;

commit;
