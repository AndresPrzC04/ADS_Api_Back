#!/usr/bin/env bash
# Respaldo diario de PostgreSQL (RNF-DIS-01: RPO <= 24 h, RTO <= 4 h)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
ENV_FILE="${ROOT_DIR}/.env"
BACKUP_DIR="${ROOT_DIR}/backups"

if [[ -f "${ENV_FILE}" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "${ENV_FILE}"
  set +a
fi

if ! command -v pg_dump >/dev/null 2>&1; then
  echo "ERROR: 'pg_dump' no se encuentra en el PATH. Instala postgresql-client." >&2
  exit 1
fi

mkdir -p "${BACKUP_DIR}"
TIMESTAMP="$(date -u +"%Y%m%d_%H%M%S")"
BACKUP_FILE="${BACKUP_DIR}/obras_backup_${TIMESTAMP}.dump"

if [[ -n "${DATABASE_URL:-}" ]]; then
  # Normaliza prefijos de driver SQLAlchemy (postgresql+psycopg:// -> postgresql://)
  PG_URI="${DATABASE_URL/postgresql+psycopg2:\/\//postgresql:\/\/}"
  PG_URI="${PG_URI/postgresql+psycopg:\/\//postgresql:\/\/}"
  echo "Generando respaldo desde DATABASE_URL en: ${BACKUP_FILE}"
  pg_dump --format=custom --no-owner --no-acl --file="${BACKUP_FILE}" "${PG_URI}"
  RESTORE_CMD="pg_restore --clean --if-exists --no-owner --no-acl --dbname=\"${PG_URI}\" \"${BACKUP_FILE}\""
  PSQL_HINT="psql \"${PG_URI}\" < respaldo_plano.sql"
else
  : "${PGHOST:=localhost}"
  : "${PGPORT:=5432}"
  : "${PGDATABASE:=obras}"
  : "${PGUSER:=postgres}"
  export PGHOST PGPORT PGDATABASE PGUSER
  echo "Generando respaldo de ${PGDATABASE}@${PGHOST}:${PGPORT} en: ${BACKUP_FILE}"
  pg_dump --format=custom --no-owner --no-acl --file="${BACKUP_FILE}"
  RESTORE_CMD="pg_restore --clean --if-exists --no-owner --no-acl -h \"${PGHOST}\" -p \"${PGPORT}\" -U \"${PGUSER}\" -d \"${PGDATABASE}\" \"${BACKUP_FILE}\""
  PSQL_HINT="psql -h \"${PGHOST}\" -p \"${PGPORT}\" -U \"${PGUSER}\" -d \"${PGDATABASE}\" -f respaldo_plano.sql"
fi

echo ""
echo "Respaldo completado exitosamente: ${BACKUP_FILE}"
echo "Comando de restauración (formato custom con pg_restore):"
echo "  ${RESTORE_CMD}"
echo "Alternativa si conviertes o generas respaldo en texto plano SQL (psql):"
echo "  ${PSQL_HINT}"
