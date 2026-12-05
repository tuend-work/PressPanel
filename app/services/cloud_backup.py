"""
PressPanel: cloud_backup.py - Lõi Sao Lưu & Khôi Phục Chuyên Nghiệp (JetBackup-style)
Tính năng:
  - Hỗ trợ Full Backup & Incremental (Lũy tiến) với cấu hình số phiên bản lũy tiến tối đa
    (tự động tạo bản Full hoàn thiện mới khi đạt ngưỡng).
  - Đóng gói chuẩn có Manifest chi tiết: Cấu hình gói (package), Cấu hình tên miền (vhost/PHP/SSL),
    Mã nguồn (Files), Cơ sở dữ liệu (Databases), Cronjobs.
  - Khôi phục toàn bộ hoặc từng phần (Granular Restore): chọn từng thành phần, từng DB, từng thư mục/file.
  - Kiến trúc Destination mở rộng: hiện hoàn thiện Local & Google Drive (Resumable Upload/Download/Delete),
    sẵn sàng mở rộng S3/R2, FTP/SFTP.
  - Lịch sao lưu tự động định kỳ + xoay vòng Retention theo chuỗi Full.
"""

import os
import re
import time
import gzip
import json
import socket
import shutil
import tarfile
import zipfile
import logging
import datetime
import tempfile
import subprocess
import asyncio
from typing import Dict, Any, Optional, List

from app.core.config import settings
from app.db.session import get_db_connection
from app.services.backup_providers import get_provider, BackupProviderError
from app.services.backup_settings import (
    BACKUP_LOGS_DIR,
    get_backup_settings,
    build_cgroup_cmd,
    check_system_safety,
    cleanup_old_backup_logs,
)

logger = logging.getLogger(__name__)

BACKUP_LOCAL_DIR = getattr(settings, "BACKUP_DIR", "/backup")
SNAR_DIR = os.path.join(BACKUP_LOCAL_DIR, ".snar")


class RunLogger:
    """Ghi file log chi tiết cho từng Queue Run."""
    def __init__(self, log_file: str, level: str = "INFO"):
        self.log_file = log_file
        self.level = (level or "INFO").upper()
        if log_file:
            os.makedirs(os.path.dirname(log_file), exist_ok=True)

    def _write(self, lvl: str, msg: str):
        if lvl == "DEBUG" and self.level != "DEBUG":
            return
        if not self.log_file:
            return
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            with open(self.log_file, "a", encoding="utf-8") as f:
                f.write(f"[{ts}] [{lvl}] {msg}\n")
        except Exception:
            pass

    def info(self, msg: str):
        self._write("INFO", msg)

    def warn(self, msg: str):
        self._write("WARN", msg)

    def error(self, msg: str):
        self._write("ERROR", msg)

    def debug(self, msg: str):
        self._write("DEBUG", msg)


def _domain_to_linux_user(domain_name: str) -> str:
    clean = re.sub(r"[^a-z0-9]", "", (domain_name or "").lower())
    return clean[:20] or "siteuser"


def _get_host_ip_folder() -> str:
    """Tạo tên thư mục {hostname}-{ip} an toàn cho cấu trúc /PressPanel/{hostname-ip}/{yyyy-mm-dd-hh-mm-ss}/."""
    try:
        host = socket.gethostname().split(".")[0].strip() or "server"
    except Exception:
        host = "server"
    host = re.sub(r"[^a-zA-Z0-9._-]", "-", host)

    ip = ""
    try:
        r = subprocess.run(["hostname", "-I"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=5)
        if r.returncode == 0 and r.stdout.strip():
            ip = r.stdout.strip().split()[0]
    except Exception:
        pass
    if not ip:
        ip = str(getattr(settings, "SERVERNAME", "") or "127.0.0.1").strip()
    ip = re.sub(r"[^a-zA-Z0-9._-]", "-", ip)
    return f"{host}-{ip}" if ip and ip != host else host


def ensure_backup_dir():
    for d in (BACKUP_LOCAL_DIR, SNAR_DIR):
        try:
            os.makedirs(d, exist_ok=True)
        except PermissionError:
            subprocess.run(["sudo", "mkdir", "-p", d], check=False)
            subprocess.run(["sudo", "chown", "-R", "presspanel:presspanel", d], check=False)
        try:
            for u in ["presspanel", "wpc"]:
                try:
                    shutil.chown(d, user=u, group=u)
                    break
                except Exception:
                    pass
            os.chmod(d, 0o750)
        except Exception:
            subprocess.run(["sudo", "chmod", "750", d], check=False)


async def ensure_backup_schema(db):
    """
    Tự động migrate bảng backups, backup_destinations, backup_schedules:
    - Gỡ bỏ CHECK constraint cứng nhắc cũ (chặn 'gdrive' và 'incremental') mà vẫn giữ nguyên dữ liệu.
    - Thêm các cột mới cho Incremental chain, Manifest JSON, Remote File ID, Destination config_json.
    """
    try:
        # 1. Kiểm tra CHECK constraint cũ trên bảng backups
        cur = await db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='backups'")
        row = await cur.fetchone()
        if row and row[0] and ("CHECK(storage_type IN" in row[0] or "CHECK(backup_type IN" in row[0]):
            await db.execute("PRAGMA foreign_keys = OFF;")
            await db.execute("""
                CREATE TABLE IF NOT EXISTS backups_v2 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    domain_id INTEGER DEFAULT NULL,
                    backup_type TEXT NOT NULL DEFAULT 'full',
                    chain_id TEXT DEFAULT NULL,
                    parent_backup_id INTEGER DEFAULT NULL,
                    inc_index INTEGER NOT NULL DEFAULT 0,
                    storage_type TEXT NOT NULL DEFAULT 'local',
                    file_path TEXT NOT NULL DEFAULT '',
                    remote_file_id TEXT DEFAULT NULL,
                    file_size_bytes INTEGER DEFAULT 0,
                    manifest_json TEXT DEFAULT NULL,
                    status TEXT NOT NULL DEFAULT 'success',
                    destination_id INTEGER DEFAULT 0,
                    error_msg TEXT,
                    created_at DATETIME DEFAULT (datetime('now', 'localtime')),
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                )
            """)
            await db.execute("""
                INSERT INTO backups_v2 (id, user_id, domain_id, backup_type, storage_type, file_path, file_size_bytes, status, destination_id, error_msg, created_at)
                SELECT id, user_id, domain_id, backup_type, storage_type, file_path, file_size_bytes, status, COALESCE(destination_id, 0), error_msg, created_at
                FROM backups
            """)
            await db.execute("DROP TABLE backups")
            await db.execute("ALTER TABLE backups_v2 RENAME TO backups")
            await db.execute("PRAGMA foreign_keys = ON;")
            await db.commit()

        # Đảm bảo cột mới trên bảng backups
        cur = await db.execute("PRAGMA table_info(backups)")
        b_cols = {r[1] for r in await cur.fetchall()}
        for col_sql in [
            ("chain_id", "TEXT DEFAULT NULL"),
            ("parent_backup_id", "INTEGER DEFAULT NULL"),
            ("inc_index", "INTEGER NOT NULL DEFAULT 0"),
            ("remote_file_id", "TEXT DEFAULT NULL"),
            ("manifest_json", "TEXT DEFAULT NULL"),
            ("notes", "TEXT DEFAULT ''"),
            ("is_locked", "INTEGER NOT NULL DEFAULT 0"),
            ("created_by_role", "TEXT NOT NULL DEFAULT 'admin'"),
            ("domain_name_snap", "TEXT DEFAULT ''"),
            ("isolated_user_snap", "TEXT DEFAULT ''"),
            ("owner_user_id_snap", "INTEGER DEFAULT 0"),
            ("owner_username_snap", "TEXT DEFAULT ''"),
            ("queue_run_id", "INTEGER DEFAULT NULL"),
            ("compression", "TEXT DEFAULT 'gzip'"),
            ("schedule_id", "INTEGER NOT NULL DEFAULT 0"),
        ]:
            if col_sql[0] not in b_cols:
                await db.execute(f"ALTER TABLE backups ADD COLUMN {col_sql[0]} {col_sql[1]}")

        # Backfill snapshot metadata cho các bản backup cũ nếu còn trống
        try:
            await db.execute("""
                UPDATE backups
                SET domain_name_snap = COALESCE((SELECT d.domain_name FROM domains d WHERE d.id = backups.domain_id), domain_name_snap),
                    owner_user_id_snap = COALESCE((SELECT d.user_id FROM domains d WHERE d.id = backups.domain_id), backups.user_id, 0),
                    owner_username_snap = COALESCE(
                        (SELECT u.username FROM domains d JOIN users u ON d.user_id = u.id WHERE d.id = backups.domain_id),
                        (SELECT u2.username FROM users u2 WHERE u2.id = backups.user_id),
                        owner_username_snap
                    )
                WHERE (domain_name_snap IS NULL OR domain_name_snap = '') AND domain_id IS NOT NULL
            """)
        except Exception:
            pass

        # 2. Kiểm tra CHECK constraint cũ trên bảng backup_destinations
        cur = await db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='backup_destinations'")
        row = await cur.fetchone()
        if row and row[0] and "CHECK(storage_type IN" in row[0]:
            await db.execute("""
                CREATE TABLE IF NOT EXISTS backup_destinations_v2 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    storage_type TEXT NOT NULL,
                    config_json TEXT DEFAULT '{}',
                    endpoint TEXT DEFAULT '',
                    bucket TEXT DEFAULT '',
                    access_key TEXT DEFAULT '',
                    secret_key TEXT DEFAULT '',
                    region TEXT DEFAULT 'us-east-1',
                    sftp_host TEXT DEFAULT '',
                    sftp_port INTEGER DEFAULT 22,
                    sftp_user TEXT DEFAULT '',
                    sftp_pass TEXT DEFAULT '',
                    sftp_path TEXT DEFAULT '/backups',
                    status TEXT DEFAULT 'active',
                    last_tested_at DATETIME DEFAULT NULL,
                    created_at DATETIME DEFAULT (datetime('now', 'localtime'))
                )
            """)
            await db.execute("""
                INSERT INTO backup_destinations_v2 (id, name, storage_type, endpoint, bucket, access_key, secret_key, region, sftp_host, sftp_port, sftp_user, sftp_pass, sftp_path, created_at)
                SELECT id, name, storage_type, endpoint, bucket, access_key, secret_key, region, sftp_host, sftp_port, sftp_user, sftp_pass, sftp_path, created_at
                FROM backup_destinations
            """)
            await db.execute("DROP TABLE backup_destinations")
            await db.execute("ALTER TABLE backup_destinations_v2 RENAME TO backup_destinations")
            await db.commit()

        cur = await db.execute("PRAGMA table_info(backup_destinations)")
        d_cols = {r[1] for r in await cur.fetchall()}
        for col_sql in [
            ("config_json", "TEXT DEFAULT '{}'"),
            ("status", "TEXT DEFAULT 'active'"),
            ("last_tested_at", "DATETIME DEFAULT NULL"),
            ("user_id", "INTEGER NOT NULL DEFAULT 0"),
            ("domain_id", "INTEGER NOT NULL DEFAULT 0"),
            ("is_default", "INTEGER NOT NULL DEFAULT 0"),
            ("speed_upload_mbps", "REAL NOT NULL DEFAULT 0"),
            ("speed_download_mbps", "REAL NOT NULL DEFAULT 0"),
            ("latency_ms", "REAL NOT NULL DEFAULT 0"),
            ("speed_tested_at", "DATETIME DEFAULT NULL"),
        ]:
            if col_sql[0] not in d_cols:
                await db.execute(f"ALTER TABLE backup_destinations ADD COLUMN {col_sql[0]} {col_sql[1]}")

        # Đảm bảo luôn có Destination mặc định: Local Server Storage
        c_def = await db.execute(
            "SELECT id, config_json FROM backup_destinations WHERE is_default = 1 OR (storage_type = 'local' AND COALESCE(user_id, 0) = 0) ORDER BY id ASC LIMIT 1"
        )
        def_row = await c_def.fetchone()
        if def_row:
            default_local_id = int(def_row["id"])
            await db.execute("UPDATE backup_destinations SET is_default = 1 WHERE id = ?", (default_local_id,))
            try:
                d_cfg = json.loads(def_row["config_json"] or "{}")
                if d_cfg.get("local_path") == "/opt/presspanel/data/backups":
                    d_cfg["local_path"] = BACKUP_LOCAL_DIR
                    await db.execute(
                        "UPDATE backup_destinations SET config_json = ? WHERE id = ?",
                        (json.dumps(d_cfg, ensure_ascii=False), default_local_id),
                    )
            except Exception:
                pass
        else:
            c_ins_def = await db.execute(
                """
                INSERT INTO backup_destinations (name, storage_type, config_json, status, user_id, is_default)
                VALUES ('Local Server Storage', 'local', ?, 'active', 0, 1)
                """,
                (json.dumps({"local_path": BACKUP_LOCAL_DIR}, ensure_ascii=False),),
            )
            default_local_id = int(c_ins_def.lastrowid)

        # Di chuyển các bản ghi cũ (destination_id = 0) sang Local Server Storage mặc định
        try:
            await db.execute(
                "UPDATE backups SET destination_id = ? WHERE COALESCE(destination_id, 0) = 0 AND storage_type = 'local' AND COALESCE(created_by_role, 'admin') = 'admin'",
                (default_local_id,),
            )
            await db.execute(
                "UPDATE backup_schedules SET destination_id = ? WHERE COALESCE(destination_id, 0) = 0",
                (default_local_id,),
            )
            c_sch = await db.execute("SELECT id, destination_ids_json FROM backup_schedules")
            for sr in await c_sch.fetchall():
                try:
                    dlist = json.loads(sr["destination_ids_json"] or "[]")
                    if isinstance(dlist, list) and 0 in dlist:
                        new_dlist = []
                        for x in dlist:
                            val = default_local_id if x == 0 else x
                            if val not in new_dlist:
                                new_dlist.append(val)
                        await db.execute("UPDATE backup_schedules SET destination_ids_json = ? WHERE id = ?", (json.dumps(new_dlist), sr["id"]))
                except Exception:
                    pass
        except Exception:
            pass

        # 3. Bổ sung cột chế độ backup & max_incremental_versions cho backup_schedules (gỡ CHECK frequency cũ nếu có)
        cur = await db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='backup_schedules'")
        row = await cur.fetchone()
        if row and row[0] and "CHECK(frequency IN" in row[0]:
            await db.execute("""
                CREATE TABLE IF NOT EXISTS backup_schedules_v2 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    target_type TEXT NOT NULL DEFAULT 'all',
                    target_id INTEGER DEFAULT 0,
                    destination_id INTEGER DEFAULT 0,
                    backup_mode TEXT NOT NULL DEFAULT 'full',
                    max_incremental_versions INTEGER NOT NULL DEFAULT 6,
                    frequency TEXT NOT NULL DEFAULT 'daily',
                    time_hour INTEGER DEFAULT 2,
                    time_min INTEGER DEFAULT 0,
                    retention_count INTEGER DEFAULT 7,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    last_run DATETIME,
                    created_at DATETIME DEFAULT (datetime('now', 'localtime'))
                )
            """)
            await db.execute("""
                INSERT INTO backup_schedules_v2 (id, name, target_type, target_id, destination_id, frequency, time_hour, time_min, retention_count, enabled, last_run, created_at)
                SELECT id, name, target_type, target_id, destination_id, frequency, time_hour, time_min, retention_count, enabled, last_run, created_at
                FROM backup_schedules
            """)
            await db.execute("DROP TABLE backup_schedules")
            await db.execute("ALTER TABLE backup_schedules_v2 RENAME TO backup_schedules")
            await db.commit()

        cur = await db.execute("PRAGMA table_info(backup_schedules)")
        s_cols = {r[1] for r in await cur.fetchall()}
        for col_sql in [
            ("backup_mode", "TEXT NOT NULL DEFAULT 'full'"),
            ("max_incremental_versions", "INTEGER NOT NULL DEFAULT 6"),
            ("destination_ids_json", "TEXT DEFAULT '[]'"),
            ("target_ids_json", "TEXT DEFAULT '[]'"),
            ("exclude_ids_json", "TEXT DEFAULT '[]'"),
            ("components_json", "TEXT DEFAULT '[\"all\"]'"),
            ("schedule_days_json", "TEXT DEFAULT '[]'"),
            ("retention_type", "TEXT NOT NULL DEFAULT 'count'"),
            ("keep_local_copy", "INTEGER NOT NULL DEFAULT 0"),
            ("user_id", "INTEGER NOT NULL DEFAULT 0"),
            ("domain_id", "INTEGER NOT NULL DEFAULT 0"),
            ("excluded_tables_json", "TEXT DEFAULT '{}'"),
        ]:
            if col_sql[0] not in s_cols:
                await db.execute(f"ALTER TABLE backup_schedules ADD COLUMN {col_sql[0]} {col_sql[1]}")

        # 4. Bảng Hàng đợi Backup & Restore 2 cấp (Queue Runs & Queue Items)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS backup_queue_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_type TEXT NOT NULL DEFAULT 'manual',
                job_id INTEGER DEFAULT NULL,
                title TEXT NOT NULL,
                created_by_user_id INTEGER DEFAULT 0,
                created_by_role TEXT DEFAULT 'admin',
                status TEXT NOT NULL DEFAULT 'queued',
                total_items INTEGER DEFAULT 0,
                success_items INTEGER DEFAULT 0,
                failed_items INTEGER DEFAULT 0,
                cancelled_items INTEGER DEFAULT 0,
                log_file TEXT DEFAULT '',
                summary_msg TEXT DEFAULT '',
                started_at DATETIME DEFAULT NULL,
                finished_at DATETIME DEFAULT NULL,
                created_at DATETIME DEFAULT (datetime('now', 'localtime'))
            )
        """)
        cur_qr = await db.execute("PRAGMA table_info(backup_queue_runs)")
        qr_cols = {r[1] for r in await cur_qr.fetchall()}
        if "created_by_domain_id" not in qr_cols:
            await db.execute("ALTER TABLE backup_queue_runs ADD COLUMN created_by_domain_id INTEGER NOT NULL DEFAULT 0")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS backup_queue_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER NOT NULL,
                domain_id INTEGER DEFAULT NULL,
                domain_name TEXT DEFAULT '',
                owner_username TEXT DEFAULT '',
                destination_ids_json TEXT DEFAULT '[]',
                action TEXT NOT NULL DEFAULT 'backup',
                status TEXT NOT NULL DEFAULT 'pending',
                current_step TEXT DEFAULT '',
                progress_pct INTEGER DEFAULT 0,
                backup_id INTEGER DEFAULT NULL,
                payload_json TEXT DEFAULT '{}',
                error_msg TEXT DEFAULT '',
                attempts INTEGER DEFAULT 0,
                started_at DATETIME DEFAULT NULL,
                finished_at DATETIME DEFAULT NULL,
                created_at DATETIME DEFAULT (datetime('now', 'localtime')),
                FOREIGN KEY (run_id) REFERENCES backup_queue_runs(id) ON DELETE CASCADE
            )
        """)

        await db.commit()
    except Exception as e:
        logger.warning(f"ensure_backup_schema warning: {e}")


def _read_file_sudo(path: str) -> Optional[bytes]:
    if not path:
        return None
    try:
        if os.path.exists(path) and os.access(path, os.R_OK):
            with open(path, "rb") as f:
                return f.read()
    except Exception:
        pass
    try:
        r = subprocess.run(["sudo", "cat", path], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15)
        if r.returncode == 0 and r.stdout is not None:
            return r.stdout
    except Exception:
        pass
    return None


def _list_top_entries(doc_root: str) -> List[Dict[str, Any]]:
    """Liệt kê các thư mục/tệp cấp 1 trong document_root để hiển thị trong Granular Restore."""
    entries = []
    try:
        r = subprocess.run(
            ["sudo", "find", doc_root, "-mindepth", "1", "-maxdepth", "1", "-printf", "%y\t%f\n"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=15,
        )
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                parts = line.split("\t", 1)
                if len(parts) == 2:
                    ftype, name = parts[0].strip(), parts[1].strip()
                    if name and name not in (".", ".."):
                        entries.append({"name": name, "is_dir": ftype == "d"})
            entries.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
            return entries[:100]
    except Exception:
        pass
    try:
        for name in sorted(os.listdir(doc_root)):
            p = os.path.join(doc_root, name)
            entries.append({"name": name, "is_dir": os.path.isdir(p)})
    except Exception:
        pass
    return entries[:100]


_MYSQL_IDENT_RE = re.compile(r"^[A-Za-z0-9_$-]{1,64}$")


def sanitize_excluded_tables(raw: Any) -> Dict[str, List[str]]:
    """Chuẩn hóa & kiểm tra an toàn map {db_name: [table_name, ...]} cho mysqldump --ignore-table."""
    if not isinstance(raw, dict):
        return {}
    cleaned: Dict[str, List[str]] = {}
    for k, vals in raw.items():
        db_name = str(k or "").strip()
        if not _MYSQL_IDENT_RE.match(db_name) or not isinstance(vals, (list, tuple, set)):
            continue
        tbls = sorted({
            str(t or "").strip()
            for t in vals
            if isinstance(t, str) and _MYSQL_IDENT_RE.match(str(t or "").strip())
        })
        if tbls:
            cleaned[db_name] = tbls
    return cleaned


async def _collect_domain_databases(db, domain_id: int, owner_user_id: int, domain_name: str) -> List[str]:
    """Thu thập danh sách tên database liên kết với website."""
    db_names = set()
    # 1. Từ bảng wp_instances
    try:
        cur = await db.execute("SELECT db_name FROM wp_instances WHERE domain_id = ? AND db_name IS NOT NULL AND db_name != ''", (domain_id,))
        for r in await cur.fetchall():
            if r[0]:
                db_names.add(str(r[0]).strip())
    except Exception:
        pass

    # 2. Từ bảng databases (kiểm tra có cột domain_id không)
    try:
        cur_cols = await db.execute("PRAGMA table_info(databases)")
        cols = {r[1] for r in await cur_cols.fetchall()}
        if "domain_id" in cols:
            cur = await db.execute("SELECT db_name FROM databases WHERE domain_id = ?", (domain_id,))
            for r in await cur.fetchall():
                if r[0]:
                    db_names.add(str(r[0]).strip())
        else:
            # Fallback: khớp theo prefix tên linux user của domain hoặc user_id nếu chỉ có 1 domain
            prefix = _domain_to_linux_user(domain_name)
            cur = await db.execute("SELECT db_name FROM databases WHERE user_id = ?", (owner_user_id,))
            for r in await cur.fetchall():
                dn = str(r[0] or "").strip()
                if dn and (dn.startswith(prefix) or prefix[:8] in dn):
                    db_names.add(dn)
    except Exception:
        pass

    return sorted(db_names)


async def _get_destination_row(db, destination_id: int) -> Optional[Dict[str, Any]]:
    if not destination_id or destination_id <= 0:
        return None
    cur = await db.execute(
        "SELECT id, name, storage_type, config_json, endpoint, bucket, access_key, secret_key, region, sftp_host, sftp_port, sftp_user, sftp_pass, sftp_path FROM backup_destinations WHERE id = ?",
        (destination_id,),
    )
    row = await cur.fetchone()
    if not row:
        return None
    cfg = {}
    try:
        if row["config_json"]:
            cfg = json.loads(row["config_json"])
    except Exception:
        cfg = {}
    return {
        "id": row["id"],
        "name": row["name"],
        "storage_type": row["storage_type"],
        "config": cfg,
    }


async def _notify_step(step_cb, step_text: str, pct: int = 0):
    if not step_cb:
        return
    try:
        res = step_cb(step_text, pct)
        if asyncio.iscoroutine(res):
            await res
    except Exception:
        pass


async def create_website_backup(
    domain_id: int,
    user_id: int,
    destination_id: int = 0,
    backup_mode: str = "full",
    max_incremental_versions: int = 6,
    created_by_role: str = "admin",
    destination_ids: Optional[List[int]] = None,
    components: Optional[List[str]] = None,
    keep_local_copy: Optional[bool] = None,
    queue_run_id: Optional[int] = None,
    step_cb=None,
    run_logger: Optional[RunLogger] = None,
    cancel_event: Optional[asyncio.Event] = None,
    standalone_full: bool = False,
    schedule_id: int = 0,
    excluded_tables: Optional[Dict[str, List[str]]] = None,
) -> Dict[str, Any]:
    """
    Tạo bản sao lưu toàn diện cho 1 Website (Hỗ trợ Full & Incremental lũy tiến, Multi-Destination, cgroupv2).
    """
    ensure_backup_dir()
    excl_tables_map = sanitize_excluded_tables(excluded_tables)
    sched_id = 0 if standalone_full else int(schedule_id or 0)
    if standalone_full:
        backup_mode = "full"
        max_inc = 0
    else:
        backup_mode = (backup_mode or "full").strip().lower()
        if backup_mode not in ("full", "incremental"):
            backup_mode = "full"
        max_inc = int(max_incremental_versions or 0)
        if max_inc > 0:
            max_inc = min(100, max_inc)

    comp_set = set(str(c).strip().lower() for c in (components or ["all"]) if c)
    if "all" in comp_set or not comp_set:
        comp_set = {"package_config", "domain_config", "files", "databases", "db_users", "certificates", "crons"}

    dest_list: List[int] = []
    if destination_ids:
        for did in destination_ids:
            try:
                v = int(did)
                if v not in dest_list:
                    dest_list.append(v)
            except Exception:
                pass
    if not dest_list:
        dest_list = [int(destination_id or 0)]
    primary_dest_id = dest_list[0]

    db = await get_db_connection()
    await ensure_backup_schema(db)
    cfg = await get_backup_settings(db)

    try:
        # Kiểm tra an toàn hệ thống (Disk trống & Load Average)
        await _notify_step(step_cb, "Kiểm tra an toàn hệ thống", 5)
        for wait_i in range(20):
            if cancel_event and cancel_event.is_set():
                return {"status": "cancelled", "message": "Tác vụ đã bị hủy."}
            ok_safe, safe_msg = check_system_safety(cfg)
            if ok_safe:
                break
            if safe_msg.startswith("LOAD_HIGH:"):
                if run_logger:
                    run_logger.warn(f"Load hệ thống cao ({safe_msg}), tạm hoãn 15s (lần {wait_i+1}/20)...")
                await _notify_step(step_cb, f"Đang chờ Load hạ ({safe_msg})", 5)
                await asyncio.sleep(15)
            else:
                if run_logger:
                    run_logger.error(safe_msg)
                return {"status": "error", "message": safe_msg}

        cur = await db.execute(
            """
            SELECT d.*, u.username as owner_username
            FROM domains d
            JOIN users u ON d.user_id = u.id
            WHERE d.id = ?
            """,
            (domain_id,),
        )
        dom = await cur.fetchone()
        if not dom:
            return {"status": "error", "message": "Không tìm thấy tên miền cần sao lưu!"}

        dom_dict = dict(dom)
        domain_name = dom_dict["domain_name"]
        doc_root = dom_dict["document_root"]
        isolated_user = _domain_to_linux_user(domain_name)
        webserver = dom_dict.get("webserver") or "ols"
        owner_uid = dom_dict["user_id"]
        owner_username = dom_dict.get("owner_username") or "admin"

        if run_logger:
            run_logger.info(f"[{domain_name}] Bắt đầu sao lưu (Owner: {owner_username}, Mode: {backup_mode}, Destinations: {dest_list})")

        now_dt = datetime.datetime.now()
        now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        timestamp = now_dt.strftime("%Y%m%d_%H%M%S")
        host_ip_dir = _get_host_ip_folder()

        # Xác định Full hay Incremental dựa trên chuỗi hiện tại & max_incremental_versions (tách độc lập theo từng schedule_id)
        actual_type = "full"
        if standalone_full:
            chain_id = ""
        elif sched_id > 0:
            chain_id = f"job{sched_id}_dom{domain_id}_{timestamp}"
        else:
            chain_id = f"dom{domain_id}_{timestamp}"
        parent_backup_id = None
        inc_index = 0
        base_snar_path = None

        if not standalone_full and backup_mode == "incremental":
            c_last = await db.execute(
                """
                SELECT id, chain_id, parent_backup_id, inc_index, backup_type
                FROM backups
                WHERE domain_id = ? AND COALESCE(schedule_id, 0) = ? AND status = 'success'
                      AND chain_id IS NOT NULL AND chain_id != ''
                ORDER BY id DESC LIMIT 1
                """,
                (domain_id, sched_id),
            )
            last_bk = await c_last.fetchone()
            if last_bk:
                cand_chain = last_bk["chain_id"]
                cand_snar = os.path.join(SNAR_DIR, f"{cand_chain}.snar")
                last_inc = int(last_bk["inc_index"] or 0)
                if os.path.exists(cand_snar) and (max_inc <= 0 or last_inc < max_inc):
                    actual_type = "incremental"
                    chain_id = cand_chain
                    inc_index = last_inc + 1
                    parent_backup_id = last_bk["parent_backup_id"] or last_bk["id"]
                    base_snar_path = cand_snar

        # Gom toàn bộ bản Full và các bản Lũy tiến của chuỗi vào chung 1 thư mục (tách riêng theo job nếu sched_id > 0);
        # bản tạo thủ công (standalone_full) lưu riêng vào manual_{timestamp}
        if standalone_full:
            rel_subfolder = f"{host_ip_dir}/{domain_name}/manual_{timestamp}"
        elif sched_id > 0:
            dom_marker = f"dom{domain_id}_"
            chain_ts = chain_id.split(dom_marker, 1)[1] if dom_marker in chain_id else timestamp
            chain_folder_name = f"job{sched_id}_full_{chain_ts}"
            rel_subfolder = f"{host_ip_dir}/{domain_name}/{chain_folder_name}"
        else:
            chain_ts = chain_id.split("_", 1)[1] if "_" in chain_id else timestamp
            chain_folder_name = f"full_{chain_ts}"
            rel_subfolder = f"{host_ip_dir}/{domain_name}/{chain_folder_name}"

        # Chuẩn bị cấu hình thuật toán nén mặc định (từng Destination có thể ghi đè)
        default_comp_algo = (cfg.get("compression") or "gzip").lower()
        default_comp_lvl = int(cfg.get("compression_level") or 6)

        def _resolve_comp(algo_raw: Any, lvl_raw: Any) -> tuple[str, int]:
            algo = str(algo_raw or default_comp_algo or "pigz").strip().lower()
            if algo not in ("uncompressed", "zip", "pigz", "gzip", "zstd", "none"):
                algo = "pigz"
            if algo == "gzip" and shutil.which("pigz"):
                algo = "pigz"
            elif algo == "pigz" and not shutil.which("pigz"):
                algo = "gzip"
            elif algo == "zstd" and not shutil.which("zstd"):
                algo = "pigz" if shutil.which("pigz") else "gzip"
            try:
                lvl = max(1, min(9, int(lvl_raw or default_comp_lvl or 6)))
            except Exception:
                lvl = 6
            return algo, lvl

        tag = "full" if actual_type == "full" else f"inc{inc_index}"
        backup_filename = f"backup_{domain_name}_{tag}_{timestamp}.tar.gz"

        temp_base = cfg.get("temp_dir") or "/tmp"
        os.makedirs(temp_base, exist_ok=True)
        stage_dir = tempfile.mkdtemp(prefix=f"pp_bk_{domain_id}_", dir=temp_base)
        out_tmp_dir = tempfile.mkdtemp(prefix=f"pp_bk_out_{domain_id}_", dir=temp_base)
        local_archive = os.path.join(stage_dir, backup_filename)

        # Tạo bản ghi trạng thái 'running'
        cursor = await db.execute(
            """
            INSERT INTO backups (
                user_id, domain_id, backup_type, chain_id, parent_backup_id, inc_index,
                storage_type, file_path, status, destination_id, created_by_role,
                domain_name_snap, isolated_user_snap, owner_user_id_snap, owner_username_snap,
                queue_run_id, compression, schedule_id, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, 'local', '', 'running', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                owner_uid, domain_id, actual_type, chain_id, parent_backup_id, inc_index,
                primary_dest_id, created_by_role,
                domain_name, isolated_user, owner_uid, owner_username,
                queue_run_id, default_comp_algo, sched_id, now_str,
            ),
        )
        backup_id = cursor.lastrowid
        await db.commit()
        meta_dir = os.path.join(stage_dir, "meta")
        vhost_dir = os.path.join(meta_dir, "vhost")
        ssl_dir = os.path.join(meta_dir, "ssl")
        db_dir = os.path.join(stage_dir, "databases")
        os.makedirs(vhost_dir, exist_ok=True)
        os.makedirs(ssl_dir, exist_ok=True)
        os.makedirs(db_dir, exist_ok=True)

        if standalone_full:
            snar_final_path = ""
            snar_base_copy = ""
        else:
            snar_final_path = os.path.join(SNAR_DIR, f"{chain_id}.snar")
            snar_base_copy = os.path.join(out_tmp_dir, "base_ro.snar") if (base_snar_path and os.path.exists(base_snar_path)) else ""
            if snar_base_copy:
                shutil.copy2(base_snar_path, snar_base_copy)
        produced_snar_path = ""

        try:
            # 1. Cấu hình gói (Package & Resource Limits)
            package_cfg = {
                "package_id": dom_dict.get("package_id"),
                "package_name": "Custom / Default",
                "cpu_pct": dom_dict.get("cpu_pct"),
                "mem_mb": dom_dict.get("mem_mb"),
                "disk_mb": dom_dict.get("disk_mb"),
                "io_weight": dom_dict.get("io_weight"),
                "pids_max": dom_dict.get("pids_max"),
                "io_mbps": dom_dict.get("io_mbps"),
                "iops_limit": dom_dict.get("iops_limit"),
                "inode_limit": dom_dict.get("inode_limit"),
                "max_databases": dom_dict.get("max_databases"),
            }
            if "package_config" in comp_set:
                pkg_name = ""
                if dom_dict.get("package_id"):
                    c_pkg = await db.execute("SELECT name FROM packages WHERE id = ?", (dom_dict["package_id"],))
                    pr = await c_pkg.fetchone()
                    if pr:
                        pkg_name = pr[0]
                package_cfg["package_name"] = pkg_name or "Custom / Default"
                with open(os.path.join(meta_dir, "package_config.json"), "w", encoding="utf-8") as f:
                    json.dump(package_cfg, f, ensure_ascii=False, indent=2)

            # 2. Cấu hình tên miền (Domain Config + VHost + SSL)
            domain_cfg = {
                "domain_name": domain_name,
                "document_root": doc_root,
                "webserver": webserver,
                "php_version": dom_dict.get("php_version"),
            }
            if "domain_config" in comp_set:
                rw_json_str = dom_dict.get("rewrite_rules_json") or "{}"
                try:
                    rw_obj = json.loads(rw_json_str) if isinstance(rw_json_str, str) and rw_json_str.strip() else {}
                except Exception:
                    rw_obj = {}
                if not isinstance(rw_obj, dict):
                    rw_obj = {}
                if "htaccess" not in rw_obj:
                    ht_raw = _read_file_sudo(os.path.join(doc_root, ".htaccess"))
                    if ht_raw:
                        rw_obj["htaccess"] = ht_raw.decode("utf-8", errors="ignore")
                if "nginx_rules" not in rw_obj:
                    ngx_rw_raw = _read_file_sudo(f"/etc/nginx/conf.d/{isolated_user}/{domain_name}.rewrite.inc")
                    if ngx_rw_raw:
                        rw_obj["nginx_rules"] = ngx_rw_raw.decode("utf-8", errors="ignore")
                domain_cfg.update({
                    "php_extensions": dom_dict.get("php_extensions"),
                    "php_disable_functions": dom_dict.get("php_disable_functions"),
                    "php_ini_json": dom_dict.get("php_ini_json"),
                    "runtime_config_json": dom_dict.get("runtime_config_json"),
                    "vhost_config_json": dom_dict.get("vhost_config_json"),
                    "rewrite_rules_json": json.dumps(rw_obj, ensure_ascii=False),
                    "ssl_enabled": dom_dict.get("ssl_enabled"),
                    "rate_limit": dom_dict.get("rate_limit"),
                    "allow_ssh": dom_dict.get("allow_ssh"),
                })
            with open(os.path.join(meta_dir, "domain_config.json"), "w", encoding="utf-8") as f:
                json.dump(domain_cfg, f, ensure_ascii=False, indent=2)

            has_vhost = False
            if "domain_config" in comp_set:
                vhost_candidates = []
                if webserver == "ols":
                    vhost_candidates.append((f"/usr/local/lsws/conf/vhosts/{domain_name}/vhconf.conf", "ols_vhconf.conf"))
                    ols_user_dir = f"/usr/local/lsws/{isolated_user}"
                    if os.path.isdir(ols_user_dir):
                        dst_ols_cluster = os.path.join(meta_dir, "ols_user_conf")
                        subprocess.run(["sudo", "cp", "-a", ols_user_dir, dst_ols_cluster], check=False)
                        has_vhost = True
                else:
                    vhost_candidates.append((f"/etc/nginx/conf.d/{isolated_user}/{domain_name}.conf", "nginx_vhost.conf"))
                    vhost_candidates.append((f"/etc/nginx/sites-available/{domain_name}.conf", "nginx_vhost.conf"))
                    pver = str(dom_dict.get("php_version") or "8.2")
                    vhost_candidates.append((f"/etc/php/{pver}/fpm/users/{isolated_user}.conf", "php_fpm_pool.conf"))
                    ngx_user_dir = f"/etc/nginx/conf.d/{isolated_user}"
                    if os.path.isdir(ngx_user_dir):
                        dst_ngx_cluster = os.path.join(meta_dir, "nginx_user_conf")
                        subprocess.run(["sudo", "cp", "-a", ngx_user_dir, dst_ngx_cluster], check=False)
                        has_vhost = True
                for src_path, dst_name in vhost_candidates:
                    raw = _read_file_sudo(src_path)
                    if raw:
                        with open(os.path.join(vhost_dir, dst_name), "wb") as f:
                            f.write(raw)
                        has_vhost = True

            has_ssl = False
            ssl_bytes = 0
            if "certificates" in comp_set:
                for ssl_src, ssl_dst in [
                    (f"/etc/letsencrypt/live/{domain_name}/fullchain.pem", "fullchain.pem"),
                    (f"/etc/letsencrypt/live/{domain_name}/privkey.pem", "privkey.pem"),
                ]:
                    raw = _read_file_sudo(ssl_src)
                    if raw:
                        with open(os.path.join(ssl_dir, ssl_dst), "wb") as f:
                            f.write(raw)
                        ssl_bytes += len(raw)
                        has_ssl = True

            # 3. Cronjobs
            crons_list = []
            if "crons" in comp_set:
                try:
                    c_cr = await db.execute(
                        "SELECT schedule, command, status FROM cron_jobs WHERE user_id = ?",
                        (owner_uid,),
                    )
                    for r in await c_cr.fetchall():
                        crons_list.append({"schedule": r[0], "command": r[1], "status": r[2]})
                except Exception:
                    pass
                with open(os.path.join(meta_dir, "crons.json"), "w", encoding="utf-8") as f:
                    json.dump(crons_list, f, ensure_ascii=False, indent=2)

            # 4. Databases
            await _notify_step(step_cb, "Sao lưu Cơ sở dữ liệu", 25)
            db_manifest = []
            db_user_map: Dict[str, Dict[str, str]] = {}
            if "databases" in comp_set or "db_users" in comp_set:
                db_names = await _collect_domain_databases(db, domain_id, owner_uid, domain_name)
                try:
                    cur_dbm = await db.execute("SELECT db_name, db_user, charset FROM databases WHERE user_id = ? OR domain_id = ?", (owner_uid, domain_id))
                    for dr in await cur_dbm.fetchall():
                        db_user_map[str(dr["db_name"])] = {
                            "db_user": str(dr["db_user"] or ""),
                            "charset": str(dr["charset"] or "utf8mb4_unicode_ci") if "charset" in dr.keys() else "utf8mb4_unicode_ci",
                        }
                except Exception:
                    pass

                if "databases" in comp_set:
                    for db_name in db_names:
                        if not _MYSQL_IDENT_RE.match(db_name):
                            continue
                        dump_gz = os.path.join(db_dir, f"{db_name}.sql.gz")
                        db_excluded = excl_tables_map.get(db_name, [])
                        proc = None
                        try:
                            ignore_args = [f"--ignore-table={db_name}.{t}" for t in db_excluded]
                            dump_cmd = build_cgroup_cmd(
                                [
                                    "sudo",
                                    "mysqldump",
                                    "--single-transaction",
                                    "--quick",
                                    "--routines",
                                    "--triggers",
                                    *ignore_args,
                                    db_name,
                                ],
                                cfg,
                            )
                            proc = subprocess.Popen(
                                dump_cmd,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE,
                            )
                            wrote_bytes = 0
                            t_dump_start = time.time()
                            with gzip.open(dump_gz, "wb") as gf:
                                while True:
                                    if cancel_event and cancel_event.is_set():
                                        proc.kill()
                                        raise RuntimeError("Đã hủy theo yêu cầu người dùng")
                                    if time.time() - t_dump_start > 1800:
                                        proc.kill()
                                        raise subprocess.TimeoutExpired(dump_cmd, 1800)
                                    chunk = proc.stdout.read(1048576) if proc.stdout else b""
                                    if not chunk:
                                        break
                                    gf.write(chunk)
                                    wrote_bytes += len(chunk)
                            stderr_bytes = proc.stderr.read() if proc.stderr else b""
                            rc = proc.wait(timeout=30)

                            if rc == 0 and wrote_bytes > 0:
                                # Best-effort: giữ lại schema rỗng (CREATE TABLE IF NOT EXISTS) cho các bảng bị loại trừ dữ liệu
                                if db_excluded:
                                    try:
                                        schema_cmd = build_cgroup_cmd(
                                            [
                                                "sudo",
                                                "mysqldump",
                                                "--no-data",
                                                "--single-transaction",
                                                "--no-create-db",
                                                "--skip-add-drop-table",
                                                "--skip-triggers",
                                                "--skip-routines",
                                                db_name,
                                                *db_excluded,
                                            ],
                                            cfg,
                                        )
                                        s_proc = subprocess.run(
                                            schema_cmd,
                                            stdout=subprocess.PIPE,
                                            stderr=subprocess.PIPE,
                                            timeout=60,
                                        )
                                        if s_proc.returncode == 0 and s_proc.stdout:
                                            schema_sql = s_proc.stdout.decode("utf-8", errors="replace")
                                            schema_sql = re.sub(
                                                r"CREATE TABLE (?!IF NOT EXISTS )",
                                                "CREATE TABLE IF NOT EXISTS ",
                                                schema_sql,
                                            )
                                            with gzip.open(dump_gz, "ab") as gf:
                                                gf.write(b"\n-- PressPanel excluded tables schema only --\n")
                                                gf.write(schema_sql.encode("utf-8"))
                                    except Exception as se:
                                        logger.debug(f"Bỏ qua schema-only cho bảng loại trừ của {db_name}: {se}")

                                meta_info = db_user_map.get(db_name, {})
                                db_manifest.append({
                                    "name": db_name,
                                    "db_user": meta_info.get("db_user") or "",
                                    "charset": meta_info.get("charset") or "utf8mb4_unicode_ci",
                                    "file": f"databases/{db_name}.sql.gz",
                                    "size_bytes": os.path.getsize(dump_gz),
                                    "excluded_tables": db_excluded,
                                })
                                if run_logger:
                                    excl_note = f" (loại trừ {len(db_excluded)} bảng: {', '.join(db_excluded)})" if db_excluded else ""
                                    run_logger.info(f"[{domain_name}] Dump DB {db_name} ({os.path.getsize(dump_gz)} bytes){excl_note}")
                            else:
                                if os.path.exists(dump_gz):
                                    os.remove(dump_gz)
                                err_txt = stderr_bytes.decode("utf-8", errors="replace").strip() if stderr_bytes else f"exit={rc}"
                                logger.warning(f"Bỏ qua mysqldump {db_name}: {err_txt}")
                                if run_logger:
                                    run_logger.warn(f"[{domain_name}] Bỏ qua DB {db_name}: {err_txt}")
                        except Exception as de:
                            if proc and proc.poll() is None:
                                try:
                                    proc.kill()
                                except Exception:
                                    pass
                            if os.path.exists(dump_gz):
                                try:
                                    os.remove(dump_gz)
                                except Exception:
                                    pass
                            logger.warning(f"Bỏ qua mysqldump {db_name}: {de}")
                            if run_logger:
                                run_logger.warn(f"[{domain_name}] Bỏ qua DB {db_name}: {de}")
            with open(os.path.join(meta_dir, "databases_meta.json"), "w", encoding="utf-8") as f:
                json.dump(db_manifest, f, ensure_ascii=False, indent=2)

            # 4.1. Thu thập DB Users (MySQL/MariaDB) kèm Password Hash / wp-config password để restore y nguyên
            wp_pass_map: Dict[str, str] = {}
            try:
                wp_cfg_bytes = _read_file_sudo(os.path.join(doc_root, "wp-config.php"))
                if wp_cfg_bytes:
                    wp_txt = wp_cfg_bytes.decode("utf-8", errors="ignore")
                    m_u = re.search(r"define\(\s*['\"]DB_USER['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)", wp_txt)
                    m_p = re.search(r"define\(\s*['\"]DB_PASSWORD['\"]\s*,\s*['\"]([^'\"]*)['\"]\s*\)", wp_txt)
                    if m_u and m_p:
                        wp_pass_map[m_u.group(1).strip()] = m_p.group(1)
            except Exception:
                pass

            db_users_manifest: List[Dict[str, Any]] = []
            seen_dbu = set()
            for dm in db_manifest:
                u_name = str(dm.get("db_user") or "").strip()
                d_name = str(dm.get("name") or "").strip()
                if not u_name:
                    continue
                if u_name not in seen_dbu:
                    seen_dbu.add(u_name)
                    user_dbs = [x["name"] for x in db_manifest if x.get("db_user") == u_name]
                    create_sql = ""
                    try:
                        r_show = subprocess.run(
                            ["sudo", "mysql", "-N", "-B", "-e", f"SHOW CREATE USER '{u_name}'@'localhost';"],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=10,
                        )
                        if r_show.returncode == 0 and r_show.stdout.strip():
                            create_sql = r_show.stdout.strip()
                    except Exception:
                        pass
                    db_users_manifest.append({
                        "username": u_name,
                        "host": "localhost",
                        "engine": "MySQL",
                        "databases": user_dbs or [d_name],
                        "create_sql": create_sql,
                        "plain_password": wp_pass_map.get(u_name, ""),
                        "size_bytes": max(128, len(create_sql.encode("utf-8")) + 128),
                    })
            with open(os.path.join(meta_dir, "db_users.json"), "w", encoding="utf-8") as f:
                json.dump(db_users_manifest, f, ensure_ascii=False, indent=2)

            # 5. Chuẩn bị danh sách Destination & thuật toán nén từng Destination
            dest_entries: List[Dict[str, Any]] = []
            for did in dest_list:
                if did == 0:
                    c_algo, c_lvl = _resolve_comp(default_comp_algo, default_comp_lvl)
                    dest_entries.append({
                        "did": 0,
                        "dest_info": None,
                        "comp_algo": c_algo,
                        "comp_lvl": c_lvl,
                    })
                else:
                    d_info = await _get_destination_row(db, did)
                    if not d_info:
                        raise Exception(f"Không tìm thấy Destination #{did}!")
                    d_cfg = d_info.get("config") or {}
                    c_algo, c_lvl = _resolve_comp(d_cfg.get("compression"), d_cfg.get("compression_level"))
                    dest_entries.append({
                        "did": did,
                        "dest_info": d_info,
                        "comp_algo": c_algo,
                        "comp_lvl": c_lvl,
                    })

            has_files_dir = ("files" in comp_set and bool(doc_root) and os.path.exists(doc_root))
            top_entries = _list_top_entries(doc_root) if has_files_dir else []
            excl_patterns: List[str] = []
            if cfg.get("exclude_enabled", True):
                for pat in (cfg.get("exclude_patterns") or []):
                    p_clean = str(pat).strip()
                    if p_clean:
                        excl_patterns.append(p_clean)

            # 6. Ghi Manifest JSON cơ sở
            manifest = {
                "version": 2,
                "domain_id": domain_id,
                "domain_name": domain_name,
                "backup_type": actual_type,
                "chain_id": chain_id,
                "schedule_id": sched_id,
                "inc_index": inc_index,
                "max_incremental_versions": max_inc,
                "created_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "components": {
                    "package_config": {
                        "available": ("package_config" in comp_set),
                        "package_name": package_cfg["package_name"],
                        "cpu_pct": package_cfg["cpu_pct"],
                        "mem_mb": package_cfg["mem_mb"],
                        "disk_mb": package_cfg["disk_mb"],
                    },
                    "domain_config": {
                        "available": ("domain_config" in comp_set),
                        "webserver": webserver,
                        "php_version": dom_dict.get("php_version"),
                        "has_vhost": has_vhost,
                        "has_ssl": has_ssl,
                    },
                    "files": {
                        "available": has_files_dir,
                        "document_root": doc_root,
                        "archive_size_bytes": 0,
                        "top_entries": top_entries,
                    },
                    "databases": db_manifest,
                    "db_users": db_users_manifest,
                    "certificates": {
                        "available": has_ssl,
                        "domain": domain_name,
                        "provider": "Let's Encrypt" if has_ssl else "",
                        "size_bytes": ssl_bytes,
                    },
                    "crons": {
                        "available": len(crons_list) > 0,
                        "count": len(crons_list),
                        "items": crons_list,
                    },
                },
            }
            manifest_str = json.dumps(manifest, ensure_ascii=False)
            with open(os.path.join(stage_dir, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump(manifest, f, ensure_ascii=False, indent=2)

            # Helper build & cache gói nén theo cặp (comp_algo, comp_lvl) - bỏ qua hoàn toàn nếu tất cả đều 'uncompressed'
            archive_cache: Dict[tuple, Dict[str, Any]] = {}

            async def _get_or_build_archive(c_algo: str, c_lvl: int) -> Dict[str, Any]:
                nonlocal produced_snar_path
                cache_key = (c_algo, c_lvl)
                if cache_key in archive_cache:
                    return archive_cache[cache_key]

                await _notify_step(step_cb, f"Nén mã nguồn ({c_algo})", 45)
                files_ext = "zip" if c_algo == "zip" else ("tar.zst" if c_algo == "zstd" else ("tar" if c_algo == "none" else "tar.gz"))
                files_tar_name = f"files.{files_ext}"
                files_tar = os.path.join(stage_dir, files_tar_name)
                files_available = False
                files_size_bytes = 0

                if has_files_dir:
                    if cancel_event and cancel_event.is_set():
                        raise Exception("Tác vụ đã bị hủy bởi người dùng.")
                    if c_algo == "zip":
                        if shutil.which("zip"):
                            zip_excl: List[str] = []
                            for p in excl_patterns:
                                zip_excl.extend(["-x", p, "-x", f"{p}/*", "-x", f"*/{p}/*"])
                            zip_cmd = build_cgroup_cmd(["sudo", "zip", "-r", "-y", f"-{c_lvl}", "-q", files_tar, "."] + zip_excl, cfg)
                            res_zip = subprocess.run(zip_cmd, cwd=doc_root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=1800)
                            if res_zip.returncode not in (0, 12, 18):
                                raise Exception(f"Lỗi nén mã nguồn (.zip): {res_zip.stderr.decode(errors='ignore')[:300]}")
                        else:
                            import fnmatch
                            with zipfile.ZipFile(files_tar, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=c_lvl) as zf:
                                for root_d, dirs_d, files_d in os.walk(doc_root):
                                    rel_root = os.path.relpath(root_d, doc_root)
                                    dirs_d[:] = [d for d in dirs_d if not any(fnmatch.fnmatch(d, pat) or fnmatch.fnmatch(os.path.join(rel_root, d).lstrip("./"), pat) for pat in excl_patterns)]
                                    for fn in files_d:
                                        full_p = os.path.join(root_d, fn)
                                        arc_p = os.path.relpath(full_p, doc_root).replace("\\", "/")
                                        if any(fnmatch.fnmatch(fn, pat) or fnmatch.fnmatch(arc_p, pat) for pat in excl_patterns):
                                            continue
                                        try:
                                            zf.write(full_p, arc_p)
                                        except Exception:
                                            pass
                        subprocess.run(["sudo", "chmod", "644", files_tar], check=False)
                        files_available = os.path.exists(files_tar)
                        files_size_bytes = os.path.getsize(files_tar) if files_available else 0
                        if run_logger:
                            run_logger.info(f"[{domain_name}] Nén Files (zip): {round(files_size_bytes / (1024*1024), 2)} MB")
                    else:
                        exclude_args = [f"--exclude={p}" for p in excl_patterns]
                        tar_base = ["sudo", "tar"]
                        build_snar = ""
                        if not standalone_full:
                            build_snar = os.path.join(out_tmp_dir, f"snar_{c_algo}_{c_lvl}.snar")
                            if snar_base_copy and os.path.exists(snar_base_copy):
                                shutil.copy2(snar_base_copy, build_snar)
                            tar_base.append(f"--listed-incremental={build_snar}")
                        tar_base.extend(exclude_args)
                        if c_algo == "pigz":
                            tar_base.extend(["-I", f"pigz -{c_lvl}"])
                        elif c_algo == "zstd":
                            tar_base.extend(["-I", f"zstd -{c_lvl} -T0"])
                        elif c_algo == "gzip":
                            tar_base.append("-z")

                        tar_cmd = build_cgroup_cmd(tar_base + ["-cf", files_tar, "-C", doc_root, "."], cfg)
                        res_tar = subprocess.run(tar_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=1800)
                        if res_tar.returncode not in (0, 1):
                            raise Exception(f"Lỗi nén mã nguồn: {res_tar.stderr.decode(errors='ignore')[:300]}")
                        subprocess.run(["sudo", "chmod", "644", files_tar], check=False)
                        if build_snar and os.path.exists(build_snar) and not produced_snar_path:
                            produced_snar_path = build_snar
                        files_available = os.path.exists(files_tar)
                        files_size_bytes = os.path.getsize(files_tar) if files_available else 0
                        if run_logger:
                            run_logger.info(f"[{domain_name}] Nén Files ({c_algo}): {round(files_size_bytes / (1024*1024), 2)} MB")

                # Cập nhật manifest với kích thước files archive
                manifest["components"]["files"]["available"] = files_available
                manifest["components"]["files"]["archive_size_bytes"] = files_size_bytes
                with open(os.path.join(stage_dir, "manifest.json"), "w", encoding="utf-8") as mf:
                    json.dump(manifest, mf, ensure_ascii=False, indent=2)

                await _notify_step(step_cb, "Đóng gói Snapshot", 65)
                pack_items = ["manifest.json", "meta", "databases"]
                if files_available:
                    pack_items.append(files_tar_name)
                arch_ext = "zip" if c_algo == "zip" else ("tar.zst" if c_algo == "zstd" else "tar.gz")
                arch_name = f"backup_{domain_name}_{tag}_{timestamp}.{arch_ext}"
                arch_path = os.path.join(out_tmp_dir, f"{c_algo}_{c_lvl}_{arch_name}")
                if c_algo == "zip":
                    if shutil.which("zip"):
                        pack_zip_cmd = build_cgroup_cmd(["sudo", "zip", "-r", f"-{c_lvl}", "-q", arch_path, "manifest.json", "meta", "databases"], cfg)
                        res_pack = subprocess.run(pack_zip_cmd, cwd=stage_dir, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=900)
                        if res_pack.returncode != 0:
                            raise Exception(f"Lỗi đóng gói snapshot (.zip): {res_pack.stderr.decode(errors='ignore')[:300]}")
                        if files_available:
                            res_pack2 = subprocess.run(
                                build_cgroup_cmd(["sudo", "zip", "-0", "-q", arch_path, files_tar_name], cfg),
                                cwd=stage_dir, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=900,
                            )
                            if res_pack2.returncode != 0:
                                raise Exception(f"Lỗi thêm files.zip vào snapshot: {res_pack2.stderr.decode(errors='ignore')[:300]}")
                    else:
                        with zipfile.ZipFile(arch_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=c_lvl) as zout:
                            for p_item in ["manifest.json", "meta", "databases"]:
                                full_item = os.path.join(stage_dir, p_item)
                                if os.path.isfile(full_item):
                                    zout.write(full_item, p_item)
                                elif os.path.isdir(full_item):
                                    for r_d, _, f_d in os.walk(full_item):
                                        for fn in f_d:
                                            fp = os.path.join(r_d, fn)
                                            zout.write(fp, os.path.relpath(fp, stage_dir).replace("\\", "/"))
                            if files_available:
                                zout.write(files_tar, files_tar_name, compress_type=zipfile.ZIP_STORED)
                else:
                    tar_pack_base = ["sudo", "tar"]
                    if c_algo == "zstd":
                        tar_pack_base.extend(["-I", "zstd -1 -T0"])
                    pack_cmd = build_cgroup_cmd(
                        tar_pack_base + ["-cf", arch_path, "-C", stage_dir] + pack_items,
                        cfg,
                    )
                    res_pack = subprocess.run(pack_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=900)
                    if res_pack.returncode != 0:
                        raise Exception(f"Lỗi đóng gói snapshot: {res_pack.stderr.decode(errors='ignore')[:300]}")
                if created_by_role != "admin":
                    subprocess.run(["sudo", "chown", f"{isolated_user}:{isolated_user}", arch_path], check=False)
                    subprocess.run(["sudo", "chmod", "640", arch_path], check=False)

                f_size = os.path.getsize(arch_path) if os.path.exists(arch_path) else 0

                sc_path = arch_path + ".meta.json"
                sc_payload = {
                    "format": "presspanel_backup_meta_v1",
                    "domain_name": domain_name,
                    "isolated_user": isolated_user,
                    "owner_username": owner_username,
                    "backup_type": actual_type,
                    "chain_id": chain_id,
                    "schedule_id": sched_id,
                    "inc_index": inc_index,
                    "compression": c_algo,
                    "archive_filename": arch_name,
                    "file_size_bytes": f_size,
                    "created_at": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                    "manifest": manifest,
                }
                try:
                    with open(sc_path, "w", encoding="utf-8") as sf:
                        json.dump(sc_payload, sf, ensure_ascii=False, indent=2)
                except Exception:
                    sc_path = ""

                # Dọn file files.tar.* tạm trong stage_dir sau khi đã pack
                if files_tar and os.path.exists(files_tar):
                    try:
                        os.remove(files_tar)
                    except Exception:
                        subprocess.run(["sudo", "rm", "-f", files_tar], check=False)

                built = {
                    "local_archive": arch_path,
                    "backup_filename": arch_name,
                    "sidecar_path": sc_path,
                    "file_size": f_size,
                    "manifest_str": json.dumps(manifest, ensure_ascii=False),
                    "comp_algo": c_algo,
                }
                archive_cache[cache_key] = built
                return built

            # 8. Upload / Lưu lên 1 hoặc nhiều Destinations
            await _notify_step(step_cb, "Tải lên Destination", 75)
            loop = asyncio.get_event_loop()
            uploaded_results: List[Dict[str, Any]] = []

            for idx_d, entry in enumerate(dest_entries):
                did = entry["did"]
                dest_info = entry["dest_info"]
                d_comp = entry["comp_algo"]
                d_lvl = entry["comp_lvl"]

                if d_comp == "uncompressed":
                    # Chế độ KHÔNG NÉN: đẩy trực tiếp thư mục meta/databases/files sang Destination (không tạo .tar/.tar.gz tạm)
                    snap_folder = f"snap_{tag}_{timestamp}"
                    snap_rel = f"{rel_subfolder}/{snap_folder}"
                    d_name = dest_info["name"] if dest_info else "Local Storage"
                    d_stype = dest_info["storage_type"] if dest_info else "local"
                    await _notify_step(step_cb, f"Đồng bộ trực tiếp lên {d_name} ({idx_d+1}/{len(dest_entries)})", 78 + min(18, idx_d * 5))
                    if run_logger:
                        run_logger.info(f"[{domain_name}] Đang đồng bộ KHÔNG NÉN tới '{d_name}' ({d_stype})...")

                    # Ghi sidecar backup.meta.json vào stage_dir
                    sc_payload = {
                        "format": "presspanel_backup_meta_v1",
                        "archive_format": "uncompressed",
                        "domain_name": domain_name,
                        "isolated_user": isolated_user,
                        "owner_username": owner_username,
                        "backup_type": actual_type,
                        "chain_id": chain_id,
                        "schedule_id": sched_id,
                        "inc_index": inc_index,
                        "compression": "uncompressed",
                        "archive_filename": snap_folder,
                        "created_at": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                        "manifest": manifest,
                    }
                    with open(os.path.join(stage_dir, "backup.meta.json"), "w", encoding="utf-8") as sf:
                        json.dump(sc_payload, sf, ensure_ascii=False, indent=2)

                    if did == 0:
                        base_local = f"/home/{isolated_user}/backups" if created_by_role != "admin" else BACKUP_LOCAL_DIR
                        provider = get_provider("local", {"local_path": base_local})
                    else:
                        provider = get_provider(dest_info["storage_type"], dest_info["config"])
                        if hasattr(provider, "ensure_remote_rsync"):
                            await _notify_step(step_cb, f"Kiểm tra & cài đặt rsync trên {dest_info['name']}", 76)
                            rs_info = await loop.run_in_executor(None, provider.ensure_remote_rsync)
                            if run_logger:
                                if rs_info.get("installed_now"):
                                    run_logger.info(f"[{domain_name}] Đã tự động cài đặt rsync trên máy chủ đích {rs_info.get('host', '')} ({rs_info.get('version', '')})")
                                else:
                                    run_logger.info(f"[{domain_name}] Máy chủ đích {rs_info.get('host', '')} đã có sẵn rsync ({rs_info.get('version', '')})")

                    t_up0 = time.monotonic()
                    up_meta = await loop.run_in_executor(
                        None,
                        lambda p=provider, sr=snap_rel: p.upload_directory(stage_dir, sr, cgroup_cfg=cfg),
                    )
                    up_files = {"bytes_transferred": 0}
                    if has_files_dir:
                        up_files = await loop.run_in_executor(
                            None,
                            lambda p=provider, sr=f"{snap_rel}/files": p.upload_directory(
                                doc_root, sr, exclude_patterns=excl_patterns, cgroup_cfg=cfg
                            ),
                        )
                    t_up_sec = max(0.001, time.monotonic() - t_up0)

                    if did == 0 and created_by_role != "admin":
                        subprocess.run(["sudo", "chown", "-R", f"{isolated_user}:{isolated_user}", f"/home/{isolated_user}/backups"], check=False)

                    est_size = int(up_meta.get("bytes_transferred", 0)) + int(up_files.get("bytes_transferred", 0))
                    if did > 0:
                        real_up = round((est_size / (1024 * 1024)) / t_up_sec, 2) if est_size >= 5 * 1024 * 1024 else None
                        try:
                            if await _should_run_speed_probe(db, did):
                                b_res = await loop.run_in_executor(None, lambda p=provider: p.benchmark_speed(100 * 1024 * 1024))
                                up_m = real_up if real_up else b_res.get("upload_mbps", 0)
                                dl_m = b_res.get("download_mbps", 0)
                                lat_m = b_res.get("latency_ms")
                                await update_destination_speed(db, did, upload_mbps=up_m, download_mbps=dl_m, latency_ms=lat_m)
                                if run_logger:
                                    run_logger.info(f"[{domain_name}] Tốc độ '{dest_info['name']}' (100MB): ↑ {up_m} MB/s · ↓ {dl_m} MB/s")
                            elif real_up:
                                lat_m = await loop.run_in_executor(None, provider.measure_latency_ms)
                                await update_destination_speed(db, did, upload_mbps=real_up, latency_ms=lat_m)
                        except Exception:
                            if real_up:
                                await update_destination_speed(db, did, upload_mbps=real_up)
                    if d_stype == "local":
                        snap_local_path = up_meta.get("file_id") or ""
                        if est_size <= 0 and snap_local_path and os.path.isdir(snap_local_path):
                            try:
                                r_du = subprocess.run(["sudo", "du", "-sb", snap_local_path], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=30)
                                if r_du.returncode == 0 and r_du.stdout.strip():
                                    est_size = int(r_du.stdout.strip().split()[0])
                            except Exception:
                                pass
                        uploaded_results.append({
                            "destination_id": did,
                            "storage_type": "local",
                            "file_path": snap_local_path,
                            "remote_file_id": None,
                            "file_size": est_size,
                            "manifest_str": manifest_str,
                            "compression": "uncompressed",
                        })
                    else:
                        uploaded_results.append({
                            "destination_id": did,
                            "storage_type": d_stype,
                            "file_path": "",
                            "remote_file_id": snap_rel,
                            "file_size": est_size,
                            "manifest_str": manifest_str,
                            "compression": "uncompressed",
                        })
                    continue

                # Chế độ NÉN (gzip / pigz / zstd / none)
                arch_info = await _get_or_build_archive(d_comp, d_lvl)
                local_archive = arch_info["local_archive"]
                b_filename = arch_info["backup_filename"]
                sidecar_path = arch_info["sidecar_path"]
                d_file_size = arch_info["file_size"]
                d_manifest_str = arch_info["manifest_str"]

                if did == 0:
                    if created_by_role != "admin":
                        user_bk_root = f"/home/{isolated_user}/backups"
                        dst_dir = os.path.join(user_bk_root, rel_subfolder)
                        subprocess.run(["sudo", "mkdir", "-p", dst_dir], check=False)
                        dst_file = os.path.join(dst_dir, b_filename)
                        subprocess.run(["sudo", "cp", "-f", local_archive, dst_file], check=False)
                        if sidecar_path and os.path.exists(sidecar_path):
                            subprocess.run(["sudo", "cp", "-f", sidecar_path, dst_file + ".meta.json"], check=False)
                        subprocess.run(["sudo", "chown", "-R", f"{isolated_user}:{isolated_user}", user_bk_root], check=False)
                        subprocess.run(["sudo", "chmod", "640", dst_file], check=False)
                    else:
                        dst_dir = os.path.join(BACKUP_LOCAL_DIR, rel_subfolder)
                        os.makedirs(dst_dir, exist_ok=True)
                        dst_file = os.path.join(dst_dir, b_filename)
                        shutil.copy2(local_archive, dst_file)
                        if sidecar_path and os.path.exists(sidecar_path):
                            shutil.copy2(sidecar_path, dst_file + ".meta.json")
                    uploaded_results.append({
                        "destination_id": 0,
                        "storage_type": "local",
                        "file_path": dst_file,
                        "remote_file_id": None,
                        "file_size": d_file_size,
                        "manifest_str": d_manifest_str,
                        "compression": d_comp,
                    })
                    continue

                await _notify_step(step_cb, f"Đang tải lên {dest_info['name']} ({idx_d+1}/{len(dest_entries)})", 78 + min(18, idx_d * 5))
                if run_logger:
                    run_logger.info(f"[{domain_name}] Đang lưu tới Destination '{dest_info['name']}' ({dest_info['storage_type']})...")

                provider = get_provider(dest_info["storage_type"], dest_info["config"])
                if hasattr(provider, "ensure_remote_rsync"):
                    await _notify_step(step_cb, f"Kiểm tra & cài đặt rsync trên {dest_info['name']}", 76)
                    rs_info = await loop.run_in_executor(None, provider.ensure_remote_rsync)
                    if run_logger:
                        if rs_info.get("installed_now"):
                            run_logger.info(f"[{domain_name}] Đã tự động cài đặt rsync trên máy chủ đích {rs_info.get('host', '')} ({rs_info.get('version', '')})")
                        else:
                            run_logger.info(f"[{domain_name}] Máy chủ đích {rs_info.get('host', '')} đã có sẵn rsync ({rs_info.get('version', '')})")
                t_up0 = time.monotonic()
                up_res = await loop.run_in_executor(
                    None,
                    lambda p=provider, la=local_archive, fn=b_filename: p.upload_file(la, fn, rel_subfolder, cgroup_cfg=cfg),
                )
                t_up_sec = max(0.001, time.monotonic() - t_up0)
                real_up = round((d_file_size / (1024 * 1024)) / t_up_sec, 2) if d_file_size >= 5 * 1024 * 1024 else None
                try:
                    if await _should_run_speed_probe(db, did):
                        b_res = await loop.run_in_executor(None, lambda p=provider: p.benchmark_speed(100 * 1024 * 1024))
                        up_m = real_up if real_up else b_res.get("upload_mbps", 0)
                        dl_m = b_res.get("download_mbps", 0)
                        lat_m = b_res.get("latency_ms")
                        await update_destination_speed(db, did, upload_mbps=up_m, download_mbps=dl_m, latency_ms=lat_m)
                        if run_logger:
                            run_logger.info(f"[{domain_name}] Tốc độ '{dest_info['name']}' (100MB): ↑ {up_m} MB/s · ↓ {dl_m} MB/s")
                    elif real_up:
                        lat_m = await loop.run_in_executor(None, provider.measure_latency_ms)
                        await update_destination_speed(db, did, upload_mbps=real_up, latency_ms=lat_m)
                except Exception:
                    if real_up:
                        await update_destination_speed(db, did, upload_mbps=real_up)
                if sidecar_path and os.path.exists(sidecar_path):
                    try:
                        await loop.run_in_executor(
                            None,
                            lambda p=provider, sp=sidecar_path, fn=b_filename + ".meta.json": p.upload_file(sp, fn, rel_subfolder, cgroup_cfg=cfg),
                        )
                    except Exception as me:
                        if run_logger:
                            run_logger.warn(f"[{domain_name}] Không upload được sidecar meta: {me}")

                if dest_info["storage_type"] == "local":
                    uploaded_results.append({
                        "destination_id": did,
                        "storage_type": "local",
                        "file_path": up_res.get("file_id") or "",
                        "remote_file_id": None,
                        "file_size": d_file_size,
                        "manifest_str": d_manifest_str,
                        "compression": d_comp,
                    })
                else:
                    uploaded_results.append({
                        "destination_id": did,
                        "storage_type": dest_info["storage_type"],
                        "file_path": "",
                        "remote_file_id": up_res.get("file_id") or "",
                        "file_size": d_file_size,
                        "manifest_str": d_manifest_str,
                        "compression": d_comp,
                    })

            # 9. Lưu file .snar mới sau khi upload tất cả Destinations thành công, rồi cập nhật DB
            if produced_snar_path and snar_final_path and os.path.exists(produced_snar_path):
                subprocess.run(["sudo", "cp", "-f", produced_snar_path, snar_final_path], check=False)
                subprocess.run(["sudo", "chown", "presspanel:presspanel", snar_final_path], check=False)

            first_res = uploaded_results[0]
            file_size = first_res["file_size"]
            primary_storage_type = first_res["storage_type"]
            primary_remote_id = first_res["remote_file_id"]
            await db.execute(
                """
                UPDATE backups
                SET status = 'success', file_size_bytes = ?, storage_type = ?, file_path = ?,
                    remote_file_id = ?, manifest_json = ?, destination_id = ?, compression = ?
                WHERE id = ?
                """,
                (
                    file_size,
                    primary_storage_type,
                    first_res["file_path"],
                    primary_remote_id,
                    first_res["manifest_str"],
                    first_res["destination_id"],
                    first_res["compression"],
                    backup_id,
                ),
            )

            for extra_res in uploaded_results[1:]:
                await db.execute(
                    """
                    INSERT INTO backups (
                        user_id, domain_id, backup_type, chain_id, parent_backup_id, inc_index,
                        storage_type, file_path, remote_file_id, file_size_bytes, manifest_json,
                        status, destination_id, created_by_role,
                        domain_name_snap, isolated_user_snap, owner_user_id_snap, owner_username_snap,
                        queue_run_id, compression, schedule_id, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'success', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        owner_uid, domain_id, actual_type, chain_id, parent_backup_id, inc_index,
                        extra_res["storage_type"], extra_res["file_path"], extra_res["remote_file_id"],
                        extra_res["file_size"], extra_res["manifest_str"], extra_res["destination_id"], created_by_role,
                        domain_name, isolated_user, owner_uid, owner_username,
                        queue_run_id, extra_res["compression"], sched_id, now_str,
                    ),
                )
            await db.commit()
            await _notify_step(step_cb, "Hoàn tất", 100)
            if run_logger:
                run_logger.info(f"[{domain_name}] Hoàn tất sao lưu #{backup_id} ({round(file_size / (1024 * 1024), 2)} MB)")

            # 10. Telegram alert chỉ gửi khi chạy đơn lẻ ngoài Queue (Queue Run sẽ gửi 1 thông báo tổng kết riêng)
            if not queue_run_id:
                try:
                    tmode = (cfg.get("notify_telegram_mode") or "all").lower()
                    if tmode == "all":
                        from app.services.telegram_notifier import send_telegram_alert
                        size_mb = round(file_size / (1024 * 1024), 2)
                        mode_label = "Full Backup" if actual_type == "full" else f"Lũy tiến #{inc_index}/{max_inc}"
                        asyncio.create_task(send_telegram_alert(
                            f"📦 <b>[Sao Lưu Hoàn Tất]</b>\n\n"
                            f"🌐 <b>Website:</b> <code>{domain_name}</code>\n"
                            f"🔁 <b>Chế độ:</b> <code>{mode_label}</code>\n"
                            f"💾 <b>Dung lượng:</b> <code>{size_mb} MB</code>\n"
                            f"☁️ <b>Lưu trữ:</b> <code>{primary_storage_type.upper()}</code>\n"
                            f"⚡ Tệp tin: <code>{backup_filename}</code>",
                            event_type="backup",
                        ))
                except Exception:
                    pass

            return {
                "status": "ok",
                "backup_id": backup_id,
                "backup_type": actual_type,
                "inc_index": inc_index,
                "chain_id": chain_id,
                "file_name": backup_filename,
                "size_bytes": file_size,
                "storage_type": primary_storage_type,
                "message": f"Đã tạo bản sao lưu {'Full' if actual_type == 'full' else f'Lũy tiến #{inc_index}'} ({round(file_size / (1024 * 1024), 2)} MB) cho {domain_name}!",
            }

        except Exception as e:
            logger.error(f"Lỗi tạo bản sao lưu cho {domain_name}: {e}")
            await db.execute("UPDATE backups SET status = 'failed', error_msg = ? WHERE id = ?", (str(e)[:500], backup_id))
            await db.commit()
            if os.path.exists(local_archive):
                try:
                    os.remove(local_archive)
                except Exception:
                    pass
            return {"status": "error", "message": f"Sao lưu thất bại: {str(e)}"}
        finally:
            subprocess.run(["sudo", "rm", "-rf", stage_dir, out_tmp_dir], check=False)
    finally:
        await db.close()


async def update_destination_speed(
    db,
    dest_id: int,
    upload_mbps: Optional[float] = None,
    download_mbps: Optional[float] = None,
    latency_ms: Optional[float] = None,
):
    """Lưu thông số tốc độ upload / download / latency cho Destination."""
    if not dest_id or int(dest_id) <= 0:
        return
    try:
        sets = ["speed_tested_at = datetime('now', 'localtime')"]
        vals: List[Any] = []
        if upload_mbps is not None:
            sets.append("speed_upload_mbps = ?")
            vals.append(round(float(upload_mbps), 2))
        if download_mbps is not None:
            sets.append("speed_download_mbps = ?")
            vals.append(round(float(download_mbps), 2))
        if latency_ms is not None:
            sets.append("latency_ms = ?")
            vals.append(round(float(latency_ms), 1))
        vals.append(int(dest_id))
        await db.execute(f"UPDATE backup_destinations SET {', '.join(sets)} WHERE id = ?", vals)
        await db.commit()
    except Exception:
        pass


async def _should_run_speed_probe(db, dest_id: int, min_interval_sec: int = 300) -> bool:
    """Chỉ chạy probe 100MB nếu Destination chưa từng đo hoặc lần đo gần nhất đã quá min_interval_sec."""
    if not dest_id or int(dest_id) <= 0:
        return False
    try:
        c = await db.execute(
            "SELECT speed_tested_at, COALESCE(speed_download_mbps, 0) as dl FROM backup_destinations WHERE id = ?",
            (int(dest_id),),
        )
        r = await c.fetchone()
        if not r or not r["speed_tested_at"] or float(r["dl"] or 0) <= 0:
            return True
        tested_dt = datetime.datetime.strptime(str(r["speed_tested_at"]).strip(), "%Y-%m-%d %H:%M:%S")
        return (datetime.datetime.now() - tested_dt).total_seconds() >= min_interval_sec
    except Exception:
        return True


async def _find_sibling_backup_copies(db, backup_row: dict) -> List[Dict[str, Any]]:
    """
    Tìm bản sao lưu chính kèm toàn bộ bản sao dự phòng cùng snapshot trên các Destination khác,
    sắp xếp ưu tiên: Local còn tồn tại trên đĩa -> Destination đang active -> Tốc độ download cao nhất.
    """
    bid = int(backup_row["id"])
    qrid = backup_row.get("queue_run_id")
    dom_id = int(backup_row.get("domain_id") or 0)
    created_at = backup_row.get("created_at") or ""
    chain_id = backup_row.get("chain_id") or ""
    inc_idx = int(backup_row.get("inc_index") or 0)
    btype = backup_row.get("backup_type") or "full"

    sql = """
        SELECT b.*, COALESCE(bd.speed_download_mbps, 0) as dest_dl_mbps,
               COALESCE(bd.status, 'active') as dest_status,
               COALESCE(bd.name, b.storage_type) as dest_name
        FROM backups b
        LEFT JOIN backup_destinations bd ON b.destination_id = bd.id
        WHERE COALESCE(b.domain_id, 0) = ? AND b.created_at = ? AND COALESCE(b.chain_id, '') = ?
              AND COALESCE(b.inc_index, 0) = ? AND COALESCE(b.backup_type, 'full') = ?
              AND b.status = 'success'
    """
    params: List[Any] = [dom_id, created_at, chain_id, inc_idx, btype]
    if qrid:
        sql += " AND COALESCE(b.queue_run_id, 0) = ?"
        params.append(int(qrid))

    cur = await db.execute(sql, params)
    siblings = [dict(r) for r in await cur.fetchall()]
    others = [s for s in siblings if int(s["id"]) != bid]
    others.sort(
        key=lambda s: (
            0 if ((s.get("storage_type") or "") == "local" and s.get("file_path") and os.path.exists(s.get("file_path") or "")) else 1,
            0 if (s.get("dest_status") or "active") != "error" else 1,
            -float(s.get("dest_dl_mbps") or 0.0),
            int(s["id"]),
        )
    )
    return [backup_row] + others


async def _fetch_archive_for_single_row(db, row: dict, tmp_dir: str) -> str:
    fp = row.get("file_path") or ""
    if fp and os.path.isfile(fp) and os.path.getsize(fp) > 0:
        return fp
    remote_id = row.get("remote_file_id") or ""
    dest_id = int(row.get("destination_id") or 0)
    if remote_id and dest_id > 0:
        dest_info = await _get_destination_row(db, dest_id)
        if not dest_info:
            raise Exception(f"Không tìm thấy Destination #{dest_id}!")
        provider = get_provider(dest_info["storage_type"], dest_info["config"])
        comp_hint = (row.get("compression") or "").lower()
        dl_ext = ".zip" if (str(remote_id).endswith(".zip") or comp_hint == "zip") else (".tar.zst" if (str(remote_id).endswith(".tar.zst") or comp_hint == "zstd") else ".tar.gz")
        local_dl = os.path.join(tmp_dir, f"dl_{row['id']}{dl_ext}")
        loop = asyncio.get_event_loop()
        ok = await loop.run_in_executor(None, provider.download_file, remote_id, local_dl)
        if ok and os.path.isfile(local_dl) and os.path.getsize(local_dl) > 0:
            return local_dl
        raise Exception(f"Tải tệp từ Destination #{dest_id} thất bại hoặc tệp rỗng!")
    raise Exception(f"Tệp sao lưu #{row['id']} không tồn tại ở Local lẫn Cloud!")


async def _ensure_archive_available(db, backup_row: dict, tmp_dir: str, run_logger: Optional[RunLogger] = None) -> str:
    """Đảm bảo file archive có sẵn trên đĩa; tự động fallback sang bản sao có tốc độ cao nhất nếu bản chính lỗi/mất."""
    candidates = await _find_sibling_backup_copies(db, backup_row)
    last_err = None
    for idx, cand in enumerate(candidates):
        if (cand.get("compression") or "").lower() == "uncompressed":
            continue
        try:
            res_path = await _fetch_archive_for_single_row(db, cand, tmp_dir)
            if idx > 0 and run_logger:
                run_logger.info(f"Đã tự động chuyển sang bản sao dự phòng #{cand['id']} ({cand.get('dest_name') or cand.get('storage_type')}, ↓ {cand.get('dest_dl_mbps') or 0} MB/s).")
            return res_path
        except Exception as e:
            last_err = e
            if run_logger and idx < len(candidates) - 1:
                run_logger.warn(f"Bản sao lưu #{cand['id']} không khả dụng ({e}), đang thử Destination dự phòng tiếp theo...")
    raise Exception(str(last_err or f"Tệp sao lưu #{backup_row['id']} không tồn tại ở Local lẫn Cloud!"))


def _is_zstd_file(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(4) == b"\x28\xb5\x2f\xfd"
    except Exception:
        return False


def _safe_extract_tar(tar_path: str, dest_dir: str, is_gzip: bool = False):
    mode = "r:gz" if is_gzip else "r:*"
    base_real = os.path.realpath(dest_dir)
    with tarfile.open(tar_path, mode) as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk():
                continue
            target_path = os.path.realpath(os.path.join(base_real, member.name))
            if not target_path.startswith(base_real + os.sep) and target_path != base_real:
                raise Exception("Phát hiện đường dẫn không hợp lệ trong tệp sao lưu (Tar Slip)!")
        tf.extractall(path=dest_dir)


def _safe_extract_archive(archive_path: str, dest_dir: str):
    if zipfile.is_zipfile(archive_path):
        base_real = os.path.realpath(dest_dir)
        with zipfile.ZipFile(archive_path, "r") as zf:
            for member in zf.infolist():
                target_path = os.path.realpath(os.path.join(base_real, member.filename))
                if not target_path.startswith(base_real + os.sep) and target_path != base_real:
                    raise Exception("Phát hiện đường dẫn không hợp lệ trong tệp sao lưu (Zip Slip)!")
            zf.extractall(path=dest_dir)
    elif _is_zstd_file(archive_path):
        r = subprocess.run(["tar", "-I", "zstd -d", "-xf", archive_path, "-C", dest_dir], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
        if r.returncode != 0:
            raise Exception(f"Lỗi giải nén snapshot .tar.zst: {r.stderr.decode(errors='ignore')[:300]}")
    else:
        _safe_extract_tar(archive_path, dest_dir)


async def restore_website_backup(
    backup_id: int,
    components: Optional[List[str]] = None,
    selected_databases: Optional[List[str]] = None,
    selected_db_users: Optional[List[str]] = None,
    selected_paths: Optional[List[str]] = None,
    selected_crons: Optional[List[Dict[str, Any]]] = None,
    clean_files: bool = False,
    target_user_id: Optional[int] = None,
    run_logger: Optional[RunLogger] = None,
    step_cb=None,
    cancel_event: Optional[asyncio.Event] = None,
) -> Dict[str, Any]:
    """
    Khôi phục toàn bộ hoặc từng phần (Granular Restore kiểu JetBackup).
    Hỗ trợ khôi phục website đã xóa / từ server khác và chuyển Hosting User (Owner).
    """
    db = await get_db_connection()
    await ensure_backup_schema(db)
    cfg = await get_backup_settings(db)
    temp_base = cfg.get("temp_dir") or "/tmp"
    os.makedirs(temp_base, exist_ok=True)
    tmp_work = tempfile.mkdtemp(prefix=f"pp_restore_{backup_id}_", dir=temp_base)

    try:
        cur = await db.execute(
            """
            SELECT b.*, d.domain_name as live_domain_name, d.user_id as domain_owner_id,
                   d.document_root as live_doc_root, d.webserver as live_webserver, d.php_version as live_php_version
            FROM backups b
            LEFT JOIN domains d ON b.domain_id = d.id
            WHERE b.id = ?
            """,
            (backup_id,),
        )
        bk = await cur.fetchone()
        if not bk:
            return {"status": "error", "message": "Không tìm thấy bản sao lưu!"}
        bk_dict = dict(bk)

        comps = set(c.strip().lower() for c in (components or ["all"]) if c)
        if "all" in comps or not comps:
            comps = {"package_config", "domain_config", "files", "databases", "db_users", "certificates", "crons"}

        await _notify_step(step_cb, "Tải & giải nén gói sao lưu", 15)
        extract_target = os.path.join(tmp_work, "target")
        os.makedirs(extract_target, exist_ok=True)
        candidates = await _find_sibling_backup_copies(db, bk_dict)
        loaded_ok = False
        last_restore_err = None
        for idx_c, cand in enumerate(candidates):
            shutil.rmtree(extract_target, ignore_errors=True)
            os.makedirs(extract_target, exist_ok=True)
            try:
                if (cand.get("compression") or "").lower() == "uncompressed":
                    fp_dir = cand.get("file_path") or ""
                    if fp_dir and os.path.isdir(fp_dir):
                        for sub_name in ("manifest.json", "meta", "databases"):
                            src_p = os.path.join(fp_dir, sub_name)
                            dst_p = os.path.join(extract_target, sub_name)
                            if os.path.isdir(src_p):
                                shutil.copytree(src_p, dst_p, dirs_exist_ok=True)
                            elif os.path.isfile(src_p):
                                shutil.copy2(src_p, dst_p)
                    else:
                        dest_id = int(cand.get("destination_id") or 0)
                        dest_info = await _get_destination_row(db, dest_id) if dest_id > 0 else None
                        if not dest_info:
                            raise Exception(f"Không tìm thấy Destination #{dest_id}!")
                        provider = get_provider(dest_info["storage_type"], dest_info["config"])
                        src_rel = cand.get("remote_file_id") or fp_dir
                        loop = asyncio.get_event_loop()
                        for sub_dir in ("meta", "databases"):
                            await loop.run_in_executor(
                                None,
                                lambda p=provider, sr=f"{src_rel}/{sub_dir}", dst=os.path.join(extract_target, sub_dir): p.download_directory(sr, dst, cgroup_cfg=cfg),
                            )
                        try:
                            await loop.run_in_executor(
                                None,
                                lambda p=provider, sr=f"{src_rel}/manifest.json", dst=os.path.join(extract_target, "manifest.json"): p.download_file(sr, dst, cgroup_cfg=cfg),
                            )
                        except Exception:
                            pass
                    if not os.path.exists(os.path.join(extract_target, "manifest.json")) and not os.path.isdir(os.path.join(extract_target, "meta")):
                        raise Exception(f"Thư mục sao lưu không nén #{cand['id']} bị thiếu hoặc trống!")
                else:
                    cand_archive = await _fetch_archive_for_single_row(db, cand, tmp_work)
                    _safe_extract_archive(cand_archive, extract_target)
                    target_archive = cand_archive
                if idx_c > 0 and run_logger:
                    run_logger.info(f"[{cand.get('domain_name_snap') or 'Website'}] Đã tự động fallback khôi phục từ bản sao #{cand['id']} ({cand.get('dest_name') or cand.get('storage_type')}, ↓ {cand.get('dest_dl_mbps') or 0} MB/s).")
                bk_dict = cand
                loaded_ok = True
                break
            except Exception as ce:
                last_restore_err = ce
                if run_logger and idx_c < len(candidates) - 1:
                    run_logger.warn(f"Không thể đọc bản sao #{cand['id']} ({ce}), đang thử Destination dự phòng nhanh nhất...")
        if not loaded_ok:
            raise Exception(str(last_restore_err or "Không thể tải hoặc giải nén bản sao lưu từ bất kỳ Destination nào!"))

        is_v2 = os.path.exists(os.path.join(extract_target, "manifest.json"))
        restored_summary = []

        # Đọc metadata từ gói sao lưu (phòng trường hợp website đã bị xóa khỏi server)
        dom_cfg_data: Dict[str, Any] = {}
        pkg_cfg_data: Dict[str, Any] = {}
        if is_v2:
            dc_path = os.path.join(extract_target, "meta", "domain_config.json")
            pk_path = os.path.join(extract_target, "meta", "package_config.json")
            if os.path.exists(dc_path):
                try:
                    with open(dc_path, "r", encoding="utf-8") as f:
                        dom_cfg_data = json.load(f)
                except Exception:
                    pass
            if os.path.exists(pk_path):
                try:
                    with open(pk_path, "r", encoding="utf-8") as f:
                        pkg_cfg_data = json.load(f)
                except Exception:
                    pass

        domain_id = bk_dict.get("domain_id")
        domain_name = bk_dict.get("live_domain_name") or dom_cfg_data.get("domain_name") or bk_dict.get("domain_name_snap") or ""
        if not domain_name:
            return {"status": "error", "message": "Không xác định được tên miền của bản sao lưu!"}
        isolated_user = bk_dict.get("isolated_user_snap") or _domain_to_linux_user(domain_name)
        doc_root = bk_dict.get("live_doc_root") or dom_cfg_data.get("document_root") or f"/home/{isolated_user}/public_html"
        webserver = bk_dict.get("live_webserver") or dom_cfg_data.get("webserver") or "ols"
        php_ver = bk_dict.get("live_php_version") or dom_cfg_data.get("php_version") or "8.2"

        if run_logger:
            run_logger.info(f"[{domain_name}] Bắt đầu khôi phục từ Backup #{backup_id} (Target Owner: {target_user_id or 'giữ nguyên'})")

        # Xử lý Case A: Website chưa tồn tại trên server (bị xóa hoặc reindex từ server khác)
        if not domain_id or not bk_dict.get("live_domain_name"):
            await _notify_step(step_cb, "Tái tạo tài khoản Website mới", 25)
            resolved_uid = None
            if target_user_id and int(target_user_id) > 0:
                resolved_uid = int(target_user_id)
            else:
                cand_uid = int(bk_dict.get("owner_user_id_snap") or bk_dict.get("user_id") or 0)
                if cand_uid > 0:
                    c_u = await db.execute("SELECT id FROM users WHERE id = ?", (cand_uid,))
                    if await c_u.fetchone():
                        resolved_uid = cand_uid
            if not resolved_uid:
                c_adm = await db.execute("SELECT id FROM users WHERE role = 'admin' ORDER BY id ASC LIMIT 1")
                adm_r = await c_adm.fetchone()
                resolved_uid = int(adm_r["id"]) if adm_r else 1

            # Đảm bảo Linux user & document_root tồn tại
            chk_id = subprocess.run(["id", isolated_user], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if chk_id.returncode != 0:
                subprocess.run(["sudo", "useradd", "-m", "-s", "/bin/bash", isolated_user], check=False)
            subprocess.run(["sudo", "mkdir", "-p", doc_root], check=False)
            subprocess.run(["sudo", "chown", "-R", f"{isolated_user}:{isolated_user}", doc_root], check=False)

            c_dcols = await db.execute("PRAGMA table_info(domains)")
            d_cols = {r[1] for r in await c_dcols.fetchall()}
            ins_cols = ["user_id", "domain_name", "document_root", "webserver", "php_version", "status"]
            ins_vals: List[Any] = [resolved_uid, domain_name, doc_root, webserver, php_ver, "active"]
            for opt_k, opt_v in [
                ("ssl_enabled", dom_cfg_data.get("ssl_enabled", 0)),
                ("cpu_pct", pkg_cfg_data.get("cpu_pct", 100)),
                ("mem_mb", pkg_cfg_data.get("mem_mb", 1024)),
                ("disk_mb", pkg_cfg_data.get("disk_mb", 5120)),
                ("io_weight", pkg_cfg_data.get("io_weight", 100)),
                ("pids_max", pkg_cfg_data.get("pids_max", 100)),
            ]:
                if opt_k in d_cols and opt_v is not None:
                    ins_cols.append(opt_k)
                    ins_vals.append(opt_v)
            placeholders = ", ".join(["?"] * len(ins_cols))
            c_ins = await db.execute(f"INSERT INTO domains ({', '.join(ins_cols)}) VALUES ({placeholders})", ins_vals)
            domain_id = c_ins.lastrowid
            await db.execute(
                "UPDATE backups SET domain_id = ?, user_id = ? WHERE id = ? OR (domain_id IS NULL AND domain_name_snap = ?)",
                (domain_id, resolved_uid, backup_id, domain_name),
            )
            await db.commit()
            bk_dict["domain_id"] = domain_id
            bk_dict["user_id"] = resolved_uid
            bk_dict["webserver"] = webserver
            restored_summary.append(f"Tái tạo Website {domain_name} (Owner #{resolved_uid})")

            # Sync cgroup cho user mới tạo
            try:
                from app.executor.gatekeeper import run_gatekeeper
                await run_gatekeeper(
                    "cgroup", "set-user", "1", isolated_user,
                    str(pkg_cfg_data.get("cpu_pct") or 100),
                    str(pkg_cfg_data.get("mem_mb") or 1024),
                    str(pkg_cfg_data.get("io_weight") or 100),
                    str(pkg_cfg_data.get("pids_max") or 100),
                )
            except Exception:
                pass
        else:
            bk_dict["webserver"] = webserver
            # Case B: Website đã tồn tại — kiểm tra nếu Admin muốn chuyển Hosting User (Owner)
            cur_owner = int(bk_dict.get("domain_owner_id") or bk_dict.get("user_id") or 0)
            if target_user_id and int(target_user_id) > 0 and int(target_user_id) != cur_owner:
                new_uid = int(target_user_id)
                await db.execute("UPDATE domains SET user_id = ? WHERE id = ?", (new_uid, domain_id))
                await db.execute("UPDATE backups SET user_id = ? WHERE domain_id = ?", (new_uid, domain_id))
                await db.commit()
                bk_dict["user_id"] = new_uid
                restored_summary.append(f"Chuyển Owner sang User #{new_uid}")
                try:
                    from app.executor.gatekeeper import run_gatekeeper
                    await run_gatekeeper(
                        "cgroup", "set-user", "1", isolated_user,
                        str(pkg_cfg_data.get("cpu_pct") or 100),
                        str(pkg_cfg_data.get("mem_mb") or 1024),
                        str(pkg_cfg_data.get("io_weight") or 100),
                        str(pkg_cfg_data.get("pids_max") or 100),
                    )
                except Exception:
                    pass

        # ------------------------------------------------------------------
        # 1. KHÔI PHỤC CẤU HÌNH GÓI (package_config)
        # ------------------------------------------------------------------
        if "package_config" in comps and is_v2:
            pkg_file = os.path.join(extract_target, "meta", "package_config.json")
            if os.path.exists(pkg_file):
                with open(pkg_file, "r", encoding="utf-8") as f:
                    pkg_cfg = json.load(f)
                c_cols = await db.execute("PRAGMA table_info(domains)")
                d_cols = {r[1] for r in await c_cols.fetchall()}
                updates = []
                vals = []
                for k in ("package_id", "cpu_pct", "mem_mb", "disk_mb", "io_weight", "pids_max", "io_mbps", "iops_limit", "inode_limit", "max_databases"):
                    if k in d_cols and k in pkg_cfg:
                        updates.append(f"{k} = ?")
                        vals.append(pkg_cfg[k])
                if updates:
                    vals.append(domain_id)
                    await db.execute(f"UPDATE domains SET {', '.join(updates)} WHERE id = ?", vals)
                    await db.commit()
                    restored_summary.append("Cấu hình gói & giới hạn tài nguyên")

        # ------------------------------------------------------------------
        # 2. KHÔI PHỤC CẤU HÌNH TÊN MIỀN (Lưu backup -> DB -> Sync qua Rewrite Config)
        # ------------------------------------------------------------------
        if "domain_config" in comps and is_v2:
            dom_file = os.path.join(extract_target, "meta", "domain_config.json")
            if os.path.exists(dom_file):
                with open(dom_file, "r", encoding="utf-8") as f:
                    dom_cfg = json.load(f)

                from app.api.v1.domains import (
                    _ensure_domain_resource_columns,
                    apply_domain_configs_from_db,
                    detect_installed_webservers,
                )
                await _ensure_domain_resource_columns(db)

                # Fallback trích xuất rewrite_rules_json từ backup cũ nếu chưa có sẵn trong domain_config.json
                if not dom_cfg.get("rewrite_rules_json"):
                    rw_fb = {}
                    ngx_rw_fb = os.path.join(extract_target, "meta", "nginx_user_conf", f"{domain_name}.rewrite.inc")
                    if os.path.exists(ngx_rw_fb):
                        try:
                            with open(ngx_rw_fb, "r", encoding="utf-8", errors="ignore") as rwf:
                                rw_fb["nginx_rules"] = rwf.read()
                        except Exception:
                            pass
                    if rw_fb:
                        dom_cfg["rewrite_rules_json"] = json.dumps(rw_fb, ensure_ascii=False)

                c_cols = await db.execute("PRAGMA table_info(domains)")
                d_cols = {r[1] for r in await c_cols.fetchall()}
                updates = []
                vals = []
                for k in (
                    "php_version",
                    "php_extensions",
                    "php_disable_functions",
                    "php_ini_json",
                    "runtime_config_json",
                    "vhost_config_json",
                    "rewrite_rules_json",
                    "ssl_enabled",
                    "rate_limit",
                    "allow_ssh",
                ):
                    if k in d_cols and k in dom_cfg and dom_cfg[k] is not None:
                        val_k = dom_cfg[k]
                        if isinstance(val_k, (dict, list)):
                            val_k = json.dumps(val_k, ensure_ascii=False)
                        updates.append(f"{k} = ?")
                        vals.append(val_k)
                if updates:
                    vals.append(domain_id)
                    await db.execute(f"UPDATE domains SET {', '.join(updates)} WHERE id = ?", vals)
                    await db.commit()

                # Khôi phục SSL certs trước (nếu có trong backup) để Rewrite Config tự động gắn SSL
                if "certificates" in comps:
                    ssl_src_dir = os.path.join(extract_target, "meta", "ssl")
                    fc_src = os.path.join(ssl_src_dir, "fullchain.pem")
                    pk_src = os.path.join(ssl_src_dir, "privkey.pem")
                    if os.path.exists(fc_src) and os.path.exists(pk_src):
                        ssl_dst_dir = f"/etc/letsencrypt/live/{domain_name}"
                        subprocess.run(["sudo", "mkdir", "-p", ssl_dst_dir], check=False)
                        subprocess.run(["sudo", "cp", "-f", fc_src, os.path.join(ssl_dst_dir, "fullchain.pem")], check=False)
                        subprocess.run(["sudo", "cp", "-f", pk_src, os.path.join(ssl_dst_dir, "privkey.pem")], check=False)

                # Nạp lại bản ghi domain mới nhất từ DB và đồng bộ ra file config qua Rewrite Config Engine
                c_fresh = await db.execute(
                    """
                    SELECT d.*, COALESCE(u.username, 'admin') as username
                    FROM domains d
                    LEFT JOIN users u ON d.user_id = u.id
                    WHERE d.id = ?
                    """,
                    (domain_id,),
                )
                fresh_dom = await c_fresh.fetchone()
                if fresh_dom:
                    installed_ws = detect_installed_webservers()
                    active_ws = str(fresh_dom["webserver"] or dom_cfg.get("webserver") or bk_dict.get("webserver") or "ols").lower()
                    target_ws_list = [active_ws] + [w for w in installed_ws if w != active_ws]
                    await apply_domain_configs_from_db(fresh_dom, target_webservers=target_ws_list, skip_reload=False)
                    if "ols" in target_ws_list:
                        subprocess.run(["sudo", "pkill", "-9", "-u", isolated_user, "-f", "lsphp"], check=False)
                        subprocess.run(["sudo", "/usr/local/lsws/bin/lswsctrl", "restart"], check=False)
                    if "nginx" in target_ws_list:
                        subprocess.run(["sudo", "nginx", "-s", "reload"], check=False)

                restored_summary.append("Cấu hình tên miền (DB + Rewrite Config)")

        # ------------------------------------------------------------------
        # 3. KHÔI PHỤC MÃ NGUỒN / FILES (hỗ trợ chuỗi Incremental & chọn đường dẫn)
        # ------------------------------------------------------------------
        if "files" in comps:
            os.makedirs(doc_root, exist_ok=True)
            if not is_v2:
                # Tương thích bản backup cũ (v1)
                _safe_extract_tar(target_archive, doc_root, is_gzip=True)
                restored_summary.append("Mã nguồn website (v1)")
            else:
                # Tập hợp chuỗi Full (0) -> ... -> inc_index (loại trùng theo inc_index, ưu tiên cùng destination)
                chain_rows = [bk_dict]
                if bk_dict.get("chain_id") and int(bk_dict.get("inc_index") or 0) > 0:
                    c_chain = await db.execute(
                        """
                        SELECT * FROM backups
                        WHERE chain_id = ? AND inc_index <= ? AND status = 'success'
                        ORDER BY inc_index ASC, CASE WHEN destination_id = ? THEN 0 ELSE 1 END, id ASC
                        """,
                        (bk_dict["chain_id"], int(bk_dict["inc_index"]), int(bk_dict.get("destination_id") or 0)),
                    )
                    dedup_map = {}
                    for r in await c_chain.fetchall():
                        rd = dict(r)
                        idx_k = int(rd.get("inc_index") or 0)
                        if idx_k not in dedup_map:
                            dedup_map[idx_k] = rd
                    if dedup_map:
                        chain_rows = [dedup_map[k] for k in sorted(dedup_map.keys())]

                if run_logger and len(chain_rows) > 1:
                    run_logger.info(f"[{domain_name}] Khôi phục chuỗi Lũy tiến gồm {len(chain_rows)} mốc (Full -> Inc #{bk_dict.get('inc_index')}).")

                clean_paths = []
                if selected_paths:
                    for sp in selected_paths:
                        sp_clean = str(sp).strip().lstrip("/").lstrip("./")
                        if sp_clean and ".." not in sp_clean:
                            clean_paths.append(f"./{sp_clean}")

                if clean_files and not clean_paths:
                    # Xóa sạch nội dung doc_root trước khi giải nén Full
                    subprocess.run(["sudo", "find", doc_root, "-mindepth", "1", "-maxdepth", "1", "-exec", "rm", "-rf", "{}", "+"], check=False)

                for idx, step_bk in enumerate(chain_rows):
                    if (step_bk.get("compression") or "").lower() == "uncompressed":
                        step_cands = await _find_sibling_backup_copies(db, step_bk)
                        step_done = False
                        for sc in step_cands:
                            if (sc.get("compression") or "").lower() != "uncompressed":
                                continue
                            try:
                                fp_dir = sc.get("file_path") or ""
                                if fp_dir and os.path.isdir(os.path.join(fp_dir, "files")):
                                    src_files = os.path.join(fp_dir, "files")
                                    if clean_paths:
                                        for cp_rel in clean_paths:
                                            sp = os.path.join(src_files, cp_rel.lstrip("/"))
                                            dp = os.path.join(doc_root, cp_rel.lstrip("/"))
                                            if os.path.isdir(sp):
                                                subprocess.run(["sudo", "mkdir", "-p", dp], check=False)
                                                subprocess.run(["sudo", "rsync", "-a", f"{sp}/", f"{dp}/"], check=False)
                                            elif os.path.isfile(sp):
                                                subprocess.run(["sudo", "mkdir", "-p", os.path.dirname(dp)], check=False)
                                                subprocess.run(["sudo", "cp", "-a", sp, dp], check=False)
                                    else:
                                        subprocess.run(["sudo", "rsync", "-a", f"{src_files}/", f"{doc_root}/"], check=False)
                                    step_done = True
                                    break
                                else:
                                    d_id = int(sc.get("destination_id") or 0)
                                    d_info = await _get_destination_row(db, d_id) if d_id > 0 else None
                                    if d_info:
                                        prov = get_provider(d_info["storage_type"], d_info["config"])
                                        sr_root = sc.get("remote_file_id") or fp_dir
                                        loop = asyncio.get_event_loop()
                                        if clean_paths:
                                            step_dl = os.path.join(tmp_work, f"uncomp_step_{idx}")
                                            await loop.run_in_executor(
                                                None,
                                                lambda p=prov, sr=f"{sr_root}/files", dst=step_dl: p.download_directory(sr, dst, cgroup_cfg=cfg),
                                            )
                                            for cp_rel in clean_paths:
                                                sp = os.path.join(step_dl, cp_rel.lstrip("/"))
                                                dp = os.path.join(doc_root, cp_rel.lstrip("/"))
                                                if os.path.isdir(sp):
                                                    subprocess.run(["sudo", "mkdir", "-p", dp], check=False)
                                                    subprocess.run(["sudo", "rsync", "-a", f"{sp}/", f"{dp}/"], check=False)
                                                elif os.path.isfile(sp):
                                                    subprocess.run(["sudo", "mkdir", "-p", os.path.dirname(dp)], check=False)
                                                    subprocess.run(["sudo", "cp", "-a", sp, dp], check=False)
                                        else:
                                            await loop.run_in_executor(
                                                None,
                                                lambda p=prov, sr=f"{sr_root}/files", dst=doc_root: p.download_directory(sr, dst, cgroup_cfg=cfg),
                                            )
                                        step_done = True
                                        break
                            except Exception as se:
                                if run_logger:
                                    run_logger.warn(f"Khôi phục thư mục từ bản sao #{sc['id']} thất bại ({se}), thử bản dự phòng...")
                        if step_done:
                            continue

                    step_files_tar = None
                    step_algo = "gzip"
                    cands = [("files.zip", "zip"), ("files.tar.gz", "gzip"), ("files.tar.zst", "zstd"), ("files.tar", "none")]
                    if step_bk["id"] == bk_dict["id"]:
                        for cand_fn, cand_algo in cands:
                            cp = os.path.join(extract_target, cand_fn)
                            if os.path.exists(cp):
                                step_files_tar = cp
                                step_algo = cand_algo
                                break
                    else:
                        step_arch = await _ensure_archive_available(db, step_bk, tmp_work, run_logger=run_logger)
                        step_dir = os.path.join(tmp_work, f"step_{idx}")
                        os.makedirs(step_dir, exist_ok=True)
                        if zipfile.is_zipfile(step_arch):
                            try:
                                with zipfile.ZipFile(step_arch, "r") as zf:
                                    if "files.zip" in zf.namelist():
                                        zf.extract("files.zip", path=step_dir)
                                        step_files_tar = os.path.join(step_dir, "files.zip")
                                        step_algo = "zip"
                            except Exception:
                                pass
                        elif _is_zstd_file(step_arch):
                            for cand_fn, cand_algo in cands:
                                subprocess.run(["tar", "-I", "zstd -d", "-xf", step_arch, "-C", step_dir, cand_fn], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
                                cp = os.path.join(step_dir, cand_fn)
                                if os.path.exists(cp):
                                    step_files_tar = cp
                                    step_algo = cand_algo
                                    break
                        else:
                            for cand_fn, cand_algo in cands:
                                subprocess.run(["tar", "-xf", step_arch, "-C", step_dir, cand_fn], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
                                cp = os.path.join(step_dir, cand_fn)
                                if os.path.exists(cp):
                                    step_files_tar = cp
                                    step_algo = cand_algo
                                    break

                    if not step_files_tar or not os.path.exists(step_files_tar):
                        continue

                    if step_algo == "zip":
                        if shutil.which("unzip"):
                            uz_cmd = ["sudo", "unzip", "-oq", step_files_tar]
                            if clean_paths:
                                uz_cmd.extend(clean_paths)
                            uz_cmd.extend(["-d", doc_root])
                            subprocess.run(build_cgroup_cmd(uz_cmd, cfg), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=1800, check=False)
                        else:
                            with zipfile.ZipFile(step_files_tar, "r") as zf:
                                base_doc = os.path.realpath(doc_root)
                                for zi in zf.infolist():
                                    if clean_paths and not any(zi.filename == cp or zi.filename.startswith(cp.rstrip("/") + "/") for cp in clean_paths):
                                        continue
                                    tp = os.path.realpath(os.path.join(base_doc, zi.filename))
                                    if tp.startswith(base_doc + os.sep) or tp == base_doc:
                                        zf.extract(zi, path=doc_root)
                    else:
                        tar_ex = ["sudo", "tar", "--listed-incremental=/dev/null"]
                        if step_algo == "zstd":
                            tar_ex.extend(["-I", "zstd -d"])
                        elif step_algo == "gzip":
                            tar_ex.append("-z")
                        tar_ex.extend(["-xf", step_files_tar, "-C", doc_root])
                        if clean_paths:
                            tar_ex.append("--ignore-failed-read")
                            tar_ex.extend(clean_paths)
                        cmd = build_cgroup_cmd(tar_ex, cfg)
                        subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=1800, check=False)

                subprocess.run(["sudo", "chown", "-R", f"{isolated_user}:{isolated_user}", doc_root], check=False)
                if clean_paths:
                    restored_summary.append(f"Mã nguồn ({len(clean_paths)} mục đã chọn)")
                else:
                    restored_summary.append("Toàn bộ mã nguồn website")

        # ------------------------------------------------------------------
        # 4. KHÔI PHỤC CƠ SỞ DỮ LIỆU (Granular per-DB + Đồng bộ bảng databases)
        # ------------------------------------------------------------------
        if "databases" in comps:
            restored_dbs = []
            db_meta_map: Dict[str, Dict[str, str]] = {}
            meta_db_file = os.path.join(extract_target, "meta", "databases_meta.json")
            if os.path.exists(meta_db_file):
                try:
                    with open(meta_db_file, "r", encoding="utf-8") as mf:
                        for item in json.load(mf):
                            if isinstance(item, dict) and item.get("name"):
                                db_meta_map[item["name"]] = item
                except Exception:
                    pass

            # Đảm bảo bảng databases có đủ cột để INSERT đồng bộ
            c_dbcols = await db.execute("PRAGMA table_info(databases)")
            existing_db_cols = {r[1] for r in await c_dbcols.fetchall()}

            if is_v2:
                dbs_folder = os.path.join(extract_target, "databases")
                if os.path.isdir(dbs_folder):
                    wanted = set(selected_databases) if selected_databases else None
                    for fname in sorted(os.listdir(dbs_folder)):
                        if not fname.endswith(".sql.gz"):
                            continue
                        db_name = fname[:-7]
                        if wanted is not None and db_name not in wanted:
                            continue
                        if not re.match(r"^[a-zA-Z0-9_]+$", db_name):
                            continue
                        gz_path = os.path.join(dbs_folder, fname)
                        # Đảm bảo database tồn tại trong MariaDB/MySQL
                        subprocess.run(["sudo", "mysql", "-e", f"CREATE DATABASE IF NOT EXISTS `{db_name}`;"], check=False)
                        with gzip.open(gz_path, "rb") as gf:
                            sql_bytes = gf.read()
                        r_imp = subprocess.run(
                            ["sudo", "mysql", db_name],
                            input=sql_bytes,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            timeout=300,
                        )
                        if r_imp.returncode == 0:
                            restored_dbs.append(db_name)
                            # Đồng bộ lại vào bảng databases của SQLite để hiển thị trong menu Databases (không tự bịa user ảo)
                            meta_item = db_meta_map.get(db_name, {})
                            db_user = meta_item.get("db_user") or ""
                            charset = meta_item.get("charset") or "utf8mb4_unicode_ci"
                            c_chk = await db.execute("SELECT id, domain_id FROM databases WHERE db_name = ?", (db_name,))
                            chk_row = await c_chk.fetchone()
                            if not chk_row:
                                if "domain_id" in existing_db_cols and "db_type" in existing_db_cols:
                                    await db.execute(
                                        """
                                        INSERT INTO databases (user_id, db_name, db_user, db_type, domain_id, charset, description, backup_enabled)
                                        VALUES (?, ?, ?, 'mysql', ?, ?, ?, 0)
                                        """,
                                        (bk_dict["user_id"], db_name, db_user, domain_id, charset, f"Khôi phục từ backup {domain_name}"),
                                    )
                                else:
                                    await db.execute(
                                        "INSERT INTO databases (user_id, db_name, db_user) VALUES (?, ?, ?)",
                                        (bk_dict["user_id"], db_name, db_user),
                                    )
                            elif "domain_id" in existing_db_cols and not chk_row["domain_id"]:
                                await db.execute("UPDATE databases SET domain_id = ? WHERE id = ?", (domain_id, chk_row["id"]))
                            await db.commit()
            else:
                # Fallback v1
                c_wp = await db.execute("SELECT db_name FROM wp_instances WHERE domain_id = ?", (domain_id,))
                wp_db = await c_wp.fetchone()
                if wp_db and wp_db[0]:
                    sql_file = os.path.join(doc_root, f"{domain_name}_database.sql")
                    if os.path.exists(sql_file):
                        with open(sql_file, "rb") as sf:
                            subprocess.run(["sudo", "mysql", wp_db[0]], stdin=sf, timeout=180, check=False)
                        os.remove(sql_file)
                        restored_dbs.append(wp_db[0])
            if restored_dbs:
                restored_summary.append(f"Database ({', '.join(restored_dbs)})")

        # ------------------------------------------------------------------
        # 4.1. KHÔI PHỤC DB USERS (MySQL/MariaDB Users + Password như cũ & Privileges)
        # ------------------------------------------------------------------
        if ("db_users" in comps or "databases" in comps) and is_v2:
            dbu_file = os.path.join(extract_target, "meta", "db_users.json")
            if os.path.exists(dbu_file):
                with open(dbu_file, "r", encoding="utf-8") as f:
                    dbu_list = json.load(f)
                wanted_u = set(selected_db_users) if ("db_users" in comps and selected_db_users) else None
                restored_users = []
                for u_item in dbu_list:
                    uname = str(u_item.get("username") or "").strip()
                    if not uname or not re.match(r"^[a-zA-Z0-9_.-]+$", uname):
                        continue
                    if wanted_u is not None and uname not in wanted_u:
                        continue
                    create_sql = (u_item.get("create_sql") or "").strip()
                    plain_pw = u_item.get("plain_password") or ""
                    if create_sql:
                        # Xóa và tạo lại để khôi phục đúng password hash như cũ
                        subprocess.run(["sudo", "mysql", "-e", f"DROP USER IF EXISTS '{uname}'@'localhost';"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
                        r_cu = subprocess.run(["sudo", "mysql", "-e", create_sql], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
                        if r_cu.returncode != 0 and plain_pw:
                            esc_pw = plain_pw.replace("'", "\\'")
                            subprocess.run(["sudo", "mysql", "-e", f"CREATE USER IF NOT EXISTS '{uname}'@'localhost' IDENTIFIED BY '{esc_pw}';"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
                    elif plain_pw:
                        esc_pw = plain_pw.replace("'", "\\'")
                        subprocess.run(["sudo", "mysql", "-e", f"DROP USER IF EXISTS '{uname}'@'localhost'; CREATE USER '{uname}'@'localhost' IDENTIFIED BY '{esc_pw}';"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
                    else:
                        subprocess.run(["sudo", "mysql", "-e", f"CREATE USER IF NOT EXISTS '{uname}'@'localhost';"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
                    for d_grant in (u_item.get("databases") or []):
                        if re.match(r"^[a-zA-Z0-9_]+$", str(d_grant)):
                            subprocess.run(
                                ["sudo", "mysql", "-e", f"GRANT ALL PRIVILEGES ON `{d_grant}`.* TO '{uname}'@'localhost';"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
                            )
                    subprocess.run(["sudo", "mysql", "-e", "FLUSH PRIVILEGES;"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
                    restored_users.append(uname)
                if restored_users and "db_users" in comps:
                    restored_summary.append(f"DB Users ({', '.join(restored_users)})")

        # ------------------------------------------------------------------
        # 4.2. KHÔI PHỤC CERTIFICATES (SSL)
        # ------------------------------------------------------------------
        if "certificates" in comps and is_v2:
            ssl_src_dir = os.path.join(extract_target, "meta", "ssl")
            fc_src = os.path.join(ssl_src_dir, "fullchain.pem")
            pk_src = os.path.join(ssl_src_dir, "privkey.pem")
            if os.path.exists(fc_src) and os.path.exists(pk_src):
                ssl_dst_dir = f"/etc/letsencrypt/live/{domain_name}"
                subprocess.run(["sudo", "mkdir", "-p", ssl_dst_dir], check=False)
                subprocess.run(["sudo", "cp", "-f", fc_src, os.path.join(ssl_dst_dir, "fullchain.pem")], check=False)
                subprocess.run(["sudo", "cp", "-f", pk_src, os.path.join(ssl_dst_dir, "privkey.pem")], check=False)
                ws = bk_dict.get("webserver") or "ols"
                if ws == "ols":
                    subprocess.run(["sudo", "/usr/local/lsws/bin/lswsctrl", "restart"], check=False)
                else:
                    subprocess.run(["sudo", "nginx", "-s", "reload"], check=False)
                restored_summary.append(f"SSL Certificate ({domain_name})")

        # ------------------------------------------------------------------
        # 5. KHÔI PHỤC CRONJOBS
        # ------------------------------------------------------------------
        if "crons" in comps and is_v2:
            crons_file = os.path.join(extract_target, "meta", "crons.json")
            if os.path.exists(crons_file):
                with open(crons_file, "r", encoding="utf-8") as f:
                    crons_data = json.load(f)
                wanted_cmds = None
                if selected_crons:
                    wanted_cmds = {(c.get("schedule"), c.get("command")) for c in selected_crons if isinstance(c, dict)}
                added = 0
                for cj in crons_data:
                    if wanted_cmds is not None and (cj.get("schedule"), cj.get("command")) not in wanted_cmds:
                        continue
                    c_ex = await db.execute(
                        "SELECT id FROM cron_jobs WHERE user_id = ? AND schedule = ? AND command = ?",
                        (bk_dict["user_id"], cj.get("schedule"), cj.get("command")),
                    )
                    if not await c_ex.fetchone():
                        await db.execute(
                            "INSERT INTO cron_jobs (user_id, schedule, command, status) VALUES (?, ?, ?, ?)",
                            (bk_dict["user_id"], cj.get("schedule"), cj.get("command"), cj.get("status") or "active"),
                        )
                        added += 1
                if added > 0:
                    await db.commit()
                    restored_summary.append(f"Cronjobs ({added} tác vụ)")

        detail_msg = ", ".join(restored_summary) if restored_summary else "Không có thành phần nào thay đổi"
        return {
            "status": "ok",
            "restored": restored_summary,
            "message": f"Khôi phục thành công cho {domain_name}: {detail_msg}!",
        }

    except Exception as e:
        logger.error(f"Lỗi khôi phục backup #{backup_id}: {e}")
        return {"status": "error", "message": f"Lỗi khôi phục: {str(e)}"}
    finally:
        subprocess.run(["sudo", "rm", "-rf", tmp_work], check=False)
        await db.close()


async def delete_backup_record(db, backup_id: int) -> bool:
    """Xóa 1 bản backup cả ở Local, Cloud (Google Drive / Rclone) và SQLite DB."""
    cur = await db.execute(
        "SELECT id, file_path, remote_file_id, destination_id, chain_id, inc_index, compression FROM backups WHERE id = ?",
        (backup_id,),
    )
    row = await cur.fetchone()
    if not row:
        return False

    is_uncompressed = (row["compression"] or "").lower() == "uncompressed"
    fp = row["file_path"]
    if fp and os.path.exists(fp):
        if os.path.isdir(fp):
            try:
                shutil.rmtree(fp, ignore_errors=True)
            except Exception:
                pass
            if os.path.exists(fp):
                subprocess.run(["sudo", "rm", "-rf", fp], check=False)
        else:
            for p_rm in (fp, fp + ".meta.json"):
                if os.path.exists(p_rm):
                    try:
                        os.remove(p_rm)
                    except Exception:
                        subprocess.run(["sudo", "rm", "-f", p_rm], check=False)

    remote_id = row["remote_file_id"]
    dest_id = int(row["destination_id"] or 0)
    if remote_id and dest_id > 0:
        try:
            dest_info = await _get_destination_row(db, dest_id)
            if dest_info:
                provider = get_provider(dest_info["storage_type"], dest_info["config"])
                loop = asyncio.get_event_loop()
                if is_uncompressed:
                    await loop.run_in_executor(None, provider.delete_directory, remote_id)
                else:
                    await loop.run_in_executor(None, provider.delete_file, remote_id)
        except Exception as e:
            logger.warning(f"Không thể xóa {'thư mục' if is_uncompressed else 'file'} trên cloud cho backup #{backup_id}: {e}")

    await db.execute("DELETE FROM backups WHERE id = ?", (backup_id,))
    await db.commit()

    # Nếu không còn bản nào thuộc chain_id này thì xóa luôn file .snar
    cid = row["chain_id"]
    if cid:
        c_rem = await db.execute("SELECT COUNT(*) FROM backups WHERE chain_id = ?", (cid,))
        cnt = (await c_rem.fetchone())[0]
        if cnt == 0:
            snar_p = os.path.join(SNAR_DIR, f"{cid}.snar")
            if os.path.exists(snar_p):
                try:
                    os.remove(snar_p)
                except Exception:
                    pass
    return True


async def enforce_retention(domain_id: int, retention_count: int, schedule_id: Optional[int] = None):
    """
    Xoay vòng Retention an toàn theo chuỗi Full của đúng Backup Job (`schedule_id`):
    Giữ lại `retention_count` chuỗi Full mới nhất; xóa toàn bộ chuỗi cũ hơn (cả Full lẫn Incremental con).
    """
    if not retention_count or retention_count < 1:
        return
    db = await get_db_connection()
    await ensure_backup_schema(db)
    sched_id = int(schedule_id or 0)
    try:
        cur = await db.execute(
            """
            SELECT DISTINCT chain_id as cid, MAX(id) as latest_id
            FROM backups
            WHERE domain_id = ? AND COALESCE(schedule_id, 0) = ? AND status = 'success'
                  AND chain_id IS NOT NULL AND chain_id != ''
            GROUP BY chain_id
            ORDER BY latest_id DESC
            """,
            (domain_id, sched_id),
        )
        chains = await cur.fetchall()
        if len(chains) <= retention_count:
            return
        old_chains = chains[retention_count:]
        for ch in old_chains:
            cid = ch["cid"]
            c_bks = await db.execute(
                "SELECT id, COALESCE(is_locked, 0) as is_locked FROM backups WHERE domain_id = ? AND COALESCE(schedule_id, 0) = ? AND chain_id = ?",
                (domain_id, sched_id, cid),
            )
            rows_bks = await c_bks.fetchall()
            if any(int(b["is_locked"] or 0) == 1 for b in rows_bks):
                continue
            for b in rows_bks:
                await delete_backup_record(db, b["id"])
    finally:
        await db.close()


async def execute_schedule(schedule_id: int) -> Dict[str, Any]:
    """Thực thi 1 lịch sao lưu (dùng cho cả Scheduler tự động lẫn nút Chạy Ngay)."""
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        cur = await db.execute("SELECT * FROM backup_schedules WHERE id = ?", (schedule_id,))
        sched = await cur.fetchone()
        if not sched:
            return {"status": "error", "message": "Không tìm thấy lịch sao lưu!"}
        s = dict(sched)

        sched_uid = int(s.get("user_id") or 0)
        sched_dom_id = int(s.get("domain_id") or 0)
        is_user_job = (sched_uid > 0 or sched_dom_id > 0)

        if sched_dom_id > 0:
            c_doms = await db.execute("SELECT id, user_id FROM domains WHERE id = ? AND is_system = 0", (sched_dom_id,))
        elif sched_uid > 0:
            if s["target_type"] == "website" and int(s.get("target_id") or 0) > 0:
                c_doms = await db.execute("SELECT id, user_id FROM domains WHERE id = ? AND user_id = ? AND is_system = 0", (s["target_id"], sched_uid))
            else:
                c_doms = await db.execute("SELECT id, user_id FROM domains WHERE user_id = ? AND is_system = 0 AND status = 'active'", (sched_uid,))
        else:
            if s["target_type"] == "website" and int(s.get("target_id") or 0) > 0:
                c_doms = await db.execute("SELECT id, user_id FROM domains WHERE id = ? AND is_system = 0", (s["target_id"],))
            else:
                c_doms = await db.execute("SELECT id, user_id FROM domains WHERE is_system = 0 AND status = 'active'")
        targets = await c_doms.fetchall()

        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        await db.execute("UPDATE backup_schedules SET last_run = ? WHERE id = ?", (now_str, schedule_id))
        await db.commit()
    finally:
        await db.close()

    try:
        sched_excl_tables = sanitize_excluded_tables(json.loads(s.get("excluded_tables_json") or "{}"))
    except Exception:
        sched_excl_tables = {}

    ok_count = 0
    fail_count = 0
    for t in targets:
        res = await create_website_backup(
            domain_id=t["id"],
            user_id=t["user_id"],
            destination_id=int(s.get("destination_id") or 0),
            backup_mode=s.get("backup_mode") or "full",
            max_incremental_versions=int(s.get("max_incremental_versions") or 6),
            created_by_role="user" if is_user_job else "admin",
            schedule_id=schedule_id,
            excluded_tables=sched_excl_tables,
        )
        if res.get("status") == "ok":
            ok_count += 1
            await enforce_retention(t["id"], int(s.get("retention_count") or 7), schedule_id=schedule_id)
        else:
            fail_count += 1

    return {
        "status": "ok",
        "message": f"Đã chạy lịch '{s['name']}': {ok_count} thành công, {fail_count} lỗi.",
        "ok_count": ok_count,
        "fail_count": fail_count,
    }


async def reindex_destination(dest_id: int, owner_user_id: int = 0, run_logger: Optional[RunLogger] = None) -> Dict[str, Any]:
    """Quét toàn bộ tệp .meta.json trên Destination để nạp lại danh sách bản sao lưu vào DB (hỗ trợ migrate từ server cũ)."""
    db = await get_db_connection()
    await ensure_backup_schema(db)
    scanned = 0
    imported = 0
    skipped = 0
    try:
        dest_info = await _get_destination_row(db, dest_id)
        if not dest_info:
            return {"status": "error", "message": f"Không tìm thấy Destination #{dest_id}!"}
        provider = get_provider(dest_info["storage_type"], dest_info["config"])
        loop = asyncio.get_event_loop()
        meta_files = await loop.run_in_executor(None, provider.list_meta_files, "")
        scanned = len(meta_files)
        if run_logger:
            run_logger.info(f"[Reindex] Tìm thấy {scanned} tệp metadata trên '{dest_info['name']}'.")

        for mf in meta_files:
            meta_ref = mf.get("file_id") or ""
            if not meta_ref:
                continue
            try:
                raw_txt = await loop.run_in_executor(None, provider.read_remote_text, meta_ref)
                meta_obj = json.loads(raw_txt)
            except Exception as e:
                if run_logger:
                    run_logger.warn(f"[Reindex] Bỏ qua {meta_ref}: {e}")
                skipped += 1
                continue

            dom_name = str(meta_obj.get("domain_name") or "").strip()
            arch_name = str(meta_obj.get("archive_filename") or "").strip()
            if not dom_name or not arch_name:
                skipped += 1
                continue

            # Xác định remote_file_id / file_path tương ứng với archive
            if dest_info["storage_type"] == "local":
                arch_ref = meta_ref[:-10] if meta_ref.endswith(".meta.json") else meta_ref
                c_ex = await db.execute(
                    "SELECT id FROM backups WHERE destination_id = ? AND file_path = ?",
                    (dest_id, arch_ref),
                )
            else:
                arch_ref = meta_ref[:-10] if meta_ref.endswith(".meta.json") else meta_ref
                c_ex = await db.execute(
                    "SELECT id FROM backups WHERE destination_id = ? AND (remote_file_id = ? OR file_path LIKE ?)",
                    (dest_id, arch_ref, f"%{arch_name}"),
                )
            if await c_ex.fetchone():
                skipped += 1
                continue

            c_dom = await db.execute("SELECT id, user_id FROM domains WHERE domain_name = ? LIMIT 1", (dom_name,))
            dom_row = await c_dom.fetchone()
            matched_dom_id = dom_row["id"] if dom_row else None
            matched_uid = dom_row["user_id"] if dom_row else (owner_user_id or 1)

            await db.execute(
                """
                INSERT INTO backups (
                    user_id, domain_id, backup_type, chain_id, inc_index,
                    storage_type, file_path, remote_file_id, file_size_bytes, manifest_json,
                    status, destination_id, created_by_role,
                    domain_name_snap, isolated_user_snap, owner_user_id_snap, owner_username_snap,
                    compression, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'success', ?, 'admin', ?, ?, ?, ?, ?, ?)
                """,
                (
                    matched_uid,
                    matched_dom_id,
                    meta_obj.get("backup_type") or "full",
                    meta_obj.get("chain_id") or "",
                    int(meta_obj.get("inc_index") or 0),
                    dest_info["storage_type"],
                    arch_ref if dest_info["storage_type"] == "local" else "",
                    "" if dest_info["storage_type"] == "local" else arch_ref,
                    int(meta_obj.get("file_size_bytes") or 0),
                    json.dumps(meta_obj.get("manifest") or {}, ensure_ascii=False),
                    dest_id,
                    dom_name,
                    meta_obj.get("isolated_user") or _domain_to_linux_user(dom_name),
                    matched_uid,
                    meta_obj.get("owner_username") or "admin",
                    meta_obj.get("compression") or "gzip",
                    meta_obj.get("created_at") or datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )
            imported += 1

        await db.commit()
        return {
            "status": "ok",
            "scanned": scanned,
            "imported": imported,
            "skipped": skipped,
            "message": f"Quét hoàn tất '{dest_info['name']}': quét {scanned}, nạp mới {imported}, bỏ qua {skipped} bản đã có.",
        }
    except Exception as e:
        return {"status": "error", "message": f"Reindex thất bại: {e}"}
    finally:
        await db.close()


async def run_due_backup_schedules_loop():
    """Background loop kiểm tra mỗi 60 giây và đưa các Backup Job đến giờ vào Queue."""
    from app.services.backup_queue import enqueue_job_run

    while True:
        try:
            await asyncio.sleep(60)
            now = datetime.datetime.now()
            db = await get_db_connection()
            await ensure_backup_schema(db)
            cur = await db.execute("SELECT * FROM backup_schedules WHERE enabled = 1")
            rows = [dict(r) for r in await cur.fetchall()]
            await db.close()

            for s in rows:
                freq = (s.get("frequency") or "daily").lower()
                t_hour = int(s.get("time_hour", 2))
                t_min = int(s.get("time_min", 0))

                if freq == "hourly":
                    if now.minute != t_min:
                        continue
                else:
                    if t_hour != now.hour or t_min != now.minute:
                        continue

                days_list = []
                try:
                    days_list = json.loads(s.get("schedule_days_json") or "[]")
                except Exception:
                    days_list = []

                if freq == "weekly":
                    allowed_wd = [int(x) for x in days_list] if days_list else [6]
                    if now.weekday() not in allowed_wd:
                        continue
                elif freq == "monthly":
                    allowed_md = [int(x) for x in days_list] if days_list else [1]
                    if now.day not in allowed_md:
                        continue

                last_run = s.get("last_run") or ""
                if last_run.startswith(now.strftime("%Y-%m-%d %H:%M")):
                    continue
                s_uid = int(s.get("user_id") or 0)
                s_dom = int(s.get("domain_id") or 0)
                s_role = "user" if (s_uid > 0 or s_dom > 0) else "admin"
                asyncio.create_task(enqueue_job_run(
                    s["id"],
                    triggered_by_user_id=s_uid,
                    triggered_by_role=s_role,
                    triggered_by_domain_id=s_dom,
                ))
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.warning(f"Backup scheduler loop error: {e}")
