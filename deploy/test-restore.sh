#!/usr/bin/env bash
# End-to-end durability check for the Docker image, against a local SeaweedFS S3 (S3-compatible, like R2):
#   1. a server writes context, its container is deleted (disk gone), a new one restores it;
#   2. `seed` moves an existing local DB into the bucket and a server boots from it.
# Usage: docker build -t context-hub:dev . && bash deploy/test-restore.sh
set -euo pipefail
export MSYS_NO_PATHCONV=1  # Git Bash on Windows: don't rewrite /data paths

IMG=${IMG:-context-hub:dev}
NET=ch-test
PORT=18080
URL="http://localhost:$PORT"
WORK=$(mktemp -d)
S3=(-e LITESTREAM_BUCKET=ctx -e LITESTREAM_ENDPOINT=http://ch-s3:8333
    -e LITESTREAM_ACCESS_KEY_ID=minioadmin -e LITESTREAM_SECRET_ACCESS_KEY=minioadmin)
APP=(--network "$NET" -p "$PORT:8080" -e CONTEXT_HUB_TOKEN=test-token
     -e CONTEXT_HUB_OWNER_PASSWORD=restore-test-password -e "CONTEXT_HUB_PUBLIC_URL=$URL" "${S3[@]}")

cleanup() { docker rm -f ch-s3 ch-app >/dev/null 2>&1 || true; docker network rm "$NET" >/dev/null 2>&1 || true; rm -rf "$WORK"; }
trap cleanup EXIT
cleanup; WORK=$(mktemp -d)
WORKH=$(cd "$WORK" && pwd -W 2>/dev/null || pwd)  # host path usable by both Windows and POSIX tools

wait_up() { for _ in $(seq 60); do curl -fs "$URL/health" >/dev/null && return 0; sleep 1; done; docker logs ch-app; exit 1; }
remote() { CONTEXT_HUB_URL="$URL/mcp" CONTEXT_HUB_TOKEN=test-token context-hub "$@"; }
pass() { echo "PASS: $*"; }

docker network create "$NET" >/dev/null
docker run -d --name ch-s3 --network "$NET" chrislusf/seaweedfs server -s3 -dir=/data >/dev/null
for _ in $(seq 60); do  # create the bucket once the S3 gateway answers
  docker run --rm --network "$NET" --entrypoint python "$IMG" -c \
    "import urllib.request as u; u.urlopen(u.Request('http://ch-s3:8333/ctx', method='PUT'), timeout=2)" \
    >/dev/null 2>&1 && break
  sleep 1
done

# 1. write, destroy the container, restore into a fresh one
docker run -d --name ch-app "${APP[@]}" "$IMG" >/dev/null; wait_up
remote init restore-demo --kind task --no-path -d "Durability test" >/dev/null
remote add decision "Survives container loss" -w restore-demo >/dev/null
sleep 3  # > Litestream sync-interval
docker rm -f ch-app >/dev/null
docker run -d --name ch-app "${APP[@]}" "$IMG" >/dev/null; wait_up
remote get -w restore-demo | grep -q "Survives container loss"
pass "context restored from the bucket into a fresh container"
curl -fs "$URL/.well-known/oauth-authorization-server" | grep -q '"registration_endpoint"'
pass "OAuth metadata served; owner password set from env"
docker rm -f ch-app >/dev/null

# 2. seed a laptop DB into a new bucket path, then boot a server from it
context-hub --db "$WORKH/laptop.db" init laptop-proj --no-path >/dev/null
context-hub --db "$WORKH/laptop.db" add fact "Came from the laptop" -w laptop-proj >/dev/null
docker run --rm --network "$NET" -v "$WORKH:/seed" \
  -e CONTEXT_HUB_DB=/seed/laptop.db -e LITESTREAM_PATH=seeded "${S3[@]}" "$IMG" seed >/dev/null
docker run -d --name ch-app "${APP[@]}" -e LITESTREAM_PATH=seeded "$IMG" >/dev/null; wait_up
remote get -w laptop-proj | grep -q "Came from the laptop"
pass "laptop DB seeded into the bucket and served"
if docker run --rm --network "$NET" -v "$WORKH:/seed" \
     -e CONTEXT_HUB_DB=/seed/laptop.db -e LITESTREAM_PATH=seeded "${S3[@]}" "$IMG" seed >/dev/null 2>&1; then
  echo "FAIL: seed overwrote an existing replica"; exit 1
fi
pass "seed refuses to overwrite an existing replica"
