#!/bin/sh
# Deploy the latest green commit of main. Run by prepa-update.timer every 5 minutes.
# A commit is deployed only when all its GitHub checks succeeded. A failed build or a bot
# that does not stay up rolls back to the last deployed commit; that commit is not retried.
set -u
REPO=/opt/prepa
STATE=/var/lib/prepa-update
API=https://api.github.com/repos/sukis222/Prepa

mkdir -p "$STATE"
exec 9>"$STATE/lock"
flock -n 9 || exit 0
cd "$REPO" || exit 1

log() { echo "$(date -Is) $*"; }

git fetch -q origin main || { log "fetch failed"; exit 1; }
target=$(git rev-parse origin/main)
deployed=$(cat "$STATE/deployed" 2>/dev/null || git rev-parse HEAD)
[ "$target" = "$deployed" ] && exit 0
[ "$target" = "$(cat "$STATE/failed" 2>/dev/null)" ] && exit 0

checks=$(curl -fsS -H "Accept: application/vnd.github+json" "$API/commits/$target/check-runs?per_page=100") || {
    log "cannot read checks for $target"; exit 1; }
verdict=$(printf '%s' "$checks" | python3 -c '
import json, sys
runs = json.load(sys.stdin).get("check_runs", [])
if not runs or any(r["status"] != "completed" for r in runs):
    print("pending")
elif all(r["conclusion"] in ("success", "skipped", "neutral") for r in runs):
    print("green")
else:
    print("red")')
case "$verdict" in
    pending) exit 0 ;;
    red) log "skip $target: CI failed"; echo "$target" > "$STATE/failed"; exit 0 ;;
esac

deploy() {
    git checkout -q --detach "$1" && docker compose up -d --build --force-recreate bot >/dev/null 2>&1 || return 1
    sleep 45
    # The bot must stay up: a crash loop shows as restarting or a recent start time.
    [ "$(docker inspect -f '{{.State.Status}} {{.RestartCount}}' prepa-bot-1 2>/dev/null)" = "running 0" ]
}

log "deploy $deployed -> $target"
if deploy "$target"; then
    echo "$target" > "$STATE/deployed"
    log "deployed $target"
    docker image prune -f >/dev/null 2>&1
else
    log "deploy of $target failed, rolling back to $deployed"
    echo "$target" > "$STATE/failed"
    if deploy "$deployed"; then log "rolled back to $deployed"; else log "ROLLBACK FAILED"; fi
fi
