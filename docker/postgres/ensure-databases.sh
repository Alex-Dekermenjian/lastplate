#!/bin/sh
# LP-94: creates the databases of services added after a volume was first
# initialised (docker/postgres/init runs only on an empty volume), so an
# existing lastplate-dev_pgdata volume gets them without being deleted.
# Run by the one-shot "db-setup" Compose service on every start. Safe to run
# any number of times: a role or database that exists is left as it is.
set -e

ensure_service_database() {
    name="$1"
    password="$2"
    if [ -z "$password" ]; then
        echo "No password for $name in compose.env; run scripts/init_dev_env.py." >&2
        exit 1
    fi
    psql -v ON_ERROR_STOP=1 -h postgres --username lastplate_admin --dbname postgres \
        -v name="$name" -v password="$password" <<'SQL'
-- CREATEDB lets Django create this service's separate test database.
SELECT format('CREATE ROLE %I WITH LOGIN CREATEDB PASSWORD %L', :'name', :'password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'name') \gexec
SELECT format('CREATE DATABASE %I OWNER %I ENCODING ''UTF8'' TEMPLATE template0', :'name', :'name')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'name') \gexec
-- Only the owning service (and the admin role) may connect.
REVOKE ALL ON DATABASE :"name" FROM PUBLIC;
SQL
}

ensure_service_database lastplate_delivery "$DELIVERY_DB_PASSWORD"
# LP-96
ensure_service_database lastplate_payment "$PAYMENT_DB_PASSWORD"
echo "Service databases are in place."
