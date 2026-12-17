#!/usr/bin/env bash
# Runs every SQL check against a throwaway local PostgreSQL cluster (nothing
# else is touched). Needs PostgreSQL 13+ with ICU; set PGBIN to its bin directory.
#   tests/run_postgres_checks.sh              cluster with no locale (strictest)
#   LOCALE=en_US.UTF-8 tests/run_postgres_checks.sh
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
PGBIN="${PGBIN:-$(dirname "$(command -v initdb || echo /opt/homebrew/opt/postgresql@15/bin/initdb)")}"
export PATH="$PGBIN:$PATH"
work="$(mktemp -d)"
port="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
trap 'pg_ctl -D "$work/data" -m immediate stop >/dev/null 2>&1 || true; rm -rf "$work"' EXIT

locale_args=(--no-locale)
[ -z "${LOCALE:-}" ] || locale_args=(--locale="$LOCALE")
initdb -D "$work/data" -U postgres -E UTF8 -A trust "${locale_args[@]}" >/dev/null
pg_ctl -D "$work/data" -w -l "$work/log" -o "-p $port -c listen_addresses=127.0.0.1 -c unix_socket_directories=''" start >/dev/null
psql_db() { local db="$1"; shift; psql -X -q -v ON_ERROR_STOP=1 -h 127.0.0.1 -p "$port" -U postgres -d "$db" "$@"; }
new_db() { createdb -h 127.0.0.1 -p "$port" -U postgres "$1"; psql_db "$1" -f "$root/tests/bootstrap.sql"; }
migrate() { local db="$1"; shift; for n in "$@"; do psql_db "$db" -f "$root/migrations/$n"; done; }
step() { printf '\n== %s\n' "$*"; }

step "003 baseline: existing notification checks"
new_db base; migrate base 001_show_tracking.sql 002_performances.sql 003_notifications.sql
psql_db base -f "$root/tests/notifications.sql"

step "upgrade: seed a pre-004 database, apply 004, check it is preserved"
new_db upgrade; migrate upgrade 001_show_tracking.sql 002_performances.sql 003_notifications.sql
psql_db upgrade -f "$root/tests/pre_004_seed.sql"
migrate upgrade 004_listing_identity.sql
psql_db upgrade -f "$root/tests/upgrade_checks.sql"
psql_db upgrade -f "$root/tests/listing_identity.sql"

step "004 is safe to re-run its checks on a fresh database; 003 checks still pass"
new_db fresh; migrate fresh 001_show_tracking.sql 002_performances.sql 003_notifications.sql 004_listing_identity.sql
psql_db fresh -f "$root/tests/notifications.sql"
psql_db fresh -f "$root/tests/listing_identity.sql"

step "005 adds the missing_checks column and can run twice"
migrate fresh 005_returning_dates.sql 005_returning_dates.sql
psql_db fresh -c "select missing_checks from houseseats_performances limit 0" -c "select missing_checks from fillaseat_performances limit 0"
psql_db fresh -f "$root/tests/listing_identity.sql"

step "concurrent replacement and mute"
psql_db fresh -f "$root/tests/concurrency_setup.sql"
actor() { psql_db fresh -At -c "set role service_role" -c "$1"; }
# A mute that waits for a replacement is judged against the new generation.
actor "begin; update public.houseseats_all_shows set name = 'Replacement One', last_seen_at = now() where id = '9100'; select pg_sleep(3); commit;" >/dev/null &
sleep 1
result="$(actor "select public.apply_notification_mute('a0000000-0000-4000-8000-000000000001', 'cccccccc-cccc-4ccc-8ccc-cccccccccccc', 1, 'houseseats', '9100', now() + interval '7 days', 1);" | tail -1)"
wait
[ "$result" = "f" ] || { echo "FAIL: mute racing a replacement returned $result"; exit 1; }
# A replacement that waits for a mute leaves that mute stale, hidden and replaceable.
actor "begin; select public.apply_notification_mute('a0000000-0000-4000-8000-000000000002', 'cccccccc-cccc-4ccc-8ccc-cccccccccccc', 1, 'houseseats', '9101', now() + interval '7 days', 1); select pg_sleep(3); commit;" >/dev/null &
sleep 1
actor "update public.houseseats_all_shows set name = 'Replacement Two', last_seen_at = now() where id = '9101';" >/dev/null
wait
psql_db fresh -f "$root/tests/concurrency_check.sql"
printf '\nAll PostgreSQL checks passed.\n'
