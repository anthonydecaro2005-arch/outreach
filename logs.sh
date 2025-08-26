#!/usr/bin/env bash
set -euo pipefail
cd ~/outreach || true
if docker compose version >/dev/null 2>&1; then
  exec docker compose logs -f
elif command -v docker-compose >/dev/null 2>&1; then
  exec docker-compose logs -f
else
  # Fallback: tail a known container name if compose is unavailable
  exec docker logs -f outreach-app
fi
