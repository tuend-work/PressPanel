#!/usr/bin/env bash
# ==============================================================================
# PressPanel Control Panel Service Runner
# Khởi chạy ứng dụng FastAPI + Uvicorn với cơ chế tự phục hồi môi trường & logging
# ==============================================================================

set -eo pipefail

if [ -d "/opt/presspanel" ]; then
    INSTALL_DIR="/opt/presspanel"
elif [ -d "/opt/presspanel" ]; then
    INSTALL_DIR="/opt/presspanel"
else
    INSTALL_DIR="/opt/presspanel"
fi

cd "$INSTALL_DIR" 2>/dev/null || cd /opt/presspanel 2>/dev/null || cd /opt/presspanel 2>/dev/null || true

mkdir -p /run/php /tmp/lshttpd 2>/dev/null || true

# Đọc cổng cấu hình từ presspanel.conf hoặc wpc.conf (mặc định 8888)
PANEL_PORT=""
if [ -f "$INSTALL_DIR/conf/presspanel.conf" ]; then
    PANEL_PORT=$(grep -E "^port=" "$INSTALL_DIR/conf/presspanel.conf" 2>/dev/null | cut -d'=' -f2 | tr -d ' \r\n' || true)
fi
if [ -z "$PANEL_PORT" ] && [ -f "$INSTALL_DIR/conf/wpc.conf" ]; then
    PANEL_PORT=$(grep -E "^port=" "$INSTALL_DIR/conf/wpc.conf" 2>/dev/null | cut -d'=' -f2 | tr -d ' \r\n' || true)
fi
[ -z "$PANEL_PORT" ] && PANEL_PORT="8888"

# 1. Tìm Python binary trong venv hoặc hệ thống
PY_BIN=""
if [ -x "$INSTALL_DIR/venv/bin/python" ]; then
    PY_BIN="$INSTALL_DIR/venv/bin/python"
elif [ -x "$INSTALL_DIR/venv/bin/python3" ]; then
    PY_BIN="$INSTALL_DIR/venv/bin/python3"
elif [ -x "/opt/presspanel/venv/bin/python" ]; then
    PY_BIN="/opt/presspanel/venv/bin/python"
fi

# 2. Nếu venv không tồn tại hoặc hỏng, tìm python hệ thống
if [ -z "$PY_BIN" ] || ! "$PY_BIN" -c "import sys" &>/dev/null; then
    for py in python3.13 python3.12 python3.11 python3.10 python3.9 python3; do
        if command -v "$py" &>/dev/null; then
            PY_BIN=$(command -v "$py")
            break
        fi
    done
fi

if [ -z "$PY_BIN" ]; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] [FATAL] Không tìm thấy Python 3 trên hệ thống!" >&2
    exit 1
fi

# 3. Kiểm tra uvicorn và fastapi
if ! "$PY_BIN" -c "import uvicorn, fastapi" &>/dev/null; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] [WARN] Thiếu uvicorn hoặc fastapi trong $PY_BIN, đang kiểm tra cài đặt..." >&2
    if [ -x "$INSTALL_DIR/venv/bin/pip" ]; then
        "$INSTALL_DIR/venv/bin/pip" install -r "$INSTALL_DIR/requirements.txt" --quiet 2>/dev/null || true
    fi
fi

echo "[$(date '+%Y-%m-%d %H:%M:%S')] [INFO] Đồng bộ HTTPS / HTTP3 Panel Edge Proxy..."
UVICORN_HOST="0.0.0.0"
UVICORN_PORT="$PANEL_PORT"
UVICORN_SSL="0"
SSL_CERT=""
SSL_KEY=""

if [ -f "$INSTALL_DIR/scripts/panel_proxy.sh" ]; then
    if [ "$EUID" -eq 0 ]; then
        /bin/bash "$INSTALL_DIR/scripts/panel_proxy.sh" sync || true
    elif command -v sudo &>/dev/null; then
        sudo -n /bin/bash "$INSTALL_DIR/scripts/panel_proxy.sh" sync || true
    fi
fi

if [ -f "/run/presspanel/proxy.env" ]; then
    # shellcheck disable=SC1091
    source "/run/presspanel/proxy.env" 2>/dev/null || true
fi

echo "[$(date '+%Y-%m-%d %H:%M:%S')] [INFO] Khởi động PressPanel Server trên ${UVICORN_HOST}:${UVICORN_PORT} (Edge: ${MODE:-direct}, SSL: ${UVICORN_SSL:-0})..."

# 4. Thực thi Uvicorn với exec để systemd quản lý PID trực tiếp
export PYTHONUNBUFFERED=1
export PYTHONPATH="$INSTALL_DIR"
UVICORN_ARGS=(app.main:app --host "$UVICORN_HOST" --port "$UVICORN_PORT" --workers 1 --proxy-headers --forwarded-allow-ips=*)
if [ "${UVICORN_SSL:-0}" = "1" ] && [ -s "${SSL_CERT:-}" ] && [ -s "${SSL_KEY:-}" ]; then
    UVICORN_ARGS+=(--ssl-certfile "$SSL_CERT" --ssl-keyfile "$SSL_KEY")
fi
exec "$PY_BIN" -m uvicorn "${UVICORN_ARGS[@]}"
