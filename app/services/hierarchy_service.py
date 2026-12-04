import os
import re
import shutil
import subprocess
from typing import Optional, Dict, Any, List, Tuple


VALID_ROLES = ("admin", "reseller", "user", "application")


def normalize_role(role: Optional[str]) -> str:
    r = (role or "user").strip().lower()
    return r if r in VALID_ROLES else "user"


def sanitize_linux_username(base: str, max_len: int = 32, fallback: str = "ppuser") -> str:
    cleaned = re.sub(r"[^a-z0-9]", "", (base or "").lower())
    if not cleaned:
        cleaned = re.sub(r"[^a-z0-9]", "", (fallback or "ppuser").lower()) or "ppuser"
    if not cleaned[0].isalpha():
        cleaned = "p" + cleaned
    return cleaned[:max_len]


def build_slice_name(role: str, user_id: int, parent_id: Optional[int] = None, reseller_id: Optional[int] = None) -> str:
    r = normalize_role(role)
    if r == "admin":
        return "presspanel-admin.slice"
    if r == "reseller":
        return f"presspanel-r{int(user_id)}.slice"
    if r == "user":
        rid = int(reseller_id) if reseller_id else (int(parent_id) if parent_id else 0)
        if rid > 0:
            return f"presspanel-r{rid}-u{int(user_id)}.slice"
        return f"presspanel-u{int(user_id)}.slice"
    # application
    uid = int(parent_id) if parent_id else 0
    rid = int(reseller_id) if reseller_id else 0
    if rid > 0 and uid > 0:
        return f"presspanel-r{rid}-u{uid}-a{int(user_id)}.slice"
    if uid > 0:
        return f"presspanel-u{uid}-a{int(user_id)}.slice"
    return f"presspanel-a{int(user_id)}.slice"


def build_cgroup_rel_path(slice_name: str) -> str:
    parts = [p for p in (slice_name or "").split("-") if p and p != "presspanel"]
    if parts and parts[-1].endswith(".slice"):
        parts[-1] = parts[-1][:-6]
    if not parts:
        return "presspanel.slice"
    if parts == ["admin"]:
        return "presspanel.slice/presspanel-admin.slice"
    rel = "presspanel.slice"
    accum: List[str] = []
    for part in parts:
        accum.append(part)
        rel += f"/presspanel-{'-'.join(accum)}.slice"
    return rel


def shell_for_role(role: str, allow_ssh: int = 0) -> str:
    r = normalize_role(role)
    if r in ("admin", "application") and int(allow_ssh or 0) == 1:
        for candidate in ("/bin/bash", "/usr/bin/bash", "/bin/sh"):
            if os.path.exists(candidate):
                return candidate
        return "/bin/bash"
    for nologin in ("/usr/sbin/nologin", "/sbin/nologin", "/bin/false"):
        if os.path.exists(nologin):
            return nologin
    return "/usr/sbin/nologin"


def allocate_unique_linux_username(base: str, existing_names: Optional[set] = None) -> str:
    taken = {str(x).lower() for x in (existing_names or set()) if x}
    root = sanitize_linux_username(base, max_len=32)
    if root not in taken:
        return root
    for idx in range(1, 1000):
        suffix = str(idx)
        candidate = f"{root[:32 - len(suffix)]}{suffix}"
        if candidate not in taken:
            return candidate
    return f"{root[:27]}{os.getpid() % 9999}"


def can_manage_user(actor: Dict[str, Any], target: Dict[str, Any]) -> bool:
    actor_role = normalize_role(actor.get("role"))
    if actor_role == "admin":
        return True
    actor_id = int(actor.get("id") or 0)
    target_id = int(target.get("id") or 0)
    if actor_id > 0 and actor_id == target_id:
        return True
    target_role = normalize_role(target.get("role"))
    target_parent = int(target.get("parent_id") or 0)
    target_reseller = int(target.get("reseller_id") or 0)
    if actor_role == "reseller":
        if target_role in ("user", "application"):
            return target_parent == actor_id or target_reseller == actor_id
        return False
    if actor_role == "user":
        return target_role == "application" and target_parent == actor_id
    return False


def can_manage_domain(actor: Dict[str, Any], domain_row: Dict[str, Any], managed_user_ids: Optional[set] = None) -> bool:
    actor_role = normalize_role(actor.get("role"))
    if actor_role == "admin":
        return True
    actor_id = int(actor.get("id") or 0)
    d_user_id = int(domain_row.get("user_id") or 0)
    d_app_user_id = int(domain_row.get("app_user_id") or 0)
    d_reseller_id = int(domain_row.get("reseller_id") or 0)
    if actor_role == "application":
        web_dom_id = int(actor.get("web_domain_id") or 0)
        dom_id = int(domain_row.get("id") or 0)
        return (web_dom_id > 0 and dom_id == web_dom_id) or (actor_id > 0 and d_app_user_id == actor_id)
    if actor_role == "user":
        if d_user_id == actor_id:
            return True
        if managed_user_ids and d_app_user_id in managed_user_ids:
            return True
        return False
    if actor_role == "reseller":
        if d_reseller_id == actor_id or d_user_id == actor_id:
            return True
        if managed_user_ids and (d_user_id in managed_user_ids or d_app_user_id in managed_user_ids):
            return True
        return False
    return False


async def check_ancestors_active(db, user_row: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
    if str(user_row.get("status") or "active") == "suspended":
        return False, "Account is suspended"
    seen = set()
    cur_pid = user_row.get("parent_id")
    while cur_pid and int(cur_pid) not in seen:
        pid = int(cur_pid)
        seen.add(pid)
        cur = await db.execute("SELECT id, username, status, parent_id FROM users WHERE id = ?", (pid,))
        row = await cur.fetchone()
        if not row:
            break
        if str(row["status"] or "active") == "suspended":
            return False, f"Parent account '{row['username']}' is suspended"
        cur_pid = row["parent_id"]
    return True, None


async def validate_reseller_allocation(
    db,
    reseller_id: int,
    *,
    exclude_user_id: Optional[int] = None,
    add_users: int = 0,
    add_cpu_pct: int = 0,
    add_mem_mb: int = 0,
    add_disk_mb: int = 0,
    add_domains: int = 0,
    add_databases: int = 0,
) -> Tuple[bool, str]:
    if not reseller_id or int(reseller_id) <= 0:
        return True, ""
    r_cur = await db.execute(
        """
        SELECT u.id, u.username, u.cpu_pct, u.mem_mb, u.disk_mb,
               COALESCE(u.allow_overselling, p.allow_overselling, 1) as allow_overselling,
               COALESCE(u.max_users, p.max_sub_users, 0) as max_users,
               COALESCE(p.max_domains, 0) as max_domains,
               COALESCE(p.max_databases, 0) as max_databases
        FROM users u
        LEFT JOIN packages p ON u.package_id = p.id
        WHERE u.id = ?
        """,
        (int(reseller_id),),
    )
    r_row = await r_cur.fetchone()
    if not r_row:
        return True, ""

    allow_oversell = int(r_row["allow_overselling"] if r_row["allow_overselling"] is not None else 1) == 1
    max_users = int(r_row["max_users"] or 0)

    excl_sql = ""
    excl_params: List[Any] = [int(reseller_id)]
    if exclude_user_id and int(exclude_user_id) > 0:
        excl_sql = " AND id != ?"
        excl_params.append(int(exclude_user_id))

    u_stat = await db.execute(
        f"""
        SELECT COUNT(*) as cnt,
               COALESCE(SUM(cpu_pct), 0) as sum_cpu,
               COALESCE(SUM(mem_mb), 0) as sum_mem,
               COALESCE(SUM(disk_mb), 0) as sum_disk
        FROM users
        WHERE role = 'user' AND (reseller_id = ? OR parent_id = ?){excl_sql}
        """,
        [int(reseller_id), int(reseller_id)] + excl_params[1:],
    )
    u_row = await u_stat.fetchone()
    cur_users = int(u_row["cnt"] or 0)
    if max_users > 0 and (cur_users + int(add_users)) > max_users:
        return False, f"Reseller '{r_row['username']}' reached max hosting users limit ({cur_users + int(add_users)}/{max_users})"

    if allow_oversell:
        return True, ""

    sum_cpu = int(u_row["sum_cpu"] or 0) + int(add_cpu_pct or 0)
    sum_mem = int(u_row["sum_mem"] or 0) + int(add_mem_mb or 0)
    sum_disk = int(u_row["sum_disk"] or 0) + int(add_disk_mb or 0)

    if int(r_row["cpu_pct"] or 0) > 0 and sum_cpu > int(r_row["cpu_pct"]):
        return False, f"Overselling disabled for reseller '{r_row['username']}': allocated CPU {sum_cpu}% exceeds {r_row['cpu_pct']}%"
    if int(r_row["mem_mb"] or 0) > 0 and sum_mem > int(r_row["mem_mb"]):
        return False, f"Overselling disabled for reseller '{r_row['username']}': allocated RAM {sum_mem}MB exceeds {r_row['mem_mb']}MB"
    if int(r_row["disk_mb"] or 0) > 0 and sum_disk > int(r_row["disk_mb"]):
        return False, f"Overselling disabled for reseller '{r_row['username']}': allocated Disk {sum_disk}MB exceeds {r_row['disk_mb']}MB"

    if int(r_row["max_domains"] or 0) > 0 and int(add_domains or 0) > 0:
        d_cur = await db.execute(
            "SELECT COUNT(*) as cnt FROM domains WHERE user_id IN (SELECT id FROM users WHERE role = 'user' AND (reseller_id = ? OR parent_id = ?))",
            (int(reseller_id), int(reseller_id)),
        )
        d_row = await d_cur.fetchone()
        if int(d_row["cnt"] or 0) + int(add_domains) > int(r_row["max_domains"]):
            return False, f"Overselling disabled for reseller '{r_row['username']}': domain allocation exceeds package limit"

    if int(r_row["max_databases"] or 0) > 0 and int(add_databases or 0) > 0:
        db_cur = await db.execute(
            "SELECT COUNT(*) as cnt FROM databases WHERE user_id IN (SELECT id FROM users WHERE role = 'user' AND (reseller_id = ? OR parent_id = ?))",
            (int(reseller_id), int(reseller_id)),
        )
        db_row = await db_cur.fetchone()
        if int(db_row["cnt"] or 0) + int(add_databases) > int(r_row["max_databases"]):
            return False, f"Overselling disabled for reseller '{r_row['username']}': database allocation exceeds package limit"

    return True, ""


def sync_os_account(
    username: str,
    role: str,
    *,
    home_dir: Optional[str] = None,
    allow_ssh: int = 0,
    uid: Optional[int] = None,
    create_home: bool = True,
) -> Dict[str, Any]:
    """Ensure Linux account exists with role-appropriate shell and home directory (non-fatal on non-Linux dev)."""
    r = normalize_role(role)
    linux_user = sanitize_linux_username(username)
    shell = shell_for_role(r, allow_ssh=allow_ssh)
    default_home = home_dir or ("/root" if r == "admin" else f"/home/{linux_user}")
    result: Dict[str, Any] = {"linux_user": linux_user, "shell": shell, "home_dir": default_home, "ok": True, "uid": uid}

    if os.name != "posix" or r == "admin":
        return result

    try:
        gatekeeper = "/usr/local/bin/pp_user"
        if os.path.exists(gatekeeper) and os.geteuid() == 0:
            args = [gatekeeper, "ensure", linux_user, default_home, shell]
            if uid and int(uid) > 0:
                args.extend(["--uid", str(int(uid))])
            proc = subprocess.run(args, capture_output=True, text=True, timeout=15)
            if proc.returncode != 0:
                result["ok"] = False
                result["error"] = (proc.stderr or proc.stdout or "").strip()
        elif os.geteuid() == 0:
            import pwd
            try:
                pw = pwd.getpwnam(linux_user)
                result["uid"] = pw.pw_uid
                subprocess.run(["usermod", "-s", shell, "-d", default_home, linux_user], capture_output=True, text=True, timeout=10)
            except KeyError:
                cmd = ["useradd", "-s", shell, "-d", default_home]
                if create_home:
                    cmd.append("-m")
                if uid and int(uid) > 0:
                    cmd.extend(["-u", str(int(uid))])
                cmd.append(linux_user)
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
                if proc.returncode == 0:
                    try:
                        result["uid"] = pwd.getpwnam(linux_user).pw_uid
                    except Exception:
                        pass
            os.makedirs(default_home, exist_ok=True)
            if result.get("uid"):
                shutil.chown(default_home, user=linux_user, group=linux_user)
    except Exception as exc:
        result["ok"] = False
        result["error"] = str(exc)
    return result


def remove_os_account(username: str, home_dir: Optional[str] = None, remove_home: bool = False) -> bool:
    if os.name != "posix":
        return True
    linux_user = sanitize_linux_username(username)
    if not linux_user or linux_user in ("root", "presspanel", "wpc", "nobody", "www-data", "lsadm"):
        return False
    try:
        if os.geteuid() == 0:
            cmd = ["userdel"]
            if remove_home:
                cmd.append("-r")
            cmd.append(linux_user)
            subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if remove_home and home_dir and home_dir.startswith("/home/") and os.path.isdir(home_dir):
            shutil.rmtree(home_dir, ignore_errors=True)
        return True
    except Exception:
        return False


def resolve_cage_runtime_mode(db_or_mode=None) -> str:
    mode = str(db_or_mode or "").strip().lower()
    if mode in ("strict", "compat"):
        return mode
    try:
        import sqlite3
        from app.core.config import settings
        if os.path.isfile(settings.DB_PATH):
            conn = sqlite3.connect(settings.DB_PATH)
            cur = conn.cursor()
            cur.execute("SELECT value FROM system_settings WHERE key = 'cage_runtime_mode'")
            row = cur.fetchone()
            conn.close()
            if row and str(row[0]).strip().lower() in ("strict", "compat"):
                return str(row[0]).strip().lower()
    except Exception:
        pass
    return "strict"

