#!/usr/bin/env bash
# =============================================================================
#  Builds a Raspberry Pi SD-card image with Docker and TAK Video Restreamer
#  already installed. Flash it with Raspberry Pi Imager; on first start the Pi
#  loads the restreamer by itself (no internet needed) and the web page comes
#  up on port 3000.
#
#  Run on Linux as root, from the unpacked program package:
#      sudo bash pi-image/build-pi-image.sh
#  Best run on a Raspberry Pi 4/5 with 64-bit Raspberry Pi OS (fast, no emulation).
#  Also works on an Intel/AMD Debian/Ubuntu PC (uses qemu emulation: slower).
#  Needs internet and about 15 GB free disk space.
#
#  Options:
#    --base FILE        use this Raspberry Pi OS Lite 64-bit image (.img or .img.xz)
#                       instead of downloading the latest one
#    --docker-image F   use a saved restreamer image (.tar.gz from
#                       "tak-restreamer export-image") instead of building it
#    --hostname NAME    default host name for the Pi (Raspberry Pi Imager can still change it)
#    --out DIR          where to put the finished image (default: current folder)
#    --keep-work        don't delete the work folder afterwards
# =============================================================================
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HERE="$SRC/pi-image"
BASE_URL="https://downloads.raspberrypi.com/raspios_lite_arm64_latest"
BASE=""; DOCKER_TAR=""; HOSTNAME_SET=""; OUT="$(pwd)"; KEEP=0
APP=/opt/tak-video-restreamer

say()  { printf '%s\n' "$*"; }
step() { printf '\n\e[1m==> %s\e[0m\n' "$*"; }
die()  { printf '\e[31mError:\e[0m %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
    case "$1" in
        --base) BASE=$(readlink -f "$2"); shift 2 ;;
        --docker-image) DOCKER_TAR=$(readlink -f "$2"); shift 2 ;;
        --hostname) HOSTNAME_SET=$2; shift 2 ;;
        --out) OUT=$(readlink -f "$2"); shift 2 ;;
        --keep-work) KEEP=1; shift ;;
        -h|--help) sed -n '2,25p' "$0"; exit 0 ;;
        *) die "Unknown option: $1 (see --help)" ;;
    esac
done

[ "$(id -u)" -eq 0 ] || exec sudo -E bash "$0" "$@"
if [ -n "$HOSTNAME_SET" ] && ! [[ $HOSTNAME_SET =~ ^[A-Za-z0-9-]{1,63}$ ]]; then
    die "Host name: use letters, numbers and - only."
fi
for f in Dockerfile docker-compose.yml docker/start.sh docker/tak-restreamer main.py vpn_agent.py mediaMTX.yml \
         pi-image/tak-restreamer-firstboot.sh pi-image/tak-restreamer-firstboot.service pi-image/tak-restreamer-motd.sh; do
    [ -e "$SRC/$f" ] || die "$f is missing - run this from the full program package."
done
[ -z "$BASE" ] || [ -f "$BASE" ] || die "Base image not found: $BASE"
[ -z "$DOCKER_TAR" ] || [ -f "$DOCKER_TAR" ] || die "Docker image file not found: $DOCKER_TAR"
mkdir -p "$OUT"

HOST_ARCH=$(dpkg --print-architecture)
CROSS=0; [ "$HOST_ARCH" = arm64 ] || CROSS=1

# ------------------------------------------------------------------ tools ---
step "Checking tools"
need=(parted fdisk e2fsprogs dosfstools xz-utils curl util-linux ca-certificates)
missing=()
for p in "${need[@]}"; do dpkg -s "$p" >/dev/null 2>&1 || missing+=("$p"); done
if [ ${#missing[@]} -gt 0 ]; then
    say "Installing: ${missing[*]}"
    apt-get update -qq && apt-get install -y -qq "${missing[@]}" >/dev/null
fi
[ -n "$DOCKER_TAR" ] || command -v docker >/dev/null \
    || die "Docker is needed to build the restreamer program (or pass --docker-image)."
QEMU=""
if [ $CROSS = 1 ]; then
    # ARM emulation: Docker Desktop already provides it; on a plain PC install qemu
    [ -e /proc/sys/fs/binfmt_misc/status ] || mount -t binfmt_misc binfmt_misc /proc/sys/fs/binfmt_misc 2>/dev/null || true
    if ! ls /proc/sys/fs/binfmt_misc 2>/dev/null | grep -q aarch64; then
        say "Installing ARM emulation (qemu)"
        apt-get install -y -qq qemu-user-static binfmt-support >/dev/null || true
        update-binfmts --enable qemu-aarch64 2>/dev/null || true
    fi
    ls /proc/sys/fs/binfmt_misc 2>/dev/null | grep -q aarch64 \
        || die "ARM emulation (qemu-aarch64) is not available on this machine."
    QEMU=$(command -v qemu-aarch64-static || true)
fi

WORK=$(mktemp -d /var/tmp/takimg.XXXXXX)
MNT="$WORK/root"; LOOP1=""; LOOP2=""
cleanup() {
    set +e
    for m in "$MNT/boot/firmware" "$MNT/boot" "$MNT/dev/pts" "$MNT/dev" "$MNT/proc" "$MNT/sys" "$MNT/run" "$MNT"; do
        mountpoint -q "$m" && umount -l "$m"
    done
    [ -n "$LOOP1" ] && losetup -d "$LOOP1" 2>/dev/null
    [ -n "$LOOP2" ] && losetup -d "$LOOP2" 2>/dev/null
    if [ $KEEP = 0 ]; then rm -rf "$WORK"; else say "Work folder kept: $WORK"; fi
}
trap cleanup EXIT
avail=$(df -Pk "$WORK" | awk 'NR==2{print int($4/1048576)}')
[ "$avail" -ge 12 ] || die "Only ${avail} GB free in /var/tmp - about 15 GB is needed."

# ------------------------------------------------- 1. restreamer for arm64 ---
step "1/5  The restreamer program (Docker image for 64-bit ARM)"
TAR="$WORK/tak-video-restreamer-image.tar.gz"
if [ -n "$DOCKER_TAR" ]; then
    case "$DOCKER_TAR" in
        *.gz) cp "$DOCKER_TAR" "$TAR" ;;
        *)    gzip -1 -c "$DOCKER_TAR" > "$TAR" ;;
    esac
    say "Using $DOCKER_TAR"
elif [ $CROSS = 0 ]; then
    docker build -t tak-video-restreamer:latest "$SRC"
    docker save tak-video-restreamer:latest | gzip -1 > "$TAR"
else
    docker buildx version >/dev/null 2>&1 || die "docker buildx is needed to build for ARM on this PC."
    docker buildx build --platform linux/arm64 -t tak-video-restreamer:pi-build --load "$SRC"
    docker save tak-video-restreamer:pi-build | gzip -1 > "$TAR"
fi
TAR_MB=$(( $(stat -c %s "$TAR") / 1048576 ))
say "Program image: ${TAR_MB} MB"

# --------------------------------------------------- 2. Raspberry Pi OS ---
step "2/5  Raspberry Pi OS Lite (64-bit)"
if [ -z "$BASE" ]; then
    BASE="$WORK/base.img.xz"
    url=$(curl -fsSLI -o /dev/null -w '%{url_effective}' "$BASE_URL") || die "Can't reach downloads.raspberrypi.com"
    say "Downloading $(basename "$url")"
    ok=0
    for try in 1 2 3 4 5 6; do
        if curl -fL --progress-bar --retry 5 --retry-all-errors --connect-timeout 30 \
                --speed-limit 1024 --speed-time 60 -C - -o "$BASE" "$url"; then ok=1; break; fi
        say "Download interrupted - resuming (try $try of 6)"; sleep 5
    done
    [ $ok = 1 ] || die "Could not download Raspberry Pi OS. Check the internet connection and run this again."
    if curl -fsSL -o "$WORK/base.sha256" "$url.sha256" 2>/dev/null; then
        want=$(awk '{print $1}' "$WORK/base.sha256"); have=$(sha256sum "$BASE" | awk '{print $1}')
        [ "$want" = "$have" ] || die "The download is damaged (checksum does not match). Try again."
        say "Checksum OK"
    fi
    BASE_NAME=$(basename "$url")
else
    BASE_NAME=$(basename "$BASE")
fi
IMG="$WORK/pi.img"
case "$BASE" in *.xz) xz -dc -T0 "$BASE" > "$IMG" ;; *) cp "$BASE" "$IMG" ;; esac

# room for Docker + the program image (the Pi grows the partition to the whole card on first start)
EXTRA_MB=$(( TAR_MB + 1800 ))
truncate -s +"${EXTRA_MB}M" "$IMG"
echo ', +' | sfdisk -q -N 2 --no-reread "$IMG" >/dev/null 2>&1 || parted -s "$IMG" resizepart 2 100% \
    || die "Could not enlarge the image's main partition."
# One loop device per partition, by offset: works on a PC, in WSL and inside a container
part() { parted -sm "$IMG" unit B print | awk -F: -v n="$1" '$1==n {sub(/B$/,"",$2); sub(/B$/,"",$4); print $2, $4}'; }
read -r P1_START P1_SIZE < <(part 1)
read -r P2_START P2_SIZE < <(part 2)
[ -n "${P2_SIZE:-}" ] || die "Can't read the image's partition table."
LOOP2=$(losetup -f --show -o "$P2_START" --sizelimit "$P2_SIZE" "$IMG")
LOOP1=$(losetup -f --show -o "$P1_START" --sizelimit "$P1_SIZE" "$IMG")
e2fsck -fy "$LOOP2" >/dev/null || true
resize2fs "$LOOP2" >/dev/null
mkdir -p "$MNT"
mount "$LOOP2" "$MNT"
if [ -d "$MNT/boot/firmware" ]; then mount "$LOOP1" "$MNT/boot/firmware"; else mount "$LOOP1" "$MNT/boot"; fi
chroot "$MNT" /bin/true || die "Can't run the Pi's programs on this machine (ARM emulation not working)."
. "$MNT/etc/os-release"
say "Base system: ${PRETTY_NAME:-?} ($BASE_NAME)"

# ------------------------------------------------------- 3. Docker inside ---
step "3/5  Installing Docker into the image"
mount --bind /dev "$MNT/dev"; mount --bind /dev/pts "$MNT/dev/pts"
mount -t proc proc "$MNT/proc"; mount -t sysfs sys "$MNT/sys"; mount -t tmpfs tmpfs "$MNT/run"
cp -a "$MNT/etc/machine-id" "$WORK/machine-id.orig" 2>/dev/null || true
ls "$MNT"/etc/ssh/ssh_host_* > "$WORK/hostkeys.orig" 2>/dev/null || true
mv "$MNT/etc/resolv.conf" "$WORK/resolv.conf.orig" 2>/dev/null || true
cat /etc/resolv.conf > "$MNT/etc/resolv.conf"
printf '#!/bin/sh\nexit 101\n' > "$MNT/usr/sbin/policy-rc.d"; chmod +x "$MNT/usr/sbin/policy-rc.d"
if [ -n "$QEMU" ]; then cp "$QEMU" "$MNT/usr/bin/"; fi

cat > "$MNT/tmp/tak-setup.sh" <<'EOS'
set -e
export DEBIAN_FRONTEND=noninteractive
. /etc/os-release
apt-get update -q
apt-get install -y -q ca-certificates curl gnupg
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc
echo "deb [arch=arm64 signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian ${VERSION_CODENAME} stable" \
    > /etc/apt/sources.list.d/docker.list
apt-get update -q
apt-get install -y -q docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
systemctl enable docker.service containerd.service
apt-get clean
rm -rf /var/lib/apt/lists/*
EOS
chroot "$MNT" /bin/bash /tmp/tak-setup.sh
rm -f "$MNT/tmp/tak-setup.sh"

# --------------------------------------------------- 4. the restreamer ---
step "4/5  Adding TAK Video Restreamer"
mkdir -p "$MNT$APP"/{config,images,data/streams,data/logs,data/hls,data/certs}
items=(Dockerfile docker docker-compose.yml .dockerignore .env.example requirements.txt main.py vpn_agent.py
       app shared utils web mediaMTX.yml install.sh INSTALL-LINUX.md LICENSE NOTICE.md licenses README.md pi-image scripts)
present=(); for i in "${items[@]}"; do [ -e "$SRC/$i" ] && present+=("$i"); done
tar -C "$SRC" --exclude='__pycache__' --exclude='*.pyc' -cf - "${present[@]}" | tar -C "$MNT$APP" -xf -
find "$MNT$APP" -name '*.sh' -exec sed -i 's/\r$//' {} +
cp "$TAR" "$MNT$APP/images/tak-video-restreamer-image.tar.gz"
# settings: every unit gets its own secret key on first start; time zone follows the Pi
cat > "$MNT$APP/.env" <<'EOF'
# TAK Video Restreamer settings (Pi image). Change with care, then: tak-restreamer restart
PORT=3000
ADMIN_USERNAME=admin
# The real password is kept (hashed) in data/admin_password.json once it is set.
ADMIN_PASSWORD=changeme
SECRET_KEY=FIRSTBOOT
TAK_VPN_SUBNET=100.96.0.0/16
AUTO_GENERATE_CERTS=true
EOF
chmod 600 "$MNT$APP/.env"
tr -d '\r' < "$SRC/mediaMTX.yml" \
    | sed '/# BEGIN MULTICAST PATHS/,/# END MULTICAST PATHS/{//!d}' > "$MNT$APP/config/mediaMTX.yml"
sed -e "s|@DIR@|$APP|g" -e "s|@COMPOSE@|docker compose|g" "$SRC/docker/tak-restreamer" | tr -d '\r' \
    > "$MNT/usr/local/bin/tak-restreamer"
chmod 755 "$MNT/usr/local/bin/tak-restreamer"
tr -d '\r' < "$HERE/tak-restreamer-firstboot.sh" > "$MNT/usr/local/sbin/tak-restreamer-firstboot"
chmod 755 "$MNT/usr/local/sbin/tak-restreamer-firstboot"
tr -d '\r' < "$HERE/tak-restreamer-firstboot.service" > "$MNT/etc/systemd/system/tak-restreamer-firstboot.service"
ln -sf /etc/systemd/system/tak-restreamer-firstboot.service \
    "$MNT/etc/systemd/system/multi-user.target.wants/tak-restreamer-firstboot.service"
tr -d '\r' < "$HERE/tak-restreamer-motd.sh" > "$MNT/etc/profile.d/tak-restreamer.sh"
mkdir -p "$MNT/etc/issue.d"
printf 'TAK Video Restreamer: https://\\4:3000\n\n' > "$MNT/etc/issue.d/tak-restreamer.issue"
if [ -n "$HOSTNAME_SET" ]; then
    echo "$HOSTNAME_SET" > "$MNT/etc/hostname"
    sed -i "s/^127\.0\.1\.1.*/127.0.1.1\t$HOSTNAME_SET/" "$MNT/etc/hosts"
fi
echo "Built $(date -u '+%F %T') UTC from $BASE_NAME" > "$MNT$APP/IMAGE-INFO"

# ---------------------------------------------------------- clean up ---
rm -f "$MNT/usr/sbin/policy-rc.d"
if [ -n "$QEMU" ]; then rm -f "$MNT/usr/bin/$(basename "$QEMU")"; fi
rm -f "$MNT/etc/resolv.conf"
if [ -e "$WORK/resolv.conf.orig" ] || [ -L "$WORK/resolv.conf.orig" ]; then
    mv "$WORK/resolv.conf.orig" "$MNT/etc/resolv.conf"
fi
if [ -e "$WORK/machine-id.orig" ]; then cp -a "$WORK/machine-id.orig" "$MNT/etc/machine-id"; fi
# every flashed Pi must make its own SSH keys: remove any created during the build
for k in "$MNT"/etc/ssh/ssh_host_*; do
    if [ -e "$k" ] && ! grep -qxF "$k" "$WORK/hostkeys.orig"; then rm -f "$k"; fi
done
rm -rf "$MNT/root/.bash_history" "$MNT/var/cache/apt/archives/"*.deb
# Imager's settings (user, Wi-Fi, host name, SSH) are applied by cloud-init on first start
if [ -x "$MNT/usr/bin/cloud-init" ]; then INIT_FORMAT=cloudinit-rpi
else INIT_FORMAT=systemd; say "Note: this Raspberry Pi OS has no cloud-init; Imager will use its older setup method."; fi

# ------------------------------------------------------------ 5. package ---
step "5/5  Packing the image"
sync
for m in "$MNT/boot/firmware" "$MNT/boot" "$MNT/dev/pts" "$MNT/dev" "$MNT/proc" "$MNT/sys" "$MNT/run" "$MNT"; do
    mountpoint -q "$m" && umount "$m"
done
e2fsck -fy "$LOOP2" >/dev/null || true
losetup -d "$LOOP1"; LOOP1=""
losetup -d "$LOOP2"; LOOP2=""
NAME="tak-restreamer-pi-$(date +%Y%m%d).img.xz"
EXTRACT_SIZE=$(stat -c %s "$IMG")
EXTRACT_SHA=$(sha256sum "$IMG" | cut -c1-64)
# compress next to the work files, check it, then move it to the output folder
xz -T0 -6 -c "$IMG" > "$WORK/$NAME"
rm -f "$IMG"
xz -t "$WORK/$NAME" || die "The compressed image failed its check."
[ "$(xz -dc "$WORK/$NAME" | sha256sum | cut -c1-64)" = "$EXTRACT_SHA" ] || die "The compressed image does not match the original."
mv "$WORK/$NAME" "$OUT/$NAME"
DL_SHA=$(sha256sum "$OUT/$NAME" | cut -c1-64)
echo "$DL_SHA  $NAME" > "$OUT/$NAME.sha256"
# details for the Raspberry Pi Imager manifest (enables Imager's OS customisation)
cat > "$OUT/$NAME.info" <<EOF
name=$NAME
extract_size=$EXTRACT_SIZE
extract_sha256=$EXTRACT_SHA
image_download_size=$(stat -c %s "$OUT/$NAME")
image_download_sha256=$DL_SHA
init_format=$INIT_FORMAT
release_date=$(date +%F)
base=$BASE_NAME
EOF
step "Done: $OUT/$NAME ($(du -h "$OUT/$NAME" | cut -f1))"
