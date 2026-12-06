import asyncio
import hashlib
import hmac
import http.client
import re
import time
from typing import Dict, Optional, Tuple

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, Response

from app.core.config import settings
from app.db.session import get_db_connection

router = APIRouter(prefix="/_preview", tags=["Website Preview"])

_PREVIEW_TTL_SEC = 1800  # 30 phút


def create_preview_token(domain_id: int, user_id: int) -> str:
    exp = int(time.time()) + _PREVIEW_TTL_SEC
    payload = f"{domain_id}:{user_id}:{exp}"
    sig = hmac.new(settings.SECRET_KEY.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:24]
    return f"{exp}.{user_id}.{sig}"


def verify_preview_token(domain_id: int, token_str: Optional[str]) -> bool:
    if not token_str or "." not in token_str:
        return False
    parts = token_str.split(".")
    if len(parts) != 3:
        return False
    try:
        exp = int(parts[0])
        user_id = int(parts[1])
        sig = parts[2]
    except Exception:
        return False
    if exp < int(time.time()):
        return False
    payload = f"{domain_id}:{user_id}:{exp}"
    expected = hmac.new(settings.SECRET_KEY.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:24]
    return hmac.compare_digest(sig, expected)


def _forward_local_http(
    method: str,
    domain_name: str,
    target_path: str,
    headers: Dict[str, str],
    body: bytes,
) -> Tuple[int, list, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", 80, timeout=20)
    try:
        conn.request(method, target_path, body=body if body else None, headers=headers)
        resp = conn.getresponse()
        resp_headers = resp.getheaders()
        resp_body = resp.read()
        return resp.status, resp_headers, resp_body
    finally:
        conn.close()


def _rewrite_preview_text(text: str, domain_name: str, preview_base: str) -> str:
    esc_dom = re.escape(domain_name)
    # 1. Rewrite URL tuyệt đối chứa domain chính (http/https/protocol-relative)
    text = re.sub(
        rf"https?://(?:www\.)?{esc_dom}(?::\d+)?(?=/|[\"'\s<>?#]|$)",
        preview_base.rstrip("/"),
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        rf"//(?:www\.)?{esc_dom}(?::\d+)?(?=/|[\"'\s<>?#]|$)",
        preview_base.rstrip("/"),
        text,
        flags=re.IGNORECASE,
    )
    # 2. Rewrite đường dẫn gốc (href="/...", src="/...", action="/...", url(/...))
    text = re.sub(
        r"""(\b(?:href|src|action|data-src|poster)\s*=\s*["'])/(?!_preview/|/)""",
        rf"\1{preview_base}",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"""url\(\s*(['"]?)/(?!_preview/|/)""",
        rf"url(\1{preview_base}",
        text,
        flags=re.IGNORECASE,
    )
    return text


@router.get("/{domain_id}")
async def preview_root_redirect(domain_id: int, pt: Optional[str] = Query(default=None)):
    qs = f"?pt={pt}" if pt else ""
    return RedirectResponse(url=f"/_preview/{domain_id}/{qs}", status_code=307)


@router.api_route("/{domain_id}/{subpath:path}", methods=["GET", "POST", "PUT", "DELETE", "HEAD", "OPTIONS"])
async def proxy_domain_preview(domain_id: int, subpath: str, request: Request, pt: Optional[str] = Query(default=None)):
    cookie_name = f"pp_preview_{domain_id}"
    cookie_tok = request.cookies.get(cookie_name)
    active_tok = pt or cookie_tok
    if not verify_preview_token(domain_id, active_tok):
        raise HTTPException(status_code=403, detail="Phiên Preview đã hết hạn hoặc không hợp lệ. Vui lòng bấm Preview lại từ PressPanel.")

    db = await get_db_connection()
    try:
        cur = await db.execute("SELECT domain_name FROM domains WHERE id = ? LIMIT 1", (domain_id,))
        row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy website.")
        domain_name = str(row["domain_name"]).strip().lower()
    finally:
        await db.close()

    # Tái tạo query string bỏ tham số pt nội bộ
    qs_pairs = [(k, v) for k, v in request.query_params.multi_items() if k != "pt"]
    qs_str = "&".join(f"{k}={v}" for k, v in qs_pairs)
    target_path = "/" + subpath.lstrip("/")
    if qs_str:
        target_path += f"?{qs_str}"

    fwd_headers: Dict[str, str] = {
        "Host": domain_name,
        "Accept-Encoding": "identity",
        "X-Forwarded-Proto": request.url.scheme or "http",
        "X-Real-IP": request.client.host if request.client else "127.0.0.1",
    }
    for h_name in ("accept", "content-type", "user-agent", "referer"):
        val = request.headers.get(h_name)
        if val:
            fwd_headers[h_name.title()] = val
    raw_cookie = request.headers.get("cookie")
    if raw_cookie:
        safe_cookies = [
            c.strip() for c in raw_cookie.split(";")
            if c.strip() and not c.strip().lower().startswith("pp_portal_ok=")
        ]
        if safe_cookies:
            fwd_headers["Cookie"] = "; ".join(safe_cookies)

    body = await request.body()
    try:
        status_code, resp_headers, resp_body = await asyncio.to_thread(
            _forward_local_http, request.method, domain_name, target_path, fwd_headers, body
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Không thể kết nối tới webserver cục bộ cho {domain_name}: {str(e)}")

    preview_base = f"/_preview/{domain_id}/"
    out_headers: Dict[str, str] = {}
    content_type = ""
    for k, v in resp_headers:
        kl = k.lower()
        if kl in ("transfer-encoding", "content-length", "connection", "content-encoding"):
            continue
        if kl == "content-type":
            content_type = v
        if kl == "location":
            v = re.sub(rf"^https?://(?:www\.)?{re.escape(domain_name)}(?::\d+)?/?", preview_base, v, flags=re.IGNORECASE)
            if v.startswith("/") and not v.startswith("/_preview/"):
                v = preview_base + v.lstrip("/")
        out_headers[k] = v

    if any(t in content_type.lower() for t in ("text/html", "text/css")):
        txt = resp_body.decode("utf-8", errors="replace")
        txt = _rewrite_preview_text(txt, domain_name, preview_base)
        resp_body = txt.encode("utf-8")

    # Cô lập origin cho preview để chặn XSS đọc localStorage/cookie của PressPanel
    out_headers["Content-Security-Policy"] = "sandbox allow-scripts allow-forms allow-popups"
    out_headers["X-Content-Type-Options"] = "nosniff"
    response = Response(content=resp_body, status_code=status_code, headers=out_headers, media_type=content_type or None)
    if pt:
        response.set_cookie(
            key=cookie_name,
            value=pt,
            path=f"/_preview/{domain_id}",
            max_age=_PREVIEW_TTL_SEC,
            httponly=True,
            samesite="lax",
        )
    return response
