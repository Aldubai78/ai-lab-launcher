#!/usr/bin/env bash
# verify-reincarnate.sh — read-only post-reincarnation verification.
# Used by the "Reincarnate Doug wake" automation (model-free: runs even if 8080 is down).
# Waits for 8080+8081+8082 to all report 200 (up to WAIT_MAX seconds, default 720),
# then prints health + latest reincarnate log tail + kernel-layer evidence.

h() {
  local c
  c=$(curl -s -m 3 -o /dev/null -w '%{http_code}' "http://127.0.0.1:$1/health" 2>/dev/null)
  echo "${c:-000}"
}

WAIT_MAX=${WAIT_MAX:-720}
i=0
while [ "$i" -lt "$WAIT_MAX" ]; do
  a=$(h 8080); b=$(h 8081); c=$(h 8082)
  if [ "$a" = "200" ] && [ "$b" = "200" ] && [ "$c" = "200" ]; then break; fi
  sleep 5; i=$((i+5))
done

echo "=== reincarnate verify $(date '+%F %T') (waited ${i}s of ${WAIT_MAX}s max) ==="
echo "HEALTH  8080:$a  8081:$b  8082:$c  5557:$(h 5557)"

echo "--- latest reincarnate log (tail -25) ---"
tail -25 "$(ls -t "$HOME"/ai-lab-launcher/logs/reincarnate-doug-*.log 2>/dev/null | head -1)" 2>/dev/null \
  || echo "(no reincarnate log found)"

echo "--- kernel layer (ss bind + /proc cmdline; health-200 alone lied once) ---"
for port in 8080 8081; do
  pid=$(ss -ltnp 2>/dev/null | grep ":$port " | grep -oE 'pid=[0-9]+' | head -1 | cut -d= -f2)
  if [ -n "$pid" ]; then
    echo "port $port -> pid $pid: $(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | head -c 220)"
  else
    echo "port $port -> NO LISTENER"
  fi
done

echo "--- tmux ---"
tmux ls 2>&1

echo "--- GPU memory ---"
nvidia-smi --query-gpu=index,memory.used,memory.free --format=csv,noheader 2>/dev/null
