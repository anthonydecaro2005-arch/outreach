#!/usr/bin/env bash
set -euo pipefail
cd ~/outreach
echo "[start] building + starting…"
if docker compose version >/dev/null 2>&1; then
  docker compose up -d --build
elif command -v docker-compose >/dev/null 2>&1; then
  docker-compose up -d --build
else
  echo "ERROR: Docker Compose not installed" >&2
  exit 1
fi
echo "[start] running. tail logs with:  ~/outreach/logs.sh"
