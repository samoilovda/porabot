#!/usr/bin/env bash
# Porabot deploys itself from the server: porabot-autodeploy.timer runs this
# as the `deploy` user every 5 minutes. No SSH key for the server is stored in
# GitHub. Same shape as the AIDen and Songbook scripts.
#
# A new commit on origin/main goes live only after the `test` job of ci.yml
# has passed on exactly that commit. Then: build the image from a clean clone,
# back up and verify the databases, switch the live checkout, start the
# container, wait until it is healthy, check the public address.
# Any failure leaves (or puts back) the previous code; the commit is written
# to state/failed and is not retried until a newer one or --force.
#
#   autodeploy.sh            normal run (timer)
#   autodeploy.sh --force    retry a commit from state/failed (tests still gate it)
#   autodeploy.sh --rollback go back to the previous image and commit
#
# Install and rollback: deploy/README.md.
set -euo pipefail

BASE=${PORABOT_AUTODEPLOY_BASE:-/srv/porabot-autodeploy}
PROJECT=${PORABOT_ORCHESTRATOR:-/srv/bots}
REPO=$BASE/repo
STATE=$BASE/state
LIVE=$PROJECT/src/porabot
IMAGE=bots-porabot_bot
SERVICE=porabot_bot
CONTAINER=porabot
CHECKS_URL=${PORABOT_CHECKS_URL:-https://api.github.com/repos/samoilovda/porabot/commits}
PUBLIC_URL=${PORABOT_PUBLIC_URL:-https://porabot.samoilov.icu/miniapp}
compose=(docker compose -p bots -f "$PROJECT/compose.yml")

log() { echo "[porabot-autodeploy] $*"; }

mkdir -p "$STATE"
exec 9>"$BASE/lock"
if command -v flock >/dev/null 2>&1; then
  flock -n 9 || { log "another run is in progress"; exit 0; }
fi

# Prints passed / pending / failed for the `test` job on commit $1.
tests_state() {
  curl -fsS --max-time 20 "$CHECKS_URL/$1/check-runs" | python3 -c '
import json, sys
runs = [r for r in json.load(sys.stdin)["check_runs"]
        if r["name"] == "test" and r["app"]["slug"] == "github-actions"]
if not runs or any(r["status"] != "completed" for r in runs):
    print("pending")
elif all(r["conclusion"] == "success" for r in runs):
    print("passed")
else:
    print("failed")'
}

wait_healthy() {
  local st
  for _ in $(seq 1 30); do
    st=$(docker inspect -f '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}' "$CONTAINER" 2>/dev/null || true)
    case "$st" in
      "running healthy") return 0 ;;
      "running unhealthy" | exited* | dead*) break ;;
    esac
    sleep 10
  done
  log "container is not healthy: ${st:-missing}"
  return 1
}

check_public() {
  for _ in 1 2 3; do
    curl -fsSL --max-time 10 -o /dev/null "$PUBLIC_URL" && return 0
    sleep 10
  done
  log "public address does not answer: $PUBLIC_URL"
  return 1
}

start() { "${compose[@]}" up -d --no-deps --no-build "$SERVICE"; }

cur=$(git -C "$LIVE" rev-parse HEAD)
mode=${1:-}

if [ "$mode" = "--rollback" ]; then
  prev=$(cat "$STATE/prev" 2>/dev/null || true)
  if [ -z "$prev" ] || ! docker image inspect "$IMAGE:prev" >/dev/null 2>&1; then
    log "nothing to roll back to"
    exit 1
  fi
  log "rolling back ${cur:0:7} -> ${prev:0:7}"
  git -C "$LIVE" checkout -q --detach "$prev"
  docker tag "$IMAGE:prev" "$IMAGE:latest"
  start
  wait_healthy
  echo "$prev" > "$STATE/deployed"
  git -C "$REPO" rev-parse origin/main > "$STATE/failed" # the timer must not bring it back
  exit 0
fi

git -C "$REPO" fetch -q origin main
sha=$(git -C "$REPO" rev-parse origin/main)
short=${sha:0:7}

if [ "$sha" = "$cur" ]; then
  echo "$sha" > "$STATE/deployed"
  exit 0
fi
if [ "$mode" != "--force" ] && [ "$sha" = "$(cat "$STATE/failed" 2>/dev/null || true)" ]; then
  exit 0
fi
if [ -n "$(git -C "$LIVE" status --porcelain --untracked-files=no)" ]; then
  log "uncommitted changes in $LIVE, not touching it"
  exit 1
fi

tests=$(tests_state "$sha")
case "$tests" in
  passed) ;;
  pending) log "$short: waiting for tests"; exit 0 ;;
  *) echo "$sha" > "$STATE/failed"; log "$short: tests failed, not deploying"; exit 1 ;;
esac

log "$short: building"
git -C "$REPO" checkout -q --force --detach "$sha"
git -C "$REPO" clean -fdxq
if ! docker build -q -t "$IMAGE:$sha" "$REPO" >/dev/null; then
  echo "$sha" > "$STATE/failed"
  log "$short: BUILD FAILED, the bot was not touched"
  exit 1
fi

if ! "$REPO/scripts/backup.sh" "$PROJECT/data/porabot" "$PROJECT/backups/porabot" 14 \
  || ! "$REPO/scripts/verify_backup.sh" "$PROJECT/backups/porabot"; then
  echo "$sha" > "$STATE/failed"
  log "$short: BACKUP FAILED, the bot was not touched"
  exit 1
fi

docker tag "$(docker inspect -f '{{.Image}}' "$CONTAINER")" "$IMAGE:prev"
echo "$cur" > "$STATE/prev"

# From here on every exit without `live=1` puts the previous code back.
live=0
on_exit() {
  status=$?
  trap - EXIT
  [ "$live" -eq 1 ] && exit "$status"
  set +e
  echo "$sha" > "$STATE/failed"
  log "$short: DEPLOY FAILED, rolling back to ${cur:0:7}"
  git -C "$LIVE" checkout -q --detach "$cur"
  docker tag "$IMAGE:prev" "$IMAGE:latest"
  start
  if wait_healthy; then log "rolled back to ${cur:0:7}"; else log "ROLLBACK IS NOT HEALTHY, needs a human"; fi
  exit 1
}
trap on_exit EXIT
trap 'exit 1' HUP INT TERM

log "$short: deploying (was ${cur:0:7})"
git -C "$LIVE" fetch -q origin main
git -C "$LIVE" checkout -q --detach "$sha"
docker tag "$IMAGE:$sha" "$IMAGE:latest"
start
wait_healthy
check_public
live=1

echo "$sha" > "$STATE/deployed"
rm -f "$STATE/failed"
docker image ls "$IMAGE" --format '{{.Tag}}' | grep -E '^[0-9a-f]{40}$' | grep -vx "$sha" \
  | sed "s|^|$IMAGE:|" | xargs -r docker image rm -f >/dev/null || true
log "done: $short"
