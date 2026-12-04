#!/usr/bin/env bash
# ==============================================================================
# PressPanel: update.sh - Cập nhật Panel lên phiên bản mới nhất từ GitHub
# Bảo toàn 100% dữ liệu database, website người dùng và file cấu hình
# Cách chạy: sudo bash /opt/presspanel/scripts/update.sh
# ==============================================================================

set -euo pipefail

START_TS=$(date +%s)

# Tự động nhân bản script sang /tmp để tránh lỗi bash buffer khi tự ghi đè file scripts
CURRENT_SCRIPT="${BASH_SOURCE[0]:-$0}"
if [ -f "$CURRENT_SCRIPT" ] && [[ "$CURRENT_SCRIPT" != /tmp/* ]]; then
    TMP_SELF=$(mktemp /tmp/presspanel_update_runner_XXXXXX.sh 2>/dev/null || echo "/tmp/presspanel_update_runner_$$.sh")
    cp "$CURRENT_SCRIPT" "$TMP_SELF"
    chmod +x "$TMP_SELF"
    exec bash "$TMP_SELF" "$@"
fi

INSTALL_DIR="/opt/presspanel"
REPO_URL="https://github.com/tuend-work/PressPanel.git"
rm -rf /tmp/presspanel-update-* /tmp/wpc-update-* 2>/dev/null || true
TMP_DIR=$(mktemp -d /tmp/presspanel-update-XXXXXX 2>/dev/null || echo "/tmp/presspanel-update-$$")
chmod 700 "$TMP_DIR" 2>/dev/null || true

echo "=========================================================="
echo "        CẬP NHẬT PRESSPANEL CONTROL PANEL TỪ GITHUB       "
echo "=========================================================="

if [ "$EUID" -ne 0 ]; then
    echo "[-] Vui lòng chạy lệnh với quyền root: sudo bash update.sh"
    exit 1
fi

OLD_VER="${PRESSPANEL_PREV_VER:-$(cat "$INSTALL_DIR/VERSION" 2>/dev/null || cat "/opt/wpc/VERSION" 2>/dev/null || echo "0.0.0")}"
export PRESSPANEL_PREV_VER="$OLD_VER"

on_update_error() {
    local err_code=$?
    local cur_ver=$(cat "$INSTALL_DIR/VERSION" 2>/dev/null || echo "unknown")
    echo "=========================================================="
    echo "Update thất bại từ ver${OLD_VER} lên ver${cur_ver}"
    echo "=========================================================="
    exit $err_code
}
trap on_update_error ERR

# Di chuyển dữ liệu từ /opt/wpc sang /opt/presspanel nếu chưa di dời
if [ -d "/opt/wpc" ] && [ ! -L "/opt/wpc" ]; then
    if [ ! -d "$INSTALL_DIR" ]; then
        echo "[+] Di chuyển dữ liệu hệ thống từ /opt/wpc sang $INSTALL_DIR..."
        mv /opt/wpc "$INSTALL_DIR"
    else
        echo "[+] Đồng bộ dữ liệu còn thiếu từ /opt/wpc sang $INSTALL_DIR..."
        cp -an /opt/wpc/* "$INSTALL_DIR/" 2>/dev/null || true
        rm -rf /opt/wpc
    fi
fi

# Luôn duy trì symlink tương thích ngược: /opt/wpc -> /opt/presspanel
if [ ! -e "/opt/wpc" ] || [ -L "/opt/wpc" ]; then
    ln -sfn "$INSTALL_DIR" /opt/wpc
fi

if [ ! -d "$INSTALL_DIR" ]; then
    echo "[+] Khởi tạo thư mục cài đặt $INSTALL_DIR..."
    mkdir -p "$INSTALL_DIR"
fi

# Tự động chuyển SELinux sang Permissive để tránh systemd bị chặn Permission denied (203/EXEC)
if command -v getenforce &>/dev/null; then
    if [ "$(getenforce)" = "Enforcing" ]; then
        echo "[+] Phát hiện SELinux đang ở chế độ Enforcing, chuyển sang Permissive để tránh chặn systemd..."
        setenforce 0 2>/dev/null || true
        [ -f /etc/selinux/config ] && sed -i 's/^SELINUX=enforcing/SELINUX=permissive/' /etc/selinux/config 2>/dev/null || true
    fi
fi

# 1. Tải phiên bản mới nhất từ GitHub
echo "[+] Đang tải mã nguồn mới nhất từ $REPO_URL..."
rm -rf "$TMP_DIR"
git clone --depth 1 "$REPO_URL" "$TMP_DIR"

# Tự động chuyển quyền sang update.sh mới nhất vừa clone để luôn thực thi toàn bộ logic mới nhất
if [ -z "${WPC_UPDATE_STAGE2:-}" ] && [ -f "$TMP_DIR/scripts/update.sh" ]; then
    echo "[+] Nạp bộ cài đặt cập nhật phiên bản mới nhất từ GitHub..."
    export WPC_UPDATE_STAGE2=1
    exec bash "$TMP_DIR/scripts/update.sh" "$@"
fi

# 1.5 Kiểm tra và cài đặt tiện ích bảo mật bổ sung nếu thiếu (ipset, fail2ban)
if ! command -v ipset &>/dev/null || ! command -v fail2ban-client &>/dev/null; then
    echo "[+] Phát hiện thiếu ipset hoặc fail2ban, tự động cài đặt gói bảo mật hệ thống..."
    if command -v dnf &>/dev/null; then
        dnf install -y epel-release 2>/dev/null || true
        dnf install -y ipset fail2ban 2>/dev/null || true
    elif command -v apt-get &>/dev/null; then
        apt-get update -y 2>/dev/null || true
        apt-get install -y ipset fail2ban 2>/dev/null || true
    fi
fi

# 1.6 Kiểm tra, cài đặt và cập nhật công cụ nén & đồng bộ Backup (zip, unzip, pigz, zstd, rsync)
echo "[+] Kiểm tra & cập nhật công cụ nén/đồng bộ Backup (zip, unzip, pigz, zstd, rsync)..."
if command -v apt-get &>/dev/null; then
    apt-get update -qq 2>/dev/null || true
    DEBIAN_FRONTEND=noninteractive apt-get install -y zip unzip pigz zstd rsync 2>/dev/null || true
elif command -v dnf &>/dev/null; then
    dnf install -y epel-release 2>/dev/null || true
    dnf install -y zip unzip pigz zstd rsync 2>/dev/null || true
    dnf upgrade -y zip unzip pigz zstd rsync 2>/dev/null || true
elif command -v yum &>/dev/null; then
    yum install -y epel-release 2>/dev/null || true
    yum install -y zip unzip pigz zstd rsync 2>/dev/null || true
    yum update -y zip unzip pigz zstd rsync 2>/dev/null || true
fi

# 2. Biên dịch lại các module C Gatekeeper
echo "[+] Biên dịch lại các binary C Gatekeeper..."
cd "$TMP_DIR/gatekeepers"
make clean
make all
make install PREFIX="$INSTALL_DIR"

# 3. Cập nhật mã nguồn Python backend
echo "[+] Cập nhật mã nguồn ứng dụng..."
mkdir -p "$INSTALL_DIR/app"
if [ -d "$INSTALL_DIR/app/app" ]; then
    cp -r "$INSTALL_DIR/app/app"/* "$INSTALL_DIR/app/" 2>/dev/null || true
    rm -rf "$INSTALL_DIR/app/app"
fi
cp -r "$TMP_DIR/app"/* "$INSTALL_DIR/app/"
mkdir -p "$INSTALL_DIR/templates"
cp -r "$TMP_DIR/templates"/* "$INSTALL_DIR/templates/" 2>/dev/null || true
cp -r "$TMP_DIR/gatekeepers" "$INSTALL_DIR/" 2>/dev/null || true
cp -r "$TMP_DIR/scripts"/* "$INSTALL_DIR/scripts/" 2>/dev/null || true
mkdir -p "$INSTALL_DIR/static"
cp -r "$TMP_DIR/static"/* "$INSTALL_DIR/static/" 2>/dev/null || true
cp "$TMP_DIR/VERSION" "$INSTALL_DIR/" 2>/dev/null || true
cp "$TMP_DIR/requirements.txt" "$INSTALL_DIR/" 2>/dev/null || true

# 3.1 Đồng bộ và chuẩn hoá cấu hình & cơ sở dữ liệu sang /opt/presspanel
mkdir -p "$INSTALL_DIR/data" "$INSTALL_DIR/conf" "$INSTALL_DIR/logs"

# Nếu database cũ còn nằm tại /opt/wpc
if [ -f "/opt/wpc/data/panel.db" ] && [ ! -f "$INSTALL_DIR/data/panel.db" ]; then
    echo "[+] Sao chép cơ sở dữ liệu panel.db sang $INSTALL_DIR/data/panel.db..."
    cp -a /opt/wpc/data/panel.db* "$INSTALL_DIR/data/" 2>/dev/null || true
fi

# Chuẩn hoá file cấu hình presspanel.conf và wpc.conf
if [ ! -f "$INSTALL_DIR/conf/presspanel.conf" ]; then
    if [ -f "$INSTALL_DIR/conf/wpc.conf" ]; then
        cp "$INSTALL_DIR/conf/wpc.conf" "$INSTALL_DIR/conf/presspanel.conf"
    elif [ -f "$TMP_DIR/conf/presspanel.conf" ]; then
        cp "$TMP_DIR/conf/presspanel.conf" "$INSTALL_DIR/conf/presspanel.conf"
    elif [ -f "$TMP_DIR/conf/wpc.conf" ]; then
        cp "$TMP_DIR/conf/wpc.conf" "$INSTALL_DIR/conf/presspanel.conf"
    fi
fi

# Tự động chuẩn hóa đường dẫn /opt/presspanel trong file cấu hình
if [ -f "$INSTALL_DIR/conf/presspanel.conf" ]; then
    sed -i 's|/opt/wpc|/opt/presspanel|g' "$INSTALL_DIR/conf/presspanel.conf" 2>/dev/null || true
    chmod 640 "$INSTALL_DIR/conf/presspanel.conf" 2>/dev/null || true
fi

# Duy trì file cấu hình wpc.conf tương thích ngược
if [ ! -f "$INSTALL_DIR/conf/wpc.conf" ] && [ -f "$INSTALL_DIR/conf/presspanel.conf" ]; then
    cp "$INSTALL_DIR/conf/presspanel.conf" "$INSTALL_DIR/conf/wpc.conf" 2>/dev/null || true
fi

# 3.2 Cập nhật tài khoản hệ thống sang presspanel
if ! getent group presspanel >/dev/null 2>&1; then
    groupadd -r presspanel 2>/dev/null || true
fi
if ! id -u "presspanel" >/dev/null 2>&1; then
    echo "[+] Khởi tạo user hệ thống mới: presspanel..."
    useradd -r -s /usr/sbin/nologin -d "$INSTALL_DIR" -g presspanel presspanel 2>/dev/null || true
fi

chmod +x "$INSTALL_DIR"/scripts/*.sh "$INSTALL_DIR"/scripts/apps/*.sh "$INSTALL_DIR"/scripts/presspanel "$INSTALL_DIR"/scripts/wpc 2>/dev/null || true

# Cập nhật CLI tool /usr/local/bin/presspanel và /usr/local/bin/wpc thành binary ELF nhị phân
if [ -f "$TMP_DIR/gatekeepers/presspanel.c" ]; then
    echo "[+] Biên dịch presspanel CLI thành file thực thi nhị phân (ELF Binary)..."
    gcc -O2 -fPIE -pie "$TMP_DIR/gatekeepers/presspanel.c" -o /usr/local/bin/presspanel || \
    (command -v shc >/dev/null 2>&1 && shc -f "$TMP_DIR/scripts/presspanel" -o /usr/local/bin/presspanel) || \
    cp "$TMP_DIR/scripts/presspanel" /usr/local/bin/presspanel
    strip /usr/local/bin/presspanel 2>/dev/null || true
    chmod 755 /usr/local/bin/presspanel
    ln -sf /usr/local/bin/presspanel /usr/bin/presspanel 2>/dev/null || true
elif [ -f "$TMP_DIR/scripts/presspanel" ]; then
    (command -v shc >/dev/null 2>&1 && shc -f "$TMP_DIR/scripts/presspanel" -o /usr/local/bin/presspanel) || cp "$TMP_DIR/scripts/presspanel" /usr/local/bin/presspanel
    chmod 755 /usr/local/bin/presspanel
    ln -sf /usr/local/bin/presspanel /usr/bin/presspanel 2>/dev/null || true
fi

# Symlink lệnh CLI pp, wpc, 0 tương thích ngược 100%
ln -sf /usr/local/bin/presspanel /usr/local/bin/pp 2>/dev/null || true
ln -sf /usr/local/bin/presspanel /usr/bin/pp 2>/dev/null || true
ln -sf /usr/local/bin/presspanel /usr/local/bin/wpc 2>/dev/null || true
ln -sf /usr/local/bin/presspanel /usr/bin/wpc 2>/dev/null || true
ln -sf /usr/local/bin/presspanel /usr/local/bin/0 2>/dev/null || true
ln -sf /usr/local/bin/presspanel /usr/bin/0 2>/dev/null || true

# 3.3 Tự động kiểm tra và phục hồi (Self-Healing) môi trường Python venv
NEED_REBUILD_VENV=0
if [ ! -f "$INSTALL_DIR/venv/bin/python" ] || [ ! -f "$INSTALL_DIR/venv/bin/uvicorn" ]; then
    NEED_REBUILD_VENV=1
elif ! "$INSTALL_DIR/venv/bin/python" -c "import uvicorn, fastapi" &>/dev/null; then
    NEED_REBUILD_VENV=1
fi

if [ $NEED_REBUILD_VENV -eq 1 ]; then
    echo "[+] Phát hiện Python venv chưa có hoặc hỏng shebang/interpreter, đang tạo lại venv sạch..."
    PYTHON_BIN=""
    for py in python3.12 python3.11 python3.10 python3.9 python3; do
        if command -v "$py" &>/dev/null; then
            PY_VER=$("$py" -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>/dev/null || echo "0.0")
            PY_MAJOR=$(echo "$PY_VER" | cut -d. -f1)
            PY_MINOR=$(echo "$PY_VER" | cut -d. -f2)
            if [ "$PY_MAJOR" -ge 3 ] && [ "$PY_MINOR" -ge 9 ]; then
                PYTHON_BIN=$(command -v "$py")
                break
            fi
        fi
    done
    [ -z "$PYTHON_BIN" ] && PYTHON_BIN=$(command -v python3 || echo "python3")
    rm -rf "$INSTALL_DIR/venv"
    "$PYTHON_BIN" -m venv "$INSTALL_DIR/venv" || virtualenv -p "$PYTHON_BIN" "$INSTALL_DIR/venv"
    "$INSTALL_DIR/venv/bin/pip" install --upgrade pip --quiet 2>/dev/null || true
    "$INSTALL_DIR/venv/bin/pip" install -r "$TMP_DIR/requirements.txt" --quiet 2>/dev/null || true
fi

# Biên dịch trước mã nguồn Python sang bytecode (.pyc)
"$INSTALL_DIR/venv/bin/python" -m compileall -q "$INSTALL_DIR/app" 2>/dev/null || true

# 4. Nâng cấp các thư viện Python nếu có bổ sung
echo "[+] Kiểm tra và cập nhật dependencies Python..."
"$INSTALL_DIR/venv/bin/pip" install --upgrade pip --quiet 2>/dev/null || true
"$INSTALL_DIR/venv/bin/pip" install -r "$TMP_DIR/requirements.txt" --quiet 2>/dev/null || true

# 5. Chạy database migration (nếu có bảng/cột mới)
echo "[+] Kiểm tra và cập nhật cấu trúc cơ sở dữ liệu SQLite..."
cd "$INSTALL_DIR"
"$INSTALL_DIR/venv/bin/python" "$INSTALL_DIR/app/db/init_db.py"

# 6. Đảm bảo phân quyền chính xác cho presspanel (Chuẩn Least-Privilege presspanel:presspanel 750)
PANEL_USER="presspanel"
if ! id -u "$PANEL_USER" &>/dev/null; then
    PANEL_USER="wpc"
fi
PANEL_GROUP="$PANEL_USER"

chown -R "$PANEL_USER":"$PANEL_GROUP" "$INSTALL_DIR" 2>/dev/null || true
chmod 750 "$INSTALL_DIR" 2>/dev/null || true
chmod -R 750 "$INSTALL_DIR/venv" "$INSTALL_DIR/app" "$INSTALL_DIR/static" "$INSTALL_DIR/conf" 2>/dev/null || true
chmod -R 750 "$INSTALL_DIR/scripts" && chmod +x "$INSTALL_DIR"/scripts/*.sh "$INSTALL_DIR"/scripts/presspanel "$INSTALL_DIR"/scripts/wpc 2>/dev/null || true
chmod 700 "$INSTALL_DIR"/data 2>/dev/null || true
chmod 600 "$INSTALL_DIR"/data/panel.db* 2>/dev/null || true
[ -f "$INSTALL_DIR/conf/presspanel.conf" ] && chmod 600 "$INSTALL_DIR/conf/presspanel.conf" 2>/dev/null || true
[ -f "$INSTALL_DIR/conf/wpc.conf" ] && chmod 600 "$INSTALL_DIR/conf/wpc.conf" 2>/dev/null || true
if [ -d "$INSTALL_DIR/bin" ]; then
    chown -R root:"$PANEL_GROUP" "$INSTALL_DIR/bin" 2>/dev/null || true
    chmod 750 "$INSTALL_DIR/bin" 2>/dev/null || true
    chmod 4750 "$INSTALL_DIR"/bin/* 2>/dev/null || true
fi

# Đảm bảo Dynamic Linker (ld-linux.so, ld.so) có quyền 755 cho mọi tiến trình
chmod 755 /lib64/ld-*.so /usr/lib64/ld-*.so /lib64/ld-linux*.so.* /usr/lib64/ld-linux*.so.* /lib/ld-*.so /usr/lib/ld-*.so 2>/dev/null || true
echo "presspanel ALL=(ALL) NOPASSWD: ALL" > /etc/sudoers.d/presspanel 2>/dev/null || true
chmod 440 /etc/sudoers.d/presspanel 2>/dev/null || true
echo "wpc ALL=(ALL) NOPASSWD: ALL" > /etc/sudoers.d/wpc 2>/dev/null || true
chmod 440 /etc/sudoers.d/wpc 2>/dev/null || true

# 6.1 Chuẩn bị file log /var/log/presspanel.log và cấu hình logrotate
touch /var/log/presspanel.log 2>/dev/null || true
chown "$PANEL_USER":"$PANEL_GROUP" /var/log/presspanel.log 2>/dev/null || true
chmod 640 /var/log/presspanel.log 2>/dev/null || true
ln -sf /var/log/presspanel.log /var/log/wpc.log 2>/dev/null || true

if [ -d "/etc/logrotate.d" ]; then
    cat << 'EOF_LOGROTATE' > /etc/logrotate.d/presspanel
/var/log/presspanel.log /var/log/wpc.log {
    daily
    missingok
    rotate 14
    compress
    delaycompress
    notifempty
    copytruncate
}
EOF_LOGROTATE
fi

# 7. Đăng ký & Khởi động lại dịch vụ presspanel.service
echo "[+] Đăng ký dịch vụ presspanel.service..."
CURR_VER=$(cat "$TMP_DIR/VERSION" 2>/dev/null || cat "$INSTALL_DIR/VERSION" 2>/dev/null || echo "")

if [ -f "$TMP_DIR/systemd/presspanel.service" ]; then
    cp "$TMP_DIR/systemd/presspanel.service" /etc/systemd/system/presspanel.service
elif [ -f "$INSTALL_DIR/systemd/presspanel.service" ]; then
    cp "$INSTALL_DIR/systemd/presspanel.service" /etc/systemd/system/presspanel.service
fi

if [ -f /etc/systemd/system/presspanel.service ] && [ -n "$CURR_VER" ]; then
    sed -i "s/Description=.*/Description=PressPanel Server v${CURR_VER} (FastAPI + Asyncio)/" /etc/systemd/system/presspanel.service 2>/dev/null || true
fi

# Tạo symlink tương thích ngược cho wpc.service trỏ sang presspanel.service
ln -sf /etc/systemd/system/presspanel.service /etc/systemd/system/wpc.service 2>/dev/null || true

# Khởi tạo các Systemd Template Service presspanel-php<ver>-fpm@.service và wpc-php<ver>-fpm@.service cho tất cả các bản PHP
for pver in 5.6 7.0 7.1 7.2 7.3 7.4 8.0 8.1 8.2 8.3 8.4 8.5; do
    pnum=$(echo "$pver" | tr -d '.')
    FPM_BIN_FOUND=""
    if [ -x "/opt/remi/php${pnum}/root/usr/sbin/php-fpm" ]; then
        FPM_BIN_FOUND="/opt/remi/php${pnum}/root/usr/sbin/php-fpm"
    elif [ -x "/usr/sbin/php-fpm${pver}" ]; then
        FPM_BIN_FOUND="/usr/sbin/php-fpm${pver}"
    elif [ -x "/usr/sbin/php-fpm" ] && /usr/sbin/php-fpm -v 2>&1 | grep -q "PHP ${pver}\."; then
        FPM_BIN_FOUND="/usr/sbin/php-fpm"
    fi
    if [ -n "$FPM_BIN_FOUND" ]; then
        TPL="/etc/systemd/system/presspanel-php${pver}-fpm@.service"
        cat << EOF > "$TPL"
[Unit]
Description=PressPanel PHP-FPM Service for user %i
After=network.target

[Service]
Type=notify
RuntimeDirectory=php
RuntimeDirectoryMode=0755
RuntimeDirectoryPreserve=yes
ExecStartPre=/usr/bin/mkdir -p /run/php /tmp/lshttpd
PIDFile=/run/php/php${pver}-fpm-%i.pid
EnvironmentFile=-/etc/php/${pver}/fpm/users/%i.env
ExecStart=${FPM_BIN_FOUND} --nodaemonize --fpm-config /etc/php/${pver}/fpm/users/%i.conf
ExecReload=/bin/kill -USR2 \$MAINPID
Restart=always
RestartSec=3
TimeoutSec=15
Slice=presspanel-user-%i.slice

[Install]
WantedBy=multi-user.target
EOF
        # Tương thích ngược với wpc-php
        ln -sf "$TPL" "/etc/systemd/system/wpc-php${pver}-fpm@.service" 2>/dev/null || true
    fi
done

# Đảm bảo tmpfiles.d tự động tạo thư mục runtime khi reboot
cat << 'EOF_TMP' > /etc/tmpfiles.d/php-fpm.conf
d /run/php 0755 root root -
d /tmp/lshttpd 1777 root root -
EOF_TMP
systemd-tmpfiles --create /etc/tmpfiles.d/php-fpm.conf 2>/dev/null || true
mkdir -p /run/php /tmp/lshttpd 2>/dev/null || true
systemctl daemon-reload 2>/dev/null || true
systemctl enable presspanel 2>/dev/null || true

# Tự động sửa lỗi 'cannot get uid for user www-data' trong pool config trên RHEL/AlmaLinux/CentOS
if ! id "www-data" &>/dev/null; then
    SAFE_WORKER="nobody"
    if id "nginx" &>/dev/null; then
        SAFE_WORKER="nginx"
    elif id "apache" &>/dev/null; then
        SAFE_WORKER="apache"
    fi
    for f in /etc/php/*/fpm/users/*.conf; do
        [ -f "$f" ] || continue
        sed -i "s/listen\.owner[[:space:]]*=[[:space:]]*www-data/listen.owner = ${SAFE_WORKER}/g" "$f" 2>/dev/null || true
        sed -i "s/listen\.group[[:space:]]*=[[:space:]]*www-data/listen.group = ${SAFE_WORKER}/g" "$f" 2>/dev/null || true
    done
fi

# Tự động dọn dẹp thư mục rác /etc/opt/remi/php* nếu gói PHP tương ứng đã bị gỡ bỏ
for rdir in /etc/opt/remi/php*; do
    [ -d "$rdir" ] || continue
    pnum=$(basename "$rdir" | sed 's/php//')
    if [ ! -x "/opt/remi/php${pnum}/root/usr/sbin/php-fpm" ] && \
       [ ! -x "/usr/bin/php${pnum}" ] && \
       [ ! -x "/usr/sbin/php${pnum}-fpm" ] && \
       [ ! -x "/usr/local/lsws/lsphp${pnum}/bin/lsphp" ]; then
        rm -rf "$rdir" 2>/dev/null || true
    fi
done

# Cập nhật cấu hình slice cho các user đã có standalone service (chỉ khi Nginx đang kích hoạt)
if ! systemctl is-active --quiet lshttpd 2>/dev/null && ! systemctl is-active --quiet lsws 2>/dev/null; then
    for uconf in /etc/php/*/fpm/users/*.conf; do
        [ -f "$uconf" ] || continue
        UNAME=$(basename "$uconf" .conf)
        PVER=$(echo "$uconf" | cut -d'/' -f4)
        SKIP_RELOAD=1 bash "$INSTALL_DIR/scripts/php_fpm_service.sh" create "$UNAME" "$PVER" "$UNAME" 2>/dev/null || true
    done
else
    # Đang chạy OpenLiteSpeed: Dừng và tắt toàn bộ PHP-FPM (user + system) để không tốn RAM
    systemctl stop --no-block "presspanel-php*-fpm@*" 2>/dev/null || true
    systemctl disable "presspanel-php*-fpm@*" 2>/dev/null || true
    systemctl stop --no-block "wpc-php*-fpm@*" 2>/dev/null || true
    systemctl disable "wpc-php*-fpm@*" 2>/dev/null || true
    for php_ver in 5.6 7.0 7.1 7.2 7.3 7.4 8.0 8.1 8.2 8.3 8.4 8.5; do
        systemctl stop --no-block "php${php_ver}-fpm" 2>/dev/null || true
        systemctl disable "php${php_ver}-fpm" 2>/dev/null || true
    done
    pkill -9 -f "php-fpm" 2>/dev/null || true
fi

# Nếu Nginx đang hoạt động thì khởi động lại PHP-FPM để nhận drop-in và gán vào Cgroups v2
if ! systemctl is-active --quiet lshttpd 2>/dev/null && ! systemctl is-active --quiet lsws 2>/dev/null; then
    for php_ver in 5.6 7.0 7.1 7.2 7.3 7.4 8.0 8.1 8.2 8.3 8.4 8.5; do
        if systemctl is-active --quiet "php${php_ver}-fpm" 2>/dev/null; then
            systemctl restart "php${php_ver}-fpm" 2>/dev/null || true
        fi
    done
    "$INSTALL_DIR/scripts/cgroup_attach.sh" 2>/dev/null || /opt/wpc/scripts/cgroup_attach.sh 2>/dev/null || true
    # Dọn dẹp triệt để các tiến trình lsphp thừa của OLS
    pkill -9 -f "openlitespeed" 2>/dev/null || true
    pkill -9 -f "lshttpd" 2>/dev/null || true
    pkill -9 -f "lsphp" 2>/dev/null || true
    pkill -9 -f "lscgid" 2>/dev/null || true
    rm -rf /tmp/lshttpd/*.sock 2>/dev/null || true
fi

# Đảm bảo thư mục runtime socket của OLS tồn tại và có quyền 1777
mkdir -p /tmp/lshttpd 2>/dev/null || true
chmod 1777 /tmp/lshttpd 2>/dev/null || true

# Bổ sung user wpc vào group lsadm và chuẩn hóa phân quyền thư mục conf OpenLiteSpeed
if id "lsadm" &>/dev/null; then
    usermod -a -G lsadm "$PANEL_USER" 2>/dev/null || true
fi
if [ -d "/usr/local/lsws/conf" ]; then
    chmod 755 /usr/local/lsws/conf 2>/dev/null || true
    chmod 755 /usr/local/lsws/conf/vhosts 2>/dev/null || true
    find /usr/local/lsws/conf/vhosts -maxdepth 1 -type d -exec chmod 755 {} + 2>/dev/null || true
    find /usr/local/lsws/conf/vhosts -type f -name "*.conf" -exec chmod 644 {} + 2>/dev/null || true
fi

# 7.2 Cấu hình bảo mật procfs (hidepid=2) cách ly tiến trình giữa các user
echo "[+] Kiểm tra và cấu hình cách ly tiến trình /proc (hidepid=2)..."
groupadd -r procview 2>/dev/null || true
usermod -aG procview "$PANEL_USER" 2>/dev/null || true
usermod -aG procview root 2>/dev/null || true
for admin_u in almalinux ubuntu rocky centos; do
    id "$admin_u" &>/dev/null && usermod -aG procview "$admin_u" 2>/dev/null || true
done
for u in $(getent group wheel 2>/dev/null | cut -d: -f4 | tr ',' ' '); do
    [ -n "$u" ] && usermod -aG procview "$u" 2>/dev/null || true
done
for u in $(getent group sudo 2>/dev/null | cut -d: -f4 | tr ',' ' '); do
    [ -n "$u" ] && usermod -aG procview "$u" 2>/dev/null || true
done
PROCVIEW_GID=$(getent group procview 2>/dev/null | cut -d: -f3 || echo "")
if [ -n "$PROCVIEW_GID" ]; then
    mount -o remount,rw,hidepid=2,gid="$PROCVIEW_GID" /proc 2>/dev/null || true
    if ! grep -q "hidepid=" /etc/fstab; then
        echo "proc /proc proc defaults,hidepid=2,gid=$PROCVIEW_GID 0 0" >> /etc/fstab
    else
        sed -i -E "s/hidepid=[0-9]+/hidepid=2/g" /etc/fstab
        sed -i -E "s/gid=[0-9]+/gid=$PROCVIEW_GID/g" /etc/fstab
    fi
fi

# 7.3 Khóa quyền bảo mật toàn bộ thư mục /home (711) và cô lập tuyệt đối giữa các User
echo "[+] Khóa quyền bảo mật 0711 cho /home và tối ưu phân quyền phục vụ website..."
chmod 711 /home 2>/dev/null || true

for user_home in /home/*; do
    [ -d "$user_home" ] || continue
    u_name=$(basename "$user_home")
    
    # Xác định user và group thực tế của thư mục
    owner_u=$(stat -c '%U' "$user_home" 2>/dev/null || echo "$u_name")
    owner_g=$(stat -c '%G' "$user_home" 2>/dev/null || echo "$u_name")
    
    # Gán bổ sung quyền group cho user panel, nobody (OLS), www-data (Nginx) chỉ khi chưa thuộc group
    for grp in $(printf '%s
%s
%s
' "$u_name" "$owner_g" "$owner_u" | sort -u); do
        if getent group "$grp" &>/dev/null; then
            for svc_u in "$PANEL_USER" nobody www-data; do
                if id "$svc_u" &>/dev/null && ! id -nG "$svc_u" 2>/dev/null | grep -qw "$grp"; then
                    usermod -a -G "$grp" "$svc_u" >/dev/null 2>&1 || true
                fi
            done
        fi
    done

    # 1. Khóa cửa thư mục home cấp 1: 0711 (cấm tiệt user khác xem file, cho phép webserver traverse)
    chmod 711 "$user_home" 2>/dev/null || true

    # 2. Khóa tuyệt đối các thư mục nhạy cảm cá nhân: 0700
    for priv_dir in "$user_home/logs" "$user_home/ssl" "$user_home/backups" "$user_home/.tmp" "$user_home/.sessions" "$user_home/.ssh" "$user_home/tmp"; do
        [ -d "$priv_dir" ] && chmod 700 "$priv_dir" 2>/dev/null || true
    done

    # 3. Phân quyền nhanh thư mục gốc website (không duyệt đệ quy hàng trăm nghìn file WordPress khi update)
    if [ -d "$user_home/domains" ]; then
        chmod 711 "$user_home/domains" 2>/dev/null || true
        for dom_d in "$user_home/domains"/*; do
            [ -d "$dom_d" ] || continue
            chmod 755 "$dom_d" 2>/dev/null || true
            [ -d "$dom_d/public_html" ] && chmod 755 "$dom_d/public_html" 2>/dev/null || true
            for sub_priv in "$dom_d/logs" "$dom_d/ssl" "$dom_d/backups"; do
                [ -d "$sub_priv" ] && chmod 700 "$sub_priv" 2>/dev/null || true
            done
        done
    fi
    if [ -d "$user_home/public_html" ]; then
        chmod 755 "$user_home/public_html" 2>/dev/null || true
    fi

    # 4. Khóa quyền Linux SSH cho Hosting User & Reseller (Option B: chỉ root và caged application được phép SSH khi bật)
    if [ "$u_name" = "root" ] || [ "$u_name" = "almalinux" ] || [ "$u_name" = "ubuntu" ] || [ "$u_name" = "rocky" ] || [ "$u_name" = "centos" ]; then
        continue
    fi
    if id -nG "$u_name" 2>/dev/null | grep -qE '\b(wheel|sudo)\b'; then
        usermod -aG procview "$u_name" 2>/dev/null || true
        continue
    fi
    if [[ "$u_name" == app_* ]]; then
        continue
    fi
    NOLOGIN_SHELL="/usr/sbin/nologin"
    [ -x "$NOLOGIN_SHELL" ] || NOLOGIN_SHELL="/sbin/nologin"
    [ -x "$NOLOGIN_SHELL" ] || NOLOGIN_SHELL="/bin/false"
    usermod -s "$NOLOGIN_SHELL" "$u_name" 2>/dev/null || true
done

# Khóa quyền SSH của tài khoản linux admin nếu tồn tại
if id admin &>/dev/null; then
    echo "[+] Khóa SSH tài khoản linux admin..."
    NOLOGIN_SHELL="/usr/sbin/nologin"
    [ -x "$NOLOGIN_SHELL" ] || NOLOGIN_SHELL="/sbin/nologin"
    [ -x "$NOLOGIN_SHELL" ] || NOLOGIN_SHELL="/bin/false"
    usermod -s "$NOLOGIN_SHELL" admin 2>/dev/null || true
    passwd -l admin 2>/dev/null || true
fi

# Chặn truy cập SSH cho tài khoản admin trong cấu hình SSH daemon
mkdir -p /etc/ssh/sshd_config.d 2>/dev/null || true
if [ -d /etc/ssh/sshd_config.d ]; then
    cat << 'EOF' > /etc/ssh/sshd_config.d/50-wpc-security.conf
# WPCloud Security: Chặn SSH trực tiếp tài khoản linux admin
DenyUsers admin
EOF
    chmod 644 /etc/ssh/sshd_config.d/50-wpc-security.conf 2>/dev/null || true
fi

if [ -f /etc/ssh/sshd_config ]; then
    if ! grep -q "DenyUsers.*admin" /etc/ssh/sshd_config; then
        echo "" >> /etc/ssh/sshd_config
        echo "# WPCloud Security: Chặn SSH trực tiếp tài khoản linux admin" >> /etc/ssh/sshd_config
        echo "DenyUsers admin" >> /etc/ssh/sshd_config
    fi
    systemctl reload sshd 2>/dev/null || systemctl reload ssh 2>/dev/null || true
fi

# 7.4 Tự động quét và vá triệt để lỗi shell metacharacters / {{PHP_VERSION}} trong toàn bộ VirtualHost OpenLiteSpeed
echo "[+] Quét và chuẩn hóa cấu hình toàn bộ VirtualHost OpenLiteSpeed..."
if [ -d "/usr/local/lsws/conf/vhosts" ]; then
    for vh_conf in /usr/local/lsws/conf/vhosts/*/vhconf.conf; do
        [ -f "$vh_conf" ] || continue
        # Xóa bỏ ký tự \r (CR) gây hỏng cú pháp OLS
        sed -i 's/\r$//' "$vh_conf" 2>/dev/null || true

        # Thay thế triệt để bất kỳ dòng path nào chứa lsphp và dính ký tự { hoặc }
        sed -i '/^[[:space:]]*path[[:space:]]\+.*lsphp.*[{}]/c\  path                    /usr/local/lsws/lsphp82/bin/lsphp' "$vh_conf" 2>/dev/null || true
        sed -i 's/{{PHP_VERSION}}/82/g' "$vh_conf" 2>/dev/null || true
        sed -i 's/{{PHP_NUM}}/82/g' "$vh_conf" 2>/dev/null || true
        sed -i -E 's|/usr/local/lsws/lsphp\{\{[^}]+\}\}/bin/lsphp|/usr/local/lsws/lsphp82/bin/lsphp|g' "$vh_conf" 2>/dev/null || true

        # Kiểm tra binary lsphp trong file cấu hình, nếu không tồn tại thì tự động fallback về binary có sẵn
        curr_lsphp=$(grep -E '^[[:space:]]*path[[:space:]]+' "$vh_conf" 2>/dev/null | awk '{print $2; exit}' || true)
        if [ -n "$curr_lsphp" ] && [ ! -x "$curr_lsphp" ]; then
            for fb in 84 83 82 81 74; do
                if [ -x "/usr/local/lsws/lsphp${fb}/bin/lsphp" ]; then
                    sed -i -E "s|path[[:space:]]+.*|path                    /usr/local/lsws/lsphp${fb}/bin/lsphp|g" "$vh_conf" 2>/dev/null || true
                    break
                fi
            done
        fi

        # Đảm bảo phân quyền 644 cho vhconf.conf và thư mục vhost
        vh_dir=$(dirname "$vh_conf")
        chmod 755 "$vh_dir" 2>/dev/null || true
        chmod 644 "$vh_conf" 2>/dev/null || true
        chown -R lsadm:lsadm "$vh_dir" 2>/dev/null || true
    done

    # Quét cả cấu hình chính httpd_config.conf và các templates của OLS
    if [ -f "/usr/local/lsws/conf/httpd_config.conf" ]; then
        sed -i '/^[[:space:]]*path[[:space:]]\+.*lsphp.*[{}]/c\  path                    /usr/local/lsws/lsphp82/bin/lsphp' /usr/local/lsws/conf/httpd_config.conf 2>/dev/null || true
        sed -i 's/{{PHP_VERSION}}/82/g' /usr/local/lsws/conf/httpd_config.conf 2>/dev/null || true

        # Bổ sung listener HTTPS_443 (HTTP/2 & HTTP/3 QUIC) vào OLS nếu chưa có
        if ! grep -qE "listener[[:space:]]+(HTTPS_443|HTTPS)[[:space:]]*\{" /usr/local/lsws/conf/httpd_config.conf; then
            cat << 'EOF_OLS_HTTPS' >> /usr/local/lsws/conf/httpd_config.conf

listener HTTPS_443 {
  address                 *:443
  secure                  1
  keyFile                 /etc/ssl/presspanel/selfsigned.key
  certFile                /etc/ssl/presspanel/selfsigned.crt
  certChain               1
  sslProtocol             24
  enableQuic              1
  enableHttp3             1
}
EOF_OLS_HTTPS
        else
            sed -i "/listener[[:space:]]\+\(HTTPS_443\|HTTPS\)[[:space:]]*{/,/^[[:space:]]*}/ s/enableQuic[[:space:]]\+0/enableQuic              1/" /usr/local/lsws/conf/httpd_config.conf 2>/dev/null || true
            sed -i "/listener[[:space:]]\+\(HTTPS_443\|HTTPS\)[[:space:]]*{/,/^[[:space:]]*}/ s/enableHttp3[[:space:]]\+0/enableHttp3             1/" /usr/local/lsws/conf/httpd_config.conf 2>/dev/null || true
        fi
    fi
    for tpl_f in /usr/local/lsws/conf/templates/*.conf; do
        [ -f "$tpl_f" ] || continue
        sed -i '/^[[:space:]]*path[[:space:]]\+.*lsphp.*[{}]/c\  path                    /usr/local/lsws/lsphp82/bin/lsphp' "$tpl_f" 2>/dev/null || true
        sed -i 's/{{PHP_VERSION}}/82/g' "$tpl_f" 2>/dev/null || true
    done

    # Dọn socket cũ và đảm bảo thư mục runtime có sticky bit 1777
    pkill -9 -f "lsphp" 2>/dev/null || true
    rm -rf /tmp/lshttpd/*.sock 2>/dev/null || true
    mkdir -p /tmp/lshttpd && chmod 1777 /tmp/lshttpd 2>/dev/null || true
fi

# 7.5 Mở cổng tường lửa: 80/tcp, 443/tcp và 443/udp (QUIC/HTTP3)
echo "[+] Kiểm tra và mở cổng tường lửa: 80/tcp, 443/tcp, 443/udp (QUIC/HTTP3)..."
PANEL_PORT_FW=$(grep -E "^port=" "$INSTALL_DIR/conf/presspanel.conf" 2>/dev/null | cut -d'=' -f2 | tr -d ' \r\n' || echo "8888")
[ -z "$PANEL_PORT_FW" ] && PANEL_PORT_FW="8888"
if command -v ufw &>/dev/null && ufw status 2>/dev/null | grep -q "Status: active"; then
    ufw allow 80/tcp 2>/dev/null || true
    ufw allow 443/tcp 2>/dev/null || true
    ufw allow 443/udp 2>/dev/null || true
    ufw allow "${PANEL_PORT_FW}/tcp" 2>/dev/null || true
elif command -v firewall-cmd &>/dev/null && systemctl is-active --quiet firewalld 2>/dev/null; then
    firewall-cmd --permanent --add-port=80/tcp 2>/dev/null || true
    firewall-cmd --permanent --add-port=443/tcp 2>/dev/null || true
    firewall-cmd --permanent --add-port=443/udp 2>/dev/null || true
    firewall-cmd --permanent --add-port="${PANEL_PORT_FW}/tcp" 2>/dev/null || true
    firewall-cmd --reload 2>/dev/null || true
fi

# 7.6 Đảm bảo chứng chỉ SSL tự ký mặc định cho máy chủ (hỗ trợ HTTP/2 & HTTP/3)
mkdir -p /etc/ssl/presspanel /etc/ssl/wpc 2>/dev/null || true
if [ ! -s "/etc/ssl/presspanel/selfsigned.crt" ] || [ ! -s "/etc/ssl/presspanel/selfsigned.key" ]; then
    echo "[+] Khởi tạo chứng chỉ SSL tự ký mặc định cho máy chủ..."
    S_IP=$(curl -s4 --max-time 2 https://api.ipify.org 2>/dev/null || hostname -I 2>/dev/null | awk '{print $1}' || echo "127.0.0.1")
    [ -z "$S_IP" ] && S_IP="127.0.0.1"
    S_HOST=$(hostname -f 2>/dev/null || hostname 2>/dev/null || echo "localhost")
    [ -z "$S_HOST" ] && S_HOST="localhost"

    openssl req -x509 -nodes -days 3650 -newkey rsa:2048 \
        -keyout "/etc/ssl/presspanel/selfsigned.key" \
        -out "/etc/ssl/presspanel/selfsigned.crt" \
        -subj "/CN=$S_HOST/O=PressPanel/C=VN" \
        -addext "subjectAltName=DNS:$S_HOST,DNS:localhost,IP:$S_IP,IP:127.0.0.1" 2>/dev/null || \
    openssl req -x509 -nodes -days 3650 -newkey rsa:2048 \
        -keyout "/etc/ssl/presspanel/selfsigned.key" \
        -out "/etc/ssl/presspanel/selfsigned.crt" \
        -subj "/CN=$S_HOST/O=PressPanel/C=VN" 2>/dev/null || true

    chmod 755 /etc/ssl/presspanel 2>/dev/null || true
    chmod 644 /etc/ssl/presspanel/selfsigned.crt /etc/ssl/presspanel/selfsigned.key 2>/dev/null || true
fi

# Đồng bộ symlink sang /etc/ssl/wpc
ln -sf /etc/ssl/presspanel/selfsigned.key /etc/ssl/wpc/selfsigned.key 2>/dev/null || true
ln -sf /etc/ssl/presspanel/selfsigned.crt /etc/ssl/wpc/selfsigned.crt 2>/dev/null || true
chmod 644 /etc/ssl/wpc/selfsigned.crt /etc/ssl/wpc/selfsigned.key 2>/dev/null || true

# Restart Webserver để nạp lại danh sách supplementary groups cho nobody & www-data
if systemctl is-active --quiet lsws 2>/dev/null; then
    systemctl restart lsws 2>/dev/null || true
elif [ -x "/usr/local/lsws/bin/lswsctrl" ]; then
    /usr/local/lsws/bin/lswsctrl restart 2>/dev/null || true
fi

# Tự động đồng bộ và bảo mật môi trường OpenResty (nếu có cài đặt)
if [ -f "/usr/local/openresty/nginx/conf/nginx.conf" ] || command -v openresty &>/dev/null; then
    bash "$TMP_DIR/scripts/apps/nginx.sh" configure 2>/dev/null || true
fi

# Tự động dọn dẹp file cấu hình thừa gây xung đột nginx -t (duplicate gzip, fastcgi buffer mismatch, hoặc trùng lặp cổng 888)
rm -f /etc/nginx/conf.d/00_wp_compression.conf /etc/nginx/conf.d/00_wp_optimization.conf /etc/nginx/sites-enabled/00_phpmyadmin.conf 2>/dev/null || true

# 7.7 Tự động sửa lỗi unknown "http3" variable nếu Nginx không có module ngx_http_v3_module
if command -v nginx &>/dev/null; then
    HAS_HTTP3=0
    if nginx -V 2>&1 | grep -q -- "with-http_v3_module"; then
        HAS_HTTP3=1
    fi
    if [ "$HAS_HTTP3" -eq 0 ] || ! nginx -t 2>/dev/null; then
        echo "[!] Đang kiểm tra và loại bỏ biến http3/quic không tương thích khỏi cấu hình Nginx..."
        for f in /etc/nginx/conf.d/*.conf /etc/nginx/nginx.conf /usr/local/openresty/nginx/conf/nginx.conf; do
            [ -f "$f" ] || continue
            sed -i '/quic;/d' "$f" 2>/dev/null || true
            sed -i '/quic/d' "$f" 2>/dev/null || true
            sed -i '/http3/d' "$f" 2>/dev/null || true
            sed -i '/Alt-Svc/d' "$f" 2>/dev/null || true
            sed -i '/QUIC-Status/d' "$f" 2>/dev/null || true
        done
        if ! nginx -t 2>/dev/null; then
            for f in /etc/nginx/conf.d/*.conf; do
                [ -f "$f" ] || continue
                sed -i '/http2[[:space:]]\+on;/d' "$f" 2>/dev/null || true
                sed -i 's/listen 443 ssl;/listen 443 ssl http2;/g' "$f" 2>/dev/null || true
                sed -i 's/listen \[::\]:443 ssl;/listen [::]:443 ssl http2;/g' "$f" 2>/dev/null || true
            done
        fi
    fi
fi

if systemctl is-active --quiet openresty 2>/dev/null; then
    systemctl restart openresty 2>/dev/null || true
elif systemctl is-active --quiet nginx 2>/dev/null; then
    systemctl restart nginx 2>/dev/null || true
fi

# Chuẩn hóa systemd timer/service aliases cross-distro (RHEL/AlmaLinux vs Debian/Ubuntu)
if [ -d /etc/systemd/system ]; then
    # 1. Certbot timer: certbot-renew.timer (RHEL) <-> certbot.timer (Debian)
    if [ -f /usr/lib/systemd/system/certbot-renew.timer ] && [ ! -f /etc/systemd/system/certbot.timer ]; then
        ln -sf /usr/lib/systemd/system/certbot-renew.timer /etc/systemd/system/certbot.timer 2>/dev/null || true
        ln -sf /usr/lib/systemd/system/certbot-renew.service /etc/systemd/system/certbot.service 2>/dev/null || true
    elif [ -f /lib/systemd/system/certbot.timer ] && [ ! -f /etc/systemd/system/certbot-renew.timer ]; then
        ln -sf /lib/systemd/system/certbot.timer /etc/systemd/system/certbot-renew.timer 2>/dev/null || true
        ln -sf /lib/systemd/system/certbot.service /etc/systemd/system/certbot-renew.service 2>/dev/null || true
    fi

    # 2. Redis service: redis (RHEL) <-> redis-server (Debian)
    if [ -f /usr/lib/systemd/system/redis.service ] && [ ! -f /etc/systemd/system/redis-server.service ]; then
        ln -sf /usr/lib/systemd/system/redis.service /etc/systemd/system/redis-server.service 2>/dev/null || true
    elif [ -f /lib/systemd/system/redis-server.service ] && [ ! -f /etc/systemd/system/redis.service ]; then
        ln -sf /lib/systemd/system/redis-server.service /etc/systemd/system/redis.service 2>/dev/null || true
    fi

    # 3. MySQL / MariaDB service
    if [ -f /usr/lib/systemd/system/mariadb.service ] && [ ! -f /etc/systemd/system/mysql.service ]; then
        ln -sf /usr/lib/systemd/system/mariadb.service /etc/systemd/system/mysql.service 2>/dev/null || true
    fi

    systemctl daemon-reload 2>/dev/null || true
fi

# 8. Cập nhật scripts điều khiển hệ thống bằng atomic replacement và dọn dẹp
for s_item in "$TMP_DIR/scripts"/*; do
    [ -e "$s_item" ] || continue
    s_base=$(basename "$s_item")
    if [ "$s_base" != "update.sh" ]; then
        cp -r "$s_item" "$INSTALL_DIR/scripts/" 2>/dev/null || true
    fi
done
# Cập nhật update.sh bằng atomic rename để bảo toàn inode cho tiến trình đang chạy
cp -f "$TMP_DIR/scripts/update.sh" "$INSTALL_DIR/scripts/update.sh.tmp" 2>/dev/null || true
mv -f "$INSTALL_DIR/scripts/update.sh.tmp" "$INSTALL_DIR/scripts/update.sh" 2>/dev/null || true
chmod +x "$INSTALL_DIR"/scripts/*.sh "$INSTALL_DIR"/scripts/apps/*.sh "$INSTALL_DIR"/scripts/wpc 2>/dev/null || true

# 8.1 Đảm bảo phân quyền truy cập hệ thống và kích hoạt lại phpMyAdmin nếu đã được cài đặt
chmod 755 /opt /opt/wpc /opt/wpc/apps 2>/dev/null || true
if id "wpc" &>/dev/null; then
    id "nobody" &>/dev/null && usermod -a -G wpc nobody 2>/dev/null || true
    id "www-data" &>/dev/null && usermod -a -G wpc www-data 2>/dev/null || true
fi

if [ -d "$INSTALL_DIR/apps/phpmyadmin" ] || [ -f "/etc/nginx/conf.d/00_phpmyadmin.conf" ] || grep -q "PMA_888" /usr/local/lsws/conf/httpd_config.conf 2>/dev/null; then
    echo "[+] Phát hiện phpMyAdmin, tự động chuẩn hóa cấu hình Vhost Port 888..."
    bash "$INSTALL_DIR/scripts/apps/phpmyadmin.sh" install 2>/dev/null || true
fi


if [ -d "/usr/local/lsws" ]; then
    pkill -9 -f "lsphp" 2>/dev/null || true
    rm -f /tmp/lshttpd/*.sock 2>/dev/null || true
    /usr/local/lsws/bin/lswsctrl restart 2>/dev/null || systemctl restart lsws 2>/dev/null || systemctl restart lshttpd 2>/dev/null || true
fi

# 8.1 Đồng bộ và cập nhật template PHP-FPM Service (chỉ thực hiện khi Nginx/OpenResty đang chạy)
if ! systemctl is-active --quiet lshttpd 2>/dev/null && ! systemctl is-active --quiet lsws 2>/dev/null; then
    for u_conf in /etc/php/*/fpm/users/*.conf; do
        [ -f "$u_conf" ] || continue
        u_name=$(basename "$u_conf" .conf)
        p_ver=$(echo "$u_conf" | awk -F'/' '{print $(NF-3)}')
        if [ -n "$p_ver" ] && [ -n "$u_name" ]; then
            SKIP_RELOAD=1 bash "$INSTALL_DIR/scripts/php_fpm_service.sh" create "$u_name" "$p_ver" 2>/dev/null || true
        fi
    done
fi

# Bổ sung EnvironmentFile, RuntimeDirectory, Restart vào các file systemd template service nếu còn thiếu
for tpl in /etc/systemd/system/presspanel-php*-fpm@.service /etc/systemd/system/wpc-php*-fpm@.service; do
    [ -f "$tpl" ] || continue
    pver=$(echo "$tpl" | grep -o -E '[0-9]+\.[0-9]+' 2>/dev/null | head -n 1 || true)
    if [ -n "$pver" ]; then
        if ! grep -q "EnvironmentFile" "$tpl"; then
            sed -i "/\[Service\]/a EnvironmentFile=-\/etc\/php\/${pver}\/fpm\/users\/%i.env" "$tpl" 2>/dev/null || true
        fi
        if ! grep -q "RuntimeDirectory=" "$tpl"; then
            sed -i "/\[Service\]/a RuntimeDirectory=php\nRuntimeDirectoryMode=0755\nRuntimeDirectoryPreserve=yes\nExecStartPre=/usr/bin/mkdir -p /run/php /tmp/lshttpd\nRestart=always\nRestartSec=3" "$tpl" 2>/dev/null || true
        fi
    fi
done
systemctl daemon-reload 2>/dev/null || true

if systemctl is-active --quiet nginx 2>/dev/null || systemctl is-active --quiet openresty 2>/dev/null; then
    systemctl reload openresty 2>/dev/null || systemctl reload nginx 2>/dev/null || true
fi

# 8.2 Cấu hình dịch vụ giám sát Cgroups v2 thời gian thực (presspanel-cgroup / wpc-cgroup)
cat << 'EOF_CGSVC' > /etc/systemd/system/presspanel-cgroup.service
[Unit]
Description=PressPanel Cgroups v2 Realtime Process Enforcer
After=network.target

[Service]
Type=simple
ExecStart=/bin/bash /opt/presspanel/scripts/cgroup_attach.sh daemon
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF_CGSVC

systemctl daemon-reload 2>/dev/null || true
ln -sf /etc/systemd/system/presspanel-cgroup.service /etc/systemd/system/wpc-cgroup.service 2>/dev/null || true
systemctl enable presspanel-cgroup.service 2>/dev/null || true
systemctl restart presspanel-cgroup.service 2>/dev/null || true
/bin/bash "$INSTALL_DIR/scripts/cgroup_attach.sh" once 2>/dev/null || true

# Kích hoạt Cgroups v2 cho OpenLiteSpeed nếu có tiện ích lsns (chạy không chặn)
if [ -x "/usr/local/lsws/lsns/bin/lssetup" ]; then
    timeout 15 /usr/local/lsws/lsns/bin/lssetup -i 1 </dev/null >/dev/null 2>&1 || true
fi

# 8.3 Tự động kiểm tra và chuẩn hóa bảo mật toàn diện (CloudLinux Hardening)
if [ -f "$INSTALL_DIR/scripts/security_hardening.sh" ]; then
    echo "[+] Đang kích hoạt chế độ bảo mật toàn diện CloudLinux-Grade Hardening..."
    /bin/bash "$INSTALL_DIR/scripts/security_hardening.sh" fix || true
fi

rm -rf "$TMP_DIR"

NEW_VER=$(cat "$INSTALL_DIR/VERSION" 2>/dev/null || echo "latest")
PANEL_PORT=$(grep -E "^port=" "$INSTALL_DIR/conf/presspanel.conf" 2>/dev/null | cut -d'=' -f2 | tr -d ' \r\n' || grep -E "^port=" "$INSTALL_DIR/conf/wpc.conf" 2>/dev/null | cut -d'=' -f2 | tr -d ' \r\n' || echo "8888")
SSL_FLAG=$(grep -E "^ssl=" "$INSTALL_DIR/conf/presspanel.conf" 2>/dev/null | cut -d'=' -f2 | tr -d ' \r\n' || echo "0")
SCHEME="http"
if [ "$SSL_FLAG" = "1" ] || [ "$SSL_FLAG" = "true" ]; then
    SCHEME="https"
fi

systemctl daemon-reload 2>/dev/null || true
if [ -f /etc/systemd/system/wpc.service ] && [ ! -L /etc/systemd/system/wpc.service ]; then
    systemctl stop wpc 2>/dev/null || true
fi

CRED_FILE="$INSTALL_DIR/data/.install_credentials.txt"
INIT_URI=""
INIT_USER=""
INIT_PASS=""
if [ -f "$CRED_FILE" ]; then
    INIT_URI=$(grep -E "^SECRET_URI=" "$CRED_FILE" | cut -d'=' -f2- || true)
    INIT_USER=$(grep -E "^USERNAME=" "$CRED_FILE" | cut -d'=' -f2- || true)
    INIT_PASS=$(grep -E "^PASSWORD=" "$CRED_FILE" | cut -d'=' -f2- || true)
fi

DB_INFO=$("$INSTALL_DIR/venv/bin/python" -c "
import sqlite3
conn = sqlite3.connect('$INSTALL_DIR/data/panel.db')
cur = conn.cursor()
cur.execute(\"SELECT value FROM system_settings WHERE key='panel_secret_uri'\")
r1 = cur.fetchone()
cur.execute(\"SELECT username FROM users WHERE role='admin' ORDER BY id ASC LIMIT 1\")
r2 = cur.fetchone()
print((r1[0] if r1 and r1[0] else '') + '|' + (r2[0] if r2 and r2[0] else 'admin'))
" 2>/dev/null || echo "|admin")
DB_URI=$(echo "$DB_INFO" | cut -d'|' -f1)
DB_USER=$(echo "$DB_INFO" | cut -d'|' -f2)
[ -n "$DB_URI" ] && INIT_URI="/$DB_URI"
[ -n "$DB_USER" ] && INIT_USER="$DB_USER"
[ -z "$INIT_PASS" ] && INIT_PASS="(giữ nguyên mật khẩu hiện tại)"

INT_IP=$(hostname -I 2>/dev/null | awk '{print $1}' || echo "127.0.0.1")
[ -z "$INT_IP" ] && INT_IP="127.0.0.1"
EXT_IP=$(curl -sS --max-time 3 https://api.ipify.org 2>/dev/null || curl -sS --max-time 3 https://ifconfig.me 2>/dev/null || echo "$INT_IP")
[ -z "$EXT_IP" ] && EXT_IP="$INT_IP"

END_TS=$(date +%s)
ELAPSED=$((END_TS - START_TS))
if [ "$ELAPSED" -ge 60 ]; then
    MINS=$((ELAPSED / 60))
    SECS=$((ELAPSED % 60))
    TIME_STR="${MINS} phút ${SECS} giây"
else
    TIME_STR="${ELAPSED} giây"
fi

IS_WSL=0
if grep -qiE "microsoft|wsl" /proc/version 2>/dev/null; then
    IS_WSL=1
fi

echo ""
echo -e "\033[36m┌──────────────────────────────────────────────────────────────────┐\033[0m"
echo -e "\033[36m│\033[0m  \033[1;32m✔ PRESSPANEL — CẬP NHẬT THÀNH CÔNG (v${OLD_VER} -> v${NEW_VER})\033[0m"
echo -e "\033[36m├──────────────────────────────────────────────────────────────────┤\033[0m"
if [ "$IS_WSL" -eq 1 ]; then
echo -e "\033[36m│\033[0m  URL Local (WSL) : \033[1;34m${SCHEME}://localhost:${PANEL_PORT}${INIT_URI}\033[0m"
fi
echo -e "\033[36m│\033[0m  URL Mạng Nội Bộ : ${SCHEME}://${INT_IP}:${PANEL_PORT}${INIT_URI}"
echo -e "\033[36m│\033[0m  URL Công Khai   : ${SCHEME}://${EXT_IP}:${PANEL_PORT}${INIT_URI}"
echo -e "\033[36m│\033[0m  Tên đăng nhập   : \033[1;33m${INIT_USER}\033[0m"
echo -e "\033[36m│\033[0m  Mật khẩu        : \033[1;33m${INIT_PASS}\033[0m"
echo -e "\033[36m│\033[0m  Thời gian       : ${TIME_STR}"
echo -e "\033[36m├──────────────────────────────────────────────────────────────────┤\033[0m"
echo -e "\033[36m│\033[0m  \033[33mLưu ý:\033[0m Mở cổng ${PANEL_PORT} (TCP) trên Firewall/Security Group nếu"
echo -e "\033[36m│\033[0m  truy cập từ Internet. Lệnh quản trị CLI: \033[1mpresspanel\033[0m"
echo -e "\033[36m└──────────────────────────────────────────────────────────────────┘\033[0m"
echo ""
echo "[+] Đang khởi động lại dịch vụ PressPanel Control Panel (presspanel.service)..."
if grep -qE '(presspanel|wpc)\.service' /proc/$$/cgroup 2>/dev/null; then
    if command -v systemd-run &>/dev/null; then
        systemd-run --no-block --collect --unit="presspanel-post-update-$$" /bin/bash -c "sleep 2 && systemctl restart presspanel" >/dev/null 2>&1 || systemctl restart --no-block presspanel 2>/dev/null || true
    else
        systemctl restart --no-block presspanel 2>/dev/null || true
    fi
else
    systemctl restart presspanel 2>/dev/null || true
fi
exit 0
