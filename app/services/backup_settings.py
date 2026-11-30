"""
PressPanel: backup_settings.py - Cấu hình Backup & Restore + Giới hạn tài nguyên cgroupv2.
"""

import os
import time
import json
import shutil
import logging
import platform
import subprocess
from typing import Dict, Any, List, Tuple, Optional

from app.db.session import get_db_connection

logger = logging.getLogger(__name__)

BACKUP_LOGS_DIR = "/opt/presspanel/data/logs/backups"

DEFAULT_EXCLUDE_PATTERNS = [
    "wp-content/cache/*",
    "wp-content/litespeed/*",
    "wp-content/ai1wm-backups/*",
    "wp-content/updraft/*",
    "*.log",
    "*.tmp",
    "node_modules/*",
    ".git/*",
]

DEFAULT_BACKUP_SETTINGS: Dict[str, Any] = {
    # 1. Giới hạn tài nguyên cgroupv2 (presspanel-backup.slice)
    "cgroup_enabled": True,
    "cpu_quota_pct": 100,       # % CPU (100% = 1 core)
    "memory_max_mb": 1024,      # RAM tối đa cho tiến trình nén/upload/restore (MB)
    "io_read_mbps": 100,        # 0 = không giới hạn
    "io_write_mbps": 100,       # 0 = không giới hạn
    "io_weight": 100,           # 10 - 1000
    "nice_level": 10,           # -20 đến 19

    # 2. Hiệu năng nén & Mạng
    "compression": "gzip",      # gzip | pigz | zstd | none
    "compression_level": 6,     # 1 - 9
    "concurrency": 1,           # 1 - 4 luồng chạy song song trong Queue
    "rclone_bwlimit": "",       # VD: "50M", "10M", "" = không giới hạn
    "rclone_retries": 3,        # 1 - 10

    # 3. An toàn hệ thống & Thư mục tạm
    "temp_dir": "/tmp",
    "min_free_disk_gb": 2.0,
    "min_free_disk_pct": 5.0,
    "max_load_avg": 0.0,        # 0 = tắt; >0 = tạm hoãn nếu load 1m vượt ngưỡng

    # 4. Global Exclude Patterns
    "exclude_enabled": True,
    "exclude_patterns": list(DEFAULT_EXCLUDE_PATTERNS),

    # 5. Quản lý Log & Thông báo
    "log_retention_days": 30,
    "log_level": "INFO",        # INFO | DEBUG
    "notify_telegram_mode": "all",  # all | failed_only | none
    "notify_on_restore": True,
}


def _sanitize_settings(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    cfg = dict(DEFAULT_BACKUP_SETTINGS)
    if not isinstance(raw, dict):
        return cfg

    cfg["cgroup_enabled"] = bool(raw.get("cgroup_enabled", cfg["cgroup_enabled"]))
    cfg["cpu_quota_pct"] = max(10, min(1600, int(raw.get("cpu_quota_pct", cfg["cpu_quota_pct"]) or 100)))
    cfg["memory_max_mb"] = max(128, min(131072, int(raw.get("memory_max_mb", cfg["memory_max_mb"]) or 1024)))
    cfg["io_read_mbps"] = max(0, min(10000, int(raw.get("io_read_mbps", cfg["io_read_mbps"]) or 0)))
    cfg["io_write_mbps"] = max(0, min(10000, int(raw.get("io_write_mbps", cfg["io_write_mbps"]) or 0)))
    cfg["io_weight"] = max(10, min(1000, int(raw.get("io_weight", cfg["io_weight"]) or 100)))
    cfg["nice_level"] = max(-20, min(19, int(raw.get("nice_level", cfg["nice_level"]) or 10)))

    comp = str(raw.get("compression", cfg["compression"]) or "gzip").strip().lower()
    cfg["compression"] = comp if comp in ("uncompressed", "zip", "pigz", "gzip", "zstd", "none") else "gzip"
    cfg["compression_level"] = max(1, min(9, int(raw.get("compression_level", cfg["compression_level"]) or 6)))
    cfg["concurrency"] = max(1, min(4, int(raw.get("concurrency", cfg["concurrency"]) or 1)))
    cfg["rclone_bwlimit"] = str(raw.get("rclone_bwlimit", "") or "").strip()
    cfg["rclone_retries"] = max(1, min(10, int(raw.get("rclone_retries", cfg["rclone_retries"]) or 3)))

    tdir = str(raw.get("temp_dir", "/tmp") or "/tmp").strip()
    cfg["temp_dir"] = tdir if tdir.startswith("/") else "/tmp"
    cfg["min_free_disk_gb"] = max(0.0, float(raw.get("min_free_disk_gb", cfg["min_free_disk_gb"]) or 0.0))
    cfg["min_free_disk_pct"] = max(0.0, min(90.0, float(raw.get("min_free_disk_pct", cfg["min_free_disk_pct"]) or 0.0)))
    cfg["max_load_avg"] = max(0.0, float(raw.get("max_load_avg", cfg["max_load_avg"]) or 0.0))

    cfg["exclude_enabled"] = bool(raw.get("exclude_enabled", cfg["exclude_enabled"]))
    pats = raw.get("exclude_patterns", cfg["exclude_patterns"])
    if isinstance(pats, str):
        pats = [p.strip() for p in pats.splitlines() if p.strip()]
    elif isinstance(pats, list):
        pats = [str(p).strip() for p in pats if str(p).strip()]
    else:
        pats = list(DEFAULT_EXCLUDE_PATTERNS)
    cfg["exclude_patterns"] = pats

    cfg["log_retention_days"] = max(1, min(365, int(raw.get("log_retention_days", cfg["log_retention_days"]) or 30)))
    lvl = str(raw.get("log_level", "INFO") or "INFO").strip().upper()
    cfg["log_level"] = lvl if lvl in ("INFO", "DEBUG") else "INFO"
    tmode = str(raw.get("notify_telegram_mode", "all") or "all").strip().lower()
    cfg["notify_telegram_mode"] = tmode if tmode in ("all", "failed_only", "none") else "all"
    cfg["notify_on_restore"] = bool(raw.get("notify_on_restore", True))
    return cfg


async def get_backup_settings(db=None) -> Dict[str, Any]:
    close_after = False
    if db is None:
        db = await get_db_connection()
        close_after = True
    try:
        cur = await db.execute("SELECT value FROM system_settings WHERE key = 'backup_settings_json'")
        row = await cur.fetchone()
        if row and row[0]:
            try:
                parsed = json.loads(row[0])
                return _sanitize_settings(parsed)
            except Exception:
                pass
        return dict(DEFAULT_BACKUP_SETTINGS)
    finally:
        if close_after:
            await db.close()


async def save_backup_settings(payload: Dict[str, Any], db=None) -> Dict[str, Any]:
    cfg = _sanitize_settings(payload)
    close_after = False
    if db is None:
        db = await get_db_connection()
        close_after = True
    try:
        val = json.dumps(cfg, ensure_ascii=False)
        await db.execute(
            """
            INSERT INTO system_settings (key, value, updated_at)
            VALUES ('backup_settings_json', ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
            """,
            (val,),
        )
        await db.commit()
        return cfg
    finally:
        if close_after:
            await db.close()


def get_available_tools() -> Dict[str, Any]:
    rclone_bin = shutil.which("rclone") or ("/usr/bin/rclone" if os.path.exists("/usr/bin/rclone") else None)
    rclone_ver = ""
    if rclone_bin and platform.system() == "Linux":
        try:
            r = subprocess.run([rclone_bin, "version"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=2)
            if r.returncode == 0 and r.stdout:
                rclone_ver = r.stdout.splitlines()[0].strip()
        except Exception:
            pass
    return {
        "gzip": bool(shutil.which("gzip")),
        "pigz": bool(shutil.which("pigz")),
        "zstd": bool(shutil.which("zstd")),
        "zip": bool(shutil.which("zip")),
        "unzip": bool(shutil.which("unzip")),
        "rsync": bool(shutil.which("rsync")),
        "rclone": bool(rclone_bin),
        "rclone_version": rclone_ver,
        "systemd_run": os.path.exists("/usr/bin/systemd-run") or bool(shutil.which("systemd-run")),
        "cgroup_v2": os.path.exists("/sys/fs/cgroup/cgroup.controllers"),
    }


_ROOT_BLOCK_DEV_CACHE: Optional[str] = None


def _detect_root_block_device() -> str:
    """Phát hiện thiết bị block vật lý chứa / (VD: /dev/vda, /dev/sda, /dev/nvme0n1) cho cgroupv2 io.max."""
    global _ROOT_BLOCK_DEV_CACHE
    if _ROOT_BLOCK_DEV_CACHE is not None:
        return _ROOT_BLOCK_DEV_CACHE
    dev_path = ""
    try:
        r1 = subprocess.run(["findmnt", "-n", "-o", "SOURCE", "/"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=2)
        src = (r1.stdout or "").strip()
        if src.startswith("/dev/"):
            r2 = subprocess.run(["lsblk", "-no", "PKNAME", src], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=2)
            pk = (r2.stdout or "").strip().splitlines()
            if pk and pk[0].strip():
                cand = f"/dev/{pk[0].strip()}"
                if os.path.exists(cand):
                    dev_path = cand
            elif os.path.exists(src):
                dev_path = src
    except Exception:
        dev_path = ""
    _ROOT_BLOCK_DEV_CACHE = dev_path
    return dev_path


def build_cgroup_cmd(cmd: List[str], cfg: Optional[Dict[str, Any]] = None) -> List[str]:
    """
    Bọc lệnh (tar / mysqldump / rclone / gunzip) bằng systemd-run --scope vào slice presspanel-backup.slice
    để áp dụng giới hạn CPUQuota, MemoryMax, IOWeight, Nice, IOReadBandwidthMax, IOWriteBandwidthMax.
    Fallback tự động về nice/ionice nếu không có systemd-run.
    """
    if platform.system() != "Linux":
        return cmd
    c = cfg or DEFAULT_BACKUP_SETTINGS
    nice_val = int(c.get("nice_level", 10))

    if bool(c.get("cgroup_enabled", True)) and (os.path.exists("/usr/bin/systemd-run") or shutil.which("systemd-run")):
        sd_bin = "/usr/bin/systemd-run" if os.path.exists("/usr/bin/systemd-run") else shutil.which("systemd-run")
        prefix = [
            "sudo", sd_bin, "--scope", "--quiet",
            "--slice=presspanel-backup.slice",
            "-p", f"CPUQuota={int(c.get('cpu_quota_pct', 100))}%",
            "-p", f"MemoryMax={int(c.get('memory_max_mb', 1024))}M",
            "-p", f"IOWeight={int(c.get('io_weight', 100))}",
        ]
        io_r = int(c.get("io_read_mbps", 0) or 0)
        io_w = int(c.get("io_write_mbps", 0) or 0)
        if io_r > 0 or io_w > 0:
            blk = _detect_root_block_device()
            if blk:
                if io_r > 0:
                    prefix.extend(["-p", f"IOReadBandwidthMax={blk} {io_r}M"])
                if io_w > 0:
                    prefix.extend(["-p", f"IOWriteBandwidthMax={blk} {io_w}M"])
        inner_cmd = (["nice", "-n", str(nice_val)] + cmd) if shutil.which("nice") else cmd
        return prefix + ["--"] + inner_cmd

    # Fallback: nice + ionice
    fallback: List[str] = []
    if shutil.which("ionice"):
        fallback.extend(["ionice", "-c", "3"])
    if shutil.which("nice"):
        fallback.extend(["nice", "-n", str(nice_val)])
    return fallback + cmd


def check_system_safety(cfg: Dict[str, Any]) -> Tuple[bool, str]:
    """Kiểm tra dung lượng đĩa trống tối thiểu và Load Average trước khi chạy backup."""
    tdir = cfg.get("temp_dir") or "/tmp"
    check_path = tdir if os.path.exists(tdir) else "/tmp"
    try:
        du = shutil.disk_usage(check_path)
        free_gb = du.free / (1024 ** 3)
        free_pct = (du.free / max(1, du.total)) * 100.0
        min_gb = float(cfg.get("min_free_disk_gb", 2.0) or 0.0)
        min_pct = float(cfg.get("min_free_disk_pct", 5.0) or 0.0)
        if min_gb > 0 and free_gb < min_gb:
            return False, f"Dung lượng đĩa trống tại {check_path} chỉ còn {free_gb:.2f} GB (< ngưỡng an toàn {min_gb:.1f} GB)."
        if min_pct > 0 and free_pct < min_pct:
            return False, f"Tỷ lệ đĩa trống tại {check_path} chỉ còn {free_pct:.1f}% (< ngưỡng an toàn {min_pct:.1f}%)."
    except Exception:
        pass

    max_load = float(cfg.get("max_load_avg", 0.0) or 0.0)
    if max_load > 0 and hasattr(os, "getloadavg"):
        try:
            load1 = os.getloadavg()[0]
            if load1 > max_load:
                return False, f"LOAD_HIGH:{load1:.2f}>{max_load:.2f}"
        except Exception:
            pass
    return True, "ok"


def cleanup_old_backup_logs(retention_days: int = 30) -> int:
    """Dọn dẹp file log backup cũ hơn retention_days ngày."""
    if not os.path.exists(BACKUP_LOGS_DIR):
        return 0
    cutoff = time.time() - (max(1, int(retention_days)) * 86400)
    removed = 0
    try:
        for fn in os.listdir(BACKUP_LOGS_DIR):
            if not fn.endswith(".log"):
                continue
            fp = os.path.join(BACKUP_LOGS_DIR, fn)
            try:
                if os.path.isfile(fp) and os.path.getmtime(fp) < cutoff:
                    os.remove(fp)
                    removed += 1
            except Exception:
                pass
    except Exception:
        pass
    return removed
