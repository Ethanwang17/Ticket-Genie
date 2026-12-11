-- Listing identity for same-site show ID reuse. Additive; apply after 003.
--
-- A listing is (site, show ID, listing_generation). When a site reuses a show
-- ID for a substantially different title, the generation increases. Mutes
-- apply to one generation, so a replacement is announced as a New show to
-- everyone eligible, including recipients who muted the previous show, and
-- old signed mute buttons cannot mute it.
--
-- Title comparison (one policy, implemented only in public.listing_title_key):
-- Unicode NFKD, then case-fold with an explicit ICU collation, then keep only
-- letters and digits. Case, spacing, punctuation, symbols, accents and
-- compatibility forms (full-width, ligatures, NBSP) therefore compare equal.
-- The few HTML entities that stand for punctuation or space (&amp; &quot;
-- &apos; &#39; &lt; &gt; &nbsp;) are ignored. Other entities are not decoded
-- (House Seats scrapes are already decoded). Two titles are the same listing
-- when the results are equal. A title that leaves nothing is invalid: it never
-- starts or ends a generation.
--
-- Existing rows are not rewritten: every show starts at generation 1, every
-- existing mute stays valid for it, and a show's title key is filled in on its
-- first write after this migration (compared against its stored title).
-- Nothing is replayed. Running bots and the deployed Edge Function keep working
-- unchanged: replacement detection is a database trigger, and mute actions
-- without a generation claim keep working only for listings that were never reused.

begin;

set local lock_timeout = '10s';

do $$
begin
  if to_regclass('public.notification_mutes') is null
     or to_regclass('public.houseseats_all_shows') is null
     or to_regclass('public.fillaseat_all_shows') is null then
    raise exception 'Apply migrations 001 to 003 first';
  end if;
  if getdatabaseencoding() <> 'UTF8' then
    raise exception 'Listing title comparison needs a UTF8 database';
  end if;
  if not exists (select from pg_collation where collname = 'und-x-icu') then
    raise exception 'Listing title comparison needs the ICU collation und-x-icu';
  end if;
end;
$$;

alter table public.houseseats_all_shows
  add column listing_generation integer not null default 1 check (listing_generation >= 1),
  add column listing_title_key text;
alter table public.fillaseat_all_shows
  add column listing_generation integer not null default 1 check (listing_generation >= 1),
  add column listing_title_key text;
alter table public.notification_mutes
  add column listing_generation integer not null default 1 check (listing_generation >= 1);
alter table public.notification_events
  add column listing_generation integer check (listing_generation >= 1);

create function public.listing_title_key(p_title text) returns text
language sql stable set search_path = ''
as $$
  -- The ICU collation is explicit so case folding and letter classes do not
  -- depend on the cluster's default locale. NFKD splits accents into marks,
  -- which are not letters or digits and so fall away with whitespace,
  -- punctuation and symbols.
  select nullif(regexp_replace(
    lower(normalize(regexp_replace(left(p_title, 512),
      '&(amp|lt|gt|quot|apos|nbsp|#0*39|#x0*27);', '', 'gi'), NFKD) collate "und-x-icu"),
    '[^[:alnum:]]', '', 'g'), '');
$$;

create function public.show_listing_generation(p_site text, p_show_id text) returns integer
language sql stable security definer set search_path = ''
as $$
  select coalesce(case p_site
    when 'houseseats' then (select listing_generation from public.houseseats_all_shows where id = p_show_id)
    when 'fillaseat' then (select listing_generation from public.fillaseat_all_shows where id = p_show_id)
  end, 1);
$$;

-- Row-security predicate for the browser. It answers true only for a mute the
-- signed-in recipient owns and that belongs to the listing's current
-- generation, so calling it directly reveals nothing about other listings.
create function public.mute_is_current(p_site text, p_show_id text, p_generation integer) returns boolean
language sql stable security definer set search_path = ''
as $$
  select exists (
    select from public.notification_mutes m
    where m.recipient_id = public.my_notification_recipient()
      and m.site = p_site and m.show_id = p_show_id and m.listing_generation = p_generation
      and p_generation = public.show_listing_generation(p_site, p_show_id)
  );
$$;

-- Each mute belongs to the listing generation that was current when it was
-- made. Whoever inserts it, the database records that generation.
create function public.stamp_mute_generation() returns trigger
language plpgsql set search_path = ''
as $$
begin
  new.listing_generation := public.show_listing_generation(new.site, new.show_id);
  return new;
end;
$$;
create trigger notification_mute_generation before insert on public.notification_mutes
  for each row execute function public.stamp_mute_generation();

-- The browser sees only mutes for the current listing. list_my_mutes() and
-- unmute_my_show() keep their contract and inherit this through row security.
alter policy notification_read_own_mutes on public.notification_mutes
  using (recipient_id = (select public.my_notification_recipient())
    and public.mute_is_current(site, show_id, listing_generation));

-- Replaces the 003 trigger function: same rules, plus replacement detection.
create or replace function public.track_notification_occurrence() returns trigger
language plpgsql set search_path = ''
as $$
declare
  site_name text := replace(tg_table_name, '_all_shows', '');
  new_key text := public.listing_title_key(new.name);
  old_key text;
  replaced boolean := false;
begin
  if tg_op = 'UPDATE' then
    if new.last_seen_at < old.last_seen_at then
      return null;
    end if;
    -- The generation is controlled here, never by the client.
    new.listing_generation := old.listing_generation;
    old_key := coalesce(old.listing_title_key, public.listing_title_key(old.name));
    if new_key is null then
      new.listing_title_key := old_key;
    else
      new.listing_title_key := new_key;
      replaced := old_key is not null and old_key <> new_key;
    end if;

    if replaced then
      -- The site reused this ID for a different listing. Announce it as new
      -- even while continuously listed or recently alerted, retire work for the
      -- previous listing, and baseline the new listing's dates silently.
      new.listing_generation := old.listing_generation + 1;
      new.alert_pending := true;
      new.notification_reason := 'new';
      new.notification_occurrence_id := gen_random_uuid();
      new.notification_detected_at := coalesce(new.last_seen_at, now());
      new.dates_checked_at := null;
      execute format('update public.%I set alert_pending = false where show_id = $1 and alert_pending',
                     site_name || '_performances') using new.id;
      update public.notification_deliveries j
        set state = 'skipped', last_error = 'listing replaced', claim = null, lease_until = null
        from public.notification_events e
        where e.id = j.event_id and e.site = site_name and e.show_id = new.id
          and coalesce(e.listing_generation, 1) < new.listing_generation and j.state = 'pending';
      return new;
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
  else
    new.listing_generation := 1;
    new.listing_title_key := new_key;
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

create or replace function public.enqueue_notification(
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
                    notification_detected_at, notification_reason, listing_generation from public.%I
                  where id = %L for update', p_site || '_all_shows', p_show_id)
    into show_row;
  if show_row.id is null then return false; end if;

  if cardinality(p_performance_ids) > 0 then
    source_table := p_site || '_performances';
    -- Serialize batches for the same show and accept only the full snapshot.
    -- A replacement retires the previous listing's pending dates, so a late
    -- batch for them no longer matches.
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

  insert into public.notification_events
    (id, site, show_id, reason, detected_at, payload, performance_ids, listing_generation)
  values (
    event_id, p_site, p_show_id, reason, detected,
    jsonb_build_object('name', show_row.name, 'url', show_row.url,
                       'image_url', show_row.image_url, 'dates', p_dates),
    p_performance_ids, show_row.listing_generation
  );
  insert into public.notification_deliveries (event_id, destination_id, expires_at)
    select event_id, d.id, detected + interval '6 hours'
    from public.notification_destinations d
    left join public.notification_recipients r on r.id = d.recipient_id
    where d.active and (d.provider = 'discord' or
      (r.active and r.activated_at < detected and not exists (
        select from public.notification_mutes m
        where m.recipient_id = r.id and m.site = p_site and m.show_id = p_show_id
          and m.listing_generation = show_row.listing_generation
      )));
  return true;
end;
$$;

create or replace function public.prepare_notification(p_id bigint, p_claim uuid) returns jsonb
language sql stable set search_path = ''
as $$
  select jsonb_build_object(
    'site', e.site, 'show_id', e.show_id, 'reason', e.reason, 'event', e.payload,
    'provider', d.provider, 'config', d.config, 'recipient_id', r.id, 'mute_version', r.mute_version,
    'generation', coalesce(e.listing_generation, 1)
  )
  from public.notification_deliveries j
  join public.notification_events e on e.id = j.event_id
  join public.notification_destinations d on d.id = j.destination_id
  left join public.notification_recipients r on r.id = d.recipient_id
  where j.id = p_id and j.claim = p_claim and j.state = 'claimed' and j.lease_until > now()
    and j.expires_at > now() and d.active
    -- Work for a listing that has since been replaced is dropped, for everyone.
    and coalesce(e.listing_generation, 1) = public.show_listing_generation(e.site, e.show_id)
    and (d.provider = 'discord' or (r.active and r.activated_at < e.detected_at
      and not exists (select from public.notification_mutes m
        where m.recipient_id = r.id and m.site = e.site and m.show_id = e.show_id
          and m.listing_generation = coalesce(e.listing_generation, 1))));
$$;

-- p_generation comes from tokens minted after this migration. Tokens already on
-- phones, and tokens from a worker that has not been updated, carry none: they
-- are accepted only while the listing is still generation 1, so they keep
-- working for unchanged listings and fail closed once the ID has been reused.
-- A stale action is rejected and not consumed.
drop function public.apply_notification_mute(uuid, uuid, integer, text, text, timestamptz);
create function public.apply_notification_mute(
  p_action uuid, p_recipient uuid, p_version integer, p_site text, p_show_id text,
  p_expires_at timestamptz, p_generation integer default null
) returns boolean language plpgsql set search_path = ''
as $$
declare
  display_name text;
  current_generation integer;
begin
  if p_site is null or p_site not in ('houseseats', 'fillaseat') or p_expires_at <= now()
     or p_generation < 1 then
    return false;
  end if;
  perform 1 from public.notification_recipients where id = p_recipient
    and active and mute_version = p_version for share;
  if not found then return false; end if;
  -- Share-lock the listing so a replacement cannot commit between this check
  -- and the insert.
  execute format('select listing_generation, name
                  from public.%I where id = %L for share', p_site || '_all_shows', p_show_id)
    into current_generation, display_name;
  current_generation := coalesce(current_generation, 1);
  if p_generation is distinct from current_generation
     and not (p_generation is null and current_generation = 1) then
    return false;
  end if;
  insert into public.notification_mute_actions (id, expires_at) values (p_action, p_expires_at)
    on conflict do nothing;
  if not found then return true; end if;
  insert into public.notification_mutes (recipient_id, site, show_id, show_name, listing_generation)
    values (p_recipient, p_site, p_show_id, display_name, current_generation)
    on conflict (recipient_id, site, show_id) do update
      set show_name = excluded.show_name, muted_at = now(), listing_generation = excluded.listing_generation
      where public.notification_mutes.listing_generation <> excluded.listing_generation;
  return true;
end;
$$;

revoke all on function public.listing_title_key(text), public.show_listing_generation(text, text),
  public.mute_is_current(text, text, integer), public.stamp_mute_generation(),
  public.apply_notification_mute(uuid, uuid, integer, text, text, timestamptz, integer)
  from public, anon, authenticated;
grant execute on function public.listing_title_key(text), public.show_listing_generation(text, text),
  public.apply_notification_mute(uuid, uuid, integer, text, text, timestamptz, integer) to service_role;
grant execute on function public.mute_is_current(text, text, integer) to authenticated, service_role;

commit;
