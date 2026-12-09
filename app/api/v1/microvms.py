"""
PressPanel MicroVMs REST API Router (Firecracker Isolation Tier).

Provides hardware KVM capability detection, RBAC-scoped MicroVM CRUD,
start/stop/restart lifecycle actions, and automatic fallback reporting.
"""

import secrets
from typing import Any, Dict, List, Optional

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.api.deps import get_current_user, require_role
from app.db.session import get_db_connection


async def get_db():
    db = await get_db_connection()
    try:
        yield db
    finally:
        await db.close()
from app.services.firecracker_manager import (
    FC_RUN_DIR,
    allocate_vm_network,
    delete_vm_artifacts,
    get_vm_instance_info,
    provision_and_start_vm,
    sanitize_vm_uuid,
    stop_vm,
)
from app.services.hierarchy_service import normalize_role
from app.services.hypervisor_service import (
    get_hypervisor_capabilities,
    resolve_effective_isolation_mode,
)

router = APIRouter(prefix="/microvms", tags=["MicroVMs"])


class MicroVMCreateRequest(BaseModel):
    domain_id: Optional[int] = None
    runtime_type: str = Field("php", pattern="^(php|nodejs|python|go|sandbox)$")
    vm_scope: str = Field("app", pattern="^(app|user|ephemeral)$")
    vcpu: int = Field(1, ge=1, le=8)
    mem_mb: int = Field(256, ge=128, le=16384)
    disk_mb: int = Field(2048, ge=512, le=102400)
    app_port: int = Field(8080, ge=80, le=65535)
    auto_start: bool = True


async def _can_access_vm(db: aiosqlite.Connection, actor: Dict[str, Any], vm_row: Dict[str, Any]) -> bool:
    role = normalize_role(actor.get("role"))
    actor_id = int(actor.get("id") or 0)
    if role == "admin":
        return True
    if int(vm_row.get("owner_user_id") or 0) == actor_id:
        return True
    if role == "reseller" and int(vm_row.get("reseller_id") or 0) == actor_id:
        return True
    if role == "user":
        cur = await db.execute(
            "SELECT id FROM users WHERE id = ? AND parent_id = ?",
            (int(vm_row.get("owner_user_id") or 0), actor_id),
        )
        if await cur.fetchone():
            return True
    if role == "application" and actor.get("web_domain_id") and vm_row.get("domain_id"):
        return int(actor["web_domain_id"]) == int(vm_row["domain_id"])
    return False


@router.get("/capabilities")
async def microvm_capabilities(current_user: dict = Depends(get_current_user)):
    """Return host KVM / Firecracker readiness and automatic fallback info."""
    return {
        "status": "ok",
        "capabilities": get_hypervisor_capabilities(),
    }


@router.get("")
async def list_microvms(
    current_user: dict = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """List MicroVMs visible to the current RBAC actor."""
    role = normalize_role(current_user.get("role"))
    actor_id = int(current_user.get("id") or 0)

    base_sql = """
        SELECT m.*, d.domain_name, u.username AS owner_username
        FROM microvms m
        LEFT JOIN domains d ON d.id = m.domain_id
        LEFT JOIN users u ON u.id = m.owner_user_id
    """
    params: List[Any] = []
    if role == "admin":
        sql = base_sql + " ORDER BY m.id DESC"
    elif role == "reseller":
        sql = base_sql + " WHERE (m.reseller_id = ? OR m.owner_user_id = ?) ORDER BY m.id DESC"
        params = [actor_id, actor_id]
    elif role == "user":
        sql = base_sql + """
            WHERE (m.owner_user_id = ?
               OR m.owner_user_id IN (SELECT id FROM users WHERE parent_id = ?))
            ORDER BY m.id DESC
        """
        params = [actor_id, actor_id]
    else:
        dom_id = int(current_user.get("web_domain_id") or 0)
        sql = base_sql + " WHERE (m.owner_user_id = ? OR (? > 0 AND m.domain_id = ?)) ORDER BY m.id DESC"
        params = [actor_id, dom_id, dom_id]

    cur = await db.execute(sql, params)
    rows = [dict(r) for r in await cur.fetchall()]
    for row in rows:
        live = await get_vm_instance_info(row["socket_path"])
        row["live_state"] = live.get("state", "Stopped")
    return {
        "status": "ok",
        "capabilities": get_hypervisor_capabilities(),
        "microvms": rows,
    }


@router.post("")
async def create_microvm(
    req: MicroVMCreateRequest,
    current_user: dict = Depends(require_role("admin", "reseller", "user")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Create a MicroVM record and optionally boot it if KVM is available."""
    actor_id = int(current_user.get("id") or 0)
    owner_id = actor_id
    reseller_id = current_user.get("reseller_id") or (actor_id if normalize_role(current_user.get("role")) == "reseller" else None)

    if req.domain_id is not None:
        cur = await db.execute("SELECT id, user_id, reseller_id, app_user_id FROM domains WHERE id = ?", (req.domain_id,))
        dom = await cur.fetchone()
        if not dom:
            raise HTTPException(status_code=404, detail="Website/Domain không tồn tại")
        dom_d = dict(dom)
        role = normalize_role(current_user.get("role"))
        if role == "reseller" and int(dom_d.get("reseller_id") or 0) != actor_id and int(dom_d.get("user_id") or 0) != actor_id:
            raise HTTPException(status_code=403, detail="Không có quyền tạo MicroVM cho domain này")
        if role == "user" and int(dom_d.get("user_id") or 0) != actor_id:
            raise HTTPException(status_code=403, detail="Không có quyền tạo MicroVM cho domain này")
        owner_id = int(dom_d.get("app_user_id") or dom_d.get("user_id") or actor_id)
        reseller_id = dom_d.get("reseller_id") or reseller_id

    iso = resolve_effective_isolation_mode("firecracker")
    vm_uuid = sanitize_vm_uuid(f"ppvm-{secrets.token_hex(4)}")

    cur = await db.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM microvms")
    next_id = int((await cur.fetchone())[0])
    net = allocate_vm_network(next_id)
    socket_path = f"{FC_RUN_DIR}/{vm_uuid}.sock"
    init_status = "fallback" if iso["fallback"] else "stopped"
    last_error = iso["reason"] if iso["fallback"] else ""

    cur = await db.execute(
        """
        INSERT INTO microvms (
            vm_uuid, owner_user_id, reseller_id, domain_id, vm_scope, runtime_type,
            vcpu, mem_mb, disk_mb, ip_addr, mac_addr, tap_iface, socket_path, app_port, status, last_error
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            vm_uuid, owner_id, reseller_id, req.domain_id, req.vm_scope, req.runtime_type,
            req.vcpu, req.mem_mb, req.disk_mb, net["ip_addr"], net["mac"], net["tap_iface"],
            socket_path, req.app_port, init_status, last_error,
        ),
    )
    vm_id = cur.lastrowid
    if req.domain_id is not None:
        await db.execute(
            "UPDATE domains SET isolation_mode = ? WHERE id = ?",
            (iso["effective"], req.domain_id),
        )
    await db.commit()

    cur = await db.execute(
        """
        SELECT m.*, d.domain_name, d.document_root
        FROM microvms m
        LEFT JOIN domains d ON d.id = m.domain_id
        WHERE m.id = ?
        """,
        (vm_id,),
    )
    vm_row = dict(await cur.fetchone())

    start_res: Optional[Dict[str, Any]] = None
    if req.auto_start and not iso["fallback"]:
        try:
            start_res = await provision_and_start_vm(vm_row)
        except Exception as exc:
            start_res = {"status": "error", "message": str(exc)}
        new_status = "running" if start_res.get("status") == "ok" else "error"
        await db.execute(
            "UPDATE microvms SET status = ?, last_error = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (new_status, "" if new_status == "running" else str(start_res.get("message", "")), vm_id),
        )
        await db.commit()
        vm_row["status"] = new_status
        vm_row["last_error"] = "" if new_status == "running" else str(start_res.get("message", ""))

    return {
        "status": "ok",
        "isolation": iso,
        "microvm": vm_row,
        "boot_result": start_res,
    }


@router.post("/{vm_id}/start")
async def start_microvm_endpoint(
    vm_id: int,
    current_user: dict = Depends(require_role("admin", "reseller", "user")),
    db: aiosqlite.Connection = Depends(get_db),
):
    cur = await db.execute(
        """
        SELECT m.*, d.domain_name, d.document_root
        FROM microvms m
        LEFT JOIN domains d ON d.id = m.domain_id
        WHERE m.id = ?
        """,
        (vm_id,),
    )
    row = await cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="MicroVM không tồn tại")
    vm = dict(row)
    if not await _can_access_vm(db, current_user, vm):
        raise HTTPException(status_code=403, detail="Không có quyền thao tác MicroVM này")

    try:
        res = await provision_and_start_vm(vm)
    except Exception as exc:
        await db.execute(
            "UPDATE microvms SET status = 'error', last_error = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (str(exc), vm_id),
        )
        await db.commit()
        raise HTTPException(status_code=500, detail=str(exc))
    if res.get("status") == "fallback":
        await db.execute(
            "UPDATE microvms SET status = 'fallback', last_error = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (res.get("message", ""), vm_id),
        )
        await db.commit()
        return {"status": "fallback", "message": res.get("message")}
    if res.get("status") != "ok":
        await db.execute(
            "UPDATE microvms SET status = 'error', last_error = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (res.get("message", ""), vm_id),
        )
        await db.commit()
        raise HTTPException(status_code=500, detail=res.get("message", "Không thể khởi động MicroVM"))

    await db.execute(
        "UPDATE microvms SET status = 'running', last_error = '', updated_at = CURRENT_TIMESTAMP WHERE id = ?",
        (vm_id,),
    )
    await db.commit()
    return {"status": "ok", "message": res.get("message", "Đã khởi động MicroVM")}


@router.post("/{vm_id}/stop")
async def stop_microvm_endpoint(
    vm_id: int,
    current_user: dict = Depends(require_role("admin", "reseller", "user")),
    db: aiosqlite.Connection = Depends(get_db),
):
    cur = await db.execute(
        """
        SELECT m.*, d.domain_name, d.document_root
        FROM microvms m
        LEFT JOIN domains d ON d.id = m.domain_id
        WHERE m.id = ?
        """,
        (vm_id,),
    )
    row = await cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="MicroVM không tồn tại")
    vm = dict(row)
    if not await _can_access_vm(db, current_user, vm):
        raise HTTPException(status_code=403, detail="Không có quyền thao tác MicroVM này")

    res = await stop_vm(vm)
    await db.execute(
        "UPDATE microvms SET status = 'stopped', updated_at = CURRENT_TIMESTAMP WHERE id = ?",
        (vm_id,),
    )
    await db.commit()
    return {"status": "ok", "message": res.get("message", "Đã dừng MicroVM")}


@router.post("/{vm_id}/restart")
async def restart_microvm_endpoint(
    vm_id: int,
    current_user: dict = Depends(require_role("admin", "reseller", "user")),
    db: aiosqlite.Connection = Depends(get_db),
):
    await stop_microvm_endpoint(vm_id, current_user, db)
    return await start_microvm_endpoint(vm_id, current_user, db)


@router.delete("/{vm_id}")
async def delete_microvm_endpoint(
    vm_id: int,
    current_user: dict = Depends(require_role("admin", "reseller", "user")),
    db: aiosqlite.Connection = Depends(get_db),
):
    cur = await db.execute(
        """
        SELECT m.*, d.domain_name, d.document_root
        FROM microvms m
        LEFT JOIN domains d ON d.id = m.domain_id
        WHERE m.id = ?
        """,
        (vm_id,),
    )
    row = await cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="MicroVM không tồn tại")
    vm = dict(row)
    if not await _can_access_vm(db, current_user, vm):
        raise HTTPException(status_code=403, detail="Không có quyền xóa MicroVM này")

    await delete_vm_artifacts(vm)
    if vm.get("domain_id"):
        await db.execute("UPDATE domains SET isolation_mode = 'standard' WHERE id = ?", (vm["domain_id"],))
    await db.execute("DELETE FROM microvms WHERE id = ?", (vm_id,))
    await db.commit()
    return {"status": "ok", "message": f"Đã xóa MicroVM {vm['vm_uuid']}"}
