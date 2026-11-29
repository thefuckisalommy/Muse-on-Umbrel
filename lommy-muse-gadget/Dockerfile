# syntax=docker/dockerfile:1
# Muse Gadget (Linux Device SDK) as an Umbrel app, built for amd64 and arm64.
# Mirrors upstream's linux/install.sh: a venv with system site packages (for
# apt's dbus/gi bindings), and the daemon runs unprivileged.
# Upstream: https://github.com/facebookincubator/muse-gadget-sdk (Apache-2.0)

FROM debian:bookworm-slim

# Pinned for reproducible builds; bump to pick up upstream changes.
ARG SDK_COMMIT=b139b45064b4dcecf7bfe97e75bc7f99c10c28b6

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    MUSEGADGET_STATE_DIR=/data/state \
    STATUS_PORT=8756

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bluez ca-certificates curl docker.io git \
        python3 python3-dbus python3-gi python3-venv \
    && rm -rf /var/lib/apt/lists/*

RUN python3 -m venv --system-site-packages /opt/musegadget/venv \
    && /opt/musegadget/venv/bin/pip install --no-cache-dir \
        "git+https://github.com/facebookincubator/muse-gadget-sdk@${SDK_COMMIT}#subdirectory=linux"

# gadget: runs Muse's commands. museui: runs the web UI, so Muse can't change
# its own limits. Fixed, unusual IDs avoid clashing with the host's docker GID.
RUN useradd -m -s /bin/bash gadget \
    && groupadd -g 8756 museui \
    && useradd -u 8756 -g museui -M -d /nonexistent -s /usr/sbin/nologin museui

COPY --chmod=0755 entrypoint.sh /entrypoint.sh
COPY --chmod=0644 *.py /opt/musegadget/
RUN python3 -m py_compile /opt/musegadget/*.py

VOLUME ["/data/state", "/data/control"]
EXPOSE 8756
ENTRYPOINT ["/entrypoint.sh"]
