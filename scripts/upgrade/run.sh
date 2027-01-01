#!/usr/bin/env bash
# The upgrade from a 1.0.4 database, end to end: run.sh sqlite|postgres <bin folder of a 1.0.4 install>.
# Postgres needs UPGRADE_PG_PORT, with an empty database primer_upgrade (user and password primer).
set -euo pipefail
cd "$(dirname "$0")/../.."

database=$1
old=$2
new=$PWD/.venv/bin
work=${UPGRADE_DIR:-$(mktemp -d)}
mkdir -p "$work"
export UPGRADE_DIR=$work PRIMER_HOME_DIR=$work/home PRIMER_DB__PROVIDER=$database
edit=
if [ "$database" = postgres ]; then
  export PRIMER_DB__CONFIG__HOSTNAME=127.0.0.1 PRIMER_DB__CONFIG__PORT="${UPGRADE_PG_PORT:?name the port}"
  export PRIMER_DB__CONFIG__DATABASE=primer_upgrade PRIMER_DB__CONFIG__USERNAME=primer PRIMER_DB__CONFIG__PASSWORD=primer
  edit=--edit-primer
else
  export PRIMER_DB__CONFIG__PATH=$work/data.sqlite
fi

server=
mock=
cleanup() {
  status=$?
  [ -z "$server" ] || kill "$server" 2>/dev/null || true
  [ -z "$mock" ] || kill "$mock" 2>/dev/null || true
  [ "$status" = 0 ] || tail -n 80 "$work"/*.log
  exit "$status"
}
trap cleanup EXIT

start() { # start <log> <folder> <primer>
  (cd "$2" && exec "$3" api) >"$work/$1" 2>&1 &
  server=$!
  for _ in $(seq 180); do
    ! curl -fsS -o /dev/null http://127.0.0.1:8000/v1/health 2>/dev/null || return 0
    kill -0 "$server" 2>/dev/null || break
    sleep 1
  done
  echo "the server did not come up, see $1" >&2
  return 1
}

stop() {
  kill "$server"
  wait "$server" || true
  server=
}

phase() {
  echo "== $1"
  "$new/python" -m pytest tests/upgrade -o addopts= -q -p no:cacheprovider --timeout=600 -k "test_$1_"
}

"$new/python" scripts/upgrade/mock_models.py >"$work/mock.log" 2>&1 &
mock=$!

start old.log "$work" "$old/primer"
"$new/python" scripts/upgrade/seed_1_0_4.py --dir "$work" $edit
stop

# The 1.0.4 database as it was, for whoever has to look into a failure.
if [ "$database" = postgres ]; then
  PGPASSWORD=primer pg_dump -h 127.0.0.1 -p "$UPGRADE_PG_PORT" -U primer primer_upgrade >"$work/database-1.0.4.sql"
else
  mkdir "$work/database-1.0.4" && cp "$work"/data.sqlite* "$work/database-1.0.4/"
fi
phase before

start new-1.log "$PWD" "$new/primer"
phase upgraded
stop

start new-2.log "$PWD" "$new/primer"
phase second
phase works
stop

"$new/primer" encryption on | tee "$work/encryption-on.log"
start new-3.log "$PWD" "$new/primer"
phase encrypted
stop
