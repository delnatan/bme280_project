#!/usr/bin/env bash
# Deploy what's pushed to GitHub onto the Pi: pull, restart, health-check.
# Run from your computer:  ./deploy.sh        (or ./deploy.sh --force to restart
# even when nothing changed). Override the target with BME280_HOST / BME280_DIR.
set -euo pipefail

HOST="${BME280_HOST:-delnatan@stiltpi.local}"
DIR="${BME280_DIR:-bme280_project}"
BRANCH="${BME280_BRANCH:-main}"
FORCE=0
[[ "${1:-}" == "--force" ]] && FORCE=1

cd "$(dirname "$0")"

# The Pi pulls from GitHub, so warn about anything that won't be deployed.
[[ -n "$(git status --porcelain)" ]] && echo "warning: uncommitted local changes will not be deployed"
git fetch -q origin "$BRANCH"
if [[ "$(git rev-parse HEAD)" != "$(git rev-parse "origin/$BRANCH")" ]]; then
    echo "warning: local HEAD differs from origin/$BRANCH (unpushed or behind); deploying origin/$BRANCH"
fi

read -r -d '' REMOTE <<'EOF' || true
set -euo pipefail
dir=$1 branch=$2 force=$3
service=bme280-web.service port=8000
cd "$dir"
before=$(git rev-parse HEAD)
git fetch -q origin "$branch"
git checkout -q "$branch"
git merge -q --ff-only "origin/$branch"
after=$(git rev-parse HEAD)

if [[ "$before" == "$after" && "$force" == 0 ]]; then
    echo "Pi is already at $(git log --oneline -1). Nothing to do (use --force to restart anyway)."
    exit 0
fi
[[ "$before" != "$after" ]] && { echo "Deploying:"; git log --oneline "$before..$after" | sed 's/^/  /'; }
if ! git diff --quiet "$before" "$after" -- systemd/ install.sh; then
    echo "note: systemd/ or install.sh changed; run ./install.sh on the Pi to apply those changes"
fi

sudo systemctl restart "$service"
for _ in $(seq 1 45); do
    sleep 1
    if body=$(curl -fs "http://localhost:$port/api/health"); then
        echo "Healthy: $body"
        exit 0
    fi
done
echo "Service did not become healthy within 45 s:" >&2
curl -s "http://localhost:$port/api/health" >&2 || true
echo >&2
sudo journalctl -u "$service" -n 20 --no-pager >&2
echo "Roll back with: git -C $dir reset --hard $before && sudo systemctl restart $service" >&2
exit 1
EOF

# -t so sudo on the Pi can prompt for a password if it needs one.
ssh -t "$HOST" "bash -c $(printf %q "$REMOTE") deploy $(printf %q "$DIR") $(printf %q "$BRANCH") $FORCE"
