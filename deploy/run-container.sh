#!/bin/sh
# Deploy fleet-workspace in a hardened Podman/Docker container.
# Usage:
#   FWS_BIND_IP=<TAILNET_IP> FWS_ROOT_HOST=/srv/fleet-workspace ./deploy/run-container.sh
# FWS_BIND_IP must be a private / tailnet address — never bind 0.0.0.0 on a
# public interface. The service itself has no TLS; keep it on a private
# network (e.g. Tailscale) only.
set -eu

ROOT_HOST="${FWS_ROOT_HOST:-/srv/fleet-workspace}"
BIND_IP="${FWS_BIND_IP:?set FWS_BIND_IP to your private/tailnet IP, e.g. <TAILNET_IP>}"
PORT="${FWS_PORT:-18791}"
SEATS="${FWS_SEATS:-coordinator,agent-a,agent-b}"
ADMIN_SEAT="${FWS_ADMIN_SEAT:-coordinator}"
RUNTIME="${CONTAINER_RUNTIME:-podman}"

mkdir -p "$ROOT_HOST/app" "$ROOT_HOST/data" "$ROOT_HOST/state" \
         "$ROOT_HOST/backups" "$ROOT_HOST/config"
cp app/server.py app/admin.py "$ROOT_HOST/app/"
# Non-root uid inside the container owns the data tree; state/ holds token
# hashes and the audit log and must not be world-readable.
chown -R 10001:10001 "$ROOT_HOST" 2>/dev/null || true
chmod 700 "$ROOT_HOST/state"

"$RUNTIME" rm -f fleet-workspace 2>/dev/null || true
"$RUNTIME" run -d --name fleet-workspace --restart=always \
  --cpus=0.5 --memory=512m --user 10001:10001 \
  --security-opt no-new-privileges --cap-drop=ALL --read-only \
  --tmpfs /tmp:size=64m \
  -p "$BIND_IP:$PORT:$PORT" \
  -v "$ROOT_HOST:$ROOT_HOST:Z" \
  -e FWS_ROOT="$ROOT_HOST" -e FWS_HOST=0.0.0.0 -e FWS_PORT="$PORT" \
  -e FWS_SEATS="$SEATS" -e FWS_ADMIN_SEAT="$ADMIN_SEAT" \
  -w "$ROOT_HOST/app" \
  docker.io/library/python:3.12-alpine python3 server.py

sleep 3
"$RUNTIME" ps --format '{{.Names}} {{.Status}}'
"$RUNTIME" logs fleet-workspace 2>&1 | tail -5
curl -s -m 5 "http://$BIND_IP:$PORT/health"; echo
