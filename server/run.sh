#!/usr/bin/env sh
# Запуск готового образа из Docker Hub (без сборки). Настройки читаются из .env
# Использование: ./run.sh   (из любой директории)
set -eu

cd "$(dirname "$0")"

if [ ! -f .env ]; then
  echo "Нет файла .env. Создайте его: cp .env.example .env и заполните RB_INGEST_KEYS" >&2
  exit 1
fi

set -a
. ./.env
set +a

: "${RB_INGEST_KEYS:?RB_INGEST_KEYS не задан в .env}"
IMAGE="${IMAGE:-nazgard/rb-tracker-server:latest}"
CONTAINER="${CONTAINER:-rb-server}"
VOLUME="${VOLUME:-rb-data}"
HOST_PORT="${HOST_PORT:-8080}"

echo ">> pull $IMAGE"
docker pull "$IMAGE"

echo ">> remove old container (if any)"
docker rm -f "$CONTAINER" >/dev/null 2>&1 || true

echo ">> run $CONTAINER on port $HOST_PORT"
docker run -d \
  --name "$CONTAINER" \
  --restart unless-stopped \
  --env-file .env \
  -e RB_LISTEN=0.0.0.0:8080 \
  -e RB_DB=/data/rb.db \
  -p "$HOST_PORT:8080" \
  -v "$VOLUME:/data" \
  "$IMAGE"

echo ">> done: http://localhost:$HOST_PORT"
docker ps --filter "name=^${CONTAINER}$"
