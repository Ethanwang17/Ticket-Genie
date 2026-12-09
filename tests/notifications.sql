-- Run after migrations in a disposable Supabase-style PostgreSQL database.
begin;

insert into auth.users (id) values
  ('11111111-1111-4111-8111-111111111111'), ('22222222-2222-4222-8222-222222222222');
insert into notification_recipients (id, auth_user_id, label, active, activated_at) values
  ('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', '11111111-1111-4111-8111-111111111111', 'First', true, now() - interval '1 hour'),
  ('bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', '22222222-2222-4222-8222-222222222222', 'Second', true, now() + interval '1 hour');
insert into notification_destinations (recipient_id, provider) values
  ('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'ntfy'),
  ('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'pushover'),
  ('bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', 'ntfy');

set local role service_role;
do $$
declare
  first_recipient uuid := 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';
  second_recipient uuid := 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb';
  action_id uuid := '33333333-3333-4333-8333-333333333333';
  occurrence uuid;
  job jsonb;
  first_claim uuid;
  first_job_id bigint;
  pending_job jsonb;
  provider text;
  sent_providers text[] := '{}';
begin
  insert into public.houseseats_all_shows (id, name, url, status, last_seen_at, alert_pending)
    values ('987654321', 'Synthetic show', 'https://example.invalid', 'listed', now(), true)
    returning notification_occurrence_id into occurrence;
  assert public.enqueue_notification('houseseats', '987654321', occurrence, '{}', '{}');
  assert not public.enqueue_notification('houseseats', '987654321', occurrence, '{}', '{}');
  assert (select count(*) = 3 from public.notification_deliveries where event_id = occurrence);
  assert (select not alert_pending from public.houseseats_all_shows where id = '987654321');

  -- A stale scrape cannot restore pending state or reset the Back cooldown.
  update public.houseseats_all_shows set alert_pending = true, last_alerted_at = null
    where id = '987654321';
  assert (select not alert_pending and last_alerted_at is not null
    from public.houseseats_all_shows where id = '987654321');

  job := public.claim_notification();
  first_job_id := (job->>'id')::bigint;
  first_claim := (job->>'claim')::uuid;
  update public.notification_deliveries set lease_until = now() - interval '1 second'
    where id = first_job_id;
  job := public.claim_notification();
  assert (job->>'id')::bigint = first_job_id and (job->>'claim')::uuid <> first_claim;
  assert not public.finish_notification(first_job_id, first_claim, 'sent', null, 0);
  while job is not null loop
    provider := public.prepare_notification((job->>'id')::bigint, (job->>'claim')::uuid)->>'provider';
    assert provider is not null;
    if provider = 'ntfy' then
      pending_job := job;
      assert public.finish_notification((job->>'id')::bigint, (job->>'claim')::uuid, 'pending', 'HTTP 429', 15);
    else
      sent_providers := array_append(sent_providers, provider);
      assert public.finish_notification((job->>'id')::bigint, (job->>'claim')::uuid, 'sent', null, 0);
    end if;
    job := public.claim_notification();
  end loop;
  assert sent_providers @> array['discord', 'pushover'];
  assert pending_job is not null;

  assert public.apply_notification_mute(action_id, first_recipient, 1,
    'houseseats', '987654321', now() + interval '1 day');
  assert public.apply_notification_mute(gen_random_uuid(), second_recipient, 1,
    'fillaseat', '987654321', now() + interval '1 day');
  update public.notification_deliveries set next_attempt_at = now()
    where id = (pending_job->>'id')::bigint;
  job := public.claim_notification();
  assert public.prepare_notification((job->>'id')::bigint, (job->>'claim')::uuid) is null;
  assert public.finish_notification((job->>'id')::bigint, (job->>'claim')::uuid, 'skipped', null, 0);

  insert into public.houseseats_performances (id, show_id, label, alert_pending) values
    ('001', '987654321', 'First', true), ('002', '987654321', 'Second', true);
  assert public.enqueue_notification('houseseats', '987654321', null, array['001', '002'], array['First', 'Second']);
  assert not public.enqueue_notification('houseseats', '987654321', null, array['002'], array['Second']);
  assert (select count(*) = 1 from public.notification_deliveries d
    join public.notification_events e on e.id = d.event_id
    where e.reason = 'dates' and e.performance_ids = array['001', '002']);

  -- A later Back event retains its own occurrence when an earlier one was queued.
  update public.houseseats_all_shows set status = 'gone',
    last_alerted_at = now() - interval '2 hours'
    where id = '987654321';
  update public.houseseats_all_shows set status = 'listed', alert_pending = true
    where id = '987654321';
  assert (select notification_reason = 'back' and notification_occurrence_id <> occurrence
    from public.houseseats_all_shows where id = '987654321');
end;
$$;

set local role authenticated;
select set_config('request.jwt.claim.sub', '11111111-1111-4111-8111-111111111111', true);
do $$
begin
  assert (select count(*) = 1 and min(site) = 'houseseats' from list_my_mutes());
  perform unmute_my_show('fillaseat', '987654321');
  perform unmute_my_show('houseseats', '987654321');
  assert (select count(*) = 0 from list_my_mutes());
  assert not has_table_privilege('authenticated', 'public.notification_destinations', 'select');
  assert not has_function_privilege('anon', 'public.list_my_mutes()', 'execute');
end;
$$;

set local role service_role;
do $$
begin
  assert public.apply_notification_mute('33333333-3333-4333-8333-333333333333',
    'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 1, 'houseseats', '987654321', now() + interval '1 day');
  assert not exists (select from public.notification_mutes where site = 'houseseats');
  assert exists (select from public.notification_mutes where site = 'fillaseat');
end;
$$;

rollback;
