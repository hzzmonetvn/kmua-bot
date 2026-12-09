#!/bin/bash
# Roll production back to the pre-merge image.
set -euo pipefail

cd /home/opc/waku-bot

echo "1. Restoring previous image tag"
podman tag localhost/waku-bot:rollback-20261208 localhost/waku-bot:local

echo "2. Recreating the bot container from that image"
podman compose up -d --no-build --force-recreate waku

echo "3. Waiting for health"
for i in $(seq 1 30); do
    state=$(podman inspect waku-bot --format '{{.State.Status}}/{{.State.Health.Status}}' 2>/dev/null || echo "absent")
    echo "   $state"
    case "$state" in
        running/healthy) echo "ROLLBACK HEALTHY"; exit 0 ;;
        exited/*|absent) echo "ROLLBACK FAILED"; exit 1 ;;
    esac
    sleep 5
done
echo "ROLLBACK TIMED OUT"
exit 1
