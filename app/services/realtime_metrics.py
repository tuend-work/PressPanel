import os
import glob
import time
import asyncio
import platform
from typing import Dict, List, Any, Optional, Tuple

# ==============================================================================
# Single Snapshot Hub (On-Demand + Auto-Idle 20s)
# - Quet /proc/<pid>/stat + cgroup v2 + psutil 1 lan moi 2.0s khi co nguoi xem.
# - Tu dong ngu (0% CPU) neu qua 20s khong co API nao doc snapshot.
# - Ca 3 API (/status, /domains, /resource-monitor) doc chung 1 LATEST_SNAPSHOT.
# ==============================================================================

_POLL_INTERVAL_SEC = 2.0
_IDLE_SLEEP_AFTER_SEC = 20.0

_LATEST_SNAPSHOT: Dict[str, Any] = {
    "ts": 0.0,
    "server_cpu_pct": 0.0,
    "users": {},  # username -> {"cpu_pct": float, "rss_bytes": int, "cgroup_mem_bytes": int, "pids": [str]}
}
_PREV_RAW_SAMPLE: Optional[Dict[str, Any]] = None
_LAST_ACCESS_TS: float = 0.0
_SAMPLER_TASK: Optional[asyncio.Task] = None
_SAMPLER_LOCK: Optional[asyncio.Lock] = None


def _get_lock() -> asyncio.Lock:
    global _SAMPLER_LOCK
    if _SAMPLER_LOCK is None:
        _SAMPLER_LOCK = asyncio.Lock()
    return _SAMPLER_LOCK


def _read_proc_mem_parts(pdir: str, rss_bytes: int, page_size: int) -> Tuple[Optional[int], int, int]:
    """Tra ve (pss_bytes_or_None, private_bytes, shared_bytes) de tranh cong trung Shared OPcache."""
    try:
        with open(f"{pdir}/smaps_rollup", "r", encoding="utf-8", errors="ignore") as mf:
            for line in mf:
                if line.startswith("Pss:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        return int(parts[1]) * 1024, 0, 0
    except Exception:
        pass

    try:
        with open(f"{pdir}/statm", "r", encoding="utf-8", errors="ignore") as smf:
            parts = smf.read().split()
            if len(parts) >= 3:
                res_pages = int(parts[1])
                shr_pages = int(parts[2])
                priv_bytes = max(0, res_pages - shr_pages) * page_size
                shr_bytes = max(0, shr_pages) * page_size
                return None, priv_bytes, shr_bytes
    except Exception:
        pass

    return None, rss_bytes, 0


def _read_raw_linux_sample() -> Dict[str, Any]:
    """Quet 1 luot /proc/<pid>/stat, smaps_rollup/statm, cgroup v2 va psutil."""
    server_cpu_pct = 0.0
    try:
        import psutil
        val = psutil.cpu_percent(interval=None)
        if val >= 0:
            server_cpu_pct = round(float(val), 1)
    except Exception:
        pass

    procs: Dict[int, Tuple[str, int, int, Optional[int], int, int]] = {}  # pid -> (user, ticks, rss, pss, priv, shr)
    cgroups_cpu: Dict[str, int] = {}
    cgroups_mem: Dict[str, int] = {}

    if platform.system() != "Linux":
        return {
            "ts": time.monotonic(),
            "server_cpu_pct": server_cpu_pct,
            "procs": procs,
            "cgroups_cpu": cgroups_cpu,
            "cgroups_mem": cgroups_mem,
        }

    try:
        import pwd
    except ImportError:
        pwd = None

    page_size = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096
    uid_cache: Dict[int, str] = {}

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
                ticks = int(fields[11]) + int(fields[12])
                rss_bytes = max(0, int(fields[21])) * page_size

                # Bo qua tien trinh he thong khong phai user/web neu khong can
                if uid < 1000 and u_name not in ("www-data", "nginx", "nobody", "pma", "roundcube", "pgadmin"):
                    if not ("lsphp" in comm or "php-fpm" in comm):
                        continue

                target_user = u_name
                if ("lsphp" in comm or "php-fpm" in comm or "pool" in comm) and uid < 1000:
                    try:
                        with open(f"{pdir}/cmdline", "rb") as cf:
                            cmd_str = cf.read().replace(b"\x00", b" ").decode("utf-8", errors="ignore")
                        if "pool " in cmd_str:
                            pool_u = cmd_str.split("pool ", 1)[1].strip().split()[0]
                            if pool_u:
                                target_user = pool_u
                    except Exception:
                        pass

                pss_b, priv_b, shr_b = _read_proc_mem_parts(pdir, rss_bytes, page_size)
                procs[pid] = (target_user, ticks, rss_bytes, pss_b, priv_b, shr_b)
            except (FileNotFoundError, ProcessLookupError, PermissionError, ValueError):
                continue
    except Exception:
        pass

    # Quet dong tat ca cgroup user_* trong /sys/fs/cgroup/wpc
    for cg_dir in glob.glob("/sys/fs/cgroup/wpc/*/user_*") + glob.glob("/sys/fs/cgroup/wpc/user_*"):
        base = os.path.basename(cg_dir)
        if not base.startswith("user_"):
            continue
        u_key = base[5:]
        cpu_stat_path = os.path.join(cg_dir, "cpu.stat")
        if os.path.exists(cpu_stat_path):
            try:
                with open(cpu_stat_path, "r", encoding="utf-8") as cf:
                    for line in cf:
                        if line.startswith("usage_usec "):
                            val = int(line.split()[1])
                            if val > cgroups_cpu.get(u_key, 0):
                                cgroups_cpu[u_key] = val
                            break
            except Exception:
                pass
        mem_cur_path = os.path.join(cg_dir, "memory.current")
        if os.path.exists(mem_cur_path):
            try:
                with open(mem_cur_path, "r", encoding="utf-8") as mf:
                    val = int(mf.read().strip())
                    if val > cgroups_mem.get(u_key, 0):
                        cgroups_mem[u_key] = val
            except Exception:
                pass

    return {
        "ts": time.monotonic(),
        "server_cpu_pct": server_cpu_pct,
        "procs": procs,
        "cgroups_cpu": cgroups_cpu,
        "cgroups_mem": cgroups_mem,
    }


def _compute_snapshot(prev_raw: Dict[str, Any], curr_raw: Dict[str, Any]) -> Dict[str, Any]:
    dt = max(0.05, curr_raw["ts"] - prev_raw["ts"])
    clk_tck = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
    max_cpu_total = float((os.cpu_count() or 1) * 100)

    ticks_by_user: Dict[str, int] = {}
    pss_sum_by_user: Dict[str, int] = {}
    priv_sum_by_user: Dict[str, int] = {}
    shr_max_by_user: Dict[str, int] = {}
    pids_by_user: Dict[str, List[str]] = {}
    prev_procs = prev_raw["procs"]

    for pid, (u_name, ticks, rss_bytes, pss_b, priv_b, shr_b) in curr_raw["procs"].items():
        if pss_b is not None:
            pss_sum_by_user[u_name] = pss_sum_by_user.get(u_name, 0) + pss_b
        else:
            priv_sum_by_user[u_name] = priv_sum_by_user.get(u_name, 0) + priv_b
            if shr_b > shr_max_by_user.get(u_name, 0):
                shr_max_by_user[u_name] = shr_b
        pids_by_user.setdefault(u_name, []).append(str(pid))
        prev_entry = prev_procs.get(pid)
        if prev_entry is not None and ticks >= prev_entry[1]:
            delta_ticks = ticks - prev_entry[1]
        else:
            delta_ticks = ticks
        ticks_by_user[u_name] = ticks_by_user.get(u_name, 0) + delta_ticks

    all_users = set(ticks_by_user.keys()) | set(curr_raw["cgroups_cpu"].keys()) | set(curr_raw["cgroups_mem"].keys())
    users_out: Dict[str, Dict[str, Any]] = {}

    for u_name in all_users:
        proc_cpu = ((ticks_by_user.get(u_name, 0) / clk_tck) / dt) * 100.0
        cg_cpu = 0.0
        curr_us = curr_raw["cgroups_cpu"].get(u_name)
        prev_us = prev_raw["cgroups_cpu"].get(u_name)
        if curr_us is not None and prev_us is not None and curr_us >= prev_us:
            cg_cpu = (((curr_us - prev_us) / 1_000_000.0) / dt) * 100.0

        eff_mem_bytes = pss_sum_by_user.get(u_name, 0) + priv_sum_by_user.get(u_name, 0) + shr_max_by_user.get(u_name, 0)
        eff_cpu = round(min(max_cpu_total, max(proc_cpu, cg_cpu)), 1)
        users_out[u_name] = {
            "cpu_pct": eff_cpu,
            "rss_bytes": eff_mem_bytes,
            "cgroup_mem_bytes": curr_raw["cgroups_mem"].get(u_name, 0),
            "pids": pids_by_user.get(u_name, []),
        }

    return {
        "ts": curr_raw["ts"],
        "server_cpu_pct": curr_raw["server_cpu_pct"],
        "users": users_out,
    }


async def _sampler_loop():
    global _PREV_RAW_SAMPLE, _LATEST_SNAPSHOT, _SAMPLER_TASK
    try:
        while True:
            await asyncio.sleep(_POLL_INTERVAL_SEC)
            if (time.monotonic() - _LAST_ACCESS_TS) > _IDLE_SLEEP_AFTER_SEC:
                break
            curr_raw = _read_raw_linux_sample()
            if _PREV_RAW_SAMPLE is not None:
                _LATEST_SNAPSHOT = _compute_snapshot(_PREV_RAW_SAMPLE, curr_raw)
            _PREV_RAW_SAMPLE = curr_raw
    except asyncio.CancelledError:
        pass
    finally:
        _SAMPLER_TASK = None


async def get_realtime_snapshot() -> Dict[str, Any]:
    """Lay snapshot chung moi nhat; tu danh thuc neu hub dang ngu."""
    global _LAST_ACCESS_TS, _PREV_RAW_SAMPLE, _LATEST_SNAPSHOT, _SAMPLER_TASK
    _LAST_ACCESS_TS = time.monotonic()

    if _LATEST_SNAPSHOT["ts"] == 0.0 or (_LAST_ACCESS_TS - _LATEST_SNAPSHOT["ts"]) > 4.5:
        async with _get_lock():
            now_m = time.monotonic()
            if _LATEST_SNAPSHOT["ts"] == 0.0 or (now_m - _LATEST_SNAPSHOT["ts"]) > 4.5:
                s1 = _read_raw_linux_sample()
                await asyncio.sleep(0.2)
                s2 = _read_raw_linux_sample()
                _PREV_RAW_SAMPLE = s2
                _LATEST_SNAPSHOT = _compute_snapshot(s1, s2)

    if _SAMPLER_TASK is None or _SAMPLER_TASK.done():
        _SAMPLER_TASK = asyncio.create_task(_sampler_loop())

    return _LATEST_SNAPSHOT


async def get_users_realtime_usage(usernames: List[str]) -> Tuple[float, int, int, List[str]]:
    """Tra ve (cpu_pct, rss_bytes, cgroup_mem_bytes, active_pids) tu cung 1 snapshot."""
    snap = await get_realtime_snapshot()
    users_map = snap.get("users", {})
    total_cpu = 0.0
    total_rss = 0
    total_cg_mem = 0
    pids: List[str] = []
    for u in {x for x in usernames if x}:
        info = users_map.get(u)
        if info:
            total_cpu += float(info.get("cpu_pct", 0.0))
            total_rss += int(info.get("rss_bytes", 0))
            total_cg_mem += int(info.get("cgroup_mem_bytes", 0))
            pids.extend(info.get("pids", []))
    max_cpu_total = float((os.cpu_count() or 1) * 100)
    return round(min(max_cpu_total, total_cpu), 1), total_rss, total_cg_mem, pids


async def get_all_domains_realtime_usage(domain_users: List[str]) -> Dict[str, Dict[str, Any]]:
    """Tra ve map {isolated_user: {cpu_pct, rss_bytes, cgroup_mem_bytes}} tu cung 1 snapshot."""
    snap = await get_realtime_snapshot()
    users_map = snap.get("users", {})
    out: Dict[str, Dict[str, Any]] = {}
    for u in domain_users:
        info = users_map.get(u)
        if info:
            out[u] = info
        else:
            out[u] = {"cpu_pct": 0.0, "rss_bytes": 0, "cgroup_mem_bytes": 0, "pids": []}
    return out
