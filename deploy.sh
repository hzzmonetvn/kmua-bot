#!/bin/bash
# Swap production onto the merged build.
set -euo pipefail

SRC=/home/opc/waku-deploy
DST=/home/opc/waku-bot

echo "1. Stopping current bot (image waku-bot:local is still tagged rollback-20261208)"
cd "$DST"
podman compose stop waku

echo "2. Syncing merged tree into the production directory"
# Code and docs only. data/, logs/, pgdata/ and settings.toml are left alone,
# and the removed package name is dropped on purpose.
rsync -a --delete \
  --exclude __pycache__ \
  "$SRC/kmua/" "$DST/kmua/"
rm -rf "$DST/waku"
for f in Dockerfile docker-compose.yml pyproject.toml uv.lock build.sh alembic.ini alembic webapp go-backend docs tests README.md DECISIONS.md settings.example.toml .python-version; do
  if [ -e "$SRC/$f" ]; then
    rsync -a --delete "$SRC/$f" "$DST/$f"
  fi
done

echo "3. Starting from the freshly built image"
podman compose up -d --no-build --force-recreate waku

echo "4. Waiting for health"
for i in $(seq 1 40); do
    state=$(podman inspect waku-bot --format '{{.State.Status}}/{{.State.Health.Status}}' 2>/dev/null || echo absent)
    echo "   $state"
    case "$state" in
        running/healthy) echo "DEPLOY HEALTHY"; exit 0 ;;
        exited/*) echo "DEPLOY FAILED"; exit 1 ;;
    esac
    sleep 5
done
echo "DEPLOY TIMED OUT"
exit 1
