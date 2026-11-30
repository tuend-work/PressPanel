"""
Multi-format Archive Preview & Manipulation Service for PressPanel File Manager.

Supports:
- Full Read/Write: .zip, .tar, .tar.gz, .tgz, .tar.bz2, .tbz2, .tar.xz, .txz,
  and single-file .gz, .bz2, .xz
- Read & Selective Extract: .tar.zst, .tzst (via tar --zstd)
- Optional Read-Only: .7z, .rar (when 7z / unrar CLI is installed)
"""

import bz2
import datetime
import gzip
import io
import lzma
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import zipfile
from collections import OrderedDict
from pathlib import Path
from typing import Dict, List, Optional, Tuple

_ARCHIVE_LIST_CACHE: "OrderedDict[Tuple[str, int, int], Tuple[Dict[str, object], List[Dict[str, object]]]]" = OrderedDict()
_ARCHIVE_CACHE_MAX = 16


def _invalidate_archive_cache(archive_path: str) -> None:
    abs_p = os.path.abspath(archive_path)
    for k in [key for key in _ARCHIVE_LIST_CACHE if key[0] == abs_p]:
        _ARCHIVE_LIST_CACHE.pop(k, None)

SUPPORTED_ARCHIVE_EXTS = (
    ".tar.gz",
    ".tgz",
    ".tar.bz2",
    ".tbz2",
    ".tar.xz",
    ".txz",
    ".tar.zst",
    ".tzst",
    ".zip",
    ".tar",
    ".gz",
    ".bz2",
    ".xz",
    ".7z",
    ".rar",
)

MAX_PREVIEW_TEXT_BYTES = 5 * 1024 * 1024       # 5 MB max for in-archive text preview/edit
MAX_MODIFY_ARCHIVE_BYTES = 200 * 1024 * 1024   # 200 MB max for atomic archive rewrite
MAX_EXTRACT_ENTRIES = 15000
MAX_EXTRACT_BYTES = 1024 * 1024 * 1024         # 1 GB Zip Bomb Guard

BINARY_EXTS = (
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tiff",
    ".pdf", ".mp4", ".mkv", ".avi", ".mov", ".mp3", ".wav", ".ogg", ".flac",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".so", ".dll", ".exe", ".bin", ".o", ".a", ".pyc", ".pyo", ".class",
    ".zip", ".gz", ".tar", ".tgz", ".bz2", ".xz", ".zst", ".rar", ".7z",
    ".sqlite", ".sqlite3", ".db",
)

TAR_WRITE_MODES = {
    "tar": "w",
    "tar_gz": "w:gz",
    "tar_bz2": "w:bz2",
    "tar_xz": "w:xz",
}

TAR_READ_MODES = {
    "tar": "r:",
    "tar_gz": "r:gz",
    "tar_bz2": "r:bz2",
    "tar_xz": "r:xz",
}


def detect_archive_type(path: str) -> Dict[str, object]:
    """Detect archive format, display label, and whether in-place modification is supported."""
    low = (path or "").lower()
    if low.endswith((".tar.gz", ".tgz")):
        return {"type": "tar_gz", "label": "TAR.GZ", "can_modify": True}
    if low.endswith((".tar.bz2", ".tbz2")):
        return {"type": "tar_bz2", "label": "TAR.BZ2", "can_modify": True}
    if low.endswith((".tar.xz", ".txz")):
        return {"type": "tar_xz", "label": "TAR.XZ", "can_modify": True}
    if low.endswith((".tar.zst", ".tzst")):
        return {"type": "tar_zst", "label": "TAR.ZST", "can_modify": False}
    if low.endswith(".tar"):
        return {"type": "tar", "label": "TAR", "can_modify": True}
    if low.endswith(".zip"):
        return {"type": "zip", "label": "ZIP", "can_modify": True}
    if low.endswith(".gz"):
        return {"type": "single_gz", "label": "GZ", "can_modify": True}
    if low.endswith(".bz2"):
        return {"type": "single_bz2", "label": "BZ2", "can_modify": True}
    if low.endswith(".xz"):
        return {"type": "single_xz", "label": "XZ", "can_modify": True}
    if low.endswith(".7z"):
        return {"type": "7z", "label": "7Z", "can_modify": False}
    if low.endswith(".rar"):
        return {"type": "rar", "label": "RAR", "can_modify": False}
    raise ValueError("Định dạng tệp nén không được hỗ trợ.")


def _normalize_member_path(raw: str) -> str:
    """Normalize an archive member path and reject any path traversal segments."""
    norm = (raw or "").replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.strip("/")
    if not norm:
        return ""
    parts = [p for p in norm.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise ValueError(f"Đường dẫn không hợp lệ bên trong tệp nén: {raw}")
    return "/".join(parts)


def _format_bytes(size: int) -> str:
    if size is None or size < 0:
        return "0 B"
    val = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{int(val)} B" if unit == "B" else f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{size} B"


def _format_mtime(ts: float) -> str:
    if not ts:
        return "-"
    try:
        return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return "-"


def _is_text_editable(name: str, is_dir: bool, size: int) -> bool:
    if is_dir or size > MAX_PREVIEW_TEXT_BYTES:
        return False
    low = (name or "").lower()
    return not low.endswith(BINARY_EXTS)


def _single_inner_filename(archive_path: str, suffix: str) -> str:
    base = os.path.basename(archive_path)
    if base.lower().endswith(suffix):
        stripped = base[: -len(suffix)]
        if stripped:
            return stripped
    return base + ".out"


def _zip_entry_mtime(zi: zipfile.ZipInfo) -> float:
    try:
        return time.mktime(zi.date_time + (0, 0, -1))
    except Exception:
        return 0.0


def _collect_all_entries(archive_path: str) -> Tuple[Dict[str, object], List[Dict[str, object]]]:
    """Return (archive_info, flat_entries) where each entry has full_path, is_dir, size, modified."""
    abs_p = os.path.abspath(archive_path)
    cache_key = None
    try:
        st = os.stat(abs_p)
        cache_key = (abs_p, st.st_mtime_ns, st.st_size)
        if cache_key in _ARCHIVE_LIST_CACHE:
            _ARCHIVE_LIST_CACHE.move_to_end(cache_key)
            return _ARCHIVE_LIST_CACHE[cache_key]
    except OSError:
        pass

    info = detect_archive_type(archive_path)
    atype = info["type"]
    flat: List[Dict[str, object]] = []

    if atype == "zip":
        with zipfile.ZipFile(archive_path, "r") as zf:
            for zi in zf.infolist():
                norm = _normalize_member_path(zi.filename)
                if not norm:
                    continue
                flat.append({
                    "full_path": norm,
                    "is_dir": zi.is_dir(),
                    "size": 0 if zi.is_dir() else zi.file_size,
                    "modified": _format_mtime(_zip_entry_mtime(zi)),
                })

    elif atype in TAR_READ_MODES:
        with tarfile.open(archive_path, TAR_READ_MODES[atype]) as tf:
            for ti in tf.getmembers():
                norm = _normalize_member_path(ti.name)
                if not norm:
                    continue
                flat.append({
                    "full_path": norm,
                    "is_dir": ti.isdir(),
                    "size": 0 if ti.isdir() else ti.size,
                    "modified": _format_mtime(ti.mtime),
                })

    elif atype in ("single_gz", "single_bz2", "single_xz"):
        ext_map = {"single_gz": ".gz", "single_bz2": ".bz2", "single_xz": ".xz"}
        inner_name = _single_inner_filename(archive_path, ext_map[atype])
        opener = gzip.open if atype == "single_gz" else (bz2.open if atype == "single_bz2" else lzma.open)
        total = 0
        with opener(archive_path, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_EXTRACT_BYTES:
                    break
        st = os.stat(archive_path)
        flat.append({
            "full_path": inner_name,
            "is_dir": False,
            "size": total,
            "modified": _format_mtime(st.st_mtime),
        })

    elif atype == "tar_zst":
        proc = subprocess.run(
            ["tar", "--zstd", "-tvf", archive_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Không thể đọc tệp .tar.zst: {proc.stderr.strip()}")
        for line in proc.stdout.splitlines():
            # Format: drwxr-xr-x user/group size YYYY-MM-DD HH:MM path
            m = re.match(r"^([dlrwxstST\-]+)\s+\S+\s+(\d+)\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?)\s+(.+)$", line.strip())
            if not m:
                continue
            perms, sz_str, dt_str, raw_name = m.groups()
            is_dir = perms.startswith("d")
            raw_name = raw_name.split(" -> ")[0].strip()
            norm = _normalize_member_path(raw_name)
            if not norm:
                continue
            flat.append({
                "full_path": norm,
                "is_dir": is_dir,
                "size": 0 if is_dir else int(sz_str),
                "modified": dt_str,
            })

    elif atype == "7z":
        if not shutil.which("7z"):
            raise RuntimeError("Máy chủ chưa cài đặt công cụ '7z' (p7zip-full) để xem trước tệp .7z.")
        proc = subprocess.run(["7z", "l", "-slt", archive_path], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if proc.returncode != 0:
            raise RuntimeError(f"Không thể đọc tệp .7z: {proc.stderr.strip()}")
        cur: Dict[str, str] = {}
        for line in proc.stdout.splitlines() + [""]:
            line = line.strip()
            if not line:
                if "Path" in cur and cur["Path"] != archive_path:
                    norm = _normalize_member_path(cur["Path"])
                    if norm:
                        is_dir = cur.get("Folder", "-") == "+" or "D" in cur.get("Attributes", "")
                        flat.append({
                            "full_path": norm,
                            "is_dir": is_dir,
                            "size": 0 if is_dir else int(cur.get("Size", "0") or 0),
                            "modified": cur.get("Modified", "-")[:19],
                        })
                cur = {}
            elif " = " in line:
                k, v = line.split(" = ", 1)
                cur[k.strip()] = v.strip()

    elif atype == "rar":
        if not shutil.which("unrar"):
            raise RuntimeError("Máy chủ chưa cài đặt công cụ 'unrar' để xem trước tệp .rar.")
        proc = subprocess.run(["unrar", "lb", archive_path], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if proc.returncode != 0:
            raise RuntimeError(f"Không thể đọc tệp .rar: {proc.stderr.strip()}")
        for line in proc.stdout.splitlines():
            norm = _normalize_member_path(line)
            if not norm:
                continue
            flat.append({
                "full_path": norm,
                "is_dir": line.rstrip().endswith(("/", "\\")),
                "size": 0,
                "modified": "-",
            })

    if cache_key is not None:
        _ARCHIVE_LIST_CACHE[cache_key] = (info, flat)
        if len(_ARCHIVE_LIST_CACHE) > _ARCHIVE_CACHE_MAX:
            _ARCHIVE_LIST_CACHE.popitem(last=False)

    return info, flat


def list_archive_entries(archive_path: str, inner_path: str = "") -> Dict[str, object]:
    """List direct children inside `inner_path` of an archive, synthesizing virtual dirs if needed."""
    norm_inner = _normalize_member_path(inner_path)
    info, flat = _collect_all_entries(archive_path)

    prefix = f"{norm_inner}/" if norm_inner else ""
    children_map: Dict[str, Dict[str, object]] = {}

    for item in flat:
        fp = str(item["full_path"])
        if prefix:
            if not fp.startswith(prefix):
                continue
            rel = fp[len(prefix):]
        else:
            rel = fp
        if not rel:
            continue

        if "/" in rel:
            top_name = rel.split("/", 1)[0]
            child_full = f"{prefix}{top_name}"
            if child_full not in children_map:
                children_map[child_full] = {
                    "name": top_name,
                    "full_path": child_full,
                    "is_dir": True,
                    "size": 0,
                    "size_formatted": "-",
                    "modified": item["modified"],
                    "is_text_editable": False,
                }
        else:
            is_dir = bool(item["is_dir"])
            sz = int(item["size"])
            children_map[fp] = {
                "name": rel,
                "full_path": fp,
                "is_dir": is_dir,
                "size": sz,
                "size_formatted": "-" if is_dir else _format_bytes(sz),
                "modified": item["modified"],
                "is_text_editable": _is_text_editable(rel, is_dir, sz),
            }

    entries = sorted(children_map.values(), key=lambda x: (not bool(x["is_dir"]), str(x["name"]).lower()))
    archive_size = os.path.getsize(archive_path) if os.path.exists(archive_path) else 0

    return {
        "archive_type": info["type"],
        "archive_label": info["label"],
        "can_modify": bool(info["can_modify"]) and (archive_size <= MAX_MODIFY_ARCHIVE_BYTES),
        "inner_path": norm_inner,
        "entries": entries,
        "total_entries": len(flat),
    }


def _decode_text_bytes(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def read_archive_member(archive_path: str, member_path: str) -> Dict[str, object]:
    """Read a text file inside an archive (up to MAX_PREVIEW_TEXT_BYTES)."""
    norm_target = _normalize_member_path(member_path)
    if not norm_target:
        raise ValueError("Đường dẫn tệp bên trong không hợp lệ.")
    info = detect_archive_type(archive_path)
    atype = info["type"]
    raw: Optional[bytes] = None

    if atype == "zip":
        with zipfile.ZipFile(archive_path, "r") as zf:
            for zi in zf.infolist():
                if _normalize_member_path(zi.filename) == norm_target and not zi.is_dir():
                    if zi.file_size > MAX_PREVIEW_TEXT_BYTES:
                        raise ValueError("Tệp vượt quá giới hạn xem/sửa trực tiếp (5 MB).")
                    with zf.open(zi, "r") as f:
                        raw = f.read(MAX_PREVIEW_TEXT_BYTES + 1)
                    break

    elif atype in TAR_READ_MODES:
        with tarfile.open(archive_path, TAR_READ_MODES[atype]) as tf:
            for ti in tf.getmembers():
                if _normalize_member_path(ti.name) == norm_target and not ti.isdir():
                    if ti.size > MAX_PREVIEW_TEXT_BYTES:
                        raise ValueError("Tệp vượt quá giới hạn xem/sửa trực tiếp (5 MB).")
                    f = tf.extractfile(ti)
                    if f is not None:
                        raw = f.read(MAX_PREVIEW_TEXT_BYTES + 1)
                    break

    elif atype in ("single_gz", "single_bz2", "single_xz"):
        opener = gzip.open if atype == "single_gz" else (bz2.open if atype == "single_bz2" else lzma.open)
        with opener(archive_path, "rb") as f:
            raw = f.read(MAX_PREVIEW_TEXT_BYTES + 1)

    elif atype == "tar_zst":
        proc = subprocess.run(
            ["tar", "--zstd", "-xOf", archive_path, norm_target],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if proc.returncode == 0:
            raw = proc.stdout[: MAX_PREVIEW_TEXT_BYTES + 1]
    else:
        raise ValueError("Định dạng tệp nén này chưa hỗ trợ xem trực tiếp nội dung tệp.")

    if raw is None:
        raise FileNotFoundError(f"Không tìm thấy tệp '{norm_target}' trong tệp nén.")
    if len(raw) > MAX_PREVIEW_TEXT_BYTES:
        raise ValueError("Tệp vượt quá giới hạn xem/sửa trực tiếp (5 MB).")

    return {"content": _decode_text_bytes(raw), "size": len(raw)}


def _atomic_replace_file(src_tmp: str, dest_path: str) -> None:
    """Atomically replace `dest_path` with `src_tmp`, preserving mode if possible."""
    mode = 0o644
    try:
        mode = os.stat(dest_path).st_mode & 0o777
    except Exception:
        pass
    try:
        os.chmod(src_tmp, mode)
        os.replace(src_tmp, dest_path)
    except PermissionError:
        subprocess.run(["sudo", "cp", src_tmp, dest_path], check=True)
        subprocess.run(["sudo", "chmod", oct(mode)[2:], dest_path], check=False)
        if os.path.exists(src_tmp):
            os.remove(src_tmp)
    _invalidate_archive_cache(dest_path)


def _assert_modifiable(archive_path: str) -> Dict[str, object]:
    info = detect_archive_type(archive_path)
    if not info["can_modify"]:
        raise ValueError(f"Định dạng {info['label']} chỉ hỗ trợ xem trước và giải nén, chưa hỗ trợ chỉnh sửa trực tiếp.")
    if os.path.getsize(archive_path) > MAX_MODIFY_ARCHIVE_BYTES:
        raise ValueError("Tệp nén vượt quá 200 MB, không hỗ trợ ghi đè trực tiếp để đảm bảo an toàn.")
    return info


def update_archive_member(archive_path: str, member_path: str, content: str) -> Dict[str, object]:
    """Update a single text member inside an archive atomically."""
    info = _assert_modifiable(archive_path)
    atype = info["type"]
    norm_target = _normalize_member_path(member_path)
    if not norm_target:
        raise ValueError("Đường dẫn tệp không hợp lệ.")
    data = (content or "").encode("utf-8")
    if len(data) > MAX_PREVIEW_TEXT_BYTES:
        raise ValueError("Nội dung tệp vượt quá giới hạn 5 MB.")

    fd, tmp_arc = tempfile.mkstemp(prefix="pp_arcupd_", dir=os.path.dirname(archive_path) if os.access(os.path.dirname(archive_path), os.W_OK) else None)
    os.close(fd)

    try:
        if atype == "zip":
            found = False
            with zipfile.ZipFile(archive_path, "r") as zin, zipfile.ZipFile(tmp_arc, "w", compression=zipfile.ZIP_DEFLATED) as zout:
                for zi in zin.infolist():
                    if _normalize_member_path(zi.filename) == norm_target and not zi.is_dir():
                        found = True
                        continue
                    zout.writestr(zi, zin.read(zi.filename))
                if not found:
                    raise FileNotFoundError(f"Không tìm thấy tệp '{norm_target}' trong tệp .zip.")
                zout.writestr(norm_target, data)

        elif atype in TAR_WRITE_MODES:
            found = False
            with tarfile.open(archive_path, TAR_READ_MODES[atype]) as tin, tarfile.open(tmp_arc, TAR_WRITE_MODES[atype]) as tout:
                for ti in tin.getmembers():
                    if _normalize_member_path(ti.name) == norm_target and not ti.isdir():
                        found = True
                        new_ti = tarfile.TarInfo(name=ti.name)
                        new_ti.size = len(data)
                        new_ti.mode = ti.mode
                        new_ti.mtime = int(time.time())
                        tout.addfile(new_ti, io.BytesIO(data))
                    else:
                        fobj = tin.extractfile(ti) if ti.isfile() else None
                        tout.addfile(ti, fobj)
                if not found:
                    raise FileNotFoundError(f"Không tìm thấy tệp '{norm_target}' trong tệp nén.")

        elif atype in ("single_gz", "single_bz2", "single_xz"):
            opener = gzip.open if atype == "single_gz" else (bz2.open if atype == "single_bz2" else lzma.open)
            with opener(tmp_arc, "wb") as fout:
                fout.write(data)

        _atomic_replace_file(tmp_arc, archive_path)
        return {"status": "ok", "member_path": norm_target, "size": len(data)}
    finally:
        if os.path.exists(tmp_arc):
            os.remove(tmp_arc)


def delete_archive_members(archive_path: str, members: List[str]) -> Dict[str, object]:
    """Delete one or more files/folders from an archive atomically."""
    info = _assert_modifiable(archive_path)
    atype = info["type"]
    if atype in ("single_gz", "single_bz2", "single_xz"):
        raise ValueError("Tệp nén đơn (.gz/.bz2/.xz) chỉ chứa 1 tệp; hãy xóa trực tiếp tệp nén từ File Manager.")

    targets = [_normalize_member_path(m) for m in (members or []) if _normalize_member_path(m)]
    if not targets:
        raise ValueError("Chưa chọn mục nào để xóa.")

    def _matches(norm_p: str) -> bool:
        return any(norm_p == t or norm_p.startswith(t + "/") for t in targets)

    fd, tmp_arc = tempfile.mkstemp(prefix="pp_arcdel_", dir=os.path.dirname(archive_path) if os.access(os.path.dirname(archive_path), os.W_OK) else None)
    os.close(fd)
    deleted_count = 0

    try:
        if atype == "zip":
            with zipfile.ZipFile(archive_path, "r") as zin, zipfile.ZipFile(tmp_arc, "w", compression=zipfile.ZIP_DEFLATED) as zout:
                for zi in zin.infolist():
                    if _matches(_normalize_member_path(zi.filename)):
                        deleted_count += 1
                        continue
                    zout.writestr(zi, zin.read(zi.filename))

        elif atype in TAR_WRITE_MODES:
            with tarfile.open(archive_path, TAR_READ_MODES[atype]) as tin, tarfile.open(tmp_arc, TAR_WRITE_MODES[atype]) as tout:
                for ti in tin.getmembers():
                    if _matches(_normalize_member_path(ti.name)):
                        deleted_count += 1
                        continue
                    fobj = tin.extractfile(ti) if ti.isfile() else None
                    tout.addfile(ti, fobj)

        _atomic_replace_file(tmp_arc, archive_path)
        return {"status": "ok", "deleted_count": deleted_count}
    finally:
        if os.path.exists(tmp_arc):
            os.remove(tmp_arc)


def add_files_to_archive(archive_path: str, inner_path: str, files_data: List[Tuple[str, bytes]]) -> Dict[str, object]:
    """Add (or overwrite) uploaded files into `inner_path` inside an archive atomically."""
    info = _assert_modifiable(archive_path)
    atype = info["type"]
    if atype in ("single_gz", "single_bz2", "single_xz"):
        raise ValueError("Không thể thêm tệp vào tệp nén đơn (.gz/.bz2/.xz).")

    norm_inner = _normalize_member_path(inner_path)
    if not files_data:
        raise ValueError("Không có tệp nào để thêm vào tệp nén.")

    new_entries: List[Tuple[str, bytes]] = []
    new_paths = set()
    for fn, raw in files_data:
        base_fn = os.path.basename((fn or "").replace("\\", "/")).strip()
        if not base_fn or base_fn in (".", ".."):
            raise ValueError(f"Tên tệp không hợp lệ: {fn}")
        full_member = f"{norm_inner}/{base_fn}" if norm_inner else base_fn
        new_entries.append((full_member, raw))
        new_paths.add(full_member)

    fd, tmp_arc = tempfile.mkstemp(prefix="pp_arcadd_", dir=os.path.dirname(archive_path) if os.access(os.path.dirname(archive_path), os.W_OK) else None)
    os.close(fd)

    try:
        if atype == "zip":
            with zipfile.ZipFile(archive_path, "r") as zin, zipfile.ZipFile(tmp_arc, "w", compression=zipfile.ZIP_DEFLATED) as zout:
                for zi in zin.infolist():
                    if _normalize_member_path(zi.filename) in new_paths:
                        continue
                    zout.writestr(zi, zin.read(zi.filename))
                for m_path, raw in new_entries:
                    zout.writestr(m_path, raw)

        elif atype in TAR_WRITE_MODES:
            with tarfile.open(archive_path, TAR_READ_MODES[atype]) as tin, tarfile.open(tmp_arc, TAR_WRITE_MODES[atype]) as tout:
                for ti in tin.getmembers():
                    if _normalize_member_path(ti.name) in new_paths:
                        continue
                    fobj = tin.extractfile(ti) if ti.isfile() else None
                    tout.addfile(ti, fobj)
                now = int(time.time())
                for m_path, raw in new_entries:
                    ti = tarfile.TarInfo(name=m_path)
                    ti.size = len(raw)
                    ti.mode = 0o644
                    ti.mtime = now
                    tout.addfile(ti, io.BytesIO(raw))

        _atomic_replace_file(tmp_arc, archive_path)
        return {"status": "ok", "added": [m for m, _ in new_entries]}
    finally:
        if os.path.exists(tmp_arc):
            os.remove(tmp_arc)


def extract_archive_members(
    archive_path: str,
    members: Optional[List[str]],
    tmp_extract_dir: str,
    strip_prefix: str = "",
) -> Dict[str, object]:
    """Safely extract selected members (or all if `members` is empty) into `tmp_extract_dir`."""
    info = detect_archive_type(archive_path)
    atype = info["type"]
    targets = [_normalize_member_path(m) for m in (members or []) if _normalize_member_path(m)]
    strip_p = _normalize_member_path(strip_prefix)

    def _matches(norm_p: str) -> bool:
        if not targets:
            return True
        return any(norm_p == t or norm_p.startswith(t + "/") for t in targets)

    def _dest_rel_path(norm_p: str) -> str:
        if strip_p and norm_p.startswith(strip_p + "/"):
            return norm_p[len(strip_p) + 1 :]
        return norm_p

    real_tmp = os.path.realpath(tmp_extract_dir)
    extracted_count = 0
    total_size = 0

    def _safe_target(norm_p: str) -> str:
        target_m = os.path.abspath(os.path.join(real_tmp, norm_p))
        Path(target_m).relative_to(Path(real_tmp))
        return target_m

    if atype == "zip":
        with zipfile.ZipFile(archive_path, "r") as zf:
            infos = zf.infolist()
            if len(infos) > MAX_EXTRACT_ENTRIES:
                raise ValueError(f"File nén chứa quá nhiều mục (> {MAX_EXTRACT_ENTRIES}).")
            for zi in infos:
                norm = _normalize_member_path(zi.filename)
                if not norm or not _matches(norm):
                    continue
                unix_mode = (zi.external_attr >> 16) & 0o170000
                if unix_mode == 0o120000:
                    continue
                rel_out = _dest_rel_path(norm)
                if not rel_out:
                    continue
                target_m = _safe_target(rel_out)
                if zi.is_dir():
                    os.makedirs(target_m, exist_ok=True)
                    os.chmod(target_m, 0o755)
                else:
                    total_size += zi.file_size
                    if total_size > MAX_EXTRACT_BYTES:
                        raise ValueError("Tổng dung lượng giải nén vượt quá giới hạn an toàn 1 GB (Zip Bomb Guard).")
                    os.makedirs(os.path.dirname(target_m), exist_ok=True)
                    with zf.open(zi, "r") as src_f, open(target_m, "wb") as out_f:
                        shutil.copyfileobj(src_f, out_f)
                    os.chmod(target_m, 0o644)
                    extracted_count += 1

    elif atype in TAR_READ_MODES:
        with tarfile.open(archive_path, TAR_READ_MODES[atype]) as tf:
            t_members = tf.getmembers()
            if len(t_members) > MAX_EXTRACT_ENTRIES:
                raise ValueError(f"File nén chứa quá nhiều mục (> {MAX_EXTRACT_ENTRIES}).")
            for ti in t_members:
                norm = _normalize_member_path(ti.name)
                if not norm or not _matches(norm):
                    continue
                if ti.issym() or ti.islnk() or ti.isdev():
                    continue
                rel_out = _dest_rel_path(norm)
                if not rel_out:
                    continue
                target_m = _safe_target(rel_out)
                if ti.isdir():
                    os.makedirs(target_m, exist_ok=True)
                    os.chmod(target_m, 0o755)
                elif ti.isfile():
                    total_size += ti.size
                    if total_size > MAX_EXTRACT_BYTES:
                        raise ValueError("Tổng dung lượng giải nén vượt quá giới hạn an toàn 1 GB (Zip Bomb Guard).")
                    os.makedirs(os.path.dirname(target_m), exist_ok=True)
                    src_f = tf.extractfile(ti)
                    if src_f is not None:
                        with src_f, open(target_m, "wb") as out_f:
                            shutil.copyfileobj(src_f, out_f)
                        os.chmod(target_m, 0o644)
                        extracted_count += 1

    elif atype in ("single_gz", "single_bz2", "single_xz"):
        ext_map = {"single_gz": ".gz", "single_bz2": ".bz2", "single_xz": ".xz"}
        inner_name = _single_inner_filename(archive_path, ext_map[atype])
        opener = gzip.open if atype == "single_gz" else (bz2.open if atype == "single_bz2" else lzma.open)
        target_m = _safe_target(inner_name)
        with opener(archive_path, "rb") as src_f, open(target_m, "wb") as out_f:
            while True:
                chunk = src_f.read(65536)
                if not chunk:
                    break
                total_size += len(chunk)
                if total_size > MAX_EXTRACT_BYTES:
                    raise ValueError("Tổng dung lượng giải nén vượt quá giới hạn an toàn 1 GB.")
                out_f.write(chunk)
        os.chmod(target_m, 0o644)
        extracted_count = 1

    elif atype == "tar_zst":
        # Inspect first to block Tar Slip
        _, flat = _collect_all_entries(archive_path)
        if len(flat) > MAX_EXTRACT_ENTRIES:
            raise ValueError(f"File nén chứa quá nhiều mục (> {MAX_EXTRACT_ENTRIES}).")
        cmd = ["tar", "--zstd", "-xf", archive_path, "-C", real_tmp]
        if targets:
            cmd.extend(targets)
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if proc.returncode != 0:
            raise RuntimeError(f"Lỗi giải nén .tar.zst: {proc.stderr.strip()}")
        for _, _, files in os.walk(real_tmp):
            extracted_count += len(files)

    else:
        raise ValueError(f"Chưa hỗ trợ giải nén định dạng {info['label']}.")

    return {"extracted_count": extracted_count, "total_size": total_size}
