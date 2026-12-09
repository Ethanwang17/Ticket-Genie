begin;

create table public.notification_recipients (
  id uuid primary key default gen_random_uuid(),
  auth_user_id uuid unique references auth.users(id) on delete set null,
  label text not null,
  active boolean not null default false,
  activated_at timestamptz,
  mute_version integer not null default 1,
  check (not active or activated_at is not null)
);

create table public.notification_destinations (
  id uuid primary key default gen_random_uuid(),
  recipient_id uuid references public.notification_recipients(id),
  provider text not null check (provider in ('ntfy', 'pushover', 'discord')),
  active boolean not null default true,
  config jsonb not null default '{}',
  check ((provider = 'discord') = (recipient_id is null)),
  unique (recipient_id, provider)
);
create unique index notification_one_discord on public.notification_destinations (provider)
  where provider = 'discord';
insert into public.notification_destinations (provider) values ('discord');

create table public.notification_mutes (
  recipient_id uuid not null references public.notification_recipients(id),
  site text not null check (site in ('houseseats', 'fillaseat')),
  show_id text not null,
  show_name text,
  muted_at timestamptz not null default now(),
  primary key (recipient_id, site, show_id)
);

create table public.notification_events (
  id uuid primary key,
  site text not null check (site in ('houseseats', 'fillaseat')),
  show_id text not null,
  reason text not null check (reason in ('new', 'back', 'dates')),
  detected_at timestamptz not null,
  payload jsonb not null,
  performance_ids text[] not null
);

create table public.notification_deliveries (
  id bigint generated always as identity primary key,
  event_id uuid not null references public.notification_events(id),
  destination_id uuid not null references public.notification_destinations(id),
  state text not null default 'pending'
    check (state in ('pending', 'claimed', 'sent', 'skipped', 'failed', 'expired')),
  attempts integer not null default 0,
  next_attempt_at timestamptz not null default now(),
  expires_at timestamptz not null,
  claim uuid,
  lease_until timestamptz,
  last_error text,
  unique (event_id, destination_id)
);
create index notification_delivery_due on public.notification_deliveries (next_attempt_at, id)
  where state in ('pending', 'claimed');

create table public.notification_mute_actions (
  id uuid primary key,
  expires_at timestamptz not null
);

alter table public.notification_recipients enable row level security;
alter table public.notification_destinations enable row level security;
alter table public.notification_mutes enable row level security;
alter table public.notification_events enable row level security;
alter table public.notification_deliveries enable row level security;
alter table public.notification_mute_actions enable row level security;

revoke all on public.notification_recipients, public.notification_destinations,
  public.notification_mutes, public.notification_events, public.notification_deliveries,
  public.notification_mute_actions from public, anon, authenticated;
grant select, insert, update, delete on public.notification_recipients, public.notification_destinations,
  public.notification_mutes, public.notification_events, public.notification_deliveries,
  public.notification_mute_actions to service_role;
grant usage on sequence public.notification_deliveries_id_seq to service_role;
grant select, delete on public.notification_mutes to authenticated;

-- Keep the project browser session away from legacy scraper and blacklist data.
do $$
declare relation regclass;
declare table_name text;
begin
  foreach table_name in array array[
    'houseseats_all_shows', 'fillaseat_all_shows', 'houseseats_performances', 'fillaseat_performances',
    'houseseats_current_shows', 'fillaseat_current_shows', 'houseseats_user_blacklists', 'fillaseat_user_blacklists'
  ] loop
    relation := to_regclass('public.' || table_name);
    if relation is not null then
      execute format('revoke all on %s from public, anon, authenticated', relation);
    end if;
  end loop;
end;
$$;

create function public.my_notification_recipient() returns uuid
language sql stable security definer set search_path = ''
as $$
  select id from public.notification_recipients where auth_user_id = auth.uid() and active;
$$;
revoke all on function public.my_notification_recipient() from public, anon, authenticated;
grant execute on function public.my_notification_recipient() to authenticated;
create policy notification_read_own_mutes on public.notification_mutes for select to authenticated
  using (recipient_id = (select public.my_notification_recipient()));
create policy notification_delete_own_mutes on public.notification_mutes for delete to authenticated
  using (recipient_id = (select public.my_notification_recipient()));

create function public.list_my_mutes()
returns table (site text, show_id text, show_name text, muted_at timestamptz)
language plpgsql stable set search_path = ''
as $$
begin
  if public.my_notification_recipient() is null then
    raise insufficient_privilege using message = 'No active recipient';
  end if;
  return query select m.site, m.show_id, m.show_name, m.muted_at
    from public.notification_mutes m order by m.muted_at desc, m.site, m.show_id;
end;
$$;

create function public.unmute_my_show(p_site text, p_show_id text) returns void
language plpgsql set search_path = ''
as $$
begin
  if public.my_notification_recipient() is null then
    raise insufficient_privilege using message = 'No active recipient';
  end if;
  delete from public.notification_mutes where site = p_site and show_id = p_show_id;
end;
$$;
revoke all on function public.list_my_mutes(), public.unmute_my_show(text, text)
  from public, anon, authenticated;
grant execute on function public.list_my_mutes(), public.unmute_my_show(text, text) to authenticated;

alter table public.houseseats_all_shows add column notification_occurrence_id uuid,
  add column notification_detected_at timestamptz, add column notification_reason text;
alter table public.fillaseat_all_shows add column notification_occurrence_id uuid,
  add column notification_detected_at timestamptz, add column notification_reason text;

-- PostgreSQL assigns the identity while writing the pending transition. A
-- concurrent scrape that read before acknowledgement cannot rearm that event.
create function public.track_notification_occurrence() returns trigger
language plpgsql set search_path = ''
as $$
begin
  if tg_op = 'UPDATE' then
    if new.last_seen_at < old.last_seen_at then
      return null;
    end if;
    if new.alert_pending and old.last_alerted_at is not null
       and (new.last_alerted_at is distinct from old.last_alerted_at
         or (not old.alert_pending and old.status = 'listed')) then
      new.alert_pending := old.alert_pending;
      new.last_alerted_at := old.last_alerted_at;
    elsif old.alert_pending and not new.alert_pending
          and new.last_alerted_at is not distinct from old.last_alerted_at then
      new.alert_pending := true;
    elsif old.last_alerted_at is not null
          and (new.last_alerted_at is null or new.last_alerted_at < old.last_alerted_at) then
      new.last_alerted_at := old.last_alerted_at;
    end if;
  end if;
  if new.alert_pending and (tg_op = 'INSERT' or not old.alert_pending
                            or old.notification_occurrence_id is null) then
    new.notification_occurrence_id := gen_random_uuid();
    new.notification_detected_at := coalesce(new.last_seen_at, now());
    new.notification_reason := case when new.last_alerted_at is null then 'new' else 'back' end;
  end if;
  return new;
end;
$$;
create trigger houseseats_notification_occurrence before insert or update on public.houseseats_all_shows
  for each row execute function public.track_notification_occurrence();
create trigger fillaseat_notification_occurrence before insert or update on public.fillaseat_all_shows
  for each row execute function public.track_notification_occurrence();
update public.houseseats_all_shows set alert_pending = true where alert_pending;
update public.fillaseat_all_shows set alert_pending = true where alert_pending;

create function public.enqueue_notification(
  p_site text, p_show_id text, p_occurrence_id uuid, p_performance_ids text[], p_dates text[]
) returns boolean language plpgsql set search_path = ''
as $$
declare
  source_table text;
  show_row record;
  event_id uuid;
  reason text;
  detected timestamptz;
  locked_count integer;
begin
  if p_site is null or p_site not in ('houseseats', 'fillaseat') then
    raise invalid_parameter_value using message = 'Unknown ticket site';
  end if;
  execute format('select id, name, url, image_url, alert_pending, notification_occurrence_id,
                    notification_detected_at, notification_reason from public.%I
                  where id = %L for update', p_site || '_all_shows', p_show_id)
    into show_row;
  if show_row.id is null then return false; end if;

  if cardinality(p_performance_ids) > 0 then
    source_table := p_site || '_performances';
    -- Serialize batches for the same show and accept only the full snapshot.
    execute format('select count(*), min(first_seen_at) from
      (select first_seen_at from public.%I where show_id = $1 and id = any($2)
       and alert_pending order by id for update) locked', source_table)
      into locked_count, detected using p_show_id, p_performance_ids;
    if locked_count <> cardinality(p_performance_ids) then return false; end if;
    event_id := gen_random_uuid();
    reason := 'dates';
    execute format('update public.%I set alert_pending = false, last_alerted_at = now()
                    where show_id = $1 and id = any($2)', source_table)
      using p_show_id, p_performance_ids;
  else
    if not show_row.alert_pending or p_occurrence_id is null
       or show_row.notification_occurrence_id is distinct from p_occurrence_id then
      return false;
    end if;
    event_id := p_occurrence_id;
    detected := show_row.notification_detected_at;
    reason := show_row.notification_reason;
    execute format('update public.%I set alert_pending = false, last_alerted_at = now()
                    where id = %L', p_site || '_all_shows', p_show_id);
  end if;

  insert into public.notification_events values (
    event_id, p_site, p_show_id, reason, detected,
    jsonb_build_object('name', show_row.name, 'url', show_row.url,
                       'image_url', show_row.image_url, 'dates', p_dates), p_performance_ids
  );
  insert into public.notification_deliveries (event_id, destination_id, expires_at)
    select event_id, d.id, detected + interval '6 hours'
    from public.notification_destinations d
    left join public.notification_recipients r on r.id = d.recipient_id
    where d.active and (d.provider = 'discord' or
      (r.active and r.activated_at < detected and not exists (
        select from public.notification_mutes m
        where m.recipient_id = r.id and m.site = p_site and m.show_id = p_show_id
      )));
  return true;
end;
$$;

create function public.claim_notification() returns jsonb
language plpgsql set search_path = ''
as $$
declare job public.notification_deliveries;
begin
  update public.notification_deliveries
    set state = 'expired', claim = null, lease_until = null, last_error = 'expired'
    where state in ('pending', 'claimed') and expires_at <= now()
      and (lease_until is null or lease_until <= now());
  update public.notification_deliveries
    set state = 'failed', claim = null, lease_until = null, last_error = 'attempts exhausted'
    where state = 'claimed' and lease_until <= now() and attempts >= 8;
  select d.* into job from public.notification_deliveries d
    where ((d.state = 'pending' and d.next_attempt_at <= now())
        or (d.state = 'claimed' and d.lease_until <= now()))
      and d.expires_at > now()
    order by d.next_attempt_at, d.id limit 1 for update skip locked;
  if not found then return null; end if;
  update public.notification_deliveries set state = 'claimed', claim = gen_random_uuid(),
    lease_until = now() + interval '2 minutes', attempts = attempts + 1
    where id = job.id returning * into job;
  return jsonb_build_object('id', job.id, 'claim', job.claim, 'attempts', job.attempts);
end;
$$;

create function public.prepare_notification(p_id bigint, p_claim uuid) returns jsonb
language sql stable set search_path = ''
as $$
  select jsonb_build_object(
    'site', e.site, 'show_id', e.show_id, 'reason', e.reason, 'event', e.payload,
    'provider', d.provider, 'config', d.config, 'recipient_id', r.id, 'mute_version', r.mute_version
  )
  from public.notification_deliveries j
  join public.notification_events e on e.id = j.event_id
  join public.notification_destinations d on d.id = j.destination_id
  left join public.notification_recipients r on r.id = d.recipient_id
  where j.id = p_id and j.claim = p_claim and j.state = 'claimed' and j.lease_until > now()
    and j.expires_at > now() and d.active
    and (d.provider = 'discord' or (r.active and r.activated_at < e.detected_at
      and not exists (select from public.notification_mutes m
        where m.recipient_id = r.id and m.site = e.site and m.show_id = e.show_id)));
$$;

create function public.finish_notification(
  p_id bigint, p_claim uuid, p_state text, p_error text, p_delay integer
) returns boolean language plpgsql set search_path = ''
as $$
begin
  if p_state not in ('pending', 'sent', 'failed', 'skipped') or p_state is null then
    raise invalid_parameter_value;
  end if;
  update public.notification_deliveries
    set state = case when p_state = 'pending' and now() + make_interval(secs => p_delay) >= expires_at
                     then 'expired' else p_state end,
        last_error = p_error, next_attempt_at = now() + make_interval(secs => p_delay),
        claim = null, lease_until = null
    where id = p_id and claim = p_claim and state = 'claimed' and lease_until > now();
  return found;
end;
$$;

create function public.apply_notification_mute(
  p_action uuid, p_recipient uuid, p_version integer, p_site text, p_show_id text,
  p_expires_at timestamptz
) returns boolean language plpgsql set search_path = ''
as $$
declare display_name text;
begin
  if p_site is null or p_site not in ('houseseats', 'fillaseat') or p_expires_at <= now() then
    return false;
  end if;
  perform 1 from public.notification_recipients where id = p_recipient
    and active and mute_version = p_version for share;
  if not found then return false; end if;
  insert into public.notification_mute_actions (id, expires_at) values (p_action, p_expires_at)
    on conflict do nothing;
  if not found then return true; end if;
  execute format('select name from public.%I where id = %L', p_site || '_all_shows', p_show_id)
    into display_name;
  insert into public.notification_mutes (recipient_id, site, show_id, show_name)
    values (p_recipient, p_site, p_show_id, display_name) on conflict do nothing;
  return true;
end;
$$;

revoke all on function public.enqueue_notification(text, text, uuid, text[], text[]),
  public.claim_notification(), public.prepare_notification(bigint, uuid),
  public.finish_notification(bigint, uuid, text, text, integer),
  public.apply_notification_mute(uuid, uuid, integer, text, text, timestamptz),
  public.track_notification_occurrence() from public, anon, authenticated;
grant execute on function public.enqueue_notification(text, text, uuid, text[], text[]),
  public.claim_notification(), public.prepare_notification(bigint, uuid),
  public.finish_notification(bigint, uuid, text, text, integer),
  public.apply_notification_mute(uuid, uuid, integer, text, text, timestamptz) to service_role;
commit;
