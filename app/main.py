import os
from contextlib import asynccontextmanager

# Đảm bảo tiến trình không bị kẹt ở thư mục /root gây lỗi PermissionError khi gọi subprocess
try:
    for cand_dir in ["/opt/presspanel", "/opt/presspanel", "/tmp"]:
        if os.path.isdir(cand_dir) and os.access(cand_dir, os.R_OK):
            os.chdir(cand_dir)
            break
except Exception:
    pass

import hashlib
import sqlite3
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, RedirectResponse, JSONResponse, HTMLResponse

from app.core.config import settings, CONF_DATA
from app.db.init_db import init_database
from app.api.v1.auth import router as auth_router
from app.api.v1.domains import router as domains_router
from app.api.v1.wp import router as wp_router
from app.api.v1.files import router as files_router
from app.api.v1.system import router as system_router
from app.api.v1.apps import router as apps_router
from app.api.v1.tasks import router as tasks_router
from app.api.v1.users import router as users_router
from app.api.v1.terminal import router as terminal_router
from app.api.v1.databases import router as databases_router
import asyncio
from app.api.v1.crons import router as crons_router
from app.api.v1.backups import router as backups_router
from app.api.v1.cloudflare import router as cloudflare_router, start_cloudflare_fail2ban_sync_worker
from app.api.v1.logs import router as logs_router
from app.api.v1.updates import router as updates_router
from app.api.v1.transfer import router as transfer_router
from app.api.v1.preview import router as preview_router
from app.api.v1.microvms import router as microvms_router
from app.services.metrics_collector import start_metrics_collector
from app.services.mysql_controller import start_mysql_controller_worker
from app.services.cloud_backup import run_due_backup_schedules_loop
from app.services.backup_queue import mark_interrupted_runs_on_startup
from app.services.transfer_service import mark_interrupted_transfer_jobs_on_startup

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Khởi động: Tạo cấu trúc SQLite nếu chưa có
    await init_database()
    # Đánh dấu các Backup Queue Runs bị gián đoạn trước đó là 'interrupted'
    await mark_interrupted_runs_on_startup()
    await mark_interrupted_transfer_jobs_on_startup()
    # Khởi động tiến trình ngầm ghi nhận chỉ số tài nguyên mỗi phút vào SQLite DB
    metrics_task = asyncio.create_task(start_metrics_collector())
    # Khởi động PressPanel MySQL Resource Controller Worker (chu kỳ 10s: Telemetry, Active Sniper, Circuit Breaker)
    mysql_controller_task = asyncio.create_task(start_mysql_controller_worker())
    # Khởi động tiến trình ngầm đồng bộ Fail2ban -> Cloudflare
    cf_sync_task = asyncio.create_task(start_cloudflare_fail2ban_sync_worker())
    # Khởi động tiến trình ngầm thực thi Lịch Sao Lưu Tự Động
    backup_scheduler_task = asyncio.create_task(run_due_backup_schedules_loop())
    # Tự khôi phục các Firecracker MicroVM đang đánh dấu running nếu socket chưa tồn tại (sau reboot)
    async def _resume_microvms():
        try:
            from app.db.session import get_db_connection
            from app.services.hypervisor_service import get_hypervisor_capabilities
            from app.services.firecracker_manager import provision_and_start_vm
            if not get_hypervisor_capabilities().get("ready"):
                return
            db_vm = await get_db_connection()
            try:
                cur = await db_vm.execute(
                    "SELECT m.*, d.domain_name, d.document_root FROM microvms m LEFT JOIN domains d ON d.id = m.domain_id WHERE m.status = 'running'"
                )
                vms = [dict(r) for r in await cur.fetchall()]
            finally:
                await db_vm.close()
            for vm_item in vms:
                sock_p = vm_item.get("socket_path") or ""
                if sock_p and not os.path.exists(sock_p):
                    await provision_and_start_vm(vm_item)
        except Exception:
            pass
    asyncio.create_task(_resume_microvms())
    yield
    # Tắt dịch vụ: cleanup nếu cần
    metrics_task.cancel()
    mysql_controller_task.cancel()
    cf_sync_task.cancel()
    backup_scheduler_task.cancel()

_ENABLE_DOCS = os.getenv("PRESSPANEL_DEV_DOCS") == "1" or CONF_DATA.get("enable_docs", "0") in ("1", "true", "yes")

app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    description="PressPanel: Control Panel Tối Ưu WordPress Cho Linux (FastAPI + C Gatekeepers)",
    docs_url="/docs" if _ENABLE_DOCS else None,
    redoc_url="/redoc" if _ENABLE_DOCS else None,
    openapi_url="/openapi.json" if _ENABLE_DOCS else None,
    lifespan=lifespan
)

# CORS Middleware (Siết chặt nguồn gốc, không mở wildcard toàn cục)
_ALLOWED_ORIGINS = [
    f"http://{settings.SERVERNAME}:{settings.PORT}",
    f"https://{settings.SERVERNAME}:{settings.PORT}",
    f"http://localhost:{settings.PORT}",
    f"http://127.0.0.1:{settings.PORT}",
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-API-Key"],
)

# Đăng ký các Router REST API
app.include_router(auth_router, prefix=settings.API_V1_STR)
app.include_router(domains_router, prefix=settings.API_V1_STR)
app.include_router(wp_router, prefix=settings.API_V1_STR)
app.include_router(files_router, prefix=settings.API_V1_STR)
app.include_router(system_router, prefix=settings.API_V1_STR)
app.include_router(apps_router, prefix=settings.API_V1_STR)
app.include_router(tasks_router, prefix=settings.API_V1_STR)
app.include_router(users_router, prefix=settings.API_V1_STR)
app.include_router(terminal_router, prefix=settings.API_V1_STR)
app.include_router(databases_router, prefix=settings.API_V1_STR)
app.include_router(crons_router, prefix=settings.API_V1_STR)
app.include_router(backups_router, prefix=settings.API_V1_STR)
app.include_router(cloudflare_router, prefix=settings.API_V1_STR)
app.include_router(logs_router, prefix=settings.API_V1_STR)
app.include_router(updates_router, prefix=settings.API_V1_STR)
app.include_router(transfer_router, prefix=settings.API_V1_STR)
app.include_router(microvms_router, prefix=settings.API_V1_STR)
app.include_router(preview_router)

@app.get("/health", tags=["System"])
async def health_check():
    return {"status": "ok", "project": settings.PROJECT_NAME, "version": settings.VERSION}

def get_index_html_path() -> str:
    # 1. Đường dẫn triển khai trên máy chủ
    server_index = os.path.join(settings.STATIC_DIR, "index.html")
    if os.path.isfile(server_index):
        return server_index
    # 2. Đường dẫn cục bộ khi dev
    local_index = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static", "index.html")
    if os.path.isfile(local_index):
        return local_index
    return ""

def get_panel_security_rules() -> dict:
    rules = {"secret_uri": "", "not_logged_in_code": 404, "authorized_ips": ""}
    try:
        if os.path.isfile(settings.DB_PATH):
            conn = sqlite3.connect(settings.DB_PATH)
            cur = conn.cursor()
            cur.execute("SELECT key, value FROM system_settings WHERE key IN ('panel_secret_uri', 'not_logged_in_response', 'panel_authorized_ips')")
            for k, v in cur.fetchall():
                if k == "panel_secret_uri" and v:
                    rules["secret_uri"] = v.strip().lstrip("/")
                elif k == "not_logged_in_response" and v in ("404", "403", "400"):
                    rules["not_logged_in_code"] = int(v)
                elif k == "panel_authorized_ips" and v:
                    rules["authorized_ips"] = v.strip()
            conn.close()
    except Exception:
        pass
    return rules


def _is_ip_authorized(client_ip: str, whitelist_csv: str) -> bool:
    if not whitelist_csv or not whitelist_csv.strip():
        return True
    if client_ip in ("127.0.0.1", "::1"):
        return True
    import ipaddress
    try:
        addr = ipaddress.ip_address(client_ip)
    except Exception:
        return False
    for raw_item in whitelist_csv.split(","):
        item = raw_item.strip()
        if not item:
            continue
        try:
            if "/" in item:
                if addr in ipaddress.ip_network(item, strict=False):
                    return True
            elif "-" in item:
                start_ip, end_ip = [x.strip() for x in item.split("-", 1)]
                if int(ipaddress.ip_address(start_ip)) <= int(addr) <= int(ipaddress.ip_address(end_ip)):
                    return True
            elif addr == ipaddress.ip_address(item):
                return True
        except Exception:
            continue
    return False


def _render_error_template(template_name: str, status_code: int, title: str, detail: str, request_path: str) -> str:
    import html as _html
    tpl_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates", "errors", template_name)
    if os.path.isfile(tpl_path):
        try:
            with open(tpl_path, "r", encoding="utf-8") as f:
                content = f.read()
            return (
                content.replace("__STATUS_CODE__", _html.escape(str(status_code)))
                .replace("__ERROR_TITLE__", _html.escape(title))
                .replace("__ERROR_DETAIL__", _html.escape(detail))
                .replace("__REQUEST_PATH__", _html.escape(request_path))
            )
        except Exception:
            pass
    return f"<h1>{status_code} - {_html.escape(title)}</h1><p>{_html.escape(detail)}</p>"


def _portal_cookie_token(secret_uri: str) -> str:
    return hashlib.sha256(f"{secret_uri}:{settings.SECRET_KEY}".encode("utf-8")).hexdigest()[:24]


def _extract_client_ip(request: Request) -> str:
    peer_ip = request.client.host if request.client else ""
    if peer_ip in ("127.0.0.1", "::1"):
        xri = request.headers.get("X-Real-IP", "").strip()
        xff = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        return xri or xff or peer_ip
    return peer_ip


def _has_active_magic_bypass_ip(request: Request) -> bool:
    if request.url.path != "/api/v1/auth/magic":
        return False
    token = (request.query_params.get("token") or "").strip()
    if not token or not os.path.isfile(settings.DB_PATH):
        return False
    from datetime import datetime, timezone
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    try:
        conn = sqlite3.connect(settings.DB_PATH)
        cur = conn.cursor()
        cur.execute(
            "SELECT expires_at FROM panel_magic_links WHERE token_hash = ? AND bypass_ip = 1 AND used_at IS NULL LIMIT 1",
            (token_hash,),
        )
        row = cur.fetchone()
        conn.close()
        if not row or not row[0]:
            return False
        exp_dt = datetime.fromisoformat(row[0])
        if exp_dt.tzinfo is None:
            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) <= exp_dt
    except Exception:
        return False


@app.middleware("http")
async def add_security_and_cache_headers(request: Request, call_next):
    path = request.url.path
    sec_rules = get_panel_security_rules()
    if sec_rules["authorized_ips"] and path != "/health":
        cip = _extract_client_ip(request)
        if not cip or (not _is_ip_authorized(cip, sec_rules["authorized_ips"]) and not _has_active_magic_bypass_ip(request)):
            return JSONResponse(status_code=403, content={"detail": "IP address is not authorized to access this panel"})

    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if path == "/" or path.endswith(".html"):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


# Mount Static UI nếu thư mục static tồn tại
if os.path.exists(settings.STATIC_DIR):
    app.mount("/static", StaticFiles(directory=settings.STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
async def serve_root(request: Request):
    sec_rules = get_panel_security_rules()
    secret_uri = sec_rules["secret_uri"]
    if secret_uri:
        cookie_val = request.cookies.get("pp_portal_ok", "")
        if cookie_val != _portal_cookie_token(secret_uri):
            code = sec_rules["not_logged_in_code"]
            body = _render_error_template(
                "secret_uri_invalid.html",
                code,
                "Không Tìm Thấy Đường Dẫn Hoặc URI Bí Mật Không Khớp",
                "Đường dẫn truy cập không tồn tại hoặc chưa vượt qua xác thực Secret URI của PressPanel.",
                request.url.path,
            )
            return HTMLResponse(status_code=code, content=body)
    index_path = get_index_html_path()
    if index_path and os.path.isfile(index_path):
        return FileResponse(index_path, media_type="text/html")
    return JSONResponse(status_code=404, content={"detail": "Not Found"})


@app.get("/{full_path:path}", include_in_schema=False)
async def serve_spa_fallback(full_path: str, request: Request):
    from pathlib import Path
    clean_path = full_path.strip("/")
    sec_rules = get_panel_security_rules()
    secret_uri = sec_rules["secret_uri"]

    # Truy cập đúng đường dẫn bí mật -> cấp cookie phiên truy cập cổng & trả giao diện Panel
    if secret_uri and clean_path == secret_uri:
        index_path = get_index_html_path()
        if index_path and os.path.isfile(index_path):
            resp = FileResponse(index_path, media_type="text/html")
            resp.set_cookie(
                key="pp_portal_ok",
                value=_portal_cookie_token(secret_uri),
                httponly=True,
                secure=request.url.scheme == "https",
                samesite="lax",
                max_age=86400 * 7
            )
            return resp

    try:
        static_base = Path(settings.STATIC_DIR).resolve()
        candidate = (static_base / full_path).resolve()
        # Chống triệt để Path Traversal ra khỏi STATIC_DIR
        if candidate.is_relative_to(static_base) and candidate.is_file():
            return FileResponse(str(candidate))
    except (ValueError, Exception):
        pass

    if secret_uri and request.cookies.get("pp_portal_ok", "") != _portal_cookie_token(secret_uri):
        code = sec_rules["not_logged_in_code"]
        body = _render_error_template(
            "secret_uri_invalid.html",
            code,
            "Không Tìm Thấy Đường Dẫn Hoặc URI Bí Mật Không Khớp",
            "Đường dẫn truy cập không tồn tại hoặc chưa vượt qua xác thực Secret URI của PressPanel.",
            request.url.path,
        )
        return HTMLResponse(status_code=code, content=body)

    index_path = get_index_html_path()
    if index_path and os.path.isfile(index_path):
        return FileResponse(index_path, media_type="text/html")
    return JSONResponse(status_code=404, content={"detail": "Not Found"})

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host=settings.HOST, port=settings.PORT, reload=True)
