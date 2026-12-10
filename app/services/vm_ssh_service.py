"""
PressPanel MicroVM SSH / SFTP Service.

Bridges PressPanel File Manager (SFTP) and Web Terminal (SSH PTY)
directly into a Web Application's Firecracker MicroVM via Paramiko
using the internal Ed25519 keypair (/opt/presspanel/data/fc_id_ed25519).
"""

import os
import posixpath
import stat
import time
from typing import Any, Dict, List, Optional, Tuple

import aiosqlite
import paramiko
from fastapi import HTTPException

VM_SITE_ROOT = "/var/www/site"
VM_SSH_USER = "appuser"
VM_SSH_KEY_PATH = "/opt/presspanel/data/fc_id_ed25519"
ARCHIVE_EXTS = (".zip", ".tar", ".tar.gz", ".tgz", ".gz", ".rar", ".7z")
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".bmp")


def _format_bytes(b: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if b < 1024.0:
            return f"{b:.1f} {unit}" if unit != "B" else f"{int(b)} B"
        b /= 1024.0
    return f"{b:.1f} PB"


def resolve_vm_path(subpath: str = "") -> Tuple[str, str]:
    """
    Normalize a relative File Manager subpath and constrain it strictly
    inside /var/www/site inside the Firecracker MicroVM.
    Returns (clean_rel_path, abs_vm_path).
    """
    raw = (subpath or "").replace("\\", "/").strip("/")
    if "\x00" in raw:
        raise HTTPException(status_code=400, detail="Đường dẫn chứa ký tự không hợp lệ.")
    if raw in ("", "."):
        return "", VM_SITE_ROOT

    # Normalize POSIX path components and reject traversal outside VM_SITE_ROOT
    parts: List[str] = []
    for seg in raw.split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            if not parts:
                raise HTTPException(status_code=403, detail="Không được phép truy cập ra ngoài thư mục gốc VM.")
            parts.pop()
            continue
        parts.append(seg)

    clean_rel = "/".join(parts)
    abs_vm = posixpath.join(VM_SITE_ROOT, clean_rel) if clean_rel else VM_SITE_ROOT
    return clean_rel, abs_vm


def connect_vm_ssh(vm_ip: str, timeout: float = 8.0) -> paramiko.SSHClient:
    """Open an authenticated Paramiko SSHClient to <vm_ip>:22 as appuser."""
    if not os.path.isfile(VM_SSH_KEY_PATH):
        raise RuntimeError(f"Thiếu khóa SSH nội bộ {VM_SSH_KEY_PATH}")
    pkey = paramiko.Ed25519Key.from_private_key_file(VM_SSH_KEY_PATH)
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(
        hostname=vm_ip,
        port=22,
        username=VM_SSH_USER,
        pkey=pkey,
        timeout=timeout,
        auth_timeout=timeout,
        banner_timeout=timeout,
        look_for_keys=False,
        allow_agent=False,
    )
    return client


async def get_running_vm_for_actor(
    db: aiosqlite.Connection,
    user: Dict[str, Any],
    target_user: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    Determine whether the File Manager / Terminal request should be routed
    into a running Firecracker MicroVM instead of the host filesystem.
    """
    role = str(user.get("role") or "").strip().lower()
    dom_id = user.get("web_domain_id")
    if dom_id:
        cur = await db.execute(
            """
            SELECT m.*, d.domain_name, d.linux_user
            FROM microvms m
            JOIN domains d ON d.id = m.domain_id
            WHERE m.domain_id = ? AND m.status = 'running'
            ORDER BY m.id DESC LIMIT 1
            """,
            (int(dom_id),),
        )
        row = await cur.fetchone()
        if row:
            return dict(row)

    if role == "application" and user.get("id"):
        cur = await db.execute(
            """
            SELECT m.*, d.domain_name, d.linux_user
            FROM microvms m
            JOIN domains d ON d.id = m.domain_id
            WHERE (d.app_user_id = ? OR m.owner_user_id = ?) AND m.status = 'running'
            ORDER BY m.id DESC LIMIT 1
            """,
            (int(user["id"]), int(user["id"])),
        )
        row = await cur.fetchone()
        if row:
            return dict(row)

    lookup = (target_user or "").strip() or (str(user.get("linux_user") or "").strip() if role == "application" else "")
    if lookup:
        cur = await db.execute(
            """
            SELECT m.*, d.domain_name, d.linux_user
            FROM microvms m
            JOIN domains d ON d.id = m.domain_id
            WHERE (d.linux_user = ? OR d.domain_name = ?) AND m.status = 'running'
            ORDER BY m.id DESC LIMIT 1
            """,
            (lookup, lookup),
        )
        row = await cur.fetchone()
        if row:
            return dict(row)

    return None


def vm_sftp_list(vm_ip: str, subpath: str = "", search: str = "") -> Dict[str, Any]:
    """List directory contents inside MicroVM via SFTP."""
    clean_rel, abs_target = resolve_vm_path(subpath)
    q = (search or "").strip().lower()

    client = connect_vm_ssh(vm_ip)
    try:
        sftp = client.open_sftp()
        try:
            attrs = sftp.listdir_attr(abs_target)
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="Thư mục không tồn tại trong MicroVM.")

        items: List[Dict[str, Any]] = []
        for attr in attrs:
            name = attr.filename
            if name in (".", "..", ".ssh"):
                continue
            if q and q not in name.lower():
                continue
            is_dir = stat.S_ISDIR(attr.st_mode or 0)
            is_link = stat.S_ISLNK(attr.st_mode or 0)
            sz = int(attr.st_size or 0)
            mode_oct = oct((attr.st_mode or 0) & 0o777)[2:].zfill(3)
            mtime = int(attr.st_mtime or time.time())
            low = name.lower()
            ext = posixpath.splitext(low)[1]
            items.append({
                "name": name,
                "is_dir": is_dir,
                "is_symlink": is_link,
                "link_target": "",
                "symlink_safe": True,
                "size": sz,
                "size_formatted": _format_bytes(sz),
                "modified": mtime,
                "mode": mode_oct,
                "owner": VM_SSH_USER,
                "pmsn_owner": f"{mode_oct} / {VM_SSH_USER}",
                "protected": False,
                "is_archive": (not is_dir) and low.endswith(ARCHIVE_EXTS),
                "is_image": (not is_dir) and (ext in IMAGE_EXTS),
            })

        items.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
        return {
            "items": items,
            "current_path": clean_rel,
            "absolute_path": abs_target,
            "base_dir": VM_SITE_ROOT,
            "target_user": VM_SSH_USER,
            "vm_isolated": True,
        }
    finally:
        client.close()


def vm_sftp_read_bytes(vm_ip: str, subpath: str, max_bytes: int = 1024 * 1024) -> bytes:
    """Read file bytes from MicroVM via SFTP."""
    _, abs_target = resolve_vm_path(subpath)
    client = connect_vm_ssh(vm_ip)
    try:
        sftp = client.open_sftp()
        st = sftp.stat(abs_target)
        if stat.S_ISDIR(st.st_mode or 0):
            raise HTTPException(status_code=400, detail="Không thể đọc nội dung của thư mục.")
        if (st.st_size or 0) > max_bytes:
            raise HTTPException(status_code=413, detail=f"Tệp tin quá lớn ({_format_bytes(int(st.st_size or 0))}).")
        with sftp.open(abs_target, "rb") as fh:
            return fh.read(max_bytes + 1)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Tệp tin không tồn tại trong MicroVM.")
    finally:
        client.close()


def vm_sftp_write_bytes(vm_ip: str, subpath: str, data: bytes) -> str:
    """Write file bytes into MicroVM via SFTP."""
    _, abs_target = resolve_vm_path(subpath)
    client = connect_vm_ssh(vm_ip)
    try:
        sftp = client.open_sftp()
        with sftp.open(abs_target, "wb") as fh:
            fh.write(data)
        return abs_target
    finally:
        client.close()


def vm_sftp_mkdir(vm_ip: str, subpath: str) -> str:
    """Create directory inside MicroVM via SFTP."""
    _, abs_target = resolve_vm_path(subpath)
    client = connect_vm_ssh(vm_ip)
    try:
        sftp = client.open_sftp()
        sftp.mkdir(abs_target)
        return abs_target
    finally:
        client.close()


def vm_sftp_rename(vm_ip: str, old_subpath: str, new_subpath: str) -> str:
    """Rename/move path inside MicroVM via SFTP."""
    _, abs_old = resolve_vm_path(old_subpath)
    _, abs_new = resolve_vm_path(new_subpath)
    client = connect_vm_ssh(vm_ip)
    try:
        sftp = client.open_sftp()
        sftp.rename(abs_old, abs_new)
        return abs_new
    finally:
        client.close()


def vm_sftp_delete(vm_ip: str, subpath: str) -> None:
    """Recursively delete a file or directory inside MicroVM."""
    clean_rel, abs_target = resolve_vm_path(subpath)
    if not clean_rel:
        raise HTTPException(status_code=403, detail="Không được phép xóa thư mục gốc /var/www/site.")
    client = connect_vm_ssh(vm_ip)
    try:
        sftp = client.open_sftp()
        st = sftp.lstat(abs_target)
        if stat.S_ISDIR(st.st_mode or 0):
            # Use bounded rm -rf over SSH for nested directories
            import shlex
            _, stdout, stderr = client.exec_command(f"rm -rf {shlex.quote(abs_target)}")
            rc = stdout.channel.recv_exit_status()
            if rc != 0:
                err = stderr.read().decode("utf-8", errors="replace").strip()
                raise HTTPException(status_code=500, detail=err or "Không thể xóa thư mục trong MicroVM.")
        else:
            sftp.remove(abs_target)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Mục cần xóa không tồn tại trong MicroVM.")
    finally:
        client.close()
