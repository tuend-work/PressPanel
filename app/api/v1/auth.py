import hashlib
import html as _html
import json
import sqlite3
import time
from datetime import datetime, timezone
from typing import Dict, Tuple
from fastapi import APIRouter, Depends, HTTPException, status, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from app.core.config import settings
from app.core.security import verify_password, create_access_token
from app.db.session import get_db_connection
from app.api.deps import get_current_user
from app.services.hierarchy_service import normalize_role, check_ancestors_active

router = APIRouter(prefix="/auth", tags=["Authentication"])

# Cache đếm số lần đăng nhập thất bại: identifier -> (failed_count, lock_until_timestamp)
LOGIN_ATTEMPTS: Dict[str, Tuple[int, float]] = {}
MAX_LOGIN_ATTEMPTS = 5
MAX_IP_LOGIN_ATTEMPTS = 20
LOCKOUT_SECONDS = 900  # 15 phút

class LoginRequest(BaseModel):
    username: str
    password: str

class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user_id: int
    username: str
    role: str

@router.post("/login", response_model=LoginResponse)
async def login(req: LoginRequest, request: Request):
    peer_ip = request.client.host if request.client else "unknown"
    trusted_proxies = {"127.0.0.1", "::1"}
    forwarded_for = request.headers.get("X-Forwarded-For", "").split(",")[0].strip() if peer_ip in trusted_proxies else ""
    client_ip = forwarded_for or peer_ip
    lock_key = f"{client_ip}:{req.username.strip().lower()}"
    ip_lock_key = f"ip:{client_ip}"
    now = time.time()

    # Dọn dẹp định kỳ các entry đã hết hạn để tránh rò rỉ bộ nhớ
    if len(LOGIN_ATTEMPTS) > 1000:
        expired_keys = [k for k, (cnt, lu) in LOGIN_ATTEMPTS.items() if lu > 0 and now >= lu]
        for k in expired_keys:
            LOGIN_ATTEMPTS.pop(k, None)

    # Kiểm tra trạng thái tạm khóa chống brute-force & password-spraying theo IP
    for k_chk, max_att in ((lock_key, MAX_LOGIN_ATTEMPTS), (ip_lock_key, MAX_IP_LOGIN_ATTEMPTS)):
        if k_chk in LOGIN_ATTEMPTS:
            count, lock_until = LOGIN_ATTEMPTS[k_chk]
            if now < lock_until:
                wait_mins = max(1, int((lock_until - now) / 60))
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=f"Đăng nhập thất bại quá nhiều lần. Tài khoản tạm khóa, vui lòng thử lại sau {wait_mins} phút."
                )
            elif now >= lock_until and count >= max_att:
                LOGIN_ATTEMPTS.pop(k_chk, None)

    db = await get_db_connection()
    try:
        cursor = await db.execute(
            """SELECT id, username, password_hash, role, parent_id, reseller_id, status,
                      COALESCE(direct_login_enabled, 1) as direct_login_enabled,
                      COALESCE(token_version, 1) as token_version
               FROM users WHERE username = ?""",
            (req.username.strip(),)
        )
        user = await cursor.fetchone()
        anc_ok, anc_err = await check_ancestors_active(db, dict(user)) if user else (True, None)
    finally:
        await db.close()

    if not user or not verify_password(req.password, user["password_hash"]):
        # Tăng số lần thất bại theo cả user và IP
        ip_cnt, _ = LOGIN_ATTEMPTS.get(ip_lock_key, (0, 0.0))
        ip_cnt += 1
        LOGIN_ATTEMPTS[ip_lock_key] = (ip_cnt, now + LOCKOUT_SECONDS if ip_cnt >= MAX_IP_LOGIN_ATTEMPTS else 0.0)

        cur_count, _ = LOGIN_ATTEMPTS.get(lock_key, (0, 0.0))
        cur_count += 1
        if cur_count >= MAX_LOGIN_ATTEMPTS or ip_cnt >= MAX_IP_LOGIN_ATTEMPTS:
            LOGIN_ATTEMPTS[lock_key] = (cur_count, now + LOCKOUT_SECONDS)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Đăng nhập sai quá nhiều lần. Tạm khóa trong 15 phút để bảo vệ an toàn."
            )
        else:
            LOGIN_ATTEMPTS[lock_key] = (cur_count, 0.0)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Sai ten dang nhap hoac mat khau")

    if user["status"] == "suspended":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Tai khoan dang bi tam khoa")
    if not anc_ok:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=anc_err or "Tai khoan cha dang bi tam khoa")
    role = normalize_role(user["role"])
    if role == "application" and int(user["direct_login_enabled"] if user["direct_login_enabled"] is not None else 0) == 0:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Direct login is disabled for this Web Application account; use Login As from owner or admin"
        )

    # Đăng nhập thành công -> xóa bỏ theo dõi lỗi
    LOGIN_ATTEMPTS.pop(lock_key, None)

    token = create_access_token(
        subject=user["id"],
        role=role,
        parent_id=user["parent_id"],
        tv=user["token_version"]
    )
    return {
        "access_token": token,
        "token_type": "bearer",
        "user_id": user["id"],
        "username": user["username"],
        "role": role
    }


def _magic_error_html(title: str, detail: str) -> HTMLResponse:
    safe_t = _html.escape(title)
    safe_d = _html.escape(detail)
    body = f"""<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{safe_t}</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; background: #0f172a; color: #e2e8f0; display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; }}
  .card {{ max-width: 440px; width: 92%; background: #1e293b; border: 1px solid #334155; border-radius: 7px; padding: 28px; }}
  h1 {{ font-size: 18px; margin: 0 0 10px; color: #f87171; }}
  p {{ margin: 0; font-size: 14px; line-height: 1.5; color: #cbd5e1; }}
</style>
</head>
<body>
  <div class="card">
    <h1>{safe_t}</h1>
    <p>{safe_d}</p>
  </div>
</body>
</html>"""
    return HTMLResponse(status_code=410, content=body)


def _get_secret_uri_and_cookie(conn) -> Tuple[str, str]:
    cur = conn.cursor()
    cur.execute("SELECT value FROM system_settings WHERE key = 'panel_secret_uri'")
    row = cur.fetchone()
    secret_uri = (row[0] or "").strip().lstrip("/") if row else ""
    cookie_val = hashlib.sha256(f"{secret_uri}:{settings.SECRET_KEY}".encode("utf-8")).hexdigest()[:24] if secret_uri else ""
    return secret_uri, cookie_val


@router.get("/magic/{raw_token}", response_class=HTMLResponse, include_in_schema=False)
async def consume_magic_login(raw_token: str, request: Request):
    clean_token = (raw_token or "").strip()
    if not clean_token:
        return _magic_error_html("Lien Ket Khong Hop Le", "Ma dang nhap mot lan khong ton tai.")
    token_hash = hashlib.sha256(clean_token.encode("utf-8")).hexdigest()
    peer_ip = request.client.host if request.client else ""
    if peer_ip in ("127.0.0.1", "::1"):
        client_ip = (
            request.headers.get("X-Real-IP", "").strip()
            or request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
            or peer_ip
        )
    else:
        client_ip = peer_ip

    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    conn = sqlite3.connect(settings.DB_PATH, timeout=15)
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.cursor()
        try:
            cur.execute(
                """SELECT id, user_id, bypass_ip, expires_at, used_at, web_domain_id
                   FROM panel_magic_links WHERE token_hash = ?""",
                (token_hash,),
            )
            link_row = cur.fetchone()
        except sqlite3.OperationalError:
            try:
                cur.execute("ALTER TABLE panel_magic_links ADD COLUMN web_domain_id INTEGER DEFAULT NULL")
            except Exception:
                pass
            cur.execute(
                """SELECT id, user_id, bypass_ip, expires_at, used_at
                   FROM panel_magic_links WHERE token_hash = ?""",
                (token_hash,),
            )
            raw_lr = cur.fetchone()
            link_row = (*raw_lr, None) if raw_lr else None

        if not link_row:
            conn.rollback()
            return _magic_error_html("Lien Ket Khong Ton Tai", "Lien ket magic login khong hop le hoac da bi xoa.")
        link_id, user_id, bypass_ip, expires_at_str, used_at, link_web_domain_id = link_row
        if used_at:
            conn.rollback()
            return _magic_error_html("Lien Ket Da Duoc Su Dung", "Moi lien ket magic login chi dung duoc 1 lan duy nhat vi ly do bao mat.")
        try:
            exp_dt = datetime.fromisoformat(expires_at_str)
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
        except Exception:
            conn.rollback()
            return _magic_error_html("Lien Ket Het Han", "Thoi gian hieu luc cua lien ket khong hop le.")
        if now_dt > exp_dt:
            conn.rollback()
            return _magic_error_html("Lien Ket Da Het Han", "Lien ket magic login da qua thoi han 5 phut. Hay tao lien ket moi tu CLI.")

        try:
            cur.execute(
                """SELECT id, username, role, parent_id, status,
                          COALESCE(token_version, 1), web_domain_id
                   FROM users WHERE id = ?""",
                (user_id,),
            )
            u_row = cur.fetchone()
        except sqlite3.OperationalError:
            cur.execute(
                """SELECT id, username, role, parent_id, status,
                          COALESCE(token_version, 1)
                   FROM users WHERE id = ?""",
                (user_id,),
            )
            raw_ur = cur.fetchone()
            u_row = (*raw_ur, None) if raw_ur else None

        if not u_row:
            conn.rollback()
            return _magic_error_html("Tai Khoan Khong Ton Tai", "Nguoi dung gan voi lien ket nay khong con ton tai.")
        uid, uname, urole, uparent, ustatus, utv, user_web_domain_id = u_row
        if ustatus == "suspended":
            conn.rollback()
            return _magic_error_html("Tai Khoan Bi Tam Khoa", "Tai khoan nay hien dang bi tam khoa.")

        eff_web_domain_id = link_web_domain_id or user_web_domain_id
        dom_info = None
        if eff_web_domain_id:
            cur.execute(
                "SELECT id, domain_name, linux_user, document_root, user_id FROM domains WHERE id = ?",
                (eff_web_domain_id,),
            )
            dom_info = cur.fetchone()

        cur.execute(
            "UPDATE panel_magic_links SET used_at = ?, used_ip = ? WHERE id = ? AND used_at IS NULL",
            (now_iso, client_ip, link_id),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return _magic_error_html("Lien Ket Da Duoc Su Dung", "Lien ket vua duoc su dung.")

        if int(bypass_ip or 0) == 1 and client_ip and client_ip not in ("127.0.0.1", "::1"):
            cur.execute("SELECT value FROM system_settings WHERE key = 'panel_authorized_ips'")
            ip_row = cur.fetchone()
            existing_ips = [x.strip() for x in ((ip_row[0] if ip_row and ip_row[0] else "").split(",")) if x.strip()]
            if client_ip not in existing_ips:
                existing_ips.append(client_ip)
                new_csv = ",".join(existing_ips)
                cur.execute(
                    "INSERT OR REPLACE INTO system_settings (key, value) VALUES ('panel_authorized_ips', ?)",
                    (new_csv,),
                )

        secret_uri, cookie_val = _get_secret_uri_and_cookie(conn)
        conn.commit()
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Lỗi hệ thống khi xác thực magic login")
    finally:
        conn.close()

    suffix_lock = f":{(uname or '').strip().lower()}"
    for k in [k for k in LOGIN_ATTEMPTS if k.endswith(suffix_lock)]:
        LOGIN_ATTEMPTS.pop(k, None)

    norm_role = normalize_role(urole)
    target_path = f"/{secret_uri}" if secret_uri else "/"
    if dom_info:
        dom_id, domain_name, linux_user, document_root, dom_user_id = dom_info
        web_user_name = (linux_user or uname or "").strip()
        jwt_token = create_access_token(
            subject=uid,
            role="application",
            parent_id=dom_user_id,
            tv=utv,
            web_domain_id=dom_id,
            web_user_name=web_user_name,
        )
        user_obj = {
            "id": uid,
            "username": web_user_name,
            "role": "user",
            "domain_name": domain_name,
            "document_root": document_root,
            "web_domain_id": dom_id,
        }
        redirect_target = f"{target_path}#domains"
    else:
        jwt_token = create_access_token(subject=uid, role=norm_role, parent_id=uparent, tv=utv)
        user_obj = {"id": uid, "username": uname, "role": norm_role}
        redirect_target = f"{target_path}#dashboard"

    token_json = json.dumps(jwt_token)
    user_str_json = json.dumps(json.dumps(user_obj))
    target_json = json.dumps(redirect_target)

    html_body = f"""<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Dang nhap PressPanel...</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; background: #0f172a; color: #e2e8f0; display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; }}
  .box {{ max-width: 420px; width: 92%; background: #1e293b; border: 1px solid #334155; border-radius: 7px; padding: 28px; text-align: center; }}
  .title {{ font-size: 17px; font-weight: 600; margin-bottom: 8px; }}
  .sub {{ font-size: 13px; color: #94a3b8; }}
</style>
</head>
<body>
  <div class="box">
    <div class="title">Dang xac thuc phien dang nhap...</div>
    <div class="sub">Dang chuyen huong vao PressPanel</div>
  </div>
  <script>
    try {{
      sessionStorage.removeItem("wpc_admin_backup_token");
      sessionStorage.removeItem("wpc_admin_backup_user");
      localStorage.setItem("wpc_token", {token_json});
      localStorage.setItem("wpc_user", {user_str_json});
    }} catch (e) {{}}
    window.location.replace({target_json});
  </script>
</body>
</html>"""
    resp = HTMLResponse(status_code=200, content=html_body)
    if secret_uri and cookie_val:
        resp.set_cookie(
            key="pp_portal_ok",
            value=cookie_val,
            httponly=True,
            secure=request.url.scheme == "https",
            samesite="lax",
            max_age=86400 * 7,
        )
    return resp


@router.post("/logout")
async def logout(current_user: dict = Depends(get_current_user)):
    """Thu hồi toàn bộ JWT hiện tại của user bằng cách tăng token_version."""
    db = await get_db_connection()
    try:
        await db.execute(
            "UPDATE users SET token_version = COALESCE(token_version, 1) + 1 WHERE id = ?",
            (current_user["id"],),
        )
        await db.commit()
    finally:
        await db.close()
    return {"status": "ok", "message": "Đã đăng xuất và thu hồi phiên đăng nhập"}
