import os
import re
import json
import subprocess
import shutil
import time
import asyncio
import platform
import uuid
from typing import List, Optional, Dict, Any, Tuple
from fastapi import APIRouter, Depends, HTTPException, Query, BackgroundTasks
from pydantic import BaseModel, Field
from app.api.deps import get_current_user
from app.db.session import get_db_connection
from app.executor.gatekeeper import run_gatekeeper
from app.services.hierarchy_service import (
    normalize_role,
    sanitize_linux_username,
    build_cgroup_rel_path,
    resolve_cage_runtime_mode,
)

ALLOWED_PHP_VERSIONS = {"5.6", "7.0", "7.1", "7.2", "7.3", "7.4", "8.0", "8.1", "8.2", "8.3", "8.4", "8.5"}
ALLOWED_WEBSERVERS = {"ols", "nginx"}

PRESSPANEL_BASE = "/opt/presspanel"

router = APIRouter(prefix="/domains", tags=["Websites & Domains"])

_disk_usage_cache = {}  # {path: (size_mb, timestamp)}
_DOMAIN_CPU_PREV_STATE = None  # {"ts": float, "procs": {pid: (user, ticks, rss_bytes)}, "cgroups": {user: usage_usec}}


def _sample_linux_domain_metrics(domain_targets: dict) -> dict:
    """Lấy snapshot tức thời từ /proc và cgroup v2 cpu.stat cho từng website."""
    try:
        import pwd
    except ImportError:
        pwd = None

    page_size = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096
    uid_cache = {}
    procs = {}
    target_users = set(domain_targets.keys())

    try:
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            pid = int(entry)
            pdir = f"/proc/{entry}"
            try:
                uid = os.stat(pdir).st_uid
                if uid not in uid_cache:
                    if pwd is not None:
                        try:
                            uid_cache[uid] = pwd.getpwuid(uid).pw_name
                        except KeyError:
                            uid_cache[uid] = str(uid)
                    else:
                        uid_cache[uid] = str(uid)
                u_name = uid_cache[uid]

                with open(f"{pdir}/stat", "r", encoding="utf-8", errors="ignore") as sf:
                    stat_raw = sf.read()
                rparen = stat_raw.rfind(")")
                if rparen == -1:
                    continue
                comm = stat_raw[stat_raw.find("(") + 1:rparen]
                fields = stat_raw[rparen + 2:].split()
                if len(fields) <= 21:
                    continue
                utime = int(fields[11])
                stime = int(fields[12])
                rss_pages = int(fields[21])
                ticks = utime + stime
                rss_bytes = max(0, rss_pages) * page_size

                target_user = u_name
                if u_name not in target_users and ("lsphp" in comm or "php-fpm" in comm or "pool" in comm):
                    try:
                        with open(f"{pdir}/cmdline", "rb") as cf:
                            cmd_str = cf.read().replace(b"\x00", b" ").decode("utf-8", errors="ignore")
                        for iso_u in target_users:
                            if iso_u in cmd_str:
                                target_user = iso_u
                                break
                    except Exception:
                        pass

                if target_user in target_users:
                    procs[pid] = (target_user, ticks, rss_bytes)
            except (FileNotFoundError, ProcessLookupError, PermissionError, ValueError):
                continue
    except Exception:
        pass

    cgroups = {}
    for iso_u, reseller_id in domain_targets.items():
        for cg_dir in (
            f"/sys/fs/cgroup/wpc/reseller_{reseller_id}/user_{iso_u}",
            f"/sys/fs/cgroup/wpc/reseller_1/user_{iso_u}",
            f"/sys/fs/cgroup/wpc/user_{iso_u}",
        ):
            cpu_stat_path = f"{cg_dir}/cpu.stat"
            if os.path.exists(cpu_stat_path):
                try:
                    with open(cpu_stat_path, "r", encoding="utf-8") as cf:
                        for line in cf:
                            if line.startswith("usage_usec "):
                                val = int(line.split()[1])
                                if val > cgroups.get(iso_u, 0):
                                    cgroups[iso_u] = val
                                break
                except Exception:
                    pass

    return {"ts": time.monotonic(), "procs": procs, "cgroups": cgroups}

def domain_to_linux_user(domain: str) -> str:
    # Bỏ www. và chuyển sang viết liền không dấu chấm
    clean = re.sub(r"^(https?://)?(www\.)?", "", domain.strip().lower())
    clean = re.sub(r"[^a-z0-9]", "", clean)
    if clean in ("phpmyadminsys", "phpmyadmin", "pma", "pmasys"):
        return "pma"
    if clean in ("pgadminsys", "pgadmin"):
        return "pgadmin"
    if clean in ("webmailsys", "roundcube"):
        return "roundcube"
    if not clean:
        clean = "webuser"
    # Giới hạn 32 ký tự theo giới hạn cứng của Linux useradd
    return clean[:32]

def check_file_exists_privileged(path: str) -> bool:
    """Kiểm tra sự tồn tại của file, tự động fallback qua sudo nếu bị chặn quyền thư mục cha"""
    if not path:
        return False
    try:
        if os.path.exists(path):
            return True
    except Exception:
        pass
    if platform.system() == "Linux":
        try:
            res = subprocess.run(["sudo", "test", "-f", path], check=False)
            return res.returncode == 0
        except Exception:
            pass
def is_webserver_service_running(ws: str) -> bool:
    """Kiểm tra một webserver cụ thể (nginx, ols, caddy, apache) có thực sự đang chạy trên Linux không"""
    if platform.system() != "Linux":
        return False
    ws = (ws or "").lower()
    svc_map = {
        "nginx": (["nginx", "openresty"], ["-x", "nginx"]),
        "ols": (["lshttpd", "lsws"], ["-f", "openlitespeed|litespeed|lshttpd"]),
        "caddy": (["caddy"], ["-x", "caddy"]),
        "apache": (["httpd", "apache2"], ["-x", "httpd|apache2"]),
    }
    svcs, pgrep_args = svc_map.get(ws, ([], []))
    for svc in svcs:
        try:
            r = subprocess.run(["systemctl", "is-active", "--quiet", svc], check=False)
            if r.returncode == 0:
                return True
        except Exception:
            pass
    if pgrep_args:
        try:
            if pgrep_args[0] == "-x" and "|" in pgrep_args[1]:
                for pname in pgrep_args[1].split("|"):
                    r = subprocess.run(["pgrep", "-x", pname], capture_output=True, check=False)
                    if r.returncode == 0:
                        return True
            else:
                r = subprocess.run(["pgrep"] + pgrep_args, capture_output=True, check=False)
                if r.returncode == 0:
                    return True
        except Exception:
            pass
    return False

def detect_running_webserver() -> str:
    """Phát hiện chính xác webserver đang chạy thực tế trên Linux (Nginx, OpenLiteSpeed, Caddy, Apache)"""
    if platform.system() == "Linux":
        # Ưu tiên kiểm tra webserver mặc định trong wpc.conf trước nếu nó đang chạy
        preferred = ""
        try:
            from app.core.config import CONF_DATA
            preferred = str(CONF_DATA.get("default_webserver", "")).lower().strip()
        except Exception:
            pass
        order = ["nginx", "ols", "caddy", "apache"]
        if preferred in order:
            order.remove(preferred)
            order.insert(0, preferred)
        for ws in order:
            if is_webserver_service_running(ws):
                return ws

    try:
        from app.core.config import CONF_DATA
        cfg_ws = str(CONF_DATA.get("default_webserver", "")).lower().strip()
        if cfg_ws in ("nginx", "ols", "caddy", "apache"):
            return cfg_ws
    except Exception:
        pass

    if os.path.exists("/etc/nginx/nginx.conf") or os.path.isdir("/etc/nginx/conf.d"):
        return "nginx"
    if os.path.exists("/usr/local/lsws"):
        return "ols"
    if os.path.exists("/etc/caddy/Caddyfile"):
        return "caddy"
    return "nginx"

def nginx_supports_brotli() -> bool:
    """Kiểm tra xem Nginx hiện tại có hỗ trợ directive brotli hay không (module ngx_brotli)"""
    if platform.system() != "Linux":
        return False
    try:
        proc = subprocess.run(["nginx", "-V"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
        output = (proc.stderr or "") + (proc.stdout or "")
        if "ngx_brotli" in output or "brotli" in output:
            return True
    except Exception:
        pass
    for mod_path in ["/etc/nginx/modules-enabled", "/etc/nginx/modules", "/usr/lib/nginx/modules"]:
        if os.path.isdir(mod_path):
            try:
                for f in os.listdir(mod_path):
                    if "brotli" in f.lower():
                        return True
            except Exception:
                pass
    return False

def clean_nginx_conf_brotli(file_path: str):
    """Xóa bỏ triệt để directive brotli khỏi file vhost nếu Nginx không hỗ trợ ngx_brotli"""
    if not file_path or not os.path.exists(file_path):
        return
    try:
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            c = f.read()
        if "brotli" in c:
            c_clean = re.sub(r"^[ \t]*brotli(?:_[a-z_]+)?[ \t]+[^;]+;[ \t]*[\r\n]*", "", c, flags=re.MULTILINE)
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(c_clean)
    except Exception:
        subprocess.run(["sudo", "sed", "-i", "-E", r"/^[[:space:]]*brotli/d", file_path], check=False)


def read_file_privileged(path: str) -> str:
    """Đọc nội dung file an toàn, fallback qua sudo cat nếu user wpc bị PermissionError hoặc thư mục cha bị khóa quyền"""
    if not path:
        return ""
    content = ""
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
    except Exception:
        pass
    if not content and platform.system() == "Linux":
        try:
            proc = subprocess.run(["sudo", "cat", path], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
            if proc.returncode == 0:
                content = proc.stdout
        except Exception:
            pass
    return content

def sync_nginx_vhost_rate_limit(domain_name: str, rate_limit: str) -> bool:
    """
    Cập nhật an toàn chỉ thị set $limit_rate trong file vhost Nginx bằng quyền sudo
    Tránh lỗi Permission Denied khi tiến trình API chạy dưới quyền wpc
    """
    vhost_path = f"/etc/nginx/conf.d/{domain_name}.conf"
    if not os.path.exists(vhost_path):
        return False
    try:
        clean_rate = (rate_limit or "0").strip()
        v_txt = read_file_privileged(vhost_path)
        if not v_txt:
            return False

        if "set $limit_rate" in v_txt:
            v_txt = re.sub(r"set \$limit_rate [^;]+;", f"set $limit_rate {clean_rate};", v_txt)
        else:
            v_txt = re.sub(
                r"location / \{",
                f"set $limit_rate {clean_rate};\n    limit_rate $limit_rate;\n    fastcgi_limit_rate $limit_rate;\n\n    location / {{",
                v_txt,
                count=1
            )

        tmp_v = f"/tmp/vhost_{uuid.uuid4().hex}.conf"
        with open(tmp_v, "w", encoding="utf-8") as tf:
            tf.write(v_txt)

        subprocess.run(["sudo", "mv", "-f", tmp_v, vhost_path], check=True)
        subprocess.run(["sudo", "chmod", "644", vhost_path], check=False)
        subprocess.run(["sudo", "chown", "root:root", vhost_path], check=False)
        return True
    except Exception as e:
        print(f"Error syncing nginx vhost rate limit for {domain_name}: {e}")
        return False

def reload_nginx_service() -> bool:
    """Kiểm tra cú pháp và reload an toàn Nginx bằng sudo"""
    try:
        t_res = subprocess.run(["sudo", "nginx", "-t"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
        if t_res.returncode == 0:
            subprocess.run(["sudo", "nginx", "-s", "reload"], check=False)
            return True
        else:
            print(f"Nginx config test failed: {t_res.stderr}")
            return False
    except Exception as e:
        print(f"Error reloading nginx: {e}")
        return False

async def get_path_disk_usage_mb(path: str) -> float:
    if not path or not os.path.exists(path):
        return 0.0
    now = time.time()
    if path in _disk_usage_cache:
        cached_size, ts = _disk_usage_cache[path]
        if now - ts < 60:  # Cache 60 giây tránh scan I/O liên tục
            return cached_size

    size_mb = 0.0
    if platform.system() == "Linux":
        try:
            proc = await asyncio.create_subprocess_exec(
                "du", "-sm", path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=0.8)
            if proc.returncode == 0:
                first_part = out.decode("utf-8", errors="ignore").split()[0]
                size_mb = float(first_part)
        except Exception:
            pass

    if size_mb == 0.0:
        try:
            total = 0
            for root, _, files in os.walk(path):
                for f in files:
                    fp = os.path.join(root, f)
                    if not os.path.islink(fp) and os.path.exists(fp):
                        total += os.path.getsize(fp)
            size_mb = round(total / (1024 * 1024), 1)
        except Exception:
            pass

    if size_mb > 0:
        _disk_usage_cache[path] = (size_mb, now)
    elif path in _disk_usage_cache:
        return _disk_usage_cache[path][0]

    return size_mb

class DomainCreate(BaseModel):
    domain_name: str
    webserver: str = "ols"
    php_version: str = "8.2"
    install_wp: bool = False
    package_id: Optional[int] = None
    app_type: str = "php"
    doc_root_sub: Optional[str] = ""
    git_url: Optional[str] = ""
    remark: Optional[str] = ""
    wp_title: Optional[str] = "My WordPress Site"
    wp_admin_user: Optional[str] = "admin"
    wp_admin_pass: Optional[str] = ""
    wp_admin_email: Optional[str] = ""
    wp_lang: Optional[str] = "vi"
    laravel_queue: bool = False
    isolation_mode: str = "firecracker"
    vm_vcpu: int = 1
    vm_mem_mb: int = 256
    vm_disk_mb: int = 2048
    vm_app_port: int = 8080
    node_mode: Optional[str] = "default"
    node_path: Optional[str] = ""
    node_name: Optional[str] = ""
    node_port: Optional[int] = 3000
    node_start: Optional[str] = "app.js"
    node_version: Optional[str] = "20"
    pm2_cluster: Optional[int] = 1
    pm2_mem_mb: Optional[int] = 1024
    pm2_autorestart: bool = True
    node_pkg_mgr: Optional[str] = "npm"
    node_no_install: bool = False
    proxy_mode: Optional[str] = "default"
    proxy_target_type: Optional[str] = "url"
    proxy_target: Optional[str] = None
    proxy_host: Optional[str] = "$http_host"
    proxy_rewrite_from: Optional[str] = ""
    proxy_rewrite_to: Optional[str] = ""
    create_db: bool = False
    db_type: str = "mysql"
    db_name: Optional[str] = None
    db_user: Optional[str] = None
    db_password: Optional[str] = None

class DomainBatchDeleteRequest(BaseModel):
    domain_ids: List[int]

class DomainRenameRequest(BaseModel):
    new_domain_name: str

class DomainChangePlanRequest(BaseModel):
    package_id: Optional[int] = None

class DomainUpdateRequest(BaseModel):
    php_version: Optional[str] = None
    package_id: Optional[int] = None
    allow_ssh: Optional[bool] = None
    rate_limit: Optional[str] = None
    status: Optional[str] = None
    cpu_pct: Optional[int] = Field(None, ge=10, le=12800)
    mem_mb: Optional[int] = Field(None, ge=128, le=524288)
    disk_mb: Optional[int] = Field(None, ge=100, le=5000000)
    io_weight: Optional[int] = Field(None, ge=10, le=1000)
    pids_max: Optional[int] = Field(None, ge=20, le=50000)
    io_mbps: Optional[int] = Field(None, ge=1, le=5000)
    iops_limit: Optional[int] = Field(None, ge=50, le=500000)
    inode_limit: Optional[int] = Field(None, ge=1000, le=10000000)
    max_databases: Optional[int] = Field(None, ge=0, le=1000)
    reset_custom_limits: bool = False


async def _ensure_domain_resource_columns(db):
    """Đảm bảo bảng domains có các cột tùy chỉnh tài nguyên và phân cấp 4 tầng."""
    try:
        cur = await db.execute("PRAGMA table_info(domains)")
        cols = {r[1] for r in await cur.fetchall()}
        for col_name in ("cpu_pct", "mem_mb", "disk_mb", "io_weight", "pids_max", "io_mbps", "iops_limit", "inode_limit", "max_databases", "reseller_id", "app_user_id"):
            if col_name not in cols:
                await db.execute(f"ALTER TABLE domains ADD COLUMN {col_name} INTEGER DEFAULT NULL")
        for txt_col in ("php_disable_functions", "php_ini_json", "runtime_config_json", "vhost_config_json", "rewrite_rules_json", "linux_user"):
            if txt_col not in cols:
                await db.execute(f"ALTER TABLE domains ADD COLUMN {txt_col} TEXT DEFAULT NULL")
        if "aliases" not in cols:
            await db.execute("ALTER TABLE domains ADD COLUMN aliases TEXT DEFAULT ''")
        await db.commit()
    except Exception:
        pass


async def _get_cage_runtime_mode(db) -> str:
    """Lấy cấu hình cage_runtime_mode từ bảng system_settings (mặc định strict)."""
    try:
        cur = await db.execute("SELECT value FROM system_settings WHERE key = 'cage_runtime_mode' LIMIT 1")
        row = await cur.fetchone()
        raw_val = row[0] if row else None
    except Exception:
        raw_val = None
    return resolve_cage_runtime_mode(raw_val)


async def _ensure_application_user_for_domain(
    db,
    domain_id: int,
    domain_name: str,
    isolated_user: str,
    owner_user_id: int,
    owner_role: str,
    parent_id: Optional[int],
    reseller_id: Optional[int],
    slice_name: str,
    cpu_pct: int,
    mem_mb: int,
    disk_mb: int,
    allow_ssh: int,
) -> Optional[int]:
    """Đồng bộ mỗi Web Application là một tài khoản/user Linux độc lập với role='application'."""
    try:
        import uuid as _uuid
        from app.core.security import get_password_hash
    except Exception:
        return None
    app_username = sanitize_linux_username(isolated_user or domain_to_linux_user(domain_name), fallback=f"app{domain_id}")
    if not app_username:
        return None
    eff_parent = owner_user_id if normalize_role(owner_role) == "user" else (parent_id or owner_user_id)
    eff_reseller = reseller_id if reseller_id is not None else (owner_user_id if normalize_role(owner_role) == "reseller" else parent_id)
    try:
        u_cur = await db.execute("SELECT id, role FROM users WHERE username = ? OR web_domain_id = ? LIMIT 1", (app_username, domain_id))
        existing = await u_cur.fetchone()
        if existing:
            app_uid = existing["id"]
            await db.execute(
                """UPDATE users
                   SET role = 'application', parent_id = ?, reseller_id = ?, web_domain_id = ?,
                       linux_user = ?, slice_name = ?, cpu_pct = ?, mem_mb = ?, disk_mb = ?, allow_ssh = ?
                   WHERE id = ?""",
                (eff_parent, eff_reseller, domain_id, app_username, slice_name, int(cpu_pct or 100), int(mem_mb or 1024), int(disk_mb or 5120), 1 if allow_ssh else 0, app_uid),
            )
        else:
            pw_hash = get_password_hash(_uuid.uuid4().hex)
            email_val = f"{app_username}@app.local"
            ins = await db.execute(
                """INSERT INTO users (username, email, password_hash, full_name, role, status, parent_id, reseller_id, web_domain_id, linux_user, slice_name, cpu_pct, mem_mb, disk_mb, allow_ssh)
                   VALUES (?, ?, ?, ?, 'application', 'active', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (app_username, email_val, pw_hash, f"Web App: {domain_name}", eff_parent, eff_reseller, domain_id, app_username, slice_name, int(cpu_pct or 100), int(mem_mb or 1024), int(disk_mb or 5120), 1 if allow_ssh else 0),
            )
            app_uid = ins.lastrowid
        await db.execute("UPDATE domains SET app_user_id = ?, reseller_id = ?, linux_user = ? WHERE id = ?", (app_uid, eff_reseller, app_username, domain_id))
        return app_uid
    except Exception:
        return None


_ALIAS_DOMAIN_RE = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


def _parse_and_normalize_aliases(raw_input: str, primary_domain: str) -> Tuple[List[str], List[str]]:
    """Chuẩn hóa danh sách alias domain (lowercase, bỏ scheme/path, loại domain chính & www, phát hiện domain lỗi)."""
    primary_low = str(primary_domain or "").strip().lower()
    www_primary = f"www.{primary_low}" if primary_low else ""
    blocked_aliases = {"localhost", "127.0.0.1", "::1", "0.0.0.0", "presspanel.org", "www.presspanel.org", "panel.presspanel.org"}
    tokens = re.split(r"[\s,;]+", str(raw_input or "").strip())
    valid: List[str] = []
    invalid: List[str] = []
    seen = set()
    for tok in tokens:
        t = tok.strip().lower()
        if not t:
            continue
        t = re.sub(r"^https?://", "", t)
        t = t.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].strip().rstrip(".")
        if not t:
            continue
        if t in (primary_low, www_primary):
            continue
        if t in blocked_aliases or t.endswith(".presspanel.org"):
            if t not in invalid:
                invalid.append(t)
            continue
        if not _ALIAS_DOMAIN_RE.match(t):
            if t not in invalid:
                invalid.append(t)
            continue
        if t not in seen:
            seen.add(t)
            valid.append(t)
    return valid, invalid


def _read_aliases_from_vhost_file(domain_name: str, ws: str) -> List[str]:
    """Đọc danh sách alias domain hiện có từ file cấu hình vhost OLS/Nginx."""
    clean_dom = str(domain_name or "").strip().lower()
    if ws == "ols":
        conf_path = f"/usr/local/lsws/conf/vhosts/{clean_dom}/vhconf.conf"
        content = read_file_privileged(conf_path)
        if not content:
            return []
        m = re.search(r"^\s*vhAliases\s+([^\r\n]+)", content, flags=re.MULTILINE)
        if not m:
            return []
        valid, _ = _parse_and_normalize_aliases(m.group(1), clean_dom)
        return valid
    conf_path = f"/etc/nginx/conf.d/{clean_dom}.conf"
    content = read_file_privileged(conf_path)
    if not content:
        return []
    m = re.search(r"^\s*server_name\s+([^;]+);", content, flags=re.MULTILINE)
    if not m:
        return []
    valid, _ = _parse_and_normalize_aliases(m.group(1), clean_dom)
    return valid


def _write_file_privileged(target_path: str, content: str) -> None:
    """Ghi tệp cấu hình an toàn bằng tệp tạm (fallback sudo mv) và chuẩn hóa chmod 644."""
    import tempfile
    norm_content = content.replace("\r\n", "\n").replace("\r", "\n")
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, prefix="pp_vhost_", suffix=".tmp") as tf:
        tf.write(norm_content)
        tmp_path = tf.name
    try:
        shutil.move(tmp_path, target_path)
    except Exception:
        subprocess.run(["sudo", "mv", "-f", tmp_path, target_path], check=True)
    try:
        os.chmod(target_path, 0o644)
    except Exception:
        subprocess.run(["sudo", "chmod", "644", target_path], check=False)


def _sync_ols_listener_maps(domain_name: str, alias_list: List[str]) -> None:
    """Cập nhật dòng map của domain trong /usr/local/lsws/conf/httpd_config.conf để OLS route được alias."""
    httpd_conf = "/usr/local/lsws/conf/httpd_config.conf"
    content = read_file_privileged(httpd_conf)
    if not content:
        return
    all_hosts = [domain_name, f"www.{domain_name}"] + [a for a in alias_list if a not in (domain_name, f"www.{domain_name}")]
    map_target = ", ".join(all_hosts)
    pattern = re.compile(r"^([ \t]*map[ \t]+" + re.escape(domain_name) + r"[ \t]+)[^\r\n]*$", flags=re.MULTILINE)
    new_content = pattern.sub(rf"\g<1>{map_target}", content)
    if new_content != content:
        _write_file_privileged(httpd_conf, new_content)


def _sync_domain_aliases_to_webserver(domain_name: str, ws: str, alias_list: List[str]) -> Tuple[bool, str]:
    """Đồng bộ danh sách alias domain xuống OLS (vhconf.conf + httpd_config.conf) hoặc Nginx (server_name)."""
    if platform.system() != "Linux":
        return True, "non-linux"
    clean_dom = str(domain_name or "").strip().lower()
    if ws == "ols":
        conf_path = f"/usr/local/lsws/conf/vhosts/{clean_dom}/vhconf.conf"
        content = read_file_privileged(conf_path)
        if not content:
            return False, f"Không tìm thấy file cấu hình OpenLiteSpeed tại {conf_path}"
        vh_val = ", ".join([f"www.{clean_dom}"] + [a for a in alias_list if a != f"www.{clean_dom}"])
        if re.search(r"^[ \t]*vhAliases[ \t]+.*$", content, flags=re.MULTILINE):
            new_content = re.sub(r"^([ \t]*vhAliases[ \t]+).*$", rf"\g<1>{vh_val}", content, flags=re.MULTILINE)
        elif re.search(r"^[ \t]*vhDomain[ \t]+.*$", content, flags=re.MULTILINE):
            new_content = re.sub(r"^([ \t]*vhDomain[ \t]+.*)$", rf"\g<1>\nvhAliases                 {vh_val}", content, flags=re.MULTILINE)
        elif re.search(r"^[ \t]*docRoot[ \t]+.*$", content, flags=re.MULTILINE):
            new_content = re.sub(r"^([ \t]*docRoot[ \t]+.*)$", rf"\g<1>\nvhAliases                 {vh_val}", content, flags=re.MULTILINE)
        else:
            new_content = f"vhAliases                 {vh_val}\n" + content
        _write_file_privileged(conf_path, new_content)
        _sync_ols_listener_maps(clean_dom, alias_list)
        r = subprocess.run(["sudo", "/usr/local/lsws/bin/lswsctrl", "reload"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
        if r.returncode != 0:
            subprocess.run(["sudo", "systemctl", "reload", "lsws"], check=False)
        return True, "ok"

    conf_path = f"/etc/nginx/conf.d/{clean_dom}.conf"
    old_content = read_file_privileged(conf_path)
    if not old_content:
        return False, f"Không tìm thấy file cấu hình Nginx tại {conf_path}"
    sn_val = " ".join([clean_dom, f"www.{clean_dom}"] + [a for a in alias_list if a not in (clean_dom, f"www.{clean_dom}")])
    new_content = re.sub(r"^([ \t]*server_name[ \t]+)[^;]+;", rf"\g<1>{sn_val};", old_content, flags=re.MULTILINE)
    _write_file_privileged(conf_path, new_content)
    t_res = subprocess.run(["sudo", "nginx", "-t"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
    if t_res.returncode != 0:
        _write_file_privileged(conf_path, old_content)
        return False, f"Kiểm tra cú pháp Nginx thất bại: {(t_res.stderr or t_res.stdout).strip()}"
    r = subprocess.run(["sudo", "systemctl", "reload", "nginx"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
    if r.returncode != 0:
        subprocess.run(["sudo", "nginx", "-s", "reload"], check=False)
    return True, "ok"

async def _save_domain_json_col(domain_id: int, col: str, payload: dict):
    """Lưu toàn bộ cấu hình PHP/Runtime/VHost/Rewrite của domain vào SQLite DB làm nguồn chuẩn duy nhất."""
    if col not in ("php_ini_json", "runtime_config_json", "vhost_config_json", "rewrite_rules_json"):
        return
    try:
        db_w = await get_db_connection()
        await _ensure_domain_resource_columns(db_w)
        await db_w.execute(f"UPDATE domains SET {col} = ? WHERE id = ?", (json.dumps(payload, ensure_ascii=False), domain_id))
        await db_w.commit()
        await db_w.close()
    except Exception:
        pass


def _merge_domain_json_col(domain_row, col: str, target: dict):
    """Nạp cấu hình đã lưu từ DB (nếu có) vào dict cấu hình."""
    try:
        if col in domain_row.keys() and domain_row[col]:
            saved = json.loads(domain_row[col])
            if isinstance(saved, dict):
                for k, v in saved.items():
                    if k in target and v is not None:
                        target[k] = v
    except Exception:
        pass


def detect_installed_webservers() -> List[str]:
    """Phát hiện tất cả loại webserver đã cài đặt trên máy chủ (ols, nginx)."""
    installed: List[str] = []
    if os.path.exists("/usr/local/lsws/bin/lswsctrl") or os.path.exists("/usr/local/lsws/bin/openlitespeed"):
        installed.append("ols")
    if (
        os.path.exists("/usr/sbin/nginx")
        or os.path.exists("/usr/bin/nginx")
        or os.path.exists("/usr/local/openresty/nginx/sbin/nginx")
    ):
        installed.append("nginx")
    return installed


def _parse_json_dict(raw_val) -> dict:
    if isinstance(raw_val, dict):
        return dict(raw_val)
    if isinstance(raw_val, str) and raw_val.strip():
        try:
            parsed = json.loads(raw_val)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return {}


async def apply_domain_configs_from_db(
    domain_row,
    target_webservers: Optional[List[str]] = None,
    skip_reload: bool = True,
) -> Dict[str, Any]:
    """
    Tái tạo sạch toàn bộ file cấu hình (VHost, PHP directives/extensions/pool/LSAPI, Rewrite rules, SSL)
    cho website dựa trên dữ liệu đã lưu trong bảng `domains`.
    """
    d_dict = dict(domain_row) if domain_row else {}
    clean_domain = str(d_dict.get("domain_name") or "").strip()
    if not clean_domain:
        return {"ok": False, "synced_webservers": [], "errors": ["Thiếu domain_name"]}

    isolated_user = domain_to_linux_user(clean_domain)
    hosting_user = str(d_dict.get("username") or d_dict.get("owner_username") or "admin").strip()
    doc_root = str(d_dict.get("document_root") or f"/home/{isolated_user}/domains/{clean_domain}/public_html").strip()
    php_ver = str(d_dict.get("php_version") or "8.2").strip()
    php_num = php_ver.replace(".", "")

    php_ini_data = _parse_json_dict(d_dict.get("php_ini_json"))
    runtime_data = _parse_json_dict(d_dict.get("runtime_config_json"))
    vhost_data = _parse_json_dict(d_dict.get("vhost_config_json"))
    rewrite_data = _parse_json_dict(d_dict.get("rewrite_rules_json"))

    raw_exts = d_dict.get("php_extensions")
    exts_list: List[str] = []
    if isinstance(raw_exts, list):
        exts_list = [str(x).strip() for x in raw_exts if str(x).strip()]
    elif isinstance(raw_exts, str) and raw_exts.strip():
        try:
            parsed_e = json.loads(raw_exts)
            if isinstance(parsed_e, list):
                exts_list = [str(x).strip() for x in parsed_e if str(x).strip()]
        except Exception:
            exts_list = [x.strip() for x in raw_exts.split(",") if x.strip()]

    disable_funcs = str(d_dict.get("php_disable_functions") or php_ini_data.get("disable_functions") or "").strip()
    if disable_funcs and "disable_functions" not in php_ini_data:
        php_ini_data["disable_functions"] = disable_funcs

    if not target_webservers:
        ws_list = detect_installed_webservers()
        pref_ws = str(d_dict.get("webserver") or "").lower().strip()
        if pref_ws in ("ols", "nginx") and pref_ws not in ws_list:
            ws_list.insert(0, pref_ws)
        target_webservers = ws_list or [pref_ws or "ols"]

    script_vhost = f"{PRESSPANEL_BASE}/scripts/vhost_manager.sh"
    gatekeeper_vhost = f"{PRESSPANEL_BASE}/bin/vhost"
    synced: List[str] = []
    errors: List[str] = []

    if os.name == "nt":
        return {"ok": True, "synced_webservers": list(target_webservers), "errors": []}

    # 1. Ghi .user.ini chuẩn từ php_ini_json (dùng chung cho cả PHP-FPM và OLS)
    if php_ini_data and os.path.isdir(doc_root):
        user_ini_path = os.path.join(doc_root, ".user.ini")
        lines = ["; PressPanel Domain PHP Settings (Synced from Database)"]
        for k, v in php_ini_data.items():
            if k in ("custom_raw", "disable_functions"):
                continue
            if v is not None and str(v).strip() != "":
                lines.append(f"{k} = {v}")
        if php_ini_data.get("custom_raw"):
            lines.append(str(php_ini_data["custom_raw"]).strip())
        try:
            ini_txt = "\n".join(lines) + "\n"
            subprocess.run(["sudo", "tee", user_ini_path], input=ini_txt, text=True, stdout=subprocess.DEVNULL, check=False)
            subprocess.run(["sudo", "chown", f"{isolated_user}:{isolated_user}", user_ini_path], check=False)
            subprocess.run(["sudo", "chmod", "644", user_ini_path], check=False)
        except Exception as e:
            errors.append(f".user.ini: {e}")

    for ws in target_webservers:
        ws = ws.lower().strip()
        if ws not in ("ols", "nginx"):
            continue
        try:
            # 2. Tái tạo VHost gốc sạch từ template
            created_ok = False
            if os.path.isfile(script_vhost):
                env_flags = ["SKIP_RELOAD=1", "SKIP_FW=1"] if skip_reload else ["SKIP_FW=1"]
                p = subprocess.run(
                    ["sudo", "env", *env_flags, script_vhost, "add", isolated_user, clean_domain, ws, php_ver, hosting_user],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=45,
                )
                created_ok = (p.returncode == 0)
                if not created_ok:
                    errors.append(f"vhost_manager({ws}): {(p.stderr or p.stdout).strip()}")
            if not created_ok and os.path.isfile(gatekeeper_vhost):
                p = subprocess.run(
                    [gatekeeper_vhost, "add", isolated_user, clean_domain, ws, php_ver, hosting_user],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=45,
                )
                created_ok = (p.returncode == 0)

            # 3. Áp dụng VHost settings từ vhost_config_json (nếu có)
            if ws == "ols":
                conf_path = f"/usr/local/lsws/conf/vhosts/{clean_domain}/vhconf.conf"
            else:
                user_conf = f"/etc/nginx/conf.d/{isolated_user}/{clean_domain}.conf"
                conf_path = user_conf if os.path.exists(user_conf) else f"/etc/nginx/conf.d/{clean_domain}.conf"

            if vhost_data and os.path.exists(conf_path):
                cur_vh = read_file_privileged(conf_path)
                if cur_vh:
                    try:
                        vh_req = VhostSettingsRequest(**{
                            k: v for k, v in vhost_data.items()
                            if k in VhostSettingsRequest.__fields__
                        })
                        new_vh = apply_vhost_settings(cur_vh, ws, clean_domain, vh_req, php_ver=php_ver)
                        if ws == "ols":
                            new_vh = re.sub(r"^\s*env\s+PHP_INI_SCAN_DIR=.*\n?", "", new_vh, flags=re.MULTILINE)
                        subprocess.run(["sudo", "tee", conf_path], input=new_vh.replace("\r\n", "\n"), text=True, stdout=subprocess.DEVNULL, check=False)
                        subprocess.run(["sudo", "chmod", "644", conf_path], check=False)
                        if ws == "ols":
                            subprocess.run(["sudo", "chown", "lsadm:lsadm", conf_path], check=False)
                    except Exception as ve:
                        errors.append(f"vhost_config({ws}): {ve}")

            # 4. Áp dụng PHP Extensions, PHP-FPM Pool hoặc OLS LSAPI + phpIniOverride
            if ws == "nginx":
                if exts_list:
                    sync_user_php_scan_dir(isolated_user, php_ver, exts_list)
                    sync_fpm_pool_extensions(isolated_user, php_ver, exts_list)
                pool_path = f"/etc/php/{php_ver}/fpm/users/{isolated_user}.conf"
                if os.path.exists(pool_path):
                    p_txt = read_file_privileged(pool_path) or ""
                    if disable_funcs:
                        p_txt = re.sub(r"^php_admin_value\[disable_functions\]\s*=.*\n?", "", p_txt, flags=re.MULTILINE)
                        p_txt += f"\nphp_admin_value[disable_functions] = {disable_funcs}\n"
                    for d_key in ("memory_limit", "upload_max_filesize", "post_max_size", "max_execution_time", "max_input_time", "max_input_vars"):
                        if php_ini_data.get(d_key):
                            p_txt = re.sub(rf"^php_value\[{d_key}\]\s*=.*\n?", "", p_txt, flags=re.MULTILINE)
                            p_txt += f"php_value[{d_key}] = {php_ini_data[d_key]}\n"
                    if runtime_data:
                        for pm_key, ini_key in (
                            ("pm", "pm"),
                            ("pm_max_children", "pm.max_children"),
                            ("pm_start_servers", "pm.start_servers"),
                            ("pm_min_spare_servers", "pm.min_spare_servers"),
                            ("pm_max_spare_servers", "pm.max_spare_servers"),
                            ("pm_max_requests", "pm.max_requests"),
                        ):
                            if runtime_data.get(pm_key) is not None:
                                p_txt = re.sub(rf"^{re.escape(ini_key)}\s*=.*\n?", "", p_txt, flags=re.MULTILINE)
                                p_txt += f"{ini_key} = {runtime_data[pm_key]}\n"
                    subprocess.run(["sudo", "tee", pool_path], input=p_txt, text=True, stdout=subprocess.DEVNULL, check=False)
            elif ws == "ols":
                if os.path.exists(conf_path):
                    vh_c = read_file_privileged(conf_path) or ""
                    # Gỡ PHP_INI_SCAN_DIR trỏ sang PHP-FPM
                    vh_c = re.sub(r"^\s*env\s+PHP_INI_SCAN_DIR=.*\n?", "", vh_c, flags=re.MULTILINE)
                    # Cập nhật phpIniOverride từ DB
                    ini_overrides: List[str] = []
                    for d_key in ("memory_limit", "upload_max_filesize", "post_max_size", "max_execution_time", "max_input_time", "max_input_vars"):
                        if php_ini_data.get(d_key):
                            ini_overrides.append(f"  php_value {d_key} {php_ini_data[d_key]}")
                    if disable_funcs:
                        ini_overrides.append(f"  php_admin_value disable_functions {disable_funcs}")
                    if ini_overrides:
                        vh_c = re.sub(r"phpIniOverride\s*\{[\s\S]*?\}\s*", "", vh_c)
                        vh_c = vh_c.rstrip() + "\n\nphpIniOverride  {\n" + "\n".join(ini_overrides) + "\n}\n"
                    # Cập nhật LSAPI children từ runtime_data (nếu có)
                    if runtime_data and runtime_data.get("max_children") is not None:
                        try:
                            m_ch = int(runtime_data["max_children"])
                            vh_c = re.sub(r"(maxConns\s+)\d+", rf"\g<1>{m_ch}", vh_c)
                            vh_c = re.sub(r"((?:PHP_)?LSAPI_CHILDREN=)\d+", rf"\g<1>{m_ch}", vh_c)
                        except Exception:
                            pass
                    subprocess.run(["sudo", "tee", conf_path], input=vh_c, text=True, stdout=subprocess.DEVNULL, check=False)
                    subprocess.run(["sudo", "chown", "lsadm:lsadm", conf_path], check=False)
                    subprocess.run(["sudo", "chmod", "644", conf_path], check=False)

            # 5. Áp dụng Rewrite Rules từ rewrite_rules_json
            if ws == "ols" and rewrite_data.get("htaccess") is not None and os.path.isdir(doc_root):
                ht_path = os.path.join(doc_root, ".htaccess")
                subprocess.run(["sudo", "tee", ht_path], input=str(rewrite_data["htaccess"]), text=True, stdout=subprocess.DEVNULL, check=False)
                subprocess.run(["sudo", "chown", f"{isolated_user}:{isolated_user}", ht_path], check=False)
                subprocess.run(["sudo", "chmod", "644", ht_path], check=False)
            elif ws == "nginx" and rewrite_data:
                paths = _ensure_nginx_user_structure(clean_domain, isolated_user)
                if rewrite_data.get("nginx_rules") is not None:
                    subprocess.run(["sudo", "tee", paths["rules"]], input=str(rewrite_data["nginx_rules"]), text=True, stdout=subprocess.DEVNULL, check=False)
                for ck in ("custom1", "custom2", "custom3", "custom4"):
                    if rewrite_data.get(ck) is not None:
                        subprocess.run(["sudo", "tee", paths[ck]], input=str(rewrite_data[ck]), text=True, stdout=subprocess.DEVNULL, check=False)

            # 6. Tự động gắn lại SSL nếu ssl_enabled=1 và chứng chỉ đã có trên đĩa
            if int(d_dict.get("ssl_enabled") or 0) == 1:
                cert_full = f"/etc/letsencrypt/live/{clean_domain}/fullchain.pem"
                cert_key = f"/etc/letsencrypt/live/{clean_domain}/privkey.pem"
                if os.path.exists(cert_full) and os.path.exists(cert_key) and os.path.isfile(script_vhost):
                    subprocess.run(
                        ["sudo", "env", "SKIP_RELOAD=1", script_vhost, "ssl-enable", isolated_user, clean_domain, ws, cert_full, cert_key],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
                    )

            synced.append(ws)
        except Exception as e:
            errors.append(f"{ws}: {e}")

    return {"ok": len(synced) > 0, "synced_webservers": synced, "errors": errors}


@router.get("/")
async def list_domains(current_user: dict = Depends(get_current_user)):
    eff_role = normalize_role(current_user.get("role"))
    db = await get_db_connection()
    await _ensure_domain_resource_columns(db)
    # Tự động đảm bảo nếu phpMyAdmin đã cài đặt trên máy chủ nhưng chưa có trong DB domains thì auto đồng bộ
    # Tự động đảm bảo nếu phpMyAdmin đã cài đặt trên máy chủ nhưng chưa có trong DB domains thì auto đồng bộ
    if current_user["role"] == "admin":
        active_ws = detect_running_webserver()
        pma_doc = "/home/pma/public_html"
        legacy_doc = f"{PRESSPANEL_BASE}/apps/phpmyadmin"
        if os.path.exists(f"{pma_doc}/index.php") or os.path.exists(f"{legacy_doc}/index.php") or os.path.exists("/opt/presspanel/apps/phpmyadmin/index.php") or os.path.exists("/usr/local/lsws/conf/vhosts/phpmyadmin") or os.path.exists("/etc/nginx/conf.d/00_phpmyadmin.conf"):
            check_pma = await db.execute("SELECT id, webserver FROM domains WHERE domain_name IN ('phpmyadmin.sys', 'phpmyadmin') LIMIT 1")
            has_pma = await check_pma.fetchone()
            if not has_pma:
                target_doc = pma_doc if os.path.exists(pma_doc) else legacy_doc
                admin_cur = await db.execute("SELECT id FROM users WHERE role = 'admin' ORDER BY id ASC LIMIT 1")
                admin_row = await admin_cur.fetchone()
                admin_uid = admin_row["id"] if admin_row else 1
                await db.execute("""
                    INSERT INTO domains (user_id, domain_name, document_root, webserver, php_version, is_system, status)
                    VALUES (?, 'phpmyadmin.sys', ?, ?, '8.2', 1, 'active')
                """, (admin_uid, target_doc, active_ws))
                await db.commit()

        # Đồng bộ webserver của website hệ thống theo webserver đang chạy thực tế (tránh bị lệch OLS khi đang chạy Nginx)
        await db.execute("""
            UPDATE domains 
            SET webserver = ? 
            WHERE is_system = 1 AND (webserver != ? OR webserver IS NULL)
        """, (active_ws, active_ws))
        await db.commit()

    base_select = """
        SELECT d.*, 
               u.username as owner_username, 
               u.email as owner_email, 
               CASE 
                   WHEN d.cpu_pct IS NOT NULL OR d.mem_mb IS NOT NULL OR d.disk_mb IS NOT NULL OR d.max_databases IS NOT NULL THEN 'Tùy chỉnh riêng'
                   WHEN p_dom.id IS NOT NULL AND p_dom.plan_type = 'website' THEN p_dom.name
                   ELSE 'Mặc định (Theo Hosting User)'
               END as plan_name,
               p.name as user_plan_name,
               d.cpu_pct as custom_cpu_pct,
               d.mem_mb as custom_mem_mb,
               d.disk_mb as custom_disk_mb,
               d.io_weight as custom_io_weight,
               d.pids_max as custom_pids_max,
               d.io_mbps as custom_io_mbps,
               d.iops_limit as custom_iops_limit,
               d.inode_limit as custom_inode_limit,
               d.max_databases as custom_max_databases,
               COALESCE(d.cpu_pct, p_dom.cpu_pct, u.cpu_pct, p.cpu_pct, 100) as cpu_pct,
               COALESCE(d.mem_mb, p_dom.mem_mb, u.mem_mb, p.mem_mb, 1024) as mem_mb,
               COALESCE(d.disk_mb, p_dom.disk_mb, u.disk_mb, p.disk_mb, 5120) as disk_mb,
               u.role as owner_role,
               COALESCE(u.cpu_pct, p.cpu_pct, 100) as owner_cpu_pct,
               COALESCE(u.mem_mb, p.mem_mb, 1024) as owner_mem_mb,
               COALESCE(u.disk_mb, p.disk_mb, 5120) as owner_disk_mb,
               COALESCE(d.io_weight, p_dom.io_weight, p.io_weight, 100) as io_weight,
               COALESCE(d.pids_max, p_dom.pids_max, p.pids_max, 100) as pids_max,
               COALESCE(d.io_mbps, p_dom.io_mbps, u.io_mbps, p.io_mbps, 50) as io_mbps,
               COALESCE(d.iops_limit, p_dom.iops_limit, u.iops_limit, p.iops_limit, 2000) as iops_limit,
               COALESCE(d.inode_limit, p_dom.max_inodes, u.inode_limit, p.max_inodes, 250000) as inode_limit,
               COALESCE(d.max_databases, p_dom.max_databases, u.max_databases, p.max_databases, 10) as max_databases,
               COALESCE(d.rate_limit, p_dom.rate_limit, '0') as rate_limit,
               COALESCE(d.status, 'active') as status,
               COALESCE(d.is_system, 0) as is_system,
               (SELECT COUNT(*) FROM databases db_sub WHERE db_sub.domain_id = d.id OR db_sub.db_name LIKE '%' || REPLACE(REPLACE(d.domain_name, '.', '_'), '-', '_') || '%') as db_count
        FROM domains d
        JOIN users u ON d.user_id = u.id
        LEFT JOIN packages p ON u.package_id = p.id
        LEFT JOIN packages p_dom ON d.package_id = p_dom.id
        WHERE 1=1
    """
    if eff_role == "admin":
        cursor = await db.execute(base_select + " ORDER BY d.created_at DESC")
    elif eff_role == "reseller":
        cursor = await db.execute(base_select + " AND (u.id = ? OR u.parent_id = ? OR d.reseller_id = ?) ORDER BY d.created_at DESC", (current_user["id"], current_user["id"], current_user["id"]))
    elif current_user.get("web_domain_id") or eff_role == "application":
        # Web Application User: CHỈ ĐƯỢC XEM DUY NHẤT WEBSITE ĐƯỢC PHÂN QUYỀN
        target_dom_id = current_user.get("web_domain_id")
        if target_dom_id:
            cursor = await db.execute(base_select + " AND d.id = ? ORDER BY d.created_at DESC", (target_dom_id,))
        else:
            cursor = await db.execute(base_select + " AND d.app_user_id = ? ORDER BY d.created_at DESC", (current_user["id"],))
    else:
        cursor = await db.execute(base_select + " AND d.user_id = ? ORDER BY d.created_at DESC", (current_user["id"],))
    
    rows = await cursor.fetchall()

    # Attach Firecracker MicroVM metadata per domain_id (before closing db)
    vm_by_domain = {}
    try:
        vm_cur = await db.execute(
            "SELECT id, vm_uuid, domain_id, runtime_type, vcpu, mem_mb, disk_mb, ip_addr, tap_iface, app_port, status, last_error FROM microvms WHERE domain_id IS NOT NULL ORDER BY id DESC"
        )
        for vr in await vm_cur.fetchall():
            vd = dict(vr)
            did = vd.get("domain_id")
            if did and did not in vm_by_domain:
                vm_by_domain[did] = vd
    except Exception:
        pass

    await db.close()

    # Thu thập thống kê tiến trình thực tế từ Single Snapshot Hub (đồng bộ 100% với Topbar & Resource Monitor)
    user_proc_stats = {}  # { username: {"cpu": 0.0, "rss_bytes": 0, "cgroup_mem_bytes": 0} }

    if platform.system() == "Linux" and rows:
        try:
            from app.services.realtime_metrics import get_all_domains_realtime_usage
            domain_users = [domain_to_linux_user(r_item["domain_name"]) for r_item in rows]
            hub_stats = await get_all_domains_realtime_usage(domain_users)
            for iso_u, st in hub_stats.items():
                user_proc_stats[iso_u] = {
                    "cpu": float(st.get("cpu_pct", 0.0)),
                    "rss_bytes": int(st.get("rss_bytes", 0)),
                    "cgroup_mem_bytes": int(st.get("cgroup_mem_bytes", 0)),
                }
        except Exception:
            pass

    results = []
    for r in rows:
        d_dict = dict(r)
        d_dict["microvm"] = vm_by_domain.get(d_dict.get("id"))
        cpu_limit = int(d_dict.get("cpu_pct") or 100)
        mem_limit = int(d_dict.get("mem_mb") or 1024)
        disk_limit = int(d_dict.get("disk_mb") or 5120)
        if d_dict.get("owner_role") != "admin":
            if d_dict.get("owner_cpu_pct"):
                cpu_limit = min(cpu_limit, int(d_dict["owner_cpu_pct"]))
            if d_dict.get("owner_mem_mb"):
                mem_limit = min(mem_limit, int(d_dict["owner_mem_mb"]))
            if d_dict.get("owner_disk_mb"):
                disk_limit = min(disk_limit, int(d_dict["owner_disk_mb"]))
            d_dict["cpu_pct"] = cpu_limit
            d_dict["mem_mb"] = mem_limit
            d_dict["disk_mb"] = disk_limit
        d_status = d_dict.get("status", "active")
        d_name = d_dict.get("domain_name", "")
        isolated_u = domain_to_linux_user(d_name)
        reseller_id = d_dict.get("reseller_id") or (d_dict.get("user_id") if normalize_role(d_dict.get("owner_role")) == "reseller" else 1)

        # Đo dung lượng Disk thực tế
        doc_root = d_dict.get("document_root")
        home_dir = f"/home/{isolated_u}"
        target_disk_path = home_dir if os.path.isdir(home_dir) else doc_root
        real_disk_mb = 0.0
        if target_disk_path:
            real_disk_mb = await get_path_disk_usage_mb(target_disk_path)

        raw_al = str(d_dict.get("aliases") or "").strip()
        al_list = [a.strip() for a in raw_al.split(",") if a.strip()]
        d_dict["aliases"] = ", ".join(al_list)
        d_dict["alias_list"] = al_list

        if d_status == "suspended":
            d_dict["cpu_usage_pct"] = 0.0
            d_dict["mem_usage_mb"] = 0
            d_dict["disk_usage_mb"] = real_disk_mb
            results.append(d_dict)
            continue

        # 1. CPU thực tế từ bảng tiến trình Linux
        proc_stat = user_proc_stats.get(isolated_u, {"cpu": 0.0, "rss_bytes": 0})
        real_cpu = round(proc_stat["cpu"], 1)

        # 2. RAM thực tế từ Cgroups v2 kết hợp Process RSS (hỗ trợ cả phân cấp lồng nhau 4 tầng)
        cg_mem_bytes = 0
        rel_slice = build_cgroup_rel_path(d_dict.get("slice_name") or "")
        cgroup_paths = [
            f"/sys/fs/cgroup/presspanel/{rel_slice}/memory.current",
            f"/sys/fs/cgroup/presspanel.slice/{rel_slice}/memory.current",
            f"/sys/fs/cgroup/wpc/reseller_{reseller_id}/user_{isolated_u}/memory.current",
            f"/sys/fs/cgroup/wpc/reseller_1/user_{isolated_u}/memory.current",
            f"/sys/fs/cgroup/wpc/user_{isolated_u}/memory.current",
        ]
        for mp in cgroup_paths:
            if os.path.exists(mp):
                try:
                    with open(mp, "r") as f:
                        v = int(f.read().strip())
                        if v > cg_mem_bytes:
                            cg_mem_bytes = v
                except Exception:
                    pass

        real_mem_bytes = max(cg_mem_bytes, proc_stat["rss_bytes"])
        real_mem_mb = round(real_mem_bytes / (1024 * 1024), 1)

        d_dict["cpu_usage_pct"] = real_cpu
        d_dict["mem_usage_mb"] = real_mem_mb
        d_dict["disk_usage_mb"] = real_disk_mb

        results.append(d_dict)

    return results

@router.post("/")
async def create_domain(req: DomainCreate, current_user: dict = Depends(get_current_user)):
    if current_user.get("web_domain_id") or current_user.get("role") == "application":
        raise HTTPException(status_code=403, detail="Tài khoản Web Application không có quyền tạo thêm Website mới.")

    clean_domain = re.sub(r"^(https?://)?(www\.)?", "", req.domain_name.strip().lower()).rstrip("/")
    # Kiểm tra cấu trúc FQDN hợp lệ: không chứa ký tự lạ, không có .. hay khoảng trắng
    if not clean_domain or not re.match(r"^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}$", clean_domain):
        raise HTTPException(status_code=400, detail="Tên miền không hợp lệ (ví dụ hợp lệ: example.com, mysite.vn)")

    # Validate php_version and webserver
    if req.php_version not in ALLOWED_PHP_VERSIONS:
        raise HTTPException(status_code=400, detail=f"Phiên bản PHP không hợp lệ. Cho phép: {', '.join(sorted(ALLOWED_PHP_VERSIONS))}")
    if req.webserver and req.webserver not in ALLOWED_WEBSERVERS:
        raise HTTPException(status_code=400, detail="Máy chủ Web không hợp lệ (chỉ hỗ trợ ols hoặc nginx)")

    # MỖI WEBSITE LÀ MỘT LINUX USER ĐỘC LẬP
    # Tên user Linux là domain viết liền không dấu chấm (vd: example.com -> examplecom)
    isolated_user = domain_to_linux_user(clean_domain)
    doc_root = f"/home/{isolated_user}/domains/{clean_domain}/public_html"

    db = await get_db_connection()
    try:
        # Kiểm tra giới hạn max_domains cho Hosting User / Reseller
        if current_user["role"] != "admin":
            lim_cur = await db.execute("""
                SELECT COALESCE(u.max_domains, p.max_domains, 10) as max_dom
                FROM users u LEFT JOIN packages p ON u.package_id = p.id
                WHERE u.id = ?
            """, (current_user["id"],))
            lim_row = await lim_cur.fetchone()
            max_dom = int(lim_row["max_dom"] if lim_row and lim_row["max_dom"] is not None else 10)
            cnt_cur = await db.execute("SELECT COUNT(*) FROM domains WHERE user_id = ?", (current_user["id"],))
            cur_cnt = (await cnt_cur.fetchone())[0]
            if cur_cnt >= max_dom:
                raise HTTPException(status_code=403, detail=f"Tài khoản đã đạt giới hạn tối đa {max_dom} Website ({cur_cnt}/{max_dom}). Vui lòng nâng cấp gói hoặc điều chỉnh hạn mức!")

        # TỰ ĐỘNG CHỌN WEBSERVER TẦNG SERVER:
        active_ws = req.webserver or "ols"
        ws_cur = await db.execute("SELECT webserver FROM domains ORDER BY id DESC LIMIT 1")
        last_ws = await ws_cur.fetchone()
        if last_ws and last_ws["webserver"]:
            active_ws = last_ws["webserver"]
        elif os.path.exists("/usr/sbin/nginx") and not os.path.exists("/usr/local/lsws/bin/lswsctrl"):
            active_ws = "nginx"
        else:
            active_ws = "ols"

        # Lấy thông tin Hosting User sở hữu website này
        hosting_username = current_user.get("username", isolated_user)

        # Gọi C gatekeeper: vhost add <user> <domain> <ols|nginx> <php_ver> [hosting_user]
        res = await run_gatekeeper("vhost", "add", isolated_user, clean_domain, active_ws, req.php_version, hosting_username)
        if res.get("status") == "error":
            raise HTTPException(status_code=400, detail=res.get("message", "Không thể tạo VirtualHost"))

        # Áp dụng giới hạn Cgroups v2 cho Linux User của website này
        u_cpu = current_user.get("cpu_pct", 100) or 100
        u_mem = current_user.get("mem_mb", 1024) or 1024
        pkg_id = req.package_id
        pkg_allow_ssh = 1
        pkg_rate_limit = "0"

        if req.package_id:
            p_cur = await db.execute("SELECT cpu_pct, mem_mb, disk_mb, allow_ssh, rate_limit, plan_type FROM packages WHERE id = ?", (req.package_id,))
            wpkg = await p_cur.fetchone()
            if wpkg:
                if wpkg.get("plan_type") != "website":
                    raise HTTPException(status_code=400, detail="Không thể gán gói Hosting User cho Website! Vui lòng chọn một Website Plan.")
                u_cpu = min(u_cpu, wpkg["cpu_pct"])
                u_mem = min(u_mem, wpkg["mem_mb"])
                pkg_allow_ssh = wpkg["allow_ssh"]
                pkg_rate_limit = wpkg.get("rate_limit", "0") or "0"

        # Áp dụng khóa trần Cgroups v2 cho Hosting User và gom website con vào chung Cgroup
        reseller_id = str(current_user.get("parent_id", 1) or 1)
        hosting_cpu = current_user.get("cpu_pct", 100) or 100
        hosting_mem = current_user.get("mem_mb", 1024) or 1024

        # Thiết lập Cgroup trần duy nhất cho Hosting User
        await run_gatekeeper("cgroup", "set-user", reseller_id, hosting_username, str(hosting_cpu), str(hosting_mem), "100", "100")
        # Gom ngay lập tức tiến trình của website con vào Cgroup của Hosting User cha
        if hosting_username != isolated_user:
            await run_gatekeeper("cgroup", "attach-child", hosting_username, isolated_user)
            await run_gatekeeper("cgroup", "sync", hosting_username)

        await db.execute("""
            INSERT INTO domains (user_id, reseller_id, linux_user, domain_name, document_root, webserver, php_version, package_id, allow_ssh, rate_limit)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (current_user["id"], int(reseller_id) if str(reseller_id).isdigit() else None, isolated_user, clean_domain, doc_root, active_ws, req.php_version, pkg_id, pkg_allow_ssh, pkg_rate_limit))
        dom_cur = await db.execute("SELECT id FROM domains WHERE domain_name = ? LIMIT 1", (clean_domain,))
        dom_row = await dom_cur.fetchone()
        if dom_row:
            await _ensure_application_user_for_domain(
                db,
                domain_id=dom_row["id"],
                domain_name=clean_domain,
                isolated_user=isolated_user,
                owner_user_id=current_user["id"],
                owner_role=current_user.get("role", "user"),
                parent_id=current_user.get("parent_id"),
                reseller_id=int(reseller_id) if str(reseller_id).isdigit() else None,
                slice_name=f"app_{isolated_user}",
                cpu_pct=int(u_cpu or 100),
                mem_mb=int(u_mem or 1024),
                disk_mb=int(current_user.get("disk_mb") or 5120),
                allow_ssh=pkg_allow_ssh,
            )
        await db.commit()

        # Cập nhật Rate Limit vào Nginx VirtualHost nếu chạy Nginx
        if active_ws == "nginx":
            if sync_nginx_vhost_rate_limit(clean_domain, pkg_rate_limit):
                reload_nginx_service()

        # Tự động khởi tạo WordPress nếu được yêu cầu
        if req.install_wp:
            await run_gatekeeper("wp", "install", isolated_user, clean_domain)

        # Tự động khởi tạo Firecracker MicroVM gắn với Web Application nếu được chọn
        if (req.isolation_mode or "standard").strip().lower() == "firecracker" and dom_row:
            try:
                import secrets as _secrets
                from app.services.hypervisor_service import resolve_effective_isolation_mode
                from app.services.firecracker_manager import (
                    FC_RUN_DIR, allocate_vm_network, provision_and_start_vm, sanitize_vm_uuid
                )
                iso = resolve_effective_isolation_mode("firecracker")
                vm_uuid = sanitize_vm_uuid(f"ppvm-{_secrets.token_hex(4)}")
                nx_cur = await db.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM microvms")
                next_vm_id = int((await nx_cur.fetchone())[0])
                net = allocate_vm_network(next_vm_id)
                sock_p = f"{FC_RUN_DIR}/{vm_uuid}.sock"
                rt_type = req.app_type if req.app_type in ("php", "nodejs", "python", "go", "sandbox") else "php"
                init_st = "fallback" if iso["fallback"] else "stopped"
                await db.execute(
                    """
                    INSERT INTO microvms (
                        vm_uuid, owner_user_id, reseller_id, domain_id, vm_scope, runtime_type,
                        vcpu, mem_mb, disk_mb, ip_addr, mac_addr, tap_iface, socket_path, app_port, status, last_error
                    ) VALUES (?, ?, ?, ?, 'app', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        vm_uuid, current_user["id"], int(reseller_id) if str(reseller_id).isdigit() else None,
                        dom_row["id"], rt_type, max(1, int(req.vm_vcpu or 1)), max(128, int(req.vm_mem_mb or 256)),
                        max(512, int(req.vm_disk_mb or 2048)), net["ip_addr"], net["mac"], net["tap_iface"],
                        sock_p, int(req.vm_app_port or 8080), init_st, iso["reason"]
                    ),
                )
                await db.execute("UPDATE domains SET isolation_mode = ? WHERE id = ?", (iso["effective"], dom_row["id"]))
                await db.commit()
                if not iso["fallback"]:
                    vm_cur = await db.execute(
                        "SELECT m.*, d.domain_name, d.document_root FROM microvms m LEFT JOIN domains d ON d.id = m.domain_id WHERE m.vm_uuid = ?",
                        (vm_uuid,),
                    )
                    vm_obj = dict(await vm_cur.fetchone())
                    boot_r = await provision_and_start_vm(vm_obj)
                    st = "running" if boot_r.get("status") == "ok" else "error"
                    await db.execute(
                        "UPDATE microvms SET status = ?, last_error = ? WHERE id = ?",
                        (st, "" if st == "running" else str(boot_r.get("message", "")), vm_obj["id"]),
                    )
                    await db.commit()
            except Exception as fc_exc:
                logger.warning("Auto-create Firecracker MicroVM failed for %s: %s", clean_domain, fc_exc)

        return {
            "status": "ok",
            "message": f"Đã khởi tạo website {clean_domain} thành công với Linux user độc lập '{isolated_user}'!",
            "isolated_user": isolated_user,
            "domain": clean_domain
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Lỗi khởi tạo website: {str(e)}")
    finally:
        await db.close()

@router.put("/{domain_id}/plan")
async def change_domain_plan(domain_id: int, req: DomainChangePlanRequest, current_user: dict = Depends(get_current_user)):
    """
    Đổi Package/Plan cho Website riêng lẻ:
    - Cập nhật package_id trong bảng domains.
    - Tự động áp dụng giới hạn Cgroups v2 (CPUQuota, MemoryMax) và Disk Quota cho isolated Linux user của domain.
    """
    db = await get_db_connection()
    cur = await db.execute("""
        SELECT d.id, d.domain_name, d.user_id, d.package_id, d.webserver, u.username as owner_username, u.parent_id, u.role as owner_role,
               u.cpu_pct as parent_cpu, u.mem_mb as parent_mem, u.disk_mb as parent_disk
        FROM domains d
        JOIN users u ON d.user_id = u.id
        WHERE d.id = ?
    """, (domain_id,))
    dom = await cur.fetchone()
    if not dom:
        await db.close()
        raise HTTPException(status_code=404, detail="Không tìm thấy website")
    dom = dict(dom)

    # Web Application User không có quyền đổi gói dịch vụ
    if normalize_role(current_user.get("role")) == "application" or current_user.get("web_domain_id"):
        await db.close()
        raise HTTPException(status_code=403, detail="Web Application User chỉ có quyền quản trị website, không được phép thay đổi gói dịch vụ!")

    # Kiểm tra quyền: Admin, Reseller (cha), hoặc chính chủ sở hữu (Hosting User)
    if current_user["role"] == "reseller" and dom["user_id"] != current_user["id"] and dom["parent_id"] != current_user["id"]:
        await db.close()
        raise HTTPException(status_code=403, detail="Bạn không có quyền quản lý website này")
    elif current_user["role"] == "user" and dom["user_id"] != current_user["id"]:
        await db.close()
        raise HTTPException(status_code=403, detail="Bạn không có quyền quản lý website này")

    isolated_user = domain_to_linux_user(dom["domain_name"])
    reseller_id = str(dom["parent_id"] or 1)
    hosting_username = dom.get("owner_username", isolated_user)

    if req.package_id is None:
        # Website dùng hạn mức dùng chung của Hosting User (mặc định)
        u_cpu = dom.get("parent_cpu", 100) or 100
        u_mem = dom.get("parent_mem", 1024) or 1024
        u_disk = dom.get("parent_disk", 5120) or 5120
        u_rate_limit = "0"
        pkg_name = "Mặc định (Theo Hosting User)"

        await db.execute("UPDATE domains SET package_id = NULL, rate_limit = ? WHERE id = ?", (u_rate_limit, domain_id))
        await db.commit()
        await db.close()

        if dom.get("webserver") == "nginx" or os.path.exists(f"/etc/nginx/conf.d/{dom['domain_name']}.conf"):
            if sync_nginx_vhost_rate_limit(dom["domain_name"], u_rate_limit):
                reload_nginx_service()

        try:
            if hosting_username != isolated_user:
                await run_gatekeeper("cgroup", "attach-child", hosting_username, isolated_user)
                await run_gatekeeper("cgroup", "sync", hosting_username)
            else:
                await run_gatekeeper("cgroup", "set-user", reseller_id, isolated_user, str(u_cpu), str(u_mem), "100", "100")
        except Exception as e:
            print(f"Warning: Failed to update cgroup for {isolated_user}: {e}")

        try:
            await run_gatekeeper("user", "set-quota", isolated_user, str(u_disk))
        except Exception as e:
            print(f"Warning: Failed to update quota for {isolated_user}: {e}")

        return {
            "status": "ok",
            "message": f"Đã chuyển website '{dom['domain_name']}' về hạn mức mặc định của Hosting User thành công!",
            "plan_name": pkg_name
        }
    else:
        pkg_cur = await db.execute("SELECT id, name, plan_type, cpu_pct, mem_mb, disk_mb, allow_ssh, rate_limit FROM packages WHERE id = ?", (req.package_id,))
        pkg = await pkg_cur.fetchone()
        if not pkg:
            await db.close()
            raise HTTPException(status_code=404, detail="Không tìm thấy Website Plan đã chọn")
        pkg = dict(pkg)

        if pkg.get("plan_type") != "website":
            await db.close()
            raise HTTPException(status_code=400, detail=f"Gói '{pkg['name']}' là User Package dành cho tài khoản Hosting, không thể gán cho Website con. Vui lòng chọn một Website Plan hợp lệ.")

        u_cpu = pkg["cpu_pct"]
        u_mem = pkg["mem_mb"]
        u_rate_limit = pkg.get("rate_limit", "0") or "0"
        if dom["owner_role"] == "user" and dom["parent_cpu"]:
            u_cpu = min(u_cpu, dom["parent_cpu"])
            u_mem = min(u_mem, dom["parent_mem"])

        await db.execute("UPDATE domains SET package_id = ?, allow_ssh = ?, rate_limit = ? WHERE id = ?", (pkg["id"], pkg["allow_ssh"], u_rate_limit, domain_id))
        await db.commit()
        await db.close()

        # Cập nhật Rate Limit tức thì vào Nginx VirtualHost của website này
        if dom.get("webserver") == "nginx" or os.path.exists(f"/etc/nginx/conf.d/{dom['domain_name']}.conf"):
            if sync_nginx_vhost_rate_limit(dom["domain_name"], u_rate_limit):
                reload_nginx_service()

        try:
            if hosting_username != isolated_user:
                await run_gatekeeper("cgroup", "attach-child", hosting_username, isolated_user)
                await run_gatekeeper("cgroup", "sync", hosting_username)
            else:
                await run_gatekeeper("cgroup", "set-user", reseller_id, isolated_user, str(u_cpu), str(u_mem), "100", "100")
        except Exception as e:
            print(f"Warning: Failed to update cgroup for {isolated_user}: {e}")

        try:
            await run_gatekeeper("user", "set-quota", isolated_user, str(pkg["disk_mb"]))
        except Exception as e:
            print(f"Warning: Failed to update quota for {isolated_user}: {e}")

        return {
            "status": "ok",
            "message": f"Đã đổi gói dịch vụ cho website '{dom['domain_name']}' sang '{pkg['name']}' thành công!",
            "plan_name": pkg["name"]
        }

@router.put("/{domain_id}")
async def update_domain(domain_id: int, req: DomainUpdateRequest, current_user: dict = Depends(get_current_user)):
    """
    Modify Web Application:
    - Đổi phiên bản PHP (chạy vhost change-php)
    - Đổi Website Plan hoặc chỉnh tài nguyên riêng (CPU, RAM, Disk, I/O, PIDs, Rate Limit)
    - Bật / tắt quyền SSH
    """
    db = await get_db_connection()
    await _ensure_domain_resource_columns(db)
    cur = await db.execute("""
        SELECT d.id, d.domain_name, d.user_id, d.php_version, d.package_id, d.allow_ssh, d.webserver, d.rate_limit, d.status,
               d.cpu_pct as d_cpu, d.mem_mb as d_mem, d.disk_mb as d_disk, d.io_weight as d_io, d.pids_max as d_pids,
               d.io_mbps as d_io_mbps, d.iops_limit as d_iops_limit, d.inode_limit as d_inode_limit, d.max_databases as d_max_db,
               u.username as owner_username, u.parent_id, u.role as owner_role,
               u.cpu_pct as parent_cpu, u.mem_mb as parent_mem, u.disk_mb as parent_disk
        FROM domains d
        JOIN users u ON d.user_id = u.id
        WHERE d.id = ?
    """, (domain_id,))
    dom = await cur.fetchone()
    if not dom:
        await db.close()
        raise HTTPException(status_code=404, detail="Không tìm thấy website")
    dom = dict(dom)

    if current_user["role"] == "reseller" and dom["user_id"] != current_user["id"] and dom["parent_id"] != current_user["id"]:
        await db.close()
        raise HTTPException(status_code=403, detail="Bạn không có quyền quản lý website này")
    elif current_user["role"] not in ("admin", "reseller"):
        if dom["user_id"] != current_user["id"] and current_user.get("web_domain_id") != domain_id:
            await db.close()
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản lý website này")
        if any(v is not None for v in (req.cpu_pct, req.mem_mb, req.disk_mb, req.io_weight, req.pids_max, req.io_mbps, req.iops_limit, req.inode_limit, req.package_id)) or req.reset_custom_limits:
            await db.close()
            raise HTTPException(status_code=403, detail="Chỉ Admin hoặc Reseller mới có quyền điều chỉnh tài nguyên Web Application.")

    isolated_user = domain_to_linux_user(dom["domain_name"])
    reseller_id = str(dom["parent_id"] or 1)

    new_php = dom["php_version"]
    if req.php_version and req.php_version != dom["php_version"]:
        if req.php_version not in ALLOWED_PHP_VERSIONS:
            await db.close()
            raise HTTPException(status_code=400, detail="Phiên bản PHP không hợp lệ")
        new_php = req.php_version
        try:
            await run_gatekeeper("vhost", "change-php", isolated_user, dom["domain_name"], dom["webserver"] or "ols", new_php)
        except Exception as e:
            await db.close()
            raise HTTPException(status_code=500, detail=f"Lỗi khi chuyển đổi PHP: {str(e)}")

    new_pkg_id = dom["package_id"]
    new_ssh = dom["allow_ssh"]
    if req.allow_ssh is not None:
        new_ssh = 1 if req.allow_ssh else 0
        try:
            await run_gatekeeper("vhost", "toggle-ssh", isolated_user, "enable" if new_ssh else "disable")
        except Exception:
            pass
    elif dom.get("status") == "suspended" or (req.status == "suspended" and current_user["role"] in ("admin", "reseller")):
        new_ssh = 0
        try:
            await run_gatekeeper("vhost", "toggle-ssh", isolated_user, "disable")
        except Exception:
            pass

    new_rate_limit = dom.get("rate_limit", "0") or "0"
    new_status = dom.get("status", "active") or "active"
    if req.status in ("active", "suspended") and current_user["role"] in ("admin", "reseller"):
        new_status = req.status
    new_d_cpu = dom.get("d_cpu")
    new_d_mem = dom.get("d_mem")
    new_d_disk = dom.get("d_disk")
    new_d_io = dom.get("d_io")
    new_d_pids = dom.get("d_pids")
    new_d_io_mbps = dom.get("d_io_mbps")
    new_d_iops = dom.get("d_iops_limit")
    new_d_inode = dom.get("d_inode_limit")
    new_d_max_db = dom.get("d_max_db")
    apply_res_sync = False

    if req.reset_custom_limits:
        new_d_cpu = None
        new_d_mem = None
        new_d_disk = None
        new_d_io = None
        new_d_pids = None
        new_d_io_mbps = None
        new_d_iops = None
        new_d_inode = None
        new_d_max_db = None
        apply_res_sync = True

    if req.package_id != dom["package_id"] and req.package_id is not None:
        pkg_cur = await db.execute("SELECT id, name, plan_type, cpu_pct, mem_mb, disk_mb, allow_ssh, rate_limit FROM packages WHERE id = ?", (req.package_id,))
        pkg = await pkg_cur.fetchone()
        if pkg:
            if pkg.get("plan_type") != "website":
                await db.close()
                raise HTTPException(status_code=400, detail=f"Gói '{pkg['name']}' là User Package dành cho tài khoản Hosting, không thể gán cho Website con. Vui lòng chọn một Website Plan hợp lệ.")
            new_pkg_id = pkg["id"]
            if req.rate_limit is None:
                new_rate_limit = pkg.get("rate_limit", "0") or "0"
            apply_res_sync = True
    elif req.package_id is None and dom["package_id"] is not None and req.reset_custom_limits:
        new_pkg_id = None
        apply_res_sync = True

    if req.cpu_pct is not None:
        new_d_cpu = min(req.cpu_pct, int(dom["parent_cpu"])) if (dom.get("owner_role") != "admin" and dom.get("parent_cpu")) else req.cpu_pct
        apply_res_sync = True
    if req.mem_mb is not None:
        new_d_mem = min(req.mem_mb, int(dom["parent_mem"])) if (dom.get("owner_role") != "admin" and dom.get("parent_mem")) else req.mem_mb
        apply_res_sync = True
    if req.disk_mb is not None:
        new_d_disk = min(req.disk_mb, int(dom["parent_disk"])) if (dom.get("owner_role") != "admin" and dom.get("parent_disk")) else req.disk_mb
        apply_res_sync = True
    if req.io_weight is not None:
        new_d_io = req.io_weight
        apply_res_sync = True
    if req.pids_max is not None:
        new_d_pids = req.pids_max
        apply_res_sync = True
    if req.io_mbps is not None:
        new_d_io_mbps = req.io_mbps
        apply_res_sync = True
    if req.iops_limit is not None:
        new_d_iops = req.iops_limit
        apply_res_sync = True
    if req.inode_limit is not None:
        new_d_inode = req.inode_limit
        apply_res_sync = True
    if req.max_databases is not None:
        new_d_max_db = req.max_databases

    if req.rate_limit is not None:
        new_rate_limit = req.rate_limit.strip() or "0"

    # Tự động đồng bộ Rate Limit vào Nginx VirtualHost nếu có thay đổi
    if dom.get("webserver") == "nginx" or os.path.exists(f"/etc/nginx/conf.d/{dom['domain_name']}.conf"):
        if sync_nginx_vhost_rate_limit(dom["domain_name"], new_rate_limit):
            reload_nginx_service()

    await db.execute("""
        UPDATE domains 
        SET php_version = ?, package_id = ?, allow_ssh = ?, rate_limit = ?, status = ?,
            cpu_pct = ?, mem_mb = ?, disk_mb = ?, io_weight = ?, pids_max = ?,
            io_mbps = ?, iops_limit = ?, inode_limit = ?, max_databases = ?, linux_user = ?
        WHERE id = ?
    """, (new_php, new_pkg_id, new_ssh, new_rate_limit, new_status, new_d_cpu, new_d_mem, new_d_disk, new_d_io, new_d_pids, new_d_io_mbps, new_d_iops, new_d_inode, new_d_max_db, isolated_user, domain_id))
    await _ensure_application_user_for_domain(
        db,
        domain_id=domain_id,
        domain_name=dom["domain_name"],
        isolated_user=isolated_user,
        owner_user_id=dom["user_id"],
        owner_role=dom.get("owner_role", "user"),
        parent_id=dom.get("parent_id"),
        reseller_id=int(reseller_id) if str(reseller_id).isdigit() else None,
        slice_name=f"app_{isolated_user}",
        cpu_pct=int(new_d_cpu or dom.get("parent_cpu") or 100),
        mem_mb=int(new_d_mem or dom.get("parent_mem") or 1024),
        disk_mb=int(new_d_disk or dom.get("parent_disk") or 5120),
        allow_ssh=new_ssh if new_status == "active" else 0,
    )
    await db.commit()

    # Áp dụng giới hạn Cgroup v2 & Disk Quota xuống hệ điều hành nếu có thay đổi tài nguyên
    if apply_res_sync:
        eff_cpu = new_d_cpu
        eff_mem = new_d_mem
        eff_disk = new_d_disk
        eff_io = new_d_io or 100
        eff_pids = new_d_pids or 100
        if new_pkg_id and (eff_cpu is None or eff_mem is None or eff_disk is None):
            p_cur = await db.execute("SELECT cpu_pct, mem_mb, disk_mb FROM packages WHERE id = ?", (new_pkg_id,))
            p_row = await p_cur.fetchone()
            if p_row:
                if eff_cpu is None: eff_cpu = p_row["cpu_pct"]
                if eff_mem is None: eff_mem = p_row["mem_mb"]
                if eff_disk is None: eff_disk = p_row["disk_mb"]
        if eff_cpu is None: eff_cpu = dom.get("parent_cpu") or 100
        if eff_mem is None: eff_mem = dom.get("parent_mem") or 1024
        if eff_disk is None: eff_disk = dom.get("parent_disk") or 5120
        try:
            hosting_username = dom.get("owner_username", isolated_user)
            await run_gatekeeper("cgroup", "set-user", reseller_id, isolated_user, str(eff_cpu), str(eff_mem), str(eff_io), str(eff_pids))
            if hosting_username != isolated_user and dom["owner_role"] == "user":
                await run_gatekeeper("cgroup", "attach-child", hosting_username, isolated_user)
                await run_gatekeeper("cgroup", "sync", hosting_username)
            await run_gatekeeper("user", "set-quota", isolated_user, str(eff_disk))
        except Exception:
            pass

    await db.close()

    return {
        "status": "ok",
        "message": f"Đã cập nhật cấu hình Web Application '{dom['domain_name']}' thành công!",
        "php_version": new_php,
        "package_id": new_pkg_id,
        "allow_ssh": new_ssh,
        "rate_limit": new_rate_limit,
        "cpu_pct": new_d_cpu,
        "mem_mb": new_d_mem,
        "disk_mb": new_d_disk
    }

@router.post("/batch-delete")
async def batch_delete_domains(req: DomainBatchDeleteRequest, current_user: dict = Depends(get_current_user)):
    if not req.domain_ids:
        raise HTTPException(status_code=400, detail="Vui lòng chọn ít nhất một website để xóa")
    
    db = await get_db_connection()
    placeholders = ",".join(["?"] * len(req.domain_ids))
    if current_user["role"] == "admin":
        cursor = await db.execute(f"""
            SELECT d.id, d.domain_name, d.linux_user, d.webserver, d.user_id, u.username
            FROM domains d
            JOIN users u ON d.user_id = u.id
            WHERE d.id IN ({placeholders})
        """, req.domain_ids)
    else:
        cursor = await db.execute(f"""
            SELECT d.id, d.domain_name, d.linux_user, d.webserver, d.user_id, u.username
            FROM domains d
            JOIN users u ON d.user_id = u.id
            WHERE d.id IN ({placeholders}) AND (d.user_id = ? OR u.parent_id = ?)
        """, req.domain_ids + [current_user["id"], current_user["id"]])
    domains_to_del = await cursor.fetchall()

    for d in domains_to_del:
        clean_d = d["domain_name"]
        isolated_u = (d["linux_user"] if "linux_user" in d.keys() and d["linux_user"] else None) or domain_to_linux_user(clean_d)
        await run_gatekeeper("vhost", "remove", isolated_u, clean_d, d["webserver"])
        await db.execute("DELETE FROM users WHERE web_domain_id = ? OR ((username = ? OR linux_user = ?) AND role = 'application')", (d["id"], isolated_u, isolated_u))
        await db.execute("DELETE FROM wp_instances WHERE domain_id = ?", (d["id"],))
        await db.execute("DELETE FROM ssl_certificates WHERE domain_id = ?", (d["id"],))
        await db.execute("DELETE FROM domains WHERE id = ?", (d["id"],))

    await db.commit()
    await db.close()
    return {"status": "ok", "message": f"Đã xóa thành công {len(domains_to_del)} website và dọn dẹp môi trường Linux."}

@router.delete("/{domain_id}")
async def delete_domain(domain_id: int, current_user: dict = Depends(get_current_user)):
    """
    Xóa Website / VirtualHost:
    1. Kiểm tra quyền sở hữu (Admin xóa được tất cả, Reseller/Customer chỉ xóa domain thuộc quyền mình).
    2. Gọi C gatekeeper: vhost remove <user> <domain> <webserver> để dọn dẹp OpenLiteSpeed/Nginx config và doc_root.
    3. Xóa bản ghi trong database domains (kèm CASCADE sang wp_instances, v.v.).
    """
    db = await get_db_connection()
    cursor = await db.execute("""
        SELECT d.id, d.domain_name, d.linux_user, d.webserver, d.user_id, u.username 
        FROM domains d 
        JOIN users u ON d.user_id = u.id 
        WHERE d.id = ?
    """, (domain_id,))
    domain = await cursor.fetchone()

    if not domain:
        await db.close()
        raise HTTPException(status_code=404, detail="Không tìm thấy tên miền này")

    # Kiểm tra phân quyền
    if current_user["role"] != "admin" and domain["user_id"] != current_user["id"]:
        if current_user["role"] == "reseller":
            # Kiểm tra xem customer có thuộc reseller này không
            res_cur = await db.execute("SELECT parent_id FROM users WHERE id = ?", (domain["user_id"],))
            owner = await res_cur.fetchone()
            if not owner or owner["parent_id"] != current_user["id"]:
                await db.close()
                raise HTTPException(status_code=403, detail="Bạn không có quyền xóa tên miền của tài khoản khác")
        else:
            await db.close()
            raise HTTPException(status_code=403, detail="Bạn không có quyền xóa tên miền này")

    # Gọi C gatekeeper: vhost remove <isolated_user> <domain> <webserver>
    clean_d = domain["domain_name"]
    isolated_u = (domain["linux_user"] or "").strip() or domain_to_linux_user(clean_d)
    res = await run_gatekeeper("vhost", "remove", isolated_u, clean_d, domain["webserver"])
    if clean_d in ("phpmyadmin.sys", "phpmyadmin"):
        script_pma = f"{PRESSPANEL_BASE}/scripts/apps/phpmyadmin.sh"
        if os.path.exists(script_pma):
            subprocess.run(["sudo", "bash", script_pma, "remove"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    
    # Xóa khỏi database SQLite
    try:
        await db.execute("DELETE FROM users WHERE web_domain_id = ? OR ((username = ? OR linux_user = ?) AND role = 'application')", (domain_id, isolated_u, isolated_u))
        await db.execute("DELETE FROM wp_instances WHERE domain_id = ?", (domain_id,))
        await db.execute("DELETE FROM ssl_certificates WHERE domain_id = ?", (domain_id,))
        await db.execute("DELETE FROM domains WHERE id = ?", (domain_id,))
        await db.commit()
    except Exception as e:
        await db.close()
        raise HTTPException(status_code=500, detail=f"Lỗi khi cập nhật cơ sở dữ liệu: {str(e)}")

    await db.close()
    return {
        "status": "success",
        "message": f"Đã xóa hoàn toàn website '{domain['domain_name']}' khỏi hệ thống!",
        "deleted_domain": domain["domain_name"]
    }

@router.post("/{domain_id}/rename")
async def rename_domain(
    domain_id: int,
    req: DomainRenameRequest,
    current_user: dict = Depends(get_current_user)
):
    """
    Đổi tên miền Website (Rename Domain):
    1. Kiểm tra quyền sở hữu website.
    2. Chuẩn hóa & validate tên miền mới FQDN, không chứa ký tự lạ, không trùng domain cũ.
    3. Kiểm tra xem tên miền mới đã tồn tại trên hệ thống chưa.
    4. Gọi gatekeeper SUID: vhost rename <isolated_user> <old_domain> <new_domain> <webserver> <php_ver> <hosting_user>.
    5. Cập nhật cơ sở dữ liệu SQLite: domains, wp_instances, ssl_certificates, users.
    """
    clean_new_domain = re.sub(r"^(https?://)?(www\.)?", "", req.new_domain_name.strip().lower()).rstrip("/")
    if not clean_new_domain or not re.match(r"^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}$", clean_new_domain):
        raise HTTPException(status_code=400, detail="Tên miền mới không hợp lệ (ví dụ hợp lệ: newdomain.com, mysite.vn)")

    db = await get_db_connection()
    try:
        # Lấy thông tin domain cũ
        cursor = await db.execute("""
            SELECT d.id, d.domain_name, d.document_root, d.webserver, d.php_version, d.user_id,
                   u.username as owner_username, u.parent_id, u.role as owner_role
            FROM domains d
            JOIN users u ON d.user_id = u.id
            WHERE d.id = ?
        """, (domain_id,))
        dom = await cursor.fetchone()
        if not dom:
            raise HTTPException(status_code=404, detail="Không tìm thấy website")

        # Kiểm tra phân quyền (Admin, Hosting User sở hữu, hoặc Reseller cha; chặn Web Application User)
        if current_user.get("web_domain_id") or current_user.get("role") == "application":
            raise HTTPException(status_code=403, detail="Tài khoản Web Application không có quyền đổi tên miền.")
        _check_domain_access(dom, current_user)

        old_domain = dom["domain_name"]
        if old_domain == clean_new_domain:
            raise HTTPException(status_code=400, detail="Tên miền mới trùng với tên miền hiện tại")

        # Kiểm tra xem tên miền mới đã tồn tại trong DB chưa
        check_cur = await db.execute("SELECT id FROM domains WHERE domain_name = ?", (clean_new_domain,))
        existing = await check_cur.fetchone()
        if existing:
            raise HTTPException(status_code=400, detail=f"Tên miền '{clean_new_domain}' đã tồn tại trên hệ thống")

        isolated_user = domain_to_linux_user(old_domain)
        hosting_username = dom["owner_username"] or isolated_user
        active_ws = dom["webserver"] or "ols"
        php_ver = dom["php_version"] or "8.2"

        # Gọi C gatekeeper thực thi đổi tên:
        # vhost rename <isolated_user> <old_domain> <new_domain> <webserver> <php_ver> [hosting_user]
        res = await run_gatekeeper("vhost", "rename", isolated_user, old_domain, clean_new_domain, active_ws, php_ver, hosting_username)
        if res.get("status") == "error":
            raise HTTPException(status_code=500, detail=res.get("message", "Thao tác đổi tên miền thất bại"))

        new_doc_root = f"/home/{isolated_user}/domains/{clean_new_domain}/public_html"

        # Cập nhật DB
        await db.execute("""
            UPDATE domains 
            SET domain_name = ?, document_root = ?
            WHERE id = ?
        """, (clean_new_domain, new_doc_root, domain_id))

        # Cập nhật SSL certificates paths nếu có
        await db.execute("""
            UPDATE ssl_certificates
            SET cert_path = REPLACE(cert_path, ?, ?),
                key_path = REPLACE(key_path, ?, ?)
            WHERE domain_id = ?
        """, (old_domain, clean_new_domain, old_domain, clean_new_domain, domain_id))

        # Cập nhật người dùng nếu có web user gắn với domain cũ
        await db.execute("""
            UPDATE users
            SET full_name = REPLACE(full_name, ?, ?)
            WHERE full_name LIKE ?
        """, (old_domain, clean_new_domain, f"%{old_domain}%"))

        await db.commit()

        # Xóa cache disk usage nếu có
        _disk_usage_cache.pop(dom["document_root"], None)

        return {
            "status": "success",
            "message": f"Đã đổi tên miền từ '{old_domain}' sang '{clean_new_domain}' thành công!",
            "old_domain": old_domain,
            "new_domain": clean_new_domain,
            "document_root": new_doc_root
        }
    finally:
        await db.close()

@router.post("/{domain_id}/impersonate-user")
async def impersonate_website_user(
    domain_id: int,
    current_user: dict = Depends(get_current_user)
):
    """
    Đăng nhập trực tiếp dưới quyền Web User của Website (Isolated Linux User).
    Cho phép Admin hoặc Hosting User đăng nhập vào phiên quản trị của chính website đó.
    """
    db = await get_db_connection()
    cursor = await db.execute("""
        SELECT d.id, d.domain_name, d.linux_user, d.document_root, d.user_id,
               u.username as owner_username, u.parent_id, COALESCE(u.token_version, 1) as token_version
        FROM domains d
        JOIN users u ON d.user_id = u.id
        WHERE d.id = ?
    """, (domain_id,))
    domain = await cursor.fetchone()
    await db.close()

    if not domain:
        raise HTTPException(status_code=404, detail="Không tìm thấy website này")

    # Kiểm tra quyền: Admin, hoặc Hosting User sở hữu website (không cho application token tự leo sang domain khác)
    _check_domain_access(domain, current_user)

    web_user_name = (domain["linux_user"] or "").strip() or domain_to_linux_user(domain["domain_name"])
    from app.core.security import create_access_token
    # Tạo JWT token mang role 'application' đại diện cho Web Application này
    web_user_token = create_access_token(
        subject=domain["user_id"],
        role="application",
        parent_id=domain["user_id"],
        tv=int(domain["token_version"] or 1),
        web_domain_id=domain["id"],
        web_user_name=web_user_name
    )

    return {
        "status": "success",
        "impersonated": True,
        "access_token": web_user_token,
        "token_type": "bearer",
        "web_user": {
            "id": domain["user_id"],
            "username": web_user_name,
            "domain_name": domain["domain_name"],
            "document_root": domain["document_root"],
            "role": "application",
            "web_domain_id": domain["id"]
        }
    }

ALL_KNOWN_PHP = [
    ("8.5", "PHP 8.5 (Bản mới nhất)"),
    ("8.4", "PHP 8.4"),
    ("8.3", "PHP 8.3"),
    ("8.2", "PHP 8.2 (Khuyên dùng)"),
    ("8.1", "PHP 8.1"),
    ("8.0", "PHP 8.0"),
    ("7.4", "PHP 7.4 (WordPress legacy)"),
    ("7.3", "PHP 7.3"),
    ("7.2", "PHP 7.2"),
    ("7.1", "PHP 7.1"),
    ("7.0", "PHP 7.0"),
    ("5.6", "PHP 5.6 (Legacy)")
]

def get_system_default_php_fpm_ver() -> str:
    """Lấy phiên bản major.minor (vd: 8.2) của binary hệ thống /usr/sbin/php-fpm nếu có"""
    if os.name == "nt":
        return ""
    fpm_default = "/usr/sbin/php-fpm"
    if os.path.isfile(fpm_default) and os.access(fpm_default, os.X_OK):
        try:
            r = subprocess.run([fpm_default, "-v"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=2)
            out = (r.stdout or "") + " " + (r.stderr or "")
            m = re.search(r"PHP\s+(\d+\.\d+)\.", out)
            if m:
                return m.group(1)
        except Exception:
            pass
    return ""

def get_available_php_for_ws(webserver: str) -> list:
    """Quét và chỉ trả về các phiên bản PHP THỰC SỰ ĐÃ CÀI ĐẶT và hoạt động được trên Webserver chỉ định (hỗ trợ cả AlmaLinux/Remi & Debian/Ubuntu)"""
    res = []
    ws = (webserver or detect_running_webserver() or "nginx").lower()
    is_windows = (os.name == "nt")
    sys_fpm_ver = get_system_default_php_fpm_ver() if (ws != "ols" and not is_windows) else ""

    handler_map = {
        "ols": "LiteSpeed SAPI (lsapi)",
        "nginx": "PHP-FPM Socket (Nginx)",
        "caddy": "PHP-FPM FastCGI (Caddy)",
        "apache": "PHP-FPM / Event MPM (Apache)",
    }
    handler_label = handler_map.get(ws, "PHP-FPM Socket")

    for ver, label in ALL_KNOWN_PHP:
        pnum = ver.replace(".", "")
        if ws == "ols":
            lsphp_path = f"/usr/local/lsws/lsphp{pnum}/bin/lsphp"
            if is_windows or (os.path.isfile(lsphp_path) and os.access(lsphp_path, os.X_OK)):
                res.append({
                    "ver": ver,
                    "label": f"PHP {ver}" + (" (Khuyên dùng)" if ver == "8.2" else ""),
                    "raw_label": label,
                    "handler": handler_label,
                    "binary": lsphp_path
                })
        else:
            remi_fpm_bin = f"/opt/remi/php{pnum}/root/usr/sbin/php-fpm"
            remi_fpm_conf = f"/etc/opt/remi/php{pnum}/php-fpm.conf"
            deb_fpm_bin = f"/usr/sbin/php-fpm{ver}"
            deb_fpm_conf = f"/etc/php/{ver}/fpm/php-fpm.conf"
            found_bin = ""
            if is_windows:
                found_bin = deb_fpm_bin
            elif os.path.isfile(remi_fpm_bin) and os.access(remi_fpm_bin, os.X_OK):
                found_bin = remi_fpm_bin
            elif os.path.isfile(deb_fpm_bin) and os.access(deb_fpm_bin, os.X_OK):
                found_bin = deb_fpm_bin
            elif os.path.exists(remi_fpm_conf):
                found_bin = remi_fpm_bin
            elif os.path.exists(deb_fpm_conf):
                found_bin = deb_fpm_bin
            elif sys_fpm_ver == ver:
                found_bin = "/usr/sbin/php-fpm"

            if found_bin:
                res.append({
                    "ver": ver,
                    "label": f"PHP {ver}" + (" (Khuyên dùng)" if ver == "8.2" else ""),
                    "raw_label": label,
                    "handler": handler_label,
                    "binary": found_bin
                })
    return res

@router.get("/installed-php")
async def get_installed_php_list(
    webserver: Optional[str] = None,
    current_user: dict = Depends(get_current_user)
):
    """Lấy danh sách các phiên bản PHP đã cài đặt và khả dụng cho webserver đang hoạt động"""
    running_ws = detect_running_webserver()
    target_ws = (webserver or "").lower().strip()
    if not target_ws or target_ws == "auto" or (os.name != "nt" and not is_webserver_service_running(target_ws) and is_webserver_service_running(running_ws)):
        target_ws = running_ws
    return {
        "webserver": target_ws,
        "available_versions": get_available_php_for_ws(target_ws)
    }

@router.get("/{domain_id}/available-php")
async def get_domain_available_php(
    domain_id: int,
    current_user: dict = Depends(get_current_user)
):
    """Chỉ trả về danh sách PHP ĐÃ CÀI ĐẶT và có thể hoạt động cho website này theo Webserver thực tế đang chạy"""
    db = await get_db_connection()
    cursor = await db.execute("""
        SELECT d.id, d.domain_name, d.webserver, d.php_version, d.user_id, u.parent_id
        FROM domains d
        JOIN users u ON d.user_id = u.id
        WHERE d.id = ?
    """, (domain_id,))
    domain = await cursor.fetchone()

    if not domain:
        await db.close()
        raise HTTPException(status_code=404, detail="Không tìm thấy website này")

    if current_user["role"] != "admin":
        if current_user.get("web_domain_id") or normalize_role(current_user.get("role")) == "application":
            await db.close()
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")
        if current_user["id"] != domain["user_id"] and current_user["id"] != domain["parent_id"]:
            await db.close()
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")

    ws = (domain["webserver"] or "ols").lower()
    running_ws = detect_running_webserver()
    # Nếu webserver lưu trong DB của domain hiện đang TẮT nhưng có 1 webserver khác đang BẬT trên máy chủ -> tự động đồng bộ theo webserver đang chạy
    if os.name != "nt" and running_ws and ws != running_ws and not is_webserver_service_running(ws) and is_webserver_service_running(running_ws):
        ws = running_ws
        try:
            await db.execute("UPDATE domains SET webserver = ? WHERE id = ?", (ws, domain_id))
            await db.commit()
        except Exception:
            pass
    await db.close()

    current_p = domain["php_version"] or "8.2"
    avail = get_available_php_for_ws(ws)
    is_cur_avail = any(p["ver"] == current_p for p in avail)

    return {
        "domain_id": domain_id,
        "domain_name": domain["domain_name"],
        "webserver": ws,
        "current_php": current_p,
        "is_current_available": is_cur_avail,
        "available_versions": avail
    }

class ChangePhpRequest(BaseModel):
    php_version: str

@router.post("/{domain_id}/change-php")
async def change_domain_php(
    domain_id: int,
    req: ChangePhpRequest,
    current_user: dict = Depends(get_current_user)
):
    """Thay đổi phiên bản PHP (5.6 -> 8.5) cho một website cụ thể"""
    db = await get_db_connection()
    cursor = await db.execute("""
        SELECT d.id, d.domain_name, d.webserver, d.php_version, d.user_id, u.username as owner_username, u.parent_id
        FROM domains d
        JOIN users u ON d.user_id = u.id
        WHERE d.id = ?
    """, (domain_id,))
    domain = await cursor.fetchone()

    if not domain:
        await db.close()
        raise HTTPException(status_code=404, detail="Không tìm thấy website này")

    if current_user["role"] != "admin":
        if current_user.get("web_domain_id") or normalize_role(current_user.get("role")) == "application":
            await db.close()
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")
        if current_user["id"] != domain["user_id"] and current_user["id"] != domain["parent_id"]:
            await db.close()
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")

    clean_domain = domain["domain_name"]
    isolated_user = domain_to_linux_user(clean_domain)
    active_ws = (domain["webserver"] or "ols").lower()
    running_ws = detect_running_webserver()
    if os.name != "nt" and running_ws and active_ws != running_ws and not is_webserver_service_running(active_ws) and is_webserver_service_running(running_ws):
        active_ws = running_ws
    new_php = req.php_version
    hosting_username = domain["owner_username"] or isolated_user

    if new_php not in ALLOWED_PHP_VERSIONS:
        await db.close()
        raise HTTPException(status_code=400, detail=f"Phiên bản PHP không hợp lệ. Cho phép: {', '.join(sorted(ALLOWED_PHP_VERSIONS))}")

    avail_list = get_available_php_for_ws(active_ws)
    if os.name != "nt" and not any(p["ver"] == new_php for p in avail_list):
        await db.close()
        ws_label_map = {"ols": "OpenLiteSpeed (LSPHP)", "nginx": "Nginx (PHP-FPM)", "caddy": "Caddy (PHP-FPM)", "apache": "Apache (PHP-FPM)"}
        raise HTTPException(
            status_code=400,
            detail=f"Phiên bản PHP {new_php} chưa được cài đặt cho {ws_label_map.get(active_ws, active_ws)}. Vui lòng cài đặt PHP {new_php} tại Kho Ứng Dụng (App Store)!"
        )

    # Thực thi Gatekeeper: vhost set-php <user> <domain> <ols|nginx> <php_ver> [hosting_user]
    gate_ws = "ols" if active_ws == "ols" else "nginx"
    res = await run_gatekeeper("vhost", "set-php", isolated_user, clean_domain, gate_ws, new_php, hosting_username)
    if res.get("status") == "error":
        await db.close()
        raise HTTPException(status_code=400, detail=res.get("message", "Không thể đổi phiên bản PHP"))

    # Cập nhật database
    await db.execute("UPDATE domains SET php_version = ?, webserver = ? WHERE id = ?", (new_php, active_ws, domain_id))
    await db.commit()

    # Giữ nguyên ánh xạ proxy sang MicroVM nếu website đang chạy Firecracker
    try:
        vm_cur = await db.execute(
            "SELECT vm_uuid, ip_addr, app_port FROM microvms WHERE domain_id = ? AND status = 'running' ORDER BY id DESC LIMIT 1",
            (domain_id,),
        )
        vm_r = await vm_cur.fetchone()
        if vm_r:
            from app.services.firecracker_manager import _run_fc_ctl
            await _run_fc_ctl("proxy-vhost", str(vm_r["vm_uuid"]), clean_domain, str(vm_r["ip_addr"]), str(vm_r["app_port"] or 8080))
    except Exception:
        pass

    await db.close()

    return {
        "status": "success",
        "message": f"Đã chuyển website {clean_domain} sang PHP {new_php} thành công!",
        "php_version": new_php
    }

class DomainPhpIniUpdate(BaseModel):
    upload_max_filesize: str = "1024M"
    post_max_size: str = "1024M"
    memory_limit: str = "128M"
    max_execution_time: str = "60"
    max_input_time: str = "60"
    max_input_vars: str = "10000"
    display_errors: str = "Off"
    date_timezone: str = "Asia/Ho_Chi_Minh"
    opcache_enable: str = "1"
    opcache_memory_consumption: str = "128"
    opcache_interned_strings_buffer: str = "64"
    opcache_max_accelerated_files: str = "40000"
    opcache_validate_timestamps: str = "1"
    opcache_revalidate_freq: str = "60"
    opcache_jit_buffer_size: str = "0"
    realpath_cache_size: str = "2048K"
    realpath_cache_ttl: str = "600"
    custom_directives: Optional[str] = ""

@router.get("/{domain_id}/php-ini")
async def get_domain_php_ini(
    domain_id: int,
    current_user: dict = Depends(get_current_user)
):
    """Đọc cấu hình php.ini (.user.ini) cho website chỉ định"""
    db = await get_db_connection()
    await _ensure_domain_resource_columns(db)
    cursor = await db.execute("""
        SELECT d.id, d.domain_name, d.webserver, d.php_version, d.user_id, d.php_ini_json, d.runtime_config_json, d.php_disable_functions, u.username as owner_username, u.parent_id
        FROM domains d
        JOIN users u ON d.user_id = u.id
        WHERE d.id = ?
    """, (domain_id,))
    domain = await cursor.fetchone()
    await db.close()

    if not domain:
        raise HTTPException(status_code=404, detail="Không tìm thấy website này")

    if current_user["role"] != "admin":
        if current_user.get("web_domain_id") or normalize_role(current_user.get("role")) == "application":
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")
        if current_user["id"] != domain["user_id"] and current_user["id"] != domain["parent_id"]:
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")

    clean_domain = domain["domain_name"]
    isolated_user = domain_to_linux_user(clean_domain)
    active_ws = domain["webserver"] or "ols"

    doc_root = f"/home/{isolated_user}/domains/{clean_domain}/public_html"
    if not os.path.exists(doc_root) and os.path.exists(f"/home/{isolated_user}/httpdocs/{clean_domain}"):
        doc_root = f"/home/{isolated_user}/httpdocs/{clean_domain}"

    ini_path = os.path.join(doc_root, ".user.ini")

    directives = {
        "upload_max_filesize": "1024M",
        "post_max_size": "1024M",
        "memory_limit": "128M",
        "max_execution_time": "60",
        "max_input_time": "60",
        "max_input_vars": "10000",
        "display_errors": "Off",
        "date_timezone": "Asia/Ho_Chi_Minh",
        "opcache_enable": "1",
        "opcache_memory_consumption": "128",
        "opcache_interned_strings_buffer": "64",
        "opcache_max_accelerated_files": "40000",
        "opcache_validate_timestamps": "1",
        "opcache_revalidate_freq": "60",
        "opcache_jit_buffer_size": "0",
        "realpath_cache_size": "2048K",
        "realpath_cache_ttl": "600"
    }
    custom_lines = []

    opcache_key_map = {
        "opcache.enable": "opcache_enable",
        "opcache.memory_consumption": "opcache_memory_consumption",
        "opcache.interned_strings_buffer": "opcache_interned_strings_buffer",
        "opcache.max_accelerated_files": "opcache_max_accelerated_files",
        "opcache.validate_timestamps": "opcache_validate_timestamps",
        "opcache.revalidate_freq": "opcache_revalidate_freq",
        "opcache.jit_buffer_size": "opcache_jit_buffer_size",
        "realpath_cache_size": "realpath_cache_size",
        "realpath_cache_ttl": "realpath_cache_ttl",
    }

    def _norm_bool_num(val: str) -> str:
        return "0" if str(val).strip().lower() in ("0", "off", "false") else "1"

    # Đọc cấu hình OPcache hệ thống (PHP_INI_SYSTEM) của phiên bản PHP đang dùng
    pver = str(domain["php_version"] or "8.2").strip()
    pver_nodot = pver.replace(".", "")
    for oc_path in [
        f"/etc/php/{pver}/fpm/users/{isolated_user}/conf.d/99-presspanel-opcache.ini",
        f"/etc/php/{pver}/fpm/conf.d/99-presspanel-opcache.ini",
        f"/etc/opt/remi/php{pver_nodot}/php.d/99-presspanel-opcache.ini",
        f"/usr/local/lsws/lsphp{pver_nodot}/etc/php/{pver}/mods-available/99-presspanel-opcache.ini",
        f"/usr/local/lsws/lsphp{pver_nodot}/etc/php.d/99-presspanel-opcache.ini",
    ]:
        oc_content = read_file_privileged(oc_path)
        if oc_content:
            for line in oc_content.splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith(";") or stripped.startswith("#") or "=" not in stripped:
                    continue
                k, v = stripped.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k in opcache_key_map:
                    dk = opcache_key_map[k]
                    directives[dk] = _norm_bool_num(v) if dk in ("opcache_enable", "opcache_validate_timestamps") else v
            break

    if os.path.exists(ini_path):
        try:
            with open(ini_path, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    stripped = line.strip()
                    if not stripped or stripped.startswith(";") or stripped.startswith("#"):
                        continue
                    if "=" in stripped:
                        k, v = stripped.split("=", 1)
                        k = k.strip()
                        v = v.strip().strip('"').strip("'")
                        if k == "date.timezone":
                            directives["date_timezone"] = v
                        elif k in opcache_key_map:
                            dk = opcache_key_map[k]
                            directives[dk] = _norm_bool_num(v) if dk in ("opcache_enable", "opcache_validate_timestamps") else v
                        elif k in directives:
                            directives[k] = v
                        else:
                            custom_lines.append(f"{k} = {v}")
        except Exception:
            pass
    elif active_ws == "ols":
        vh_conf = f"/usr/local/lsws/conf/vhosts/{clean_domain}/vhconf.conf"
        content = read_file_privileged(vh_conf)
        if content:
            m_block = re.search(r"phpIniOverride\s*\{([^}]+)\}", content)
            if m_block:
                for line in m_block.group(1).splitlines():
                    parts = line.strip().split()
                    if len(parts) >= 3 and parts[0] in ("php_value", "php_flag"):
                        k, v = parts[1], parts[2]
                        if k == "date.timezone":
                            directives["date_timezone"] = v
                        elif k in opcache_key_map:
                            dk = opcache_key_map[k]
                            directives[dk] = _norm_bool_num(v) if dk in ("opcache_enable", "opcache_validate_timestamps") else v
                        elif k in directives:
                            directives[k] = v
                        else:
                            custom_lines.append(f"{k} = {v}")

    _merge_domain_json_col(domain, "php_ini_json", directives)
    custom_directives_val = "\n".join(custom_lines)
    try:
        if "php_ini_json" in domain.keys() and domain["php_ini_json"]:
            _saved_ini = json.loads(domain["php_ini_json"])
            if isinstance(_saved_ini, dict) and _saved_ini.get("custom_directives") is not None:
                custom_directives_val = _saved_ini["custom_directives"]
    except Exception:
        pass

    return {
        "domain_id": domain_id,
        "domain_name": clean_domain,
        "webserver": active_ws,
        "php_version": domain["php_version"],
        "user_ini_path": ini_path,
        "file_exists": os.path.exists(ini_path),
        "directives": directives,
        "custom_directives": custom_directives_val
    }

@router.post("/{domain_id}/php-ini")
async def save_domain_php_ini(
    domain_id: int,
    req: DomainPhpIniUpdate,
    current_user: dict = Depends(get_current_user)
):
    """Lưu và áp dụng cấu hình php.ini (.user.ini) cho website"""
    db = await get_db_connection()
    await _ensure_domain_resource_columns(db)
    cursor = await db.execute("""
        SELECT d.id, d.domain_name, d.webserver, d.php_version, d.user_id, d.php_ini_json, d.runtime_config_json, d.php_disable_functions, u.username as owner_username, u.parent_id
        FROM domains d
        JOIN users u ON d.user_id = u.id
        WHERE d.id = ?
    """, (domain_id,))
    domain = await cursor.fetchone()
    await db.close()

    if not domain:
        raise HTTPException(status_code=404, detail="Không tìm thấy website này")

    if current_user["role"] != "admin":
        if current_user.get("web_domain_id") or normalize_role(current_user.get("role")) == "application":
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")
        if current_user["id"] != domain["user_id"] and current_user["id"] != domain["parent_id"]:
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")

    clean_domain = domain["domain_name"]
    isolated_user = domain_to_linux_user(clean_domain)
    active_ws = domain["webserver"] or "ols"

    def clean_val(val: str, max_len: int = 64) -> str:
        s = str(val).strip()[:max_len]
        return re.sub(r'[\r\n;"\'`$]', '', s)

    up_size = clean_val(req.upload_max_filesize) or "128M"
    post_size = clean_val(req.post_max_size) or "128M"
    mem_limit = clean_val(req.memory_limit) or "512M"
    max_exec = clean_val(req.max_execution_time) or "300"
    max_input = clean_val(req.max_input_time) or "300"
    max_vars = clean_val(req.max_input_vars) or "3000"
    disp_err = "On" if req.display_errors.lower() in ("on", "1", "true") else "Off"
    tz = clean_val(req.date_timezone) or "Asia/Ho_Chi_Minh"

    def clean_digits(val: str, default: str) -> str:
        d = re.sub(r'[^0-9]', '', str(val or ""))
        return d if d else default

    op_en = "0" if str(req.opcache_enable).strip().lower() in ("0", "off", "false") else "1"
    op_mem = clean_digits(req.opcache_memory_consumption, "256")
    op_str = clean_digits(req.opcache_interned_strings_buffer, "32")
    op_files = clean_digits(req.opcache_max_accelerated_files, "20000")
    op_val = "0" if str(req.opcache_validate_timestamps).strip().lower() in ("0", "off", "false") else "1"
    op_freq = clean_digits(req.opcache_revalidate_freq, "2")
    jit_raw = re.sub(r'[^0-9mMgG]', '', str(req.opcache_jit_buffer_size or "0"))
    op_jit_buf = jit_raw if jit_raw else "0"
    op_jit_mode = "off" if op_jit_buf in ("0", "0M", "0m") else "tracing"
    rp_size = re.sub(r'[^0-9kKmMgG]', '', str(req.realpath_cache_size or "4096K")) or "4096K"
    rp_ttl = clean_digits(req.realpath_cache_ttl, "600")

    lines = [
        f"; WPCloud Generated PHP Configuration for {clean_domain}",
        f"; Updated at runtime via WPCloud Panel",
        f"upload_max_filesize = {up_size}",
        f"post_max_size = {post_size}",
        f"memory_limit = {mem_limit}",
        f"max_execution_time = {max_exec}",
        f"max_input_time = {max_input}",
        f"max_input_vars = {max_vars}",
        f"display_errors = {disp_err}",
        f"date.timezone = {tz}",
        f"opcache.validate_timestamps = {op_val}",
        f"opcache.revalidate_freq = {op_freq}",
    ]
    if op_en == "0":
        # PHP chỉ cho phép tắt opcache.enable=0 trong .user.ini; bật=1 phải qua system ini (tránh warning)
        lines.append("opcache.enable = 0")

    # Cập nhật 99-presspanel-opcache.ini cho các chỉ thị PHP_INI_SYSTEM của phiên bản PHP đang dùng
    pver = str(domain["php_version"] or "8.2").strip()
    pver_nodot = pver.replace(".", "")
    opcache_ini_content = "\n".join([
        "; PressPanel OPcache & JIT Optimization",
        f"opcache.enable={op_en}",
        "opcache.enable_cli=0",
        f"opcache.memory_consumption={op_mem}",
        f"opcache.interned_strings_buffer={op_str}",
        f"opcache.max_accelerated_files={op_files}",
        f"opcache.validate_timestamps={op_val}",
        f"opcache.revalidate_freq={op_freq}",
        "opcache.save_comments=1",
        f"opcache.jit={op_jit_mode}",
        f"opcache.jit_buffer_size={op_jit_buf}",
        f"realpath_cache_size={rp_size}",
        f"realpath_cache_ttl={rp_ttl}",
        ""
    ])
    import tempfile
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, prefix="wpc_oc_", suffix=".ini") as f:
            f.write(opcache_ini_content)
            tmp_oc = f.name
        os.chmod(tmp_oc, 0o644)
        oc_targets = [
            f"/etc/php/{pver}/fpm/users/{isolated_user}/conf.d",
            f"/usr/local/lsws/lsphp{pver_nodot}/etc/php.d",
        ]
        for d in oc_targets:
            if os.path.isdir(d) and not os.path.islink(d):
                subprocess.run(["sudo", "cp", "-f", tmp_oc, f"{d}/99-presspanel-opcache.ini"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10, check=False)
        try:
            os.remove(tmp_oc)
        except OSError:
            pass
    except Exception:
        pass

    allowed_custom_ini_keys = {
        "memory_limit", "upload_max_filesize", "post_max_size", "max_execution_time",
        "max_input_time", "max_input_vars", "display_errors", "date.timezone",
        "opcache.revalidate_freq", "opcache.validate_timestamps", "realpath_cache_ttl",
    }
    if req.custom_directives:
        lines.append("")
        lines.append("; Custom Directives")
        for cline in req.custom_directives.splitlines():
            cline_s = cline.strip()
            if not cline_s or cline_s.startswith(";") or cline_s.startswith("#"):
                continue
            if "=" in cline_s:
                ck, cv = cline_s.split("=", 1)
                ck_clean = re.sub(r'[^a-zA-Z0-9_.-]', '', ck.strip())
                cv_clean = clean_val(cv.strip(), 256)
                if ck_clean in allowed_custom_ini_keys and ck_clean and cv_clean:
                    lines.append(f"{ck_clean} = {cv_clean}")

    ini_content = "\n".join(lines) + "\n"

    doc_root = f"/home/{isolated_user}/domains/{clean_domain}/public_html"
    if not os.path.exists(doc_root) and os.path.exists(f"/home/{isolated_user}/httpdocs/{clean_domain}"):
        doc_root = f"/home/{isolated_user}/httpdocs/{clean_domain}"

    # 1. Ghi nội dung vào tệp tạm an toàn
    tmp_ini = ""
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, prefix="wpc_ini_", suffix=".ini") as f:
            f.write(ini_content)
            tmp_ini = f.name
        os.chmod(tmp_ini, 0o644)
    except Exception:
        pass

    # 2. Ghi trực tiếp vào doc_root nếu không phải symlink
    try:
        os.makedirs(doc_root, exist_ok=True)
        ini_path = os.path.join(doc_root, ".user.ini")
        if not os.path.islink(ini_path):
            with open(ini_path, "w", encoding="utf-8") as f:
                f.write(ini_content)
    except Exception:
        pass

    # 3. Gọi gatekeeper hoặc sudo script để copy file, phân quyền và reload OLS/Nginx
    res = await run_gatekeeper("vhost", "apply-php-ini", isolated_user, clean_domain, active_ws)
    if res.get("status") == "error":
        try:
            import subprocess
            subprocess.run(
                ["sudo", f"{PRESSPANEL_BASE}/scripts/vhost_manager.sh", "apply-php-ini", isolated_user, clean_domain, active_ws],
                check=False
            )
        except Exception:
            pass

    await _save_domain_json_col(domain_id, "php_ini_json", req.dict())

    return {
        "status": "success",
        "message": f"Cấu hình php.ini cho website {clean_domain} đã được lưu và áp dụng thành công!",
        "directives": {
            "upload_max_filesize": up_size,
            "post_max_size": post_size,
            "memory_limit": mem_limit,
            "max_execution_time": max_exec,
            "max_input_time": max_input,
            "max_input_vars": max_vars,
            "display_errors": disp_err,
            "date_timezone": tz
        }
    }

AVAILABLE_PHP_EXTENSIONS = [
    {
        "id": "opcache",
        "name": "Zend OPcache",
        "desc": "Tăng tốc thực thi PHP bằng bộ nhớ cache bytecode, giảm tải CPU và tối ưu tốc độ tải trang.",
        "category": "Performance",
        "default": True,
        "core": False,
        "doc_url": "https://www.php.net/manual/en/book.opcache.php"
    },
    {
        "id": "redis",
        "name": "Redis Object Cache",
        "desc": "Hỗ trợ kết nối Redis / Valkey server làm Object Cache, giảm tải truy vấn MySQL WordPress.",
        "category": "Database & Cache",
        "default": True,
        "core": False,
        "doc_url": "https://github.com/phpredis/phpredis"
    },
    {
        "id": "imagick",
        "name": "ImageMagick (Imagick)",
        "desc": "Xử lý đồ họa ảnh chất lượng cao, tối ưu nén ảnh WebP/AVIF cho WordPress Media Library.",
        "category": "Graphics",
        "default": True,
        "core": False,
        "doc_url": "https://www.php.net/manual/en/book.imagick.php"
    },
    {
        "id": "gd",
        "name": "GD Library",
        "desc": "Thư viện đồ họa ảnh cơ bản, hỗ trợ cắt ảnh thumbnails, watermark và mã captcha.",
        "category": "Graphics",
        "default": True,
        "core": True,
        "doc_url": "https://www.php.net/manual/en/book.image.php"
    },
    {
        "id": "intl",
        "name": "Intl (Internationalization)",
        "desc": "Hỗ trợ bản địa hóa, đa ngôn ngữ, định dạng tiền tệ và số học cho WooCommerce / WPML.",
        "category": "Localization",
        "default": True,
        "core": False,
        "doc_url": "https://www.php.net/manual/en/book.intl.php"
    },
    {
        "id": "zip",
        "name": "Zip Archive",
        "desc": "Nén và giải nén tệp zip khi cài đặt, cập nhật Plugin / Theme WordPress và xuất backup.",
        "category": "System",
        "default": True,
        "core": False,
        "doc_url": "https://www.php.net/manual/en/book.zip.php"
    },
    {
        "id": "curl",
        "name": "cURL Client",
        "desc": "Truyền nhận dữ liệu HTTP/HTTPS, WordPress REST API, Webhooks thanh toán và WP-Cron.",
        "category": "Network",
        "default": True,
        "core": True,
        "doc_url": "https://www.php.net/manual/en/book.curl.php"
    },
    {
        "id": "mbstring",
        "name": "Mbstring",
        "desc": "Xử lý chuỗi ký tự UTF-8 đa byte, tiếng Việt có dấu và các bộ mã quốc tế không lỗi font.",
        "category": "Core",
        "default": True,
        "core": True,
        "doc_url": "https://www.php.net/manual/en/book.mbstring.php"
    },
    {
        "id": "exif",
        "name": "EXIF Data",
        "desc": "Đọc siêu dữ liệu ảnh chụp từ máy ảnh / smartphone (thời gian chụp, camera, vị trí GPS).",
        "category": "Graphics",
        "default": True,
        "core": False,
        "doc_url": "https://www.php.net/manual/en/book.exif.php"
    },
    {
        "id": "bcmath",
        "name": "BCMath",
        "desc": "Tính toán số học với độ chính xác cao, bắt buộc cho các cổng thanh toán và WooCommerce.",
        "category": "Math",
        "default": True,
        "core": False,
        "doc_url": "https://www.php.net/manual/en/book.bc.php"
    },
    {
        "id": "fileinfo",
        "name": "Fileinfo",
        "desc": "Nhận diện định dạng tệp tải lên qua Magic Byte an toàn, bảo vệ chống upload shell độc hại.",
        "category": "Security",
        "default": True,
        "core": True,
        "doc_url": "https://www.php.net/manual/en/book.fileinfo.php"
    },
    {
        "id": "sodium",
        "name": "Sodium (Crypto)",
        "desc": "Thư viện mật mã học hiện đại trong PHP core (mã hóa mật khẩu, token bảo mật, chữ ký số).",
        "category": "Security",
        "default": True,
        "core": False,
        "doc_url": "https://www.php.net/manual/en/book.sodium.php"
    },
    {
        "id": "soap",
        "name": "SOAP Web Services",
        "desc": "Giao thức XML kết nối các dịch vụ web ngân hàng, phần mềm kế toán ERP, hóa đơn điện tử.",
        "category": "Web Services",
        "default": False,
        "core": False,
        "doc_url": "https://www.php.net/manual/en/book.soap.php"
    },
    {
        "id": "memcached",
        "name": "Memcached",
        "desc": "Bộ nhớ đệm đối tượng Memcached phân tán hiệu năng cao.",
        "category": "Database & Cache",
        "default": False,
        "core": False,
        "doc_url": "https://www.php.net/manual/en/book.memcached.php"
    },
    {
        "id": "xdebug",
        "name": "Xdebug (Dev Only)",
        "desc": "Bộ công cụ gỡ lỗi mã nguồn PHP và profiling hiệu năng (khuyên tắt trên Production).",
        "category": "Development",
        "default": False,
        "core": False,
        "doc_url": "https://xdebug.org/"
    }
]

def get_installed_php_modules(php_version: str, webserver: Optional[str] = None) -> set:
    ver_clean = (php_version or "8.2").replace("php", "")
    if len(ver_clean) == 2 and "." not in ver_clean:
        ver_clean = f"{ver_clean[0]}.{ver_clean[1]}"
    php_num = ver_clean.replace(".", "")
    ws = (webserver or detect_running_webserver() or "nginx").lower()

    modules = set()
    # 1. Quét đúng nhị phân PHP theo Webserver đang hoạt động
    if ws == "ols":
        bin_candidates = [
            f"/usr/local/lsws/lsphp{php_num}/bin/lsphp",
            f"/usr/local/lsws/lsphp{php_num}/bin/php",
        ]
        dir_candidates = [
            f"/usr/local/lsws/lsphp{php_num}/etc/php.d",
            f"/usr/local/lsws/lsphp{php_num}/etc/php/{ver_clean}/mods-available",
        ]
    else:
        bin_candidates = [
            f"/opt/remi/php{php_num}/root/usr/bin/php",
            f"/opt/remi/php{php_num}/root/usr/sbin/php-fpm",
            f"/usr/bin/php{ver_clean}",
            f"/usr/sbin/php-fpm{ver_clean}",
        ]
        dir_candidates = [
            f"/etc/opt/remi/php{php_num}/php.d",
            f"/etc/php/{ver_clean}/fpm/conf.d",
            f"/etc/php/{ver_clean}/mods-available",
        ]
        if get_system_default_php_fpm_ver() == ver_clean:
            bin_candidates.append("/usr/sbin/php-fpm")
            dir_candidates.append("/etc/php.d")

    for bin_path in bin_candidates:
        if os.path.isfile(bin_path) and (os.name == "nt" or os.access(bin_path, os.X_OK)):
            try:
                res = subprocess.run([bin_path, "-m"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=3)
                if res.returncode == 0:
                    for line in res.stdout.splitlines():
                        m = line.strip().lower()
                        if m and not m.startswith("["):
                            modules.add(m)
            except Exception:
                pass

    # 2. Quét conf.d / mods-available / Remi php.d đúng theo Webserver
    for check_dir in dir_candidates:
        if os.path.isdir(check_dir):
            try:
                for f_name in os.listdir(check_dir):
                    if not f_name.endswith(".ini"):
                        continue
                    f_clean = f_name.lower().replace(".ini", "")
                    if "-" in f_clean:
                        f_clean = f_clean.split("-", 1)[-1]
                    if f_clean:
                        modules.add(f_clean)
            except Exception:
                pass

    return modules

def is_ext_module_installed(ext_id: str, installed_modules: set) -> bool:
    if not installed_modules:
        return True
    
    if ext_id == "opcache":
        return ("zend opcache" in installed_modules or "opcache" in installed_modules)
    elif ext_id == "redis":
        return ("redis" in installed_modules)
    elif ext_id == "imagick":
        return ("imagick" in installed_modules or "imagemagick" in installed_modules)
    elif ext_id in ["gd", "intl", "zip", "curl", "mbstring", "exif", "bcmath", "fileinfo", "sodium", "soap", "memcached", "xdebug"]:
        return (ext_id in installed_modules)
    return True

@router.get("/{domain_id}/php-extensions")
async def get_domain_php_extensions(
    domain_id: int,
    current_user: dict = Depends(get_current_user)
):
    """Lấy danh sách các PHP extension và trạng thái bật/tắt của từng website"""
    db = await get_db_connection()
    cursor = await db.execute("""
        SELECT d.id, d.domain_name, d.webserver, d.php_version, d.user_id, d.php_extensions, u.parent_id
        FROM domains d
        JOIN users u ON d.user_id = u.id
        WHERE d.id = ?
    """, (domain_id,))
    domain = await cursor.fetchone()
    await db.close()

    if not domain:
        raise HTTPException(status_code=404, detail="Không tìm thấy website này")

    if current_user["role"] != "admin":
        if current_user.get("web_domain_id") or normalize_role(current_user.get("role")) == "application":
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")
        if current_user["id"] != domain["user_id"] and current_user["id"] != domain["parent_id"]:
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")

    clean_domain = domain["domain_name"]
    isolated_user = domain_to_linux_user(clean_domain)
    doc_root = f"/home/{isolated_user}/domains/{clean_domain}/public_html"
    if not os.path.exists(doc_root) and os.path.exists(f"/home/{isolated_user}/httpdocs/{clean_domain}"):
        doc_root = f"/home/{isolated_user}/httpdocs/{clean_domain}"
    ini_path = os.path.join(doc_root, ".user.ini")

    # Đọc cấu hình đã lưu trong DB nếu có
    saved_exts = {}
    if domain["php_extensions"]:
        try:
            saved_exts = json.loads(domain["php_extensions"])
        except Exception:
            saved_exts = {}

    # Nếu chưa có trong DB, đọc từ file pool PHP-FPM hoặc .user.ini
    if not saved_exts:
        fpm_conf_path = f"/etc/php/{domain['php_version']}/fpm/users/{isolated_user}.conf"
        fpm_content = read_file_privileged(fpm_conf_path)
        if fpm_content:
            m_op = re.search(r"php_admin_flag\[opcache\.enable\]\s*=\s*(on|off|1|0)", fpm_content, re.IGNORECASE)
            if m_op:
                saved_exts["opcache"] = (m_op.group(1).lower() in ["on", "1"])
            m_xd = re.search(r"php_admin_value\[xdebug\.mode\]\s*=\s*([^\r\n]+)", fpm_content)
            if m_xd:
                saved_exts["xdebug"] = ("off" not in m_xd.group(1).lower())
            m_dis = re.search(r'php_admin_value\[disable_classes\]\s*=\s*"?([^"\r\n]*)"?', fpm_content)
            if m_dis:
                dis_str = m_dis.group(1)
                if "Redis" in dis_str:
                    saved_exts["redis"] = False
                if "Imagick" in dis_str:
                    saved_exts["imagick"] = False
                if "SoapClient" in dis_str:
                    saved_exts["soap"] = False
                if "Memcached" in dis_str:
                    saved_exts["memcached"] = False
                if "Collator" in dis_str:
                    saved_exts["intl"] = False
                if "ZipArchive" in dis_str:
                    saved_exts["zip"] = False

        if not saved_exts and os.path.exists(ini_path):
            try:
                with open(ini_path, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        line_s = line.strip()
                        if line_s.startswith("opcache.enable"):
                            saved_exts["opcache"] = ("1" in line_s or "On" in line_s)
                        elif line_s.startswith("xdebug.mode"):
                            saved_exts["xdebug"] = ("off" not in line_s.lower())
            except Exception:
                pass

    installed_mods = get_installed_php_modules(domain["php_version"])

    # Build response list
    result_list = []
    for item in AVAILABLE_PHP_EXTENSIONS:
        ext_id = item["id"]
        is_enabled = saved_exts.get(ext_id, item["default"])
        is_inst = is_ext_module_installed(ext_id, installed_mods)
        result_list.append({
            **item,
            "enabled": bool(is_enabled),
            "installed": is_inst
        })

    return {
        "domain_id": domain_id,
        "domain_name": clean_domain,
        "php_version": domain["php_version"],
        "webserver": domain["webserver"],
        "extensions": result_list
    }

def sync_user_php_scan_dir(isolated_user: str, php_ver: str, extensions: dict) -> bool:
    """
    Tạo và đồng bộ thư mục nạp extension riêng biệt theo từng user/website:
    /etc/php/{php_ver}/fpm/users/{isolated_user}/conf.d
    
    Cơ chế hoạt động (PHP_INI_SCAN_DIR):
    Khi PHP-FPM hoặc LSPHP khởi động, biến môi trường PHP_INI_SCAN_DIR được trỏ tới thư mục conf.d riêng này.
    - Extension nào BẬT: Được symlink từ mods-available sang conf.d của user.
    - Extension nào TẮT: Bị xoá symlink khỏi conf.d của user -> PHP engine KHÔNG dlopen() file .so vào bộ nhớ!
    => Giảm tải trực tiếp 15MB - 35MB RAM / tiến trình worker (nhất là Imagick, Xdebug, SOAP, Memcached, Intl).
    """
    clean_ver = (php_ver or "8.2").replace("php", "")
    if len(clean_ver) == 2 and "." not in clean_ver:
        clean_ver = f"{clean_ver[0]}.{clean_ver[1]}"
    php_num = clean_ver.replace(".", "")

    if platform.system() != "Linux":
        return True

    user_base = f"/etc/php/{clean_ver}/fpm/users"
    user_conf_d = f"{user_base}/{isolated_user}/conf.d"
    user_env_file = f"{user_base}/{isolated_user}.env"

    try:
        # 1. Tạo thư mục conf.d và file .env cho user
        subprocess.run(["sudo", "mkdir", "-p", user_conf_d], check=False)
        subprocess.run(["sudo", "chmod", "755", user_conf_d], check=False)

        tmp_env = f"/tmp/wpc_env_{isolated_user}_{int(time.time())}.env"
        with open(tmp_env, "w", encoding="utf-8") as f:
            f.write(f"PHP_INI_SCAN_DIR={user_conf_d}\n")
        subprocess.run(["sudo", "mv", "-f", tmp_env, user_env_file], check=False)
        subprocess.run(["sudo", "chmod", "644", user_env_file], check=False)

        # 2. Tìm thư mục chứa file .ini gốc của hệ thống ĐÚNG THEO WEBSERVER ĐANG CHẠY
        active_ws = (detect_running_webserver() or "nginx").lower()
        if active_ws == "ols":
            src_candidates = [
                f"/usr/local/lsws/lsphp{php_num}/etc/php.d",
                f"/usr/local/lsws/lsphp{php_num}/etc/php/{clean_ver}/mods-available",
                f"/etc/php/{clean_ver}/fpm/conf.d",
                f"/etc/opt/remi/php{php_num}/php.d",
                "/etc/php.d"
            ]
        else:
            src_candidates = [
                f"/etc/opt/remi/php{php_num}/php.d",
                f"/etc/php/{clean_ver}/fpm/conf.d",
                f"/etc/php/{clean_ver}/cli/conf.d",
                f"/etc/php/{clean_ver}/mods-available",
                "/etc/php.d"
            ]
        src_dir = None
        for cand in src_candidates:
            if os.path.isdir(cand):
                try:
                    ini_files = [f for f in os.listdir(cand) if f.endswith(".ini")]
                    if ini_files:
                        src_dir = cand
                        break
                except Exception:
                    pass

        if not src_dir:
            return False

        # 3. Phân loại và đồng bộ symlink
        TOGGLE_MAP = {
            "opcache": "opcache",
            "redis": "redis",
            "imagick": "imagick",
            "soap": "soap",
            "memcached": "memcache",
            "intl": "intl",
            "bcmath": "bcmath",
            "xdebug": "xdebug",
            "zip": "zip",
            "exif": "exif"
        }

        all_src_inis = [f for f in os.listdir(src_dir) if f.endswith(".ini")]

        for ini_file in all_src_inis:
            src_full = os.path.join(src_dir, ini_file)
            dst_full = os.path.join(user_conf_d, ini_file)
            ini_lower = ini_file.lower()

            matched_ext = None
            for ext_id, keyword in TOGGLE_MAP.items():
                if keyword in ini_lower:
                    matched_ext = ext_id
                    break

            if matched_ext:
                is_enabled = extensions.get(matched_ext, True if matched_ext not in ["xdebug", "soap", "memcached"] else False)
                if is_enabled:
                    # BẬT -> Tạo symlink vào conf.d của user
                    subprocess.run(["sudo", "ln", "-sf", src_full, dst_full], check=False)
                else:
                    # TẮT -> Xoá symlink -> PHP không dlopen() .so vào bộ nhớ RAM!
                    subprocess.run(["sudo", "rm", "-f", dst_full], check=False)
            else:
                # Extension cốt lõi (curl, mbstring, mysqli, pdo, xml, gd, fileinfo...) -> Luôn luôn symlink
                if not os.path.exists(dst_full):
                    subprocess.run(["sudo", "ln", "-sf", src_full, dst_full], check=False)

        # Đảm bảo mysqlnd load trước mysqli (tránh lỗi thiếu extension mysqli do sai thứ tự nạp module)
        for raw_ini in ["mysqli.ini", "mysqlnd.ini", "pdo_mysql.ini"]:
            subprocess.run(["sudo", "rm", "-f", os.path.join(user_conf_d, raw_ini)], check=False)

        for mdir in [f"/etc/php/{clean_ver}/fpm/conf.d", f"/etc/php/{clean_ver}/mods-available", f"/etc/php/{clean_ver}/cli/conf.d"]:
            if os.path.isdir(mdir):
                if os.path.exists(os.path.join(mdir, "mysqlnd.ini")):
                    subprocess.run(["sudo", "ln", "-sf", os.path.join(mdir, "mysqlnd.ini"), os.path.join(user_conf_d, "10-mysqlnd.ini")], check=False)
                elif os.path.exists(os.path.join(mdir, "10-mysqlnd.ini")):
                    subprocess.run(["sudo", "ln", "-sf", os.path.join(mdir, "10-mysqlnd.ini"), os.path.join(user_conf_d, "10-mysqlnd.ini")], check=False)
                if os.path.exists(os.path.join(mdir, "mysqli.ini")):
                    subprocess.run(["sudo", "ln", "-sf", os.path.join(mdir, "mysqli.ini"), os.path.join(user_conf_d, "20-mysqli.ini")], check=False)
                elif os.path.exists(os.path.join(mdir, "20-mysqli.ini")):
                    subprocess.run(["sudo", "ln", "-sf", os.path.join(mdir, "20-mysqli.ini"), os.path.join(user_conf_d, "20-mysqli.ini")], check=False)
                if os.path.exists(os.path.join(mdir, "pdo_mysql.ini")):
                    subprocess.run(["sudo", "ln", "-sf", os.path.join(mdir, "pdo_mysql.ini"), os.path.join(user_conf_d, "20-pdo_mysql.ini")], check=False)
                elif os.path.exists(os.path.join(mdir, "20-pdo_mysql.ini")):
                    subprocess.run(["sudo", "ln", "-sf", os.path.join(mdir, "20-pdo_mysql.ini"), os.path.join(user_conf_d, "20-pdo_mysql.ini")], check=False)

        # 4. Đảm bảo Systemd Template Service có EnvironmentFile, RuntimeDirectory, Restart
        for tpl_service in [f"/etc/systemd/system/presspanel-php{clean_ver}-fpm@.service", f"/etc/systemd/system/wpc-php{clean_ver}-fpm@.service"]:
            if os.path.exists(tpl_service):
                content = read_file_privileged(tpl_service)
                if content:
                    updated = False
                    if "EnvironmentFile" not in content:
                        content = content.replace("[Service]\n", f"[Service]\nEnvironmentFile=-/etc/php/{clean_ver}/fpm/users/%i.env\n")
                        updated = True
                    if "RuntimeDirectory=" not in content:
                        content = content.replace("[Service]\n", "[Service]\nRuntimeDirectory=php\nRuntimeDirectoryMode=0755\nRuntimeDirectoryPreserve=yes\nExecStartPre=/usr/bin/mkdir -p /run/php /tmp/lshttpd\nRestart=always\nRestartSec=3\n")
                        updated = True
                    if updated:
                        tmp_s = f"/tmp/presspanel_svc_tpl_{int(time.time())}.service"
                        with open(tmp_s, "w", encoding="utf-8") as tf:
                            tf.write(content)
                        subprocess.run(["sudo", "mv", "-f", tmp_s, tpl_service], check=False)
                        subprocess.run(["sudo", "chmod", "644", tpl_service], check=False)
                        subprocess.run(["sudo", "systemctl", "daemon-reload"], check=False)

        return True
    except Exception as e:
        logger.error(f"Error in sync_user_php_scan_dir: {e}")
        return False

def sync_fpm_pool_extensions(isolated_user: str, php_ver: str, extensions: dict) -> bool:
    """
    Đồng bộ trực tiếp các chỉ thị bật/tắt PHP Extensions vào pool /etc/php/{php_ver}/fpm/users/{isolated_user}.conf
    và khởi động lại dịch vụ PHP-FPM riêng của user.
    Đồng thời ngắt nạp extension vật lý (.so) bằng cách dọn dẹp conf.d riêng của user.
    """
    # 1. Đồng bộ thư mục scan_dir conf.d để giải phóng RAM vật lý
    sync_user_php_scan_dir(isolated_user, php_ver, extensions)

    conf_dir = f"/etc/php/{php_ver}/fpm/users"
    conf_path = f"{conf_dir}/{isolated_user}.conf"

    # Nếu file pool chưa tồn tại, kích hoạt tạo mới qua script
    if not check_file_exists_privileged(conf_path) and platform.system() == "Linux":
        try:
            subprocess.run(
                ["sudo", f"{PRESSPANEL_BASE}/scripts/php_fpm_service.sh", "create", isolated_user, php_ver],
                check=False,
                timeout=15
            )
        except Exception:
            pass

    content = read_file_privileged(conf_path)
    if not content:
        return False

    opcache_on = extensions.get("opcache", True)
    xdebug_on = extensions.get("xdebug", False)
    redis_on = extensions.get("redis", True)
    imagick_on = extensions.get("imagick", True)
    soap_on = extensions.get("soap", False)
    memcached_on = extensions.get("memcached", False)
    intl_on = extensions.get("intl", True)
    zip_on = extensions.get("zip", True)

    disabled_classes = []
    if not redis_on:
        disabled_classes.extend(["Redis", "RedisCluster", "RedisSentinel", "RedisException"])
    if not imagick_on:
        disabled_classes.extend(["Imagick", "ImagickDraw", "ImagickPixel"])
    if not soap_on:
        disabled_classes.extend(["SoapClient", "SoapServer", "SoapFault"])
    if not memcached_on:
        disabled_classes.extend(["Memcached", "Memcache"])
    if not intl_on:
        disabled_classes.extend(["Collator", "NumberFormatter", "Locale", "Normalizer", "MessageFormatter", "IntlDateFormatter", "ResourceBundle", "Transliterator"])
    if not zip_on:
        disabled_classes.append("ZipArchive")

    ext_lines = [
        "; --- WPC PHP EXTENSIONS CONFIGURATION ---",
        f"php_admin_flag[opcache.enable] = {'on' if opcache_on else 'off'}",
        f"php_admin_value[xdebug.mode] = {'develop,debug' if xdebug_on else 'off'}"
    ]
    if disabled_classes:
        ext_lines.append(f'php_admin_value[disable_classes] = "{",".join(disabled_classes)}"')
    else:
        ext_lines.append('php_admin_value[disable_classes] = ""')

    if redis_on:
        ext_lines.append("php_admin_value[redis.session.locking_enabled] = 1")

    ext_lines.append("; --- END WPC PHP EXTENSIONS CONFIGURATION ---")
    ext_block_str = "\n".join(ext_lines)

    pattern = r";\s*--- WPC PHP EXTENSIONS CONFIGURATION ---[\s\S]*?;\s*--- END WPC PHP EXTENSIONS CONFIGURATION ---"
    if re.search(pattern, content):
        new_content = re.sub(pattern, ext_block_str, content)
    else:
        new_content = content.rstrip() + "\n\n" + ext_block_str + "\n"

    new_content = sanitize_fpm_config_content(new_content, isolated_user)

    tmp_conf = f"/tmp/wpc_fpm_ext_{isolated_user}_{int(time.time())}.conf"
    try:
        with open(tmp_conf, "w", encoding="utf-8") as f:
            f.write(new_content)
        subprocess.run(["sudo", "mv", tmp_conf, conf_path], check=False)
        subprocess.run(["sudo", "chmod", "644", conf_path], check=False)
    except Exception:
        pass

    if platform.system() == "Linux":
        try:
            subprocess.run(
                ["sudo", f"{PRESSPANEL_BASE}/scripts/php_fpm_service.sh", "restart", isolated_user, php_ver],
                check=False,
                timeout=15
            )
            subprocess.run(
                ["sudo", "systemctl", "restart", f"presspanel-php{php_ver}-fpm@{isolated_user}.service"],
                check=False,
                timeout=15
            )
            subprocess.run(
                ["sudo", "systemctl", "restart", f"wpc-php{php_ver}-fpm@{isolated_user}.service"],
                check=False,
                timeout=15
            )
        except Exception:
            pass

    return True

class DomainPhpExtensionsUpdate(BaseModel):
    extensions: Dict[str, bool]

@router.post("/{domain_id}/php-extensions")
async def save_domain_php_extensions(
    domain_id: int,
    req: DomainPhpExtensionsUpdate,
    current_user: dict = Depends(get_current_user)
):
    """Lưu và áp dụng bật/tắt PHP extensions cho từng website, tự động cài extension nếu còn thiếu"""
    db = await get_db_connection()
    cursor = await db.execute("""
        SELECT d.id, d.domain_name, d.webserver, d.php_version, d.user_id, u.parent_id
        FROM domains d
        JOIN users u ON d.user_id = u.id
        WHERE d.id = ?
    """, (domain_id,))
    domain = await cursor.fetchone()

    if not domain:
        await db.close()
        raise HTTPException(status_code=404, detail="Không tìm thấy website này")

    if current_user["role"] != "admin":
        if current_user.get("web_domain_id") or normalize_role(current_user.get("role")) == "application":
            await db.close()
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")
        if current_user["id"] != domain["user_id"] and current_user["id"] != domain["parent_id"]:
            await db.close()
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")

    # 1. Lưu vào Database
    ext_json = json.dumps(req.extensions, ensure_ascii=False)
    await db.execute("UPDATE domains SET php_extensions = ? WHERE id = ?", (ext_json, domain_id))
    await db.commit()
    await db.close()

    clean_domain = domain["domain_name"]
    isolated_user = domain_to_linux_user(clean_domain)
    active_ws = domain["webserver"] or "ols"

    php_ver = (domain["php_version"] or "8.2").replace("php", "")
    if len(php_ver) == 2 and "." not in php_ver:
        php_ver = f"{php_ver[0]}.{php_ver[1]}"
    php_num = php_ver.replace(".", "")

    # 2. Tự động phát hiện và cài đặt gói extension còn thiếu nếu người dùng bật ON (chỉ admin mới cài gói hệ thống)
    PKG_EXT_LIST = ["redis", "imagick", "intl", "soap", "memcached", "bcmath"]
    installed_mods = get_installed_php_modules(domain["php_version"])
    
    installed_any = False
    if current_user.get("role") == "admin":
        for pkg_ext in PKG_EXT_LIST:
            if req.extensions.get(pkg_ext) is True:
                # Nếu đã xác định được danh sách modules mà extension chưa có, tự động kích hoạt cài đặt
                if installed_mods and not is_ext_module_installed(pkg_ext, installed_mods):
                    try:
                        await run_gatekeeper("app", "php-ext", "install", php_ver, pkg_ext)
                        installed_any = True
                    except Exception:
                        try:
                            subprocess.run(
                                ["sudo", f"{PRESSPANEL_BASE}/scripts/apps/php.sh", "install-ext", php_ver, pkg_ext],
                                check=False,
                                timeout=60
                            )
                            installed_any = True
                        except Exception:
                            pass

    if installed_any:
        try:
            subprocess.run(["sudo", f"{PRESSPANEL_BASE}/scripts/php_fpm_service.sh", "restart", isolated_user, php_ver], check=False)
            subprocess.run(["sudo", "systemctl", "restart", f"presspanel-php{php_ver}-fpm@{isolated_user}.service"], check=False)
            subprocess.run(["sudo", "systemctl", "restart", f"wpc-php{php_ver}-fpm@{isolated_user}.service"], check=False)
        except Exception:
            pass

    doc_root = f"/home/{isolated_user}/domains/{clean_domain}/public_html"
    if not os.path.exists(doc_root) and os.path.exists(f"/home/{isolated_user}/httpdocs/{clean_domain}"):
        doc_root = f"/home/{isolated_user}/httpdocs/{clean_domain}"

    ini_path = os.path.join(doc_root, ".user.ini")

    # 3. Đọc nội dung .user.ini hiện tại và cập nhật directives liên quan đến extension
    existing_content = ""
    if os.path.exists(ini_path):
        try:
            with open(ini_path, "r", encoding="utf-8", errors="ignore") as f:
                existing_content = f.read()
        except Exception:
            existing_content = ""

    # Loại bỏ block extension cũ nếu có
    clean_lines = []
    in_ext_block = False
    for line in existing_content.splitlines():
        if "; --- PHP EXTENSIONS CONFIGURATION ---" in line:
            in_ext_block = True
            continue
        if in_ext_block:
            if line.startswith(";") and "--- END PHP EXTENSIONS ---" in line:
                in_ext_block = False
            continue
        line_s = line.strip()
        if line_s.startswith("opcache.enable") or line_s.startswith("xdebug.mode") or line_s.startswith("disable_classes"):
            continue
        clean_lines.append(line)

    ext_lines = [
        "",
        "; --- PHP EXTENSIONS CONFIGURATION ---",
        f"; Managed by WPC for {clean_domain}"
    ]

    opcache_on = req.extensions.get("opcache", True)
    ext_lines.append(f"opcache.enable = {1 if opcache_on else 0}")

    xdebug_on = req.extensions.get("xdebug", False)
    ext_lines.append(f"xdebug.mode = {'develop,debug' if xdebug_on else 'off'}")

    redis_on = req.extensions.get("redis", True)
    if redis_on:
        ext_lines.append("redis.session.locking_enabled = 1")

    # Cách ly theo từng website: Vô hiệu hóa classes của các extension bị tắt
    disabled_classes = []
    if not redis_on:
        disabled_classes.extend(["Redis", "RedisCluster", "RedisSentinel", "RedisException"])
    if not req.extensions.get("imagick", True):
        disabled_classes.extend(["Imagick", "ImagickDraw", "ImagickPixel"])
    if not req.extensions.get("soap", False):
        disabled_classes.extend(["SoapClient", "SoapServer", "SoapFault"])
    if not req.extensions.get("memcached", False):
        disabled_classes.append("Memcached")
    if not req.extensions.get("intl", True):
        disabled_classes.extend(["Collator", "NumberFormatter", "Locale", "Normalizer", "MessageFormatter", "IntlDateFormatter", "ResourceBundle", "Transliterator"])
    if not req.extensions.get("zip", True):
        disabled_classes.append("ZipArchive")

    if disabled_classes:
        ext_lines.append(f'disable_classes = "{",".join(disabled_classes)}"')

    ext_lines.append("; --- END PHP EXTENSIONS ---")

    new_ini_content = "\n".join(clean_lines).rstrip() + "\n" + "\n".join(ext_lines) + "\n"

    tmp_ini = f"/tmp/wpc_phpini_{clean_domain}.ini"
    try:
        with open(tmp_ini, "w", encoding="utf-8") as f:
            f.write(new_ini_content)
        os.chmod(tmp_ini, 0o644)
    except Exception:
        pass

    try:
        os.makedirs(doc_root, exist_ok=True)
        if not os.path.islink(ini_path):
            with open(ini_path, "w", encoding="utf-8") as f:
                f.write(new_ini_content)
    except Exception:
        pass

    # 4. ĐỒNG BỘ TRỰC TIẾP VÀO PHP-FPM POOL CONFIGURATION (Nginx & PHP-FPM)
    # Vì PHP-FPM không hỗ trợ disable_classes trong .user.ini (chỉ nhận ở cấp pool PHP_INI_SYSTEM),
    # bắt buộc phải ghi trực tiếp vào /etc/php/{php_ver}/fpm/users/{isolated_user}.conf
    sync_user_php_scan_dir(isolated_user, php_ver, req.extensions)
    sync_fpm_pool_extensions(isolated_user, php_ver, req.extensions)

    # Đảm bảo vhconf.conf của OpenLiteSpeed KHÔNG ghi đè PHP_INI_SCAN_DIR sang thư mục của PHP-FPM
    # (ghi đè làm LSPHP mất thư mục mods-available riêng và thiếu mysqli/pdo_mysql)
    vh_conf_path = f"/usr/local/lsws/conf/vhosts/{clean_domain}/vhconf.conf"
    if os.path.exists(vh_conf_path):
        try:
            vh_c = read_file_privileged(vh_conf_path)
            if vh_c and "PHP_INI_SCAN_DIR=" in vh_c:
                vh_c_new = re.sub(r"^\s*env\s+PHP_INI_SCAN_DIR=.*\n?", "", vh_c, flags=re.MULTILINE)
                if vh_c_new != vh_c:
                    tmp_vh = f"/tmp/wpc_vh_{isolated_user}_{int(time.time())}.tmp"
                    with open(tmp_vh, "w", encoding="utf-8") as tf:
                        tf.write(vh_c_new)
                    subprocess.run(["sudo", "mv", "-f", tmp_vh, vh_conf_path], check=False)
                    subprocess.run(["sudo", "chmod", "644", vh_conf_path], check=False)
                    subprocess.run(["sudo", "chown", "lsadm:lsadm", vh_conf_path], check=False)
        except Exception:
            pass

    # 5. Kích hoạt Gatekeeper apply-php-ini để đồng bộ vhconf.conf (OLS) và reload worker
    res = await run_gatekeeper("vhost", "apply-php-ini", isolated_user, clean_domain, active_ws)
    if res.get("status") == "error":
        try:
            subprocess.run(
                ["sudo", f"{PRESSPANEL_BASE}/scripts/vhost_manager.sh", "apply-php-ini", isolated_user, clean_domain, active_ws],
                check=False
            )
        except Exception:
            pass

    return {
        "status": "success",
        "message": f"Cấu hình PHP Extensions cho website {clean_domain} đã được lưu và áp dụng thành công trên cả Nginx (PHP-FPM) và OpenLiteSpeed!" + (" (Đã cài đặt các extension còn thiếu)" if installed_any else ""),
        "extensions": req.extensions
    }

def get_safe_fpm_socket_owner(isolated_user: str) -> tuple[str, str]:
    """
    Xác định an toàn user/group sở hữu socket PHP-FPM.
    Tránh lỗi 'cannot get uid for user www-data' trên RHEL/AlmaLinux/CentOS
    nơi user www-data không tồn tại trong /etc/passwd.
    """
    if platform.system() != "Linux":
        return ("www-data", "www-data")

    try:
        import pwd
        # Thứ tự ưu tiên người dùng web server: www-data (Debian/Ubuntu) -> nginx (RHEL/Alma) -> apache -> isolated_user
        for cand in ["www-data", "nginx", "apache"]:
            try:
                pwd.getpwnam(cand)
                return (cand, cand)
            except KeyError:
                continue
        if isolated_user:
            try:
                pwd.getpwnam(isolated_user)
                return (isolated_user, isolated_user)
            except KeyError:
                pass
    except Exception:
        pass

    return ("nobody", "nobody")

def sanitize_fpm_config_content(content: str, isolated_user: str) -> str:
    """Tự động thay thế listen.owner/listen.group nếu trỏ đến user/group không tồn tại trên hệ thống (như www-data trên AlmaLinux)"""
    safe_u, safe_g = get_safe_fpm_socket_owner(isolated_user)
    if platform.system() == "Linux":
        try:
            import pwd
            for m in re.finditer(r'^[ \t]*listen\.owner[ \t]*=[ \t]*([^\r\n#;]+)', content, re.MULTILINE):
                u = m.group(1).strip()
                try:
                    pwd.getpwnam(u)
                except KeyError:
                    content = content.replace(m.group(0), f"listen.owner = {safe_u}")
            for m in re.finditer(r'^[ \t]*listen\.group[ \t]*=[ \t]*([^\r\n#;]+)', content, re.MULTILINE):
                g = m.group(1).strip()
                try:
                    import grp
                    grp.getgrnam(g)
                except (KeyError, Exception):
                    content = content.replace(m.group(0), f"listen.group = {safe_g}")
        except Exception:
            if safe_u != "www-data":
                content = re.sub(r'^[ \t]*listen\.owner[ \t]*=[ \t]*www-data', f'listen.owner = {safe_u}', content, flags=re.MULTILINE)
                content = re.sub(r'^[ \t]*listen\.group[ \t]*=[ \t]*www-data', f'listen.group = {safe_g}', content, flags=re.MULTILINE)
    return content

def get_fpm_pool_template() -> str:
    """Tải nội dung file template php_fpm_pool.tpl từ hệ thống hoặc thư mục mã nguồn"""
    tpl_paths = [
        f"{PRESSPANEL_BASE}/templates/vhost_nginx/php_fpm_pool.tpl",
        "/opt/presspanel/templates/vhost_nginx/php_fpm_pool.tpl",
        os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../templates/vhost_nginx/php_fpm_pool.tpl")),
        os.path.join(os.getcwd(), "templates", "vhost_nginx", "php_fpm_pool.tpl")
    ]
    for p in tpl_paths:
        if os.path.exists(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    c = f.read().strip()
                    if c:
                        return c
            except Exception:
                pass
    return ""

def render_fpm_pool_config(params: dict) -> str:
    """Render cấu hình PHP-FPM standalone pool từ file template php_fpm_pool.tpl"""
    tpl = get_fpm_pool_template()
    if not tpl:
        tpl = """; PressPanel PHP-FPM Standalone Master & Pool Configuration
[global]
pid = {{PID_FILE}}
error_log = {{ERROR_LOG}}
log_level = {{LOG_LEVEL}}
daemonize = no

[{{USERNAME}}]
user = {{USERNAME}}
group = {{FPM_GRP}}

listen = {{SOCK_FILE}}
listen.owner = {{WORKER_USER}}
listen.group = {{WORKER_GRP}}
listen.mode = {{LISTEN_MODE}}
listen.backlog = {{LISTEN_BACKLOG}}

{{PM_DIRECTIVES}}

request_terminate_timeout = {{REQUEST_TERMINATE_TIMEOUT}}
request_slowlog_timeout = {{REQUEST_SLOWLOG_TIMEOUT}}
slowlog = {{SLOWLOG}}
catch_workers_output = {{CATCH_WORKERS_OUTPUT}}
decorate_workers_output = {{DECORATE_WORKERS_OUTPUT}}
clear_env = {{CLEAR_ENV}}

pm.status_path = {{PM_STATUS_PATH}}
ping.path = {{PING_PATH}}
ping.response = {{PING_RESPONSE}}

rlimit_files = {{RLIMIT_FILES}}
rlimit_core = {{RLIMIT_CORE}}

php_admin_value[open_basedir] = {{PHP_OPEN_BASEDIR}}
php_admin_value[upload_tmp_dir] = /home/{{USERNAME}}/.tmp
php_admin_value[session.save_path] = /home/{{USERNAME}}/.sessions
php_admin_value[disable_functions] = {{PHP_DISABLE_FUNCTIONS}}
php_admin_flag[log_errors] = on
php_admin_value[error_log] = /home/{{USERNAME}}/logs/php-fpm.error.log
{{CUSTOM_DIRECTIVES}}
{{EXT_CONFIG}}"""

    content = tpl
    for k, v in params.items():
        placeholder = f"{{{{{k}}}}}"
        content = content.replace(placeholder, str(v) if v is not None else "")
    return content

def get_ols_extprocessor_template() -> str:
    """Tải nội dung file template extprocessor.tpl từ hệ thống hoặc thư mục mã nguồn"""
    tpl_paths = [
        f"{PRESSPANEL_BASE}/templates/vhost_ols/extprocessor.tpl",
        "/opt/presspanel/templates/vhost_ols/extprocessor.tpl",
        os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../templates/vhost_ols/extprocessor.tpl")),
        os.path.join(os.getcwd(), "templates", "vhost_ols", "extprocessor.tpl")
    ]
    for p in tpl_paths:
        if os.path.exists(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    c = f.read().strip()
                    if c:
                        return c
            except Exception:
                pass
    return ""

def render_ols_extprocessor_config(params: dict) -> str:
    """Render khối extprocessor OpenLiteSpeed từ file template extprocessor.tpl"""
    tpl = get_ols_extprocessor_template()
    if not tpl:
        tpl = """extprocessor lsphp_{{USERNAME}} {
  type                    lsapi
  address                 uds://tmp/lshttpd/lsphp_{{USERNAME}}.sock
  maxConns                {{MAX_CONNS}}
{{ENV_BLOCK}}
  initTimeout             {{INIT_TIMEOUT}}
  retryTimeout            {{RETRY_TIMEOUT}}
  persistConn             {{PERSIST_CONN}}{{KEEPALIVE_LINE}}
  respBuffer              {{RESP_BUFFER}}
  autoStart               {{AUTO_START}}
  path                    {{LSPHP_BIN}}
  backlog                 {{BACKLOG}}
  instances               {{INSTANCES}}
  runOn                   {{RUN_ON}}
  extUser                 {{EXT_USER}}
  extGroup                {{EXT_GROUP}}{{UMASK_LINE}}{{MAX_IDLE_LINE}}
  priority                {{PRIORITY}}
  memSoftLimit            {{MEM_SOFT_LIMIT}}
  memHardLimit            {{MEM_HARD_LIMIT}}
  procSoftLimit           {{PROC_SOFT_LIMIT}}
  procHardLimit           {{PROC_HARD_LIMIT}}{{NOTES_LINE}}
}"""

    content = tpl
    for k, v in params.items():
        placeholder = f"{{{{{k}}}}}"
        content = content.replace(placeholder, str(v) if v is not None else "")
    return content

class DomainFpmSettingsUpdate(BaseModel):
    mode: str = "form"  # "form" or "raw"
    pm: Optional[str] = "dynamic"
    pm_max_children: Optional[int] = 10
    pm_start_servers: Optional[int] = 2
    pm_min_spare_servers: Optional[int] = 1
    pm_max_spare_servers: Optional[int] = 3
    pm_process_idle_timeout: Optional[str] = "10s"
    pm_max_requests: Optional[int] = 500
    pm_status_path: Optional[str] = ""
    ping_path: Optional[str] = ""
    ping_response: Optional[str] = "pong"
    request_terminate_timeout: Optional[str] = "0s"
    request_slowlog_timeout: Optional[str] = "0s"
    slowlog: Optional[str] = ""
    catch_workers_output: Optional[str] = "yes"
    decorate_workers_output: Optional[str] = "no"
    clear_env: Optional[str] = "no"
    listen_backlog: Optional[int] = 511
    listen_mode: Optional[str] = "0666"
    rlimit_files: Optional[int] = 65535
    rlimit_core: Optional[str] = "0"
    php_memory_limit: Optional[str] = "512M"
    php_max_execution_time: Optional[int] = 300
    php_upload_max_filesize: Optional[str] = "128M"
    php_post_max_size: Optional[str] = "128M"
    php_open_basedir: Optional[str] = None
    php_disable_functions: Optional[str] = None
    custom_directives: Optional[str] = ""
    raw_config: Optional[str] = None

class DomainFpmControlRequest(BaseModel):
    action: str  # "start", "stop", "restart", "reload"

class DomainLsapiSettingsUpdate(BaseModel):
    mode: str = "form"  # "form" or "raw"
    lsapi_mode: Optional[str] = "avoid_fork"  # "avoid_fork" or "ondemand"
    lsapi_children: Optional[int] = 10
    lsapi_avoid_fork: Optional[str] = "1"
    max_conns: Optional[int] = 10
    max_requests: Optional[int] = 1000
    init_timeout: Optional[int] = 60
    retry_timeout: Optional[int] = 0
    persist_conn: Optional[int] = 1
    pc_keep_alive_timeout: Optional[int] = -1
    resp_buffer: Optional[int] = 0
    auto_start: Optional[int] = 1
    path: Optional[str] = None
    backlog: Optional[int] = 100
    instances: Optional[int] = 1
    ext_user: Optional[str] = None
    ext_group: Optional[str] = None
    umask: Optional[str] = ""
    run_on: Optional[int] = 1
    max_idle_time: Optional[int] = -1
    priority: Optional[int] = 0
    mem_soft_limit: Optional[str] = "1024M"
    mem_hard_limit: Optional[str] = "2048M"
    proc_soft_limit: Optional[int] = 200
    proc_hard_limit: Optional[int] = 300
    env_custom: Optional[str] = ""
    php_disable_functions: Optional[str] = "exec,passthru,shell_exec,system,proc_open,popen,parse_ini_file,show_source"
    notes: Optional[str] = ""
    raw_config: Optional[str] = None

class DomainLsapiControlRequest(BaseModel):
    action: str  # "restart", "reload"

@router.get("/{domain_id}/fpm-service")
async def get_domain_fpm_service(
    domain_id: int,
    current_user: dict = Depends(get_current_user)
):
    """Lấy thông tin và trạng thái PHP-FPM Service độc lập của website (Nginx)"""
    db = await get_db_connection()
    await _ensure_domain_resource_columns(db)
    cursor = await db.execute("""
        SELECT d.id, d.domain_name, d.webserver, d.php_version, d.user_id, d.php_ini_json, d.runtime_config_json, d.php_disable_functions, u.username as owner_username, u.parent_id
        FROM domains d
        JOIN users u ON d.user_id = u.id
        WHERE d.id = ?
    """, (domain_id,))
    domain = await cursor.fetchone()
    await db.close()

    if not domain:
        raise HTTPException(status_code=404, detail="Không tìm thấy website này")

    if current_user["role"] != "admin":
        if current_user.get("web_domain_id") or normalize_role(current_user.get("role")) == "application":
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")
        if current_user["id"] != domain["user_id"] and current_user["id"] != domain["parent_id"]:
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")

    clean_domain = domain["domain_name"]
    isolated_user = domain_to_linux_user(clean_domain)
    php_ver = str(domain["php_version"] or "8.2")
    service_name = f"presspanel-php{php_ver}-fpm@{isolated_user}.service"
    alt_service_name = f"wpc-php{php_ver}-fpm@{isolated_user}.service"
    conf_dir = f"/etc/php/{php_ver}/fpm/users"
    conf_path = f"{conf_dir}/{isolated_user}.conf"
    sock_path = f"/run/php/php{php_ver}-fpm-{isolated_user}.sock"
    pid_path = f"/run/php/php{php_ver}-fpm-{isolated_user}.pid"

    # Trạng thái service từ systemd
    status = "inactive"
    enabled = "unknown"
    pid = ""
    memory_mb = 0.0
    active_since = ""

    if platform.system() == "Linux":
        try:
            r_act = subprocess.run(["systemctl", "is-active", service_name], capture_output=True, text=True)
            status = r_act.stdout.strip()
            if status not in ["active", "activating"]:
                r_alt = subprocess.run(["systemctl", "is-active", alt_service_name], capture_output=True, text=True)
                if r_alt.stdout.strip() in ["active", "activating"]:
                    service_name = alt_service_name
                    status = r_alt.stdout.strip()
                elif not status:
                    status = r_alt.stdout.strip() or "inactive"

            r_en = subprocess.run(["systemctl", "is-enabled", service_name], capture_output=True, text=True)
            enabled = r_en.stdout.strip() or "disabled"

            r_show = subprocess.run(
                ["systemctl", "show", "-p", "MainPID", "-p", "ActiveEnterTimestamp", "-p", "MemoryCurrent", service_name],
                capture_output=True, text=True
            )
            for line in r_show.stdout.splitlines():
                if line.startswith("MainPID="):
                    val = line.split("=", 1)[1].strip()
                    if val and val != "0":
                        pid = val
                elif line.startswith("ActiveEnterTimestamp="):
                    active_since = line.split("=", 1)[1].strip()
                elif line.startswith("MemoryCurrent="):
                    val = line.split("=", 1)[1].strip()
                    if val.isdigit() and int(val) > 0:
                        memory_mb = round(int(val) / (1024 * 1024), 2)
        except Exception:
            pass

    # Đọc cấu hình pool nếu có
    settings = {
        "pm": "dynamic",
        "pm_max_children": 10,
        "pm_start_servers": 2,
        "pm_min_spare_servers": 1,
        "pm_max_spare_servers": 3,
        "pm_process_idle_timeout": "10s",
        "pm_max_requests": 500,
        "pm_status_path": f"/status-{isolated_user}",
        "ping_path": f"/ping-{isolated_user}",
        "ping_response": "pong",
        "request_terminate_timeout": "0s",
        "request_slowlog_timeout": "0s",
        "slowlog": f"/home/{isolated_user}/logs/php-fpm.slow.log",
        "catch_workers_output": "yes",
        "decorate_workers_output": "no",
        "clear_env": "no",
        "listen_backlog": 511,
        "listen_mode": "0666",
        "rlimit_files": 65535,
        "rlimit_core": "0",
        "php_memory_limit": "512M",
        "php_max_execution_time": 300,
        "php_upload_max_filesize": "128M",
        "php_post_max_size": "128M",
        "php_open_basedir": f"/home/{isolated_user}/:/tmp/:/var/tmp/",
        "php_disable_functions": "exec,passthru,shell_exec,system,proc_open,popen,parse_ini_file,show_source",
        "custom_directives": ""
    }
    raw_config = ""
    sock_owner, sock_group = get_safe_fpm_socket_owner(isolated_user)

    content_fpm = read_file_privileged(conf_path)
    if content_fpm:
        raw_config = sanitize_fpm_config_content(content_fpm, isolated_user)
        custom_lines = []
        for line in raw_config.splitlines():
            line = line.strip()
            if not line or line.startswith(";") or line.startswith("#"):
                continue
            if "=" in line:
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k == "pm":
                    settings["pm"] = v
                elif k == "pm.max_children" and v.isdigit():
                    settings["pm_max_children"] = int(v)
                elif k == "pm.start_servers" and v.isdigit():
                    settings["pm_start_servers"] = int(v)
                elif k == "pm.min_spare_servers" and v.isdigit():
                    settings["pm_min_spare_servers"] = int(v)
                elif k == "pm.max_spare_servers" and v.isdigit():
                    settings["pm_max_spare_servers"] = int(v)
                elif k == "pm.process_idle_timeout":
                    settings["pm_process_idle_timeout"] = v
                elif k == "pm.max_requests" and v.isdigit():
                    settings["pm_max_requests"] = int(v)
                elif k == "pm.status_path":
                    settings["pm_status_path"] = v
                elif k == "ping.path":
                    settings["ping_path"] = v
                elif k == "ping.response":
                    settings["ping_response"] = v
                elif k == "request_terminate_timeout":
                    settings["request_terminate_timeout"] = v
                elif k == "request_slowlog_timeout":
                    settings["request_slowlog_timeout"] = v
                elif k == "slowlog":
                    settings["slowlog"] = v
                elif k == "catch_workers_output":
                    settings["catch_workers_output"] = v.lower()
                elif k == "decorate_workers_output":
                    settings["decorate_workers_output"] = v.lower()
                elif k == "clear_env":
                    settings["clear_env"] = v.lower()
                elif k == "listen.backlog" and (v.isdigit() or v.startswith("-")):
                    settings["listen_backlog"] = int(v)
                elif k == "listen.mode":
                    settings["listen_mode"] = v
                elif k == "rlimit_files" and v.isdigit():
                    settings["rlimit_files"] = int(v)
                elif k == "rlimit_core":
                    settings["rlimit_core"] = v
                elif k == "php_admin_value[memory_limit]":
                    settings["php_memory_limit"] = v
                elif k == "php_admin_value[max_execution_time]" and v.isdigit():
                    settings["php_max_execution_time"] = int(v)
                elif k == "php_admin_value[upload_max_filesize]":
                    settings["php_upload_max_filesize"] = v
                elif k == "php_admin_value[post_max_size]":
                    settings["php_post_max_size"] = v
                elif k == "php_admin_value[open_basedir]":
                    settings["php_open_basedir"] = v
                elif k == "php_admin_value[disable_functions]":
                    settings["php_disable_functions"] = v
                elif not any(k.startswith(p) for p in ["user", "group", "listen", "pid", "error_log", "log_level", "daemonize", "php_admin_value[upload_tmp_dir]", "php_admin_value[session.save_path]", "php_admin_flag[log_errors]", "php_admin_value[error_log]"]):
                    custom_lines.append(f"{k} = {v}")
        if custom_lines:
            settings["custom_directives"] = "\n".join(custom_lines)
    else:
        # Sử dụng template chuẩn từ templates/vhost_nginx/php_fpm_pool.tpl
        default_params = {
            "PID_FILE": pid_path,
            "ERROR_LOG": f"/var/log/php{php_ver}-fpm-{isolated_user}.log",
            "LOG_LEVEL": "notice",
            "PHP_VER": php_ver,
            "USERNAME": isolated_user,
            "FPM_GRP": isolated_user,
            "SOCK_FILE": sock_path,
            "WORKER_USER": sock_owner,
            "WORKER_GRP": sock_group,
            "LISTEN_MODE": "0666",
            "LISTEN_BACKLOG": "511",
            "PM_DIRECTIVES": (
                "pm = ondemand\npm.max_children = 10\npm.process_idle_timeout = 60s\npm.max_requests = 200"
                if isolated_user in ("phpmyadmin", "roundcube", "webmail")
                else "pm = dynamic\npm.max_children = 10\npm.start_servers = 1\npm.min_spare_servers = 1\npm.max_spare_servers = 1\npm.process_idle_timeout = 60s\npm.max_requests = 200"
            ),
            "REQUEST_TERMINATE_TIMEOUT": "0s",
            "REQUEST_SLOWLOG_TIMEOUT": "0s",
            "SLOWLOG": f"/home/{isolated_user}/logs/php-fpm.slow.log",
            "CATCH_WORKERS_OUTPUT": "yes",
            "DECORATE_WORKERS_OUTPUT": "no",
            "CLEAR_ENV": "no",
            "PM_STATUS_PATH": f"/status-{isolated_user}",
            "PING_PATH": f"/ping-{isolated_user}",
            "PING_RESPONSE": "pong",
            "RLIMIT_FILES": "65535",
            "RLIMIT_CORE": "0",
            "PHP_OPEN_BASEDIR": f"/home/{isolated_user}/:/tmp/:/var/tmp/",
            "PHP_DISABLE_FUNCTIONS": "exec,passthru,shell_exec,system,proc_open,popen,parse_ini_file,show_source",
            "PHP_MEMORY_LIMIT": "512M",
            "PHP_MAX_EXECUTION_TIME": "300",
            "PHP_UPLOAD_MAX_FILESIZE": "128M",
            "PHP_POST_MAX_SIZE": "128M",
            "CUSTOM_DIRECTIVES": "",
            "EXT_CONFIG": ""
        }
        raw_config = render_fpm_pool_config(default_params)

    _merge_domain_json_col(domain, "runtime_config_json", settings)
    if "php_disable_functions" in domain.keys() and domain["php_disable_functions"] is not None:
        settings["php_disable_functions"] = domain["php_disable_functions"]

    return {
        "status": "success",
        "domain_name": clean_domain,
        "user": isolated_user,
        "php_version": php_ver,
        "service_name": service_name,
        "service_status": status,
        "service_enabled": enabled,
        "pid": pid,
        "memory_mb": memory_mb,
        "active_since": active_since,
        "conf_path": conf_path,
        "sock_path": sock_path,
        "sock_exists": check_file_exists_privileged(sock_path),
        "settings": settings,
        "raw_config": raw_config
    }

@router.post("/{domain_id}/fpm-service")
async def save_domain_fpm_service(
    domain_id: int,
    req: DomainFpmSettingsUpdate,
    current_user: dict = Depends(get_current_user)
):
    """Lưu cấu hình và tự động reload PHP-FPM Service của website"""
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Chỉ Admin mới có quyền chỉnh sửa cấu hình PHP-FPM Pool")
    db = await get_db_connection()
    cursor = await db.execute("""
        SELECT d.id, d.domain_name, d.webserver, d.php_version, d.user_id, d.php_extensions, u.username as owner_username, u.parent_id
        FROM domains d
        JOIN users u ON d.user_id = u.id
        WHERE d.id = ?
    """, (domain_id,))
    domain = await cursor.fetchone()
    await db.close()

    if not domain:
        raise HTTPException(status_code=404, detail="Không tìm thấy website này")

    if current_user["role"] != "admin":
        if current_user.get("web_domain_id") or normalize_role(current_user.get("role")) == "application":
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")
        if current_user["id"] != domain["user_id"] and current_user["id"] != domain["parent_id"]:
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")

    clean_domain = domain["domain_name"]
    isolated_user = domain_to_linux_user(clean_domain)
    php_ver = str(domain["php_version"] or "8.2")
    service_name = f"presspanel-php{php_ver}-fpm@{isolated_user}.service"
    conf_dir = f"/etc/php/{php_ver}/fpm/users"
    conf_path = f"{conf_dir}/{isolated_user}.conf"
    sock_path = f"/run/php/php{php_ver}-fpm-{isolated_user}.sock"
    pid_path = f"/run/php/php{php_ver}-fpm-{isolated_user}.pid"

    os.makedirs(conf_dir, exist_ok=True)
    sock_owner, sock_group = get_safe_fpm_socket_owner(isolated_user)

    if req.mode == "raw" and req.raw_config:
        content = req.raw_config
    else:
        # Sinh nội dung từ form với socket owner an toàn đã nhận diện theo OS
        pm_mode = req.pm if req.pm in ["dynamic", "ondemand", "static"] else "dynamic"
        max_ch = max(1, min(200, int(req.pm_max_children or 10)))
        start_s = max(1, min(max_ch, int(req.pm_start_servers or 2)))
        min_s = max(1, min(start_s, int(req.pm_min_spare_servers or 1)))
        max_s = max(min_s, min(max_ch, int(req.pm_max_spare_servers or 3)))
        idle_timeout = re.sub(r"[\r\n]", "", str(req.pm_process_idle_timeout or "10s").strip())
        max_req = max(0, int(req.pm_max_requests or 500))
        timeout = re.sub(r"[\r\n]", "", str(req.request_terminate_timeout or "0s").strip())
        slowlog_timeout = re.sub(r"[\r\n]", "", str(req.request_slowlog_timeout or "0s").strip())
        slow_log_path = re.sub(r"[\r\n]", "", (req.slowlog or f"/home/{isolated_user}/logs/php-fpm.slow.log").strip())
        catch_workers = "yes" if req.catch_workers_output != "no" else "no"
        decorate_workers = "yes" if req.decorate_workers_output == "yes" else "no"
        clear_env = "yes" if req.clear_env == "yes" else "no"

        status_path = re.sub(r"[\r\n]", "", (req.pm_status_path or f"/status-{isolated_user}").strip())
        if status_path and not status_path.startswith("/"):
            status_path = "/" + status_path

        ping_p = re.sub(r"[\r\n]", "", (req.ping_path or f"/ping-{isolated_user}").strip())
        if ping_p and not ping_p.startswith("/"):
            ping_p = "/" + ping_p
        ping_resp = re.sub(r"[\r\n]", "", (req.ping_response or "pong").strip())

        listen_backlog_v = int(req.listen_backlog or 511)
        listen_mode_v = re.sub(r"[^0-7]", "", (req.listen_mode or "0666").strip()) or "0666"
        rlimit_files_v = int(req.rlimit_files or 65535)
        rlimit_core_v = re.sub(r"[\r\n]", "", str(req.rlimit_core or "0").strip())

        mem_limit_v = re.sub(r"[\r\n]", "", str(req.php_memory_limit or "512M").strip())
        max_exec_v = int(req.php_max_execution_time or 300)
        upload_max_v = re.sub(r"[\r\n]", "", str(req.php_upload_max_filesize or "128M").strip())
        post_max_v = re.sub(r"[\r\n]", "", str(req.php_post_max_size or "128M").strip())
        open_basedir_v = re.sub(r"[\r\n]", "", (req.php_open_basedir or f"/home/{isolated_user}/:/tmp/:/var/tmp/").strip())
        if req.php_disable_functions is not None:
            disable_funcs_v = re.sub(r"[\r\n]", "", req.php_disable_functions.strip())
        else:
            disable_funcs_v = "exec,passthru,shell_exec,system,proc_open,popen,parse_ini_file,show_source"

        custom_block = ""
        if req.custom_directives and req.custom_directives.strip():
            custom_block = f"\n; Custom User Directives\n{req.custom_directives.strip()}\n"

        ext_fpm_block = ""
        if domain["php_extensions"]:
            try:
                ext_dict = json.loads(domain["php_extensions"])
                op_on = ext_dict.get("opcache", True)
                xd_on = ext_dict.get("xdebug", False)
                rd_on = ext_dict.get("redis", True)
                im_on = ext_dict.get("imagick", True)
                sp_on = ext_dict.get("soap", False)
                mc_on = ext_dict.get("memcached", False)
                it_on = ext_dict.get("intl", True)
                zp_on = ext_dict.get("zip", True)

                dis_classes = []
                if not rd_on:
                    dis_classes.extend(["Redis", "RedisCluster", "RedisSentinel", "RedisException"])
                if not im_on:
                    dis_classes.extend(["Imagick", "ImagickDraw", "ImagickPixel"])
                if not sp_on:
                    dis_classes.extend(["SoapClient", "SoapServer", "SoapFault"])
                if not mc_on:
                    dis_classes.extend(["Memcached", "Memcache"])
                if not it_on:
                    dis_classes.extend(["Collator", "NumberFormatter", "Locale", "Normalizer", "MessageFormatter", "IntlDateFormatter", "ResourceBundle", "Transliterator"])
                if not zp_on:
                    dis_classes.append("ZipArchive")

                ext_fpm_lines = [
                    "\n; --- WPC PHP EXTENSIONS CONFIGURATION ---",
                    f"php_admin_flag[opcache.enable] = {'on' if op_on else 'off'}",
                    f"php_admin_value[xdebug.mode] = {'develop,debug' if xd_on else 'off'}"
                ]
                if dis_classes:
                    ext_fpm_lines.append(f'php_admin_value[disable_classes] = "{",".join(dis_classes)}"')
                else:
                    ext_fpm_lines.append('php_admin_value[disable_classes] = ""')

                if rd_on:
                    ext_fpm_lines.append("php_admin_value[redis.session.locking_enabled] = 1")

                ext_fpm_lines.append("; --- END WPC PHP EXTENSIONS CONFIGURATION ---")
                ext_fpm_block = "\n".join(ext_fpm_lines)
            except Exception:
                pass

        if pm_mode == "ondemand":
            pm_directives = f"""pm = ondemand
pm.max_children = {max_ch}
pm.process_idle_timeout = {idle_timeout}
pm.max_requests = {max_req}"""
        elif pm_mode == "static":
            pm_directives = f"""pm = static
pm.max_children = {max_ch}
pm.max_requests = {max_req}"""
        else:
            pm_directives = f"""pm = dynamic
pm.max_children = {max_ch}
pm.start_servers = {start_s}
pm.min_spare_servers = {min_s}
pm.max_spare_servers = {max_s}
pm.max_requests = {max_req}"""

        fpm_params = {
            "PID_FILE": pid_path,
            "ERROR_LOG": f"/var/log/php{php_ver}-fpm-{isolated_user}.log",
            "LOG_LEVEL": "notice",
            "PHP_VER": php_ver,
            "USERNAME": isolated_user,
            "FPM_GRP": isolated_user,
            "SOCK_FILE": sock_path,
            "WORKER_USER": sock_owner,
            "WORKER_GRP": sock_group,
            "LISTEN_MODE": listen_mode_v,
            "LISTEN_BACKLOG": str(listen_backlog_v),
            "PM_DIRECTIVES": pm_directives,
            "REQUEST_TERMINATE_TIMEOUT": timeout,
            "REQUEST_SLOWLOG_TIMEOUT": slowlog_timeout,
            "SLOWLOG": slow_log_path,
            "CATCH_WORKERS_OUTPUT": catch_workers,
            "DECORATE_WORKERS_OUTPUT": decorate_workers,
            "CLEAR_ENV": clear_env,
            "PM_STATUS_PATH": status_path,
            "PING_PATH": ping_p,
            "PING_RESPONSE": ping_resp,
            "RLIMIT_FILES": str(rlimit_files_v),
            "RLIMIT_CORE": str(rlimit_core_v),
            "PHP_OPEN_BASEDIR": open_basedir_v,
            "PHP_DISABLE_FUNCTIONS": disable_funcs_v,
            "PHP_MEMORY_LIMIT": mem_limit_v,
            "PHP_MAX_EXECUTION_TIME": str(max_exec_v),
            "PHP_UPLOAD_MAX_FILESIZE": upload_max_v,
            "PHP_POST_MAX_SIZE": post_max_v,
            "CUSTOM_DIRECTIVES": custom_block,
            "EXT_CONFIG": ext_fpm_block
        }
        content = render_fpm_pool_config(fpm_params)

    # Luôn kiểm tra khử lỗi listen.owner/listen.group không tồn tại (như www-data trên AlmaLinux)
    content = sanitize_fpm_config_content(content, isolated_user)
    if php_ver in ("5.6", "7.0", "7.1", "7.2"):
        content = re.sub(r'(?m)^[ \t;]*decorate_workers_output[ \t]*=[^\r\n]*\r?\n?', '', content)

    # Ghi file cấu hình an toàn qua sudo/python
    try:
        tmp_conf = f"/tmp/presspanel_fpm_{isolated_user}_{int(time.time())}.conf"
        with open(tmp_conf, "w", encoding="utf-8") as f:
            f.write(content)
        subprocess.run(["sudo", "mv", tmp_conf, conf_path], check=False)
        subprocess.run(["sudo", "chmod", "644", conf_path], check=False)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Không thể ghi file cấu hình FPM: {str(e)}")

    # Đảm bảo restart service để phục hồi ngay lập tức kể cả khi service đang ở trạng thái failed
    if platform.system() == "Linux":
        try:
            subprocess.run(
                ["sudo", f"{PRESSPANEL_BASE}/scripts/php_fpm_service.sh", "restart", isolated_user, php_ver],
                check=False
            )
        except Exception:
            pass

    await _save_domain_json_col(domain_id, "runtime_config_json", req.dict())
    if req.php_disable_functions is not None:
        try:
            db_df = await get_db_connection()
            await _ensure_domain_resource_columns(db_df)
            await db_df.execute("UPDATE domains SET php_disable_functions = ? WHERE id = ?", (req.php_disable_functions.strip(), domain_id))
            await db_df.commit()
            await db_df.close()
        except Exception:
            pass

    return {
        "status": "success",
        "message": f"Đã lưu cấu hình và tự động khởi động lại dịch vụ {service_name} thành công!"
    }

@router.post("/{domain_id}/fpm-service/reset")
async def reset_domain_fpm_service(
    domain_id: int,
    current_user: dict = Depends(get_current_user)
):
    """Khôi phục cấu hình PHP-FPM của website về mặc định của hệ thống"""
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Chỉ Admin mới có quyền khôi phục cấu hình PHP-FPM Pool")
    db = await get_db_connection()
    cursor = await db.execute("""
        SELECT d.id, d.domain_name, d.webserver, d.php_version, d.user_id, u.username as owner_username, u.parent_id
        FROM domains d
        JOIN users u ON d.user_id = u.id
        WHERE d.id = ?
    """, (domain_id,))
    domain = await cursor.fetchone()
    await db.close()

    if not domain:
        raise HTTPException(status_code=404, detail="Không tìm thấy website này")

    if current_user["role"] != "admin":
        if current_user.get("web_domain_id") or normalize_role(current_user.get("role")) == "application":
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")
        if current_user["id"] != domain["user_id"] and current_user["id"] != domain["parent_id"]:
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")

    clean_domain = domain["domain_name"]
    isolated_user = domain_to_linux_user(clean_domain)
    php_ver = str(domain["php_version"] or "8.2")
    service_name = f"presspanel-php{php_ver}-fpm@{isolated_user}.service"
    conf_dir = f"/etc/php/{php_ver}/fpm/users"
    conf_path = f"{conf_dir}/{isolated_user}.conf"

    if platform.system() == "Linux":
        try:
            # Tái tạo sạch cấu hình mặc định an toàn cho OS hiện tại qua script
            subprocess.run(
                ["sudo", f"{PRESSPANEL_BASE}/scripts/php_fpm_service.sh", "create", isolated_user, php_ver],
                check=False
            )
            subprocess.run(
                ["sudo", f"{PRESSPANEL_BASE}/scripts/php_fpm_service.sh", "restart", isolated_user, php_ver],
                check=False
            )
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Lỗi khi khôi phục dịch vụ PHP-FPM: {str(e)}")
    else:
        # Dev Windows simulation
        sock_owner, sock_group = get_safe_fpm_socket_owner(isolated_user)
        sock_path = f"/run/php/php{php_ver}-fpm-{isolated_user}.sock"
        pid_path = f"/run/php/php{php_ver}-fpm-{isolated_user}.pid"
        os.makedirs(conf_dir, exist_ok=True)
        default_content = f"""; PressPanel PHP-FPM Pool Configuration
[global]
pid = {pid_path}
error_log = /var/log/php{php_ver}-fpm-{isolated_user}.log
log_level = notice
daemonize = no

[{isolated_user}]
user = {isolated_user}
group = {isolated_user}
listen = {sock_path}
listen.owner = {sock_owner}
listen.group = {sock_group}
listen.mode = 0666

pm = dynamic
pm.max_children = 10
pm.start_servers = 1
pm.min_spare_servers = 1
pm.max_spare_servers = 1
pm.max_requests = 200
request_terminate_timeout = 0s

pm.status_path = /status-{isolated_user}
ping.path = /ping-{isolated_user}

php_admin_value[open_basedir] = /home/{isolated_user}/:/tmp/:/var/tmp/
php_admin_value[upload_tmp_dir] = /home/{isolated_user}/.tmp
php_admin_value[session.save_path] = /home/{isolated_user}/.sessions
php_admin_value[disable_functions] = exec,passthru,shell_exec,system,proc_open,popen,parse_ini_file,show_source
php_admin_flag[log_errors] = on
php_admin_value[error_log] = /home/{isolated_user}/logs/php-fpm.error.log
"""
        with open(conf_path, "w", encoding="utf-8") as f:
            f.write(default_content)

    return {
        "status": "success",
        "message": f"Đã khôi phục cấu hình PHP-FPM của website {clean_domain} về mặc định hệ thống thành công!"
    }

@router.post("/{domain_id}/fpm-service/control")
async def control_domain_fpm_service(
    domain_id: int,
    req: DomainFpmControlRequest,
    current_user: dict = Depends(get_current_user)
):
    """Điều khiển dịch vụ PHP-FPM của website: start, stop, restart, reload"""
    if req.action not in ["start", "stop", "restart", "reload"]:
        raise HTTPException(status_code=400, detail="Thao tác không hợp lệ. Chọn start, stop, restart hoặc reload")

    db = await get_db_connection()
    cursor = await db.execute("""
        SELECT d.id, d.domain_name, d.webserver, d.php_version, d.user_id, u.username as owner_username, u.parent_id
        FROM domains d
        JOIN users u ON d.user_id = u.id
        WHERE d.id = ?
    """, (domain_id,))
    domain = await cursor.fetchone()
    await db.close()

    if not domain:
        raise HTTPException(status_code=404, detail="Không tìm thấy website này")

    if current_user["role"] != "admin":
        if current_user.get("web_domain_id") or normalize_role(current_user.get("role")) == "application":
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")
        if current_user["id"] != domain["user_id"] and current_user["id"] != domain["parent_id"]:
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")

    clean_domain = domain["domain_name"]
    isolated_user = domain_to_linux_user(clean_domain)
    php_ver = str(domain["php_version"] or "8.2")
    service_name = f"presspanel-php{php_ver}-fpm@{isolated_user}.service"
    alt_service_name = f"wpc-php{php_ver}-fpm@{isolated_user}.service"

    if platform.system() == "Linux":
        try:
            subprocess.run(
                ["sudo", f"{PRESSPANEL_BASE}/scripts/php_fpm_service.sh", req.action, isolated_user, php_ver],
                check=False
            )
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Lỗi thực thi lệnh {req.action}: {str(e)}")

    # Lấy trạng thái mới
    new_status = "inactive"
    if platform.system() == "Linux":
        try:
            r = subprocess.run(["systemctl", "is-active", service_name], capture_output=True, text=True)
            if r.returncode != 0:
                r = subprocess.run(["systemctl", "is-active", alt_service_name], capture_output=True, text=True)
            new_status = r.stdout.strip() or "inactive"
        except Exception:
            pass

    action_vn = {
        "start": "khởi chạy",
        "stop": "dừng",
        "restart": "khởi động lại",
        "reload": "nạp lại cấu hình"
    }.get(req.action, req.action)

    return {
        "status": "success",
        "message": f"Đã {action_vn} dịch vụ {service_name} thành công!",
        "service_status": new_status
    }

# =========================================================================
# OPENLITESPEED LSAPI PROCESS MANAGER ENDPOINTS (LSAPI_CHILDREN, AVOID_FORK)
# =========================================================================
@router.get("/{domain_id}/lsapi-service")
async def get_domain_lsapi_service(
    domain_id: int,
    current_user: dict = Depends(get_current_user)
):
    """Lấy thông tin và cấu hình LSAPI Process Manager (OpenLiteSpeed) của website"""
    db = await get_db_connection()
    await _ensure_domain_resource_columns(db)
    cursor = await db.execute("""
        SELECT d.id, d.domain_name, d.webserver, d.php_version, d.user_id, d.php_ini_json, d.runtime_config_json, d.php_disable_functions, u.username as owner_username, u.parent_id
        FROM domains d
        JOIN users u ON d.user_id = u.id
        WHERE d.id = ?
    """, (domain_id,))
    domain = await cursor.fetchone()
    await db.close()

    if not domain:
        raise HTTPException(status_code=404, detail="Không tìm thấy website này")

    if current_user["role"] != "admin":
        if current_user.get("web_domain_id") or normalize_role(current_user.get("role")) == "application":
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")
        if current_user["id"] != domain["user_id"] and current_user["id"] != domain["parent_id"]:
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")

    clean_domain = domain["domain_name"]
    isolated_user = domain_to_linux_user(clean_domain)
    php_ver = str(domain["php_version"] or "8.2").replace("php", "")
    if len(php_ver) == 2 and "." not in php_ver:
        php_ver = f"{php_ver[0]}.{php_ver[1]}"
    php_num = php_ver.replace(".", "")
    processor_name = f"lsphp_{isolated_user}"
    conf_dir = f"/usr/local/lsws/conf/vhosts/{clean_domain}"
    conf_path = f"{conf_dir}/vhconf.conf"
    sock_path = f"/tmp/lshttpd/lsphp_{isolated_user}.sock"

    status = "inactive"
    pid = ""
    memory_mb = 0.0

    if platform.system() == "Linux":
        try:
            r = subprocess.run(["pgrep", "-u", isolated_user, "-f", "lsphp"], capture_output=True, text=True)
            pids = [p.strip() for p in r.stdout.splitlines() if p.strip()]
            if pids:
                pid = pids[0]
                status = "active"
                r_mem = subprocess.run(["ps", "-u", isolated_user, "-o", "rss,cmd"], capture_output=True, text=True)
                total_kb = 0
                for line in r_mem.stdout.splitlines():
                    if "lsphp" in line:
                        parts = line.strip().split()
                        if parts and parts[0].isdigit():
                            total_kb += int(parts[0])
                memory_mb = round(total_kb / 1024, 2)
            else:
                status = "idle" if check_file_exists_privileged(conf_path) else "inactive"
        except Exception:
            pass

    settings = {
        "name": f"lsphp_{isolated_user}",
        "address": f"uds://tmp/lshttpd/lsphp_{isolated_user}.sock",
        "notes": "",
        "lsapi_mode": "ondemand",
        "lsapi_children": os.cpu_count() or 2,
        "lsapi_avoid_fork": "0",
        "max_conns": os.cpu_count() or 2,
        "max_requests": 200,
        "init_timeout": 60,
        "retry_timeout": 0,
        "persist_conn": 1,
        "pc_keep_alive_timeout": -1,
        "resp_buffer": 0,
        "auto_start": 1,
        "path": f"/usr/local/lsws/lsphp{php_num}/bin/lsphp",
        "backlog": 100,
        "instances": 1,
        "ext_user": isolated_user,
        "ext_group": isolated_user,
        "umask": "",
        "run_on": 1,
        "max_idle_time": 60,
        "priority": 0,
        "mem_soft_limit": "512M",
        "mem_hard_limit": "1024M",
        "proc_soft_limit": 50,
        "proc_hard_limit": 100,
        "env_custom": "",
        "php_disable_functions": domain["php_disable_functions"] if ("php_disable_functions" in domain.keys() and domain["php_disable_functions"] is not None) else "exec,passthru,shell_exec,system,proc_open,popen,parse_ini_file,show_source"
    }
    raw_config = ""

    content = read_file_privileged(conf_path)
    if content:
        m_block = re.search(rf"(extprocessor\s+lsphp_{isolated_user}\s*\{{[\s\S]*?\n\}})", content)
        if m_block:
            raw_config = m_block.group(1)
            m_addr = re.search(r"address\s+([^\r\n]+)", raw_config)
            if m_addr:
                settings["address"] = m_addr.group(1).strip()
            m_notes = re.search(r"note(?:s)?\s+([^\r\n]+)", raw_config)
            if m_notes:
                settings["notes"] = m_notes.group(1).strip()
            m_mc = re.search(r"maxConns\s+(\d+)", raw_config)
            if m_mc:
                settings["max_conns"] = int(m_mc.group(1))

            custom_envs = []
            for env_m in re.finditer(r"env\s+([^\r\n]+)", raw_config):
                ev = env_m.group(1).strip()
                if ev.startswith("LSAPI_CHILDREN="):
                    val = ev.split("=", 1)[1]
                    if val.isdigit():
                        settings["lsapi_children"] = int(val)
                elif ev.startswith("LSAPI_AVOID_FORK="):
                    settings["lsapi_avoid_fork"] = ev.split("=", 1)[1].strip()
                    settings["lsapi_mode"] = "ondemand" if settings["lsapi_avoid_fork"] == "0" else "avoid_fork"
                elif ev.startswith("PHP_LSAPI_MAX_REQUESTS=") or ev.startswith("LSAPI_MAX_REQS="):
                    val = ev.split("=", 1)[1]
                    if val.isdigit():
                        settings["max_requests"] = int(val)
                else:
                    custom_envs.append(ev)
            if custom_envs:
                settings["env_custom"] = "\n".join(custom_envs)

            m_it = re.search(r"initTimeout\s+(\d+)", raw_config)
            if m_it:
                settings["init_timeout"] = int(m_it.group(1))
            m_rt = re.search(r"retryTimeout\s+(\d+)", raw_config)
            if m_rt:
                settings["retry_timeout"] = int(m_rt.group(1))
            m_pc = re.search(r"persistConn\s+(\d+)", raw_config)
            if m_pc:
                settings["persist_conn"] = int(m_pc.group(1))
            m_pckt = re.search(r"pcKeepAliveTimeout\s+(-?\d+)", raw_config)
            if m_pckt:
                settings["pc_keep_alive_timeout"] = int(m_pckt.group(1))
            m_rb = re.search(r"respBuffer\s+(\d+)", raw_config)
            if m_rb:
                settings["resp_buffer"] = int(m_rb.group(1))
            m_as = re.search(r"autoStart\s+(\d+)", raw_config)
            if m_as:
                settings["auto_start"] = int(m_as.group(1))
            m_path = re.search(r"path\s+([^\r\n]+)", raw_config)
            if m_path:
                settings["path"] = m_path.group(1).strip()
            m_bl = re.search(r"backlog\s+(\d+)", raw_config)
            if m_bl:
                settings["backlog"] = int(m_bl.group(1))
            m_in = re.search(r"instances\s+(\d+)", raw_config)
            if m_in:
                settings["instances"] = int(m_in.group(1))
            m_eu = re.search(r"extUser\s+([^\r\n]+)", raw_config)
            if m_eu:
                settings["ext_user"] = m_eu.group(1).strip()
            m_eg = re.search(r"extGroup\s+([^\r\n]+)", raw_config)
            if m_eg:
                settings["ext_group"] = m_eg.group(1).strip()
            m_um = re.search(r"umask\s+([^\r\n]+)", raw_config)
            if m_um:
                settings["umask"] = m_um.group(1).strip()
            m_ro = re.search(r"runOn\s+(\d+)", raw_config)
            if m_ro:
                settings["run_on"] = int(m_ro.group(1))
            m_mi = re.search(r"maxIdleTime\s+(-?\d+)", raw_config)
            if m_mi:
                settings["max_idle_time"] = int(m_mi.group(1))
            m_pr = re.search(r"priority\s+(-?\d+)", raw_config)
            if m_pr:
                settings["priority"] = int(m_pr.group(1))
            m_ms = re.search(r"memSoftLimit\s+([^\r\n]+)", raw_config)
            if m_ms:
                settings["mem_soft_limit"] = m_ms.group(1).strip()
            m_mh = re.search(r"memHardLimit\s+([^\r\n]+)", raw_config)
            if m_mh:
                settings["mem_hard_limit"] = m_mh.group(1).strip()
            m_ps = re.search(r"procSoftLimit\s+(\d+)", raw_config)
            if m_ps:
                settings["proc_soft_limit"] = int(m_ps.group(1))
            m_ph = re.search(r"procHardLimit\s+(\d+)", raw_config)
            if m_ph:
                settings["proc_hard_limit"] = int(m_ph.group(1))

    _merge_domain_json_col(domain, "runtime_config_json", settings)
    if "php_disable_functions" in domain.keys() and domain["php_disable_functions"] is not None:
        settings["php_disable_functions"] = domain["php_disable_functions"]

    return {
        "status": "success",
        "domain_name": clean_domain,
        "user": isolated_user,
        "php_version": php_ver,
        "processor_name": processor_name,
        "service_status": status,
        "pid": pid,
        "memory_mb": memory_mb,
        "conf_path": conf_path,
        "sock_path": sock_path,
        "sock_exists": check_file_exists_privileged(sock_path),
        "settings": settings,
        "raw_config": raw_config
    }

@router.post("/{domain_id}/lsapi-service")
async def save_domain_lsapi_service(
    domain_id: int,
    req: DomainLsapiSettingsUpdate,
    current_user: dict = Depends(get_current_user)
):
    """Lưu cấu hình và tự động reload OpenLiteSpeed LSAPI Processor của website"""
    db = await get_db_connection()
    cursor = await db.execute("""
        SELECT d.id, d.domain_name, d.webserver, d.php_version, d.user_id, u.username as owner_username, u.parent_id
        FROM domains d
        JOIN users u ON d.user_id = u.id
        WHERE d.id = ?
    """, (domain_id,))
    domain = await cursor.fetchone()
    await db.close()

    if not domain:
        raise HTTPException(status_code=404, detail="Không tìm thấy website này")

    if current_user["role"] != "admin":
        if current_user.get("web_domain_id") or normalize_role(current_user.get("role")) == "application":
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")
        if current_user["id"] != domain["user_id"] and current_user["id"] != domain["parent_id"]:
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")

    clean_domain = domain["domain_name"]
    isolated_user = domain_to_linux_user(clean_domain)
    php_ver = str(domain["php_version"] or "8.2")
    php_num = php_ver.replace(".", "")
    conf_dir = f"/usr/local/lsws/conf/vhosts/{clean_domain}"
    conf_path = f"{conf_dir}/vhconf.conf"
    sock_path = f"/tmp/lshttpd/lsphp_{isolated_user}.sock"

    content = read_file_privileged(conf_path)
    if req.php_disable_functions is not None:
        clean_df = req.php_disable_functions.strip().replace('"', '')
        db_w = await get_db_connection()
        await _ensure_domain_resource_columns(db_w)
        await db_w.execute("UPDATE domains SET php_disable_functions = ? WHERE id = ?", (clean_df, domain_id))
        await db_w.commit()
        await db_w.close()

        df_line = f'  php_admin_value disable_functions "{clean_df}"'
        if re.search(r"phpIniOverride\s*\{", content):
            def _update_pio(m):
                blk = m.group(1)
                blk = re.sub(r"^\s*php_admin_value\s+disable_functions\b[^\n]*\n?", "", blk, flags=re.MULTILINE)
                return f"phpIniOverride  {{\n{df_line}\n{blk.lstrip(chr(10))}}}"
            content = re.sub(r"phpIniOverride\s*\{([^}]*)\}", _update_pio, content, count=1)
        else:
            content = content.rstrip() + f"\n\nphpIniOverride  {{\n{df_line}\n}}\n"
    if not content:
        # Nếu chưa có file vhost, lấy từ template chuẩn của OpenLiteSpeed
        tpl_path = f"{PRESSPANEL_BASE}/templates/vhost_ols/default.tpl"
        if not os.path.exists(tpl_path):
            tpl_path = f"{PRESSPANEL_BASE}/templates/vhost_ols/default.tpl"
        if not os.path.exists(tpl_path):
            tpl_path = "/opt/presspanel/templates/vhost_ols/default.tpl"
        if os.path.exists(tpl_path):
            try:
                with open(tpl_path, "r", encoding="utf-8", errors="ignore") as tf:
                    content = tf.read().replace("{{DOMAIN}}", clean_domain).replace("{{USERNAME}}", isolated_user).replace("{{PHP_VERSION}}", php_num).replace("{{PHP_NUM}}", php_num)
            except Exception:
                pass
        if not content:
            content = f"docRoot                   /home/{isolated_user}/domains/{clean_domain}/public_html\nenableGzip                1\n"

    try:
        if req.mode == "raw" and req.raw_config:
            pattern = rf"(extprocessor\s+lsphp_{isolated_user}\s*\{{[\s\S]*?\n\}})"
            if re.search(pattern, content):
                content = re.sub(pattern, req.raw_config.strip(), content)
            else:
                content += "\n\n" + req.raw_config.strip() + "\n"
        else:
            avoid_fork = req.lsapi_avoid_fork if req.lsapi_avoid_fork is not None else ("0" if req.lsapi_mode == "ondemand" else "1")
            max_ch = max(1, min(200, int(req.lsapi_children or 10)))
            max_conns = max(1, min(2000, int(req.max_conns or max_ch)))
            max_req = max(0, int(req.max_requests or 1000))
            init_t = max(1, int(req.init_timeout or 60))
            retry_t = max(0, int(req.retry_timeout or 0))
            persist_c = 1 if req.persist_conn in [1, "1", True] else (0 if req.persist_conn in [0, "0", False] else -1)
            pc_keep_alive = int(req.pc_keep_alive_timeout if req.pc_keep_alive_timeout is not None else -1)
            resp_buf = 1 if req.resp_buffer in [1, "1", True] else 0
            auto_st = int(req.auto_start if req.auto_start is not None else 1)
            backlog_v = max(1, min(100, int(req.backlog or 100)))
            inst = max(0, min(1000, int(req.instances if req.instances is not None else 1)))
            ext_u = (req.ext_user or isolated_user).strip()
            ext_g = (req.ext_group or isolated_user).strip()
            umask_v = str(req.umask or "").strip()
            run_on_v = int(req.run_on if req.run_on is not None else 1)
            max_idle = int(req.max_idle_time if req.max_idle_time is not None else -1)
            prio = max(-20, min(20, int(req.priority if req.priority is not None else 0)))
            mem_s = str(req.mem_soft_limit or "1024M").strip()
            mem_h = str(req.mem_hard_limit or "2048M").strip()
            proc_s = max(0, int(req.proc_soft_limit or 200))
            proc_h = max(0, int(req.proc_hard_limit or 300))
            notes_v = str(req.notes or "").strip()
            path_v = str(req.path or f"/usr/local/lsws/lsphp{php_num}/bin/lsphp").strip()

            env_lines = [
                f"  env                     LSAPI_CHILDREN={max_ch}",
                f"  env                     LSAPI_AVOID_FORK={avoid_fork}",
                f"  env                     PHP_LSAPI_MAX_REQUESTS={max_req}"
            ]
            if req.env_custom:
                for eline in req.env_custom.splitlines():
                    eline = eline.strip()
                    if eline:
                        if not eline.startswith("env "):
                            eline = f"env                     {eline}"
                        env_lines.append(f"  {eline}")
            env_block = "\n".join(env_lines)

            notes_line = f"\n  notes                   {notes_v}" if notes_v else ""
            umask_line = f"\n  umask                   {umask_v}" if umask_v else ""
            keepalive_line = f"\n  pcKeepAliveTimeout      {pc_keep_alive}" if pc_keep_alive != -1 else ""
            max_idle_line = f"\n  maxIdleTime             {max_idle}" if max_idle != -1 else ""

            new_block = render_ols_extprocessor_config({
                "USERNAME": isolated_user,
                "MAX_CONNS": max_conns,
                "ENV_BLOCK": env_block,
                "INIT_TIMEOUT": init_t,
                "RETRY_TIMEOUT": retry_t,
                "PERSIST_CONN": persist_c,
                "KEEPALIVE_LINE": keepalive_line,
                "RESP_BUFFER": resp_buf,
                "AUTO_START": auto_st,
                "LSPHP_BIN": path_v,
                "BACKLOG": backlog_v,
                "INSTANCES": inst,
                "RUN_ON": run_on_v,
                "EXT_USER": ext_u,
                "EXT_GROUP": ext_g,
                "UMASK_LINE": umask_line,
                "MAX_IDLE_LINE": max_idle_line,
                "PRIORITY": prio,
                "MEM_SOFT_LIMIT": mem_s,
                "MEM_HARD_LIMIT": mem_h,
                "PROC_SOFT_LIMIT": proc_s,
                "PROC_HARD_LIMIT": proc_h,
                "NOTES_LINE": notes_line
            })

            pattern = rf"(extprocessor\s+lsphp_{isolated_user}\s*\{{[\s\S]*?\n\}})"
            if re.search(pattern, content):
                content = re.sub(pattern, new_block, content)
            else:
                content += "\n\n" + new_block + "\n"

        import tempfile
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, prefix=f"wpc_lsapi_{isolated_user}_", suffix=".tmp") as tf:
            tf.write(content)
            tmp_conf = tf.name

        subprocess.run(["sudo", "mkdir", "-p", conf_dir], check=False)
        subprocess.run(["sudo", "mv", "-f", tmp_conf, conf_path], check=False)
        subprocess.run(["sudo", "chmod", "644", conf_path], check=False)
        subprocess.run(["sudo", "chmod", "755", conf_dir], check=False)
        subprocess.run(["sudo", "chown", "lsadm:lsadm", conf_path], check=False)

        if platform.system() == "Linux":
            subprocess.run(["sudo", "pkill", "-9", "-u", isolated_user, "-f", "lsphp"], check=False)
            subprocess.run(["sudo", "rm", "-f", sock_path], check=False)
            subprocess.run(["sudo", "mkdir", "-p", "/tmp/lshttpd"], check=False)
            subprocess.run(["sudo", "chmod", "1777", "/tmp/lshttpd"], check=False)
            subprocess.run(["sudo", "/usr/local/lsws/bin/lswsctrl", "restart"], check=False)

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Không thể cập nhật cấu hình LSAPI: {str(e)}")

    await _save_domain_json_col(domain_id, "runtime_config_json", req.dict())

    return {
        "status": "success",
        "message": f"Đã lưu cấu hình và khởi tạo lại LSAPI Process Pool cho website {clean_domain} thành công!"
    }

@router.post("/{domain_id}/lsapi-service/reset")
async def reset_domain_lsapi_service(
    domain_id: int,
    current_user: dict = Depends(get_current_user)
):
    """Khôi phục cấu hình LSAPI Processor của website về giá trị chuẩn mặc định"""
    db = await get_db_connection()
    cursor = await db.execute("""
        SELECT d.id, d.domain_name, d.webserver, d.php_version, d.user_id, u.username as owner_username, u.parent_id
        FROM domains d
        JOIN users u ON d.user_id = u.id
        WHERE d.id = ?
    """, (domain_id,))
    domain = await cursor.fetchone()
    await db.close()

    if not domain:
        raise HTTPException(status_code=404, detail="Không tìm thấy website này")

    if current_user["role"] != "admin":
        if current_user.get("web_domain_id") or normalize_role(current_user.get("role")) == "application":
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")
        if current_user["id"] != domain["user_id"] and current_user["id"] != domain["parent_id"]:
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")

    clean_domain = domain["domain_name"]
    isolated_user = domain_to_linux_user(clean_domain)
    php_ver = str(domain["php_version"] or "8.2")
    php_num = php_ver.replace(".", "")
    conf_dir = f"/usr/local/lsws/conf/vhosts/{clean_domain}"
    conf_path = f"{conf_dir}/vhconf.conf"
    sock_path = f"/tmp/lshttpd/lsphp_{isolated_user}.sock"

    content = read_file_privileged(conf_path)
    if not content:
        tpl_path = f"{PRESSPANEL_BASE}/templates/vhost_ols/default.tpl"
        if not os.path.exists(tpl_path):
            tpl_path = "/opt/presspanel/templates/vhost_ols/default.tpl"
        if os.path.exists(tpl_path):
            try:
                with open(tpl_path, "r", encoding="utf-8", errors="ignore") as tf:
                    content = tf.read().replace("{{DOMAIN}}", clean_domain).replace("{{USERNAME}}", isolated_user).replace("{{PHP_VERSION}}", php_num).replace("{{PHP_NUM}}", php_num)
            except Exception:
                pass
        if not content:
            content = f"docRoot                   /home/{isolated_user}/domains/{clean_domain}/public_html\nenableGzip                1\n"

    try:
        default_block = render_ols_extprocessor_config({
            "USERNAME": isolated_user,
            "MAX_CONNS": 10,
            "ENV_BLOCK": f"  env                     LSAPI_CHILDREN=10\n  env                     LSAPI_AVOID_FORK=1\n  env                     PHP_LSAPI_MAX_REQUESTS=1000",
            "INIT_TIMEOUT": 60,
            "RETRY_TIMEOUT": 0,
            "PERSIST_CONN": 1,
            "KEEPALIVE_LINE": "",
            "RESP_BUFFER": 0,
            "AUTO_START": 1,
            "LSPHP_BIN": f"/usr/local/lsws/lsphp{php_num}/bin/lsphp",
            "BACKLOG": 100,
            "INSTANCES": 1,
            "RUN_ON": 1,
            "EXT_USER": isolated_user,
            "EXT_GROUP": isolated_user,
            "UMASK_LINE": "",
            "MAX_IDLE_LINE": "",
            "PRIORITY": 0,
            "MEM_SOFT_LIMIT": "1024M",
            "MEM_HARD_LIMIT": "2048M",
            "PROC_SOFT_LIMIT": 200,
            "PROC_HARD_LIMIT": 300,
            "NOTES_LINE": ""
        })

        pattern = rf"(extprocessor\s+lsphp_{isolated_user}\s*\{{[\s\S]*?\n\}})"
        if re.search(pattern, content):
            content = re.sub(pattern, default_block, content)
        else:
            content += "\n\n" + default_block + "\n"

        import tempfile
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, prefix=f"wpc_lsapi_rst_{isolated_user}_", suffix=".tmp") as tf:
            tf.write(content)
            tmp_conf = tf.name

        subprocess.run(["sudo", "mkdir", "-p", conf_dir], check=False)
        subprocess.run(["sudo", "mv", "-f", tmp_conf, conf_path], check=False)
        subprocess.run(["sudo", "chmod", "644", conf_path], check=False)
        subprocess.run(["sudo", "chmod", "755", conf_dir], check=False)
        subprocess.run(["sudo", "chown", "lsadm:lsadm", conf_path], check=False)

        if platform.system() == "Linux":
            subprocess.run(["sudo", "pkill", "-9", "-u", isolated_user, "-f", "lsphp"], check=False)
            subprocess.run(["sudo", "rm", "-f", sock_path], check=False)
            subprocess.run(["sudo", "/usr/local/lsws/bin/lswsctrl", "restart"], check=False)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Lỗi khi khôi phục cấu hình LSAPI: {str(e)}")

    return {
        "status": "success",
        "message": f"Đã khôi phục cấu hình LSAPI Processor của website {clean_domain} về mặc định thành công!"
    }

@router.post("/{domain_id}/lsapi-service/control")
async def control_domain_lsapi_service(
    domain_id: int,
    req: DomainLsapiControlRequest,
    current_user: dict = Depends(get_current_user)
):
    """Điều khiển tiến trình LSPHP của website (Restart / Kill old workers)"""
    db = await get_db_connection()
    cursor = await db.execute("""
        SELECT d.id, d.domain_name, d.webserver, d.php_version, d.user_id, u.username as owner_username, u.parent_id
        FROM domains d
        JOIN users u ON d.user_id = u.id
        WHERE d.id = ?
    """, (domain_id,))
    domain = await cursor.fetchone()
    await db.close()

    if not domain:
        raise HTTPException(status_code=404, detail="Không tìm thấy website này")

    if current_user["role"] != "admin":
        if current_user.get("web_domain_id") or normalize_role(current_user.get("role")) == "application":
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")
        if current_user["id"] != domain["user_id"] and current_user["id"] != domain["parent_id"]:
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")

    clean_domain = domain["domain_name"]
    isolated_user = domain_to_linux_user(clean_domain)
    sock_path = f"/tmp/lshttpd/lsphp_{isolated_user}.sock"

    if platform.system() == "Linux":
        try:
            subprocess.run(["sudo", "pkill", "-9", "-u", isolated_user, "-f", "lsphp"], check=False)
            subprocess.run(["sudo", "rm", "-f", sock_path], check=False)
            subprocess.run(["sudo", "mkdir", "-p", "/tmp/lshttpd"], check=False)
            subprocess.run(["sudo", "chmod", "1777", "/tmp/lshttpd"], check=False)
            subprocess.run(["sudo", "/usr/local/lsws/bin/lswsctrl", "restart"], check=False)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Lỗi khi thực hiện {req.action}: {str(e)}")

    return {
        "status": "success",
        "message": f"Đã khởi động lại toàn bộ tiến trình LSPHP và nạp lại OpenLiteSpeed cho {clean_domain} thành công!"
    }

class DomainToggleSshRequest(BaseModel):
    allow_ssh: bool

@router.post("/{domain_id}/toggle-ssh")
async def toggle_domain_ssh(
    domain_id: int,
    req: DomainToggleSshRequest,
    current_user: dict = Depends(get_current_user)
):
    """Bật / Tắt quyền SSH cho từng website"""
    db = await get_db_connection()
    cursor = await db.execute("""
        SELECT d.id, d.domain_name, d.linux_user, d.app_user_id, d.user_id, u.parent_id
        FROM domains d
        JOIN users u ON d.user_id = u.id
        WHERE d.id = ?
    """, (domain_id,))
    domain = await cursor.fetchone()

    if not domain:
        await db.close()
        raise HTTPException(status_code=404, detail="Không tìm thấy website này")

    if current_user["role"] != "admin":
        if current_user.get("web_domain_id") or normalize_role(current_user.get("role")) == "application":
            await db.close()
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")
        if current_user["id"] != domain["user_id"] and current_user["id"] != domain["parent_id"]:
            await db.close()
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản trị website này")

    val = 1 if req.allow_ssh else 0
    isolated_u = (domain["linux_user"] or "").strip() or domain_to_linux_user(domain["domain_name"])
    await db.execute("UPDATE domains SET allow_ssh = ?, linux_user = ? WHERE id = ?", (val, isolated_u, domain_id))
    await db.execute(
        "UPDATE users SET allow_ssh = ? WHERE role = 'application' AND (web_domain_id = ? OR (? IS NOT NULL AND id = ?))",
        (val, domain_id, domain["app_user_id"], domain["app_user_id"]),
    )
    await db.commit()
    await db.close()
    ssh_action = "enable" if req.allow_ssh else "disable"
    try:
        gk_res = await run_gatekeeper("vhost", "toggle-ssh", isolated_u, ssh_action)
        if gk_res.get("status") not in ("ok", "success", "dev_mock"):
            shell_bin = "/bin/bash" if req.allow_ssh else "/usr/sbin/nologin"
            subprocess.run(["sudo", "usermod", "-s", shell_bin, isolated_u], check=False)
    except Exception:
        shell_bin = "/bin/bash" if req.allow_ssh else "/usr/sbin/nologin"
        try:
            subprocess.run(["sudo", "usermod", "-s", shell_bin, isolated_u], check=False)
        except Exception:
            pass

    status_str = "Bật" if req.allow_ssh else "Tắt"
    return {
        "status": "success",
        "message": f"Đã {status_str} quyền truy cập Terminal SSH cho website '{domain['domain_name']}'!",
        "allow_ssh": req.allow_ssh
    }

class DomainStatusUpdate(BaseModel):
    status: str # "active" or "suspended"

@router.put("/{domain_id}/status")
async def update_domain_status(
    domain_id: int,
    req: DomainStatusUpdate,
    current_user: dict = Depends(get_current_user)
):
    if req.status not in ["active", "suspended"]:
        raise HTTPException(status_code=400, detail="Trạng thái không hợp lệ (chỉ chấp nhận active hoặc suspended)")
    
    db = await get_db_connection()
    cursor = await db.execute("""
        SELECT d.id, d.domain_name, d.linux_user, d.app_user_id, d.webserver, d.user_id, u.parent_id
        FROM domains d
        JOIN users u ON d.user_id = u.id
        WHERE d.id = ?
    """, (domain_id,))
    domain = await cursor.fetchone()
    if not domain:
        await db.close()
        raise HTTPException(status_code=404, detail="Không tìm thấy website này")
    
    # Kiểm tra quyền: Admin hoặc Hosting User sở hữu website này
    if current_user["role"] != "admin":
        if current_user["id"] != domain["user_id"] and current_user["id"] != domain["parent_id"]:
            await db.close()
            raise HTTPException(status_code=403, detail="Bạn không có quyền thay đổi trạng thái website này")
    
    isolated_u = (domain["linux_user"] or "").strip() or domain_to_linux_user(domain["domain_name"])
    await db.execute("UPDATE domains SET status = ?, linux_user = ? WHERE id = ?", (req.status, isolated_u, domain_id))
    await db.execute(
        "UPDATE users SET status = ? WHERE role = 'application' AND (web_domain_id = ? OR (? IS NOT NULL AND id = ?))",
        (req.status, domain_id, domain["app_user_id"], domain["app_user_id"]),
    )
    await db.commit()
    await db.close()
    ws = domain["webserver"] or "ols"
    action = "suspend" if req.status == "suspended" else "unsuspend"

    # 1. Cấu hình VirtualHost chuyển sang trang tạm khóa / khôi phục vhost active
    try:
        res = await run_gatekeeper("vhost", action, isolated_u, domain["domain_name"], ws)
        if res.get("status") != "success":
            subprocess.run(["sudo", f"{PRESSPANEL_BASE}/scripts/vhost_manager.sh", action, isolated_u, domain["domain_name"], ws], check=False)
    except Exception:
        try:
            subprocess.run(["sudo", f"{PRESSPANEL_BASE}/scripts/vhost_manager.sh", action, isolated_u, domain["domain_name"], ws], check=False)
        except Exception:
            pass

    # 2. Khóa / Mở khóa Linux isolated user và dọn tiến trình chạy ngầm
    try:
        await run_gatekeeper("user", action, isolated_u)
    except Exception:
        flag = "-L" if action == "suspend" else "-U"
        subprocess.run(["sudo", "usermod", flag, isolated_u], check=False)
        
    if action == "suspend":
        subprocess.run(["sudo", "pkill", "-9", "-u", isolated_u], check=False)
        subprocess.run(["sudo", "rm", "-f", f"/tmp/lshttpd/lsphp_{isolated_u}.sock"], check=False)
        
    action_text = "tạm khóa (suspend)" if req.status == "suspended" else "mở khóa (unsuspend)"
    return {
        "status": "success",
        "domain_status": req.status,
        "message": f"Website '{domain['domain_name']}' đã được {action_text} thành công!"
    }


class VHostConfigRequest(BaseModel):
    content: str


class VHostSettingsUpdateRequest(BaseModel):
    webserver: Optional[str] = None
    php_version: Optional[str] = None
    clientMaxBodySize: Optional[str] = None
    aliases: Optional[str] = None
    adminEmail: Optional[str] = None
    indexFiles: Optional[str] = None
    enableGzip: Optional[bool] = None
    enableBr: Optional[bool] = None
    autoFixPerms: Optional[bool] = None
    logLevel: Optional[str] = None
    rollingSize: Optional[str] = None
    keepDays: Optional[int] = None
    secHeaders: Optional[bool] = None
    blockWpConfig: Optional[bool] = None
    blockUploadsPhp: Optional[bool] = None
    blockDotFiles: Optional[bool] = None
    blockXmlrpc: Optional[bool] = None
    maxConns: Optional[int] = None
    memSoftLimit: Optional[str] = None
    memHardLimit: Optional[str] = None
    procSoftLimit: Optional[int] = None
    procHardLimit: Optional[int] = None
    rewriteRules: Optional[str] = None
    wsUri: Optional[str] = None
    wsTarget: Optional[str] = None
    wsEnabled: Optional[bool] = None
    lscacheEnabled: Optional[bool] = None
    browserCacheEnabled: Optional[bool] = None
    enableHsts: Optional[bool] = None
    http2Enabled: Optional[bool] = None
    http3Enabled: Optional[bool] = None


def parse_vhost_content(content: str, ws: str, domain_name: str) -> dict:
    settings = {
        "webserver": ws or "ols",
        "aliases": f"www.{domain_name}",
        "adminEmail": f"admin@{domain_name}",
        "indexFiles": "index.php, index.html, index.htm",
        "clientMaxBodySize": "128M",
        "enableGzip": True,
        "enableBr": True,
        "autoFixPerms": True,
        "logLevel": "DEBUG",
        "rollingSize": "10M",
        "keepDays": 30,
        "secHeaders": True,
        "blockWpConfig": True,
        "blockUploadsPhp": True,
        "blockDotFiles": True,
        "blockXmlrpc": True,
        "maxConns": 10,
        "memSoftLimit": "1024M",
        "memHardLimit": "2048M",
        "procSoftLimit": 200,
        "procHardLimit": 300,
        "rewriteRules": """# 1. Cho phép SSL ACME challenge (Let's Encrypt / Certbot)
RewriteRule ^/\\.well-known/ - [L]

# 2. Chặn truy cập file ẩn, file cấu hình và VCS repository
RewriteRule ^/(\\.git|\\.env|\\.user\\.ini|\\.svn|composer\\.(json|lock)|package\\.json|\\.sql|\\.bak|\\.log) - [F,L]

# 3. Bảo vệ file cấu hình WordPress wp-config.php
RewriteRule ^/wp-config\\.php$ - [F,L]

# 4. Chống thực thi mã độc PHP trong thư mục uploads và cache
RewriteRule ^/(wp-content/uploads|cache)/.*\\.php$ - [F,L]

# 5. Chặn XML-RPC chống tấn công Brute-force & DDoS WordPress
RewriteRule ^/xmlrpc\\.php$ - [F,L]""",
        "wsUri": "/ws",
        "wsTarget": "127.0.0.1:3000",
        "wsEnabled": False,
        "lscacheEnabled": True,
        "browserCacheEnabled": True,
        "enableHsts": False,
        "http2Enabled": True,
        "http3Enabled": True
    }
    if not content:
        return settings

    if ws == "ols":
        m_alias = re.search(r"vhAliases\s+([^\r\n]+)", content)
        if m_alias:
            settings["aliases"] = m_alias.group(1).strip()

        m_mail = re.search(r"adminEmails\s+([^\r\n]+)", content)
        if m_mail:
            settings["adminEmail"] = m_mail.group(1).strip()

        m_idx = re.search(r"indexFiles\s+([^\r\n]+)", content)
        if m_idx:
            settings["indexFiles"] = m_idx.group(1).strip()

        m_body = re.search(r"maxReqBodySize\s+([0-9]+[A-Za-z]*)", content)
        if m_body:
            settings["clientMaxBodySize"] = m_body.group(1).strip()

        m_gzip = re.search(r"enableGzip\s+(\d+)", content)
        if m_gzip:
            settings["enableGzip"] = (m_gzip.group(1) == "1")

        m_br = re.search(r"enableBr\s+(\d+)", content)
        if m_br:
            settings["enableBr"] = (m_br.group(1) == "1")

        m_loglevel = re.search(r"logLevel\s+([A-Za-z]+)", content)
        if m_loglevel:
            settings["logLevel"] = m_loglevel.group(1).upper()

        m_roll = re.search(r"rollingSize\s+([0-9]+[A-Za-z]*)", content)
        if m_roll:
            settings["rollingSize"] = m_roll.group(1)

        m_days = re.search(r"keepDays\s+(\d+)", content)
        if m_days:
            try:
                settings["keepDays"] = int(m_days.group(1))
            except Exception:
                pass

        m_mc = re.search(r"maxConns\s+(\d+)", content)
        if m_mc:
            try:
                settings["maxConns"] = int(m_mc.group(1))
            except Exception:
                pass

        m_ms = re.search(r"memSoftLimit\s+([^\r\n]+)", content)
        if m_ms:
            settings["memSoftLimit"] = m_ms.group(1).strip()
        m_mh = re.search(r"memHardLimit\s+([^\r\n]+)", content)
        if m_mh:
            settings["memHardLimit"] = m_mh.group(1).strip()

        m_ps = re.search(r"procSoftLimit\s+(\d+)", content)
        if m_ps:
            try:
                settings["procSoftLimit"] = int(m_ps.group(1))
            except Exception:
                pass
        m_ph = re.search(r"procHardLimit\s+(\d+)", content)
        if m_ph:
            try:
                settings["procHardLimit"] = int(m_ph.group(1))
            except Exception:
                pass

        m_rw = re.search(r"rules\s+<<<END_rules([\s\S]*?)END_rules", content)
        if m_rw:
            settings["rewriteRules"] = m_rw.group(1).strip()

        settings["blockWpConfig"] = ("wp-config.php" in content)
        settings["blockUploadsPhp"] = ("uploads" in content and ".php" in content)
        settings["blockDotFiles"] = (".env" in content or ".git" in content)
        settings["blockXmlrpc"] = ("xmlrpc.php" in content)
        settings["secHeaders"] = ("X-Frame-Options" in content)

        settings["wsEnabled"] = False
        m_ws = re.search(r"websocket\s+([^\s{]+)\s*\{[^}]*address\s+([^\r\n}]+)", content)
        if m_ws:
            settings["wsEnabled"] = True
            settings["wsUri"] = m_ws.group(1).strip()
            settings["wsTarget"] = m_ws.group(2).strip()
        settings["enableHsts"] = bool(re.search(r"Strict-Transport-Security", content, re.IGNORECASE))
        m_quic = re.search(r"enableQuic\s+(\d+)", content)
        if m_quic:
            settings["http3Enabled"] = (m_quic.group(1) == "1")

    else:
        # Nginx
        m_srv = re.search(r"server_name\s+([^;]+);", content)
        if m_srv:
            names = m_srv.group(1).strip().split()
            aliases = [n for n in names if n != domain_name]
            settings["aliases"] = ", ".join(aliases) if aliases else ""

        m_idx = re.search(r"index\s+([^;]+);", content)
        if m_idx:
            settings["indexFiles"] = m_idx.group(1).strip()

        m_body = re.search(r"client_max_body_size\s+([^\s;]+);", content)
        if m_body:
            settings["clientMaxBodySize"] = m_body.group(1).strip()

        m_gz = re.search(r"gzip\s+(on|off);", content)
        if m_gz:
            settings["enableGzip"] = (m_gz.group(1).lower() == "on")

        m_br = re.search(r"brotli\s+(on|off);", content)
        if m_br and nginx_supports_brotli():
            settings["enableBr"] = (m_br.group(1).lower() == "on")
        else:
            settings["enableBr"] = False

        m_log = re.search(r"error_log\s+[^\s;]+(?:\s+([a-zA-Z]+))?;", content)
        if m_log and m_log.group(1):
            settings["logLevel"] = m_log.group(1).upper()

        settings["browserCacheEnabled"] = bool(re.search(r"expires\s+[0-9]+[a-z]*;", content))
        settings["lscacheEnabled"] = bool("fastcgi_cache" in content or "proxy_cache" in content)

        settings["blockWpConfig"] = ("wp-config.php" in content)
        settings["blockUploadsPhp"] = ("uploads" in content and ".php" in content)
        settings["blockDotFiles"] = ("well-known" in content and "\\." in content)
        settings["blockXmlrpc"] = ("xmlrpc.php" in content)
        settings["secHeaders"] = ("X-Frame-Options" in content)
        settings["enableHsts"] = bool(re.search(r"Strict-Transport-Security", content, re.IGNORECASE))

        m_h2 = re.search(r"^\s*http2\s+(on|off);", content, flags=re.MULTILINE)
        if m_h2:
            settings["http2Enabled"] = (m_h2.group(1).lower() == "on")
        else:
            settings["http2Enabled"] = bool(re.search(r"listen\s+[^\n;]*\bhttp2\b", content))

        m_h3 = re.search(r"^\s*http3\s+(on|off);", content, flags=re.MULTILINE)
        if m_h3:
            settings["http3Enabled"] = (m_h3.group(1).lower() == "on")
        else:
            settings["http3Enabled"] = bool(re.search(r"^\s*listen\s+(?:\[::\]:)?443\s+quic", content, flags=re.MULTILINE))

        m_crw = re.search(r"# BEGIN PRESSPANEL CUSTOM REWRITE\s*([\s\S]*?)# END PRESSPANEL CUSTOM REWRITE", content)
        if m_crw:
            settings["rewriteRules"] = m_crw.group(1).strip()
        else:
            m_loc = re.search(r"(location\s+/\s*\{[^}]*try_files[^}]*\})", content)
            if m_loc:
                settings["rewriteRules"] = m_loc.group(1).strip()
            else:
                m_tf = re.search(r"try_files\s+([^;]+);", content)
                if m_tf:
                    settings["rewriteRules"] = f"location / {{\n    try_files {m_tf.group(1).strip()};\n}}"
                else:
                    settings["rewriteRules"] = "location / {\n    try_files $uri $uri/ /index.php?$args;\n}"

        m_ws = re.search(r"location\s+([^\s{]+)\s*\{[^}]*proxy_pass\s+http://([^;]+);", content)
        if m_ws:
            settings["wsEnabled"] = True
            settings["wsUri"] = m_ws.group(1).strip()
            settings["wsTarget"] = m_ws.group(2).strip()

    return settings


def apply_vhost_settings(content: str, ws: str, domain_name: str, settings: VHostSettingsUpdateRequest, php_ver: str = "8.2") -> str:
    if not content:
        content = ""
    # Chuẩn hóa triệt để newline UNIX (LF) loại bỏ mọi ký tự \r gây hỏng heredoc OLS
    content = content.replace("\r\n", "\n").replace("\r", "\n")

    if ws == "ols":
        # 1. vhAliases
        if settings.aliases is not None:
            clean_al = settings.aliases.strip()
            if re.search(r"^vhAliases\s+.*$", content, flags=re.MULTILINE):
                content = re.sub(r"^vhAliases\s+.*$", f"vhAliases                 {clean_al}", content, flags=re.MULTILINE)
            elif re.search(r"^vhDomain\s+.*$", content, flags=re.MULTILINE):
                content = re.sub(r"^(vhDomain\s+.*)$", rf"\1\nvhAliases                 {clean_al}", content, flags=re.MULTILINE)

        # 2. adminEmails
        if settings.adminEmail is not None:
            clean_email = settings.adminEmail.strip()
            if re.search(r"^adminEmails\s+.*$", content, flags=re.MULTILINE):
                content = re.sub(r"^adminEmails\s+.*$", f"adminEmails               {clean_email}", content, flags=re.MULTILINE)
            elif re.search(r"^vhAliases\s+.*$", content, flags=re.MULTILINE):
                content = re.sub(r"^(vhAliases\s+.*)$", rf"\1\nadminEmails               {clean_email}", content, flags=re.MULTILINE)

        # 3. indexFiles (luôn đảm bảo có chỉ mục hợp lệ tránh triệt để lỗi 403 Directory Listing Denied)
        if settings.indexFiles is not None:
            idx = settings.indexFiles.strip() or "index.php, index.html, index.htm"
            if re.search(r"^indexFiles\s+.*$", content, flags=re.MULTILINE):
                content = re.sub(r"^indexFiles\s+.*$", f"indexFiles                {idx}", content, flags=re.MULTILINE)
            else:
                content = f"indexFiles                {idx}\n\n" + content
        elif not re.search(r"^indexFiles\s+", content, flags=re.MULTILINE):
            content = "indexFiles                index.php, index.html, index.htm\n\n" + content

        # Đảm bảo accessControl luôn có
        if not re.search(r"accessControl\s*\{", content):
            content = content + "\n\naccessControl {\n  allow                   *\n}\n"

        # 4. enableGzip
        if settings.enableGzip is not None:
            gz_val = "1" if settings.enableGzip else "0"
            if re.search(r"^enableGzip\s+.*$", content, flags=re.MULTILINE):
                content = re.sub(r"^enableGzip\s+.*$", f"enableGzip                {gz_val}", content, flags=re.MULTILINE)

        # 5. enableBr
        if settings.enableBr is not None:
            br_val = "1" if settings.enableBr else "0"
            if re.search(r"^enableBr\s+.*$", content, flags=re.MULTILINE):
                content = re.sub(r"^enableBr\s+.*$", f"enableBr                  {br_val}", content, flags=re.MULTILINE)

        # 6. clientMaxBodySize / maxReqBodySize
        if settings.clientMaxBodySize:
            clean_body = settings.clientMaxBodySize.strip()
            if re.search(r"^maxReqBodySize\s+.*$", content, flags=re.MULTILINE):
                content = re.sub(r"^maxReqBodySize\s+.*$", f"maxReqBodySize             {clean_body}", content, flags=re.MULTILINE)
            elif re.search(r"^enableBr\s+.*$", content, flags=re.MULTILINE):
                content = re.sub(r"^(enableBr\s+.*)$", rf"\1\nmaxReqBodySize             {clean_body}", content, flags=re.MULTILINE)

        # 7. Log level
        if settings.logLevel is not None:
            content = re.sub(r"(errorlog[^{]*\{[^}]*logLevel\s+)[A-Za-z]+", rf"\g<1>{settings.logLevel}", content)

        # 8. Rolling size & keepDays
        if settings.rollingSize is not None:
            content = re.sub(r"(rollingSize\s+)[0-9]+[A-Za-z]*", rf"\g<1>{settings.rollingSize}", content)
        if settings.keepDays is not None:
            content = re.sub(r"(keepDays\s+)[0-9]+", rf"\g<1>{settings.keepDays}", content)

        # 9. External App tuning
        if settings.maxConns is not None:
            content = re.sub(r"(maxConns\s+)[0-9]+", rf"\g<1>{settings.maxConns}", content)
            content = re.sub(r"((?:PHP_)?LSAPI_CHILDREN=)[0-9]+", rf"\g<1>{settings.maxConns}", content)
        if settings.memSoftLimit is not None:
            content = re.sub(r"(memSoftLimit\s+)[^\r\n]+", rf"\g<1>{settings.memSoftLimit}", content)
        if settings.memHardLimit is not None:
            content = re.sub(r"(memHardLimit\s+)[^\r\n]+", rf"\g<1>{settings.memHardLimit}", content)
        if settings.procSoftLimit is not None:
            content = re.sub(r"(procSoftLimit\s+)[0-9]+", rf"\g<1>{settings.procSoftLimit}", content)
        if settings.procHardLimit is not None:
            content = re.sub(r"(procHardLimit\s+)[0-9]+", rf"\g<1>{settings.procHardLimit}", content)

        # 10. Rewrite Rules
        if settings.rewriteRules is not None:
            clean_rw = settings.rewriteRules.replace("\r\n", "\n").replace("\r", "\n").strip()
            rw_block = f"rules                   <<<END_rules\n{clean_rw}\nEND_rules"
            if "END_rules" in content:
                content = re.sub(r"rules\s+<<<END_rules[\s\S]*?END_rules", lambda _: rw_block, content)

        # 11. WebSocket Proxy
        if settings.wsEnabled is True:
            uri = (settings.wsUri or "/ws").strip()
            tgt = (settings.wsTarget or "127.0.0.1:3000").strip()
            ws_code = f"\nwebsocket {uri} {{\n  address                 {tgt}\n}}\n"
            if re.search(r"websocket\s+[^\s{]+\s*\{[^}]*\}", content):
                content = re.sub(r"websocket\s+[^\s{]+\s*\{[^}]*\}", lambda _: ws_code.strip(), content)
            else:
                content = content + "\n" + ws_code
        elif settings.wsEnabled is False:
            content = re.sub(r"\n?websocket\s+[^\s{]+\s*\{[^}]*\}\n?", "\n", content)

        # 12. BẢO VỆ CHỐNG SHELL METACHARACTERS & LỖI 403 DO PLACEHOLDER PHP
        php_clean = str(php_ver or "8.2").strip()
        php_num = php_clean.replace(".", "")
        content = re.sub(r"^[ \t]*path[ \t]+/usr/local/lsws/lsphp[^\n\r]*[{][^\n\r]*/bin/lsphp", f"  path                    /usr/local/lsws/lsphp{php_num}/bin/lsphp", content, flags=re.MULTILINE)
        content = re.sub(r"/usr/local/lsws/lsphp\{\{[^}]+\}\}/bin/lsphp", f"/usr/local/lsws/lsphp{php_num}/bin/lsphp", content)
        content = content.replace("{{PHP_VERSION}}", php_num).replace("{{PHP_NUM}}", php_num)

    else:
        # Nginx
        if settings.aliases is not None:
            alias_list = [a.strip() for a in settings.aliases.replace(",", " ").split() if a.strip()]
            srv_names = [domain_name] + [a for a in alias_list if a != domain_name]
            content = re.sub(r"server_name\s+[^;]+;", f"server_name {' '.join(srv_names)};", content)

        if settings.indexFiles is not None:
            idx = " ".join(settings.indexFiles.replace(",", " ").split())
            content = re.sub(r"^(\s*)index\s+[^;]+;", rf"\1index {idx};", content, flags=re.MULTILINE)

        if settings.clientMaxBodySize:
            clean_b = settings.clientMaxBodySize.strip()
            if re.search(r"client_max_body_size\s+[^;]+;", content):
                content = re.sub(r"client_max_body_size\s+[^;]+;", f"client_max_body_size {clean_b};", content)
            elif re.search(r"server_name\s+[^;]+;", content):
                content = re.sub(r"(server_name\s+[^;]+;)", rf"\1\n    client_max_body_size {clean_b};", content, count=1)

        if settings.enableGzip is not None:
            gz_str = "on" if settings.enableGzip else "off"
            if re.search(r"gzip\s+(on|off);", content):
                content = re.sub(r"gzip\s+(on|off);", f"gzip {gz_str};", content)
            elif re.search(r"server_name\s+[^;]+;", content):
                content = re.sub(r"(server_name\s+[^;]+;)", rf"\1\n    gzip {gz_str};", content, count=1)

        if not nginx_supports_brotli():
            # Xóa triệt để các directive brotli nếu Nginx không có module ngx_brotli tránh lỗi unknown directive "brotli"
            content = re.sub(r"^[ \t]*brotli(?:_[a-z_]+)?[ \t]+[^;]+;[ \t]*[\r\n]*", "", content, flags=re.MULTILINE)
        else:
            if settings.enableBr is not None:
                br_str = "on" if settings.enableBr else "off"
                if re.search(r"brotli\s+(on|off);", content):
                    content = re.sub(r"brotli\s+(on|off);", f"brotli {br_str};", content)
                elif settings.enableBr and re.search(r"server_name\s+[^;]+;", content):
                    content = re.sub(r"(server_name\s+[^;]+;)", rf"\1\n    brotli {br_str};", content, count=1)

        if settings.logLevel:
            lvl = settings.logLevel.lower()
            content = re.sub(r"(error_log\s+[^\s;]+)(\s+[a-z]+)?;", rf"\1 {lvl};", content)

        if settings.secHeaders is True:
            if "X-Frame-Options" not in content and re.search(r"server_name\s+[^;]+;", content):
                sec_block = '\n    add_header X-Frame-Options "SAMEORIGIN" always;\n    add_header X-Content-Type-Options "nosniff" always;\n    add_header X-XSS-Protection "1; mode=block" always;\n    add_header Referrer-Policy "strict-origin-when-cross-origin" always;'
                content = re.sub(r"(server_name\s+[^;]+;)", rf"\1{sec_block}", content, count=1)
        elif settings.secHeaders is False:
            content = re.sub(r"\s*add_header\s+X-Frame-Options[^\n\r]+", "", content)
            content = re.sub(r"\s*add_header\s+X-Content-Type-Options[^\n\r]+", "", content)
            content = re.sub(r"\s*add_header\s+X-XSS-Protection[^\n\r]+", "", content)
            content = re.sub(r"\s*add_header\s+Referrer-Policy[^\n\r]+", "", content)

        if settings.blockWpConfig is True:
            if "wp-config.php" not in content:
                wp_block = "\n    location = /wp-config.php {\n        deny all;\n        access_log off;\n        log_not_found off;\n    }\n"
                last_brace = content.rfind("}")
                if last_brace != -1:
                    content = content[:last_brace] + wp_block + "\n}\n"
        elif settings.blockWpConfig is False:
            content = re.sub(r"\s*location\s*=\s*/wp-config\.php\s*\{[^}]*\}", "", content)

        if settings.blockUploadsPhp is True:
            if "uploads" not in content or ".php$" not in content:
                up_block = "\n    location ~* /(?:uploads|files|wp-content/uploads|cache)/.*\\.php$ {\n        deny all;\n    }\n"
                last_brace = content.rfind("}")
                if last_brace != -1:
                    content = content[:last_brace] + up_block + "\n}\n"
        elif settings.blockUploadsPhp is False:
            content = re.sub(r"\s*location\s*~\*\s*/\(\?:uploads[^\}]*\}", "", content)

        if settings.blockDotFiles is True:
            if "well-known" not in content:
                dot_block = "\n    location ~ /\\.(?!well-known).* {\n        deny all;\n        access_log off;\n        log_not_found off;\n    }\n"
                last_brace = content.rfind("}")
                if last_brace != -1:
                    content = content[:last_brace] + dot_block + "\n}\n"
        elif settings.blockDotFiles is False:
            content = re.sub(r"\s*location\s*~\s*/\\\.\(\?!well-known\)[^\}]*\}", "", content)

        if settings.blockXmlrpc is True:
            if "xmlrpc.php" not in content:
                xml_block = "\n    location = /xmlrpc.php {\n        deny all;\n        access_log off;\n        log_not_found off;\n    }\n"
                last_brace = content.rfind("}")
                if last_brace != -1:
                    content = content[:last_brace] + xml_block + "\n}\n"
        elif settings.blockXmlrpc is False:
            content = re.sub(r"\s*location\s*=\s*/xmlrpc\\.php\s*\{[^}]*\}", "", content)

        if settings.browserCacheEnabled is True:
            if not re.search(r"expires\s+[0-9]+[a-z]*;", content):
                cache_block = "\n    location ~* \\.(jpg|jpeg|gif|png|webp|svg|ico|css|js|woff2?|ttf|eot)$ {\n        expires 30d;\n        add_header Cache-Control \"public, no-transform\";\n        access_log off;\n    }\n"
                last_brace = content.rfind("}")
                if last_brace != -1:
                    content = content[:last_brace] + cache_block + "\n}\n"
        elif settings.browserCacheEnabled is False:
            content = re.sub(r"\s*location\s*~\*\s*\\.\(jpg\|jpeg[^\}]*\}", "", content)

        if settings.rewriteRules is not None:
            clean_rw = settings.rewriteRules.replace("\r\n", "\n").replace("\r", "\n").strip()
            if clean_rw:
                if "location /" in clean_rw:
                    # Tránh lỗi duplicate location "/" khi template đã có sẵn location / { try_files ... }
                    if re.search(r"location\s+/\s*\{[^}]*try_files[^}]*\}", content):
                        content = re.sub(r"location\s+/\s*\{[^}]*try_files[^}]*\}", lambda _: clean_rw, content, count=1)
                    elif "# BEGIN PRESSPANEL CUSTOM REWRITE" in content:
                        rw_block = f"\n    # BEGIN PRESSPANEL CUSTOM REWRITE\n    {clean_rw}\n    # END PRESSPANEL CUSTOM REWRITE\n"
                        content = re.sub(r"# BEGIN PRESSPANEL CUSTOM REWRITE[\s\S]*?# END PRESSPANEL CUSTOM REWRITE", lambda _: rw_block.strip(), content)
                    else:
                        last_brace = content.rfind("}")
                        if last_brace != -1:
                            content = content[:last_brace] + f"\n    {clean_rw}\n" + "\n}\n"
                elif clean_rw.startswith("try_files ") or "try_files " in clean_rw:
                    m_tf = re.search(r"try_files\s+[^;]+;", clean_rw)
                    if m_tf and re.search(r"location\s+/\s*\{[^}]*try_files[^}]*\}", content):
                        content = re.sub(r"(location\s+/\s*\{[^}]*)try_files\s+[^;]+;", rf"\g<1>{m_tf.group(0)}", content, count=1)
                    else:
                        rw_block = f"\n    # BEGIN PRESSPANEL CUSTOM REWRITE\n    {clean_rw}\n    # END PRESSPANEL CUSTOM REWRITE\n"
                        if "# BEGIN PRESSPANEL CUSTOM REWRITE" in content:
                            content = re.sub(r"# BEGIN PRESSPANEL CUSTOM REWRITE[\s\S]*?# END PRESSPANEL CUSTOM REWRITE", lambda _: rw_block.strip(), content)
                        else:
                            last_brace = content.rfind("}")
                            if last_brace != -1:
                                content = content[:last_brace] + rw_block + "\n}\n"
                else:
                    rw_block = f"\n    # BEGIN PRESSPANEL CUSTOM REWRITE\n    {clean_rw}\n    # END PRESSPANEL CUSTOM REWRITE\n"
                    if "# BEGIN PRESSPANEL CUSTOM REWRITE" in content:
                        content = re.sub(r"# BEGIN PRESSPANEL CUSTOM REWRITE[\s\S]*?# END PRESSPANEL CUSTOM REWRITE", lambda _: rw_block.strip(), content)
                    else:
                        last_brace = content.rfind("}")
                        if last_brace != -1:
                            content = content[:last_brace] + rw_block + "\n}\n"

        if settings.wsEnabled is True:
            uri = (settings.wsUri or "/ws").strip()
            tgt = (settings.wsTarget or "127.0.0.1:3000").strip()
            ws_block = f"""
    location {uri} {{
        proxy_pass http://{tgt};
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
    }}"""
            if f"location {uri}" in content:
                content = re.sub(rf"location\s+{re.escape(uri)}\s*\{{[^}}]*\}}", lambda _: ws_block.strip(), content)
            else:
                last_brace = content.rfind("}")
                if last_brace != -1:
                    content = content[:last_brace] + ws_block + "\n}\n"
        elif settings.wsEnabled is False and settings.wsUri:
            content = re.sub(rf"\n?\s*location\s+{re.escape(settings.wsUri.strip())}\s*\{{[^}}]*\}}", "", content)

        # HSTS (Strict-Transport-Security) cho vhost Nginx
        if settings.enableHsts is True:
            if not re.search(r"Strict-Transport-Security", content, re.IGNORECASE):
                hsts_line = '    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;'
                if re.search(r"^\s*ssl_protocols\s+[^;]+;", content, flags=re.MULTILINE):
                    content = re.sub(r"^(\s*ssl_protocols\s+[^;]+;)", rf"\1\n{hsts_line}", content, count=1, flags=re.MULTILINE)
                elif re.search(r"^\s*ssl_certificate_key\s+[^;]+;", content, flags=re.MULTILINE):
                    content = re.sub(r"^(\s*ssl_certificate_key\s+[^;]+;)", rf"\1\n{hsts_line}", content, count=1, flags=re.MULTILINE)
        elif settings.enableHsts is False:
            content = re.sub(r"^[ \t]*add_header\s+Strict-Transport-Security[^\n\r]*[\r\n]*", "", content, flags=re.MULTILINE)

        # HTTP/2 cho từng vhost Nginx
        if settings.http2Enabled is not None:
            h2_val = "on" if settings.http2Enabled else "off"
            if re.search(r"^\s*#?\s*http2\s+(?:on|off);", content, flags=re.MULTILINE):
                content = re.sub(r"^(\s*)#?\s*http2\s+(?:on|off);", rf"\1http2 {h2_val};", content, flags=re.MULTILINE)
            elif re.search(r"^\s*ssl_certificate_key\s+[^;]+;", content, flags=re.MULTILINE):
                content = re.sub(r"^(\s*ssl_certificate_key\s+[^;]+;)", rf"\1\n    http2 {h2_val};", content, count=1, flags=re.MULTILINE)

        # HTTP/3 (QUIC) cho từng vhost Nginx
        if settings.http3Enabled is not None:
            h3_val = "on" if settings.http3Enabled else "off"
            if re.search(r"^\s*#?\s*http3\s+(?:on|off);", content, flags=re.MULTILINE):
                content = re.sub(r"^(\s*)#?\s*http3\s+(?:on|off);", rf"\1http3 {h3_val};", content, flags=re.MULTILINE)
            elif re.search(r"^\s*http2\s+(?:on|off);", content, flags=re.MULTILINE):
                content = re.sub(r"^(\s*http2\s+(?:on|off);)", rf"\1\n    http3 {h3_val};", content, count=1, flags=re.MULTILINE)

            if settings.http3Enabled:
                content = re.sub(r"^(\s*)#\s*(listen\s+(?:\[::\]:)?443\s+quic[^;]*;)", rf"\1\2", content, flags=re.MULTILINE)
                content = re.sub(r"^(\s*)#\s*(add_header\s+Alt-Svc\s+'h3=\":443\";\s*ma=86400'\s+always;)", rf"\1\2", content, flags=re.MULTILINE)
                if not re.search(r"^\s*listen\s+(?:\[::\]:)?443\s+quic", content, flags=re.MULTILINE) and re.search(r"^\s*listen\s+443\s+ssl;", content, flags=re.MULTILINE):
                    content = re.sub(r"^(\s*listen\s+(?:\[::\]:)?443\s+ssl;)", rf"\1\n    listen 443 quic;\n    listen [::]:443 quic;", content, count=1, flags=re.MULTILINE)
                if "Alt-Svc" not in content and re.search(r"^\s*http3\s+on;", content, flags=re.MULTILINE):
                    content = re.sub(r"^(\s*http3\s+on;)", rf"\1\n    add_header Alt-Svc 'h3=\":443\"; ma=86400' always;", content, count=1, flags=re.MULTILINE)
            else:
                content = re.sub(r"^(\s*)(listen\s+(?:\[::\]:)?443\s+quic[^;]*;)", rf"\1# \2", content, flags=re.MULTILINE)
                content = re.sub(r"^(\s*)(add_header\s+Alt-Svc\s+'h3=\":443\";\s*ma=86400'\s+always;)", rf"\1# \2", content, flags=re.MULTILINE)

    return content


@router.get("/{domain_id}/vhost-config")
async def get_domain_vhost_config(domain_id: int, current_user: dict = Depends(get_current_user)):
    """Lấy nội dung file cấu hình VirtualHost (OpenLiteSpeed / Nginx) cho từng domain kèm settings đã parse"""
    try:
        db = await get_db_connection()
        cursor = await db.execute("""
            SELECT d.*, u.username as owner_username, u.parent_id
            FROM domains d
            LEFT JOIN users u ON d.user_id = u.id
            WHERE d.id = ?
        """, (domain_id,))
        row = await cursor.fetchone()
        await db.close()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy website này")

        domain = dict(row)

        if current_user["role"] != "admin":
            raise HTTPException(
                status_code=403,
                detail="Chỉ Quản trị viên (Admin) mới có quyền xem và chỉnh sửa tệp Virtual Host trực tiếp của hệ thống vì lý do an toàn phân quyền Shared Hosting."
            )

        clean_domain = str(domain.get("domain_name") or "").strip()
        ws = str(domain.get("webserver") or detect_running_webserver()).lower()
        isolated_user = domain_to_linux_user(clean_domain)
        doc_root = domain.get("document_root") or f"/home/{isolated_user}/domains/{clean_domain}/public_html"
        if not os.path.exists(doc_root) and os.path.exists(f"/home/{isolated_user}/public_html"):
            doc_root = f"/home/{isolated_user}/public_html"

        if ws == "ols":
            conf_path = f"/usr/local/lsws/conf/vhosts/{clean_domain}/vhconf.conf"
            if not os.path.exists(conf_path) and clean_domain in ("phpmyadmin.sys", "phpmyadmin"):
                conf_path = "/usr/local/lsws/conf/vhosts/phpmyadmin/vhconf.conf"
        else:
            conf_path = f"/etc/nginx/conf.d/{clean_domain}.conf"
            if not os.path.exists(conf_path) and clean_domain in ("phpmyadmin.sys", "phpmyadmin"):
                conf_path = "/etc/nginx/conf.d/00_phpmyadmin.conf"

        content = read_file_privileged(conf_path)
        p_ver = str(domain.get("php_version") or "8.2").strip()
        p_num = p_ver.replace(".", "")

        if not content:
            # Tự động nạp template chuẩn nếu chưa có file cấu hình thực tế trên disk
            tpl_path = f"{PRESSPANEL_BASE}/templates/vhost_{ws}/default.tpl"
            if not os.path.exists(tpl_path):
                tpl_path = f"/opt/presspanel/templates/vhost_{ws}/default.tpl"
            if not os.path.exists(tpl_path):
                base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../"))
                tpl_path = os.path.join(base_dir, f"templates/vhost_{ws}/default.tpl")

            if os.path.exists(tpl_path):
                try:
                    with open(tpl_path, "r", encoding="utf-8", errors="ignore") as tf:
                        raw_tpl = tf.read()
                        content = (
                            raw_tpl
                            .replace("{{DOMAIN}}", clean_domain)
                            .replace("{{USERNAME}}", isolated_user)
                            .replace("{{DOCUMENT_ROOT}}", doc_root)
                            .replace("{{PHP_VERSION}}", p_num)
                            .replace("{{PHP_NUM}}", p_num)
                            .replace("{{SSL_CERT}}", f"/etc/ssl/certs/{clean_domain}.crt")
                            .replace("{{SSL_KEY}}", f"/etc/ssl/private/{clean_domain}.key")
                            .replace("{{PHP_SOCK}}", f"/run/php/php{p_ver}-fpm-{isolated_user}.sock")
                        )
                except Exception:
                    pass
            if not content:
                content = f"# VirtualHost configuration for {clean_domain} ({ws.upper()})\n# File: {conf_path}\n"

        if content and ws == "nginx" and not nginx_supports_brotli():
            content = re.sub(r"^[ \t]*brotli(?:_[a-z_]+)?[ \t]+[^;]+;[ \t]*[\r\n]*", "", content, flags=re.MULTILINE)
            clean_nginx_conf_brotli(conf_path)

        if content and ws == "ols":
            content = re.sub(r"^[ \t]*path[ \t]+/usr/local/lsws/lsphp[^\n\r]*[{][^\n\r]*/bin/lsphp", f"  path                    /usr/local/lsws/lsphp{p_num}/bin/lsphp", content, flags=re.MULTILINE)
            content = re.sub(r"/usr/local/lsws/lsphp\{\{[^}]+\}\}/bin/lsphp", f"/usr/local/lsws/lsphp{p_num}/bin/lsphp", content)
            content = content.replace("{{PHP_VERSION}}", p_num).replace("{{PHP_NUM}}", p_num)

        parsed_settings = parse_vhost_content(content, ws, clean_domain)

        return {
            "status": "success",
            "domain_id": domain_id,
            "domain_name": clean_domain,
            "webserver": ws,
            "php_version": domain.get("php_version", "8.2"),
            "isolated_user": isolated_user,
            "doc_root": doc_root,
            "ssl_enabled": bool(domain.get("ssl_enabled", 0)),
            "config_path": conf_path,
            "content": content,
            "settings": parsed_settings
        }
    except HTTPException:
        raise
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Lỗi tải cấu hình VirtualHost: {str(e)}")


@router.post("/{domain_id}/vhost-settings")
async def save_domain_vhost_settings(domain_id: int, req: VHostSettingsUpdateRequest, current_user: dict = Depends(get_current_user)):
    """Lưu các thiết lập VirtualHost theo từng Tab chức năng và nạp lại máy chủ web"""
    db = await get_db_connection()
    cursor = await db.execute("""
        SELECT d.*, u.username as owner_username, u.parent_id
        FROM domains d
        LEFT JOIN users u ON d.user_id = u.id
        WHERE d.id = ?
    """, (domain_id,))
    row = await cursor.fetchone()
    await db.close()
    if not row:
        raise HTTPException(status_code=404, detail="Không tìm thấy website này")

    domain = dict(row)

    _check_domain_access(domain, current_user)
    for fname, fval in (
        ("aliases", req.aliases),
        ("adminEmail", req.adminEmail),
        ("indexFiles", req.indexFiles),
        ("clientMaxBodySize", req.clientMaxBodySize),
        ("logLevel", req.logLevel),
        ("wsUri", req.wsUri),
        ("wsTarget", req.wsTarget),
    ):
        if fval is not None and any(ch in str(fval) for ch in ("\n", "\r", "{", "}", ";")):
            raise HTTPException(status_code=400, detail=f"Trường '{fname}' chứa ký tự không hợp lệ")
    if current_user["role"] != "admin" and req.rewriteRules:
        if re.search(r"(?i)\b(root|alias|proxy_pass|fastcgi_pass|uwsgi_pass|scgi_pass|grpc_pass|include|auth_request|extprocessor)\b|lua_|_by_lua", req.rewriteRules):
            raise HTTPException(status_code=403, detail="Chỉ Admin mới được sử dụng các directive nâng cao trong cấu hình vhost")

    clean_domain = str(domain.get("domain_name") or "").strip()
    ws = str(domain.get("webserver") or detect_running_webserver()).lower()
    isolated_user = domain_to_linux_user(clean_domain)

    php_ver = str(domain.get("php_version") or "8.2").strip()
    if req.php_version and req.php_version in ALLOWED_PHP_VERSIONS and req.php_version != php_ver:
        db = await get_db_connection()
        await db.execute("UPDATE domains SET php_version = ? WHERE id = ?", (req.php_version, domain_id))
        await db.commit()
        await db.close()
        php_ver = req.php_version
    php_num = php_ver.replace(".", "")

    if ws == "ols":
        conf_path = f"/usr/local/lsws/conf/vhosts/{clean_domain}/vhconf.conf"
    else:
        conf_path = f"/etc/nginx/conf.d/{clean_domain}.conf"

    # Đọc cấu hình hiện tại để dự phòng rollback nếu cú pháp lỗi
    content = read_file_privileged(conf_path)

    if not content:
        tpl_path = f"{PRESSPANEL_BASE}/templates/vhost_ols/default.tpl" if ws == "ols" else f"{PRESSPANEL_BASE}/templates/vhost_nginx/default.tpl"
        if not os.path.exists(tpl_path):
            tpl_path = f"/opt/presspanel/templates/vhost_ols/default.tpl" if ws == "ols" else f"/opt/presspanel/templates/vhost_nginx/default.tpl"
        if os.path.exists(tpl_path):
            with open(tpl_path, "r", encoding="utf-8", errors="ignore") as tf:
                content = tf.read().replace("{{DOMAIN}}", clean_domain).replace("{{USERNAME}}", isolated_user).replace("{{PHP_VERSION}}", php_num).replace("{{PHP_NUM}}", php_num)
        else:
            content = f"# VirtualHost for {clean_domain}\n"

    new_content = apply_vhost_settings(content, ws, clean_domain, req, php_ver=php_ver)
    new_content = new_content.replace("\r\n", "\n").replace("\r", "\n")

    conf_dir = os.path.dirname(conf_path)
    try:
        os.makedirs(conf_dir, exist_ok=True)
    except Exception:
        subprocess.run(["sudo", "mkdir", "-p", conf_dir], check=False)

    import tempfile
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, prefix=f"wpc_vh_{clean_domain}_", suffix=".tmp") as tf:
            tf.write(new_content)
            tmp_path = tf.name

        try:
            shutil.move(tmp_path, conf_path)
        except Exception:
            subprocess.run(["sudo", "mv", "-f", tmp_path, conf_path], check=False)

        try:
            os.chmod(conf_path, 0o644)
        except Exception:
            subprocess.run(["sudo", "chmod", "644", conf_path], check=False)

        # Kiểm tra cú pháp Nginx trước khi reload
        if ws == "nginx":
            t_res = subprocess.run(["sudo", "nginx", "-t"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
            if t_res.returncode != 0:
                err_text = (t_res.stderr or t_res.stdout or "")
                # Tự động khắc phục lỗi [emerg] unknown directive "brotli" trong toàn bộ /etc/nginx/conf.d/*.conf
                if 'unknown directive "brotli"' in err_text or 'unknown directive "brotli_static"' in err_text:
                    try:
                        conf_d = "/etc/nginx/conf.d"
                        if os.path.isdir(conf_d):
                            for fn in os.listdir(conf_d):
                                if fn.endswith(".conf"):
                                    clean_nginx_conf_brotli(os.path.join(conf_d, fn))
                        clean_nginx_conf_brotli(conf_path)
                        t_res = subprocess.run(["sudo", "nginx", "-t"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
                    except Exception:
                        pass

            if t_res.returncode != 0:
                if content:
                    try:
                        with open(conf_path, "w", encoding="utf-8") as f_rb:
                            f_rb.write(content)
                    except Exception:
                        pass
                return {
                    "status": "error",
                    "message": f"Kiểm tra cú pháp Nginx thất bại. Đã tự động khôi phục cấu hình trước đó: {t_res.stderr.strip()}",
                    "detail": t_res.stderr.strip()
                }

        # Lưu cấu hình VHost vào DB để đồng bộ khi Rewrite Config hoặc Restore
        await _save_domain_json_col(domain_id, "vhost_config_json", req.dict(exclude_none=True))

        # Gọi C SUID Gatekeeper để reload và chuẩn hóa phân quyền vhost
        try:
            res_gate = await run_gatekeeper("vhost", "reload-vhost", isolated_user, clean_domain, ws, php_ver)
            if res_gate.get("status") != "success":
                subprocess.run(["sudo", f"{PRESSPANEL_BASE}/scripts/vhost_manager.sh", "reload-vhost", isolated_user, clean_domain, ws, php_ver], check=False)
        except Exception:
            try:
                subprocess.run(["sudo", f"{PRESSPANEL_BASE}/scripts/vhost_manager.sh", "reload-vhost", isolated_user, clean_domain, ws, php_ver], check=False)
            except Exception:
                pass

        # Reload webserver fallback
        if ws == "ols":
            subprocess.run(["sudo", "chown", "-R", "lsadm:lsadm", conf_dir], check=False)
            subprocess.run(["sudo", "chmod", "755", conf_dir], check=False)
            subprocess.run(["sudo", "chmod", "644", conf_path], check=False)

            subprocess.run(["sudo", "pkill", "-9", "-u", isolated_user, "-f", "lsphp"], check=False)
            subprocess.run(["sudo", "rm", "-f", f"/tmp/lshttpd/lsphp_{isolated_user}.sock"], check=False)
            subprocess.run(["sudo", "mkdir", "-p", "/tmp/lshttpd"], check=False)
            subprocess.run(["sudo", "chmod", "1777", "/tmp/lshttpd"], check=False)

            subprocess.run(["sudo", "chmod", "711", "/home"], check=False)
            subprocess.run(["sudo", "chmod", "711", f"/home/{isolated_user}"], check=False)
            subprocess.run(["sudo", "chmod", "711", f"/home/{isolated_user}/domains"], check=False)
            subprocess.run(["sudo", "chmod", "711", f"/home/{isolated_user}/domains/{clean_domain}"], check=False)
            subprocess.run(["sudo", "chmod", "755", f"/home/{isolated_user}/domains/{clean_domain}/public_html"], check=False)
            subprocess.run(["sudo", "find", f"/home/{isolated_user}/domains/{clean_domain}/public_html", "-type", "d", "-exec", "chmod", "755", "{}", "+"], check=False)
            subprocess.run(["sudo", "find", f"/home/{isolated_user}/domains/{clean_domain}/public_html", "-type", "f", "-exec", "chmod", "644", "{}", "+"], check=False)

            subprocess.run(["sudo", "/usr/local/lsws/bin/lswsctrl", "restart"], check=False)
        else:
            subprocess.run(["sudo", "systemctl", "reload", "nginx"], check=False)

        updated_settings = parse_vhost_content(new_content, ws, clean_domain)
        if req.aliases is not None:
            norm_aliases, _ = _parse_and_normalize_aliases(req.aliases, clean_domain)
            try:
                db_al = await get_db_connection()
                await _ensure_domain_resource_columns(db_al)
                await db_al.execute("UPDATE domains SET aliases = ? WHERE id = ?", (", ".join(norm_aliases), domain_id))
                await db_al.commit()
                await db_al.close()
            except Exception:
                pass
            if ws == "ols":
                _sync_ols_listener_maps(clean_domain, norm_aliases)
        return {
            "status": "success",
            "message": f"Đã lưu và cập nhật cấu hình VirtualHost cho {clean_domain} thành công!",
            "content": new_content,
            "settings": updated_settings
        }
    except Exception as e:
        return {
            "status": "error",
            "message": f"Lỗi lưu file cấu hình VirtualHost: {str(e)}",
            "detail": str(e)
        }


@router.post("/{domain_id}/vhost-config")
async def save_domain_vhost_config(domain_id: int, req: VHostConfigRequest, current_user: dict = Depends(get_current_user)):
    """Lưu và nạp lại cấu hình VirtualHost cho domain (raw editor)"""
    db = await get_db_connection()
    cursor = await db.execute("""
        SELECT d.*, u.username as owner_username, u.parent_id
        FROM domains d
        LEFT JOIN users u ON d.user_id = u.id
        WHERE d.id = ?
    """, (domain_id,))
    row = await cursor.fetchone()
    await db.close()
    if not row:
        raise HTTPException(status_code=404, detail="Không tìm thấy website này")

    domain = dict(row)

    if current_user["role"] != "admin":
        raise HTTPException(
            status_code=403,
            detail="Chỉ Quản trị viên (Admin) mới có quyền chỉnh sửa trực tiếp tệp Virtual Host của hệ thống vì lý do an toàn phân quyền Shared Hosting."
        )

    clean_domain = str(domain.get("domain_name") or "").strip()
    ws = str(domain.get("webserver") or detect_running_webserver()).lower()
    isolated_user = domain_to_linux_user(clean_domain)
    if ws == "ols":
        conf_path = f"/usr/local/lsws/conf/vhosts/{clean_domain}/vhconf.conf"
    else:
        conf_path = f"/etc/nginx/conf.d/{clean_domain}.conf"

    conf_dir = os.path.dirname(conf_path)
    try:
        os.makedirs(conf_dir, exist_ok=True)
    except Exception:
        subprocess.run(["sudo", "mkdir", "-p", conf_dir], check=False)

    orig_content = read_file_privileged(conf_path)
    clean_content = req.content.replace("\r\n", "\n").replace("\r", "\n")
    php_ver = str(domain["php_version"] or "8.2").strip()

    # Tự động phát hiện nếu người dùng sửa phiên bản PHP trong raw config và lưu vào DB của panel
    if ws == "ols":
        m_php = re.search(r"path\s+/usr/local/lsws/lsphp([0-9]{2})/bin/lsphp", clean_content)
        if m_php:
            detected_num = m_php.group(1)
            detected_ver = f"{detected_num[0]}.{detected_num[1]}"
            if detected_ver in ALLOWED_PHP_VERSIONS and detected_ver != php_ver:
                db = await get_db_connection()
                await db.execute("UPDATE domains SET php_version = ? WHERE id = ?", (detected_ver, domain_id))
                await db.commit()
                await db.close()
                php_ver = detected_ver
    else:
        m_php = re.search(r"php([0-9]\.[0-9])-fpm", clean_content)
        if m_php:
            detected_ver = m_php.group(1)
            if detected_ver in ALLOWED_PHP_VERSIONS and detected_ver != php_ver:
                db = await get_db_connection()
                await db.execute("UPDATE domains SET php_version = ? WHERE id = ?", (detected_ver, domain_id))
                await db.commit()
                await db.close()
                php_ver = detected_ver

    php_num = php_ver.replace(".", "")
    if ws == "ols":
        clean_content = re.sub(r"^[ \t]*path[ \t]+/usr/local/lsws/lsphp[^\n\r]*[{][^\n\r]*/bin/lsphp", f"  path                    /usr/local/lsws/lsphp{php_num}/bin/lsphp", clean_content, flags=re.MULTILINE)
        clean_content = re.sub(r"/usr/local/lsws/lsphp\{\{[^}]+\}\}/bin/lsphp", f"/usr/local/lsws/lsphp{php_num}/bin/lsphp", clean_content)
        clean_content = clean_content.replace("{{PHP_VERSION}}", php_num).replace("{{PHP_NUM}}", php_num)

    import tempfile
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, prefix=f"wpc_vh_{clean_domain}_", suffix=".tmp") as tf:
            tf.write(clean_content)
            tmp_path = tf.name

        try:
            shutil.move(tmp_path, conf_path)
        except Exception:
            subprocess.run(["sudo", "mv", "-f", tmp_path, conf_path], check=False)

        try:
            os.chmod(conf_path, 0o644)
        except Exception:
            subprocess.run(["sudo", "chmod", "644", conf_path], check=False)

        # Kiểm tra cú pháp Nginx nếu webserver là Nginx
        if ws == "nginx":
            t_res = subprocess.run(["sudo", "nginx", "-t"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
            if t_res.returncode != 0:
                err_text = (t_res.stderr or t_res.stdout or "")
                if 'unknown directive "brotli"' in err_text or 'unknown directive "brotli_static"' in err_text:
                    try:
                        conf_d = "/etc/nginx/conf.d"
                        if os.path.isdir(conf_d):
                            for fn in os.listdir(conf_d):
                                if fn.endswith(".conf"):
                                    clean_nginx_conf_brotli(os.path.join(conf_d, fn))
                        clean_nginx_conf_brotli(conf_path)
                        t_res = subprocess.run(["sudo", "nginx", "-t"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
                    except Exception:
                        pass

            if t_res.returncode != 0:
                if orig_content:
                    try:
                        with open(conf_path, "w", encoding="utf-8") as f_rb:
                            f_rb.write(orig_content)
                    except Exception:
                        pass
                return {
                    "status": "error",
                    "message": f"Kiểm tra cú pháp Nginx thất bại. Đã tự động khôi phục cấu hình trước đó: {t_res.stderr.strip()}",
                    "detail": t_res.stderr.strip()
                }

        # Lưu cấu hình VHost vào DB để đồng bộ khi Rewrite Config hoặc Restore
        await _save_domain_json_col(domain_id, "vhost_config_json", req.dict(exclude_none=True))

        # Gọi C SUID Gatekeeper để reload và chuẩn hóa phân quyền vhost
        try:
            res_gate = await run_gatekeeper("vhost", "reload-vhost", isolated_user, clean_domain, ws, php_ver)
            if res_gate.get("status") != "success":
                subprocess.run(["sudo", f"{PRESSPANEL_BASE}/scripts/vhost_manager.sh", "reload-vhost", isolated_user, clean_domain, ws, php_ver], check=False)
        except Exception:
            try:
                subprocess.run(["sudo", f"{PRESSPANEL_BASE}/scripts/vhost_manager.sh", "reload-vhost", isolated_user, clean_domain, ws, php_ver], check=False)
            except Exception:
                pass

        # Reload webserver fallback
        if ws == "ols":
            subprocess.run(["sudo", "chown", "-R", "lsadm:lsadm", conf_dir], check=False)
            subprocess.run(["sudo", "chmod", "755", conf_dir], check=False)
            subprocess.run(["sudo", "chmod", "644", conf_path], check=False)
            subprocess.run(["sudo", "pkill", "-9", "-u", isolated_user, "-f", "lsphp"], check=False)
            subprocess.run(["sudo", "rm", "-f", f"/tmp/lshttpd/lsphp_{isolated_user}.sock"], check=False)
            subprocess.run(["sudo", "mkdir", "-p", "/tmp/lshttpd"], check=False)
            subprocess.run(["sudo", "chmod", "1777", "/tmp/lshttpd"], check=False)

            subprocess.run(["sudo", "chmod", "711", "/home"], check=False)
            subprocess.run(["sudo", "chmod", "711", f"/home/{isolated_user}"], check=False)
            subprocess.run(["sudo", "chmod", "711", f"/home/{isolated_user}/domains"], check=False)
            subprocess.run(["sudo", "chmod", "711", f"/home/{isolated_user}/domains/{clean_domain}"], check=False)
            subprocess.run(["sudo", "chmod", "755", f"/home/{isolated_user}/domains/{clean_domain}/public_html"], check=False)
            subprocess.run(["sudo", "find", f"/home/{isolated_user}/domains/{clean_domain}/public_html", "-type", "d", "-exec", "chmod", "755", "{}", "+"], check=False)
            subprocess.run(["sudo", "find", f"/home/{isolated_user}/domains/{clean_domain}/public_html", "-type", "f", "-exec", "chmod", "644", "{}", "+"], check=False)

            subprocess.run(["sudo", "/usr/local/lsws/bin/lswsctrl", "restart"], check=False)
        else:
            subprocess.run(["sudo", "systemctl", "reload", "nginx"], check=False)

        updated_settings = parse_vhost_content(clean_content, ws, clean_domain)
        return {
            "status": "success",
            "message": f"Đã lưu và nạp lại cấu hình VirtualHost cho {clean_domain}!",
            "settings": updated_settings
        }
    except Exception as e:
        return {
            "status": "error",
            "message": f"Lỗi lưu file cấu hình: {str(e)}",
            "detail": str(e)
        }


@router.post("/{domain_id}/vhost-rebuild")
async def rebuild_domain_vhost(domain_id: int, current_user: dict = Depends(get_current_user)):
    """Tái tạo VirtualHost từ template chuẩn của OpenLiteSpeed / Nginx"""
    db = await get_db_connection()
    cursor = await db.execute("""
        SELECT d.*, u.username as owner_username, u.parent_id
        FROM domains d
        LEFT JOIN users u ON d.user_id = u.id
        WHERE d.id = ?
    """, (domain_id,))
    row = await cursor.fetchone()
    await db.close()
    if not row:
        raise HTTPException(status_code=404, detail="Không tìm thấy website này")

    domain = dict(row)

    _check_domain_access(domain, current_user)

    clean_domain = str(domain.get("domain_name") or "").strip()
    ws = str(domain.get("webserver") or detect_running_webserver()).lower()
    isolated_user = domain_to_linux_user(clean_domain)
    hosting_username = domain.get("owner_username") or isolated_user

    res = await run_gatekeeper("vhost", "add", isolated_user, clean_domain, ws, domain["php_version"], hosting_username)
    return {"status": "success", "message": f"Đã tái tạo cấu hình VirtualHost cho {clean_domain} từ template chuẩn!"}


class RewriteRulesRequest(BaseModel):
    rules: str
    folder: Optional[str] = ""
    custom1: Optional[str] = None
    custom2: Optional[str] = None
    custom3: Optional[str] = None
    custom4: Optional[str] = None


def _resolve_htaccess_path(doc_root: str, folder: str = "") -> tuple[str, str]:
    clean_folder = (folder or "").strip().strip("/").replace("..", "")
    target_dir = os.path.normpath(os.path.join(doc_root, clean_folder)) if clean_folder else doc_root
    if not target_dir.startswith(os.path.normpath(doc_root)):
        target_dir = doc_root
        clean_folder = ""
    return clean_folder, os.path.join(target_dir, ".htaccess")


def _nginx_user_paths(clean_domain: str, isolated_user: str) -> dict:
    user_dir = f"/etc/nginx/conf.d/{isolated_user}"
    return {
        "user_dir": user_dir,
        "vhost_file": f"{user_dir}/{clean_domain}.conf",
        "vhost_link": f"/etc/nginx/conf.d/{clean_domain}.conf",
        "rules": f"{user_dir}/{clean_domain}.rewrite.inc",
        "custom1": f"{user_dir}/{clean_domain}.custom1.inc",
        "custom2": f"{user_dir}/{clean_domain}.custom2.inc",
        "custom3": f"{user_dir}/{clean_domain}.custom3.inc",
        "custom4": f"{user_dir}/{clean_domain}.custom4.inc",
    }


def _ensure_nginx_user_structure(clean_domain: str, isolated_user: str) -> dict:
    """
    Tái cấu trúc cấu hình Nginx theo từng user: /etc/nginx/conf.d/{user}/
    Gồm file VHost chính {domain}.conf + 5 file .inc (rewrite, custom1..custom4)
    và symlink /etc/nginx/conf.d/{domain}.conf -> /etc/nginx/conf.d/{user}/{domain}.conf.
    """
    paths = _nginx_user_paths(clean_domain, isolated_user)
    user_dir = paths["user_dir"]
    subprocess.run(["sudo", "mkdir", "-p", user_dir], check=False)

    legacy_rw = f"/etc/nginx/rewrite/{clean_domain}.conf"
    if os.path.exists(legacy_rw) and not os.path.exists(paths["rules"]):
        subprocess.run(["sudo", "mv", "-f", legacy_rw, paths["rules"]], check=False)

    for k in ("rules", "custom1", "custom2", "custom3", "custom4"):
        if not os.path.exists(paths[k]):
            subprocess.run(["sudo", "touch", paths[k]], check=False)

    vhost_file = paths["vhost_file"]
    vhost_link = paths["vhost_link"]
    if os.path.exists(vhost_link) and not os.path.islink(vhost_link):
        if not os.path.exists(vhost_file):
            subprocess.run(["sudo", "mv", "-f", vhost_link, vhost_file], check=False)
        else:
            subprocess.run(["sudo", "rm", "-f", vhost_link], check=False)
    if os.path.exists(vhost_file) and not os.path.exists(vhost_link):
        subprocess.run(["sudo", "ln", "-sf", vhost_file, vhost_link], check=False)

    raw = read_file_privileged(vhost_file)
    if raw:
        updated = raw
        updated = re.sub(rf"^\s*include\s+/etc/nginx/rewrite/{re.escape(clean_domain)}\.conf;\s*\n?", "", updated, flags=re.MULTILINE)
        updated = re.sub(
            r"^\s*location\s+/\s*\{\s*\n\s*try_files\s+\$uri\s+\$uri/\s+/index\.php\?\$args;\s*\n\s*\}\s*\n?",
            "",
            updated,
            flags=re.MULTILINE,
        )
        updated = re.sub(r"^\s*#\s*\[PP-REWRITE-OVERRIDE\][^\n]*\n?", "", updated, flags=re.MULTILINE)

        if paths["custom1"] not in updated:
            updated = f"# CUSTOM1: Top of template, before server block\ninclude {paths['custom1']};\n\n" + updated

        if paths["custom2"] not in updated:
            updated = re.sub(
                r"(location\s+~\s+\\\.php\$\s*\{)",
                f"\\1\n        include {paths['custom2']};",
                updated,
                count=1,
            )

        if paths["rules"] not in updated:
            c3_inc = f"    include {paths['custom3']};\n" if paths["custom3"] not in updated else ""
            rw_inc = f"    include {paths['rules']};\n"
            updated = re.sub(
                r"^(\s*location\s+~\s+\\\.php\$)",
                f"{c3_inc}{rw_inc}\n\\1",
                updated,
                count=1,
                flags=re.MULTILINE,
            )
        elif paths["custom3"] not in updated:
            updated = updated.replace(f"include {paths['rules']};", f"include {paths['custom3']};\n    include {paths['rules']};", 1)

        if paths["custom4"] not in updated:
            idx_last = updated.rfind("}")
            if idx_last != -1:
                updated = updated[:idx_last] + f"\n    # CUSTOM4: Very last entry inside server block\n    include {paths['custom4']};\n" + updated[idx_last:]

        if updated != raw:
            subprocess.run(["sudo", "tee", vhost_file], input=updated, text=True, stdout=subprocess.DEVNULL, check=False)
            t_p = subprocess.run(["sudo", "nginx", "-t"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            if t_p.returncode == 0:
                subprocess.run(["sudo", "nginx", "-s", "reload"], check=False)

    return paths


@router.get("/{domain_id}/rewrite-rules")
async def get_domain_rewrite_rules(
    domain_id: int,
    folder: str = Query("", description="Thư mục con tương đối trong docroot"),
    current_user: dict = Depends(get_current_user)
):
    """Lấy quy tắc Rewrite (.htaccess cho OLS hoặc /etc/nginx/conf.d/<user>/ kèm CUSTOM1-4 cho Nginx)"""
    db = await get_db_connection()
    cursor = await db.execute("SELECT d.*, u.parent_id FROM domains d LEFT JOIN users u ON d.user_id = u.id WHERE d.id = ?", (domain_id,))
    domain = await cursor.fetchone()
    await db.close()
    if not domain:
        raise HTTPException(status_code=404, detail="Không tìm thấy website này")
    _check_domain_access(domain, current_user)

    clean_domain = domain["domain_name"]
    isolated_user = domain_to_linux_user(clean_domain)
    ws = (detect_running_webserver() or domain["webserver"] or "ols").lower()
    if ws == "nginx":
        paths = _ensure_nginx_user_structure(clean_domain, isolated_user)
        return {
            "status": "success",
            "webserver": "nginx",
            "rules": read_file_privileged(paths["rules"]) or "",
            "custom1": read_file_privileged(paths["custom1"]) or "",
            "custom2": read_file_privileged(paths["custom2"]) or "",
            "custom3": read_file_privileged(paths["custom3"]) or "",
            "custom4": read_file_privileged(paths["custom4"]) or "",
            "path": paths["rules"],
            "user_dir": paths["user_dir"],
            "folder": "",
            "folders": [""],
        }

    doc_root = domain["document_root"] or f"/home/{isolated_user}/domains/{clean_domain}/public_html"
    clean_folder, ht_path = _resolve_htaccess_path(doc_root, folder)

    folders = [""]
    try:
        if os.path.isdir(doc_root):
            for entry in sorted(os.listdir(doc_root)):
                full_p = os.path.join(doc_root, entry)
                if os.path.isdir(full_p) and not entry.startswith("."):
                    folders.append(entry)
    except Exception:
        pass

    content = read_file_privileged(ht_path) or ""
    return {
        "status": "success",
        "webserver": "ols",
        "rules": content,
        "custom1": "",
        "custom2": "",
        "custom3": "",
        "custom4": "",
        "path": ht_path,
        "folder": clean_folder,
        "folders": folders,
    }


@router.post("/{domain_id}/rewrite-rules")
async def save_domain_rewrite_rules(domain_id: int, req: RewriteRulesRequest, current_user: dict = Depends(get_current_user)):
    """Lưu quy tắc Rewrite (.htaccess cho OLS hoặc /etc/nginx/conf.d/<user>/ + CUSTOM1-4 cho Nginx)"""
    db = await get_db_connection()
    cursor = await db.execute("SELECT d.*, u.parent_id FROM domains d JOIN users u ON d.user_id = u.id WHERE d.id = ?", (domain_id,))
    domain = await cursor.fetchone()
    await db.close()
    if not domain:
        raise HTTPException(status_code=404, detail="Không tìm thấy website này")
    _check_domain_access(domain, current_user)
    if current_user["role"] != "admin":
        for ck in ("custom1", "custom2", "custom3", "custom4"):
            if getattr(req, ck, None) is not None:
                raise HTTPException(status_code=403, detail="Chỉ Admin mới được chỉnh sửa file CUSTOM Nginx toàn cục")
        if re.search(r"(?i)\b(root|alias|proxy_pass|fastcgi_pass|uwsgi_pass|scgi_pass|grpc_pass|include|auth_request|server|http|events)\b|lua_|_by_lua", req.rules or ""):
            raise HTTPException(status_code=403, detail="Quy tắc rewrite chứa directive hệ thống chỉ dành cho Admin")

    clean_domain = domain["domain_name"]
    isolated_user = domain_to_linux_user(clean_domain)
    doc_root = domain["document_root"] or f"/home/{isolated_user}/domains/{clean_domain}/public_html"
    normalized_rules = req.rules.replace("\r\n", "\n")
    ws = (detect_running_webserver() or domain["webserver"] or "ols").lower()

    if ws == "nginx":
        paths = _ensure_nginx_user_structure(clean_domain, isolated_user)
        backups = {}
        to_write = {"rules": normalized_rules}
        for ck in ("custom1", "custom2", "custom3", "custom4"):
            val = getattr(req, ck, None)
            if val is not None:
                to_write[ck] = val.replace("\r\n", "\n")

        for k, new_val in to_write.items():
            fp = paths[k]
            backups[fp] = read_file_privileged(fp) or ""
            subprocess.run(["sudo", "tee", fp], input=new_val, text=True, stdout=subprocess.DEVNULL, check=False)
            subprocess.run(["sudo", "chmod", "644", fp], check=False)

        t_proc = subprocess.run(["sudo", "nginx", "-t"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15)
        if t_proc.returncode != 0:
            for fp, old_val in backups.items():
                subprocess.run(["sudo", "tee", fp], input=old_val, text=True, stdout=subprocess.DEVNULL, check=False)
            err_msg = (t_proc.stderr or t_proc.stdout or "Cấu hình Nginx không hợp lệ").strip()
            raise HTTPException(status_code=400, detail=f"Lỗi cú pháp Nginx (đã tự khôi phục bản cũ):\n{err_msg}")

        subprocess.run(["sudo", "nginx", "-s", "reload"], check=False)
        existing_rw = _parse_json_dict(domain["rewrite_rules_json"] if "rewrite_rules_json" in domain.keys() else "")
        existing_rw["nginx_rules"] = normalized_rules
        for ck in ("custom1", "custom2", "custom3", "custom4"):
            val = getattr(req, ck, None)
            if val is not None:
                existing_rw[ck] = val.replace("\r\n", "\n")
        await _save_domain_json_col(domain_id, "rewrite_rules_json", existing_rw)
        return {
            "status": "success",
            "webserver": "nginx",
            "path": paths["rules"],
            "message": f"Đã lưu cấu hình Nginx tại {paths['user_dir']}, kiểm tra nginx -t & reload thành công!",
        }

    _, ht_path = _resolve_htaccess_path(doc_root, req.folder or "")
    target_dir = os.path.dirname(ht_path)

    try:
        os.makedirs(target_dir, exist_ok=True)
        with open(ht_path, "w", encoding="utf-8") as f:
            f.write(normalized_rules)
    except Exception:
        subprocess.run(["sudo", "mkdir", "-p", target_dir], check=False)
        subprocess.run(["sudo", "tee", ht_path], input=normalized_rules, text=True, stdout=subprocess.DEVNULL, check=False)

    subprocess.run(["sudo", "chown", f"{isolated_user}:{isolated_user}", ht_path], check=False)
    subprocess.run(["sudo", "chmod", "644", ht_path], check=False)

    # Đảm bảo autoLoadHtaccess 1 trong vhconf.conf và khởi động lại LSPHP Pool + OLS
    vh_conf = f"/usr/local/lsws/conf/vhosts/{clean_domain}/vhconf.conf"
    if os.path.exists(vh_conf):
        try:
            with open(vh_conf, "r", encoding="utf-8", errors="ignore") as vf:
                vc = vf.read()
            if "autoLoadHtaccess" not in vc:
                vc_new = vc + "\nrewrite  {\n  enable                  1\n  autoLoadHtaccess        1\n}\n"
                subprocess.run(["sudo", "tee", vh_conf], input=vc_new, text=True, stdout=subprocess.DEVNULL, check=False)
        except Exception:
            pass
    subprocess.run(["sudo", "pkill", "-9", "-u", isolated_user, "-f", "lsphp"], check=False)
    subprocess.run(["sudo", "/usr/local/lsws/bin/lswsctrl", "restart"], check=False)

    if not (req.folder or "").strip():
        existing_rw = _parse_json_dict(domain["rewrite_rules_json"] if "rewrite_rules_json" in domain.keys() else "")
        existing_rw["htaccess"] = normalized_rules
        await _save_domain_json_col(domain_id, "rewrite_rules_json", existing_rw)

    return {"status": "success", "webserver": "ols", "path": ht_path, "message": "Đã lưu .htaccess, áp dụng VHost và khởi động lại LSPHP Pool thành công!"}


@router.get("/{domain_id}/logs")
async def get_domain_logs(domain_id: int, log_type: str = Query("access"), current_user: dict = Depends(get_current_user)):
    """Xem Access Log hoặc Error Log an toàn của website"""
    db = await get_db_connection()
    cursor = await db.execute("SELECT d.*, u.parent_id FROM domains d JOIN users u ON d.user_id = u.id WHERE d.id = ?", (domain_id,))
    domain = await cursor.fetchone()
    await db.close()
    if not domain:
        raise HTTPException(status_code=404, detail="Không tìm thấy website này")
    _check_domain_access(domain, current_user)

    clean_domain = domain["domain_name"]
    isolated_user = domain_to_linux_user(clean_domain)
    log_dir = f"/home/{isolated_user}/domains/{clean_domain}/logs"

    if log_type == "error":
        possible_paths = [
            f"{log_dir}/error.log",
            f"/usr/local/lsws/logs/{clean_domain}.error_log",
            f"/var/log/nginx/{clean_domain}_error.log"
        ]
    else:
        possible_paths = [
            f"{log_dir}/access.log",
            f"/usr/local/lsws/logs/{clean_domain}.access_log",
            f"/var/log/nginx/{clean_domain}_access.log"
        ]

    content = ""
    found_path = ""
    for p in possible_paths:
        if os.path.exists(p):
            found_path = p
            try:
                with open(p, "r", encoding="utf-8", errors="ignore") as f:
                    lines = f.readlines()
                    content = "".join(lines[-200:])
                break
            except Exception:
                pass

    if not content:
        content = f"# Chưa có bản ghi nhật ký nào trong {log_type.upper()} log của {clean_domain}."

    return {"status": "success", "log_type": log_type, "content": content, "path": found_path}


class SSLInstallRequest(BaseModel):
    provider: str  # "letsencrypt" | "zerossl" | "custom"
    email: Optional[str] = ""
    include_www: bool = False
    domains: Optional[List[str]] = None
    eab_kid: Optional[str] = ""
    eab_hmac_key: Optional[str] = ""
    certificate: Optional[str] = ""
    private_key: Optional[str] = ""


def _check_domain_access(domain_row, current_user: dict):
    role = current_user.get("role")
    if role == "admin":
        return
    if current_user.get("web_domain_id"):
        if int(current_user["web_domain_id"]) != int(domain_row["id"]):
            raise HTTPException(status_code=403, detail="Bạn không có quyền thao tác website này")
        return
    if int(domain_row["user_id"]) != int(current_user["id"]) and domain_row["parent_id"] != current_user["id"]:
        raise HTTPException(status_code=403, detail="Bạn không có quyền thao tác website này")


def _parse_cert_details(cert_path: str) -> Dict[str, Any]:
    info = {"exists": False, "issuer": "", "subject": "", "not_before": "", "not_after": "", "days_left": None}
    if not cert_path or not os.path.isfile(cert_path):
        return info
    info["exists"] = True
    try:
        res = subprocess.run(
            ["openssl", "x509", "-in", cert_path, "-noout", "-subject", "-issuer", "-dates"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5
        )
        if res.returncode == 0:
            from datetime import datetime, timezone
            for line in res.stdout.splitlines():
                if line.startswith("issuer="):
                    info["issuer"] = line.split("=", 1)[1].strip()
                elif line.startswith("subject="):
                    info["subject"] = line.split("=", 1)[1].strip()
                elif line.startswith("notBefore="):
                    info["not_before"] = line.split("=", 1)[1].strip()
                elif line.startswith("notAfter="):
                    na = line.split("=", 1)[1].strip()
                    info["not_after"] = na
                    try:
                        exp_dt = datetime.strptime(na, "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)
                        info["days_left"] = max(0, (exp_dt - datetime.now(timezone.utc)).days)
                    except Exception:
                        pass
    except Exception:
        pass
    return info


@router.get("/{domain_id}/ssl")
async def get_domain_ssl(domain_id: int, current_user: dict = Depends(get_current_user)):
    """Lấy thông tin chứng chỉ SSL hiện tại của website"""
    db = await get_db_connection()
    try:
        cur = await db.execute(
            "SELECT d.*, u.parent_id FROM domains d JOIN users u ON d.user_id = u.id WHERE d.id = ?",
            (domain_id,)
        )
        domain = await cur.fetchone()
        if not domain:
            raise HTTPException(status_code=404, detail="Không tìm thấy website")
        _check_domain_access(domain, current_user)

        cert_cur = await db.execute(
            "SELECT provider, cert_path, key_path, auto_renew, expires_at FROM ssl_certificates WHERE domain_id = ? ORDER BY id DESC LIMIT 1",
            (domain_id,)
        )
        cert_row = await cert_cur.fetchone()
    finally:
        await db.close()

    clean_domain = domain["domain_name"]
    iso_u = (domain["linux_user"] or "").strip() if "linux_user" in domain.keys() else ""
    if not iso_u:
        iso_u = domain_to_linux_user(clean_domain)
    cert_path = cert_row["cert_path"] if cert_row and cert_row["cert_path"] else f"/home/{iso_u}/domains/{clean_domain}/ssl/fullchain.pem"
    key_path = cert_row["key_path"] if cert_row and cert_row["key_path"] else f"/home/{iso_u}/domains/{clean_domain}/ssl/privkey.pem"
    parsed = _parse_cert_details(cert_path)

    ws = str(domain["webserver"] or detect_running_webserver()).lower()
    conf_path = f"/usr/local/lsws/conf/vhosts/{clean_domain}/vhconf.conf" if ws == "ols" else f"/etc/nginx/conf.d/{clean_domain}.conf"
    vhost_content = read_file_privileged(conf_path)
    vhost_parsed = parse_vhost_content(vhost_content, ws, clean_domain)
    ssl_options = {
        "enableHsts": bool(vhost_parsed.get("enableHsts", False)),
        "http2Enabled": bool(vhost_parsed.get("http2Enabled", True)),
        "http3Enabled": bool(vhost_parsed.get("http3Enabled", True)),
        "enableBr": bool(vhost_parsed.get("enableBr", True)),
        "enableGzip": bool(vhost_parsed.get("enableGzip", True)),
        "secHeaders": bool(vhost_parsed.get("secHeaders", True)),
    }

    ssl_enabled = bool(domain["ssl_enabled"])
    provider = cert_row["provider"] if cert_row else ("letsencrypt" if ssl_enabled else "none")

    # Tự động đồng bộ nếu file chứng chỉ thực tế (Let's Encrypt / ZeroSSL / Custom) đã tồn tại trên ổ đĩa
    if parsed.get("exists") and parsed.get("issuer") and not ssl_enabled:
        iss_lower = parsed["issuer"].lower()
        if "self" not in iss_lower and f"cn = {clean_domain}" not in iss_lower:
            ssl_enabled = True
            if "let's encrypt" in iss_lower:
                provider = "letsencrypt"
            elif "zerossl" in iss_lower:
                provider = "zerossl"
            else:
                provider = "custom"
            db_sync = await get_db_connection()
            try:
                await db_sync.execute("UPDATE domains SET ssl_enabled = 1 WHERE id = ?", (domain_id,))
                await db_sync.execute("DELETE FROM ssl_certificates WHERE domain_id = ?", (domain_id,))
                await db_sync.execute(
                    "INSERT INTO ssl_certificates (domain_id, provider, cert_path, key_path, auto_renew) VALUES (?, ?, ?, ?, ?)",
                    (domain_id, "letsencrypt" if provider == "letsencrypt" else "custom", cert_path, key_path, 0 if provider == "custom" else 1)
                )
                await db_sync.commit()
            finally:
                await db_sync.close()

    return {
        "status": "ok",
        "ssl_enabled": ssl_enabled,
        "provider": provider,
        "cert_path": cert_path,
        "key_path": key_path,
        "auto_renew": bool(cert_row["auto_renew"]) if cert_row else True,
        "details": parsed,
        "ssl_options": ssl_options
    }


class SslOptionsUpdateRequest(BaseModel):
    enableHsts: Optional[bool] = None
    http2Enabled: Optional[bool] = None
    http3Enabled: Optional[bool] = None
    enableBr: Optional[bool] = None
    enableGzip: Optional[bool] = None
    secHeaders: Optional[bool] = None


@router.post("/{domain_id}/ssl/options")
async def update_domain_ssl_options(
    domain_id: int,
    req: SslOptionsUpdateRequest,
    current_user: dict = Depends(get_current_user),
):
    """Cập nhật nhanh các tùy chọn SSL/HTTP (HSTS, HTTP/2, HTTP/3, Brotli, Gzip, Security Headers)."""
    db = await get_db_connection()
    try:
        cur = await db.execute(
            "SELECT d.*, u.parent_id FROM domains d JOIN users u ON d.user_id = u.id WHERE d.id = ?",
            (domain_id,),
        )
        domain = await cur.fetchone()
        if not domain:
            raise HTTPException(status_code=404, detail="Không tìm thấy website")
        _check_domain_access(domain, current_user)
    finally:
        await db.close()

    vhost_req = VHostSettingsUpdateRequest(
        enableHsts=req.enableHsts,
        http2Enabled=req.http2Enabled,
        http3Enabled=req.http3Enabled,
        enableBr=req.enableBr,
        enableGzip=req.enableGzip,
        secHeaders=req.secHeaders,
    )
    return await save_domain_vhost_settings(domain_id, vhost_req, current_user)


@router.post("/{domain_id}/ssl/install")
async def install_domain_ssl(domain_id: int, req: SSLInstallRequest, background_tasks: BackgroundTasks, current_user: dict = Depends(get_current_user)):
    """Cài đặt SSL cho website qua Let's Encrypt, ZeroSSL hoặc Custom SSL (chạy qua Task Queue có log trực tiếp)"""
    import shlex
    from app.api.v1.tasks import add_system_task

    provider = (req.provider or "").strip().lower()
    if provider not in ("letsencrypt", "zerossl", "custom"):
        raise HTTPException(status_code=400, detail="Nhà cung cấp SSL không hợp lệ (chỉ hỗ trợ letsencrypt, zerossl, custom)")

    db = await get_db_connection()
    try:
        cur = await db.execute(
            "SELECT d.*, u.parent_id, u.email as owner_email FROM domains d JOIN users u ON d.user_id = u.id WHERE d.id = ?",
            (domain_id,)
        )
        domain = await cur.fetchone()
        if not domain:
            raise HTTPException(status_code=404, detail="Không tìm thấy website")
        _check_domain_access(domain, current_user)

        clean_domain = domain["domain_name"]
        iso_u = domain_to_linux_user(clean_domain)
        doc_root = domain["document_root"] or f"/home/{iso_u}/domains/{clean_domain}/public_html"
        ssl_script = "/opt/presspanel/scripts/ssl_manager.sh"
        cert_path = f"/home/{iso_u}/domains/{clean_domain}/ssl/fullchain.pem"
        key_path = f"/home/{iso_u}/domains/{clean_domain}/ssl/privkey.pem"

        if provider == "custom":
            if not req.certificate or not req.private_key:
                raise HTTPException(status_code=400, detail="Vui lòng nhập đầy đủ Private Key và Certificate (CRT/PEM)")
            if os.name != "nt":
                tmp_key = f"/tmp/pp_ssl_key_{uuid.uuid4().hex}.pem"
                tmp_crt = f"/tmp/pp_ssl_crt_{uuid.uuid4().hex}.pem"
                try:
                    with open(tmp_key, "w", encoding="utf-8") as fk:
                        fk.write(req.private_key.strip() + "\n")
                    os.chmod(tmp_key, 0o600)
                    with open(tmp_crt, "w", encoding="utf-8") as fc:
                        fc.write(req.certificate.strip() + "\n")
                    os.chmod(tmp_crt, 0o600)
                    proc = subprocess.run(
                        ["sudo", "bash", ssl_script, "custom", clean_domain, iso_u, doc_root, tmp_key, tmp_crt],
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60
                    )
                    if proc.returncode != 0:
                        err_msg = (proc.stdout or "").strip().splitlines()[-1] if proc.stdout else "Cài đặt Custom SSL thất bại"
                        raise HTTPException(status_code=400, detail=err_msg)
                finally:
                    for p in (tmp_key, tmp_crt):
                        try:
                            if os.path.exists(p):
                                os.remove(p)
                        except Exception:
                            pass
            await db.execute("DELETE FROM ssl_certificates WHERE domain_id = ?", (domain_id,))
            await db.execute(
                "INSERT INTO ssl_certificates (domain_id, provider, cert_path, key_path, auto_renew) VALUES (?, 'custom', ?, ?, 0)",
                (domain_id, cert_path, key_path)
            )
            await db.execute("UPDATE domains SET ssl_enabled = 1 WHERE id = ?", (domain_id,))
            await db.commit()
            return {"status": "ok", "message": f"Đã cài đặt Custom SSL thành công cho {clean_domain}!"}

        # Let's Encrypt / ZeroSSL -> chạy qua Task Queue để xem chi tiết log tiến trình
        domain_list = []
        if req.domains:
            for d_item in req.domains:
                d_clean = d_item.strip().lower()
                if d_clean and re.match(r"^[a-z0-9.-]{3,253}$", d_clean) and d_clean not in domain_list:
                    domain_list.append(d_clean)
        if not domain_list:
            domain_list = [clean_domain]
        if req.include_www and not clean_domain.startswith("www.") and f"www.{clean_domain}" not in domain_list:
            domain_list.append(f"www.{clean_domain}")

        domains_csv = ",".join(domain_list)
        email = (req.email or domain["owner_email"] or f"admin@{clean_domain}").strip()

        if provider == "letsencrypt":
            shell_cmd = (
                f"sudo bash {shlex.quote(ssl_script)} letsencrypt "
                f"{shlex.quote(clean_domain)} {shlex.quote(iso_u)} {shlex.quote(doc_root)} "
                f"{shlex.quote(email)} {shlex.quote(domains_csv)}"
            )
        else:
            eab_combined = f"{(req.eab_kid or '').strip()}:{(req.eab_hmac_key or '').strip()}" if (req.eab_kid and req.eab_hmac_key) else ""
            shell_cmd = (
                f"sudo bash {shlex.quote(ssl_script)} zerossl "
                f"{shlex.quote(clean_domain)} {shlex.quote(iso_u)} {shlex.quote(doc_root)} "
                f"{shlex.quote(email)} {shlex.quote(domains_csv)} {shlex.quote(eab_combined)}"
            )

        task_id = await add_system_task(
            user_id=current_user["id"],
            action_name=f"Install SSL [{provider.upper()}] - {clean_domain}",
            cmd=shell_cmd,
            background_tasks=background_tasks
        )
        return {
            "status": "ok",
            "task_id": task_id,
            "message": f"Đã khởi tạo tiến trình cấp SSL ({provider.upper()}) cho {domains_csv}."
        }
    finally:
        await db.close()


@router.post("/{domain_id}/ssl/renew")
async def renew_domain_ssl(domain_id: int, current_user: dict = Depends(get_current_user)):
    """Gia hạn chứng chỉ SSL cho website"""
    db = await get_db_connection()
    try:
        cur = await db.execute(
            "SELECT d.*, u.parent_id FROM domains d JOIN users u ON d.user_id = u.id WHERE d.id = ?",
            (domain_id,)
        )
        domain = await cur.fetchone()
        if not domain:
            raise HTTPException(status_code=404, detail="Không tìm thấy website")
        _check_domain_access(domain, current_user)

        clean_domain = domain["domain_name"]
        iso_u = domain_to_linux_user(clean_domain)
        doc_root = domain["document_root"] or f"/home/{iso_u}/domains/{clean_domain}/public_html"
        if os.name != "nt":
            proc = subprocess.run(
                ["sudo", "bash", "/opt/presspanel/scripts/ssl_manager.sh", "renew", clean_domain, iso_u, doc_root],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=180
            )
            if proc.returncode != 0:
                err_msg = (proc.stdout or "").strip().splitlines()[-1] if proc.stdout else "Gia hạn SSL thất bại"
                raise HTTPException(status_code=400, detail=err_msg)
        return {"status": "ok", "message": f"Đã gia hạn chứng chỉ SSL thành công cho {clean_domain}!"}
    finally:
        await db.close()


@router.post("/{domain_id}/ssl/disable")
async def disable_domain_ssl(domain_id: int, current_user: dict = Depends(get_current_user)):
    """Tắt và gỡ bỏ chứng chỉ SSL khỏi website"""
    db = await get_db_connection()
    try:
        cur = await db.execute(
            "SELECT d.*, u.parent_id FROM domains d JOIN users u ON d.user_id = u.id WHERE d.id = ?",
            (domain_id,)
        )
        domain = await cur.fetchone()
        if not domain:
            raise HTTPException(status_code=404, detail="Không tìm thấy website")
        _check_domain_access(domain, current_user)

        clean_domain = domain["domain_name"]
        iso_u = domain_to_linux_user(clean_domain)
        doc_root = domain["document_root"] or f"/home/{iso_u}/domains/{clean_domain}/public_html"
        if os.name != "nt":
            subprocess.run(
                ["sudo", "bash", "/opt/presspanel/scripts/ssl_manager.sh", "disable", clean_domain, iso_u, doc_root],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60, check=False
            )
        await db.execute("DELETE FROM ssl_certificates WHERE domain_id = ?", (domain_id,))
        await db.execute("UPDATE domains SET ssl_enabled = 0 WHERE id = ?", (domain_id,))
        await db.commit()
        return {"status": "ok", "message": f"Đã tắt SSL cho {clean_domain}!"}
    finally:
        await db.close()


@router.post("/{domain_id}/clear-logs")
async def clear_domain_logs(domain_id: int, log_type: str = Query("all"), current_user: dict = Depends(get_current_user)):
    """Làm sạch file nhật ký của website"""
    db = await get_db_connection()
    cursor = await db.execute("SELECT d.*, u.parent_id FROM domains d JOIN users u ON d.user_id = u.id WHERE d.id = ?", (domain_id,))
    domain = await cursor.fetchone()
    await db.close()
    if not domain:
        raise HTTPException(status_code=404, detail="Không tìm thấy website này")
    _check_domain_access(domain, current_user)

    clean_domain = domain["domain_name"]
    isolated_user = domain_to_linux_user(clean_domain)
    log_dir = f"/home/{isolated_user}/domains/{clean_domain}/logs"
    for fname in ["access.log", "error.log"]:
        fpath = os.path.join(log_dir, fname)
        if os.path.exists(fpath):
            try:
                with open(fpath, "w") as f:
                    pass
            except Exception:
                pass
    return {"status": "success", "message": "Đã dọn dẹp toàn bộ nhật ký log thành công!"}


class DomainAliasAddRequest(BaseModel):
    aliases: str


def _can_manage_domain_aliases(current_user: dict, domain: dict) -> bool:
    if current_user.get("role") == "admin":
        return True
    if current_user.get("web_domain_id") and int(current_user.get("web_domain_id")) == int(domain.get("id") or 0):
        return True
    uid = current_user.get("id")
    return uid == domain.get("user_id") or uid == domain.get("parent_id")


@router.get("/{domain_id}/aliases")
async def get_domain_aliases(domain_id: int, current_user: dict = Depends(get_current_user)):
    """Lấy danh sách Alias Domains của Web Application (tự đồng bộ từ cấu hình vhost nếu DB đang trống)."""
    db = await get_db_connection()
    await _ensure_domain_resource_columns(db)
    try:
        cur = await db.execute(
            "SELECT d.*, u.parent_id FROM domains d LEFT JOIN users u ON d.user_id = u.id WHERE d.id = ?",
            (domain_id,),
        )
        row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy website!")
        domain = dict(row)
        if not _can_manage_domain_aliases(current_user, domain):
            raise HTTPException(status_code=403, detail="Bạn không có quyền xem alias domain của website này!")

        clean_domain = str(domain.get("domain_name") or "").strip().lower()
        ws = str(domain.get("webserver") or detect_running_webserver()).lower()
        al_list, _ = _parse_and_normalize_aliases(domain.get("aliases") or "", clean_domain)
        if not al_list and platform.system() == "Linux":
            al_list = _read_aliases_from_vhost_file(clean_domain, ws)
            if al_list:
                await db.execute("UPDATE domains SET aliases = ? WHERE id = ?", (", ".join(al_list), domain_id))
                await db.commit()
        return {
            "status": "ok",
            "domain_id": domain_id,
            "domain_name": clean_domain,
            "aliases": ", ".join(al_list),
            "alias_list": al_list,
        }
    finally:
        await db.close()


@router.post("/{domain_id}/aliases")
async def add_domain_aliases(domain_id: int, req: DomainAliasAddRequest, current_user: dict = Depends(get_current_user)):
    """Thêm một hoặc nhiều Alias Domain cho Web Application và đồng bộ cấu hình Nginx / OpenLiteSpeed."""
    db = await get_db_connection()
    await _ensure_domain_resource_columns(db)
    try:
        cur = await db.execute(
            "SELECT d.*, u.parent_id FROM domains d LEFT JOIN users u ON d.user_id = u.id WHERE d.id = ?",
            (domain_id,),
        )
        row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy website!")
        domain = dict(row)
        if not _can_manage_domain_aliases(current_user, domain):
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản lý alias domain của website này!")
        if int(domain.get("is_system") or 0) == 1:
            raise HTTPException(status_code=400, detail="Không thể thêm alias domain cho ứng dụng hệ thống!")

        clean_domain = str(domain.get("domain_name") or "").strip().lower()
        ws = str(domain.get("webserver") or detect_running_webserver()).lower()

        new_aliases, invalid_list = _parse_and_normalize_aliases(req.aliases, clean_domain)
        if invalid_list:
            raise HTTPException(status_code=400, detail=f"Tên miền phụ không hợp lệ: {', '.join(invalid_list)}")
        if not new_aliases:
            raise HTTPException(status_code=400, detail="Vui lòng nhập ít nhất 1 alias domain hợp lệ (khác tên miền chính)!")

        all_cur = await db.execute("SELECT id, domain_name, COALESCE(aliases, '') as aliases FROM domains")
        all_rows = await all_cur.fetchall()
        for r in all_rows:
            r_id = int(r["id"])
            r_dom = str(r["domain_name"] or "").strip().lower()
            r_aliases, _ = _parse_and_normalize_aliases(r["aliases"] or "", r_dom)
            for cand in new_aliases:
                if cand in (r_dom, f"www.{r_dom}"):
                    raise HTTPException(status_code=400, detail=f"Tên miền '{cand}' đang là tên miền chính của website {r_dom}!")
                if r_id != domain_id and cand in r_aliases:
                    raise HTTPException(status_code=400, detail=f"Alias '{cand}' đã được gắn cho website {r_dom}!")

        existing, _ = _parse_and_normalize_aliases(domain.get("aliases") or "", clean_domain)
        merged = existing + [a for a in new_aliases if a not in existing]
        if len(merged) == len(existing):
            return {
                "status": "ok",
                "message": "Các alias domain này đã tồn tại trên website.",
                "aliases": ", ".join(merged),
                "alias_list": merged,
            }

        ok_ws, ws_msg = _sync_domain_aliases_to_webserver(clean_domain, ws, merged)
        if not ok_ws:
            raise HTTPException(status_code=400, detail=ws_msg)

        await db.execute("UPDATE domains SET aliases = ? WHERE id = ?", (", ".join(merged), domain_id))
        await db.commit()
        return {
            "status": "ok",
            "message": f"Đã thêm {len(merged) - len(existing)} alias domain cho {clean_domain}!",
            "aliases": ", ".join(merged),
            "alias_list": merged,
        }
    finally:
        await db.close()


@router.delete("/{domain_id}/aliases")
async def delete_domain_alias(domain_id: int, alias: str = Query(...), current_user: dict = Depends(get_current_user)):
    """Xóa một Alias Domain khỏi Web Application và cập nhật cấu hình Nginx / OpenLiteSpeed."""
    db = await get_db_connection()
    await _ensure_domain_resource_columns(db)
    try:
        cur = await db.execute(
            "SELECT d.*, u.parent_id FROM domains d LEFT JOIN users u ON d.user_id = u.id WHERE d.id = ?",
            (domain_id,),
        )
        row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy website!")
        domain = dict(row)
        if not _can_manage_domain_aliases(current_user, domain):
            raise HTTPException(status_code=403, detail="Bạn không có quyền quản lý alias domain của website này!")

        clean_domain = str(domain.get("domain_name") or "").strip().lower()
        ws = str(domain.get("webserver") or detect_running_webserver()).lower()
        target = str(alias or "").strip().lower()

        existing, _ = _parse_and_normalize_aliases(domain.get("aliases") or "", clean_domain)
        if target not in existing:
            raise HTTPException(status_code=404, detail=f"Không tìm thấy alias '{target}' trên website {clean_domain}!")

        updated = [a for a in existing if a != target]
        ok_ws, ws_msg = _sync_domain_aliases_to_webserver(clean_domain, ws, updated)
        if not ok_ws:
            raise HTTPException(status_code=400, detail=ws_msg)

        await db.execute("UPDATE domains SET aliases = ? WHERE id = ?", (", ".join(updated), domain_id))
        await db.commit()
        return {
            "status": "ok",
            "message": f"Đã xóa alias '{target}' khỏi {clean_domain}!",
            "aliases": ", ".join(updated),
            "alias_list": updated,
        }
    finally:
        await db.close()


@router.post("/{domain_id}/preview-token")
async def generate_domain_preview_token(domain_id: int, current_user: dict = Depends(get_current_user)):
    """Tạo URL Preview tạm thời (reverse proxy qua PressPanel) khi tên miền chưa trỏ DNS về server."""
    from app.api.v1.preview import create_preview_token

    db = await get_db_connection()
    try:
        cur = await db.execute("SELECT id, user_id, reseller_id, domain_name FROM domains WHERE id = ? LIMIT 1", (domain_id,))
        row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy website!")
        domain = dict(row)
        if not _can_manage_domain_aliases(current_user, domain):
            raise HTTPException(status_code=403, detail="Bạn không có quyền preview website này!")
        pt = create_preview_token(int(domain["id"]), int(current_user["id"]))
        return {
            "status": "ok",
            "preview_url": f"/_preview/{domain['id']}/?pt={pt}",
            "domain_name": domain["domain_name"],
        }
    finally:
        await db.close()




