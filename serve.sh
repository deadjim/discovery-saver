#!/usr/bin/env bash
# Run discovery-saver as a headless web service: feeder + http.server only,
# bound to all interfaces so phones / other machines on the LAN (or Tailnet)
# can load index.html in a browser.
#
# NO authentication, plaintext HTTP. data.json exposes /proc-derived system
# stats and Claude quota percentages — no credentials, no secrets, but assume
# anything on your network can read it.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
PORT="${DISCOVERY_PORT:-8732}"
BIND="${DISCOVERY_BIND:-0.0.0.0}"

cleanup() {
  trap - EXIT INT TERM
  kill -TERM 0 2>/dev/null || true
  sleep 0.2
  kill -KILL 0 2>/dev/null || true
}
trap cleanup EXIT INT TERM
set -m

cd "$HERE"

echo "[discovery] starting feeder (writes data.json once/sec)…"
python3 feeder.py >/tmp/discovery-feeder.log 2>&1 &

echo "[discovery] starting http server on ${BIND}:${PORT}…"
python3 -m http.server "$PORT" --bind "$BIND" >/tmp/discovery-server.log 2>&1 &

# wait for port to bind
for _ in {1..40}; do
  if (echo >/dev/tcp/127.0.0.1/"$PORT") 2>/dev/null; then break; fi
  sleep 0.05
done

echo ""
echo "  open in a browser on any device that can reach this host:"
ip -4 -o addr show 2>/dev/null \
  | awk -v p="$PORT" '$2!="lo"{split($4,a,"/"); printf "    http://%s:%s/\n", a[1], p}'
echo ""
echo "  ctrl-c to stop"
wait
