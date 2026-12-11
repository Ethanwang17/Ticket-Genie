-- Run after migrations 001-003 and before 004: a database as production has it.
insert into auth.users (id) values
  ('51111111-1111-4111-8111-111111111111'), ('52222222-2222-4222-8222-222222222222');
insert into notification_recipients (id, auth_user_id, label, active, activated_at) values
  ('51aaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', '51111111-1111-4111-8111-111111111111', 'Seed one', true, now() - interval '1 day'),
  ('52bbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', '52222222-2222-4222-8222-222222222222', 'Seed two', true, now() - interval '1 day');
insert into notification_destinations (id, recipient_id, provider) values
  ('51d00000-0000-4000-8000-000000000001', '51aaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'ntfy'),
  ('52d00000-0000-4000-8000-000000000002', '52bbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', 'ntfy');

insert into houseseats_all_shows (id, name, url, status, last_seen_at, last_alerted_at) values
  ('5001', 'Existing Show', 'https://example.invalid/5001', 'listed', now() - interval '1 hour', now() - interval '2 days'),
  ('5002', 'Other Show', 'https://example.invalid/5002', 'listed', now() - interval '1 hour', now() - interval '2 days');
insert into houseseats_all_shows (id, name, url, status, last_seen_at, last_alerted_at, alert_pending) values
  ('5003', 'Pending Show', 'https://example.invalid/5003', 'listed', now() - interval '1 hour', now() - interval '2 days', true);
insert into fillaseat_all_shows (id, name, url, status, last_seen_at, last_alerted_at) values
  ('5001', 'Existing Show', 'https://example.invalid/fa/5001', 'listed', now() - interval '1 hour', now() - interval '2 days');
insert into houseseats_performances (id, show_id, label, alert_pending) values ('7001', '5001', 'Seeded date', true);

-- A mute and a used action from before this change, and a queued older event.
insert into notification_mutes (recipient_id, site, show_id, show_name) values
  ('51aaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'houseseats', '5001', 'Existing Show'),
  ('52bbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', 'houseseats', '5002', 'Other Show');
insert into notification_mute_actions (id, expires_at) values
  ('5a000000-0000-4000-8000-000000000001', now() + interval '3 days');
insert into notification_events (id, site, show_id, reason, detected_at, payload, performance_ids) values
  ('5e000000-0000-4000-8000-000000000001', 'houseseats', '5002', 'new', now() - interval '10 minutes',
   '{"name": "Other Show", "url": "https://example.invalid/5002", "image_url": null, "dates": []}', '{}');
insert into notification_deliveries (id, event_id, destination_id, expires_at, state) overriding system value
  select 910001, '5e000000-0000-4000-8000-000000000001', d.id, now() + interval '5 hours', 'pending'
  from notification_destinations d where d.id = '51d00000-0000-4000-8000-000000000001';

create schema seed_snapshot;
create table seed_snapshot.shows as
  select 'houseseats' site, id, name, url, image_url, status, last_seen_at, alert_pending, last_alerted_at,
         notification_occurrence_id, notification_reason, notification_detected_at from houseseats_all_shows
  union all
  select 'fillaseat', id, name, url, image_url, status, last_seen_at, alert_pending, last_alerted_at,
         notification_occurrence_id, notification_reason, notification_detected_at from fillaseat_all_shows;
create table seed_snapshot.counts as select
  (select count(*) from notification_events) events, (select count(*) from notification_deliveries) deliveries,
  (select count(*) from notification_mutes) mutes, (select count(*) from notification_mute_actions) actions,
  (select count(*) from houseseats_performances where alert_pending) pending_performances;
