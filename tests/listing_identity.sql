-- Same-site show ID reuse: title identity, generations, fanout, fencing and
-- stale mute actions. Run after migrations 001-004 in a disposable database.
begin;

insert into auth.users (id) values
  ('c1111111-1111-4111-8111-111111111111'), ('c2222222-2222-4222-8222-222222222222');
insert into notification_recipients (id, auth_user_id, label, active, activated_at) values
  ('c1aaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'c1111111-1111-4111-8111-111111111111', 'One', true, now() - interval '1 day'),
  ('c2bbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', 'c2222222-2222-4222-8222-222222222222', 'Two', true, now() - interval '1 day');
insert into notification_destinations (recipient_id, provider) values
  ('c1aaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'ntfy'), ('c2bbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', 'ntfy');

create schema t;
grant usage on schema t to service_role, authenticated;
-- One scrape write (each with a later last_seen_at, as successive scrapes have), shaped like the bots' bulk upsert (they never send the listing columns).
create function t.scrape(p_site text, p_id text, p_name text, p_seen timestamptz default clock_timestamp(),
  p_status text default 'listed', p_pending boolean default false,
  p_alerted timestamptz default null, p_image text default 'https://example.invalid/i.jpg')
returns void language plpgsql as $$
begin
  execute format('insert into public.%I (id, name, url, image_url, status, last_seen_at, missing_scans,
      missing_since, alert_pending, last_alerted_at) values ($1, $2, $3, $4, $5, $6, 0, null, $7, $8)
    on conflict (id) do update set name = excluded.name, url = excluded.url, image_url = excluded.image_url,
      status = excluded.status, last_seen_at = excluded.last_seen_at, missing_scans = 0, missing_since = null,
      alert_pending = excluded.alert_pending, last_alerted_at = excluded.last_alerted_at', p_site || '_all_shows')
    using p_id, p_name, 'https://example.invalid/' || p_id, p_image, p_status, p_seen, p_pending,
      -- the tracker sends back the stored value unless it has just alerted
      coalesce(p_alerted, (select last_alerted_at from public.houseseats_all_shows where id = p_id and p_site = 'houseseats'
        union all select last_alerted_at from public.fillaseat_all_shows where id = p_id and p_site = 'fillaseat'),
        now() - interval '1 day');
end;
$$;
-- Who an event was queued for: the two test recipients plus Discord (as the zero UUID).
create function t.fanout(p_event uuid) returns uuid[] language sql as $$
  select coalesce(array_agg(coalesce(d.recipient_id, '00000000-0000-0000-0000-000000000000') order by 1), '{}')
  from public.notification_deliveries j join public.notification_destinations d on d.id = j.destination_id
  where j.event_id = p_event and (d.recipient_id is null or d.recipient_id in
    ('c1aaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'c2bbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'));
$$;
create function t.mute(p_site text, p_id text, p_recipient uuid, p_generation integer default null,
  p_ttl interval default interval '7 days') returns boolean language sql as $$
  select public.apply_notification_mute(gen_random_uuid(), p_recipient, 1, p_site, p_id, now() + p_ttl, p_generation);
$$;
grant execute on all functions in schema t to service_role, authenticated;

set local role service_role;

-- Title comparison: cosmetic differences are the same listing, content differences are not.
do $$
declare pair text[];
begin
  foreach pair slice 1 in array array[
    ['Hamilton', 'HAMILTON'], ['Hamilton', '  hamilton!! '], ['Tom & Jerry', 'Tom &amp; Jerry'],
    ['Ka''a', U&'Ka\2019a'], [U&'Caf\00e9', U&'Cafe\0301'], [U&'Caf\00e9', 'CAFE'],
    [U&'\00c9COLE', U&'\00e9cole'], ['ABC', U&'\ff21\ff22\ff23'], ['fire', U&'\fb01re'],
    ['A B', U&'A\00a0B'], [U&'Myst\00e8re', 'MYSTERE'], ['Cats: The Musical', 'cats the musical'],
    [U&'\0141\00f3d\017a', U&'\0142\00d3D\0179'], [U&'\039f\0394\03a5', U&'\03bf\03b4\03c5'],
    ['Show', U&'Show \+01F3AD'], ['It''s Magic', 'It&#39;s Magic'], ['Rock &amp; Roll', 'rock roll']
  ] loop
    assert public.listing_title_key(pair[1]) = public.listing_title_key(pair[2]),
      format('expected same listing: %s / %s', pair[1], pair[2]);
  end loop;
  foreach pair slice 1 in array array[
    ['Show A', 'Show B'], ['Cats', 'Dogs'], ['Show 1', 'Show 2'], ['Cirque', 'Cirque Tonight Only'],
    ['Hamilton', 'Hamilton 2'], [U&'\039f\0394\03a5', 'ODY'], [U&'\0416\0412', 'JV']
  ] loop
    assert public.listing_title_key(pair[1]) <> public.listing_title_key(pair[2]),
      format('expected different listings: %s / %s', pair[1], pair[2]);
  end loop;
  assert public.listing_title_key(null) is null and public.listing_title_key('') is null
    and public.listing_title_key('   ') is null and public.listing_title_key('!!!') is null
    and public.listing_title_key(U&'\+01F3AD') is null and public.listing_title_key('&nbsp;') is null,
    'invalid titles must have no key';
  assert public.listing_title_key(U&'caf\00e9') = 'cafe';
  assert public.listing_title_key(repeat('a', 512) || ' first')
    <> public.listing_title_key(repeat('a', 512) || ' second'),
    'a different title is detected past a shared prefix';
end;
$$;

-- Cosmetic title edits, artwork changes, Back and ordinary updates keep the listing and its mutes.
do $$
declare occ uuid; ev uuid;
begin
  perform t.scrape('houseseats', '9001', 'Show A');
  assert t.mute('houseseats', '9001', 'c1aaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa');
  perform t.scrape('houseseats', '9001', 'SHOW  A!!', p_image => 'https://example.invalid/new-art.jpg');
  assert (select listing_generation = 1 and not alert_pending and listing_title_key = 'showa'
    from public.houseseats_all_shows where id = '9001'), 'cosmetic edit created a new listing';
  -- Gone, then listed again after the cooldown: an ordinary Back keeps the mute.
  perform t.scrape('houseseats', '9001', 'Show A', p_status => 'gone', p_alerted => now() - interval '3 hours');
  perform t.scrape('houseseats', '9001', 'Show A', p_pending => true, p_alerted => now() - interval '3 hours');
  select notification_occurrence_id into occ from public.houseseats_all_shows where id = '9001';
  assert (select notification_reason = 'back' and listing_generation = 1 from public.houseseats_all_shows where id = '9001');
  assert public.enqueue_notification('houseseats', '9001', occ, '{}', '{}');
  assert t.fanout(occ) = array['00000000-0000-0000-0000-000000000000', 'c2bbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb']::uuid[],
    'a Back alert must still skip the recipient who muted the show';
  -- A different recipient's old-style button (no generation) works for an unchanged listing.
  assert t.mute('houseseats', '9001', 'c2bbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb');
end;
$$;

-- Reuse while continuously listed, with queued and in-flight work for the old listing.
do $$
declare old_occ uuid; old_event uuid; new_occ uuid; claimed bigint; token uuid; queued bigint;
begin
  perform t.scrape('houseseats', '9002', 'Alpha Show');
  assert t.mute('houseseats', '9002', 'c1aaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 1);
  insert into public.houseseats_performances (id, show_id, label, alert_pending) values
    ('9002001', '9002', 'Old date', true);
  update public.houseseats_all_shows set dates_checked_at = now() where id = '9002';
  perform t.scrape('houseseats', '9002', 'Alpha Show', p_status => 'gone', p_alerted => now() - interval '3 hours');
  perform t.scrape('houseseats', '9002', 'Alpha Show', p_pending => true, p_alerted => now() - interval '3 hours');
  select notification_occurrence_id into old_occ from public.houseseats_all_shows where id = '9002';
  assert public.enqueue_notification('houseseats', '9002', old_occ, '{}', '{}');
  old_event := old_occ;
  select j.id into claimed from public.notification_deliveries j join public.notification_destinations d on d.id = j.destination_id
    where j.event_id = old_event and d.recipient_id = 'c2bbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb';
  select j.id into queued from public.notification_deliveries j join public.notification_destinations d on d.id = j.destination_id
    where j.event_id = old_event and d.provider = 'discord';
  token := gen_random_uuid();
  update public.notification_deliveries set state = 'claimed', claim = token, lease_until = now() + interval '2 minutes'
    where id = claimed;
  assert public.prepare_notification(claimed, token) is not null, 'in-flight job is valid before the replacement';

  perform t.scrape('houseseats', '9002', 'Beta Revue', p_alerted => now() - interval '3 hours');
  assert (select listing_generation = 2 and alert_pending and notification_reason = 'new'
      and notification_occurrence_id <> old_occ and dates_checked_at is null
    from public.houseseats_all_shows where id = '9002'), 'replacement was not announced as new';
  assert (select not alert_pending from public.houseseats_performances where id = '9002001'),
    'the old listing''s pending dates must be retired';
  assert (select state = 'skipped' from public.notification_deliveries where id = queued), 'queued old job not fenced';
  assert public.prepare_notification(claimed, token) is null, 'in-flight old job must not be sent';
  assert not public.enqueue_notification('houseseats', '9002', old_occ, '{}', '{}'), 'old occurrence enqueued again';
  assert not public.enqueue_notification('houseseats', '9002', null, array['9002001'], array['Old date']),
    'late date batch for the old listing was accepted';

  -- A repeat of the same observation (retry, second container) changes nothing.
  select notification_occurrence_id into new_occ from public.houseseats_all_shows where id = '9002';
  perform t.scrape('houseseats', '9002', 'BETA REVUE', p_alerted => now() - interval '3 hours');
  assert (select listing_generation = 2 and alert_pending and notification_occurrence_id = new_occ
    from public.houseseats_all_shows where id = '9002'), 'a repeat observation rearmed or re-bumped';
  -- A scrape that read the site earlier cannot move the listing back.
  perform t.scrape('houseseats', '9002', 'Alpha Show', p_seen => now() - interval '1 hour');
  assert (select listing_generation = 2 and name = 'BETA REVUE' from public.houseseats_all_shows where id = '9002');

  assert public.enqueue_notification('houseseats', '9002', new_occ, '{}', '{}');
  assert t.fanout(new_occ) = array['00000000-0000-0000-0000-000000000000', 'c1aaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa',
    'c2bbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb']::uuid[], 'everyone eligible, including who muted the old show, is alerted';
  assert (select reason = 'new' and listing_generation = 2 and payload->>'name' = 'BETA REVUE'
    from public.notification_events where id = new_occ);
  assert not public.enqueue_notification('houseseats', '9002', new_occ, '{}', '{}');
  perform t.scrape('houseseats', '9002', 'Beta Revue', p_alerted => now() - interval '1 day');
  assert (select not alert_pending and listing_generation = 2 from public.houseseats_all_shows where id = '9002'),
    'an acknowledged replacement was rearmed';

  -- The recipient who muted the previous show sees nothing stale, and the row is kept.
  assert (select count(*) = 1 and min(listing_generation) = 1 from public.notification_mutes
    where show_id = '9002' and site = 'houseseats');
end;
$$;

set local role authenticated;
select set_config('request.jwt.claim.sub', 'c1111111-1111-4111-8111-111111111111', true);
do $$
begin
  assert (select count(*) = 0 from public.list_my_mutes() where show_id = '9002'), 'stale mute shown to the user';
  assert (select count(*) = 1 from public.list_my_mutes() where show_id = '9001'), 'current mute lost';
  assert (select count(*) = 0 from public.notification_mutes where show_id = '9002'), 'stale mute readable through the table';
  perform public.unmute_my_show('houseseats', '9002');
  perform public.unmute_my_show('houseseats', '9001');
  assert (select count(*) = 0 from public.list_my_mutes() where show_id in ('9001', '9002'));
  -- The row-security predicate reveals nothing about listings the caller does not own.
  assert not public.mute_is_current('houseseats', '9002', 2);
  assert not public.mute_is_current('houseseats', '9001', 1);
  assert not has_function_privilege('authenticated', 'public.show_listing_generation(text, text)', 'execute');
  assert not has_function_privilege('anon', 'public.mute_is_current(text, text, integer)', 'execute');
  assert not has_function_privilege('authenticated', 'public.listing_title_key(text)', 'execute');
  assert not has_function_privilege('authenticated',
    'public.apply_notification_mute(uuid, uuid, integer, text, text, timestamptz, integer)', 'execute');
end;
$$;

-- Signed actions: old buttons fail closed after a replacement, new ones carry the generation.
set local role service_role;
do $$
declare action uuid := gen_random_uuid(); occ uuid;
begin
  -- 9002 is generation 2 and its recipient One has no current mute.
  assert not public.apply_notification_mute(action, 'c1aaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 1,
    'houseseats', '9002', now() + interval '7 days'), 'a generation-less button muted the replacement';
  assert not public.apply_notification_mute(action, 'c1aaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 1,
    'houseseats', '9002', now() + interval '7 days', 1), 'a generation 1 button muted the replacement';
  assert not t.mute('houseseats', '9002', 'c1aaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 3), 'future generation accepted';
  assert not exists (select from public.notification_mute_actions where id = action), 'a rejected action was consumed';
  assert (select count(*) = 1 and min(listing_generation) = 1 from public.notification_mutes
    where show_id = '9002' and recipient_id = 'c1aaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'),
    'rejected buttons changed the stale row';
  assert public.apply_notification_mute(action, 'c1aaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 1,
    'houseseats', '9002', now() + interval '7 days', 2);
  assert (select listing_generation = 2 from public.notification_mutes
    where show_id = '9002' and recipient_id = 'c1aaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'), 'replacement mute not recorded';
  assert public.apply_notification_mute(action, 'c1aaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 1,
    'houseseats', '9002', now() + interval '7 days', 2), 'a repeated tap must still succeed';
  assert (select count(*) = 1 from public.notification_mutes where show_id = '9002' and recipient_id = 'c1aaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa');
  -- The new mute now suppresses the replacement's later alerts for that recipient only.
  perform t.scrape('houseseats', '9002', 'Beta Revue', p_status => 'gone');
  perform t.scrape('houseseats', '9002', 'Beta Revue', p_pending => true);
  select notification_occurrence_id into occ from public.houseseats_all_shows where id = '9002';
  assert public.enqueue_notification('houseseats', '9002', occ, '{}', '{}');
  assert t.fanout(occ) = array['00000000-0000-0000-0000-000000000000', 'c2bbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb']::uuid[];
  assert not public.apply_notification_mute(gen_random_uuid(), 'c1aaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 2,
    'houseseats', '9002', now() + interval '7 days', 2), 'a stale recipient version must still be refused';
end;
$$;

-- Reuse after the show was gone, even inside the Back cooldown; and a recipient who muted it hears about it.
do $$
declare occ uuid; job_id bigint; token uuid; prepared jsonb;
begin
  perform t.scrape('fillaseat', '9003', 'Gamma');
  assert t.mute('fillaseat', '9003', 'c1aaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa');
  perform t.scrape('fillaseat', '9003', 'Gamma', p_status => 'gone', p_alerted => now() - interval '10 minutes');
  -- The tracker would hold a same-title return back for the hour; a new title must not be held.
  perform t.scrape('fillaseat', '9003', 'Delta Gala', p_alerted => now() - interval '10 minutes');
  select notification_occurrence_id into occ from public.fillaseat_all_shows where id = '9003';
  assert (select alert_pending and notification_reason = 'new' and listing_generation = 2
    from public.fillaseat_all_shows where id = '9003');
  assert public.enqueue_notification('fillaseat', '9003', occ, '{}', '{}');
  assert 'c1aaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'::uuid = any (t.fanout(occ));
  -- A send for the replacement carries its generation for the mute button.
  select j.id into job_id from public.notification_deliveries j join public.notification_destinations d on d.id = j.destination_id
    where j.event_id = occ and d.recipient_id = 'c1aaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';
  token := gen_random_uuid();
  update public.notification_deliveries set state = 'claimed', claim = token, lease_until = now() + interval '2 minutes' where id = job_id;
  prepared := public.prepare_notification(job_id, token);
  assert (prepared->>'generation')::integer = 2 and prepared->>'recipient_id' = 'c1aaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';
  -- Muting after the alert was queued still suppresses the pending send, as before.
  assert t.mute('fillaseat', '9003', 'c1aaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 2);
  assert public.prepare_notification(job_id, token) is null;
end;
$$;

-- Different sites with the same ID stay independent.
do $$
begin
  perform t.scrape('houseseats', '9004', 'Twin Show');
  perform t.scrape('fillaseat', '9004', 'Twin Show');
  assert t.mute('fillaseat', '9004', 'c1aaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa');
  perform t.scrape('houseseats', '9004', 'Something Else Entirely');
  assert (select listing_generation = 2 from public.houseseats_all_shows where id = '9004');
  assert (select listing_generation = 1 and not alert_pending from public.fillaseat_all_shows where id = '9004');
  assert (select count(*) = 1 and min(listing_generation) = 1 from public.notification_mutes where site = 'fillaseat' and show_id = '9004');
end;
$$;
set local role authenticated;
select set_config('request.jwt.claim.sub', 'c1111111-1111-4111-8111-111111111111', true);
do $$
begin
  assert (select count(*) = 1 and min(site) = 'fillaseat' from public.list_my_mutes() where show_id = '9004');
  assert public.mute_is_current('fillaseat', '9004', 1), 'the owner''s current mute is current';
  assert not public.mute_is_current('fillaseat', '9004', 2) and not public.mute_is_current('houseseats', '9004', 1);
end;
$$;
select set_config('request.jwt.claim.sub', 'c2222222-2222-4222-8222-222222222222', true);
do $$
begin
  -- A signed-in caller cannot use the predicate to probe someone else's mute or generation.
  assert not public.mute_is_current('fillaseat', '9004', 1) and not public.mute_is_current('fillaseat', '9004', 2);
  assert (select count(*) = 0 from public.list_my_mutes() where show_id = '9004');
end;
$$;

-- Absent or invalid titles never start or end a generation.
set local role service_role;
do $$
begin
  perform t.scrape('houseseats', '9005', 'Epsilon');
  perform t.scrape('houseseats', '9005', '   ');
  assert (select listing_generation = 1 and listing_title_key = 'epsilon' from public.houseseats_all_shows where id = '9005'),
    'a blank title replaced the listing';
  perform t.scrape('houseseats', '9005', 'epsilon!');
  assert (select listing_generation = 1 and not alert_pending from public.houseseats_all_shows where id = '9005');
  perform t.scrape('houseseats', '9005', 'Zeta');
  assert (select listing_generation = 2 from public.houseseats_all_shows where id = '9005'), 'blank then new title is a replacement';

  perform t.scrape('houseseats', '9006', '!!!');
  assert (select listing_title_key is null and listing_generation = 1 from public.houseseats_all_shows where id = '9006');
  perform t.scrape('houseseats', '9006', 'First Real Title');
  assert (select listing_generation = 1 and not alert_pending from public.houseseats_all_shows where id = '9006'),
    'no previous valid title means nothing to replace';
  perform t.scrape('houseseats', '9006', 'Second Real Title');
  assert (select listing_generation = 2 from public.houseseats_all_shows where id = '9006');

  -- A row written before this migration has no stored key yet: it is compared by its stored title.
  update public.houseseats_all_shows set listing_title_key = null where id = '9006';
  perform t.scrape('houseseats', '9006', 'SECOND real title');
  assert (select listing_generation = 2 and listing_title_key = 'secondrealtitle' from public.houseseats_all_shows where id = '9006');
  update public.houseseats_all_shows set listing_title_key = null where id = '9006';
  perform t.scrape('houseseats', '9006', 'Third');
  assert (select listing_generation = 3 from public.houseseats_all_shows where id = '9006');
end;
$$;

-- Dates around a replacement: baseline silently, then alert new dates for the new listing only.
do $$
declare occ uuid; ev_old uuid;
begin
  perform t.scrape('houseseats', '9007', 'Theta');
  update public.houseseats_all_shows set dates_checked_at = now() where id = '9007';
  insert into public.houseseats_performances (id, show_id, label, alert_pending) values ('9007001', '9007', 'Theta night', true);
  assert public.enqueue_notification('houseseats', '9007', null, array['9007001'], array['Theta night']);
  select e.id into ev_old from public.notification_events e where e.show_id = '9007' and e.reason = 'dates';
  assert (select listing_generation = 1 from public.notification_events where id = ev_old);
  assert t.mute('houseseats', '9007', 'c1aaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 1);
  perform t.scrape('houseseats', '9007', 'Iota Special');
  update public.notification_deliveries set next_attempt_at = now() where event_id = ev_old and state = 'pending';
  assert not exists (select from public.notification_deliveries where event_id = ev_old and state = 'pending'),
    'the old listing''s date alerts must not keep retrying';
  -- The replacement's own first date check is a silent baseline (dates_checked_at is null again).
  assert (select dates_checked_at is null from public.houseseats_all_shows where id = '9007');
  insert into public.houseseats_performances (id, show_id, label, alert_pending) values ('9007002', '9007', 'Iota night', false);
  update public.houseseats_all_shows set dates_checked_at = now() where id = '9007';
  -- A later new date is a normal new-dates alert, and the stale mute does not hide it.
  insert into public.houseseats_performances (id, show_id, label, alert_pending) values ('9007003', '9007', 'Iota matinee', true);
  assert public.enqueue_notification('houseseats', '9007', null, array['9007003'], array['Iota matinee']);
  select e.id into occ from public.notification_events e where e.show_id = '9007' and e.reason = 'dates' and e.id <> ev_old;
  assert (select listing_generation = 2 from public.notification_events where id = occ);
  assert 'c1aaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'::uuid = any (t.fanout(occ));
end;
$$;

rollback;
