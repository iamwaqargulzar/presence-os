#!/bin/sh
# Create or update the two Django database roles (R0-003, docs/security/database-tenancy-rls.md).
# Idempotent. Runs inside the postgres container as the bootstrap superuser, which Django never uses:
#   docker compose exec -T -e PRESENCE_DB_MIGRATOR_PASSWORD -e PRESENCE_DB_APP_PASSWORD postgres sh -s < infra/postgres/roles.sh
# In production add `-e PRESENCE_PRODUCTION=1`: the migration role then cannot create databases or connect to `postgres`.
set -eu
: "${PRESENCE_DB_MIGRATOR_PASSWORD:?set it in .env}" "${PRESENCE_DB_APP_PASSWORD:?set it in .env}"
# Any value but empty or 0 means production, so a typo cannot grant CREATEDB there.
case "${PRESENCE_PRODUCTION:-0}" in
0) production=0 createdb=CREATEDB ;;
*) production=1 createdb=NOCREATEDB ;;
esac
psql -q -v ON_ERROR_STOP=1 -v production="$production" -v createdb="$createdb" -U "$POSTGRES_USER" -d "$POSTGRES_DB" <<'SQL'
\getenv migrator_pw PRESENCE_DB_MIGRATOR_PASSWORD
\getenv app_pw PRESENCE_DB_APP_PASSWORD
SELECT 'CREATE ROLE presence_migrator' WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'presence_migrator') \gexec
SELECT 'CREATE ROLE presence_app' WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'presence_app') \gexec
SELECT 'CREATE ROLE presence_audit_reader' WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'presence_audit_reader') \gexec
-- Migration role: owns the schema. CREATEDB only outside production, so Django can create test databases.
ALTER ROLE presence_migrator LOGIN :createdb NOSUPERUSER NOCREATEROLE NOBYPASSRLS PASSWORD :'migrator_pw';
-- Runtime role: owns nothing and never bypasses row-level security.
ALTER ROLE presence_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOINHERIT PASSWORD :'app_pw';
-- Audit reader (R0-006, ADR-0038): reads platform audit events; no login, operator roles get membership later.
ALTER ROLE presence_audit_reader NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
ALTER DATABASE :"DBNAME" OWNER TO presence_migrator;
-- Outside production only, the migration role may connect to the maintenance database: Django creates test databases
-- from it. The REVOKE names the role too, so a production run also undoes an earlier grant.
REVOKE CONNECT ON DATABASE postgres FROM PUBLIC, presence_migrator;
\if :production
\else
GRANT CONNECT ON DATABASE postgres TO presence_migrator;
\endif
SQL
