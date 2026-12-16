# Tools for assembling the Raspberry Pi image (used by build-pi-image.ps1 on Windows).
# Runs build-pi-image.sh; ARM emulation comes from Docker Desktop.
FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
        parted fdisk e2fsprogs dosfstools xz-utils curl util-linux ca-certificates gzip \
    && rm -rf /var/lib/apt/lists/*
