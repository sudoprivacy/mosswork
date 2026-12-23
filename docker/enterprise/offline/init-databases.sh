#!/bin/sh
# Executed by the PostgreSQL image only when PGDATA is empty.
set -eu
if [ -n "${MOSSWORK_OFFLINE_SITE:-}" ]; then
    MOSSWORK_APP_PASSWORD=$(cat "$DB_PASSWORD_FILE")
    IM_APP_PASSWORD=$(cat "$IM_DB_PASSWORD_FILE")
    export MOSSWORK_APP_PASSWORD IM_APP_PASSWORD
else
    # Existing signed multihost bundles have a fixed pair of databases.
    export DB_NAME=mosswork IM_DB_NAME=mosswork_im DB_USER=mosswork_app IM_DB_USER=im_app
fi
: "${MOSSWORK_APP_PASSWORD:?required}" "${IM_APP_PASSWORD:?required}"
[ "$MOSSWORK_APP_PASSWORD" != "$IM_APP_PASSWORD" ] || { echo 'Use distinct application passwords' >&2; exit 1; }

psql -X -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres <<'SQL'
\getenv app_user DB_USER
\getenv app_db DB_NAME
\getenv app_pw MOSSWORK_APP_PASSWORD
\getenv im_user IM_DB_USER
\getenv im_db IM_DB_NAME
\getenv im_pw IM_APP_PASSWORD
CREATE ROLE :"app_user" LOGIN PASSWORD :'app_pw';
CREATE ROLE :"im_user" LOGIN PASSWORD :'im_pw';
CREATE DATABASE :"app_db" OWNER :"app_user";
CREATE DATABASE :"im_db" OWNER :"im_user";
REVOKE ALL ON DATABASE :"app_db" FROM PUBLIC;
REVOKE ALL ON DATABASE :"im_db" FROM PUBLIC;
REVOKE CONNECT ON DATABASE postgres FROM PUBLIC;
GRANT CONNECT ON DATABASE :"app_db" TO :"app_user";
GRANT CONNECT ON DATABASE :"im_db" TO :"im_user";
SQL
unset MOSSWORK_APP_PASSWORD IM_APP_PASSWORD

configure_db() {
    psql -X -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$1" \
        --set owner="$2" --set purpose="$3" --set site="${MOSSWORK_OFFLINE_SITE:-}" <<'SQL'
REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT ALL ON SCHEMA public TO :"owner";
SELECT length(:'site') > 0 AS managed \gset
\if :managed
CREATE SCHEMA mosswork_internal;
CREATE TABLE mosswork_internal.instance (site text NOT NULL, purpose text NOT NULL, instance text NOT NULL);
INSERT INTO mosswork_internal.instance
SELECT :'site', :'purpose', system_identifier::text FROM pg_control_system();
GRANT USAGE ON SCHEMA mosswork_internal TO :"owner";
GRANT SELECT ON mosswork_internal.instance TO :"owner";
\endif
SQL
}
configure_db "$DB_NAME" "$DB_USER" business
configure_db "$IM_DB_NAME" "$IM_DB_USER" communication
