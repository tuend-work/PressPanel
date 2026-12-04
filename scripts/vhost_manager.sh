#!/usr/bin/env bash
# ==============================================================================
# PressPanel: vhost_manager.sh - Quản lý Vhost OpenLiteSpeed / Nginx & Let's Encrypt
# Được thực thi an toàn bởi C Gatekeeper SUID: /opt/presspanel/bin/vhost
# ==============================================================================

set -uo pipefail

ACTION="${1:-}"
USERNAME="${2:-}"
DOMAIN="${3:-}"
WEBSERVER="${4:-ols}"
PHP_VER="${5:-8.2}"
HOSTING_USER="${6:-$USERNAME}"
CAGE_RUNTIME_MODE="${7:-}"

if [ -d "/opt/presspanel" ]; then
    PRESSPANEL_DIR="/opt/presspanel"
else
    PRESSPANEL_DIR="/opt/presspanel"
fi
WPC_DIR="$PRESSPANEL_DIR"

# 1. Đảm bảo Linux user tồn tại trên hệ thống (Khóa SSH bằng nologin)
ensure_linux_user() {
    local u="$1"
    local h_user="${2:-$u}"
    local nologin_shell="/usr/sbin/nologin"
    [ -x "$nologin_shell" ] || nologin_shell="/sbin/nologin"
    [ -x "$nologin_shell" ] || nologin_shell="/bin/false"

    if ! id "$u" &>/dev/null; then
        echo "[+] Tao Linux user $u cho website (khoa SSH: $nologin_shell)..."
        useradd -m -s "$nologin_shell" "$u" 2>/dev/null || true
    else
        # Dam bao user ton tai cung bi khoa SSH login
        usermod -s "$nologin_shell" "$u" 2>/dev/null || true
    fi

    # Neu la website con thuoc Hosting User, them vao group cua Hosting User
    if [ -n "$h_user" ] && [ "$h_user" != "$u" ]; then
        getent group "$h_user" &>/dev/null || groupadd "$h_user" 2>/dev/null || true
        usermod -a -G "$h_user" "$u" 2>/dev/null || true
    fi
}

resolve_cage_runtime_mode() {
    local mode="${CAGE_RUNTIME_MODE:-}"
    if [ -z "$mode" ] && [ -d "$WPC_DIR/conf" ]; then
        for cfg in "$WPC_DIR/conf/presspanel.conf" "$WPC_DIR/conf/wpc.conf"; do
            if [ -f "$cfg" ]; then
                local m_line
                m_line=$(grep -E '^[[:space:]]*cage_runtime_mode[[:space:]]*=' "$cfg" 2>/dev/null | tail -n 1 | cut -d'=' -f2- | tr -d '[:space:]"\x27')
                if [ "$m_line" = "strict" ] || [ "$m_line" = "compat" ]; then
                    mode="$m_line"
                    break
                fi
            fi
        done
    fi
    if [ -z "$mode" ] && [ -f "$WPC_DIR/data/panel.db" ] && command -v python3 &>/dev/null; then
        mode=$(python3 - "$WPC_DIR/data/panel.db" <<'PYEOF' 2>/dev/null || true
import sqlite3, sys
try:
    c = sqlite3.connect(sys.argv[1])
    r = c.execute("SELECT value FROM system_settings WHERE key='cage_runtime_mode' LIMIT 1").fetchone()
    if not r:
        r = c.execute("SELECT value FROM settings WHERE key='cage_runtime_mode' LIMIT 1").fetchone()
    if r and r[0] in ('strict', 'compat'):
        print(r[0])
except Exception:
    pass
PYEOF
)
    fi
    [ -z "$mode" ] && mode="strict"
    if [ "$mode" = "strict" ]; then
        local has_bwrap=0 has_ns=0
        command -v bwrap &>/dev/null && has_bwrap=1
        if [ -r /proc/self/ns/mnt ] && [ -e /proc/sys/user/max_user_namespaces ]; then
            local max_ns
            max_ns=$(cat /proc/sys/user/max_user_namespaces 2>/dev/null || echo 0)
            if [ "${max_ns:-0}" -gt 0 ] 2>/dev/null; then
                if [ "$(id -u)" -eq 0 ] && command -v unshare &>/dev/null; then
                    unshare --mount true 2>/dev/null && has_ns=1
                else
                    has_ns=1
                fi
            fi
        fi
        if [ "$has_bwrap" -eq 0 ] && [ "$has_ns" -eq 0 ]; then
            echo "compat"
            return
        fi
    fi
    echo "$mode"
}

apply_acl_or_group_access() {
    local path="$1"
    local u="$2"
    local h_user="${3:-$u}"
    local mode="${4:-compat}"
    [ -e "$path" ] || return 0
    if [ "$mode" = "strict" ] && command -v setfacl &>/dev/null; then
        for svc_u in presspanel wpc nobody www-data; do
            id "$svc_u" &>/dev/null && setfacl -m "u:${svc_u}:rx" "$path" 2>/dev/null || true
        done
        if [ -n "$h_user" ] && [ "$h_user" != "$u" ]; then
            setfacl -m "u:${h_user}:rwx" "$path" 2>/dev/null || true
        fi
    fi
}

# Cấu hình PHP cho OpenLiteSpeed: Hỗ trợ linh hoạt cả Native LSPHP, FastCGI Bridge (cho PHP cũ như 5.6), và Fallback
setup_ols_vhost_php() {
    local domain="$1"
    local username="$2"
    local php_ver="$3"
    local hosting_user="$4"
    local vh_conf="$5"

    local php_num
    php_num=$(echo "$php_ver" | tr -d '.')
    local lsphp_bin="/usr/local/lsws/lsphp${php_num}/bin/lsphp"

    # 1. Nếu chưa có binary LSPHP, thử tự động cài đặt qua apt
    if [ ! -x "$lsphp_bin" ]; then
        if command -v apt-get &>/dev/null; then
            apt-get update -qq 2>/dev/null || true
            apt-get install -y "lsphp${php_num}" "lsphp${php_num}-common" "lsphp${php_num}-mysql" "lsphp${php_num}-opcache" "lsphp${php_num}-curl" 2>/dev/null || true
        fi
    fi

    # Xóa block extprocessor và scripthandler cũ trong vhconf.conf nếu đã có
    sed -i '/extprocessor[[:space:]]\+[^[:space:]]\+[[:space:]]*{/,/^[[:space:]]*}/d' "$vh_conf" 2>/dev/null || true
    sed -i '/scripthandler[[:space:]]*{/,/^[[:space:]]*}/d' "$vh_conf" 2>/dev/null || true

    # 2. Kiểm tra nếu có binary LSPHP native của OLS
    if [ -x "$lsphp_bin" ]; then
        echo "[+] Su dung Native LSPHP $php_num ($lsphp_bin) cho $domain"
    else
        # Nếu OLS không có gói LSPHP này (như PHP 5.6 trên Ubuntu mới), tìm phiên bản LSPHP có sẵn trên máy
        local fallback_num=""
        for fb in 74 80 81 82 83 84; do
            if [ -x "/usr/local/lsws/lsphp${fb}/bin/lsphp" ]; then
                fallback_num="$fb"
                break
            fi
        done
        if [ -z "$fallback_num" ]; then
            for fb in 84 83 82 81; do
                if [ -x "/usr/local/lsws/lsphp${fb}/bin/lsphp" ]; then
                    fallback_num="$fb"
                    break
                fi
            done
        fi
        [ -z "$fallback_num" ] && fallback_num="84"
        echo "[-] Canh bao: OpenLiteSpeed khong co lsphp$php_num. Tu dong fallback sang LSPHP $fallback_num de tranh loi 403..."
        php_num="$fallback_num"
        lsphp_bin="/usr/local/lsws/lsphp${php_num}/bin/lsphp"
    fi

    # 2.1 Đảm bảo thư mục conf.d riêng cho user tồn tại để nạp extension theo nhu cầu (tiết kiệm RAM)
    local user_conf_d="/etc/php/${php_ver}/fpm/users/${username}/conf.d"
    if [ ! -d "$user_conf_d" ]; then
        mkdir -p "$user_conf_d" 2>/dev/null || true
        chmod 755 "$user_conf_d" 2>/dev/null || true
        echo "PHP_INI_SCAN_DIR=$user_conf_d" > "/etc/php/${php_ver}/fpm/users/${username}.env" 2>/dev/null || true
        chmod 644 "/etc/php/${php_ver}/fpm/users/${username}.env" 2>/dev/null || true
        local src_dir=""
        for cdir in "/etc/php/${php_ver}/mods-available" "/etc/php/${php_ver}/fpm/conf.d" "/usr/local/lsws/lsphp${php_num}/etc/php.d" "/etc/php.d"; do
            if [ -d "$cdir" ] && [ -n "$(ls -A "$cdir"/*.ini 2>/dev/null)" ]; then
                src_dir="$cdir"
                break
            fi
        done
        if [ -n "$src_dir" ]; then
            for inifile in "$src_dir"/*.ini; do
                [ -f "$inifile" ] || continue
                ln -sf "$inifile" "$user_conf_d/$(basename "$inifile")" 2>/dev/null || true
            done
        fi
    fi

    # Cấu hình chuẩn LSAPI cho OpenLiteSpeed từ template extprocessor.tpl
    local ols_tpl="$WPC_DIR/templates/vhost_ols/extprocessor.tpl"
    [ ! -f "$ols_tpl" ] && ols_tpl="$(cd "$(dirname "$0")/.." 2>/dev/null && pwd)/templates/vhost_ols/extprocessor.tpl"

    echo "" >> "$vh_conf"
    local lsapi_children=10
    if [ -f "$ols_tpl" ]; then
        local env_str="  env                     PHP_LSAPI_CHILDREN=${lsapi_children}\n  env                     LSAPI_AVOID_FORK=0\n  env                     PHP_LSAPI_MAX_REQUESTS=200\n  env                     PHP_INI_SCAN_DIR=/etc/php/${php_ver}/fpm/users/${username}/conf.d"
        sed \
            -e "s|{{USERNAME}}|$username|g" \
            -e "s|{{MAX_CONNS}}|${lsapi_children}|g" \
            -e "s|{{ENV_BLOCK}}|$env_str|g" \
            -e "s|{{INIT_TIMEOUT}}|60|g" \
            -e "s|{{RETRY_TIMEOUT}}|0|g" \
            -e "s|{{PERSIST_CONN}}|1|g" \
            -e "s|{{KEEPALIVE_LINE}}||g" \
            -e "s|{{RESP_BUFFER}}|0|g" \
            -e "s|{{AUTO_START}}|1|g" \
            -e "s|{{LSPHP_BIN}}|$lsphp_bin|g" \
            -e "s|{{BACKLOG}}|100|g" \
            -e "s|{{INSTANCES}}|1|g" \
            -e "s|{{RUN_ON}}|1|g" \
            -e "s|{{EXT_USER}}|$username|g" \
            -e "s|{{EXT_GROUP}}|$username|g" \
            -e "s|{{UMASK_LINE}}||g" \
            -e "s|{{MAX_IDLE_LINE}}|\n  maxIdleTime             60|g" \
            -e "s|{{PRIORITY}}|0|g" \
            -e "s|{{MEM_SOFT_LIMIT}}|512M|g" \
            -e "s|{{MEM_HARD_LIMIT}}|1024M|g" \
            -e "s|{{PROC_SOFT_LIMIT}}|50|g" \
            -e "s|{{PROC_HARD_LIMIT}}|100|g" \
            -e "s|{{NOTES_LINE}}||g" \
            "$ols_tpl" >> "$vh_conf"
    else
        cat <<EOF_LSPHP >> "$vh_conf"
extprocessor lsphp_${username} {
  type                    lsapi
  address                 uds://tmp/lshttpd/lsphp_${username}.sock
  maxConns                ${lsapi_children}
  env                     PHP_LSAPI_CHILDREN=${lsapi_children}
  env                     LSAPI_AVOID_FORK=0
  env                     PHP_LSAPI_MAX_REQUESTS=200
  env                     PHP_INI_SCAN_DIR=/etc/php/${php_ver}/fpm/users/${username}/conf.d
  initTimeout             60
  retryTimeout            0
  persistConn             1
  respBuffer              0
  autoStart               1
  path                    $lsphp_bin
  backlog                 100
  instances               1
  runOn                   1
  extUser                 ${username}
  extGroup                ${username}
  maxIdleTime             60
  priority                0
  memSoftLimit            512M
  memHardLimit            1024M
  procSoftLimit           50
  procHardLimit           100
}
EOF_LSPHP
    fi

    if ! grep -q "scripthandler" "$vh_conf"; then
        cat <<EOF_SH >> "$vh_conf"

scripthandler {
  add                     lsapi:lsphp_${username} php
}
EOF_SH
    fi

    # Dừng tiến trình lsphp cũ để nạp binary mới
    pkill -9 -u "$username" -f "lsphp" 2>/dev/null || true
    rm -f "/tmp/lshttpd/lsphp_${username}.sock" 2>/dev/null || true

    # Dọn dẹp các service PHP-FPM riêng của user khi chạy OLS
    for pver in 5.6 7.0 7.1 7.2 7.3 7.4 8.0 8.1 8.2 8.3 8.4 8.5; do
        systemctl stop "presspanel-php${pver}-fpm@${username}.service" "wpc-php${pver}-fpm@${username}.service" 2>/dev/null || true
        systemctl disable "presspanel-php${pver}-fpm@${username}.service" "wpc-php${pver}-fpm@${username}.service" 2>/dev/null || true
        rm -f "/etc/php/${pver}/fpm/users/${username}.conf" "/run/php/php${pver}-fpm-${username}.sock" "/run/php/php${pver}-fpm-${username}.pid" 2>/dev/null || true
    done
}

ensure_firewall_ports() {
    [ "${SKIP_FW:-0}" = "1" ] && return 0
    if command -v ufw &>/dev/null; then
        local ufw_st
        ufw_st=$(ufw status 2>/dev/null || true)
        if echo "$ufw_st" | grep -q "Status: active"; then
            echo "$ufw_st" | grep -qE "^80/tcp[[:space:]]+ALLOW" || ufw allow 80/tcp 2>/dev/null || true
            echo "$ufw_st" | grep -qE "^443/tcp[[:space:]]+ALLOW" || ufw allow 443/tcp 2>/dev/null || true
            echo "$ufw_st" | grep -qE "^443/udp[[:space:]]+ALLOW" || ufw allow 443/udp 2>/dev/null || true
        fi
    elif command -v firewall-cmd &>/dev/null && systemctl is-active --quiet firewalld 2>/dev/null; then
        firewall-cmd --permanent --add-port=80/tcp 2>/dev/null || true
        firewall-cmd --permanent --add-port=443/tcp 2>/dev/null || true
        firewall-cmd --permanent --add-port=443/udp 2>/dev/null || true
        firewall-cmd --reload 2>/dev/null || true
    fi
}

ensure_server_default_ssl() {
    mkdir -p /etc/ssl/presspanel 2>/dev/null || true
    ln -sfn /etc/ssl/presspanel /etc/ssl/wpc 2>/dev/null || true
    if [ ! -s "/etc/ssl/presspanel/selfsigned.crt" ] || [ ! -s "/etc/ssl/presspanel/selfsigned.key" ]; then
        echo "[+] Tao chung chi SSL tu ky mac dinh cho may chu (/etc/ssl/presspanel)..."
        local s_ip
        s_ip=$(curl -s4 --max-time 2 https://api.ipify.org 2>/dev/null || hostname -I 2>/dev/null | awk '{print $1}' || echo "127.0.0.1")
        [ -z "$s_ip" ] && s_ip="127.0.0.1"
        local s_host
        s_host=$(hostname -f 2>/dev/null || hostname 2>/dev/null || echo "localhost")
        [ -z "$s_host" ] && s_host="localhost"

        openssl req -x509 -nodes -days 3650 -newkey rsa:2048 \
            -keyout "/etc/ssl/presspanel/selfsigned.key" \
            -out "/etc/ssl/presspanel/selfsigned.crt" \
            -subj "/CN=$s_host/O=PressPanel/C=VN" \
            -addext "subjectAltName=DNS:$s_host,DNS:localhost,IP:$s_ip,IP:127.0.0.1" 2>/dev/null || \
        openssl req -x509 -nodes -days 3650 -newkey rsa:2048 \
            -keyout "/etc/ssl/presspanel/selfsigned.key" \
            -out "/etc/ssl/presspanel/selfsigned.crt" \
            -subj "/CN=$s_host/O=PressPanel/C=VN" 2>/dev/null || true

        chmod 755 /etc/ssl/presspanel 2>/dev/null || true
        chmod 644 /etc/ssl/presspanel/selfsigned.crt 2>/dev/null || true
        chmod 644 /etc/ssl/presspanel/selfsigned.key 2>/dev/null || true
    fi
}

ensure_default_ip_page() {
    mkdir -p /var/www/html 2>/dev/null || true
    local def_tpl="$WPC_DIR/templates/errors/default_ip.html"
    [ -f "$def_tpl" ] || def_tpl="/opt/presspanel/templates/errors/default_ip.html"
    if [ -f "$def_tpl" ]; then
        cp -f "$def_tpl" /var/www/html/index.html 2>/dev/null || true
        chmod 644 /var/www/html/index.html 2>/dev/null || true
    fi
    local ols_conf="/usr/local/lsws/conf/httpd_config.conf"
    if [ -f "$ols_conf" ]; then
        mkdir -p /usr/local/lsws/conf/vhosts/_default_ip 2>/dev/null || true
        cat << 'EOF_DEF_VH' > /usr/local/lsws/conf/vhosts/_default_ip/vhconf.conf
docRoot                   /var/www/html
vhDomain                  *
enableGzip                1
enableBr                  1
indexFiles                index.html

accessControl {
  allow                   *
}

context / {
  type                    null
  location                $DOC_ROOT/
  allow                   *
  addDefaultCharset       utf-8
}
EOF_DEF_VH
        chown -R lsadm:lsadm /usr/local/lsws/conf/vhosts/_default_ip 2>/dev/null || true
        chmod 755 /usr/local/lsws/conf/vhosts/_default_ip 2>/dev/null || true
        chmod 644 /usr/local/lsws/conf/vhosts/_default_ip/vhconf.conf 2>/dev/null || true
        if ! grep -q "virtualhost _default_ip" "$ols_conf"; then
            cat << 'EOF_DEF_BLK' >> "$ols_conf"

virtualhost _default_ip {
  vhRoot                  /var/www/html
  configFile              conf/vhosts/_default_ip/vhconf.conf
  allowSymbolLink         2
  enableScript            0
  restrained              0
}
EOF_DEF_BLK
        fi
        for lpat in 'listener[[:space:]]+(Default|HTTP_80|HTTP)[[:space:]]*{' 'listener[[:space:]]+(HTTPS_443|HTTPS)[[:space:]]*{'; do
            if grep -Eq "$lpat" "$ols_conf"; then
                has_def_map=$(awk -v pat="$lpat" '
                    $0 ~ pat { in_l=1 }
                    in_l && /}/ { in_l=0 }
                    in_l && $1=="map" && $2=="_default_ip" { print "yes" }
                ' "$ols_conf")
                if [ "$has_def_map" != "yes" ]; then
                    awk -v pat="$lpat" '
                        $0 ~ pat { in_l=1 }
                        in_l && /}/ { print "    map                      _default_ip *"; in_l=0 }
                        { print }
                    ' "$ols_conf" > "$ols_conf.tmp" && mv "$ols_conf.tmp" "$ols_conf"
                fi
            fi
        done
    fi
    if [ -d /etc/nginx/conf.d ]; then
        cat << 'EOF_NGX_DEF' > /etc/nginx/conf.d/00_default_ip.conf
server {
    listen 80 default_server;
    listen [::]:80 default_server;
    server_name _;
    root /var/www/html;
    index index.html;
    location / {
        try_files $uri $uri/ /index.html =404;
    }
}
EOF_NGX_DEF
    fi
}

ensure_ssl_certs() {
    local domain="$1"
    local username="$2"
    local domain_dir="/home/$username/domains/$domain"
    [ ! -d "$domain_dir" ] && domain_dir="/home/$username/httpdocs/$domain"
    local ssl_dir="$domain_dir/ssl"
    mkdir -p "$ssl_dir" 2>/dev/null || true

    local fullchain="$ssl_dir/fullchain.pem"
    local privkey="$ssl_dir/privkey.pem"

    # 1. Kiểm tra xem đã có chứng chỉ Let's Encrypt thật chưa
    if [ -s "/etc/letsencrypt/live/$domain/fullchain.pem" ] && [ -s "/etc/letsencrypt/live/$domain/privkey.pem" ]; then
        cp -L "/etc/letsencrypt/live/$domain/fullchain.pem" "$fullchain" 2>/dev/null || true
        cp -L "/etc/letsencrypt/live/$domain/privkey.pem" "$privkey" 2>/dev/null || true
    fi

    # 2. Nếu chưa có hoặc file rỗng thì tự động tạo chứng chỉ tự ký (Self-Signed)
    if [ ! -s "$fullchain" ] || [ ! -s "$privkey" ]; then
        echo "[+] Tao chung chi SSL tu ky cho domain/IP: $domain..."
        local san_ext="DNS:$domain,DNS:*.$domain,IP:127.0.0.1"
        if echo "$domain" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$'; then
            san_ext="IP:$domain,IP:127.0.0.1"
        fi

        openssl req -x509 -nodes -days 3650 -newkey rsa:2048 \
            -keyout "$privkey" \
            -out "$fullchain" \
            -subj "/CN=$domain/O=PressPanel/C=VN" \
            -addext "subjectAltName=$san_ext" 2>/dev/null || \
        openssl req -x509 -nodes -days 3650 -newkey rsa:2048 \
            -keyout "$privkey" \
            -out "$fullchain" \
            -subj "/CN=$domain/O=PressPanel/C=VN" 2>/dev/null || true
    fi

    # Phân quyền chuẩn để cả OpenLiteSpeed (nobody) và Nginx (www-data) đều đọc được
    chmod 755 "$ssl_dir" 2>/dev/null || true
    chmod 644 "$fullchain" 2>/dev/null || true
    chmod 644 "$privkey" 2>/dev/null || true
    if id "$username" &>/dev/null; then
        chown -R "$username:$username" "$ssl_dir" 2>/dev/null || true
    fi
}

setup_ols_https_listener() {
    local conf="/usr/local/lsws/conf/httpd_config.conf"
    [ -f "$conf" ] || return 0

    ensure_server_default_ssl

    # Kiểm tra xem listener HTTPS_443 hoặc HTTPS đã tồn tại chưa
    if ! grep -qE "listener[[:space:]]+(HTTPS_443|HTTPS)[[:space:]]*\{" "$conf"; then
        echo "[+] Bo sung listener HTTPS_443 (HTTP/2 & HTTP/3 QUIC) vao OpenLiteSpeed..."
        local default_ssl_key="/etc/ssl/presspanel/selfsigned.key"
        [ ! -f "$default_ssl_key" ] && default_ssl_key="/etc/ssl/wpc/selfsigned.key"
        local default_ssl_crt="/etc/ssl/presspanel/selfsigned.crt"
        [ ! -f "$default_ssl_crt" ] && default_ssl_crt="/etc/ssl/wpc/selfsigned.crt"
        cat << EOF_OLS_HTTPS >> "$conf"

listener HTTPS_443 {
  address                 *:443
  secure                  1
  keyFile                 $default_ssl_key
  certFile                $default_ssl_crt
  certChain               1
  sslProtocol             24
  enableQuic              1
  enableHttp3             1
}
EOF_OLS_HTTPS
    else
        # Đảm bảo đã bật enableQuic 1 và enableHttp3 1 trong listener HTTPS
        sed -i "/listener[[:space:]]\+\(HTTPS_443\|HTTPS\)[[:space:]]*{/,/^[[:space:]]*}/ s/enableQuic[[:space:]]\+0/enableQuic              1/" "$conf" 2>/dev/null || true
        sed -i "/listener[[:space:]]\+\(HTTPS_443\|HTTPS\)[[:space:]]*{/,/^[[:space:]]*}/ s/enableHttp3[[:space:]]\+0/enableHttp3             1/" "$conf" 2>/dev/null || true
        if ! grep -A 10 -E "listener[[:space:]]+(HTTPS_443|HTTPS)[[:space:]]*\{" "$conf" | grep -q "enableQuic"; then
            sed -i "/listener[[:space:]]\+\(HTTPS_443\|HTTPS\)[[:space:]]*{/a \  enableQuic              1\n  enableHttp3             1" "$conf" 2>/dev/null || true
        fi
    fi
    chmod 644 "$conf" 2>/dev/null || true
}

# 2. Xử lý các hành động
case "$ACTION" in
    add)
        EFF_CAGE_MODE=$(resolve_cage_runtime_mode)
        echo "[+] Tao vhost cho $DOMAIN ($WEBSERVER, PHP $PHP_VER, cage=$EFF_CAGE_MODE) cua user $USERNAME (Hosting Owner: $HOSTING_USER)..."
        ensure_firewall_ports
        ensure_linux_user "$USERNAME" "$HOSTING_USER"

        # Tạo cây thư mục chuẩn: /home/$USERNAME/domains/$DOMAIN/{public_html, logs, ssl, backups}
        DOMAIN_DIR="/home/$USERNAME/domains/$DOMAIN"
        DOC_ROOT="$DOMAIN_DIR/public_html"
        mkdir -p "$DOC_ROOT"
        mkdir -p "$DOMAIN_DIR/logs"
        mkdir -p "$DOMAIN_DIR/ssl"
        mkdir -p "$DOMAIN_DIR/backups"

        # Các thư mục hệ thống của user
        mkdir -p "/home/$USERNAME/logs"
        mkdir -p "/home/$USERNAME/ssl"
        mkdir -p "/home/$USERNAME/tmp"
        mkdir -p "/home/$USERNAME/backups"
        mkdir -p "/home/$USERNAME/.tmp"
        mkdir -p "/home/$USERNAME/.sessions"

        # Tạo symlink /home/$USERNAME/public_html trỏ tới domain chính (hoặc domain đầu tiên)
        if [ ! -L "/home/$USERNAME/public_html" ] && [ ! -d "/home/$USERNAME/public_html" ]; then
            ln -s "$DOC_ROOT" "/home/$USERNAME/public_html" 2>/dev/null || true
        elif [ -L "/home/$USERNAME/public_html" ]; then
            # Cập nhật symlink nếu chưa trỏ đúng
            ln -snf "$DOC_ROOT" "/home/$USERNAME/public_html" 2>/dev/null || true
        fi

        # Phân quyền an toàn: Thư mục thuộc sở hữu của Linux Web User và Group của Hosting User
        local target_grp="$USERNAME"
        if [ -n "$HOSTING_USER" ] && [ "$HOSTING_USER" != "$USERNAME" ]; then
            target_grp="$HOSTING_USER"
        fi

        if id "$USERNAME" &>/dev/null; then
            chown -R "$USERNAME:$target_grp" "/home/$USERNAME" 2>/dev/null || true
            # Thêm presspanel/wpc (panel), nobody (OLS), www-data (Nginx) vào group của Web User để có thể phục vụ web
            for svc_u in presspanel wpc nobody www-data; do
                if id "$svc_u" &>/dev/null; then
                    usermod -a -G "$USERNAME" "$svc_u" 2>/dev/null || true
                    [ "$target_grp" != "$USERNAME" ] && usermod -a -G "$target_grp" "$svc_u" 2>/dev/null || true
                fi
            done
        else
            PANEL_U="presspanel"
            id "presspanel" &>/dev/null || PANEL_U="wpc"
            chown -R ${PANEL_U}:${PANEL_U} "/home/$USERNAME" 2>/dev/null || true
        fi

        # PHÂN QUYỀN CHUẨN SHARED HOSTING (cPanel / CyberPanel / OLS suEXEC standard):
        # 1. /home và /home/$USERNAME: 2711 nếu có group Hosting User (setgid để mọi file mới thừa kế GID của Hosting User)
        chmod 711 "/home" 2>/dev/null || true
        if [ -n "$HOSTING_USER" ] && [ "$HOSTING_USER" != "$USERNAME" ]; then
            chmod 2711 "/home/$USERNAME" 2>/dev/null || true
            chmod 2711 "/home/$USERNAME/domains" 2>/dev/null || true
            chmod 2711 "$DOMAIN_DIR" 2>/dev/null || true
        else
            chmod 711 "/home/$USERNAME" 2>/dev/null || true
            chmod 711 "/home/$USERNAME/domains" 2>/dev/null || true
            chmod 711 "$DOMAIN_DIR" 2>/dev/null || true
        fi

        # 2. Thư mục web (public_html) phân quyền 755 (thư mục) và 644 (file), owner $USERNAME:$USERNAME
        chmod 755 "$DOC_ROOT" 2>/dev/null || true
        find "$DOC_ROOT" -type d -exec chmod 755 {} + 2>/dev/null || true
        find "$DOC_ROOT" -type f -exec chmod 644 {} + 2>/dev/null || true

        # 3. KHÓA CHẶT các thư mục nhạy cảm 0700: Chỉ duy nhất owner ($USERNAME) và root có quyền truy cập
        chmod 700 "/home/$USERNAME/logs" "/home/$USERNAME/ssl" "/home/$USERNAME/backups" "/home/$USERNAME/.tmp" "/home/$USERNAME/.sessions" 2>/dev/null || true
        [ -d "/home/$USERNAME/.ssh" ] && chmod 700 "/home/$USERNAME/.ssh" 2>/dev/null || true
        [ -d "$DOMAIN_DIR/ssl" ] && chmod 700 "$DOMAIN_DIR/ssl" 2>/dev/null || true
        [ -d "$DOMAIN_DIR/backups" ] && chmod 700 "$DOMAIN_DIR/backups" 2>/dev/null || true

        # 3.1 Khóa bảo vệ nghiêm ngặt file cấu hình nhạy cảm wp-config.php
        for wp_cfg in "$DOC_ROOT/wp-config.php" "/home/$USERNAME/domains/$DOMAIN/wp-config.php"; do
            if [ -f "$wp_cfg" ]; then
                if [ "$EFF_CAGE_MODE" = "strict" ]; then
                    chmod 600 "$wp_cfg" 2>/dev/null || true
                    if id "$USERNAME" &>/dev/null; then
                        chown "$USERNAME:$target_grp" "$wp_cfg" 2>/dev/null || true
                    fi
                    apply_acl_or_group_access "$wp_cfg" "$USERNAME" "$HOSTING_USER" "$EFF_CAGE_MODE"
                else
                    chmod 640 "$wp_cfg" 2>/dev/null || true
                    if id "$USERNAME" &>/dev/null; then
                        chown "$USERNAME:$target_grp" "$wp_cfg" 2>/dev/null || true
                    fi
                fi
            fi
        done
        apply_acl_or_group_access "/home/$USERNAME" "$USERNAME" "$HOSTING_USER" "$EFF_CAGE_MODE"
        apply_acl_or_group_access "$DOMAIN_DIR" "$USERNAME" "$HOSTING_USER" "$EFF_CAGE_MODE"
        apply_acl_or_group_access "$DOC_ROOT" "$USERNAME" "$HOSTING_USER" "$EFF_CAGE_MODE"

        # 3.2 Khóa chống thực thi PHP webshell trong thư mục Uploads
        if [ -d "$DOC_ROOT/wp-content/uploads" ] && [ ! -f "$DOC_ROOT/wp-content/uploads/.htaccess" ]; then
            cat << 'EOF_UPLOADS' > "$DOC_ROOT/wp-content/uploads/.htaccess"
# PressPanel Security Hardening: Chặn đứng thực thi mã độc PHP trong thư mục Uploads
<FilesMatch "\.(php|php[0-9]|phtml|phar|pl|py|jsp|asp|sh|cgi)$">
    <IfModule mod_authz_core.c>
        Require all denied
    </IfModule>
    <IfModule !mod_authz_core.c>
        Deny from all
    </IfModule>
</FilesMatch>
EOF_UPLOADS
            if id "$USERNAME" &>/dev/null; then
                chown "$USERNAME:$USERNAME" "$DOC_ROOT/wp-content/uploads/.htaccess" 2>/dev/null || true
            fi
            chmod 644 "$DOC_ROOT/wp-content/uploads/.htaccess" 2>/dev/null || true
        fi

        # 4. Đảm bảo thư mục runtime socket của OLS tồn tại và có quyền sticky bit 1777
        mkdir -p /tmp/lshttpd 2>/dev/null || true
        chmod 1777 /tmp/lshttpd 2>/dev/null || true

        # Tạo file index.html mẫu nếu thư mục đang trống
        if [ ! -f "$DOC_ROOT/index.html" ] && [ ! -f "$DOC_ROOT/index.php" ]; then
            DEF_WEB_TPL="$WPC_DIR/templates/errors/default_web.html"
            [ -f "$DEF_WEB_TPL" ] || DEF_WEB_TPL="/opt/presspanel/templates/errors/default_web.html"
            if [ -f "$DEF_WEB_TPL" ]; then
                sed -e "s/__DOMAIN__/$DOMAIN/g" -e "s/__USERNAME__/$USERNAME/g" "$DEF_WEB_TPL" > "$DOC_ROOT/index.html"
            else
                cat <<EOF > "$DOC_ROOT/index.html"
<!DOCTYPE html><html lang="vi"><head><meta charset="UTF-8"><title>$DOMAIN - PressPanel</title></head><body><h1>$DOMAIN</h1><p>Website đã khởi tạo thành công trên PressPanel.</p></body></html>
EOF
            fi
            if id "$USERNAME" &>/dev/null; then
                chown "$USERNAME:$USERNAME" "$DOC_ROOT/index.html" 2>/dev/null || true
            fi
            chmod 644 "$DOC_ROOT/index.html" 2>/dev/null || true
        fi

        # Tự động chuẩn bị SSL certificate (Let's Encrypt hoặc tự ký)
        ensure_ssl_certs "$DOMAIN" "$USERNAME"

        # Cấu hình OpenLiteSpeed nếu chọn OLS hoặc all
        PHP_NUM=$(echo "$PHP_VER" | tr -d '.')
        if [ "$WEBSERVER" = "ols" ] || [ "$WEBSERVER" = "all" ]; then
            if [ -d "/usr/local/lsws/conf" ]; then
                VH_DIR="/usr/local/lsws/conf/vhosts/$DOMAIN"
                mkdir -p "$VH_DIR"
                if [ -f "$WPC_DIR/templates/vhost_ols/default.tpl" ]; then
                    sed -e "s/{{DOMAIN}}/$DOMAIN/g" \
                        -e "s/{{PHP_VERSION}}/$PHP_NUM/g" \
                        -e "s/{{USERNAME}}/$USERNAME/g" \
                        -e "s|{{DOCUMENT_ROOT}}|$DOC_ROOT|g" \
                        "$WPC_DIR/templates/vhost_ols/default.tpl" > "$VH_DIR/vhconf.conf"
                fi
                setup_ols_vhost_php "$DOMAIN" "$USERNAME" "$PHP_VER" "$HOSTING_USER" "$VH_DIR/vhconf.conf"
                
                # Đăng ký vhost vào httpd_config.conf nếu chưa có
                OLS_MAIN_CONF="/usr/local/lsws/conf/httpd_config.conf"
                if [ -f "$OLS_MAIN_CONF" ]; then
                    # Đổi port 8088 thành 80 nếu còn tồn tại
                    sed -i -E 's/address[[:space:]]+(\*:|0\.0\.0\.0:)?8088/address *:80/g' "$OLS_MAIN_CONF" 2>/dev/null || true
                    
                    # Bổ sung listener HTTPS_443 (HTTP/2 & HTTP/3 QUIC) & Default IP Page
                    setup_ols_https_listener
                    ensure_default_ip_page

                    # Khai báo virtualhost block trong httpd_config.conf nếu chưa có
                    if ! grep -q "virtualhost $DOMAIN" "$OLS_MAIN_CONF"; then
                        bw_line=""
                        if [ "$EFF_CAGE_MODE" = "strict" ] && command -v bwrap &>/dev/null; then
                            bw_line="  bubblewrap              2"
                        fi
                        cat <<EOF >> "$OLS_MAIN_CONF"

virtualhost $DOMAIN {
  vhRoot                  /home/$USERNAME
  configFile              conf/vhosts/$DOMAIN/vhconf.conf
  allowSymbolLink         2
  enableScript            1
  restrained              0
  setUIDMode              2
${bw_line}
}
EOF
                    else
                        # Đảm bảo restrained là 0 và có setUIDMode 2 nếu block đã tồn tại
                        sed -i "/virtualhost[[:space:]]\+$DOMAIN[[:space:]]*{/,/^[[:space:]]*}/ s/restrained[[:space:]]\+1/restrained              0/" "$OLS_MAIN_CONF" 2>/dev/null || true
                        sed -i "/virtualhost[[:space:]]\+$DOMAIN[[:space:]]*{/,/^[[:space:]]*}/ s/allowSymbolLink[[:space:]]\+[01]/allowSymbolLink         2/" "$OLS_MAIN_CONF" 2>/dev/null || true
                        if ! grep -A 8 "virtualhost $DOMAIN" "$OLS_MAIN_CONF" | grep -q "setUIDMode"; then
                            sed -i "/virtualhost[[:space:]]\+$DOMAIN[[:space:]]*{/,/^[[:space:]]*}/ s/restrained[[:space:]]\+0/restrained              0\n  setUIDMode              2/" "$OLS_MAIN_CONF" 2>/dev/null || true
                        fi
                    fi

                    # Map virtualhost vào listener HTTP (port 80) và HTTPS (port 443)
                    sed -i '/errorlog logs\/error\.log {/,/}/ { /map[[:space:]]/d }' "$OLS_MAIN_CONF" 2>/dev/null || true
                    sed -i 's/map[[:space:]]\+Example[[:space:]]\+\*/# map Example */g' "$OLS_MAIN_CONF" 2>/dev/null || true

                    map_hosts="$DOMAIN, *.$DOMAIN"
                    if echo "$DOMAIN" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$'; then
                        map_hosts="$DOMAIN"
                    fi

                    # 1. Map vào listener HTTP_80
                    has_http_map=$(awk '
                        /listener[[:space:]]+(Default|HTTP_80|HTTP)[[:space:]]*{/ { in_l=1 }
                        in_l && /}/ { in_l=0 }
                        in_l && $1=="map" && $2=="'"$DOMAIN"'" { print "yes" }
                    ' "$OLS_MAIN_CONF")
                    if [ "$has_http_map" != "yes" ]; then
                        awk -v d="$DOMAIN" -v mh="$map_hosts" '
                            /listener[[:space:]]+(Default|HTTP_80|HTTP)[[:space:]]*{/ { in_listener=1 }
                            in_listener && /}/ {
                                print "    map                      " d " " mh
                                in_listener=0
                            }
                            { print }
                        ' "$OLS_MAIN_CONF" > "$OLS_MAIN_CONF.tmp" && mv "$OLS_MAIN_CONF.tmp" "$OLS_MAIN_CONF"
                    fi

                    # 2. Map vào listener HTTPS_443 (HTTP/2 & HTTP/3 QUIC)
                    has_https_map=$(awk '
                        /listener[[:space:]]+(HTTPS_443|HTTPS)[[:space:]]*{/ { in_l=1 }
                        in_l && /}/ { in_l=0 }
                        in_l && $1=="map" && $2=="'"$DOMAIN"'" { print "yes" }
                    ' "$OLS_MAIN_CONF")
                    if [ "$has_https_map" != "yes" ]; then
                        awk -v d="$DOMAIN" -v mh="$map_hosts" '
                            /listener[[:space:]]+(HTTPS_443|HTTPS)[[:space:]]*{/ { in_listener=1 }
                            in_listener && /}/ {
                                print "    map                      " d " " mh
                                in_listener=0
                            }
                            { print }
                        ' "$OLS_MAIN_CONF" > "$OLS_MAIN_CONF.tmp" && mv "$OLS_MAIN_CONF.tmp" "$OLS_MAIN_CONF"
                    fi

                    chmod 644 "$OLS_MAIN_CONF" 2>/dev/null || true
                fi

                if [ "${SKIP_RELOAD:-0}" != "1" ]; then
                    /usr/local/lsws/bin/lswsctrl restart 2>/dev/null || systemctl restart lsws 2>/dev/null || systemctl restart lshttpd 2>/dev/null || true
                fi
                TARGET_CG_USER="${HOSTING_USER:-$USERNAME}"
                (sleep 1 && (/opt/presspanel/bin/cgroup sync "$TARGET_CG_USER" 2>/dev/null || /opt/presspanel/bin/cgroup sync "$TARGET_CG_USER" 2>/dev/null || true)
                for lscg in /usr/local/lsws/lsns/bin/lscgctl /usr/local/lsws/bin/lscgctl; do
                    [ -x "$lscg" ] && "$lscg" set "$TARGET_CG_USER" --cpu=200 2>/dev/null || true
                done) &>/dev/null &
            fi
        fi

        # Cấu hình Nginx CHỈ KHI chọn Nginx hoặc all
        if [ "$WEBSERVER" = "nginx" ] || [ "$WEBSERVER" = "all" ]; then
            NGINX_USER_DIR="/etc/nginx/conf.d/$USERNAME"
            mkdir -p /etc/nginx/conf.d "$NGINX_USER_DIR" /etc/nginx/sites-available /etc/nginx/sites-enabled
            for inc_ext in rewrite custom1 custom2 custom3 custom4; do
                [ ! -f "$NGINX_USER_DIR/$DOMAIN.$inc_ext.inc" ] && touch "$NGINX_USER_DIR/$DOMAIN.$inc_ext.inc" 2>/dev/null || true
            done
            rm -f /etc/nginx/sites-enabled/default 2>/dev/null || true
            if [ -f "$WPC_DIR/templates/vhost_nginx/default.tpl" ]; then
                    # Tạo thư mục tạm và session riêng cho user nếu chưa có
                    mkdir -p "/home/$USERNAME/.tmp" "/home/$USERNAME/.sessions" "/home/$USERNAME/logs"
                    chown -R "$USERNAME:$USERNAME" "/home/$USERNAME/.tmp" "/home/$USERNAME/.sessions" 2>/dev/null || true
                    chmod 700 "/home/$USERNAME/.tmp" "/home/$USERNAME/.sessions" 2>/dev/null || true

                    # 1. Tạo file PHP-FPM Pool & Systemd Template Service độc lập riêng cho User này
                    USER_POOL_SOCK="/run/php/php${PHP_VER}-fpm-${USERNAME}.sock"
                    PHP_SOCK="$USER_POOL_SOCK"

                    if [ -f "$WPC_DIR/scripts/php_fpm_service.sh" ]; then
                        bash "$WPC_DIR/scripts/php_fpm_service.sh" create "$USERNAME" "$PHP_VER" "$HOSTING_USER" 2>/dev/null || true
                    fi

                    # Nếu pool sock chưa sinh ra kịp (fallback sang pool mặc định nếu cần)
                    if [ ! -S "$PHP_SOCK" ]; then
                        for fallback_sock in \
                            "/run/php/php${PHP_VER}-fpm.sock" \
                            "/var/run/php/php${PHP_VER}-fpm.sock" \
                            "/run/php/php-fpm.sock"; do
                            if [ -S "$fallback_sock" ]; then
                                PHP_SOCK="$fallback_sock"
                                ln -sf "$fallback_sock" "$USER_POOL_SOCK" 2>/dev/null || true
                                break
                            fi
                        done
                    fi

                    SSL_CERT="/home/$USERNAME/domains/$DOMAIN/ssl/fullchain.pem"
                    SSL_KEY="/home/$USERNAME/domains/$DOMAIN/ssl/privkey.pem"
                    if [ ! -s "$SSL_CERT" ] || [ ! -s "$SSL_KEY" ]; then
                        ensure_server_default_ssl
                        SSL_CERT="/etc/ssl/presspanel/selfsigned.crt"
                        [ ! -f "$SSL_CERT" ] && SSL_CERT="/etc/ssl/wpc/selfsigned.crt"
                        SSL_KEY="/etc/ssl/presspanel/selfsigned.key"
                        [ ! -f "$SSL_KEY" ] && SSL_KEY="/etc/ssl/wpc/selfsigned.key"
                    fi

                    VHOST_RATE="${RATE_LIMIT:-}"
                    if [ -z "$VHOST_RATE" ] && [ -f "$WPC_DIR/data/panel.db" ]; then
                        VHOST_RATE=$(sqlite3 "$WPC_DIR/data/panel.db" "SELECT rate_limit FROM domains WHERE domain_name = '$DOMAIN' LIMIT 1;" 2>/dev/null || true)
                    fi
                    VHOST_RATE="${VHOST_RATE:-0}"

                    sed -e "s/{{DOMAIN}}/$DOMAIN/g" \
                        -e "s/{{PHP_VERSION}}/$PHP_VER/g" \
                        -e "s/{{USERNAME}}/$USERNAME/g" \
                        -e "s|{{DOCUMENT_ROOT}}|$DOC_ROOT|g" \
                        -e "s|{{PHP_SOCK}}|$PHP_SOCK|g" \
                        -e "s|{{SSL_CERT}}|$SSL_CERT|g" \
                        -e "s|{{SSL_KEY}}|$SSL_KEY|g" \
                        -e "s/{{RATE_LIMIT}}/$VHOST_RATE/g" \
                        "$WPC_DIR/templates/vhost_nginx/default.tpl" > "$NGINX_USER_DIR/$DOMAIN.conf"
                    rm -f "/etc/nginx/conf.d/$DOMAIN.conf" 2>/dev/null || true
                    ln -sf "$NGINX_USER_DIR/$DOMAIN.conf" "/etc/nginx/conf.d/$DOMAIN.conf"

                    # Kiểm tra tính tương thích QUIC / HTTP3 và HTTP2 với phiên bản Nginx hiện tại
                    HAS_HTTP3=0
                    if nginx -V 2>&1 | grep -q -- "with-http_v3_module"; then
                        HAS_HTTP3=1
                    fi
                    if [ "$HAS_HTTP3" -eq 0 ] || { [ "${SKIP_RELOAD:-0}" != "1" ] && ! nginx -t 2>/dev/null; }; then
                        # Nếu Nginx không hỗ trợ ngx_http_v3_module (quic) hoặc gây lỗi cú pháp
                        sed -i '/quic;/d' "/etc/nginx/conf.d/$DOMAIN.conf" 2>/dev/null || true
                        sed -i '/quic/d' "/etc/nginx/conf.d/$DOMAIN.conf" 2>/dev/null || true
                        sed -i '/http3/d' "/etc/nginx/conf.d/$DOMAIN.conf" 2>/dev/null || true
                        sed -i '/Alt-Svc/d' "/etc/nginx/conf.d/$DOMAIN.conf" 2>/dev/null || true
                        sed -i '/QUIC-Status/d' "/etc/nginx/conf.d/$DOMAIN.conf" 2>/dev/null || true
                    fi
                    if [ "${SKIP_RELOAD:-0}" != "1" ]; then
                        if ! nginx -t 2>/dev/null; then
                            # Nếu Nginx cũ không hỗ trợ directive "http2 on;"
                            sed -i '/http2[[:space:]]\+on;/d' "/etc/nginx/conf.d/$DOMAIN.conf" 2>/dev/null || true
                            sed -i 's/listen 443 ssl;/listen 443 ssl http2;/g' "/etc/nginx/conf.d/$DOMAIN.conf" 2>/dev/null || true
                            sed -i 's/listen \[::\]:443 ssl;/listen [::]:443 ssl http2;/g' "/etc/nginx/conf.d/$DOMAIN.conf" 2>/dev/null || true
                        fi

                        nginx -t 2>/dev/null && (nginx -s reload 2>/dev/null || systemctl reload nginx 2>/dev/null || systemctl restart nginx 2>/dev/null || true)
                    fi
            fi
        fi

        # Nếu webserver là OLS thì dọn dẹp cấu hình Nginx & dừng PHP-FPM user service
        if [ "$WEBSERVER" = "ols" ]; then
            rm -f "/etc/nginx/conf.d/$DOMAIN.conf" 2>/dev/null || true
            for pver in 5.6 7.0 7.1 7.2 7.3 7.4 8.0 8.1 8.2 8.3 8.4 8.5; do
                systemctl stop "presspanel-php${pver}-fpm@${USERNAME}.service" "wpc-php${pver}-fpm@${USERNAME}.service" 2>/dev/null || true
                systemctl disable "presspanel-php${pver}-fpm@${USERNAME}.service" "wpc-php${pver}-fpm@${USERNAME}.service" 2>/dev/null || true
                rm -f "/etc/php/${pver}/fpm/users/${USERNAME}.conf" "/run/php/php${pver}-fpm-${USERNAME}.sock" "/run/php/php${pver}-fpm-${USERNAME}.pid" 2>/dev/null || true
            done
        fi

        # Nếu webserver là Nginx thì dọn cấu hình OLS của domain này
        if [ "$WEBSERVER" = "nginx" ]; then
            rm -rf "/usr/local/lsws/conf/vhosts/$DOMAIN" 2>/dev/null || true
            if [ -f "/usr/local/lsws/conf/httpd_config.conf" ]; then
                sed -i "/virtualhost[[:space:]]\+$DOMAIN[[:space:]]*{/,/^[[:space:]]*}/d" /usr/local/lsws/conf/httpd_config.conf 2>/dev/null || true
                sed -i "/map[[:space:]]\+$DOMAIN/d" /usr/local/lsws/conf/httpd_config.conf 2>/dev/null || true
            fi
            # Dừng tiến trình lsphp riêng của user này nếu có
            pkill -9 -u "$USERNAME" -f "lsphp" 2>/dev/null || true
            rm -f "/tmp/lshttpd/lsphp_${USERNAME}.sock" 2>/dev/null || true
            /usr/local/lsws/bin/lswsctrl reload 2>/dev/null || systemctl reload lsws 2>/dev/null || true
        fi

        echo "[+] Khoi tao VirtualHost $DOMAIN thanh cong!"
        exit 0
        ;;

    remove)
        echo "[+] Xoa vhost $DOMAIN cua user $USERNAME..."
        rm -rf "/home/$USERNAME/domains/$DOMAIN" 2>/dev/null || true
        rm -rf "/home/$USERNAME/httpdocs/$DOMAIN" 2>/dev/null || true
        # Xóa symlink public_html nếu đang trỏ tới domain này
        if [ -L "/home/$USERNAME/public_html" ]; then
            TARGET_LNK=$(readlink "/home/$USERNAME/public_html" || true)
            if echo "$TARGET_LNK" | grep -q "$DOMAIN"; then
                rm -f "/home/$USERNAME/public_html" 2>/dev/null || true
            fi
        fi
        rm -rf "/usr/local/lsws/conf/vhosts/$DOMAIN" 2>/dev/null || true
        if [ -f "/usr/local/lsws/conf/httpd_config.conf" ]; then
            sed -i "/virtualhost[[:space:]]\+$DOMAIN[[:space:]]*{/,/^[[:space:]]*}/d" /usr/local/lsws/conf/httpd_config.conf 2>/dev/null || true
            sed -i "/map[[:space:]]\+$DOMAIN/d" /usr/local/lsws/conf/httpd_config.conf 2>/dev/null || true
        fi
        rm -f "/etc/nginx/conf.d/$DOMAIN.conf" 2>/dev/null || true
        # Xoá pool & dừng các standalone PHP-FPM service riêng của user trên tất cả các phiên bản PHP
        for pver in 5.6 7.0 7.1 7.2 7.3 7.4 8.0 8.1 8.2 8.3 8.4 8.5; do
            systemctl stop "presspanel-php${pver}-fpm@${USERNAME}.service" "wpc-php${pver}-fpm@${USERNAME}.service" 2>/dev/null || true
            systemctl disable "presspanel-php${pver}-fpm@${USERNAME}.service" "wpc-php${pver}-fpm@${USERNAME}.service" 2>/dev/null || true
            rm -f "/etc/php/${pver}/fpm/users/${USERNAME}.conf" "/run/php/php${pver}-fpm-${USERNAME}.pid" "/run/php/php${pver}-fpm-${USERNAME}.sock" 2>/dev/null || true
        done
        for pdir in /etc/php/*/fpm/pool.d; do
            [ -d "$pdir" ] && rm -f "$pdir/${USERNAME}.conf" 2>/dev/null || true
        done
        /usr/local/lsws/bin/lswsctrl reload 2>/dev/null || systemctl reload lsws 2>/dev/null || true
        nginx -s reload 2>/dev/null || systemctl reload nginx 2>/dev/null || true
        systemctl reload "php*-fpm" 2>/dev/null || true
        # Neu la user linux rieng biet cua domain (hoac user doc lap), xoa user va thu muc home neu can
        if [ "$USERNAME" != "root" ] && [ "$USERNAME" != "presspanel" ] && [ "$USERNAME" != "wpc" ] && id "$USERNAME" &>/dev/null; then
            userdel -r "$USERNAME" 2>/dev/null || true
            rm -rf "/home/$USERNAME" 2>/dev/null || true
        fi
        echo "[+] Da xoa VirtualHost $DOMAIN thanh cong!"
        exit 0
        ;;

    rename)
        NEW_DOMAIN="${4:-}"
        WS="${5:-$WEBSERVER}"
        P_VER="${6:-$PHP_VER}"
        H_USER="${7:-$HOSTING_USER}"
        OLD_DOMAIN="$DOMAIN"

        if [ -z "$NEW_DOMAIN" ]; then
            echo "[-] Thieu ten mien moi"
            exit 1
        fi

        echo "[+] Doi ten mien tu '$OLD_DOMAIN' sang '$NEW_DOMAIN' (Webserver: $WS, PHP: $P_VER, User: $USERNAME)..."

        OLD_DIR="/home/$USERNAME/domains/$OLD_DOMAIN"
        NEW_DIR="/home/$USERNAME/domains/$NEW_DOMAIN"
        if [ ! -d "$OLD_DIR" ] && [ -d "/home/$USERNAME/httpdocs/$OLD_DOMAIN" ]; then
            OLD_DIR="/home/$USERNAME/httpdocs/$OLD_DOMAIN"
            NEW_DIR="/home/$USERNAME/httpdocs/$NEW_DOMAIN"
        fi

        # 1. Đổi tên thư mục mã nguồn website
        if [ -d "$OLD_DIR" ]; then
            if [ -d "$NEW_DIR" ] && [ "$OLD_DIR" != "$NEW_DIR" ]; then
                echo "[!] Thu muc $NEW_DIR da ton tai, dong bo va don dep thu muc cu..."
                rsync -a "$OLD_DIR/" "$NEW_DIR/" 2>/dev/null || true
                rm -rf "$OLD_DIR" 2>/dev/null || true
            else
                mv "$OLD_DIR" "$NEW_DIR" 2>/dev/null || true
            fi
        else
            mkdir -p "$NEW_DIR/public_html" 2>/dev/null || true
        fi

        # Cập nhật symlink public_html nếu đang trỏ tới domain cũ
        if [ -L "/home/$USERNAME/public_html" ]; then
            TARGET_LNK=$(readlink "/home/$USERNAME/public_html" || true)
            if echo "$TARGET_LNK" | grep -q "$OLD_DOMAIN"; then
                rm -f "/home/$USERNAME/public_html" 2>/dev/null || true
                ln -sf "$NEW_DIR/public_html" "/home/$USERNAME/public_html" 2>/dev/null || true
            fi
        fi

        # 2. Xóa cấu hình VHost cũ trên các Webserver
        # a) OpenLiteSpeed
        rm -rf "/usr/local/lsws/conf/vhosts/$OLD_DOMAIN" 2>/dev/null || true
        if [ -f "/usr/local/lsws/conf/httpd_config.conf" ]; then
            sed -i "/virtualhost[[:space:]]\+$OLD_DOMAIN[[:space:]]*{/,/^[[:space:]]*}/d" /usr/local/lsws/conf/httpd_config.conf 2>/dev/null || true
            sed -i "/map[[:space:]]\+$OLD_DOMAIN[[:space:]]/d" /usr/local/lsws/conf/httpd_config.conf 2>/dev/null || true
        fi
        # b) Nginx
        rm -f "/etc/nginx/conf.d/$OLD_DOMAIN.conf" 2>/dev/null || true

        # 3. Tạo cấu hình VHost mới
        DOC_ROOT="$NEW_DIR/public_html"
        [ ! -d "$DOC_ROOT" ] && mkdir -p "$DOC_ROOT"
        ensure_linux_user "$USERNAME" "$H_USER"
        ensure_ssl_certs "$NEW_DOMAIN" "$USERNAME"

        # Cấu hình OpenLiteSpeed
        if [ "$WS" = "ols" ] || [ "$WS" = "all" ]; then
            OLS_VHOST_DIR="/usr/local/lsws/conf/vhosts/$NEW_DOMAIN"
            mkdir -p "$OLS_VHOST_DIR"
            if [ -f "$WPC_DIR/templates/vhost_ols/vhconf.tpl" ]; then
                sed -e "s/{{DOMAIN}}/$NEW_DOMAIN/g" \
                    -e "s/{{PHP_VERSION}}/$P_VER/g" \
                    -e "s/{{USERNAME}}/$USERNAME/g" \
                    -e "s|{{DOCUMENT_ROOT}}|$DOC_ROOT|g" \
                    "$WPC_DIR/templates/vhost_ols/vhconf.tpl" > "$OLS_VHOST_DIR/vhconf.conf"
            fi
            setup_ols_vhost_php "$NEW_DOMAIN" "$P_VER" "$USERNAME" "$H_USER" "$OLS_VHOST_DIR/vhconf.conf"

            OLS_MAIN_CONF="/usr/local/lsws/conf/httpd_config.conf"
            if [ -f "$OLS_MAIN_CONF" ]; then
                if ! grep -q "virtualhost $NEW_DOMAIN " "$OLS_MAIN_CONF"; then
                    cat <<EOF_VH >> "$OLS_MAIN_CONF"

virtualhost $NEW_DOMAIN {
    vhRoot                   /home/$USERNAME/domains/$NEW_DOMAIN
    configFile               \$SERVER_ROOT/conf/vhosts/$NEW_DOMAIN/vhconf.conf
    allowSymbolLink          1
    enableScript             1
    restrained               1
    setUIDMode               2
}
EOF_VH
                fi
                map_hosts="$NEW_DOMAIN, *.$NEW_DOMAIN"
                awk -v d="$NEW_DOMAIN" -v mh="$map_hosts" '
                    /listener[[:space:]]+(Default|HTTP_80|HTTP)[[:space:]]*{/ { in_l=1 }
                    in_l && /}/ {
                        print "    map                      " d " " mh
                        in_l=0
                    }
                    { print }
                ' "$OLS_MAIN_CONF" > "$OLS_MAIN_CONF.tmp" && mv "$OLS_MAIN_CONF.tmp" "$OLS_MAIN_CONF"

                awk -v d="$NEW_DOMAIN" -v mh="$map_hosts" '
                    /listener[[:space:]]+(HTTPS_443|HTTPS)[[:space:]]*{/ { in_l=1 }
                    in_l && /}/ {
                        print "    map                      " d " " mh
                        in_l=0
                    }
                    { print }
                ' "$OLS_MAIN_CONF" > "$OLS_MAIN_CONF.tmp" && mv "$OLS_MAIN_CONF.tmp" "$OLS_MAIN_CONF"
                chmod 644 "$OLS_MAIN_CONF" 2>/dev/null || true
            fi
        fi

        # Cấu hình Nginx
        if [ "$WS" = "nginx" ] || [ "$WS" = "all" ]; then
            mkdir -p /etc/nginx/conf.d
            if [ -f "$WPC_DIR/templates/vhost_nginx/default.tpl" ]; then
                USER_POOL_SOCK="/run/php/php${P_VER}-fpm-${USERNAME}.sock"
                PHP_SOCK="$USER_POOL_SOCK"
                if [ ! -S "$PHP_SOCK" ]; then
                    for fallback_sock in "/run/php/php${P_VER}-fpm.sock" "/var/run/php/php${P_VER}-fpm.sock" "/run/php/php-fpm.sock"; do
                        if [ -S "$fallback_sock" ]; then
                            PHP_SOCK="$fallback_sock"
                            break
                        fi
                    done
                fi
                SSL_CERT="/home/$USERNAME/domains/$NEW_DOMAIN/ssl/fullchain.pem"
                SSL_KEY="/home/$USERNAME/domains/$NEW_DOMAIN/ssl/privkey.pem"
                if [ ! -s "$SSL_CERT" ] || [ ! -s "$SSL_KEY" ]; then
                    ensure_server_default_ssl
                    SSL_CERT="/etc/ssl/presspanel/selfsigned.crt"
                    [ ! -f "$SSL_CERT" ] && SSL_CERT="/etc/ssl/wpc/selfsigned.crt"
                    SSL_KEY="/etc/ssl/presspanel/selfsigned.key"
                    [ ! -f "$SSL_KEY" ] && SSL_KEY="/etc/ssl/wpc/selfsigned.key"
                fi
                VHOST_RATE="${RATE_LIMIT:-}"
                if [ -z "$VHOST_RATE" ] && [ -f "$WPC_DIR/data/panel.db" ]; then
                    VHOST_RATE=$(sqlite3 "$WPC_DIR/data/panel.db" "SELECT rate_limit FROM domains WHERE domain_name = '$NEW_DOMAIN' LIMIT 1;" 2>/dev/null || true)
                fi
                VHOST_RATE="${VHOST_RATE:-0}"

                sed -e "s/{{DOMAIN}}/$NEW_DOMAIN/g" \
                    -e "s/{{PHP_VERSION}}/$P_VER/g" \
                    -e "s/{{USERNAME}}/$USERNAME/g" \
                    -e "s|{{DOCUMENT_ROOT}}|$DOC_ROOT|g" \
                    -e "s|{{PHP_SOCK}}|$PHP_SOCK|g" \
                    -e "s|{{SSL_CERT}}|$SSL_CERT|g" \
                    -e "s|{{SSL_KEY}}|$SSL_KEY|g" \
                    -e "s/{{RATE_LIMIT}}/$VHOST_RATE/g" \
                    "$WPC_DIR/templates/vhost_nginx/default.tpl" > "/etc/nginx/conf.d/$NEW_DOMAIN.conf"
            fi
        fi

        # 4. WordPress: Tự động cập nhật URL nếu có cài đặt WordPress
        if [ -f "$DOC_ROOT/wp-config.php" ]; then
            echo "[+] Cap nhat URL WordPress tu $OLD_DOMAIN sang $NEW_DOMAIN..."
            if command -v wp &>/dev/null; then
                wp search-replace "http://$OLD_DOMAIN" "http://$NEW_DOMAIN" --path="$DOC_ROOT" --skip-plugins --skip-themes --allow-root >/dev/null 2>&1 || true
                wp search-replace "https://$OLD_DOMAIN" "https://$NEW_DOMAIN" --path="$DOC_ROOT" --skip-plugins --skip-themes --allow-root >/dev/null 2>&1 || true
                wp search-replace "//$OLD_DOMAIN" "//$NEW_DOMAIN" --path="$DOC_ROOT" --skip-plugins --skip-themes --allow-root >/dev/null 2>&1 || true
            fi
            sed -i "s/$OLD_DOMAIN/$NEW_DOMAIN/g" "$DOC_ROOT/wp-config.php" 2>/dev/null || true
        fi

        # 5. Phân quyền lại thư mục mới
        if id "$USERNAME" &>/dev/null; then
            chown -R "$USERNAME:$USERNAME" "$NEW_DIR" 2>/dev/null || true
            chmod 711 "$NEW_DIR" 2>/dev/null || true
            chmod 755 "$DOC_ROOT" 2>/dev/null || true
        fi

        # 6. Khởi động lại webservers
        /usr/local/lsws/bin/lswsctrl restart 2>/dev/null || systemctl restart lsws 2>/dev/null || true
        nginx -s reload 2>/dev/null || systemctl reload nginx 2>/dev/null || true

        echo "[+] Da doi ten mien tu $OLD_DOMAIN sang $NEW_DOMAIN thanh cong!"
        exit 0
        ;;

    set-php|change-php)
        echo "[+] Chuyen PHP sang $PHP_VER cho $DOMAIN (Webserver: $WEBSERVER)..."
        PHP_NUM=$(echo "$PHP_VER" | tr -d '.')
        ensure_linux_user "$USERNAME"

        # 1. Đảm bảo phân quyền chuẩn 0711 Shared Hosting cho toàn bộ cây thư mục website
        DOMAIN_DIR="/home/$USERNAME/domains/$DOMAIN"
        DOC_ROOT="$DOMAIN_DIR/public_html"
        [ ! -d "$DOC_ROOT" ] && DOC_ROOT="/home/$USERNAME/httpdocs/$DOMAIN"

        chmod 711 "/home" 2>/dev/null || true
        chmod 711 "/home/$USERNAME" 2>/dev/null || true
        chmod 711 "/home/$USERNAME/domains" 2>/dev/null || true
        [ -d "$DOMAIN_DIR" ] && chmod 711 "$DOMAIN_DIR" 2>/dev/null || true
        if [ -d "$DOC_ROOT" ]; then
            chmod 755 "$DOC_ROOT" 2>/dev/null || true
            find "$DOC_ROOT" -type d -exec chmod 755 {} + 2>/dev/null || true
            find "$DOC_ROOT" -type f -exec chmod 644 {} + 2>/dev/null || true
        fi

        # Khóa chặt các thư mục nhạy cảm 0700
        mkdir -p "/home/$USERNAME/logs" "/home/$USERNAME/.tmp" "/home/$USERNAME/.sessions"
        chown -R "$USERNAME:$USERNAME" "/home/$USERNAME/logs" "/home/$USERNAME/.tmp" "/home/$USERNAME/.sessions" 2>/dev/null || true
        chmod 700 "/home/$USERNAME/logs" "/home/$USERNAME/ssl" "/home/$USERNAME/backups" "/home/$USERNAME/.tmp" "/home/$USERNAME/.sessions" 2>/dev/null || true
        [ -d "/home/$USERNAME/.ssh" ] && chmod 700 "/home/$USERNAME/.ssh" 2>/dev/null || true

        # Đảm bảo thư mục socket OLS có quyền 1777
        mkdir -p /tmp/lshttpd 2>/dev/null || true
        chmod 1777 /tmp/lshttpd 2>/dev/null || true

        # 2. Xử lý OpenLiteSpeed khi chọn OLS
        if [ "$WEBSERVER" = "ols" ] || ([ "$WEBSERVER" = "all" ] && [ -f "/usr/local/lsws/conf/vhosts/$DOMAIN/vhconf.conf" ]); then
            VH_CONF="/usr/local/lsws/conf/vhosts/$DOMAIN/vhconf.conf"
            if [ -f "$VH_CONF" ]; then
                # Đảm bảo có indexFiles nếu file cũ chưa có
                if ! grep -q "indexFiles" "$VH_CONF"; then
                    sed -i "1s/^/indexFiles                index.php, index.html, index.htm\n\n/" "$VH_CONF" 2>/dev/null || true
                fi

                # Đảm bảo có accessControl nếu file cũ chưa có
                if ! grep -q "accessControl" "$VH_CONF"; then
                    cat << 'EOF_AC' >> "$VH_CONF"

accessControl {
  allow                   *
}
EOF_AC
                fi

                # Đảm bảo có rewrite nếu file cũ chưa có
                if ! grep -q "autoLoadHtaccess" "$VH_CONF"; then
                    cat << 'EOF_RW' >> "$VH_CONF"

rewrite  {
  enable                  1
  autoLoadHtaccess        1
}
EOF_RW
                fi

                # Áp dụng cấu hình PHP chuyên sâu (Native LSPHP hoặc Bridge FastCGI nếu thiếu gói như PHP 5.6)
                setup_ols_vhost_php "$DOMAIN" "$USERNAME" "$PHP_VER" "$HOSTING_USER" "$VH_CONF"

                # Đảm bảo restrained 0 và bubblewrap/setUIDMode trong httpd_config.conf cho vhost này
                if [ -f "/usr/local/lsws/conf/httpd_config.conf" ]; then
                    EFF_CAGE_MODE=$(resolve_cage_runtime_mode)
                    sed -i "/virtualhost[[:space:]]\+$DOMAIN[[:space:]]*{/,/^[[:space:]]*}/ s/restrained[[:space:]]\+1/restrained              0/" /usr/local/lsws/conf/httpd_config.conf 2>/dev/null || true
                    if [ "$EFF_CAGE_MODE" = "strict" ] && command -v bwrap &>/dev/null; then
                        if ! awk -v d="$DOMAIN" '/virtualhost[[:space:]]+/{in_vh=($2==d)} in_vh && /bubblewrap/{found=1} in_vh && /}/{if(!found) exit 1; in_vh=0}' /usr/local/lsws/conf/httpd_config.conf 2>/dev/null; then
                            sed -i "/virtualhost[[:space:]]\+$DOMAIN[[:space:]]*{/,/^[[:space:]]*}/ s/setUIDMode[[:space:]]\+2/setUIDMode              2\n  bubblewrap              2/" /usr/local/lsws/conf/httpd_config.conf 2>/dev/null || true
                        fi
                    fi
                fi

                # Khởi động lại OLS để nhận cấu hình tức thì
                if [ "${SKIP_RELOAD:-0}" != "1" ]; then
                    /usr/local/lsws/bin/lswsctrl restart 2>/dev/null || systemctl restart lsws 2>/dev/null || systemctl restart lshttpd 2>/dev/null || true
                fi
                TARGET_CG_USER="${HOSTING_USER:-$USERNAME}"
                (sleep 1 && (/opt/presspanel/bin/cgroup sync "$TARGET_CG_USER" 2>/dev/null || /opt/presspanel/bin/cgroup sync "$TARGET_CG_USER" 2>/dev/null || true)
                for lscg in /usr/local/lsws/lsns/bin/lscgctl /usr/local/lsws/bin/lscgctl; do
                    [ -x "$lscg" ] && "$lscg" set "$TARGET_CG_USER" --cpu=200 2>/dev/null || true
                done) &>/dev/null &
            fi

            # Dọn dẹp vhost Nginx khi đang chạy OLS
            rm -f "/etc/nginx/conf.d/$DOMAIN.conf" 2>/dev/null || true
        fi

        # 3. Xử lý Nginx khi chọn Nginx
        if [ "$WEBSERVER" = "nginx" ] || ([ "$WEBSERVER" = "all" ] && [ -f "/etc/nginx/conf.d/$DOMAIN.conf" ]); then
            # Dừng tiến trình lsphp cũ của user nếu có
            pkill -9 -u "$USERNAME" -f "lsphp" 2>/dev/null || true
            rm -f "/tmp/lshttpd/lsphp_${USERNAME}.sock" 2>/dev/null || true

            # Xoá pool cũ ở các phiên bản khác
            for pver in 5.6 7.0 7.1 7.2 7.3 7.4 8.0 8.1 8.2 8.3 8.4 8.5; do
                if [ "$pver" != "$PHP_VER" ]; then
                    systemctl stop "presspanel-php${pver}-fpm@${USERNAME}.service" "wpc-php${pver}-fpm@${USERNAME}.service" 2>/dev/null || true
                    systemctl disable "presspanel-php${pver}-fpm@${USERNAME}.service" "wpc-php${pver}-fpm@${USERNAME}.service" 2>/dev/null || true
                    rm -f "/etc/php/${pver}/fpm/users/${USERNAME}.conf" "/run/php/php${pver}-fpm-${USERNAME}.sock" "/run/php/php${pver}-fpm-${USERNAME}.pid" 2>/dev/null || true
                fi
            done
            for pdir in /etc/php/*/fpm/pool.d; do
                [ -d "$pdir" ] && rm -f "$pdir/${USERNAME}.conf" 2>/dev/null || true
            done

            # Tạo và kích hoạt Systemd Template Service độc lập cho phiên bản PHP mới
            if [ -f "$WPC_DIR/scripts/php_fpm_service.sh" ]; then
                bash "$WPC_DIR/scripts/php_fpm_service.sh" create "$USERNAME" "$PHP_VER" "$HOSTING_USER" 2>/dev/null || true
            fi
            NEW_SOCK="/run/php/php${PHP_VER}-fpm-${USERNAME}.sock"
            if [ ! -e "$NEW_SOCK" ]; then
                if [ -e "/run/php/php${PHP_VER}-fpm.sock" ]; then
                    NEW_SOCK="/run/php/php${PHP_VER}-fpm.sock"
                elif [ -e "/var/run/php/php${PHP_VER}-fpm.sock" ]; then
                    NEW_SOCK="/var/run/php/php${PHP_VER}-fpm.sock"
                fi
            fi
            if [ -f "/etc/nginx/conf.d/$DOMAIN.conf" ]; then
                sed -i -E "s|fastcgi_pass unix:[^;]+;|fastcgi_pass unix:${NEW_SOCK};|" "/etc/nginx/conf.d/$DOMAIN.conf"
                nginx -s reload 2>/dev/null || systemctl reload nginx 2>/dev/null || true
            fi
        fi
        exit 0
        ;;

    suspend)
        echo "[+] Tam khoa website $DOMAIN cua user $USERNAME ($WEBSERVER)..."
        # 1. Khoa tai khoan Linux user va dung tien trinh
        if [ "$USERNAME" != "root" ] && [ "$USERNAME" != "presspanel" ] && [ "$USERNAME" != "wpc" ] && id "$USERNAME" &>/dev/null; then
            usermod -L "$USERNAME" 2>/dev/null || true
            pkill -9 -u "$USERNAME" 2>/dev/null || true
        fi

        # 2. Xoa socket LSAPI cua user
        rm -f "/tmp/lshttpd/lsphp_${USERNAME}.sock" 2>/dev/null || true

        # 3. Chuẩn bị trang suspended tĩnh ngay trong cây thư mục domain của user
        # Điều này đảm bảo chế độ suEXEC / setUIDMode 2 của OpenLiteSpeed có toàn quyền đọc mà không bị lỗi 403
        DOMAIN_DIR="/home/$USERNAME/domains/$DOMAIN"
        [ ! -d "$DOMAIN_DIR" ] && DOMAIN_DIR="/home/$USERNAME/httpdocs/$DOMAIN"
        SUSPENDED_DIR="$DOMAIN_DIR/suspended_html"
        mkdir -p "$SUSPENDED_DIR" 2>/dev/null || true

        if [ -f "$WPC_DIR/templates/suspended/index.html" ]; then
            cp -f "$WPC_DIR/templates/suspended/index.html" "$SUSPENDED_DIR/index.html" 2>/dev/null || true
        elif [ -f "/opt/presspanel/templates/suspended/index.html" ]; then
            cp -f "/opt/presspanel/templates/suspended/index.html" "$SUSPENDED_DIR/index.html" 2>/dev/null || true
        else
            cat << 'EOF_SUSP_HTML' > "$SUSPENDED_DIR/index.html"
<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Website Suspended</title></head>
<body style="font-family:sans-serif;text-align:center;padding:50px;background:#0f172a;color:#fff;">
<h1>Website Tam Thoi Bi Khoa</h1><p>Website nay dang tam ngung hoat dong.</p></body></html>
EOF_SUSP_HTML
        fi

        # Phân quyền chuẩn xác: User sở hữu thư mục suspended_html, các webserver worker có quyền đọc
        if id "$USERNAME" &>/dev/null; then
            chown -R "$USERNAME:$USERNAME" "$SUSPENDED_DIR" 2>/dev/null || true
            for svc_u in presspanel wpc nobody www-data; do
                if id "$svc_u" &>/dev/null; then
                    usermod -a -G "$USERNAME" "$svc_u" 2>/dev/null || true
                fi
            done
        fi
        chmod 711 "/home" 2>/dev/null || true
        chmod 711 "/home/$USERNAME" 2>/dev/null || true
        chmod 711 "/home/$USERNAME/domains" 2>/dev/null || true
        chmod 711 "$DOMAIN_DIR" 2>/dev/null || true
        chmod 755 "$SUSPENDED_DIR" 2>/dev/null || true
        chmod 644 "$SUSPENDED_DIR/index.html" 2>/dev/null || true

        # 4. Xu ly OpenLiteSpeed
        if [ "$WEBSERVER" = "ols" ] || [ -d "/usr/local/lsws/conf/vhosts/$DOMAIN" ]; then
            VH_DIR="/usr/local/lsws/conf/vhosts/$DOMAIN"
            if [ -d "$VH_DIR" ]; then
                if [ -f "$VH_DIR/vhconf.conf" ] && [ ! -f "$VH_DIR/vhconf.conf.active" ]; then
                    cp -f "$VH_DIR/vhconf.conf" "$VH_DIR/vhconf.conf.active" 2>/dev/null || true
                fi
                cat << EOF_OLS_SUSP > "$VH_DIR/vhconf.conf"
docRoot                   \$VH_ROOT/domains/$DOMAIN/suspended_html
vhDomain                  $DOMAIN
vhAliases                 www.$DOMAIN
adminEmails               admin@$DOMAIN
enableGzip                1
enableBr                  1
indexFiles                index.html

accessControl {
  allow                   *
}

context / {
  type                    null
  location                \$DOC_ROOT/
  allow                   *
  addDefaultCharset       utf-8
}
EOF_OLS_SUSP
                sed -i 's/\r$//' "$VH_DIR/vhconf.conf" 2>/dev/null || true
                chmod 755 "$VH_DIR" 2>/dev/null || true
                chmod 644 "$VH_DIR/vhconf.conf" 2>/dev/null || true
                chown -R lsadm:lsadm "$VH_DIR" 2>/dev/null || true
                if [ "${SKIP_RELOAD:-0}" != "1" ]; then
                    /usr/local/lsws/bin/lswsctrl restart 2>/dev/null || systemctl restart lsws 2>/dev/null || systemctl restart lshttpd 2>/dev/null || true
                fi
            fi
        fi

        # 5. Xu ly Nginx
        if [ "$WEBSERVER" = "nginx" ] || [ -f "/etc/nginx/conf.d/$DOMAIN.conf" ]; then
            NGX_CONF="/etc/nginx/conf.d/$DOMAIN.conf"
            if [ -f "$NGX_CONF" ] && [ ! -f "$NGX_CONF.active" ]; then
                cp -f "$NGX_CONF" "$NGX_CONF.active" 2>/dev/null || true
            fi
            cat << EOF_NGX_SUSP > "$NGX_CONF"
server {
    listen 80;
    server_name $DOMAIN www.$DOMAIN;
    root /home/$USERNAME/domains/$DOMAIN/suspended_html;
    index index.html;

    location / {
        try_files /index.html =503;
    }
}
EOF_NGX_SUSP
            nginx -t 2>/dev/null && (nginx -s reload 2>/dev/null || systemctl reload nginx 2>/dev/null || systemctl restart nginx 2>/dev/null || true)
            systemctl stop "presspanel-php*-fpm@${USERNAME}.service" "wpc-php*-fpm@${USERNAME}.service" 2>/dev/null || true
        fi

        echo "[+] Da tam khoa website $DOMAIN thanh cong!"
        exit 0
        ;;

    unsuspend)
        echo "[+] Mo khoa website $DOMAIN cua user $USERNAME ($WEBSERVER)..."
        # 1. Mo khoa tai khoan Linux user
        if [ "$USERNAME" != "root" ] && [ "$USERNAME" != "presspanel" ] && [ "$USERNAME" != "wpc" ] && id "$USERNAME" &>/dev/null; then
            usermod -U "$USERNAME" 2>/dev/null || true
        fi

        DOMAIN_DIR="/home/$USERNAME/domains/$DOMAIN"
        [ ! -d "$DOMAIN_DIR" ] && DOMAIN_DIR="/home/$USERNAME/httpdocs/$DOMAIN"
        DOC_ROOT="$DOMAIN_DIR/public_html"

        # 2. Xu ly OpenLiteSpeed
        if [ "$WEBSERVER" = "ols" ] || [ -d "/usr/local/lsws/conf/vhosts/$DOMAIN" ]; then
            VH_DIR="/usr/local/lsws/conf/vhosts/$DOMAIN"
            if [ -f "$VH_DIR/vhconf.conf.active" ]; then
                mv -f "$VH_DIR/vhconf.conf.active" "$VH_DIR/vhconf.conf" 2>/dev/null || true
            else
                PHP_NUM=$(echo "$PHP_VER" | tr -d '.')
                [ -z "$PHP_NUM" ] && PHP_NUM="84"
                if [ -f "$WPC_DIR/templates/vhost_ols/default.tpl" ]; then
                    sed -e "s/{{DOMAIN}}/$DOMAIN/g" \
                        -e "s/{{PHP_VERSION}}/$PHP_NUM/g" \
                        -e "s/{{USERNAME}}/$USERNAME/g" \
                        -e "s|{{DOCUMENT_ROOT}}|$DOC_ROOT|g" \
                        "$WPC_DIR/templates/vhost_ols/default.tpl" > "$VH_DIR/vhconf.conf"
                fi
                setup_ols_vhost_php "$DOMAIN" "$USERNAME" "$PHP_VER" "$HOSTING_USER" "$VH_DIR/vhconf.conf"
            fi
            sed -i 's/\r$//' "$VH_DIR/vhconf.conf" 2>/dev/null || true
            chmod 755 "$VH_DIR" 2>/dev/null || true
            chmod 644 "$VH_DIR/vhconf.conf" 2>/dev/null || true
            chown -R lsadm:lsadm "$VH_DIR" 2>/dev/null || true
            
            # Chuan hoa phan quyen 0711 Shared Hosting
            chmod 711 "/home" 2>/dev/null || true
            chmod 711 "/home/$USERNAME" 2>/dev/null || true
            chmod 711 "/home/$USERNAME/domains" 2>/dev/null || true
            chmod 711 "$DOMAIN_DIR" 2>/dev/null || true
            if [ -d "$DOC_ROOT" ]; then
                chmod 755 "$DOC_ROOT" 2>/dev/null || true
                find "$DOC_ROOT" -type d -exec chmod 755 {} + 2>/dev/null || true
                find "$DOC_ROOT" -type f -exec chmod 644 {} + 2>/dev/null || true
            fi
            if id "$USERNAME" &>/dev/null; then
                chown -R "$USERNAME:$USERNAME" "$DOMAIN_DIR" 2>/dev/null || true
                for svc_u in presspanel wpc nobody www-data; do
                    if id "$svc_u" &>/dev/null; then
                        usermod -a -G "$USERNAME" "$svc_u" 2>/dev/null || true
                    fi
                done
            fi
            
            mkdir -p /tmp/lshttpd && chmod 1777 /tmp/lshttpd 2>/dev/null || true
            pkill -9 -u "$USERNAME" -f "lsphp" 2>/dev/null || true
            rm -f "/tmp/lshttpd/lsphp_${USERNAME}.sock" 2>/dev/null || true
            /usr/local/lsws/bin/lswsctrl restart 2>/dev/null || systemctl restart lsws 2>/dev/null || systemctl restart lshttpd 2>/dev/null || true
        fi

        # 3. Xu ly Nginx
        if [ "$WEBSERVER" = "nginx" ] || [ -f "/etc/nginx/conf.d/$DOMAIN.conf" ]; then
            NGX_CONF="/etc/nginx/conf.d/$DOMAIN.conf"
            if [ -f "$NGX_CONF.active" ]; then
                mv -f "$NGX_CONF.active" "$NGX_CONF" 2>/dev/null || true
            fi
            systemctl start "presspanel-php*-fpm@${USERNAME}.service" "wpc-php*-fpm@${USERNAME}.service" 2>/dev/null || true
            nginx -t 2>/dev/null && (nginx -s reload 2>/dev/null || systemctl reload nginx 2>/dev/null || systemctl restart nginx 2>/dev/null || true)
        fi

        echo "[+] Da mo khoa website $DOMAIN thanh cong!"
        exit 0
        ;;

    reload-vhost)
        echo "[+] Reload VirtualHost cho $DOMAIN cua user $USERNAME ($WEBSERVER, PHP $PHP_VER)..."
        DOMAIN_DIR="/home/$USERNAME/domains/$DOMAIN"
        [ ! -d "$DOMAIN_DIR" ] && DOMAIN_DIR="/home/$USERNAME/httpdocs/$DOMAIN"
        DOC_ROOT="$DOMAIN_DIR/public_html"

        # 1. Chuẩn hóa phân quyền Shared Hosting 0711 cho user và domain
        chmod 711 "/home" 2>/dev/null || true
        chmod 711 "/home/$USERNAME" 2>/dev/null || true
        chmod 711 "/home/$USERNAME/domains" 2>/dev/null || true
        chmod 711 "$DOMAIN_DIR" 2>/dev/null || true
        if [ -d "$DOC_ROOT" ]; then
            chmod 755 "$DOC_ROOT" 2>/dev/null || true
            find "$DOC_ROOT" -type d -exec chmod 755 {} + 2>/dev/null || true
            find "$DOC_ROOT" -type f -exec chmod 644 {} + 2>/dev/null || true
        fi

        if id "$USERNAME" &>/dev/null; then
            chown -R "$USERNAME:$USERNAME" "$DOMAIN_DIR" 2>/dev/null || true
            for svc_u in presspanel wpc nobody www-data; do
                if id "$svc_u" &>/dev/null; then
                    usermod -a -G "$USERNAME" "$svc_u" 2>/dev/null || true
                fi
            done
        fi

        # 2. Xử lý OpenLiteSpeed
        if [ "$WEBSERVER" = "ols" ] || [ -d "/usr/local/lsws/conf/vhosts/$DOMAIN" ]; then
            VH_DIR="/usr/local/lsws/conf/vhosts/$DOMAIN"
            VH_CONF="$VH_DIR/vhconf.conf"
            if [ -f "$VH_CONF" ]; then
                # Xóa toàn bộ ký tự \r (CR) gây hỏng heredoc OLS
                sed -i 's/\r$//' "$VH_CONF" 2>/dev/null || true

                # Thay thế triệt để các placeholder {{PHP_VERSION}} hoặc {{PHP_NUM}} còn sót lại để diệt lỗi shell metacharacters / chaining (403)
                PHP_NUM=$(echo "$PHP_VER" | tr -d '.')
                [ -z "$PHP_NUM" ] && PHP_NUM="82"
                sed -i "/^[[:space:]]*path[[:space:]]\+.*lsphp.*[{}]/c\  path                    /usr/local/lsws/lsphp${PHP_NUM}/bin/lsphp" "$VH_CONF" 2>/dev/null || true
                sed -i "s/{{PHP_VERSION}}/$PHP_NUM/g" "$VH_CONF" 2>/dev/null || true
                sed -i "s/{{PHP_NUM}}/$PHP_NUM/g" "$VH_CONF" 2>/dev/null || true
                sed -i -E "s|/usr/local/lsws/lsphp\{\{[^}]+\}\}/bin/lsphp|/usr/local/lsws/lsphp${PHP_NUM}/bin/lsphp|g" "$VH_CONF" 2>/dev/null || true

                # Kiểm tra binary lsphp, nếu phiên bản được chọn không tồn tại, tự động fallback về binary có sẵn trên máy để không bao giờ bị 403
                CURR_BIN=$(grep -E '^[[:space:]]*path[[:space:]]+' "$VH_CONF" | awk '{print $2}' | head -n 1)
                if [ -n "$CURR_BIN" ] && [ ! -x "$CURR_BIN" ]; then
                    for fb in 84 83 82 81 74; do
                        if [ -x "/usr/local/lsws/lsphp${fb}/bin/lsphp" ]; then
                            sed -i -E "s|path[[:space:]]+.*|path                    /usr/local/lsws/lsphp${fb}/bin/lsphp|g" "$VH_CONF" 2>/dev/null || true
                            break
                        fi
                    done
                fi

                chmod 755 "$VH_DIR" 2>/dev/null || true
                chmod 644 "$VH_CONF" 2>/dev/null || true
                chown -R lsadm:lsadm "$VH_DIR" 2>/dev/null || true

                # Dọn socket cũ và đảm bảo sticky bit /tmp/lshttpd
                pkill -9 -u "$USERNAME" -f "lsphp" 2>/dev/null || true
                rm -f "/tmp/lshttpd/lsphp_${USERNAME}.sock" 2>/dev/null || true
                mkdir -p /tmp/lshttpd && chmod 1777 /tmp/lshttpd 2>/dev/null || true

                # Khởi động lại OLS
                if [ "${SKIP_RELOAD:-0}" != "1" ]; then
                    /usr/local/lsws/bin/lswsctrl restart 2>/dev/null || systemctl restart lsws 2>/dev/null || systemctl restart lshttpd 2>/dev/null || true
                fi
            fi
        fi

        # 3. Xử lý Nginx
        if [ "$WEBSERVER" = "nginx" ] || [ -f "/etc/nginx/conf.d/$DOMAIN.conf" ]; then
            nginx -t 2>/dev/null && (nginx -s reload 2>/dev/null || systemctl reload nginx 2>/dev/null || systemctl restart nginx 2>/dev/null || true)
        fi
        exit 0
        ;;

    ssl)
        echo "[+] Cap phat SSL Let's Encrypt cho $DOMAIN..."
        SSL_WEBROOT="/home/$USERNAME/domains/$DOMAIN/public_html"
        [ ! -d "$SSL_WEBROOT" ] && SSL_WEBROOT="/home/$USERNAME/httpdocs/$DOMAIN"
        if command -v certbot &>/dev/null; then
            certbot certonly --webroot -w "$SSL_WEBROOT" -d "$DOMAIN" --non-interactive --agree-tos -m "admin@$DOMAIN" || true
        fi
        # Tự động đồng bộ chứng chỉ Let's Encrypt mới cấp hoặc tạo fallback tự ký
        ensure_ssl_certs "$DOMAIN" "$USERNAME"
        if [ "$WEBSERVER" = "ols" ] || [ -d "/usr/local/lsws/conf/vhosts/$DOMAIN" ]; then
            /usr/local/lsws/bin/lswsctrl reload 2>/dev/null || systemctl reload lsws 2>/dev/null || true
        fi
        if [ "$WEBSERVER" = "nginx" ] || [ -f "/etc/nginx/conf.d/$DOMAIN.conf" ]; then
            nginx -t 2>/dev/null && (nginx -s reload 2>/dev/null || systemctl reload nginx 2>/dev/null || true)
        fi
        exit 0
        ;;

    apply-php-ini)
        echo "[+] Ap dung cau hinh php.ini cho $DOMAIN (User: $USERNAME, Webserver: $WEBSERVER)..."
        DOC_ROOT="/home/$USERNAME/domains/$DOMAIN/public_html"
        [ ! -d "$DOC_ROOT" ] && DOC_ROOT="/home/$USERNAME/httpdocs/$DOMAIN"
        mkdir -p "$DOC_ROOT" 2>/dev/null || true

        # 1. Đưa tệp tạm /tmp/wpc_phpini_${DOMAIN}.ini vào $DOC_ROOT/.user.ini nếu có
        TMP_INI="/tmp/wpc_phpini_${DOMAIN}.ini"
        if [ -f "$TMP_INI" ]; then
            cp -f "$TMP_INI" "$DOC_ROOT/.user.ini" 2>/dev/null || true
            rm -f "$TMP_INI" 2>/dev/null || true
        fi

        # 2. Phân quyền chuẩn cho file .user.ini
        if [ -f "$DOC_ROOT/.user.ini" ]; then
            if id "$USERNAME" &>/dev/null; then
                chown "$USERNAME:$USERNAME" "$DOC_ROOT/.user.ini" 2>/dev/null || true
            fi
            chmod 644 "$DOC_ROOT/.user.ini" 2>/dev/null || true
            touch "$DOC_ROOT/.user.ini" 2>/dev/null || true
        fi

        # 2.5 Đồng bộ thư mục conf.d riêng của user để PHP_INI_SCAN_DIR ngắt nạp .so thực tế trong RAM
        for pver in 5.6 7.0 7.1 7.2 7.3 7.4 8.0 8.1 8.2 8.3 8.4 8.5; do
            U_CONF_D="/etc/php/${pver}/fpm/users/${USERNAME}/conf.d"
            U_ENV="/etc/php/${pver}/fpm/users/${USERNAME}.env"
            if [ -d "/etc/php/${pver}/fpm/users" ] || [ -f "/etc/php/${pver}/fpm/users/${USERNAME}.conf" ]; then
                mkdir -p "$U_CONF_D" 2>/dev/null || true
                chmod 755 "$U_CONF_D" 2>/dev/null || true
                echo "PHP_INI_SCAN_DIR=$U_CONF_D" > "$U_ENV" 2>/dev/null || true
                chmod 644 "$U_ENV" 2>/dev/null || true

                SRC_DIR=""
                for cdir in "/etc/php/${pver}/fpm/conf.d" "/etc/php/${pver}/cli/conf.d" "/etc/php/${pver}/mods-available" "/usr/local/lsws/lsphp$(echo "$pver" | tr -d '.')/etc/php.d" "/etc/php.d"; do
                    if [ -d "$cdir" ] && [ -n "$(ls -A "$cdir"/*.ini 2>/dev/null)" ]; then
                        SRC_DIR="$cdir"
                        break
                    fi
                done

                if [ -n "$SRC_DIR" ]; then
                    # Mặc định symlink tất cả core module nếu chưa có
                    for inifile in "$SRC_DIR"/*.ini; do
                        [ -f "$inifile" ] || continue
                        base_ini=$(basename "$inifile")
                        case "$base_ini" in
                            *opcache*|*redis*|*imagick*|*soap*|*memcache*|*intl*|*xdebug*|*bcmath*) ;;
                            *) [ ! -e "$U_CONF_D/$base_ini" ] && ln -sf "$inifile" "$U_CONF_D/$base_ini" 2>/dev/null || true ;;
                        esac
                    done

                    # Đảm bảo mysqlnd load trước mysqli (tránh lỗi undefined symbol)
                    rm -f "$U_CONF_D/mysqli.ini" "$U_CONF_D/mysqlnd.ini" "$U_CONF_D/pdo_mysql.ini" 2>/dev/null || true
                    for mdir in "/etc/php/${pver}/fpm/conf.d" "/etc/php/${pver}/mods-available" "/etc/php/${pver}/cli/conf.d"; do
                        [ -f "$mdir/mysqlnd.ini" ] && ln -sf "$mdir/mysqlnd.ini" "$U_CONF_D/10-mysqlnd.ini" 2>/dev/null || true
                        [ -f "$mdir/10-mysqlnd.ini" ] && ln -sf "$mdir/10-mysqlnd.ini" "$U_CONF_D/10-mysqlnd.ini" 2>/dev/null || true
                        [ -f "$mdir/mysqli.ini" ] && ln -sf "$mdir/mysqli.ini" "$U_CONF_D/20-mysqli.ini" 2>/dev/null || true
                        [ -f "$mdir/20-mysqli.ini" ] && ln -sf "$mdir/20-mysqli.ini" "$U_CONF_D/20-mysqli.ini" 2>/dev/null || true
                        [ -f "$mdir/pdo_mysql.ini" ] && ln -sf "$mdir/pdo_mysql.ini" "$U_CONF_D/20-pdo_mysql.ini" 2>/dev/null || true
                        [ -f "$mdir/20-pdo_mysql.ini" ] && ln -sf "$mdir/20-pdo_mysql.ini" "$U_CONF_D/20-pdo_mysql.ini" 2>/dev/null || true
                    done

                    if [ -f "$DOC_ROOT/.user.ini" ]; then
                        # OPcache
                        OP_EN=$(grep -E "^opcache.enable" "$DOC_ROOT/.user.ini" 2>/dev/null | awk -F'=' '{print $2}' | tr -d ' ' || true)
                        if [ "$OP_EN" = "0" ] || [ "$OP_EN" = "Off" ] || [ "$OP_EN" = "off" ]; then
                            rm -f "$U_CONF_D"/*opcache*.ini 2>/dev/null || true
                        else
                            for f in "$SRC_DIR"/*opcache*.ini; do [ -f "$f" ] && ln -sf "$f" "$U_CONF_D/$(basename "$f")" 2>/dev/null || true; done
                        fi

                        # Xdebug
                        XD_EN=$(grep -E "^xdebug.mode" "$DOC_ROOT/.user.ini" 2>/dev/null | awk -F'=' '{print $2}' | tr -d ' ' || true)
                        if [ "$XD_EN" = "off" ] || [ -z "$XD_EN" ]; then
                            rm -f "$U_CONF_D"/*xdebug*.ini 2>/dev/null || true
                        else
                            for f in "$SRC_DIR"/*xdebug*.ini; do [ -f "$f" ] && ln -sf "$f" "$U_CONF_D/$(basename "$f")" 2>/dev/null || true; done
                        fi

                        DIS_CLS=$(grep -E "^disable_classes" "$DOC_ROOT/.user.ini" 2>/dev/null || true)
                        # Imagick
                        if echo "$DIS_CLS" | grep -qi "Imagick"; then
                            rm -f "$U_CONF_D"/*imagick*.ini 2>/dev/null || true
                        else
                            for f in "$SRC_DIR"/*imagick*.ini; do [ -f "$f" ] && ln -sf "$f" "$U_CONF_D/$(basename "$f")" 2>/dev/null || true; done
                        fi

                        # Redis
                        if echo "$DIS_CLS" | grep -qi "Redis"; then
                            rm -f "$U_CONF_D"/*redis*.ini 2>/dev/null || true
                        else
                            for f in "$SRC_DIR"/*redis*.ini; do [ -f "$f" ] && ln -sf "$f" "$U_CONF_D/$(basename "$f")" 2>/dev/null || true; done
                        fi

                        # SOAP
                        if echo "$DIS_CLS" | grep -qi "Soap"; then
                            rm -f "$U_CONF_D"/*soap*.ini 2>/dev/null || true
                        else
                            for f in "$SRC_DIR"/*soap*.ini; do [ -f "$f" ] && ln -sf "$f" "$U_CONF_D/$(basename "$f")" 2>/dev/null || true; done
                        fi

                        # Memcached
                        if echo "$DIS_CLS" | grep -qi "Memcached"; then
                            rm -f "$U_CONF_D"/*memcache*.ini 2>/dev/null || true
                        else
                            for f in "$SRC_DIR"/*memcache*.ini; do [ -f "$f" ] && ln -sf "$f" "$U_CONF_D/$(basename "$f")" 2>/dev/null || true; done
                        fi

                        # Intl
                        if echo "$DIS_CLS" | grep -qi "Collator"; then
                            rm -f "$U_CONF_D"/*intl*.ini 2>/dev/null || true
                        else
                            for f in "$SRC_DIR"/*intl*.ini; do [ -f "$f" ] && ln -sf "$f" "$U_CONF_D/$(basename "$f")" 2>/dev/null || true; done
                        fi
                    fi
                fi
            fi
        done

        # 3. Xử lý OpenLiteSpeed: Cập nhật phpIniOverride trong vhconf.conf
        if [ "$WEBSERVER" = "ols" ] || [ -f "/usr/local/lsws/conf/vhosts/$DOMAIN/vhconf.conf" ]; then
            VH_CONF="/usr/local/lsws/conf/vhosts/$DOMAIN/vhconf.conf"
            if [ -f "$VH_CONF" ] && [ -f "$DOC_ROOT/.user.ini" ]; then
                # Đảm bảo extprocessor có chỉ thị env PHP_INI_SCAN_DIR
                if ! grep -q "PHP_INI_SCAN_DIR" "$VH_CONF"; then
                    sed -i "/extprocessor[[:space:]]\+lsphp_${USERNAME}[[:space:]]*{/,/^[[:space:]]*}/ s/env[[:space:]]\+LSAPI_CHILDREN=\([0-9]\+\)/env                     LSAPI_CHILDREN=\1\n  env                     PHP_INI_SCAN_DIR=\/etc\/php\/${PHP_VER}\/fpm\/users\/${USERNAME}\/conf.d/" "$VH_CONF" 2>/dev/null || true
                fi

                # Xóa block phpIniOverride cũ nếu có
                sed -i '/phpIniOverride[[:space:]]*{/,/^[[:space:]]*}/d' "$VH_CONF" 2>/dev/null || true

                # Tạo block phpIniOverride mới từ .user.ini theo đúng chuẩn OpenLiteSpeed:
                # php_value directive_name value
                # php_flag boolean_directive On|Off
                echo "" >> "$VH_CONF"
                echo "phpIniOverride  {" >> "$VH_CONF"
                while IFS='=' read -r key val || [ -n "$key" ]; do
                    clean_k=$(echo "$key" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')
                    clean_v=$(echo "$val" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/^["'"'"']//' -e 's/["'"'"']$//')
                    [ -z "$clean_k" ] && continue
                    case "$clean_k" in \#*|\;*) continue ;; esac
                    
                    if [ "$clean_k" = "display_errors" ]; then
                        clean_flag="Off"
                        if [ "$clean_v" = "1" ] || [ "$clean_v" = "On" ] || [ "$clean_v" = "on" ] || [ "$clean_v" = "true" ]; then
                            clean_flag="On"
                        fi
                        echo "  php_flag $clean_k $clean_flag" >> "$VH_CONF"
                    elif [ "$clean_k" = "opcache.enable" ]; then
                        if [ "$clean_v" = "0" ] || [ "$clean_v" = "Off" ] || [ "$clean_v" = "off" ] || [ "$clean_v" = "false" ]; then
                            echo "  php_admin_flag opcache.enable Off" >> "$VH_CONF"
                        fi
                    elif [ "$clean_k" = "disable_classes" ] || [ "$clean_k" = "disable_functions" ]; then
                        echo "  php_admin_value $clean_k \"$clean_v\"" >> "$VH_CONF"
                    else
                        echo "  php_value $clean_k $clean_v" >> "$VH_CONF"
                    fi
                done < "$DOC_ROOT/.user.ini"
                echo "}" >> "$VH_CONF"

                # QUAN TRỌNG: Kill toàn bộ tiến trình lsphp cũ của user này để giải phóng worker đang giữ cache trong bộ nhớ
                pkill -9 -u "$USERNAME" -f "lsphp" 2>/dev/null || true
                rm -f "/tmp/lshttpd/lsphp_${USERNAME}.sock" 2>/dev/null || true

                # Khởi động lại / reload OLS
                if [ "${SKIP_RELOAD:-0}" != "1" ]; then
                    /usr/local/lsws/bin/lswsctrl restart 2>/dev/null || systemctl restart lsws 2>/dev/null || systemctl restart lshttpd 2>/dev/null || true
                fi
            fi
        fi

        # 4. Xử lý Nginx: Đồng bộ cấu hình pool PHP-FPM của user từ .user.ini và khởi động lại dịch vụ
        if [ "$WEBSERVER" = "nginx" ] || [ -f "/etc/nginx/conf.d/$DOMAIN.conf" ]; then
            for pver in 5.6 7.0 7.1 7.2 7.3 7.4 8.0 8.1 8.2 8.3 8.4 8.5; do
                U_CONF="/etc/php/${pver}/fpm/users/${USERNAME}.conf"
                if [ -f "$U_CONF" ] && [ -f "$DOC_ROOT/.user.ini" ]; then
                    # Xóa block extension cũ nếu có
                    sed -i -E '/; --- (PRESSPANEL|WPC) PHP EXTENSIONS CONFIGURATION ---/,/; --- END (PRESSPANEL|WPC) PHP EXTENSIONS CONFIGURATION ---/d' "$U_CONF" 2>/dev/null || true

                    EXT_BLOCK="\n; --- PRESSPANEL PHP EXTENSIONS CONFIGURATION ---"
                    OP_ENABLE=$(grep -E "^opcache.enable" "$DOC_ROOT/.user.ini" 2>/dev/null | awk -F'=' '{print $2}' | tr -d ' ' || true)
                    if [ "$OP_ENABLE" = "0" ] || [ "$OP_ENABLE" = "Off" ] || [ "$OP_ENABLE" = "off" ] || [ "$OP_ENABLE" = "false" ]; then
                        EXT_BLOCK="${EXT_BLOCK}\nphp_admin_flag[opcache.enable] = off"
                    fi

                    XD_MODE=$(grep -E "^xdebug.mode" "$DOC_ROOT/.user.ini" 2>/dev/null | awk -F'=' '{print $2}' | tr -d ' ' || true)
                    if [ -n "$XD_MODE" ] && [ "$XD_MODE" != "off" ]; then
                        EXT_BLOCK="${EXT_BLOCK}\nphp_admin_value[xdebug.mode] = $XD_MODE"
                    else
                        EXT_BLOCK="${EXT_BLOCK}\nphp_admin_value[xdebug.mode] = off"
                    fi

                    DIS_CLS=$(grep -E "^disable_classes" "$DOC_ROOT/.user.ini" 2>/dev/null | sed -E 's/^disable_classes[[:space:]]*=[[:space:]]*"?([^"]*)"?/\1/' || true)
                    if [ -n "$DIS_CLS" ]; then
                        EXT_BLOCK="${EXT_BLOCK}\nphp_admin_value[disable_classes] = \"$DIS_CLS\""
                    else
                        EXT_BLOCK="${EXT_BLOCK}\nphp_admin_value[disable_classes] = \"\""
                    fi
                    EXT_BLOCK="${EXT_BLOCK}\n; --- END PRESSPANEL PHP EXTENSIONS CONFIGURATION ---"

                    printf '%b\n' "$EXT_BLOCK" >> "$U_CONF"
                fi
                systemctl restart "presspanel-php${pver}-fpm@${USERNAME}.service" "wpc-php${pver}-fpm@${USERNAME}.service" 2>/dev/null || true
            done
            nginx -s reload 2>/dev/null || systemctl reload nginx 2>/dev/null || true
        fi

        echo "[+] Da ap dung cau hinh php.ini cho $DOMAIN thanh cong!"
        exit 0
        ;;

    rewrite-all)
        echo "[+] Rewrite toan bo cau hinh webserver: $WEBSERVER..."
        ensure_firewall_ports
        ensure_server_default_ssl

        if [ "$WEBSERVER" = "ols" ]; then
            # 1. Dọn dẹp và dừng TOÀN BỘ tiến trình / service PHP-FPM riêng của user VÀ hệ thống
            echo "[+] Dang chuyen sang OLS: Tat cac service PHP-FPM nguoi dung va he thong..."
            systemctl stop "presspanel-php*-fpm@*" "wpc-php*-fpm@*" 2>/dev/null || true
            systemctl disable "presspanel-php*-fpm@*" "wpc-php*-fpm@*" 2>/dev/null || true
            for pver in 5.6 7.0 7.1 7.2 7.3 7.4 8.0 8.1 8.2 8.3 8.4 8.5; do
                systemctl stop "presspanel-php${pver}-fpm@*.service" "wpc-php${pver}-fpm@*.service" 2>/dev/null || true
                systemctl disable "presspanel-php${pver}-fpm@*.service" "wpc-php${pver}-fpm@*.service" 2>/dev/null || true
                systemctl stop "php${pver}-fpm" 2>/dev/null || true
                systemctl disable "php${pver}-fpm" 2>/dev/null || true
            done
            pkill -9 -f "php-fpm" 2>/dev/null || true
            # Xóa socket và pid của php-fpm
            rm -f /run/php/php*-fpm*.sock /run/php/php*-fpm*.pid /var/run/php/php*-fpm*.sock 2>/dev/null || true
            # Tắt và dừng Nginx để giải phóng port 80/443 cho OLS
            systemctl stop nginx 2>/dev/null || true
            systemctl disable nginx 2>/dev/null || true

            # 2. Đảm bảo thư mục runtime socket của OLS tồn tại và có quyền 1777
            mkdir -p /tmp/lshttpd 2>/dev/null || true
            chmod 1777 /tmp/lshttpd 2>/dev/null || true

            # 3. Chuẩn hóa phân quyền 711 toàn bộ /home để tránh lỗi 403 OLS
            chmod 711 /home 2>/dev/null || true
            for udir in /home/*; do
                if [ -d "$udir" ]; then
                    u=$(basename "$udir")
                    if [ "$u" != "presspanel" ] && [ "$u" != "wpc" ]; then
                        chmod 711 "$udir" 2>/dev/null || true
                        [ -d "$udir/domains" ] && chmod 711 "$udir/domains" 2>/dev/null || true
                        for ddir in "$udir/domains"/*; do
                            [ -d "$ddir" ] && chmod 711 "$ddir" 2>/dev/null || true
                            if [ -d "$ddir/public_html" ]; then
                                chmod 755 "$ddir/public_html" 2>/dev/null || true
                                find "$ddir/public_html" -type d -exec chmod 755 {} + 2>/dev/null || true
                                find "$ddir/public_html" -type f -exec chmod 644 {} + 2>/dev/null || true
                            fi
                        done
                    fi
                fi
            done

            # 4. Cấu hình OLS
            OLS_CONF="/usr/local/lsws/conf/httpd_config.conf"
            if [ -f "$OLS_CONF" ]; then
                # Sửa restrained 1 thành restrained 0 cho tất cả vhost
                sed -i 's/restrained[[:space:]]\+1/restrained              0/g' "$OLS_CONF" 2>/dev/null || true
                sed -i 's/allowSymbolLink[[:space:]]\+[01]/allowSymbolLink         2/g' "$OLS_CONF" 2>/dev/null || true

                # Bổ sung setUIDMode 2 (User Home UID) cho tất cả virtualhost chưa có
                awk '
                    /virtualhost[[:space:]]+[^{]+{/ { in_vh=1; has_uid=0 }
                    in_vh && /setUIDMode/ { has_uid=1 }
                    in_vh && /}/ {
                        if (!has_uid) print "  setUIDMode              2"
                        in_vh=0
                    }
                    { print }
                ' "$OLS_CONF" > "$OLS_CONF.tmp" 2>/dev/null && mv "$OLS_CONF.tmp" "$OLS_CONF" 2>/dev/null || true

                # Đổi port 8088 thành 80 bất kể định dạng có khoảng trắng
                sed -i -E 's/address[[:space:]]+(\*:|0\.0\.0\.0:|\[::\]:)?8088/address *:80/g' "$OLS_CONF" || true
                sed -i 's/address *:8088/address *:80/g' "$OLS_CONF" || true
                sed -i 's/:8088/:80/g' "$OLS_CONF" || true
                sed -i 's/listener Default {/listener HTTP_80 {/g' "$OLS_CONF" || true

                # Bổ sung listener HTTPS_443 (HTTP/2 & HTTP/3 QUIC) vào OLS
                setup_ols_https_listener

                # Dọn sạch các dòng map bị chèn nhầm vào errorlog
                sed -i '/errorlog logs\/error\.log {/,/}/ { /map[[:space:]]/d }' "$OLS_CONF" || true
                # Vô hiệu hóa map Example * mặc định cướp toàn bộ domain
                sed -i 's/map[[:space:]]\+Example[[:space:]]\+\*/# map Example */g' "$OLS_CONF" || true

                # Duyệt qua từng vhost OLS để đảm bảo có SSL, vhssl và map vào cả HTTP_80 & HTTPS_443
                for vh_conf in /usr/local/lsws/conf/vhosts/*/vhconf.conf; do
                    [ -f "$vh_conf" ] || continue
                    vh_dom=$(basename "$(dirname "$vh_conf")")
                    if [ "$vh_dom" = "Example" ] || [ "$vh_dom" = "phpmyadmin" ] || [ "$vh_dom" = "presspanel_acme" ]; then
                        continue
                    fi

                    # Tìm user sở hữu domain này
                    vh_u=""
                    for udir in /home/*; do
                        if [ -d "$udir/domains/$vh_dom" ]; then
                            vh_u=$(basename "$udir")
                            break
                        fi
                    done
                    [ -z "$vh_u" ] && vh_u="admin"

                    # Đảm bảo chứng chỉ SSL hợp lệ cho domain
                    ensure_ssl_certs "$vh_dom" "$vh_u"

                    # Bổ sung block vhssl nếu chưa có
                    if ! grep -q "vhssl" "$vh_conf"; then
                        cat << EOF_VHSSL >> "$vh_conf"

vhssl  {
  keyFile                 \$VH_ROOT/domains/${vh_dom}/ssl/privkey.pem
  certFile                \$VH_ROOT/domains/${vh_dom}/ssl/fullchain.pem
  certChain               1
  sslProtocol             24
  enableQuic              1
  enableHttp3             1
}
EOF_VHSSL
                    else
                        sed -i '/vhssl[[:space:]]*{/,/^[[:space:]]*}/ s/enableQuic[[:space:]]\+0/enableQuic              1/' "$vh_conf" 2>/dev/null || true
                        sed -i '/vhssl[[:space:]]*{/,/^[[:space:]]*}/ s/enableHttp3[[:space:]]\+0/enableHttp3             1/' "$vh_conf" 2>/dev/null || true
                    fi

                    # Bổ sung Alt-Svc header vào context / nếu chưa có
                    if ! grep -q "Alt-Svc" "$vh_conf"; then
                        if grep -q "context[[:space:]]\+/[[:space:]]*{" "$vh_conf"; then
                            sed -i '/context[[:space:]]\+\/[[:space:]]*{/a \  extraHeaders            <<<END_EXTRA_HEADERS\nAlt-Svc: h3=":443"; ma=86400\nEND_EXTRA_HEADERS' "$vh_conf" 2>/dev/null || true
                        fi
                    fi

                    # Map domain vào HTTP_80 và HTTPS_443
                    map_h="$vh_dom, *.$vh_dom"
                    if echo "$vh_dom" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$'; then
                        map_h="$vh_dom"
                    fi

                    has_h80=$(awk '
                        /listener[[:space:]]+(Default|HTTP_80|HTTP)[[:space:]]*{/ { in_l=1 }
                        in_l && /}/ { in_l=0 }
                        in_l && $1=="map" && $2=="'"$vh_dom"'" { print "yes" }
                    ' "$OLS_CONF")
                    if [ "$has_h80" != "yes" ]; then
                        awk -v d="$vh_dom" -v mh="$map_h" '
                            /listener[[:space:]]+(Default|HTTP_80|HTTP)[[:space:]]*{/ { in_listener=1 }
                            in_listener && /}/ {
                                print "    map                      " d " " mh
                                in_listener=0
                            }
                            { print }
                        ' "$OLS_CONF" > "$OLS_CONF.tmp" && mv "$OLS_CONF.tmp" "$OLS_CONF"
                    fi

                    has_h443=$(awk '
                        /listener[[:space:]]+(HTTPS_443|HTTPS)[[:space:]]*{/ { in_l=1 }
                        in_l && /}/ { in_l=0 }
                        in_l && $1=="map" && $2=="'"$vh_dom"'" { print "yes" }
                    ' "$OLS_CONF")
                    if [ "$has_h443" != "yes" ]; then
                        awk -v d="$vh_dom" -v mh="$map_h" '
                            /listener[[:space:]]+(HTTPS_443|HTTPS)[[:space:]]*{/ { in_listener=1 }
                            in_listener && /}/ {
                                print "    map                      " d " " mh
                                in_listener=0
                            }
                            { print }
                        ' "$OLS_CONF" > "$OLS_CONF.tmp" && mv "$OLS_CONF.tmp" "$OLS_CONF"
                    fi
                done
                
                # Phân quyền 644 để panel có thể đọc trực tiếp
                chmod 755 /usr/local/lsws/conf 2>/dev/null || true
                chmod 644 "$OLS_CONF" 2>/dev/null || true
                
                # Kích hoạt và khởi động lại lsws
                systemctl enable lsws 2>/dev/null || systemctl enable lshttpd 2>/dev/null || true
                if [ "${SKIP_RELOAD:-0}" != "1" ]; then
                    /usr/local/lsws/bin/lswsctrl restart 2>/dev/null || systemctl restart lsws 2>/dev/null || systemctl restart lshttpd 2>/dev/null || true
                fi

                # Đảm bảo các vhost OLS đang dùng FastCGI Bridge (như PHP 5.6) có service PHP-FPM hoạt động
                for vh in /usr/local/lsws/conf/vhosts/*/vhconf.conf; do
                    if [ -f "$vh" ] && grep -q "type[[:space:]]\+fcgi" "$vh"; then
                        sock_line=$(grep -oE "address[[:space:]]+uds://run/php/php[0-9.]+-fpm-[^[:space:]]+\.sock" "$vh" | head -n 1 || true)
                        if [ -n "$sock_line" ]; then
                            p_ver=$(echo "$sock_line" | sed -nE 's/.*php([0-9.]+)-fpm-.*/\1/p')
                            p_user=$(echo "$sock_line" | sed -nE 's/.*-fpm-([^.]+)\.sock/\1/p')
                            if [ -n "$p_ver" ] && [ -n "$p_user" ]; then
                                systemctl enable "presspanel-php${p_ver}-fpm@${p_user}.service" "wpc-php${p_ver}-fpm@${p_user}.service" 2>/dev/null || true
                                systemctl start "presspanel-php${p_ver}-fpm@${p_user}.service" "wpc-php${p_ver}-fpm@${p_user}.service" 2>/dev/null || true
                                [ -S "/run/php/php${p_ver}-fpm-${p_user}.sock" ] && chmod 666 "/run/php/php${p_ver}-fpm-${p_user}.sock" 2>/dev/null || true
                            fi
                        fi
                    fi
                done
            fi
        elif [ "$WEBSERVER" = "nginx" ]; then
            # Tắt OLS và tiêu diệt triệt để toàn bộ tiến trình lshttpd / lsphp để giải phóng port & RAM
            if pgrep -x "litespeed" >/dev/null 2>&1 || pgrep -x "lshttpd" >/dev/null 2>&1 || systemctl is-active --quiet lshttpd 2>/dev/null || systemctl is-active --quiet lsws 2>/dev/null; then
                echo "[+] Dang chuyen sang Nginx: Dung OLS va tat toan bo tien trinh lsphp..."
                /usr/local/lsws/bin/lswsctrl stop 2>/dev/null || systemctl stop lsws 2>/dev/null || systemctl stop lshttpd 2>/dev/null || true
                pkill -9 -f "openlitespeed" 2>/dev/null || true
                pkill -9 -f "lshttpd" 2>/dev/null || true
                pkill -9 -f "lsphp" 2>/dev/null || true
                pkill -9 -f "lscgid" 2>/dev/null || true
                rm -rf /tmp/lshttpd/*.sock 2>/dev/null || true
            fi
            systemctl is-enabled --quiet lsws 2>/dev/null && systemctl disable lsws 2>/dev/null || true
            systemctl is-enabled --quiet lshttpd 2>/dev/null && systemctl disable lshttpd 2>/dev/null || true

            # Chuẩn bị cấu hình Nginx
            mkdir -p /etc/nginx/conf.d /etc/nginx/sites-available /etc/nginx/sites-enabled /etc/nginx/rewrite
            [ ! -f "/etc/nginx/rewrite/$DOMAIN.conf" ] && touch "/etc/nginx/rewrite/$DOMAIN.conf" 2>/dev/null || true
            rm -f /etc/nginx/sites-enabled/default 2>/dev/null || true

            # Chuẩn hóa phân quyền 711 /home (bỏ qua ensure_ssl_certs lặp lại nếu SKIP_RELOAD=1 vì add sẽ xử lý từng domain)
            chmod 711 /home 2>/dev/null || true
            for udir in /home/*; do
                if [ -d "$udir" ]; then
                    u=$(basename "$udir")
                    if [ "$u" != "presspanel" ] && [ "$u" != "wpc" ]; then
                        chmod 711 "$udir" 2>/dev/null || true
                        [ -d "$udir/domains" ] && chmod 711 "$udir/domains" 2>/dev/null || true
                        if [ "${SKIP_RELOAD:-0}" != "1" ]; then
                            for ddir in "$udir/domains"/*; do
                                [ -d "$ddir" ] && chmod 711 "$ddir" 2>/dev/null || true
                                dname=$(basename "$ddir")
                                ensure_ssl_certs "$dname" "$u"
                            done
                        fi
                    fi
                fi
            done

            systemctl is-enabled --quiet openresty 2>/dev/null || systemctl enable openresty 2>/dev/null || systemctl is-enabled --quiet nginx 2>/dev/null || systemctl enable nginx 2>/dev/null || true
            if [ "${SKIP_RELOAD:-0}" != "1" ]; then
                for pver in 5.6 7.0 7.1 7.2 7.3 7.4 8.0 8.1 8.2 8.3 8.4 8.5; do
                    if [ -x "/usr/sbin/php-fpm${pver}" ] || systemctl list-unit-files "php${pver}-fpm.service" &>/dev/null; then
                        systemctl enable "php${pver}-fpm" 2>/dev/null || true
                        systemctl restart "php${pver}-fpm" 2>/dev/null || true
                    fi
                done
                # Tự động khởi động lại toàn bộ pool PHP-FPM độc lập của từng website
                for u_conf in /etc/php/*/fpm/users/*.conf; do
                    [ -f "$u_conf" ] || continue
                    u_name=$(basename "$u_conf" .conf)
                    p_ver=$(echo "$u_conf" | awk -F'/' '{print $(NF-3)}')
                    if [ -n "$p_ver" ] && [ -n "$u_name" ]; then
                        systemctl enable "presspanel-php${p_ver}-fpm@${u_name}.service" "wpc-php${p_ver}-fpm@${u_name}.service" 2>/dev/null || true
                        systemctl restart "presspanel-php${p_ver}-fpm@${u_name}.service" "wpc-php${p_ver}-fpm@${u_name}.service" 2>/dev/null || true
                        # Đảm bảo symlink fallback nếu pool riêng chưa kịp sinh socket
                        if [ ! -S "/run/php/php${p_ver}-fpm-${u_name}.sock" ] && [ -S "/run/php/php${p_ver}-fpm.sock" ]; then
                            ln -sf "/run/php/php${p_ver}-fpm.sock" "/run/php/php${p_ver}-fpm-${u_name}.sock" 2>/dev/null || true
                        fi
                    fi
                done

                # Kiểm tra tính tương thích cấu hình Nginx (QUIC, HTTP3, HTTP2)
                HAS_HTTP3=0
                if nginx -V 2>&1 | grep -q -- "with-http_v3_module"; then
                    HAS_HTTP3=1
                fi
                for n_conf in /etc/nginx/conf.d/*.conf; do
                    [ -f "$n_conf" ] || continue
                    if [ "$HAS_HTTP3" -eq 0 ] || ! nginx -t 2>/dev/null; then
                        sed -i '/quic;/d' "$n_conf" 2>/dev/null || true
                        sed -i '/quic/d' "$n_conf" 2>/dev/null || true
                        sed -i '/http3/d' "$n_conf" 2>/dev/null || true
                        sed -i '/Alt-Svc/d' "$n_conf" 2>/dev/null || true
                        sed -i '/QUIC-Status/d' "$n_conf" 2>/dev/null || true
                    fi
                    if ! nginx -t 2>/dev/null; then
                        sed -i '/http2[[:space:]]\+on;/d' "$n_conf" 2>/dev/null || true
                        sed -i 's/listen 443 ssl;/listen 443 ssl http2;/g' "$n_conf" 2>/dev/null || true
                        sed -i 's/listen \[::\]:443 ssl;/listen [::]:443 ssl http2;/g' "$n_conf" 2>/dev/null || true
                    fi
                done

                (systemctl reload openresty 2>/dev/null || systemctl reload nginx 2>/dev/null || systemctl restart openresty 2>/dev/null || systemctl restart nginx 2>/dev/null || true)
            fi
        fi
        exit 0
        ;;

    *)
        echo "[-] Lenh khong hop le: $ACTION"
        exit 1
        ;;
esac
