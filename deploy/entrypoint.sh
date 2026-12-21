#!/bin/sh
# Container entrypoint.
#   serve  (default): restore the DB from the bucket if the disk is empty, then run the server
#                     under Litestream so every write is replicated within ~1 s.
#   seed:  replicate an existing DB (mounted at $CONTEXT_HUB_DB) to the bucket once, then exit.
#          Used to move your laptop's context into the bucket before the first deploy.
#   anything else: run it as a context-hub CLI command (e.g. `clients`, `set-password --stdin`).
set -eu

: "${CONTEXT_HUB_DB:=/data/context.db}"
: "${PORT:=8080}"
: "${LITESTREAM_PATH:=context-hub}"
export CONTEXT_HUB_DB LITESTREAM_PATH
CONFIG=/etc/litestream.yml

have_bucket() { [ -n "${LITESTREAM_BUCKET:-}" ]; }

case "${1:-serve}" in
  serve)
    mkdir -p "$(dirname "$CONTEXT_HUB_DB")"
    set -- context-hub serve --http --host 0.0.0.0 --port "$PORT"
    if [ -n "${CONTEXT_HUB_PUBLIC_URL:-}" ]; then
      set -- "$@" --public-url "$CONTEXT_HUB_PUBLIC_URL"
    fi
    if have_bucket; then
      echo "entrypoint: restoring $CONTEXT_HUB_DB from bucket (skipped if the disk already has it)"
      litestream restore -config "$CONFIG" -if-db-not-exists -if-replica-exists "$CONTEXT_HUB_DB"
      exec litestream replicate -config "$CONFIG" -exec "$*"
    fi
    echo "entrypoint: WARNING no LITESTREAM_BUCKET set; data lives only on this disk" >&2
    exec "$@"
    ;;
  seed)
    have_bucket || { echo "seed needs LITESTREAM_BUCKET and credentials" >&2; exit 1; }
    [ -f "$CONTEXT_HUB_DB" ] || { echo "no database at $CONTEXT_HUB_DB to seed" >&2; exit 1; }
    if litestream snapshots -config "$CONFIG" "$CONTEXT_HUB_DB" 2>/dev/null | tail -n +2 | grep -q .; then
      if [ "${2:-}" != "--force" ]; then
        echo "The bucket already holds a replica; refusing to overwrite it. Pass 'seed --force' to replace it." >&2
        exit 1
      fi
    fi
    echo "entrypoint: replicating $CONTEXT_HUB_DB to the bucket"
    litestream replicate -config "$CONFIG" -exec "sleep 20"
    litestream snapshots -config "$CONFIG" "$CONTEXT_HUB_DB"
    ;;
  *)
    exec context-hub "$@"
    ;;
esac
