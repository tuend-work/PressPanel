import asyncio
import json
import os
import time
import uuid
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.api.deps import require_role
from app.db.session import get_db_connection
from app.services.transfer_service import (
    SUPPORTED_PLATFORMS,
    TRANSFER_LOG_DIR,
    SSHConnectionConfig,
    cancel_transfer_job,
    get_adapter,
    run_transfer_job,
)

router = APIRouter(prefix="/transfer", tags=["Transfer Tools"])


class TransferConnectRequest(BaseModel):
    platform: str = "directadmin"
    method: str = "rsync_ssh"
    host: str
    port: int = 22
    username: str = "root"
    auth_type: str = "password"  # password | private_key
    password: str = ""
    private_key: str = ""


class TransferDomainItem(BaseModel):
    domain_name: str
    php_version: str = "8.2"
    is_subdomain: bool = False
    parent_domain: str = ""
    remote_sub_path: str = ""


class TransferUserSelection(BaseModel):
    username: str
    usertype: str = "user"
    creator: str = ""
    email: str = ""
    transfer_files: bool = True
    transfer_ssl: bool = False
    transfer_crons: bool = False
    domains: List[TransferDomainItem] = Field(default_factory=list)
    databases: List[str] = Field(default_factory=list)
    crons: List[str] = Field(default_factory=list)


class TransferOptions(BaseModel):
    delete_extra: bool = False
    bwlimit_kbps: int = 0
    excludes: List[str] = Field(default_factory=list)


class TransferStartRequest(BaseModel):
    platform: str = "directadmin"
    method: str = "rsync_ssh"
    host: str
    port: int = 22
    username: str = "root"
    auth_type: str = "password"
    password: str = ""
    private_key: str = ""
    package_id: Optional[int] = None
    conflict_policy: str = "skip"  # skip | overwrite
    options: TransferOptions = Field(default_factory=TransferOptions)
    users: List[TransferUserSelection] = Field(default_factory=list)


@router.get("/platforms")
async def list_transfer_platforms(current_user: dict = Depends(require_role("admin"))):
    return {"status": "ok", "platforms": SUPPORTED_PLATFORMS}


@router.post("/connect")
async def connect_and_discover(req: TransferConnectRequest, current_user: dict = Depends(require_role("admin"))):
    if req.method != "rsync_ssh":
        raise HTTPException(status_code=400, detail="Phương thức này hiện chưa hỗ trợ. Vui lòng chọn Rsync SSH.")
    if not req.host.strip():
        raise HTTPException(status_code=400, detail="Vui lòng nhập Host/IP của server nguồn.")
    if req.auth_type == "password" and not req.password:
        raise HTTPException(status_code=400, detail="Vui lòng nhập mật khẩu SSH.")
    if req.auth_type == "private_key" and not req.private_key.strip():
        raise HTTPException(status_code=400, detail="Vui lòng dán nội dung SSH Private Key.")

    ssh_cfg = SSHConnectionConfig(
        host=req.host.strip(),
        port=int(req.port or 22),
        username=(req.username or "root").strip(),
        auth_type=req.auth_type,
        password=req.password,
        private_key=req.private_key,
    )

    try:
        adapter = get_adapter(req.platform)
        result = await adapter.discover_users(ssh_cfg)
        return result
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/jobs")
async def start_transfer_job(req: TransferStartRequest, current_user: dict = Depends(require_role("admin"))):
    if req.platform != "directadmin" or req.method != "rsync_ssh":
        raise HTTPException(status_code=400, detail="Hiện chỉ hỗ trợ DirectAdmin qua Rsync SSH.")
    if not req.users:
        raise HTTPException(status_code=400, detail="Vui lòng chọn ít nhất 1 user để transfer.")
    if req.conflict_policy not in ("skip", "overwrite"):
        raise HTTPException(status_code=400, detail="conflict_policy chỉ hỗ trợ 'skip' hoặc 'overwrite'.")

    job_id = f"tr_{str(uuid.uuid4())[:8]}"
    log_file = os.path.join(TRANSFER_LOG_DIR, f"{job_id}.log")
    with open(log_file, "w", encoding="utf-8") as f:
        f.write(f"[Transfer {job_id}] Khởi tạo tác vụ chuyển dữ liệu từ {req.host}:{req.port}\n")

    db = await get_db_connection()
    try:
        await db.execute(
            """
            INSERT INTO transfer_jobs (
                id, platform, method, source_host, source_port, source_user,
                package_id, conflict_policy, options_json, status,
                total_items, completed_items, current_step, log_file, created_by
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, 0, 'Đang xếp hàng...', ?, ?)
            """,
            (
                job_id,
                req.platform,
                req.method,
                req.host.strip(),
                int(req.port or 22),
                (req.username or "root").strip(),
                req.package_id,
                req.conflict_policy,
                json.dumps(req.options.model_dump()),
                len(req.users),
                log_file,
                current_user["id"],
            ),
        )
        for u in req.users:
            sel = {
                "usertype": u.usertype,
                "creator": u.creator,
                "email": u.email,
                "transfer_files": u.transfer_files,
                "transfer_ssl": u.transfer_ssl,
                "transfer_crons": u.transfer_crons,
                "domains": [d.model_dump() for d in u.domains],
                "databases": u.databases,
                "crons": u.crons,
            }
            target_uname = u.username if str(u.usertype).lower() == "reseller" else f"da_{u.username}"
            await db.execute(
                """
                INSERT INTO transfer_job_items (job_id, da_username, target_username, selections_json, status, progress_pct, message)
                VALUES (?, ?, ?, ?, 'pending', 0, 'Chờ xử lý')
                """,
                (job_id, u.username, target_uname, json.dumps(sel)),
            )
        await db.commit()
    finally:
        await db.close()

    ssh_cfg = SSHConnectionConfig(
        host=req.host.strip(),
        port=int(req.port or 22),
        username=(req.username or "root").strip(),
        auth_type=req.auth_type,
        password=req.password,
        private_key=req.private_key,
    )
    asyncio.create_task(run_transfer_job(job_id, ssh_cfg, int(current_user["id"])))
    return {"status": "ok", "job_id": job_id}


@router.get("/jobs")
async def list_transfer_jobs(limit: int = 20, current_user: dict = Depends(require_role("admin"))):
    db = await get_db_connection()
    try:
        cur = await db.execute(
            "SELECT * FROM transfer_jobs ORDER BY created_at DESC LIMIT ?",
            (max(1, min(limit, 100)),),
        )
        jobs = [dict(r) for r in await cur.fetchall()]
        return {"status": "ok", "jobs": jobs}
    finally:
        await db.close()


@router.get("/jobs/{job_id}")
async def get_transfer_job_detail(job_id: str, tail: int = 200, current_user: dict = Depends(require_role("admin"))):
    db = await get_db_connection()
    try:
        j_cur = await db.execute("SELECT * FROM transfer_jobs WHERE id = ?", (job_id,))
        job_row = await j_cur.fetchone()
        if not job_row:
            raise HTTPException(status_code=404, detail="Không tìm thấy Transfer Job.")
        job = dict(job_row)

        i_cur = await db.execute("SELECT * FROM transfer_job_items WHERE job_id = ? ORDER BY id ASC", (job_id,))
        items = [dict(r) for r in await i_cur.fetchall()]
    finally:
        await db.close()

    logs = ""
    log_path = job.get("log_file") or ""
    if log_path and os.path.isfile(log_path):
        try:
            with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
                logs = "".join(lines[-max(20, min(tail, 2000)):])
        except Exception:
            logs = ""

    return {"status": "ok", "job": job, "items": items, "logs": logs}


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: str, current_user: dict = Depends(require_role("admin"))):
    ok = cancel_transfer_job(job_id)
    if not ok:
        db = await get_db_connection()
        try:
            await db.execute(
                "UPDATE transfer_jobs SET status = 'cancelled', current_step = 'Đã hủy' WHERE id = ? AND status IN ('pending', 'running')",
                (job_id,),
            )
            await db.commit()
        finally:
            await db.close()
    return {"status": "ok", "message": "Đã gửi yêu cầu hủy Transfer Job."}
