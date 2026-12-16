#!/bin/bash
# First start of a Pi flashed with the TAK Video Restreamer image:
# gives this unit its own secret key, loads the program into Docker and starts it.
# Runs once (tak-restreamer-firstboot.service); if it fails it tries again next boot.
set -u
DIR=/opt/tak-video-restreamer
IMG="$DIR/images/tak-video-restreamer-image.tar.gz"
LOG=/var/log/tak-restreamer-firstboot.log
exec >>"$LOG" 2>&1
echo "=== $(date '+%F %T') TAK Video Restreamer first start"
touch "$DIR/.firstboot-running"
trap 'rm -f "$DIR/.firstboot-running"' EXIT

# 1. A secret key of its own (signs the web page's sign-in cookies)
if grep -q '^SECRET_KEY=FIRSTBOOT$' "$DIR/.env"; then
    key=$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')
    sed -i "s/^SECRET_KEY=FIRSTBOOT\$/SECRET_KEY=$key/" "$DIR/.env"
    echo "Secret key created"
fi

# 2. Docker must be up
for _ in $(seq 1 90); do docker info >/dev/null 2>&1 && break; sleep 2; done
docker info >/dev/null 2>&1 || { echo "Docker is not running"; exit 1; }

# 3. Load the program (shipped inside the image, no internet needed)
if ! docker image inspect tak-video-restreamer:latest >/dev/null 2>&1; then
    [ -f "$IMG" ] || { echo "Missing $IMG"; exit 1; }
    echo "Loading the program into Docker (a few minutes)..."
    gunzip -c "$IMG" | docker load || { echo "docker load failed"; exit 1; }
    if ! docker image inspect tak-video-restreamer:latest >/dev/null 2>&1; then
        docker tag tak-video-restreamer:pi-build tak-video-restreamer:latest || exit 1
    fi
fi
rm -f "$IMG"

# 4. Start it (Docker starts it again on every boot from now on)
cd "$DIR" && docker compose up -d || { echo "docker compose up failed"; exit 1; }
touch "$DIR/.firstboot-done"
echo "=== $(date '+%F %T') done"
