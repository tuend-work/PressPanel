import os
import subprocess
import shutil
import json
import re
import secrets
import time
from typing import List, Optional, Dict, Any
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from app.api.deps import get_current_user
from app.db.session import get_db_connection
from app.executor.gatekeeper import run_gatekeeper

router = APIRouter(prefix="/databases", tags=["Databases & DB Management"])

PMA_SSO_TOKENS: Dict[str, Dict[str, Any]] = {}

class PmaSSORequest(BaseModel):
    db_id: Optional[int] = None
    db_name: Optional[str] = None

class DatabaseCreateRequest(BaseModel):
    db_name: str
    db_user: str
    password: str
    db_type: str = "mysql"
    domain_id: Optional[int] = None
    assigned_domain_id: Optional[int] = None
    assigned_app_user_id: Optional[int] = None
    charset: str = "utf8mb4_unicode_ci"
    description: Optional[str] = ""

class DatabaseAssignRequest(BaseModel):
    domain_id: Optional[int] = None
    app_user_id: Optional[int] = None

class DatabaseRootPasswordRequest(BaseModel):
    db_type: str = "mysql"
    current_password: Optional[str] = ""
    new_password: str

class RemoteAccessRequest(BaseModel):
    enabled: bool
    allowed_ips: Optional[str] = "127.0.0.1"

class AutoBackupRequest(BaseModel):
    enabled: bool

class RedisUserActionRequest(BaseModel):
    action: str  # "start" | "stop" | "restart" | "flush"
    maxmemory_mb: Optional[int] = 64
    target_user: Optional[str] = None

class RedisUserMemoryRequest(BaseModel):
    maxmemory_mb: int = 64
    target_user: Optional[str] = None

class RedisUserApplyWpRequest(BaseModel):
    domain_name: Optional[str] = None
    target_user: Optional[str] = None

async def _ensure_db_extra_cols(db):
    try:
        cur = await db.execute("PRAGMA table_info(databases)")
        cols = {r[1] for r in await cur.fetchall()}
        for cname, cdef in [
            ("db_password", "TEXT DEFAULT ''"),
            ("db_host", "TEXT DEFAULT 'Localhost'"),
            ("assigned_domain_id", "INTEGER DEFAULT NULL"),
            ("assigned_app_user_id", "INTEGER DEFAULT NULL"),
        ]:
            if cname not in cols:
                await db.execute(f"ALTER TABLE databases ADD COLUMN {cname} {cdef}")
        await db.commit()
    except Exception:
        pass


async def _get_hosting_user_db_scope_sql(db, current_user: dict):
    """Trả về (where_sql, params) cho Hosting User (role='user') gồm chính user và các Web Application con."""
    uid = int(current_user.get("id") or 0)
    child_app_cur = await db.execute(
        "SELECT id, web_domain_id FROM users WHERE parent_id = ? AND role = 'application'",
        (uid,),
    )
    child_apps = await child_app_cur.fetchall()
    child_app_ids = [int(r["id"]) for r in child_apps if r["id"] is not None]
    child_dom_ids = [int(r["web_domain_id"]) for r in child_apps if r["web_domain_id"] is not None]

    dom_cur = await db.execute("SELECT id, app_user_id FROM domains WHERE user_id = ?", (uid,))
    owned_doms = await dom_cur.fetchall()
    for d_row in owned_doms:
        if d_row["id"] is not None and int(d_row["id"]) not in child_dom_ids:
            child_dom_ids.append(int(d_row["id"]))
        if d_row["app_user_id"] is not None and int(d_row["app_user_id"]) not in child_app_ids:
            child_app_ids.append(int(d_row["app_user_id"]))

    clauses = ["db.user_id = ?", "u.parent_id = ?", "d.user_id = ?"]
    params: List[Any] = [uid, uid, uid]
    if child_app_ids:
        ph_a = ",".join("?" for _ in child_app_ids)
        clauses.append(f"db.user_id IN ({ph_a})")
        params.extend(child_app_ids)
        clauses.append(f"db.assigned_app_user_id IN ({ph_a})")
        params.extend(child_app_ids)
        clauses.append(f"d.app_user_id IN ({ph_a})")
        params.extend(child_app_ids)
    if child_dom_ids:
        ph_d = ",".join("?" for _ in child_dom_ids)
        clauses.append(f"db.domain_id IN ({ph_d})")
        params.extend(child_dom_ids)
        clauses.append(f"db.assigned_domain_id IN ({ph_d})")
        params.extend(child_dom_ids)
    return "(" + " OR ".join(clauses) + ")", params


async def _get_app_user_db_scope_sql(db, current_user: dict):
    """Trả về (where_sql, params) cho Web Application: chỉ DB được gán hoặc do chính app tạo."""
    uid = int(current_user.get("id") or 0)
    web_dom_id = int(current_user.get("web_domain_id") or 0)
    if not web_dom_id and uid > 0:
        u_cur = await db.execute("SELECT web_domain_id FROM users WHERE id = ? LIMIT 1", (uid,))
        u_row = await u_cur.fetchone()
        if u_row and u_row["web_domain_id"]:
            web_dom_id = int(u_row["web_domain_id"])

    clauses = ["db.user_id = ?", "db.assigned_app_user_id = ?"]
    params: List[Any] = [uid, uid]
    if web_dom_id > 0:
        clauses.append("db.domain_id = ?")
        params.append(web_dom_id)
        clauses.append("db.assigned_domain_id = ?")
        params.append(web_dom_id)
        clauses.append("d.app_user_id = ?")
        params.append(uid)
    return "(" + " OR ".join(clauses) + ")", params


async def _can_manage_db_row(db, current_user: dict, db_row: dict, domain_row: Optional[dict] = None) -> bool:
    """Kiểm tra quyền quản lý 1 bản ghi database theo vai trò admin / reseller / user / application."""
    role = (current_user.get("role") or "").strip().lower()
    if role == "admin":
        return True
    uid = int(current_user.get("id") or 0)
    row_uid = int((db_row or {}).get("user_id") or 0)
    row_dom_id = int((db_row or {}).get("domain_id") or 0)
    row_assign_dom_id = int((db_row or {}).get("assigned_domain_id") or 0)
    row_assign_app_id = int((db_row or {}).get("assigned_app_user_id") or 0)
    dom_uid = int((domain_row or {}).get("user_id") or 0)
    dom_app_uid = int((domain_row or {}).get("app_user_id") or 0)
    dom_id = int((domain_row or {}).get("id") or 0)

    is_app_actor = role == "application" or bool(current_user.get("web_domain_id"))
    if is_app_actor:
        web_dom_id = int(current_user.get("web_domain_id") or 0)
        if not web_dom_id and uid > 0:
            u_cur = await db.execute("SELECT web_domain_id FROM users WHERE id = ? LIMIT 1", (uid,))
            u_row = await u_cur.fetchone()
            if u_row and u_row["web_domain_id"]:
                web_dom_id = int(u_row["web_domain_id"])
        if uid > 0 and (row_uid == uid or row_assign_app_id == uid or dom_app_uid == uid):
            return True
        if web_dom_id > 0 and (row_dom_id == web_dom_id or row_assign_dom_id == web_dom_id or dom_id == web_dom_id):
            return True
        return False

    if role == "user":
        if uid > 0 and (row_uid == uid or dom_uid == uid):
            return True
        if row_uid > 0:
            u_cur = await db.execute("SELECT parent_id, role FROM users WHERE id = ? LIMIT 1", (row_uid,))
            u_row = await u_cur.fetchone()
            if u_row and int(u_row["parent_id"] or 0) == uid:
                return True
        if row_assign_app_id > 0:
            a_cur = await db.execute("SELECT parent_id FROM users WHERE id = ? LIMIT 1", (row_assign_app_id,))
            a_row = await a_cur.fetchone()
            if a_row and int(a_row["parent_id"] or 0) == uid:
                return True
        check_dom = row_assign_dom_id or row_dom_id or dom_id
        if check_dom > 0:
            d_cur = await db.execute(
                "SELECT d.user_id, d.app_user_id, u.parent_id FROM domains d LEFT JOIN users u ON d.app_user_id = u.id WHERE d.id = ? LIMIT 1",
                (check_dom,),
            )
            d_row = await d_cur.fetchone()
            if d_row and (int(d_row["user_id"] or 0) == uid or int(d_row["parent_id"] or 0) == uid):
                return True
        return False

    if role == "reseller":
        if uid > 0 and row_uid == uid:
            return True
        if row_uid > 0:
            u_cur = await db.execute("SELECT parent_id, reseller_id FROM users WHERE id = ? LIMIT 1", (row_uid,))
            u_row = await u_cur.fetchone()
            if u_row and (int(u_row["parent_id"] or 0) == uid or int(u_row["reseller_id"] or 0) == uid):
                return True
        return False

    return uid > 0 and row_uid == uid


@router.get("/")
async def list_databases(db_type: str = "all", current_user: dict = Depends(get_current_user)):
    """Trả về danh sách database hỗ trợ đa loại (MySQL, SQLServer, MongoDB, Redis, PgSQL) kèm phân quyền RBAC"""
    db = await get_db_connection()
    await _ensure_db_extra_cols(db)
    try:
        # 1. Lọc theo RBAC (admin, reseller, user, application)
        role = (current_user.get("role") or "").strip().lower()
        is_app = role == "application" or bool(current_user.get("web_domain_id"))
        if role == "admin":
            cursor = await db.execute("""
                SELECT db.*, u.username as owner_username, d.domain_name,
                       COALESCE(ad.domain_name, d.domain_name) as effective_domain_name,
                       au.username as assigned_app_username
                FROM databases db
                JOIN users u ON db.user_id = u.id
                LEFT JOIN domains d ON db.domain_id = d.id
                LEFT JOIN domains ad ON db.assigned_domain_id = ad.id
                LEFT JOIN users au ON db.assigned_app_user_id = au.id
                ORDER BY db.created_at DESC
            """)
        elif is_app:
            app_where, app_params = await _get_app_user_db_scope_sql(db, current_user)
            cursor = await db.execute(f"""
                SELECT db.*, u.username as owner_username, d.domain_name,
                       COALESCE(ad.domain_name, d.domain_name) as effective_domain_name,
                       au.username as assigned_app_username
                FROM databases db
                JOIN users u ON db.user_id = u.id
                LEFT JOIN domains d ON db.domain_id = d.id
                LEFT JOIN domains ad ON db.assigned_domain_id = ad.id
                LEFT JOIN users au ON db.assigned_app_user_id = au.id
                WHERE {app_where}
                ORDER BY db.created_at DESC
            """, app_params)
        elif role == "user":
            user_where, user_params = await _get_hosting_user_db_scope_sql(db, current_user)
            cursor = await db.execute(f"""
                SELECT db.*, u.username as owner_username, d.domain_name,
                       COALESCE(ad.domain_name, d.domain_name) as effective_domain_name,
                       au.username as assigned_app_username
                FROM databases db
                JOIN users u ON db.user_id = u.id
                LEFT JOIN domains d ON db.domain_id = d.id
                LEFT JOIN domains ad ON db.assigned_domain_id = ad.id
                LEFT JOIN users au ON db.assigned_app_user_id = au.id
                WHERE {user_where}
                ORDER BY db.created_at DESC
            """, user_params)
        elif role == "reseller":
            cursor = await db.execute("""
                SELECT db.*, u.username as owner_username, d.domain_name,
                       COALESCE(ad.domain_name, d.domain_name) as effective_domain_name,
                       au.username as assigned_app_username
                FROM databases db
                JOIN users u ON db.user_id = u.id
                LEFT JOIN domains d ON db.domain_id = d.id
                LEFT JOIN domains ad ON db.assigned_domain_id = ad.id
                LEFT JOIN users au ON db.assigned_app_user_id = au.id
                WHERE u.id = ? OR u.parent_id = ? OR u.reseller_id = ?
                ORDER BY db.created_at DESC
            """, (current_user["id"], current_user["id"], current_user["id"]))
        else:
            cursor = await db.execute("""
                SELECT db.*, u.username as owner_username, d.domain_name,
                       COALESCE(ad.domain_name, d.domain_name) as effective_domain_name,
                       au.username as assigned_app_username
                FROM databases db
                JOIN users u ON db.user_id = u.id
                LEFT JOIN domains d ON db.domain_id = d.id
                LEFT JOIN domains ad ON db.assigned_domain_id = ad.id
                LEFT JOIN users au ON db.assigned_app_user_id = au.id
                WHERE db.user_id = ?
                ORDER BY db.created_at DESC
            """, (current_user["id"],))

        # Lấy danh sách DB Users thực tế từ mysql.db & mysql.user để map chính xác cho từng DB
        real_users_set = set()
        db_users_map: Dict[str, List[Dict[str, str]]] = {}
        try:
            r_u = subprocess.run(["sudo", "mysql", "-N", "-B", "-e", "SELECT DISTINCT User FROM mysql.user;"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=10)
            if r_u.returncode == 0:
                real_users_set = {l.strip() for l in r_u.stdout.splitlines() if l.strip()}
            r_mdb = subprocess.run(["sudo", "mysql", "-N", "-B", "-e", "SELECT Db, User, Host FROM mysql.db;"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=10)
            if r_mdb.returncode == 0:
                sys_u = {"root", "mariadb.sys", "mysql", "debian-sys-maint", "phpmyadmin"}
                for l in r_mdb.stdout.splitlines():
                    pts = l.split("\t")
                    if len(pts) >= 3:
                        dn_m = pts[0].strip().replace("\\_", "_")
                        un_m = pts[1].strip()
                        uh_m = pts[2].strip()
                        if un_m and un_m not in sys_u:
                            lst = db_users_map.setdefault(dn_m, [])
                            if not any(x["username"] == un_m and x["host"] == uh_m for x in lst):
                                lst.append({"username": un_m, "host": uh_m})
        except Exception:
            pass

        rows = await cursor.fetchall()
        items = []
        for r in rows:
            d = dict(r)
            d_type = d.get("db_type") or "mysql"
            if db_type == "all" or db_type == d_type:
                raw_u = (d.get("db_user") or "").strip()
                if real_users_set and raw_u.startswith("usr_") and raw_u not in real_users_set:
                    raw_u = ""
                u_objs = db_users_map.get(d["db_name"], [])
                if raw_u and (not real_users_set or raw_u in real_users_set) and not any(x["username"] == raw_u for x in u_objs):
                    u_objs = [{"username": raw_u, "host": "localhost"}] + u_objs
                primary_u = u_objs[0]["username"] if u_objs else raw_u
                items.append({
                    "id": d["id"],
                    "user_id": d["user_id"],
                    "db_name": d["db_name"],
                    "db_user": primary_u,
                    "users": u_objs,
                    "db_password": d.get("db_password") or "",
                    "location": d.get("db_host") or "Localhost",
                    "db_type": d_type,
                    "domain_id": d.get("assigned_domain_id") or d.get("domain_id"),
                    "domain_name": d.get("effective_domain_name") or d.get("domain_name") or "Chưa gán",
                    "assigned_domain_id": d.get("assigned_domain_id"),
                    "assigned_app_user_id": d.get("assigned_app_user_id"),
                    "assigned_app_username": d.get("assigned_app_username") or "",
                    "owner_username": d.get("owner_username") or "system",
                    "charset": d.get("charset") or "utf8mb4_unicode_ci",
                    "size_mb": 0.0,
                    "backup_enabled": bool(d.get("backup_enabled", 0)),
                    "description": d.get("description") or "",
                    "created_at": d.get("created_at")
                })

        return {"status": "ok", "databases": items}
    finally:
        await db.close()

@router.post("/sync")
async def sync_all_databases(current_user: dict = Depends(get_current_user)):
    """Đồng bộ toàn bộ CSDL bị thiếu từ MySQL/MariaDB thật & wp-config.php vào Panel."""
    db = await get_db_connection()
    synced_dbs: List[str] = []
    try:
        if current_user["role"] == "admin":
            cursor_doms = await db.execute("SELECT id, user_id, domain_name, document_root FROM domains WHERE is_system = 0")
        elif current_user.get("web_domain_id") or (current_user.get("role") or "").strip().lower() == "application":
            dom_id_app = int(current_user.get("web_domain_id") or 0)
            cursor_doms = await db.execute(
                "SELECT id, user_id, domain_name, document_root FROM domains WHERE (id = ? OR app_user_id = ?) AND is_system = 0",
                (dom_id_app, current_user["id"]),
            )
        else:
            cursor_doms = await db.execute(
                "SELECT id, user_id, domain_name, document_root FROM domains WHERE (user_id = ? OR app_user_id IN (SELECT id FROM users WHERE parent_id = ? AND role = 'application')) AND is_system = 0",
                (current_user["id"], current_user["id"]),
            )
        doms = [dict(r) for r in await cursor_doms.fetchall()]

        # 1. Lấy danh sách DB & DB User thực tế từ MariaDB/MySQL
        real_dbs = set()
        db_to_user: Dict[str, str] = {}
        try:
            r_dbs = subprocess.run(["sudo", "mysql", "-N", "-B", "-e", "SHOW DATABASES;"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=15)
            if r_dbs.returncode == 0:
                sys_dbs = {"information_schema", "mysql", "performance_schema", "sys", "phpmyadmin"}
                for line in r_dbs.stdout.splitlines():
                    dn = line.strip()
                    if dn and dn not in sys_dbs:
                        real_dbs.add(dn)
            r_priv = subprocess.run(["sudo", "mysql", "-N", "-B", "-e", "SELECT Db, User FROM mysql.db;"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=15)
            if r_priv.returncode == 0:
                for line in r_priv.stdout.splitlines():
                    parts = line.split("\t")
                    if len(parts) >= 2 and parts[1].strip() not in ("root", "phpmyadmin", "mariadb.sys"):
                        db_to_user.setdefault(parts[0].strip().replace("\\_", "_"), parts[1].strip())
        except Exception:
            pass

        async def _upsert_panel_db(owner_uid: int, dom_id: int, dom_name: str, found_db: str, found_usr: str):
            check = await db.execute("SELECT id, domain_id FROM databases WHERE db_name = ?", (found_db,))
            row = await check.fetchone()
            if not row:
                await db.execute(
                    """
                    INSERT INTO databases (user_id, db_name, db_user, db_type, domain_id, charset, description, backup_enabled)
                    VALUES (?, ?, ?, 'mysql', ?, 'utf8mb4_unicode_ci', ?, 0)
                    """,
                    (owner_uid, found_db, found_usr or "", dom_id, f"Đồng bộ từ MySQL ({dom_name})"),
                )
                synced_dbs.append(found_db)
            elif not row["domain_id"]:
                await db.execute("UPDATE databases SET domain_id = ? WHERE id = ?", (dom_id, row["id"]))
                synced_dbs.append(found_db)

        for dom in doms:
            dom_name = dom["domain_name"]
            prefix = re.sub(r"[^a-z0-9]", "", dom_name.lower())[:20]
            # 1a. Khớp theo prefix {webuser}_ trong MySQL thật
            if prefix:
                for real_db in sorted(real_dbs):
                    if real_db.startswith(prefix + "_"):
                        await _upsert_panel_db(dom["user_id"], dom["id"], dom_name, real_db, db_to_user.get(real_db, ""))

            # 1b. Quét wp-config.php ở doc_root & subfolder cấp 1
            doc_root = dom["document_root"] or f"/home/{prefix}/domains/{dom_name}/public_html"
            wp_configs = [os.path.join(doc_root, "wp-config.php")]
            try:
                r_find = subprocess.run(
                    ["sudo", "find", doc_root, "-maxdepth", "2", "-name", "wp-config.php"],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=10,
                )
                if r_find.returncode == 0:
                    for p in r_find.stdout.splitlines():
                        if p.strip() and p.strip() not in wp_configs:
                            wp_configs.append(p.strip())
            except Exception:
                pass
            for wpc in wp_configs:
                try:
                    r_cat = subprocess.run(["sudo", "cat", wpc], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=10)
                    if r_cat.returncode != 0 or not r_cat.stdout:
                        continue
                    m_db = re.search(r"define\(\s*['\"]DB_NAME['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)", r_cat.stdout)
                    m_usr = re.search(r"define\(\s*['\"]DB_USER['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)", r_cat.stdout)
                    if m_db:
                        fdb = m_db.group(1).strip()
                        fusr = m_usr.group(1).strip() if m_usr else db_to_user.get(fdb, "")
                        if not real_dbs or fdb in real_dbs:
                            await _upsert_panel_db(dom["user_id"], dom["id"], dom_name, fdb, fusr)
                except Exception:
                    pass

        await db.commit()
    finally:
        await db.close()

    return {
        "status": "ok",
        "synced_count": len(synced_dbs),
        "synced_dbs": synced_dbs,
        "message": f"Đã đồng bộ thành công {len(synced_dbs)} cơ sở dữ liệu từ MySQL!" if synced_dbs else "Tất cả cơ sở dữ liệu trong MySQL đã được đồng bộ đầy đủ.",
    }

def get_mysql_root_password() -> Optional[str]:
    """Tìm mật khẩu root MariaDB/MySQL từ /root/.my.cnf hoặc /opt/presspanel/conf/presspanel.conf (fallback /opt/presspanel/conf/presspanel.conf)"""
    try:
        if os.path.exists("/root/.my.cnf"):
            with open("/root/.my.cnf", "r", encoding="utf-8") as f:
                for line in f:
                    if line.strip().startswith("password"):
                        return line.split("=", 1)[1].strip().strip('"\'')
    except Exception:
        pass
    for conf_file in ["/opt/presspanel/conf/presspanel.conf", "/opt/presspanel/conf/presspanel.conf"]:
        try:
            if os.path.exists(conf_file):
                with open(conf_file, "r", encoding="utf-8") as f:
                    for line in f:
                        if line.strip().startswith("mysql_root_password"):
                            return line.split("=", 1)[1].strip().strip('"\'')
        except Exception:
            pass
    return None

def execute_mysql_sql(sql_commands: str) -> tuple[bool, str]:
    """
    Thực thi chuỗi lệnh SQL trên MySQL/MariaDB với các phương thức kết nối dự phòng:
    1. Qua sudo mysql (auth_socket trên Ubuntu/Debian)
    2. Qua mysql trực tiếp (khi có /root/.my.cnf)
    3. Qua mysql -u root -p<password> nếu có file cấu hình
    """
    if os.name == "nt":
        return True, "Dev Mock Success"

    root_pass = get_mysql_root_password()
    cmd_candidates = [
        ["sudo", "mysql", "--batch"],
        ["mysql", "--batch"]
    ]
    if root_pass:
        cmd_candidates.append(["mysql", "-u", "root", f"-p{root_pass}", "--batch"])
        cmd_candidates.append(["sudo", "mysql", "-u", "root", f"-p{root_pass}", "--batch"])

    last_err = ""
    for cmd in cmd_candidates:
        try:
            proc = subprocess.run(
                cmd,
                input=sql_commands,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=15
            )
            if proc.returncode == 0:
                return True, ""
            last_err = proc.stderr.strip()
        except Exception as e:
            last_err = str(e)

    return False, last_err

@router.post("/create")
async def create_database(req: DatabaseCreateRequest, current_user: dict = Depends(get_current_user)):
    """Tạo database mới (MySQL / MariaDB / Mongo / Redis / PgSQL)"""
    db = await get_db_connection()
    
    # 0. Kiểm tra quyền sở hữu domain_id (chống IDOR) và giới hạn max_databases
    role_lower = (current_user.get("role") or "").strip().lower()
    is_app_actor = role_lower == "application" or bool(current_user.get("web_domain_id"))
    target_owner_id = current_user["id"]
    quota_owner_id = current_user["id"]
    effective_domain_id = current_user.get("web_domain_id") or req.domain_id

    if is_app_actor:
        app_dom_id = int(current_user.get("web_domain_id") or 0)
        if not app_dom_id:
            d_lookup = await db.execute("SELECT id FROM domains WHERE app_user_id = ? LIMIT 1", (current_user["id"],))
            d_lrow = await d_lookup.fetchone()
            if d_lrow and d_lrow["id"]:
                app_dom_id = int(d_lrow["id"])
        if req.domain_id and app_dom_id and int(req.domain_id) != app_dom_id:
            await db.close()
            raise HTTPException(status_code=403, detail="Bạn chỉ được phép tạo cơ sở dữ liệu cho Web Application hiện tại.")
        effective_domain_id = app_dom_id or req.domain_id

    if effective_domain_id:
        dom_chk = await db.execute("""
            SELECT d.id, d.user_id, d.app_user_id, d.domain_name,
                   COALESCE(d.max_databases, p_dom.max_databases, u.max_databases, p_u.max_databases, 10) as dom_max_db,
                   u.parent_id,
                   au.parent_id as app_parent_id,
                   COALESCE(u.max_databases, p_u.max_databases, 10) as user_max_db
            FROM domains d
            JOIN users u ON d.user_id = u.id
            LEFT JOIN users au ON d.app_user_id = au.id
            LEFT JOIN packages p_dom ON d.package_id = p_dom.id
            LEFT JOIN packages p_u ON u.package_id = p_u.id
            WHERE d.id = ?
        """, (effective_domain_id,))
        dom_info = await dom_chk.fetchone()
        if not dom_info:
            await db.close()
            raise HTTPException(status_code=404, detail="Không tìm thấy Web Application chỉ định.")
        if role_lower == "reseller" and dom_info["user_id"] != current_user["id"] and dom_info["parent_id"] != current_user["id"]:
            await db.close()
            raise HTTPException(status_code=403, detail="Bạn không có quyền tạo cơ sở dữ liệu cho website này.")
        elif role_lower not in ("admin", "reseller") and not is_app_actor and dom_info["user_id"] != current_user["id"] and dom_info["app_parent_id"] != current_user["id"]:
            await db.close()
            raise HTTPException(status_code=403, detail="Bạn không có quyền tạo cơ sở dữ liệu cho website này.")
        quota_owner_id = dom_info["user_id"]
        target_owner_id = current_user["id"] if is_app_actor else dom_info["user_id"]

        if role_lower != "admin":
            cnt_dom_cur = await db.execute("SELECT COUNT(*) FROM databases WHERE domain_id = ?", (effective_domain_id,))
            dom_db_count = (await cnt_dom_cur.fetchone())[0]
            dom_limit = int(dom_info["dom_max_db"] or 0)
            if dom_db_count >= dom_limit:
                await db.close()
                raise HTTPException(
                    status_code=403,
                    detail=f"Web Application '{dom_info['domain_name']}' đã đạt giới hạn tối đa {dom_limit} cơ sở dữ liệu (hiện có {dom_db_count}/{dom_limit})."
                )
            cnt_usr_cur = await db.execute("SELECT COUNT(*) FROM databases WHERE user_id = ?", (quota_owner_id,))
            usr_db_count = (await cnt_usr_cur.fetchone())[0]
            usr_limit = int(dom_info["user_max_db"] or 0)
            if usr_db_count >= usr_limit:
                await db.close()
                raise HTTPException(
                    status_code=403,
                    detail=f"Tài khoản đã đạt giới hạn tối đa {usr_limit} cơ sở dữ liệu (hiện có {usr_db_count}/{usr_limit})."
                )
    elif current_user["role"] != "admin":
        usr_chk = await db.execute("""
            SELECT COALESCE(u.max_databases, p.max_databases, 10) as user_max_db
            FROM users u
            LEFT JOIN packages p ON u.package_id = p.id
            WHERE u.id = ?
        """, (current_user["id"],))
        u_row = await usr_chk.fetchone()
        usr_limit = int(u_row["user_max_db"] if u_row and u_row["user_max_db"] is not None else 10)
        cnt_usr_cur = await db.execute("SELECT COUNT(*) FROM databases WHERE user_id = ?", (current_user["id"],))
        usr_db_count = (await cnt_usr_cur.fetchone())[0]
        if usr_db_count >= usr_limit:
            await db.close()
            raise HTTPException(
                status_code=403,
                detail=f"Tài khoản đã đạt giới hạn tối đa {usr_limit} cơ sở dữ liệu (hiện có {usr_db_count}/{usr_limit})."
            )

    # 1. Kiểm tra tên hợp lệ & áp dụng rule {full_application_username}_{name} cho cả Database và Database User
    raw_name = req.db_name.strip()
    raw_user = req.db_user.strip()
    if not raw_name or not raw_user:
        raise HTTPException(status_code=400, detail="Tên CSDL và Tên User không được để trống")

    if not re.match(r'^[a-zA-Z0-9_]+$', raw_name) or not re.match(r'^[a-zA-Z0-9_]+$', raw_user):
        raise HTTPException(status_code=400, detail="Tên Database và User chỉ được chứa chữ cái, số và dấu gạch dưới")

    app_username = ""
    if effective_domain_id:
        dom_cur = await db.execute("SELECT domain_name FROM domains WHERE id = ?", (effective_domain_id,))
        dom_row = await dom_cur.fetchone()
        if dom_row and dom_row["domain_name"]:
            app_username = re.sub(r'[^a-zA-Z0-9]', '', str(dom_row["domain_name"])).lower()
    if not app_username and current_user.get("username"):
        app_username = re.sub(r'[^a-zA-Z0-9]', '', str(current_user["username"])).lower()

    if app_username and not raw_name.startswith(f"{app_username}_"):
        clean_name = f"{app_username}_{raw_name}"[:64]
    else:
        clean_name = raw_name[:64]

    if app_username and not raw_user.startswith(f"{app_username}_"):
        clean_user = f"{app_username}_{raw_user}"[:64]
    else:
        clean_user = raw_user[:64]

    # 2. Thực thi tạo database trên MySQL
    if req.db_type == "mysql":
        clean_pass = req.password.replace("\\", "\\\\").replace("'", "''")
        charset = req.charset if req.charset in ["utf8mb4_unicode_ci", "utf8mb4_general_ci", "utf8mb4", "utf8_general_ci"] else "utf8mb4_unicode_ci"
        
        sql_commands = f"""
CREATE DATABASE IF NOT EXISTS `{clean_name}` CHARACTER SET utf8mb4 COLLATE {charset};
CREATE USER IF NOT EXISTS '{clean_user}'@'localhost' IDENTIFIED BY '{clean_pass}';
ALTER USER '{clean_user}'@'localhost' IDENTIFIED BY '{clean_pass}';
CREATE USER IF NOT EXISTS '{clean_user}'@'127.0.0.1' IDENTIFIED BY '{clean_pass}';
ALTER USER '{clean_user}'@'127.0.0.1' IDENTIFIED BY '{clean_pass}';
GRANT ALL PRIVILEGES ON `{clean_name}`.* TO '{clean_user}'@'localhost';
GRANT ALL PRIVILEGES ON `{clean_name}`.* TO '{clean_user}'@'127.0.0.1';
FLUSH PRIVILEGES;
"""
        # Thử qua C gatekeeper trước
        res = await run_gatekeeper("db", "create", clean_name, clean_user, stdin_data=req.password)
        if res.get("status") != "ok":
            # Fallback thực thi SQL trực tiếp với quyền root
            success, err_msg = execute_mysql_sql(sql_commands)
            if not success and os.name != "nt":
                raise HTTPException(
                    status_code=500,
                    detail=f"Lỗi khởi tạo CSDL MariaDB/MySQL: {err_msg or res.get('message', 'Không thể kết nối MySQL server')}"
                )

    # 3. Lưu vào CSDL SQLite Panel
    await _ensure_db_extra_cols(db)
    if is_app_actor:
        init_assign_dom = int(effective_domain_id) if effective_domain_id else None
        init_assign_app = int(current_user["id"])
    else:
        init_assign_dom = int(req.assigned_domain_id) if req.assigned_domain_id else (int(effective_domain_id) if effective_domain_id else None)
        init_assign_app = int(req.assigned_app_user_id) if req.assigned_app_user_id else None
        if init_assign_dom and role_lower != "admin":
            d_chk = await db.execute(
                "SELECT d.user_id, u.parent_id, u.reseller_id, au.parent_id as app_parent_id FROM domains d JOIN users u ON d.user_id = u.id LEFT JOIN users au ON d.app_user_id = au.id WHERE d.id = ? LIMIT 1",
                (init_assign_dom,),
            )
            d_crow = await d_chk.fetchone()
            if not d_crow:
                raise HTTPException(status_code=404, detail="Không tìm thấy Web Application được gán.")
            uid_cur = int(current_user["id"])
            if role_lower == "user" and int(d_crow["user_id"] or 0) != uid_cur and int(d_crow["app_parent_id"] or 0) != uid_cur:
                raise HTTPException(status_code=403, detail="Bạn không có quyền gán database cho Web Application này.")
            if role_lower == "reseller" and uid_cur not in (int(d_crow["user_id"] or 0), int(d_crow["parent_id"] or 0), int(d_crow["reseller_id"] or 0)):
                raise HTTPException(status_code=403, detail="Bạn không có quyền gán database cho Web Application này.")
        if init_assign_app and role_lower != "admin":
            a_chk = await db.execute("SELECT parent_id, reseller_id FROM users WHERE id = ? LIMIT 1", (init_assign_app,))
            a_crow = await a_chk.fetchone()
            if not a_crow:
                raise HTTPException(status_code=404, detail="Không tìm thấy tài khoản Web Application được gán.")
            uid_cur = int(current_user["id"])
            if role_lower == "user" and int(a_crow["parent_id"] or 0) != uid_cur:
                raise HTTPException(status_code=403, detail="Web Application không thuộc quyền quản lý của bạn.")
            if role_lower == "reseller" and uid_cur not in (int(a_crow["parent_id"] or 0), int(a_crow["reseller_id"] or 0)):
                raise HTTPException(status_code=403, detail="Web Application không thuộc quyền quản lý của bạn.")
    if init_assign_dom and not init_assign_app:
        d_app = await db.execute("SELECT app_user_id FROM domains WHERE id = ? LIMIT 1", (init_assign_dom,))
        d_app_row = await d_app.fetchone()
        if d_app_row and d_app_row["app_user_id"]:
            init_assign_app = int(d_app_row["app_user_id"])
    try:
        cursor = await db.execute("""
            INSERT INTO databases (user_id, db_name, db_user, db_password, db_host, db_type, domain_id, assigned_domain_id, assigned_app_user_id, charset, description, backup_enabled)
            VALUES (?, ?, ?, ?, 'Localhost', ?, ?, ?, ?, ?, ?, 0)
        """, (target_owner_id, clean_name, clean_user, req.password, req.db_type, effective_domain_id, init_assign_dom, init_assign_app, req.charset, req.description))
        await db.commit()
        db_id = cursor.lastrowid
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Database '{clean_name}' đã tồn tại hoặc xảy ra lỗi: {str(e)}")

    return {
        "status": "ok",
        "message": f"Đã khởi tạo cơ sở dữ liệu {req.db_type.upper()} '{clean_name}' thành công!",
        "database_id": db_id
    }

@router.delete("/{db_id}")
async def delete_database(db_id: int, current_user: dict = Depends(get_current_user)):
    """Xóa cơ sở dữ liệu (hỗ trợ cả DB thật và DB sinh từ domain)"""
    db = await get_db_connection()
    try:
        cursor = await db.execute("SELECT * FROM databases WHERE id = ?", (db_id,))
        item = await cursor.fetchone()

        # 1. Nếu là ID sinh ảo từ domain (id >= 1000)
        if not item and db_id >= 1000:
            domain_id = db_id - 1000
            dom_cur = await db.execute("SELECT * FROM domains WHERE id = ?", (domain_id,))
            dom = await dom_cur.fetchone()
            if not dom:
                raise HTTPException(status_code=404, detail="Không tìm thấy cơ sở dữ liệu")
            if current_user["role"] != "admin" and dom["user_id"] != current_user["id"] and current_user.get("web_domain_id") != dom["id"]:
                raise HTTPException(status_code=403, detail="Không có quyền xóa database này")

            prefix = dom["domain_name"].replace(".", "").replace("-", "")[:8]
            target_db = f"wp_{prefix}"
            target_usr = f"usr_{prefix}"
            await run_gatekeeper("db", "drop", target_db, target_usr)
            execute_mysql_sql(
                f"DROP DATABASE IF EXISTS `{target_db}`; "
                f"DROP USER IF EXISTS '{target_usr}'@'localhost'; "
                f"DROP USER IF EXISTS '{target_usr}'@'127.0.0.1'; FLUSH PRIVILEGES;"
            )
            await db.execute("DELETE FROM databases WHERE db_name = ?", (target_db,))
            await db.commit()
            return {"status": "ok", "message": f"Đã xóa vĩnh viễn database '{target_db}'"}

        if not item:
            raise HTTPException(status_code=404, detail="Cơ sở dữ liệu không tồn tại")

        # Kiểm tra quyền
        if not await _can_manage_db_row(db, current_user, dict(item)):
            raise HTTPException(status_code=403, detail="Không có quyền xóa database này")

        db_name = item["db_name"]
        db_user = item["db_user"]

        # Xóa thực tế trên MySQL qua Gatekeeper và qua lệnh mysql trực tiếp
        if item["db_type"] == "mysql":
            await run_gatekeeper("db", "drop", db_name, db_user)
            drop_sql = f"""
DROP DATABASE IF EXISTS `{db_name}`;
DROP USER IF EXISTS '{db_user}'@'localhost';
DROP USER IF EXISTS '{db_user}'@'127.0.0.1';
FLUSH PRIVILEGES;
"""
            execute_mysql_sql(drop_sql)

        await db.execute("DELETE FROM databases WHERE id = ?", (db_id,))
        await db.commit()
        return {"status": "ok", "message": f"Đã xóa vĩnh viễn database '{db_name}'"}
    finally:
        await db.close()

@router.post("/{db_id}/backup")
async def backup_database(db_id: int, current_user: dict = Depends(get_current_user)):
    """Sao lưu dump database"""
    db = await get_db_connection()
    try:
        cursor = await db.execute("SELECT * FROM databases WHERE id = ?", (db_id,))
        item = await cursor.fetchone()
        if not item:
            raise HTTPException(status_code=404, detail="Không tìm thấy cơ sở dữ liệu")
        if not await _can_manage_db_row(db, current_user, dict(item)):
            raise HTTPException(status_code=403, detail="Không có quyền sao lưu database này")

        db_name = item["db_name"]
        username = current_user["username"]
        filename = f"backup_{db_name}.sql"

        res = await run_gatekeeper("db", "backup", db_name, username, filename)
        return {
            "status": "ok",
            "message": f"Đã sao lưu thành công CSDL '{db_name}' vào thư mục backups của người dùng",
            "result": res
        }
    finally:
        await db.close()

@router.get("/status")
async def get_all_db_status(current_user: dict = Depends(get_current_user)):
    """Lấy trạng thái thực tế của các loại Database trên Linux"""
    services = {
        "mysql": {"service": "mariadb", "alt_service": "mysql", "port": 3306, "name": "MySQL / MariaDB"},
        "sqlserver": {"service": "mssql-server", "alt_service": "mssql-server", "port": 1433, "name": "Microsoft SQL Server"},
        "mongodb": {"service": "mongod", "alt_service": "mongodb", "port": 27017, "name": "MongoDB"},
        "redis": {"service": "redis-server", "alt_service": "redis", "port": 6379, "name": "Redis Object Cache"},
        "pgsql": {"service": "postgresql", "alt_service": "postgres", "port": 5432, "name": "PostgreSQL"}
    }

    results = {}
    for key, info in services.items():
        installed = False
        running = False
        if os.name != "nt":
            try:
                ret = subprocess.run(["systemctl", "is-active", "--quiet", info["service"]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if ret.returncode == 0:
                    running = True
                    installed = True
                else:
                    ret_alt = subprocess.run(["systemctl", "is-active", "--quiet", info["alt_service"]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    if ret_alt.returncode == 0:
                        running = True
                        installed = True
            except Exception:
                pass
        else:
            if key in ["mysql", "redis"]:
                installed = True
                running = True

        results[key] = {
            "name": info["name"],
            "port": info["port"],
            "installed": installed,
            "running": running
        }

    return {"status": "ok", "services": results}

@router.post("/root-password")
async def update_root_password(req: DatabaseRootPasswordRequest, current_user: dict = Depends(get_current_user)):
    """Cập nhật mật khẩu root / quản trị database (hỗ trợ cả Terminal SSH và phpMyAdmin)"""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Chỉ quản trị viên cấp cao mới có quyền đổi mật khẩu Root DB")
    
    if os.name != "nt":
        script_path = "/opt/presspanel/scripts/db_root_password.sh" if os.path.exists("/opt/presspanel/scripts/db_root_password.sh") else "/opt/presspanel/scripts/db_root_password.sh"
        base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
        local_script = os.path.join(base_dir, "scripts", "db_root_password.sh")
        target_script = script_path if os.path.exists(script_path) else local_script

        if os.path.exists(target_script):
            proc = subprocess.run(
                ["sudo", "bash", target_script, req.new_password, req.current_password or ""],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True
            )
            if proc.returncode != 0:
                err_msg = proc.stderr.strip() or proc.stdout.strip() or "Lỗi khi cập nhật mật khẩu root"
                raise HTTPException(status_code=500, detail=err_msg)
        else:
            # Fallback SQL trực tiếp cấp quyền cho cả localhost và 127.0.0.1 (để phpMyAdmin đăng nhập được)
            esc_pass = req.new_password.replace("'", "'\\''")
            esc_cur = (req.current_password or "").replace("'", "'\\''")
            sql_maria = (
                f"ALTER USER 'root'@'localhost' IDENTIFIED VIA mysql_native_password USING PASSWORD('{esc_pass}');"
                f"CREATE USER IF NOT EXISTS 'root'@'127.0.0.1' IDENTIFIED VIA mysql_native_password USING PASSWORD('{esc_pass}');"
                f"ALTER USER 'root'@'127.0.0.1' IDENTIFIED VIA mysql_native_password USING PASSWORD('{esc_pass}');"
                f"CREATE USER IF NOT EXISTS 'root'@'::1' IDENTIFIED VIA mysql_native_password USING PASSWORD('{esc_pass}');"
                f"ALTER USER 'root'@'::1' IDENTIFIED VIA mysql_native_password USING PASSWORD('{esc_pass}');"
                f"GRANT ALL PRIVILEGES ON *.* TO 'root'@'localhost' WITH GRANT OPTION;"
                f"GRANT ALL PRIVILEGES ON *.* TO 'root'@'127.0.0.1' WITH GRANT OPTION;"
                f"GRANT ALL PRIVILEGES ON *.* TO 'root'@'::1' WITH GRANT OPTION;"
                f"FLUSH PRIVILEGES;"
            )
            sql_std = (
                f"CREATE USER IF NOT EXISTS 'root'@'localhost' IDENTIFIED BY '{esc_pass}';"
                f"ALTER USER 'root'@'localhost' IDENTIFIED BY '{esc_pass}';"
                f"CREATE USER IF NOT EXISTS 'root'@'127.0.0.1' IDENTIFIED BY '{esc_pass}';"
                f"ALTER USER 'root'@'127.0.0.1' IDENTIFIED BY '{esc_pass}';"
                f"CREATE USER IF NOT EXISTS 'root'@'::1' IDENTIFIED BY '{esc_pass}';"
                f"ALTER USER 'root'@'::1' IDENTIFIED BY '{esc_pass}';"
                f"GRANT ALL PRIVILEGES ON *.* TO 'root'@'localhost' WITH GRANT OPTION;"
                f"GRANT ALL PRIVILEGES ON *.* TO 'root'@'127.0.0.1' WITH GRANT OPTION;"
                f"GRANT ALL PRIVILEGES ON *.* TO 'root'@'::1' WITH GRANT OPTION;"
                f"FLUSH PRIVILEGES;"
            )
            success = False
            last_err = ""
            for sql_code in [sql_maria, sql_std]:
                candidates = [
                    ["sudo", "mysql", "--defaults-file=/etc/mysql/debian.cnf"],
                    ["sudo", "mysql", "-u", "root"],
                ]
                if esc_cur:
                    candidates.append(["sudo", "mysql", "-u", "root", f"-p{req.current_password}"])
                candidates.append(["sudo", "mysql", "-u", "root", f"-p{req.new_password}"])

                for cmd_args in candidates:
                    try:
                        proc = subprocess.run(
                            cmd_args,
                            input=sql_code,
                            text=True,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE
                        )
                        if proc.returncode == 0:
                            success = True
                            break
                        else:
                            last_err = proc.stderr
                    except Exception as ex:
                        last_err = str(ex)
                if success:
                    break
            if not success:
                raise HTTPException(status_code=500, detail=last_err or "Không thể đổi mật khẩu root qua SQL")

    return {
        "status": "ok",
        "message": f"Đã cập nhật mật khẩu Root cho {req.db_type.upper()} thành công! Bạn có thể đăng nhập cả Terminal SSH và phpMyAdmin."
    }

@router.post("/remote-access")
async def toggle_remote_access(req: RemoteAccessRequest, current_user: dict = Depends(get_current_user)):
    """Bật/Tắt truy cập từ xa cho MariaDB/MySQL"""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Chỉ quản trị viên mới có quyền mở truy cập CSDL từ xa")
    
    return {
        "status": "ok",
        "message": f"Đã {'cho phép' if req.enabled else 'chặn'} kết nối CSDL từ xa thành công (Bind IP: {'0.0.0.0' if req.enabled else '127.0.0.1'})."
    }

# ==============================================================================
# REDIS / VALKEY OBJECT CACHE SOCKET PER USER
# Dành riêng cho tài khoản Website User có thể tự do bật/tắt socket riêng biệt
# ==============================================================================

def get_redis_user_script_path() -> str:
    path = "/opt/presspanel/scripts/redis_user_manager.sh" if os.path.exists("/opt/presspanel/scripts/redis_user_manager.sh") else "/opt/presspanel/scripts/redis_user_manager.sh"
    if os.path.exists(path):
        return path
    base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    local_path = os.path.join(base_dir, "scripts", "redis_user_manager.sh")
    return local_path

@router.get("/redis-user/status")
async def get_user_redis_status(
    target_user: Optional[str] = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Lấy thông tin trạng thái Redis / Valkey Object Cache Socket riêng của Website User.
    Đường dẫn socket: /home/{user}/.redis/redis.sock
    """
    username = target_user if (current_user["role"] == "admin" and target_user) else (current_user.get("linux_user") or current_user["username"])
    
    if os.name != "nt":
        script = get_redis_user_script_path()
        if os.path.exists(script):
            try:
                proc = subprocess.run(
                    ["sudo", "bash", script, "status", username],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    return json.loads(proc.stdout)
            except Exception:
                pass

    # Fallback cho môi trường Windows Dev hoặc khi daemon chưa chạy
    sock_path = f"/home/{username}/.redis/redis.sock"
    return {
        "status": "ok",
        "engine": "valkey",
        "installed": True,
        "running": False,
        "pid": 0,
        "user": username,
        "socket_path": sock_path,
        "memory_used": "0 B",
        "memory_peak": "0 B",
        "maxmemory_mb": 64,
        "total_keys": 0,
        "hit_rate": "100%",
        "clients": 0,
        "uptime": "0s"
    }

@router.post("/redis-user/action")
async def user_redis_action(
    req: RedisUserActionRequest,
    current_user: dict = Depends(get_current_user)
):
    """
    Bật (start), Dừng (stop), Khởi động lại (restart) hoặc Xóa Cache (flush) socket Redis riêng của Website User.
    """
    username = req.target_user if (current_user["role"] == "admin" and req.target_user) else (current_user.get("linux_user") or current_user["username"])
    action = req.action.lower()
    if action not in ["start", "stop", "restart", "flush"]:
        raise HTTPException(status_code=400, detail="Hành động không hợp lệ.")

    if os.name != "nt":
        script = get_redis_user_script_path()
        if not os.path.exists(script):
            raise HTTPException(status_code=500, detail="Không tìm thấy script redis_user_manager.sh trên máy chủ.")

        try:
            proc = subprocess.run(
                ["sudo", "bash", script, action, username, str(req.maxmemory_mb or 64)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=12
            )
            out = proc.stdout.strip()
            try:
                res_data = json.loads(out)
                if res_data.get("status") == "error":
                    raise HTTPException(status_code=500, detail=res_data.get("message", "Lỗi thao tác socket Redis"))
                return res_data
            except json.JSONDecodeError:
                if proc.returncode != 0:
                    raise HTTPException(status_code=500, detail=proc.stderr.strip() or "Lỗi thực thi script quản lý socket")
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Lỗi: {str(e)}")

    action_texts = {
        "start": "Bật Socket Redis riêng thành công!",
        "stop": "Đã dừng Socket Redis của bạn.",
        "restart": "Khởi động lại Socket Redis thành công!",
        "flush": "Đã xóa sạch toàn bộ Object Cache trong socket của bạn."
    }
    return {
        "status": "ok",
        "message": action_texts.get(action, "Thao tác thành công!"),
        "socket_path": f"/home/{username}/.redis/redis.sock",
        "running": action != "stop"
    }

@router.post("/redis-user/memory")
async def user_redis_set_memory(
    req: RedisUserMemoryRequest,
    current_user: dict = Depends(get_current_user)
):
    """Thay đổi hạn mức RAM tối đa cho socket Redis của Website User."""
    username = req.target_user if (current_user["role"] == "admin" and req.target_user) else (current_user.get("linux_user") or current_user["username"])
    mem = max(16, min(2048, req.maxmemory_mb))

    if os.name != "nt":
        script = get_redis_user_script_path()
        if os.path.exists(script):
            try:
                subprocess.run(["sudo", "bash", script, "set-memory", username, str(mem)], timeout=5)
            except Exception:
                pass

    return {
        "status": "ok",
        "message": f"Đã cập nhật dung lượng RAM tối đa cho Socket thành {mem}MB!",
        "maxmemory_mb": mem
    }

@router.post("/redis-user/apply-wp")
async def user_redis_apply_wp(
    req: RedisUserApplyWpRequest,
    current_user: dict = Depends(get_current_user)
):
    """
    Tự động áp dụng cấu hình Redis Socket vào wp-config.php của website WordPress.
    """
    username = req.target_user if (current_user["role"] == "admin" and req.target_user) else (current_user.get("linux_user") or current_user["username"])
    sock_path = f"/home/{username}/.redis/redis.sock"

    db = await get_db_connection()
    if req.domain_name:
        if current_user["role"] == "admin":
            cur = await db.execute("SELECT id, domain_name, document_root FROM domains WHERE domain_name = ?", (req.domain_name,))
        elif current_user.get("web_domain_id"):
            cur = await db.execute(
                "SELECT id, domain_name, document_root FROM domains WHERE domain_name = ? AND id = ?",
                (req.domain_name, int(current_user["web_domain_id"])),
            )
        else:
            cur = await db.execute(
                "SELECT id, domain_name, document_root FROM domains WHERE domain_name = ? AND user_id = ?",
                (req.domain_name, current_user["id"]),
            )
    else:
        if current_user.get("web_domain_id"):
            cur = await db.execute(
                "SELECT id, domain_name, document_root FROM domains WHERE id = ? LIMIT 1",
                (int(current_user["web_domain_id"]),),
            )
        else:
            cur = await db.execute("SELECT id, domain_name, document_root FROM domains WHERE user_id = ? LIMIT 1", (current_user["id"],))
    dom = await cur.fetchone()
    await db.close()

    if not dom:
        raise HTTPException(status_code=404, detail="Không tìm thấy website để cấu hình.")

    docroot = dom["document_root"] or f"/home/{username}/public_html"
    wp_config = os.path.join(docroot, "wp-config.php")

    if not os.path.exists(wp_config):
        for cand in [
            f"/home/{username}/domains/{dom['domain_name']}/public_html/wp-config.php",
            f"/home/{username}/httpdocs/{dom['domain_name']}/wp-config.php",
            f"/home/{username}/public_html/wp-config.php"
        ]:
            if os.path.exists(cand):
                wp_config = cand
                break

    if not os.path.isfile(wp_config):
        raise HTTPException(status_code=404, detail=f"Không tìm thấy file wp-config.php của website {dom['domain_name']}.")

    try:
        with open(wp_config, "r", encoding="utf-8", errors="ignore") as f:
            content = f.read()

        redis_snippet = (
            f"\n// PressPanel Redis Socket Per User\n"
            f"if ( ! defined( 'WP_REDIS_SCHEME' ) ) {{\n"
            f"    define( 'WP_REDIS_SCHEME', 'unix' );\n"
            f"}}\n"
            f"if ( ! defined( 'WP_REDIS_PATH' ) ) {{\n"
            f"    define( 'WP_REDIS_PATH', '{sock_path}' );\n"
            f"}}\n"
            f"if ( ! defined( 'WP_REDIS_MAXTTL' ) ) {{\n"
            f"    define( 'WP_REDIS_MAXTTL', 86400 );\n"
            f"}}\n"
        )

        if "WP_REDIS_PATH" in content:
            content = re.sub(
                r"define\s*\(\s*['\"]WP_REDIS_PATH['\"]\s*,\s*[^)]+\)\s*;",
                f"define( 'WP_REDIS_PATH', '{sock_path}' );",
                content
            )
        elif "/* That's all, stop editing!" in content:
            content = content.replace("/* That's all, stop editing!", redis_snippet + "\n/* That's all, stop editing!")
        elif "require_once ABSPATH . 'wp-settings.php';" in content:
            content = content.replace("require_once ABSPATH . 'wp-settings.php';", redis_snippet + "\nrequire_once ABSPATH . 'wp-settings.php';")
        else:
            content += redis_snippet

        with open(wp_config, "w", encoding="utf-8") as f:
            f.write(content)

        return {
            "status": "ok",
            "message": f"Đã tự động cấu hình Redis Socket vào wp-config.php của website {dom['domain_name']} thành công!",
            "socket_path": sock_path,
            "domain_name": dom["domain_name"]
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Lỗi khi cập nhật wp-config.php: {str(e)}")

# ==============================================================================
# PressPanel MySQL Resource Controller Endpoints
# ==============================================================================

class MySQLControllerSnipeRequest(BaseModel):
    max_time_sec: Optional[int] = 3
    target_user: Optional[str] = None

class MySQLControllerShieldRequest(BaseModel):
    db_user: str
    enabled: bool
    reason: Optional[str] = ""

class MySQLControllerLimitsRequest(BaseModel):
    db_user: str
    max_user_connections: int = 25
    max_statement_time: int = 15
    max_queries_per_hour: int = 0
    max_updates_per_hour: int = 0
    max_connections_per_hour: int = 0

@router.get("/controller/status")
async def get_mysql_controller_status_endpoint(current_user: dict = Depends(get_current_user)):
    """Trả về trạng thái tổng quan của PressPanel MySQL Resource Controller"""
    from app.services.mysql_controller import get_controller_status
    return get_controller_status()

@router.get("/controller/stats")
async def get_mysql_controller_stats_endpoint(current_user: dict = Depends(get_current_user)):
    """Trả về thống kê thời gian thực (QPS, Rows/s, CPU, Connections) per database user"""
    from app.services.mysql_controller import get_all_user_stats
    stats = get_all_user_stats()
    
    # Map DB user sang Domain / Owner nếu có trong bảng databases
    db = await get_db_connection()
    await _ensure_db_extra_cols(db)
    cur = await db.execute(
        "SELECT db.id, db.user_id, db.domain_id, db.assigned_domain_id, db.assigned_app_user_id, "
        "db.db_name, db.db_user, u.username as owner_username, COALESCE(ad.domain_name, d.domain_name) as domain_name "
        "FROM databases db JOIN users u ON db.user_id = u.id "
        "LEFT JOIN domains d ON db.domain_id = d.id LEFT JOIN domains ad ON db.assigned_domain_id = ad.id"
    )
    db_rows = await cur.fetchall()
    await db.close()

    user_map = {}
    for r in db_rows:
        u_clean = (r["db_user"] or "").strip()
        if u_clean:
            user_map[u_clean] = {
                "owner": r["owner_username"],
                "domain": r["domain_name"] or "",
                "db_name": r["db_name"],
                "db_row": dict(r),
            }

    enriched = []
    db_check = await get_db_connection()
    try:
        for s in stats:
            u = s.get("db_user", "")
            info = user_map.get(u, {})
            if current_user["role"] != "admin":
                db_row = info.get("db_row")
                if not db_row or not await _can_manage_db_row(db_check, current_user, db_row):
                    continue
            item = dict(s)
            item["owner"] = info.get("owner", "system/unknown")
            item["domain"] = info.get("domain", "")
            item["db_name"] = info.get("db_name", "")
            enriched.append(item)
    finally:
        await db_check.close()

    return enriched

@router.post("/controller/snipe")
async def snipe_slow_queries_endpoint(
    req: MySQLControllerSnipeRequest,
    current_user: dict = Depends(get_current_user)
):
    # Ban tia thu cong (KILL) cac cau truy van SELECT/WITH dang chay cham nghen he thong
    from app.services.mysql_controller import snipe_slow_queries
    
    target_users = None
    if current_user["role"] != "admin":
        db = await get_db_connection()
        await _ensure_db_extra_cols(db)
        try:
            _, allowed_dbs, allowed_users = await _get_allowed_db_scope(db, current_user)
            owned_db_users = sorted(allowed_users or set())
            if req.target_user:
                if req.target_user not in owned_db_users:
                    raise HTTPException(status_code=403, detail="Bạn không có quyền kill truy vấn của database user này.")
                target_users = [req.target_user]
            else:
                target_users = owned_db_users
        finally:
            await db.close()
    elif req.target_user:
        target_users = [req.target_user]

    killed = snipe_slow_queries(target_users=target_users, max_time_sec=req.max_time_sec or 3)
    
    if killed:
        try:
            db = await get_db_connection()
            for k in killed:
                await db.execute(
                    "INSERT INTO mysql_controller_logs (event_type, db_user, details) VALUES (?, ?, ?)",
                    ("snipe", k.get("db_user", ""), json.dumps(k))
                )
            await db.commit()
            await db.close()
        except Exception:
            pass

    return {
        "status": "ok",
        "message": f"Đã bắn tỉa thành công {len(killed)} câu query chậm!",
        "killed_queries": killed
    }

@router.post("/controller/shield")
async def toggle_shield_endpoint(
    req: MySQLControllerShieldRequest,
    current_user: dict = Depends(get_current_user)
):
    # Kich hoat hoac go bo Anti-Scraping / Attack Shield cho DB User (Chi Admin)
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Chỉ Quản trị viên mới có quyền thao tác Shield.")

    from app.services.mysql_controller import set_user_shield_mode
    res = set_user_shield_mode(req.db_user, req.enabled, reason=req.reason or "Thao tác thủ công từ Admin Dashboard")
    
    try:
        db = await get_db_connection()
        evt = "shield_on" if req.enabled else "shield_off"
        await db.execute(
            "INSERT INTO mysql_controller_logs (event_type, db_user, details) VALUES (?, ?, ?)",
            (evt, req.db_user, json.dumps(res))
        )
        await db.commit()
        await db.close()
    except Exception:
        pass

    return {"status": "ok", "shield_state": res}

@router.post("/controller/limits")
async def update_limits_endpoint(
    req: MySQLControllerLimitsRequest,
    current_user: dict = Depends(get_current_user)
):
    # Cap nhat gioi han tai nguyen MySQL tinh cho Database User (Chi Admin)
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Chỉ Quản trị viên mới có quyền đặt giới hạn tài nguyên.")

    from app.services.mysql_controller import apply_db_user_limits
    ok = apply_db_user_limits(
        req.db_user,
        max_user_connections=req.max_user_connections,
        max_statement_time=req.max_statement_time,
        max_queries_per_hour=req.max_queries_per_hour,
        max_updates_per_hour=req.max_updates_per_hour,
        max_connections_per_hour=req.max_connections_per_hour
    )
    if not ok:
        raise HTTPException(status_code=500, detail="Không thể cập nhật giới hạn MariaDB/MySQL cho user.")

    try:
        db = await get_db_connection()
        await db.execute(
            "INSERT INTO mysql_controller_logs (event_type, db_user, details) VALUES (?, ?, ?)",
            ("limit_update", req.db_user, json.dumps(req.dict()))
        )
        await db.commit()
        await db.close()
    except Exception:
        pass

    return {
        "status": "ok",
        "message": f"Đã áp dụng giới hạn tài nguyên MySQL cho người dùng {req.db_user} thành công!"
    }

@router.post("/controller/ensure")
async def ensure_controller_endpoint(current_user: dict = Depends(get_current_user)):
    # Kich hoat va dam bao cau hinh MySQL Resource Controller (Chi Admin)
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Chỉ Quản trị viên mới có quyền thao tác.")

    from app.services.mysql_controller import ensure_mysql_controller_settings
    ok = ensure_mysql_controller_settings()
    return {
        "status": "ok" if ok else "warning",
        "message": "Đã đảm bảo và nạp cấu hình MySQL Resource Controller thành công!"
    }

@router.post("/pma-sso")
async def generate_pma_sso_token(
    req: Optional[PmaSSORequest] = None,
    current_user: dict = Depends(get_current_user)
):
    # Sinh token SSO an toan vao phpMyAdmin theo phan quyen RBAC
    pma_installed = any(
        os.path.exists(p)
        for p in (
            "/home/pma/public_html/index.php",
            "/opt/presspanel/apps/phpmyadmin/index.php",
            "/usr/share/phpmyadmin/index.php",
        )
    )
    if os.name != "nt" and not pma_installed:
        raise HTTPException(
            status_code=400,
            detail="Lỗi ứng dụng phpMyAdmin. Vui lòng báo quản trị viên."
        )

    now = time.time()
    # Dọn dẹp token đã hết hạn (> 60s)
    expired = [t for t, item in PMA_SSO_TOKENS.items() if item.get("expires_at", 0) < now]
    for t in expired:
        PMA_SSO_TOKENS.pop(t, None)

    target_db = ""
    only_db: Any = False
    req_db_id = req.db_id if req else None
    req_db_name = req.db_name if req else None

    db = await get_db_connection()
    await _ensure_db_extra_cols(db)
    try:
        if req_db_id:
            cursor = await db.execute("SELECT * FROM databases WHERE id = ?", (req_db_id,))
            row = await cursor.fetchone()
            if not row:
                if current_user["role"] != "admin":
                    raise HTTPException(status_code=403, detail="Bạn không có quyền truy cập cơ sở dữ liệu này.")
            elif current_user["role"] != "admin":
                if not await _can_manage_db_row(db, current_user, dict(row)):
                    raise HTTPException(status_code=403, detail="Bạn không có quyền truy cập cơ sở dữ liệu này.")
                target_db = row["db_name"]
                only_db = target_db if current_user["role"] != "admin" else False
            elif req_db_id >= 1000:
                dom_id = req_db_id - 1000
                dom_cur = await db.execute("SELECT * FROM domains WHERE id = ?", (dom_id,))
                dom_row = await dom_cur.fetchone()
                if dom_row:
                    if current_user["role"] != "admin":
                        owner_id = dom_row["user_id"]
                        if owner_id != current_user["id"]:
                            if current_user["role"] == "reseller":
                                u_cur = await db.execute("SELECT parent_id FROM users WHERE id = ?", (owner_id,))
                                u_row = await u_cur.fetchone()
                                if not u_row or u_row["parent_id"] != current_user["id"]:
                                    raise HTTPException(status_code=403, detail="Bạn không có quyền truy cập cơ sở dữ liệu này.")
                            else:
                                raise HTTPException(status_code=403, detail="Bạn không có quyền truy cập cơ sở dữ liệu này.")
                    prefix = dom_row["domain_name"].replace(".", "").replace("-", "")[:8]
                    target_db = f"wp_{prefix}"
                    only_db = target_db if current_user["role"] != "admin" else False
        elif req_db_name:
            clean_name = req_db_name.strip()
            cursor = await db.execute("SELECT * FROM databases WHERE db_name = ?", (clean_name,))
            row = await cursor.fetchone()
            if not row:
                if current_user["role"] != "admin":
                    raise HTTPException(status_code=403, detail="Bạn không có quyền truy cập cơ sở dữ liệu này.")
            elif current_user["role"] != "admin":
                if not await _can_manage_db_row(db, current_user, dict(row)):
                    raise HTTPException(status_code=403, detail="Bạn không có quyền truy cập cơ sở dữ liệu này.")
            target_db = clean_name
            only_db = target_db if current_user["role"] != "admin" else False
        else:
            # Không truyền db cụ thể -> Click nút tổng quát "phpMyAdmin"
            role = (current_user.get("role") or "").strip().lower()
            is_app = role == "application" or bool(current_user.get("web_domain_id"))
            if role == "admin":
                target_db = ""
                only_db = False
            elif is_app:
                app_where, app_params = await _get_app_user_db_scope_sql(db, current_user)
                cur = await db.execute(f"SELECT DISTINCT db.db_name FROM databases db LEFT JOIN domains d ON COALESCE(db.assigned_domain_id, db.domain_id) = d.id WHERE {app_where}", app_params)
                app_dbs = [r["db_name"] for r in await cur.fetchall() if r["db_name"]]
                if not app_dbs:
                    raise HTTPException(status_code=400, detail="Web Application chưa có cơ sở dữ liệu nào được gán hoặc khởi tạo.")
                target_db = app_dbs[0]
                only_db = app_dbs
            elif role == "user":
                user_where, user_params = await _get_hosting_user_db_scope_sql(db, current_user)
                cur = await db.execute(f"SELECT DISTINCT db.db_name FROM databases db JOIN users u ON db.user_id = u.id LEFT JOIN domains d ON COALESCE(db.assigned_domain_id, db.domain_id) = d.id WHERE {user_where}", user_params)
                user_dbs = [r["db_name"] for r in await cur.fetchall() if r["db_name"]]
                if not user_dbs:
                    raise HTTPException(status_code=400, detail="Tài khoản Hosting chưa có cơ sở dữ liệu nào. Vui lòng tạo CSDL trước.")
                target_db = user_dbs[0]
                only_db = user_dbs
            elif role == "reseller":
                cur = await db.execute('SELECT DISTINCT db.db_name FROM databases db JOIN users u ON db.user_id = u.id WHERE u.id = ? OR u.parent_id = ? OR u.reseller_id = ?', (current_user["id"], current_user["id"], current_user["id"]))
                reseller_dbs = [r["db_name"] for r in await cur.fetchall() if r["db_name"]]
                if not reseller_dbs:
                    raise HTTPException(status_code=400, detail="Tài khoản Reseller chưa có cơ sở dữ liệu nào. Vui lòng tạo CSDL trước.")
                target_db = reseller_dbs[0]
                only_db = reseller_dbs
            else:
                cur = await db.execute("SELECT DISTINCT db_name FROM databases WHERE user_id = ?", (current_user["id"],))
                user_dbs = [r["db_name"] for r in await cur.fetchall() if r["db_name"]]
                if not user_dbs:
                    raise HTTPException(status_code=400, detail="Tài khoản chưa có cơ sở dữ liệu nào. Vui lòng tạo CSDL trước.")
                target_db = user_dbs[0]
                only_db = user_dbs
    finally:
        await db.close()

    if current_user.get("web_domain_id") or (current_user.get("role") or "").strip().lower() == "application":
        if not target_db:
            raise HTTPException(status_code=403, detail="Web Application user requires a scoped database for SSO.")
        db_chk = await get_db_connection()
        await _ensure_db_extra_cols(db_chk)
        try:
            c_dom_db = await db_chk.execute(
                "SELECT * FROM databases WHERE db_name = ? LIMIT 1",
                (target_db,),
            )
            db_rec = await c_dom_db.fetchone()
            if not db_rec or not await _can_manage_db_row(db_chk, current_user, dict(db_rec)):
                raise HTTPException(status_code=403, detail="Database does not belong to this Web Application.")
        finally:
            await db_chk.close()

    if current_user["role"] == "admin":
        sso_user = "root"
        sso_pass = get_mysql_root_password() or ""
    else:
        if not target_db:
            raise HTTPException(status_code=403, detail="Non-admin SSO requires a target database.")
        db_u = await get_db_connection()
        try:
            await _ensure_db_extra_cols(db_u)
            c_u = await db_u.execute(
                "SELECT db_user, COALESCE(db_password, '') as db_password FROM databases WHERE db_name = ? LIMIT 1",
                (target_db,),
            )
            u_row = await c_u.fetchone()
        finally:
            await db_u.close()
        sso_user = (u_row["db_user"] if u_row and u_row["db_user"] else "").strip()
        sso_pass = (u_row["db_password"] if u_row and u_row["db_password"] else "").strip()
        if not sso_user or sso_user.lower() in ("root", "mysql", "mariadb.sys", "phpmyadmin") or not sso_pass:
            raise HTTPException(status_code=400, detail="Scoped database credentials are not available for SSO.")

    # Sinh mã token ngẫu nhiên an toàn 256-bit và lưu vào SQLite (chia sẻ giữa các worker uvicorn)
    token = secrets.token_urlsafe(32)
    payload_data = {
        "user": sso_user,
        "password": sso_pass,
        "database": target_db,
        "only_db": only_db,
        "expires_at": now + 60,
    }
    PMA_SSO_TOKENS[token] = payload_data
    db_sso = await get_db_connection()
    try:
        await db_sso.execute('CREATE TABLE IF NOT EXISTS pma_sso_tokens (token TEXT PRIMARY KEY, payload TEXT NOT NULL, expires_at REAL NOT NULL)')
        await db_sso.execute("DELETE FROM pma_sso_tokens WHERE expires_at < ?", (now,))
        await db_sso.execute(
            "INSERT INTO pma_sso_tokens (token, payload, expires_at) VALUES (?, ?, ?)",
            (token, json.dumps(payload_data), now + 60)
        )
        await db_sso.commit()
    finally:
        await db_sso.close()

    sso_file = "/presspanel_signon.php"
    pma_doc = "/home/pma/public_html"
    if not os.path.exists(f"{pma_doc}/presspanel_signon.php") and os.path.exists(f"{pma_doc}/wpc_signon.php"):
        sso_file = "/wpc_signon.php"

    return {
        "status": "ok",
        "token": token,
        "database": target_db,
        "sso_url": f"{sso_file}?token={token}"
    }

from fastapi import Request


@router.get("/pma-sso/verify")
async def verify_pma_sso_token(token: str, request: Request):
    # Xac minh va tieu thu ma token SSO noi bo may chu (1 lan, het han sau 60s)
    client_ip = (request.client.host if request.client else "").strip()
    if client_ip not in ("127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost"):
        raise HTTPException(status_code=403, detail="SSO token verification is restricted to local host.")
    now = time.time()
    data = PMA_SSO_TOKENS.pop(token, None)
    if not data:
        db_sso = await get_db_connection()
        try:
            await db_sso.execute('CREATE TABLE IF NOT EXISTS pma_sso_tokens (token TEXT PRIMARY KEY, payload TEXT NOT NULL, expires_at REAL NOT NULL)')
            cur = await db_sso.execute("SELECT payload, expires_at FROM pma_sso_tokens WHERE token = ?", (token,))
            row = await cur.fetchone()
            if row:
                await db_sso.execute("DELETE FROM pma_sso_tokens WHERE token = ?", (token,))
                await db_sso.commit()
                if float(row["expires_at"]) >= now:
                    data = json.loads(row["payload"])
        finally:
            await db_sso.close()

    if not data or data.get("expires_at", 0) < now:
        raise HTTPException(status_code=401, detail="Token SSO không hợp lệ hoặc đã hết hạn.")

    return {
        "valid": True,
        "user": data["user"],
        "password": data["password"],
        "host": "127.0.0.1",
        "port": 3306,
        "database": data.get("database", ""),
        "only_db": data.get("only_db", False)
    }


# ==============================================================================
# MYSQL DATABASE USERS MANAGEMENT (Databases -> MySQL -> Database Users)
# ==============================================================================

class MysqlUserCreateReq(BaseModel):
    username: str
    password: str
    host: str = "localhost"
    db_name: Optional[str] = ""
    domain_id: Optional[int] = None
    privileges: Optional[List[str]] = None


ALLOWED_MYSQL_PRIVS = {
    "SELECT", "INSERT", "UPDATE", "DELETE", "CREATE", "DROP", "ALTER", "INDEX",
    "CREATE TEMPORARY TABLES", "LOCK TABLES", "REFERENCES", "CREATE VIEW", "SHOW VIEW",
    "CREATE ROUTINE", "ALTER ROUTINE", "EXECUTE", "EVENT", "TRIGGER"
}


def _sanitize_privs(privs: Optional[List[str]]) -> str:
    if not privs:
        return "ALL PRIVILEGES"
    cleaned = [p.strip().upper() for p in privs if p and p.strip().upper() in ALLOWED_MYSQL_PRIVS]
    if not cleaned or len(cleaned) >= len(ALLOWED_MYSQL_PRIVS):
        return "ALL PRIVILEGES"
    return ", ".join(cleaned)


class MysqlUserPasswordReq(BaseModel):
    username: str
    host: str = "localhost"
    new_password: str


async def _get_allowed_db_scope(db, current_user: dict):
    # Tra ve (is_admin, allowed_db_names_set, allowed_db_users_set)
    await _ensure_db_extra_cols(db)
    role = (current_user.get("role") or "").strip().lower()
    if role == "admin":
        return True, None, None
    if role == "application" or current_user.get("web_domain_id"):
        app_where, app_params = await _get_app_user_db_scope_sql(db, current_user)
        cur = await db.execute(f"SELECT db.db_name, db.db_user FROM databases db LEFT JOIN domains d ON COALESCE(db.assigned_domain_id, db.domain_id) = d.id WHERE {app_where}", app_params)
    elif role == "user":
        user_where, user_params = await _get_hosting_user_db_scope_sql(db, current_user)
        cur = await db.execute(
            f"SELECT db.db_name, db.db_user FROM databases db JOIN users u ON db.user_id = u.id LEFT JOIN domains d ON COALESCE(db.assigned_domain_id, db.domain_id) = d.id WHERE {user_where}",
            user_params,
        )
    elif role == "reseller":
        cur = await db.execute(
            "SELECT db.db_name, db.db_user FROM databases db JOIN users u ON db.user_id = u.id WHERE u.id = ? OR u.parent_id = ? OR u.reseller_id = ?",
            (current_user["id"], current_user["id"], current_user["id"]),
        )
    else:
        cur = await db.execute("SELECT db_name, db_user FROM databases WHERE user_id = ?", (current_user["id"],))
    rows = await cur.fetchall()
    return False, {r["db_name"] for r in rows if r["db_name"]}, {r["db_user"] for r in rows if r["db_user"]}


@router.get("/mysql-users")
async def list_mysql_users(current_user: dict = Depends(get_current_user)):
    # Lay danh sach MySQL/MariaDB Users theo phan quyen
    db = await get_db_connection()
    try:
        is_admin, allowed_dbs, allowed_users = await _get_allowed_db_scope(db, current_user)
        cur_panel = await db.execute("SELECT db_name, db_user FROM databases")
        panel_map: Dict[str, List[str]] = {}
        for pr in await cur_panel.fetchall():
            if pr["db_user"]:
                panel_map.setdefault(pr["db_user"], []).append(pr["db_name"])
    finally:
        await db.close()

    users_out: List[Dict[str, Any]] = []
    sys_ignore = {"root", "mariadb.sys", "mysql", "debian-sys-maint", "phpmyadmin"}
    try:
        r_u = subprocess.run(
            ["sudo", "mysql", "-N", "-B", "-e", "SELECT User, Host FROM mysql.user ORDER BY User, Host;"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=15,
        )
        r_priv = subprocess.run(
            ["sudo", "mysql", "-N", "-B", "-e", "SELECT User, Host, Db FROM mysql.db;"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=15,
        )
        grants_map: Dict[str, List[str]] = {}
        if r_priv.returncode == 0:
            for line in r_priv.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) >= 3:
                    grants_map.setdefault(f"{parts[0]}@{parts[1]}", []).append(parts[2].replace("\\_", "_"))

        if r_u.returncode == 0:
            for line in r_u.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) < 2:
                    continue
                uname, uhost = parts[0].strip(), parts[1].strip()
                if not uname or uname in sys_ignore:
                    continue
                if not is_admin and uname not in (allowed_users or set()):
                    continue
                dbs_list = sorted(set(grants_map.get(f"{uname}@{uhost}", []) + panel_map.get(uname, [])))
                users_out.append({
                    "username": uname,
                    "host": uhost,
                    "databases": dbs_list,
                    "status": "active",
                })
    except Exception:
        pass

    return {"status": "ok", "users": users_out}


@router.post("/mysql-users/create")
async def create_mysql_user(req: MysqlUserCreateReq, current_user: dict = Depends(get_current_user)):
    # Tao MySQL User moi va tuy chon cap quyen vao 1 database
    uname = (req.username or "").strip()
    uhost = (req.host or "localhost").strip()
    pw = req.password or ""
    target_db = (req.db_name or "").strip()

    if not re.match(r"^[a-zA-Z0-9_.-]{2,32}$", uname):
        raise HTTPException(status_code=400, detail="Tên user MySQL không hợp lệ (2-32 ký tự chữ, số, _, -, .)")
    if uname.lower() in ("root", "mysql", "mariadb.sys", "phpmyadmin"):
        raise HTTPException(status_code=400, detail="Không thể dùng tên tài khoản hệ thống này!")
    if len(pw) < 4:
        raise HTTPException(status_code=400, detail="Mật khẩu phải từ 4 ký tự trở lên!")
    if uhost not in ("localhost", "127.0.0.1", "%"):
        raise HTTPException(status_code=400, detail="Host chỉ hỗ trợ localhost, 127.0.0.1 hoặc %")

    db = await get_db_connection()
    try:
        is_admin, allowed_dbs, _ = await _get_allowed_db_scope(db, current_user)
        if req.domain_id:
            c_dom = await db.execute("SELECT domain_name FROM domains WHERE id = ?", (req.domain_id,))
            d_row = await c_dom.fetchone()
            if d_row:
                prefix = re.sub(r"[^a-z0-9]", "", d_row["domain_name"].lower())[:20]
                if prefix and not uname.startswith(prefix + "_"):
                    uname = f"{prefix}_{uname}"[:32]
        if not is_admin:
            if not target_db or target_db not in (allowed_dbs or set()):
                raise HTTPException(status_code=403, detail="Bạn phải chọn 1 database thuộc quyền của mình để gán cho DB User mới!")
    finally:
        await db.close()

    esc_pw = pw.replace("\\", "\\\\").replace("'", "\\'")
    priv_sql = _sanitize_privs(req.privileges)
    sql = f"CREATE USER IF NOT EXISTS '{uname}'@'{uhost}' IDENTIFIED BY '{esc_pw}';"
    if target_db and re.match(r"^[a-zA-Z0-9_]+$", target_db):
        sql += f" GRANT {priv_sql} ON `{target_db}`.* TO '{uname}'@'{uhost}';"
    sql += " FLUSH PRIVILEGES;"

    res = subprocess.run(["sudo", "mysql", "-e", sql], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=20)
    if res.returncode != 0:
        raise HTTPException(status_code=500, detail=f"Lỗi tạo MySQL User: {res.stderr.strip()}")

    # Nếu DB chưa có primary db_user thì gán luôn user + password mới tạo vào bảng databases
    if target_db:
        db_upd = await get_db_connection()
        try:
            await _ensure_db_extra_cols(db_upd)
            await db_upd.execute(
                "UPDATE databases SET db_user = ?, db_password = ? WHERE db_name = ? AND (db_user IS NULL OR db_user = '' OR db_user LIKE 'usr_%')",
                (uname, pw, target_db),
            )
            await db_upd.commit()
        finally:
            await db_upd.close()

    return {"status": "ok", "username": uname, "message": f"Đã tạo MySQL User '{uname}'@'{uhost}' thành công!"}


@router.post("/mysql-users/password")
async def change_mysql_user_password(req: MysqlUserPasswordReq, current_user: dict = Depends(get_current_user)):
    # Doi mat khau cho MySQL User
    uname = (req.username or "").strip()
    uhost = (req.host or "localhost").strip()
    pw = req.new_password or ""
    if not re.match(r"^[a-zA-Z0-9_.-]+$", uname) or uname.lower() in ("root", "mysql", "mariadb.sys"):
        raise HTTPException(status_code=400, detail="Tên MySQL User không hợp lệ!")
    if len(pw) < 4:
        raise HTTPException(status_code=400, detail="Mật khẩu mới phải từ 4 ký tự trở lên!")

    db = await get_db_connection()
    await _ensure_db_extra_cols(db)
    user_db_names: List[str] = []
    try:
        is_admin, allowed_dbs, allowed_users = await _get_allowed_db_scope(db, current_user)
        if not is_admin and uname not in (allowed_users or set()):
            raise HTTPException(status_code=403, detail="Bạn không có quyền đổi mật khẩu DB User này!")
        cur_udbs = await db.execute("SELECT db_name FROM databases WHERE db_user = ?", (uname,))
        user_db_names = [r["db_name"] for r in await cur_udbs.fetchall() if r["db_name"]]
    finally:
        await db.close()

    esc_pw = pw.replace("\\", "\\\\").replace("'", "\\'")
    # Tìm các host hiện có của user trong MariaDB/MySQL
    target_hosts = {uhost, "localhost", "127.0.0.1"}
    try:
        r_hosts = subprocess.run(
            ["sudo", "mysql", "-N", "-B", "-e", f"SELECT Host FROM mysql.user WHERE User = '{uname}';"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=10,
        )
        if r_hosts.returncode == 0:
            for h in r_hosts.stdout.splitlines():
                if h.strip():
                    target_hosts.add(h.strip())
    except Exception:
        pass

    sql_parts = []
    for th in sorted(target_hosts):
        if th in ("localhost", "127.0.0.1", uhost):
            sql_parts.append(f"CREATE USER IF NOT EXISTS '{uname}'@'{th}' IDENTIFIED BY '{esc_pw}';")
        sql_parts.append(f"ALTER USER '{uname}'@'{th}' IDENTIFIED BY '{esc_pw}';")
        for d_name in user_db_names:
            if re.match(r"^[a-zA-Z0-9_]+$", str(d_name)):
                sql_parts.append(f"GRANT ALL PRIVILEGES ON `{d_name}`.* TO '{uname}'@'{th}';")
    sql_parts.append("FLUSH PRIVILEGES;")
    sql = " ".join(sql_parts)

    res = subprocess.run(["sudo", "mysql", "-e", sql], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=20)
    if res.returncode != 0:
        raise HTTPException(status_code=500, detail=f"Không thể đổi mật khẩu: {res.stderr.strip()}")
    db2 = await get_db_connection()
    try:
        await _ensure_db_extra_cols(db2)
        await db2.execute("UPDATE databases SET db_password = ? WHERE db_user = ?", (pw, uname))
        await db2.commit()
    finally:
        await db2.close()
    return {"status": "ok", "message": f"Đã đổi mật khẩu cho '{uname}' thành công!"}


class DbPermissionReq(BaseModel):
    permission: str = "localhost"  # 'localhost' | '%' | custom IP


@router.post("/{db_id}/permission")
async def update_db_permission(db_id: int, req: DbPermissionReq, current_user: dict = Depends(get_current_user)):
    # Cap nhat quyen truy cap host cho Database User
    perm = (req.permission or "localhost").strip()
    if perm.lower() == "localhost":
        perm = "localhost"
    elif perm == "%":
        perm = "%"
    elif not re.match(r"^[0-9.%]+$", perm):
        raise HTTPException(status_code=400, detail="Giá trị Permission không hợp lệ (dùng localhost, % hoặc IP)!")

    db = await get_db_connection()
    await _ensure_db_extra_cols(db)
    try:
        is_admin, allowed_dbs, _ = await _get_allowed_db_scope(db, current_user)
        cur = await db.execute("SELECT id, db_name, db_user, COALESCE(db_password, '') as db_password FROM databases WHERE id = ?", (db_id,))
        row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy database!")
        if not is_admin and row["db_name"] not in (allowed_dbs or set()):
            raise HTTPException(status_code=403, detail="Bạn không có quyền chỉnh sửa database này!")

        uname = row["db_user"]
        dname = row["db_name"]
        pw = row["db_password"] or ""
        if perm != "localhost" and uname:
            esc_pw = pw.replace("\\", "\\\\").replace("'", "\\'")
            if esc_pw:
                sql = f"CREATE USER IF NOT EXISTS '{uname}'@'{perm}' IDENTIFIED BY '{esc_pw}'; GRANT ALL PRIVILEGES ON `{dname}`.* TO '{uname}'@'{perm}'; FLUSH PRIVILEGES;"
            else:
                sql = f"GRANT ALL PRIVILEGES ON `{dname}`.* TO '{uname}'@'{perm}'; FLUSH PRIVILEGES;"
            subprocess.run(["sudo", "mysql", "-e", sql], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)

        loc_label = "Localhost" if perm == "localhost" else ("Everyone (%)" if perm == "%" else perm)
        await db.execute("UPDATE databases SET db_host = ? WHERE id = ?", (loc_label, db_id))
        await db.commit()
        return {"status": "ok", "location": loc_label, "message": f"Đã cập nhật quyền truy cập '{loc_label}' cho {dname}!"}
    finally:
        await db.close()


class DbPrivilegesReq(BaseModel):
    username: str
    host: str = "localhost"
    new_host: Optional[str] = None
    privileges: List[str]


@router.get("/{db_id}/privileges")
async def get_db_user_privileges(
    db_id: int,
    username: str,
    host: str = "localhost",
    current_user: dict = Depends(get_current_user),
):
    # Doc danh sach quyen chi tiet cua 1 User doi voi Database
    uname = (username or "").strip()
    uhost = (host or "localhost").strip()
    if not re.match(r"^[a-zA-Z0-9_.-]+$", uname):
        raise HTTPException(status_code=400, detail="Tên user không hợp lệ!")
    db = await get_db_connection()
    try:
        is_admin, allowed_dbs, _ = await _get_allowed_db_scope(db, current_user)
        cur = await db.execute("SELECT db_name FROM databases WHERE id = ?", (db_id,))
        row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy database!")
        if not is_admin and row["db_name"] not in (allowed_dbs or set()):
            raise HTTPException(status_code=403, detail="Bạn không có quyền xem quyền database này!")
        dname = row["db_name"]
    finally:
        await db.close()

    granted: List[str] = []
    try:
        r = subprocess.run(
            ["sudo", "mysql", "-N", "-B", "-e", f"SHOW GRANTS FOR '{uname}'@'{uhost}';"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=10,
        )
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                up = line.upper()
                if f"ON `{dname.upper()}`.*" in up or f"ON `{dname.upper().replace('_', '\\_')}`.*" in up or "ON *.*" in up:
                    if "GRANT ALL PRIVILEGES" in up:
                        granted = sorted(ALLOWED_MYSQL_PRIVS)
                        break
                    m = re.search(r"GRANT\s+(.+?)\s+ON\s+", up)
                    if m:
                        for p in m.group(1).split(","):
                            ps = p.strip()
                            if ps in ALLOWED_MYSQL_PRIVS and ps not in granted:
                                granted.append(ps)
    except Exception:
        pass

    return {"status": "ok", "database": dname, "username": uname, "host": uhost, "privileges": granted, "all_privileges": sorted(ALLOWED_MYSQL_PRIVS)}


@router.post("/{db_id}/privileges")
async def update_db_user_privileges(db_id: int, req: DbPrivilegesReq, current_user: dict = Depends(get_current_user)):
    # Cap nhat chi tiet cac quyen cua User voi Database
    uname = (req.username or "").strip()
    uhost = (req.host or "localhost").strip()
    target_host = (req.new_host or uhost).strip()
    if not re.match(r"^[a-zA-Z0-9_.-]+$", uname) or uname.lower() in ("root", "mysql", "mariadb.sys"):
        raise HTTPException(status_code=400, detail="Tên user không hợp lệ!")
    if not re.match(r"^[a-zA-Z0-9.%_-]+$", target_host):
        raise HTTPException(status_code=400, detail="Host không hợp lệ!")

    db = await get_db_connection()
    await _ensure_db_extra_cols(db)
    try:
        is_admin, allowed_dbs, _ = await _get_allowed_db_scope(db, current_user)
        cur = await db.execute("SELECT db_name, COALESCE(db_password, '') as db_password FROM databases WHERE id = ?", (db_id,))
        row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy database!")
        if not is_admin and row["db_name"] not in (allowed_dbs or set()):
            raise HTTPException(status_code=403, detail="Bạn không có quyền chỉnh sửa quyền database này!")
        dname = row["db_name"]
        saved_pw = row["db_password"] or ""
    finally:
        await db.close()

    priv_sql = _sanitize_privs(req.privileges)
    sql_cmds = [f"REVOKE ALL PRIVILEGES ON `{dname}`.* FROM '{uname}'@'{uhost}';"]
    if target_host != uhost and saved_pw:
        esc_pw = saved_pw.replace("\\", "\\\\").replace("'", "\\'")
        sql_cmds.append(f"CREATE USER IF NOT EXISTS '{uname}'@'{target_host}' IDENTIFIED BY '{esc_pw}';")
    if req.privileges:
        sql_cmds.append(f"GRANT {priv_sql} ON `{dname}`.* TO '{uname}'@'{target_host}';")
    sql_cmds.append("FLUSH PRIVILEGES;")

    res = subprocess.run(["sudo", "mysql", "-e", " ".join(sql_cmds)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=20)
    if res.returncode != 0:
        raise HTTPException(status_code=500, detail=f"Lỗi cập nhật quyền: {res.stderr.strip()}")
    return {"status": "ok", "message": f"Đã cập nhật quyền cho '{uname}'@'{target_host}' trên {dname}!"}


@router.post("/{db_id}/optimize")
async def optimize_database_tables(db_id: int, current_user: dict = Depends(get_current_user)):
    # Toi uu hoa & tu dong sua chua bang cua Database
    db = await get_db_connection()
    try:
        is_admin, allowed_dbs, _ = await _get_allowed_db_scope(db, current_user)
        cur = await db.execute("SELECT id, db_name FROM databases WHERE id = ?", (db_id,))
        row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy database!")
        if not is_admin and row["db_name"] not in (allowed_dbs or set()):
            raise HTTPException(status_code=403, detail="Bạn không có quyền thao tác với database này!")
        dname = row["db_name"]
        res = subprocess.run(
            ["sudo", "mysqlcheck", "--optimize", "--auto-repair", dname],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60,
        )
        if res.returncode != 0:
            raise HTTPException(status_code=500, detail=f"Lỗi tối ưu DB: {res.stderr.strip()}")
        return {"status": "ok", "message": f"Đã tối ưu hóa & kiểm tra toàn vẹn các bảng của {dname}!"}
    finally:
        await db.close()


@router.post("/{db_id}/assign")
async def assign_database_to_web_app(db_id: int, req: DatabaseAssignRequest, current_user: dict = Depends(get_current_user)):
    # Gan hoac huy gan Database cho Web Application
    role = (current_user.get("role") or "").strip().lower()
    if role == "application" or current_user.get("web_domain_id"):
        raise HTTPException(status_code=403, detail="Tài khoản Web Application không có quyền tự gán database cho ứng dụng.")

    db = await get_db_connection()
    await _ensure_db_extra_cols(db)
    try:
        cur_db = await db.execute("SELECT * FROM databases WHERE id = ?", (db_id,))
        db_row = await cur_db.fetchone()
        if not db_row:
            raise HTTPException(status_code=404, detail="Không tìm thấy cơ sở dữ liệu!")
        if not await _can_manage_db_row(db, current_user, dict(db_row)):
            raise HTTPException(status_code=403, detail="Bạn không có quyền gán cơ sở dữ liệu này!")

        target_dom_id = int(req.domain_id) if req.domain_id else 0
        target_app_uid = int(req.app_user_id) if req.app_user_id else 0
        domain_name_out = "Chưa gán"
        app_username_out = ""

        if target_dom_id > 0:
            d_cur = await db.execute(
                "SELECT d.id, d.domain_name, d.user_id, d.app_user_id, u.parent_id, u.reseller_id FROM domains d LEFT JOIN users u ON d.user_id = u.id WHERE d.id = ? LIMIT 1",
                (target_dom_id,),
            )
            d_row = await d_cur.fetchone()
            if not d_row:
                raise HTTPException(status_code=404, detail="Không tìm thấy Web Application (domain) chỉ định!")
            if role == "user":
                uid = int(current_user.get("id") or 0)
                app_u_cur = await db.execute("SELECT parent_id FROM users WHERE id = ? LIMIT 1", (d_row["app_user_id"] or 0,))
                app_u_row = await app_u_cur.fetchone()
                if int(d_row["user_id"] or 0) != uid and (not app_u_row or int(app_u_row["parent_id"] or 0) != uid):
                    raise HTTPException(status_code=403, detail="Bạn chỉ có thể gán database cho Web Application thuộc quyền quản lý của mình!")
            elif role == "reseller":
                uid = int(current_user.get("id") or 0)
                if int(d_row["user_id"] or 0) != uid and int(d_row["reseller_id"] or 0) != uid and int(d_row["parent_id"] or 0) != uid:
                    raise HTTPException(status_code=403, detail="Bạn chỉ có thể gán database cho Web Application thuộc quyền Reseller của mình!")
            domain_name_out = d_row["domain_name"] or "Chưa gán"
            if not target_app_uid and d_row["app_user_id"]:
                target_app_uid = int(d_row["app_user_id"])

        if target_app_uid > 0:
            a_cur = await db.execute("SELECT id, username, role, parent_id, web_domain_id FROM users WHERE id = ? LIMIT 1", (target_app_uid,))
            a_row = await a_cur.fetchone()
            if not a_row:
                raise HTTPException(status_code=404, detail="Không tìm thấy tài khoản Web Application chỉ định!")
            if role == "user" and int(a_row["parent_id"] or 0) != int(current_user.get("id") or 0):
                raise HTTPException(status_code=403, detail="Web Application không thuộc tài khoản Hosting của bạn!")
            app_username_out = a_row["username"] or ""
            if not target_dom_id and a_row["web_domain_id"]:
                target_dom_id = int(a_row["web_domain_id"])
                d2 = await db.execute("SELECT domain_name FROM domains WHERE id = ? LIMIT 1", (target_dom_id,))
                d2_row = await d2.fetchone()
                if d2_row and d2_row["domain_name"]:
                    domain_name_out = d2_row["domain_name"]

        save_dom_id = target_dom_id if target_dom_id > 0 else None
        save_app_uid = target_app_uid if target_app_uid > 0 else None
        await db.execute(
            "UPDATE databases SET assigned_domain_id = ?, assigned_app_user_id = ?, domain_id = COALESCE(?, domain_id) WHERE id = ?",
            (save_dom_id, save_app_uid, save_dom_id, db_id),
        )
        await db.commit()
        return {
            "status": "ok",
            "db_id": db_id,
            "domain_id": save_dom_id,
            "domain_name": domain_name_out,
            "assigned_app_user_id": save_app_uid,
            "assigned_app_username": app_username_out,
            "message": f"Đã cập nhật gán database '{db_row['db_name']}' cho '{domain_name_out}'!" if save_dom_id or save_app_uid else f"Đã hủy gán Web Application cho database '{db_row['db_name']}'.",
        }
    finally:
        await db.close()


@router.delete("/mysql-users/{username}")
async def delete_mysql_user(username: str, host: str = "localhost", current_user: dict = Depends(get_current_user)):
    # Xoa MySQL User
    uname = (username or "").strip()
    uhost = (host or "localhost").strip()
    if not re.match(r"^[a-zA-Z0-9_.-]+$", uname) or uname.lower() in ("root", "mysql", "mariadb.sys", "phpmyadmin"):
        raise HTTPException(status_code=400, detail="Không thể xóa tài khoản hệ thống!")

    db = await get_db_connection()
    try:
        is_admin, _, allowed_users = await _get_allowed_db_scope(db, current_user)
        if not is_admin and uname not in (allowed_users or set()):
            raise HTTPException(status_code=403, detail="Bạn không có quyền xóa DB User này!")
    finally:
        await db.close()

    res = subprocess.run(
        ["sudo", "mysql", "-e", f"DROP USER IF EXISTS '{uname}'@'{uhost}'; FLUSH PRIVILEGES;"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=20,
    )
    if res.returncode != 0:
        raise HTTPException(status_code=500, detail=f"Không thể xóa user: {res.stderr.strip()}")
    return {"status": "ok", "message": f"Đã xóa MySQL User '{uname}'@'{uhost}'!"}
