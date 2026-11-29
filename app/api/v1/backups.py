"""
PressPanel: backups.py - API Quản Lý Sao Lưu & Khôi Phục (JetBackup-style)
- Phân quyền chuẩn: Admin (toàn bộ + Destinations + Schedules), Hosting User (domain của mình),
  Website User (domain của mình: xem danh sách, tạo backup, khôi phục toàn bộ / từng phần).
- Hỗ trợ Full & Incremental (Lũy tiến) với cấu hình số phiên bản lũy tiến tối đa.
- Hỗ trợ Granular Restore (Cấu hình gói, Cấu hình tên miền, Mã nguồn/Thư mục cụ thể, Database từng DB, Cronjobs).
- Hỗ trợ Destination: Local & Google Drive (OAuth2 / Service Account), mở rộng S3/FTP/SFTP sau.
"""

import os
import json
import uuid
import time
import logging
import asyncio
import datetime
import tempfile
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
)
from app.services.backup_providers import get_provider, BackupProviderError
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
                    "UPDATE tasks SET status = ?, completed_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (status, task_id),
                )
                await db_u.commit()
            finally:
                await db_u.close()

    asyncio.create_task(_runner())
    return task_id


class BackupCreateReq(BaseModel):
    domain_id: int
    destination_id: Optional[int] = 0
    backup_mode: Optional[str] = "full"  # 'full' | 'incremental'
    max_incremental_versions: Optional[int] = 6


class BackupRestoreReq(BaseModel):
    components: Optional[List[str]] = ["all"]  # ['all'] hoặc subset của ['package_config', 'domain_config', 'files', 'databases', 'db_users', 'certificates', 'crons']
    selected_databases: Optional[List[str]] = None
    selected_db_users: Optional[List[str]] = None
    selected_paths: Optional[List[str]] = None
    selected_crons: Optional[List[Dict[str, Any]]] = None
    clean_files: Optional[bool] = False


class BackupNoteReq(BaseModel):
    notes: Optional[str] = ""


class DestinationCreateReq(BaseModel):
    name: str
    storage_type: str = "gdrive"  # 'gdrive' (mở rộng 's3', 'ftp', 'sftp' sau)
    # Google Drive fields
    auth_mode: Optional[str] = "oauth2"  # 'oauth2' | 'service_account'
    client_id: Optional[str] = ""
    client_secret: Optional[str] = ""
    refresh_token: Optional[str] = ""
    service_account_json: Optional[str] = ""
    folder_id: Optional[str] = ""
    keep_local: Optional[bool] = True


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
    target_type: str = "all"  # 'all' | 'website'
    target_id: Optional[int] = 0
    destination_id: Optional[int] = 0
    backup_mode: Optional[str] = "incremental"  # 'full' | 'incremental'
    max_incremental_versions: Optional[int] = 6
    frequency: str = "daily"  # 'daily' | 'weekly' | 'monthly'
    time_hour: Optional[int] = 2
    time_min: Optional[int] = 0
    retention_count: Optional[int] = 7
    enabled: Optional[bool] = True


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
                   COALESCE(b.notes, '') as notes, COALESCE(b.is_locked, 0) as is_locked,
                   COALESCE(b.created_by_role, 'admin') as created_by_role,
                   b.status, b.destination_id, b.error_msg, b.created_at,
                   d.domain_name, u.username, bd.name as dest_name
            FROM backups b
            LEFT JOIN domains d ON b.domain_id = d.id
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
            file_name = os.path.basename(fp) if fp else (
                f"backup_{r['domain_name'] or 'site'}_{r['backup_type']}_{r['id']}.tar.gz"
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
                "destination_id": 0 if hide_dest else int(r["destination_id"] or 0),
                "destination_name": "System Backup" if hide_dest else (r["dest_name"] or ("Google Drive" if r["storage_type"] == "gdrive" else "Local Server")),
                "file_path": "" if hide_dest else fp,
                "file_name": file_name,
                "has_local": False if hide_dest else bool(fp and os.path.exists(fp)),
                "has_remote": False if hide_dest else bool(r["remote_file_id"]),
                "created_by_role": by_role,
                "can_delete": is_adm or (by_role != "admin"),
                "file_size_bytes": size_b,
                "file_size_mb": round(size_b / (1024 * 1024), 2),
                "manifest": manifest,
                "notes": r["notes"] or "",
                "is_locked": bool(r["is_locked"]),
                "status": r["status"] or "success",
                "error_msg": r["error_msg"] or "",
                "created_at": r["created_at"],
                "domain_name": r["domain_name"] or "Website",
                "username": r["username"] or "admin",
            })
        return backups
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
    return {"status": "ok", "backups": backups, "data": backups}


@router.get("/{backup_id}/manifest")
async def get_backup_manifest(backup_id: int, current_user: dict = Depends(get_current_user)):
    """Lấy chi tiết Manifest + chuỗi Incremental của 1 bản sao lưu để mở JetBackup Granular Restore Wizard."""
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        cur = await db.execute(
            """
            SELECT b.*, d.domain_name, d.user_id as domain_owner_id, bd.name as dest_name
            FROM backups b
            JOIN domains d ON b.domain_id = d.id
            LEFT JOIN backup_destinations bd ON b.destination_id = bd.id
            WHERE b.id = ?
            """,
            (backup_id,),
        )
        b = await cur.fetchone()
        if not b:
            raise HTTPException(status_code=404, detail="Không tìm thấy bản sao lưu!")
        _check_domain_access(current_user, b["domain_id"], b["domain_owner_id"])

        manifest = None
        if b["manifest_json"]:
            try:
                manifest = json.loads(b["manifest_json"])
            except Exception:
                manifest = None

        chain_steps = []
        if b["chain_id"]:
            c_ch = await db.execute(
                """
                SELECT id, backup_type, inc_index, file_size_bytes, storage_type, created_at
                FROM backups
                WHERE domain_id = ? AND chain_id = ? AND inc_index <= ? AND status = 'success'
                ORDER BY inc_index ASC
                """,
                (b["domain_id"], b["chain_id"], int(b["inc_index"] or 0)),
            )
            for sr in await c_ch.fetchall():
                chain_steps.append({
                    "id": sr["id"],
                    "backup_type": sr["backup_type"],
                    "inc_index": int(sr["inc_index"] or 0),
                    "file_size_mb": round((sr["file_size_bytes"] or 0) / (1024 * 1024), 2),
                    "storage_type": sr["storage_type"],
                    "created_at": sr["created_at"],
                })

        dest_label = b["dest_name"] or ("Google Drive" if b["storage_type"] == "gdrive" else "Local Server")
        if current_user.get("role") != "admin" and (b["created_by_role"] or "admin") == "admin":
            dest_label = "System Backup"

        return {
            "status": "ok",
            "backup": {
                "id": b["id"],
                "domain_id": b["domain_id"],
                "domain_name": b["domain_name"],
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
            SELECT b.*, d.domain_name, d.user_id as domain_owner_id
            FROM backups b
            JOIN domains d ON b.domain_id = d.id
            WHERE b.id = ?
            """,
            (backup_id,),
        )
        b = await cur.fetchone()
        if not b:
            raise HTTPException(status_code=404, detail="Không tìm thấy bản sao lưu!")
        _check_domain_access(current_user, b["domain_id"], b["domain_owner_id"])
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

        # Cache tạm files.tar.gz cho mục đích duyệt để tránh giải nén lại nhiều lần
        cache_dir = os.path.join(tempfile.gettempdir(), f"pp_browse_{backup_id}")
        os.makedirs(cache_dir, exist_ok=True)
        files_tar = os.path.join(cache_dir, "files.tar.gz")

        if not os.path.exists(files_tar):
            arch_path = await _ensure_archive_available(db, b_dict, cache_dir)
            subprocess.run(["tar", "-xf", arch_path, "-C", cache_dir, "files.tar.gz"], check=False)

        target_tar = files_tar if os.path.exists(files_tar) else (b_dict.get("file_path") or "")
        if not target_tar or not os.path.exists(target_tar):
            return {"status": "ok", "path": subpath, "entries": []}

        prefix = f"{subpath}/" if subpath else ""
        seen: Dict[str, Dict[str, Any]] = {}
        with tarfile.open(target_tar, "r:gz") as tf:
            for m in tf.getmembers():
                mname = m.name.lstrip("./").rstrip("/")
                if not mname or mname == ".":
                    continue
                if prefix:
                    if not mname.startswith(prefix):
                        continue
                    rel = mname[len(prefix):]
                else:
                    rel = mname
                if not rel:
                    continue
                parts = rel.split("/", 1)
                child_name = parts[0]
                if not child_name or child_name in (".", ".."):
                    continue
                child_path = f"{prefix}{child_name}"
                is_dir = (len(parts) > 1) or m.isdir()
                if child_name not in seen:
                    seen[child_name] = {
                        "name": child_name,
                        "path": child_path,
                        "is_dir": is_dir,
                        "size_bytes": 0 if is_dir else int(m.size or 0),
                    }
                elif is_dir:
                    seen[child_name]["is_dir"] = True

        entries = sorted(seen.values(), key=lambda x: (not x["is_dir"], x["name"].lower()))
        return {"status": "ok", "path": subpath, "entries": entries[:300]}
    finally:
        await db.close()


@router.post("/create")
async def create_backup(req: BackupCreateReq, current_user: dict = Depends(get_current_user)):
    """Tạo bản sao lưu Website chạy nền qua Task (Full hoặc Lũy tiến / Incremental)."""
    db = await get_db_connection()
    await ensure_backup_schema(db)
    is_admin = (current_user.get("role") == "admin")
    dest_id = int(req.destination_id or 0)
    try:
        c = await db.execute("SELECT user_id, domain_name FROM domains WHERE id = ?", (req.domain_id,))
        dom = await c.fetchone()
        if not dom:
            raise HTTPException(status_code=404, detail="Không tìm thấy website cần sao lưu!")
        _check_domain_access(current_user, req.domain_id, dom["user_id"])
        owner_uid = dom["user_id"]
        domain_name = dom["domain_name"]
        if dest_id > 0 and not is_admin:
            c_d = await db.execute("SELECT user_id FROM backup_destinations WHERE id = ?", (dest_id,))
            d_row = await c_d.fetchone()
            if not d_row or int(d_row["user_id"] or 0) != int(current_user["id"]):
                raise HTTPException(status_code=403, detail="Bạn chỉ được sử dụng điểm lưu trữ do chính mình thêm!")
    finally:
        await db.close()

    bmode = (req.backup_mode or "full").strip().lower()
    mode_lbl = "Lũy tiến" if bmode == "incremental" else "Full"
    task_id = await _run_async_panel_task(
        user_id=current_user["id"],
        action_name=f"Sao lưu ({mode_lbl}) website {domain_name}",
        coro=create_website_backup(
            domain_id=req.domain_id,
            user_id=owner_uid,
            destination_id=dest_id,
            backup_mode=bmode,
            max_incremental_versions=req.max_incremental_versions or 6,
            created_by_role="admin" if is_admin else "user",
        ),
    )
    return {
        "status": "ok",
        "task_id": task_id,
        "message": f"Đã đưa tác vụ sao lưu {domain_name} ({mode_lbl}) vào chạy nền (Task #{task_id}). Bạn có thể theo dõi ở mục Tiến trình!",
    }


@router.post("/restore/{backup_id}")
async def restore_backup(
    backup_id: int,
    req: Optional[BackupRestoreReq] = None,
    current_user: dict = Depends(get_current_user),
):
    """Khôi phục Website toàn bộ hoặc từng phần chạy nền qua Task (JetBackup Granular Restore)."""
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        c = await db.execute(
            """
            SELECT b.id, b.domain_id, d.user_id as domain_owner_id, d.domain_name
            FROM backups b
            JOIN domains d ON b.domain_id = d.id
            WHERE b.id = ?
            """,
            (backup_id,),
        )
        b = await c.fetchone()
        if not b:
            raise HTTPException(status_code=404, detail="Không tìm thấy bản sao lưu!")
        _check_domain_access(current_user, b["domain_id"], b["domain_owner_id"])
        domain_name = b["domain_name"]
    finally:
        await db.close()

    body = req or BackupRestoreReq()
    is_admin = (current_user.get("role") == "admin")
    raw_comps = [str(x).strip().lower() for x in (body.components or ["all"]) if x]
    if not is_admin:
        # Người dùng thường chỉ được phép khôi phục File, Database, DB Users, Cronjob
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
    else:
        comps = raw_comps

    task_id = await _run_async_panel_task(
        user_id=current_user["id"],
        action_name=f"Khôi phục website {domain_name} (Backup #{backup_id})",
        coro=restore_website_backup(
            backup_id=backup_id,
            components=comps,
            selected_databases=body.selected_databases,
            selected_db_users=body.selected_db_users,
            selected_paths=body.selected_paths,
            selected_crons=body.selected_crons,
            clean_files=bool(body.clean_files),
        ),
    )
    return {
        "status": "ok",
        "task_id": task_id,
        "message": f"Đã đưa tác vụ khôi phục {domain_name} vào chạy nền (Task #{task_id}). Bạn có thể theo dõi ở mục Tiến trình!",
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
            SELECT b.*, d.domain_name, d.user_id as domain_owner_id
            FROM backups b
            JOIN domains d ON b.domain_id = d.id
            WHERE b.id = ?
            """,
            (backup_id,),
        )
        b = await cur.fetchone()
        if not b:
            raise HTTPException(status_code=404, detail="Không tìm thấy bản sao lưu!")
        _check_domain_access(current_user, b["domain_id"], b["domain_owner_id"])
        b_dict = dict(b)
        if current_user.get("role") != "admin" and (b_dict.get("created_by_role") or "admin") == "admin":
            raise HTTPException(status_code=403, detail="Bản sao lưu hệ thống do Quản trị viên tạo chỉ có thể dùng để Khôi phục!")
        fp = b_dict.get("file_path") or ""
        fname = os.path.basename(fp) if fp else f"backup_{b_dict['domain_name']}_{backup_id}.tar.gz"

        if fp and os.path.exists(fp):
            return FileResponse(fp, filename=fname, media_type="application/gzip")

        tmp_dir = tempfile.mkdtemp(prefix="pp_dl_")
        dl_path = await _ensure_archive_available(db, b_dict, tmp_dir)

        def _cleanup():
            import shutil
            shutil.rmtree(tmp_dir, ignore_errors=True)

        return FileResponse(dl_path, filename=fname, media_type="application/gzip", background=BackgroundTask(_cleanup))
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

@router.get("/destinations")
async def list_destinations(current_user: dict = Depends(get_current_user)):
    """
    Lấy danh sách các điểm lưu trữ Cloud:
    - Admin: thấy các điểm lưu trữ hệ thống (user_id=0) và của chính mình.
    - User / Website User: chỉ thấy các điểm lưu trữ do chính mình tự thêm (ẩn điểm lưu trữ của Admin).
    """
    db = await get_db_connection()
    await ensure_backup_schema(db)
    is_admin = (current_user.get("role") == "admin")
    uid = int(current_user.get("id") or 0)
    try:
        if is_admin:
            c = await db.execute(
                "SELECT id, name, storage_type, config_json, status, last_tested_at, created_at, COALESCE(user_id, 0) as user_id FROM backup_destinations WHERE COALESCE(user_id, 0) = 0 OR user_id = ? ORDER BY id DESC",
                (uid,),
            )
        else:
            c = await db.execute(
                "SELECT id, name, storage_type, config_json, status, last_tested_at, created_at, COALESCE(user_id, 0) as user_id FROM backup_destinations WHERE user_id = ? ORDER BY id DESC",
                (uid,),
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
            dests.append({
                "id": r["id"],
                "name": r["name"],
                "storage_type": r["storage_type"],
                "status": r["status"] or "active",
                "last_tested_at": r["last_tested_at"] or "",
                "created_at": r["created_at"],
                "auth_mode": cfg.get("auth_mode", "oauth2"),
                "folder_id": cfg.get("folder_id", ""),
                "keep_local": cfg.get("keep_local", True),
                "account_email": cfg.get("account_email", ""),
                "quota_used_gb": cfg.get("quota_used_gb", 0),
                "quota_limit_gb": cfg.get("quota_limit_gb", 0),
            })
        return {"status": "ok", "destinations": dests, "data": dests}
    finally:
        await db.close()


def _build_dest_config(req: DestinationCreateReq) -> Dict[str, Any]:
    stype = (req.storage_type or "gdrive").lower().strip()
    if stype != "gdrive":
        raise HTTPException(
            status_code=400,
            detail=f"Hiện tại PressPanel hỗ trợ Destination Google Drive. Các Destination '{stype.upper()}' sẽ được cập nhật ở phiên bản tiếp theo!",
        )
    auth_mode = (req.auth_mode or "oauth2").lower().strip()
    if auth_mode == "service_account":
        if not (req.service_account_json or "").strip():
            raise HTTPException(status_code=400, detail="Vui lòng dán nội dung Service Account JSON!")
        try:
            json.loads(req.service_account_json)
        except Exception:
            raise HTTPException(status_code=400, detail="Nội dung Service Account JSON không đúng định dạng JSON!")
        return {
            "auth_mode": "service_account",
            "service_account_json": req.service_account_json.strip(),
            "folder_id": (req.folder_id or "").strip(),
            "keep_local": bool(req.keep_local),
        }
    else:
        if not (req.client_id or "").strip() or not (req.client_secret or "").strip() or not (req.refresh_token or "").strip():
            raise HTTPException(status_code=400, detail="Vui lòng nhập đầy đủ Client ID, Client Secret và Refresh Token!")
        return {
            "auth_mode": "oauth2",
            "client_id": req.client_id.strip(),
            "client_secret": req.client_secret.strip(),
            "refresh_token": req.refresh_token.strip(),
            "folder_id": (req.folder_id or "").strip(),
            "keep_local": bool(req.keep_local),
        }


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
    """Kiểm tra kết nối Google Drive trước khi lưu."""
    cfg = _build_dest_config(req)
    try:
        provider = get_provider("gdrive", cfg)
        loop = asyncio.get_event_loop()
        res = await loop.run_in_executor(None, provider.test_connection)
        return res
    except BackupProviderError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Lỗi kiểm tra kết nối: {e}")


@router.post("/destinations")
async def add_destination(req: DestinationCreateReq, current_user: dict = Depends(get_current_user)):
    """Thêm điểm lưu trữ Google Drive mới (của Admin hoặc của chính User)."""
    name = (req.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Vui lòng nhập tên nhận diện cho điểm lưu trữ!")
    cfg = _build_dest_config(req)

    # Thử test connection để lấy account_email & folder_id
    status = "active"
    tested_at = None
    try:
        provider = get_provider("gdrive", cfg)
        loop = asyncio.get_event_loop()
        test_res = await loop.run_in_executor(None, provider.test_connection)
        cfg["account_email"] = test_res.get("account_email", "")
        cfg["quota_used_gb"] = test_res.get("quota_used_gb", 0)
        cfg["quota_limit_gb"] = test_res.get("quota_limit_gb", 0)
        if not cfg.get("folder_id") and test_res.get("folder_id"):
            cfg["folder_id"] = test_res["folder_id"]
        tested_at = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    except BackupProviderError as e:
        raise HTTPException(status_code=400, detail=f"Không thể kết nối Google Drive: {e}")

    owner_id = 0 if current_user.get("role") == "admin" else int(current_user["id"])
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        await db.execute(
            """
            INSERT INTO backup_destinations (name, storage_type, config_json, status, last_tested_at, user_id)
            VALUES (?, 'gdrive', ?, ?, ?, ?)
            """,
            (name, json.dumps(cfg, ensure_ascii=False), status, tested_at, owner_id),
        )
        await db.commit()
        return {"status": "ok", "message": f"Đã kết nối & lưu kho lưu trữ Google Drive '{name}' thành công!"}
    finally:
        await db.close()


@router.post("/destinations/{dest_id}/test")
async def test_saved_destination(dest_id: int, current_user: dict = Depends(get_current_user)):
    """Kiểm tra lại kết nối cho 1 Destination đã lưu."""
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        c = await db.execute("SELECT id, name, storage_type, config_json, COALESCE(user_id, 0) as user_id FROM backup_destinations WHERE id = ?", (dest_id,))
        row = await c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy Destination!")
        if current_user.get("role") != "admin" and int(row["user_id"] or 0) != int(current_user["id"]):
            raise HTTPException(status_code=403, detail="Bạn không có quyền kiểm tra điểm lưu trữ này!")
        cfg = json.loads(row["config_json"] or "{}")
        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            provider = get_provider(row["storage_type"], cfg)
            loop = asyncio.get_event_loop()
            res = await loop.run_in_executor(None, provider.test_connection)
            cfg["account_email"] = res.get("account_email", cfg.get("account_email", ""))
            cfg["quota_used_gb"] = res.get("quota_used_gb", 0)
            cfg["quota_limit_gb"] = res.get("quota_limit_gb", 0)
            await db.execute(
                "UPDATE backup_destinations SET config_json = ?, status = 'active', last_tested_at = ? WHERE id = ?",
                (json.dumps(cfg, ensure_ascii=False), now_str, dest_id),
            )
            await db.commit()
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
        c = await db.execute("SELECT COALESCE(user_id, 0) as user_id FROM backup_destinations WHERE id = ?", (dest_id,))
        row = await c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy Destination!")
        if current_user.get("role") != "admin" and int(row["user_id"] or 0) != int(current_user["id"]):
            raise HTTPException(status_code=403, detail="Bạn không có quyền xóa điểm lưu trữ này!")
        await db.execute("DELETE FROM backup_destinations WHERE id = ?", (dest_id,))
        await db.commit()
        return {"status": "ok", "message": "Đã xóa điểm lưu trữ thành công!"}
    finally:
        await db.close()


# ==============================================================================
# SCHEDULES API (AUTO BACKUP: FULL / INCREMENTAL + MAX INC VERSIONS + RETENTION)
# ==============================================================================

@router.get("/schedules")
async def list_schedules(current_user: dict = Depends(get_current_user)):
    """Lấy danh sách lịch sao lưu tự động."""
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Chỉ Quản trị viên mới có quyền xem lịch sao lưu!")
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        c = await db.execute("""
            SELECT s.id, s.name, s.target_type, s.target_id, s.destination_id,
                   s.backup_mode, s.max_incremental_versions,
                   s.frequency, s.time_hour, s.time_min, s.retention_count, s.enabled,
                   s.last_run, s.created_at, bd.name as dest_name, d.domain_name
            FROM backup_schedules s
            LEFT JOIN backup_destinations bd ON s.destination_id = bd.id
            LEFT JOIN domains d ON s.target_type = 'website' AND s.target_id = d.id
            ORDER BY s.id DESC
        """)
        rows = await c.fetchall()
        schedules = []
        for r in rows:
            schedules.append({
                "id": r["id"],
                "name": r["name"],
                "target_type": r["target_type"],
                "target_id": int(r["target_id"] or 0),
                "target_label": r["domain_name"] if r["target_type"] == "website" and r["domain_name"] else "Tất cả Websites",
                "destination_id": int(r["destination_id"] or 0),
                "destination_name": r["dest_name"] or "Local Server",
                "backup_mode": r["backup_mode"] or "full",
                "max_incremental_versions": int(r["max_incremental_versions"] or 6),
                "frequency": r["frequency"],
                "time_hour": int(r["time_hour"] or 2),
                "time_min": int(r["time_min"] or 0),
                "retention_count": int(r["retention_count"] or 7),
                "enabled": bool(r["enabled"]),
                "last_run": r["last_run"] or "Chưa chạy",
                "created_at": r["created_at"],
            })
        return {"status": "ok", "schedules": schedules, "data": schedules}
    finally:
        await db.close()


@router.post("/schedules")
async def add_schedule(req: ScheduleCreateReq, current_user: dict = Depends(get_current_user)):
    """Tạo lịch sao lưu tự động (hỗ trợ Full / Incremental + số phiên bản lũy tiến tối đa)."""
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Chỉ Quản trị viên mới có quyền tạo lịch sao lưu!")
    name = (req.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Vui lòng nhập tên lịch sao lưu!")
    bmode = (req.backup_mode or "full").lower().strip()
    if bmode not in ("full", "incremental"):
        bmode = "full"
    max_inc = max(1, min(100, int(req.max_incremental_versions or 6)))

    freq = req.frequency if req.frequency in ("daily", "weekly", "monthly", "once_now") else "daily"
    is_once_now = (freq == "once_now")

    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        cur = await db.execute(
            """
            INSERT INTO backup_schedules
                (name, target_type, target_id, destination_id, backup_mode, max_incremental_versions,
                 frequency, time_hour, time_min, retention_count, enabled)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                name,
                req.target_type if req.target_type in ("all", "website") else "all",
                int(req.target_id or 0),
                int(req.destination_id or 0),
                bmode,
                max_inc,
                freq,
                max(0, min(23, int(req.time_hour or 2))),
                max(0, min(59, int(req.time_min or 0))),
                max(1, min(100, int(req.retention_count or 7))),
                0 if is_once_now else (1 if req.enabled else 0),
            ),
        )
        sched_id = cur.lastrowid
        await db.commit()
    finally:
        await db.close()

    if is_once_now:
        task_id = await _run_async_panel_task(
            user_id=current_user["id"],
            action_name=f"Sao lưu 1 lần ngay: {name}",
            coro=execute_schedule(sched_id),
        )
        return {
            "status": "ok",
            "task_id": task_id,
            "message": f"Đã đưa lịch sao lưu '{name}' vào chạy nền ngay bây giờ (Task #{task_id})!",
        }

    return {"status": "ok", "message": f"Đã thiết lập lịch sao lưu '{name}' thành công!"}


@router.post("/schedules/{schedule_id}/toggle")
async def toggle_schedule(schedule_id: int, current_user: dict = Depends(get_current_user)):
    """Bật/tắt 1 lịch sao lưu."""
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Chỉ Quản trị viên mới có quyền sửa lịch sao lưu!")
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        c = await db.execute("SELECT enabled FROM backup_schedules WHERE id = ?", (schedule_id,))
        row = await c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy lịch sao lưu!")
        new_val = 0 if row["enabled"] else 1
        await db.execute("UPDATE backup_schedules SET enabled = ? WHERE id = ?", (new_val, schedule_id))
        await db.commit()
        return {"status": "ok", "enabled": bool(new_val), "message": "Đã cập nhật trạng thái lịch sao lưu!"}
    finally:
        await db.close()


@router.post("/schedules/{schedule_id}/run")
async def run_schedule_now(schedule_id: int, current_user: dict = Depends(get_current_user)):
    """Chạy ngay 1 lịch sao lưu tự động."""
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Chỉ Quản trị viên mới có quyền chạy lịch sao lưu!")
    res = await execute_schedule(schedule_id)
    if res.get("status") == "error":
        raise HTTPException(status_code=404, detail=res.get("message"))
    return res


@router.delete("/schedules/{schedule_id}")
async def delete_schedule(schedule_id: int, current_user: dict = Depends(get_current_user)):
    """Xóa lịch sao lưu tự động."""
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Chỉ Quản trị viên mới có quyền xóa lịch sao lưu!")
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        await db.execute("DELETE FROM backup_schedules WHERE id = ?", (schedule_id,))
        await db.commit()
        return {"status": "ok", "message": "Đã xóa lịch sao lưu thành công!"}
    finally:
        await db.close()
