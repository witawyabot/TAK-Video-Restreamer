#!/bin/bash
# Container entry point: MediaMTX + the web app, run the same way as the
# Windows desktop install (python main.py, threaded), so push outputs, the
# upstream auto-push and the background monitors start at boot.
set -u

APP=/opt/app
CONFIG="${MEDIAMTX_CONFIG_FILE:-$APP/config/mediaMTX.yml}"
RUNTIME=/tmp/mediamtx_runtime.yml
CERTS="${ACTIVE_CERTS_DIR:-$APP/certs}"

mkdir -p "$(dirname "$CONFIG")" "$CERTS" "${STREAMS_DIR:-$APP/streams}" "${DATA_DIR:-$APP/data}" \
         "${HLS_OUTPUT_DIR:-$APP/hls}" "${LOGS_DIR:-$APP/logs}" "${FFMPEG_LOG_DIR:-$APP/logs/ffmpeg}"

# First start: seed the editable feed/MediaMTX config from the image default
if [ ! -s "$CONFIG" ]; then
    echo "No $CONFIG yet - creating it from the default."
    cp "$APP/defaults/mediaMTX.yml" "$CONFIG"
fi

# Self-signed certificate for RTSPS unless one is provided
if [ ! -f "$CERTS/server.crt" ] || [ ! -f "$CERTS/server.key" ]; then
    if [ "${AUTO_GENERATE_CERTS:-true}" = "true" ]; then
        echo "Generating a self-signed certificate for RTSPS..."
        openssl req -x509 -newkey rsa:2048 -keyout "$CERTS/server.key" -out "$CERTS/server.crt" \
            -days 3650 -nodes -subj "/CN=tak-video-restreamer" >/dev/null 2>&1
    fi
fi
chmod 600 "$CERTS/server.key" 2>/dev/null || true

# No SECRET_KEY given: make one and keep it, so sign-ins survive restarts
if [ -z "${SECRET_KEY:-}" ]; then
    KEY="${DATA_DIR:-$APP/data}/secret_key"
    [ -s "$KEY" ] || (umask 077; openssl rand -hex 32 > "$KEY")
    SECRET_KEY="$(tr -d '[:space:]' < "$KEY")"
    export SECRET_KEY
fi

# Runtime copy of the config (the original stays editable from Settings)
export ACTIVE_CERTS_DIR="$CERTS"
python "$APP/utils/mediamtx_runtime.py" "$CONFIG" "$RUNTIME" || { echo "Could not prepare the video server settings." >&2; exit 1; }

echo "Starting MediaMTX..."
"$APP/mediamtx" "$RUNTIME" &
MTX=$!
for _ in $(seq 1 40); do
    kill -0 "$MTX" 2>/dev/null || break
    curl -sf -o /dev/null "http://127.0.0.1:8889/v3/paths/list" && break
    sleep 0.25
done
if ! kill -0 "$MTX" 2>/dev/null; then
    echo "MediaMTX failed to start - another program on this machine may be using its ports" \
         "(8554, 8888, 8889, 8890, 1935). See the messages above." >&2
    exit 1
fi

echo "Starting TAK Video Restreamer web UI on port ${PORT:-3000}..."
cd "$APP"
python main.py &
WEB=$!

shutdown() {
    echo "Shutting down..."
    kill -TERM "$WEB" 2>/dev/null
    for _ in $(seq 1 20); do kill -0 "$WEB" 2>/dev/null || break; sleep 0.25; done
    kill -TERM "$MTX" 2>/dev/null
    pkill -TERM -f ffmpeg 2>/dev/null
    wait 2>/dev/null
    exit 0
}
trap shutdown TERM INT

# If either one stops, stop the container so Docker restarts it cleanly
wait -n "$MTX" "$WEB"
echo "A component exited - restarting the container." >&2
kill -TERM "$WEB" "$MTX" 2>/dev/null
pkill -TERM -f ffmpeg 2>/dev/null
wait 2>/dev/null
exit 1
