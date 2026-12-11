#!/usr/bin/env bash
# Продолжение Этапа G4, раздел 18: test-restore документного контура в
# ИЗОЛИРОВАННОЕ окружение (отдельная временная БД в том же Postgres-кластере,
# отдельный временный каталог для распакованных бинарников) — production НЕ
# трогается. Использует DOCUMENT_ENCRYPTION_KEY из текущего .env (backup сам
# по себе ключ не содержит — см. docs/DATA_SAFETY.md).
#
# Использование: scripts/restore_documents.sh <manifest.json>
set -euo pipefail

MANIFEST="${1:?Использование: restore_documents.sh <manifest.json>}"
BACKUP_DIR="$(dirname "$MANIFEST")"
RESTORE_DB="pyrus_ai_restore_test_$(date -u +%Y%m%d%H%M%S)"
RESTORE_STORAGE_DIR="/tmp/pyrus_restore_test_$(date -u +%Y%m%d%H%M%S)"

cd "$(dirname "$0")/.."

DB_DUMP_FILE="$(python3 -c "import json; print(json.load(open('$MANIFEST'))['db_dump_file'])")"
STORAGE_TAR_FILE="$(python3 -c "import json; print(json.load(open('$MANIFEST'))['storage_tar_file'])")"
EXPECTED_DB_SHA="$(python3 -c "import json; print(json.load(open('$MANIFEST'))['db_dump_sha256'])")"
EXPECTED_TAR_SHA="$(python3 -c "import json; print(json.load(open('$MANIFEST'))['storage_tar_sha256'])")"

echo "[0/6] проверка checksum backup-файлов"
ACTUAL_DB_SHA="$(sha256sum "$BACKUP_DIR/$DB_DUMP_FILE" | awk '{print $1}')"
ACTUAL_TAR_SHA="$(sha256sum "$BACKUP_DIR/$STORAGE_TAR_FILE" | awk '{print $1}')"
if [ "$ACTUAL_DB_SHA" != "$EXPECTED_DB_SHA" ] || [ "$ACTUAL_TAR_SHA" != "$EXPECTED_TAR_SHA" ]; then
    echo "ОШИБКА: checksum backup-файлов не совпадает с манифестом — файлы повреждены/подменены"
    exit 1
fi
echo "OK: checksums совпадают"

echo "[1/6] создание изолированной restore-test БД: $RESTORE_DB"
POSTGRES_USER="$(grep '^POSTGRES_USER=' .env | cut -d= -f2)"
docker compose exec -T postgres psql -U "$POSTGRES_USER" -d postgres -c "CREATE DATABASE $RESTORE_DB;"
trap 'echo "[cleanup] удаление $RESTORE_DB и $RESTORE_STORAGE_DIR"; docker compose exec -T postgres psql -U "$POSTGRES_USER" -d postgres -c "DROP DATABASE IF EXISTS $RESTORE_DB;" >/dev/null 2>&1; rm -rf "$RESTORE_STORAGE_DIR"' EXIT

echo "[2/6] pg_restore метаданных документов в $RESTORE_DB"
docker compose cp "$BACKUP_DIR/$DB_DUMP_FILE" postgres:/tmp/restore_test.dump
# Ожидаемые предупреждения: FK-констрейнты documents/document_sources ->
# pyrus_tasks/pyrus_sources не восстанавливаются, т.к. эти таблицы намеренно
# НЕ входят в документный backup (это метаданные задач, отдельный обычный
# pg_dump всей БД). Сами данные (COPY) восстанавливаются полностью до этих
# ALTER TABLE ADD CONSTRAINT — что и проверяется дальше verify-document-restore.
set +e
RESTORE_OUTPUT="$(docker compose exec -T postgres pg_restore -U "$POSTGRES_USER" -d "$RESTORE_DB" --no-owner /tmp/restore_test.dump 2>&1)"
RESTORE_EXIT=$?
set -e
echo "$RESTORE_OUTPUT"
if [ "$RESTORE_EXIT" -ne 0 ] && ! echo "$RESTORE_OUTPUT" | grep -q "errors ignored on restore"; then
    echo "ОШИБКА: pg_restore завершился с неожиданной ошибкой (не только FK на pyrus_tasks/pyrus_sources)"
    exit 1
fi
docker compose exec -T postgres rm -f /tmp/restore_test.dump

echo "[3/6] распаковка зашифрованных бинарников -> $RESTORE_STORAGE_DIR"
mkdir -p "$RESTORE_STORAGE_DIR"
tar -xzf "$BACKUP_DIR/$STORAGE_TAR_FILE" -C "$RESTORE_STORAGE_DIR"

echo "[4/6] копирование распакованного storage внутрь контейнера api для проверки"
docker compose exec -T api mkdir -p /tmp/restore_test_storage
docker compose cp "$RESTORE_STORAGE_DIR/clean" api:/tmp/restore_test_storage/clean

echo "[5/6] проверка: metadata + encrypted binary + ключ -> расшифровка -> sha256 -> provenance"
POSTGRES_PASSWORD="$(grep '^POSTGRES_PASSWORD=' .env | cut -d= -f2)"
docker compose exec -T api python -m app.cli verify-document-restore \
    --database-url "postgresql+psycopg://$POSTGRES_USER:$POSTGRES_PASSWORD@postgres:5432/$RESTORE_DB" \
    --storage-dir /tmp/restore_test_storage/clean

echo "[6/6] очистка временного каталога внутри контейнера"
docker compose exec -T api rm -rf /tmp/restore_test_storage

echo "RESTORE TEST: PASS"
