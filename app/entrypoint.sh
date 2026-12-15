#!/bin/sh
# entrypoint.sh - Start nginx + uWSGI for voacap-service
#
# Copyright (C) 2026 Open HamClock Backend (OHB) Contributors
# License: GNU Affero General Public License v3.0 (AGPLv3)
# See LICENSE file or <https://www.gnu.org/licenses/agpl-3.0.html>
#

set -e

# Create runtime directories (voacap-slots holds the slot_gate.py lock files)
mkdir -p /run/uwsgi /run/nginx /run/voacap-slots
chmod 1777 /run/voacap-slots

# Patch VOACAP version file to use IONCAP absorption model (I not W).
# This is required for calibration against CSI reference output.
VERSION_FILE="${VOACAP_AREA:-/opt/voacapl/itshfbc}/database/version.w32"
if [ -f "$VERSION_FILE" ]; then
    sed -i 's/Version \([0-9.]*\)W/Version \1I/' "$VERSION_FILE" 2>/dev/null || true
    echo "voacap-service: VOACAP version: $(cat $VERSION_FILE)"
else
    echo "voacap-service: WARNING: version file not found at $VERSION_FILE"
fi

# Validate VOACAP binary is present
VOACAP_BIN="${VOACAP_BIN:-voacapl}"
if ! command -v "$VOACAP_BIN" >/dev/null 2>&1; then
    echo "voacap-service: ERROR: VOACAP binary '$VOACAP_BIN' not found in PATH"
    exit 1
fi
echo "voacap-service: Using VOACAP binary: $(command -v $VOACAP_BIN)"

# Ensure rate limit static assets exist
if [ ! -d /app/static/rate_limit ] || [ -z "$(ls -A /app/static/rate_limit 2>/dev/null)" ]; then
    echo "voacap-service: Pre-generating rate limit watermark images..."
    python3 /app/generate_watermark_images.py /app/static/rate_limit || true
fi

# Concurrency settings (defaults: 4 running, up to 4 more waiting up to 3 s).
#   VOACAP_MAX_CONCURRENT  - VOACAP map calculations at once (slot_gate.py)
#   VOACAP_QUEUE_DEPTH     - extra map requests nginx lets in to wait for a slot
#   VOACAP_QUEUE_WAIT_SECS - longest wait for a slot before the watermark map
# Rollback to the old instant-reject behaviour without a rebuild:
#   VOACAP_QUEUE_DEPTH=0 VOACAP_QUEUE_WAIT_SECS=0
# Keep MAX_CONCURRENT + QUEUE_DEPTH well under uWSGI's processes x threads
# (8 x 2 = 16) so fallback maps and band conditions always find a worker.
VOACAP_MAX_CONCURRENT="${VOACAP_MAX_CONCURRENT:-4}"
VOACAP_QUEUE_DEPTH="${VOACAP_QUEUE_DEPTH:-4}"
export VOACAP_MAX_CONCURRENT VOACAP_QUEUE_DEPTH
export VOACAP_QUEUE_WAIT_SECS="${VOACAP_QUEUE_WAIT_SECS:-3}"
NGINX_MAP_CONNS=$((VOACAP_MAX_CONCURRENT + VOACAP_QUEUE_DEPTH))
echo "voacap-service: ${VOACAP_MAX_CONCURRENT} concurrent VOACAP maps, ${VOACAP_QUEUE_DEPTH} may wait up to ${VOACAP_QUEUE_WAIT_SECS}s (nginx limit_conn ${NGINX_MAP_CONNS})"
sed -i -E "s/limit_conn global_conns [0-9]+;/limit_conn global_conns ${NGINX_MAP_CONNS};/" /app/nginx.conf

# Start uWSGI in background
echo "voacap-service: Starting uWSGI..."
uwsgi --ini /app/uwsgi.ini &
UWSGI_PID=$!

# Wait for socket to appear
for i in $(seq 1 20); do
    [ -S /run/uwsgi/voacap.sock ] && break
    sleep 0.2
done

if [ ! -S /run/uwsgi/voacap.sock ]; then
    echo "voacap-service: ERROR: uWSGI socket did not appear"
    exit 1
fi

echo "voacap-service: Starting nginx..."
exec nginx -c /app/nginx.conf -g "daemon off;"
