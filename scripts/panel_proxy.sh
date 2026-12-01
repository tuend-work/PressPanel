#!/usr/bin/env bash
# ==============================================================================
# PressPanel: panel_proxy.sh - Manage Panel HTTPS, HTTP/3 (QUIC) & Self-Signed SSL
# Runs as root (directly or via sudo) to sync Nginx HTTP/3 edge or Uvicorn SSL.
# ==============================================================================
set -euo pipefail

ACTION="${1:-sync}"
INSTALL_DIR="/opt/presspanel"
CONF_FILE="$INSTALL_DIR/conf/presspanel.conf"
SSL_DIR="/etc/ssl/presspanel"
PANEL_CERT="$SSL_DIR/panel.crt"
PANEL_KEY="$SSL_DIR/panel.key"
RUN_DIR="/run/presspanel"
PROXY_CONF="$INSTALL_DIR/conf/panel_nginx.conf"
PROXY_PID="$RUN_DIR/panel_nginx.pid"
PROXY_ENV="$RUN_DIR/proxy.env"

mkdir -p "$SSL_DIR" "$RUN_DIR" "$INSTALL_DIR/data/ssl" 2>/dev/null || true

read_conf() {
    local key="$1"
    local default="$2"
    local val=""
    if [ -f "$CONF_FILE" ]; then
        val=$(grep -E "^${key}=" "$CONF_FILE" 2>/dev/null | head -n1 | cut -d'=' -f2- | tr -d ' \r\n' || true)
    fi
    echo "${val:-$default}"
}

PANEL_PORT=$(read_conf "port" "8888")
SSL_ENABLED=$(read_conf "ssl" "1")
CFG_CERT=$(read_conf "ssl_cert" "$PANEL_CERT")
CFG_KEY=$(read_conf "ssl_key" "$PANEL_KEY")
PANEL_DOMAIN=$(read_conf "panel_domain" "")

[ -n "$CFG_CERT" ] && PANEL_CERT="$CFG_CERT"
[ -n "$CFG_KEY" ] && PANEL_KEY="$CFG_KEY"

# Resolve default location inside /etc/ssl/presspanel if configured path points to non-existent legacy file
if [ "$PANEL_CERT" = "/opt/presspanel/data/ssl/panel.crt" ] && [ ! -s "$PANEL_CERT" ]; then
    PANEL_CERT="$SSL_DIR/panel.crt"
    PANEL_KEY="$SSL_DIR/panel.key"
fi

ensure_selfsigned_cert() {
    if [ -s "$PANEL_CERT" ] && [ -s "$PANEL_KEY" ]; then
        return 0
    fi
    mkdir -p "$(dirname "$PANEL_CERT")" "$(dirname "$PANEL_KEY")" "$SSL_DIR" 2>/dev/null || true
    # Copy existing selfsigned if present and valid, else generate fresh SAN cert
    local hn ext_ip san_list
    hn=$(hostname -f 2>/dev/null || hostname 2>/dev/null || echo "localhost")
    ext_ip=$(curl -sS --max-time 2 https://api.ipify.org 2>/dev/null || hostname -I 2>/dev/null | awk '{print $1}' || echo "127.0.0.1")
    [ -z "$ext_ip" ] && ext_ip="127.0.0.1"
    san_list="DNS:${hn},DNS:localhost,IP:127.0.0.1"
    if [[ "$ext_ip" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
        san_list="${san_list},IP:${ext_ip}"
    fi
    if [ -n "$PANEL_DOMAIN" ] && [ "$PANEL_DOMAIN" != "$hn" ]; then
        san_list="${san_list},DNS:${PANEL_DOMAIN}"
    fi

    local ext_cfg="/tmp/pp_openssl_san_$$.cnf"
    cat > "$ext_cfg" << EOF
[req]
default_bits = 2048
prompt = no
default_md = sha256
x509_extensions = v3_req
distinguished_name = dn

[dn]
CN = ${PANEL_DOMAIN:-$hn}
O = PressPanel Control Panel

[v3_req]
subjectAltName = ${san_list}
keyUsage = critical, digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
EOF

    openssl req -x509 -nodes -days 3650 -newkey rsa:2048 \
        -keyout "$PANEL_KEY" -out "$PANEL_CERT" -config "$ext_cfg" >/dev/null 2>&1 || \
    openssl req -x509 -nodes -days 3650 -newkey rsa:2048 \
        -subj "/CN=${PANEL_DOMAIN:-$hn}/O=PressPanel" \
        -keyout "$PANEL_KEY" -out "$PANEL_CERT" >/dev/null 2>&1
    rm -f "$ext_cfg" 2>/dev/null || true

    # Mirror to legacy data/ssl & selfsigned paths so everything stays consistent
    cp -f "$PANEL_CERT" "$SSL_DIR/selfsigned.crt" 2>/dev/null || true
    cp -f "$PANEL_KEY" "$SSL_DIR/selfsigned.key" 2>/dev/null || true
    cp -f "$PANEL_CERT" "$INSTALL_DIR/data/ssl/panel.crt" 2>/dev/null || true
    cp -f "$PANEL_KEY" "$INSTALL_DIR/data/ssl/panel.key" 2>/dev/null || true
}

fix_cert_permissions() {
    local p_grp="presspanel"
    id -g presspanel &>/dev/null || p_grp="root"
    chmod 755 "$SSL_DIR" "$INSTALL_DIR/data/ssl" 2>/dev/null || true
    chown root:"$p_grp" "$PANEL_CERT" "$PANEL_KEY" 2>/dev/null || true
    chmod 644 "$PANEL_CERT" 2>/dev/null || true
    chmod 640 "$PANEL_KEY" 2>/dev/null || true
    if [ -f "$INSTALL_DIR/data/ssl/panel.key" ]; then
        chown root:"$p_grp" "$INSTALL_DIR/data/ssl/panel.crt" "$INSTALL_DIR/data/ssl/panel.key" 2>/dev/null || true
        chmod 644 "$INSTALL_DIR/data/ssl/panel.crt" 2>/dev/null || true
        chmod 640 "$INSTALL_DIR/data/ssl/panel.key" 2>/dev/null || true
    fi
}

open_panel_ports() {
    local port="$1"
    if command -v ufw &>/dev/null && ufw status 2>/dev/null | grep -qi "Status: active"; then
        ufw allow "${port}/tcp" >/dev/null 2>&1 || true
        ufw allow "${port}/udp" >/dev/null 2>&1 || true
    fi
    if command -v firewall-cmd &>/dev/null && firewall-cmd --state &>/dev/null; then
        firewall-cmd --permanent --add-port="${port}/tcp" >/dev/null 2>&1 || true
        firewall-cmd --permanent --add-port="${port}/udp" >/dev/null 2>&1 || true
        firewall-cmd --reload >/dev/null 2>&1 || true
    fi
    if command -v iptables &>/dev/null; then
        iptables -C INPUT -p tcp --dport "$port" -j ACCEPT 2>/dev/null || iptables -I INPUT -p tcp --dport "$port" -j ACCEPT 2>/dev/null || true
        iptables -C INPUT -p udp --dport "$port" -j ACCEPT 2>/dev/null || iptables -I INPUT -p udp --dport "$port" -j ACCEPT 2>/dev/null || true
    fi
}

stop_panel_nginx() {
    if [ -f "$PROXY_PID" ]; then
        local pid
        pid=$(cat "$PROXY_PID" 2>/dev/null || true)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            kill -TERM "$pid" 2>/dev/null || true
            sleep 0.5
        fi
        rm -f "$PROXY_PID" 2>/dev/null || true
    fi
    pkill -f "nginx.*panel_nginx.conf" 2>/dev/null || true
}

nginx_has_http3() {
    local bin
    bin=$(command -v nginx || echo "")
    [ -x "$bin" ] || return 1
    "$bin" -V 2>&1 | grep -q "http_v3_module"
}

detect_nginx_user() {
    if id nginx &>/dev/null; then
        echo "nginx"
    elif id www-data &>/dev/null; then
        echo "www-data"
    else
        echo "nobody"
    fi
}

write_proxy_nginx_conf() {
    local port="$1"
    local internal_port="$2"
    local cert="$3"
    local key="$4"
    local ngx_user
    ngx_user=$(detect_nginx_user)
    local server_names="_"
    [ -n "$PANEL_DOMAIN" ] && server_names="${PANEL_DOMAIN} _"

    local mime_inc=""
    if [ -f /etc/nginx/mime.types ]; then
        mime_inc="include /etc/nginx/mime.types;"
    fi

    cat > "$PROXY_CONF" << EOF
user ${ngx_user};
worker_processes auto;
pid ${PROXY_PID};
error_log /var/log/presspanel-proxy-error.log warn;

events {
    worker_connections 2048;
}

http {
    ${mime_inc}
    default_type application/octet-stream;
    sendfile on;
    tcp_nopush on;
    keepalive_timeout 65;

    map \$http_upgrade \$connection_upgrade {
        default upgrade;
        ''      close;
    }

    server {
        listen 0.0.0.0:${port} quic reuseport;
        listen 0.0.0.0:${port} ssl;
        http2 on;
        server_name ${server_names};

        ssl_certificate ${cert};
        ssl_certificate_key ${key};
        ssl_protocols TLSv1.2 TLSv1.3;
        ssl_ciphers HIGH:!aNULL:!MD5;
        ssl_session_cache shared:PP_SSL:10m;
        ssl_session_timeout 1d;

        # Auto-redirect plain HTTP requests hitting HTTPS port -> HTTPS on same host:port
        error_page 497 =307 https://\$http_host\$request_uri;

        # Advertise HTTP/3 (QUIC) support on the panel port
        add_header Alt-Svc 'h3=":${port}"; ma=86400' always;

        client_max_body_size 1024M;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;

        location / {
            proxy_pass http://127.0.0.1:${internal_port};
            proxy_http_version 1.1;
            proxy_set_header Host \$http_host;
            proxy_set_header X-Real-IP \$remote_addr;
            proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto https;
            proxy_set_header Upgrade \$http_upgrade;
            proxy_set_header Connection \$connection_upgrade;
            proxy_buffering off;
        }
    }
}
EOF
    chmod 644 "$PROXY_CONF" 2>/dev/null || true
}

sync_proxy() {
    open_panel_ports "$PANEL_PORT"

    if [ "$SSL_ENABLED" = "1" ] || [ "$SSL_ENABLED" = "true" ] || [ "$SSL_ENABLED" = "yes" ]; then
        ensure_selfsigned_cert
        fix_cert_permissions

        if nginx_has_http3; then
            local internal_port="18888"
            [ "$PANEL_PORT" = "18888" ] && internal_port="18889"

            write_proxy_nginx_conf "$PANEL_PORT" "$internal_port" "$PANEL_CERT" "$PANEL_KEY"
            local ngx_bin
            ngx_bin=$(command -v nginx)
            if "$ngx_bin" -t -c "$PROXY_CONF" >/dev/null 2>&1; then
                if [ -f "$PROXY_PID" ] && kill -0 "$(cat "$PROXY_PID" 2>/dev/null || echo 0)" 2>/dev/null; then
                    "$ngx_bin" -c "$PROXY_CONF" -s reload >/dev/null 2>&1 || {
                        stop_panel_nginx
                        "$ngx_bin" -c "$PROXY_CONF"
                    }
                else
                    stop_panel_nginx
                    "$ngx_bin" -c "$PROXY_CONF"
                fi
                cat > "$PROXY_ENV" << EOF
MODE=nginx_http3
UVICORN_HOST=127.0.0.1
UVICORN_PORT=${internal_port}
UVICORN_SSL=0
PANEL_PORT=${PANEL_PORT}
SSL_CERT=${PANEL_CERT}
SSL_KEY=${PANEL_KEY}
EOF
                chmod 644 "$PROXY_ENV" 2>/dev/null || true
                echo "[+] PressPanel HTTPS + HTTP/3 (Nginx QUIC) active on port ${PANEL_PORT} -> 127.0.0.1:${internal_port}"
                return 0
            fi
        fi

        # Fallback to native Uvicorn HTTPS
        stop_panel_nginx
        cat > "$PROXY_ENV" << EOF
MODE=uvicorn_ssl
UVICORN_HOST=0.0.0.0
UVICORN_PORT=${PANEL_PORT}
UVICORN_SSL=1
PANEL_PORT=${PANEL_PORT}
SSL_CERT=${PANEL_CERT}
SSL_KEY=${PANEL_KEY}
EOF
        chmod 644 "$PROXY_ENV" 2>/dev/null || true
        echo "[+] PressPanel Native HTTPS active on port ${PANEL_PORT} (Self-Signed/Custom SSL)"
    else
        stop_panel_nginx
        cat > "$PROXY_ENV" << EOF
MODE=uvicorn_http
UVICORN_HOST=0.0.0.0
UVICORN_PORT=${PANEL_PORT}
UVICORN_SSL=0
PANEL_PORT=${PANEL_PORT}
SSL_CERT=
SSL_KEY=
EOF
        chmod 644 "$PROXY_ENV" 2>/dev/null || true
        echo "[+] PressPanel HTTP active on port ${PANEL_PORT}"
    fi
}

case "$ACTION" in
    ensure-cert)
        ensure_selfsigned_cert
        fix_cert_permissions
        ;;
    regen-selfsigned)
        rm -f "$PANEL_CERT" "$PANEL_KEY" 2>/dev/null || true
        ensure_selfsigned_cert
        fix_cert_permissions
        sync_proxy
        ;;
    sync|start|reload)
        sync_proxy
        ;;
    stop)
        stop_panel_nginx
        ;;
    *)
        echo "Usage: $0 {sync|start|reload|stop|ensure-cert|regen-selfsigned}"
        exit 1
        ;;
esac
