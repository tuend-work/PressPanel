#!/usr/bin/env python3
"""PressPanel Scheduled App Version Checker & 02:00 AM Auto-Updater."""

import datetime
import json
import os
import shutil
import subprocess
import sys

WPC_BASE = "/opt/presspanel"
POLICY_FILE = f"{WPC_BASE}/config/app_update_policies.json"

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


def load_policies() -> dict:
    if not os.path.isfile(POLICY_FILE):
        return {}
    try:
        with open(POLICY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_policies(data: dict) -> None:
    os.makedirs(os.path.dirname(POLICY_FILE), exist_ok=True)
    with open(POLICY_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def check_php(app_id: str) -> dict:
    clean_num = app_id.replace("php", "")
    dot_ver = f"{clean_num[0]}.{clean_num[1:]}" if len(clean_num) >= 2 else clean_num
    script_path = f"{WPC_BASE}/scripts/apps/php.sh"
    if os.path.exists(script_path):
        proc = subprocess.run(
            ["bash", script_path, "check-update", dot_ver],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30
        )
        for line in proc.stdout.splitlines():
            if line.startswith("CHECK_RESULT_JSON:"):
                return json.loads(line.replace("CHECK_RESULT_JSON:", "").strip())
    return {"has_update": False, "current_version": dot_ver, "latest_version": dot_ver}


def check_apt_pkg(app_id: str) -> tuple[dict, str]:
    if not shutil.which("apt-cache"):
        return {"has_update": False, "current_version": "", "latest_version": ""}, ""
    for pkg in APP_PACKAGE_CANDIDATES.get(app_id, []):
        proc = subprocess.run(
            ["apt-cache", "policy", pkg],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10
        )
        if proc.returncode == 0 and proc.stdout:
            inst = ""
            cand = ""
            for line in proc.stdout.splitlines():
                ls = line.strip()
                if ls.startswith("Installed:"):
                    inst = ls.split("Installed:", 1)[1].strip()
                elif ls.startswith("Candidate:"):
                    cand = ls.split("Candidate:", 1)[1].strip()
            if inst and inst != "(none)":
                has_up = bool(cand and cand != "(none)" and inst != cand)
                return {
                    "has_update": has_up,
                    "current_version": inst,
                    "latest_version": cand if cand and cand != "(none)" else inst,
                }, pkg
    return {"has_update": False, "current_version": "", "latest_version": ""}, ""


def run_upgrade(app_id: str, pkg: str) -> None:
    script_path = f"{WPC_BASE}/scripts/apps/{app_id}.sh"
    if app_id.startswith("php"):
        clean_num = app_id.replace("php", "")
        dot_ver = f"{clean_num[0]}.{clean_num[1:]}" if len(clean_num) >= 2 else clean_num
        php_script = f"{WPC_BASE}/scripts/apps/php.sh"
        if os.path.exists(php_script):
            subprocess.run(["bash", php_script, "update", dot_ver], timeout=600)
            return
    if os.path.exists(script_path):
        subprocess.run(["bash", script_path, "update"], timeout=600)
    elif pkg and shutil.which("apt-get"):
        env = os.environ.copy()
        env["DEBIAN_FRONTEND"] = "noninteractive"
        subprocess.run(["apt-get", "install", "--only-upgrade", "-y", pkg], env=env, timeout=600)


def main() -> int:
    policies = load_policies()
    active_ids = [
        k for k, v in policies.items()
        if isinstance(v, dict) and (v.get("auto_check") or v.get("auto_update_2am"))
    ]
    if not active_ids:
        return 0

    if shutil.which("apt-get"):
        env = os.environ.copy()
        env["DEBIAN_FRONTEND"] = "noninteractive"
        subprocess.run(["apt-get", "update", "-qq"], env=env, timeout=180)

    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for app_id in active_ids:
        entry = policies[app_id]
        pkg = ""
        try:
            if app_id.startswith("php"):
                res = check_php(app_id)
            else:
                res, pkg = check_apt_pkg(app_id)

            entry["last_checked_at"] = now_str
            entry["current_version"] = str(res.get("current_version") or entry.get("current_version") or "")
            entry["latest_version"] = str(res.get("latest_version") or entry.get("latest_version") or "")
            entry["has_update"] = bool(res.get("has_update", False))

            if entry.get("auto_update_2am") and entry["has_update"]:
                print(f"[{now_str}] Auto-updating {app_id}: {entry['current_version']} -> {entry['latest_version']}")
                run_upgrade(app_id, pkg)
                entry["has_update"] = False
                entry["current_version"] = entry["latest_version"]
        except Exception as exc:
            print(f"[{now_str}] Error checking/updating {app_id}: {exc}", file=sys.stderr)

    save_policies(policies)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
