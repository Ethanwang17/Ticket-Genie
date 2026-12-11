-- Minimal Supabase-style stand-ins for a disposable test database: roles, the
-- auth schema, default grants, and the dashboard-created show tables that
-- migrations 001 and 002 alter. Never run this against a real project.
-- Roles are cluster-wide, so a second test database reuses them.
do $$
begin
  if not exists (select from pg_roles where rolname = 'anon') then create role anon nologin; end if;
  if not exists (select from pg_roles where rolname = 'authenticated') then create role authenticated nologin; end if;
  if not exists (select from pg_roles where rolname = 'service_role') then create role service_role nologin bypassrls; end if;
end;
$$;
grant usage on schema public to anon, authenticated, service_role;
alter default privileges in schema public grant all on tables to anon, authenticated, service_role;
alter default privileges in schema public grant all on functions to anon, authenticated, service_role;
alter default privileges in schema public grant all on sequences to anon, authenticated, service_role;

create schema auth;
grant usage on schema auth to anon, authenticated, service_role;
create table auth.users (id uuid primary key);
create function auth.uid() returns uuid language sql stable
as $$ select nullif(current_setting('request.jwt.claim.sub', true), '')::uuid $$;

create table public.houseseats_all_shows (
  id text primary key, name text not null, url text, image_url text,
  first_seen_date timestamptz default now()
);
create table public.fillaseat_all_shows (like public.houseseats_all_shows including all);
create table public.houseseats_current_shows (id text primary key, name text, url text, image_url text);
create table public.fillaseat_current_shows (like public.houseseats_current_shows including all);
create table public.houseseats_user_blacklists (user_id bigint, show_id text, primary key (user_id, show_id));
create table public.fillaseat_user_blacklists (like public.houseseats_user_blacklists including all);
