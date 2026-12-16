#!/usr/bin/env bash
# =============================================================================
#  TAK Video Restreamer - installer for Debian-based Linux (Debian, Ubuntu,
#  Raspberry Pi OS, Mint, ...). Runs the restreamer in Docker.
#
#  Usage (from the folder you copied/unzipped):   sudo bash install.sh
#
#  It asks for everything it needs, installs Docker if missing, builds the
#  image, starts it at boot, and adds the "tak-restreamer" command for
#  start / stop / status / logs / update / uninstall.
#  Run it again to change settings or update to a newer copy of the program.
# =============================================================================
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IMAGE="tak-video-restreamer:latest"
CONTAINER="tak-video-restreamer"
CLI="/usr/local/bin/tak-restreamer"
MTX_TCP_PORTS=(8554 8555 8888 1935 8087)   # 8087: CoT relay
MTX_UDP_PORTS=(8890 9993 8087)   # 9993: ZeroTier (VPN page), 8087: CoT relay

# ---------------------------------------------------------------- helpers ---
if [ -t 1 ]; then B=$'\e[1m'; G=$'\e[32m'; Y=$'\e[33m'; R=$'\e[31m'; C=$'\e[36m'; N=$'\e[0m'; else B=; G=; Y=; R=; C=; N=; fi
say()  { printf '%s\n' "$*"; }
info() { printf '%s==>%s %s\n' "$C" "$N" "$*"; }
ok()   { printf '%s  ✔%s %s\n' "$G" "$N" "$*"; }
warn() { printf '%s  !%s %s\n' "$Y" "$N" "$*"; }
die()  { printf '%sError:%s %s\n' "$R" "$N" "$*" >&2; exit 1; }
section() { printf '\n%s%s%s\n' "$B" "$*" "$N"; }

# Read from the terminal even if the script itself was piped in
TTY=/dev/tty
[ -r "$TTY" ] || die "This installer asks questions, so run it from a terminal: sudo bash install.sh"

# ask VAR "Question" "default"
ask() {
    local __var=$1 q=$2 def=${3:-} ans
    if [ -n "$def" ]; then printf '%s [%s]: ' "$q" "$def" >"$TTY"; else printf '%s: ' "$q" >"$TTY"; fi
    IFS= read -r ans <"$TTY" || ans=
    ans="${ans#"${ans%%[![:space:]]*}"}"; ans="${ans%"${ans##*[![:space:]]}"}"
    printf -v "$__var" '%s' "${ans:-$def}"
}
# yes_no "Question" y|n  -> returns 0 for yes
yes_no() {
    local q=$1 def=${2:-y} ans hint="[Y/n]"
    [ "$def" = n ] && hint="[y/N]"
    while true; do
        printf '%s %s: ' "$q" "$hint" >"$TTY"
        IFS= read -r ans <"$TTY" || ans=
        ans=${ans:-$def}
        case "${ans,,}" in y|yes) return 0 ;; n|no) return 1 ;; esac
        say "  Please answer y or n."
    done
}
ask_secret() {   # ask_secret VAR "Question"   (empty allowed)
    local __var=$1 q=$2 a b
    while true; do
        printf '%s: ' "$q" >"$TTY"; IFS= read -rs a <"$TTY" || a=; printf '\n' >"$TTY"
        [ -z "$a" ] && { printf -v "$__var" ''; return; }
        if [ ${#a} -lt 8 ]; then say "  The password must be at least 8 characters."; continue; fi
        if [ "$a" = changeme ]; then say "  Choose something other than the default."; continue; fi
        printf 'Type it again: ' >"$TTY"; IFS= read -rs b <"$TTY" || b=; printf '\n' >"$TTY"
        [ "$a" = "$b" ] && { printf -v "$__var" '%s' "$a"; return; }
        say "  The two passwords don't match - try again."
    done
}

valid_name()  { [[ $1 =~ ^[A-Za-z0-9_.-]{1,64}$ ]] && [[ $1 != *_hls ]]; }
valid_ipv4()  { local IFS=.; local -a o=($1); [[ $1 =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] && (( o[0]<=255 && o[1]<=255 && o[2]<=255 && o[3]<=255 )); }
valid_port()  { [[ $1 =~ ^[0-9]{1,5}$ ]] && (( $1 >= 1 && $1 <= 65535 )); }
valid_host()  { [[ $1 =~ ^[A-Za-z0-9.-]{1,253}(:[0-9]{1,5})?$ ]]; }
ip2int()      { local IFS=.; local -a o=($1); echo $(( (o[0]<<24) + (o[1]<<16) + (o[2]<<8) + o[3] )); }
in_subnet()   { # in_subnet IP CIDR
    local net=${2%/*} bits=${2#*/}
    valid_ipv4 "$1" && valid_ipv4 "$net" && [[ $bits =~ ^[0-9]+$ ]] && (( bits <= 32 )) || return 1
    local mask=$(( bits == 0 ? 0 : (0xFFFFFFFF << (32 - bits)) & 0xFFFFFFFF ))
    (( ($(ip2int "$1") & mask) == ($(ip2int "$net") & mask) ))
}
# "name ip" for each adapter that is up and has an IPv4 address
list_ifaces() {
    ip -o -4 addr show up 2>/dev/null | awk '{split($4,a,"/"); sub(/@.*/,"",$2); print $2, a[1]}' \
        | grep -Ev '^(lo|docker[0-9]*|veth[^ ]*|br-[^ ]*) ' || true
}
port_busy() { # port_busy tcp|udp PORT -> prints the user, returns 0 if in use
    local proto=$1 port=$2 line
    if [ "$proto" = tcp ]; then line=$(ss -Hltnp "sport = :$port" 2>/dev/null | head -1)
    else line=$(ss -Hlunp "sport = :$port" 2>/dev/null | head -1); fi
    [ -n "$line" ] || return 1
    printf '%s' "$(sed -n 's/.*users:((\("[^"]*"\).*/\1/p' <<<"$line" | tr -d '"')"
}
json_escape() { local s=${1//\\/\\\\}; s=${s//\"/\\\"}; printf '%s' "$s"; }

# ---------------------------------------------------------------- checks ----
[ "$(id -u)" -eq 0 ] || exec sudo -E bash "$0" "$@"

section "TAK Video Restreamer - installer"
[ -r /etc/os-release ] || die "Can't tell which Linux this is (/etc/os-release missing)."
# shellcheck disable=SC1091
. /etc/os-release
case " ${ID:-} ${ID_LIKE:-} " in
    *" debian "*|*" ubuntu "*|*" raspbian "*) ok "System: ${PRETTY_NAME:-$ID}" ;;
    *) die "This installer is for Debian-based systems (Debian, Ubuntu, Raspberry Pi OS). Found: ${PRETTY_NAME:-unknown}." ;;
esac
ARCH=$(dpkg --print-architecture)
case "$ARCH" in amd64|arm64|armhf) ok "CPU: $ARCH" ;; *) die "Unsupported CPU architecture: $ARCH (needs amd64, arm64 or armhf)." ;; esac
PI_MODEL=$(tr -d '\0' </proc/device-tree/model 2>/dev/null || true)
if [[ $PI_MODEL == *"Raspberry Pi"* ]]; then
    ok "Hardware: $PI_MODEL"
    case "$(uname -m)" in
        armv6l) die "This Raspberry Pi (Pi 1 / Pi Zero) is too old for the video server. Use a Pi 3, 4, 5 or Zero 2 W." ;;
    esac
    [ "$ARCH" = armhf ] && warn "32-bit Raspberry Pi OS: it works, but the 64-bit version is recommended (faster, better Docker support)."
fi
MEM_MB=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo 2>/dev/null || echo 0)
(( MEM_MB > 0 && MEM_MB < 900 )) && warn "Only ${MEM_MB} MB of memory - it will run, but keep to one or two feeds."
FREE_GB=$(df -Pk /var/lib 2>/dev/null | awk 'NR==2 {print int($4/1048576)}')
[ -n "$FREE_GB" ] && (( FREE_GB < 3 )) && die "Only ${FREE_GB} GB free on the disk/SD card - at least 3 GB is needed."
for f in Dockerfile docker-compose.yml docker/start.sh main.py vpn_agent.py mediaMTX.yml requirements.txt; do
    [ -e "$SRC/$f" ] || die "$f is missing next to install.sh - run the installer from the full program folder."
done
if ! { command -v ip && command -v ss && command -v curl; } >/dev/null 2>&1; then
    info "Installing basic tools..."; apt-get update -qq; apt-get install -y -qq iproute2 curl ca-certificates >/dev/null
fi

# ---------------------------------------------------------------- docker ----
section "1. Docker"
install_docker() {
    info "Installing Docker (this needs an internet connection)..."
    apt-get update -qq
    apt-get install -y -qq ca-certificates curl gnupg >/dev/null
    local distro=debian codename=${VERSION_CODENAME:-}
    case " ${ID:-} ${ID_LIKE:-} " in
        *" ubuntu "*) distro=ubuntu; codename=${UBUNTU_CODENAME:-$codename} ;;
        *" raspbian "*) distro=debian ;;
    esac
    # 32-bit Raspberry Pi OS has its own Docker package source
    [ "${ID:-}" = raspbian ] && [ "$ARCH" = armhf ] && distro=raspbian
    [ "${ID:-}" = debian ] && codename=${VERSION_CODENAME:-$codename}
    if [ -n "$codename" ] && install -m 0755 -d /etc/apt/keyrings \
        && curl -fsSL "https://download.docker.com/linux/$distro/gpg" -o /etc/apt/keyrings/docker.asc \
        && chmod a+r /etc/apt/keyrings/docker.asc \
        && echo "deb [arch=$ARCH signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/$distro $codename stable" \
             > /etc/apt/sources.list.d/docker.list \
        && apt-get update -qq \
        && apt-get install -y -qq docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin >/dev/null; then
        ok "Docker installed from docker.com"
    else
        warn "Docker's own package source didn't work here - using this system's Docker packages instead."
        rm -f /etc/apt/sources.list.d/docker.list
        apt-get update -qq
        apt-get install -y -qq docker.io >/dev/null
        apt-get install -y -qq docker-compose-v2 >/dev/null 2>&1 \
            || apt-get install -y -qq docker-compose-plugin >/dev/null 2>&1 \
            || apt-get install -y -qq docker-compose >/dev/null 2>&1 || true
        ok "Docker installed from $NAME packages"
    fi
    systemctl enable --now docker >/dev/null 2>&1 || service docker start || true
}
if command -v docker >/dev/null 2>&1; then
    ok "Docker is installed ($(docker --version 2>/dev/null | sed 's/,.*//'))"
else
    say "Docker is not installed. The restreamer runs inside Docker."
    yes_no "Install Docker now?" y || die "Docker is required. Install it and run this installer again."
    install_docker
fi
systemctl is-active --quiet docker 2>/dev/null || systemctl start docker 2>/dev/null || service docker start 2>/dev/null || true
docker info >/dev/null 2>&1 || die "Docker is installed but not running. Try: systemctl start docker"
if docker compose version >/dev/null 2>&1; then COMPOSE="docker compose"
elif command -v docker-compose >/dev/null 2>&1; then COMPOSE="docker-compose"
else
    info "Installing Docker Compose..."
    apt-get install -y -qq docker-compose-plugin >/dev/null 2>&1 || apt-get install -y -qq docker-compose-v2 >/dev/null 2>&1 \
        || apt-get install -y -qq docker-compose >/dev/null 2>&1 || true
    if docker compose version >/dev/null 2>&1; then COMPOSE="docker compose"
    elif command -v docker-compose >/dev/null 2>&1; then COMPOSE="docker-compose"
    else die "Docker Compose could not be installed."; fi
fi
ok "Using: $COMPOSE"

# ---------------------------------------------------------------- settings --
section "2. Settings"
ask INSTALL_DIR "Install folder" "/opt/tak-video-restreamer"
[[ $INSTALL_DIR = /* ]] || die "Please give a full path starting with /"
INSTALL_DIR=${INSTALL_DIR%/}

KEEP=0
if [ -f "$INSTALL_DIR/.env" ]; then
    say "An existing install was found in $INSTALL_DIR."
    if yes_no "Keep its settings, feeds and passwords, and just update the program?" y; then KEEP=1; fi
fi

ENV_GET() { { grep -E "^$1=" "$INSTALL_DIR/.env" 2>/dev/null || true; } | tail -1 | cut -d= -f2-; }
FEEDS=()          # "name|address|port|interface"
UP_SERVER=""; UP_GROUP=""; NEW_PW=""; OPEN_FW=0

if [ "$KEEP" = 1 ]; then
    WEB_PORT=$(ENV_GET PORT); WEB_PORT=${WEB_PORT:-3000}
    VPN_SUBNET=$(ENV_GET TAK_VPN_SUBNET); VPN_SUBNET=${VPN_SUBNET:-100.96.0.0/16}
    TZ_SET=$(ENV_GET TZ); TZ_SET=${TZ_SET:-Etc/UTC}
    ok "Keeping the current settings (web port $WEB_PORT)."
else
    # --- web port
    say ""
    say "${B}Web page port${N} - the address people open is https://<this machine>:<port>"
    while true; do
        ask WEB_PORT "Web page port" "3000"
        valid_port "$WEB_PORT" || { say "  Enter a number from 1 to 65535."; continue; }
        if [[ " ${MTX_TCP_PORTS[*]} 8889 8890 " == *" $WEB_PORT "* ]]; then say "  Port $WEB_PORT is used by the video server itself - pick another."; continue; fi
        if who=$(port_busy tcp "$WEB_PORT") && [ "$who" != docker-proxy ] && ! docker ps -q -f "name=^${CONTAINER}$" | grep -q .; then
            say "  Port $WEB_PORT is already used by ${who:-another program} - pick another."; continue
        fi
        break
    done

    # --- VPN
    say ""
    say "${B}VPN network${N} - the network used to reach the upstream servers. The installer"
    say "shows the restreamer's address on it at the end."
    while true; do
        ask VPN_SUBNET "VPN network (CIDR)" "100.96.0.0/16"
        if [[ $VPN_SUBNET =~ ^[0-9.]+/[0-9]{1,2}$ ]] && valid_ipv4 "${VPN_SUBNET%/*}" && (( ${VPN_SUBNET#*/} <= 32 )); then break; fi
        say "  Enter a network like 100.96.0.0/16"
    done
    VPN_IP=""
    while read -r n a; do [ -n "$a" ] && in_subnet "$a" "$VPN_SUBNET" && { VPN_IP=$a; VPN_IF=$n; break; }; done < <(list_ifaces)
    if [ -n "$VPN_IP" ]; then ok "This machine is on that network: $VPN_IP ($VPN_IF)"
    else warn "This machine has no address in $VPN_SUBNET right now (is the VPN connected?). That's OK - it's only used to show the address."; fi

    # --- admin password
    say ""
    say "${B}Admin password${N} for signing in to the web page (user name: admin)."
    say "Press Enter to skip; you'll then be asked to set it the first time you sign in."
    ask_secret NEW_PW "New admin password (at least 8 characters)"

    # --- feeds
    say ""
    say "${B}Video feeds${N} - multicast (or plain UDP) MPEG-TS feeds this machine should receive,"
    say "e.g. a drone sending to 239.1.1.1:5000. You can also add and change feeds later"
    say "in the web page under Settings."
    mapfile -t IFACES < <(list_ifaces)
    if yes_no "Add feeds now?" y; then
        while true; do
            say ""
            while true; do
                ask F_NAME "  Feed name (letters, numbers, - _ .), e.g. drone1" ""
                valid_name "$F_NAME" || { say "  Use 1-64 letters, numbers, - _ or . (not ending in _hls)."; continue; }
                dup=0; for f in "${FEEDS[@]}"; do [ "${f%%|*}" = "$F_NAME" ] && dup=1; done
                [ $dup = 0 ] || { say "  That name is already used."; continue; }
                break
            done
            while true; do
                ask F_ADDR "  Address and port it arrives on, e.g. 239.1.1.1:5000 (use 0.0.0.0:5000 for plain UDP sent to this machine)" ""
                a=${F_ADDR%:*}; p=${F_ADDR##*:}
                [[ $F_ADDR == *:* ]] && valid_ipv4 "$a" && valid_port "$p" || { say "  Enter it as address:port, e.g. 239.1.1.1:5000"; continue; }
                first=${a%%.*}
                if ! { (( first >= 224 && first <= 239 )) || [ "$a" = 0.0.0.0 ]; }; then say "  Use a multicast address (224.x.x.x - 239.x.x.x) or 0.0.0.0."; continue; fi
                if [[ " ${MTX_TCP_PORTS[*]} ${MTX_UDP_PORTS[*]} 8889 $WEB_PORT " == *" $p "* ]]; then say "  Port $p is used by the restreamer itself."; continue; fi
                break
            done
            F_IF=""
            first=${a%%.*}
            if (( first >= 224 && first <= 239 )) && [ ${#IFACES[@]} -gt 0 ]; then
                say "  Which network adapter does it arrive on?"
                say "    0) Let the system choose"
                i=1; for l in "${IFACES[@]}"; do say "    $i) ${l% *}  (${l#* })"; i=$((i+1)); done
                while true; do
                    ask pick "  Choose" "0"
                    [[ $pick =~ ^[0-9]+$ ]] && (( pick <= ${#IFACES[@]} )) && break
                    say "  Enter a number from the list."
                done
                (( pick > 0 )) && { l=${IFACES[$((pick-1))]}; F_IF=${l% *}; }
            fi
            FEEDS+=("$F_NAME|$a|$p|$F_IF")
            ok "Feed $F_NAME: udp $a:$p${F_IF:+ on $F_IF}"
            yes_no "Add another feed?" n || break
        done
    fi

    # --- upstream
    say ""
    say "${B}Upstream server${N} - every feed can be pushed automatically to a parent server as"
    say "  rtsp://SERVER/FEEDNAME/group/GROUPNAME   (video + KLV)"
    if yes_no "Push feeds to an upstream server automatically?" y; then
        while true; do
            ask UP_SERVER "  Upstream server address (add :port if it is not 554)" ""
            UP_SERVER=${UP_SERVER#rtsp://}; UP_SERVER=${UP_SERVER%%/*}
            valid_host "$UP_SERVER" && break
            say "  Enter an address like 10.1.2.3 or server.example.com"
        done
        while true; do
            ask UP_GROUP "  Group name" ""
            valid_name "$UP_GROUP" && break
            say "  Use letters, numbers, - _ or . only."
        done
        ok "Feeds will be pushed to rtsp://$UP_SERVER/<feed>/group/$UP_GROUP"
        ok "CoT received on port 8087 will be forwarded to ${UP_SERVER%%:*}:8087 (change it in the web page)"
    else
        say "  OK - you can set it later in the web page (Live Feeds > Upstream server)."
    fi

    # --- time zone
    say ""
    TZ_DEF=$(timedatectl show -p Timezone --value 2>/dev/null || cat /etc/timezone 2>/dev/null || echo Etc/UTC)
    while true; do
        ask TZ_SET "Time zone (for recording names and logs)" "${TZ_DEF:-Etc/UTC}"
        [ -e "/usr/share/zoneinfo/$TZ_SET" ] || [ "$TZ_SET" = Etc/UTC ] || [ "$TZ_SET" = UTC ] && break
        say "  Unknown time zone - use a name like America/New_York or Etc/UTC."
    done

    # --- firewall
    if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "Status: active"; then
        say ""
        say "The ufw firewall is on. Viewers and senders need these ports open:"
        say "  web $WEB_PORT/tcp, RTSP 8554/tcp, RTSPS 8555/tcp, HLS 8888/tcp, SRT 8890/udp, RTMP 1935/tcp, CoT 8087/tcp+udp, ZeroTier 9993/udp${FEEDS:+, and the feed ports (udp)}"
        yes_no "Open them in ufw?" y && OPEN_FW=1
    fi
fi

# ---------------------------------------------------------------- confirm ---
section "3. Ready to install"
say "  Folder:        $INSTALL_DIR"
say "  Web page:      port $WEB_PORT"
if [ "$KEEP" = 0 ]; then
    say "  Password:      $([ -n "$NEW_PW" ] && echo 'set now' || echo 'asked at first sign-in')"
    say "  Feeds:         $([ ${#FEEDS[@]} -gt 0 ] && printf '%s ' "${FEEDS[@]%%|*}" || echo 'none yet (add them in Settings)')"
    say "  Upstream:      $([ -n "$UP_SERVER" ] && echo "rtsp://$UP_SERVER/<feed>/group/$UP_GROUP" || echo 'not set')"
    say "  VPN network:   $VPN_SUBNET"
    say "  Time zone:     $TZ_SET"
fi
say ""
say "Building the program needs an internet connection the first time (several minutes)."
[ -f "$SRC/tak-video-restreamer-image.tar" ] || [ -f "$SRC/tak-video-restreamer-image.tar.gz" ] \
    && say "A ready-made image file was found next to the installer - it will be used instead (no internet needed)."
yes_no "Install now?" y || die "Cancelled - nothing was changed."

# ---------------------------------------------------------------- install ---
section "4. Installing"
mkdir -p "$INSTALL_DIR"/{config,data/streams,data/logs,data/hls,data/certs}

if [ "$SRC" != "$INSTALL_DIR" ]; then
    info "Copying program files..."
    items=(Dockerfile docker docker-compose.yml .dockerignore .env.example requirements.txt main.py vpn_agent.py app shared utils web mediaMTX.yml install.sh
           LICENSE NOTICE.md licenses README.md INSTALL-LINUX.md pi-image)
    [ -d "$SRC/scripts" ] && items+=(scripts)
    present=(); for i in "${items[@]}"; do [ -e "$SRC/$i" ] && present+=("$i"); done
    # replace code folders cleanly so deleted files don't linger
    for d in app shared utils web docker; do rm -rf "${INSTALL_DIR:?}/$d"; done
    tar -C "$SRC" --exclude='__pycache__' --exclude='*.pyc' -cf - "${present[@]}" | tar -C "$INSTALL_DIR" -xf -
fi
# Files may have come from Windows: make the scripts Unix-style
sed -i 's/\r$//' "$INSTALL_DIR/docker/start.sh" "$INSTALL_DIR/install.sh" 2>/dev/null || true
chmod +x "$INSTALL_DIR/docker/start.sh" "$INSTALL_DIR/install.sh" 2>/dev/null || true
ok "Program files in $INSTALL_DIR"

if [ "$KEEP" = 0 ]; then
    SECRET=$(ENV_GET SECRET_KEY)
    [ -n "$SECRET" ] && [ "$SECRET" != replace-with-a-random-value ] || SECRET=$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')
    umask 077
    cat > "$INSTALL_DIR/.env" <<EOF
# Written by install.sh - run it again to change these.
PORT=$WEB_PORT
ADMIN_USERNAME=admin
# The real password is kept (hashed) in data/admin_password.json once it is set.
ADMIN_PASSWORD=changeme
SECRET_KEY=$SECRET
TZ=$TZ_SET
TAK_VPN_SUBNET=$VPN_SUBNET
AUTO_GENERATE_CERTS=true
EOF
    umask 022
    ok "Settings saved to $INSTALL_DIR/.env"

    # mediaMTX.yml with the feeds entered above
    CFG="$INSTALL_DIR/config/mediaMTX.yml"
    if [ ! -f "$CFG" ] || [ ${#FEEDS[@]} -gt 0 ] || yes_no "Replace the feed list in the existing config with an empty one?" n; then
        base="$CFG"; [ -f "$CFG" ] || base="$SRC/mediaMTX.yml"
        block=$(mktemp)
        { echo "  # BEGIN MULTICAST PATHS"
          for f in "${FEEDS[@]}"; do
              IFS='|' read -r n a p nic <<<"$f"
              src="udp+mpegts://$a:$p"; [ -n "$nic" ] && src="$src?interface=$nic"
              echo "  $n:"; echo "    source: $src"
          done
          echo "  # END MULTICAST PATHS"; } > "$block"
        tmp=$(mktemp)
        tr -d '\r' < "$base" | awk -v bf="$block" '
            /# BEGIN MULTICAST PATHS/ { while ((getline l < bf) > 0) print l; skip=1; next }
            /# END MULTICAST PATHS/   { skip=0; next }
            !skip { print }' > "$tmp"
        grep -q "# BEGIN MULTICAST PATHS" "$tmp" || die "The config template has no feed section - is mediaMTX.yml complete?"
        mv "$tmp" "$CFG"; rm -f "$block"; chmod 644 "$CFG"
        ok "Feeds written to $CFG"
    fi

    # upstream server
    if [ -n "$UP_SERVER" ]; then
        printf '{\n  "server": "%s",\n  "group": "%s",\n  "enabled": true,\n  "cot_enabled": true,\n  "cot_port": 8087\n}\n' \
            "$(json_escape "$UP_SERVER")" "$(json_escape "$UP_GROUP")" > "$INSTALL_DIR/data/upstream.json"
        ok "Upstream server saved"
    fi

    if [ "$OPEN_FW" = 1 ]; then
        ufw allow "$WEB_PORT/tcp" >/dev/null; for p in "${MTX_TCP_PORTS[@]}"; do ufw allow "$p/tcp" >/dev/null; done
        for p in "${MTX_UDP_PORTS[@]}"; do ufw allow "$p/udp" >/dev/null; done
        for f in "${FEEDS[@]}"; do IFS='|' read -r _ _ p _ <<<"$f"; ufw allow "$p/udp" >/dev/null; done
        ok "Firewall ports opened"
    fi
fi

cd "$INSTALL_DIR"
if [ -f "$SRC/tak-video-restreamer-image.tar.gz" ]; then
    info "Loading the ready-made image..."; gunzip -c "$SRC/tak-video-restreamer-image.tar.gz" | docker load
elif [ -f "$SRC/tak-video-restreamer-image.tar" ]; then
    info "Loading the ready-made image..."; docker load -i "$SRC/tak-video-restreamer-image.tar"
else
    info "Building the program image (first time takes several minutes)..."
    $COMPOSE build || die "The build failed - see the messages above (it needs internet access to download its parts)."
fi
ok "Image ready"

if [ -n "$NEW_PW" ]; then
    info "Saving the admin password..."
    NEWPW="$NEW_PW" docker run --rm --network none -e NEWPW -e DATA_DIR=/opt/app/data \
        -v "$INSTALL_DIR/data:/opt/app/data" "$IMAGE" \
        python -c "import os,sys; from app.auth import set_admin_password; e=set_admin_password(os.environ['NEWPW']); print(e or 'ok'); sys.exit(1 if e else 0)" \
        >/dev/null 2>&1 && ok "Admin password set" || warn "Could not save the password - you'll be asked to set it at first sign-in."
    unset NEW_PW
fi

info "Starting..."
$COMPOSE up -d --remove-orphans
for i in $(seq 1 60); do
    curl -skf -o /dev/null "https://127.0.0.1:$WEB_PORT/health" 2>/dev/null && break
    sleep 2
done
curl -skf -o /dev/null "https://127.0.0.1:$WEB_PORT/health" 2>/dev/null && ok "TAK Video Restreamer is running" \
    || warn "It hasn't answered yet - check with: tak-restreamer logs"

# ---------------------------------------------------------------- CLI -------
sed -e "s|@DIR@|$INSTALL_DIR|g" -e "s|@COMPOSE@|$COMPOSE|g" "$INSTALL_DIR/docker/tak-restreamer" | tr -d '\r' > "$CLI"
chmod 755 "$CLI"
ok "Control command installed: tak-restreamer"

# ---------------------------------------------------------------- done ------
section "Done!"
VPN_SUBNET=${VPN_SUBNET:-100.96.0.0/16}
best=""; others=()
while read -r n a; do
    [ -n "$a" ] || continue
    if [ -z "$best" ] && in_subnet "$a" "$VPN_SUBNET"; then best="https://$a:$WEB_PORT"; else others+=("https://$a:$WEB_PORT  ($n)"); fi
done < <(list_ifaces)
if [ -n "$best" ]; then say "  Open on the VPN:  ${B}$best${N}"; fi
for o in "${others[@]}"; do say "  Also:             $o"; done
say "  On this machine:  https://localhost:$WEB_PORT"
say ""
say "  Sign in as ${B}admin${N} with $([ "$KEEP" = 1 ] && echo 'your current password' || ([ -f "$INSTALL_DIR/data/admin_password.json" ] && echo 'the password you just chose' || echo "${B}changeme${N} - you'll be asked to choose a new one"))."
say ""
say "  To connect a VPN (WireGuard, OpenVPN, ZeroTier or Cloudflare WARP), open the"
say "  ${B}VPN${N} page in the web page and paste its configuration."
say ""
say "  It starts automatically when this machine boots. Useful commands:"
say "    tak-restreamer status | logs | restart | stop | start | url | update | uninstall"
