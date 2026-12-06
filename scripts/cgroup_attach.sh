#!/usr/bin/env bash
# ==============================================================================
# PressPanel: cgroup_attach.sh - Cgroups v2 Realtime Process Enforcer
# Khóa trần tài nguyên nghiêm ngặt cấp Hosting User (Single Tenant Ceiling):
# - Gom toàn bộ tiến trình của tất cả website con (isolated_user) vào Cgroup
#   duy nhất của Hosting User cha (/sys/fs/cgroup/presspanel/reseller_*/user_<hosting_user>)
# - Đảm bảo tổng mọi website của user chỉ được dùng tối đa CPU, RAM của gói hosting.
# - Tự động dọn dẹp và xóa các cgroup rác độc lập của website con để tránh x2/x3 hạn mức.
# ==============================================================================

set -u

PANEL_DIR="/opt/presspanel"
[ ! -d "$PANEL_DIR" ] && [ -d "/opt/presspanel" ] && PANEL_DIR="/opt/presspanel"
WPC_DB="$PANEL_DIR/data/panel.db"
PYTHON_BIN="$PANEL_DIR/venv/bin/python"
[ -x "$PYTHON_BIN" ] || PYTHON_BIN="/usr/bin/python3"

# Hàm lấy mapping từ SQLite DB:
# Định dạng xuất ra:
# HOSTING_USER:RESELLER_ID:CPU_PCT:MEM_MB:CHILD_USERS_COMMA_SEPARATED
fetch_user_mappings() {
    if [ ! -f "$WPC_DB" ]; then
        return
    fi

    "$PYTHON_BIN" - "$WPC_DB" << 'EOF' 2>/dev/null || true
import sqlite3, os, re, sys

db_path = sys.argv[1] if len(sys.argv) > 1 else "/opt/presspanel/data/panel.db"
if not os.path.exists(db_path):
    if os.path.exists("/opt/presspanel/data/panel.db"):
        db_path = "/opt/presspanel/data/panel.db"
    else:
        exit(0)

try:
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute("PRAGMA table_info(users)")
    u_cols = {row[1] for row in cur.fetchall()}
    io_sel = "COALESCE(io_mbps, 50)" if "io_mbps" in u_cols else "50"
    iops_sel = "COALESCE(iops_limit, 2000)" if "iops_limit" in u_cols else "2000"
    inode_sel = "COALESCE(inode_limit, 0)" if "inode_limit" in u_cols else "0"
    disk_sel = "COALESCE(disk_quota_mb, 0)" if "disk_quota_mb" in u_cols else "0"

    r_sel = "COALESCE(u.reseller_id, u.parent_id, 1)" if "reseller_id" in u_cols else "COALESCE(u.parent_id, 1)"
    role_sel = "COALESCE(u.role, 'user')" if "role" in u_cols else "'user'"
    cur.execute(f"""
        SELECT u.id, u.username, {r_sel}, u.cpu_pct, u.mem_mb,
               {io_sel}, {iops_sel}, {inode_sel}, {disk_sel}, {role_sel}
        FROM users u
        WHERE u.status != 'deleted'
    """)
    users = {}
    for r in cur.fetchall():
        uid, uname, parent, cpu, mem = r[0], r[1], r[2] or 1, r[3] or 100, r[4] or 1024
        io_mbps = int(r[5] or 50)
        iops = int(r[6] or 2000)
        inodes = int(r[7] or 0)
        disk_mb = int(r[8] or 0)
        if inodes <= 0:
            inodes = max(100000, disk_mb * 100) if disk_mb > 0 else 250000
        role_val = str(r[9] or 'user')
        users[uid] = {
            "username": uname,
            "role": role_val,
            "reseller_id": str(parent),
            "cpu": int(cpu),
            "mem": int(mem),
            "io_mbps": io_mbps,
            "iops": iops,
            "inodes": inodes,
            "sites": {}
        }

    # Lấy tất cả các website thuộc user và hạn mức riêng của website (nếu có package_id con)
    cur.execute("PRAGMA table_info(domains)")
    d_cols = {row[1] for row in cur.fetchall()}
    d_cpu_sel = "COALESCE(d.cpu_pct, p_dom.cpu_pct, 0)" if "cpu_pct" in d_cols else "COALESCE(p_dom.cpu_pct, 0)"
    d_mem_sel = "COALESCE(d.mem_mb, p_dom.mem_mb, 0)" if "mem_mb" in d_cols else "COALESCE(p_dom.mem_mb, 0)"
    d_linux_sel = "COALESCE(d.linux_user, '')" if "linux_user" in d_cols else "''"
    cur.execute(f"""
        SELECT d.user_id, d.domain_name,
               {d_cpu_sel} as dom_cpu,
               {d_mem_sel} as dom_mem,
               {d_linux_sel} as dom_linux_user
        FROM domains d
        LEFT JOIN packages p_dom ON d.package_id = p_dom.id
    """)
    for uid, dname, d_cpu, d_mem, d_luser in cur.fetchall():
        if uid in users:
            clean_d = re.sub(r"[^a-z0-9]", "", (d_luser or dname or "").lower())[:30]
            if clean_d and clean_d != users[uid]["username"]:
                eff_cpu = int(d_cpu) if d_cpu and d_cpu > 0 else users[uid]["cpu"]
                eff_mem = int(d_mem) if d_mem and d_mem > 0 else users[uid]["mem"]
                users[uid]["sites"][clean_d] = (eff_cpu, eff_mem)
    for uid, u_info in list(users.items()):
        if u_info.get("role") == "application":
            try:
                p_uid = int(u_info["reseller_id"])
            except Exception:
                p_uid = 0
            if p_uid in users and p_uid != uid:
                app_uname = u_info["username"]
                users[p_uid]["sites"][app_uname] = (u_info["cpu"], u_info["mem"])

    conn.close()

    import pwd
    SYSTEM_NAMES = {
        "root", "admin", "nobody", "nogroup", "www-data", "presspanel",
        "mysql", "mariadb", "redis", "mongod", "postgres", "lsadm",
        "daemon", "bin", "sys", "sync", "sshd", "messagebus",
    }
    def _is_safe_tenant_user(name: str) -> bool:
        n = (name or "").strip().lower()
        if not n or n in SYSTEM_NAMES or n.startswith("admin_") or n.startswith("systemd-"):
            return False
        try:
            pw = pwd.getpwnam(n)
            if pw.pw_uid < 1000:
                return False
        except KeyError:
            pass
        return True

    for u_info in users.values():
        u = u_info["username"]
        if not _is_safe_tenant_user(u):
            continue
        r_id = u_info["reseller_id"]
        cpu = u_info["cpu"]
        mem = u_info["mem"]
        io_mbps = u_info["io_mbps"]
        iops = u_info["iops"]
        inodes = u_info["inodes"]
        site_tokens = []
        for s_name, (s_c, s_m) in sorted(u_info["sites"].items()):
            if _is_safe_tenant_user(s_name):
                site_tokens.append(f"{s_name}@{s_c}@{s_m}")
        sites_str = ",".join(site_tokens)
        print(f"{u}:{r_id}:{cpu}:{mem}:{sites_str}:{io_mbps}:{iops}:{inodes}")
except Exception:
    pass
EOF
}

# Đảm bảo cấu trúc Cgroup gốc
init_cgroup_root() {
    mkdir -p /sys/fs/cgroup/presspanel /sys/fs/cgroup/wpc 2>/dev/null || true
    for c in cpuset cpu memory io pids; do
        echo "+$c" > /sys/fs/cgroup/cgroup.subtree_control 2>/dev/null || true
        echo "+$c" > /sys/fs/cgroup/presspanel/cgroup.subtree_control 2>/dev/null || true
        echo "+$c" > /sys/fs/cgroup/wpc/cgroup.subtree_control 2>/dev/null || true
    done
}

# Tính danh sách CPU core được cấp theo % CPU (vd: 100% trên máy 2 core -> 1 core cố định)
calc_cpuset_cpus() {
    local pct="${1:-100}"
    local seed="${2:-default}"
    local total_cpus
    total_cpus=$(nproc --all 2>/dev/null || echo 1)
    [ "$total_cpus" -lt 1 ] && total_cpus=1
    local need=$(( (pct + 99) / 100 ))
    [ "$need" -lt 1 ] && need=1
    if [ "$need" -ge "$total_cpus" ]; then
        if [ "$total_cpus" -eq 1 ]; then
            echo "0"
        else
            echo "0-$((total_cpus - 1))"
        fi
        return
    fi
    local hash_num
    hash_num=$(printf '%s' "$seed" | cksum | awk '{print $1}')
    local start=$(( hash_num % total_cpus ))
    local list=""
    local i=0
    while [ "$i" -lt "$need" ]; do
        local cid=$(( (start + i) % total_cpus ))
        if [ -z "$list" ]; then
            list="$cid"
        else
            list="${list},${cid}"
        fi
        i=$((i + 1))
    done
    echo "$list"
}

# Nhận diện cặp MAJ:MIN của ổ đĩa gốc để áp dụng io.max
detect_root_majmin() {
    local src pk
    src=$(findmnt -n -o SOURCE /home 2>/dev/null || findmnt -n -o SOURCE / 2>/dev/null || echo "")
    [ -z "$src" ] && return
    pk=$(lsblk -ndo PKNAME "$src" 2>/dev/null || true)
    if [ -n "$pk" ]; then
        lsblk -ndo MAJ:MIN "/dev/$pk" 2>/dev/null | tr -d ' ' || true
    else
        lsblk -ndo MAJ:MIN "$src" 2>/dev/null | tr -d ' ' || true
    fi
}
ROOT_MAJMIN=$(detect_root_majmin)
QUOTA_MOUNT=$(findmnt -n -o TARGET /home 2>/dev/null || echo "/")

# Ghi giá trị vào file cgroup chỉ khi nội dung khác hiện tại để tránh kernel/systemd event thừa
write_if_changed() {
    local val="$1"
    local file="$2"
    [ -f "$file" ] || return 0
    local cur=""
    cur=$(cat "$file" 2>/dev/null || true)
    if [ "$cur" != "$val" ]; then
        printf '%s\n' "$val" > "$file" 2>/dev/null || true
    fi
}

# Đồng bộ Cgroup cho một Hosting User cụ thể (Hỗ trợ Sub-cgroups phân cấp 2 tầng)
enforce_hosting_user() {
    local h_user="$1"
    local reseller_id="$2"
    local cpu_pct="$3"
    local mem_mb="$4"
    local child_sites="$5"
    local io_mbps="${6:-50}"
    local iops_lim="${7:-2000}"
    local inode_lim="${8:-250000}"

    # Không can thiệp user hệ thống / root / admin để tránh ảnh hưởng PID 1 / user@0.service
    case "$h_user" in
        root|admin|admin_*|nobody|www-data|presspanel|mysql|mariadb|redis|lsadm|systemd-*)
            return 0
            ;;
    esac
    local h_uid=""
    h_uid=$(id -u "$h_user" 2>/dev/null || true)
    if [ -n "$h_uid" ] && [ "$h_uid" -lt 1000 ] 2>/dev/null; then
        return 0
    fi

    local cg_dir="/sys/fs/cgroup/presspanel/reseller_${reseller_id}/user_${h_user}"
    local cg_flat="/sys/fs/cgroup/presspanel/user_${h_user}"
    local cg_wpc_dir="/sys/fs/cgroup/wpc/reseller_${reseller_id}/user_${h_user}"
    local cg_wpc_flat="/sys/fs/cgroup/wpc/user_${h_user}"

    # 1. Tạo thư mục Cgroup trần cha của Hosting User & kích hoạt controllers cho cấp reseller
    if [ ! -d "$cg_dir" ] || [ ! -d "$cg_flat" ]; then
        mkdir -p "$cg_dir" "$cg_flat" "$cg_wpc_dir" "$cg_wpc_flat" 2>/dev/null || true
        for c in cpuset cpu memory io pids; do
            echo "+$c" > "/sys/fs/cgroup/presspanel/reseller_${reseller_id}/cgroup.subtree_control" 2>/dev/null || true
            echo "+$c" > "/sys/fs/cgroup/wpc/reseller_${reseller_id}/cgroup.subtree_control" 2>/dev/null || true
        done
    fi

    # 2. Thiết lập trần cha (Hard Ceiling của gói Hosting) chỉ khi thông số thay đổi
    local spec_sig="${cpu_pct}:${mem_mb}:${io_mbps}:${iops_lim}:${inode_lim}"
    local cache_file="/run/pp_cg_sig_${h_user}"
    local prev_sig=""
    [ -f "$cache_file" ] && prev_sig=$(cat "$cache_file" 2>/dev/null || true)

    local cpu_max="$((cpu_pct * 1000)) 100000"
    local mem_max="$((mem_mb * 1024 * 1024))"
    local io_bps="$((io_mbps * 1024 * 1024))"
    local host_cpuset
    host_cpuset=$(calc_cpuset_cpus "$cpu_pct" "$h_user")

    if [ "$MODE" != "daemon" ] || [ "$spec_sig" != "$prev_sig" ]; then
        for d in "$cg_dir" "$cg_flat" "$cg_wpc_dir" "$cg_wpc_flat"; do
            write_if_changed "$host_cpuset" "$d/cpuset.cpus"
            write_if_changed "$cpu_max" "$d/cpu.max"
            write_if_changed "$mem_max" "$d/memory.max"
            write_if_changed "150" "$d/pids.max"
            if [ -n "$ROOT_MAJMIN" ] && [ -f "$d/io.max" ] && [ "$io_bps" -gt 0 ]; then
                echo "$ROOT_MAJMIN rbps=$io_bps wbps=$io_bps riops=$iops_lim wiops=$iops_lim" > "$d/io.max" 2>/dev/null || true
            fi
            for c in cpuset cpu memory io pids; do
                echo "+$c" > "$d/cgroup.subtree_control" 2>/dev/null || true
            done
        done

        # Áp dụng Inode quota cho user chỉ khi khởi tạo/thay đổi thông số
        if command -v setquota &>/dev/null && id "$h_user" &>/dev/null && [ "$inode_lim" -gt 0 ]; then
            setquota -u "$h_user" 0 0 "$inode_lim" "$inode_lim" "$QUOTA_MOUNT" 2>/dev/null || true
        fi

        # Thiết lập Systemd Slice chỉ khi chạy once/target hoặc thay đổi thông số (tránh spam D-Bus tới PID 1)
        systemctl set-property "presspanel-hosting_${h_user}.slice" CPUQuota="${cpu_pct}%" MemoryMax="${mem_mb}M" TasksMax=150 2>/dev/null || true
        systemctl set-property "wpc-hosting_${h_user}.slice" CPUQuota="${cpu_pct}%" MemoryMax="${mem_mb}M" TasksMax=150 2>/dev/null || true

        printf '%s' "$spec_sig" > "$cache_file" 2>/dev/null || true
    fi

    # 3. Quản lý tiến trình của chính Hosting User (chỉ gắn PID chưa nằm đúng cgroup)
    if id "$h_user" &>/dev/null; then
        mapfile -t h_pids < <(pgrep -u "$h_user" 2>/dev/null || true)
        if [ ${#h_pids[@]} -gt 0 ]; then
            local main_cg="$cg_dir/main"
            [ -d "$main_cg" ] || mkdir -p "$main_cg" 2>/dev/null || true
            for p in "${h_pids[@]}"; do
                [ -n "$p" ] && [ -r "/proc/$p/cgroup" ] || continue
                if ! grep -q "user_${h_user}/main" "/proc/$p/cgroup" 2>/dev/null; then
                    echo "$p" > "$main_cg/cgroup.procs" 2>/dev/null || echo "$p" > "$cg_dir/cgroup.procs" 2>/dev/null || true
                fi
            done
        fi
    fi

    # 4. Quản lý Sub-cgroups phân cấp 2 tầng cho từng Website con
    if [ -n "$child_sites" ]; then
        IFS=',' read -r -a site_arr <<< "$child_sites"
        for site_info in "${site_arr[@]}"; do
            [ -n "$site_info" ] || continue
            local s_user=""
            local s_cpu=""
            local s_mem=""
            IFS='@' read -r s_user s_cpu s_mem <<< "$site_info"
            [ -n "$s_user" ] || continue
            case "$s_user" in
                root|admin|admin_*|nobody|www-data|presspanel|mysql|mariadb|redis|lsadm|systemd-*)
                    continue
                    ;;
            esac
            local s_uid=""
            s_uid=$(id -u "$s_user" 2>/dev/null || true)
            if [ -n "$s_uid" ] && [ "$s_uid" -lt 1000 ] 2>/dev/null; then
                continue
            fi

            local sub_cpu="${s_cpu:-$cpu_pct}"
            local sub_mem="${s_mem:-$mem_mb}"
            local sub_cpu_max="$((sub_cpu * 1000)) 100000"
            local sub_mem_max="$((sub_mem * 1024 * 1024))"

            local sub_cg="$cg_dir/site_${s_user}"
            local sub_sig="${sub_cpu}:${sub_mem}:${io_mbps}:${iops_lim}:${inode_lim}"
            local sub_cache="/run/pp_cg_site_${s_user}"
            local prev_sub_sig=""
            [ -f "$sub_cache" ] && prev_sub_sig=$(cat "$sub_cache" 2>/dev/null || true)

            if [ ! -d "$sub_cg" ] || [ "$MODE" != "daemon" ] || [ "$sub_sig" != "$prev_sub_sig" ]; then
                mkdir -p "$sub_cg" 2>/dev/null || true
                local sub_cpuset
                sub_cpuset=$(calc_cpuset_cpus "$sub_cpu" "$h_user")
                write_if_changed "$sub_cpuset" "$sub_cg/cpuset.cpus"
                write_if_changed "$sub_cpu_max" "$sub_cg/cpu.max"
                write_if_changed "$sub_mem_max" "$sub_cg/memory.max"
                write_if_changed "100" "$sub_cg/pids.max"
                if [ -n "$ROOT_MAJMIN" ] && [ -f "$sub_cg/io.max" ] && [ "$io_bps" -gt 0 ]; then
                    echo "$ROOT_MAJMIN rbps=$io_bps wbps=$io_bps riops=$iops_lim wiops=$iops_lim" > "$sub_cg/io.max" 2>/dev/null || true
                fi
                if command -v setquota &>/dev/null && id "$s_user" &>/dev/null && [ "$inode_lim" -gt 0 ]; then
                    setquota -u "$s_user" 0 0 "$inode_lim" "$inode_lim" "$QUOTA_MOUNT" 2>/dev/null || true
                fi
                printf '%s' "$sub_sig" > "$sub_cache" 2>/dev/null || true
            fi

            # Thu thập toàn bộ PID của website con này và chỉ gắn những PID chưa nằm đúng sub-cgroup
            mapfile -t s_pids < <(
                {
                    pgrep -u "$s_user" 2>/dev/null || true
                    pgrep -f "lsphp.*${s_user}" 2>/dev/null || true
                    pgrep -f "pool ${s_user}" 2>/dev/null || true
                } | sort -u
            )

            for p in "${s_pids[@]}"; do
                [ -n "$p" ] && [ "$p" -gt 1 ] 2>/dev/null || continue
                if [ -r "/proc/$p/cgroup" ]; then
                    if ! grep -q "site_${s_user}" "/proc/$p/cgroup" 2>/dev/null; then
                        echo "$p" > "$sub_cg/cgroup.procs" 2>/dev/null || echo "$p" > "$cg_dir/cgroup.procs" 2>/dev/null || true
                    fi
                fi
            done

            # 5. Xóa bỏ / Dọn sạch cgroup rác ngang hàng của website con ngoài root nếu lỡ bị tạo trước đó
            for stray_cg in \
                "/sys/fs/cgroup/presspanel/reseller_${reseller_id}/user_${s_user}" \
                "/sys/fs/cgroup/presspanel/user_${s_user}" \
                "/sys/fs/cgroup/wpc/reseller_${reseller_id}/user_${s_user}" \
                "/sys/fs/cgroup/wpc/user_${s_user}"; do
                if [ -d "$stray_cg" ] && [ "$stray_cg" != "$cg_dir" ] && [ "$stray_cg" != "$cg_flat" ]; then
                    if [ -f "$stray_cg/cgroup.procs" ]; then
                        while read -r stray_pid; do
                            [ -n "$stray_pid" ] && echo "$stray_pid" > "$sub_cg/cgroup.procs" 2>/dev/null || true
                        done < "$stray_cg/cgroup.procs"
                    fi
                    rmdir "$stray_cg" 2>/dev/null || true
                fi
            done
        done
    fi
}

CACHED_MAPPINGS=""
CACHED_DB_MTIME=""
CACHED_AT=0

# Quét toàn bộ hệ thống (cache DB mapping theo mtime để tránh spawn Python mỗi vòng lặp)
sync_all_cgroups() {
    init_cgroup_root

    local now_ts
    now_ts=$(date +%s 2>/dev/null || echo 0)
    local cur_mtime=""
    [ -f "$WPC_DB" ] && cur_mtime=$(stat -c %Y "$WPC_DB" 2>/dev/null || echo "")

    if [ -z "$CACHED_MAPPINGS" ] || [ "$cur_mtime" != "$CACHED_DB_MTIME" ] || [ $((now_ts - CACHED_AT)) -ge 60 ]; then
        CACHED_MAPPINGS=$(fetch_user_mappings)
        CACHED_DB_MTIME="$cur_mtime"
        CACHED_AT="$now_ts"
    fi

    local mappings="$CACHED_MAPPINGS"

    if [ -n "$mappings" ]; then
        while IFS=':' read -r u r_id cpu mem sites io_mbps iops inodes; do
            [ -n "$u" ] || continue
            enforce_hosting_user "$u" "$r_id" "$cpu" "$mem" "$sites" "$io_mbps" "$iops" "$inodes"
        done <<< "$mappings"
    else
        # Fallback nếu DB chưa sẵn sàng: quét theo thư mục cgroup hiện có
        for user_cg in \
            /sys/fs/cgroup/presspanel/reseller_*/user_* \
            /sys/fs/cgroup/presspanel/user_* \
            /sys/fs/cgroup/wpc/reseller_*/user_* \
            /sys/fs/cgroup/wpc/user_*; do
            [ -d "$user_cg" ] || continue
            local cg_name
            cg_name=$(basename "$user_cg")
            local u="${cg_name#user_}"
            [ -n "$u" ] || continue
            id -u "$u" &>/dev/null || continue

            {
                pgrep -u "$u" 2>/dev/null || true
                pgrep -f "lsphp.*${u}" 2>/dev/null || true
                pgrep -f "pool ${u}" 2>/dev/null || true
            } | sort -u | while read -r p; do
                [ -n "$p" ] && echo "$p" > "$user_cg/cgroup.procs" 2>/dev/null || true
            done
        done
    fi
}

MODE="${1:-once}"
TARGET_USER="${2:-}"

if [ -n "$TARGET_USER" ]; then
    # Đồng bộ tức thì cho 1 user được chỉ định
    init_cgroup_root
    mappings=$(fetch_user_mappings)
    matched=0
    if [ -n "$mappings" ]; then
        while IFS=':' read -r u r_id cpu mem sites io_mbps iops inodes; do
            if [ "$u" = "$TARGET_USER" ]; then
                enforce_hosting_user "$u" "$r_id" "$cpu" "$mem" "$sites" "$io_mbps" "$iops" "$inodes"
                matched=1
                break
            fi
        done <<< "$mappings"
    fi
    if [ "$matched" -eq 0 ]; then
        sync_all_cgroups
    fi
    exit 0
fi

if [ "$MODE" = "daemon" ]; then
    while true; do
        sync_all_cgroups
        sleep 5
    done
else
    sync_all_cgroups
fi

exit 0

