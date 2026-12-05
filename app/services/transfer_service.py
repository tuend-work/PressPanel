import asyncio
import json
import os
import re
import secrets
import shlex
import shutil
import stat
import string
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.core.security import get_password_hash
from app.db.session import get_db_connection
from app.executor.gatekeeper import run_gatekeeper
from app.services.hierarchy_service import allocate_unique_linux_username, build_slice_name

TRANSFER_LOG_DIR = "/opt/presspanel/logs/transfer"
os.makedirs(TRANSFER_LOG_DIR, exist_ok=True)

SUPPORTED_PLATFORMS: List[Dict[str, Any]] = [
    {
        "id": "directadmin",
        "name": "DirectAdmin",
        "status": "active",
        "description": "Chuyển toàn bộ User, Website, Database, SSL và Cron Job từ server DirectAdmin.",
        "methods": [
            {"id": "rsync_ssh", "name": "Rsync SSH", "available": True},
            {"id": "da_api", "name": "DirectAdmin API Backup (Sắp ra mắt)", "available": False},
        ],
    },
    {
        "id": "cpanel",
        "name": "cPanel / WHM",
        "status": "coming_soon",
        "description": "Hỗ trợ chuyển đổi tài khoản từ cPanel / WHM qua Rsync SSH & pkgacct.",
        "methods": [{"id": "rsync_ssh", "name": "Rsync SSH", "available": False}],
    },
    {
        "id": "plesk",
        "name": "Plesk",
        "status": "coming_soon",
        "description": "Hỗ trợ chuyển đổi subscription, domain và database từ Plesk.",
        "methods": [{"id": "rsync_ssh", "name": "Rsync SSH", "available": False}],
    },
    {
        "id": "aapanel",
        "name": "aaPanel / BT",
        "status": "coming_soon",
        "description": "Hỗ trợ chuyển đổi website và database từ aaPanel / Baota.",
        "methods": [{"id": "rsync_ssh", "name": "Rsync SSH", "available": False}],
    },
]

_ACTIVE_JOBS: Dict[str, Dict[str, Any]] = {}


@dataclass
class SSHConnectionConfig:
    host: str
    port: int = 22
    username: str = "root"
    auth_type: str = "password"  # 'password' | 'private_key'
    password: str = ""
    private_key: str = ""


class SSHRunner:
    """Trình chạy SSH/Rsync hỗ trợ cả Password (sshpass/SSH_ASKPASS) và Private Key tạm thời."""

    def __init__(self, cfg: SSHConnectionConfig):
        self.cfg = cfg
        self._tmp_dir: Optional[str] = None
        self._key_path: Optional[str] = None
        self._askpass_path: Optional[str] = None
        self._has_sshpass: bool = bool(shutil.which("sshpass"))

    def __enter__(self) -> "SSHRunner":
        self._tmp_dir = tempfile.mkdtemp(prefix="pp_transfer_")
        if self.cfg.auth_type == "private_key" and self.cfg.private_key.strip():
            self._key_path = os.path.join(self._tmp_dir, "id_key")
            key_text = self.cfg.private_key.replace("\r\n", "\n").strip() + "\n"
            with open(self._key_path, "w", encoding="utf-8") as f:
                f.write(key_text)
            os.chmod(self._key_path, stat.S_IRUSR | stat.S_IWUSR)
        elif self.cfg.auth_type == "password" and not self._has_sshpass:
            self._askpass_path = os.path.join(self._tmp_dir, "askpass.sh")
            pw_quoted = shlex.quote(self.cfg.password or "")
            with open(self._askpass_path, "w", encoding="utf-8") as f:
                f.write(f"#!/bin/sh\nprintf '%s\\n' {pw_quoted}\n")
            os.chmod(self._askpass_path, stat.S_IRWXU)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._tmp_dir and os.path.isdir(self._tmp_dir):
            shutil.rmtree(self._tmp_dir, ignore_errors=True)

    def _base_ssh_opts(self) -> List[str]:
        opts = [
            "-p", str(int(self.cfg.port or 22)),
            "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null",
            "-o", "ConnectTimeout=15",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=3",
            "-o", "LogLevel=ERROR",
        ]
        if self._key_path:
            opts.extend(["-i", self._key_path, "-o", "BatchMode=yes", "-o", "PubkeyAuthentication=yes"])
        else:
            opts.extend(["-o", "PubkeyAuthentication=no", "-o", "PreferredAuthentications=password,keyboard-interactive"])
        return opts

    def _build_env(self) -> Dict[str, str]:
        env = os.environ.copy()
        if self.cfg.auth_type == "password":
            if self._has_sshpass:
                env["SSHPASS"] = self.cfg.password or ""
            elif self._askpass_path:
                env["SSH_ASKPASS"] = self._askpass_path
                env["SSH_ASKPASS_REQUIRE"] = "force"
                env["DISPLAY"] = env.get("DISPLAY") or ":0"
        return env

    def build_ssh_cmd(self, remote_cmd: str) -> List[str]:
        target = f"{self.cfg.username}@{self.cfg.host}"
        cmd = ["ssh", *self._base_ssh_opts(), target, remote_cmd]
        if self.cfg.auth_type == "password" and self._has_sshpass:
            return ["sshpass", "-e", *cmd]
        return cmd

    def build_rsync_cmd(
        self,
        remote_path: str,
        local_path: str,
        delete_extra: bool = False,
        bwlimit_kbps: int = 0,
        excludes: Optional[List[str]] = None,
    ) -> List[str]:
        ssh_opts_for_rsync = ["ssh", *self._base_ssh_opts()]
        cmd: List[str] = [
            "rsync",
            "-az",
            "--no-owner",
            "--no-group",
            "--info=progress2",
            "-e",
            " ".join(shlex.quote(x) for x in ssh_opts_for_rsync),
        ]
        if delete_extra:
            cmd.append("--delete")
        if bwlimit_kbps and int(bwlimit_kbps) > 0:
            cmd.append(f"--bwlimit={int(bwlimit_kbps)}")
        for ex in (excludes or []):
            ex_clean = str(ex).strip()
            if ex_clean:
                cmd.extend(["--exclude", ex_clean])

        target = f"{self.cfg.username}@{self.cfg.host}:{remote_path}"
        cmd.extend([target, local_path])
        if self.cfg.auth_type == "password" and self._has_sshpass:
            return ["sshpass", "-e", *cmd]
        return cmd

    async def run_ssh(self, remote_cmd: str, timeout: int = 30) -> Tuple[int, str, str]:
        cmd = self.build_ssh_cmd(remote_cmd)
        env = self._build_env()
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            start_new_session=True,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
            return 124, "", f"SSH timeout sau {timeout}s"
        return (
            proc.returncode or 0,
            stdout_b.decode("utf-8", errors="replace"),
            stderr_b.decode("utf-8", errors="replace"),
        )


class BaseTransferAdapter:
    platform_id: str = "base"

    async def discover_users(self, ssh_cfg: SSHConnectionConfig) -> Dict[str, Any]:
        raise NotImplementedError


_DA_DISCOVERY_SCRIPT = r"""
import json, os, re, shutil, subprocess, sys

da_users_dir = "/usr/local/directadmin/data/users"
if not os.path.isdir(da_users_dir):
    print(json.dumps({"error": "Không tìm thấy thư mục /usr/local/directadmin/data/users trên server này."}))
    sys.exit(0)

def parse_kv(path):
    res = {}
    if not os.path.isfile(path):
        return res
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if "=" in line:
                    k, v = line.split("=", 1)
                    res[k.strip()] = v.strip()
    except Exception:
        pass
    return res

def dir_size_mb(path):
    real_p = os.path.realpath(path)
    if not os.path.isdir(real_p):
        return 0.0
    try:
        r = subprocess.run(["du", "-skL", real_p], capture_output=True, text=True, timeout=8)
        if r.returncode == 0 and r.stdout.strip():
            kb = float(r.stdout.strip().split()[0])
            return round(kb / 1024.0, 2)
    except Exception:
        pass
    return 0.0

def find_mysql_bin():
    for cand in ("mysql", "mariadb"):
        p = shutil.which(cand)
        if p:
            return p
    for p in ("/usr/bin/mysql", "/usr/bin/mariadb", "/usr/local/mysql/bin/mysql", "/usr/local/bin/mysql"):
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return "mysql"

def run_da_mysql(query):
    mysql_bin = find_mysql_bin()
    env = os.environ.copy()
    my_cnf = "/usr/local/directadmin/conf/my.cnf"
    mysql_conf = "/usr/local/directadmin/conf/mysql.conf"
    cmds = []
    if os.path.isfile(my_cnf):
        cmds.append(([mysql_bin, f"--defaults-extra-file={my_cnf}", "-N", "-B", "-e", query], env))
    if os.path.isfile(mysql_conf):
        mc = parse_kv(mysql_conf)
        u = mc.get("user", "").strip()
        p = mc.get("passwd", "").strip()
        h = mc.get("host", "").strip()
        port = mc.get("port", "").strip()
        sock = mc.get("socket", "").strip()
        if u:
            e2 = env.copy()
            if p:
                e2["MYSQL_PWD"] = p
            c2 = [mysql_bin, "-u", u]
            if h and h not in ("localhost", "127.0.0.1"):
                c2.extend(["-h", h])
            elif h == "127.0.0.1":
                c2.extend(["-h", "127.0.0.1"])
            if port:
                c2.extend(["-P", port])
            if sock:
                c2.extend(["-S", sock])
            c2.extend(["-N", "-B", "-e", query])
            cmds.append((c2, e2))
    cmds.append(([mysql_bin, "-N", "-B", "-e", query], env))
    for cmd_args, cmd_env in cmds:
        try:
            r = subprocess.run(cmd_args, capture_output=True, text=True, timeout=15, env=cmd_env)
            if r.returncode == 0:
                return r.stdout
        except Exception:
            pass
    return ""

# Lay danh sach DB va dung luong tu MySQL/MariaDB neu co
db_sizes = {}
q = "SELECT table_schema, ROUND(SUM(data_length + index_length) / 1048576, 2) FROM information_schema.tables GROUP BY table_schema;"
out_q = run_da_mysql(q)
if out_q:
    for line in out_q.splitlines():
        parts = line.split("\t")
        if parts and parts[0]:
            try:
                db_sizes[parts[0]] = float(parts[1]) if len(parts) > 1 and parts[1] not in ("NULL", "") else 0.0
            except Exception:
                db_sizes[parts[0]] = 0.0
out_show = run_da_mysql("SHOW DATABASES;")
if out_show:
    for line in out_show.splitlines():
        dn = line.strip()
        if dn and dn not in db_sizes:
            db_sizes[dn] = 0.0

# Fallback neu MySQL CLI khong truy cap duoc: quet thu muc /var/lib/mysql
if not db_sizes and os.path.isdir("/var/lib/mysql"):
    sys_dirs = {"mysql", "information_schema", "performance_schema", "sys", "#innodb_temp", "#innodb_redo"}
    try:
        for entry in os.listdir("/var/lib/mysql"):
            ep = os.path.join("/var/lib/mysql", entry)
            if os.path.isdir(ep) and entry not in sys_dirs and not entry.startswith("#"):
                db_sizes[entry] = dir_size_mb(ep)
    except Exception:
        pass

all_dbs = list(db_sizes.keys())
users_out = []

for uname in sorted(os.listdir(da_users_dir)):
    upath = os.path.join(da_users_dir, uname)
    if not os.path.isdir(upath):
        continue
    uconf = parse_kv(os.path.join(upath, "user.conf"))
    if not uconf:
        continue
    utype = uconf.get("usertype", "user")
    if uname == "admin" and not os.path.isfile(os.path.join(upath, "domains.list")):
        continue

    domains_list = []
    dlist_file = os.path.join(upath, "domains.list")
    if os.path.isfile(dlist_file):
        with open(dlist_file, "r", encoding="utf-8", errors="ignore") as f:
            domains_list = [x.strip().lower() for x in f if x.strip()]

    dom_items = []
    ssl_count = 0
    for dom in domains_list:
        dconf = parse_kv(os.path.join(upath, "domains", f"{dom}.conf"))
        cert_file = os.path.join(upath, "domains", f"{dom}.cert")
        key_file = os.path.join(upath, "domains", f"{dom}.key")
        has_cert = os.path.isfile(cert_file) and os.path.isfile(key_file) and os.path.getsize(cert_file) > 50
        if has_cert:
            ssl_count += 1
        php_sel = dconf.get("php1_select", "1")
        pub_path = f"/home/{uname}/domains/{dom}/public_html"
        size_mb = dir_size_mb(pub_path)
        if size_mb == 0.0:
            dom_usage = parse_kv(os.path.join(upath, "domains", f"{dom}.usage"))
            try:
                if dom_usage.get("quota"):
                    size_mb = round(float(dom_usage["quota"]), 2)
            except Exception:
                pass
        dom_items.append({
            "domain_name": dom,
            "ssl_enabled": dconf.get("ssl", "OFF").upper() == "ON" or has_cert,
            "has_cert": has_cert,
            "php_select": php_sel,
            "size_mb": size_mb,
            "public_html_exists": os.path.isdir(pub_path),
            "is_subdomain": False,
            "parent_domain": "",
            "remote_sub_path": "",
        })
        sub_file = os.path.join(upath, "domains", f"{dom}.subdomains")
        if os.path.isfile(sub_file):
            try:
                with open(sub_file, "r", encoding="utf-8", errors="ignore") as sf:
                    for sline in sf:
                        sub_name = sline.strip().lower()
                        if not sub_name or sub_name.startswith("#"):
                            continue
                        sub_fqdn = f"{sub_name}.{dom}"
                        sub_pub = f"/home/{uname}/domains/{dom}/public_html/{sub_name}"
                        sub_size = dir_size_mb(sub_pub)
                        dom_items.append({
                            "domain_name": sub_fqdn,
                            "ssl_enabled": False,
                            "has_cert": False,
                            "php_select": php_sel,
                            "size_mb": sub_size,
                            "public_html_exists": os.path.isdir(sub_pub),
                            "is_subdomain": True,
                            "parent_domain": dom,
                            "remote_sub_path": sub_pub,
                        })
            except Exception:
                pass

    # Databases thuoc user (<uname>_*)
    prefix = f"{uname}_"
    user_dbs = []
    for dbn in sorted(all_dbs):
        if dbn.startswith(prefix):
            user_dbs.append({
                "db_name": dbn,
                "size_mb": db_sizes.get(dbn, 0.0),
            })

    # Crontab
    crons = []
    cron_file = os.path.join(upath, "crontab.conf")
    if os.path.isfile(cron_file):
        with open(cron_file, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    _, val = line.split("=", 1)
                    val = val.strip()
                    if val:
                        crons.append(val)

    total_mb = round(sum(d["size_mb"] for d in dom_items) + sum(db["size_mb"] for db in user_dbs), 2)
    if total_mb == 0.0:
        u_usage = parse_kv(os.path.join(upath, "user.usage"))
        try:
            if u_usage.get("quota"):
                total_mb = round(float(u_usage["quota"]), 2)
        except Exception:
            pass
    users_out.append({
        "username": uname,
        "usertype": utype,
        "creator": uconf.get("creator", "admin"),
        "email": uconf.get("email", f"{uname}@localhost"),
        "package": uconf.get("package", "default"),
        "suspended": uconf.get("suspended", "no").lower() == "yes",
        "domains": dom_items,
        "databases": user_dbs,
        "crons": crons,
        "ssl_count": ssl_count,
        "total_size_mb": total_mb,
    })

print(json.dumps({"status": "ok", "users": users_out}))
"""


class DirectAdminAdapter(BaseTransferAdapter):
    platform_id = "directadmin"

    async def discover_users(self, ssh_cfg: SSHConnectionConfig) -> Dict[str, Any]:
        with SSHRunner(ssh_cfg) as runner:
            cmd = f"python3 - <<'PYEOF'\n{_DA_DISCOVERY_SCRIPT}\nPYEOF"
            rc, out, err = await runner.run_ssh(cmd, timeout=120)
            if rc != 0 and not out.strip():
                raise RuntimeError(err.strip() or f"Kết nối SSH thất bại (mã {rc}).")

            raw = out.strip()
            if not raw:
                raise RuntimeError(err.strip() or "Server DirectAdmin không trả về dữ liệu.")
            try:
                data = json.loads(raw.splitlines()[-1])
            except Exception:
                raise RuntimeError(f"Không thể phân tích dữ liệu từ DirectAdmin: {raw[:300]}")

            if data.get("error"):
                raise RuntimeError(data["error"])

            users = data.get("users") or []

        # Đối chiếu với PressPanel DB để gắn cảnh báo xung đột
        db = await get_db_connection()
        try:
            u_cur = await db.execute("SELECT username FROM users")
            existing_users = {str(r["username"]).lower() for r in await u_cur.fetchall()}
            d_cur = await db.execute("SELECT domain_name FROM domains")
            existing_domains = {str(r["domain_name"]).lower() for r in await d_cur.fetchall()}
            db_cur = await db.execute("SELECT db_name FROM databases")
            existing_dbs = {str(r["db_name"]) for r in await db_cur.fetchall()}
        finally:
            await db.close()

        for u in users:
            ut = str(u.get("usertype") or "user").lower()
            target_uname = u["username"] if ut == "reseller" else f"da_{u['username']}"
            u["target_username"] = target_uname
            u["exists_in_panel"] = target_uname.lower() in existing_users
            for d in u.get("domains", []):
                d["exists_in_panel"] = d["domain_name"].lower() in existing_domains
            for db_item in u.get("databases", []):
                db_item["exists_in_panel"] = db_item["db_name"] in existing_dbs

        return {"status": "ok", "platform": "directadmin", "users": users}


def get_adapter(platform: str) -> BaseTransferAdapter:
    if platform == "directadmin":
        return DirectAdminAdapter()
    raise ValueError(f"Nền tảng '{platform}' chưa được hỗ trợ.")


def _append_log(log_file: str, message: str):
    ts = time.strftime("%H:%M:%S")
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(f"[{ts}] {message.rstrip()}\n")


async def _update_job(job_id: str, **fields):
    if not fields:
        return
    cols = ", ".join(f"{k} = ?" for k in fields.keys())
    vals = list(fields.values()) + [job_id]
    db = await get_db_connection()
    try:
        await db.execute(f"UPDATE transfer_jobs SET {cols} WHERE id = ?", vals)
        await db.commit()
    finally:
        await db.close()


async def _update_item(item_id: int, **fields):
    if not fields:
        return
    cols = ", ".join(f"{k} = ?" for k in fields.keys())
    vals = list(fields.values()) + [item_id]
    db = await get_db_connection()
    try:
        await db.execute(f"UPDATE transfer_job_items SET {cols} WHERE id = ?", vals)
        await db.commit()
    finally:
        await db.close()


def _domain_to_linux_user(domain: str) -> str:
    clean = re.sub(r"^(https?://)?(www\.)?", "", domain.strip().lower())
    clean = re.sub(r"[^a-z0-9]", "", clean)
    return (clean[:32] or "webuser")


def _detect_webserver_default() -> str:
    if os.path.exists("/usr/local/lsws/bin/lswsctrl"):
        return "ols"
    return "nginx"


async def _ensure_presspanel_user(
    da_username: str,
    target_username: str,
    email: str,
    package_id: Optional[int],
    conflict_policy: str,
    admin_id: int,
    log_file: str,
    usertype: str = "user",
    creator: str = "",
) -> Tuple[Optional[Dict[str, Any]], str]:
    """Tạo hoặc lấy PressPanel Reseller / Hosting User (da_<username>) theo conflict_policy ('skip' | 'overwrite')."""
    target_role = "reseller" if str(usertype).lower() == "reseller" else "user"
    panel_username = (target_username or da_username).strip()
    db = await get_db_connection()
    try:
        cur = await db.execute("SELECT * FROM users WHERE LOWER(username) = LOWER(?)", (panel_username,))
        existing = await cur.fetchone()
        if existing:
            user_dict = dict(existing)
            if conflict_policy == "skip":
                _append_log(log_file, f"  [{target_role.title()}] '{panel_username}' đã tồn tại -> Bỏ qua tạo mới, giữ nguyên tài khoản hiện có.")
            else:
                _append_log(log_file, f"  [{target_role.title()}] '{panel_username}' đã tồn tại -> Chế độ Overwrite/Sync trên tài khoản hiện có.")
            return user_dict, "existing"

        # Nếu là user thuộc một Reseller đã có trên PressPanel thì tự động gắn reseller_id
        assigned_reseller_id = None
        eff_parent_id = admin_id
        if target_role == "user" and creator and creator.lower() not in ("admin", "root"):
            r_cur = await db.execute("SELECT id FROM users WHERE LOWER(username) = LOWER(?) AND role = 'reseller'", (creator.strip(),))
            r_row = await r_cur.fetchone()
            if r_row:
                assigned_reseller_id = int(r_row["id"])
                eff_parent_id = assigned_reseller_id

        # Lấy package info
        pkg_row = None
        if package_id and target_role == "user":
            p_cur = await db.execute("SELECT * FROM packages WHERE id = ?", (int(package_id),))
            p_f = await p_cur.fetchone()
            if p_f:
                pkg_row = dict(p_f)
        if not pkg_row:
            p_cur = await db.execute("SELECT * FROM packages WHERE package_type = ? ORDER BY id ASC LIMIT 1", (target_role,))
            p_f = await p_cur.fetchone()
            if p_f:
                pkg_row = dict(p_f)

        eff_pkg_id = int(pkg_row["id"]) if pkg_row else 2
        eff_cpu = int(pkg_row.get("cpu_pct") or 100) if pkg_row else 100
        eff_mem = int(pkg_row.get("mem_mb") or 1024) if pkg_row else 1024
        eff_disk = int(pkg_row.get("disk_mb") or 10240) if pkg_row else 10240
        eff_io = int(pkg_row.get("io_weight") or 100) if pkg_row else 100
        eff_pids = int(pkg_row.get("pids_max") or 100) if pkg_row else 100

        taken_cur = await db.execute("SELECT linux_user FROM users")
        taken_set = {str(r["linux_user"]).lower() for r in await taken_cur.fetchall() if r["linux_user"]}
        linux_u = allocate_unique_linux_username(panel_username, taken_set)

        res = await run_gatekeeper("user", "create", linux_u, str(eff_disk))
        if res.get("status") == "error":
            raise RuntimeError(f"Không thể tạo Linux user '{linux_u}': {res.get('message')}")

        rand_pw = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(16))
        pwd_hash = get_password_hash(rand_pw)

        safe_email = (email or "").strip() or f"{panel_username}@transferred.local"
        e_cur = await db.execute("SELECT id FROM users WHERE LOWER(email) = LOWER(?)", (safe_email,))
        if await e_cur.fetchone():
            safe_email = f"{panel_username}.{secrets.token_hex(2)}@transferred.local"

        await db.execute(
            """
            INSERT INTO users (parent_id, reseller_id, username, linux_user, password_hash, email, role, package_id, cpu_pct, mem_mb, disk_mb, io_weight, pids_max, allow_ssh, direct_login_enabled, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 1, 'active')
            """,
            (eff_parent_id, assigned_reseller_id, panel_username, linux_u, pwd_hash, safe_email, target_role, eff_pkg_id, eff_cpu, eff_mem, eff_disk, eff_io, eff_pids),
        )
        await db.commit()

        u_cur = await db.execute("SELECT * FROM users WHERE username = ?", (panel_username,))
        created = dict(await u_cur.fetchone())
        slice_n = build_slice_name(target_role, int(created["id"]), parent_id=eff_parent_id, reseller_id=assigned_reseller_id)
        if target_role == "reseller":
            await db.execute("UPDATE users SET slice_name = ?, reseller_id = ? WHERE id = ?", (slice_n, int(created["id"]), int(created["id"])))
            created["reseller_id"] = int(created["id"])
        else:
            await db.execute("UPDATE users SET slice_name = ? WHERE id = ?", (slice_n, int(created["id"])))
        await db.commit()
        created["slice_name"] = slice_n
        _append_log(log_file, f"  [{target_role.title()}] Đã tạo {target_role} '{panel_username}' (linux_user={linux_u}, plan={eff_pkg_id}).")
        return created, "created"
    finally:
        await db.close()


async def _ensure_presspanel_domain(
    owner_user: Dict[str, Any],
    domain_name: str,
    php_version: str,
    conflict_policy: str,
    log_file: str,
) -> Tuple[Optional[Dict[str, Any]], bool]:
    """Tạo hoặc lấy domain trên PressPanel. Trả về (domain_row, should_sync_files)."""
    clean_domain = domain_name.strip().lower()
    db = await get_db_connection()
    try:
        cur = await db.execute("SELECT * FROM domains WHERE LOWER(domain_name) = ?", (clean_domain,))
        existing = await cur.fetchone()
        if existing:
            d_dict = dict(existing)
            if conflict_policy == "skip":
                _append_log(log_file, f"  [Domain] '{clean_domain}' đã tồn tại -> Bỏ qua theo chính sách Skip.")
                return d_dict, False
            _append_log(log_file, f"  [Domain] '{clean_domain}' đã tồn tại -> Đồng bộ ghi đè vào {d_dict['document_root']}.")
            return d_dict, True

        isolated_user = _domain_to_linux_user(clean_domain)
        doc_root = f"/home/{isolated_user}/domains/{clean_domain}/public_html"
        ws = _detect_webserver_default()
        php_ver = php_version if php_version in ("7.4", "8.0", "8.1", "8.2", "8.3", "8.4") else "8.2"

        res = await run_gatekeeper("vhost", "add", isolated_user, clean_domain, ws, php_ver, owner_user["username"])
        if res.get("status") == "error":
            raise RuntimeError(f"Lỗi tạo VirtualHost cho {clean_domain}: {res.get('message')}")

        await run_gatekeeper(
            "cgroup", "set-user", "1", owner_user["username"],
            str(owner_user.get("cpu_pct") or 100), str(owner_user.get("mem_mb") or 1024), "100", "100"
        )
        if owner_user["username"] != isolated_user:
            await run_gatekeeper("cgroup", "attach-child", owner_user["username"], isolated_user)
            await run_gatekeeper("cgroup", "sync", owner_user["username"])

        await db.execute(
            """
            INSERT INTO domains (user_id, reseller_id, linux_user, domain_name, document_root, webserver, php_version, allow_ssh, rate_limit)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1, '0')
            """,
            (owner_user["id"], owner_user.get("reseller_id"), isolated_user, clean_domain, doc_root, ws, php_ver),
        )
        cur2 = await db.execute("SELECT * FROM domains WHERE domain_name = ?", (clean_domain,))
        d_row = dict(await cur2.fetchone())
        try:
            from app.api.v1.domains import _ensure_application_user_for_domain
            await _ensure_application_user_for_domain(
                db,
                domain_id=d_row["id"],
                domain_name=clean_domain,
                isolated_user=isolated_user,
                owner_user_id=owner_user["id"],
                owner_role=owner_user.get("role", "user"),
                parent_id=owner_user.get("parent_id"),
                reseller_id=owner_user.get("reseller_id"),
                slice_name=f"app_{isolated_user}",
                cpu_pct=int(owner_user.get("cpu_pct") or 100),
                mem_mb=int(owner_user.get("mem_mb") or 1024),
                disk_mb=int(owner_user.get("disk_mb") or 5120),
                allow_ssh=1,
            )
        except Exception:
            pass
        await db.commit()
        cur3 = await db.execute("SELECT * FROM domains WHERE id = ?", (d_row["id"],))
        d_row = dict(await cur3.fetchone())
        _append_log(log_file, f"  [WebApp] Đã tạo Web Application '{clean_domain}' thuộc '{owner_user['username']}' (user={isolated_user}, PHP {php_ver}).")
        return d_row, True
    finally:
        await db.close()


async def _run_rsync_with_cancel(
    runner: SSHRunner,
    job_id: str,
    remote_path: str,
    local_path: str,
    delete_extra: bool,
    bwlimit_kbps: int,
    excludes: List[str],
    log_file: str,
) -> int:
    subprocess.run(["sudo", "mkdir", "-p", local_path], check=False)
    cmd = runner.build_rsync_cmd(
        remote_path=remote_path,
        local_path=local_path,
        delete_extra=delete_extra,
        bwlimit_kbps=bwlimit_kbps,
        excludes=excludes,
    )
    env_vars = runner._build_env()
    sudo_prefix = ["sudo", "env"]
    for k in ("SSHPASS", "SSH_ASKPASS", "SSH_ASKPASS_REQUIRE", "DISPLAY"):
        if k in env_vars:
            sudo_prefix.append(f"{k}={env_vars[k]}")
    exec_cmd = [*sudo_prefix, *cmd]

    proc = await asyncio.create_subprocess_exec(
        *exec_cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )
    job_state = _ACTIVE_JOBS.get(job_id)
    if job_state is not None:
        job_state["procs"].add(proc)

    last_log_t = 0.0
    buf = ""
    try:
        while True:
            if job_state and job_state["cancel"].is_set():
                try:
                    proc.terminate()
                except Exception:
                    subprocess.run(["sudo", "kill", "-TERM", str(proc.pid)], check=False)
                break
            chunk = await proc.stdout.read(4096)
            if not chunk:
                break
            buf += chunk.decode("utf-8", errors="replace")
            parts = re.split(r"[\r\n]+", buf)
            buf = parts.pop()
            for txt in parts:
                txt = txt.strip()
                if txt:
                    now = time.time()
                    if "%" not in txt or (now - last_log_t >= 2.0):
                        _append_log(log_file, f"    [rsync] {txt}")
                        last_log_t = now
        if buf.strip():
            _append_log(log_file, f"    [rsync] {buf.strip()}")
        await proc.wait()
        return proc.returncode or 0
    finally:
        if job_state is not None:
            job_state["procs"].discard(proc)


def _find_local_mysql_bin() -> Optional[str]:
    for cand in ("mariadb", "mysql"):
        p = shutil.which(cand)
        if p:
            return p
    for p in ("/usr/bin/mariadb", "/usr/bin/mysql", "/usr/local/bin/mariadb", "/usr/local/bin/mysql", "/usr/local/mysql/bin/mysql"):
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return None


async def _transfer_database(
    runner: SSHRunner,
    job_id: str,
    owner_user: Dict[str, Any],
    db_name: str,
    conflict_policy: str,
    log_file: str,
):
    safe_db = re.sub(r"[^a-zA-Z0-9_]", "", db_name)
    if not safe_db:
        return

    local_mysql = _find_local_mysql_bin()
    if not local_mysql:
        raise RuntimeError("Máy chủ PressPanel chưa cài đặt MariaDB/MySQL. Vui lòng cài đặt MariaDB trong App Store trước khi transfer Database (hoặc bỏ chọn Database).")

    db = await get_db_connection()
    try:
        cur = await db.execute("SELECT id FROM databases WHERE db_name = ?", (safe_db,))
        exists_row = await cur.fetchone()
        if exists_row and conflict_policy == "skip":
            _append_log(log_file, f"  [Database] '{safe_db}' đã tồn tại -> Bỏ qua theo chính sách Skip.")
            return
    finally:
        await db.close()

    # Tạo database trên MariaDB cục bộ nếu chưa có
    cr_res = subprocess.run(
        ["sudo", local_mysql, "-e", f"CREATE DATABASE IF NOT EXISTS `{safe_db}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if cr_res.returncode != 0:
        raise RuntimeError(f"Không thể tạo database '{safe_db}' trên MariaDB cục bộ: {(cr_res.stderr or cr_res.stdout).strip()[:240]}")

    # Dump nén gzip từ server DirectAdmin về file tạm để tránh broken-pipe và hỗ trợ MySQL 8 -> MariaDB
    q_db = shlex.quote(safe_db)
    dump_cmd = (
        "if [ -f /usr/local/directadmin/conf/my.cnf ]; then "
        f"mysqldump --defaults-extra-file=/usr/local/directadmin/conf/my.cnf --single-transaction --routines --triggers --quick {q_db} | gzip -c; "
        "elif [ -f /usr/local/directadmin/conf/mysql.conf ]; then "
        "DA_U=$(awk -F= '/^user=/{print $2}' /usr/local/directadmin/conf/mysql.conf | tr -d '\\r'); "
        "DA_P=$(awk -F= '/^passwd=/{print $2}' /usr/local/directadmin/conf/mysql.conf | tr -d '\\r'); "
        f"MYSQL_PWD=\"$DA_P\" mysqldump -u \"$DA_U\" --single-transaction --routines --triggers --quick {q_db} | gzip -c; "
        "else "
        f"mysqldump --single-transaction --routines --triggers --quick {q_db} | gzip -c; "
        "fi"
    )
    ssh_cmd = runner.build_ssh_cmd(dump_cmd)
    _append_log(log_file, f"  [Database] Đang dump & import '{safe_db}' qua SSH...")

    tmp_gz = os.path.join(tempfile.gettempdir(), f"pp_tr_{job_id}_{safe_db}.sql.gz")
    job_state = _ACTIVE_JOBS.get(job_id)

    try:
        with open(tmp_gz, "wb") as gz_out:
            ssh_proc = await asyncio.create_subprocess_exec(
                *ssh_cmd,
                stdout=gz_out,
                stderr=asyncio.subprocess.PIPE,
                env=runner._build_env(),
                start_new_session=True,
            )
            if job_state is not None:
                job_state["procs"].add(ssh_proc)
            try:
                _, ssh_err = await ssh_proc.communicate()
            finally:
                if job_state is not None:
                    job_state["procs"].discard(ssh_proc)

        if job_state and job_state["cancel"].is_set():
            raise RuntimeError("Đã hủy tác vụ.")
        if ssh_proc.returncode != 0:
            raise RuntimeError(f"mysqldump lỗi ({ssh_proc.returncode}): {ssh_err.decode('utf-8', errors='replace').strip()[:240]}")
        if not os.path.isfile(tmp_gz) or os.path.getsize(tmp_gz) == 0:
            raise RuntimeError(f"File dump '{safe_db}' rỗng.")

        import_cmd = (
            f"gzip -dc {shlex.quote(tmp_gz)} | "
            "sed -e 's/utf8mb4_0900_ai_ci/utf8mb4_unicode_ci/g' -e 's/utf8mb4_0900_as_cs/utf8mb4_unicode_ci/g' | "
            f"sudo {shlex.quote(local_mysql)} {q_db}"
        )
        imp_proc = await asyncio.create_subprocess_shell(
            import_cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        if job_state is not None:
            job_state["procs"].add(imp_proc)
        try:
            imp_out, imp_err = await imp_proc.communicate()
        finally:
            if job_state is not None:
                job_state["procs"].discard(imp_proc)

        if imp_proc.returncode != 0:
            err_txt = (imp_err or imp_out).decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"mysql import lỗi ({imp_proc.returncode}): {err_txt[:240]}")
    finally:
        if os.path.isfile(tmp_gz):
            try:
                os.remove(tmp_gz)
            except Exception:
                pass

    # Đăng ký vào bảng databases của PressPanel nếu chưa có
    db = await get_db_connection()
    try:
        cur = await db.execute("SELECT id FROM databases WHERE db_name = ?", (safe_db,))
        if not await cur.fetchone():
            await db.execute(
                "INSERT INTO databases (user_id, db_name, db_user) VALUES (?, ?, ?)",
                (owner_user["id"], safe_db, owner_user["username"]),
            )
            await db.commit()
    finally:
        await db.close()
    _append_log(log_file, f"  [Database] Import '{safe_db}' thành công.")


async def _transfer_ssl_for_domain(
    runner: SSHRunner,
    da_username: str,
    domain_row: Dict[str, Any],
    log_file: str,
):
    dom = domain_row["domain_name"]
    remote_cert = f"/usr/local/directadmin/data/users/{da_username}/domains/{dom}.cert"
    remote_key = f"/usr/local/directadmin/data/users/{da_username}/domains/{dom}.key"
    remote_ca = f"/usr/local/directadmin/data/users/{da_username}/domains/{dom}.cacert"

    rc_c, cert_txt, _ = await runner.run_ssh(f"cat {shlex.quote(remote_cert)} 2>/dev/null", timeout=15)
    rc_k, key_txt, _ = await runner.run_ssh(f"cat {shlex.quote(remote_key)} 2>/dev/null", timeout=15)
    if rc_c != 0 or rc_k != 0 or "BEGIN CERTIFICATE" not in cert_txt or "PRIVATE KEY" not in key_txt:
        _append_log(log_file, f"  [SSL] '{dom}' không có chứng chỉ hợp lệ trên nguồn, bỏ qua.")
        return

    _, ca_txt, _ = await runner.run_ssh(f"cat {shlex.quote(remote_ca)} 2>/dev/null", timeout=15)
    fullchain = cert_txt.strip() + "\n" + (ca_txt.strip() + "\n" if ca_txt.strip() else "")

    ssl_dir = f"/etc/presspanel/ssl/{dom}"
    subprocess.run(["sudo", "mkdir", "-p", ssl_dir], check=False)
    cert_path = f"{ssl_dir}/fullchain.pem"
    key_path = f"{ssl_dir}/privkey.pem"

    p1 = subprocess.run(["sudo", "tee", cert_path], input=fullchain.encode("utf-8"), stdout=subprocess.DEVNULL, check=False)
    p2 = subprocess.run(["sudo", "tee", key_path], input=(key_txt.strip() + "\n").encode("utf-8"), stdout=subprocess.DEVNULL, check=False)
    subprocess.run(["sudo", "chmod", "600", key_path], check=False)

    if p1.returncode == 0 and p2.returncode == 0:
        db = await get_db_connection()
        try:
            await db.execute("UPDATE domains SET ssl_enabled = 1 WHERE id = ?", (domain_row["id"],))
            cur = await db.execute("SELECT id FROM ssl_certificates WHERE domain_id = ?", (domain_row["id"],))
            if await cur.fetchone():
                await db.execute(
                    "UPDATE ssl_certificates SET provider = 'custom', cert_path = ?, key_path = ?, auto_renew = 0 WHERE domain_id = ?",
                    (cert_path, key_path, domain_row["id"]),
                )
            else:
                await db.execute(
                    "INSERT INTO ssl_certificates (domain_id, provider, cert_path, key_path, auto_renew) VALUES (?, 'custom', ?, ?, 0)",
                    (domain_row["id"], cert_path, key_path),
                )
            await db.commit()
        finally:
            await db.close()
        _append_log(log_file, f"  [SSL] Đã lưu chứng chỉ SSL cho '{dom}'.")


async def _transfer_crons(
    owner_user: Dict[str, Any],
    crons: List[str],
    log_file: str,
):
    if not crons:
        return
    db = await get_db_connection()
    added = 0
    try:
        for line in crons:
            parts = line.strip().split(None, 5)
            if len(parts) < 6:
                continue
            schedule = " ".join(parts[:5])
            command = parts[5]
            cur = await db.execute(
                "SELECT id FROM cron_jobs WHERE user_id = ? AND schedule = ? AND command = ?",
                (owner_user["id"], schedule, command),
            )
            if not await cur.fetchone():
                await db.execute(
                    "INSERT INTO cron_jobs (user_id, schedule, command, status) VALUES (?, ?, ?, 'active')",
                    (owner_user["id"], schedule, command),
                )
                added += 1
        await db.commit()
    finally:
        await db.close()
    _append_log(log_file, f"  [Cron] Đã nhập {added}/{len(crons)} Cron Jobs cho user '{owner_user['username']}'.")


async def run_transfer_job(job_id: str, ssh_cfg: SSHConnectionConfig, admin_id: int):
    cancel_event = asyncio.Event()
    _ACTIVE_JOBS[job_id] = {"cancel": cancel_event, "procs": set()}

    db = await get_db_connection()
    try:
        j_cur = await db.execute("SELECT * FROM transfer_jobs WHERE id = ?", (job_id,))
        job = dict(await j_cur.fetchone())
        i_cur = await db.execute("SELECT * FROM transfer_job_items WHERE job_id = ? ORDER BY id ASC", (job_id,))
        items = [dict(r) for r in await i_cur.fetchall()]
    finally:
        await db.close()

    log_file = job["log_file"]
    options = json.loads(job.get("options_json") or "{}")
    delete_extra = bool(options.get("delete_extra", False))
    bwlimit_kbps = int(options.get("bwlimit_kbps") or 0)
    raw_excludes = options.get("excludes") or []
    excludes = [str(x).strip() for x in raw_excludes if str(x).strip()] if isinstance(raw_excludes, list) else []

    await _update_job(job_id, status="running", current_step="Đang khởi tạo kết nối SSH...")
    _append_log(log_file, f"=== Bắt đầu Transfer Job {job_id} ({job['platform']} / {job['method']}) ===")

    completed_count = 0
    failed_count = 0

    # Xử lý Reseller trước để User con có thể tự động gắn vào Reseller chủ quản
    items.sort(key=lambda it: 0 if json.loads(it.get("selections_json") or "{}").get("usertype") == "reseller" else 1)

    try:
        with SSHRunner(ssh_cfg) as runner:
            for idx, item in enumerate(items, start=1):
                if cancel_event.is_set():
                    await _update_item(item["id"], status="skipped", message="Đã hủy bởi quản trị viên")
                    continue

                da_user = item["da_username"]
                selections = json.loads(item.get("selections_json") or "{}")
                utype = str(selections.get("usertype") or "user").lower()
                target_uname = item.get("target_username") or (da_user if utype == "reseller" else f"da_{da_user}")
                await _update_job(job_id, current_step=f"Đang xử lý {da_user} -> {target_uname} ({idx}/{len(items)})")
                await _update_item(item["id"], status="running", progress_pct=5, message="Đang chuẩn bị tài khoản...", started_at=time.strftime("%Y-%m-%d %H:%M:%S"))
                _append_log(log_file, f"\n--- [{idx}/{len(items)}] Bắt đầu: {da_user} -> {target_uname} ---")

                try:
                    owner_user, user_state = await _ensure_presspanel_user(
                        da_username=da_user,
                        target_username=target_uname,
                        email=selections.get("email", ""),
                        package_id=job.get("package_id"),
                        conflict_policy=job["conflict_policy"],
                        admin_id=admin_id,
                        log_file=log_file,
                        usertype=utype,
                        creator=selections.get("creator", ""),
                    )

                    selected_domains = selections.get("domains") or []
                    selected_dbs = selections.get("databases") or []
                    include_files = bool(selections.get("transfer_files", True))
                    include_ssl = bool(selections.get("transfer_ssl", False))
                    include_crons = bool(selections.get("transfer_crons", False))

                    total_steps = max(1, (len(selected_domains) if include_files else 0) + len(selected_dbs) + (1 if include_crons else 0))
                    step_done = 0

                    # 1. Domains + Rsync Files + SSL
                    if include_files and selected_domains:
                        for d_obj in selected_domains:
                            if cancel_event.is_set():
                                raise RuntimeError("Đã hủy tác vụ.")
                            d_name = d_obj["domain_name"] if isinstance(d_obj, dict) else str(d_obj)
                            php_ver = d_obj.get("php_version", "8.2") if isinstance(d_obj, dict) else "8.2"
                            d_row, should_sync = await _ensure_presspanel_domain(
                                owner_user=owner_user,
                                domain_name=d_name,
                                php_version=php_ver,
                                conflict_policy=job["conflict_policy"],
                                log_file=log_file,
                            )
                            if d_row and should_sync:
                                if isinstance(d_obj, dict) and d_obj.get("is_subdomain") and d_obj.get("remote_sub_path"):
                                    remote_pub = str(d_obj["remote_sub_path"]).rstrip("/") + "/"
                                else:
                                    remote_pub = f"/home/{da_user}/domains/{d_name}/public_html/"
                                local_pub = d_row["document_root"].rstrip("/") + "/"
                                _append_log(log_file, f"  [Rsync] {remote_pub} -> {local_pub}")
                                await _update_item(item["id"], message=f"Rsync {d_name}...")
                                rc = await _run_rsync_with_cancel(
                                    runner, job_id, remote_pub, local_pub,
                                    delete_extra=delete_extra, bwlimit_kbps=bwlimit_kbps,
                                    excludes=excludes, log_file=log_file,
                                )
                                if rc not in (0, 24):
                                    raise RuntimeError(f"Rsync {d_name} thất bại với mã {rc}")
                                iso_u = d_row.get("linux_user") or _domain_to_linux_user(d_name)
                                subprocess.run(["sudo", "chown", "-R", f"{iso_u}:{iso_u}", d_row["document_root"]], check=False)
                                _append_log(log_file, f"  [Rsync] Hoàn tất đồng bộ & phân quyền '{d_name}'.")

                            if include_ssl and d_row:
                                await _transfer_ssl_for_domain(runner, da_user, d_row, log_file)

                            step_done += 1
                            pct = min(95, int((step_done / total_steps) * 90) + 5)
                            await _update_item(item["id"], progress_pct=pct)

                    # 2. Databases
                    for db_name in selected_dbs:
                        if cancel_event.is_set():
                            raise RuntimeError("Đã hủy tác vụ.")
                        await _update_item(item["id"], message=f"Import DB {db_name}...")
                        await _transfer_database(runner, job_id, owner_user, db_name, job["conflict_policy"], log_file)
                        step_done += 1
                        pct = min(95, int((step_done / total_steps) * 90) + 5)
                        await _update_item(item["id"], progress_pct=pct)

                    # 3. Cron Jobs
                    if include_crons:
                        await _transfer_crons(owner_user, selections.get("crons") or [], log_file)

                    await _update_item(
                        item["id"],
                        status="completed",
                        progress_pct=100,
                        message="Hoàn tất",
                        completed_at=time.strftime("%Y-%m-%d %H:%M:%S"),
                    )
                    completed_count += 1
                    _append_log(log_file, f"--- Hoàn tất User: {da_user} ---")

                except Exception as item_err:
                    failed_count += 1
                    err_msg = str(item_err)
                    _append_log(log_file, f"  [LỖI] User {da_user}: {err_msg}")
                    await _update_item(
                        item["id"],
                        status="failed",
                        message=err_msg[:240],
                        completed_at=time.strftime("%Y-%m-%d %H:%M:%S"),
                    )

                await _update_job(job_id, completed_items=completed_count)

        final_status = "cancelled" if cancel_event.is_set() else ("failed" if failed_count > 0 and completed_count == 0 else "completed")
        await _update_job(
            job_id,
            status=final_status,
            current_step=f"Kết thúc ({completed_count}/{len(items)} thành công, {failed_count} lỗi)",
            completed_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        )
        _append_log(log_file, f"\n=== Transfer Job {job_id} kết thúc với trạng thái: {final_status} ===")

    except Exception as e:
        _append_log(log_file, f"\n[LỖI HỆ THỐNG] {str(e)}")
        await _update_job(
            job_id,
            status="failed",
            current_step=str(e)[:200],
            completed_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        )
    finally:
        _ACTIVE_JOBS.pop(job_id, None)


def cancel_transfer_job(job_id: str) -> bool:
    state = _ACTIVE_JOBS.get(job_id)
    if not state:
        return False
    state["cancel"].set()
    for p in list(state["procs"]):
        try:
            p.terminate()
        except Exception:
            pass
    return True


async def mark_interrupted_transfer_jobs_on_startup():
    try:
        db = await get_db_connection()
        try:
            await db.execute(
                "UPDATE transfer_jobs SET status = 'interrupted', current_step = 'Bị gián đoạn khi khởi động lại hệ thống' WHERE status IN ('pending', 'running')"
            )
            await db.commit()
        finally:
            await db.close()
    except Exception:
        pass
