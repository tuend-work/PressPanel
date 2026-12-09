import sys
import os

# Tự động thêm thư mục gốc dự án vào sys.path để chạy trực tiếp không bị ModuleNotFoundError
BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import asyncio
import aiosqlite
from app.core.config import settings
from app.core.security import get_password_hash

SCHEMA_SQL = """
-- 1. Bảng Gói Tài Nguyên (Đã bổ sung disk_mb cho Disk Quota)
CREATE TABLE IF NOT EXISTS packages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id INTEGER NOT NULL DEFAULT 0,
    name TEXT NOT NULL,
    package_type TEXT NOT NULL CHECK(package_type IN ('reseller', 'user')),
    cpu_pct INTEGER NOT NULL,
    mem_mb INTEGER NOT NULL,
    disk_mb INTEGER NOT NULL DEFAULT 5120,
    io_weight INTEGER NOT NULL DEFAULT 100,
    pids_max INTEGER NOT NULL DEFAULT 100,
    max_domains INTEGER NOT NULL DEFAULT 10,
    max_databases INTEGER NOT NULL DEFAULT 10,
    max_sub_users INTEGER DEFAULT 0,
    max_users INTEGER DEFAULT 0,
    allow_overselling INTEGER NOT NULL DEFAULT 1,
    allow_ssh INTEGER NOT NULL DEFAULT 1,
    plan_type TEXT NOT NULL DEFAULT 'user',
    max_php_sites INTEGER NOT NULL DEFAULT 10,
    max_wp_sites INTEGER NOT NULL DEFAULT 5,
    max_nodejs_sites INTEGER NOT NULL DEFAULT 2,
    max_python_sites INTEGER NOT NULL DEFAULT 2,
    max_go_sites INTEGER NOT NULL DEFAULT 2,
    max_inodes INTEGER NOT NULL DEFAULT 250000,
    max_mysql_dbs INTEGER NOT NULL DEFAULT 10,
    max_mongo_dbs INTEGER NOT NULL DEFAULT 2,
    bandwidth_mb INTEGER NOT NULL DEFAULT 0,
    max_ftp_accounts INTEGER NOT NULL DEFAULT 5,
    rate_limit TEXT NOT NULL DEFAULT '0',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- 2. Bảng Người Dùng (3 Cấp Phân Quyền RBAC: admin -> user -> application)
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_id INTEGER DEFAULT NULL,
    reseller_id INTEGER DEFAULT NULL,
    linux_user TEXT DEFAULT NULL,
    slice_name TEXT DEFAULT NULL,
    direct_login_enabled INTEGER NOT NULL DEFAULT 1,
    allow_ssh INTEGER DEFAULT NULL,
    allow_overselling INTEGER DEFAULT NULL,
    max_users INTEGER DEFAULT NULL,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    full_name TEXT DEFAULT '',
    phone TEXT DEFAULT '',
    email TEXT UNIQUE NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('admin', 'reseller', 'user', 'application')),
    system_uid INTEGER UNIQUE,
    package_id INTEGER NOT NULL,
    cpu_pct INTEGER NOT NULL,
    mem_mb INTEGER NOT NULL,
    disk_mb INTEGER NOT NULL DEFAULT 5120,
    io_weight INTEGER NOT NULL,
    pids_max INTEGER NOT NULL,
    rate_limit TEXT NOT NULL DEFAULT '0',
    token_version INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'suspended')),
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (package_id) REFERENCES packages(id),
    FOREIGN KEY (parent_id) REFERENCES users(id) ON DELETE CASCADE
);

-- 3. Bảng Quản Lý Website / Tên Miền
CREATE TABLE IF NOT EXISTS domains (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    reseller_id INTEGER DEFAULT NULL,
    app_user_id INTEGER DEFAULT NULL,
    linux_user TEXT DEFAULT NULL,
    domain_name TEXT UNIQUE NOT NULL,
    document_root TEXT NOT NULL,
    webserver TEXT NOT NULL CHECK(webserver IN ('ols', 'nginx')),
    php_version TEXT NOT NULL,
    ssl_enabled INTEGER DEFAULT 0,
    ssl_expires_at DATETIME,
    allow_ssh INTEGER NOT NULL DEFAULT 1,
    is_system INTEGER NOT NULL DEFAULT 0,
    rate_limit TEXT NOT NULL DEFAULT '0',
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'suspended')),
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);

-- 4. Bảng Quản Lý WordPress Instances (WP Toolkit)
CREATE TABLE IF NOT EXISTS wp_instances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    domain_id INTEGER NOT NULL,
    site_title TEXT NOT NULL,
    admin_user TEXT NOT NULL,
    admin_email TEXT NOT NULL,
    wp_version TEXT NOT NULL,
    db_name TEXT NOT NULL,
    db_user TEXT NOT NULL,
    auto_update_core INTEGER DEFAULT 1,
    auto_update_plugins INTEGER DEFAULT 0,
    is_staging INTEGER DEFAULT 0,
    staging_source_id INTEGER DEFAULT NULL,
    security_score INTEGER DEFAULT 0,
    last_backup_at DATETIME,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (domain_id) REFERENCES domains(id) ON DELETE CASCADE
);

-- 5. Bảng Cơ Sở Dữ Liệu MariaDB
CREATE TABLE IF NOT EXISTS databases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    db_name TEXT UNIQUE NOT NULL,
    db_user TEXT NOT NULL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);

-- 6. Bảng Quản Lý Ứng Dụng Đã Cài (PressPanel App Store)
CREATE TABLE IF NOT EXISTS installed_apps (
    app_name TEXT NOT NULL,
    version TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('installing', 'active', 'failed', 'removing')),
    installed_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (app_name, version)
);

-- 7. Bảng Hàng Đợi Tác Vụ Bất Đồng Bộ (Task Queue & Log Streaming)
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending', 'running', 'completed', 'failed')),
    log_file TEXT NOT NULL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    completed_at DATETIME
);

-- 8. Bảng API Keys
CREATE TABLE IF NOT EXISTS api_keys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    key_name TEXT NOT NULL,
    key_hash TEXT NOT NULL,
    scopes TEXT NOT NULL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);

-- 9. Bảng Quản Lý Cronjob của User (Thực thi trong Cage)
CREATE TABLE IF NOT EXISTS cron_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    schedule TEXT NOT NULL,
    command TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'disabled')),
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);

-- 10. Bảng Chi Tiết Chứng Chỉ SSL
CREATE TABLE IF NOT EXISTS ssl_certificates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    domain_id INTEGER NOT NULL,
    provider TEXT NOT NULL CHECK(provider IN ('letsencrypt', 'custom', 'self_signed')),
    cert_path TEXT NOT NULL,
    key_path TEXT NOT NULL,
    auto_renew INTEGER DEFAULT 1,
    expires_at DATETIME,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (domain_id) REFERENCES domains(id) ON DELETE CASCADE
);

-- 11. Bảng Quản Lý Bản Sao Lưu Toàn Diện (Backups)
CREATE TABLE IF NOT EXISTS backups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    domain_id INTEGER DEFAULT NULL,
    backup_type TEXT NOT NULL CHECK(backup_type IN ('full', 'files', 'db', 'panel')),
    storage_type TEXT NOT NULL DEFAULT 'local' CHECK(storage_type IN ('local', 's3', 'sftp', 'ftp')),
    file_path TEXT NOT NULL,
    file_size_bytes INTEGER DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'success' CHECK(status IN ('success', 'running', 'failed')),
    destination_id INTEGER DEFAULT NULL,
    error_msg TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);

-- 11.1. Bảng Điểm Lưu Trữ Đám Mây Từ Xa (Remote Backup Destinations: S3, Cloudflare R2, SFTP)
CREATE TABLE IF NOT EXISTS backup_destinations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    storage_type TEXT NOT NULL CHECK(storage_type IN ('s3', 'sftp', 'local')),
    endpoint TEXT,              -- S3 Custom Endpoint (VD: https://s3.wasabisys.com hoặc Cloudflare R2)
    bucket TEXT,                -- S3 Bucket Name
    access_key TEXT,            -- S3 Access Key ID
    secret_key TEXT,            -- S3 Secret Access Key
    region TEXT DEFAULT 'us-east-1',
    sftp_host TEXT,             -- SFTP Host / IP
    sftp_port INTEGER DEFAULT 22,
    sftp_user TEXT,             -- SFTP Username
    sftp_pass TEXT,             -- SFTP Password hoặc Private Key
    sftp_path TEXT DEFAULT '/backups',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- 11.2. Bảng Lập Lịch Sao Lưu Tự Động Định Kỳ (Backup Schedules)
CREATE TABLE IF NOT EXISTS backup_schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    target_type TEXT NOT NULL CHECK(target_type IN ('all', 'website', 'db', 'panel')),
    target_id INTEGER DEFAULT 0,
    destination_id INTEGER DEFAULT 0, -- 0 là Local, >0 là Remote Destination
    frequency TEXT NOT NULL CHECK(frequency IN ('daily', 'weekly', 'monthly')),
    time_hour INTEGER DEFAULT 2,     -- Giờ chạy (0-23, mặc định 2h sáng)
    time_min INTEGER DEFAULT 0,
    retention_count INTEGER DEFAULT 7, -- Số bản sao lưu giữ lại
    enabled INTEGER NOT NULL DEFAULT 1,
    last_run DATETIME,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- 12. Bảng Luật Tường Lửa & Chặn IP (Firewall Rules)
CREATE TABLE IF NOT EXISTS firewall_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    port INTEGER,
    protocol TEXT NOT NULL DEFAULT 'tcp' CHECK(protocol IN ('tcp', 'udp')),
    action TEXT NOT NULL CHECK(action IN ('allow', 'deny')),
    ip_source TEXT DEFAULT '0.0.0.0/0',
    comment TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- 13. Bảng Cấu Hình Hệ Thống Toàn Cục (System Settings)
CREATE TABLE IF NOT EXISTS system_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- 14. Bảng Ghi Nhận Lịch Sử Tài Nguyên Chi Tiết Từng Phút (Resource Metrics History)
CREATE TABLE IF NOT EXISTS resource_metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_type TEXT NOT NULL,  -- 'server', 'user', 'domain'
    target_id INTEGER NOT NULL DEFAULT 0,  -- 0 cho server, user_id hoặc domain_id
    cpu_pct REAL NOT NULL DEFAULT 0.0,
    mem_mb INTEGER NOT NULL DEFAULT 0,
    disk_mb INTEGER NOT NULL DEFAULT 0,
    bw_in_kb REAL NOT NULL DEFAULT 0.0,
    bw_out_kb REAL NOT NULL DEFAULT 0.0,
    pps_in INTEGER NOT NULL DEFAULT 0,
    pps_out INTEGER NOT NULL DEFAULT 0,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_metrics_target_created ON resource_metrics(target_type, target_id, created_at);
CREATE INDEX IF NOT EXISTS idx_metrics_created_at ON resource_metrics(created_at);

-- 15. Bảng Nhật Ký PressPanel MySQL Resource Controller
CREATE TABLE IF NOT EXISTS mysql_controller_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,  -- 'snipe', 'shield_on', 'shield_off', 'limit_update'
    db_user TEXT NOT NULL,
    details TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_mysql_controller_logs_created ON mysql_controller_logs(created_at);

-- 15. Bảng Danh Sách Nguồn IP Blocklists Nạp Tầng Nhân qua ipset
CREATE TABLE IF NOT EXISTS firewall_blocklists (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    url TEXT NOT NULL UNIQUE,
    enabled INTEGER NOT NULL DEFAULT 1,
    ip_count INTEGER NOT NULL DEFAULT 0,
    last_sync DATETIME,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
"""

async def init_database():
    import os
    os.makedirs(os.path.dirname(settings.DB_PATH), exist_ok=True)
    async with aiosqlite.connect(settings.DB_PATH) as db:
        await db.execute("PRAGMA journal_mode = WAL;")
        await db.executescript(SCHEMA_SQL)

        # Seed các nguồn IP Blocklists mặc định nếu bảng trống
        try:
            cursor = await db.execute("SELECT COUNT(*) FROM firewall_blocklists")
            bl_count = await cursor.fetchone()
            if bl_count and bl_count[0] == 0:
                default_bls = [
                    ("FireHOL Level 1 (Tấn công mạng & Botnet)", "https://raw.githubusercontent.com/firehol/blocklist-ipsets/master/firehol_level1.netset"),
                    ("Blocklist.de (Kẻ tấn công SSH Brute-force)", "https://lists.blocklist.de/lists/ssh.txt"),
                    ("Spamhaus DROP (Danh sách mạng nguy hiểm cấp quốc tế)", "https://www.spamhaus.org/drop/drop.txt"),
                ]
                for name, url in default_bls:
                    await db.execute("INSERT OR IGNORE INTO firewall_blocklists (name, url, enabled) VALUES (?, ?, 1)", (name, url))
        except Exception:
            pass

        # Seed system_settings mặc định cho tính năng lưu trữ lịch sử metrics
        try:
            await db.execute("INSERT OR IGNORE INTO system_settings (key, value) VALUES ('metrics_history_enabled', 'true')")
            await db.execute("INSERT OR IGNORE INTO system_settings (key, value) VALUES ('metrics_retention_days', '7')")
            await db.execute("INSERT OR IGNORE INTO system_settings (key, value) VALUES ('mysql_controller_enabled', 'true')")
            await db.execute("INSERT OR IGNORE INTO system_settings (key, value) VALUES ('mysql_controller_auto_snipe', 'true')")
            await db.execute("INSERT OR IGNORE INTO system_settings (key, value) VALUES ('mysql_controller_circuit_breaker', 'true')")
            await db.execute("INSERT OR IGNORE INTO system_settings (key, value) VALUES ('cage_runtime_mode', 'strict')")
            await db.commit()
        except Exception:
            pass
        
        # Migration: Bổ sung các cột giới hạn cho MySQL Resource Controller
        mysql_lim_cols = [
            ("mysql_max_queries_per_hour", "INTEGER NOT NULL DEFAULT 0"),
            ("mysql_max_updates_per_hour", "INTEGER NOT NULL DEFAULT 0"),
            ("mysql_max_connections_per_hour", "INTEGER NOT NULL DEFAULT 0"),
            ("mysql_max_user_connections", "INTEGER NOT NULL DEFAULT 25"),
            ("mysql_max_statement_time", "INTEGER NOT NULL DEFAULT 15"),
        ]
        for col_name, col_type in mysql_lim_cols:
            try:
                await db.execute(f"ALTER TABLE packages ADD COLUMN {col_name} {col_type}")
            except Exception:
                pass
            try:
                await db.execute(f"ALTER TABLE users ADD COLUMN {col_name} {col_type}")
            except Exception:
                pass

        # Migration: Bổ sung các cột giới hạn I/O (MB/s, IOPS) và Inodes cho packages, users, domains
        io_inode_cols = [
            ("io_mbps", "INTEGER NOT NULL DEFAULT 50"),
            ("iops_limit", "INTEGER NOT NULL DEFAULT 2000"),
            ("inode_limit", "INTEGER NOT NULL DEFAULT 250000"),
        ]
        for col_name, col_type in io_inode_cols:
            for tbl in ("packages", "users"):
                try:
                    await db.execute(f"ALTER TABLE {tbl} ADD COLUMN {col_name} {col_type}")
                except Exception:
                    pass
            try:
                await db.execute(f"ALTER TABLE domains ADD COLUMN {col_name} INTEGER DEFAULT NULL")
            except Exception:
                pass
        
        # Migration: Bổ sung các cột mới cho bảng backups (status, destination_id, error_msg)
        for b_col, b_type in [("status", "TEXT NOT NULL DEFAULT 'success'"), ("destination_id", "INTEGER DEFAULT NULL"), ("error_msg", "TEXT")]:
            try:
                await db.execute(f"ALTER TABLE backups ADD COLUMN {b_col} {b_type}")
            except Exception:
                pass
        
        # Migration: Tự động bổ sung cột allow_ssh, plan_type cho packages và domains nếu đã tạo từ trước
        try:
            await db.execute("ALTER TABLE packages ADD COLUMN allow_ssh INTEGER NOT NULL DEFAULT 1")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE packages ADD COLUMN plan_type TEXT NOT NULL DEFAULT 'user'")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE packages ADD COLUMN max_php_sites INTEGER NOT NULL DEFAULT 10")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE packages ADD COLUMN max_wp_sites INTEGER NOT NULL DEFAULT 5")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE packages ADD COLUMN max_nodejs_sites INTEGER NOT NULL DEFAULT 2")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE packages ADD COLUMN max_python_sites INTEGER NOT NULL DEFAULT 2")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE packages ADD COLUMN max_go_sites INTEGER NOT NULL DEFAULT 2")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE packages ADD COLUMN max_inodes INTEGER NOT NULL DEFAULT 250000")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE packages ADD COLUMN max_mysql_dbs INTEGER NOT NULL DEFAULT 10")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE packages ADD COLUMN max_mongo_dbs INTEGER NOT NULL DEFAULT 2")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE packages ADD COLUMN bandwidth_mb INTEGER NOT NULL DEFAULT 0")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE packages ADD COLUMN max_ftp_accounts INTEGER NOT NULL DEFAULT 5")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE domains ADD COLUMN allow_ssh INTEGER NOT NULL DEFAULT 1")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE domains ADD COLUMN package_id INTEGER DEFAULT NULL")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE domains ADD COLUMN status TEXT DEFAULT 'active'")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE domains ADD COLUMN php_extensions TEXT DEFAULT NULL")
        except Exception:
            pass
        try:
            # Website Plan: Mỗi gói là 1 web duy nhất
            await db.execute("UPDATE packages SET max_domains = 1 WHERE plan_type = 'website'")
        except Exception:
            pass
        # 4-Tier Hierarchy Migration (admin -> reseller -> user -> application)
        await migrate_4tier_hierarchy(db)
        try:
            await db.execute("ALTER TABLE users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 1")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE users ADD COLUMN full_name TEXT DEFAULT ''")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE users ADD COLUMN phone TEXT DEFAULT ''")
        except Exception:
            pass
        try:
            await db.execute("UPDATE users SET full_name = 'Administrator' WHERE username = 'admin' AND (full_name IS NULL OR full_name = '' OR full_name = 'Nguyễn Đức Tuệ')")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE databases ADD COLUMN db_type TEXT DEFAULT 'mysql'")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE databases ADD COLUMN domain_id INTEGER DEFAULT NULL")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE databases ADD COLUMN charset TEXT DEFAULT 'utf8mb4_unicode_ci'")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE databases ADD COLUMN description TEXT DEFAULT ''")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE databases ADD COLUMN backup_enabled INTEGER DEFAULT 0")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE domains ADD COLUMN is_system INTEGER DEFAULT 0")
        except Exception:
            pass

        # Cập nhật schema cho WordPress Manager
        wp_cols = [
            ("user_id", "INTEGER DEFAULT 1"),
            ("db_prefix", "TEXT DEFAULT 'wp_'"),
            ("document_root", "TEXT DEFAULT ''"),
            ("is_locked", "INTEGER DEFAULT 0"),
            ("security_score", "INTEGER DEFAULT 0"),
            ("security_flags", "TEXT DEFAULT '{}'"),
            ("wp_defines", "TEXT DEFAULT '{}'"),
            ("wpc_optimize_flags", "TEXT DEFAULT '{}'"),
            ("auto_update_themes", "INTEGER DEFAULT 0"),
            ("site_size_mb", "REAL DEFAULT 0"),
            ("db_size_mb", "REAL DEFAULT 0"),
            ("uploads_size_mb", "REAL DEFAULT 0"),
            ("last_scanned_at", "DATETIME DEFAULT CURRENT_TIMESTAMP"),
        ]
        for col_name, col_type in wp_cols:
            try:
                await db.execute(f"ALTER TABLE wp_instances ADD COLUMN {col_name} {col_type}")
            except Exception:
                pass

        # Khởi tạo 2 gói mặc định Mini (tối thiểu 100% CPU / 1024MB RAM / 1024MB SSD) & Pro (Unlimited) cho mỗi phân cấp
        # (id, name, package_type, plan_type, cpu_pct, mem_mb, disk_mb, io_weight, pids_max, max_domains, max_databases, allow_ssh, max_users, rate_limit, max_inodes, io_mbps, iops_limit)
        default_tier_packages = [
            (1, 'Admin Unlimited Plan', 'reseller', 'reseller', 1600, 65536, 500000, 100, 500, 1000, 0, 1, 0, '0', 10000000, 5000, 500000),
            # Reseller Packages: Mini & Pro
            (201, 'Mini', 'reseller', 'reseller', 100, 1024, 1024, 100, 100, 1, 1, 0, 1, '0', 250000, 50, 2000),
            (202, 'Pro', 'reseller', 'reseller', 1600, 65536, 500000, 100, 500, 1000, 0, 0, 0, '0', 10000000, 5000, 500000),
            # User (Hosting) Packages: Mini & Pro
            (2, 'Mini', 'user', 'user', 100, 1024, 1024, 100, 100, 1, 1, 0, 0, '0', 250000, 50, 2000),
            (3, 'Pro', 'user', 'user', 1600, 65536, 500000, 100, 500, 1000, 0, 0, 0, '0', 10000000, 5000, 500000),
            # Website (Web App) Plans: Mini & Pro
            (101, 'Mini', 'user', 'website', 100, 1024, 1024, 100, 100, 1, 1, 0, 0, '0', 250000, 50, 2000),
            (102, 'Pro', 'user', 'website', 1600, 65536, 500000, 100, 500, 1, 0, 1, 0, '0', 10000000, 5000, 500000),
        ]
        for pid, pname, ppkg_type, pplan_type, pcpu, pmem, pdisk, pio, ppids, pdoms, pdbs, pssh, pmaxu, prate, pinodes, piombps, piops in default_tier_packages:
            p_cur = await db.execute("SELECT id FROM packages WHERE id = ?", (pid,))
            if not await p_cur.fetchone():
                await db.execute("""
                    INSERT INTO packages (
                        id, owner_id, name, package_type, plan_type,
                        cpu_pct, mem_mb, disk_mb, io_weight, pids_max,
                        max_domains, max_databases, allow_ssh, max_sub_users, max_users, allow_overselling,
                        rate_limit, max_inodes, io_mbps, iops_limit
                    )
                    VALUES (?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
                """, (pid, pname, ppkg_type, pplan_type, pcpu, pmem, pdisk, pio, ppids, pdoms, pdbs, pssh, pmaxu, pmaxu, prate, pinodes, piombps, piops))

        # Migration: Gỡ bỏ toàn bộ User Package bị gán nhầm vào bảng domains
        try:
            await db.execute("""
                UPDATE domains 
                SET package_id = NULL 
                WHERE package_id IN (SELECT id FROM packages WHERE plan_type = 'user')
            """)
        except Exception:
            pass

        # Migration: Bổ sung cột quản trị API Keys hiện đại & web_domain_id cho users
        for alter_sql in [
            "ALTER TABLE users ADD COLUMN web_domain_id INTEGER DEFAULT NULL",
            "ALTER TABLE api_keys ADD COLUMN key_prefix TEXT DEFAULT ''",
            "ALTER TABLE api_keys ADD COLUMN last_used_at DATETIME DEFAULT NULL",
            "ALTER TABLE api_keys ADD COLUMN last_used_ip TEXT DEFAULT ''",
            "ALTER TABLE api_keys ADD COLUMN expires_at DATETIME DEFAULT NULL",
            "ALTER TABLE api_keys ADD COLUMN status TEXT NOT NULL DEFAULT 'active'",
            "ALTER TABLE api_keys ADD COLUMN web_domain_id INTEGER DEFAULT NULL",
            "ALTER TABLE api_keys ADD COLUMN web_user_name TEXT DEFAULT ''",
        ]:
            try:
                await db.execute(alter_sql)
            except Exception:
                pass

        # Bảng lưu token đăng nhập 1 lần (Magic Login) cho CLI / Rescue
        await db.execute("""
            CREATE TABLE IF NOT EXISTS panel_magic_links (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token_hash TEXT UNIQUE NOT NULL,
                user_id INTEGER NOT NULL,
                bypass_ip INTEGER NOT NULL DEFAULT 0,
                web_domain_id INTEGER DEFAULT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                used_at TEXT DEFAULT NULL,
                used_ip TEXT DEFAULT NULL
            )
        """)
        try:
            await db.execute("ALTER TABLE panel_magic_links ADD COLUMN web_domain_id INTEGER DEFAULT NULL")
        except Exception:
            pass

        # Bảng lưu tác vụ Transfer Tools (di chuyển dữ liệu từ DirectAdmin, cPanel, Plesk...)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS transfer_jobs (
                id TEXT PRIMARY KEY,
                platform TEXT NOT NULL DEFAULT 'directadmin',
                method TEXT NOT NULL DEFAULT 'rsync_ssh',
                source_host TEXT NOT NULL,
                source_port INTEGER NOT NULL DEFAULT 22,
                source_user TEXT NOT NULL DEFAULT 'root',
                package_id INTEGER DEFAULT NULL,
                conflict_policy TEXT NOT NULL DEFAULT 'skip',
                options_json TEXT DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'pending',
                total_items INTEGER NOT NULL DEFAULT 0,
                completed_items INTEGER NOT NULL DEFAULT 0,
                current_step TEXT DEFAULT '',
                log_file TEXT NOT NULL,
                created_by INTEGER NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                completed_at DATETIME DEFAULT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS transfer_job_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                da_username TEXT NOT NULL,
                target_username TEXT NOT NULL,
                selections_json TEXT DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'pending',
                progress_pct INTEGER NOT NULL DEFAULT 0,
                message TEXT DEFAULT '',
                started_at DATETIME DEFAULT NULL,
                completed_at DATETIME DEFAULT NULL,
                FOREIGN KEY (job_id) REFERENCES transfer_jobs(id) ON DELETE CASCADE
            )
        """)
        await db.commit()

        # Khởi tạo Secret URI bí mật cho Panel nếu chưa có
        import secrets
        import string
        uri_cur = await db.execute("SELECT value FROM system_settings WHERE key = 'panel_secret_uri'")
        uri_row = await uri_cur.fetchone()
        if not uri_row or not uri_row[0]:
            secret_uri = f"pp{secrets.token_hex(5)}"
            await db.execute(
                "INSERT OR REPLACE INTO system_settings (key, value) VALUES ('panel_secret_uri', ?)",
                (secret_uri,)
            )
        else:
            secret_uri = uri_row[0]

        # Tạo tài khoản Admin ngẫu nhiên lần đầu nếu chưa có admin nào trong hệ thống
        cursor = await db.execute("SELECT id, username FROM users WHERE role = 'admin' LIMIT 1")
        admin = await cursor.fetchone()
        if not admin:
            rand_suffix = secrets.token_hex(3)
            init_username = f"admin_{rand_suffix}"
            alphabet = string.ascii_letters + string.digits + "!@#%^&*"
            init_password = "".join(secrets.choice(alphabet) for _ in range(16))
            admin_pass_hash = get_password_hash(init_password)
            await db.execute("""
                INSERT INTO users (username, password_hash, full_name, email, role, package_id, cpu_pct, mem_mb, disk_mb, io_weight, pids_max, token_version)
                VALUES (?, ?, 'Administrator', 'admin@presspanel.local', 'admin', 1, 400, 8192, 102400, 100, 500, 1)
            """, (init_username, admin_pass_hash))

            cred_file = os.path.join(os.path.dirname(settings.DB_PATH), ".install_credentials.txt")
            try:
                with open(cred_file, "w", encoding="utf-8") as cf:
                    cf.write(f"SECRET_URI=/{secret_uri}\n")
                    cf.write(f"USERNAME={init_username}\n")
                    cf.write(f"PASSWORD={init_password}\n")
                os.chmod(cred_file, 0o600)
            except Exception:
                pass

            print("\n" + "=" * 64)
            print("  PRESSPANEL - THONG TIN DANG NHAP LAN DAU (HAY LUU LAI!)")
            print("=" * 64)
            print(f"  Secret Login URI : /{secret_uri}")
            print(f"  Username         : {init_username}")
            print(f"  Password         : {init_password}")
            print("=" * 64 + "\n")

        await db.commit()

        # Tự động quét và chuẩn hóa toàn bộ file vhost OpenLiteSpeed để loại bỏ triệt để lỗi shell metacharacters / {{PHP_VERSION}}
        await auto_fix_ols_vhosts(db)

    print("[+] SQLite Database initialized successfully with 12 tables!")

    # Đảm bảo phân quyền đọc/ghi cho user presspanel trên database và thư mục data
    try:
        import shutil, glob
        data_dir = os.path.dirname(settings.DB_PATH)
        os.chmod(data_dir, 0o750)
        for f in glob.glob(f"{data_dir}/panel.db*"):
            try:
                os.chmod(f, 0o640)
            except Exception:
                pass
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            for u in ["presspanel", "wpc"]:
                try:
                    shutil.chown(data_dir, user=u, group=u)
                    for f in glob.glob(f"{data_dir}/panel.db*"):
                        try:
                            shutil.chown(f, user=u, group=u)
                        except Exception:
                            pass
                    break
                except Exception:
                    pass
    except Exception:
        pass
    except Exception:
        pass


async def migrate_4tier_hierarchy(db):
    """Idempotent migration to 4-tier hierarchy: admin -> reseller -> user -> application."""
    db.row_factory = aiosqlite.Row
    from app.services.hierarchy_service import (
        normalize_role, sanitize_linux_username, build_slice_name, allocate_unique_linux_username
    )
    pkg_extra_cols = [
        ("max_users", "INTEGER NOT NULL DEFAULT 0"),
        ("allow_overselling", "INTEGER NOT NULL DEFAULT 1"),
        ("isolation_mode", "TEXT NOT NULL DEFAULT 'standard'"),
    ]
    for col_name, col_type in pkg_extra_cols:
        try:
            await db.execute(f"ALTER TABLE packages ADD COLUMN {col_name} {col_type}")
        except Exception:
            pass

    user_extra_cols = [
        ("reseller_id", "INTEGER DEFAULT NULL"),
        ("linux_user", "TEXT DEFAULT NULL"),
        ("slice_name", "TEXT DEFAULT NULL"),
        ("direct_login_enabled", "INTEGER NOT NULL DEFAULT 1"),
        ("allow_ssh", "INTEGER DEFAULT NULL"),
        ("allow_overselling", "INTEGER DEFAULT NULL"),
        ("max_users", "INTEGER DEFAULT NULL"),
    ]
    for col_name, col_type in user_extra_cols:
        try:
            await db.execute(f"ALTER TABLE users ADD COLUMN {col_name} {col_type}")
        except Exception:
            pass

    domain_extra_cols = [
        ("reseller_id", "INTEGER DEFAULT NULL"),
        ("app_user_id", "INTEGER DEFAULT NULL"),
        ("linux_user", "TEXT DEFAULT NULL"),
        ("vhost_config_json", "TEXT DEFAULT '{}'"),
        ("rewrite_rules_json", "TEXT DEFAULT '{}'"),
        ("isolation_mode", "TEXT NOT NULL DEFAULT 'standard'"),
    ]
    for col_name, col_type in domain_extra_cols:
        try:
            await db.execute(f"ALTER TABLE domains ADD COLUMN {col_name} {col_type}")
        except Exception:
            pass

    await db.execute("""
        CREATE TABLE IF NOT EXISTS microvms (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            vm_uuid TEXT UNIQUE NOT NULL,
            owner_user_id INTEGER NOT NULL,
            reseller_id INTEGER DEFAULT NULL,
            domain_id INTEGER DEFAULT NULL,
            vm_scope TEXT NOT NULL DEFAULT 'app' CHECK(vm_scope IN ('app', 'user', 'ephemeral')),
            runtime_type TEXT NOT NULL DEFAULT 'php' CHECK(runtime_type IN ('php', 'nodejs', 'python', 'go', 'sandbox')),
            vcpu INTEGER NOT NULL DEFAULT 1,
            mem_mb INTEGER NOT NULL DEFAULT 256,
            disk_mb INTEGER NOT NULL DEFAULT 2048,
            ip_addr TEXT NOT NULL,
            mac_addr TEXT NOT NULL DEFAULT '',
            tap_iface TEXT NOT NULL,
            socket_path TEXT NOT NULL,
            app_port INTEGER NOT NULL DEFAULT 8080,
            status TEXT NOT NULL DEFAULT 'stopped' CHECK(status IN ('running', 'stopped', 'error', 'fallback')),
            last_error TEXT DEFAULT '',
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (owner_user_id) REFERENCES users(id) ON DELETE CASCADE,
            FOREIGN KEY (domain_id) REFERENCES domains(id) ON DELETE CASCADE
        )
    """)

    # Restore legacy reseller users (excluding admin) if their package is reseller type
    try:
        await db.execute("""
            UPDATE users SET role = 'reseller'
            WHERE role = 'user' AND username != 'admin'
              AND package_id IN (SELECT id FROM packages WHERE package_type = 'reseller' OR plan_type = 'reseller')
        """)
    except Exception:
        pass

    cur = await db.execute("SELECT id, username, role, parent_id, reseller_id, linux_user, slice_name FROM users ORDER BY id ASC")
    users = [dict(r) for r in await cur.fetchall()]
    user_map = {int(u["id"]): u for u in users}
    taken_linux = {str(u["linux_user"]).lower() for u in users if u.get("linux_user")}

    for u in users:
        uid = int(u["id"])
        role = normalize_role(u.get("role"))
        pid = u.get("parent_id")
        rid = u.get("reseller_id")
        if role == "admin":
            rid = None
        elif role == "reseller":
            rid = uid
        elif role == "user":
            if pid and int(pid) in user_map and normalize_role(user_map[int(pid)].get("role")) == "reseller":
                rid = int(pid)
            elif rid and int(rid) in user_map and normalize_role(user_map[int(rid)].get("role")) == "reseller":
                rid = int(rid)
            else:
                rid = None
        elif role == "application":
            if pid and int(pid) in user_map:
                parent_u = user_map[int(pid)]
                if normalize_role(parent_u.get("role")) == "reseller":
                    rid = int(pid)
                else:
                    rid = parent_u.get("reseller_id")

        luser = u.get("linux_user")
        if role == "admin":
            luser = "root"
        elif not luser:
            luser = allocate_unique_linux_username(u.get("username") or f"u{uid}", taken_linux)
            taken_linux.add(luser.lower())

        slice_n = build_slice_name(role, uid, parent_id=pid, reseller_id=rid)
        await db.execute(
            "UPDATE users SET role = ?, reseller_id = ?, linux_user = ?, slice_name = ? WHERE id = ?",
            (role, rid, luser, slice_n, uid),
        )
        user_map[uid].update({"role": role, "reseller_id": rid, "linux_user": luser, "slice_name": slice_n})

    # Backfill domain owner reseller_id & linux_user
    d_cur = await db.execute("SELECT id, user_id, reseller_id, app_user_id, linux_user, domain_name FROM domains ORDER BY id ASC")
    domains = [dict(r) for r in await d_cur.fetchall()]
    for d in domains:
        owner = user_map.get(int(d["user_id"] or 0))
        d_rid = d.get("reseller_id")
        if owner:
            if normalize_role(owner.get("role")) == "reseller":
                d_rid = int(owner["id"])
            elif owner.get("reseller_id"):
                d_rid = int(owner["reseller_id"])
            d_luser = d.get("linux_user") or sanitize_linux_username(owner.get("linux_user") or owner.get("username") or d["domain_name"])
        else:
            d_luser = d.get("linux_user") or sanitize_linux_username(d["domain_name"])
        await db.execute(
            "UPDATE domains SET reseller_id = ?, linux_user = ? WHERE id = ?",
            (d_rid, d_luser, int(d["id"])),
        )


async def auto_fix_ols_vhosts(db):
    """Tự động quét và chuẩn hóa toàn bộ file cấu hình vhost OLS, loại bỏ hoàn toàn shell metacharacters / {{PHP_VERSION}}"""
    try:
        import glob, re
        ols_vhosts_dir = "/usr/local/lsws/conf/vhosts"
        if not os.path.isdir(ols_vhosts_dir):
            return

        # Lấy map domain_name -> php_version từ database
        dom_map = {}
        try:
            cursor = await db.execute("SELECT domain_name, php_version FROM domains")
            rows = await cursor.fetchall()
            for r in rows:
                dom_map[r[0]] = r[1]
        except Exception:
            pass

        for vh_conf in glob.glob(f"{ols_vhosts_dir}/*/vhconf.conf"):
            try:
                dom_name = os.path.basename(os.path.dirname(vh_conf))
                p_ver = dom_map.get(dom_name) or "8.2"
                p_num = str(p_ver).replace(".", "").strip() or "82"

                with open(vh_conf, "r", encoding="utf-8", errors="ignore") as f:
                    content = f.read()

                content = content.replace("\r\n", "\n").replace("\r", "\n")
                new_content = re.sub(r"/usr/local/lsws/lsphp\{\{[^}]+\}\}/bin/lsphp", f"/usr/local/lsws/lsphp{p_num}/bin/lsphp", content)
                new_content = new_content.replace("{{PHP_VERSION}}", p_num).replace("{{PHP_NUM}}", p_num)

                # Kiểm tra binary lsphp
                m = re.search(r"^\s*path\s+(\S+)", new_content, re.MULTILINE)
                if m:
                    bin_path = m.group(1)
                    if not os.path.exists(bin_path):
                        for fb in ["84", "83", "82", "81", "74"]:
                            if os.path.exists(f"/usr/local/lsws/lsphp{fb}/bin/lsphp"):
                                new_content = re.sub(r"^\s*path\s+\S+", f"  path                    /usr/local/lsws/lsphp{fb}/bin/lsphp", new_content, flags=re.MULTILINE)
                                break

                if new_content != content:
                    with open(vh_conf, "w", encoding="utf-8") as f:
                        f.write(new_content)
                    print(f"[+] Da chuan hoa vhost OLS: {dom_name} (PHP {p_num})")
            except Exception:
                pass
    except Exception:
        pass

if __name__ == "__main__":
    asyncio.run(init_database())


