import hashlib
from typing import Optional
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from app.core.security import decode_token
from app.db.session import get_db_connection
from app.services.hierarchy_service import normalize_role, build_slice_name, check_ancestors_active

security_bearer = HTTPBearer(auto_error=False)


async def _apply_application_domain_scope(user_dict: dict, web_domain_id: int, web_user_name: Optional[str] = None):
    """Apply Website User (application) domain quota and document root scope."""
    user_dict["role"] = "application"
    user_dict["web_domain_id"] = web_domain_id
    db2 = await get_db_connection()
    try:
        d_cur = await db2.execute("""
            SELECT d.domain_name, d.document_root, d.package_id, d.linux_user as domain_linux_user,
                   p.name as package_name,
                   COALESCE(d.cpu_pct, p.cpu_pct, u.cpu_pct, p_u.cpu_pct, 100) as cpu_pct,
                   COALESCE(d.mem_mb, p.mem_mb, u.mem_mb, p_u.mem_mb, 1024) as mem_mb,
                   COALESCE(d.disk_mb, p.disk_mb, u.disk_mb, p_u.disk_mb, 5120) as disk_mb,
                   u.role as owner_role, u.linux_user as owner_linux_user,
                   COALESCE(u.cpu_pct, p_u.cpu_pct, 100) as owner_cpu,
                   COALESCE(u.mem_mb, p_u.mem_mb, 1024) as owner_mem,
                   COALESCE(u.disk_mb, p_u.disk_mb, 5120) as owner_disk
            FROM domains d
            LEFT JOIN packages p ON d.package_id = p.id
            LEFT JOIN users u ON d.user_id = u.id
            LEFT JOIN packages p_u ON u.package_id = p_u.id
            WHERE d.id = ?
        """, (web_domain_id,))
        d_row = await d_cur.fetchone()
        if d_row:
            if d_row["package_name"]:
                user_dict["package_name"] = d_row["package_name"]
            eff_cpu = int(d_row["cpu_pct"] or 100)
            eff_mem = int(d_row["mem_mb"] or 1024)
            eff_disk = int(d_row["disk_mb"] or 5120)
            if d_row["owner_role"] != "admin":
                if d_row["owner_cpu"] and int(d_row["owner_cpu"]) > 0:
                    eff_cpu = min(eff_cpu, int(d_row["owner_cpu"]))
                if d_row["owner_mem"] and int(d_row["owner_mem"]) > 0:
                    eff_mem = min(eff_mem, int(d_row["owner_mem"]))
                if d_row["owner_disk"] and int(d_row["owner_disk"]) > 0:
                    eff_disk = min(eff_disk, int(d_row["owner_disk"]))
            user_dict["cpu_pct"] = eff_cpu
            user_dict["mem_mb"] = eff_mem
            user_dict["disk_mb"] = eff_disk
            user_dict["domain_name"] = d_row["domain_name"]
            user_dict["document_root"] = d_row["document_root"]
            eff_domain_linux = (d_row["domain_linux_user"] or web_user_name or "").strip()
            if eff_domain_linux:
                user_dict["linux_user"] = eff_domain_linux
                user_dict["username"] = eff_domain_linux
            elif not user_dict.get("linux_user"):
                user_dict["linux_user"] = d_row["owner_linux_user"]
    finally:
        await db2.close()
    if web_user_name and not user_dict.get("linux_user"):
        user_dict["username"] = web_user_name
        user_dict["linux_user"] = web_user_name


async def get_current_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security_bearer),
) -> dict:
    api_key_header = (request.headers.get("X-API-Key") or "").strip()
    bearer_token = credentials.credentials.strip() if credentials and credentials.credentials else ""
    token = api_key_header or bearer_token
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing authentication token or API key",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Support PressPanel API Keys (ppk_...) under the creating user's exact role and permissions
    if token.startswith("ppk_"):
        key_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        db = await get_db_connection()
        try:
            k_cur = await db.execute(
                """
                SELECT k.id, k.user_id, k.scopes, k.status, k.expires_at,
                       COALESCE(k.web_domain_id, NULL) as web_domain_id,
                       COALESCE(k.web_user_name, '') as web_user_name
                FROM api_keys k
                WHERE k.key_hash = ?
                LIMIT 1
                """,
                (key_hash,),
            )
            k_row = await k_cur.fetchone()
            if not k_row or k_row["status"] != "active":
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid or revoked API key",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            if k_row["expires_at"]:
                exp_cur = await db.execute("SELECT datetime(?) <= CURRENT_TIMESTAMP as is_exp", (k_row["expires_at"],))
                exp_row = await exp_cur.fetchone()
                if exp_row and exp_row["is_exp"]:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="API key has expired",
                        headers={"WWW-Authenticate": "Bearer"},
                    )
            u_cur = await db.execute(
                """
                SELECT u.id, u.username, u.email, COALESCE(u.full_name, '') as full_name, COALESCE(u.phone, '') as phone,
                       u.role, u.parent_id, u.reseller_id, u.linux_user, u.slice_name, u.status, u.package_id,
                       u.disk_mb, u.cpu_pct, u.mem_mb, COALESCE(u.allow_ssh, p.allow_ssh, 0) as user_allow_ssh,
                       COALESCE(u.direct_login_enabled, 1) as direct_login_enabled,
                       COALESCE(u.token_version, 1) as token_version,
                       p.name as package_name, p.max_domains, p.max_databases, COALESCE(p.allow_ssh, 1) as allow_ssh
                FROM users u
                LEFT JOIN packages p ON u.package_id = p.id
                WHERE u.id = ?
                """,
                (k_row["user_id"],),
            )
            user = await u_cur.fetchone()
            if user:
                anc_ok, anc_err = await check_ancestors_active(db, dict(user))
                if not anc_ok:
                    await db.close()
                    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=anc_err or "Parent account is suspended")
                client_ip = (request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
                             or (request.client.host if request.client else ""))
                await db.execute(
                    "UPDATE api_keys SET last_used_at = CURRENT_TIMESTAMP, last_used_ip = ? WHERE id = ?",
                    (client_ip[:64], k_row["id"]),
                )
                await db.commit()
        finally:
            await db.close()

        if not user:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
        if user["status"] == "suspended":
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account is suspended")

        user_dict = dict(user)
        role = normalize_role(user_dict.get("role"))
        user_dict["role"] = role
        user_dict["slice_name"] = user_dict.get("slice_name") or build_slice_name(
            role, user_dict["id"], parent_id=user_dict.get("parent_id"), reseller_id=user_dict.get("reseller_id")
        )
        user_dict["auth_type"] = "api_key"
        user_dict["api_key_scopes"] = k_row["scopes"] or "all"
        req_method = (request.method or "GET").upper()
        req_path = request.url.path or ""
        if req_method not in ("GET", "HEAD", "OPTIONS"):
            if "write" not in [s.strip().lower() for s in str(user_dict["api_key_scopes"]).split(",") if s.strip()] and "all" not in [s.strip().lower() for s in str(user_dict["api_key_scopes"]).split(",") if s.strip()]:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="API key is read-only")
        blocked_prefixes = ("/api/v1/auth/", "/api/v1/users/", "/api/v1/api-keys")
        if any(req_path.startswith(p) for p in blocked_prefixes) and req_method not in ("GET", "HEAD", "OPTIONS"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="API key cannot mutate auth, user, or API key resources")
        if k_row["web_domain_id"]:
            await _apply_application_domain_scope(user_dict, int(k_row["web_domain_id"]), k_row["web_user_name"] or None)
        return user_dict

    payload = decode_token(token)
    if not payload or "sub" not in payload:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token xac thuc khong hop le hoac da het han",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    user_id = int(payload["sub"])
    db = await get_db_connection()
    cursor = await db.execute("""
        SELECT u.id, u.username, u.email, COALESCE(u.full_name, '') as full_name, COALESCE(u.phone, '') as phone,
               u.role, u.parent_id, u.reseller_id, u.linux_user, u.slice_name, u.status, u.package_id,
               u.disk_mb, u.cpu_pct, u.mem_mb, COALESCE(u.allow_ssh, p.allow_ssh, 0) as user_allow_ssh,
               COALESCE(u.direct_login_enabled, 1) as direct_login_enabled,
               COALESCE(u.token_version, 1) as token_version,
               p.name as package_name, p.max_domains, p.max_databases, COALESCE(p.allow_ssh, 1) as allow_ssh
        FROM users u
        LEFT JOIN packages p ON u.package_id = p.id
        WHERE u.id = ?
    """, (user_id,))
    user = await cursor.fetchone()
    anc_ok, anc_err = await check_ancestors_active(db, dict(user)) if user else (True, None)
    await db.close()

    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Khong tim thay nguoi dung")
    if user["status"] == "suspended":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Tai khoan dang bi khoa")
    if not anc_ok:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=anc_err or "Tai khoan cha dang bi khoa")
    if payload.get("tv") is None or int(payload.get("tv")) != int(user["token_version"]):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Phien dang nhap da het han do thay doi thong tin tai khoan",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user_dict = dict(user)
    role = normalize_role(user_dict.get("role"))
    user_dict["role"] = role
    user_dict["slice_name"] = user_dict.get("slice_name") or build_slice_name(
        role, user_dict["id"], parent_id=user_dict.get("parent_id"), reseller_id=user_dict.get("reseller_id")
    )

    # Nếu token được cấp cho vai trò 'application' (Website User của domain cụ thể)
    if payload.get("role") in ("application", "user") and "web_domain_id" in payload:
        await _apply_application_domain_scope(user_dict, int(payload["web_domain_id"]), payload.get("web_user_name"))

    return user_dict

def require_role(*allowed_roles: str):
    def role_checker(current_user: dict = Depends(get_current_user)):
        if current_user["role"] not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Quyen truy cap bi tu choi. Yeu cau vai tro: {', '.join(allowed_roles)}"
            )
        return current_user
    return role_checker
