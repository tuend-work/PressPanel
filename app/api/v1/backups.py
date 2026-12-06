"""
PressPanel: backups.py - API Quản Lý Sao Lưu & Khôi Phục (JetBackup-style)
- Phân quyền chuẩn: Admin (toàn bộ + Destinations + Schedules), Hosting User (domain của mình),
  Website User (domain của mình: xem danh sách, tạo backup, khôi phục toàn bộ / từng phần).
- Hỗ trợ Full & Incremental (Lũy tiến) với cấu hình số phiên bản lũy tiến tối đa.
- Hỗ trợ Granular Restore (Cấu hình gói, Cấu hình tên miền, Mã nguồn/Thư mục cụ thể, Database từng DB, Cronjobs).
- Hỗ trợ Destination: Local & Google Drive (OAuth2 / Service Account), mở rộng S3/FTP/SFTP sau.
"""

import os
import re
import json
import uuid
import time
import logging
import asyncio
import datetime
import tempfile
import subprocess
from typing import Optional, List, Dict, Any
from pydantic import BaseModel
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from app.api.deps import get_current_user
from app.db.session import get_db_connection
from app.services.cloud_backup import (
    ensure_backup_schema,
    create_website_backup,
    restore_website_backup,
    delete_backup_record,
    execute_schedule,
    _ensure_archive_available,
    _collect_domain_databases,
    sanitize_excluded_tables,
    _MYSQL_IDENT_RE,
)
from app.api.v1.databases import get_mysql_root_password
from app.services.backup_providers import (
    get_provider,
    BackupProviderError,
    encrypt_destinations_json,
    decrypt_destinations_json,
)
from app.services.backup_settings import (
    BACKUP_LOGS_DIR,
    get_backup_settings,
    save_backup_settings,
    get_available_tools,
)
from app.services.backup_queue import (
    enqueue_job_run,
    enqueue_manual_backup,
    enqueue_manual_backup_batch,
    enqueue_restore,
    enqueue_reindex,
    retry_failed_run_items,
    cancel_queue_run,
)
from app.api.v1.tasks import TASKS_LOG_DIR

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/backups", tags=["Backups & Restore"])


async def _run_async_panel_task(user_id: int, action_name: str, coro) -> str:
    """Đưa tác vụ Backup / Restore thủ công vào hàng đợi Task chạy nền và ghi log vào /opt/presspanel/logs/tasks."""
    os.makedirs(TASKS_LOG_DIR, exist_ok=True)
    task_id = str(uuid.uuid4())[:8]
    log_file = os.path.join(TASKS_LOG_DIR, f"{task_id}.log")
    with open(log_file, "w", encoding="utf-8") as f:
        f.write(f"[Task {task_id}] Khởi tạo tác vụ: {action_name}\n")
        f.write(f"Thời gian bắt đầu: {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n")

    db = await get_db_connection()
    try:
        await db.execute(
            "INSERT INTO tasks (id, user_id, action, status, log_file) VALUES (?, ?, ?, 'running', ?)",
            (task_id, user_id, action_name, log_file),
        )
        await db.commit()
    finally:
        await db.close()

    async def _runner():
        t0 = time.time()
        status = "completed"
        try:
            res = await coro
            ok = isinstance(res, dict) and res.get("status") == "ok"
            status = "completed" if ok else "failed"
            msg = (res or {}).get("message", "") if isinstance(res, dict) else str(res)
            with open(log_file, "a", encoding="utf-8") as f:
                f.write(f"Kết quả: {msg}\n")
                f.write(f"=== Hoàn tất sau {int(time.time() - t0)}s (trạng thái: {status}) ===\n")
        except Exception as e:
            status = "failed"
            with open(log_file, "a", encoding="utf-8") as f:
                f.write(f"[Lỗi ngoại lệ]: {e}\n")
        finally:
            db_u = await get_db_connection()
            try:
                await db_u.execute(
                    "UPDATE tasks SET status = ?, completed_at = datetime('now', 'localtime') WHERE id = ?",
                    (status, task_id),
                )
                await db_u.commit()
            finally:
                await db_u.close()

    asyncio.create_task(_runner())
    return task_id


class BackupCreateReq(BaseModel):
    domain_id: Optional[int] = None
    target_type: Optional[str] = None  # None (legacy single) | 'all' | 'hosting_user' | 'selected_domains' | 'exclude_domains'
    target_ids: Optional[List[int]] = None
    exclude_ids: Optional[List[int]] = None
    destination_id: Optional[int] = 0
    destination_ids: Optional[List[int]] = None
    backup_mode: Optional[str] = "full"  # 'full' | 'incremental'
    max_incremental_versions: Optional[int] = 6
    components: Optional[List[str]] = ["all"]
    keep_local_copy: Optional[bool] = None
    excluded_tables: Optional[Dict[str, List[str]]] = None


class BackupTargetDbsReq(BaseModel):
    target_type: Optional[str] = "all"
    target_id: Optional[int] = 0
    target_ids: Optional[List[int]] = None
    exclude_ids: Optional[List[int]] = None


class BackupRestoreReq(BaseModel):
    components: Optional[List[str]] = ["all"]
    selected_databases: Optional[List[str]] = None
    selected_db_users: Optional[List[str]] = None
    selected_paths: Optional[List[str]] = None
    selected_crons: Optional[List[Dict[str, Any]]] = None
    clean_files: Optional[bool] = False
    target_user_id: Optional[int] = None


class BackupNoteReq(BaseModel):
    notes: Optional[str] = ""


class DestinationCreateReq(BaseModel):
    dest_id: Optional[int] = None
    name: str
    storage_type: str = "gdrive"  # local | gdrive | s3 | r2 | wasabi | minio | b2 | ftp | ftps | sftp | ssh | rsync_ssh | onedrive | dropbox | webdav
    # Google Drive fields
    auth_mode: Optional[str] = "oauth2"  # 'presspanel_oauth' | 'oauth2' | 'service_account' | 'rclone'
    client_id: Optional[str] = ""
    client_secret: Optional[str] = ""
    refresh_token: Optional[str] = ""
    account_email: Optional[str] = ""
    service_account_json: Optional[str] = ""
    folder_id: Optional[str] = ""
    keep_local: Optional[bool] = True
    # Local custom path
    local_path: Optional[str] = ""
    # S3 / R2 / Wasabi / MinIO / B2 fields
    s3_provider: Optional[str] = ""
    endpoint: Optional[str] = ""
    bucket: Optional[str] = ""
    access_key: Optional[str] = ""
    secret_key: Optional[str] = ""
    region: Optional[str] = "us-east-1"
    force_path_style: Optional[bool] = False
    # FTP / FTPS / SFTP / SSH / WebDAV fields
    host: Optional[str] = ""
    port: Optional[int] = 0
    user: Optional[str] = ""
    password: Optional[str] = ""
    private_key: Optional[str] = ""
    explicit_tls: Optional[bool] = False
    base_path: Optional[str] = "PressPanel"
    # Rclone OAuth token / extra
    rclone_token_json: Optional[str] = ""
    drive_id: Optional[str] = ""
    drive_type: Optional[str] = "personal"
    vendor: Optional[str] = "other"
    rclone_extra_config: Optional[str] = ""
    bwlimit: Optional[str] = ""
    compression: Optional[str] = "gzip"
    compression_level: Optional[int] = 6


class DestinationExportReq(BaseModel):
    destination_ids: Optional[List[int]] = None
    passphrase: Optional[str] = ""


class DestinationImportReq(BaseModel):
    data: Dict[str, Any]
    passphrase: Optional[str] = ""
    overwrite_existing: Optional[bool] = False


class GdriveAuthUrlReq(BaseModel):
    client_id: str
    redirect_uri: Optional[str] = "http://localhost"


class GdriveExchangeCodeReq(BaseModel):
    client_id: str
    client_secret: str
    code_or_url: str
    redirect_uri: Optional[str] = "http://localhost"


class ScheduleCreateReq(BaseModel):
    name: str
    target_type: str = "all"  # 'all' | 'website' | 'hosting_user' | 'selected_domains' | 'exclude_domains'
    target_id: Optional[int] = 0
    target_ids: Optional[List[int]] = []
    exclude_ids: Optional[List[int]] = []
    destination_id: Optional[int] = 0
    destination_ids: Optional[List[int]] = []
    components: Optional[List[str]] = ["all"]
    backup_mode: Optional[str] = "incremental"  # 'full' | 'incremental'
    max_incremental_versions: Optional[int] = 6
    frequency: str = "daily"  # 'hourly' | 'daily' | 'weekly' | 'monthly' | 'once_now'
    time_hour: Optional[int] = 2
    time_min: Optional[int] = 0
    schedule_days: Optional[List[int]] = []
    retention_type: Optional[str] = "count"  # 'count' | 'days'
    retention_count: Optional[int] = 7
    keep_local_copy: Optional[bool] = False
    enabled: Optional[bool] = True
    excluded_tables: Optional[Dict[str, List[str]]] = None


def _get_owner_scope(current_user: dict) -> tuple:
    """Return (is_admin, owner_user_id, owner_domain_id) for multi-tenant isolation."""
    if current_user.get("role") == "admin":
        return True, 0, 0
    uid = int(current_user.get("id") or 0)
    web_dom_id = int(current_user.get("web_domain_id") or 0)
    return False, uid, web_dom_id


def _is_owned_by_scope(row_uid: int, row_dom_id: int, current_user: dict) -> bool:
    is_admin, uid, dom_id = _get_owner_scope(current_user)
    if is_admin:
        return True
    return int(row_uid or 0) == uid and int(row_dom_id or 0) == dom_id


def _check_domain_access(current_user: dict, domain_id: int, domain_owner_id: int):
    role = current_user.get("role")
    if role == "admin":
        return
    web_dom_id = current_user.get("web_domain_id")
    if web_dom_id is not None:
        if int(web_dom_id) != int(domain_id):
            raise HTTPException(status_code=403, detail="Bạn chỉ có quyền thao tác với website của chính mình!")
        return
    if int(domain_owner_id) != int(current_user.get("id")):
        raise HTTPException(status_code=403, detail="Bạn không có quyền thao tác với website này!")


async def _fetch_backups_internal(current_user: dict, domain_id: Optional[int] = None) -> List[Dict[str, Any]]:
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        role = current_user.get("role")
        user_id = current_user.get("id")
        web_dom_id = current_user.get("web_domain_id")

        where_clauses = []
        params: List[Any] = []

        if role == "admin":
            if domain_id:
                where_clauses.append("b.domain_id = ?")
                params.append(domain_id)
        elif web_dom_id is not None:
            where_clauses.append("b.domain_id = ?")
            params.append(int(web_dom_id))
        else:
            where_clauses.append("(b.user_id = ? OR d.user_id = ?)")
            params.extend([user_id, user_id])
            if domain_id:
                where_clauses.append("b.domain_id = ?")
                params.append(domain_id)

        where_sql = (" WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

        query = f"""
            SELECT b.id, b.user_id, b.domain_id, b.backup_type, b.chain_id,
                   b.parent_backup_id, b.inc_index, b.storage_type, b.file_path,
                   b.remote_file_id, b.file_size_bytes, b.manifest_json,
                   COALESCE(b.compression, 'pigz') as compression, b.queue_run_id,
                   COALESCE(b.notes, '') as notes, COALESCE(b.is_locked, 0) as is_locked,
                   COALESCE(b.created_by_role, 'admin') as created_by_role,
                   COALESCE(b.domain_name_snap, '') as domain_name_snap,
                   COALESCE(b.isolated_user_snap, '') as isolated_user_snap,
                   COALESCE(b.owner_user_id_snap, b.user_id, 0) as owner_user_id_snap,
                   COALESCE(b.owner_username_snap, '') as owner_username_snap,
                   b.status, b.destination_id, b.error_msg, b.created_at,
                   d.domain_name, d.user_id as live_owner_id,
                   COALESCE(u_dom.username, u.username, b.owner_username_snap, 'admin') as owner_username,
                   bd.name as dest_name,
                   COALESCE(bd.speed_download_mbps, 0) as dest_dl_mbps
            FROM backups b
            LEFT JOIN domains d ON b.domain_id = d.id
            LEFT JOIN users u_dom ON d.user_id = u_dom.id
            LEFT JOIN users u ON b.user_id = u.id
            LEFT JOIN backup_destinations bd ON b.destination_id = bd.id
            {where_sql}
            ORDER BY b.id DESC
        """
        cursor = await db.execute(query, params)
        rows = await cursor.fetchall()

        backups = []
        is_adm = (role == "admin")
        for r in rows:
            fp = r["file_path"] or ""
            manifest = None
            if r["manifest_json"]:
                try:
                    manifest = json.loads(r["manifest_json"])
                except Exception:
                    manifest = None
            dom_name = r["domain_name"] or r["domain_name_snap"] or "Website"
            iso_user = r["isolated_user_snap"] or re.sub(r"[^a-z0-9]", "", dom_name.lower())[:20]
            owner_uname = r["owner_username"] or "admin"
            owner_uid = int(r["live_owner_id"] or r["owner_user_id_snap"] or r["user_id"] or 0)
            is_deleted = (r["domain_name"] is None)
            file_name = os.path.basename(fp) if fp else (
                f"backup_{dom_name}_{r['backup_type']}_{r['id']}.tar.gz"
            )
            size_b = int(r["file_size_bytes"] or 0)
            by_role = r["created_by_role"] or "admin"
            hide_dest = (not is_adm and by_role == "admin")
            backups.append({
                "id": r["id"],
                "user_id": r["user_id"],
                "domain_id": r["domain_id"],
                "backup_type": r["backup_type"] or "full",
                "chain_id": r["chain_id"] or "",
                "parent_backup_id": r["parent_backup_id"],
                "inc_index": int(r["inc_index"] or 0),
                "storage_type": "system" if hide_dest else (r["storage_type"] or "local"),
                "_raw_storage_type": (r["storage_type"] or "local").lower(),
                "_raw_has_local": bool(fp and os.path.exists(fp)),
                "_dest_dl_mbps": float(r["dest_dl_mbps"] or 0.0),
                "destination_id": 0 if hide_dest else int(r["destination_id"] or 0),
                "destination_name": "System Backup" if hide_dest else (r["dest_name"] or (r["storage_type"].upper() if r["storage_type"] and r["storage_type"] != "local" else "Local Server")),
                "file_path": "" if hide_dest else fp,
                "file_name": file_name,
                "has_local": False if hide_dest else bool(fp and os.path.exists(fp)),
                "has_remote": False if hide_dest else bool(r["remote_file_id"]),
                "created_by_role": by_role,
                "can_delete": is_adm or (by_role != "admin"),
                "file_size_bytes": size_b,
                "file_size_mb": round(size_b / (1024 * 1024), 2),
                "compression": r["compression"] or "pigz",
                "queue_run_id": r["queue_run_id"],
                "manifest": manifest,
                "notes": r["notes"] or "",
                "is_locked": bool(r["is_locked"]),
                "status": r["status"] or "success",
                "error_msg": r["error_msg"] or "",
                "created_at": r["created_at"],
                "domain_name": dom_name,
                "isolated_user": iso_user,
                "owner_user_id": owner_uid,
                "owner_username": owner_uname,
                "is_deleted": is_deleted,
                "username": owner_uname,
            })
        return backups
    finally:
        await db.close()


@router.get("/accounts")
async def list_backup_accounts(
    owner_filter: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user),
):
    """Tab Accounts: gom nhóm mỗi Website / Isolated App thành 1 dòng kèm Owner (Hosting User), số bản backup và tổng dung lượng."""
    backups = await _fetch_backups_internal(current_user)
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        role = current_user.get("role")
        uid = int(current_user.get("id") or 0)
        web_dom_id = current_user.get("web_domain_id")

        if role == "admin":
            c_dom = await db.execute("""
                SELECT d.id, d.domain_name, d.user_id, d.status, u.username as owner_username
                FROM domains d
                LEFT JOIN users u ON d.user_id = u.id
                WHERE COALESCE(d.is_system, 0) = 0
                ORDER BY d.domain_name ASC
            """)
        elif web_dom_id is not None:
            c_dom = await db.execute("""
                SELECT d.id, d.domain_name, d.user_id, d.status, u.username as owner_username
                FROM domains d
                LEFT JOIN users u ON d.user_id = u.id
                WHERE d.id = ?
            """, (int(web_dom_id),))
        else:
            c_dom = await db.execute("""
                SELECT d.id, d.domain_name, d.user_id, d.status, u.username as owner_username
                FROM domains d
                LEFT JOIN users u ON d.user_id = u.id
                WHERE d.user_id = ? AND COALESCE(d.is_system, 0) = 0
                ORDER BY d.domain_name ASC
            """, (uid,))
        live_domains = await c_dom.fetchall()
    finally:
        await db.close()

    acc_map: Dict[str, Dict[str, Any]] = {}
    for d in live_domains:
        dname = d["domain_name"]
        iso_u = re.sub(r"[^a-z0-9]", "", dname.lower())[:20] or "siteuser"
        acc_map[dname.lower()] = {
            "account_key": dname.lower(),
            "domain_id": d["id"],
            "domain_name": dname,
            "isolated_user": iso_u,
            "owner_user_id": int(d["user_id"] or 0),
            "owner_username": d["owner_username"] or "admin",
            "is_deleted": False,
            "backup_count": 0,
            "success_count": 0,
            "total_size_bytes": 0,
            "total_size_mb": 0.0,
            "latest_backup_at": "",
            "destinations": [],
            "backups": [],
        }

    for b in backups:
        dname = b["domain_name"] or f"domain_{b['domain_id'] or b['id']}"
        key = dname.lower()
        if key not in acc_map:
            acc_map[key] = {
                "account_key": key,
                "domain_id": b["domain_id"],
                "domain_name": dname,
                "isolated_user": b.get("isolated_user") or "",
                "owner_user_id": b.get("owner_user_id") or 0,
                "owner_username": b.get("owner_username") or "admin",
                "is_deleted": True,
                "backup_count": 0,
                "success_count": 0,
                "total_size_bytes": 0,
                "total_size_mb": 0.0,
                "latest_backup_at": "",
                "destinations": [],
                "backups": [],
            }
        entry = acc_map[key]
        entry["backups"].append(b)
        entry["backup_count"] += 1
        if b["status"] == "success":
            entry["success_count"] += 1
            entry["total_size_bytes"] += int(b["file_size_bytes"] or 0)
        if b["created_at"] and (not entry["latest_backup_at"] or b["created_at"] > entry["latest_backup_at"]):
            entry["latest_backup_at"] = b["created_at"]
        d_lbl = b.get("destination_name") or "Local"
        if d_lbl not in entry["destinations"]:
            entry["destinations"].append(d_lbl)

    accounts = []
    q_s = (search or "").strip().lower()
    o_f = (owner_filter or "").strip().lower()
    for acc in acc_map.values():
        # Gộp các bản sao lưu cùng một snapshot (cùng mốc thời gian / queue_run_id / chain_id / inc_index)
        # thành 1 dòng duy nhất kèm danh sách copies theo từng Destination
        grouped_map: Dict[tuple, List[Dict[str, Any]]] = {}
        grouped_order: List[tuple] = []
        for b in acc["backups"]:
            if b["status"] == "success":
                gkey = (
                    int(b.get("queue_run_id") or 0),
                    b.get("created_at") or "",
                    b.get("chain_id") or "",
                    int(b.get("inc_index") or 0),
                    b.get("backup_type") or "full",
                    b.get("created_by_role") or "admin",
                )
            else:
                gkey = ("single", int(b["id"]))
            if gkey not in grouped_map:
                grouped_map[gkey] = []
                grouped_order.append(gkey)
            grouped_map[gkey].append(b)

        grouped_backups: List[Dict[str, Any]] = []
        for gkey in grouped_order:
            items = grouped_map[gkey]
            items.sort(
                key=lambda x: (
                    0 if (x.get("_raw_storage_type") == "local" and x.get("_raw_has_local")) else 1,
                    -float(x.get("_dest_dl_mbps") or 0.0),
                    0 if x.get("_raw_storage_type") == "local" else 1,
                    int(x["id"]),
                )
            )
            copies: List[Dict[str, Any]] = []
            seen_system = False
            for cp in items:
                if cp.get("storage_type") == "system":
                    if seen_system:
                        continue
                    seen_system = True
                copies.append({
                    "backup_id": cp["id"],
                    "destination_id": cp.get("destination_id") or 0,
                    "destination_name": cp.get("destination_name") or "Local Server",
                    "storage_type": cp.get("storage_type") or "local",
                    "compression": cp.get("compression") or "pigz",
                    "file_size_bytes": cp.get("file_size_bytes") or 0,
                    "file_size_mb": cp.get("file_size_mb") or 0,
                    "file_name": cp.get("file_name") or "",
                    "status": cp.get("status") or "success",
                })
            rep = dict(items[0])
            for priv_k in ("_raw_storage_type", "_raw_has_local", "_dest_dl_mbps"):
                rep.pop(priv_k, None)
            rep["copies"] = copies
            rep["copy_ids"] = [c["backup_id"] for c in copies]
            grouped_backups.append(rep)

        acc["backups"] = grouped_backups
        acc["backup_count"] = len(grouped_backups)
        acc["success_count"] = sum(1 for x in grouped_backups if x["status"] == "success")
        acc["total_size_mb"] = round(acc["total_size_bytes"] / (1024 * 1024), 2)
        if q_s and q_s not in acc["domain_name"].lower() and q_s not in acc["isolated_user"].lower() and q_s not in acc["owner_username"].lower():
            continue
        if o_f and acc["owner_username"].lower() != o_f:
            continue
        accounts.append(acc)

    accounts.sort(key=lambda x: (x["backup_count"] == 0, -(x["total_size_bytes"]), x["domain_name"]))
    return {"status": "ok", "accounts": accounts, "data": accounts}


@router.get("/hosting-users")
async def list_hosting_users_for_restore(current_user: dict = Depends(get_current_user)):
    """Trả về danh sách Hosting User + Admin để chọn Owner đích khi Restore (Admin only)."""
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Chỉ Quản trị viên mới có quyền chọn Hosting User đích!")
    db = await get_db_connection()
    try:
        c = await db.execute("SELECT id, username, role FROM users ORDER BY CASE WHEN role='admin' THEN 0 ELSE 1 END, username ASC")
        rows = [dict(r) for r in await c.fetchall()]
        return {"status": "ok", "users": rows}
    finally:
        await db.close()


@router.get("")
@router.get("/")
@router.get("/list")
async def list_backups(
    domain_id: Optional[int] = Query(None),
    current_user: dict = Depends(get_current_user),
):
    """Lấy danh sách các bản sao lưu theo quyền của Admin / Hosting User / Website User."""
    backups = await _fetch_backups_internal(current_user, domain_id=domain_id)
    for b in backups:
        for priv_k in ("_raw_storage_type", "_raw_has_local", "_dest_dl_mbps"):
            b.pop(priv_k, None)
    return {"status": "ok", "backups": backups, "data": backups}


@router.get("/{backup_id}/manifest")
async def get_backup_manifest(backup_id: int, current_user: dict = Depends(get_current_user)):
    """Lấy chi tiết Manifest + chuỗi Incremental của 1 bản sao lưu để mở JetBackup Granular Restore Wizard."""
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        cur = await db.execute(
            """
            SELECT b.*, COALESCE(d.domain_name, b.domain_name_snap, 'Website') as domain_name,
                   COALESCE(d.user_id, b.owner_user_id_snap, b.user_id) as domain_owner_id,
                   bd.name as dest_name
            FROM backups b
            LEFT JOIN domains d ON b.domain_id = d.id
            LEFT JOIN backup_destinations bd ON b.destination_id = bd.id
            WHERE b.id = ?
            """,
            (backup_id,),
        )
        b = await cur.fetchone()
        if not b:
            raise HTTPException(status_code=404, detail="Không tìm thấy bản sao lưu!")
        if current_user.get("role") != "admin":
            if b["domain_id"]:
                _check_domain_access(current_user, b["domain_id"], b["domain_owner_id"])
            elif int(b["user_id"] or 0) != int(current_user.get("id") or 0):
                raise HTTPException(status_code=403, detail="Bạn không có quyền xem bản sao lưu này!")

        manifest = None
        if b["manifest_json"]:
            try:
                manifest = json.loads(b["manifest_json"])
            except Exception:
                manifest = None

        chain_steps = []
        if b["chain_id"]:
            sel_dest_id = int(b["destination_id"] or 0)
            if b["domain_id"]:
                c_ch = await db.execute(
                    """
                    SELECT id, backup_type, inc_index, file_size_bytes, storage_type, destination_id, created_at
                    FROM backups
                    WHERE domain_id = ? AND chain_id = ? AND inc_index <= ? AND status = 'success'
                    ORDER BY inc_index ASC, CASE WHEN destination_id = ? THEN 0 ELSE 1 END, id ASC
                    """,
                    (b["domain_id"], b["chain_id"], int(b["inc_index"] or 0), sel_dest_id),
                )
            else:
                c_ch = await db.execute(
                    """
                    SELECT id, backup_type, inc_index, file_size_bytes, storage_type, destination_id, created_at
                    FROM backups
                    WHERE chain_id = ? AND inc_index <= ? AND status = 'success'
                    ORDER BY inc_index ASC, CASE WHEN destination_id = ? THEN 0 ELSE 1 END, id ASC
                    """,
                    (b["chain_id"], int(b["inc_index"] or 0), sel_dest_id),
                )
            dedup_steps: Dict[int, Dict[str, Any]] = {}
            target_inc = int(b["inc_index"] or 0)
            for sr in await c_ch.fetchall():
                idx_k = int(sr["inc_index"] or 0)
                if idx_k not in dedup_steps or (idx_k == target_inc and sr["id"] == b["id"]):
                    dedup_steps[idx_k] = {
                        "id": sr["id"],
                        "backup_type": sr["backup_type"],
                        "inc_index": idx_k,
                        "file_size_mb": round((sr["file_size_bytes"] or 0) / (1024 * 1024), 2),
                        "storage_type": sr["storage_type"],
                        "created_at": sr["created_at"],
                    }
            chain_steps = [dedup_steps[k] for k in sorted(dedup_steps.keys())]

        dest_label = b["dest_name"] or ("Google Drive" if b["storage_type"] == "gdrive" else "Local Server")
        if current_user.get("role") != "admin" and (b["created_by_role"] or "admin") == "admin":
            dest_label = "System Backup"

        return {
            "status": "ok",
            "backup": {
                "id": b["id"],
                "domain_id": b["domain_id"],
                "domain_name": b["domain_name"],
                "owner_user_id": int(b["domain_owner_id"] or b["user_id"] or 1),
                "backup_type": b["backup_type"],
                "inc_index": int(b["inc_index"] or 0),
                "chain_id": b["chain_id"] or "",
                "storage_type": "system" if (current_user.get("role") != "admin" and (b["created_by_role"] or "admin") == "admin") else b["storage_type"],
                "destination_name": dest_label,
                "file_size_mb": round((b["file_size_bytes"] or 0) / (1024 * 1024), 2),
                "created_at": b["created_at"],
            },
            "manifest": manifest,
            "chain_steps": chain_steps,
        }
    finally:
        await db.close()


@router.get("/{backup_id}/browse-files")
async def browse_backup_files(
    backup_id: int,
    path: str = Query(""),
    current_user: dict = Depends(get_current_user),
):
    """Duyệt cây thư mục / tệp tin cấp sâu bên trong bản sao lưu để Granular Restore."""
    import tarfile
    import subprocess
    subpath = (path or "").strip().replace("\\", "/").strip("/")
    if ".." in subpath.split("/"):
        raise HTTPException(status_code=400, detail="Đường dẫn không hợp lệ!")

    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        cur = await db.execute(
            """
            SELECT b.*, COALESCE(d.domain_name, b.domain_name_snap, 'Website') as domain_name,
                   COALESCE(d.user_id, b.owner_user_id_snap, b.user_id) as domain_owner_id
            FROM backups b
            LEFT JOIN domains d ON b.domain_id = d.id
            WHERE b.id = ?
            """,
            (backup_id,),
        )
        b = await cur.fetchone()
        if not b:
            raise HTTPException(status_code=404, detail="Không tìm thấy bản sao lưu!")
        if current_user.get("role") != "admin":
            if b["domain_id"]:
                _check_domain_access(current_user, b["domain_id"], b["domain_owner_id"])
            elif int(b["user_id"] or 0) != int(current_user.get("id") or 0):
                raise HTTPException(status_code=403, detail="Bạn không có quyền xem bản sao lưu này!")
        b_dict = dict(b)

        # Nếu ở thư mục gốc và manifest đã có sẵn top_entries -> trả nhanh
        if not subpath and b_dict.get("manifest_json"):
            try:
                mf = json.loads(b_dict["manifest_json"])
                top = mf.get("components", {}).get("files", {}).get("top_entries") or []
                if top:
                    entries = [
                        {
                            "name": e["name"],
                            "path": e["name"],
                            "is_dir": bool(e.get("is_dir")),
                            "size_bytes": 0,
                        }
                        for e in top
                    ]
                    return {"status": "ok", "path": "", "entries": entries}
            except Exception:
                pass

        # Nếu là bản sao lưu KHÔNG NÉN -> duyệt trực tiếp thư mục trên Local hoặc Remote
        if (b_dict.get("compression") or "").lower() == "uncompressed":
            fp_dir = b_dict.get("file_path") or ""
            entries: List[Dict[str, Any]] = []
            if fp_dir and os.path.isdir(fp_dir):
                target_dir = os.path.join(fp_dir, "files", subpath) if subpath else os.path.join(fp_dir, "files")
                if os.path.isdir(target_dir):
                    try:
                        with os.scandir(target_dir) as it:
                            for entry in it:
                                if entry.name in (".", ".."):
                                    continue
                                rel_p = f"{subpath}/{entry.name}" if subpath else entry.name
                                is_d = entry.is_dir(follow_symlinks=False)
                                sz = 0
                                if not is_d:
                                    try:
                                        sz = entry.stat(follow_symlinks=False).st_size
                                    except Exception:
                                        sz = 0
                                entries.append({
                                    "name": entry.name,
                                    "path": rel_p,
                                    "is_dir": is_d,
                                    "size_bytes": sz,
                                })
                    except Exception:
                        pass
                entries.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
                return {"status": "ok", "path": subpath, "entries": entries}

            dest_id = int(b_dict.get("destination_id") or 0)
            remote_root = b_dict.get("remote_file_id") or ""
            if dest_id > 0 and remote_root:
                from app.services.cloud_backup import _get_destination_row
                from app.services.backup_providers import get_provider
                dest_info = await _get_destination_row(db, dest_id)
                if dest_info:
                    provider = get_provider(dest_info["storage_type"], dest_info["config"])
                    rel_dir = f"{remote_root}/files/{subpath}" if subpath else f"{remote_root}/files"
                    loop = asyncio.get_event_loop()
                    raw_items = await loop.run_in_executor(None, lambda p=provider, rd=rel_dir: p.list_directory(rd))
                    for item in (raw_items or []):
                        nm = item.get("name") or ""
                        if not nm:
                            continue
                        rel_p = f"{subpath}/{nm}" if subpath else nm
                        entries.append({
                            "name": nm,
                            "path": rel_p,
                            "is_dir": bool(item.get("is_dir")),
                            "size_bytes": int(item.get("size_bytes") or 0),
                        })
                    entries.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
                    return {"status": "ok", "path": subpath, "entries": entries}

            return {"status": "ok", "path": subpath, "entries": []}

        # Cache tạm files archive cho mục đích duyệt để tránh giải nén lại nhiều lần
        import zipfile
        from app.services.cloud_backup import _is_zstd_file

        cache_dir = os.path.join(tempfile.gettempdir(), f"pp_browse_{backup_id}")
        os.makedirs(cache_dir, exist_ok=True)
        files_zip = os.path.join(cache_dir, "files.zip")
        files_zst = os.path.join(cache_dir, "files.tar.zst")
        files_gz = os.path.join(cache_dir, "files.tar.gz")
        files_plain = os.path.join(cache_dir, "files.tar")

        if not any(os.path.exists(p) for p in (files_zip, files_zst, files_gz, files_plain)):
            arch_path = await _ensure_archive_available(db, b_dict, cache_dir)
            if zipfile.is_zipfile(arch_path):
                try:
                    with zipfile.ZipFile(arch_path, "r") as zf:
                        if "files.zip" in zf.namelist():
                            zf.extract("files.zip", path=cache_dir)
                except Exception:
                    pass
            elif _is_zstd_file(arch_path):
                subprocess.run(["tar", "-I", "zstd -d", "-xf", arch_path, "-C", cache_dir, "files.tar.zst"], stderr=subprocess.DEVNULL, check=False)
            else:
                for cand in ("files.tar.gz", "files.tar.zst", "files.tar"):
                    subprocess.run(["tar", "-xf", arch_path, "-C", cache_dir, cand], stderr=subprocess.DEVNULL, check=False)
                    if os.path.exists(os.path.join(cache_dir, cand)):
                        break

        prefix = f"{subpath}/" if subpath else ""
        seen: Dict[str, Dict[str, Any]] = {}

        def _add_member(raw_name: str, is_dir_flag: bool, size_val: int):
            mname = raw_name.lstrip("./").rstrip("/")
            if not mname or mname == ".":
                return
            if prefix:
                if not mname.startswith(prefix):
                    return
                rel = mname[len(prefix):]
            else:
                rel = mname
            if not rel:
                return
            parts = rel.split("/", 1)
            child_name = parts[0]
            if not child_name or child_name in (".", ".."):
                return
            child_path = f"{prefix}{child_name}"
            is_dir = (len(parts) > 1) or is_dir_flag
            if child_name not in seen:
                seen[child_name] = {
                    "name": child_name,
                    "path": child_path,
                    "is_dir": is_dir,
                    "size_bytes": 0 if is_dir else int(size_val or 0),
                }
            elif is_dir:
                seen[child_name]["is_dir"] = True

        if os.path.exists(files_zip):
            with zipfile.ZipFile(files_zip, "r") as zf:
                for zi in zf.infolist():
                    _add_member(zi.filename, zi.is_dir(), zi.file_size)
        elif os.path.exists(files_zst):
            r_ls = subprocess.run(["tar", "-I", "zstd -d", "-tf", files_zst], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, check=False)
            for line in (r_ls.stdout or "").splitlines():
                _add_member(line, line.endswith("/"), 0)
        else:
            target_tar = files_gz if os.path.exists(files_gz) else (files_plain if os.path.exists(files_plain) else (b_dict.get("file_path") or ""))
            if not target_tar or not os.path.exists(target_tar):
                return {"status": "ok", "path": subpath, "entries": []}
            t_mode = "r:gz" if target_tar.endswith(".gz") else "r:*"
            with tarfile.open(target_tar, t_mode) as tf:
                for m in tf.getmembers():
                    _add_member(m.name, m.isdir(), m.size)

        entries = sorted(seen.values(), key=lambda x: (not x["is_dir"], x["name"].lower()))
        return {"status": "ok", "path": subpath, "entries": entries[:300]}
    finally:
        await db.close()


def _run_mysql_query_tsv(sql: str, timeout: int = 20) -> List[List[str]]:
    """Thực thi câu lệnh SELECT trên MariaDB/MySQL và trả về các dòng dạng list cột."""
    root_pass = get_mysql_root_password()
    cmd_candidates = [
        ["sudo", "mysql", "-N", "-B", "-e", sql],
        ["mysql", "-N", "-B", "-e", sql],
    ]
    if root_pass:
        cmd_candidates.append(["mysql", "-u", "root", f"-p{root_pass}", "-N", "-B", "-e", sql])
        cmd_candidates.append(["sudo", "mysql", "-u", "root", f"-p{root_pass}", "-N", "-B", sql])

    for cmd in cmd_candidates:
        try:
            res = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
            )
            if res.returncode == 0:
                rows: List[List[str]] = []
                for line in (res.stdout or "").splitlines():
                    if line.strip():
                        rows.append(line.split("\t"))
                return rows
        except Exception:
            continue
    return []


async def _resolve_scoped_domains_for_dbs(
    db,
    current_user: dict,
    ttype: str,
    target_id: int = 0,
    target_ids: Optional[List[int]] = None,
    exclude_ids: Optional[List[int]] = None,
) -> List[Dict[str, Any]]:
    """Lấy danh sách domain hợp lệ theo phạm vi Backup / Schedule và phân quyền RBAC."""
    is_admin, owner_uid_scope, owner_dom_scope = _get_owner_scope(current_user)
    t_ids = [int(x) for x in (target_ids or []) if x is not None]
    ex_ids = [int(x) for x in (exclude_ids or []) if x is not None]
    base_q = """
        SELECT d.id, d.domain_name, d.user_id, u.username as owner_username
        FROM domains d
        LEFT JOIN users u ON d.user_id = u.id
        WHERE COALESCE(d.is_system, 0) = 0
    """
    if owner_dom_scope > 0:
        c = await db.execute(base_q + " AND d.id = ?", (owner_dom_scope,))
        return [dict(r) for r in await c.fetchall()]

    if ttype == "website" and target_id > 0:
        if is_admin:
            c = await db.execute(base_q + " AND d.id = ?", (target_id,))
        else:
            c = await db.execute(base_q + " AND d.user_id = ? AND d.id = ?", (owner_uid_scope, target_id))
        return [dict(r) for r in await c.fetchall()]

    if not is_admin:
        if ttype == "selected_domains":
            if not t_ids:
                return []
            ph = ",".join(["?"] * len(t_ids))
            c = await db.execute(base_q + f" AND d.user_id = ? AND d.id IN ({ph}) ORDER BY d.id ASC", [owner_uid_scope, *t_ids])
            return [dict(r) for r in await c.fetchall()]
        if ttype == "exclude_domains" and ex_ids:
            ph = ",".join(["?"] * len(ex_ids))
            c = await db.execute(base_q + f" AND d.user_id = ? AND d.id NOT IN ({ph}) ORDER BY d.id ASC", [owner_uid_scope, *ex_ids])
            return [dict(r) for r in await c.fetchall()]
        c = await db.execute(base_q + " AND d.user_id = ? ORDER BY d.id ASC", (owner_uid_scope,))
        return [dict(r) for r in await c.fetchall()]

    if ttype == "hosting_user":
        if not t_ids:
            return []
        ph = ",".join(["?"] * len(t_ids))
        c = await db.execute(base_q + f" AND d.user_id IN ({ph}) ORDER BY d.id ASC", t_ids)
        return [dict(r) for r in await c.fetchall()]
    if ttype == "selected_domains":
        if not t_ids:
            return []
        ph = ",".join(["?"] * len(t_ids))
        c = await db.execute(base_q + f" AND d.id IN ({ph}) ORDER BY d.id ASC", t_ids)
        return [dict(r) for r in await c.fetchall()]
    if ttype == "exclude_domains" and ex_ids:
        ph = ",".join(["?"] * len(ex_ids))
        c = await db.execute(base_q + f" AND d.id NOT IN ({ph}) ORDER BY d.id ASC", ex_ids)
        return [dict(r) for r in await c.fetchall()]
    c = await db.execute(base_q + " ORDER BY d.id ASC")
    return [dict(r) for r in await c.fetchall()]


@router.post("/target-databases")
async def list_target_databases(req: BackupTargetDbsReq, current_user: dict = Depends(get_current_user)):
    """Liệt kê danh sách MySQL/MariaDB database thuộc phạm vi Backup / Backup Job kèm kích thước thực tế."""
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        ttype = (req.target_type or "all").strip().lower()
        doms = await _resolve_scoped_domains_for_dbs(
            db,
            current_user,
            ttype=ttype,
            target_id=int(req.target_id or 0),
            target_ids=req.target_ids,
            exclude_ids=req.exclude_ids,
        )
        db_domain_map: Dict[str, Dict[str, Any]] = {}
        for dom in doms:
            dnames = await _collect_domain_databases(db, int(dom["id"]), int(dom["user_id"] or 0), str(dom["domain_name"] or ""))
            for dn in dnames:
                if not _MYSQL_IDENT_RE.match(dn):
                    continue
                if dn not in db_domain_map:
                    db_domain_map[dn] = {
                        "db_name": dn,
                        "domain_id": int(dom["id"]),
                        "domain_name": dom["domain_name"],
                        "table_count": 0,
                        "size_bytes": 0,
                        "size_mb": 0.0,
                    }

        if db_domain_map:
            in_list = ",".join(f"'{dn}'" for dn in sorted(db_domain_map.keys()))
            sql = (
                "SELECT TABLE_SCHEMA, COUNT(*), COALESCE(SUM(COALESCE(DATA_LENGTH,0) + COALESCE(INDEX_LENGTH,0)), 0) "
                f"FROM information_schema.TABLES WHERE TABLE_SCHEMA IN ({in_list}) GROUP BY TABLE_SCHEMA;"
            )
            for cols in _run_mysql_query_tsv(sql):
                if len(cols) >= 3 and cols[0] in db_domain_map:
                    tcnt = int(float(cols[1] or 0))
                    sbytes = int(float(cols[2] or 0))
                    db_domain_map[cols[0]]["table_count"] = tcnt
                    db_domain_map[cols[0]]["size_bytes"] = sbytes
                    db_domain_map[cols[0]]["size_mb"] = round(sbytes / (1024 * 1024), 2)

        databases = sorted(
            db_domain_map.values(),
            key=lambda x: (-x["size_bytes"], x["db_name"].lower()),
        )
        return {"status": "ok", "databases": databases}
    finally:
        await db.close()


@router.get("/databases/{db_name}/tables")
async def list_database_tables(db_name: str, current_user: dict = Depends(get_current_user)):
    """Liệt kê tất cả các bảng trong 1 MySQL/MariaDB database kèm số dòng và dung lượng để chọn loại trừ khi backup."""
    clean_db = (db_name or "").strip()
    if not _MYSQL_IDENT_RE.match(clean_db):
        raise HTTPException(status_code=400, detail="Tên database không hợp lệ!")

    is_admin, owner_uid_scope, owner_dom_scope = _get_owner_scope(current_user)
    if not is_admin:
        db = await get_db_connection()
        try:
            doms = await _resolve_scoped_domains_for_dbs(db, current_user, ttype="all")
            allowed_dbs = set()
            for dom in doms:
                for dn in await _collect_domain_databases(db, int(dom["id"]), int(dom["user_id"] or 0), str(dom["domain_name"] or "")):
                    allowed_dbs.add(dn)
            if owner_dom_scope == 0 and owner_uid_scope > 0:
                c_u = await db.execute("SELECT db_name FROM databases WHERE user_id = ?", (owner_uid_scope,))
                for r in await c_u.fetchall():
                    if r[0]:
                        allowed_dbs.add(str(r[0]).strip())
            if clean_db not in allowed_dbs:
                raise HTTPException(status_code=403, detail="Bạn không có quyền truy cập cấu trúc database này!")
        finally:
            await db.close()

    sql = (
        "SELECT TABLE_NAME, COALESCE(ENGINE, ''), COALESCE(TABLE_ROWS, 0), "
        "COALESCE(DATA_LENGTH, 0), COALESCE(INDEX_LENGTH, 0), "
        "COALESCE(DATA_LENGTH, 0) + COALESCE(INDEX_LENGTH, 0) AS total_bytes "
        f"FROM information_schema.TABLES WHERE TABLE_SCHEMA = '{clean_db}' "
        "ORDER BY total_bytes DESC, TABLE_NAME ASC;"
    )
    tables: List[Dict[str, Any]] = []
    total_bytes = 0
    for cols in _run_mysql_query_tsv(sql, timeout=25):
        if len(cols) < 6:
            continue
        tname = cols[0].strip()
        if not tname:
            continue
        tbytes = int(float(cols[5] or 0))
        total_bytes += tbytes
        tables.append({
            "table_name": tname,
            "engine": cols[1].strip(),
            "rows": int(float(cols[2] or 0)),
            "data_bytes": int(float(cols[3] or 0)),
            "index_bytes": int(float(cols[4] or 0)),
            "size_bytes": tbytes,
            "size_mb": round(tbytes / (1024 * 1024), 2),
        })

    return {
        "status": "ok",
        "db_name": clean_db,
        "tables": tables,
        "total_tables": len(tables),
        "total_bytes": total_bytes,
    }


@router.post("/create")
async def create_backup(req: BackupCreateReq, current_user: dict = Depends(get_current_user)):
    """Đưa tác vụ tạo bản sao lưu Website vào Backup Queue (Full hoặc Incremental, hỗ trợ Multi-Destination)."""
    db = await get_db_connection()
    await ensure_backup_schema(db)
    is_admin, owner_uid_scope, owner_dom_scope = _get_owner_scope(current_user)
    dest_ids = [int(x) for x in (req.destination_ids or []) if x is not None]
    if is_admin:
        if not dest_ids:
            dest_ids = [int(req.destination_id or 0)]
    else:
        dest_ids = [did for did in dest_ids if did > 0]
        if not dest_ids and int(req.destination_id or 0) > 0:
            dest_ids = [int(req.destination_id)]
        if not dest_ids:
            raise HTTPException(status_code=400, detail="Vui lòng tạo và chọn ít nhất 1 Destination riêng của bạn trước khi sao lưu!")
    domains_list: List[Dict[str, Any]] = []
    try:
        if not is_admin:
            for did in dest_ids:
                c_d = await db.execute(
                    "SELECT storage_type, COALESCE(user_id, 0) as user_id, COALESCE(domain_id, 0) as domain_id, COALESCE(is_default, 0) as is_default FROM backup_destinations WHERE id = ?",
                    (did,),
                )
                d_row = await c_d.fetchone()
                if not d_row or not _is_owned_by_scope(d_row["user_id"], d_row["domain_id"], current_user):
                    raise HTTPException(status_code=403, detail="Bạn chỉ được sử dụng điểm lưu trữ do chính mình thêm!")
                if (d_row["storage_type"] or "").lower() == "local":
                    if not (owner_dom_scope > 0 and int(d_row["is_default"] or 0) == 1):
                        raise HTTPException(status_code=403, detail="Tài khoản Hosting User không được phép backup Local. Vui lòng sử dụng Destination lưu trữ từ xa!")

        ttype = (req.target_type or "").strip().lower()
        t_ids = [int(x) for x in (req.target_ids or []) if x is not None]
        ex_ids = [int(x) for x in (req.exclude_ids or []) if x is not None]
        base_q = """
            SELECT d.id, d.domain_name, d.user_id, u.username as owner_username
            FROM domains d
            LEFT JOIN users u ON d.user_id = u.id
        """

        if owner_dom_scope > 0:
            # Website User: chỉ sao lưu đúng domain của chính mình
            c = await db.execute(base_q + " WHERE d.id = ?", (owner_dom_scope,))
            domains_list = [dict(r) for r in await c.fetchall()]
        elif not ttype:
            # Tương thích ngược: chỉ định 1 domain_id
            if not req.domain_id:
                raise HTTPException(status_code=400, detail="Vui lòng chọn website cần sao lưu!")
            c = await db.execute(base_q + " WHERE d.id = ?", (int(req.domain_id),))
            dom = await c.fetchone()
            if not dom:
                raise HTTPException(status_code=404, detail="Không tìm thấy website cần sao lưu!")
            _check_domain_access(current_user, int(req.domain_id), dom["user_id"])
            domains_list = [dict(dom)]
        elif not is_admin:
            # Hosting User: luôn giới hạn trong các domain thuộc owner_uid_scope
            if ttype == "all":
                c = await db.execute(base_q + " WHERE d.user_id = ? ORDER BY d.id ASC", (owner_uid_scope,))
                domains_list = [dict(r) for r in await c.fetchall()]
            elif ttype == "selected_domains":
                if not t_ids:
                    raise HTTPException(status_code=400, detail="Vui lòng chọn ít nhất 1 website!")
                ph = ",".join(["?"] * len(t_ids))
                c = await db.execute(base_q + f" WHERE d.user_id = ? AND d.id IN ({ph}) ORDER BY d.id ASC", [owner_uid_scope, *t_ids])
                domains_list = [dict(r) for r in await c.fetchall()]
            elif ttype == "exclude_domains":
                if ex_ids:
                    ph = ",".join(["?"] * len(ex_ids))
                    c = await db.execute(base_q + f" WHERE d.user_id = ? AND d.id NOT IN ({ph}) ORDER BY d.id ASC", [owner_uid_scope, *ex_ids])
                else:
                    c = await db.execute(base_q + " WHERE d.user_id = ? ORDER BY d.id ASC", (owner_uid_scope,))
                domains_list = [dict(r) for r in await c.fetchall()]
            else:
                raise HTTPException(status_code=400, detail="Phạm vi đối tượng không hợp lệ!")
        else:
            # Admin
            if ttype == "all":
                c = await db.execute(base_q + " ORDER BY d.id ASC")
                domains_list = [dict(r) for r in await c.fetchall()]
            elif ttype == "hosting_user":
                if not t_ids:
                    raise HTTPException(status_code=400, detail="Vui lòng chọn ít nhất 1 Hosting User!")
                ph = ",".join(["?"] * len(t_ids))
                c = await db.execute(base_q + f" WHERE d.user_id IN ({ph}) ORDER BY d.id ASC", t_ids)
                domains_list = [dict(r) for r in await c.fetchall()]
            elif ttype == "selected_domains":
                if not t_ids:
                    raise HTTPException(status_code=400, detail="Vui lòng chọn ít nhất 1 website!")
                ph = ",".join(["?"] * len(t_ids))
                c = await db.execute(base_q + f" WHERE d.id IN ({ph}) ORDER BY d.id ASC", t_ids)
                domains_list = [dict(r) for r in await c.fetchall()]
            elif ttype == "exclude_domains":
                if ex_ids:
                    ph = ",".join(["?"] * len(ex_ids))
                    c = await db.execute(base_q + f" WHERE d.id NOT IN ({ph}) ORDER BY d.id ASC", ex_ids)
                else:
                    c = await db.execute(base_q + " ORDER BY d.id ASC")
                domains_list = [dict(r) for r in await c.fetchall()]
            else:
                raise HTTPException(status_code=400, detail="Phạm vi đối tượng không hợp lệ!")
    finally:
        await db.close()

    if not domains_list:
        raise HTTPException(status_code=400, detail="Không có website nào khớp với phạm vi đối tượng đã chọn!")

    q_res = await enqueue_manual_backup_batch(
        domains_list=domains_list,
        created_by_user_id=current_user["id"],
        created_by_role="admin" if is_admin else "user",
        destination_ids=dest_ids,
        backup_mode="full",
        max_incremental_versions=0,
        components=req.components or ["all"],
        keep_local_copy=req.keep_local_copy if is_admin else False,
        created_by_domain_id=owner_dom_scope,
        excluded_tables=sanitize_excluded_tables(req.excluded_tables),
    )
    target_desc = domains_list[0]["domain_name"] if len(domains_list) == 1 else f"{len(domains_list)} websites"
    return {
        "status": "ok",
        "run_id": q_res["run_id"],
        "message": f"Đã đưa tác vụ sao lưu {target_desc} vào hàng đợi Queue #{q_res['run_id']}. Theo dõi trực tiếp tại tab Queue!",
    }


@router.post("/restore/{backup_id}")
async def restore_backup(
    backup_id: int,
    req: Optional[BackupRestoreReq] = None,
    current_user: dict = Depends(get_current_user),
):
    """Đưa tác vụ Khôi phục Website vào Backup Queue (hỗ trợ cả website đã xóa & chọn Hosting User đích)."""
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        c = await db.execute(
            """
            SELECT b.id, b.domain_id, b.user_id as bk_user_id,
                   COALESCE(d.user_id, b.owner_user_id_snap, b.user_id) as domain_owner_id,
                   COALESCE(d.domain_name, b.domain_name_snap, 'Website') as domain_name,
                   COALESCE(u.username, b.owner_username_snap, 'admin') as owner_username
            FROM backups b
            LEFT JOIN domains d ON b.domain_id = d.id
            LEFT JOIN users u ON COALESCE(d.user_id, b.user_id) = u.id
            WHERE b.id = ?
            """,
            (backup_id,),
        )
        b = await c.fetchone()
        if not b:
            raise HTTPException(status_code=404, detail="Không tìm thấy bản sao lưu!")
        if current_user.get("role") != "admin":
            if b["domain_id"]:
                _check_domain_access(current_user, b["domain_id"], b["domain_owner_id"])
            elif int(b["bk_user_id"] or 0) != int(current_user.get("id") or 0):
                raise HTTPException(status_code=403, detail="Bạn không có quyền khôi phục bản sao lưu này!")
        domain_name = b["domain_name"]
        domain_id = b["domain_id"]
        owner_username = b["owner_username"]
    finally:
        await db.close()

    body = req or BackupRestoreReq()
    is_admin = (current_user.get("role") == "admin")
    raw_comps = [str(x).strip().lower() for x in (body.components or ["all"]) if x]
    if not is_admin:
        allowed_user_comps = {"files", "databases", "db_users", "crons"}
        if "all" in raw_comps:
            comps = ["files", "databases", "db_users", "crons"]
        else:
            comps = [c for c in raw_comps if c in allowed_user_comps]
        if not comps:
            raise HTTPException(
                status_code=403,
                detail="Bạn chỉ được phép khôi phục Mã nguồn (Files), Cơ sở dữ liệu (Database / DB Users) và Cronjobs!",
            )
        target_uid = None
    else:
        comps = raw_comps
        target_uid = body.target_user_id

    q_res = await enqueue_restore(
        backup_id=backup_id,
        domain_id=domain_id,
        domain_name=domain_name,
        owner_username=owner_username,
        created_by_user_id=current_user["id"],
        created_by_role="admin" if is_admin else "user",
        created_by_domain_id=int(current_user.get("web_domain_id") or 0) if not is_admin else 0,
        payload={
            "backup_id": backup_id,
            "components": comps,
            "selected_databases": body.selected_databases,
            "selected_db_users": body.selected_db_users,
            "selected_paths": body.selected_paths,
            "selected_crons": body.selected_crons,
            "clean_files": bool(body.clean_files),
            "target_user_id": target_uid,
        },
    )
    return {
        "status": "ok",
        "run_id": q_res["run_id"],
        "message": f"Đã đưa tác vụ khôi phục {domain_name} vào hàng đợi Queue #{q_res['run_id']}. Theo dõi tại tab Queue!",
    }


@router.get("/{backup_id}/download")
async def download_backup(backup_id: int, current_user: dict = Depends(get_current_user)):
    """Tải tệp sao lưu về máy (tự động tải từ Google Drive nếu chỉ lưu trên Cloud)."""
    db = await get_db_connection()
    await ensure_backup_schema(db)
    tmp_dir = None
    try:
        cur = await db.execute(
            """
            SELECT b.*, COALESCE(d.domain_name, b.domain_name_snap, 'Website') as domain_name,
                   COALESCE(d.user_id, b.owner_user_id_snap, b.user_id) as domain_owner_id
            FROM backups b
            LEFT JOIN domains d ON b.domain_id = d.id
            WHERE b.id = ?
            """,
            (backup_id,),
        )
        b = await cur.fetchone()
        if not b:
            raise HTTPException(status_code=404, detail="Không tìm thấy bản sao lưu!")
        if current_user.get("role") != "admin":
            if b["domain_id"]:
                _check_domain_access(current_user, b["domain_id"], b["domain_owner_id"])
            elif int(b["user_id"] or 0) != int(current_user.get("id") or 0):
                raise HTTPException(status_code=403, detail="Bạn không có quyền xem bản sao lưu này!")
        b_dict = dict(b)
        if current_user.get("role") != "admin" and (b_dict.get("created_by_role") or "admin") == "admin":
            raise HTTPException(status_code=403, detail="Bản sao lưu hệ thống do Quản trị viên tạo chỉ có thể dùng để Khôi phục!")
        fp = b_dict.get("file_path") or ""
        comp_dl = (b_dict.get("compression") or "").lower()
        dl_ext = "zip" if comp_dl == "zip" else ("tar.zst" if comp_dl == "zstd" else "tar.gz")
        fname = os.path.basename(fp) if fp else f"backup_{b_dict['domain_name']}_{backup_id}.{dl_ext}"
        dl_media = "application/zip" if fname.endswith(".zip") else ("application/zstd" if fname.endswith(".tar.zst") else "application/gzip")

        # Nếu là bản Incremental -> gom cả bản Full gốc và các bản Lũy tiến trước đó thành 1 gói .tar
        inc_idx = int(b_dict.get("inc_index") or 0)
        chain_id = b_dict.get("chain_id") or ""
        if (b_dict.get("backup_type") == "incremental" or inc_idx > 0) and chain_id:
            c_ch = await db.execute(
                """
                SELECT * FROM backups
                WHERE chain_id = ? AND inc_index <= ? AND status = 'success'
                ORDER BY inc_index ASC, CASE WHEN destination_id = ? THEN 0 ELSE 1 END, id ASC
                """,
                (chain_id, inc_idx, int(b_dict.get("destination_id") or 0)),
            )
            dedup = {}
            for sr in await c_ch.fetchall():
                sd = dict(sr)
                k = int(sd.get("inc_index") or 0)
                if k not in dedup:
                    dedup[k] = sd
            chain_rows = [dedup[k] for k in sorted(dedup.keys())]
            if len(chain_rows) > 1:
                import tarfile
                import shutil
                tmp_dir = tempfile.mkdtemp(prefix="pp_dl_chain_")
                bundle_name = f"backup_{b_dict['domain_name']}_full_to_inc{inc_idx}.tar"
                bundle_path = os.path.join(tmp_dir, bundle_name)
                folder_inside = f"full_to_inc{inc_idx}_{b_dict['domain_name']}"
                order_lines = [
                    f"PressPanel Incremental Backup Chain ({b_dict['domain_name']})",
                    f"Chain ID: {chain_id}",
                    "Restore Order (extract Full first, then each Incremental in order):",
                    "",
                ]
                with tarfile.open(bundle_path, "w") as tf:
                    for step_bk in chain_rows:
                        if (step_bk.get("compression") or "").lower() == "uncompressed":
                            step_fp = step_bk.get("file_path") or ""
                            step_dir_src = step_fp if (step_fp and os.path.isdir(step_fp)) else None
                            if not step_dir_src:
                                d_id = int(step_bk.get("destination_id") or 0)
                                from app.services.cloud_backup import _get_destination_row
                                from app.services.backup_providers import get_provider
                                d_info = await _get_destination_row(db, d_id) if d_id > 0 else None
                                if d_info:
                                    prov = get_provider(d_info["storage_type"], d_info["config"])
                                    sr = step_bk.get("remote_file_id") or step_fp
                                    step_dir_src = os.path.join(tmp_dir, f"uncomp_{step_bk['id']}")
                                    loop = asyncio.get_event_loop()
                                    await loop.run_in_executor(None, lambda p=prov, s=sr, d=step_dir_src: p.download_directory(s, d))
                            if step_dir_src and os.path.isdir(step_dir_src):
                                snap_tar = os.path.join(tmp_dir, f"snap_{step_bk['id']}.tar")
                                subprocess.run(["tar", "-cf", snap_tar, "-C", step_dir_src, "."], check=False)
                                step_local = snap_tar
                            else:
                                continue
                        else:
                            step_local = await _ensure_archive_available(db, step_bk, tmp_dir)
                        orig_fp = step_bk.get("file_path") or ""
                        orig_name = os.path.basename(orig_fp) if orig_fp else f"backup_{b_dict['domain_name']}_inc{step_bk.get('inc_index', 0)}_{step_bk['id']}.tar.gz"
                        if (step_bk.get("compression") or "").lower() == "uncompressed" and not orig_name.endswith(".tar"):
                            orig_name = f"{orig_name}.tar"
                        arc_member = f"{folder_inside}/{int(step_bk.get('inc_index') or 0):02d}_{orig_name}"
                        tf.add(step_local, arcname=arc_member)
                        order_lines.append(f"{int(step_bk.get('inc_index') or 0):02d}. {os.path.basename(arc_member)} ({step_bk.get('created_at', '')})")
                    readme_path = os.path.join(tmp_dir, "RESTORE_ORDER.txt")
                    with open(readme_path, "w", encoding="utf-8") as rf:
                        rf.write("\n".join(order_lines) + "\n")
                    tf.add(readme_path, arcname=f"{folder_inside}/RESTORE_ORDER.txt")

                def _cleanup_chain():
                    shutil.rmtree(tmp_dir, ignore_errors=True)

                return FileResponse(
                    bundle_path,
                    filename=bundle_name,
                    media_type="application/x-tar",
                    background=BackgroundTask(_cleanup_chain),
                )

        if (b_dict.get("compression") or "").lower() == "uncompressed":
            import shutil
            tmp_dir = tempfile.mkdtemp(prefix="pp_dl_uncomp_")
            dl_tar_name = f"backup_{b_dict['domain_name']}_{backup_id}.tar"
            dl_tar_path = os.path.join(tmp_dir, dl_tar_name)
            src_dir = fp if (fp and os.path.isdir(fp)) else None
            if not src_dir:
                dest_id = int(b_dict.get("destination_id") or 0)
                from app.services.cloud_backup import _get_destination_row
                from app.services.backup_providers import get_provider
                dest_info = await _get_destination_row(db, dest_id) if dest_id > 0 else None
                if not dest_info:
                    raise HTTPException(status_code=404, detail="Không tìm thấy Destination để tải bản sao lưu!")
                provider = get_provider(dest_info["storage_type"], dest_info["config"])
                src_rel = b_dict.get("remote_file_id") or fp
                src_dir = os.path.join(tmp_dir, "snapshot")
                loop = asyncio.get_event_loop()
                await loop.run_in_executor(None, lambda p=provider, s=src_rel, d=src_dir: p.download_directory(s, d))
            subprocess.run(["tar", "-cf", dl_tar_path, "-C", src_dir, "."], check=True)

            def _cleanup_uncomp():
                shutil.rmtree(tmp_dir, ignore_errors=True)

            return FileResponse(dl_tar_path, filename=dl_tar_name, media_type="application/x-tar", background=BackgroundTask(_cleanup_uncomp))

        if fp and os.path.exists(fp):
            return FileResponse(fp, filename=fname, media_type=dl_media)

        tmp_dir = tempfile.mkdtemp(prefix="pp_dl_")
        dl_path = await _ensure_archive_available(db, b_dict, tmp_dir)

        def _cleanup():
            import shutil
            shutil.rmtree(tmp_dir, ignore_errors=True)

        return FileResponse(dl_path, filename=fname, media_type=dl_media, background=BackgroundTask(_cleanup))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Không thể tải bản sao lưu: {e}")
    finally:
        await db.close()


@router.post("/{backup_id}/note")
async def update_backup_note(backup_id: int, req: BackupNoteReq, current_user: dict = Depends(get_current_user)):
    """Cập nhật ghi chú cho bản sao lưu (JetBackup Notes)."""
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        c = await db.execute(
            "SELECT b.id, b.domain_id, b.user_id, d.user_id as domain_owner_id FROM backups b LEFT JOIN domains d ON b.domain_id = d.id WHERE b.id = ?",
            (backup_id,),
        )
        b = await c.fetchone()
        if not b:
            raise HTTPException(status_code=404, detail="Không tìm thấy bản sao lưu!")
        _check_domain_access(current_user, b["domain_id"] or 0, b["domain_owner_id"] or b["user_id"])
        note_text = (req.notes or "").strip()[:500]
        await db.execute("UPDATE backups SET notes = ? WHERE id = ?", (note_text, backup_id))
        await db.commit()
        return {"status": "ok", "notes": note_text, "message": "Đã lưu ghi chú bản sao lưu!"}
    finally:
        await db.close()


@router.post("/{backup_id}/lock")
async def toggle_backup_lock(backup_id: int, current_user: dict = Depends(get_current_user)):
    """Khóa / mở khóa bản sao lưu (chống xóa nhầm hoặc Retention xóa)."""
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        c = await db.execute(
            "SELECT b.id, b.domain_id, b.user_id, COALESCE(b.is_locked, 0) as is_locked, d.user_id as domain_owner_id FROM backups b LEFT JOIN domains d ON b.domain_id = d.id WHERE b.id = ?",
            (backup_id,),
        )
        b = await c.fetchone()
        if not b:
            raise HTTPException(status_code=404, detail="Không tìm thấy bản sao lưu!")
        _check_domain_access(current_user, b["domain_id"] or 0, b["domain_owner_id"] or b["user_id"])
        new_lock = 0 if int(b["is_locked"] or 0) == 1 else 1
        await db.execute("UPDATE backups SET is_locked = ? WHERE id = ?", (new_lock, backup_id))
        await db.commit()
        return {"status": "ok", "is_locked": bool(new_lock), "message": "Đã khóa bản sao lưu!" if new_lock else "Đã mở khóa bản sao lưu!"}
    finally:
        await db.close()


@router.delete("/{backup_id}")
async def delete_backup(backup_id: int, current_user: dict = Depends(get_current_user)):
    """Xóa bản sao lưu khỏi Local, Google Drive và CSDL."""
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        c = await db.execute(
            """
            SELECT b.id, b.domain_id, b.user_id, COALESCE(b.is_locked, 0) as is_locked,
                   COALESCE(b.created_by_role, 'admin') as created_by_role, d.user_id as domain_owner_id
            FROM backups b
            LEFT JOIN domains d ON b.domain_id = d.id
            WHERE b.id = ?
            """,
            (backup_id,),
        )
        b = await c.fetchone()
        if not b:
            raise HTTPException(status_code=404, detail="Không tìm thấy bản sao lưu!")
        _check_domain_access(current_user, b["domain_id"] or 0, b["domain_owner_id"] or b["user_id"])
        if current_user.get("role") != "admin" and (b["created_by_role"] or "admin") == "admin":
            raise HTTPException(status_code=403, detail="Bạn không thể xóa bản sao lưu hệ thống do Quản trị viên tạo (chỉ có quyền Khôi phục)!")
        if int(b["is_locked"] or 0) == 1:
            raise HTTPException(status_code=400, detail="Bản sao lưu đang được khóa (Locked). Hãy mở khóa trước khi xóa!")

        await delete_backup_record(db, backup_id)
        return {"status": "ok", "message": "Đã xóa bản sao lưu thành công!"}
    finally:
        await db.close()


# ==============================================================================
# DESTINATIONS API (GOOGLE DRIVE + MỞ RỘNG S3, FTP, SFTP SAU NÀY)
# ==============================================================================

def _resolve_web_user_local_backup_path(current_user: dict) -> str:
    """Return fixed /home/{linux_user}/backups path for a Website User."""
    doc_root = (current_user.get("document_root") or "").strip()
    m = re.match(r"^/home/([^/]+)/", doc_root)
    if m:
        linux_user = m.group(1)
    else:
        linux_user = re.sub(r"[^a-zA-Z0-9_-]", "", (current_user.get("username") or "webuser")) or "webuser"
    return f"/home/{linux_user}/backups"


async def ensure_web_user_default_local_dest(db, current_user: dict) -> Optional[int]:
    """Auto-provision & lock Website User's default Local Storage at /home/{user}/backups."""
    if current_user.get("role") == "admin" or not current_user.get("web_domain_id"):
        return None
    uid = int(current_user.get("id") or 0)
    dom_id = int(current_user.get("web_domain_id") or 0)
    fixed_path = _resolve_web_user_local_backup_path(current_user)

    c = await db.execute(
        "SELECT id, config_json, COALESCE(is_default, 0) as is_default FROM backup_destinations WHERE user_id = ? AND COALESCE(domain_id, 0) = ? AND (COALESCE(is_default, 0) = 1 OR LOWER(storage_type) = 'local') ORDER BY id ASC LIMIT 1",
        (uid, dom_id),
    )
    row = await c.fetchone()
    if row:
        try:
            cfg = json.loads(row["config_json"] or "{}")
        except Exception:
            cfg = {}
        changed = (int(row["is_default"] or 0) != 1) or (cfg.get("local_path") != fixed_path)
        if changed:
            cfg["local_path"] = fixed_path
            cfg["keep_local"] = True
            await db.execute(
                "UPDATE backup_destinations SET is_default = 1, storage_type = 'local', config_json = ? WHERE id = ?",
                (json.dumps(cfg, ensure_ascii=False), row["id"]),
            )
            await db.commit()
        return int(row["id"])

    cfg_new = {"local_path": fixed_path, "keep_local": True}
    cur = await db.execute(
        """
        INSERT INTO backup_destinations (name, storage_type, config_json, status, user_id, domain_id, is_default)
        VALUES (?, 'local', ?, 'active', ?, ?, 1)
        """,
        ("Local Storage", json.dumps(cfg_new, ensure_ascii=False), uid, dom_id),
    )
    await db.commit()
    return cur.lastrowid


@router.get("/destinations")
async def list_destinations(current_user: dict = Depends(get_current_user)):
    """
    Lấy danh sách các điểm lưu trữ Cloud & Local kèm trạng thái cài đặt Rclone.
    """
    db = await get_db_connection()
    await ensure_backup_schema(db)
    await ensure_web_user_default_local_dest(db, current_user)
    is_admin, uid, dom_id = _get_owner_scope(current_user)
    tools = get_available_tools()
    try:
        if is_admin:
            c = await db.execute(
                "SELECT id, name, storage_type, config_json, status, last_tested_at, created_at, COALESCE(user_id, 0) as user_id, COALESCE(domain_id, 0) as domain_id, COALESCE(is_default, 0) as is_default, COALESCE(speed_upload_mbps, 0) as speed_upload_mbps, COALESCE(speed_download_mbps, 0) as speed_download_mbps, COALESCE(latency_ms, 0) as latency_ms, speed_tested_at FROM backup_destinations WHERE (COALESCE(user_id, 0) = 0 OR user_id = ?) AND COALESCE(domain_id, 0) = 0 ORDER BY COALESCE(is_default, 0) DESC, id DESC",
                (int(current_user.get("id") or 0),),
            )
        else:
            c = await db.execute(
                "SELECT id, name, storage_type, config_json, status, last_tested_at, created_at, COALESCE(user_id, 0) as user_id, COALESCE(domain_id, 0) as domain_id, COALESCE(is_default, 0) as is_default, COALESCE(speed_upload_mbps, 0) as speed_upload_mbps, COALESCE(speed_download_mbps, 0) as speed_download_mbps, COALESCE(latency_ms, 0) as latency_ms, speed_tested_at FROM backup_destinations WHERE user_id = ? AND COALESCE(domain_id, 0) = ? ORDER BY COALESCE(is_default, 0) DESC, id DESC",
                (uid, dom_id),
            )
        rows = await c.fetchall()
        dests = []
        for r in rows:
            cfg = {}
            try:
                if r["config_json"]:
                    cfg = json.loads(r["config_json"])
            except Exception:
                cfg = {}
            q_used = round(float(cfg.get("quota_used_gb") or 0), 2)
            q_limit = round(float(cfg.get("quota_limit_gb") or 0), 2)
            q_free = round(float(cfg.get("quota_free_gb") or 0), 2)
            if (r["storage_type"] or "").lower() == "local":
                try:
                    import shutil
                    lpath = (cfg.get("local_path") or "/backup").strip() or "/backup"
                    chk = lpath
                    while chk and not os.path.exists(chk):
                        parent = os.path.dirname(chk)
                        if parent == chk:
                            break
                        chk = parent
                    du = shutil.disk_usage(chk or "/")
                    q_used = round(du.used / (1024 ** 3), 2)
                    q_limit = round(du.total / (1024 ** 3), 2)
                    q_free = round(du.free / (1024 ** 3), 2)
                except Exception:
                    pass
            elif q_limit > 0 and q_free <= 0:
                q_free = round(max(0.0, q_limit - q_used), 2)
            dests.append({
                "id": r["id"],
                "name": r["name"],
                "storage_type": r["storage_type"],
                "status": r["status"] or "active",
                "last_tested_at": r["last_tested_at"] or "",
                "created_at": r["created_at"],
                "auth_mode": cfg.get("auth_mode", "oauth2"),
                "client_id": cfg.get("client_id", ""),
                "has_custom_client_id": bool((cfg.get("client_id") or "").strip()),
                "folder_id": cfg.get("folder_id", ""),
                "keep_local": cfg.get("keep_local", True),
                "account_email": cfg.get("account_email", ""),
                "quota_used_gb": q_used,
                "quota_limit_gb": q_limit,
                "quota_free_gb": q_free,
                "quota_updated_at": cfg.get("quota_updated_at", ""),
                "local_path": cfg.get("local_path", ""),
                "s3_provider": cfg.get("s3_provider", ""),
                "endpoint": cfg.get("endpoint", ""),
                "bucket": cfg.get("bucket", ""),
                "region": cfg.get("region", ""),
                "host": cfg.get("host", ""),
                "port": cfg.get("port", 0),
                "user": cfg.get("user", ""),
                "base_path": cfg.get("base_path", "PressPanel"),
                "explicit_tls": cfg.get("explicit_tls", False),
                "compression": cfg.get("compression", "gzip"),
                "compression_level": int(cfg.get("compression_level") or 6),
                "drive_id": cfg.get("drive_id", ""),
                "is_default": bool(r["is_default"]),
                "speed_upload_mbps": round(float(r["speed_upload_mbps"] or 0), 2),
                "speed_download_mbps": round(float(r["speed_download_mbps"] or 0), 2),
                "latency_ms": round(float(r["latency_ms"] or 0), 1),
                "speed_tested_at": r["speed_tested_at"] or "",
                "has_secret": bool(cfg.get("secret_key") or cfg.get("password") or cfg.get("private_key") or cfg.get("refresh_token") or cfg.get("service_account_json") or cfg.get("client_secret") or cfg.get("rclone_token_json")),
            })
        return {
            "status": "ok",
            "destinations": dests,
            "data": dests,
            "rclone_installed": tools["rclone"],
            "rclone_version": tools.get("rclone_version", ""),
            "available_tools": tools,
        }
    finally:
        await db.close()


def _build_dest_config(req: DestinationCreateReq, existing_cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    stype = (req.storage_type or "gdrive").lower().strip()
    ex = existing_cfg or {}
    cfg_out: Optional[Dict[str, Any]] = None

    if stype == "local":
        lpath = (req.local_path or ex.get("local_path") or "/backup").strip()
        cfg_out = {"local_path": lpath, "keep_local": True}

    elif stype == "gdrive":
        auth_mode = (req.auth_mode or ex.get("auth_mode") or "oauth2").lower().strip()
        if auth_mode == "service_account":
            sa_raw = (req.service_account_json or ex.get("service_account_json") or "").strip()
            if not sa_raw:
                raise HTTPException(status_code=400, detail="Vui lòng dán nội dung Service Account JSON!")
            try:
                json.loads(sa_raw)
            except Exception:
                raise HTTPException(status_code=400, detail="Nội dung Service Account JSON không đúng định dạng JSON!")
            cfg_out = {
                "auth_mode": "service_account",
                "service_account_json": sa_raw,
                "folder_id": (req.folder_id or "").strip(),
                "keep_local": bool(req.keep_local),
            }
        elif auth_mode == "rclone":
            rt_json = (req.rclone_token_json or ex.get("rclone_token_json") or "").strip()
            if not rt_json:
                raise HTTPException(status_code=400, detail="Vui lòng dán Rclone Token JSON (lấy từ lệnh rclone authorize drive)!")
            try:
                json.loads(rt_json)
            except Exception:
                raise HTTPException(status_code=400, detail="Rclone Token JSON không đúng định dạng JSON!")
            cid = (req.client_id or "").strip()
            if cid:
                csec = (req.client_secret or ex.get("client_secret") or "").strip()
                if not csec:
                    raise HTTPException(
                        status_code=400,
                        detail="Khi nhập Client ID riêng, vui lòng nhập kèm Client Secret tương ứng (hoặc bỏ trống cả hai để dùng mặc định của Rclone)!",
                    )
            else:
                csec = ""
            cfg_out = {
                "auth_mode": "rclone",
                "client_id": cid,
                "client_secret": csec,
                "rclone_token_json": rt_json,
                "folder_id": (req.folder_id or "").strip(),
                "drive_id": (req.drive_id or "").strip(),
                "base_path": (req.base_path or "PressPanel").strip(),
                "keep_local": bool(req.keep_local),
            }
        elif auth_mode == "presspanel_oauth":
            rtok = (req.refresh_token or ex.get("refresh_token") or "").strip()
            if not rtok:
                raise HTTPException(
                    status_code=400,
                    detail="Vui lòng bấm nút Kết nối Google Drive (1-Click) để cấp quyền trước!",
                )
            cfg_out = {
                "auth_mode": "presspanel_oauth",
                "refresh_token": rtok,
                "account_email": (req.account_email or ex.get("account_email") or "").strip(),
                "folder_id": (req.folder_id or "").strip(),
                "keep_local": bool(req.keep_local),
            }
        else:
            cid = (req.client_id or ex.get("client_id") or "").strip()
            csec = (req.client_secret or ex.get("client_secret") or "").strip()
            rtok = (req.refresh_token or ex.get("refresh_token") or "").strip()
            rt_json = (req.rclone_token_json or ex.get("rclone_token_json") or "").strip()
            if not rt_json and (not cid or not csec or not rtok):
                raise HTTPException(status_code=400, detail="Vui lòng nhập đầy đủ Client ID, Client Secret và Refresh Token!")
            cfg_out = {
                "auth_mode": "oauth2",
                "client_id": cid,
                "client_secret": csec,
                "refresh_token": rtok,
                "rclone_token_json": rt_json,
                "folder_id": (req.folder_id or "").strip(),
                "keep_local": bool(req.keep_local),
            }

    elif stype in ("s3", "r2", "wasabi", "minio", "b2"):
        ak = (req.access_key or ex.get("access_key") or "").strip()
        sk = (req.secret_key or ex.get("secret_key") or "").strip()
        bkt = (req.bucket or ex.get("bucket") or "").strip()
        if not ak or not sk or not bkt:
            raise HTTPException(status_code=400, detail="Vui lòng nhập Access Key, Secret Key và Bucket Name!")
        cfg_out = {
            "s3_provider": (req.s3_provider or ex.get("s3_provider") or "").strip(),
            "endpoint": (req.endpoint or ex.get("endpoint") or "").strip(),
            "bucket": bkt,
            "access_key": ak,
            "secret_key": sk,
            "region": (req.region or ex.get("region") or "us-east-1").strip(),
            "force_path_style": bool(req.force_path_style),
            "base_path": (req.base_path or "PressPanel").strip(),
            "keep_local": bool(req.keep_local),
        }

    elif stype in ("ftp", "ftps", "sftp", "ssh", "rsync_ssh"):
        host = (req.host or ex.get("host") or "").strip()
        user = (req.user or ex.get("user") or "").strip()
        pw = req.password if req.password else ex.get("password", "")
        pkey = (req.private_key or ex.get("private_key") or "").strip()
        if not host or not user:
            raise HTTPException(status_code=400, detail="Vui lòng nhập Host/IP và Username!")
        default_port = 21 if stype in ("ftp", "ftps") else 22
        default_bp = "/backup/presspanel" if stype == "rsync_ssh" else "PressPanel"
        cfg_out = {
            "host": host,
            "port": int(req.port or ex.get("port") or default_port),
            "user": user,
            "password": pw,
            "private_key": pkey,
            "explicit_tls": bool(req.explicit_tls),
            "base_path": (req.base_path or ex.get("base_path") or default_bp).strip(),
            "keep_local": bool(req.keep_local),
        }

    elif stype in ("onedrive", "dropbox", "webdav"):
        cfg_out = {
            "endpoint": (req.endpoint or ex.get("endpoint") or "").strip(),
            "user": (req.user or ex.get("user") or "").strip(),
            "password": req.password if req.password else ex.get("password", ""),
            "vendor": (req.vendor or ex.get("vendor") or "other").strip(),
            "rclone_token_json": (req.rclone_token_json or ex.get("rclone_token_json") or "").strip(),
            "drive_id": (req.drive_id or ex.get("drive_id") or "").strip(),
            "drive_type": (req.drive_type or ex.get("drive_type") or "personal").strip(),
            "base_path": (req.base_path or "PressPanel").strip(),
            "rclone_extra_config": (req.rclone_extra_config or ex.get("rclone_extra_config") or "").strip(),
            "keep_local": bool(req.keep_local),
        }
        if stype == "webdav" and not cfg_out["endpoint"]:
            raise HTTPException(status_code=400, detail="Vui lòng nhập WebDAV URL (Endpoint)!")
        if stype in ("onedrive", "dropbox") and not cfg_out["rclone_token_json"]:
            raise HTTPException(status_code=400, detail=f"Vui lòng nhập Rclone OAuth Token JSON cho {stype.upper()}!")

    if cfg_out is None:
        raise HTTPException(status_code=400, detail=f"Destination '{stype}' chưa được hỗ trợ!")
    # Chống SSRF: chặn endpoint/host trỏ vào loopback, mạng nội bộ hoặc metadata
    target_ssrf = (cfg_out.get("endpoint") or cfg_out.get("host") or "").strip()
    if target_ssrf:
        import ipaddress, socket
        from urllib.parse import urlparse
        parsed_ep = urlparse(target_ssrf if "://" in target_ssrf else f"tcp://{target_ssrf}")
        hostname = (parsed_ep.hostname or "").strip().lower()
        if hostname in ("localhost", "ip6-localhost", "0.0.0.0", "127.0.0.1", "::1") or hostname.endswith(".local"):
            raise HTTPException(status_code=400, detail="Không được phép kết nối tới địa chỉ nội bộ hoặc loopback!")
        if hostname:
            try:
                addr_infos = socket.getaddrinfo(hostname, None)
                for ai in addr_infos:
                    ip_obj = ipaddress.ip_address(ai[4][0])
                    if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved or ip_obj.is_multicast:
                        raise HTTPException(status_code=400, detail="Không được phép kết nối tới IP nội bộ, loopback hoặc metadata!")
            except HTTPException:
                raise
            except Exception:
                pass
    cfg_out.pop("bwlimit", None)
    comp = str((req.compression if req.compression is not None else ex.get("compression", "uncompressed")) or "uncompressed").strip().lower()
    if comp not in ("uncompressed", "zip", "pigz", "gzip", "zstd", "none"):
        comp = "uncompressed"
    try:
        comp_lvl = max(1, min(9, int(req.compression_level if req.compression_level is not None else ex.get("compression_level", 6))))
    except Exception:
        comp_lvl = 6
    cfg_out["compression"] = comp
    cfg_out["compression_level"] = comp_lvl
    return cfg_out


@router.post("/destinations/gdrive/auth-url")
async def gdrive_build_auth_url(req: GdriveAuthUrlReq, current_user: dict = Depends(get_current_user)):
    """Tạo đường dẫn đăng nhập Google OAuth2 (giống aaPanel) để lấy Authorization Code."""
    import urllib.parse
    cid = (req.client_id or "").strip()
    if not cid:
        raise HTTPException(status_code=400, detail="Vui lòng nhập Client ID trước!")
    redir = (req.redirect_uri or "http://localhost").strip()
    params = urllib.parse.urlencode({
        "client_id": cid,
        "redirect_uri": redir,
        "response_type": "code",
        "scope": "https://www.googleapis.com/auth/drive",
        "access_type": "offline",
        "prompt": "consent",
    })
    return {"status": "ok", "auth_url": f"https://accounts.google.com/o/oauth2/v2/auth?{params}", "redirect_uri": redir}


@router.post("/destinations/gdrive/exchange-code")
async def gdrive_exchange_code(req: GdriveExchangeCodeReq, current_user: dict = Depends(get_current_user)):
    """Đổi Authorization Code (hoặc URL callback) lấy Refresh Token vĩnh viễn."""
    import urllib.parse
    import urllib.request
    import urllib.error

    cid = (req.client_id or "").strip()
    csec = (req.client_secret or "").strip()
    raw = (req.code_or_url or "").strip()
    redir = (req.redirect_uri or "http://localhost").strip()
    if not cid or not csec or not raw:
        raise HTTPException(status_code=400, detail="Vui lòng nhập đầy đủ Client ID, Client Secret và Code/URL!")

    code = raw
    if "code=" in raw:
        try:
            parsed = urllib.parse.urlparse(raw)
            qs = urllib.parse.parse_qs(parsed.query)
            if qs.get("code"):
                code = qs["code"][0]
            else:
                # Trường hợp dán query string không có scheme
                qs2 = urllib.parse.parse_qs(raw.lstrip("?"))
                if qs2.get("code"):
                    code = qs2["code"][0]
        except Exception:
            pass
    code = urllib.parse.unquote(code).strip()

    form = urllib.parse.urlencode({
        "code": code,
        "client_id": cid,
        "client_secret": csec,
        "redirect_uri": redir,
        "grant_type": "authorization_code",
    }).encode("utf-8")

    http_req = urllib.request.Request(
        "https://oauth2.googleapis.com/token",
        data=form,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(http_req, timeout=30) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="ignore")
        raise HTTPException(status_code=400, detail=f"Google từ chối đổi Code ({e.code}): {err_body}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Lỗi kết nối Google OAuth2: {e}")

    refresh_token = body.get("refresh_token")
    if not refresh_token:
        raise HTTPException(
            status_code=400,
            detail="Google không trả về refresh_token. Hãy thử tạo lại link ủy quyền và bấm 'Allow' lần nữa!",
        )
    return {
        "status": "ok",
        "refresh_token": refresh_token,
        "message": "Đã lấy Refresh Token thành công! Bạn có thể bấm Kiểm Tra Kết Nối và Lưu ngay.",
    }


@router.post("/destinations/test-raw")
async def test_raw_destination(req: DestinationCreateReq, current_user: dict = Depends(get_current_user)):
    """Kiểm tra kết nối Destination trước khi lưu."""
    is_admin, _, owner_dom_id = _get_owner_scope(current_user)
    existing_cfg = None
    is_default_dest = False
    if req.dest_id:
        db = await get_db_connection()
        try:
            c = await db.execute("SELECT COALESCE(user_id, 0) as user_id, COALESCE(domain_id, 0) as domain_id, config_json, COALESCE(is_default, 0) as is_default FROM backup_destinations WHERE id = ?", (int(req.dest_id),))
            row = await c.fetchone()
            if row:
                if not _is_owned_by_scope(row["user_id"], row["domain_id"], current_user):
                    raise HTTPException(status_code=403, detail="Bạn không có quyền kiểm tra Destination này!")
                if int(row["is_default"] or 0) == 1:
                    is_default_dest = True
                    req.storage_type = "local"
                    if not is_admin and owner_dom_id > 0:
                        req.local_path = _resolve_web_user_local_backup_path(current_user)
                try:
                    existing_cfg = json.loads(row["config_json"] or "{}")
                except Exception:
                    existing_cfg = {}
        finally:
            await db.close()

    stype = (req.storage_type or "gdrive").lower().strip()
    if not is_admin and stype == "local" and not (owner_dom_id > 0 and is_default_dest):
        raise HTTPException(status_code=403, detail="Người dùng chỉ được tạo Destination lưu trữ từ xa!")
    if not is_admin:
        req.keep_local = False
    cfg = _build_dest_config(req, existing_cfg=existing_cfg)
    try:
        provider = get_provider(stype, cfg)
        loop = asyncio.get_event_loop()
        res = await loop.run_in_executor(None, provider.test_connection)
        latency_ms = await loop.run_in_executor(None, provider.measure_latency_ms)
        sample_b = 100 * 1024 * 1024
        try:
            bench = await loop.run_in_executor(None, lambda p=provider, sb=sample_b: p.benchmark_speed(sb))
            res["upload_mbps"] = bench["upload_mbps"]
            res["download_mbps"] = bench["download_mbps"]
            res["latency_ms"] = bench.get("latency_ms") or latency_ms
            res["rate_limited"] = bool(bench.get("rate_limited"))
            res["using_shared_client_id"] = bool(bench.get("using_shared_client_id"))
            res["warning"] = bench.get("warning") or ""
            warn_suffix = ""
            if res["warning"]:
                warn_prefix = "⚠️ " if res["rate_limited"] else "💡 "
                warn_suffix = f" | {warn_prefix}{res['warning']}"
            res["message"] = f"{res.get('message', 'Kết nối thành công!')} | Tốc độ (100MB): ↑ {bench['upload_mbps']} MB/s · ↓ {bench['download_mbps']} MB/s · Ping {res['latency_ms']} ms{warn_suffix}"
        except Exception:
            res["upload_mbps"] = 0
            res["download_mbps"] = 0
            res["latency_ms"] = latency_ms
            res["message"] = f"{res.get('message', 'Kết nối thành công!')} | Ping {latency_ms} ms (chưa đo được băng thông 100MB)"
        return res
    except BackupProviderError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Lỗi kiểm tra kết nối: {e}")


_DEST_TEST_JOBS: Dict[str, Dict[str, Any]] = {}


def _prune_dest_test_jobs() -> None:
    now = time.time()
    stale = [k for k, v in _DEST_TEST_JOBS.items() if now - float(v.get("created_at") or 0) > 900]
    for k in stale:
        _DEST_TEST_JOBS.pop(k, None)


def _format_bench_message(res: Dict[str, Any], bench: Optional[Dict[str, Any]], latency_ms: float, cfg: Optional[Dict[str, Any]] = None) -> None:
    quota_suffix = ""
    if cfg:
        if float(cfg.get("quota_limit_gb") or 0) > 0:
            quota_suffix = f" | Dung lượng: {cfg['quota_used_gb']}/{cfg['quota_limit_gb']} GB (Còn {cfg['quota_free_gb']} GB)"
        elif float(cfg.get("quota_used_gb") or 0) > 0:
            quota_suffix = f" | Đã dùng: {cfg['quota_used_gb']} GB"
    if bench is not None:
        up_m = float(bench.get("upload_mbps") or 0)
        dl_m = float(bench.get("download_mbps") or 0)
        lat = float(bench.get("latency_ms") or latency_ms or 0)
        rl = bool(bench.get("rate_limited"))
        warn = bench.get("warning") or ""
        res["upload_mbps"] = up_m
        res["download_mbps"] = dl_m
        res["latency_ms"] = lat
        res["rate_limited"] = rl
        res["using_shared_client_id"] = bool(bench.get("using_shared_client_id"))
        res["warning"] = warn
        warn_suffix = f" | {warn}" if warn else ""
        res["message"] = f"{res.get('message', 'Kết nối thành công!')}{quota_suffix} | Tốc độ (100MB): ↑ {up_m} MB/s · ↓ {dl_m} MB/s · Ping {lat} ms{warn_suffix}"
    else:
        res["upload_mbps"] = 0
        res["download_mbps"] = 0
        res["latency_ms"] = latency_ms
        res["message"] = f"{res.get('message', 'Kết nối thành công!')}{quota_suffix} | Ping {latency_ms} ms (chưa đo được băng thông 100MB)"


async def _run_raw_test_job(job_id: str, stype: str, cfg: Dict[str, Any]) -> None:
    job = _DEST_TEST_JOBS.get(job_id)
    if not job:
        return
    try:
        provider = get_provider(stype, cfg)
        loop = asyncio.get_event_loop()
        job["progress"] = 5
        job["stage"] = "Đang xác thực kết nối & đo dung lượng..."
        res = await loop.run_in_executor(None, provider.test_connection)
        job["progress"] = 15
        job["stage"] = "Đang đo độ trễ mạng (Ping)..."
        latency_ms = await loop.run_in_executor(None, provider.measure_latency_ms)

        def _on_progress(pct: int, stage: str) -> None:
            j = _DEST_TEST_JOBS.get(job_id)
            if j and j.get("state") == "running":
                j["progress"] = max(18, min(95, int(pct)))
                if stage:
                    j["stage"] = stage

        bench: Optional[Dict[str, Any]] = None
        try:
            bench = await loop.run_in_executor(
                None, lambda p=provider: p.benchmark_speed(100 * 1024 * 1024, progress_cb=_on_progress)
            )
        except Exception:
            bench = None

        _format_bench_message(res, bench, latency_ms)
        job["progress"] = 100
        job["stage"] = "Hoàn tất kiểm tra!"
        job["result"] = res
        job["state"] = "done"
    except Exception as e:
        job["state"] = "error"
        job["error"] = str(e)
        job["stage"] = "Kiểm tra thất bại"


async def _run_saved_test_job(job_id: str, dest_id: int, storage_type: str, cfg: Dict[str, Any]) -> None:
    job = _DEST_TEST_JOBS.get(job_id)
    if not job:
        return
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        provider = get_provider(storage_type, cfg)
        loop = asyncio.get_event_loop()
        job["progress"] = 5
        job["stage"] = "Đang xác thực kết nối & đo dung lượng..."
        res = await loop.run_in_executor(None, provider.test_connection)
        job["progress"] = 15
        job["stage"] = "Đang đo độ trễ mạng (Ping)..."
        latency_ms = await loop.run_in_executor(None, provider.measure_latency_ms)

        def _on_progress(pct: int, stage: str) -> None:
            j = _DEST_TEST_JOBS.get(job_id)
            if j and j.get("state") == "running":
                j["progress"] = max(18, min(95, int(pct)))
                if stage:
                    j["stage"] = stage

        bench: Optional[Dict[str, Any]] = None
        try:
            bench = await loop.run_in_executor(
                None, lambda p=provider: p.benchmark_speed(100 * 1024 * 1024, progress_cb=_on_progress)
            )
        except Exception:
            bench = None

        job["progress"] = 96
        job["stage"] = "Đang lưu kết quả..."
        up_m = float((bench or {}).get("upload_mbps") or 0)
        dl_m = float((bench or {}).get("download_mbps") or 0)
        lat_val = float((bench or {}).get("latency_ms") or latency_ms or 0)
        cfg["account_email"] = res.get("account_email", cfg.get("account_email", ""))
        cfg["quota_used_gb"] = res.get("quota_used_gb", cfg.get("quota_used_gb", 0))
        cfg["quota_limit_gb"] = res.get("quota_limit_gb", cfg.get("quota_limit_gb", 0))
        cfg["quota_free_gb"] = res.get("quota_free_gb", cfg.get("quota_free_gb", 0))
        cfg["quota_updated_at"] = now_str

        db = await get_db_connection()
        try:
            await db.execute(
                """
                UPDATE backup_destinations
                SET config_json = ?, status = 'active', last_tested_at = ?,
                    speed_upload_mbps = CASE WHEN ? > 0 THEN ? ELSE speed_upload_mbps END,
                    speed_download_mbps = CASE WHEN ? > 0 THEN ? ELSE speed_download_mbps END,
                    latency_ms = ?, speed_tested_at = ?
                WHERE id = ?
                """,
                (json.dumps(cfg, ensure_ascii=False), now_str, up_m, up_m, dl_m, dl_m, lat_val, now_str, dest_id),
            )
            await db.commit()
        finally:
            await db.close()

        _format_bench_message(res, bench, lat_val, cfg=cfg)
        job["progress"] = 100
        job["stage"] = "Hoàn tất kiểm tra!"
        job["result"] = res
        job["state"] = "done"
    except Exception as e:
        try:
            db_err = await get_db_connection()
            try:
                await db_err.execute(
                    "UPDATE backup_destinations SET status = 'error', last_tested_at = ? WHERE id = ?",
                    (now_str, dest_id),
                )
                await db_err.commit()
            finally:
                await db_err.close()
        except Exception:
            pass
        job["state"] = "error"
        job["error"] = str(e)
        job["stage"] = "Kiểm tra thất bại"


@router.post("/destinations/test-raw-async")
async def test_raw_destination_async(req: DestinationCreateReq, current_user: dict = Depends(get_current_user)):
    """Khởi chạy kiểm tra kết nối Destination theo tác vụ nền để theo dõi tiến trình."""
    _prune_dest_test_jobs()
    is_admin, _, owner_dom_id = _get_owner_scope(current_user)
    existing_cfg = None
    is_default_dest = False
    if req.dest_id:
        db = await get_db_connection()
        try:
            c = await db.execute(
                "SELECT COALESCE(user_id, 0) as user_id, COALESCE(domain_id, 0) as domain_id, config_json, COALESCE(is_default, 0) as is_default FROM backup_destinations WHERE id = ?",
                (int(req.dest_id),),
            )
            row = await c.fetchone()
            if row:
                if not _is_owned_by_scope(row["user_id"], row["domain_id"], current_user):
                    raise HTTPException(status_code=403, detail="Bạn không có quyền kiểm tra Destination này!")
                if int(row["is_default"] or 0) == 1:
                    is_default_dest = True
                    req.storage_type = "local"
                    if not is_admin and owner_dom_id > 0:
                        req.local_path = _resolve_web_user_local_backup_path(current_user)
                try:
                    existing_cfg = json.loads(row["config_json"] or "{}")
                except Exception:
                    existing_cfg = {}
        finally:
            await db.close()

    stype = (req.storage_type or "gdrive").lower().strip()
    if not is_admin and stype == "local" and not (owner_dom_id > 0 and is_default_dest):
        raise HTTPException(status_code=403, detail="Người dùng chỉ được tạo Destination lưu trữ từ xa!")
    if not is_admin:
        req.keep_local = False
    cfg = _build_dest_config(req, existing_cfg=existing_cfg)
    job_id = uuid.uuid4().hex
    _DEST_TEST_JOBS[job_id] = {
        "state": "running",
        "progress": 5,
        "stage": "Đang kết nối & xác thực...",
        "result": None,
        "error": None,
        "created_at": time.time(),
        "owner_uid": current_user["id"],
    }
    asyncio.create_task(_run_raw_test_job(job_id, stype, cfg))
    return {"status": "ok", "job_id": job_id}


@router.post("/destinations/{dest_id}/test-async")
async def test_saved_destination_async(dest_id: int, current_user: dict = Depends(get_current_user)):
    """Khởi chạy kiểm tra Destination đã lưu theo tác vụ nền để hiển thị thanh tiến trình."""
    _prune_dest_test_jobs()
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        c = await db.execute(
            "SELECT id, name, storage_type, config_json, COALESCE(user_id, 0) as user_id, COALESCE(domain_id, 0) as domain_id FROM backup_destinations WHERE id = ?",
            (dest_id,),
        )
        row = await c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy Destination!")
        if not _is_owned_by_scope(row["user_id"], row["domain_id"], current_user):
            raise HTTPException(status_code=403, detail="Bạn không có quyền kiểm tra điểm lưu trữ này!")
        cfg = json.loads(row["config_json"] or "{}")
        storage_type = row["storage_type"]
    finally:
        await db.close()

    job_id = uuid.uuid4().hex
    _DEST_TEST_JOBS[job_id] = {
        "state": "running",
        "progress": 5,
        "stage": "Đang kết nối & xác thực...",
        "result": None,
        "error": None,
        "created_at": time.time(),
        "owner_uid": current_user["id"],
    }
    asyncio.create_task(_run_saved_test_job(job_id, dest_id, storage_type, cfg))
    return {"status": "ok", "job_id": job_id}


@router.get("/destinations/test-job/{job_id}")
async def get_destination_test_job(job_id: str, current_user: dict = Depends(get_current_user)):
    """Lấy trạng thái và tiến trình % của tác vụ kiểm tra Destination."""
    job = _DEST_TEST_JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Không tìm thấy tiến trình kiểm tra hoặc đã hết hạn!")
    if current_user.get("role") != "admin" and job.get("owner_uid") != current_user.get("id"):
        raise HTTPException(status_code=403, detail="Bạn không có quyền xem tiến trình này!")
    return {
        "status": "ok",
        "state": job.get("state"),
        "progress": int(job.get("progress") or 0),
        "stage": job.get("stage") or "",
        "result": job.get("result"),
        "error": job.get("error"),
    }


@router.post("/destinations")
async def add_destination(req: DestinationCreateReq, current_user: dict = Depends(get_current_user)):
    """Thêm điểm lưu trữ Backup mới (Local / Google Drive / S3 / R2 / FTP / SFTP...)."""
    is_admin, owner_id, owner_dom_id = _get_owner_scope(current_user)
    name = (req.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Vui lòng nhập tên nhận diện cho điểm lưu trữ!")
    stype = (req.storage_type or "gdrive").lower().strip()
    if not is_admin and stype == "local":
        raise HTTPException(status_code=403, detail="Người dùng chỉ được tạo Destination lưu trữ từ xa (Google Drive, S3/R2, FTP/SFTP, OneDrive, Dropbox, WebDAV)!")
    if not is_admin:
        req.keep_local = False
    cfg = _build_dest_config(req)

    status = "active"
    tested_at = None
    try:
        provider = get_provider(stype, cfg)
        loop = asyncio.get_event_loop()
        test_res = await loop.run_in_executor(None, provider.test_connection)
        cfg["account_email"] = test_res.get("account_email", "")
        cfg["quota_used_gb"] = test_res.get("quota_used_gb", 0)
        cfg["quota_limit_gb"] = test_res.get("quota_limit_gb", 0)
        cfg["quota_free_gb"] = test_res.get("quota_free_gb", 0)
        if not cfg.get("folder_id") and test_res.get("folder_id"):
            cfg["folder_id"] = test_res["folder_id"]
        tested_at = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cfg["quota_updated_at"] = tested_at
    except BackupProviderError as e:
        raise HTTPException(status_code=400, detail=f"Không thể kết nối {stype.upper()}: {e}")

    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        await db.execute(
            """
            INSERT INTO backup_destinations (name, storage_type, config_json, status, last_tested_at, user_id, domain_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (name, stype, json.dumps(cfg, ensure_ascii=False), status, tested_at, owner_id, owner_dom_id),
        )
        await db.commit()
        return {"status": "ok", "message": f"Đã kết nối & lưu Destination '{name}' ({stype.upper()}) thành công!"}
    finally:
        await db.close()


@router.post("/destinations/{dest_id}/test")
async def test_saved_destination(dest_id: int, current_user: dict = Depends(get_current_user)):
    """Kiểm tra lại kết nối cho 1 Destination đã lưu."""
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        c = await db.execute("SELECT id, name, storage_type, config_json, COALESCE(user_id, 0) as user_id, COALESCE(domain_id, 0) as domain_id FROM backup_destinations WHERE id = ?", (dest_id,))
        row = await c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy Destination!")
        if not _is_owned_by_scope(row["user_id"], row["domain_id"], current_user):
            raise HTTPException(status_code=403, detail="Bạn không có quyền kiểm tra điểm lưu trữ này!")
        cfg = json.loads(row["config_json"] or "{}")
        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            provider = get_provider(row["storage_type"], cfg)
            loop = asyncio.get_event_loop()
            res = await loop.run_in_executor(None, provider.test_connection)
            latency_ms = await loop.run_in_executor(None, provider.measure_latency_ms)
            sample_b = 100 * 1024 * 1024
            up_m, dl_m = 0.0, 0.0
            bench_ok = False
            bench_warn = ""
            bench_rl = False
            bench_shared = bool(res.get("using_shared_client_id"))
            try:
                bench = await loop.run_in_executor(None, lambda p=provider, sb=sample_b: p.benchmark_speed(sb))
                up_m = float(bench.get("upload_mbps") or 0)
                dl_m = float(bench.get("download_mbps") or 0)
                if bench.get("latency_ms"):
                    latency_ms = float(bench["latency_ms"])
                bench_rl = bool(bench.get("rate_limited"))
                bench_shared = bool(bench.get("using_shared_client_id", bench_shared))
                bench_warn = bench.get("warning") or ""
                bench_ok = True
            except Exception:
                pass
            cfg["account_email"] = res.get("account_email", cfg.get("account_email", ""))
            cfg["quota_used_gb"] = res.get("quota_used_gb", cfg.get("quota_used_gb", 0))
            cfg["quota_limit_gb"] = res.get("quota_limit_gb", cfg.get("quota_limit_gb", 0))
            cfg["quota_free_gb"] = res.get("quota_free_gb", cfg.get("quota_free_gb", 0))
            cfg["quota_updated_at"] = now_str
            await db.execute(
                """
                UPDATE backup_destinations
                SET config_json = ?, status = 'active', last_tested_at = ?,
                    speed_upload_mbps = CASE WHEN ? > 0 THEN ? ELSE speed_upload_mbps END,
                    speed_download_mbps = CASE WHEN ? > 0 THEN ? ELSE speed_download_mbps END,
                    latency_ms = ?, speed_tested_at = ?
                WHERE id = ?
                """,
                (json.dumps(cfg, ensure_ascii=False), now_str, up_m, up_m, dl_m, dl_m, latency_ms, now_str, dest_id),
            )
            await db.commit()
            res["upload_mbps"] = up_m
            res["download_mbps"] = dl_m
            res["latency_ms"] = latency_ms
            res["rate_limited"] = bench_rl
            res["using_shared_client_id"] = bench_shared
            res["warning"] = bench_warn
            quota_suffix = ""
            if float(cfg.get("quota_limit_gb") or 0) > 0:
                quota_suffix = f" | Dung lượng: {cfg['quota_used_gb']}/{cfg['quota_limit_gb']} GB (Còn {cfg['quota_free_gb']} GB)"
            elif float(cfg.get("quota_used_gb") or 0) > 0:
                quota_suffix = f" | Đã dùng: {cfg['quota_used_gb']} GB"
            if bench_ok:
                warn_suffix = ""
                if bench_warn:
                    warn_prefix = "⚠️ " if bench_rl else "💡 "
                    warn_suffix = f" | {warn_prefix}{bench_warn}"
                res["message"] = f"{res.get('message', 'Kết nối thành công!')}{quota_suffix} | Tốc độ (100MB): ↑ {up_m} MB/s · ↓ {dl_m} MB/s · Ping {latency_ms} ms{warn_suffix}"
            else:
                res["message"] = f"{res.get('message', 'Kết nối thành công!')}{quota_suffix} | Ping {latency_ms} ms (chưa đo được băng thông 100MB)"
            return res
        except Exception as e:
            await db.execute(
                "UPDATE backup_destinations SET status = 'error', last_tested_at = ? WHERE id = ?",
                (now_str, dest_id),
            )
            await db.commit()
            raise HTTPException(status_code=400, detail=str(e))
    finally:
        await db.close()


@router.delete("/destinations/{dest_id}")
async def delete_destination(dest_id: int, current_user: dict = Depends(get_current_user)):
    """Xóa điểm lưu trữ Cloud."""
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        c = await db.execute("SELECT COALESCE(user_id, 0) as user_id, COALESCE(domain_id, 0) as domain_id, COALESCE(is_default, 0) as is_default FROM backup_destinations WHERE id = ?", (dest_id,))
        row = await c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy Destination!")
        if int(row["is_default"] or 0) == 1:
            raise HTTPException(status_code=400, detail="Không thể xóa Destination mặc định Local Server Storage! Bạn chỉ có thể sửa đường dẫn thư mục.")
        if not _is_owned_by_scope(row["user_id"], row["domain_id"], current_user):
            raise HTTPException(status_code=403, detail="Bạn không có quyền xóa điểm lưu trữ này!")
        await db.execute("DELETE FROM backup_destinations WHERE id = ?", (dest_id,))
        await db.commit()
        return {"status": "ok", "message": "Đã xóa điểm lưu trữ thành công!"}
    finally:
        await db.close()


@router.put("/destinations/{dest_id}")
async def update_destination(dest_id: int, req: DestinationCreateReq, current_user: dict = Depends(get_current_user)):
    """Cập nhật cấu hình Destination hiện có (giữ nguyên mật khẩu/secret cũ nếu bỏ trống)."""
    db = await get_db_connection()
    await ensure_backup_schema(db)
    is_admin, _, owner_dom_id = _get_owner_scope(current_user)
    try:
        c = await db.execute("SELECT id, COALESCE(user_id, 0) as user_id, COALESCE(domain_id, 0) as domain_id, config_json, COALESCE(is_default, 0) as is_default FROM backup_destinations WHERE id = ?", (dest_id,))
        row = await c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy Destination!")
        if not _is_owned_by_scope(row["user_id"], row["domain_id"], current_user):
            raise HTTPException(status_code=403, detail="Bạn không có quyền sửa Destination này!")
        is_def = (int(row["is_default"] or 0) == 1)
        if is_def:
            req.storage_type = "local"
        if not is_admin:
            if is_def and owner_dom_id > 0:
                req.local_path = _resolve_web_user_local_backup_path(current_user)
            elif (req.storage_type or "").lower().strip() == "local":
                raise HTTPException(status_code=403, detail="Người dùng không được phép cấu hình Destination Local!")
            req.keep_local = False
        existing_cfg = {}
        try:
            existing_cfg = json.loads(row["config_json"] or "{}")
        except Exception:
            pass
        cfg = _build_dest_config(req, existing_cfg=existing_cfg)
        provider = get_provider(req.storage_type, cfg)
        loop = asyncio.get_event_loop()
        test_res = await loop.run_in_executor(None, provider.test_connection)
        cfg["account_email"] = test_res.get("account_email", cfg.get("account_email", ""))
        cfg["quota_used_gb"] = test_res.get("quota_used_gb", cfg.get("quota_used_gb", 0))
        cfg["quota_limit_gb"] = test_res.get("quota_limit_gb", cfg.get("quota_limit_gb", 0))
        cfg["quota_free_gb"] = test_res.get("quota_free_gb", cfg.get("quota_free_gb", 0))
        cfg["quota_updated_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        await db.execute(
            "UPDATE backup_destinations SET name = ?, storage_type = ?, config_json = ?, status = 'active', last_tested_at = datetime('now', 'localtime') WHERE id = ?",
            (req.name.strip(), req.storage_type.lower().strip(), json.dumps(cfg, ensure_ascii=False), dest_id),
        )
        await db.commit()
        return {"status": "ok", "message": f"Đã cập nhật '{req.name}' thành công!"}
    except BackupProviderError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        await db.close()


@router.post("/destinations/{dest_id}/quota")
async def refresh_destination_quota(dest_id: int, current_user: dict = Depends(get_current_user)):
    """Đo nhanh dung lượng đã dùng / còn trống / tổng của 1 Destination (không chạy speedtest 100MB)."""
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        c = await db.execute(
            "SELECT id, name, storage_type, config_json, COALESCE(user_id, 0) as user_id, COALESCE(domain_id, 0) as domain_id FROM backup_destinations WHERE id = ?",
            (dest_id,),
        )
        row = await c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy Destination!")
        if not _is_owned_by_scope(row["user_id"], row["domain_id"], current_user):
            raise HTTPException(status_code=403, detail="Bạn không có quyền kiểm tra Destination này!")
        cfg = json.loads(row["config_json"] or "{}")
        provider = get_provider(row["storage_type"], cfg)
        loop = asyncio.get_event_loop()
        q = await loop.run_in_executor(None, provider.get_storage_quota)
        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if q.get("quota_supported"):
            cfg["quota_used_gb"] = q.get("quota_used_gb", 0.0)
            cfg["quota_limit_gb"] = q.get("quota_limit_gb", 0.0)
            cfg["quota_free_gb"] = q.get("quota_free_gb", 0.0)
            cfg["quota_updated_at"] = now_str
        if q.get("account_email"):
            cfg["account_email"] = q["account_email"]
        await db.execute(
            "UPDATE backup_destinations SET config_json = ? WHERE id = ?",
            (json.dumps(cfg, ensure_ascii=False), dest_id),
        )
        await db.commit()
        return {
            "status": "ok",
            "quota_used_gb": float(cfg.get("quota_used_gb") or 0),
            "quota_limit_gb": float(cfg.get("quota_limit_gb") or 0),
            "quota_free_gb": float(cfg.get("quota_free_gb") or 0),
            "quota_updated_at": now_str,
            "quota_supported": bool(q.get("quota_supported")),
        }
    except BackupProviderError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        await db.close()


@router.post("/destinations/{dest_id}/reindex")
async def reindex_backup_destination(dest_id: int, current_user: dict = Depends(get_current_user)):
    """Đưa tác vụ Quét / Reindex bản backup trên Destination vào Queue."""
    db = await get_db_connection()
    await ensure_backup_schema(db)
    is_admin, _, owner_dom_id = _get_owner_scope(current_user)
    try:
        c = await db.execute("SELECT id, name, COALESCE(user_id, 0) as user_id, COALESCE(domain_id, 0) as domain_id FROM backup_destinations WHERE id = ?", (dest_id,))
        row = await c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy Destination!")
        if not _is_owned_by_scope(row["user_id"], row["domain_id"], current_user):
            raise HTTPException(status_code=403, detail="Bạn không có quyền Reindex Destination này!")
        dest_name = row["name"]
    finally:
        await db.close()

    q_res = await enqueue_reindex(
        dest_id=dest_id,
        dest_name=dest_name,
        created_by_user_id=current_user["id"],
        created_by_role="admin" if is_admin else "user",
        created_by_domain_id=owner_dom_id,
    )
    return {
        "status": "ok",
        "run_id": q_res["run_id"],
        "message": f"Đã đưa tác vụ Quét / Reindex '{dest_name}' vào Queue #{q_res['run_id']}!",
    }


@router.post("/destinations/export")
async def export_destinations(req: DestinationExportReq, current_user: dict = Depends(get_current_user)):
    """Xuất cấu hình 1 hoặc nhiều Destination ra JSON (có tùy chọn mã hóa mật khẩu)."""
    db = await get_db_connection()
    await ensure_backup_schema(db)
    is_admin, uid, dom_id = _get_owner_scope(current_user)
    try:
        if is_admin:
            c = await db.execute(
                "SELECT id, name, storage_type, config_json FROM backup_destinations WHERE (COALESCE(user_id, 0) = 0 OR user_id = ?) AND COALESCE(domain_id, 0) = 0",
                (int(current_user.get("id") or 0),),
            )
        else:
            c = await db.execute(
                "SELECT id, name, storage_type, config_json FROM backup_destinations WHERE user_id = ? AND COALESCE(domain_id, 0) = ?",
                (uid, dom_id),
            )
        rows = await c.fetchall()
        wanted = set(int(x) for x in req.destination_ids) if req.destination_ids else None
        items = []
        for r in rows:
            if wanted is not None and r["id"] not in wanted:
                continue
            cfg = {}
            try:
                cfg = json.loads(r["config_json"] or "{}")
            except Exception:
                pass
            items.append({
                "name": r["name"],
                "storage_type": r["storage_type"],
                "config": cfg,
            })
        if not items:
            raise HTTPException(status_code=400, detail="Không có Destination nào để xuất!")
        bundle = encrypt_destinations_json({"destinations": items}, passphrase=(req.passphrase or "").strip())
        return {"status": "ok", "bundle": bundle, "count": len(items)}
    except BackupProviderError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        await db.close()


@router.post("/destinations/import")
async def import_destinations(req: DestinationImportReq, current_user: dict = Depends(get_current_user)):
    """Nhập cấu hình 1 hoặc nhiều Destination từ file JSON (hỗ trợ cả file mã hóa)."""
    try:
        decoded = decrypt_destinations_json(req.data, passphrase=(req.passphrase or "").strip())
    except BackupProviderError as e:
        raise HTTPException(status_code=400, detail=str(e))

    items = decoded.get("destinations")
    if not isinstance(items, list) or not items:
        raise HTTPException(status_code=400, detail="File JSON không chứa danh sách destinations hợp lệ!")

    db = await get_db_connection()
    await ensure_backup_schema(db)
    is_admin, owner_uid, owner_dom_id = _get_owner_scope(current_user)
    imported = 0
    updated = 0
    skipped = 0
    try:
        for item in items:
            if not isinstance(item, dict):
                skipped += 1
                continue
            dname = str(item.get("name") or "").strip()
            stype = str(item.get("storage_type") or "").strip().lower()
            cfg = item.get("config") or {}
            if not dname or not stype or not isinstance(cfg, dict):
                skipped += 1
                continue
            if not is_admin and stype == "local":
                skipped += 1
                continue
            if not is_admin:
                cfg["keep_local"] = False
            c_ex = await db.execute(
                "SELECT id FROM backup_destinations WHERE name = ? AND COALESCE(user_id, 0) = ? AND COALESCE(domain_id, 0) = ?",
                (dname, owner_uid, owner_dom_id),
            )
            ex_row = await c_ex.fetchone()
            cfg_str = json.dumps(cfg, ensure_ascii=False)
            if ex_row:
                if req.overwrite_existing:
                    await db.execute(
                        "UPDATE backup_destinations SET storage_type = ?, config_json = ?, status = 'active' WHERE id = ?",
                        (stype, cfg_str, ex_row["id"]),
                    )
                    updated += 1
                else:
                    skipped += 1
            else:
                await db.execute(
                    "INSERT INTO backup_destinations (name, storage_type, config_json, status, user_id, domain_id) VALUES (?, ?, ?, 'active', ?, ?)",
                    (dname, stype, cfg_str, owner_uid, owner_dom_id),
                )
                imported += 1
        await db.commit()
        return {
            "status": "ok",
            "imported": imported,
            "updated": updated,
            "skipped": skipped,
            "message": f"Nhập hoàn tất: thêm mới {imported}, cập nhật {updated}, bỏ qua {skipped}.",
        }
    finally:
        await db.close()


# ==============================================================================
# SCHEDULES API (AUTO BACKUP: FULL / INCREMENTAL + MAX INC VERSIONS + RETENTION)
# ==============================================================================

@router.get("/schedules")
async def list_schedules(current_user: dict = Depends(get_current_user)):
    """Lấy danh sách Backup Jobs (Admin xem tất cả; Hosting User / Web User xem job của chính mình)."""
    is_admin, uid, dom_id = _get_owner_scope(current_user)
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        c_dest = await db.execute("SELECT id, name, storage_type FROM backup_destinations")
        dest_map = {r["id"]: f"{r['name']} ({r['storage_type'].upper()})" for r in await c_dest.fetchall()}
        dest_map[0] = "Local Server"

        if is_admin:
            c = await db.execute("""
                SELECT s.*, d.domain_name, u.username as owner_username, sd.domain_name as scope_domain_name
                FROM backup_schedules s
                LEFT JOIN domains d ON s.target_type = 'website' AND s.target_id = d.id
                LEFT JOIN users u ON s.user_id = u.id
                LEFT JOIN domains sd ON s.domain_id = sd.id
                ORDER BY s.id DESC
            """)
        else:
            c = await db.execute("""
                SELECT s.*, d.domain_name, u.username as owner_username, sd.domain_name as scope_domain_name
                FROM backup_schedules s
                LEFT JOIN domains d ON s.target_type = 'website' AND s.target_id = d.id
                LEFT JOIN users u ON s.user_id = u.id
                LEFT JOIN domains sd ON s.domain_id = sd.id
                WHERE COALESCE(s.user_id, 0) = ? AND COALESCE(s.domain_id, 0) = ?
                ORDER BY s.id DESC
            """, (uid, dom_id))
        rows = await c.fetchall()
        schedules = []
        for r in rows:
            rd = dict(r)
            try:
                dids = [int(x) for x in json.loads(rd.get("destination_ids_json") or "[]")]
            except Exception:
                dids = []
            if not dids:
                dids = [int(rd.get("destination_id") or 0)]
            try:
                tids = [int(x) for x in json.loads(rd.get("target_ids_json") or "[]")]
            except Exception:
                tids = []
            try:
                eids = [int(x) for x in json.loads(rd.get("exclude_ids_json") or "[]")]
            except Exception:
                eids = []
            try:
                comps = json.loads(rd.get("components_json") or '["all"]')
            except Exception:
                comps = ["all"]
            try:
                sdays = [int(x) for x in json.loads(rd.get("schedule_days_json") or "[]")]
            except Exception:
                sdays = []
            try:
                excl_tbls = sanitize_excluded_tables(json.loads(rd.get("excluded_tables_json") or "{}"))
            except Exception:
                excl_tbls = {}
            excl_tbls_count = sum(len(v) for v in excl_tbls.values())

            ttype = rd.get("target_type") or "all"
            if ttype == "website" and rd.get("domain_name"):
                tlabel = rd["domain_name"]
            elif ttype == "hosting_user":
                tlabel = f"Hosting Users ({len(tids)})"
            elif ttype == "selected_domains":
                tlabel = f"Websites đã chọn ({len(tids)})"
            elif ttype == "exclude_domains":
                tlabel = f"Tất cả trừ {len(eids)} website"
            else:
                tlabel = "Tất cả Websites" if is_admin else "Tất cả Websites của tôi"

            s_uid = int(rd.get("user_id") or 0)
            s_dom = int(rd.get("domain_id") or 0)
            if s_uid == 0 and s_dom == 0:
                owner_label = "Hệ thống"
            elif s_dom > 0 and rd.get("scope_domain_name"):
                owner_label = rd["scope_domain_name"]
            else:
                owner_label = rd.get("owner_username") or f"User #{s_uid}"

            schedules.append({
                "id": rd["id"],
                "name": rd["name"],
                "target_type": ttype,
                "target_id": int(rd.get("target_id") or 0),
                "target_ids": tids,
                "exclude_ids": eids,
                "target_label": tlabel,
                "destination_id": dids[0] if dids else 0,
                "destination_ids": dids,
                "destination_names": [dest_map.get(did, f"Dest #{did}") for did in dids],
                "destination_name": ", ".join([dest_map.get(did, f"Dest #{did}") for did in dids]),
                "components": comps,
                "excluded_tables": excl_tbls,
                "excluded_tables_count": excl_tbls_count,
                "backup_mode": rd.get("backup_mode") or "full",
                "max_incremental_versions": int(rd.get("max_incremental_versions") or 6),
                "frequency": rd.get("frequency") or "daily",
                "time_hour": int(rd.get("time_hour") or 2),
                "time_min": int(rd.get("time_min") or 0),
                "schedule_days": sdays,
                "retention_type": rd.get("retention_type") or "count",
                "retention_count": int(rd.get("retention_count") or 7),
                "keep_local_copy": bool(rd.get("keep_local_copy")),
                "enabled": bool(rd.get("enabled")),
                "last_run": rd.get("last_run") or "Chưa chạy",
                "created_at": rd.get("created_at"),
                "owner_label": owner_label,
                "is_own": _is_owned_by_scope(s_uid, s_dom, current_user),
            })
        return {"status": "ok", "schedules": schedules, "data": schedules}
    finally:
        await db.close()


async def _validate_schedule_scope_and_dests(db, req: ScheduleCreateReq, current_user: dict):
    """Validate destination ownership & target domain scope for a schedule create/update."""
    is_admin, owner_uid, owner_dom_id = _get_owner_scope(current_user)
    dids = [int(x) for x in (req.destination_ids or []) if x is not None]
    if is_admin:
        if not dids:
            dids = [int(req.destination_id or 0)]
    else:
        dids = [did for did in dids if did > 0]
        if not dids and int(req.destination_id or 0) > 0:
            dids = [int(req.destination_id)]
        if not dids:
            raise HTTPException(status_code=400, detail="Vui lòng tạo và chọn ít nhất 1 Destination riêng của bạn!")
        for did in dids:
            c_d = await db.execute(
                "SELECT storage_type, COALESCE(user_id, 0) as user_id, COALESCE(domain_id, 0) as domain_id, COALESCE(is_default, 0) as is_default FROM backup_destinations WHERE id = ?",
                (did,),
            )
            d_row = await c_d.fetchone()
            if not d_row or not _is_owned_by_scope(d_row["user_id"], d_row["domain_id"], current_user):
                raise HTTPException(status_code=403, detail="Bạn chỉ được chọn Destination thuộc sở hữu của mình!")
            if (d_row["storage_type"] or "").lower() == "local":
                if not (owner_dom_id > 0 and int(d_row["is_default"] or 0) == 1):
                    raise HTTPException(status_code=403, detail="Tài khoản Hosting User không được phép đặt lịch sao lưu vào Local Server Storage!")

    ttype = req.target_type if req.target_type in ("all", "website", "hosting_user", "selected_domains", "exclude_domains") else "all"
    target_id = int(req.target_id or 0)
    target_ids = [int(x) for x in (req.target_ids or [])]
    exclude_ids = [int(x) for x in (req.exclude_ids or [])]

    if not is_admin:
        if owner_dom_id > 0:
            ttype = "website"
            target_id = owner_dom_id
            target_ids = []
            exclude_ids = []
        else:
            if ttype == "hosting_user":
                ttype = "all"
            c_owned = await db.execute("SELECT id FROM domains WHERE user_id = ? AND is_system = 0", (owner_uid,))
            owned_ids = {int(r["id"]) for r in await c_owned.fetchall()}
            if ttype == "website":
                if target_id not in owned_ids:
                    raise HTTPException(status_code=403, detail="Bạn không có quyền sao lưu website này!")
            elif ttype == "selected_domains":
                target_ids = [tid for tid in target_ids if tid in owned_ids]
                if not target_ids:
                    raise HTTPException(status_code=400, detail="Vui lòng chọn ít nhất 1 website thuộc tài khoản của bạn!")
            elif ttype == "exclude_domains":
                exclude_ids = [eid for eid in exclude_ids if eid in owned_ids]

    keep_local = (1 if req.keep_local_copy else 0) if is_admin else 0
    return is_admin, owner_uid, owner_dom_id, dids, ttype, target_id, target_ids, exclude_ids, keep_local


@router.post("/schedules")
async def add_schedule(req: ScheduleCreateReq, current_user: dict = Depends(get_current_user)):
    """Tạo Backup Job mới (hỗ trợ Admin, Hosting User & Web App User với cô lập đa người dùng)."""
    name = (req.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Vui lòng nhập tên Backup Job!")
    bmode = (req.backup_mode or "full").lower().strip()
    if bmode not in ("full", "incremental"):
        bmode = "full"
    max_inc = max(1, min(100, int(req.max_incremental_versions or 6)))
    freq = req.frequency if req.frequency in ("hourly", "daily", "weekly", "monthly", "once_now") else "daily"
    is_once_now = (freq == "once_now")

    db = await get_db_connection()
    await ensure_backup_schema(db)
    excl_tbls_json = json.dumps(sanitize_excluded_tables(req.excluded_tables))
    try:
        is_admin, owner_uid, owner_dom_id, dids, ttype, target_id, target_ids, exclude_ids, keep_local = await _validate_schedule_scope_and_dests(db, req, current_user)
        cur = await db.execute(
            """
            INSERT INTO backup_schedules
                (name, target_type, target_id, destination_id, backup_mode, max_incremental_versions,
                 frequency, time_hour, time_min, retention_count, enabled,
                 destination_ids_json, target_ids_json, exclude_ids_json, components_json,
                 schedule_days_json, retention_type, keep_local_copy, user_id, domain_id, excluded_tables_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                name, ttype, target_id, dids[0], bmode, max_inc,
                freq, max(0, min(23, int(req.time_hour or 2))), max(0, min(59, int(req.time_min or 0))),
                max(1, min(365, int(req.retention_count or 7))),
                0 if is_once_now else (1 if req.enabled else 0),
                json.dumps(dids),
                json.dumps(target_ids),
                json.dumps(exclude_ids),
                json.dumps(req.components or ["all"]),
                json.dumps([int(x) for x in (req.schedule_days or [])]),
                req.retention_type if req.retention_type in ("count", "days") else "count",
                keep_local,
                owner_uid,
                owner_dom_id,
                excl_tbls_json,
            ),
        )
        sched_id = cur.lastrowid
        await db.commit()
    finally:
        await db.close()

    if is_once_now:
        q_res = await enqueue_job_run(
            sched_id,
            triggered_by_user_id=current_user["id"],
            triggered_by_role="admin" if is_admin else "user",
            triggered_by_domain_id=owner_dom_id,
        )
        return {
            "status": "ok",
            "run_id": q_res.get("run_id"),
            "message": f"Đã đưa Backup Job '{name}' vào chạy trong Queue #{q_res.get('run_id')}!",
        }

    return {"status": "ok", "message": f"Đã thiết lập Backup Job '{name}' thành công!"}


@router.put("/schedules/{schedule_id}")
async def update_schedule(schedule_id: int, req: ScheduleCreateReq, current_user: dict = Depends(get_current_user)):
    """Cập nhật Backup Job hiện có."""
    name = (req.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Vui lòng nhập tên Backup Job!")
    bmode = (req.backup_mode or "full").lower().strip()
    if bmode not in ("full", "incremental"):
        bmode = "full"
    freq = req.frequency if req.frequency in ("hourly", "daily", "weekly", "monthly") else "daily"

    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        c_ex = await db.execute("SELECT COALESCE(user_id, 0) as user_id, COALESCE(domain_id, 0) as domain_id FROM backup_schedules WHERE id = ?", (schedule_id,))
        ex_row = await c_ex.fetchone()
        if not ex_row:
            raise HTTPException(status_code=404, detail="Không tìm thấy Backup Job!")
        if not _is_owned_by_scope(ex_row["user_id"], ex_row["domain_id"], current_user):
            raise HTTPException(status_code=403, detail="Bạn không có quyền sửa Backup Job này!")

        _, _, _, dids, ttype, target_id, target_ids, exclude_ids, keep_local = await _validate_schedule_scope_and_dests(db, req, current_user)
        excl_tbls_json = json.dumps(sanitize_excluded_tables(req.excluded_tables))
        await db.execute(
            """
            UPDATE backup_schedules
            SET name = ?, target_type = ?, target_id = ?, destination_id = ?, backup_mode = ?,
                max_incremental_versions = ?, frequency = ?, time_hour = ?, time_min = ?,
                retention_count = ?, enabled = ?, destination_ids_json = ?, target_ids_json = ?,
                exclude_ids_json = ?, components_json = ?, schedule_days_json = ?,
                retention_type = ?, keep_local_copy = ?, excluded_tables_json = ?
            WHERE id = ?
            """,
            (
                name, ttype, target_id, dids[0], bmode,
                max(1, min(100, int(req.max_incremental_versions or 6))),
                freq, max(0, min(23, int(req.time_hour or 2))), max(0, min(59, int(req.time_min or 0))),
                max(1, min(365, int(req.retention_count or 7))), 1 if req.enabled else 0,
                json.dumps(dids),
                json.dumps(target_ids),
                json.dumps(exclude_ids),
                json.dumps(req.components or ["all"]),
                json.dumps([int(x) for x in (req.schedule_days or [])]),
                req.retention_type if req.retention_type in ("count", "days") else "count",
                keep_local,
                excl_tbls_json,
                schedule_id,
            ),
        )
        await db.commit()
        return {"status": "ok", "message": f"Đã cập nhật Backup Job '{name}'!"}
    finally:
        await db.close()


@router.post("/schedules/{schedule_id}/toggle")
async def toggle_schedule(schedule_id: int, current_user: dict = Depends(get_current_user)):
    """Bật/tắt 1 Backup Job."""
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        c = await db.execute("SELECT enabled, COALESCE(user_id, 0) as user_id, COALESCE(domain_id, 0) as domain_id FROM backup_schedules WHERE id = ?", (schedule_id,))
        row = await c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy Backup Job!")
        if not _is_owned_by_scope(row["user_id"], row["domain_id"], current_user):
            raise HTTPException(status_code=403, detail="Bạn không có quyền sửa Backup Job này!")
        new_val = 0 if row["enabled"] else 1
        await db.execute("UPDATE backup_schedules SET enabled = ? WHERE id = ?", (new_val, schedule_id))
        await db.commit()
        return {"status": "ok", "enabled": bool(new_val), "message": "Đã cập nhật trạng thái Backup Job!"}
    finally:
        await db.close()


@router.post("/schedules/{schedule_id}/run")
async def run_schedule_now(schedule_id: int, current_user: dict = Depends(get_current_user)):
    """Đưa Backup Job vào Queue chạy ngay lập tức."""
    is_admin, _, owner_dom_id = _get_owner_scope(current_user)
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        c = await db.execute("SELECT COALESCE(user_id, 0) as user_id, COALESCE(domain_id, 0) as domain_id FROM backup_schedules WHERE id = ?", (schedule_id,))
        row = await c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy Backup Job!")
        if not _is_owned_by_scope(row["user_id"], row["domain_id"], current_user):
            raise HTTPException(status_code=403, detail="Bạn không có quyền chạy Backup Job này!")
    finally:
        await db.close()
    res = await enqueue_job_run(
        schedule_id,
        triggered_by_user_id=current_user["id"],
        triggered_by_role="admin" if is_admin else "user",
        triggered_by_domain_id=owner_dom_id,
    )
    if res.get("status") == "error":
        raise HTTPException(status_code=400, detail=res.get("message"))
    return {
        "status": "ok",
        "run_id": res["run_id"],
        "message": f"Đã đưa Backup Job vào Queue #{res['run_id']} ({res['total_items']} websites). Xem tiến độ tại tab Queue!",
    }


@router.delete("/schedules/{schedule_id}")
async def delete_schedule(schedule_id: int, current_user: dict = Depends(get_current_user)):
    """Xóa Backup Job."""
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        c = await db.execute("SELECT COALESCE(user_id, 0) as user_id, COALESCE(domain_id, 0) as domain_id FROM backup_schedules WHERE id = ?", (schedule_id,))
        row = await c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy Backup Job!")
        if not _is_owned_by_scope(row["user_id"], row["domain_id"], current_user):
            raise HTTPException(status_code=403, detail="Bạn không có quyền xóa Backup Job này!")
        await db.execute("DELETE FROM backup_schedules WHERE id = ?", (schedule_id,))
        await db.commit()
        return {"status": "ok", "message": "Đã xóa Backup Job thành công!"}
    finally:
        await db.close()


# ==============================================================================
# QUEUE API (2-LEVEL RUNS + RETRY FAILED ITEMS + CANCEL)
# ==============================================================================

@router.get("/queue")
async def list_queue_runs(
    status: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    current_user: dict = Depends(get_current_user),
):
    """Lấy danh sách Queue Runs (2 cấp: Run cha + danh sách Accounts con)."""
    db = await get_db_connection()
    await ensure_backup_schema(db)
    is_admin, uid, dom_id = _get_owner_scope(current_user)
    try:
        wh = []
        params: List[Any] = []
        if not is_admin:
            wh.append("created_by_user_id = ? AND COALESCE(created_by_domain_id, 0) = ?")
            params.extend([uid, dom_id])
        if status and status != "all":
            wh.append("status = ?")
            params.append(status)
        wsql = (" WHERE " + " AND ".join(wh)) if wh else ""
        params.append(limit)
        c = await db.execute(f"SELECT * FROM backup_queue_runs {wsql} ORDER BY id DESC LIMIT ?", params)
        runs = [dict(r) for r in await c.fetchall()]

        if runs:
            rids = [r["id"] for r in runs]
            ph = ",".join(["?"] * len(rids))
            c_it = await db.execute(
                f"SELECT * FROM backup_queue_items WHERE run_id IN ({ph}) ORDER BY id ASC",
                rids,
            )
            items_by_run: Dict[int, List[Dict[str, Any]]] = {}
            for it in await c_it.fetchall():
                it_d = dict(it)
                items_by_run.setdefault(it_d["run_id"], []).append(it_d)
            for r in runs:
                r["items"] = items_by_run.get(r["id"], [])
                r["has_retryable"] = any(
                    it["status"] in ("failed", "interrupted", "cancelled", "pending")
                    for it in r["items"]
                ) or (r["status"] in ("partial", "failed", "interrupted", "cancelled") and r["failed_items"] > 0)
        return {"status": "ok", "runs": runs, "data": runs}
    finally:
        await db.close()


@router.post("/queue/{run_id}/retry-failed")
async def retry_queue_run_failed(run_id: int, current_user: dict = Depends(get_current_user)):
    """Chạy lại chỉ các account bị lỗi / gián đoạn / chưa chạy trong Queue Run."""
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        c = await db.execute("SELECT created_by_user_id, COALESCE(created_by_domain_id, 0) as created_by_domain_id FROM backup_queue_runs WHERE id = ?", (run_id,))
        row = await c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy tiến trình Queue!")
        if not _is_owned_by_scope(row["created_by_user_id"], row["created_by_domain_id"], current_user):
            raise HTTPException(status_code=403, detail="Bạn không có quyền thao tác với tiến trình này!")
    finally:
        await db.close()
    res = await retry_failed_run_items(run_id)
    if res.get("status") == "error":
        raise HTTPException(status_code=400, detail=res.get("message"))
    return res


@router.post("/queue/{run_id}/cancel")
async def cancel_queue_run_ep(run_id: int, current_user: dict = Depends(get_current_user)):
    db = await get_db_connection()
    try:
        c = await db.execute("SELECT created_by_user_id, COALESCE(created_by_domain_id, 0) as created_by_domain_id FROM backup_queue_runs WHERE id = ?", (run_id,))
        row = await c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy tiến trình Queue!")
        if not _is_owned_by_scope(row["created_by_user_id"], row["created_by_domain_id"], current_user):
            raise HTTPException(status_code=403, detail="Bạn không có quyền hủy tiến trình này!")
    finally:
        await db.close()
    return await cancel_queue_run(run_id)


@router.delete("/queue/{run_id}")
async def delete_queue_run_ep(run_id: int, current_user: dict = Depends(get_current_user)):
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Chỉ Quản trị viên mới có quyền xóa lịch sử Queue!")
    db = await get_db_connection()
    try:
        c = await db.execute("SELECT status, log_file FROM backup_queue_runs WHERE id = ?", (run_id,))
        row = await c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy Queue Run!")
        if row["status"] == "running":
            raise HTTPException(status_code=400, detail="Không thể xóa tiến trình đang chạy!")
        await db.execute("DELETE FROM backup_queue_runs WHERE id = ?", (run_id,))
        await db.commit()
        return {"status": "ok", "message": f"Đã xóa Queue Run #{run_id}!"}
    finally:
        await db.close()


# ==============================================================================
# LOGS API (XEM / LỌC / TẢI FILE LOG TỪNG LẦN CHẠY)
# ==============================================================================

@router.get("/logs")
async def list_backup_logs(current_user: dict = Depends(get_current_user)):
    """Lấy danh sách các file log của từng Queue Run."""
    db = await get_db_connection()
    await ensure_backup_schema(db)
    is_admin, uid, dom_id = _get_owner_scope(current_user)
    try:
        if is_admin:
            c = await db.execute(
                "SELECT id, run_type, title, status, summary_msg, log_file, started_at, finished_at, created_at FROM backup_queue_runs WHERE log_file != '' ORDER BY id DESC LIMIT 100"
            )
        else:
            c = await db.execute(
                "SELECT id, run_type, title, status, summary_msg, log_file, started_at, finished_at, created_at FROM backup_queue_runs WHERE created_by_user_id = ? AND COALESCE(created_by_domain_id, 0) = ? AND log_file != '' ORDER BY id DESC LIMIT 100",
                (uid, dom_id),
            )
        logs = []
        for r in await c.fetchall():
            lf = r["log_file"] or ""
            exists = bool(lf and os.path.exists(lf))
            size_b = os.path.getsize(lf) if exists else 0
            logs.append({
                "run_id": r["id"],
                "run_type": r["run_type"],
                "title": r["title"],
                "status": r["status"],
                "summary_msg": r["summary_msg"] or "",
                "filename": os.path.basename(lf) if lf else f"run_{r['id']}.log",
                "exists": exists,
                "size_bytes": size_b,
                "size_kb": round(size_b / 1024, 1),
                "created_at": r["created_at"],
                "finished_at": r["finished_at"] or "",
            })
        return {"status": "ok", "logs": logs, "data": logs}
    finally:
        await db.close()


@router.get("/logs/{run_id}")
async def read_backup_log(
    run_id: int,
    level: Optional[str] = Query("ALL"),
    search: Optional[str] = Query(""),
    tail: int = Query(500, ge=50, le=5000),
    current_user: dict = Depends(get_current_user),
):
    """Đọc nội dung file log của Queue Run với bộ lọc Level và từ khóa."""
    db = await get_db_connection()
    try:
        c = await db.execute("SELECT created_by_user_id, COALESCE(created_by_domain_id, 0) as created_by_domain_id, log_file, title, status FROM backup_queue_runs WHERE id = ?", (run_id,))
        row = await c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy Queue Run!")
        if not _is_owned_by_scope(row["created_by_user_id"], row["created_by_domain_id"], current_user):
            raise HTTPException(status_code=403, detail="Bạn không có quyền xem log này!")
        lf = row["log_file"] or ""
        title = row["title"]
        st = row["status"]
    finally:
        await db.close()

    if not lf or not os.path.exists(lf):
        return {"status": "ok", "run_id": run_id, "title": title, "run_status": st, "lines": [], "content": "(Chưa có nội dung log hoặc file log đã bị xóa)"}

    with open(lf, "r", encoding="utf-8", errors="ignore") as f:
        all_lines = f.read().splitlines()

    lvl = (level or "ALL").upper().strip()
    q_s = (search or "").strip().lower()
    filtered = []
    for ln in all_lines:
        if lvl != "ALL" and f"[{lvl}]" not in ln:
            continue
        if q_s and q_s not in ln.lower():
            continue
        filtered.append(ln)
    sliced = filtered[-tail:]
    return {
        "status": "ok",
        "run_id": run_id,
        "title": title,
        "run_status": st,
        "total_lines": len(all_lines),
        "lines": sliced,
        "content": "\n".join(sliced),
    }


@router.get("/logs/{run_id}/download")
async def download_backup_log(run_id: int, current_user: dict = Depends(get_current_user)):
    db = await get_db_connection()
    try:
        c = await db.execute("SELECT created_by_user_id, log_file FROM backup_queue_runs WHERE id = ?", (run_id,))
        row = await c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy log!")
        if current_user.get("role") != "admin" and int(row["created_by_user_id"] or 0) != int(current_user["id"]):
            raise HTTPException(status_code=403, detail="Bạn không có quyền tải log này!")
        lf = row["log_file"] or ""
    finally:
        await db.close()

    if not lf or not os.path.exists(lf):
        raise HTTPException(status_code=404, detail="File log không tồn tại trên đĩa!")
    return FileResponse(path=lf, filename=os.path.basename(lf), media_type="text/plain")


@router.delete("/logs/{run_id}")
async def delete_backup_log(run_id: int, current_user: dict = Depends(get_current_user)):
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Chỉ Quản trị viên mới có quyền xóa file log!")
    db = await get_db_connection()
    try:
        c = await db.execute("SELECT log_file FROM backup_queue_runs WHERE id = ?", (run_id,))
        row = await c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy log!")
        lf = row["log_file"] or ""
        if lf and os.path.exists(lf):
            os.remove(lf)
        await db.execute("UPDATE backup_queue_runs SET log_file = '' WHERE id = ?", (run_id,))
        await db.commit()
        return {"status": "ok", "message": f"Đã xóa file log của Queue #{run_id}!"}
    finally:
        await db.close()


# ==============================================================================
# SETTINGS API (CGROUPV2 RESOURCE LIMITS & ENGINE SETTINGS - ADMIN ONLY)
# ==============================================================================

@router.get("/settings")
async def get_backup_settings_ep(current_user: dict = Depends(get_current_user)):
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Chỉ Quản trị viên mới có quyền xem Backup Settings!")
    cfg = await get_backup_settings()
    tools = get_available_tools()
    return {"status": "ok", "settings": cfg, "available_tools": tools}


@router.put("/settings")
async def update_backup_settings_ep(payload: Dict[str, Any], current_user: dict = Depends(get_current_user)):
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Chỉ Quản trị viên mới có quyền cập nhật Backup Settings!")
    saved = await save_backup_settings(payload)
    return {"status": "ok", "settings": saved, "message": "Đã lưu cấu hình Backup & cgroupv2 thành công!"}
