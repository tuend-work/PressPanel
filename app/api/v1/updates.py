import asyncio
import datetime
import glob
import json
import os
import platform
import re
import shutil
import subprocess
import time
import urllib.request
import uuid
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from pydantic import BaseModel

from app.api.deps import get_current_user
from app.api.v1.apps import APP_PACKAGE_CANDIDATES, SUPPORTED_APPS, check_app_status
from app.api.v1.domains import domain_to_linux_user
from app.api.v1.tasks import add_system_task
from app.db.session import get_db_connection

router = APIRouter(prefix="/updates", tags=["Update Manager"])

PRESSPANEL_BASE = "/opt/presspanel"
_CACHE: Dict[str, Any] = {
    "panel_latest": {"ts": 0.0, "val": ""},
    "wp_latest": {"ts": 0.0, "val": ""},
}

KERNEL_PKG_RE = re.compile(
    r"^(?:linux-image|linux-headers|linux-generic|linux-virtual|linux-modules|linux-firmware|"
    r"linux-tools|linux-cloud-tools|kernel|grub|initramfs|intel-microcode|amd64-microcode)",
    re.I,
)
LIB_PKG_RE = re.compile(
    r"^(?:lib[a-z0-9]|python3-|perl|libc|libssl|openssl|zlib|glibc|gcc-|g\+\+-|ca-certificates|tzdata|fonts-)",
    re.I,
)
SAFE_TARGET_RE = re.compile(r"^[a-zA-Z0-9._:+~-]+$")


def _semver_tuple(ver: str) -> tuple:
    nums = [int(x) for x in re.findall(r"\d+", str(ver or ""))]
    return tuple(nums[:4]) if nums else (0,)


def _classify_os_pkg(pkg_name: str) -> str:
    if KERNEL_PKG_RE.match(pkg_name):
        return "kernel"
    if LIB_PKG_RE.match(pkg_name):
        return "library"
    return "os"


def _fetch_url_text(url: str, timeout: float = 4.0) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "PressPanel-UpdateManager/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace").strip()


async def _scan_panel_update(refresh: bool = False) -> Dict[str, Any]:
    cur_ver = "0.15.0"
    for vf in (f"{PRESSPANEL_BASE}/VERSION", os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../VERSION"))):
        if os.path.isfile(vf):
            try:
                cur_ver = open(vf, "r", encoding="utf-8").read().strip() or cur_ver
                break
            except Exception:
                pass

    now = time.time()
    latest_ver = _CACHE["panel_latest"]["val"]
    if refresh or not latest_ver or (now - _CACHE["panel_latest"]["ts"]) > 300:
        try:
            fetched = await asyncio.to_thread(
                _fetch_url_text,
                "https://raw.githubusercontent.com/tuend-work/PressPanel/main/VERSION",
                4.0,
            )
            if fetched and len(fetched) < 32:
                latest_ver = fetched.splitlines()[0].strip()
                _CACHE["panel_latest"] = {"ts": now, "val": latest_ver}
        except Exception:
            latest_ver = latest_ver or cur_ver

    latest_ver = latest_ver or cur_ver
    has_up = _semver_tuple(latest_ver) > _semver_tuple(cur_ver)
    return {
        "id": "panel:presspanel",
        "category": "panel",
        "sub_category": "panel",
        "name": "PressPanel Control Panel",
        "target": "presspanel",
        "current_version": cur_ver,
        "latest_version": latest_ver,
        "has_update": has_up,
        "is_security": False,
        "description": "Core Control Panel, API & Web UI",
    }


def _get_os_info_sync() -> Dict[str, Any]:
    os_name = platform.system()
    kernel = platform.release()
    distro = f"{os_name} {platform.machine()}"
    if os.path.isfile("/etc/os-release"):
        try:
            for line in open("/etc/os-release", "r", encoding="utf-8", errors="ignore"):
                if line.startswith("PRETTY_NAME="):
                    distro = line.split("=", 1)[1].strip().strip('"')
                    break
        except Exception:
            pass
    reboot_req = os.path.exists("/var/run/reboot-required")
    return {
        "os_name": distro,
        "kernel": kernel,
        "arch": platform.machine(),
        "reboot_required": reboot_req,
    }


def _scan_os_packages_sync(refresh: bool = False) -> tuple[List[Dict[str, Any]], Dict[str, Any]]:
    os_info = _get_os_info_sync()
    items: List[Dict[str, Any]] = []
    if os.name == "nt":
        return items, os_info

    if shutil.which("apt-get"):
        if refresh:
            try:
                subprocess.run(
                    ["sudo", "-n", "env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "update", "-qq"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=45,
                )
            except Exception:
                pass
        try:
            proc = subprocess.run(
                ["apt", "list", "--upgradable"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=15,
            )
            # Example: openssl/noble-updates,noble-security 3.0.13-0ubuntu3.5 amd64 [upgradable from: 3.0.13-0ubuntu3.4]
            pat = re.compile(r"^([^\s/]+)/(\S+)\s+(\S+)\s+(\S+)\s+\[upgradable from:\s*([^\]]+)\]")
            for line in proc.stdout.splitlines():
                m = pat.match(line.strip())
                if not m:
                    continue
                pkg, repo, latest_v, arch, cur_v = m.groups()
                sub_cat = _classify_os_pkg(pkg)
                items.append({
                    "id": f"os:{pkg}",
                    "category": "os",
                    "sub_category": sub_cat,
                    "name": pkg,
                    "target": pkg,
                    "current_version": cur_v.strip(),
                    "latest_version": latest_v.strip(),
                    "has_update": True,
                    "is_security": ("security" in repo.lower()),
                    "description": f"{repo} ({arch})",
                })
        except Exception:
            pass
    elif shutil.which("dnf"):
        if refresh:
            try:
                subprocess.run(["sudo", "-n", "dnf", "makecache", "-q"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45)
            except Exception:
                pass
        try:
            proc = subprocess.run(["dnf", "check-update", "-q"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=20)
            for line in proc.stdout.splitlines():
                parts = line.split()
                if len(parts) >= 3 and "." in parts[0]:
                    pkg = parts[0].rsplit(".", 1)[0]
                    sub_cat = _classify_os_pkg(pkg)
                    items.append({
                        "id": f"os:{pkg}",
                        "category": "os",
                        "sub_category": sub_cat,
                        "name": pkg,
                        "target": pkg,
                        "current_version": "installed",
                        "latest_version": parts[1],
                        "has_update": True,
                        "is_security": False,
                        "description": parts[2],
                    })
        except Exception:
            pass

    order_map = {"kernel": 0, "library": 1, "os": 2}
    items.sort(key=lambda x: (0 if x.get("is_security") else 1, order_map.get(x["sub_category"], 9), x["name"]))
    return items, os_info


def _scan_installed_apps_sync() -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    has_apt_cache = bool(os.name != "nt" and shutil.which("apt-cache"))
    for app in SUPPORTED_APPS:
        st = check_app_status(app)
        if not st.get("installed"):
            continue
        app_id = app["id"]
        cur_v = st.get("exact_version") or app.get("default_version") or "installed"
        latest_v = cur_v
        has_up = False
        repo_desc = app.get("category", "app").upper()

        if has_apt_cache:
            cands = list(APP_PACKAGE_CANDIDATES.get(app_id, []))
            if app.get("category") == "php":
                clean_num = app_id.replace("php", "")
                dot_ver = f"{clean_num[0]}.{clean_num[1:]}" if len(clean_num) >= 2 else clean_num
                cands = [f"php{dot_ver}-fpm", f"php{dot_ver}-cli", f"lsphp{clean_num}"]
            for pkg in cands:
                try:
                    p = subprocess.run(
                        ["apt-cache", "policy", pkg],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5
                    )
                    if p.returncode == 0 and p.stdout:
                        inst = ""
                        cand = ""
                        for line in p.stdout.splitlines():
                            ls = line.strip()
                            if ls.startswith("Installed:"):
                                inst = ls.split("Installed:", 1)[1].strip()
                            elif ls.startswith("Candidate:"):
                                cand = ls.split("Candidate:", 1)[1].strip()
                        if inst and inst != "(none)":
                            cur_v = inst
                            latest_v = cand if cand and cand != "(none)" else inst
                            has_up = bool(cand and cand != "(none)" and inst != cand)
                            repo_desc = f"APT: {pkg}"
                            break
                except Exception:
                    pass

        items.append({
            "id": f"app:{app_id}",
            "category": "app",
            "sub_category": app.get("category", "tools"),
            "app_id": app_id,
            "name": app["name"],
            "target": app_id,
            "current_version": str(cur_v),
            "latest_version": str(latest_v),
            "has_update": has_up,
            "running": bool(st.get("running")),
            "is_security": False,
            "description": repo_desc,
        })
    return items


async def _get_accessible_wp_sites(current_user: dict) -> List[Dict[str, Any]]:
    db = await get_db_connection()
    try:
        sql = """
            SELECT w.id as instance_id, w.wp_version, d.id as domain_id, d.domain_name,
                   d.document_root, d.user_id, u.username as owner_username
            FROM wp_instances w
            JOIN domains d ON w.domain_id = d.id
            JOIN users u ON d.user_id = u.id
        """
        role = current_user.get("role", "user")
        if role == "admin":
            cur = await db.execute(sql + " ORDER BY d.domain_name ASC")
        elif role == "reseller":
            cur = await db.execute(sql + " WHERE u.id = ? OR u.parent_id = ? ORDER BY d.domain_name ASC", (current_user["id"], current_user["id"]))
        elif current_user.get("web_domain_id"):
            cur = await db.execute(sql + " WHERE d.id = ? ORDER BY d.domain_name ASC", (current_user["web_domain_id"],))
        else:
            cur = await db.execute(sql + " WHERE d.user_id = ? ORDER BY d.domain_name ASC", (current_user["id"],))
        return [dict(r) for r in await cur.fetchall()]
    finally:
        await db.close()


def _resolve_wp_docroot(site: Dict[str, Any]) -> str:
    if site.get("document_root") and os.path.isdir(site["document_root"]):
        return site["document_root"]
    iso_u = domain_to_linux_user(site["domain_name"])
    cand = f"/home/{iso_u}/domains/{site['domain_name']}/public_html"
    if os.path.isdir(cand):
        return cand
    owner_u = site.get("owner_username") or iso_u
    return f"/home/{owner_u}/domains/{site['domain_name']}/public_html"


async def _get_latest_wp_core_version(refresh: bool = False) -> str:
    now = time.time()
    cached = _CACHE["wp_latest"]["val"]
    if not refresh and cached and (now - _CACHE["wp_latest"]["ts"]) < 900:
        return cached
    try:
        raw = await asyncio.to_thread(
            _fetch_url_text,
            "https://api.wordpress.org/core/version-check/1.7/",
            4.0,
        )
        data = json.loads(raw)
        offers = data.get("offers") or []
        if offers and offers[0].get("version"):
            ver = str(offers[0]["version"]).strip()
            _CACHE["wp_latest"] = {"ts": now, "val": ver}
            return ver
    except Exception:
        pass
    return cached or ""


def _scan_single_wp_site_sync(site: Dict[str, Any], latest_wp_core: str) -> Dict[str, Any]:
    domain = site["domain_name"]
    inst_id = site["instance_id"]
    iso_u = domain_to_linux_user(domain)
    docroot = _resolve_wp_docroot(site)

    # 1. WP Core
    cur_core = str(site.get("wp_version") or "").strip()
    ver_php = os.path.join(docroot, "wp-includes", "version.php")
    if os.path.isfile(ver_php):
        try:
            txt = open(ver_php, "r", encoding="utf-8", errors="ignore").read(4096)
            m = re.search(r"\$wp_version\s*=\s*'([^']+)'", txt)
            if m:
                cur_core = m.group(1).strip()
        except Exception:
            pass
    cur_core = cur_core or "6.x"
    lat_core = latest_wp_core or cur_core
    core_has_up = bool(latest_wp_core and _semver_tuple(lat_core) > _semver_tuple(cur_core))

    core_item = {
        "id": f"wp_core:{inst_id}",
        "category": "wordpress",
        "sub_category": "wp_core",
        "instance_id": inst_id,
        "domain": domain,
        "name": f"WordPress Core ({domain})",
        "slug": "wordpress",
        "target": str(inst_id),
        "current_version": cur_core,
        "latest_version": lat_core,
        "has_update": core_has_up,
        "is_security": False,
        "description": docroot,
    }

    plugins: List[Dict[str, Any]] = []
    themes: List[Dict[str, Any]] = []
    wp_bin = shutil.which("wp") or ("/usr/local/bin/wp" if os.path.isfile("/usr/local/bin/wp") else "")

    # 2. Plugins (wp-cli -> fallback filesystem)
    used_cli_plugins = False
    if os.name != "nt" and wp_bin and os.path.isdir(docroot):
        try:
            r = subprocess.run(
                ["sudo", "-n", "-u", iso_u, wp_bin, "plugin", "list", "--format=json", f"--path={docroot}", "--skip-plugins", "--skip-themes"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10,
            )
            if r.returncode == 0 and r.stdout.strip().startswith("["):
                arr = json.loads(r.stdout)
                for p in arr:
                    slug = str(p.get("name") or "").strip()
                    if not slug:
                        continue
                    cur_v = str(p.get("version") or "1.0").strip()
                    up_flag = str(p.get("update") or "none").lower() == "available"
                    lat_v = str(p.get("update_version") or cur_v).strip() if up_flag else cur_v
                    plugins.append({
                        "id": f"wp_plugin:{inst_id}:{slug}",
                        "category": "wordpress",
                        "sub_category": "wp_plugins",
                        "instance_id": inst_id,
                        "domain": domain,
                        "name": str(p.get("title") or slug),
                        "slug": slug,
                        "target": slug,
                        "current_version": cur_v,
                        "latest_version": lat_v,
                        "has_update": up_flag,
                        "status": str(p.get("status") or ""),
                        "is_security": False,
                        "description": domain,
                    })
                used_cli_plugins = True
        except Exception:
            pass

    if not used_cli_plugins:
        p_dir = os.path.join(docroot, "wp-content", "plugins")
        if os.path.isdir(p_dir):
            try:
                for entry in os.scandir(p_dir):
                    if not entry.is_dir():
                        continue
                    slug = entry.name
                    p_name, p_ver = slug, "1.0"
                    for pf in glob.glob(os.path.join(entry.path, "*.php")):
                        try:
                            h = open(pf, "r", encoding="utf-8", errors="ignore").read(4096)
                            if "Plugin Name:" in h:
                                nm = re.search(r"Plugin Name:\s*([^\r\n]+)", h)
                                vm = re.search(r"Version:\s*([^\r\n]+)", h)
                                if nm:
                                    p_name = nm.group(1).strip()
                                if vm:
                                    p_ver = vm.group(1).strip()
                                break
                        except Exception:
                            pass
                    plugins.append({
                        "id": f"wp_plugin:{inst_id}:{slug}",
                        "category": "wordpress",
                        "sub_category": "wp_plugins",
                        "instance_id": inst_id,
                        "domain": domain,
                        "name": p_name,
                        "slug": slug,
                        "target": slug,
                        "current_version": p_ver,
                        "latest_version": p_ver,
                        "has_update": False,
                        "status": "installed",
                        "is_security": False,
                        "description": domain,
                    })
            except Exception:
                pass

    # 3. Themes (wp-cli -> fallback filesystem)
    used_cli_themes = False
    if os.name != "nt" and wp_bin and os.path.isdir(docroot):
        try:
            r = subprocess.run(
                ["sudo", "-n", "-u", iso_u, wp_bin, "theme", "list", "--format=json", f"--path={docroot}", "--skip-plugins", "--skip-themes"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10,
            )
            if r.returncode == 0 and r.stdout.strip().startswith("["):
                arr = json.loads(r.stdout)
                for t in arr:
                    slug = str(t.get("name") or "").strip()
                    if not slug:
                        continue
                    cur_v = str(t.get("version") or "1.0").strip()
                    up_flag = str(t.get("update") or "none").lower() == "available"
                    lat_v = str(t.get("update_version") or cur_v).strip() if up_flag else cur_v
                    themes.append({
                        "id": f"wp_theme:{inst_id}:{slug}",
                        "category": "wordpress",
                        "sub_category": "wp_themes",
                        "instance_id": inst_id,
                        "domain": domain,
                        "name": str(t.get("title") or slug),
                        "slug": slug,
                        "target": slug,
                        "current_version": cur_v,
                        "latest_version": lat_v,
                        "has_update": up_flag,
                        "status": str(t.get("status") or ""),
                        "is_security": False,
                        "description": domain,
                    })
                used_cli_themes = True
        except Exception:
            pass

    if not used_cli_themes:
        t_dir = os.path.join(docroot, "wp-content", "themes")
        if os.path.isdir(t_dir):
            try:
                for entry in os.scandir(t_dir):
                    if not entry.is_dir():
                        continue
                    slug = entry.name
                    t_name, t_ver = slug, "1.0"
                    style_css = os.path.join(entry.path, "style.css")
                    if os.path.isfile(style_css):
                        try:
                            h = open(style_css, "r", encoding="utf-8", errors="ignore").read(4096)
                            nm = re.search(r"Theme Name:\s*([^\r\n]+)", h)
                            vm = re.search(r"Version:\s*([^\r\n]+)", h)
                            if nm:
                                t_name = nm.group(1).strip()
                            if vm:
                                t_ver = vm.group(1).strip()
                        except Exception:
                            pass
                    themes.append({
                        "id": f"wp_theme:{inst_id}:{slug}",
                        "category": "wordpress",
                        "sub_category": "wp_themes",
                        "instance_id": inst_id,
                        "domain": domain,
                        "name": t_name,
                        "slug": slug,
                        "target": slug,
                        "current_version": t_ver,
                        "latest_version": t_ver,
                        "has_update": False,
                        "status": "installed",
                        "is_security": False,
                        "description": domain,
                    })
            except Exception:
                pass

    return {"core": core_item, "plugins": plugins, "themes": themes}


async def _scan_wordpress_updates(current_user: dict, refresh: bool = False) -> Dict[str, List[Dict[str, Any]]]:
    sites = await _get_accessible_wp_sites(current_user)
    if not sites:
        return {"cores": [], "plugins": [], "themes": []}

    latest_wp_core = await _get_latest_wp_core_version(refresh=refresh)
    sem = asyncio.Semaphore(4)

    async def _scan_one(s: Dict[str, Any]) -> Dict[str, Any]:
        async with sem:
            return await asyncio.to_thread(_scan_single_wp_site_sync, s, latest_wp_core)

    scanned = await asyncio.gather(*[_scan_one(s) for s in sites])
    cores: List[Dict[str, Any]] = []
    plugins: List[Dict[str, Any]] = []
    themes: List[Dict[str, Any]] = []
    for res in scanned:
        cores.append(res["core"])
        plugins.extend(res["plugins"])
        themes.extend(res["themes"])

    return {"cores": cores, "plugins": plugins, "themes": themes}


@router.get("/overview")
async def get_updates_overview(
    refresh: bool = Query(False),
    current_user: dict = Depends(get_current_user),
):
    """Tổng hợp danh sách cập nhật toàn máy chủ (RBAC: Admin xem tất cả, User chỉ xem WordPress của mình)."""
    is_admin = current_user.get("role") == "admin"

    wp_data = await _scan_wordpress_updates(current_user, refresh=refresh)
    panel_item = None
    os_items: List[Dict[str, Any]] = []
    os_info: Dict[str, Any] = {}
    app_items: List[Dict[str, Any]] = []

    if is_admin:
        panel_item, (os_items, os_info), app_items = await asyncio.gather(
            _scan_panel_update(refresh=refresh),
            asyncio.to_thread(_scan_os_packages_sync, refresh),
            asyncio.to_thread(_scan_installed_apps_sync),
        )

    wp_all = wp_data["cores"] + wp_data["plugins"] + wp_data["themes"]
    kernel_updates = sum(1 for x in os_items if x["sub_category"] == "kernel" and x["has_update"])
    library_updates = sum(1 for x in os_items if x["sub_category"] == "library" and x["has_update"])
    os_other_updates = sum(1 for x in os_items if x["sub_category"] == "os" and x["has_update"])
    apps_updates = sum(1 for x in app_items if x["has_update"])
    panel_updates = 1 if (panel_item and panel_item.get("has_update")) else 0
    wp_core_updates = sum(1 for x in wp_data["cores"] if x["has_update"])
    wp_plugin_updates = sum(1 for x in wp_data["plugins"] if x["has_update"])
    wp_theme_updates = sum(1 for x in wp_data["themes"] if x["has_update"])
    wp_updates = wp_core_updates + wp_plugin_updates + wp_theme_updates

    total_updates = panel_updates + len(os_items) + apps_updates + wp_updates

    return {
        "status": "ok",
        "is_admin": is_admin,
        "scanned_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "os_info": os_info,
        "panel": panel_item,
        "os_packages": os_items,
        "apps": app_items,
        "wordpress": wp_data,
        "summary": {
            "total_updates": total_updates,
            "panel_updates": panel_updates,
            "os_total_updates": len(os_items),
            "kernel_updates": kernel_updates,
            "library_updates": library_updates,
            "os_other_updates": os_other_updates,
            "apps_updates": apps_updates,
            "wp_updates": wp_updates,
            "wp_core_updates": wp_core_updates,
            "wp_plugin_updates": wp_plugin_updates,
            "wp_theme_updates": wp_theme_updates,
            "wp_total_items": len(wp_all),
        },
    }


class UpdateItemSpec(BaseModel):
    id: str
    category: str
    sub_category: Optional[str] = ""
    target: str
    instance_id: Optional[int] = None
    slug: Optional[str] = ""


class BatchUpdateRequest(BaseModel):
    items: List[UpdateItemSpec]


@router.post("/run")
async def run_batch_updates(
    req: BatchUpdateRequest,
    background_tasks: BackgroundTasks,
    current_user: dict = Depends(get_current_user),
):
    """Thực thi cập nhật hàng loạt các thành phần đã chọn (kiểm tra chặt RBAC)."""
    if not req.items:
        raise HTTPException(status_code=400, detail="Vui lòng chọn ít nhất 1 thành phần để cập nhật.")

    is_admin = current_user.get("role") == "admin"
    accessible_sites = {s["instance_id"]: s for s in await _get_accessible_wp_sites(current_user)}

    normalized_items: List[Dict[str, Any]] = []
    for item in req.items:
        cat = (item.category or "").strip().lower()
        sub = (item.sub_category or "").strip().lower()
        target = (item.target or "").strip()

        if cat not in ("panel", "os", "app", "wordpress"):
            raise HTTPException(status_code=400, detail=f"Danh mục không hợp lệ: {cat}")
        if not is_admin and cat != "wordpress":
            raise HTTPException(status_code=403, detail="Bạn chỉ có quyền cập nhật WordPress thuộc tài khoản của mình.")

        if cat == "wordpress":
            if not item.instance_id or item.instance_id not in accessible_sites:
                raise HTTPException(status_code=403, detail="Không có quyền cập nhật WordPress instance này.")
            site = accessible_sites[item.instance_id]
            slug = (item.slug or target or "").strip()
            if sub in ("wp_plugins", "wp_themes") and not SAFE_TARGET_RE.match(slug):
                raise HTTPException(status_code=400, detail=f"Slug không hợp lệ: {slug}")
            normalized_items.append({
                "id": item.id,
                "category": "wordpress",
                "sub_category": sub,
                "instance_id": item.instance_id,
                "domain": site["domain_name"],
                "linux_user": domain_to_linux_user(site["domain_name"]),
                "docroot": _resolve_wp_docroot(site),
                "slug": slug,
            })
        else:
            if not SAFE_TARGET_RE.match(target):
                raise HTTPException(status_code=400, detail=f"Tên gói/ứng dụng không hợp lệ: {target}")
            normalized_items.append({
                "id": item.id,
                "category": cat,
                "sub_category": sub,
                "target": target,
            })

    job_id = uuid.uuid4().hex[:12]
    job_file = f"/tmp/pp_update_job_{job_id}.json" if os.name != "nt" else os.path.abspath(f"tmp/pp_update_job_{job_id}.json")
    os.makedirs(os.path.dirname(job_file), exist_ok=True)
    with open(job_file, "w", encoding="utf-8") as jf:
        json.dump({"items": normalized_items, "user_id": current_user["id"]}, jf, ensure_ascii=False)

    runner = f"{PRESSPANEL_BASE}/scripts/run_batch_update.py"
    py_bin = f"{PRESSPANEL_BASE}/venv/bin/python" if os.path.exists(f"{PRESSPANEL_BASE}/venv/bin/python") else "python3"
    cmd = f"sudo {py_bin} {runner} {job_file}" if os.name != "nt" else f'python -c "print(\'Simulated batch update for {len(normalized_items)} items\')"'

    task_id = await add_system_task(
        user_id=current_user["id"],
        action_name=f"Update Manager ({len(normalized_items)} items)",
        cmd=cmd,
        background_tasks=background_tasks,
    )

    return {
        "status": "ok",
        "task_id": task_id,
        "queued_count": len(normalized_items),
        "message": f"Đã đưa {len(normalized_items)} thành phần vào hàng đợi cập nhật.",
    }


@router.get("/task/{task_id}")
async def get_update_task_status(task_id: int, current_user: dict = Depends(get_current_user)):
    """Theo dõi tiến trình và log trực tiếp của tác vụ Update Manager."""
    db = await get_db_connection()
    try:
        cur = await db.execute("SELECT id, user_id, action, status, log_file, created_at, completed_at FROM tasks WHERE id = ?", (task_id,))
        row = await cur.fetchone()
    finally:
        await db.close()

    if not row:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ cập nhật.")
    if current_user.get("role") != "admin" and row["user_id"] != current_user["id"]:
        raise HTTPException(status_code=403, detail="Không có quyền xem tiến trình tác vụ này.")

    log_output = ""
    lf = row["log_file"]
    if lf and os.path.isfile(lf):
        try:
            lines = open(lf, "r", encoding="utf-8", errors="replace").read().splitlines()
            log_output = "\n".join(lines[-200:])
        except Exception:
            pass

    return {
        "status": "ok",
        "task_id": row["id"],
        "action": row["action"],
        "task_status": row["status"],
        "log_output": log_output,
        "created_at": row["created_at"],
        "completed_at": row["completed_at"],
    }
