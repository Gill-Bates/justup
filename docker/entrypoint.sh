#!/usr/bin/env bash
#
# docker/entrypoint.sh
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

set -e

# As PID 1 (no --init) an untrapped TERM is ignored, so a stop during setup would end in SIGKILL.
trap 'exit 143' TERM
trap 'exit 130' INT

# Ensure Python output is not lost on crashes/restarts
export PYTHONUNBUFFERED=1
export PYTHONFAULTHANDLER=1
export PYTHONIOENCODING=utf-8

# UTF-8 locale for proper emoji/unicode support in notifications
export LANG=${LANG:-en_US.UTF-8}
export LC_ALL=${LC_ALL:-en_US.UTF-8}

# Reduce risk of OpenBLAS threading issues on small/old hosts
export OPENBLAS_NUM_THREADS=${OPENBLAS_NUM_THREADS:-1}
export OMP_NUM_THREADS=${OMP_NUM_THREADS:-1}

# Build JAVA_TOOL_OPTIONS from customizable env vars (signal-cli memory tuning)
export JAVA_TOOL_OPTIONS="-Dsignal-cli.home=${SIGNAL_DATA_DIR:-/app/data/signal} -Xms${JAVA_XMS:-64m} -Xmx${JAVA_XMX:-256m}"

# ------------------------------------------------------------------
# PUID/PGID Support (LinuxServer.io pattern)
# ------------------------------------------------------------------

PUID=${PUID:-1000}
PGID=${PGID:-1000}

echo "📋 Running with UID=$PUID, GID=$PGID"

# No leading zeros: usermod would read 010001 as 10001 while a string compare would not.
if ! [[ "$PUID" =~ ^[1-9][0-9]*$ && "$PGID" =~ ^[1-9][0-9]*$ ]]; then
    echo "Error: PUID and PGID must be positive integers without leading zeros" >&2
    exit 1
fi

# The web user must never share the identity of the Nmap worker (docker/Dockerfile).
NMAP_UID=$(id -u justup-nmap)
NMAP_GID=$(id -g justup-nmap)
if [ "$PUID" = "$NMAP_UID" ] || [ "$PGID" = "$NMAP_GID" ]; then
    echo "Error: PUID and PGID must differ from the reserved Nmap worker ids $NMAP_UID:$NMAP_GID" >&2
    exit 1
fi

if ! command -v gosu > /dev/null 2>&1; then
    echo "Error: gosu is required to drop privileges" >&2
    exit 1
fi

if [ "$(id -u)" != 0 ]; then
    echo "Error: entrypoint requires root for UID/GID setup" >&2
    exit 1
fi

if [ "$(id -g justup)" != "$PGID" ]; then
    groupmod -o -g "$PGID" justup
fi
if [ "$(id -u justup)" != "$PUID" ]; then
    usermod -o -u "$PUID" justup
fi

VERSION=$(gosu justup python -c "from app.utils.version import get_version; print(get_version())" 2>/dev/null || echo "dev")
echo "=============================================================="
echo "  justUp! v${VERSION}"
echo "  Lightweight Uptime Monitor — done right."
echo "=============================================================="
echo ""

# ------------------------------------------------------------------
# Ensure data directories exist and have correct ownership
# ------------------------------------------------------------------

REQUIRED_DIRS=(/app/data /app/data/sqlite /app/data/tsdb /app/data/pdf_reports /app/data/signal /app/data/geoip)

# Hand the mount over first: with cap_drop ALL, root lacks DAC_OVERRIDE and cannot
# create entries inside a bind mount owned by another UID.
# A changed PUID/PGID must also remap existing files; avoid this scan on normal restarts.
if [ "$(stat -c '%u:%g' /app/data)" != "$PUID:$PGID" ]; then
    # Without DAC_OVERRIDE, root can only enter a foreign 0700 directory after owning it.
    find /app/data -type d -exec chown -h 0:0 {} \;
    chown -R "$PUID:$PGID" /app/data
fi

# Create and inspect as the service user: root cannot search a 0700 mount it just handed over.
for dir in "${REQUIRED_DIRS[@]}"; do
    if ! gosu justup test -d "$dir"; then
        echo "📁 Creating directory: $dir"
        gosu justup mkdir -p "$dir"
    fi
done

# Separate mounts (e.g. the pdf_reports tmpfs) can have their own owner.
foreign_dirs=()
for dir in "${REQUIRED_DIRS[@]}"; do
    owner=$(gosu justup stat -c '%u:%g' "$dir")
    if [ "$owner" != "$PUID:$PGID" ]; then
        foreign_dirs+=("$dir")
    fi
done
if [ "${#foreign_dirs[@]}" -gt 0 ]; then
    chown 0:0 /app/data
    chown "$PUID:$PGID" "${foreign_dirs[@]}"
    chown "$PUID:$PGID" /app/data
fi

# UID/GID remapping must also leave the service home writable.
if [ -d /home/justup ] && [ "$(stat -c '%u:%g' /home/justup)" != "$PUID:$PGID" ]; then
    chown "$PUID:$PGID" /home/justup
fi

if ! gosu justup test -w /app/data; then
    echo "Error: /app/data is not writable by UID=$PUID, GID=$PGID" >&2
    exit 1
fi

# Check if database exists (informational only)
if ! gosu justup test -f /app/data/sqlite/justup.db; then
    echo "📦 First run detected – database will be initialized."
fi

echo ""
echo "🚀 Starting justUp! on ${JUSTUP_HOST:-0.0.0.0}:${JUSTUP_PORT:-8000}"
echo ""

# ------------------------------------------------------------------
# Nmap worker: the only process holding CAP_NET_RAW (UDP scans)
# ------------------------------------------------------------------
# docker/nmap-worker.sh starts it under its own UID with net_raw as the only capability,
# checks readiness, restarts it with bounded backoff and publishes its state in
# /run/justup-nmap.status. A worker failure is logged and never stops the web process,
# which runs below without raw-socket rights.
export JUSTUP_NMAP_SOCKET=${JUSTUP_NMAP_SOCKET:-/run/justup/nmap.sock}
# A stop between the two starts is recorded and applied once both PIDs are known.
pending_stop=""
trap 'pending_stop=1' TERM INT
/usr/local/bin/nmap-worker.sh &
worker_supervisor_pid=$!
echo "🔎 Nmap worker supervisor started (status: ${NMAP_WORKER_STATUS_FILE:-/run/justup-nmap.status})"

gosu justup "$@" &
web_pid=$!
stopping=0
shutdown() {
    trap '' TERM INT
    kill -s TERM "$worker_supervisor_pid" 2>/dev/null || :
    if [ "$1" != EXIT ]; then
        stopping=1
        gosu justup kill -s "$1" "$web_pid" 2>/dev/null || :
    fi
}
trap 'shutdown TERM' TERM
trap 'shutdown INT' INT
# TERM even for an early INT: a background job ignores INT until Python installs its own handler.
[ -z "$pending_stop" ] || shutdown TERM

status=0
wait "$web_pid" || status=$?
if [ "$stopping" -eq 1 ]; then
    status=0
    wait "$web_pid" || status=$?
else
    shutdown EXIT
fi
wait "$worker_supervisor_pid" || :
exit "$status"
