#!/usr/bin/env bash
set -e
export BRIDGE_HOST="${BRIDGE_HOST:-192.168.2.22}"
export BRIDGE_PORT="${BRIDGE_PORT:-8899}"
export BRIDGE_AUTH_TOKEN="${BRIDGE_AUTH_TOKEN:-$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')}"
export GITHUB_WEBHOOK_SECRET="${GITHUB_WEBHOOK_SECRET:-$(python3 -c 'import secrets; print(secrets.token_hex(24))')}"
export WEBHOOK_WORKSPACE_ROOT="${WEBHOOK_WORKSPACE_ROOT:-$HOME/ai_workspaces}"

echo "=========================================="
echo "UI Access URL : http://${BRIDGE_HOST}:${BRIDGE_PORT}/?token=${BRIDGE_AUTH_TOKEN}"
echo "Webhook Secret: ${GITHUB_WEBHOOK_SECRET}"
echo "=========================================="

exec python3 bridge_server.py
