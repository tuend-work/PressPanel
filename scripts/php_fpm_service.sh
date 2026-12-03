#!/usr/bin/env bash
# ==============================================================================
# WPCloud: php_fpm_service.sh - Quản lý Systemd Service độc lập cho từng User
# Đảm bảo mỗi User / Website sở hữu 1 Service PHP-FPM riêng chạy trong Slice riêng:
#   - Tự động sinh file cấu hình standalone chứa [global] + [pool]
#   - Service chạy trực tiếp dưới Slice=wpc-user-%i.slice
#   - Tự động fallback về pool mặc định nếu pool riêng gặp sự cố để chống lỗi 502
# Cú pháp: php_fpm_service.sh <create|start|stop|restart|reload|delete|set-disable-functions> <username> <php_version> [hosting_user] [disable_functions]
# ==============================================================================

set -uo pipefail

ACTION="${1:-help}"
USERNAME="${2:-}"
PHP_VER="${3:-8.2}"
HOSTING_USER="${4:-$USERNAME}"
CUSTOM_DISABLE_FUNCS="${5:-}"

if [ -z "$USERNAME" ] || [ -z "$PHP_VER" ]; then
    echo "[-] Thiếu tham số: php_fpm_service.sh <create|start|stop|restart|reload|delete|set-disable-functions> <username> <php_version> [hosting_user] [disable_functions]"
    exit 1
fi

SVC_NAME="presspanel-php${PHP_VER}-fpm@${USERNAME}.service"
ALT_SVC_NAME="wpc-php${PHP_VER}-fpm@${USERNAME}.service"
PHP_CONF_DIR="/etc/php/${PHP_VER}/fpm"
USER_CONF_DIR="$PHP_CONF_DIR/users"
CONF_FILE="$USER_CONF_DIR/${USERNAME}.conf"
PID_FILE="/run/php/php${PHP_VER}-fpm-${USERNAME}.pid"
SOCK_FILE="/run/php/php${PHP_VER}-fpm-${USERNAME}.sock"

# Xác định an toàn user worker Webserver (tránh lỗi cannot get uid for user www-data trên RHEL/AlmaLinux)
WORKER_USER="nobody"
if id "www-data" &>/dev/null; then
    WORKER_USER="www-data"
elif id "nginx" &>/dev/null; then
    WORKER_USER="nginx"
elif id "apache" &>/dev/null; then
    WORKER_USER="apache"
elif id "$USERNAME" &>/dev/null; then
    WORKER_USER="$USERNAME"
fi

WORKER_GRP="$WORKER_USER"
if ! getent group "$WORKER_USER" &>/dev/null; then
    if getent group "$USERNAME" &>/dev/null; then
        WORKER_GRP="$USERNAME"
    else
        WORKER_GRP="nobody"
    fi
fi

# Đảm bảo thư mục runtime tồn tại
mkdir -p /run/php /var/run/php /tmp/lshttpd 2>/dev/null || true
chmod 755 /run/php /var/run/php 2>/dev/null || true
chmod 1777 /tmp/lshttpd 2>/dev/null || true
chown -R ${WORKER_USER}:${WORKER_GRP} /run/php /var/run/php 2>/dev/null || true

resolve_fpm_bin() {
    local pver="$1"
    local pnum
    pnum=$(echo "$pver" | tr -d '.')
    if [ -x "/opt/remi/php${pnum}/root/usr/sbin/php-fpm" ]; then
        echo "/opt/remi/php${pnum}/root/usr/sbin/php-fpm"
        return 0
    elif [ -x "/usr/sbin/php-fpm${pver}" ]; then
        echo "/usr/sbin/php-fpm${pver}"
        return 0
    elif [ -x "/usr/sbin/php${pnum}-fpm" ]; then
        echo "/usr/sbin/php${pnum}-fpm"
        return 0
    elif [ -x "/usr/bin/php-fpm${pver}" ]; then
        echo "/usr/bin/php-fpm${pver}"
        return 0
    elif [ -x "/usr/sbin/php-fpm" ]; then
        if /usr/sbin/php-fpm -v 2>&1 | grep -q "PHP ${pver}\."; then
            echo "/usr/sbin/php-fpm"
            return 0
        fi
    fi
    echo ""
}

case "$ACTION" in
    create)
        mkdir -p "$USER_CONF_DIR" 2>/dev/null || true
        
        # 0. Kiểm tra binary PHP-FPM đúng phiên bản trên hệ thống (hỗ trợ cả AlmaLinux/Remi & Debian/Ubuntu)
        PHP_NUM=$(echo "$PHP_VER" | tr -d '.')
        FPM_BIN=$(resolve_fpm_bin "$PHP_VER")

        # Nếu chưa có php-fpm đúng phiên bản trên VPS, tự động cài đặt package tương ứng
        if [ -z "$FPM_BIN" ]; then
            echo "[!] Không tìm thấy PHP-FPM ${PHP_VER}, tự động cài đặt gói hệ thống..."
            if command -v apt-get &>/dev/null; then
                export DEBIAN_FRONTEND=noninteractive
                apt-get update -y 2>/dev/null || true
                apt-get install -y "php${PHP_VER}-fpm" "php${PHP_VER}-cli" "php${PHP_VER}-common" "php${PHP_VER}-mysql" "php${PHP_VER}-curl" 2>/dev/null || true
            elif command -v dnf &>/dev/null || command -v yum &>/dev/null; then
                PKG_MGR="dnf"
                command -v dnf &>/dev/null || PKG_MGR="yum"
                $PKG_MGR install -y "php${PHP_NUM}-php-fpm" "php${PHP_NUM}-php-cli" "php${PHP_NUM}-php-mysqlnd" 2>/dev/null || true
            fi
            FPM_BIN=$(resolve_fpm_bin "$PHP_VER")
        fi

        # Đảm bảo user và group tồn tại (mặc định nologin cho tài khoản hosting/app)
        if ! id "$USERNAME" &>/dev/null; then
            NL_SH="/usr/sbin/nologin"
            [ -x "$NL_SH" ] || NL_SH="/sbin/nologin"
            [ -x "$NL_SH" ] || NL_SH="/bin/false"
            useradd -m -s "$NL_SH" "$USERNAME" 2>/dev/null || true
        fi
        FPM_GRP="$USERNAME"
        if ! getent group "$USERNAME" &>/dev/null; then
            groupadd "$USERNAME" 2>/dev/null || true
            if ! getent group "$USERNAME" &>/dev/null; then
                FPM_GRP="$WORKER_USER"
            fi
        fi

        # Đảm bảo thư mục log, tmp, session của user tồn tại và thuộc quyền sở hữu của user
        mkdir -p "/home/${USERNAME}/logs" "/home/${USERNAME}/.tmp" "/home/${USERNAME}/.sessions" 2>/dev/null || true
        chown -R "${USERNAME}:${FPM_GRP}" "/home/${USERNAME}/logs" "/home/${USERNAME}/.tmp" "/home/${USERNAME}/.sessions" 2>/dev/null || true
        chmod 755 "/home/${USERNAME}/logs" "/home/${USERNAME}/.tmp" "/home/${USERNAME}/.sessions" 2>/dev/null || true

        # 1. Sinh file cấu hình standalone hoàn chỉnh từ template php_fpm_pool.tpl
        TPL_FILE="/opt/presspanel/templates/vhost_nginx/php_fpm_pool.tpl"
        [ ! -f "$TPL_FILE" ] && [ -f "/opt/presspanel/templates/vhost_nginx/php_fpm_pool.tpl" ] && TPL_FILE="/opt/presspanel/templates/vhost_nginx/php_fpm_pool.tpl"
        [ ! -f "$TPL_FILE" ] && TPL_FILE="$(cd "$(dirname "$0")/.." 2>/dev/null && pwd)/templates/vhost_nginx/php_fpm_pool.tpl"

        # Quyết định danh sách disable_functions:
        # - Ưu tiên 1: Tham số truyền vào ($CUSTOM_DISABLE_FUNCS) hoặc biến môi trường DISABLE_FUNCTIONS
        # - Ưu tiên 2: Nếu file $CONF_FILE đã tồn tại trước đó, GIỮ NGUYÊN cấu hình php_admin_value[disable_functions]
        # - Ưu tiên 3: Mặc định an toàn hệ thống
        DEFAULT_DISABLE_FUNCS="exec,passthru,shell_exec,system,proc_open,popen,parse_ini_file,show_source"
        if [ "$USERNAME" = "pma" ] || [ "$USERNAME" = "admin" ]; then
            DEFAULT_DISABLE_FUNCS="exec,passthru,shell_exec,system,proc_open,popen"
        fi

        FINAL_DISABLE_FUNCS=""
        if [ -n "$CUSTOM_DISABLE_FUNCS" ]; then
            FINAL_DISABLE_FUNCS="$CUSTOM_DISABLE_FUNCS"
        elif [ -n "${DISABLE_FUNCTIONS:-}" ]; then
            FINAL_DISABLE_FUNCS="$DISABLE_FUNCTIONS"
        elif [ -f "$CONF_FILE" ]; then
            EXISTING_VAL=$(grep -E '^[;[:space:]]*php_admin_value\[disable_functions\]' "$CONF_FILE" 2>/dev/null | tail -n1 | sed -E 's/^[;[:space:]]*php_admin_value\[disable_functions\][[:space:]]*=[[:space:]]*//' | tr -d '"' | tr -d "'")
            if [ -n "$EXISTING_VAL" ]; then
                FINAL_DISABLE_FUNCS="$EXISTING_VAL"
            fi
        fi

        [ -z "$FINAL_DISABLE_FUNCS" ] && FINAL_DISABLE_FUNCS="$DEFAULT_DISABLE_FUNCS"
        if [ "$FINAL_DISABLE_FUNCS" = "none" ] || [ "$FINAL_DISABLE_FUNCS" = "off" ] || [ "$FINAL_DISABLE_FUNCS" = "empty" ]; then
            FINAL_DISABLE_FUNCS=""
        fi

        if [ -f "$TPL_FILE" ]; then
            sed \
                -e "s|{{PID_FILE}}|$PID_FILE|g" \
                -e "s|{{ERROR_LOG}}|/var/log/php${PHP_VER}-fpm-${USERNAME}.log|g" \
                -e "s|{{LOG_LEVEL}}|notice|g" \
                -e "s|{{PHP_VER}}|$PHP_VER|g" \
                -e "s|{{USERNAME}}|$USERNAME|g" \
                -e "s|{{FPM_GRP}}|$FPM_GRP|g" \
                -e "s|{{SOCK_FILE}}|$SOCK_FILE|g" \
                -e "s|{{WORKER_USER}}|$WORKER_USER|g" \
                -e "s|{{WORKER_GRP}}|$WORKER_GRP|g" \
                -e "s|{{LISTEN_MODE}}|0666|g" \
                -e "s|{{LISTEN_BACKLOG}}|511|g" \
                -e "s|{{PM_DIRECTIVES}}|$(if [ "$USERNAME" = "phpmyadmin" ] || [ "$USERNAME" = "roundcube" ] || [ "$USERNAME" = "webmail" ]; then echo 'pm = ondemand\npm.max_children = 10\npm.process_idle_timeout = 60s\npm.max_requests = 200'; else echo "pm = dynamic\npm.max_children = 10\npm.start_servers = 1\npm.min_spare_servers = 1\npm.max_spare_servers = 1\npm.process_idle_timeout = 60s\npm.max_requests = 200"; fi)|g" \
                -e "s|{{REQUEST_TERMINATE_TIMEOUT}}|0s|g" \
                -e "s|{{REQUEST_SLOWLOG_TIMEOUT}}|0s|g" \
                -e "s|{{SLOWLOG}}|/home/${USERNAME}/logs/php-fpm.slow.log|g" \
                -e "s|{{CATCH_WORKERS_OUTPUT}}|yes|g" \
                -e "s|{{DECORATE_WORKERS_OUTPUT}}|no|g" \
                -e "s|{{CLEAR_ENV}}|no|g" \
                -e "s|{{PM_STATUS_PATH}}|/status-${USERNAME}|g" \
                -e "s|{{PING_PATH}}|/ping-${USERNAME}|g" \
                -e "s|{{PING_RESPONSE}}|pong|g" \
                -e "s|{{RLIMIT_FILES}}|65535|g" \
                -e "s|{{RLIMIT_CORE}}|0|g" \
                -e "s|{{PHP_OPEN_BASEDIR}}|/home/${USERNAME}/:/tmp/:/var/tmp/|g" \
                -e "s|{{PHP_DISABLE_FUNCTIONS}}|$FINAL_DISABLE_FUNCS|g" \
                -e "s|{{CUSTOM_DIRECTIVES}}||g" \
                -e "s|{{EXT_CONFIG}}||g" \
                "$TPL_FILE" > "$CONF_FILE"
            # PHP <= 7.2 không hỗ trợ decorate_workers_output (chỉ có từ PHP 7.3+)
            case "$PHP_VER" in
                5.6|7.0|7.1|7.2)
                    sed -i '/^[;[:space:]]*decorate_workers_output/d' "$CONF_FILE" 2>/dev/null || true
                    ;;
            esac
        else
            cat << EOF > "$CONF_FILE"
[global]
pid = $PID_FILE
error_log = /var/log/php${PHP_VER}-fpm-${USERNAME}.log
log_level = notice
daemonize = no

[${USERNAME}]
user = ${USERNAME}
group = ${FPM_GRP}
listen = $SOCK_FILE
listen.owner = ${WORKER_USER}
listen.group = ${WORKER_GRP}
listen.mode = 0666

pm = dynamic
pm.max_children = 10
pm.start_servers = 2
pm.min_spare_servers = 1
pm.max_spare_servers = 3
pm.max_requests = 500
pm.status_path = /status-${USERNAME}
ping.path = /ping-${USERNAME}

php_admin_value[open_basedir] = /home/${USERNAME}/:/tmp/:/var/tmp/
php_admin_value[upload_tmp_dir] = /home/${USERNAME}/.tmp
php_admin_value[session.save_path] = /home/${USERNAME}/.sessions
php_admin_value[disable_functions] = ${FINAL_DISABLE_FUNCS}
php_admin_flag[log_errors] = on
php_admin_value[error_log] = /home/${USERNAME}/logs/php-fpm.error.log
EOF
        fi

        # 1.1 Tạo thư mục conf.d riêng cho User để kiểm soát nạp Extension qua PHP_INI_SCAN_DIR (giảm tải RAM)
        USER_CONF_D="$USER_CONF_DIR/${USERNAME}/conf.d"
        USER_ENV_FILE="$USER_CONF_DIR/${USERNAME}.env"
        mkdir -p "$USER_CONF_D" 2>/dev/null || true
        chmod 755 "$USER_CONF_D" 2>/dev/null || true
        echo "PHP_INI_SCAN_DIR=$USER_CONF_D" > "$USER_ENV_FILE"
        chmod 644 "$USER_ENV_FILE" 2>/dev/null || true

        # Khởi tạo symlink mặc định (ưu tiên conf.d gốc đã có tiền tố số để đảm bảo thứ tự nạp module)
        SRC_DIR=""
        for cdir in "/etc/opt/remi/php${PHP_NUM}/php.d" "/etc/php/${PHP_VER}/fpm/conf.d" "/etc/php/${PHP_VER}/cli/conf.d" "/etc/php/${PHP_VER}/mods-available" "/etc/php.d"; do
            if [ -d "$cdir" ] && [ -n "$(ls -A "$cdir"/*.ini 2>/dev/null)" ]; then
                SRC_DIR="$cdir"
                break
            fi
        done
        if [ -n "$SRC_DIR" ]; then
            for inifile in "$SRC_DIR"/*.ini; do
                [ -f "$inifile" ] || continue
                [ ! -e "$USER_CONF_D/$(basename "$inifile")" ] && ln -sf "$inifile" "$USER_CONF_D/$(basename "$inifile")" 2>/dev/null || true
            done
        fi

        # Đảm bảo mysqlnd load trước mysqli (tránh lỗi undefined symbol và lỗi thiếu phần mở rộng mysqli)
        rm -f "$USER_CONF_D/mysqli.ini" "$USER_CONF_D/mysqlnd.ini" "$USER_CONF_D/pdo_mysql.ini" 2>/dev/null || true
        if [ ! -d "/etc/opt/remi/php${PHP_NUM}/php.d" ]; then
            for mdir in "/etc/php/${PHP_VER}/fpm/conf.d" "/etc/php/${PHP_VER}/mods-available" "/etc/php/${PHP_VER}/cli/conf.d"; do
                [ -f "$mdir/mysqlnd.ini" ] && ln -sf "$mdir/mysqlnd.ini" "$USER_CONF_D/10-mysqlnd.ini" 2>/dev/null || true
                [ -f "$mdir/10-mysqlnd.ini" ] && ln -sf "$mdir/10-mysqlnd.ini" "$USER_CONF_D/10-mysqlnd.ini" 2>/dev/null || true
                [ -f "$mdir/mysqli.ini" ] && ln -sf "$mdir/mysqli.ini" "$USER_CONF_D/20-mysqli.ini" 2>/dev/null || true
                [ -f "$mdir/20-mysqli.ini" ] && ln -sf "$mdir/20-mysqli.ini" "$USER_CONF_D/20-mysqli.ini" 2>/dev/null || true
                [ -f "$mdir/pdo_mysql.ini" ] && ln -sf "$mdir/pdo_mysql.ini" "$USER_CONF_D/20-pdo_mysql.ini" 2>/dev/null || true
                [ -f "$mdir/20-pdo_mysql.ini" ] && ln -sf "$mdir/20-pdo_mysql.ini" "$USER_CONF_D/20-pdo_mysql.ini" 2>/dev/null || true
                [ -f "$mdir/mbstring.ini" ] && ln -sf "$mdir/mbstring.ini" "$USER_CONF_D/20-mbstring.ini" 2>/dev/null || true
            done
        fi

        # 2. Xoá file pool cũ trong pool.d để tránh trùng lặp
        rm -f "$PHP_CONF_DIR/pool.d/${USERNAME}.conf" 2>/dev/null || true

        # 3. Đảm bảo Systemd Template Service tồn tại: /etc/systemd/system/presspanel-php${PHP_VER}-fpm@.service
        EFF_FPM_CAGE_MODE="${CAGE_RUNTIME_MODE:-strict}"
        if [ -f "/opt/presspanel/data/panel.db" ] && command -v python3 &>/dev/null; then
            DB_FPM_CAGE=$(python3 - "/opt/presspanel/data/panel.db" <<'PYEOF' 2>/dev/null || true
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
            [ -n "$DB_FPM_CAGE" ] && EFF_FPM_CAGE_MODE="$DB_FPM_CAGE"
        fi
        if [ "$EFF_FPM_CAGE_MODE" = "strict" ]; then
            CAGE_SYSTEMD_BLOCK="# Bước B: Cách ly PHP-FPM vào CageFS bằng Systemd Mount Namespace
ProtectSystem=strict
ProtectHome=tmpfs
BindPaths=-/home/%i
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
ProtectKernelLogs=yes
ProtectClock=yes
ProtectHostname=yes
RestrictSUIDSGID=yes
LockPersonality=yes
TemporaryFileSystem=/var/log:mode=755
ReadWritePaths=/run/php -/home/%i
InaccessiblePaths=-/root -/boot -/opt/presspanel -/opt/wpc -/etc/nginx -/usr/local/lsws/conf -/swapfile -/sys/class/dmi -/sys/firmware"
        else
            CAGE_SYSTEMD_BLOCK="# Compat mode: bỏ qua mount namespace/filesystem hardening để tương thích VPS cũ"
        fi
        ACTUAL_BIN="${FPM_BIN:-/usr/sbin/php-fpm${PHP_VER}}"
        TEMPLATE_FILE="/etc/systemd/system/presspanel-php${PHP_VER}-fpm@.service"
        TEMPLATE_TMP="${TEMPLATE_FILE}.tmp.$$"
        cat << EOF > "$TEMPLATE_TMP"
[Unit]
Description=PressPanel PHP-FPM Service for user %i
After=network.target

[Service]
Type=notify
RuntimeDirectory=php
RuntimeDirectoryMode=0755
RuntimeDirectoryPreserve=yes
ExecStartPre=/usr/bin/mkdir -p /run/php /tmp/lshttpd
PIDFile=/run/php/php${PHP_VER}-fpm-%i.pid
EnvironmentFile=-/etc/php/${PHP_VER}/fpm/users/%i.env
ExecStart=${ACTUAL_BIN} --nodaemonize --fpm-config /etc/php/${PHP_VER}/fpm/users/%i.conf
ExecReload=/bin/kill -USR2 \$MAINPID
Restart=always
RestartSec=3
TimeoutSec=15
Slice=presspanel-user-%i.slice
${CAGE_SYSTEMD_BLOCK}

[Install]
WantedBy=multi-user.target
EOF

        # Chỉ nạp lại systemd daemon nếu file template thực sự thay đổi
        NEED_DAEMON_RELOAD=0
        if [ ! -f "$TEMPLATE_FILE" ] || ! cmp -s "$TEMPLATE_TMP" "$TEMPLATE_FILE" 2>/dev/null; then
            mv -f "$TEMPLATE_TMP" "$TEMPLATE_FILE" 2>/dev/null || true
            NEED_DAEMON_RELOAD=1
        else
            rm -f "$TEMPLATE_TMP" 2>/dev/null || true
        fi

        # Tương thích ngược: tạo symlink wpc-php... trỏ về presspanel-php...
        [ -L "/etc/systemd/system/wpc-php${PHP_VER}-fpm@.service" ] || ln -sf "$TEMPLATE_FILE" "/etc/systemd/system/wpc-php${PHP_VER}-fpm@.service" 2>/dev/null || true

        # 4. Kích hoạt và nạp lại daemon (nếu SKIP_RELOAD=1 thì chỉ ghi config & enable, caller sẽ restart hàng loạt ở cuối)
        if [ "${SKIP_RELOAD:-0}" = "1" ]; then
            systemctl is-enabled --quiet "$SVC_NAME" 2>/dev/null || systemctl enable "$SVC_NAME" 2>/dev/null || true
            SOCKET_READY=1
        else
            [ "$NEED_DAEMON_RELOAD" -eq 1 ] && systemctl daemon-reload 2>/dev/null || true
            systemctl is-enabled --quiet "$SVC_NAME" 2>/dev/null || systemctl enable "$SVC_NAME" 2>/dev/null || true
            SOCKET_READY=0
            rm -f "$SOCK_FILE" 2>/dev/null || true
            systemctl restart "$SVC_NAME" 2>/dev/null || true
            # 5. Kiểm tra socket riêng có được sinh ra thành công hay không
            for i in {1..15}; do
                if [ -S "$SOCK_FILE" ]; then
                    chmod 666 "$SOCK_FILE" 2>/dev/null || true
                    ln -sf "$SOCK_FILE" "/tmp/lshttpd/php${PHP_VER}-fpm-${USERNAME}.sock" 2>/dev/null || true
                    SOCKET_READY=1
                    break
                fi
                sleep 0.2
            done
        fi

        # 6. FALLBACK CỨU NGUY (BẢO VỆ CHỐNG LỖI 502):
        # Nếu service riêng chưa lên socket, tự khởi động service PHP-FPM mặc định và symlink sang $SOCK_FILE
        if [ "$SOCKET_READY" -eq 0 ]; then
            echo "[!] Socket riêng $SOCK_FILE chưa khởi tạo, kích hoạt fallback từ pool mặc định..."
            systemctl start "php${PHP_NUM}-php-fpm" 2>/dev/null || systemctl start "php${PHP_VER}-fpm" 2>/dev/null || true
            for def_sock in \
                "/var/opt/remi/php${PHP_NUM}/run/php-fpm/www.sock" \
                "/run/php/php${PHP_VER}-fpm.sock" \
                "/var/run/php/php${PHP_VER}-fpm.sock" \
                "/run/php-fpm/www.sock" \
                "/run/php/php-fpm.sock"; do
                if [ -S "$def_sock" ]; then
                    chmod 666 "$def_sock" 2>/dev/null || true
                    ln -sf "$def_sock" "$SOCK_FILE" 2>/dev/null || true
                    SOCKET_READY=1
                    break
                fi
            done
        fi
        ;;

    start|restart)
        mkdir -p /run/php /tmp/lshttpd 2>/dev/null || true
        # Tự động vá lại ExecStart trong systemd template nếu trỏ nhầm binary PHP-FPM cũ
        HEALED_BIN=$(resolve_fpm_bin "$PHP_VER")
        for TEMPLATE_FILE in "/etc/systemd/system/presspanel-php${PHP_VER}-fpm@.service" "/etc/systemd/system/wpc-php${PHP_VER}-fpm@.service"; do
            if [ -n "$HEALED_BIN" ] && [ -f "$TEMPLATE_FILE" ]; then
                if ! grep -q "ExecStart=${HEALED_BIN} " "$TEMPLATE_FILE" 2>/dev/null; then
                    sed -i -E "s|^ExecStart=[^ ]+|ExecStart=${HEALED_BIN}|" "$TEMPLATE_FILE" 2>/dev/null || true
                    systemctl daemon-reload 2>/dev/null || true
                fi
            fi
            if [ -f "$TEMPLATE_FILE" ] && ! grep -q "RuntimeDirectory=" "$TEMPLATE_FILE" 2>/dev/null; then
                sed -i "/\[Service\]/a RuntimeDirectory=php\nRuntimeDirectoryMode=0755\nRuntimeDirectoryPreserve=yes\nExecStartPre=/usr/bin/mkdir -p /run/php /tmp/lshttpd\nRestart=always\nRestartSec=3" "$TEMPLATE_FILE" 2>/dev/null || true
                systemctl daemon-reload 2>/dev/null || true
            fi
        done
        case "$PHP_VER" in
            5.6|7.0|7.1|7.2)
                [ -f "$CONF_FILE" ] && sed -i '/^[;[:space:]]*decorate_workers_output/d' "$CONF_FILE" 2>/dev/null || true
                ;;
        esac
        if [ "$ACTION" = "start" ]; then
            systemctl start "$SVC_NAME" 2>/dev/null || true
        else
            systemctl restart "$SVC_NAME" 2>/dev/null || true
        fi
        ;;

    stop)
        systemctl stop "$SVC_NAME" 2>/dev/null || true
        ;;

    reload)
        systemctl reload "$SVC_NAME" 2>/dev/null || systemctl restart "$SVC_NAME" 2>/dev/null || true
        ;;

    delete)
        systemctl stop "$SVC_NAME" 2>/dev/null || true
        systemctl disable "$SVC_NAME" 2>/dev/null || true
        rm -f "$CONF_FILE" "$PID_FILE" "$SOCK_FILE" "$USER_CONF_DIR/${USERNAME}.env" 2>/dev/null || true
        rm -rf "$USER_CONF_DIR/${USERNAME}" 2>/dev/null || true
        systemctl daemon-reload 2>/dev/null || true
        ;;

    set-disable-functions)
        NEW_FUNCS="${CUSTOM_DISABLE_FUNCS:-${4:-}}"
        [ "$NEW_FUNCS" = "none" ] || [ "$NEW_FUNCS" = "off" ] && NEW_FUNCS=""
        if [ -f "$CONF_FILE" ]; then
            if grep -q "php_admin_value\[disable_functions\]" "$CONF_FILE"; then
                sed -i -E "s|^[;[:space:]]*php_admin_value\[disable_functions\].*|php_admin_value[disable_functions] = ${NEW_FUNCS}|g" "$CONF_FILE"
            else
                echo "php_admin_value[disable_functions] = ${NEW_FUNCS}" >> "$CONF_FILE"
            fi
            systemctl reload "$SVC_NAME" 2>/dev/null || systemctl restart "$SVC_NAME" 2>/dev/null || true
            echo "[+] Đã cập nhật disable_functions cho $USERNAME ($PHP_VER) thành công."
        else
            echo "[-] Không tìm thấy file cấu hình: $CONF_FILE"
            exit 1
        fi
        ;;

    *)
        echo "[-] Lệnh không hợp lệ: $ACTION"
        exit 1
        ;;
esac

exit 0
