#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT_DIR"

if [[ -f .env.local ]]; then
  set -a
  source .env.local
  set +a
fi

echo "[compose]"
docker compose --env-file .env.local -f docker-compose.local.yml ps

echo "[frontend]"
# 자격 증명 없이 401이 와야 정상이다. 200이면 Caddy 기본 인증이 빠진 상태이므로 실패로 본다.
web_status="$(curl -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:8080/)"
if [[ "$web_status" != "401" ]]; then
  echo "web failed: expected 401 without credentials, got ${web_status}" >&2
  exit 1
fi
echo "web ok (basic auth enabled)"

echo "[backend]"
docker compose --env-file .env.local -f docker-compose.local.yml exec -T backend \
  python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health/ready', timeout=5).read()"
echo "backend ok"

echo "[postgres]"
docker compose --env-file .env.local -f docker-compose.local.yml exec -T db \
  pg_isready -U "${POSTGRES_USER:-postgres}" -d "${POSTGRES_DB:-ai_trade_manager}"

echo "[opensearch]"
docker compose --env-file .env.local -f docker-compose.local.yml exec -T opensearch \
  sh -c "curl -fsS http://127.0.0.1:9200 >/dev/null"
echo "opensearch ok"
