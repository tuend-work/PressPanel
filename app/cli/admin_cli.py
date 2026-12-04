"""PressPanel Administrative & Rescue CLI (v0.16.0)."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import secrets
import shutil
import socket
import sqlite3
import string
import subprocess
import sys
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

APP_ROOT = Path("/opt/presspanel")
CONF_PATH = Path("/etc/presspanel/presspanel.conf")
VERSION_FILE = APP_ROOT / "VERSION"
DEFAULT_DB_PATH = Path("/var/lib/presspanel/panel.db")
BACKUP_DIR = Path("/var/backups/presspanel")

sys.path.insert(0, str(APP_ROOT))


def _read_version() -> str:
    for p in (VERSION_FILE, Path(__file__).resolve().parents[2] / "VERSION"):
        try:
            if p.is_file():
                txt = p.read_text(encoding="utf-8").strip()
                if txt:
                    return txt
        except Exception:
            pass
    return "0.16.0"


def _load_conf() -> Dict[str, str]:
    cfg: Dict[str, str] = {}
    if CONF_PATH.is_file():
        try:
            for raw in CONF_PATH.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                cfg[k.strip()] = v.strip().strip('"').strip("'")
        except Exception:
            pass
    return cfg


def _get_db_path() -> Path:
    cfg = _load_conf()
    raw = os.environ.get("PP_DB_PATH") or cfg.get("DB_PATH") or str(DEFAULT_DB_PATH)
    return Path(raw)


def _get_panel_user() -> str:
    cfg = _load_conf()
    return os.environ.get("PP_USER") or cfg.get("PANEL_USER") or "presspanel"


def _sync_db_perms(db_path: Optional[Path] = None) -> None:
    target = db_path or _get_db_path()
    user = _get_panel_user()
    try:
        import pwd
        pw = pwd.getpwnam(user)
        uid, gid = pw.pw_uid, pw.pw_gid
    except Exception:
        uid, gid = -1, -1

    candidates = [target, Path(f"{target}-wal"), Path(f"{target}-shm"), Path(f"{target}-journal")]
    for p in candidates:
        try:
            if p.exists():
                if uid >= 0 and gid >= 0:
                    os.chown(p, uid, gid)
                os.chmod(p, 0o640)
        except Exception:
            pass


def _connect_db(db_path: Optional[Path] = None) -> sqlite3.Connection:
    path = db_path or _get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def _detect_public_ip() -> str:
    cfg = _load_conf()
    if cfg.get("SERVER_IP"):
        return cfg["SERVER_IP"]
    for cmd in (
        ["curl", "-4", "-fsSL", "--max-time", "4", "https://api.ipify.org"],
        ["curl", "-4", "-fsSL", "--max-time", "4", "https://ifconfig.me"],
    ):
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=6)
            val = (res.stdout or "").strip()
            if re.match(r"^(?:\d{1,3}\.){3}\d{1,3}$", val):
                return val
        except Exception:
            pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"


def _get_setting(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    cur = conn.execute("SELECT value FROM system_settings WHERE key = ?", (key,))
    row = cur.fetchone()
    if row and row["value"] is not None:
        return str(row["value"])
    return default


def _set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT OR REPLACE INTO system_settings (key, value) VALUES (?, ?)", (key, value))


def _hash_password(password: str) -> str:
    try:
        from app.core.security import get_password_hash
        return get_password_hash(password)
    except Exception:
        import bcrypt
        return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def _gen_password(length: int = 16) -> str:
    alphabet = string.ascii_letters + string.digits + "!@#%^&*"
    return "".join(secrets.choice(alphabet) for _ in range(length))


def _run_cmd(args: List[str], timeout: int = 30) -> Tuple[int, str, str]:
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except FileNotFoundError:
        return 127, "", f"Command not found: {args[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", f"Command timed out: {' '.join(args)}"
    except Exception as exc:
        return 1, "", str(exc)


def cmd_info(_args: argparse.Namespace) -> int:
    ver = _read_version()
    ip = _detect_public_ip()
    cfg = _load_conf()
    port = cfg.get("PANEL_PORT", "8443")
    db_path = _get_db_path()
    secret_uri = ""
    panel_domain = ""
    if db_path.is_file():
        conn = _connect_db(db_path)
        try:
            secret_uri = _get_setting(conn, "panel_secret_uri", "")
            panel_domain = _get_setting(conn, "panel_domain", cfg.get("PANEL_DOMAIN", ""))
        finally:
            conn.close()
    host = panel_domain or ip
    base_url = f"https://{host}:{port}"
    portal_url = f"{base_url}/{secret_uri.lstrip('/')}" if secret_uri else base_url
    print(f"PressPanel Version : {ver}")
    print(f"Server IP          : {ip}")
    print(f"Panel Port         : {port}")
    print(f"Panel URL          : {base_url}")
    print(f"Secret Portal URL  : {portal_url}")
    print(f"Database Path      : {db_path}")
    return 0


def cmd_status(_args: argparse.Namespace) -> int:
    for svc in ("presspanel", "lsws", "lsphp", "mariadb", "mysql", "nginx", "redis-server"):
        rc, out, _ = _run_cmd(["systemctl", "is-active", svc])
        if rc == 0 or out == "active":
            print(f"{svc:<16}: {out or 'active'}")
    return 0


def cmd_service_action(action: str, service_name: Optional[str] = None) -> int:
    target = service_name or "presspanel"
    rc, out, err = _run_cmd(["systemctl", action, target], timeout=45)
    if out:
        print(out)
    if err and rc != 0:
        print(f"Error: {err}", file=sys.stderr)
    return rc


def cmd_services(_args: argparse.Namespace) -> int:
    for svc in ("presspanel", "lsws", "mariadb", "mysql", "nginx", "redis-server", "fail2ban", "ufw"):
        rc, out, _ = _run_cmd(["systemctl", "is-active", svc])
        state = out if out else ("active" if rc == 0 else "inactive")
        print(f"{svc:<16}: {state}")
    return 0


def cmd_magic_login(args: argparse.Namespace) -> int:
    username = (args.username or "").strip()
    ttl_minutes = max(1, min(60, int(args.ttl or 5)))
    bypass_ip = 1 if getattr(args, "bypass_ip", False) else 0
    db_path = _get_db_path()
    conn = _connect_db(db_path)
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS panel_magic_links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            token_hash TEXT UNIQUE NOT NULL,
            user_id INTEGER NOT NULL,
            bypass_ip INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            used_at TEXT DEFAULT NULL,
            used_ip TEXT DEFAULT NULL
        )""")
        if username:
            cur = conn.execute("SELECT id, username, role, status FROM users WHERE username = ?", (username,))
        else:
            cur = conn.execute("SELECT id, username, role, status FROM users WHERE role = 'admin' ORDER BY id ASC LIMIT 1")
        row = cur.fetchone()
        if not row:
            print("Error: Target user not found.", file=sys.stderr)
            return 1
        if row["status"] == "suspended":
            print(f"Error: User '{row['username']}' is suspended.", file=sys.stderr)
            return 1

        raw_token = secrets.token_urlsafe(24)
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        now_dt = datetime.now(timezone.utc)
        exp_dt = now_dt + timedelta(minutes=ttl_minutes)
        conn.execute(
            """INSERT INTO panel_magic_links (token_hash, user_id, bypass_ip, created_at, expires_at)
               VALUES (?, ?, ?, ?, ?)""",
            (token_hash, row["id"], bypass_ip, now_dt.isoformat(), exp_dt.isoformat()),
        )
        conn.commit()

        cfg = _load_conf()
        port = cfg.get("PANEL_PORT", "8443")
        ip = _detect_public_ip()
        domain = _get_setting(conn, "panel_domain", cfg.get("PANEL_DOMAIN", ""))
        host = domain or ip
        magic_url = f"https://{host}:{port}/api/v1/auth/magic/{raw_token}"
        print(f"Magic Login URL : {magic_url}")
        print(f"Account         : {row['username']} ({row['role']})")
        print(f"Expires In      : {ttl_minutes} minutes (one-time use)")
        print(f"IP Bypass       : {'enabled' if bypass_ip else 'disabled'}")
        return 0
    finally:
        conn.close()
        _sync_db_perms(db_path)


def cmd_admin(args: argparse.Namespace) -> int:
    sub = args.admin_action
    db_path = _get_db_path()
    conn = _connect_db(db_path)
    try:
        if sub == "list":
            rows = conn.execute("SELECT id, username, email, role, status FROM users ORDER BY id ASC").fetchall()
            for r in rows:
                print(f"#{r['id']} | {r['username']} | role={r['role']} | status={r['status']} | {r['email'] or '-'}")
            return 0
        if sub == "create":
            uname = (args.username or "").strip()
            if not uname:
                print("Error: --username is required for admin create", file=sys.stderr)
                return 1
            pw = args.password or _gen_password(16)
            role = (args.role or "admin").strip()
            email = (args.email or f"{uname}@localhost.local").strip()
            pw_hash = _hash_password(pw)
            cur = conn.execute("SELECT id FROM users WHERE username = ?", (uname,))
            existing = cur.fetchone()
            if existing:
                conn.execute(
                    "UPDATE users SET password_hash = ?, role = ?, status = 'active' WHERE id = ?",
                    (pw_hash, role, existing["id"]),
                )
            else:
                conn.execute(
                    "INSERT INTO users (username, email, password_hash, role, status) VALUES (?, ?, ?, ?, 'active')",
                    (uname, email, pw_hash, role),
                )
            conn.commit()
            print(f"Username : {uname}")
            print(f"Password : {pw}")
            print(f"Role     : {role}")
            return 0
        if sub == "delete":
            uname = (args.username or "").strip()
            if not uname:
                print("Error: --username is required for admin delete", file=sys.stderr)
                return 1
            cur = conn.execute("DELETE FROM users WHERE username = ?", (uname,))
            conn.commit()
            print(f"Deleted rows: {cur.rowcount}")
            return 0
        if sub == "unlock":
            uname = (args.username or "").strip()
            if not uname:
                print("Error: --username is required for admin unlock", file=sys.stderr)
                return 1
            conn.execute("UPDATE users SET status = 'active' WHERE username = ?", (uname,))
            conn.commit()
            print(f"Unlocked user: {uname}")
            return 0
        print(f"Unknown admin action: {sub}", file=sys.stderr)
        return 1
    finally:
        conn.close()
        _sync_db_perms(db_path)


def cmd_password(args: argparse.Namespace) -> int:
    uname = (args.username or "").strip()
    new_pw = args.password or _gen_password(16)
    db_path = _get_db_path()
    conn = _connect_db(db_path)
    try:
        if uname:
            row = conn.execute("SELECT id, username FROM users WHERE username = ?", (uname,)).fetchone()
        else:
            row = conn.execute("SELECT id, username FROM users WHERE role = 'admin' ORDER BY id ASC LIMIT 1").fetchone()
        if not row:
            print("Error: User not found", file=sys.stderr)
            return 1
        conn.execute("UPDATE users SET password_hash = ?, status = 'active' WHERE id = ?", (_hash_password(new_pw), row["id"]))
        conn.commit()
        print(f"Username     : {row['username']}")
        print(f"New Password : {new_pw}")
        return 0
    finally:
        conn.close()
        _sync_db_perms(db_path)


def cmd_username(args: argparse.Namespace) -> int:
    new_name = (args.new_username or "").strip()
    if not new_name:
        print("Error: new username required", file=sys.stderr)
        return 1
    db_path = _get_db_path()
    conn = _connect_db(db_path)
    try:
        if args.current_username:
            row = conn.execute("SELECT id, username FROM users WHERE username = ?", (args.current_username.strip(),)).fetchone()
        else:
            row = conn.execute("SELECT id, username FROM users WHERE role = 'admin' ORDER BY id ASC LIMIT 1").fetchone()
        if not row:
            print("Error: Target user not found", file=sys.stderr)
            return 1
        conn.execute("UPDATE users SET username = ? WHERE id = ?", (new_name, row["id"]))
        conn.commit()
        print(f"Updated username: {row['username']} -> {new_name}")
        return 0
    finally:
        conn.close()
        _sync_db_perms(db_path)


def cmd_change_ip(args: argparse.Namespace) -> int:
    new_ip = (args.ip or "").strip() or _detect_public_ip()
    if not re.match(r"^(?:\d{1,3}\.){3}\d{1,3}$", new_ip):
        print(f"Error: Invalid IPv4 address '{new_ip}'", file=sys.stderr)
        return 1
    db_path = _get_db_path()
    conn = _connect_db(db_path)
    try:
        _set_setting(conn, "server_ip", new_ip)
        conn.commit()
    finally:
        conn.close()
        _sync_db_perms(db_path)

    if CONF_PATH.is_file():
        lines = CONF_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
        replaced = False
        out_lines: List[str] = []
        for line in lines:
            if line.startswith("SERVER_IP="):
                out_lines.append(f'SERVER_IP="{new_ip}"')
                replaced = True
            else:
                out_lines.append(line)
        if not replaced:
            out_lines.append(f'SERVER_IP="{new_ip}"')
        CONF_PATH.write_text("\n".join(out_lines) + "\n", encoding="utf-8")

    _run_cmd(["systemctl", "restart", "presspanel"], timeout=45)
    print(f"Server IP updated to {new_ip} and presspanel restarted.")
    return 0


def cmd_whitelist_ip(args: argparse.Namespace) -> int:
    ip_val = (args.ip or "").strip()
    if not ip_val:
        print("Error: IP address required", file=sys.stderr)
        return 1
    db_path = _get_db_path()
    conn = _connect_db(db_path)
    try:
        cur_csv = _get_setting(conn, "panel_authorized_ips", "")
        items = [x.strip() for x in cur_csv.split(",") if x.strip()]
        if getattr(args, "remove", False):
            items = [x for x in items if x != ip_val]
        elif ip_val not in items:
            items.append(ip_val)
        _set_setting(conn, "panel_authorized_ips", ",".join(items))
        conn.commit()
        print(f"Authorized IPs: {','.join(items) or '(all IPs allowed)'}")
        return 0
    finally:
        conn.close()
        _sync_db_perms(db_path)


def cmd_unban(args: argparse.Namespace) -> int:
    ip_val = (args.ip or "").strip()
    if ip_val:
        _run_cmd(["fail2ban-client", "set", "sshd", "unbanip", ip_val])
        _run_cmd(["iptables", "-D", "INPUT", "-s", ip_val, "-j", "DROP"])
        print(f"Unban attempted for {ip_val}")
    else:
        _run_cmd(["fail2ban-client", "unban", "--all"])
        print("Unban attempted for all banned IPs")
    return 0


def cmd_secret_uri(args: argparse.Namespace) -> int:
    db_path = _get_db_path()
    conn = _connect_db(db_path)
    try:
        if getattr(args, "reset", False):
            new_uri = f"pp{secrets.token_hex(5)}"
            _set_setting(conn, "panel_secret_uri", new_uri)
            conn.commit()
        elif args.uri:
            new_uri = args.uri.strip().lstrip("/")
            _set_setting(conn, "panel_secret_uri", new_uri)
            conn.commit()
        else:
            new_uri = _get_setting(conn, "panel_secret_uri", "")
        print(f"Secret URI: /{new_uri.lstrip('/')}" if new_uri else "Secret URI: (none)")
        return 0
    finally:
        conn.close()
        _sync_db_perms(db_path)


def cmd_port(args: argparse.Namespace) -> int:
    port = int(args.port)
    if port < 1 or port > 65535:
        print("Error: Invalid port", file=sys.stderr)
        return 1
    if CONF_PATH.is_file():
        lines = CONF_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
        out = [f'PANEL_PORT="{port}"' if l.startswith("PANEL_PORT=") else l for l in lines]
        if not any(l.startswith("PANEL_PORT=") for l in lines):
            out.append(f'PANEL_PORT="{port}"')
        CONF_PATH.write_text("\n".join(out) + "\n", encoding="utf-8")
    _run_cmd(["systemctl", "restart", "presspanel"], timeout=45)
    print(f"Panel port updated to {port}")
    return 0


def cmd_domain(args: argparse.Namespace) -> int:
    dom = (args.domain or "").strip().lower()
    if not dom:
        print("Error: domain required", file=sys.stderr)
        return 1
    db_path = _get_db_path()
    conn = _connect_db(db_path)
    try:
        _set_setting(conn, "panel_domain", dom)
        conn.commit()
    finally:
        conn.close()
        _sync_db_perms(db_path)
    print(f"Panel domain set to {dom}")
    return 0

def cmd_site(args: argparse.Namespace) -> int:
    sub = args.site_action
    db_path = _get_db_path()
    conn = _connect_db(db_path)
    try:
        if sub == "list":
            rows = conn.execute("SELECT id, domain_name, document_root, php_version, ssl_enabled FROM domains ORDER BY id DESC").fetchall()
            for r in rows:
                print(f"#{r['id']} | {r['domain_name']} | root={r['document_root']} | php={r['php_version']} | ssl={r['ssl_enabled']}")
            return 0
        if sub in ("enable", "disable"):
            dom = (args.domain or "").strip()
            status_val = "active" if sub == "enable" else "suspended"
            cur = conn.execute("UPDATE domains SET status = ? WHERE domain_name = ?", (status_val, dom))
            conn.commit()
            print(f"{sub}: {dom} (rows={cur.rowcount})")
            return 0
        if sub == "delete":
            dom = (args.domain or "").strip()
            cur = conn.execute("DELETE FROM domains WHERE domain_name = ?", (dom,))
            conn.commit()
            print(f"delete: {dom} (rows={cur.rowcount})")
            return 0
        print(f"Unknown site action: {sub}", file=sys.stderr)
        return 1
    finally:
        conn.close()
        _sync_db_perms(db_path)

def cmd_backup_panel(_args: argparse.Namespace) -> int:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    archive_path = BACKUP_DIR / f"presspanel_backup_{ts}.tar.gz"
    with tarfile.open(archive_path, "w:gz") as tar:
        for item in (CONF_PATH, _get_db_path(), VERSION_FILE):
            if item.exists():
                tar.add(str(item), arcname=item.name)
    print(f"Backup created: {archive_path}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    fix = bool(getattr(args, "fix", False))
    db_path = _get_db_path()
    _sync_db_perms(db_path)
    rc, out, _ = _run_cmd(["systemctl", "is-active", "presspanel"])
    print(f"presspanel service : {out or ('active' if rc == 0 else 'inactive')}")
    print(f"database exists    : {db_path.is_file()} ({db_path})")
    if fix and rc != 0:
        _run_cmd(["systemctl", "restart", "presspanel"], timeout=45)
        print("Attempted restart of presspanel service.")
    return 0


def cmd_clear_cache(_args: argparse.Namespace) -> int:
    for cache_dir in (Path("/var/cache/presspanel"), Path("/tmp/presspanel_cache")):
        if cache_dir.exists():
            shutil.rmtree(cache_dir, ignore_errors=True)
    print("Cleared panel cache directories.")
    return 0


def cmd_logs(args: argparse.Namespace) -> int:
    lines = int(getattr(args, "lines", 50) or 50)
    rc, out, _ = _run_cmd(["journalctl", "-u", "presspanel", "-n", str(lines), "--no-pager"])
    if out:
        print(out)
    return rc


def cmd_version(_args: argparse.Namespace) -> int:
    print(f"PressPanel {_read_version()}")
    return 0


def interactive_menu() -> int:
    while True:
        print("\n=== PressPanel CLI Menu ===")
        print("1. Panel Info & URLs")
        print("2. Service Status")
        print("3. Restart PressPanel")
        print("4. Generate One-Time Magic Login Link")
        print("5. Reset / Create Admin Account")
        print("6. Change Server IP")
        print("7. Whitelist IP / Unban")
        print("8. Doctor & Fix Permissions")
        print("9. Backup Panel")
        print("0. Exit")
        try:
            choice = input("Select option: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("")
            return 0
        if choice == "0":
            return 0
        if choice == "1":
            cmd_info(argparse.Namespace())
        elif choice == "2":
            cmd_status(argparse.Namespace())
        elif choice == "3":
            cmd_service_action("restart", "presspanel")
        elif choice == "4":
            cmd_magic_login(argparse.Namespace(username="", ttl=5, bypass_ip=False))
        elif choice == "5":
            u = input("Admin username [admin]: ").strip() or "admin"
            cmd_admin(argparse.Namespace(admin_action="create", username=u, password="", role="admin", email=""))
        elif choice == "6":
            ip_in = input("New IPv4 (blank = auto-detect): ").strip()
            cmd_change_ip(argparse.Namespace(ip=ip_in))
        elif choice == "7":
            ip_in = input("IP to whitelist: ").strip()
            if ip_in:
                cmd_whitelist_ip(argparse.Namespace(ip=ip_in, remove=False))
        elif choice == "8":
            cmd_doctor(argparse.Namespace(fix=True))
        elif choice == "9":
            cmd_backup_panel(argparse.Namespace())


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="presspanel", description="PressPanel CLI")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("info")
    sub.add_parser("status")
    sub.add_parser("restart")
    sub.add_parser("start")
    sub.add_parser("stop")
    sub.add_parser("services")
    sub.add_parser("version")
    sub.add_parser("clear-cache")
    sub.add_parser("backup-panel")

    p_magic = sub.add_parser("magic-login")
    p_magic.add_argument("--username", default="")
    p_magic.add_argument("--ttl", type=int, default=5)
    p_magic.add_argument("--bypass-ip", action="store_true")

    p_admin = sub.add_parser("admin")
    p_admin.add_argument("admin_action", choices=["list", "create", "delete", "unlock"])
    p_admin.add_argument("--username", default="")
    p_admin.add_argument("--password", default="")
    p_admin.add_argument("--role", default="admin")
    p_admin.add_argument("--email", default="")

    p_pw = sub.add_parser("password")
    p_pw.add_argument("username", nargs="?", default="")
    p_pw.add_argument("password", nargs="?", default="")

    p_un = sub.add_parser("username")
    p_un.add_argument("new_username")
    p_un.add_argument("--user", dest="current_username", default="")

    p_ip = sub.add_parser("change-ip")
    p_ip.add_argument("ip", nargs="?", default="")

    p_wl = sub.add_parser("whitelist-ip")
    p_wl.add_argument("ip")
    p_wl.add_argument("--remove", action="store_true")

    p_ub = sub.add_parser("unban")
    p_ub.add_argument("ip", nargs="?", default="")

    p_uri = sub.add_parser("secret-uri")
    p_uri.add_argument("uri", nargs="?", default="")
    p_uri.add_argument("--reset", action="store_true")

    p_port = sub.add_parser("port")
    p_port.add_argument("port")

    p_dom = sub.add_parser("domain")
    p_dom.add_argument("domain")

    p_site = sub.add_parser("site")
    p_site.add_argument("site_action", choices=["list", "enable", "disable", "delete"])
    p_site.add_argument("domain", nargs="?", default="")

    p_doc = sub.add_parser("doctor")
    p_doc.add_argument("--fix", action="store_true")

    p_logs = sub.add_parser("logs")
    p_logs.add_argument("--lines", type=int, default=50)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        return interactive_menu()
    if args.command == "info":
        return cmd_info(args)
    if args.command == "status":
        return cmd_status(args)
    if args.command in ("restart", "start", "stop"):
        return cmd_service_action(args.command, "presspanel")
    if args.command == "services":
        return cmd_services(args)
    if args.command == "magic-login":
        return cmd_magic_login(args)
    if args.command == "admin":
        return cmd_admin(args)
    if args.command == "password":
        return cmd_password(args)
    if args.command == "username":
        return cmd_username(args)
    if args.command == "change-ip":
        return cmd_change_ip(args)
    if args.command == "whitelist-ip":
        return cmd_whitelist_ip(args)
    if args.command == "unban":
        return cmd_unban(args)
    if args.command == "secret-uri":
        return cmd_secret_uri(args)
    if args.command == "port":
        return cmd_port(args)
    if args.command == "domain":
        return cmd_domain(args)
    if args.command == "site":
        return cmd_site(args)
    if args.command == "backup-panel":
        return cmd_backup_panel(args)
    if args.command == "doctor":
        return cmd_doctor(args)
    if args.command == "clear-cache":
        return cmd_clear_cache(args)
    if args.command == "logs":
        return cmd_logs(args)
    if args.command == "version":
        return cmd_version(args)
    return interactive_menu()


if __name__ == "__main__":
    sys.exit(main())
