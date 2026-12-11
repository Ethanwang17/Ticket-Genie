-- Run after 004 on the database prepared by pre_004_seed.sql.
begin;
do $$
begin
  -- Nothing was rewritten, announced or replayed by applying the migration.
  assert (select count(*) = 0 from (
    select 'houseseats' site, id, name, url, image_url, status, last_seen_at, alert_pending, last_alerted_at,
           notification_occurrence_id, notification_reason, notification_detected_at from public.houseseats_all_shows
    union all
    select 'fillaseat', id, name, url, image_url, status, last_seen_at, alert_pending, last_alerted_at,
           notification_occurrence_id, notification_reason, notification_detected_at from public.fillaseat_all_shows
    except select * from seed_snapshot.shows) changed), 'show rows changed';
  assert (select events = (select count(*) from public.notification_events)
            and deliveries = (select count(*) from public.notification_deliveries)
            and mutes = (select count(*) from public.notification_mutes)
            and actions = (select count(*) from public.notification_mute_actions)
            and pending_performances = (select count(*) from public.houseseats_performances where alert_pending)
          from seed_snapshot.counts), 'row counts changed';
  assert (select bool_and(listing_generation = 1 and listing_title_key is null) from (
    select listing_generation, listing_title_key from public.houseseats_all_shows
    union all select listing_generation, listing_title_key from public.fillaseat_all_shows) s);
  assert (select bool_and(listing_generation = 1) from public.notification_mutes), 'existing mutes keep generation 1';
  assert (select count(*) = 1 from public.notification_events where listing_generation is null);
end;
$$;

-- The pre-004 mute is still visible and still suppresses alerts.
set local role authenticated;
select set_config('request.jwt.claim.sub', '51111111-1111-4111-8111-111111111111', true);
do $$
begin
  assert (select count(*) = 1 and min(show_id) = '5001' from public.list_my_mutes()), 'seed mute not listed';
end;
$$;

set local role service_role;
do $$
declare occurrence uuid; job jsonb; prepared jsonb;
begin
  -- 5003 was already pending before the migration: its occurrence still enqueues.
  select notification_occurrence_id into occurrence from public.houseseats_all_shows where id = '5003';
  assert public.enqueue_notification('houseseats', '5003', occurrence, '{}', '{}');
  assert (select generation is not distinct from 1 from (select listing_generation generation
    from public.notification_events where id = occurrence) e);

  -- The queued older event (no generation recorded) still delivers once, as generation 1.
  update public.notification_deliveries set state = 'claimed', claim = '5c000000-0000-4000-8000-000000000001',
    lease_until = now() + interval '1 minute', attempts = 1 where id = 910001;
  prepared := public.prepare_notification(910001, '5c000000-0000-4000-8000-000000000001');
  assert prepared is not null and (prepared->>'generation')::integer = 1;

  -- A button minted before this change (no generation claim) still mutes an
  -- unchanged listing, and cannot mute it after the ID is reused.
  assert public.apply_notification_mute(p_action => '5a000000-0000-4000-8000-000000000002',
    p_recipient => '52bbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', p_version => 1, p_site => 'houseseats',
    p_show_id => '5001', p_expires_at => now() + interval '7 days');
  assert (select listing_generation = 1 from public.notification_mutes
    where recipient_id = '52bbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb' and show_id = '5001');
  insert into public.houseseats_all_shows (id, name, url, status, last_seen_at, alert_pending, last_alerted_at)
    values ('5001', 'A Different Show Entirely', 'https://example.invalid/5001', 'listed', now(), false, now() - interval '2 days')
    on conflict (id) do update set name = excluded.name, url = excluded.url, status = excluded.status,
      last_seen_at = excluded.last_seen_at, alert_pending = excluded.alert_pending,
      last_alerted_at = excluded.last_alerted_at;
  assert (select listing_generation = 2 and alert_pending and notification_reason = 'new'
    from public.houseseats_all_shows where id = '5001'), 'first write after migration lost the replacement';
  assert not public.apply_notification_mute(p_action => '5a000000-0000-4000-8000-000000000003',
    p_recipient => '51aaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', p_version => 1, p_site => 'houseseats',
    p_show_id => '5001', p_expires_at => now() + interval '7 days');
  -- The seeded performance for the old listing was retired, not announced.
  assert (select not alert_pending from public.houseseats_performances where id = '7001');
  -- The other site's show with the same ID is untouched.
  assert (select listing_generation = 1 from public.fillaseat_all_shows where id = '5001');
end;
$$;
rollback;
