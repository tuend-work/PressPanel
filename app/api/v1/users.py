import os
import re
import platform
import subprocess
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from typing import List, Optional
from app.api.deps import get_current_user, require_role
from app.db.session import get_db_connection
from app.core.security import get_password_hash, verify_password, create_access_token
from app.executor.gatekeeper import run_gatekeeper
from app.api.v1.domains import domain_to_linux_user, get_path_disk_usage_mb, sync_nginx_vhost_rate_limit, reload_nginx_service
from app.services.hierarchy_service import (
    normalize_role, sanitize_linux_username, build_slice_name, allocate_unique_linux_username,
    validate_reseller_allocation, sync_os_account, remove_os_account, shell_for_role
)

router = APIRouter(prefix="/users", tags=["Customer Management"])

PRESSPANEL_BASE = "/opt/presspanel"

class CustomerCreate(BaseModel):
    username: str = Field(..., min_length=3, max_length=32)
    password: str = Field(..., min_length=6)
    email: str = Field(..., min_length=5)
    role: str = Field("user", pattern="^(user|reseller)$")
    disk_mb: int = Field(5120, ge=500, le=5000000)
    cpu_pct: int = Field(100, ge=10, le=12800)
    mem_mb: int = Field(1024, ge=256, le=524288)
    package_id: Optional[int] = None
    allow_overselling: Optional[bool] = None
    max_users: Optional[int] = Field(None, ge=0, le=10000)
    # Subscription fields
    create_subscription: bool = False
    domain_type: str = "registered" # "registered" or "temporary"
    domain_name: Optional[str] = None
    webserver: str = "ols"
    php_version: str = "8.2"
    install_wp: bool = False

class CustomerStatusRequest(BaseModel):
    user_ids: List[int]
    status: str # "active" or "suspended"

class CustomerDeleteRequest(BaseModel):
    user_ids: List[int]

class CustomerChangePlan(BaseModel):
    package_id: int
    overwrite_custom: bool = True

async def _ensure_user_resource_columns(db):
    """Đảm bảo bảng users và packages có đầy đủ cột tùy chỉnh tài nguyên riêng và phân cấp 4 tầng."""
    try:
        cur = await db.execute("PRAGMA table_info(users)")
        cols = {r[1] for r in await cur.fetchall()}
        for col_sql in [
            "ALTER TABLE users ADD COLUMN max_domains INTEGER DEFAULT NULL",
            "ALTER TABLE users ADD COLUMN max_databases INTEGER DEFAULT NULL",
            "ALTER TABLE users ADD COLUMN allow_ssh INTEGER DEFAULT NULL",
            "ALTER TABLE users ADD COLUMN reseller_id INTEGER DEFAULT NULL",
            "ALTER TABLE users ADD COLUMN linux_user TEXT DEFAULT NULL",
            "ALTER TABLE users ADD COLUMN slice_name TEXT DEFAULT NULL",
            "ALTER TABLE users ADD COLUMN direct_login_enabled INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE users ADD COLUMN allow_overselling INTEGER DEFAULT NULL",
            "ALTER TABLE users ADD COLUMN max_users INTEGER DEFAULT NULL",
        ]:
            col_name = col_sql.split()[5]
            if col_name not in cols:
                await db.execute(col_sql)
        p_cur = await db.execute("PRAGMA table_info(packages)")
        p_cols = {r[1] for r in await p_cur.fetchall()}
        for p_sql in [
            "ALTER TABLE packages ADD COLUMN max_sub_users INTEGER DEFAULT 0",
            "ALTER TABLE packages ADD COLUMN max_users INTEGER DEFAULT 0",
            "ALTER TABLE packages ADD COLUMN allow_overselling INTEGER NOT NULL DEFAULT 1",
        ]:
            p_col_name = p_sql.split()[5]
            if p_col_name not in p_cols:
                await db.execute(p_sql)
        await db.commit()
    except Exception:
        pass


@router.get("/customers")
async def list_customers(current_user: dict = Depends(get_current_user)):
    """
    Lấy danh sách các tài khoản Customer (kèm số lượng domains, databases, tên gói plan và toàn bộ giới hạn tài nguyên).
    Admin xem được tất cả customer; Reseller chỉ xem được customer của mình.
    """
    db = await get_db_connection()
    await _ensure_user_resource_columns(db)
    if current_user["role"] == "admin":
        cursor = await db.execute("""
            SELECT u.id, u.parent_id, u.reseller_id, u.username,
                   COALESCE(u.linux_user, u.username) as linux_user, u.slice_name,
                   u.email, COALESCE(u.full_name, '') as full_name, COALESCE(u.phone, '') as phone,
                   u.role, u.package_id, u.disk_mb, u.cpu_pct, u.mem_mb,
                   COALESCE(u.io_weight, 100) as io_weight, COALESCE(u.pids_max, 100) as pids_max,
                   COALESCE(u.io_mbps, p.io_mbps, 50) as io_mbps,
                   COALESCE(u.iops_limit, p.iops_limit, 2000) as iops_limit,
                   COALESCE(u.inode_limit, p.max_inodes, 250000) as inode_limit,
                   COALESCE(u.mysql_max_user_connections, p.mysql_max_user_connections, 25) as mysql_max_user_connections,
                   COALESCE(u.mysql_max_queries_per_hour, p.mysql_max_queries_per_hour, 0) as mysql_max_queries_per_hour,
                   COALESCE(u.mysql_max_updates_per_hour, p.mysql_max_updates_per_hour, 0) as mysql_max_updates_per_hour,
                   COALESCE(u.mysql_max_connections_per_hour, p.mysql_max_connections_per_hour, 0) as mysql_max_connections_per_hour,
                   COALESCE(u.mysql_max_statement_time, p.mysql_max_statement_time, 15) as mysql_max_statement_time,
                   COALESCE(u.max_domains, p.max_domains, 10) as max_domains,
                   COALESCE(u.max_databases, p.max_databases, 10) as max_databases,
                   COALESCE(u.allow_overselling, p.allow_overselling, 1) as allow_overselling,
                   COALESCE(u.max_users, p.max_users, p.max_sub_users, 0) as max_users,
                   (SELECT COUNT(*) FROM users su WHERE su.role = 'user' AND (su.reseller_id = u.id OR su.parent_id = u.id)) as sub_user_count,
                   0 as allow_ssh,
                   COALESCE(u.rate_limit, p.rate_limit, '0') as rate_limit,
                   u.status, u.created_at,
                   p.name as package_name,
                   (SELECT COUNT(*) FROM domains d WHERE d.user_id = u.id OR d.reseller_id = u.id OR d.user_id IN (SELECT su2.id FROM users su2 WHERE su2.role = 'user' AND (su2.reseller_id = u.id OR su2.parent_id = u.id))) as domain_count,
                   (SELECT COUNT(*) FROM databases db_t WHERE db_t.user_id = u.id OR db_t.user_id IN (SELECT su3.id FROM users su3 WHERE su3.role = 'user' AND (su3.reseller_id = u.id OR su3.parent_id = u.id))) as db_count
            FROM users u
            LEFT JOIN packages p ON u.package_id = p.id
            WHERE u.role IN ('user', 'reseller') AND u.username != 'admin'
            ORDER BY u.created_at DESC
        """)
    elif current_user["role"] == "reseller":
        cursor = await db.execute("""
            SELECT u.id, u.parent_id, u.reseller_id, u.username,
                   COALESCE(u.linux_user, u.username) as linux_user, u.slice_name,
                   u.email, COALESCE(u.full_name, '') as full_name, COALESCE(u.phone, '') as phone,
                   u.role, u.package_id, u.disk_mb, u.cpu_pct, u.mem_mb,
                   COALESCE(u.io_weight, 100) as io_weight, COALESCE(u.pids_max, 100) as pids_max,
                   COALESCE(u.io_mbps, p.io_mbps, 50) as io_mbps,
                   COALESCE(u.iops_limit, p.iops_limit, 2000) as iops_limit,
                   COALESCE(u.inode_limit, p.max_inodes, 250000) as inode_limit,
                   COALESCE(u.mysql_max_user_connections, p.mysql_max_user_connections, 25) as mysql_max_user_connections,
                   COALESCE(u.mysql_max_queries_per_hour, p.mysql_max_queries_per_hour, 0) as mysql_max_queries_per_hour,
                   COALESCE(u.mysql_max_updates_per_hour, p.mysql_max_updates_per_hour, 0) as mysql_max_updates_per_hour,
                   COALESCE(u.mysql_max_connections_per_hour, p.mysql_max_connections_per_hour, 0) as mysql_max_connections_per_hour,
                   COALESCE(u.mysql_max_statement_time, p.mysql_max_statement_time, 15) as mysql_max_statement_time,
                   COALESCE(u.max_domains, p.max_domains, 10) as max_domains,
                   COALESCE(u.max_databases, p.max_databases, 10) as max_databases,
                   COALESCE(u.allow_overselling, p.allow_overselling, 1) as allow_overselling,
                   COALESCE(u.max_users, p.max_users, p.max_sub_users, 0) as max_users,
                   (SELECT COUNT(*) FROM users su WHERE su.role = 'user' AND (su.reseller_id = u.id OR su.parent_id = u.id)) as sub_user_count,
                   0 as allow_ssh,
                   COALESCE(u.rate_limit, p.rate_limit, '0') as rate_limit,
                   u.status, u.created_at,
                   p.name as package_name,
                   (SELECT COUNT(*) FROM domains d WHERE d.user_id = u.id OR d.reseller_id = u.id OR d.user_id IN (SELECT su2.id FROM users su2 WHERE su2.role = 'user' AND (su2.reseller_id = u.id OR su2.parent_id = u.id))) as domain_count,
                   (SELECT COUNT(*) FROM databases db_t WHERE db_t.user_id = u.id OR db_t.user_id IN (SELECT su3.id FROM users su3 WHERE su3.role = 'user' AND (su3.reseller_id = u.id OR su3.parent_id = u.id))) as db_count
            FROM users u
            LEFT JOIN packages p ON u.package_id = p.id
            WHERE u.role = 'user' AND (u.parent_id = ? OR u.reseller_id = ?)
            ORDER BY u.created_at DESC
        """, (current_user["id"], current_user["id"]))
    else:
        await db.close()
        raise HTTPException(status_code=403, detail="Chỉ Admin hoặc Reseller mới có quyền xem danh sách Customer.")

    rows = await cursor.fetchall()
    customers = [dict(r) for r in rows]

    domains_by_uid = {}
    if customers:
        uids = [c["id"] for c in customers]
        ph = ",".join(["?"] * len(uids))
        d_cur = await db.execute(
            f"SELECT id, user_id, reseller_id, domain_name, document_root, status, linux_user FROM domains WHERE user_id IN ({ph}) OR reseller_id IN ({ph})",
            uids + uids,
        )
        seen_dom_by_key = set()
        for d_row in await d_cur.fetchall():
            d_dict = dict(d_row)
            for bucket_id in (d_dict.get("user_id"), d_dict.get("reseller_id")):
                if bucket_id is not None and (bucket_id, d_dict.get("id")) not in seen_dom_by_key:
                    seen_dom_by_key.add((bucket_id, d_dict.get("id")))
                    domains_by_uid.setdefault(bucket_id, []).append(d_dict)

    await db.close()

    hub_stats = {}
    if platform.system() == "Linux" and customers:
        linux_users = set()
        for c in customers:
            if c.get("linux_user") or c.get("username"):
                linux_users.add(c.get("linux_user") or c.get("username"))
            for d_item in domains_by_uid.get(c["id"], []):
                linux_users.add(d_item.get("linux_user") or domain_to_linux_user(d_item["domain_name"]))
        if linux_users:
            try:
                from app.services.realtime_metrics import get_all_domains_realtime_usage
                hub_stats = await get_all_domains_realtime_usage(list(linux_users))
            except Exception:
                hub_stats = {}

    for c in customers:
        user_doms = domains_by_uid.get(c["id"], [])
        total_disk_mb = 0.0
        total_cpu_pct = 0.0
        total_mem_bytes = 0
        scanned_paths = set()
        counted_users = set()

        for d_item in user_doms:
            iso_u = d_item.get("linux_user") or domain_to_linux_user(d_item["domain_name"])
            home_dir = f"/home/{iso_u}"
            doc_root = d_item.get("document_root") or ""
            target_path = home_dir if os.path.isdir(home_dir) else doc_root
            if target_path and target_path not in scanned_paths:
                scanned_paths.add(target_path)
                total_disk_mb += await get_path_disk_usage_mb(target_path)

            if c.get("status") != "suspended" and d_item.get("status") != "suspended" and iso_u not in counted_users:
                counted_users.add(iso_u)
                st = hub_stats.get(iso_u, {})
                total_cpu_pct += float(st.get("cpu_pct", 0.0))
                total_mem_bytes += max(int(st.get("cgroup_mem_bytes", 0)), int(st.get("rss_bytes", 0)))

        uname = c.get("linux_user") or c.get("username") or ""
        if uname:
            u_home = f"/home/{uname}"
            if os.path.isdir(u_home) and u_home not in scanned_paths:
                scanned_paths.add(u_home)
                total_disk_mb += await get_path_disk_usage_mb(u_home)
            if c.get("status") != "suspended" and uname not in counted_users:
                counted_users.add(uname)
                st = hub_stats.get(uname, {})
                total_cpu_pct += float(st.get("cpu_pct", 0.0))
                total_mem_bytes += max(int(st.get("cgroup_mem_bytes", 0)), int(st.get("rss_bytes", 0)))

        c["cpu_usage_pct"] = round(total_cpu_pct, 1) if c.get("status") != "suspended" else 0.0
        c["mem_usage_mb"] = round(total_mem_bytes / (1024 * 1024), 1) if c.get("status") != "suspended" else 0.0
        c["disk_usage_mb"] = round(total_disk_mb, 1)

    return customers

@router.post("/customers/set-status")
async def set_customers_status(req: CustomerStatusRequest, current_user: dict = Depends(require_role("admin", "reseller"))):
    if not req.user_ids:
        raise HTTPException(status_code=400, detail="Vui lòng chọn ít nhất một customer")
    if req.status not in ["active", "suspended"]:
        raise HTTPException(status_code=400, detail="Trạng thái không hợp lệ (chỉ chấp nhận active hoặc suspended)")
    
    db = await get_db_connection()
    placeholders = ",".join(["?"] * len(req.user_ids))
    if current_user["role"] == "reseller":
        await db.execute(f"UPDATE users SET status = ? WHERE id IN ({placeholders}) AND role = 'user' AND (parent_id = ? OR reseller_id = ?)", [req.status] + req.user_ids + [current_user["id"], current_user["id"]])
        user_cur = await db.execute(f"SELECT id, username, COALESCE(linux_user, username) as linux_user, role FROM users WHERE id IN ({placeholders}) AND role = 'user' AND (parent_id = ? OR reseller_id = ?)", req.user_ids + [current_user["id"], current_user["id"]])
    else:
        await db.execute(f"UPDATE users SET status = ? WHERE id IN ({placeholders}) AND role IN ('user', 'reseller')", [req.status] + req.user_ids)
        user_cur = await db.execute(f"SELECT id, username, COALESCE(linux_user, username) as linux_user, role FROM users WHERE id IN ({placeholders}) AND role IN ('user', 'reseller')", req.user_ids)
    
    target_users = await user_cur.fetchall()

    # Tìm toàn bộ domain thuộc sở hữu của các user hợp lệ này (chống IDOR cho user/reseller)
    valid_uids = [u["id"] for u in target_users]
    user_domains = []
    if valid_uids:
        v_placeholders = ",".join(["?"] * len(valid_uids))
        await db.execute(f"UPDATE users SET status = ? WHERE role IN ('user', 'application') AND (parent_id IN ({v_placeholders}) OR reseller_id IN ({v_placeholders}))", [req.status] + valid_uids + valid_uids)
        dom_cur = await db.execute(f"SELECT id, domain_name, webserver, user_id, linux_user FROM domains WHERE user_id IN ({v_placeholders}) OR reseller_id IN ({v_placeholders})", valid_uids + valid_uids)
        user_domains = await dom_cur.fetchall()

        # Cập nhật trạng thái toàn bộ domains của các user hợp lệ này
        if user_domains:
            await db.execute(f"UPDATE domains SET status = ? WHERE user_id IN ({v_placeholders}) OR reseller_id IN ({v_placeholders})", [req.status] + valid_uids + valid_uids)

    await db.commit()
    await db.close()

    action = "suspend" if req.status == "suspended" else "unsuspend"

    # 1. Khóa / Mở khóa từng domain trên Webserver
    for d in user_domains:
        d_name = d["domain_name"]
        d_ws = d["webserver"] or "ols"
        isolated_u = d["linux_user"] or domain_to_linux_user(d_name)
        try:
            res = await run_gatekeeper("vhost", action, isolated_u, d_name, d_ws)
            if res.get("status") != "success":
                subprocess.run(["sudo", f"{PRESSPANEL_BASE}/scripts/vhost_manager.sh", action, isolated_u, d_name, d_ws], check=False)
        except Exception:
            try:
                subprocess.run(["sudo", f"{PRESSPANEL_BASE}/scripts/vhost_manager.sh", action, isolated_u, d_name, d_ws], check=False)
            except Exception:
                pass

    # 2. Khóa / Mở khóa Linux user
    for u in target_users:
        u_name = u["linux_user"] or u["username"]
        try:
            await run_gatekeeper("user", action, u_name)
        except Exception:
            flag = "-L" if action == "suspend" else "-U"
            subprocess.run(["sudo", "usermod", flag, u_name], check=False)
        if action == "suspend":
            subprocess.run(["sudo", "pkill", "-9", "-u", u_name], check=False)

    action_text = "TẠM KHÓA" if req.status == "suspended" else "MỞ KHÓA"
    return {"status": "ok", "message": f"Đã {action_text} thành công {len(target_users)} tài khoản khách hàng và {len(user_domains)} website liên quan."}

@router.post("/customers/batch-delete")
async def batch_delete_customers(req: CustomerDeleteRequest, current_user: dict = Depends(require_role("admin", "reseller"))):
    if not req.user_ids:
        raise HTTPException(status_code=400, detail="Vui lòng chọn ít nhất một customer")
    
    db = await get_db_connection()
    placeholders = ",".join(["?"] * len(req.user_ids))
    if current_user["role"] == "reseller":
        cur = await db.execute(f"SELECT id, username, COALESCE(linux_user, username) as linux_user, role FROM users WHERE id IN ({placeholders}) AND role = 'user' AND (parent_id = ? OR reseller_id = ?)", req.user_ids + [current_user["id"], current_user["id"]])
    else:
        cur = await db.execute(f"SELECT id, username, COALESCE(linux_user, username) as linux_user, role FROM users WHERE id IN ({placeholders}) AND role IN ('user', 'reseller')", req.user_ids)
    top_users = [dict(r) for r in await cur.fetchall()]
    users_to_del = list(top_users)
    seen_del_ids = {int(u["id"]) for u in top_users}
    for u in top_users:
        if u.get("role") == "reseller":
            c_cur = await db.execute("SELECT id, username, COALESCE(linux_user, username) as linux_user, role FROM users WHERE role = 'user' AND (parent_id = ? OR reseller_id = ?)", (u["id"], u["id"]))
            for cr in await c_cur.fetchall():
                cd = dict(cr)
                if int(cd["id"]) not in seen_del_ids:
                    seen_del_ids.add(int(cd["id"]))
                    users_to_del.append(cd)

    for u in users_to_del:
        u_linux = u["linux_user"] or u["username"]
        # Lấy domains của user để dọn vhost
        d_cur = await db.execute("SELECT id, domain_name, webserver, linux_user, app_user_id FROM domains WHERE user_id = ?", (u["id"],))
        u_domains = await d_cur.fetchall()
        for d in u_domains:
            iso_u = d["linux_user"] or domain_to_linux_user(d["domain_name"])
            await run_gatekeeper("vhost", "remove", iso_u, d["domain_name"], d["webserver"])
            await db.execute("DELETE FROM users WHERE role = 'application' AND (id = ? OR linux_user = ?)", (d["app_user_id"] or -1, iso_u))
            remove_os_account(iso_u, remove_home=True)
        await db.execute("DELETE FROM users WHERE role = 'application' AND parent_id = ?", (u["id"],))
        # Xóa Linux user
        await run_gatekeeper("user", "delete", u_linux)
        remove_os_account(u_linux, remove_home=True)
        # Xóa DB
        await db.execute("DELETE FROM domains WHERE user_id = ?", (u["id"],))
        await db.execute("DELETE FROM users WHERE id = ?", (u["id"],))

    await db.commit()
    await db.close()
    return {"status": "ok", "message": f"Đã xóa thành công {len(users_to_del)} tài khoản khách hàng và dọn dẹp hệ thống."}

@router.post("/customers")
async def create_customer(req: CustomerCreate, current_user: dict = Depends(require_role("admin", "reseller"))):
    """
    Tạo tài khoản Reseller hoặc Hosting User theo phân cấp 4 tầng (admin -> reseller -> user -> application).
    """
    username = req.username.strip().lower()
    if not re.match(r"^[a-z0-9_-]{3,32}$", username):
        raise HTTPException(status_code=400, detail="Tên tài khoản không hợp lệ (3-32 ký tự, chỉ gồm a-z, 0-9, _, -)")

    system_users = {
        "root", "wpc", "nobody", "www-data", "bin", "daemon", "sys", "sync",
        "games", "man", "lp", "mail", "news", "uucp", "proxy", "backup",
        "list", "irc", "gnats", "systemd", "mysql", "mariadb", "nginx",
        "lsadm", "redis", "postfix", "dovecot", "bind", "named", "sshd", "admin"
    }
    if username in system_users:
        raise HTTPException(status_code=400, detail="Không được phép tạo tài khoản trùng với tên tài khoản hệ thống")

    target_role = normalize_role(req.role)
    if target_role not in ("user", "reseller"):
        raise HTTPException(status_code=400, detail="Role không hợp lệ (chỉ hỗ trợ reseller hoặc user)")
    if current_user["role"] == "reseller" and target_role != "user":
        raise HTTPException(status_code=403, detail="Reseller chỉ có quyền tạo tài khoản Hosting User.")

    db = await get_db_connection()
    await _ensure_user_resource_columns(db)
    cursor = await db.execute("SELECT id FROM users WHERE username = ? OR email = ?", (username, req.email.strip()))
    existing = await cursor.fetchone()
    if existing:
        await db.close()
        raise HTTPException(status_code=400, detail="Tên người dùng hoặc email đã tồn tại trong hệ thống")

    assigned_reseller_id = None
    if target_role == "reseller":
        assigned_reseller_id = None
    elif current_user["role"] == "reseller":
        assigned_reseller_id = int(current_user["id"])

    pkg_row = None
    if req.package_id:
        p_sel = await db.execute(
            "SELECT id, cpu_pct, mem_mb, disk_mb, io_weight, pids_max, max_users, max_sub_users, allow_overselling FROM packages WHERE id = ?",
            (int(req.package_id),),
        )
        pkg_fetched = await p_sel.fetchone()
        if pkg_fetched:
            pkg_row = dict(pkg_fetched)

    eff_cpu_pct = int(pkg_row["cpu_pct"]) if (pkg_row and pkg_row.get("cpu_pct") is not None) else int(req.cpu_pct)
    eff_mem_mb = int(pkg_row["mem_mb"]) if (pkg_row and pkg_row.get("mem_mb") is not None) else int(req.mem_mb)
    eff_disk_mb = int(pkg_row["disk_mb"]) if (pkg_row and pkg_row.get("disk_mb") is not None) else int(req.disk_mb)
    eff_io_weight = int(pkg_row["io_weight"]) if (pkg_row and pkg_row.get("io_weight") is not None) else 100
    eff_pids_max = int(pkg_row["pids_max"]) if (pkg_row and pkg_row.get("pids_max") is not None) else 100
    if req.allow_overselling is not None:
        oversell_val = 1 if req.allow_overselling else 0
    elif pkg_row and pkg_row.get("allow_overselling") is not None:
        oversell_val = 1 if int(pkg_row["allow_overselling"]) else 0
    else:
        oversell_val = 1
    eff_max_users = req.max_users
    if eff_max_users is None and pkg_row:
        pkg_mu = pkg_row.get("max_users") if pkg_row.get("max_users") is not None else pkg_row.get("max_sub_users")
        if pkg_mu is not None:
            eff_max_users = int(pkg_mu)

    if assigned_reseller_id:
        ok_alloc, alloc_msg = await validate_reseller_allocation(
            db,
            assigned_reseller_id,
            add_users=1,
            add_cpu_pct=eff_cpu_pct,
            add_mem_mb=eff_mem_mb,
            add_disk_mb=eff_disk_mb,
        )
        if not ok_alloc:
            await db.close()
            raise HTTPException(status_code=400, detail=alloc_msg)

    taken_cur = await db.execute("SELECT username, linux_user FROM users")
    taken_rows = await taken_cur.fetchall()
    taken_set = {str(r[1]).lower() for r in taken_rows if r[1]}
    existing_usernames = {str(r[0]).lower() for r in taken_rows if r[0]}
    linux_u = allocate_unique_linux_username(username, taken_set)
    taken_set.add(linux_u.lower())

    # Gọi C gatekeeper: user create <linux_u> <disk_mb> (nologin shell cho reseller & user theo chính sách B)
    res = await run_gatekeeper("user", "create", linux_u, str(eff_disk_mb))
    if res.get("status") == "error":
        await db.close()
        raise HTTPException(status_code=400, detail=res.get("message", "Không thể tạo tài khoản Linux hệ thống"))

    try:
        pwd_hash = get_password_hash(req.password)
        package_id = pkg_row["id"] if pkg_row else req.package_id
        if not package_id:
            pkg_type = "reseller" if target_role == "reseller" else "user"
            pkg_cur = await db.execute("SELECT id FROM packages WHERE package_type = ? ORDER BY id ASC LIMIT 1", (pkg_type,))
            pkg = await pkg_cur.fetchone()
            if not pkg:
                await db.execute("""
                    INSERT INTO packages (id, owner_id, name, package_type, cpu_pct, mem_mb, disk_mb, io_weight, pids_max, max_domains, max_databases)
                    VALUES (2, 0, 'Standard Web Hosting', 'user', 100, 1024, 5120, 100, 100, 5, 5)
                """)
                await db.commit()
                package_id = 2
            else:
                package_id = pkg["id"]

        await db.execute("""
            INSERT INTO users (parent_id, reseller_id, username, linux_user, password_hash, email, role, package_id, cpu_pct, mem_mb, disk_mb, io_weight, pids_max, allow_ssh, direct_login_enabled, allow_overselling, max_users, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 1, ?, ?, 'active')
        """, (current_user["id"], assigned_reseller_id, username, linux_u, pwd_hash, req.email.strip(), target_role, package_id, eff_cpu_pct, eff_mem_mb, eff_disk_mb, eff_io_weight, eff_pids_max, oversell_val, eff_max_users))
        await db.commit()

        id_cur = await db.execute("SELECT id FROM users WHERE username = ?", (username,))
        created_user = await id_cur.fetchone()
        user_id = int(created_user["id"])
        slice_n = build_slice_name(target_role, user_id, parent_id=current_user["id"], reseller_id=assigned_reseller_id)
        if target_role == "reseller":
            await db.execute("UPDATE users SET slice_name = ?, reseller_id = ? WHERE id = ?", (slice_n, user_id, user_id))
        else:
            await db.execute("UPDATE users SET slice_name = ? WHERE id = ?", (slice_n, user_id))
        await db.commit()

        sync_os_account(linux_u, target_role, home_dir=f"/home/{linux_u}", allow_ssh=0)

        if target_role == "reseller":
            await run_gatekeeper("cgroup", "set-reseller", str(user_id), str(eff_cpu_pct), str(eff_mem_mb), str(eff_io_weight), str(eff_pids_max))
        else:
            reseller_cg_id = str(assigned_reseller_id or 0)
            await run_gatekeeper("cgroup", "set-user", reseller_cg_id, linux_u, str(eff_cpu_pct), str(eff_mem_mb), str(eff_io_weight), str(eff_pids_max))

        subscription_info = None
        if req.create_subscription and target_role == "user":
            d_name = (req.domain_name or "").strip().lower()
            if req.domain_type == "temporary" and not d_name:
                d_name = f"{username}.presspanel.local"

            if d_name:
                clean_d = allocate_unique_linux_username(domain_to_linux_user(d_name), taken_set)
                taken_set.add(clean_d.lower())
                doc_root = f"/home/{clean_d}/domains/{d_name}/public_html"
                ws = req.webserver or "ols"
                php_v = req.php_version or "8.2"
                cage_mode = "strict"
                try:
                    cm_cur = await db.execute("SELECT value FROM system_settings WHERE key = 'cage_runtime_mode' LIMIT 1")
                    cm_row = await cm_cur.fetchone()
                    if cm_row and str(cm_row["value"] or "").strip().lower() == "compat":
                        cage_mode = "compat"
                except Exception:
                    cage_mode = "strict"

                vhost_res = await run_gatekeeper("vhost", "add", clean_d, d_name, ws, php_v, linux_u, cage_mode)
                vhost_status = "success" if vhost_res.get("status") != "error" else "warning"

                app_uname = allocate_unique_linux_username(f"app_{clean_d}", existing_usernames)
                existing_usernames.add(app_uname.lower())
                app_pwd_hash = get_password_hash(req.password)
                await db.execute("""
                    INSERT INTO users (parent_id, reseller_id, username, linux_user, password_hash, email, role, package_id, cpu_pct, mem_mb, disk_mb, io_weight, pids_max, allow_ssh, direct_login_enabled, status)
                    VALUES (?, ?, ?, ?, ?, ?, 'application', ?, ?, ?, ?, 100, 100, 1, 0, 'active')
                """, (user_id, assigned_reseller_id, app_uname, clean_d, app_pwd_hash, f"{clean_d}@app.presspanel.local", package_id, eff_cpu_pct, eff_mem_mb, eff_disk_mb))
                await db.commit()
                app_id_cur = await db.execute("SELECT id FROM users WHERE username = ?", (app_uname,))
                app_row = await app_id_cur.fetchone()
                app_uid = int(app_row["id"]) if app_row else None
                if app_uid:
                    app_slice = build_slice_name("application", app_uid, parent_id=user_id, reseller_id=assigned_reseller_id)
                    await db.execute("UPDATE users SET slice_name = ? WHERE id = ?", (app_slice, app_uid))
                    await db.commit()
                sync_os_account(clean_d, "application", home_dir=f"/home/{clean_d}", allow_ssh=1)

                res_cg = str(assigned_reseller_id or 0)
                await run_gatekeeper("cgroup", "set-app", res_cg, linux_u, clean_d, str(eff_cpu_pct), str(eff_mem_mb), "100", "100")

                try:
                    await db.execute("""
                        INSERT INTO domains (user_id, reseller_id, app_user_id, domain_name, document_root, webserver, php_version, linux_user)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """, (user_id, assigned_reseller_id, app_uid, d_name, doc_root, ws, php_v, clean_d))
                    await db.commit()
                except Exception:
                    pass

                wp_installed = False
                if req.install_wp:
                    wp_res = await run_gatekeeper("wp", "install", clean_d, d_name)
                    wp_installed = (wp_res.get("status") != "error")

                subscription_info = {
                    "domain_name": d_name,
                    "isolated_user": clean_d,
                    "webserver": ws,
                    "php_version": php_v,
                    "vhost_status": vhost_status,
                    "wordpress_installed": wp_installed
                }

    except HTTPException:
        await db.close()
        raise
    except Exception as e:
        await db.close()
        raise HTTPException(status_code=500, detail=f"Lỗi lưu trữ cơ sở dữ liệu: {str(e)}")

    await db.close()
    return {
        "status": "success",
        "message": f"Tạo {target_role.capitalize()} '{username}'" + (f" kèm Subscription ({subscription_info['domain_name']})" if subscription_info else "") + " thành công!",
        "customer": {
            "id": user_id,
            "username": username,
            "linux_user": linux_u,
            "slice_name": slice_n,
            "email": req.email.strip(),
            "role": target_role,
            "reseller_id": assigned_reseller_id,
            "disk_mb": req.disk_mb,
            "cpu_pct": req.cpu_pct,
            "mem_mb": req.mem_mb,
            "subscription": subscription_info
        }
    }

@router.post("/{user_id}/impersonate")
async def impersonate_customer(user_id: int, current_user: dict = Depends(require_role("admin", "reseller"))):
    """
    Chức năng Login As User (Impersonation):
    Admin hoặc Reseller có thể đăng nhập vào tài khoản của Customer để cấu hình website, WordPress, v.v.
    Trả về JWT access_token của Customer đó.
    """
    db = await get_db_connection()
    await _ensure_user_resource_columns(db)
    cursor = await db.execute("SELECT id, username, email, role, parent_id, reseller_id, status, COALESCE(token_version, 1) as token_version FROM users WHERE id = ?", (user_id,))
    target_user = await cursor.fetchone()
    await db.close()

    if not target_user:
        raise HTTPException(status_code=404, detail="Không tìm thấy Customer này")

    if target_user["role"] == "admin":
        raise HTTPException(status_code=400, detail="Không thể Login As vào một tài khoản Admin khác")

    if current_user["role"] == "reseller":
        is_owned = (target_user["parent_id"] == current_user["id"] or target_user["reseller_id"] == current_user["id"])
        if target_user["role"] != "user" or not is_owned:
            raise HTTPException(status_code=403, detail="Bạn chỉ có thể Login As vào Hosting User do bạn trực tiếp quản lý")

    # Tạo JWT access_token đại diện cho target_user
    impersonate_token = create_access_token(
        subject=target_user["id"],
        role=target_user["role"],
        parent_id=target_user["parent_id"],
        tv=target_user["token_version"]
    )

    return {
        "status": "success",
        "impersonated": True,
        "access_token": impersonate_token,
        "token_type": "bearer",
        "customer": {
            "id": target_user["id"],
            "username": target_user["username"],
            "email": target_user["email"],
            "role": target_user["role"],
            "reseller_id": target_user["reseller_id"]
        }
    }

@router.put("/{user_id}/plan")
async def change_customer_plan(user_id: int, req: CustomerChangePlan, current_user: dict = Depends(require_role("admin", "reseller"))):
    """
    Đổi Service Plan (gói hosting) cho Hosting User / Reseller:
    - Cập nhật database (package_id, disk_mb, cpu_pct, mem_mb, overselling/max_users).
    - Áp dụng ngay hạn mức Cgroup v2 (CPUQuota, MemoryMax) cho user và các isolated web users con.
    - Áp dụng ngay Disk Quota cho user Linux.
    """
    db = await get_db_connection()
    await _ensure_user_resource_columns(db)
    cursor = await db.execute("SELECT id, username, linux_user, parent_id, reseller_id, role, package_id FROM users WHERE id = ?", (user_id,))
    target_user = await cursor.fetchone()

    if not target_user:
        await db.close()
        raise HTTPException(status_code=404, detail="Không tìm thấy tài khoản")

    if current_user["role"] == "reseller":
        if target_user["id"] == current_user["id"] or target_user["role"] != "user" or (
            target_user["parent_id"] != current_user["id"] and target_user["reseller_id"] != current_user["id"]
        ):
            await db.close()
            raise HTTPException(status_code=403, detail="Bạn chỉ có thể đổi plan cho user con do bạn quản lý")

    # Lấy thông tin package mới
    pkg_cur = await db.execute(
        "SELECT id, name, package_type, cpu_pct, mem_mb, disk_mb, max_domains, max_databases, max_sub_users, max_users, allow_overselling, io_weight, pids_max, io_mbps, iops_limit, max_inodes FROM packages WHERE id = ?",
        (req.package_id,)
    )
    pkg = await pkg_cur.fetchone()
    if not pkg:
        await db.close()
        raise HTTPException(status_code=404, detail="Không tìm thấy Service Plan đã chọn")
    if current_user["role"] == "reseller" and pkg["package_type"] == "reseller":
        await db.close()
        raise HTTPException(status_code=403, detail="Reseller không được phép gán gói Reseller")

    if not req.overwrite_custom:
        # Chỉ gán lại tên gói, giữ nguyên toàn bộ thông số CPU/RAM/Disk... đã cấu hình thủ công
        await db.execute("UPDATE users SET package_id = ? WHERE id = ?", (pkg["id"], user_id))
        await db.commit()
        await db.close()
        return {
            "status": "ok",
            "message": f"Đã gán gói '{pkg['name']}' cho {target_user['username']} (giữ nguyên thông số đã cấu hình thủ công)."
        }

    eff_reseller_id = target_user["reseller_id"] or (current_user["id"] if current_user["role"] == "reseller" else None)
    if target_user["role"] == "user" and eff_reseller_id:
        ok_alloc, alloc_msg = await validate_reseller_allocation(
            db,
            int(eff_reseller_id),
            exclude_user_id=user_id,
            add_cpu_pct=int(pkg["cpu_pct"]),
            add_mem_mb=int(pkg["mem_mb"]),
            add_disk_mb=int(pkg["disk_mb"]),
        )
        if not ok_alloc:
            await db.close()
            raise HTTPException(status_code=400, detail=alloc_msg)

    # Mặc định (overwrite_custom=True): Ghi đè thông số vào users table theo gói mới
    if target_user["role"] == "reseller":
        pkg_oversell = 1 if (pkg["allow_overselling"] is None or int(pkg["allow_overselling"]) == 1) else 0
        pkg_max_users = int(pkg["max_users"] if pkg["max_users"] is not None else (pkg["max_sub_users"] or 0))
        await db.execute("""
            UPDATE users 
            SET package_id = ?, disk_mb = ?, cpu_pct = ?, mem_mb = ?,
                io_weight = ?, pids_max = ?, io_mbps = ?, iops_limit = ?, inode_limit = ?,
                allow_overselling = ?, max_users = ?, allow_ssh = 0
            WHERE id = ?
        """, (
            pkg["id"], pkg["disk_mb"], pkg["cpu_pct"], pkg["mem_mb"],
            pkg["io_weight"] or 100, pkg["pids_max"] or 100,
            pkg["io_mbps"] if pkg["io_mbps"] is not None else 50,
            pkg["iops_limit"] if pkg["iops_limit"] is not None else 2000,
            pkg["max_inodes"] if pkg["max_inodes"] is not None else 250000,
            pkg_oversell, pkg_max_users, user_id
        ))
    else:
        await db.execute("""
            UPDATE users 
            SET package_id = ?, disk_mb = ?, cpu_pct = ?, mem_mb = ?,
                io_weight = ?, pids_max = ?, io_mbps = ?, iops_limit = ?, inode_limit = ?, allow_ssh = 0
            WHERE id = ?
        """, (
            pkg["id"], pkg["disk_mb"], pkg["cpu_pct"], pkg["mem_mb"],
            pkg["io_weight"] or 100, pkg["pids_max"] or 100,
            pkg["io_mbps"] if pkg["io_mbps"] is not None else 50,
            pkg["iops_limit"] if pkg["iops_limit"] is not None else 2000,
            pkg["max_inodes"] if pkg["max_inodes"] is not None else 250000,
            user_id
        ))
    await db.commit()

    linux_u = target_user["linux_user"] or target_user["username"]
    try:
        await run_gatekeeper("user", "set-shell", linux_u, target_user["role"] or "user", "0")
    except Exception as se:
        print(f"Warning: Failed to reset login shell for {linux_u}: {se}")

    # 1. Cgroup v2 + Systemd User Slice (áp dụng ngay hạn mức mới)
    try:
        if target_user["role"] == "reseller":
            await run_gatekeeper("cgroup", "set-reseller", str(user_id), str(pkg["cpu_pct"]), str(pkg["mem_mb"]), "100", "100")
        else:
            reseller_cg_id = str(target_user["reseller_id"] or 0)
            await run_gatekeeper("cgroup", "set-user", reseller_cg_id, linux_u, str(pkg["cpu_pct"]), str(pkg["mem_mb"]), "100", "100")
    except Exception as e:
        print(f"Warning: Failed to update cgroup for {linux_u}: {e}")

    # 2. Disk Quota
    try:
        await run_gatekeeper("user", "set-quota", linux_u, str(pkg["disk_mb"]))
    except Exception as e:
        print(f"Warning: Failed to update quota for {linux_u}: {e}")

    # 3. Đồng bộ Cgroup gom toàn bộ website con vào Cgroup trần của Hosting User
    dom_cur = await db.execute("SELECT domain_name, linux_user FROM domains WHERE user_id = ?", (user_id,))
    domains = await dom_cur.fetchall()
    for d in domains:
        clean_d = d["linux_user"] or re.sub(r"[^a-z0-9]", "", d["domain_name"])[:30]
        if clean_d and clean_d != linux_u:
            try:
                await run_gatekeeper("cgroup", "attach-child", linux_u, clean_d)
            except Exception:
                pass
    try:
        await run_gatekeeper("cgroup", "sync", linux_u)
    except Exception:
        pass

    await db.close()
    return {
        "status": "success",
        "message": f"Đã chuyển Hosting User '{target_user['username']}' sang gói '{pkg['name']}' thành công!",
        "package": {
            "id": pkg["id"],
            "name": pkg["name"],
            "disk_mb": pkg["disk_mb"],
            "cpu_pct": pkg["cpu_pct"],
            "mem_mb": pkg["mem_mb"]
        }
    }

# ==========================================
# SERVICE PLANS (PACKAGES MANAGEMENT)
# ==========================================
class PlanCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=64)
    package_type: str = Field("user", pattern="^(user|reseller)$")
    plan_type: str = Field("user", pattern="^(reseller|user|website)$")
    allow_overselling: bool = True
    max_users: int = Field(0, ge=0, le=10000)
    disk_mb: int = Field(5120, ge=100, le=500000)
    mem_mb: int = Field(1024, ge=128, le=65536)
    cpu_pct: int = Field(100, ge=10, le=1600)
    max_domains: int = Field(10, ge=1, le=1000)
    max_databases: int = Field(10, ge=0, le=1000)
    allow_ssh: bool = False
    max_php_sites: int = Field(10, ge=0, le=1000)
    max_wp_sites: int = Field(5, ge=0, le=1000)
    max_nodejs_sites: int = Field(2, ge=0, le=1000)
    max_python_sites: int = Field(2, ge=0, le=1000)
    max_go_sites: int = Field(2, ge=0, le=1000)
    max_inodes: int = Field(250000, ge=1000, le=10000000)
    max_mysql_dbs: int = Field(10, ge=0, le=1000)
    max_mongo_dbs: int = Field(2, ge=0, le=1000)
    bandwidth_mb: int = Field(0, ge=0)
    max_ftp_accounts: int = Field(5, ge=0, le=1000)
    rate_limit: str = Field("0", max_length=32)
    io_mbps: int = Field(50, ge=1, le=5000)
    iops_limit: int = Field(2000, ge=50, le=500000)
    mysql_max_user_connections: int = Field(25, ge=2, le=500)
    mysql_max_queries_per_hour: int = Field(0, ge=0, le=10000000)
    mysql_max_updates_per_hour: int = Field(0, ge=0, le=10000000)
    mysql_max_connections_per_hour: int = Field(0, ge=0, le=1000000)
    mysql_max_statement_time: int = Field(15, ge=1, le=3600)

class PlanUpdate(BaseModel):
    name: Optional[str] = None
    package_type: Optional[str] = None
    plan_type: Optional[str] = None
    allow_overselling: Optional[bool] = None
    max_users: Optional[int] = Field(None, ge=0, le=10000)
    disk_mb: Optional[int] = None
    mem_mb: Optional[int] = None
    cpu_pct: Optional[int] = None
    max_domains: Optional[int] = None
    max_databases: Optional[int] = None
    allow_ssh: Optional[bool] = None
    max_php_sites: Optional[int] = None
    max_wp_sites: Optional[int] = None
    max_nodejs_sites: Optional[int] = None
    max_python_sites: Optional[int] = None
    max_go_sites: Optional[int] = None
    max_inodes: Optional[int] = None
    max_mysql_dbs: Optional[int] = None
    max_mongo_dbs: Optional[int] = None
    bandwidth_mb: Optional[int] = None
    max_ftp_accounts: Optional[int] = None
    rate_limit: Optional[str] = None
    io_mbps: Optional[int] = None
    iops_limit: Optional[int] = None
    mysql_max_user_connections: Optional[int] = None
    mysql_max_queries_per_hour: Optional[int] = None
    mysql_max_updates_per_hour: Optional[int] = None
    mysql_max_connections_per_hour: Optional[int] = None
    mysql_max_statement_time: Optional[int] = None

@router.get("/plans")
async def list_service_plans(
    plan_type: Optional[str] = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Lấy danh sách các gói dịch vụ (Service Plans)
    - Admin: Xem tất cả gói (hoặc lọc theo plan_type)
    - Reseller: Xem gói cấp cho Hosting User (package_type='user') và Website Plan
    - Hosting User / Application: Chỉ xem Website Plan (plan_type='website')
    """
    db = await get_db_connection()
    await _ensure_user_resource_columns(db)
    query = """
        SELECT p.*, 
               (CASE WHEN p.plan_type = 'website' 
                     THEN (SELECT COUNT(*) FROM domains d WHERE d.package_id = p.id)
                     ELSE (SELECT COUNT(*) FROM users u WHERE u.package_id = p.id)
                END) as subscriber_count
        FROM packages p
    """
    params = []
    role = (current_user.get("role") or "user").lower()
    if (role in ("user", "application") or current_user.get("web_domain_id")) and current_user.get("username") != "admin":
        query += " WHERE p.plan_type = 'website' AND (p.owner_id = ? OR p.owner_id = 0)"
        params.append(current_user["id"])
    elif role == "reseller":
        query += " WHERE (p.owner_id = ? OR p.owner_id = 0) AND (p.plan_type = 'website' OR (p.plan_type = 'user' AND COALESCE(p.package_type, 'user') = 'user'))"
        params.append(current_user["id"])
        if plan_type in ("user", "website"):
            query += " AND p.plan_type = ?"
            params.append(plan_type)
    elif role == "admin":
        if plan_type in ("reseller", "user", "website"):
            query += " WHERE p.plan_type = ?"
            params.append(plan_type)
    elif plan_type in ("reseller", "user", "website"):
        query += " WHERE p.plan_type = ?"
        params.append(plan_type)
        
    query += " ORDER BY p.id ASC"
    cursor = await db.execute(query, params)
    rows = await cursor.fetchall()
    plans = [dict(r) for r in rows]
    await db.close()
    return plans

@router.post("/plans")
async def create_service_plan(req: PlanCreate, current_user: dict = Depends(require_role("admin", "reseller", "user"))):
    """
    Tạo gói dịch vụ (Service Plan) mới
    - Admin: Tạo Reseller Plan hoặc Hosting User Plan hoặc Website Plan
    - Reseller: Tạo Hosting User Plan hoặc Website Plan
    - Hosting User: Tạo Website Plan
    """
    db = await get_db_connection()
    await _ensure_user_resource_columns(db)
    try:
        role = (current_user.get("role") or "user").lower()
        is_admin_actor = (role == "admin" or current_user.get("username") == "admin")
        if is_admin_actor:
            actual_plan_type = req.plan_type if req.plan_type in ("reseller", "user", "website") else "user"
            actual_pkg_type = "reseller" if actual_plan_type == "reseller" else (req.package_type if req.package_type in ("reseller", "user") else "user")
        elif role == "reseller":
            actual_plan_type = req.plan_type if req.plan_type in ("user", "website") else "user"
            actual_pkg_type = "user"
        else:
            actual_plan_type = "website"
            actual_pkg_type = "user"

        actual_max_domains = 1 if actual_plan_type == "website" else req.max_domains
        eff_ssh = (1 if req.allow_ssh else 0) if actual_plan_type == "website" else 0
        oversell_int = 1 if req.allow_overselling else 0
        max_users_int = int(req.max_users or 0)

        if current_user.get("web_domain_id"):
            raise HTTPException(status_code=403, detail="Web Application user cannot create service plans")
        if not is_admin_actor:
            if role == "reseller":
                r_cur = await db.execute("SELECT COALESCE(allow_overselling, 1) as ao, COALESCE(disk_mb, 5120) as disk_mb, COALESCE(mem_mb, 1024) as mem_mb, COALESCE(cpu_pct, 100) as cpu_pct FROM users WHERE id = ?", (current_user["id"],))
                r_row = await r_cur.fetchone()
                reseller_oversell = int(r_row["ao"] if r_row and r_row["ao"] is not None else 1) == 1
                if not reseller_oversell:
                    oversell_int = 0
                    max_d = int(r_row["disk_mb"] if r_row else (current_user.get("disk_mb") or 5120))
                    max_m = int(r_row["mem_mb"] if r_row else (current_user.get("mem_mb") or 1024))
                    max_c = int(r_row["cpu_pct"] if r_row else (current_user.get("cpu_pct") or 100))
                    if req.disk_mb > max_d:
                        raise HTTPException(status_code=400, detail=f"Dung lượng gói ({req.disk_mb}MB) vượt quá hạn mức Reseller của bạn ({max_d}MB)")
                    if req.mem_mb > max_m:
                        raise HTTPException(status_code=400, detail=f"RAM gói ({req.mem_mb}MB) vượt quá hạn mức Reseller của bạn ({max_m}MB)")
                    if req.cpu_pct > max_c:
                        raise HTTPException(status_code=400, detail=f"CPU gói ({req.cpu_pct}%) vượt quá hạn mức Reseller của bạn ({max_c}%)")
            else:
                u_cur = await db.execute("SELECT COALESCE(disk_mb, 5120) as disk_mb, COALESCE(mem_mb, 1024) as mem_mb, COALESCE(cpu_pct, 100) as cpu_pct FROM users WHERE id = ?", (current_user["id"],))
                u_row = await u_cur.fetchone()
                max_d = int(u_row["disk_mb"] if u_row else (current_user.get("disk_mb") or 5120))
                max_m = int(u_row["mem_mb"] if u_row else (current_user.get("mem_mb") or 1024))
                max_c = int(u_row["cpu_pct"] if u_row else (current_user.get("cpu_pct") or 100))
                if req.disk_mb > max_d:
                    raise HTTPException(status_code=400, detail=f"Dung lượng website plan ({req.disk_mb}MB) vượt quá hạn mức User Plan của bạn ({max_d}MB)")
                if req.mem_mb > max_m:
                    raise HTTPException(status_code=400, detail=f"RAM website plan ({req.mem_mb}MB) vượt quá hạn mức User Plan của bạn ({max_m}MB)")
                if req.cpu_pct > max_c:
                    raise HTTPException(status_code=400, detail=f"CPU website plan ({req.cpu_pct}%) vượt quá hạn mức User Plan của bạn ({max_c}%)")

        await db.execute("""
            INSERT INTO packages (
                owner_id, name, package_type, plan_type, allow_overselling, max_users, max_sub_users,
                cpu_pct, mem_mb, disk_mb, io_weight, pids_max, max_domains, max_databases, allow_ssh,
                max_php_sites, max_wp_sites, max_nodejs_sites, max_python_sites, max_go_sites,
                max_inodes, max_mysql_dbs, max_mongo_dbs, bandwidth_mb, max_ftp_accounts, rate_limit, io_mbps, iops_limit,
                mysql_max_user_connections, mysql_max_queries_per_hour, mysql_max_updates_per_hour, mysql_max_connections_per_hour, mysql_max_statement_time
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 100, 100, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            current_user["id"], req.name, actual_pkg_type, actual_plan_type, oversell_int, max_users_int, max_users_int,
            req.cpu_pct, req.mem_mb, req.disk_mb,
            actual_max_domains, req.max_databases, eff_ssh,
            req.max_php_sites, req.max_wp_sites, req.max_nodejs_sites, req.max_python_sites, req.max_go_sites,
            req.max_inodes, req.max_mysql_dbs, req.max_mongo_dbs, req.bandwidth_mb, req.max_ftp_accounts,
            (req.rate_limit or "0").strip(), req.io_mbps, req.iops_limit,
            req.mysql_max_user_connections, req.mysql_max_queries_per_hour, req.mysql_max_updates_per_hour, req.mysql_max_connections_per_hour, req.mysql_max_statement_time
        ))
        await db.commit()
    except HTTPException:
        await db.close()
        raise
    except Exception as e:
        await db.close()
        raise HTTPException(status_code=400, detail=f"Không thể tạo gói: {str(e)}")
    
    await db.close()
    return {"status": "ok", "message": f"Tạo gói dịch vụ '{req.name}' thành công!"}

@router.put("/plans/{plan_id}")
async def update_service_plan(plan_id: int, req: PlanUpdate, current_user: dict = Depends(require_role("admin", "reseller", "user"))):
    """Cập nhật thông tin chi tiết và hạn mức gói dịch vụ"""
    db = await get_db_connection()
    await _ensure_user_resource_columns(db)
    cursor = await db.execute("SELECT * FROM packages WHERE id = ?", (plan_id,))
    plan = await cursor.fetchone()
    if not plan:
        await db.close()
        raise HTTPException(status_code=404, detail="Không tìm thấy gói dịch vụ")

    if current_user.get("web_domain_id"):
        await db.close()
        raise HTTPException(status_code=403, detail="Web Application user cannot modify service plans")
    if current_user["role"] != "admin" and plan["owner_id"] != current_user["id"]:
        await db.close()
        raise HTTPException(status_code=403, detail="Bạn chỉ có thể chỉnh sửa gói do bạn tạo ra")
    if current_user["role"] != "admin":
        if current_user["role"] == "reseller":
            r_cur = await db.execute("SELECT COALESCE(allow_overselling, 1) as ao, COALESCE(disk_mb, 5120) as disk_mb, COALESCE(mem_mb, 1024) as mem_mb, COALESCE(cpu_pct, 100) as cpu_pct FROM users WHERE id = ?", (current_user["id"],))
            r_row = await r_cur.fetchone()
            if int(r_row["ao"] if r_row and r_row["ao"] is not None else 1) != 1:
                if req.allow_overselling:
                    await db.close()
                    raise HTTPException(status_code=400, detail="Overselling is not allowed for your reseller account")
                max_d = int(r_row["disk_mb"] if r_row else 5120)
                max_m = int(r_row["mem_mb"] if r_row else 1024)
                max_c = int(r_row["cpu_pct"] if r_row else 100)
                if req.disk_mb is not None and req.disk_mb > max_d:
                    await db.close()
                    raise HTTPException(status_code=400, detail="Disk quota exceeds reseller limit")
                if req.mem_mb is not None and req.mem_mb > max_m:
                    await db.close()
                    raise HTTPException(status_code=400, detail="Memory quota exceeds reseller limit")
                if req.cpu_pct is not None and req.cpu_pct > max_c:
                    await db.close()
                    raise HTTPException(status_code=400, detail="CPU quota exceeds reseller limit")
        else:
            u_cur = await db.execute("SELECT COALESCE(disk_mb, 5120) as disk_mb, COALESCE(mem_mb, 1024) as mem_mb, COALESCE(cpu_pct, 100) as cpu_pct FROM users WHERE id = ?", (current_user["id"],))
            u_row = await u_cur.fetchone()
            max_d = int(u_row["disk_mb"] if u_row else 5120)
            max_m = int(u_row["mem_mb"] if u_row else 1024)
            max_c = int(u_row["cpu_pct"] if u_row else 100)
            if req.disk_mb is not None and req.disk_mb > max_d:
                await db.close()
                raise HTTPException(status_code=400, detail="Disk quota exceeds user limit")
            if req.mem_mb is not None and req.mem_mb > max_m:
                await db.close()
                raise HTTPException(status_code=400, detail="Memory quota exceeds user limit")
            if req.cpu_pct is not None and req.cpu_pct > max_c:
                await db.close()
                raise HTTPException(status_code=400, detail="CPU quota exceeds user limit")

    updates = []
    params = []
    eff_plan_type = plan["plan_type"] if "plan_type" in plan.keys() and plan["plan_type"] else "user"
    if req.name is not None:
        updates.append("name = ?")
        params.append(req.name)
    if req.package_type is not None and current_user["role"] == "admin" and req.package_type in ("reseller", "user"):
        updates.append("package_type = ?")
        params.append(req.package_type)
    if req.plan_type is not None and current_user["role"] == "admin" and req.plan_type in ("reseller", "user", "website"):
        eff_plan_type = req.plan_type
        updates.append("plan_type = ?")
        params.append(req.plan_type)
        if req.plan_type == "reseller":
            updates.append("package_type = ?")
            params.append("reseller")
        elif req.plan_type == "website":
            updates.append("max_domains = 1")
            updates.append("allow_ssh = 0")
    if req.allow_overselling is not None:
        updates.append("allow_overselling = ?")
        params.append(1 if req.allow_overselling else 0)
    if req.max_users is not None:
        updates.append("max_users = ?")
        params.append(int(req.max_users))
        updates.append("max_sub_users = ?")
        params.append(int(req.max_users))
    if req.disk_mb is not None:
        updates.append("disk_mb = ?")
        params.append(req.disk_mb)
    if req.mem_mb is not None:
        updates.append("mem_mb = ?")
        params.append(req.mem_mb)
    if req.cpu_pct is not None:
        updates.append("cpu_pct = ?")
        params.append(req.cpu_pct)
    if req.max_domains is not None:
        if plan["plan_type"] != "website":
            updates.append("max_domains = ?")
            params.append(req.max_domains)
    if req.max_databases is not None:
        updates.append("max_databases = ?")
        params.append(req.max_databases)
    if req.allow_ssh is not None:
        updates.append("allow_ssh = ?")
        params.append((1 if req.allow_ssh else 0) if eff_plan_type == "website" else 0)
    elif eff_plan_type != "website":
        updates.append("allow_ssh = 0")
    if req.max_php_sites is not None:
        updates.append("max_php_sites = ?")
        params.append(req.max_php_sites)
    if req.max_wp_sites is not None:
        updates.append("max_wp_sites = ?")
        params.append(req.max_wp_sites)
    if req.max_nodejs_sites is not None:
        updates.append("max_nodejs_sites = ?")
        params.append(req.max_nodejs_sites)
    if req.max_python_sites is not None:
        updates.append("max_python_sites = ?")
        params.append(req.max_python_sites)
    if req.max_go_sites is not None:
        updates.append("max_go_sites = ?")
        params.append(req.max_go_sites)
    if req.max_inodes is not None:
        updates.append("max_inodes = ?")
        params.append(req.max_inodes)
    if req.max_mysql_dbs is not None:
        updates.append("max_mysql_dbs = ?")
        params.append(req.max_mysql_dbs)
    if req.max_mongo_dbs is not None:
        updates.append("max_mongo_dbs = ?")
        params.append(req.max_mongo_dbs)
    if req.bandwidth_mb is not None:
        updates.append("bandwidth_mb = ?")
        params.append(req.bandwidth_mb)
    if req.max_ftp_accounts is not None:
        updates.append("max_ftp_accounts = ?")
        params.append(req.max_ftp_accounts)
    if req.rate_limit is not None:
        updates.append("rate_limit = ?")
        params.append(req.rate_limit.strip() or "0")
    if req.io_mbps is not None:
        updates.append("io_mbps = ?")
        params.append(req.io_mbps)
    if req.iops_limit is not None:
        updates.append("iops_limit = ?")
        params.append(req.iops_limit)
    if req.mysql_max_user_connections is not None:
        updates.append("mysql_max_user_connections = ?")
        params.append(req.mysql_max_user_connections)
    if req.mysql_max_queries_per_hour is not None:
        updates.append("mysql_max_queries_per_hour = ?")
        params.append(req.mysql_max_queries_per_hour)
    if req.mysql_max_updates_per_hour is not None:
        updates.append("mysql_max_updates_per_hour = ?")
        params.append(req.mysql_max_updates_per_hour)
    if req.mysql_max_connections_per_hour is not None:
        updates.append("mysql_max_connections_per_hour = ?")
        params.append(req.mysql_max_connections_per_hour)
    if req.mysql_max_statement_time is not None:
        updates.append("mysql_max_statement_time = ?")
        params.append(req.mysql_max_statement_time)

    if updates:
        params.append(plan_id)
        await db.execute(f"UPDATE packages SET {', '.join(updates)} WHERE id = ?", params)
        await db.commit()

        # Tự động đồng bộ Rate Limit vào Nginx VirtualHost của các website đang dùng gói này
        if req.rate_limit is not None:
            clean_rate = req.rate_limit.strip() or "0"
            try:
                # 1. Đồng bộ giá trị rate_limit vào bảng domains cho tất cả các domain thuộc gói này
                await db.execute("UPDATE domains SET rate_limit = ? WHERE package_id = ?", (clean_rate, plan_id))
                await db.commit()

                # 2. Cập nhật VirtualHost Nginx của các domain tương ứng
                dom_cur = await db.execute("SELECT domain_name FROM domains WHERE package_id = ? AND webserver = 'nginx'", (plan_id,))
                dom_rows = await dom_cur.fetchall()
                reloaded = False
                for d_row in dom_rows:
                    if sync_nginx_vhost_rate_limit(d_row["domain_name"], clean_rate):
                        reloaded = True
                if reloaded:
                    reload_nginx_service()
            except Exception as e:
                print(f"Warning: Failed to sync nginx rate limit for plan {plan_id}: {e}")

    await db.close()
    return {"status": "ok", "message": "Đã cập nhật gói dịch vụ thành công!"}

@router.delete("/plans/{plan_id}")
async def delete_service_plan(plan_id: int, current_user: dict = Depends(require_role("admin", "reseller", "user"))):
    """Xóa gói dịch vụ (chỉ xóa khi không có user hay website nào đang sử dụng)"""
    db = await get_db_connection()
    cursor = await db.execute("SELECT * FROM packages WHERE id = ?", (plan_id,))
    plan = await cursor.fetchone()
    if not plan:
        await db.close()
        raise HTTPException(status_code=404, detail="Không tìm thấy gói dịch vụ")

    if current_user.get("web_domain_id"):
        await db.close()
        raise HTTPException(status_code=403, detail="Web Application user cannot delete service plans")
    if current_user["role"] != "admin" and plan["owner_id"] != current_user["id"]:
        await db.close()
        raise HTTPException(status_code=403, detail="Bạn chỉ có thể xóa gói do bạn tạo ra")

    # Kiểm tra ràng buộc xem có user hay website nào đang sử dụng không
    u_chk = await db.execute("SELECT COUNT(*) FROM users WHERE package_id = ?", (plan_id,))
    u_cnt = (await u_chk.fetchone())[0]
    d_chk = await db.execute("SELECT COUNT(*) FROM domains WHERE package_id = ?", (plan_id,))
    d_cnt = (await d_chk.fetchone())[0]

    if u_cnt > 0 or d_cnt > 0:
        await db.close()
        raise HTTPException(status_code=400, detail=f"Không thể xóa gói này vì đang có {u_cnt} user và {d_cnt} website đang sử dụng.")

    await db.execute("DELETE FROM packages WHERE id = ?", (plan_id,))
    await db.commit()
    await db.close()
    return {"status": "ok", "message": f"Đã xóa gói '{plan['name']}' thành công!"}

# ==========================================
# USER PROFILE & SECURITY MANAGEMENT
# ==========================================

class ProfileUpdateRequest(BaseModel):
    full_name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None

class PasswordChangeRequest(BaseModel):
    current_password: str
    new_password: str
    confirm_password: str

class CustomerAdminEditRequest(BaseModel):
    full_name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    password: Optional[str] = None
    status: Optional[str] = None
    package_id: Optional[int] = None
    cpu_pct: Optional[int] = Field(None, ge=10, le=12800)
    mem_mb: Optional[int] = Field(None, ge=128, le=524288)
    disk_mb: Optional[int] = Field(None, ge=100, le=5000000)
    io_weight: Optional[int] = Field(None, ge=10, le=1000)
    pids_max: Optional[int] = Field(None, ge=20, le=50000)
    io_mbps: Optional[int] = Field(None, ge=1, le=5000)
    iops_limit: Optional[int] = Field(None, ge=50, le=500000)
    inode_limit: Optional[int] = Field(None, ge=1000, le=10000000)
    mysql_max_user_connections: Optional[int] = Field(None, ge=2, le=500)
    mysql_max_queries_per_hour: Optional[int] = Field(None, ge=0, le=10000000)
    mysql_max_updates_per_hour: Optional[int] = Field(None, ge=0, le=10000000)
    mysql_max_connections_per_hour: Optional[int] = Field(None, ge=0, le=1000000)
    mysql_max_statement_time: Optional[int] = Field(None, ge=1, le=3600)
    max_domains: Optional[int] = Field(None, ge=1, le=1000)
    max_databases: Optional[int] = Field(None, ge=0, le=1000)
    allow_overselling: Optional[bool] = None
    max_users: Optional[int] = Field(None, ge=0, le=10000)
    allow_ssh: Optional[bool] = None
    rate_limit: Optional[str] = None

@router.get("/profile")
async def get_user_profile(current_user: dict = Depends(get_current_user)):
    """Lấy thông tin hồ sơ cá nhân và hạn mức tài nguyên của tài khoản hiện tại"""
    db = await get_db_connection()
    await _ensure_user_resource_columns(db)
    try:
        # Trường hợp 1: Đang đăng nhập dưới quyền Website User / Application (Isolated Linux User của domain)
        if current_user.get("web_domain_id") or current_user.get("role") == "application":
            domain_id = current_user.get("web_domain_id")
            if domain_id:
                d_cur = await db.execute("""
                    SELECT d.id, d.domain_name, d.document_root, d.webserver, d.php_version,
                           d.ssl_enabled, d.allow_ssh, d.created_at,
                           u.username as owner_username, u.email as owner_email, u.full_name as owner_full_name,
                           p.name as package_name, p.cpu_pct, p.mem_mb, p.disk_mb
                    FROM domains d
                    JOIN users u ON d.user_id = u.id
                    LEFT JOIN packages p ON u.package_id = p.id
                    WHERE d.id = ?
                """, (domain_id,))
            else:
                d_cur = await db.execute("""
                    SELECT d.id, d.domain_name, d.document_root, d.webserver, d.php_version,
                           d.ssl_enabled, d.allow_ssh, d.created_at,
                           u.username as owner_username, u.email as owner_email, u.full_name as owner_full_name,
                           p.name as package_name, p.cpu_pct, p.mem_mb, p.disk_mb
                    FROM domains d
                    JOIN users u ON d.user_id = u.id
                    LEFT JOIN packages p ON u.package_id = p.id
                    WHERE d.app_user_id = ?
                """, (current_user["id"],))
            d_row = await d_cur.fetchone()
            if not d_row:
                raise HTTPException(status_code=404, detail="Không tìm thấy thông tin website này")
            domain_id = d_row["id"]

            wp_cur = await db.execute("SELECT site_title, admin_user, admin_email FROM wp_instances WHERE domain_id = ?", (domain_id,))
            wp_row = await wp_cur.fetchone()

            clean_d = re.sub(r"^(https?://)?(www\.)?", "", (d_row["domain_name"] or "").strip().lower())
            clean_u = re.sub(r"[^a-z0-9]", "", clean_d)[:30] or "webuser"
            web_username = current_user.get("username") or clean_u

            # Tính dung lượng thực tế
            disk_used_mb = 0
            target_dir = f"/home/{web_username}"
            if os.path.isdir(target_dir):
                try:
                    import subprocess
                    p = subprocess.run(["du", "-sm", target_dir], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=2)
                    if p.returncode == 0 and p.stdout:
                        disk_used_mb = int(p.stdout.strip().split()[0])
                except Exception:
                    pass
            elif d_row["document_root"] and os.path.isdir(d_row["document_root"]):
                try:
                    import subprocess
                    p = subprocess.run(["du", "-sm", d_row["document_root"]], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=2)
                    if p.returncode == 0 and p.stdout:
                        disk_used_mb = int(p.stdout.strip().split()[0])
                except Exception:
                    pass

            db_cur = await db.execute("SELECT COUNT(*) as cnt FROM wp_instances WHERE domain_id = ?", (domain_id,))
            db_row = await db_cur.fetchone()

            return {
                "id": d_row["id"],
                "username": web_username,
                "domain_name": d_row["domain_name"],
                "document_root": d_row["document_root"],
                "webserver": d_row["webserver"],
                "php_version": d_row["php_version"],
                "full_name": (wp_row["site_title"] if wp_row and wp_row["site_title"] else d_row["domain_name"]),
                "email": (wp_row["admin_email"] if wp_row and wp_row["admin_email"] else d_row["owner_email"]),
                "phone": "",
                "role": "application",
                "is_web_user": True,
                "owner_username": d_row["owner_username"],
                "status": "active",
                "package_id": None,
                "package_name": f"Website Plan ({d_row['domain_name']})",
                "disk_mb": d_row["disk_mb"] or 5120,
                "disk_used_mb": disk_used_mb,
                "cpu_pct": d_row["cpu_pct"] or 100,
                "mem_mb": d_row["mem_mb"] or 1024,
                "domains_count": 1,
                "max_domains": 1,
                "databases_count": db_row["cnt"] if db_row else 1,
                "max_databases": 1,
                "allow_ssh": bool(d_row["allow_ssh"]),
                "created_at": d_row["created_at"]
            }

        # Trường hợp 2: Hosting User, Reseller hoặc Super Admin
        user_id = current_user["id"]
        cur = await db.execute("""
            SELECT u.id, u.reseller_id, u.username, COALESCE(u.linux_user, u.username) as linux_user, u.slice_name,
                   u.email, COALESCE(u.full_name, '') as full_name, COALESCE(u.phone, '') as phone,
                   u.role, u.status, u.package_id, u.disk_mb, u.cpu_pct, u.mem_mb, u.created_at,
                   COALESCE(u.allow_overselling, p.allow_overselling, 1) as allow_overselling,
                   COALESCE(u.max_users, p.max_users, p.max_sub_users, 0) as max_users,
                   p.name as package_name, p.max_domains, p.max_databases, 0 as allow_ssh
            FROM users u
            LEFT JOIN packages p ON u.package_id = p.id
            WHERE u.id = ?
        """, (user_id,))
        user_row = await cur.fetchone()
        if not user_row:
            raise HTTPException(status_code=404, detail="Không tìm thấy thông tin tài khoản")

        profile = dict(user_row)
        profile["is_web_user"] = False
        profile["allow_ssh"] = (profile.get("role") == "admin")

        # Tính toán số lượng domain & database sở hữu
        if profile.get("role") == "reseller":
            d_cur = await db.execute(
                "SELECT COUNT(*) as cnt FROM domains WHERE user_id = ? OR reseller_id = ? OR user_id IN (SELECT id FROM users WHERE role = 'user' AND (parent_id = ? OR reseller_id = ?))",
                (user_id, user_id, user_id, user_id)
            )
            db_cur = await db.execute(
                "SELECT COUNT(*) as cnt FROM databases WHERE user_id = ? OR user_id IN (SELECT id FROM users WHERE role = 'user' AND (parent_id = ? OR reseller_id = ?))",
                (user_id, user_id, user_id)
            )
        else:
            d_cur = await db.execute("SELECT COUNT(*) as cnt FROM domains WHERE user_id = ?", (user_id,))
            db_cur = await db.execute("SELECT COUNT(*) as cnt FROM databases WHERE user_id = ?", (user_id,))
        d_row = await d_cur.fetchone()
        profile["domains_count"] = d_row["cnt"] if d_row else 0
        db_row = await db_cur.fetchone()
        profile["databases_count"] = db_row["cnt"] if db_row else 0

        # Tính dung lượng ổ cứng thực tế đã sử dụng (/home/<linux_user>)
        disk_used_mb = 0
        target_dir = f"/home/{profile['linux_user']}"
        if os.path.isdir(target_dir):
            try:
                import subprocess
                p = subprocess.run(["du", "-sm", target_dir], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=2)
                if p.returncode == 0 and p.stdout:
                    disk_used_mb = int(p.stdout.strip().split()[0])
            except Exception:
                pass
        profile["disk_used_mb"] = disk_used_mb

        return profile
    finally:
        await db.close()

@router.put("/profile")
async def update_user_profile(req: ProfileUpdateRequest, current_user: dict = Depends(get_current_user)):
    """Cập nhật thông tin cá nhân (Họ tên, Email, Số điện thoại)"""
    db = await get_db_connection()
    try:
        if current_user.get("web_domain_id"):
            domain_id = current_user["web_domain_id"]
            if req.email or req.full_name:
                updates = []
                params = []
                if req.full_name is not None:
                    updates.append("site_title = ?")
                    params.append(req.full_name.strip())
                if req.email:
                    clean_email = req.email.strip().lower()
                    if not re.match(r"^[^@]+@[^@]+\.[^@]+$", clean_email):
                        raise HTTPException(status_code=400, detail="Định dạng email không hợp lệ")
                    updates.append("admin_email = ?")
                    params.append(clean_email)
                if updates:
                    params.append(domain_id)
                    await db.execute(f"UPDATE wp_instances SET {', '.join(updates)} WHERE domain_id = ?", params)
                    await db.commit()
            return {"status": "ok", "message": "Cập nhật hồ sơ Website User thành công!"}

        user_id = current_user["id"]
        # Nếu đổi email, kiểm tra xem email đã tồn tại ở tài khoản khác chưa
        if req.email:
            clean_email = req.email.strip().lower()
            if not re.match(r"^[^@]+@[^@]+\.[^@]+$", clean_email):
                raise HTTPException(status_code=400, detail="Định dạng email không hợp lệ")
            c_cur = await db.execute("SELECT id FROM users WHERE email = ? AND id != ?", (clean_email, user_id))
            if await c_cur.fetchone():
                raise HTTPException(status_code=400, detail="Địa chỉ email này đã được sử dụng bởi một tài khoản khác")

        updates = []
        params = []
        if req.full_name is not None:
            updates.append("full_name = ?")
            params.append(req.full_name.strip())
        if req.email is not None:
            updates.append("email = ?")
            params.append(req.email.strip().lower())
        if req.phone is not None:
            updates.append("phone = ?")
            params.append(req.phone.strip())

        if updates:
            params.append(user_id)
            await db.execute(f"UPDATE users SET {', '.join(updates)} WHERE id = ?", params)
            await db.commit()

        return {"status": "ok", "message": "Cập nhật hồ sơ cá nhân thành công!"}
    finally:
        await db.close()

@router.put("/change-password")
async def change_password(req: PasswordChangeRequest, current_user: dict = Depends(get_current_user)):
    """Đổi mật khẩu tài khoản hiện tại"""
    if current_user.get("web_domain_id") or current_user.get("role") == "application":
        raise HTTPException(
            status_code=400,
            detail="Tài khoản Application hoạt động ở chế độ lồng cách ly bảo mật. Mật khẩu được quản trị thông qua User hoặc Admin."
        )

    if req.new_password != req.confirm_password:
        raise HTTPException(status_code=400, detail="Mật khẩu mới và xác nhận mật khẩu không khớp")
    if len(req.new_password) < 6:
        raise HTTPException(status_code=400, detail="Mật khẩu mới phải có độ dài ít nhất 6 ký tự")

    user_id = current_user["id"]
    db = await get_db_connection()
    try:
        cur = await db.execute("SELECT password_hash, role, parent_id, COALESCE(token_version, 1) as token_version FROM users WHERE id = ?", (user_id,))
        row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy tài khoản")

        if not verify_password(req.current_password, row["password_hash"]):
            raise HTTPException(status_code=400, detail="Mật khẩu hiện tại không chính xác")

        new_hash = get_password_hash(req.new_password)
        new_tv = int(row["token_version"]) + 1
        await db.execute("UPDATE users SET password_hash = ?, token_version = ? WHERE id = ?", (new_hash, new_tv, user_id))
        await db.commit()

        new_token = create_access_token(subject=user_id, role=current_user["role"], parent_id=row["parent_id"], tv=new_tv)
        return {"status": "ok", "message": "Đã đổi mật khẩu thành công!", "access_token": new_token}
    finally:
        await db.close()

class UsernameChangeRequest(BaseModel):
    new_username: str
    current_password: str

@router.put("/change-username")
async def change_username(req: UsernameChangeRequest, current_user: dict = Depends(get_current_user)):
    """Đổi tên đăng nhập (username) của tài khoản hiện tại"""
    if current_user.get("web_domain_id") or current_user.get("role") == "application":
        raise HTTPException(status_code=400, detail="Tài khoản Application không thể tự đổi username")

    new_u = req.new_username.strip().lower()
    if not re.match(r"^[a-z0-9_-]{3,32}$", new_u):
        raise HTTPException(status_code=400, detail="Tên đăng nhập mới phải từ 3-32 ký tự (chỉ gồm a-z, 0-9, _, -)")

    reserved = {"root", "wpc", "presspanel", "nobody", "www-data", "mysql", "mariadb", "nginx", "lsadm", "redis", "sshd"}
    if new_u in reserved:
        raise HTTPException(status_code=400, detail="Không được phép sử dụng tên đăng nhập hệ thống này")

    user_id = current_user["id"]
    db = await get_db_connection()
    try:
        cur = await db.execute("SELECT username, password_hash, role, parent_id, COALESCE(token_version, 1) as token_version FROM users WHERE id = ?", (user_id,))
        row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy tài khoản")
        if not verify_password(req.current_password, row["password_hash"]):
            raise HTTPException(status_code=400, detail="Mật khẩu xác nhận không chính xác")

        dup_cur = await db.execute("SELECT id FROM users WHERE username = ? AND id != ?", (new_u, user_id))
        if await dup_cur.fetchone():
            raise HTTPException(status_code=400, detail="Tên đăng nhập này đã được sử dụng")

        new_tv = int(row["token_version"]) + 1
        await db.execute("UPDATE users SET username = ?, token_version = ? WHERE id = ?", (new_u, new_tv, user_id))
        await db.commit()

        new_token = create_access_token(subject=user_id, role=current_user["role"], parent_id=row["parent_id"], tv=new_tv)
        return {"status": "ok", "message": f"Đã đổi tên đăng nhập thành '{new_u}'!", "username": new_u, "access_token": new_token}
    finally:
        await db.close()

@router.put("/customers/{target_id}/edit")
async def admin_edit_customer(target_id: int, req: CustomerAdminEditRequest, current_user: dict = Depends(require_role("admin", "reseller"))):
    """Modify User: Admin hoặc Reseller chỉnh sửa toàn bộ thông tin, gói, trạng thái, mật khẩu và tài nguyên riêng của User"""
    db = await get_db_connection()
    await _ensure_user_resource_columns(db)
    try:
        cur = await db.execute("""
            SELECT id, username, COALESCE(linux_user, username) as linux_user, parent_id, reseller_id, role, status, package_id,
                   COALESCE(cpu_pct, 100) as cpu_pct, COALESCE(mem_mb, 1024) as mem_mb,
                   COALESCE(disk_mb, 5120) as disk_mb, COALESCE(io_weight, 100) as io_weight,
                   COALESCE(pids_max, 100) as pids_max
            FROM users WHERE id = ?
        """, (target_id,))
        target = await cur.fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="Không tìm thấy người dùng này")
        if target["role"] == "admin" and current_user["id"] != target["id"]:
            raise HTTPException(status_code=403, detail="Không thể chỉnh sửa tài khoản Admin khác")
        if current_user["role"] == "reseller":
            if target["id"] == current_user["id"] or target["role"] != "user" or (
                target["parent_id"] != current_user["id"] and target["reseller_id"] != current_user["id"]
            ):
                raise HTTPException(status_code=403, detail="Bạn chỉ có thể chỉnh sửa khách hàng con do bạn quản lý")

        updates = []
        params = []
        if req.full_name is not None:
            updates.append("full_name = ?")
            params.append(req.full_name.strip())
        if req.email:
            clean_email = req.email.strip().lower()
            if not re.match(r"^[^@]+@[^@]+\.[^@]+$", clean_email):
                raise HTTPException(status_code=400, detail="Định dạng email không hợp lệ")
            c_cur = await db.execute("SELECT id FROM users WHERE email = ? AND id != ?", (clean_email, target_id))
            if await c_cur.fetchone():
                raise HTTPException(status_code=400, detail="Email này đã được sử dụng bởi tài khoản khác")
            updates.append("email = ?")
            params.append(clean_email)
        if req.phone is not None:
            updates.append("phone = ?")
            params.append(req.phone.strip())
        if req.status in ("active", "suspended") and target["role"] != "admin":
            updates.append("status = ?")
            params.append(req.status)
        if req.package_id is not None:
            p_chk = await db.execute("SELECT id, package_type FROM packages WHERE id = ?", (req.package_id,))
            p_row = await p_chk.fetchone()
            if not p_row:
                raise HTTPException(status_code=404, detail="Không tìm thấy Service Plan")
            if current_user["role"] == "reseller" and p_row["package_type"] == "reseller":
                raise HTTPException(status_code=403, detail="Reseller không được gán gói Reseller")
            updates.append("package_id = ?")
            params.append(req.package_id)
        if req.password:
            if len(req.password) < 6:
                raise HTTPException(status_code=400, detail="Mật khẩu phải có ít nhất 6 ký tự")
            updates.append("password_hash = ?")
            params.append(get_password_hash(req.password))
            updates.append("token_version = COALESCE(token_version, 1) + 1")

        res_changed = False
        new_cpu = target["cpu_pct"]
        new_mem = target["mem_mb"]
        new_disk = target["disk_mb"]
        new_io = target["io_weight"]
        new_pids = target["pids_max"]

        if req.cpu_pct is not None:
            new_cpu = req.cpu_pct
            updates.append("cpu_pct = ?")
            params.append(new_cpu)
            res_changed = True
        if req.mem_mb is not None:
            new_mem = req.mem_mb
            updates.append("mem_mb = ?")
            params.append(new_mem)
            res_changed = True
        if req.disk_mb is not None:
            new_disk = req.disk_mb
            updates.append("disk_mb = ?")
            params.append(new_disk)
            res_changed = True
        if req.io_weight is not None:
            new_io = req.io_weight
            updates.append("io_weight = ?")
            params.append(new_io)
            res_changed = True
        if req.pids_max is not None:
            new_pids = req.pids_max
            updates.append("pids_max = ?")
            params.append(new_pids)
            res_changed = True
        if req.io_mbps is not None:
            updates.append("io_mbps = ?")
            params.append(req.io_mbps)
            res_changed = True
        if req.iops_limit is not None:
            updates.append("iops_limit = ?")
            params.append(req.iops_limit)
            res_changed = True
        if req.inode_limit is not None:
            updates.append("inode_limit = ?")
            params.append(req.inode_limit)
            res_changed = True
        if req.mysql_max_user_connections is not None:
            updates.append("mysql_max_user_connections = ?")
            params.append(req.mysql_max_user_connections)
        if req.mysql_max_queries_per_hour is not None:
            updates.append("mysql_max_queries_per_hour = ?")
            params.append(req.mysql_max_queries_per_hour)
        if req.mysql_max_updates_per_hour is not None:
            updates.append("mysql_max_updates_per_hour = ?")
            params.append(req.mysql_max_updates_per_hour)
        if req.mysql_max_connections_per_hour is not None:
            updates.append("mysql_max_connections_per_hour = ?")
            params.append(req.mysql_max_connections_per_hour)
        if req.mysql_max_statement_time is not None:
            updates.append("mysql_max_statement_time = ?")
            params.append(req.mysql_max_statement_time)
        if req.max_domains is not None:
            updates.append("max_domains = ?")
            params.append(req.max_domains)
        if req.max_databases is not None:
            updates.append("max_databases = ?")
            params.append(req.max_databases)
        if req.allow_overselling is not None and current_user["role"] == "admin":
            updates.append("allow_overselling = ?")
            params.append(1 if req.allow_overselling else 0)
        if req.max_users is not None and current_user["role"] == "admin":
            updates.append("max_users = ?")
            params.append(int(req.max_users))
        if target["role"] != "admin":
            updates.append("allow_ssh = 0")
        elif req.allow_ssh is not None:
            updates.append("allow_ssh = ?")
            params.append(1 if req.allow_ssh else 0)
        if req.rate_limit is not None:
            updates.append("rate_limit = ?")
            params.append(req.rate_limit.strip() or "0")

        eff_reseller_id = target["reseller_id"] or (current_user["id"] if current_user["role"] == "reseller" else None)
        if target["role"] == "user" and eff_reseller_id and (req.cpu_pct is not None or req.mem_mb is not None or req.disk_mb is not None):
            ok_alloc, alloc_msg = await validate_reseller_allocation(
                db,
                int(eff_reseller_id),
                exclude_user_id=target_id,
                add_cpu_pct=int(new_cpu),
                add_mem_mb=int(new_mem),
                add_disk_mb=int(new_disk),
            )
            if not ok_alloc:
                raise HTTPException(status_code=400, detail=alloc_msg)

        if updates:
            params.append(target_id)
            await db.execute(f"UPDATE users SET {', '.join(updates)} WHERE id = ?", params)
            await db.commit()

        if target["role"] != "admin":
            linux_u = target["linux_user"] or target["username"]
            sync_os_account(linux_u, target["role"], allow_ssh=0)
            if res_changed:
                try:
                    if target["role"] == "reseller":
                        await run_gatekeeper("cgroup", "set-reseller", str(target_id), str(new_cpu), str(new_mem), str(new_io), str(new_pids))
                    else:
                        reseller_cg_id = str(target["reseller_id"] or 0)
                        await run_gatekeeper("cgroup", "set-user", reseller_cg_id, linux_u, str(new_cpu), str(new_mem), str(new_io), str(new_pids))
                except Exception as ce:
                    print(f"Warning: cgroup set for {linux_u}: {ce}")
                if req.disk_mb is not None:
                    try:
                        await run_gatekeeper("user", "set-quota", linux_u, str(new_disk))
                    except Exception as qe:
                        print(f"Warning: user set-quota for {linux_u}: {qe}")
                try:
                    dom_cur = await db.execute("SELECT domain_name, linux_user FROM domains WHERE user_id = ?", (target_id,))
                    for d in await dom_cur.fetchall():
                        clean_d = d["linux_user"] or domain_to_linux_user(d["domain_name"])
                        if clean_d and clean_d != linux_u:
                            await run_gatekeeper("cgroup", "attach-child", linux_u, clean_d)
                    await run_gatekeeper("cgroup", "sync", linux_u)
                except Exception:
                    pass

        return {"status": "ok", "message": f"Đã cập nhật User '{target['username']}' thành công!"}
    finally:
        await db.close()


# ==================== API KEYS MANAGEMENT (PER-USER RBAC) ====================

class ApiKeyCreateRequest(BaseModel):
    key_name: str
    scopes: Optional[str] = "full"
    expires_days: Optional[int] = None


async def _ensure_api_key_columns(db):
    for alter_sql in [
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


@router.get("/api-keys")
async def list_my_api_keys(current_user: dict = Depends(get_current_user)):
    """List personal API keys belonging to the currently authenticated user (or scoped web user)."""
    db = await get_db_connection()
    await _ensure_api_key_columns(db)
    try:
        user_id = int(current_user["id"])
        web_dom_id = current_user.get("web_domain_id")
        if web_dom_id:
            cur = await db.execute(
                """
                SELECT id, key_name, key_prefix, scopes, status, last_used_at, last_used_ip, expires_at, created_at
                FROM api_keys
                WHERE user_id = ? AND web_domain_id = ?
                ORDER BY id DESC
                """,
                (user_id, int(web_dom_id)),
            )
        else:
            cur = await db.execute(
                """
                SELECT id, key_name, key_prefix, scopes, status, last_used_at, last_used_ip, expires_at, created_at
                FROM api_keys
                WHERE user_id = ? AND web_domain_id IS NULL
                ORDER BY id DESC
                """,
                (user_id,),
            )
        rows = await cur.fetchall()
        return {
            "status": "ok",
            "role": current_user.get("role"),
            "keys": [dict(r) for r in rows],
        }
    finally:
        await db.close()


@router.post("/api-keys")
async def create_my_api_key(req: ApiKeyCreateRequest, current_user: dict = Depends(get_current_user)):
    """Create a new API key inheriting the authenticated user's exact role and permissions."""
    import hashlib
    import secrets
    from datetime import datetime, timedelta, timezone

    name = (req.key_name or "").strip()
    if len(name) < 2 or len(name) > 80:
        raise HTTPException(status_code=400, detail="API key name must be between 2 and 80 characters")

    scopes = (req.scopes or "full").strip()[:120] or "full"
    raw_key = f"ppk_{secrets.token_urlsafe(32)}"
    key_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
    key_prefix = f"{raw_key[:12]}...{raw_key[-4:]}"

    expires_at = None
    if req.expires_days is not None and int(req.expires_days) > 0:
        days = min(3650, max(1, int(req.expires_days)))
        expires_at = (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")

    db = await get_db_connection()
    await _ensure_api_key_columns(db)
    try:
        user_id = int(current_user["id"])
        web_dom_id = current_user.get("web_domain_id")
        web_user_name = current_user.get("username", "") if web_dom_id else ""

        cnt_cur = await db.execute("SELECT COUNT(*) as cnt FROM api_keys WHERE user_id = ?", (user_id,))
        cnt_row = await cnt_cur.fetchone()
        if cnt_row and int(cnt_row["cnt"]) >= 25:
            raise HTTPException(status_code=400, detail="Maximum of 25 API keys per account reached")

        cur = await db.execute(
            """
            INSERT INTO api_keys (user_id, key_name, key_hash, key_prefix, scopes, expires_at, status, web_domain_id, web_user_name)
            VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?)
            """,
            (user_id, name, key_hash, key_prefix, scopes, expires_at, int(web_dom_id) if web_dom_id else None, web_user_name),
        )
        await db.commit()
        return {
            "status": "ok",
            "id": cur.lastrowid,
            "key_name": name,
            "key_prefix": key_prefix,
            "api_key": raw_key,
            "scopes": scopes,
            "role": current_user.get("role"),
            "expires_at": expires_at,
            "message": "API key created. Copy it now as it will not be shown again.",
        }
    finally:
        await db.close()


@router.delete("/api-keys/{key_id}")
async def delete_my_api_key(key_id: int, current_user: dict = Depends(get_current_user)):
    """Revoke and delete a personal API key owned by the authenticated user."""
    db = await get_db_connection()
    await _ensure_api_key_columns(db)
    try:
        user_id = int(current_user["id"])
        web_dom_id = current_user.get("web_domain_id")
        if web_dom_id:
            cur = await db.execute(
                "DELETE FROM api_keys WHERE id = ? AND user_id = ? AND web_domain_id = ?",
                (key_id, user_id, int(web_dom_id)),
            )
        else:
            cur = await db.execute(
                "DELETE FROM api_keys WHERE id = ? AND user_id = ? AND web_domain_id IS NULL",
                (key_id, user_id),
            )
        await db.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="API key not found")
        return {"status": "ok", "message": "API key revoked and removed."}
    finally:
        await db.close()


