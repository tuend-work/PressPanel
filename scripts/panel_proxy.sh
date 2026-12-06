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

set_conf_key() {
    local key="$1"
    local val="$2"
    local cf
    for cf in "$CONF_FILE" "$INSTALL_DIR/conf/wpc.conf"; do
        [ -f "$cf" ] || continue
        if grep -qiE "^[[:space:]]*${key}=" "$cf" 2>/dev/null; then
            sed -i -E "s|^[[:space:]]*${key}=.*|${key}=${val}|I" "$cf"
        else
            printf '%s=%s\n' "$key" "$val" >> "$cf"
        fi
        if id presspanel &>/dev/null; then
            chown presspanel:presspanel "$cf" 2>/dev/null || true
        fi
        chmod 600 "$cf" 2>/dev/null || true
    done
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

    local ext_cfg
    ext_cfg=$(mktemp /tmp/pp_openssl_san_XXXXXX.cnf)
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
    local bin v_out
    bin=$(command -v nginx || echo "")
    [ -x "$bin" ] || return 1
    v_out=$("$bin" -V 2>&1 || true)
    [[ "$v_out" == *"http_v3_module"* ]]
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
    local restart_needed=0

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
                local proxy_running=0
                if [ -f "$PROXY_PID" ] && kill -0 "$(cat "$PROXY_PID" 2>/dev/null || echo 0)" 2>/dev/null; then
                    if "$ngx_bin" -c "$PROXY_CONF" -s reload >/dev/null 2>&1; then
                        proxy_running=1
                    else
                        stop_panel_nginx || true
                        if "$ngx_bin" -c "$PROXY_CONF" >/dev/null 2>&1; then
                            proxy_running=1
                        else
                            restart_needed=1
                        fi
                    fi
                else
                    stop_panel_nginx || true
                    if "$ngx_bin" -c "$PROXY_CONF" >/dev/null 2>&1; then
                        proxy_running=1
                    else
                        restart_needed=1
                    fi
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
                if [ "$proxy_running" = "1" ]; then
                    echo "[+] PressPanel HTTPS + HTTP/3 (Nginx QUIC) active on port ${PANEL_PORT} -> 127.0.0.1:${internal_port}"
                else
                    echo "[!] RESTART_REQUIRED=1"
                    echo "[+] PressPanel HTTPS + HTTP/3 configured on port ${PANEL_PORT}; service restart required to bind port."
                fi
                return 0
            fi
        fi

        # Fallback to native Uvicorn HTTPS
        stop_panel_nginx || true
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
        stop_panel_nginx || true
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

open_http80_port() {
    if command -v ufw &>/dev/null && ufw status 2>/dev/null | grep -qi "Status: active"; then
        ufw allow 80/tcp >/dev/null 2>&1 || true
    fi
    if command -v firewall-cmd &>/dev/null && firewall-cmd --state &>/dev/null; then
        firewall-cmd --permanent --add-port=80/tcp >/dev/null 2>&1 || true
        firewall-cmd --reload >/dev/null 2>&1 || true
    fi
    if command -v iptables &>/dev/null; then
        iptables -C INPUT -p tcp --dport 80 -j ACCEPT 2>/dev/null || iptables -I INPUT -p tcp --dport 80 -j ACCEPT 2>/dev/null || true
    fi
}

ensure_certbot() {
    local cb_bin=""
    cb_bin=$(command -v certbot 2>/dev/null || true)
    [ -z "$cb_bin" ] && [ -x /usr/bin/certbot ] && cb_bin="/usr/bin/certbot"
    [ -z "$cb_bin" ] && [ -x /snap/bin/certbot ] && cb_bin="/snap/bin/certbot"
    if [ -z "$cb_bin" ]; then
        echo "[+] Installing Certbot..." >&2
        if command -v apt-get &>/dev/null; then
            DEBIAN_FRONTEND=noninteractive apt-get update -qq >/dev/null 2>&1 || true
            DEBIAN_FRONTEND=noninteractive apt-get install -y certbot >/dev/null 2>&1 || true
        elif command -v dnf &>/dev/null; then
            dnf install -y epel-release >/dev/null 2>&1 || true
            dnf install -y certbot >/dev/null 2>&1 || true
        elif command -v yum &>/dev/null; then
            yum install -y epel-release >/dev/null 2>&1 || true
            yum install -y certbot >/dev/null 2>&1 || true
        fi
        cb_bin=$(command -v certbot 2>/dev/null || true)
        [ -z "$cb_bin" ] && [ -x /usr/bin/certbot ] && cb_bin="/usr/bin/certbot"
        [ -z "$cb_bin" ] && [ -x /snap/bin/certbot ] && cb_bin="/snap/bin/certbot"
    fi
    if [ -z "$cb_bin" ] || [ ! -x "$cb_bin" ]; then
        echo "[-] Certbot is not installed and automatic installation failed." >&2
        return 1
    fi
    echo "$cb_bin"
}

probe_acme_webroot() {
    local domain="$1"
    local webroot="$2"
    [ -n "$domain" ] && [ -n "$webroot" ] || return 1
    mkdir -p "$webroot/.well-known/acme-challenge" 2>/dev/null || return 1
    chmod 755 "$webroot" "$webroot/.well-known" "$webroot/.well-known/acme-challenge" 2>/dev/null || true

    local probe_name="pp-acme-probe-$$-$RANDOM"
    local probe_token="ok-${probe_name}"
    local probe_file="$webroot/.well-known/acme-challenge/$probe_name"
    printf '%s' "$probe_token" > "$probe_file" 2>/dev/null || return 1
    chmod 644 "$probe_file" 2>/dev/null || true

    local resp=""
    resp=$(curl -fsSLk --max-time 5 \
        --resolve "${domain}:80:127.0.0.1" \
        --resolve "${domain}:443:127.0.0.1" \
        "http://${domain}/.well-known/acme-challenge/${probe_name}" 2>/dev/null || true)
    if [ "$resp" != "$probe_token" ]; then
        resp=$(curl -fsS --max-time 5 -H "Host: ${domain}" \
            "http://127.0.0.1/.well-known/acme-challenge/${probe_name}" 2>/dev/null || true)
    fi

    rm -f "$probe_file" 2>/dev/null || true
    [ "$resp" = "$probe_token" ]
}

configure_ols_acme_vhost() {
    local domain="$1"
    local acme_webroot="$2"
    local ols_conf="/usr/local/lsws/conf/httpd_config.conf"
    [ -f "$ols_conf" ] || return 1

    local py_bin="$INSTALL_DIR/venv/bin/python"
    [ -x "$py_bin" ] || py_bin=$(command -v python3 || echo "")
    [ -n "$py_bin" ] || return 1

    local result=""
    result=$("$py_bin" - "$ols_conf" "$domain" "$acme_webroot" << 'PY_OLS_ACME'
import os
import re
import sys

ols_conf, domain, acme_webroot = sys.argv[1:4]
with open(ols_conf, "r", encoding="utf-8", errors="ignore") as f:
    text = f.read()

lines = text.splitlines(keepends=True)

def find_blocks(lines_list, prefix):
    blocks = []
    i = 0
    while i < len(lines_list):
        m = re.match(rf"^\s*{prefix}\s+([^\s{{]+)\s*\{{\s*$", lines_list[i])
        if m:
            name = m.group(1)
            depth = lines_list[i].count("{") - lines_list[i].count("}")
            j = i + 1
            while j < len(lines_list) and depth > 0:
                depth += lines_list[j].count("{") - lines_list[j].count("}")
                j += 1
            blocks.append((name, i, j))
            i = j
        else:
            i += 1
    return blocks

listeners = find_blocks(lines, "listener")
http_listeners = []
for name, start, end in listeners:
    body = "".join(lines[start:end])
    is_secure = re.search(r"^\s*secure\s+1\b", body, re.MULTILINE)
    has_80 = re.search(r"^\s*address\s+\S*:80\b", body, re.MULTILINE)
    if has_80 and not is_secure:
        http_listeners.append((name, start, end))

if not http_listeners:
    for name, start, end in listeners:
        if name in ("Default", "HTTP_80", "HTTP"):
            http_listeners.append((name, start, end))

vhosts = find_blocks(lines, "virtualhost")
vhost_info = {}
for vname, start, end in vhosts:
    body = "".join(lines[start:end])
    vh_root_m = re.search(r"^\s*vhRoot\s+(.+)$", body, re.MULTILINE)
    cfg_m = re.search(r"^\s*configFile\s+(.+)$", body, re.MULTILINE)
    vhost_info[vname] = (
        vh_root_m.group(1).strip() if vh_root_m else "",
        cfg_m.group(1).strip() if cfg_m else "",
    )

for _, start, end in http_listeners:
    for ln in lines[start:end]:
        m = re.match(r"^\s*map\s+([^\s]+)\s+(.+)$", ln)
        if not m:
            continue
        vname, hosts_str = m.group(1), m.group(2)
        if vname == "presspanel_acme":
            continue
        hosts = [h.strip().lower() for h in re.split(r"[\s,]+", hosts_str) if h.strip()]
        if domain.lower() in hosts and vname in vhost_info:
            vh_root, cfg_file = vhost_info[vname]
            if cfg_file and not os.path.isabs(cfg_file):
                cfg_file = os.path.join("/usr/local/lsws", cfg_file)
            if cfg_file and os.path.isfile(cfg_file):
                with open(cfg_file, "r", encoding="utf-8", errors="ignore") as vf:
                    vtext = vf.read()
                doc_m = re.search(r"^\s*docRoot\s+(.+)$", vtext, re.MULTILINE)
                if doc_m:
                    doc_root = doc_m.group(1).strip().replace("$VH_ROOT", vh_root)
                    if os.path.isdir(doc_root):
                        print(f"EXISTING_DOCROOT:{doc_root}")
                        sys.exit(0)

vh_dir = "/usr/local/lsws/conf/vhosts/presspanel_acme"
os.makedirs(vh_dir, exist_ok=True)
os.chmod(vh_dir, 0o755)
vh_conf_path = os.path.join(vh_dir, "vhconf.conf")
vh_conf_body = f"""docRoot                   {acme_webroot}
vhDomain                  {domain}
enableGzip                0
enableBr                  0
indexFiles                index.html

accessControl {{
  allow                   *
}}

context / {{
  type                    null
  location                $DOC_ROOT/
  allow                   *
  addDefaultCharset       off
}}
"""
with open(vh_conf_path, "w", encoding="utf-8") as vf:
    vf.write(vh_conf_body)
os.chmod(vh_conf_path, 0o644)

# Update existing listener maps bottom-up so indices remain valid
for _, start, end in reversed(http_listeners):
    mapped_acme_line = None
    for idx in range(start, end):
        m = re.match(r"^(\s*map\s+presspanel_acme\s+)(.+)$", lines[idx])
        if m:
            mapped_acme_line = idx
            existing_hosts = [h.strip() for h in re.split(r"[\s,]+", m.group(2)) if h.strip()]
            if domain not in existing_hosts:
                existing_hosts.append(domain)
            lines[idx] = f"  map                     presspanel_acme {', '.join(existing_hosts)}\n"
            break
    if mapped_acme_line is None:
        lines.insert(end - 1, f"  map                     presspanel_acme {domain}\n")

if "presspanel_acme" not in vhost_info:
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    lines.append(f"""
virtualhost presspanel_acme {{
  vhRoot                  {acme_webroot}
  configFile              conf/vhosts/presspanel_acme/vhconf.conf
  allowSymbolLink         1
  enableScript            0
  restrained              0
}}
""")

with open(ols_conf, "w", encoding="utf-8") as f:
    f.writelines(lines)
os.chmod(ols_conf, 0o644)
print(f"ACME_DOCROOT:{acme_webroot}")
PY_OLS_ACME
    ) || return 1

    local target_docroot=""
    target_docroot=$(printf '%s\n' "$result" | awk -F: '/^(EXISTING_DOCROOT|ACME_DOCROOT):/{sub(/^[^:]+:/,""); print; exit}')
    [ -n "$target_docroot" ] || target_docroot="$acme_webroot"

    if id lsadm &>/dev/null && [ -d /usr/local/lsws/conf/vhosts/presspanel_acme ]; then
        chown -R lsadm:lsadm /usr/local/lsws/conf/vhosts/presspanel_acme 2>/dev/null || true
    fi

    /usr/local/lsws/bin/lswsctrl reload >/dev/null 2>&1 || systemctl reload lsws >/dev/null 2>&1 || systemctl reload lshttpd >/dev/null 2>&1 || true
    sleep 1
    if ! probe_acme_webroot "$domain" "$target_docroot"; then
        /usr/local/lsws/bin/lswsctrl restart >/dev/null 2>&1 || systemctl restart lsws >/dev/null 2>&1 || systemctl restart lshttpd >/dev/null 2>&1 || true
        sleep 2
        probe_acme_webroot "$domain" "$target_docroot" || return 1
    fi
    echo "$target_docroot"
}

configure_nginx_acme_vhost() {
    local domain="$1"
    local acme_webroot="$2"
    local ngx_bin=""
    ngx_bin=$(command -v nginx 2>/dev/null || true)
    [ -n "$ngx_bin" ] || return 1

    local existing_root=""
    local cf
    for cf in /etc/nginx/conf.d/*.conf /etc/nginx/sites-enabled/*; do
        [ -f "$cf" ] || continue
        [ "$(basename "$cf")" = "00_presspanel_acme.conf" ] && continue
        if grep -qE "server_name[[:space:]].*\b${domain}\b" "$cf" 2>/dev/null; then
            existing_root=$(grep -E "^[[:space:]]*root[[:space:]]+" "$cf" 2>/dev/null | head -n1 | sed -E 's/^[[:space:]]*root[[:space:]]+([^;]+);.*/\1/' | tr -d ' \r\n' || true)
            if [ -n "$existing_root" ] && [ -d "$existing_root" ]; then
                if probe_acme_webroot "$domain" "$existing_root"; then
                    echo "$existing_root"
                    return 0
                fi
            fi
        fi
    done

    local acme_conf="/etc/nginx/conf.d/00_presspanel_acme.conf"
    if [ -f /etc/nginx/nginx.conf ] && ! grep -q "conf.d" /etc/nginx/nginx.conf 2>/dev/null && [ -d /etc/nginx/sites-enabled ]; then
        acme_conf="/etc/nginx/sites-enabled/00_presspanel_acme.conf"
    fi
    mkdir -p "$(dirname "$acme_conf")" 2>/dev/null || true

    local listen_v6=""
    [ -f /proc/net/if_inet6 ] && listen_v6="    listen [::]:80;"

    cat > "$acme_conf" << EOF
server {
    listen 80;
${listen_v6}
    server_name ${domain};

    location ^~ /.well-known/acme-challenge/ {
        root ${acme_webroot};
        allow all;
        default_type "text/plain";
    }

    location / {
        return 302 https://\$host:${PANEL_PORT}\$request_uri;
    }
}
EOF
    chmod 644 "$acme_conf" 2>/dev/null || true

    if ! "$ngx_bin" -t >/dev/null 2>&1; then
        cat > "$acme_conf" << EOF
server {
    listen 80;
    server_name ${domain};

    location ^~ /.well-known/acme-challenge/ {
        root ${acme_webroot};
        allow all;
        default_type "text/plain";
    }

    location / {
        return 302 https://\$host:${PANEL_PORT}\$request_uri;
    }
}
EOF
        "$ngx_bin" -t >/dev/null 2>&1 || return 1
    fi

    "$ngx_bin" -s reload >/dev/null 2>&1 || systemctl reload nginx >/dev/null 2>&1 || systemctl reload openresty >/dev/null 2>&1 || true
    sleep 0.5
    probe_acme_webroot "$domain" "$acme_webroot" || return 1
    echo "$acme_webroot"
}

configure_apache_acme_alias() {
    local domain="$1"
    local acme_webroot="$2"
    local conf_target=""
    if [ -d /etc/apache2/conf-enabled ]; then
        conf_target="/etc/apache2/conf-enabled/presspanel-acme.conf"
    elif [ -d /etc/httpd/conf.d ]; then
        conf_target="/etc/httpd/conf.d/presspanel-acme.conf"
    else
        return 1
    fi

    cat > "$conf_target" << EOF
Alias /.well-known/acme-challenge ${acme_webroot}/.well-known/acme-challenge
<Directory "${acme_webroot}/.well-known/acme-challenge">
    Options None
    AllowOverride None
    Require all granted
</Directory>
EOF
    chmod 644 "$conf_target" 2>/dev/null || true
    systemctl reload apache2 >/dev/null 2>&1 || systemctl reload httpd >/dev/null 2>&1 || true
    sleep 0.5
    probe_acme_webroot "$domain" "$acme_webroot" || return 1
    echo "$acme_webroot"
}

install_certbot_deploy_hook() {
    local hook_dir="/etc/letsencrypt/renewal-hooks/deploy"
    local hook_file="$hook_dir/presspanel-panel-ssl.sh"
    mkdir -p "$hook_dir" 2>/dev/null || true
    cat > "$hook_file" << 'EOF_HOOK'
#!/usr/bin/env bash
set -euo pipefail

CONF_FILE="/opt/presspanel/conf/presspanel.conf"
PANEL_DOM=""
if [ -f "$CONF_FILE" ]; then
    PANEL_DOM=$(grep -E "^panel_domain=" "$CONF_FILE" 2>/dev/null | head -n1 | cut -d'=' -f2- | tr -d ' \r\n' || true)
fi
[ -n "$PANEL_DOM" ] || exit 0

matched=0
for d in ${RENEWED_DOMAINS:-}; do
    if [ "$d" = "$PANEL_DOM" ]; then
        matched=1
        break
    fi
done
[ "$matched" -eq 1 ] || exit 0

if [ -s "${RENEWED_LINEAGE:-}/fullchain.pem" ] && [ -s "${RENEWED_LINEAGE:-}/privkey.pem" ]; then
    mkdir -p /etc/ssl/presspanel /opt/presspanel/data/ssl
    cp -fL "$RENEWED_LINEAGE/fullchain.pem" /etc/ssl/presspanel/panel.crt
    cp -fL "$RENEWED_LINEAGE/privkey.pem" /etc/ssl/presspanel/panel.key
    cp -fL "$RENEWED_LINEAGE/fullchain.pem" /opt/presspanel/data/ssl/panel.crt
    cp -fL "$RENEWED_LINEAGE/privkey.pem" /opt/presspanel/data/ssl/panel.key
    /bin/bash /opt/presspanel/scripts/panel_proxy.sh sync || true
    if [ -f /run/presspanel/proxy.env ] && grep -q "^MODE=uvicorn_ssl$" /run/presspanel/proxy.env 2>/dev/null; then
        systemctl restart presspanel >/dev/null 2>&1 || true
    fi
fi
EOF_HOOK
    chmod 755 "$hook_file" 2>/dev/null || true
}

is_reserved_email() {
    local em
    em=$(echo "${1:-}" | tr '[:upper:]' '[:lower:]' | tr -d ' \r\n')
    [ -z "$em" ] && return 0
    if [[ "$em" =~ ^[^@]+@([^@]+)$ ]]; then
        local edom="${BASH_REMATCH[1]}"
        case "$edom" in
            *.local|*.localhost|*.internal|*.lan|*.home|*.corp|*.invalid|*.test|*.example|localhost|example.com|example.org|example.net)
                return 0
                ;;
        esac
    else
        return 0
    fi
    return 1
}

issue_letsencrypt_cert() {
    local domain="$1"
    local email="${2:-}"
    domain=$(echo "$domain" | tr '[:upper:]' '[:lower:]' | tr -d ' \r\n')
    email=$(echo "$email" | tr -d ' \r\n')

    if [ -z "$domain" ] || ! [[ "$domain" =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*\.[a-z]{2,}$ ]]; then
        echo "[-] A valid public domain name is required for Let's Encrypt." >&2
        exit 1
    fi
    if [[ "$domain" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
        echo "[-] Let's Encrypt does not issue certificates for raw IP addresses." >&2
        exit 1
    fi
    if is_reserved_email "$email"; then
        email=""
    fi

    open_http80_port
    local certbot_bin=""
    certbot_bin=$(ensure_certbot) || exit 1

    local acme_webroot="/var/www/presspanel-acme"
    mkdir -p /var/www "$acme_webroot/.well-known/acme-challenge" 2>/dev/null || true
    chmod 755 /var/www "$acme_webroot" "$acme_webroot/.well-known" "$acme_webroot/.well-known/acme-challenge" 2>/dev/null || true

    local port80_proc=""
    if command -v ss &>/dev/null; then
        port80_proc=$(ss -tlnpH 'sport = :80' 2>/dev/null || ss -tlnH 'sport = :80' 2>/dev/null || true)
    elif command -v lsof &>/dev/null; then
        port80_proc=$(lsof -nP -iTCP:80 -sTCP:LISTEN 2>/dev/null | tail -n +2 || true)
    fi

    local mode_flag=""
    local chosen_webroot=""
    if [ -z "$port80_proc" ]; then
        mode_flag="standalone"
    else
        mode_flag="webroot"
        local server_hint="$port80_proc"
        if ! echo "$server_hint" | grep -qiE "litespeed|lshttpd|openlitespeed|nginx|openresty|apache2|httpd"; then
            local hdr_srv=""
            hdr_srv=$(curl -sSI --max-time 3 http://127.0.0.1/ 2>/dev/null | grep -i '^Server:' | head -n1 || true)
            [ -n "$hdr_srv" ] && server_hint="$hdr_srv"
        fi

        if echo "$server_hint" | grep -qiE "litespeed|lshttpd|openlitespeed"; then
            chosen_webroot=$(configure_ols_acme_vhost "$domain" "$acme_webroot" || true)
        elif echo "$server_hint" | grep -qiE "nginx|openresty"; then
            chosen_webroot=$(configure_nginx_acme_vhost "$domain" "$acme_webroot" || true)
        elif echo "$server_hint" | grep -qiE "apache2|httpd"; then
            chosen_webroot=$(configure_apache_acme_alias "$domain" "$acme_webroot" || true)
        fi

        if [ -z "$chosen_webroot" ]; then
            if [ -f /usr/local/lsws/conf/httpd_config.conf ] && ! echo "$server_hint" | grep -qiE "nginx|openresty|apache2|httpd"; then
                chosen_webroot=$(configure_ols_acme_vhost "$domain" "$acme_webroot" || true)
            elif command -v nginx &>/dev/null && ! echo "$server_hint" | grep -qiE "litespeed|lshttpd|openlitespeed|apache2|httpd"; then
                chosen_webroot=$(configure_nginx_acme_vhost "$domain" "$acme_webroot" || true)
            elif { [ -d /etc/apache2 ] || [ -d /etc/httpd ]; } && ! echo "$server_hint" | grep -qiE "litespeed|lshttpd|openlitespeed|nginx|openresty"; then
                chosen_webroot=$(configure_apache_acme_alias "$domain" "$acme_webroot" || true)
            fi
        fi

        if [ -z "$chosen_webroot" ]; then
            local cand
            for cand in "$acme_webroot" /usr/local/lsws/Example/html /var/www/html /usr/share/nginx/html; do
                [ -d "$cand" ] || continue
                if probe_acme_webroot "$domain" "$cand"; then
                    chosen_webroot="$cand"
                    break
                fi
            done
        fi
        if [ -z "$chosen_webroot" ]; then
            echo "[-] Port 80 is busy (${port80_proc//$'\n'/; }) and HTTP-01 ACME challenge path /.well-known/acme-challenge/ is not reachable for ${domain}." >&2
            exit 1
        fi
    fi

    local cb_args=(certonly --non-interactive --agree-tos --cert-name "$domain" -d "$domain" --keep-until-expiring)
    if [ -n "$email" ]; then
        cb_args+=(-m "$email")
    else
        cb_args+=(--register-unsafely-without-email)
    fi
    if [ "$mode_flag" = "standalone" ]; then
        cb_args+=(--standalone)
    else
        cb_args+=(--webroot -w "$chosen_webroot")
    fi

    echo "[+] Requesting Let's Encrypt certificate for ${domain} (mode: ${mode_flag})..."
    if ! "$certbot_bin" "${cb_args[@]}"; then
        echo "[-] Let's Encrypt issuance failed for ${domain}. Verify DNS A record points to this server and port 80 is reachable from the internet." >&2
        exit 1
    fi

    local le_crt="/etc/letsencrypt/live/${domain}/fullchain.pem"
    local le_key="/etc/letsencrypt/live/${domain}/privkey.pem"
    if [ ! -s "$le_crt" ] || [ ! -s "$le_key" ]; then
        local latest_dir=""
        latest_dir=$(ls -1dt "/etc/letsencrypt/live/${domain}"* 2>/dev/null | head -n1 || true)
        if [ -n "$latest_dir" ]; then
            le_crt="${latest_dir}/fullchain.pem"
            le_key="${latest_dir}/privkey.pem"
        fi
    fi

    if [ ! -s "$le_crt" ] || [ ! -s "$le_key" ]; then
        echo "[-] Certbot completed but certificate files were not found under /etc/letsencrypt/live/${domain}." >&2
        exit 1
    fi

    PANEL_CERT="$SSL_DIR/panel.crt"
    PANEL_KEY="$SSL_DIR/panel.key"
    SSL_ENABLED="1"
    PANEL_DOMAIN="$domain"

    mkdir -p "$SSL_DIR" "$INSTALL_DIR/data/ssl" 2>/dev/null || true
    cp -fL "$le_crt" "$PANEL_CERT"
    cp -fL "$le_key" "$PANEL_KEY"
    cp -fL "$le_crt" "$INSTALL_DIR/data/ssl/panel.crt"
    cp -fL "$le_key" "$INSTALL_DIR/data/ssl/panel.key"

    set_conf_key "ssl" "1"
    set_conf_key "panel_domain" "$domain"
    set_conf_key "servername" "$domain"
    set_conf_key "ssl_cert" "$PANEL_CERT"
    set_conf_key "ssl_key" "$PANEL_KEY"

    install_certbot_deploy_hook
    fix_cert_permissions
    sync_proxy
}

install_custom_cert() {
    local tmp_crt="$1"
    local tmp_key="$2"
    if [ ! -s "$tmp_crt" ] || [ ! -s "$tmp_key" ]; then
        echo "[-] Certificate and private key files are required." >&2
        exit 1
    fi
    if ! openssl x509 -in "$tmp_crt" -noout >/dev/null 2>&1; then
        echo "[-] Invalid X.509 certificate PEM." >&2
        exit 1
    fi
    if ! openssl pkey -in "$tmp_key" -noout >/dev/null 2>&1; then
        echo "[-] Invalid private key PEM." >&2
        exit 1
    fi

    local crt_pub="" key_pub=""
    crt_pub=$(openssl x509 -in "$tmp_crt" -pubkey -noout 2>/dev/null | tr -d ' \r\n' || true)
    key_pub=$(openssl pkey -in "$tmp_key" -pubout 2>/dev/null | tr -d ' \r\n' || true)
    if [ -n "$crt_pub" ] && [ -n "$key_pub" ] && [ "$crt_pub" != "$key_pub" ]; then
        echo "[-] Private key does not match the provided certificate." >&2
        exit 1
    fi

    PANEL_CERT="$SSL_DIR/panel.crt"
    PANEL_KEY="$SSL_DIR/panel.key"
    SSL_ENABLED="1"

    mkdir -p "$SSL_DIR" "$INSTALL_DIR/data/ssl" 2>/dev/null || true
    cp -f "$tmp_crt" "$PANEL_CERT"
    cp -f "$tmp_key" "$PANEL_KEY"
    cp -f "$tmp_crt" "$INSTALL_DIR/data/ssl/panel.crt"
    cp -f "$tmp_key" "$INSTALL_DIR/data/ssl/panel.key"

    set_conf_key "ssl" "1"
    set_conf_key "ssl_cert" "$PANEL_CERT"
    set_conf_key "ssl_key" "$PANEL_KEY"

    fix_cert_permissions
    sync_proxy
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
    issue-le)
        issue_letsencrypt_cert "${2:-}" "${3:-}"
        ;;
    install-custom)
        install_custom_cert "${2:-}" "${3:-}"
        ;;
    sync|start|reload)
        sync_proxy
        ;;
    stop)
        stop_panel_nginx
        ;;
    *)
        echo "Usage: $0 {sync|start|reload|stop|ensure-cert|regen-selfsigned|issue-le <domain> [email]|install-custom <crt> <key>}"
        exit 1
        ;;
esac
