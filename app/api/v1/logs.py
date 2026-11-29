import os
import re
import asyncio
import datetime
from collections import Counter
from typing import List, Dict, Any, Optional
from fastapi import APIRouter, Depends, HTTPException, Query

from app.api.deps import get_current_user
from app.db.session import get_db_connection
from app.api.v1.domains import domain_to_linux_user

router = APIRouter(prefix="/logs", tags=["Logs Center"])

# Whitelist danh mục System Audit Logs (/var/log) — chống path traversal tuyệt đối
AUDIT_LOG_CATALOG = [
    {"id": "syslog", "name": "System Log (syslog)", "path": "/var/log/syslog", "desc": "Nhật ký hệ điều hành & dịch vụ nền Linux"},
    {"id": "auth", "name": "Auth & Security (auth.log)", "path": "/var/log/auth.log", "desc": "Xác thực SSH, sudo, PAM và phiên đăng nhập"},
    {"id": "fail2ban", "name": "Fail2ban Shield (fail2ban.log)", "path": "/var/log/fail2ban.log", "desc": "Nhật ký phát hiện brute-force và khóa IP"},
    {"id": "ufw", "name": "Firewall UFW (ufw.log)", "path": "/var/log/ufw.log", "desc": "Gói tin bị tường lửa UFW/iptables chặn"},
    {"id": "kern", "name": "Kernel Log (kern.log)", "path": "/var/log/kern.log", "desc": "Thông điệp từ nhân Linux kernel"},
    {"id": "dpkg", "name": "Package Manager (dpkg.log)", "path": "/var/log/dpkg.log", "desc": "Lịch sử cài đặt & gỡ gói phần mềm APT/DPKG"},
    {"id": "apt_history", "name": "APT History (history.log)", "path": "/var/log/apt/history.log", "desc": "Chi tiết các lệnh apt install/upgrade/remove"},
    {"id": "cron", "name": "Cron Daemon (cron.log)", "path": "/var/log/cron.log", "desc": "Lịch sử thực thi cron hệ thống"},
]

# Whitelist danh mục Software / Service Logs
SOFT_LOG_CATALOG = [
    {"id": "ols_error", "service": "OpenLiteSpeed", "name": "OLS Error Log", "path": "/usr/local/lsws/logs/error.log"},
    {"id": "ols_stderr", "service": "OpenLiteSpeed", "name": "OLS Stderr (PHP/LSAPI)", "path": "/usr/local/lsws/logs/stderr.log"},
    {"id": "ols_access", "service": "OpenLiteSpeed", "name": "OLS Access Log", "path": "/usr/local/lsws/logs/access.log"},
    {"id": "ols_restart", "service": "OpenLiteSpeed", "name": "OLS Restart Log", "path": "/usr/local/lsws/logs/lsrestart.log"},
    {"id": "nginx_error", "service": "Nginx", "name": "Nginx Error Log", "path": "/var/log/nginx/error.log"},
    {"id": "nginx_access", "service": "Nginx", "name": "Nginx Access Log", "path": "/var/log/nginx/access.log"},
    {"id": "mysql_error", "service": "MariaDB / MySQL", "name": "MySQL Error Log", "path": "/var/log/mysql/error.log"},
    {"id": "fail2ban_soft", "service": "Fail2ban", "name": "Fail2ban Service Log", "path": "/var/log/fail2ban.log"},
    {"id": "php83_fpm", "service": "PHP-FPM", "name": "PHP 8.3 FPM Log", "path": "/var/log/php8.3-fpm.log"},
    {"id": "php82_fpm", "service": "PHP-FPM", "name": "PHP 8.2 FPM Log", "path": "/var/log/php8.2-fpm.log"},
    {"id": "php81_fpm", "service": "PHP-FPM", "name": "PHP 8.1 FPM Log", "path": "/var/log/php8.1-fpm.log"},
    {"id": "redis", "service": "Redis", "name": "Redis Server Log", "path": "/var/log/redis/redis-server.log"},
]


def _require_admin(current_user: dict):
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Chỉ Administrator mới có quyền xem nhật ký cấp hệ thống.")


async def _exec_cmd(cmd: List[str], timeout: float = 5.0) -> tuple[int, str, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return proc.returncode or 0, out.decode("utf-8", errors="replace"), err.decode("utf-8", errors="replace")
    except Exception as e:
        return 1, "", str(e)


async def _stat_path(path: str) -> Dict[str, Any]:
    """Kiểm tra tồn tại & dung lượng file/thư mục, fallback sudo -n nếu bị hạn chế quyền."""
    if not path:
        return {"exists": False, "size_bytes": 0}
    try:
        if os.path.exists(path):
            if os.path.isfile(path):
                return {"exists": True, "size_bytes": os.path.getsize(path)}
            if os.path.isdir(path):
                total = 0
                for f in os.listdir(path):
                    fp = os.path.join(path, f)
                    if os.path.isfile(fp):
                        total += os.path.getsize(fp)
                return {"exists": True, "size_bytes": total}
    except Exception:
        pass

    rc, out, _ = await _exec_cmd(["sudo", "-n", "stat", "-c", "%F|%s", path], timeout=2.0)
    if rc == 0 and "|" in out:
        kind, sz = out.strip().split("|", 1)
        if "directory" in kind:
            rc2, du_out, _ = await _exec_cmd(["sudo", "-n", "du", "-sb", path], timeout=2.5)
            b_val = int(du_out.split()[0]) if rc2 == 0 and du_out.split() else 0
            return {"exists": True, "size_bytes": b_val}
        return {"exists": True, "size_bytes": int(sz) if sz.isdigit() else 0}
    return {"exists": False, "size_bytes": 0}


async def _read_tail_lines(path: str, lines_limit: int = 100) -> List[str]:
    """Đọc N dòng cuối của file log lớn an toàn bằng tail, fallback sudo -n."""
    n = max(10, min(2000, int(lines_limit or 100)))
    try:
        if os.path.isfile(path) and os.access(path, os.R_OK):
            rc, out, _ = await _exec_cmd(["tail", "-n", str(n), path], timeout=4.0)
            if rc == 0:
                return out.splitlines()
    except Exception:
        pass

    rc, out, _ = await _exec_cmd(["sudo", "-n", "tail", "-n", str(n), path], timeout=4.0)
    if rc == 0:
        return out.splitlines()
    return []


async def _truncate_log_file(path: str) -> bool:
    rc, _, _ = await _exec_cmd(["sudo", "-n", "truncate", "-s", "0", path], timeout=3.0)
    return rc == 0


def _parse_log_date_to_dt(line: str) -> Optional[datetime.date]:
    """Trích xuất ngày từ các định dạng log phổ biến (Nginx/OLS/ISO/syslog)."""
    # [29/Nov/2026:20:42:34 +0700]
    m1 = re.search(r"\[(\d{2}/[A-Za-z]{3}/\d{4}):", line)
    if m1:
        try:
            return datetime.datetime.strptime(m1.group(1), "%d/%b/%Y").date()
        except ValueError:
            pass
    # 2026-11-29 hoặc 2026/11/29
    m2 = re.search(r"\b(\d{4}[-/]\d{2}[-/]\d{2})\b", line)
    if m2:
        try:
            return datetime.datetime.strptime(m2.group(1).replace("/", "-"), "%Y-%m-%d").date()
        except ValueError:
            pass
    return None


def _filter_log_lines(
    lines: List[str],
    keyword: str = "",
    start_date: str = "",
    end_date: str = "",
) -> List[str]:
    kw = (keyword or "").strip().lower()
    sd = None
    ed = None
    try:
        if start_date:
            sd = datetime.datetime.strptime(start_date.strip(), "%Y-%m-%d").date()
    except ValueError:
        sd = None
    try:
        if end_date:
            ed = datetime.datetime.strptime(end_date.strip(), "%Y-%m-%d").date()
    except ValueError:
        ed = None

    if not kw and not sd and not ed:
        return lines

    filtered = []
    for line in lines:
        if kw and kw not in line.lower():
            continue
        if sd or ed:
            d = _parse_log_date_to_dt(line)
            if d:
                if sd and d < sd:
                    continue
                if ed and d > ed:
                    continue
        filtered.append(line)
    return filtered


async def _get_accessible_domains(current_user: dict) -> List[Dict[str, Any]]:
    db = await get_db_connection()
    try:
        if current_user.get("role") == "admin":
            cur = await db.execute("SELECT id, domain_name, user_id, webserver, status FROM domains ORDER BY domain_name ASC")
        elif current_user.get("web_domain_id"):
            cur = await db.execute("SELECT id, domain_name, user_id, webserver, status FROM domains WHERE id = ?", (current_user["web_domain_id"],))
        else:
            cur = await db.execute("SELECT id, domain_name, user_id, webserver, status FROM domains WHERE user_id = ? ORDER BY domain_name ASC", (current_user["id"],))
        rows = await cur.fetchall()
        return [dict(r) for r in rows]
    finally:
        await db.close()


def _resolve_website_log_paths(domain_name: str, log_type: str) -> Dict[str, Any]:
    clean_domain = re.sub(r"[^a-zA-Z0-9._-]", "", (domain_name or "").strip().lower())
    iso_u = domain_to_linux_user(clean_domain)
    log_dir = f"/home/{iso_u}/domains/{clean_domain}/logs"
    if log_type == "error":
        candidates = [
            f"{log_dir}/error.log",
            f"/usr/local/lsws/logs/{clean_domain}.error_log",
        ]
    elif log_type == "php_error":
        candidates = [
            f"/home/{iso_u}/logs/php-fpm.error.log",
            f"{log_dir}/php-fpm.error.log",
        ]
    else:
        candidates = [
            f"{log_dir}/access.log",
            f"/usr/local/lsws/logs/{clean_domain}.access_log",
        ]
    return {"clean_domain": clean_domain, "iso_u": iso_u, "log_dir": log_dir, "candidates": candidates}


# ==========================================================================
# 1. PANEL LOGS (Operation Logs & Panel Runtime Logs)
# ==========================================================================
@router.get("/panel/operations")
async def get_panel_operation_logs(
    keyword: str = Query(""),
    limit: int = Query(100, ge=10, le=500),
    current_user: dict = Depends(get_current_user),
):
    _require_admin(current_user)
    db = await get_db_connection()
    try:
        kw = (keyword or "").strip()
        base_sql = (
            "SELECT t.id, t.action, t.status, t.log_file, t.created_at, t.completed_at, u.username "
            "FROM tasks t LEFT JOIN users u ON u.id = t.user_id "
        )
        if kw:
            like = f"%{kw}%"
            cur = await db.execute(
                base_sql + "WHERE t.action LIKE ? OR t.status LIKE ? OR t.log_file LIKE ? OR u.username LIKE ? "
                "ORDER BY t.created_at DESC LIMIT ?",
                (like, like, like, like, limit),
            )
        else:
            cur = await db.execute(base_sql + "ORDER BY t.created_at DESC LIMIT ?", (limit,))
        rows = await cur.fetchall()
        items = [
            {
                "id": r["id"],
                "task_type": r["action"],
                "title": f"{r['action']}" + (f" (@{r['username']})" if r["username"] else ""),
                "status": r["status"],
                "log_output": r["log_file"],
                "created_at": r["created_at"],
                "completed_at": r["completed_at"],
            }
            for r in rows
        ]
        return {"items": items, "total": len(items)}
    finally:
        await db.close()


@router.get("/panel/runtime")
async def get_panel_runtime_logs(
    lines: int = Query(100, ge=10, le=2000),
    keyword: str = Query(""),
    current_user: dict = Depends(get_current_user),
):
    _require_admin(current_user)
    rc, out, err = await _exec_cmd(
        ["sudo", "-n", "journalctl", "-u", "presspanel.service", "--no-pager", "-n", str(lines)],
        timeout=5.0,
    )
    raw_lines = out.splitlines() if rc == 0 else []
    if not raw_lines and err:
        raw_lines = [f"[info] {err.strip()}"]
    filtered = _filter_log_lines(raw_lines, keyword=keyword)
    return {
        "source": "systemd: presspanel.service",
        "lines": filtered,
        "raw": "\n".join(filtered),
        "count": len(filtered),
    }


# ==========================================================================
# 2. WEBSITE LOGS & LOG SECURITY ANALYSIS
# ==========================================================================
@router.get("/websites/summary")
async def get_websites_logs_summary(current_user: dict = Depends(get_current_user)):
    domains = await _get_accessible_domains(current_user)
    items = []
    total_bytes = 0
    for d in domains:
        info = _resolve_website_log_paths(d["domain_name"], "access")
        st = await _stat_path(info["log_dir"])
        sz = st["size_bytes"]
        total_bytes += sz
        items.append({
            "id": d["id"],
            "domain_name": d["domain_name"],
            "webserver": d.get("webserver") or "ols",
            "status": d.get("status") or "active",
            "log_dir": info["log_dir"],
            "size_bytes": sz,
            "size_mb": round(sz / (1024 * 1024), 2),
        })
    return {
        "websites": items,
        "total_bytes": total_bytes,
        "total_mb": round(total_bytes / (1024 * 1024), 2),
    }


@router.get("/websites/{domain_id}")
async def get_website_logs(
    domain_id: int,
    log_type: str = Query("access"),
    lines: int = Query(100, ge=10, le=2000),
    keyword: str = Query(""),
    start_date: str = Query(""),
    end_date: str = Query(""),
    current_user: dict = Depends(get_current_user),
):
    domains = await _get_accessible_domains(current_user)
    target = next((d for d in domains if d["id"] == domain_id), None)
    if not target:
        raise HTTPException(status_code=404, detail="Không tìm thấy website hoặc không có quyền truy cập.")

    info = _resolve_website_log_paths(target["domain_name"], log_type)
    selected_file = info["candidates"][0]
    file_size = 0
    for c in info["candidates"]:
        st = await _stat_path(c)
        if st["exists"]:
            selected_file = c
            file_size = st["size_bytes"]
            break

    dir_stat = await _stat_path(info["log_dir"])
    raw_lines = await _read_tail_lines(selected_file, lines_limit=lines)
    filtered = _filter_log_lines(raw_lines, keyword=keyword, start_date=start_date, end_date=end_date)

    return {
        "domain_id": target["id"],
        "domain_name": target["domain_name"],
        "log_type": log_type,
        "log_dir": info["log_dir"],
        "file_path": selected_file,
        "file_size_bytes": file_size,
        "total_dir_bytes": dir_stat["size_bytes"],
        "lines": filtered,
        "raw": "\n".join(filtered),
        "count": len(filtered),
    }


@router.post("/websites/{domain_id}/clear")
async def clear_website_logs(
    domain_id: int,
    log_type: str = Query("all"),
    current_user: dict = Depends(get_current_user),
):
    domains = await _get_accessible_domains(current_user)
    target = next((d for d in domains if d["id"] == domain_id), None)
    if not target:
        raise HTTPException(status_code=404, detail="Không tìm thấy website hoặc không có quyền truy cập.")

    types_to_clear = ["access", "error", "php_error"] if log_type == "all" else [log_type]
    cleared = []
    for lt in types_to_clear:
        info = _resolve_website_log_paths(target["domain_name"], lt)
        for c in info["candidates"]:
            st = await _stat_path(c)
            if st["exists"]:
                if await _truncate_log_file(c):
                    cleared.append(c)
    return {"status": "ok", "cleared": cleared, "message": f"Đã làm sạch {len(cleared)} tệp nhật ký."}


@router.get("/websites/{domain_id}/analysis")
async def analyze_website_logs(
    domain_id: int,
    limit: int = Query(1500, ge=100, le=2000),
    current_user: dict = Depends(get_current_user),
):
    domains = await _get_accessible_domains(current_user)
    target = next((d for d in domains if d["id"] == domain_id), None)
    if not target:
        raise HTTPException(status_code=404, detail="Không tìm thấy website hoặc không có quyền truy cập.")

    info = _resolve_website_log_paths(target["domain_name"], "access")
    selected_file = info["candidates"][0]
    for c in info["candidates"]:
        st = await _stat_path(c)
        if st["exists"]:
            selected_file = c
            break

    lines = await _read_tail_lines(selected_file, lines_limit=limit)
    status_buckets = {"2xx": 0, "3xx": 0, "4xx": 0, "5xx": 0}
    ip_counts = Counter()
    error_uri_counts = Counter()
    threat_hits = Counter()

    log_re = re.compile(r'^(\S+)\s+\S+\s+\S+\s+\[[^\]]+\]\s+"[A-Z]+\s+([^\s"]+)[^"]*"\s+(\d{3})\b')
    threat_patterns = [
        ("wp-login.php", "Brute-force wp-login.php"),
        ("xmlrpc.php", "XML-RPC Flood / Pingback"),
        (".env", "Dò tìm file cấu hình .env"),
        ("wp-config", "Dò tìm wp-config"),
        ("eval(", "Nghi vấn PHP Injection"),
        ("union select", "Nghi vấn SQL Injection"),
        ("../", "Nghi vấn Path Traversal"),
    ]

    for ln in lines:
        m = log_re.match(ln)
        if m:
            ip, uri, code_str = m.group(1), m.group(2), m.group(3)
            code = int(code_str)
            ip_counts[ip] += 1
            if 200 <= code < 300:
                status_buckets["2xx"] += 1
            elif 300 <= code < 400:
                status_buckets["3xx"] += 1
            elif 400 <= code < 500:
                status_buckets["4xx"] += 1
                error_uri_counts[(uri[:80], code)] += 1
            elif code >= 500:
                status_buckets["5xx"] += 1
                error_uri_counts[(uri[:80], code)] += 1

        lower_ln = ln.lower()
        for pat, label in threat_patterns:
            if pat in lower_ln:
                threat_hits[label] += 1

    return {
        "domain_name": target["domain_name"],
        "analyzed_lines": len(lines),
        "status_summary": status_buckets,
        "top_ips": [{"ip": ip, "requests": cnt} for ip, cnt in ip_counts.most_common(10)],
        "top_error_uris": [
            {"uri": uri, "status": code, "count": cnt}
            for (uri, code), cnt in error_uri_counts.most_common(10)
        ],
        "security_alerts": [{"pattern": k, "hits": v} for k, v in threat_hits.most_common(10)],
    }


# ==========================================================================
# 3. LOGS AUDIT (/var/log System Logs)
# ==========================================================================
@router.get("/audit/files")
async def list_audit_log_files(current_user: dict = Depends(get_current_user)):
    _require_admin(current_user)
    items = []
    for entry in AUDIT_LOG_CATALOG:
        st = await _stat_path(entry["path"])
        items.append({
            **entry,
            "exists": st["exists"],
            "size_bytes": st["size_bytes"],
            "size_mb": round(st["size_bytes"] / (1024 * 1024), 2),
        })
    return {"files": items}


@router.get("/audit/read")
async def read_audit_log_file(
    file_id: str = Query("syslog"),
    lines: int = Query(100, ge=10, le=2000),
    keyword: str = Query(""),
    current_user: dict = Depends(get_current_user),
):
    _require_admin(current_user)
    entry = next((e for e in AUDIT_LOG_CATALOG if e["id"] == file_id), None)
    if not entry:
        raise HTTPException(status_code=404, detail="Tệp nhật ký không nằm trong danh sách cho phép.")
    st = await _stat_path(entry["path"])
    raw_lines = await _read_tail_lines(entry["path"], lines_limit=lines) if st["exists"] else []
    filtered = _filter_log_lines(raw_lines, keyword=keyword)
    return {
        **entry,
        "exists": st["exists"],
        "size_bytes": st["size_bytes"],
        "lines": filtered,
        "raw": "\n".join(filtered),
        "count": len(filtered),
    }


# ==========================================================================
# 4. SSH LOGIN LOGS (/var/log/auth.log)
# ==========================================================================
@router.get("/ssh")
async def get_ssh_login_logs(
    status: str = Query("all"),
    keyword: str = Query(""),
    limit: int = Query(200, ge=20, le=1000),
    current_user: dict = Depends(get_current_user),
):
    _require_admin(current_user)
    raw_lines = await _read_tail_lines("/var/log/auth.log", lines_limit=1500)
    if not raw_lines:
        rc, out, _ = await _exec_cmd(
            ["sudo", "-n", "journalctl", "-u", "ssh", "-u", "sshd", "--no-pager", "-n", "1000"],
            timeout=5.0,
        )
        if rc == 0:
            raw_lines = out.splitlines()

    events = []
    success_cnt = 0
    failed_cnt = 0
    unique_ips = set()

    acc_re = re.compile(r"^([A-Za-z0-9:.\-T+\s]+?)\s+\S+\s+sshd\[\d+\]:\s+Accepted\s+(\S+)\s+for\s+(\S+)\s+from\s+(\S+)\s+port\s+(\d+)")
    fail_re = re.compile(r"^([A-Za-z0-9:.\-T+\s]+?)\s+\S+\s+sshd\[\d+\]:\s+Failed\s+(\S+)\s+for\s+(?:invalid user\s+)?(\S+)\s+from\s+(\S+)\s+port\s+(\d+)")
    inv_re = re.compile(r"^([A-Za-z0-9:.\-T+\s]+?)\s+\S+\s+sshd\[\d+\]:\s+Invalid user\s+(\S+)\s+from\s+(\S+)\s+port\s+(\d+)")

    kw = (keyword or "").strip().lower()

    for ln in reversed(raw_lines):
        if "sshd" not in ln:
            continue
        ev = None
        m_acc = acc_re.match(ln)
        if m_acc:
            ev = {
                "timestamp": m_acc.group(1).strip(),
                "method": m_acc.group(2),
                "user": m_acc.group(3),
                "ip": m_acc.group(4),
                "port": m_acc.group(5),
                "status": "success",
            }
            success_cnt += 1
        else:
            m_fail = fail_re.match(ln)
            if m_fail:
                ev = {
                    "timestamp": m_fail.group(1).strip(),
                    "method": m_fail.group(2),
                    "user": m_fail.group(3),
                    "ip": m_fail.group(4),
                    "port": m_fail.group(5),
                    "status": "failed",
                }
                failed_cnt += 1
            else:
                m_inv = inv_re.match(ln)
                if m_inv:
                    ev = {
                        "timestamp": m_inv.group(1).strip(),
                        "method": "invalid_user",
                        "user": m_inv.group(2),
                        "ip": m_inv.group(3),
                        "port": m_inv.group(4),
                        "status": "failed",
                    }
                    failed_cnt += 1

        if ev:
            unique_ips.add(ev["ip"])
            if status in ("success", "failed") and ev["status"] != status:
                continue
            if kw and kw not in f"{ev['ip']} {ev['user']} {ev['method']} {ev['timestamp']}".lower():
                continue
            events.append(ev)
            if len(events) >= limit:
                break

    return {
        "summary": {
            "total": success_cnt + failed_cnt,
            "success": success_cnt,
            "failed": failed_cnt,
            "unique_ips": len(unique_ips),
        },
        "events": events,
    }


# ==========================================================================
# 5. SOFT LOGS (Service & Software Logs)
# ==========================================================================
@router.get("/soft/list")
async def list_soft_logs(current_user: dict = Depends(get_current_user)):
    _require_admin(current_user)
    items = []
    for entry in SOFT_LOG_CATALOG:
        st = await _stat_path(entry["path"])
        if st["exists"]:
            items.append({
                **entry,
                "exists": True,
                "size_bytes": st["size_bytes"],
                "size_mb": round(st["size_bytes"] / (1024 * 1024), 2),
            })
    return {"items": items}


@router.get("/soft/read")
async def read_soft_log(
    soft_id: str = Query("ols_error"),
    lines: int = Query(100, ge=10, le=2000),
    keyword: str = Query(""),
    current_user: dict = Depends(get_current_user),
):
    _require_admin(current_user)
    entry = next((e for e in SOFT_LOG_CATALOG if e["id"] == soft_id), None)
    if not entry:
        raise HTTPException(status_code=404, detail="Log dịch vụ không tồn tại.")
    st = await _stat_path(entry["path"])
    raw_lines = await _read_tail_lines(entry["path"], lines_limit=lines) if st["exists"] else []
    filtered = _filter_log_lines(raw_lines, keyword=keyword)
    return {
        **entry,
        "exists": st["exists"],
        "size_bytes": st["size_bytes"],
        "lines": filtered,
        "raw": "\n".join(filtered),
        "count": len(filtered),
    }


@router.post("/soft/clear")
async def clear_soft_log(
    soft_id: str = Query(...),
    current_user: dict = Depends(get_current_user),
):
    _require_admin(current_user)
    entry = next((e for e in SOFT_LOG_CATALOG if e["id"] == soft_id), None)
    if not entry:
        raise HTTPException(status_code=404, detail="Log dịch vụ không tồn tại.")
    ok = await _truncate_log_file(entry["path"])
    if not ok:
        raise HTTPException(status_code=500, detail="Không thể dọn sạch tệp log dịch vụ.")
    return {"status": "ok", "message": f"Đã làm sạch {entry['name']}."}
