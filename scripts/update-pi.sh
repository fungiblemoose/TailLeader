#!/bin/bash
# TailLeader update script for the Raspberry Pi deployment (pi24).
#
# Pulls main, installs dependencies if they changed, restarts the service and
# verifies it actually came back. Run on the Pi:
#
#     cd ~/tailleader && bash scripts/update-pi.sh
#
set -euo pipefail

APP_DIR="${APP_DIR:-/home/pi/tailleader}"
SERVICE_NAME="${SERVICE_NAME:-tailleader}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:8088/}"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-45}"  # seconds

# Raspberry Pi OS (Bookworm) has no `pip` or `pip3` on PATH for this user;
# only `python3 -m pip` works. Resolve it rather than assuming.
if python3 -m pip --version >/dev/null 2>&1; then
  PIP=(python3 -m pip)
elif command -v pip3 >/dev/null 2>&1; then
  PIP=(pip3)
elif command -v pip >/dev/null 2>&1; then
  PIP=(pip)
else
  echo "ERROR: no usable pip (tried 'python3 -m pip', 'pip3', 'pip')." >&2
  exit 1
fi

echo "=== TailLeader Update ==="
cd "$APP_DIR"

before="$(git rev-parse HEAD)"

echo "Pulling latest from GitHub..."
git pull --ff-only origin main

after="$(git rev-parse HEAD)"

if [ "$before" = "$after" ]; then
  echo "Already up to date at ${after:0:7}; nothing to deploy."
  exit 0
fi

echo "Updated ${before:0:7} -> ${after:0:7}"

# Only reinstall when the dependency list actually changed. This step used to
# abort the whole script (and silently skip the restart) on a bad pip command.
if ! git diff --quiet "$before" "$after" -- requirements.txt; then
  echo "requirements.txt changed; installing dependencies..."
  "${PIP[@]}" install --user --break-system-packages -q -r requirements.txt
else
  echo "requirements.txt unchanged; skipping dependency install."
fi

echo "Restarting service..."
sudo systemctl restart "$SERVICE_NAME"

# Verify it genuinely came back rather than trusting the restart's exit code.
# The app can take several seconds to answer on a Pi, so keep asking for a while.
healthy() {
  systemctl is-active --quiet "$SERVICE_NAME" || return 1
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$HEALTH_URL")" || true
  [ "$code" = "200" ]
}

code=none
deadline=$((SECONDS + HEALTH_TIMEOUT))
until healthy; do
  if [ "$SECONDS" -ge "$deadline" ]; then
    echo "ERROR: $SERVICE_NAME was not healthy after ${HEALTH_TIMEOUT}s (last answer from $HEALTH_URL: $code, expected 200)." >&2
    sudo systemctl status "$SERVICE_NAME" --no-pager | head -20 >&2 || true
    sudo journalctl -u "$SERVICE_NAME" -n 30 --no-pager >&2
    exit 1
  fi
  sleep 1
done

echo "Done. $SERVICE_NAME active and healthy at ${after:0:7} (HTTP $code)."
