#!/bin/sh
set -eu

ONCALL_INIT_APP_PASSWORD="$(cat /run/secrets/db_app_password)"
export ONCALL_INIT_APP_PASSWORD
psql --no-psqlrc --set=ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
\getenv app_password ONCALL_INIT_APP_PASSWORD
CREATE ROLE oncall LOGIN PASSWORD :'app_password';
CREATE EXTENSION IF NOT EXISTS vector;
ALTER DATABASE oncall OWNER TO oncall;
SQL
unset ONCALL_INIT_APP_PASSWORD
