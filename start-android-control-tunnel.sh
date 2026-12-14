#!/usr/bin/env bash
# JR Android Control — one-command backend + HTTPS tunnel (Linux/macOS).
# Put this file in the jr-android-control folder (next to index.html),
# then run:  bash start-android-control-tunnel.sh
# It generates a fresh token, starts backend/server.py, health-checks it,
# then opens a Pinggy HTTPS tunnel in the foreground. Ctrl+C stops both.
set -u
cd "$(dirname "$0")"
PORT="${ANDROID_CONTROL_PORT:-8765}"

if [ ! -f backend/server.py ]; then
  echo "backend/server.py not found — put this script in the jr-android-control folder." >&2
  exit 1
fi

TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
export ANDROID_CONTROL_TOKEN="$TOKEN"
export ANDROID_CONTROL_PORT="$PORT"

python3 backend/server.py &
BACKEND_PID=$!
trap 'kill "$BACKEND_PID" 2>/dev/null' EXIT INT TERM

# Wait for the backend, proving the token works before exposing it.
for _ in $(seq 1 30); do
  if curl -fs -H "Authorization: Bearer $TOKEN" \
       "http://127.0.0.1:$PORT/api/status" >/dev/null 2>&1; then
    break
  fi
  sleep 0.5
done
if ! curl -fs -H "Authorization: Bearer $TOKEN" \
     "http://127.0.0.1:$PORT/api/status" >/dev/null 2>&1; then
  echo "Backend did not come up on port $PORT — is it already running?" >&2
  exit 1
fi

cat <<EOF

Backend is up. In https://jr-android-control.puter.site set:
  Backend URL : the https://....pinggy-free.link address printed below
  Token       : $TOKEN

Then paste the phone's tcp:// address (from Termux) and connect.
Free Pinggy tunnel lasts ~60 minutes. Ctrl+C here stops tunnel + backend.

EOF

ssh -p 443 -o StrictHostKeyChecking=accept-new -o ServerAliveInterval=30 \
  -R0:localhost:"$PORT" free.pinggy.io
