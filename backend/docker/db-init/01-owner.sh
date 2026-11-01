#!/bin/sh
# First start of the database container only (docker-entrypoint-initdb.d), as the bootstrap
# superuser. Creates the schema owner as an ordinary role (security plan P3.1): it can create
# tables and roles for the migrations, but cannot bypass the audit triggers through
# session_replication_role, bypass row-level security, run programs on the server (COPY ...
# PROGRAM) or change the server's settings. After this, the superuser is used for nothing.
set -eu
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
     -v owner_password="$(cat /run/claimguard-owner/owner_password)" <<'SQL'
CREATE ROLE cg_owner LOGIN NOSUPERUSER NOCREATEDB CREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD :'owner_password';
ALTER DATABASE claimguard OWNER TO cg_owner;
ALTER SCHEMA public OWNER TO cg_owner;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
SQL
