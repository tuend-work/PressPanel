#!/usr/bin/env python3
"""PressPanel Batch Update Runner executed by Update Manager tasks."""

import json
import os
import shutil
import subprocess
import sys

PRESSPANEL_BASE = "/opt/presspanel"

APP_PACKAGE_CANDIDATES = {
    "ols": ["openlitespeed"],
    "nginx": ["nginx", "openresty"],
    "apache": ["apache2", "httpd"],
    "caddy": ["caddy"],
    "mysql": ["mariadb-server", "mysql-server"],
    "redis": ["valkey", "redis-server"],
    "pgsql": ["postgresql"],
    "fail2ban": ["fail2ban"],
    "certbot": ["certbot"],
    "pure-ftpd": ["pure-ftpd"],
    "rclone": ["rclone"],
}


def run_cmd(cmd: list[str], env: dict | None = None, timeout: int = 600) -> int:
    print(f"$ {' '.join(cmd)}", flush=True)
    proc = subprocess.run(cmd, env=env, timeout=timeout)
    return proc.returncode


def wait_pkg_locks() -> None:
    if not shutil.which("fuser"):
        return
    subprocess.run(
        [
            "bash",
            "-c",
            "for i in $(seq 1 30); do "
            "fuser /var/lib/dpkg/lock-frontend /var/lib/dpkg/lock /var/lib/apt/lists/lock >/dev/null 2>&1 || break; "
            "sleep 2; done",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def update_os_packages(pkgs: list[str]) -> bool:
    if not pkgs:
        return True
    print(f"\n==> [OS / Kernel / Libraries] Đang cập nhật {len(pkgs)} gói: {', '.join(pkgs)}", flush=True)
    wait_pkg_locks()
    env = os.environ.copy()
    env["DEBIAN_FRONTEND"] = "noninteractive"
    if shutil.which("apt-get"):
        rc = run_cmd(
            [
                "apt-get",
                "install",
                "--only-upgrade",
                "-y",
                "-o",
                'Dpkg::Options::=--force-confdef',
                "-o",
                'Dpkg::Options::=--force-confold',
                *pkgs,
            ],
            env=env,
            timeout=900,
        )
        return rc == 0
    if shutil.which("dnf"):
        return run_cmd(["dnf", "upgrade", "-y", *pkgs], env=env, timeout=900) == 0
    print("[ERR] Không tìm thấy apt-get hoặc dnf.", flush=True)
    return False


def update_app(app_id: str) -> bool:
    print(f"\n==> [App] Đang cập nhật {app_id}...", flush=True)
    if app_id.startswith("php"):
        clean_num = app_id.replace("php", "")
        dot_ver = f"{clean_num[0]}.{clean_num[1:]}" if len(clean_num) >= 2 else clean_num
        php_sh = f"{PRESSPANEL_BASE}/scripts/apps/php.sh"
        if os.path.isfile(php_sh):
            return run_cmd(["bash", php_sh, "update", dot_ver], timeout=600) == 0
    script_sh = f"{PRESSPANEL_BASE}/scripts/apps/{app_id}.sh"
    if os.path.isfile(script_sh):
        return run_cmd(["bash", script_sh, "update"], timeout=600) == 0
    if shutil.which("apt-get"):
        env = os.environ.copy()
        env["DEBIAN_FRONTEND"] = "noninteractive"
        for pkg in APP_PACKAGE_CANDIDATES.get(app_id, [app_id]):
            rc = run_cmd(["apt-get", "install", "--only-upgrade", "-y", pkg], env=env, timeout=600)
            if rc == 0:
                return True
    return False


def update_wp_item(item: dict) -> bool:
    sub = item.get("sub_category", "")
    docroot = item.get("docroot", "")
    linux_user = item.get("linux_user", "")
    domain = item.get("domain", "")
    slug = item.get("slug", "")
    wp_bin = shutil.which("wp") or "/usr/local/bin/wp"

    if not os.path.isdir(docroot):
        print(f"[ERR] Không tìm thấy thư mục WordPress: {docroot}", flush=True)
        return False

    if sub == "wp_core":
        print(f"\n==> [WordPress Core] Đang cập nhật {domain}...", flush=True)
        rc1 = run_cmd(["sudo", "-u", linux_user, wp_bin, "core", "update", f"--path={docroot}"], timeout=300)
        rc2 = run_cmd(["sudo", "-u", linux_user, wp_bin, "core", "update-db", f"--path={docroot}"], timeout=120)
        return rc1 == 0 and rc2 == 0
    if sub == "wp_plugins":
        print(f"\n==> [WP Plugin] Đang cập nhật {slug} trên {domain}...", flush=True)
        return run_cmd(["sudo", "-u", linux_user, wp_bin, "plugin", "update", slug, f"--path={docroot}"], timeout=300) == 0
    if sub == "wp_themes":
        print(f"\n==> [WP Theme] Đang cập nhật {slug} trên {domain}...", flush=True)
        return run_cmd(["sudo", "-u", linux_user, wp_bin, "theme", "update", slug, f"--path={docroot}"], timeout=300) == 0
    return False


def update_panel() -> bool:
    print("\n==> [PressPanel] Đang cập nhật PressPanel Core...", flush=True)
    upd_sh = f"{PRESSPANEL_BASE}/scripts/update.sh"
    if os.path.isfile(upd_sh):
        return run_cmd(["bash", upd_sh], timeout=600) == 0
    print("[ERR] Không tìm thấy scripts/update.sh", flush=True)
    return False


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: run_batch_update.py <job.json>", file=sys.stderr)
        return 1

    job_file = sys.argv[1]
    try:
        with open(job_file, "r", encoding="utf-8") as f:
            job = json.load(f)
    finally:
        try:
            if os.path.isfile(job_file):
                os.remove(job_file)
        except Exception:
            pass

    items = job.get("items") or []
    os_pkgs = [x["target"] for x in items if x.get("category") == "os" and x.get("target")]
    apps = [x["target"] for x in items if x.get("category") == "app" and x.get("target")]
    wp_items = [x for x in items if x.get("category") == "wordpress"]
    has_panel = any(x.get("category") == "panel" for x in items)

    ok_all = True
    if os_pkgs:
        if not update_os_packages(os_pkgs):
            ok_all = False
    for app_id in apps:
        if not update_app(app_id):
            ok_all = False
    for witem in wp_items:
        if not update_wp_item(witem):
            ok_all = False
    if has_panel:
        if not update_panel():
            ok_all = False

    print("\n=== HOÀN TẤT CẬP NHẬT ===", flush=True)
    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(main())
