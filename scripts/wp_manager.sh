#!/usr/bin/env bash
# ==============================================================================
# PressPanel: wp_manager.sh - Bộ điều khiển WordPress Manager chuyên sâu
# Thực thi các tác vụ WordPress: Cài đặt, Bảo mật, Dọn dẹp, Tải Zip trực tiếp, SSO
# Được thực thi an toàn bởi C Gatekeeper SUID: /opt/presspanel/bin/wp
# ==============================================================================

set -uo pipefail
export HOME="/root"

MYSQL_CONF_ARG=""
if [ -f "/root/.my.cnf" ]; then
    MYSQL_CONF_ARG="--defaults-extra-file=/root/.my.cnf"
fi

run_mysql() {
    if [ -n "$MYSQL_CONF_ARG" ]; then
        mysql "$MYSQL_CONF_ARG" "$@"
    else
        mysql "$@"
    fi
}

run_mysqldump() {
    if [ -n "$MYSQL_CONF_ARG" ]; then
        mysqldump "$MYSQL_CONF_ARG" "$@"
    else
        mysqldump "$@"
    fi
}

find_php_bin() {
    for candidate in \
        "$(command -v php 2>/dev/null || true)" \
        /usr/local/lsws/lsphp84/bin/php \
        /usr/local/lsws/lsphp83/bin/php \
        /usr/local/lsws/lsphp82/bin/php \
        /usr/local/lsws/lsphp81/bin/php \
        /usr/local/lsws/lsphp80/bin/php \
        /usr/local/lsws/lsphp74/bin/php \
        /opt/remi/php84/root/usr/bin/php \
        /opt/remi/php83/root/usr/bin/php \
        /opt/remi/php82/root/usr/bin/php \
        /opt/remi/php81/root/usr/bin/php \
        /usr/bin/php; do
        if [ -n "$candidate" ] && [ -x "$candidate" ]; then
            if "$candidate" -m 2>/dev/null | grep -qiE '^mysqli$'; then
                echo "$candidate"
                return 0
            fi
        fi
    done
    for candidate in \
        "$(command -v php 2>/dev/null || true)" \
        /usr/local/lsws/lsphp*/bin/php \
        /opt/remi/php*/root/usr/bin/php \
        /usr/bin/php; do
        if [ -n "$candidate" ] && [ -x "$candidate" ]; then
            echo "$candidate"
            return 0
        fi
    done
    echo ""
}

ACTION="${1:-}"
USERNAME="${2:-}"
DOMAIN_ARG="${3:-}"
DOMAIN="${DOMAIN_ARG%%/*}"
SUB_PATH=""
if [[ "$DOMAIN_ARG" == */* ]]; then
    SUB_PATH="${DOMAIN_ARG#*/}"
    SUB_PATH="${SUB_PATH#/}"
    SUB_PATH="${SUB_PATH%/}"
fi

# Xác định document root chính xác của website
TARGET_DIR="/home/$USERNAME/domains/$DOMAIN/public_html"
if [ ! -d "$TARGET_DIR" ]; then
    CLEAN_DOM_USER=$(echo "$DOMAIN" | tr '[:upper:]' '[:lower:]' | tr -dc 'a-z0-9' | cut -c 1-30)
    if [ -n "$CLEAN_DOM_USER" ] && [ -d "/home/$CLEAN_DOM_USER/domains/$DOMAIN/public_html" ]; then
        USERNAME="$CLEAN_DOM_USER"
        TARGET_DIR="/home/$USERNAME/domains/$DOMAIN/public_html"
    fi
fi
if [ ! -d "$TARGET_DIR" ] && [ -d "/home/$USERNAME/httpdocs/$DOMAIN" ]; then
    TARGET_DIR="/home/$USERNAME/httpdocs/$DOMAIN"
fi
if [ ! -d "$TARGET_DIR" ] && [ -d "/home/$USERNAME/public_html" ]; then
    TARGET_DIR="/home/$USERNAME/public_html"
fi
if [ -n "$SUB_PATH" ] && [ -d "$TARGET_DIR/$SUB_PATH" ]; then
    TARGET_DIR="$TARGET_DIR/$SUB_PATH"
fi

get_wp_config_val() {
    local key="$1"
    local file="$TARGET_DIR/wp-config.php"
    if [ -f "$file" ]; then
        grep -E "define\(\s*['\"]$key['\"]" "$file" 2>/dev/null | head -n 1 | sed -E "s/.*['\"]$key['\"]\s*,\s*['\"]([^'\"]*)['\"].*/\1/"
    fi
}

get_wp_prefix() {
    local file="$TARGET_DIR/wp-config.php"
    if [ -f "$file" ]; then
        grep -E "^\s*\\\$table_prefix\s*=" "$file" 2>/dev/null | head -n 1 | sed -E "s/.*=\s*['\"]([^'\"]*)['\"].*/\1/" || echo "wp_"
    else
        echo "wp_"
    fi
}

case "$ACTION" in
    install)
        TITLE="${4:-My WordPress}"
        ADMIN_USER="${5:-admin}"
        ADMIN_EMAIL="${6:-admin@$DOMAIN}"
        LOCALE="${7:-en_US}"
        CUSTOM_DB_NAME="${8:-}"
        CUSTOM_DB_PASS="${9:-}"
        CUSTOM_DB_PREFIX="${10:-wp_}"
        SUBDIRECTORY="${11:-}"
        ENABLE_CACHE="${12:-1}"
        WP_VERSION="${13:-latest}"
        CREATE_HTML="${14:-0}"

        ADMIN_PASS=""
        if IFS= read -r line; then
            ADMIN_PASS="$line"
        fi
        if [ -z "$ADMIN_PASS" ]; then
            ADMIN_PASS="admin123456"
        fi

        echo "[+] Kiem tra dieu kien tien quyet tren he thong..."

        # RÀNG BUỘC 1: KIỂM TRA MARIADB / MYSQL
        if ! command -v mysql &>/dev/null; then
            echo "[-] LOI NGHICH: May chu chua cai dat MariaDB/MySQL. Vui long cai dat MariaDB trong App Store truoc khi cai dat WordPress!"
            exit 2
        fi

        if ! run_mysql -e "SELECT 1;" &>/dev/null; then
            echo "[-] LOI NGHICH: Khong the ket noi toi MariaDB/MySQL (kiem tra /root/.my.cnf hoac dich vu mariadb)!"
            exit 2
        fi

        # Đảm bảo gói unzip được cài đặt trên hệ thống
        if ! command -v unzip &>/dev/null; then
            echo "[+] Đang cài đặt gói unzip giải nén tệp tin..."
            if command -v apt-get &>/dev/null; then
                export DEBIAN_FRONTEND=noninteractive
                apt-get install -y unzip 2>/dev/null || true
            elif command -v dnf &>/dev/null || command -v yum &>/dev/null; then
                yum install -y unzip 2>/dev/null || dnf install -y unzip 2>/dev/null || true
            fi
        fi

        # RÀNG BUỘC 2: KIỂM TRA THƯ MỤC VÀ SUBDIRECTORY
        if [ -n "$SUBDIRECTORY" ]; then
            TARGET_DIR="$TARGET_DIR/$SUBDIRECTORY"
        fi
        mkdir -p "$TARGET_DIR"

        if [ -f "$TARGET_DIR/wp-config.php" ]; then
            echo "[-] LOI: Thu muc $TARGET_DIR da co san wp-config.php. Website nay da duoc cai dat WordPress tu truoc!"
            exit 4
        fi

        echo "[+] Bat dau cai dat WordPress cho $DOMAIN (User: $USERNAME, Path: $TARGET_DIR)..."

        # 1. TẢI VÀ GIẢI NÉN WORDPRESS CORE ZIP TRỰC TIẾP
        if [ "$LOCALE" = "vi" ] || [ "$LOCALE" = "vi_VN" ]; then
            WP_ZIP_URL="https://vi.wordpress.org/latest-vi.zip"
        elif [ -n "$WP_VERSION" ] && [ "$WP_VERSION" != "latest" ] && [ "$WP_VERSION" != "default" ]; then
            WP_ZIP_URL="https://wordpress.org/wordpress-${WP_VERSION}.zip"
        else
            WP_ZIP_URL="https://wordpress.org/latest.zip"
        fi

        TEMP_ZIP=$(mktemp /tmp/wp_download_XXXXXX.zip)
        TEMP_EXTRACT=$(mktemp -d /tmp/wp_extract_XXXXXX)

        echo "[+] Dang tai ban WordPress core tu: $WP_ZIP_URL..."
        if ! curl -fsSL -A "Mozilla/5.0 (X11; Linux x86_64) PressPanel/1.0" --connect-timeout 20 --max-time 300 "$WP_ZIP_URL" -o "$TEMP_ZIP" || [ ! -s "$TEMP_ZIP" ]; then
            echo "[-] Cảnh báo: Tải từ $WP_ZIP_URL thất bại, thử nguồn dự phòng https://wordpress.org/latest.zip..."
            rm -f "$TEMP_ZIP"
            curl -fsSL -A "Mozilla/5.0 (X11; Linux x86_64) PressPanel/1.0" --connect-timeout 20 --max-time 300 "https://wordpress.org/latest.zip" -o "$TEMP_ZIP" || true
        fi

        if [ ! -s "$TEMP_ZIP" ]; then
            echo "[-] LOI: Khong the tai goi WordPress ZIP tu $WP_ZIP_URL. Vui long kiem tra ket noi mang ra ngoai!"
            rm -f "$TEMP_ZIP"
            exit 5
        fi

        mkdir -p "$TEMP_EXTRACT"
        EXTRACTED=0
        if command -v unzip &>/dev/null; then
            if unzip -q -o "$TEMP_ZIP" -d "$TEMP_EXTRACT" 2>/dev/null; then
                EXTRACTED=1
            fi
        fi

        # Fallback giải nén qua python3 nếu unzip chưa có hoặc lỗi
        if [ "$EXTRACTED" -eq 0 ] && command -v python3 &>/dev/null; then
            if python3 -c "import zipfile, sys; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])" "$TEMP_ZIP" "$TEMP_EXTRACT" 2>/dev/null; then
                EXTRACTED=1
            fi
        fi

        if [ "$EXTRACTED" -eq 0 ]; then
            echo "[-] LOI: Khong the giai nen goi WordPress ZIP (tap tin bi loi hoac day o dia)!"
            rm -rf "$TEMP_ZIP" "$TEMP_EXTRACT"
            exit 6
        fi

        if [ -d "$TEMP_EXTRACT/wordpress" ]; then
            cp -rf "$TEMP_EXTRACT"/wordpress/* "$TARGET_DIR/"
        else
            cp -rf "$TEMP_EXTRACT"/* "$TARGET_DIR/" 2>/dev/null || true
        fi
        rm -rf "$TEMP_ZIP" "$TEMP_EXTRACT"

        # 2. KHỞI TẠO DATABASE & USER MARIADB VỚI KIỂM SOÁT LỖI TỪNG BƯỚC (RULE: {full_username}_{name})
        FULL_USER_PREFIX=$(echo "$USERNAME" | tr -dc 'a-zA-Z0-9' | tr '[:upper:]' '[:lower:]')
        [ -z "$FULL_USER_PREFIX" ] && FULL_USER_PREFIX="wpuser"

        if [ -n "$CUSTOM_DB_NAME" ]; then
            case "$CUSTOM_DB_NAME" in
                "${FULL_USER_PREFIX}_"*) DB_NAME="$CUSTOM_DB_NAME" ;;
                *) DB_NAME="${FULL_USER_PREFIX}_${CUSTOM_DB_NAME}" ;;
            esac
        else
            RAND_SUFFIX=$(head -c 4 /dev/urandom | od -An -tx1 | tr -d ' \n' | cut -c 1-6)
            DB_NAME="${FULL_USER_PREFIX}_wp_${RAND_SUFFIX}"
        fi
        DB_NAME=$(echo "$DB_NAME" | cut -c 1-64)

        if [ -n "$CUSTOM_DB_PASS" ]; then
            DB_PASS="$CUSTOM_DB_PASS"
        else
            DB_PASS=$(head -c 16 /dev/urandom | base64 | tr -dc 'a-zA-Z0-9' | head -c 16)
        fi

        DB_USER="$DB_NAME"
        DB_PREFIX="${CUSTOM_DB_PREFIX:-wp_}"

        echo "[+] Tao co so du lieu MariaDB: $DB_NAME..."
        if ! run_mysql -e "CREATE DATABASE IF NOT EXISTS \`$DB_NAME\` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_520_ci;"; then
            echo "[-] LOI NGHICH: Khong the tao database $DB_NAME trong MariaDB!"
            exit 7
        fi

        DB_PASS_SQL="${DB_PASS//\'/\'\'}"
        SQL_USER="CREATE USER IF NOT EXISTS '${DB_USER}'@'localhost' IDENTIFIED BY '${DB_PASS_SQL}';
ALTER USER '${DB_USER}'@'localhost' IDENTIFIED BY '${DB_PASS_SQL}';
CREATE USER IF NOT EXISTS '${DB_USER}'@'127.0.0.1' IDENTIFIED BY '${DB_PASS_SQL}';
ALTER USER '${DB_USER}'@'127.0.0.1' IDENTIFIED BY '${DB_PASS_SQL}';
GRANT ALL PRIVILEGES ON \`${DB_NAME}\`.* TO '${DB_USER}'@'localhost';
GRANT ALL PRIVILEGES ON \`${DB_NAME}\`.* TO '${DB_USER}'@'127.0.0.1';
FLUSH PRIVILEGES;"
        if ! run_mysql -e "$SQL_USER"; then
            echo "[-] LOI NGHICH: Khong the tao user database $DB_USER hoac cap quyen that bai!"
            exit 8
        fi

        # 3. TAO FILE WP-CONFIG.PHP CHUẨN AN TOÀN
        SALT_KEYS=$(curl -fsSL --connect-timeout 5 https://api.wordpress.org/secret-key/1.1/salt/ 2>/dev/null || true)
        if [ -z "$SALT_KEYS" ]; then
            SALT_KEYS="define('AUTH_KEY',         '$(head -c 32 /dev/urandom | base64)');
define('SECURE_AUTH_KEY',  '$(head -c 32 /dev/urandom | base64)');
define('LOGGED_IN_KEY',    '$(head -c 32 /dev/urandom | base64)');
define('NONCE_KEY',        '$(head -c 32 /dev/urandom | base64)');
define('AUTH_SALT',        '$(head -c 32 /dev/urandom | base64)');
define('SECURE_AUTH_SALT', '$(head -c 32 /dev/urandom | base64)');
define('LOGGED_IN_SALT',   '$(head -c 32 /dev/urandom | base64)');
define('NONCE_SALT',       '$(head -c 32 /dev/urandom | base64)');"
        fi

        cat <<EOF > "$TARGET_DIR/wp-config.php"
<?php
/**
 * The base configuration for WordPress
 * Generated automatically by PressPanel
 */

define( 'DB_NAME', '$DB_NAME' );
define( 'DB_USER', '$DB_USER' );
define( 'DB_PASSWORD', '$DB_PASS' );
define( 'DB_HOST', 'localhost' );
define( 'DB_CHARSET', 'utf8mb4' );
define( 'DB_COLLATE', '' );

$SALT_KEYS

\$table_prefix = '$DB_PREFIX';

/* PressPanel Security & Performance Defaults */
define( 'WP_DEBUG', false );
define( 'WP_DEBUG_LOG', false );
define( 'WP_DEBUG_DISPLAY', false );
define( 'DISALLOW_FILE_EDIT', true );
define( 'FS_METHOD', 'direct' );
define( 'WP_MEMORY_LIMIT', '256M' );
define( 'WP_MAX_MEMORY_LIMIT', '512M' );

if ( ! defined( 'ABSPATH' ) ) {
	define( 'ABSPATH', __DIR__ . '/' );
}

require_once ABSPATH . 'wp-settings.php';
EOF

        # 4. KHỞI TẠO SCHEMA WORDPRESS TỰ ĐỘNG BẰNG PHP ENGINE (100% THÀNH CÔNG, KHÔNG CẦN WP-CLI)
        SITE_URL="http://$DOMAIN"
        if [ -n "$SUBDIRECTORY" ]; then
            SITE_URL="http://$DOMAIN/$SUBDIRECTORY"
        fi

        echo "[+] Dang khoi tao schema CSDL WordPress qua PHP Engine..."
        SCHEMA_SCRIPT=$(mktemp /tmp/wp_init_schema_XXXXXX.php)
        cat << 'EOF_SCHEMA' > "$SCHEMA_SCRIPT"
<?php
define('WP_INSTALLING', true);
if (!defined('ABSPATH')) {
    define('ABSPATH', rtrim($argv[1], '/') . '/');
}
$_SERVER['HTTP_HOST'] = parse_url($argv[2], PHP_URL_HOST);
$_SERVER['REQUEST_URI'] = parse_url($argv[2], PHP_URL_PATH) ?: '/';

require_once ABSPATH . 'wp-load.php';
require_once ABSPATH . 'wp-admin/includes/upgrade.php';
require_once ABSPATH . 'wp-admin/includes/translation-install.php';

$site_url = $argv[2];
$title = $argv[3];
$admin_user = $argv[4];
$admin_email = $argv[5];
$admin_pass = $argv[6];
$locale = $argv[7] ?? 'en_US';

if (!is_blog_installed()) {
    $install_result = wp_install($title, $admin_user, $admin_email, true, '', $admin_pass, $locale);
    update_option('siteurl', $site_url);
    update_option('home', $site_url);
    update_option('blogname', $title);
    update_option('admin_email', $admin_email);
    update_option('permalink_structure', '/%postname%/');
    echo "WP_SCHEMA_OK";
} else {
    echo "WP_SCHEMA_ALREADY_EXISTS";
}
EOF_SCHEMA

        PHP_BIN=$(find_php_bin)
        if [ -n "$PHP_BIN" ]; then
            echo "[+] Su dung PHP CLI: $PHP_BIN"
            INIT_RES=$($PHP_BIN "$SCHEMA_SCRIPT" "$TARGET_DIR" "$SITE_URL" "$TITLE" "$ADMIN_USER" "$ADMIN_EMAIL" "$ADMIN_PASS" "$LOCALE" 2>&1 || true)
        else
            INIT_RES="Khong tim thay binary PHP CLI tren he thong"
        fi
        rm -f "$SCHEMA_SCRIPT"

        # Nếu PHP CLI gặp lỗi, fallback sang WP-CLI
        if [[ "$INIT_RES" != *"WP_SCHEMA_OK"* ]] && [[ "$INIT_RES" != *"WP_SCHEMA_ALREADY_EXISTS"* ]]; then
            echo "[!] Thong bao khoi tao schema: $INIT_RES"
            if command -v wp &>/dev/null; then
                echo "[+] Fallback khoi tao qua WP-CLI..."
                wp core install \
                    --path="$TARGET_DIR" \
                    --url="$SITE_URL" \
                    --title="$TITLE" \
                    --admin_user="$ADMIN_USER" \
                    --admin_password="$ADMIN_PASS" \
                    --admin_email="$ADMIN_EMAIL" \
                    --locale="$LOCALE" \
                    --skip-plugins \
                    --skip-themes \
                    --allow-root >/dev/null 2>&1 || true
            fi
        else
            echo "[+] Da khoi tao toan bo schema va tai khoan Admin WordPress thanh cong!"
        fi

        # 5. TỰ ĐỘNG TÍCH HỢP CACHE NẾU ĐƯỢC CHỌN
        if [ "$ENABLE_CACHE" = "1" ]; then
            echo "[+] Cai dat Plugin Cache (LiteSpeed Cache)..."
            CACHE_ZIP=$(mktemp /tmp/litespeed_cache_XXXXXX.zip)
            if curl -fsSL --connect-timeout 10 "https://downloads.wordpress.org/plugin/litespeed-cache.zip" -o "$CACHE_ZIP" 2>/dev/null; then
                mkdir -p "$TARGET_DIR/wp-content/plugins"
                unzip -q -o "$CACHE_ZIP" -d "$TARGET_DIR/wp-content/plugins" 2>/dev/null || true
                rm -f "$CACHE_ZIP"
            fi
        fi

        # 6. CÀI ĐẶT BỘ MU-PLUGINS PRESSPANEL OPTIMIZE NẾU CÓ
        mkdir -p "$TARGET_DIR/wp-content/mu-plugins"
        MU_TPL_DIR="/opt/presspanel/templates/mu-plugins"
        [ ! -d "$MU_TPL_DIR" ] && [ -d "/opt/presspanel/templates/mu-plugins" ] && MU_TPL_DIR="/opt/presspanel/templates/mu-plugins"
        if [ -d "$MU_TPL_DIR" ]; then
            cp -f "$MU_TPL_DIR"/*.php "$TARGET_DIR/wp-content/mu-plugins/" 2>/dev/null || true
        fi

        # 7. XÓA HOẶC ĐỔI TÊN CÁC FILE INDEX.HTML CŨ ĐỂ ƯU TIÊN INDEX.PHP WORDPRESS
        if [ -f "$TARGET_DIR/index.html" ]; then
            mv -f "$TARGET_DIR/index.html" "$TARGET_DIR/index.html.bak" 2>/dev/null || true
        fi

        # 8. PHÂN QUYỀN CHUẨN LINUX
        if id "$USERNAME" &>/dev/null; then
            TARGET_GROUP=$(stat -c '%G' "$TARGET_DIR" 2>/dev/null || echo "$USERNAME")
            if [ "$TARGET_GROUP" = "root" ] || [ -z "$TARGET_GROUP" ]; then
                TARGET_GROUP="$USERNAME"
            fi
            chown -R "$USERNAME:$TARGET_GROUP" "$TARGET_DIR" 2>/dev/null || chown -R "$USERNAME:$USERNAME" "$TARGET_DIR" 2>/dev/null || true
            find "$TARGET_DIR" -type d -exec chmod 755 {} + 2>/dev/null || true
            find "$TARGET_DIR" -type f -exec chmod 644 {} + 2>/dev/null || true
            chmod 640 "$TARGET_DIR/wp-config.php" 2>/dev/null || true
        fi

        echo "[+] Cai dat WordPress thanh cong tren $DOMAIN tai $TARGET_DIR!"
        exit 0
        ;;

    download_zip)
        TYPE="${4:-plugin}"
        SLUG="${5:-}"
        ZIP_URL="${6:-}"

        if [ -z "$SLUG" ]; then
            echo "[-] Slug khong duoc de trong"
            exit 1
        fi

        # Xác định URL zip nếu không được truyền
        if [ -z "$ZIP_URL" ]; then
            if [ "$TYPE" = "plugin" ]; then
                ZIP_URL="https://downloads.wordpress.org/plugin/${SLUG}.zip"
            elif [ "$TYPE" = "theme" ]; then
                ZIP_URL="https://downloads.wordpress.org/theme/${SLUG}.zip"
            elif [ "$TYPE" = "core" ]; then
                ZIP_URL="https://wordpress.org/latest.zip"
            fi
        fi

        echo "[+] Dang tai $TYPE [$SLUG] tu: $ZIP_URL..."
        TEMP_ZIP=$(mktemp /tmp/presspanel_dl_XXXXXX.zip)
        curl -fsSL --connect-timeout 15 --max-time 180 "$ZIP_URL" -o "$TEMP_ZIP" || {
            echo "[-] Khong the tai file ZIP tu URL: $ZIP_URL"
            rm -f "$TEMP_ZIP"
            exit 1
        }

        # Kiem tra tinh toan ven cua file ZIP
        unzip -tq "$TEMP_ZIP" >/dev/null 2>&1 || {
            echo "[-] File ZIP tai ve bi loi hoac khong dung dinh dang"
            rm -f "$TEMP_ZIP"
            exit 1
        }

        if [ "$TYPE" = "plugin" ]; then
            DEST_DIR="$TARGET_DIR/wp-content/plugins"
            mkdir -p "$DEST_DIR"
            # Xoa thu muc cu de lam sach source sach 100%, diet bo backdoor cu
            if [ -d "$DEST_DIR/$SLUG" ]; then
                echo "[+] Xoa thu muc cu $DEST_DIR/$SLUG de lam sach ma nguon..."
                rm -rf "$DEST_DIR/$SLUG"
            fi
            echo "[+] Giai nen ZIP de vao $DEST_DIR..."
            unzip -q -o "$TEMP_ZIP" -d "$DEST_DIR"
            if id "$USERNAME" &>/dev/null; then
                chown -R "$USERNAME:$USERNAME" "$DEST_DIR/$SLUG" 2>/dev/null || true
                find "$DEST_DIR/$SLUG" -type d -exec chmod 755 {} + 2>/dev/null || true
                find "$DEST_DIR/$SLUG" -type f -exec chmod 644 {} + 2>/dev/null || true
            fi
            echo "[+] Lam sach va cai dat Plugin [$SLUG] thanh cong!"

        elif [ "$TYPE" = "theme" ]; then
            DEST_DIR="$TARGET_DIR/wp-content/themes"
            mkdir -p "$DEST_DIR"
            if [ -d "$DEST_DIR/$SLUG" ]; then
                echo "[+] Xoa thu muc theme cu $DEST_DIR/$SLUG de lam sach..."
                rm -rf "$DEST_DIR/$SLUG"
            fi
            echo "[+] Giai nen ZIP de vao $DEST_DIR..."
            unzip -q -o "$TEMP_ZIP" -d "$DEST_DIR"
            if id "$USERNAME" &>/dev/null; then
                chown -R "$USERNAME:$USERNAME" "$DEST_DIR/$SLUG" 2>/dev/null || true
                find "$DEST_DIR/$SLUG" -type d -exec chmod 755 {} + 2>/dev/null || true
                find "$DEST_DIR/$SLUG" -type f -exec chmod 644 {} + 2>/dev/null || true
            fi
            echo "[+] Lam sach va cai dat Theme [$SLUG] thanh cong!"

        elif [ "$TYPE" = "core" ]; then
            TEMP_CORE=$(mktemp -d /tmp/presspanel_core_extract_XXXXXX)
            mkdir -p "$TEMP_CORE"
            unzip -q -o "$TEMP_ZIP" -d "$TEMP_CORE"
            echo "[+] Chep de ma nguon Core WordPress sach (bao ve wp-config.php va wp-content)..."
            cp -rf "$TEMP_CORE"/wordpress/wp-admin "$TARGET_DIR/"
            cp -rf "$TEMP_CORE"/wordpress/wp-includes "$TARGET_DIR/"
            cp -f "$TEMP_CORE"/wordpress/*.php "$TARGET_DIR/" 2>/dev/null || true
            rm -rf "$TEMP_CORE"

            if id "$USERNAME" &>/dev/null; then
                chown -R "$USERNAME:$USERNAME" "$TARGET_DIR/wp-admin" "$TARGET_DIR/wp-includes" 2>/dev/null || true
                find "$TARGET_DIR/wp-admin" "$TARGET_DIR/wp-includes" -type d -exec chmod 755 {} + 2>/dev/null || true
                find "$TARGET_DIR/wp-admin" "$TARGET_DIR/wp-includes" -type f -exec chmod 644 {} + 2>/dev/null || true
            fi
            echo "[+] Lam sach WordPress Core thanh cong!"
        fi

        rm -f "$TEMP_ZIP"
        exit 0
        ;;

    delete_item)
        TYPE="${4:-plugin}"
        SLUG="${5:-}"
        if [ -z "$SLUG" ]; then
            echo "[-] Slug khong hop le"
            exit 1
        fi
        TARGET_ITEM="$TARGET_DIR/wp-content/${TYPE}s/$SLUG"
        if [ -d "$TARGET_ITEM" ]; then
            rm -rf "$TARGET_ITEM"
            echo "[+] Da xoa $TYPE [$SLUG] thanh cong"
        else
            echo "[-] Khong tim thay $TYPE de xoa: $TARGET_ITEM"
        fi
        exit 0
        ;;

    lock)
        echo "[+] Kich hoat WordPress Lockdown (chattr +i) tai $TARGET_DIR..."
        if [ -f "$TARGET_DIR/wp-config.php" ]; then
            chmod 0444 "$TARGET_DIR/wp-config.php" 2>/dev/null || true
            chattr +i "$TARGET_DIR/wp-config.php" 2>/dev/null || true
        fi
        if [ -d "$TARGET_DIR/wp-admin" ]; then
            chattr -R +i "$TARGET_DIR/wp-admin" 2>/dev/null || true
        fi
        if [ -d "$TARGET_DIR/wp-includes" ]; then
            chattr -R +i "$TARGET_DIR/wp-includes" 2>/dev/null || true
        fi
        if [ -d "$TARGET_DIR/wp-content/plugins" ]; then
            chattr -R +i "$TARGET_DIR/wp-content/plugins" 2>/dev/null || true
        fi
        if [ -d "$TARGET_DIR/wp-content/themes" ]; then
            chattr -R +i "$TARGET_DIR/wp-content/themes" 2>/dev/null || true
        fi
        echo "[+] Da khoa WordPress Lockdown thanh cong!"
        exit 0
        ;;

    unlock)
        echo "[+] Mo khoa WordPress Lockdown tai $TARGET_DIR..."
        if [ -f "$TARGET_DIR/wp-config.php" ]; then
            chattr -i "$TARGET_DIR/wp-config.php" 2>/dev/null || true
            chmod 0640 "$TARGET_DIR/wp-config.php" 2>/dev/null || true
        fi
        if [ -d "$TARGET_DIR/wp-admin" ]; then
            chattr -R -i "$TARGET_DIR/wp-admin" 2>/dev/null || true
            chmod -R 755 "$TARGET_DIR/wp-admin" 2>/dev/null || true
        fi
        if [ -d "$TARGET_DIR/wp-includes" ]; then
            chattr -R -i "$TARGET_DIR/wp-includes" 2>/dev/null || true
            chmod -R 755 "$TARGET_DIR/wp-includes" 2>/dev/null || true
        fi
        if [ -d "$TARGET_DIR/wp-content/plugins" ]; then
            chattr -R -i "$TARGET_DIR/wp-content/plugins" 2>/dev/null || true
            chmod -R 755 "$TARGET_DIR/wp-content/plugins" 2>/dev/null || true
        fi
        if [ -d "$TARGET_DIR/wp-content/themes" ]; then
            chattr -R -i "$TARGET_DIR/wp-content/themes" 2>/dev/null || true
            chmod -R 755 "$TARGET_DIR/wp-content/themes" 2>/dev/null || true
        fi
        echo "[+] Da mo khoa WordPress Lockdown thanh cong!"
        exit 0
        ;;

    fixperms)
        echo "[+] Chuan hoa quyen tep tin WordPress tai $TARGET_DIR..."
        if id "$USERNAME" &>/dev/null; then
            TARGET_GROUP=$(stat -c '%G' "$TARGET_DIR" 2>/dev/null || echo "$USERNAME")
            if [ "$TARGET_GROUP" = "root" ] || [ -z "$TARGET_GROUP" ]; then
                TARGET_GROUP="$USERNAME"
            fi
            chown -R "$USERNAME:$TARGET_GROUP" "$TARGET_DIR" 2>/dev/null || chown -R "$USERNAME:$USERNAME" "$TARGET_DIR" 2>/dev/null || true
            find "$TARGET_DIR" -type d -exec chmod 755 {} + 2>/dev/null || true
            find "$TARGET_DIR" -type f -exec chmod 644 {} + 2>/dev/null || true
            if [ -f "$TARGET_DIR/wp-config.php" ]; then
                chmod 640 "$TARGET_DIR/wp-config.php" 2>/dev/null || true
            fi
        fi
        echo "[+] Da phan quyen chuan thanh cong!"
        exit 0
        ;;

    sso_create)
        TARGET_USER_ID="${4:-0}"
        TOKEN="${5:-}"
        ADMIN_USER="${6:-admin}"
        SUBFOLDER="${7:-}"
        SUBFOLDER="${SUBFOLDER#/}"
        SUBFOLDER="${SUBFOLDER%/}"
        if [ -n "$SUBFOLDER" ] && [ -d "$TARGET_DIR/$SUBFOLDER" ]; then
            TARGET_DIR="$TARGET_DIR/$SUBFOLDER"
        fi
        NOW_TS=$(date +%s)

        if [ -z "$TOKEN" ]; then
            echo "[-] Token khong hop le"
            exit 1
        fi

        MU_DIR="$TARGET_DIR/wp-content/mu-plugins"
        mkdir -p "$MU_DIR"
        # Dọn dẹp các file/symlink SSO cũ quá hạn (> 2 phút) trước khi tạo mới
        find "$MU_DIR" -maxdepth 1 \( -name "presspanel_sso_*.php" -o -name "wpc_sso_*.php" \) -mmin +2 -delete 2>/dev/null || true
        SSO_FILE="$MU_DIR/presspanel_sso_${TOKEN}.php"

        cat <<EOF > "$SSO_FILE"
<?php
/**
 * PressPanel Magic Login Single-Use MU-Plugin
 * Tu dong huy sach khoi he thong ngay sau khi dang nhap hoac het han (60s)
 */
if ((isset(\$_GET['presspanel_sso_token']) && \$_GET['presspanel_sso_token'] === '$TOKEN') ||
    (isset(\$_GET['wpc_sso_token']) && \$_GET['wpc_sso_token'] === '$TOKEN')) {
    if (time() - $NOW_TS > 60) {
        @unlink(__FILE__);
        @unlink(__DIR__ . '/wpc_sso_$TOKEN.php');
        wp_die('Lien ket Magic Login da het han (60 giay). Vui long tao lai tu PressPanel.');
    }
    add_action('init', function() {
        @unlink(__FILE__);
        @unlink(__DIR__ . '/wpc_sso_$TOKEN.php');
        \$target_id = intval($TARGET_USER_ID);
        \$user = null;
        if (\$target_id > 0) {
            \$user = get_user_by('id', \$target_id);
        }
        if (!\$user) {
            \$user = get_user_by('login', '$ADMIN_USER');
        }
        if (!\$user) {
            \$admins = get_users(['role' => 'administrator', 'number' => 1]);
            \$user = !empty(\$admins) ? \$admins[0] : null;
        }
        if (\$user) {
            wp_clear_auth_cookie();
            wp_set_current_user(\$user->ID);
            wp_set_auth_cookie(\$user->ID, true);
            wp_safe_redirect(admin_url());
            exit;
        }
        wp_die('Khong tim thay tai khoan WordPress phu hop de dang nhap SSO.');
    });
}
EOF

        if id "$USERNAME" &>/dev/null; then
            chown "$USERNAME:$USERNAME" "$MU_DIR" "$SSO_FILE" 2>/dev/null || true
        fi
        chmod 644 "$SSO_FILE" 2>/dev/null || true
        echo "[+] Da tao SSO MU-Plugin thanh cong: presspanel_sso_${TOKEN}.php"
        exit 0
        ;;

    presspanel_optimize|wpc_optimize)
        FILE_NAME="${4:-}"
        ENABLE="${5:-1}"
        MU_DIR="$TARGET_DIR/wp-content/mu-plugins"
        SRC_FILE="/opt/presspanel/templates/mu-plugins/$FILE_NAME"
        [ ! -f "$SRC_FILE" ] && SRC_FILE="/opt/presspanel/templates/mu-plugins/$FILE_NAME"

        if [ -z "$FILE_NAME" ]; then
            echo "[-] File name khong hop le"
            exit 1
        fi

        if [ "$ENABLE" = "1" ]; then
            mkdir -p "$MU_DIR"
            if [ -f "$SRC_FILE" ]; then
                cp -f "$SRC_FILE" "$MU_DIR/$FILE_NAME"
                if id "$USERNAME" &>/dev/null; then
                    chown "$USERNAME:$USERNAME" "$MU_DIR/$FILE_NAME" 2>/dev/null || true
                    chmod 644 "$MU_DIR/$FILE_NAME" 2>/dev/null || true
                fi
                echo "[+] Da kich hoat PressPanel Optimize: $FILE_NAME"
            else
                echo "[-] Khong tim thay file mau: $SRC_FILE"
                exit 1
            fi
        else
            rm -f "$MU_DIR/$FILE_NAME"
            echo "[+] Da go bo PressPanel Optimize: $FILE_NAME"
        fi
        exit 0
        ;;

    config_define)
        CONSTANT="${4:-}"
        VALUE="${5:-}"
        ENABLE="${6:-1}"
        FILE="$TARGET_DIR/wp-config.php"

        if [ ! -f "$FILE" ]; then
            echo "[-] Khong tim thay wp-config.php"
            exit 1
        fi

        # Tam mo khoa neu dang lockdown
        chattr -i "$FILE" 2>/dev/null || true
        chmod 640 "$FILE" 2>/dev/null || true

        # Xoa constant cu neu co
        sed -i -E "/define\(\s*['\"]$CONSTANT['\"]/d" "$FILE"

        if [ "$ENABLE" = "1" ]; then
            # Chen constant moi truoc dong stop editing
            if grep -q "stop editing" "$FILE"; then
                sed -i "/stop editing/i define( '$CONSTANT', $VALUE );" "$FILE"
            elif grep -q "wp-settings.php" "$FILE"; then
                sed -i "/wp-settings.php/i define( '$CONSTANT', $VALUE );" "$FILE"
            else
                echo "define( '$CONSTANT', $VALUE );" >> "$FILE"
            fi
            echo "[+] Da cap nhat define('$CONSTANT', $VALUE) trong wp-config.php"
        else
            echo "[+] Da loai bo define('$CONSTANT') khoi wp-config.php"
        fi
        exit 0
        ;;

    db_cleanup)
        DB_NAME=$(get_wp_config_val "DB_NAME")
        DB_USER=$(get_wp_config_val "DB_USER")
        DB_PASS=$(get_wp_config_val "DB_PASSWORD")
        DB_HOST=$(get_wp_config_val "DB_HOST")
        [ -z "$DB_HOST" ] && DB_HOST="localhost"
        PREFIX=$(get_wp_prefix)

        if [ -z "$DB_NAME" ]; then
            echo "[-] Khong the doc thong tin database tu wp-config.php"
            exit 1
        fi

        echo "[+] Don dep co so du lieu: $DB_NAME (Prefix: $PREFIX)..."
        SQL="
        DELETE FROM \`${PREFIX}posts\` WHERE post_type = 'revision';
        DELETE FROM \`${PREFIX}posts\` WHERE post_status = 'auto-draft';
        DELETE FROM \`${PREFIX}comments\` WHERE comment_approved = 'spam' OR comment_approved = 'trash';
        DELETE FROM \`${PREFIX}commentmeta\` WHERE comment_id NOT IN (SELECT comment_ID FROM \`${PREFIX}comments\`);
        DELETE FROM \`${PREFIX}postmeta\` WHERE post_id NOT IN (SELECT ID FROM \`${PREFIX}posts\`);
        DELETE FROM \`${PREFIX}options\` WHERE option_name LIKE '_transient_%';
        "
        MYSQL_PWD="$DB_PASS" mysql -h "$DB_HOST" -u "$DB_USER" "$DB_NAME" -e "$SQL" 2>/dev/null || true
        echo "[+] Da don dep toi uu database thanh cong!"
        exit 0
        ;;

    clone)
        DEST_DOMAIN="${4:-}"
        if [ -z "$DEST_DOMAIN" ]; then
            echo "[-] Ten mien dich khong hop le"
            exit 1
        fi
        DEST_DIR="/home/$USERNAME/domains/$DEST_DOMAIN/public_html"
        mkdir -p "$DEST_DIR"

        echo "[+] Sao chep ma nguon tu $DOMAIN sang $DEST_DOMAIN..."
        rsync -av --exclude 'wp-content/cache' --exclude '*.zip' --exclude '*.tar.gz' --exclude '*.log' "$TARGET_DIR/" "$DEST_DIR/"

        # Tao DB moi va dump sang DB moi
        SRC_DB=$(get_wp_config_val "DB_NAME")
        SAFE_USER_PREFIX=$(echo "$USERNAME" | tr -dc 'a-zA-Z0-9' | cut -c 1-8)
        RAND_SUFFIX=$(head -c 4 /dev/urandom | od -An -tx1 | tr -d ' \n' | cut -c 1-4)
        DEST_DB="wp_${SAFE_USER_PREFIX}_${RAND_SUFFIX}"
        DEST_USER="usr_${SAFE_USER_PREFIX}_${RAND_SUFFIX}"
        DEST_PASS=$(head -c 16 /dev/urandom | base64 | tr -dc 'a-zA-Z0-9' | head -c 16)

        run_mysql -e "CREATE DATABASE IF NOT EXISTS \`$DEST_DB\` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_520_ci;" 2>/dev/null || true
        run_mysql -e "CREATE USER IF NOT EXISTS '$DEST_USER'@'localhost' IDENTIFIED BY '$DEST_PASS'; ALTER USER '$DEST_USER'@'localhost' IDENTIFIED BY '$DEST_PASS'; CREATE USER IF NOT EXISTS '$DEST_USER'@'127.0.0.1' IDENTIFIED BY '$DEST_PASS'; ALTER USER '$DEST_USER'@'127.0.0.1' IDENTIFIED BY '$DEST_PASS';" 2>/dev/null || true
        run_mysql -e "GRANT ALL PRIVILEGES ON \`$DEST_DB\`.* TO '$DEST_USER'@'localhost'; GRANT ALL PRIVILEGES ON \`$DEST_DB\`.* TO '$DEST_USER'@'127.0.0.1'; FLUSH PRIVILEGES;" 2>/dev/null || true

        if [ -n "$SRC_DB" ]; then
            run_mysqldump "$SRC_DB" 2>/dev/null | run_mysql "$DEST_DB" 2>/dev/null || true
        fi

        # Cap nhat wp-config.php o dest
        sed -i -E "s/define\(\s*['\"]DB_NAME['\"]\s*,\s*['\"][^'\"]*['\"]\s*\)/define( 'DB_NAME', '$DEST_DB' )/" "$DEST_DIR/wp-config.php"
        sed -i -E "s/define\(\s*['\"]DB_USER['\"]\s*,\s*['\"][^'\"]*['\"]\s*\)/define( 'DB_USER', '$DEST_USER' )/" "$DEST_DIR/wp-config.php"
        sed -i -E "s/define\(\s*['\"]DB_PASSWORD['\"]\s*,\s*['\"][^'\"]*['\"]\s*\)/define( 'DB_PASSWORD', '$DEST_PASS' )/" "$DEST_DIR/wp-config.php"

        # WP-CLI search-replace voi co --skip-plugins --skip-themes
        if command -v wp &>/dev/null; then
            wp search-replace "http://$DOMAIN" "http://$DEST_DOMAIN" --path="$DEST_DIR" --skip-plugins --skip-themes --allow-root >/dev/null 2>&1 || true
            wp search-replace "https://$DOMAIN" "https://$DEST_DOMAIN" --path="$DEST_DIR" --skip-plugins --skip-themes --allow-root >/dev/null 2>&1 || true
        fi

        if id "$USERNAME" &>/dev/null; then
            chown -R "$USERNAME:$USERNAME" "$DEST_DIR" 2>/dev/null || true
            find "$DEST_DIR" -type d -exec chmod 755 {} + 2>/dev/null || true
            find "$DEST_DIR" -type f -exec chmod 644 {} + 2>/dev/null || true
            chmod 640 "$DEST_DIR/wp-config.php" 2>/dev/null || true
        fi

        echo "[+] Clone website thanh cong: $DEST_DOMAIN!"
        exit 0
        ;;

    *)
        echo "[-] Lenh khong hop le: $ACTION"
        exit 1
        ;;
esac
