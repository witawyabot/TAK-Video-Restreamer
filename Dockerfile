# The source code of this version, without passwords or feeds filled in on this machine
FROM python:3.11-slim-bookworm AS source
COPY . /src/
RUN python /src/utils/make_source.py /src /source.zip

FROM python:3.11-slim-bookworm

# ffmpeg (with SRT), iproute2 (network adapter list in Settings), openssl (RTSPS cert),
# procps (pkill), tzdata, curl/wget for the health check and MediaMTX download
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg curl wget ca-certificates tar openssl certbot iproute2 procps tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/app

# MediaMTX for the build machine's architecture (amd64 / arm64 / armv7)
# The download is checked against its published SHA-256. For another version, also give
# --build-arg MEDIAMTX_SHA256=... (from checksums.sha256 of that release).
ARG MEDIAMTX_VERSION=v1.19.2
ARG MEDIAMTX_SHA256=
ARG TARGETARCH
RUN set -e; \
    arch="${TARGETARCH:-$(dpkg --print-architecture)}"; \
    case "$arch" in \
        amd64) mtx=amd64; sha=f9c601cc303ceca8fad2883917b022882672c5bc56311e92dbceb16e5f20c60c ;; \
        arm64) mtx=arm64; sha=562f419912a8668c18216a9e8c95359ec82fbb754e4a44e2953ef62b98eec688 ;; \
        arm|armhf) mtx=armv7; sha=de0afed5ba33df231a6c3321207b4a906f1da9be7ce8b3efac008928e982ca6d ;; \
        *) echo "Unsupported CPU architecture: $arch" >&2; exit 1 ;; \
    esac; \
    wget -q "https://github.com/bluenviron/mediamtx/releases/download/${MEDIAMTX_VERSION}/mediamtx_${MEDIAMTX_VERSION}_linux_${mtx}.tar.gz" -O /tmp/mtx.tgz; \
    echo "${MEDIAMTX_SHA256:-$sha}  /tmp/mtx.tgz" | sha256sum -c -; \
    tar -xzf /tmp/mtx.tgz -C /opt/app mediamtx; \
    rm /tmp/mtx.tgz; \
    chmod +x /opt/app/mediamtx

# VPN clients for the VPN page (used by the separate "vpn" container in docker-compose.yml).
# OpenVPN and WireGuard come from Debian. ZeroTier and Cloudflare WARP come from their makers;
# if either download fails the image still builds and the VPN page says it isn't installed.
RUN apt-get update && apt-get install -y --no-install-recommends \
        openvpn wireguard-tools iptables gnupg \
    && rm -rf /var/lib/apt/lists/*
RUN set +e; \
    wget -qO- "https://download.zerotier.com/contact%40zerotier.com.gpg" | gpg --dearmor > /usr/share/keyrings/zerotier.gpg \
    && echo "deb [signed-by=/usr/share/keyrings/zerotier.gpg] http://download.zerotier.com/debian/bookworm bookworm main" \
         > /etc/apt/sources.list.d/zerotier.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends zerotier-one \
    || { echo "WARNING: ZeroTier not installed"; rm -f /etc/apt/sources.list.d/zerotier.list; }; \
    rm -rf /var/lib/apt/lists/* /var/lib/zerotier-one/identity.*; \
    true
# Cloudflare WARP (Zero Trust) client - Cloudflare only publishes it for amd64 and arm64
RUN set +e; \
    arch="${TARGETARCH:-$(dpkg --print-architecture)}"; \
    if [ "$arch" = amd64 ] || [ "$arch" = arm64 ]; then \
        wget -qO- https://pkg.cloudflareclient.com/pubkey.gpg | gpg --dearmor > /usr/share/keyrings/cloudflare-warp.gpg \
        && echo "deb [signed-by=/usr/share/keyrings/cloudflare-warp.gpg] https://pkg.cloudflareclient.com/ bookworm main" \
             > /etc/apt/sources.list.d/cloudflare-client.list \
        && apt-get update \
        && apt-get install -y --no-install-recommends cloudflare-warp dbus \
        || { echo "WARNING: Cloudflare WARP not installed"; rm -f /etc/apt/sources.list.d/cloudflare-client.list; }; \
        rm -rf /var/lib/apt/lists/* /var/lib/cloudflare-warp/*; \
    else echo "Cloudflare WARP is not available for $arch"; fi; \
    true

COPY requirements.txt /opt/app/
# Only the runtime packages (the test tools listed after them aren't needed).
# On 32-bit Raspberry Pi OS some packages (greenlet) have no ready-made wheel,
# so a compiler is added for this step only and removed again afterwards.
RUN set -e; \
    sed -n '1,/^# Test dependencies/p' requirements.txt | grep -Ev '^\s*(#|$)' > /tmp/req.txt; \
    if ! pip install --no-cache-dir --prefer-binary -r /tmp/req.txt; then \
        apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev; \
        pip install --no-cache-dir --prefer-binary -r /tmp/req.txt; \
        apt-get purge -y --auto-remove gcc libc6-dev; rm -rf /var/lib/apt/lists/*; \
    fi; \
    rm /tmp/req.txt

COPY main.py vpn_agent.py /opt/app/
COPY app/ /opt/app/app/
COPY shared/ /opt/app/shared/
COPY utils/ /opt/app/utils/
COPY web/ /opt/app/web/
# Default feed/MediaMTX config; copied to /opt/app/config on first start
COPY mediaMTX.yml /opt/app/defaults/mediaMTX.yml
COPY docker/start.sh /opt/app/start.sh
# The web page offers the source code at /source, as the license asks
COPY --from=source /source.zip /opt/app/source.zip
# (the default config ships with no feeds: adapter names differ on every machine)
RUN sed -i 's/\r$//' /opt/app/start.sh /opt/app/defaults/mediaMTX.yml && chmod +x /opt/app/start.sh \
    && sed -i '/# BEGIN MULTICAST PATHS/,/# END MULTICAST PATHS/{//!d}' /opt/app/defaults/mediaMTX.yml \
    && mkdir -p /opt/app/streams /opt/app/logs /opt/app/hls /opt/app/certs /opt/app/data /opt/app/config

# Web UI 3000, RTSP 8554, RTSPS 8555, HLS 8888, SRT 8890/udp, RTMP 1935
# (the compose file uses host networking, so these are informational)
EXPOSE 3000 8554 8555 8888 8890/udp 1935

ENV PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    PORT=3000 \
    SOCKETIO_ASYNC_MODE=threading \
    MEDIAMTX_API_URL=http://127.0.0.1:8889 \
    MEDIAMTX_RTSP_URL=rtsp://127.0.0.1:8554 \
    MEDIAMTX_HLS_URL=http://127.0.0.1:8888 \
    MEDIAMTX_CONFIG_FILE=/opt/app/config/mediaMTX.yml \
    STREAMS_DIR=/opt/app/streams \
    DATA_DIR=/opt/app/data \
    HLS_OUTPUT_DIR=/opt/app/hls \
    LOGS_DIR=/opt/app/logs \
    FFMPEG_LOG_DIR=/opt/app/logs/ffmpeg \
    ACTIVE_CERTS_DIR=/opt/app/certs \
    ADMIN_USERNAME=admin \
    ADMIN_PASSWORD=changeme

HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD curl -skf "https://127.0.0.1:${PORT:-3000}/health" || exit 1

STOPSIGNAL SIGTERM
CMD ["/opt/app/start.sh"]
