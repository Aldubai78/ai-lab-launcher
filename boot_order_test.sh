#!/usr/bin/env bash
# Detached production boot-order test. Never run this in the live Doug session.
set -u

SERVICE_FILE=/home/allen/.openclaw/workspace/projects/ai-lab-launcher/services.json
BACKUP_DIR=/home/allen/.openclaw/workspace/projects/ai-lab-launcher/dougs_backups
LOG=/home/allen/ai-lab-launcher/logs/boot-order-test-20261223.log
RESULT=/home/allen/ai-lab-launcher/logs/boot-order-test-result
mkdir -p "$BACKUP_DIR" "$(dirname "$LOG")"
exec >>"$LOG" 2>&1

GUI_PID=$(pgrep -f '/home/allen/.openclaw/workspace/projects/[a]i-lab-launcher/launcher.py' || true)
resume_gui() {
  if [ -n "${GUI_PID:-}" ]; then
    kill -CONT $GUI_PID 2>/dev/null || true
  fi
}
trap resume_gui EXIT

set_order() {
  cp "$SERVICE_FILE" "$BACKUP_DIR/services.json.boot-test-$(date +%s)"
  python3 - "$SERVICE_FILE" <<'PY'
import json
import sys
path = sys.argv[1]
with open(path) as handle:
    data = json.load(handle)
data["_standard"] = ["archivist", "embedding", "mistral5nano"]
with open(path, "w") as handle:
    json.dump(data, handle, indent=2)
    handle.write("\n")
PY
}

health() {
  curl -s -o /dev/null -w '%{http_code}' --max-time 3 "http://127.0.0.1:$1/health" || true
}

echo "[$(date -Is)] BOOT_TEST_START pid=$$ gui_pid=${GUI_PID:-none}"
echo "[$(date -Is)] 60-second grace before stopping services"
sleep 60

if pgrep -f '[b]enchmark_tidepool.py --execute' >/dev/null; then
  echo "BOOT_TEST_FAIL benchmark still running"
  echo FAIL >"$RESULT"
  exit 1
fi

# Pause the stale-snapshot GUI writer only during the critical config/restart window.
if [ -n "$GUI_PID" ]; then
  kill -STOP $GUI_PID 2>/dev/null || true
  echo "[$(date -Is)] GUI writer paused pid=$GUI_PID"
fi
set_order

if ! jq -e '._standard == ["archivist", "embedding", "mistral5nano"]' "$SERVICE_FILE" >/dev/null; then
  echo "BOOT_TEST_FAIL could not set _standard order"
  echo FAIL >"$RESULT"
  exit 1
fi

echo "[$(date -Is)] restarting ai-lab-launcher-api.service"
systemctl --user restart ai-lab-launcher-api.service
rc=$?
if [ "$rc" -ne 0 ]; then
  echo "BOOT_TEST_FAIL systemctl restart rc=$rc"
  echo FAIL >"$RESULT"
  exit 1
fi

start=$(date +%s)
while [ $(( $(date +%s) - start )) -lt 1200 ]; do
  archivist=$(health 8081)
  embedding=$(health 8082)
  main=$(health 8080)
  if [ "$archivist" = 200 ] && [ "$embedding" = 200 ] && [ "$main" = 200 ]; then
    echo "BOOT_TEST_DONE archivist=$archivist embedding=$embedding main=$main elapsed_s=$(( $(date +%s) - start ))"
    echo DONE >"$RESULT"
    curl -sS --max-time 10 http://127.0.0.1:5557/status || true
    echo
    ss -ltnp | grep -E ':(8080|8081|8082)\b' || true
    tmux ls 2>&1 || true
    echo "order_before_gui_resume=$(jq -c ._standard "$SERVICE_FILE")"
    resume_gui
    GUI_PID=""
    sleep 2
    echo "order_after_gui_resume=$(jq -c ._standard "$SERVICE_FILE")"
    exit 0
  fi
  sleep 5
done

echo "BOOT_TEST_FAIL timeout archivist=$archivist embedding=$embedding main=$main"
echo FAIL >"$RESULT"
curl -sS --max-time 10 http://127.0.0.1:5557/status || true
echo
printf '%s\n' '--- archivist log ---'
tail -n 30 /home/allen/ai-lab-launcher/logs/archivist.log 2>/dev/null || true
printf '%s\n' '--- embedding log ---'
tail -n 30 /home/allen/ai-lab-launcher/logs/embedding.log 2>/dev/null || true
printf '%s\n' '--- main log ---'
tail -n 30 /home/allen/ai-lab-launcher/logs/mistral5nano.log 2>/dev/null || true
echo 'Manual fallback: systemctl --user restart ai-lab-launcher-api.service; then curl http://127.0.0.1:8081/health, :8082/health, :8080/health'
exit 1
