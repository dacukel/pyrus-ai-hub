#!/usr/bin/env bash
# Продолжение Этапа G4, раздел 18: отдельный backup документного контура —
# ОТДЕЛЬНЫЙ от обычного pg_dump всей БД (тот уже покрывает documents-таблицы
# как часть schema, но НЕ покрывает зашифрованные бинарники document_storage
# volume — их нужно бэкапить отдельно, иначе метаданные без файлов бесполезны).
#
# Включено: метаданные документов (14 таблиц G4), зашифрованные бинарники из
# clean/ (НЕ quarantine/ — там могут быть infected/unscanned файлы, раздел 18
# явно исключает "infected quarantine files без отдельной политики").
# НЕ включено: временные расшифрованные файлы (их не существует на диске —
# storage.py расшифровывает только в память), download-токены, секреты
# (DOCUMENT_ENCRYPTION_KEY НЕ копируется этим скриптом — см.
# docs/DATA_SAFETY.md, отдельная процедура), transient
# OCR-изображения (тоже только в памяти, не пишутся на диск).
set -euo pipefail

BACKUP_DIR="${DOCUMENT_BACKUP_DIR:-/var/backups/pyrus-ai-hub}"
LABEL="${1:-manual}"
TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"
DB_DUMP="$BACKUP_DIR/documents_${LABEL}_${TIMESTAMP}.dump"
STORAGE_TAR="$BACKUP_DIR/documents_storage_${LABEL}_${TIMESTAMP}.tar.gz"
MANIFEST="$BACKUP_DIR/documents_${LABEL}_${TIMESTAMP}.manifest.json"

mkdir -p "$BACKUP_DIR"

cd "$(dirname "$0")/.."

DOCUMENT_TABLES=(
    documents document_versions document_sources document_downloads
    document_extractions document_fragments document_tables document_table_rows
    document_cells document_access_policies document_sync_runs
    knowledge_sections knowledge_articles knowledge_article_versions
)
TABLE_ARGS=()
for t in "${DOCUMENT_TABLES[@]}"; do
    TABLE_ARGS+=("-t" "$t")
done

echo "[1/4] pg_dump метаданных документов (${#DOCUMENT_TABLES[@]} таблиц) -> $DB_DUMP"
docker compose exec -T postgres pg_dump \
    -U "$(grep '^POSTGRES_USER=' .env | cut -d= -f2)" \
    -d "$(grep '^POSTGRES_DB=' .env | cut -d= -f2)" \
    --format=custom "${TABLE_ARGS[@]}" > "$DB_DUMP"

echo "[2/4] архивирование зашифрованных бинарников (clean/) -> $STORAGE_TAR"
docker compose exec -T api tar -czf - -C /var/lib/pyrus-ai-hub/documents clean > "$STORAGE_TAR"

echo "[3/4] версия миграций и версия ключа шифрования (без самого ключа)"
ALEMBIC_REV="$(docker compose exec -T api alembic current 2>/dev/null | head -1 | awk '{print $1}')"
KEY_VERSION="$(docker compose exec -T api python -c 'from app.core.config import get_settings; print(get_settings().document_encryption_key_version)')"
FILE_COUNT="$(docker compose exec -T api sh -c 'find /var/lib/pyrus-ai-hub/documents/clean -type f | wc -l')"

echo "[4/4] манифест -> $MANIFEST"
cat > "$MANIFEST" <<EOF
{
  "label": "$LABEL",
  "timestamp_utc": "$TIMESTAMP",
  "db_dump_file": "$(basename "$DB_DUMP")",
  "db_dump_sha256": "$(sha256sum "$DB_DUMP" | awk '{print $1}')",
  "storage_tar_file": "$(basename "$STORAGE_TAR")",
  "storage_tar_sha256": "$(sha256sum "$STORAGE_TAR" | awk '{print $1}')",
  "file_count": $(echo "$FILE_COUNT" | tr -d '[:space:]'),
  "alembic_revision": "$ALEMBIC_REV",
  "document_encryption_key_version": $KEY_VERSION,
  "note": "DOCUMENT_ENCRYPTION_KEY НЕ включён в этот backup — см. docs/DATA_SAFETY.md"
}
EOF

echo "OK: $DB_DUMP"
echo "OK: $STORAGE_TAR"
echo "OK: $MANIFEST"
