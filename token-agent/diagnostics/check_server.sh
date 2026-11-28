#!/usr/bin/env bash
# Проверка серверной части цепочки токена АРШИН.
# Запускать на mkair-server-tmn:
#   bash ~/apps/metroCheck/token-agent/diagnostics/check_server.sh
#
# Скрипт только читает. Полный токен не печатает.

set -uo pipefail

TOKEN_DIR="${TOKEN_DIR:-$HOME/SynologyDrive/tokens}"
TOKEN_FILE="$TOKEN_DIR/jwt-arshin-token.json"
PROD_CONTAINER="${PROD_CONTAINER:-metroCheck_backend}"
STG_CONTAINER="${STG_CONTAINER:-metroCheck_backend_stg}"
PROD_HEALTH="${PROD_HEALTH:-http://localhost:8002/health}"
STG_HEALTH="${STG_HEALTH:-http://localhost:9002/health}"

line() { printf '%s\n' "============================================================"; }
section() { printf '\n=== %s ===\n' "$1"; }

HOSTNAME_VALUE="$(hostname 2>/dev/null || cat /etc/hostname 2>/dev/null || echo '?')"
line
echo "ПРОВЕРКА ТОКЕНА АРШИН НА СЕРВЕРЕ"
echo "Дата: $(date -Is)"
echo "Хост: $HOSTNAME_VALUE"
line

section "1. ПАПКА SYNOLOGY"
if [ -d "$TOKEN_DIR" ]; then
    echo "[OK] Папка существует: $TOKEN_DIR"
    ls -la --time-style=long-iso "$TOKEN_DIR" 2>&1 | head -40
else
    echo "[FAIL] Папки нет: $TOKEN_DIR"
fi

section "2. SYNOLOGY DRIVE CLIENT"
if systemctl --user is-active synology-drive.service >/dev/null 2>&1; then
    echo "[OK] synology-drive.service active"
elif pgrep -af -i 'synology|cloud-drive' >/dev/null 2>&1; then
    echo "[OK] процесс Synology Drive найден"
else
    echo "[FAIL] Synology Drive Client не запущен"
fi
pgrep -af -i 'synology|cloud-drive' 2>/dev/null | head -5

section "3. ФАЙЛ ТОКЕНА"
if [ -f "$TOKEN_FILE" ]; then
    stat -c '[OK] %n: %s байт, изменён %y' "$TOKEN_FILE"
    python3 - "$TOKEN_FILE" <<'PY'
import base64, json, sys, time
from datetime import datetime
path = sys.argv[1]
try:
    data = json.load(open(path, encoding="utf-8"))
except Exception as exc:
    print("[FAIL] Не читается JSON: %s" % exc)
    raise SystemExit(0)
token = data.get("token") or ""
updated = data.get("updated_at")
print("[INFO] token preview: %s... (длина %d), source=%s" % (token[:16], len(token), data.get("source")))
if updated:
    age = int(time.time() - updated)
    print("[INFO] updated_at: %s (возраст %d мин)" % (datetime.fromtimestamp(updated).strftime("%Y-%m-%d %H:%M:%S"), age // 60))
try:
    payload = token.split(".")[1].replace("-", "+").replace("_", "/")
    payload += "=" * (4 - len(payload) % 4)
    claims = json.loads(base64.b64decode(payload))
    exp = claims.get("exp")
    if exp:
        left = int(exp - time.time())
        if left > 0:
            print("[OK] JWT действует ещё %d мин" % (left // 60))
        else:
            print("[WARN] JWT истёк %d мин назад" % ((-left) // 60))
except Exception as exc:
    print("[WARN] Не удалось разобрать JWT: %s" % exc)
PY
else
    echo "[WARN] Файла нет: $TOKEN_FILE"
    echo "       Backend переименовывает прочитанный токен в *.used — это нормально."
fi

section "4. АРХИВ .used"
ls -la --time-style=long-iso "$TOKEN_DIR"/*.used* 2>/dev/null | tail -5 || echo "[INFO] .used файлов нет"

section "5. ВИДИМОСТЬ В КОНТЕЙНЕРАХ"
for container in "$PROD_CONTAINER" "$STG_CONTAINER"; do
    if docker ps --format '{{.Names}}' | grep -qx "$container"; then
        echo "[INFO] $container:"
        docker exec "$container" sh -c 'ls -la /shared/tokens 2>/dev/null || echo "нет /shared/tokens"' 2>&1 | head -20
    else
        echo "[INFO] Контейнер не запущен: $container"
    fi
done

section "6. HEALTH BACKEND"
for pair in "prod|$PROD_HEALTH" "staging|$STG_HEALTH"; do
    name="${pair%%|*}"
    url="${pair#*|}"
    echo "[INFO] $name: $url"
    curl -sS --max-time 5 "$url" 2>/dev/null | python3 -c '
import json, sys
try:
    data = json.load(sys.stdin)
except Exception:
    print("  [WARN] health недоступен или не JSON")
    raise SystemExit(0)
systems = data.get("systems", {})
for key in ("arshin_token", "token_agent", "current_job"):
    value = systems.get(key)
    if value is not None:
        print("  %s: %s" % (key, json.dumps(value, ensure_ascii=False)))
' || echo "  [WARN] не удалось получить health"
done

section "7. СВЕЖИЕ СОБЫТИЯ В ЛОГАХ BACKEND"
for container in "$PROD_CONTAINER" "$STG_CONTAINER"; do
    if docker ps --format '{{.Names}}' | grep -qx "$container"; then
        echo "[INFO] $container:"
        docker logs "$container" --since 6h 2>&1 \
            | grep -iE 'token|waiting_for_token|401' \
            | grep -v 'sqlalchemy.engine' \
            | tail -15
    fi
done

section "8. ПРОБНЫЕ ФАЙЛЫ СИНХРОНИЗАЦИИ"
ls -la --time-style=long-iso "$TOKEN_DIR"/_sync_probe_* 2>/dev/null || echo "[INFO] пробных файлов нет"

line
echo "ГОТОВО"
echo "Если файла токена нет: проверьте ПК (diagnose.cmd), затем пробный файл:"
echo "  echo test > \"C:\\Users\\<user>\\SynologyDrive\\...\\tokens\\_sync_probe.txt\""
echo "и через минуту: ls -la $TOKEN_DIR/_sync_probe.txt"
line
