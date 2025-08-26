#!/usr/bin/env bash
set -euo pipefail
cd ~/outreach
if docker compose version >/dev/null 2>&1; then
  docker compose down
elif command -v docker-compose >/dev/null 2>&1; then
  docker-compose down
else
  echo "ERROR: Docker Compose not installed" >&2
  exit 1
fi
