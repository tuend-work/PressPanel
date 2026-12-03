#include "common.h"

#define CGROUP_ROOT "/sys/fs/cgroup/presspanel"
#define SYSTEMD_CGROUP_ROOT "/sys/fs/cgroup/presspanel.slice"

static const char* get_attach_script(void) {
    return "/opt/presspanel/scripts/cgroup_attach.sh";
}

static void write_cgroup_file(const char *dir, const char *file, const char *val) {
    char fpath[512];
    snprintf(fpath, sizeof(fpath), "%s/%s", dir, file);
    FILE *fp = fopen(fpath, "w");
    if (fp) {
        fputs(val, fp);
        fclose(fp);
    }
}

static void ensure_controllers(const char *dir) {
    write_cgroup_file(dir, "cgroup.subtree_control", "+cpu +memory +io +pids\n");
}

static void apply_limits_to_dir(const char *dir, int cpu, long long mem_mb, int io_mbps, int pids) {
    char val_buf[128];
    if (mem_mb > 0) {
        snprintf(val_buf, sizeof(val_buf), "%lld\n", mem_mb * 1024LL * 1024LL);
        write_cgroup_file(dir, "memory.max", val_buf);
    }
    if (cpu > 0) {
        snprintf(val_buf, sizeof(val_buf), "%d 100000\n", cpu * 1000);
        write_cgroup_file(dir, "cpu.max", val_buf);
    }
    if (pids > 0) {
        snprintf(val_buf, sizeof(val_buf), "%d\n", pids);
        write_cgroup_file(dir, "pids.max", val_buf);
    }
    if (io_mbps > 0) {
        char io_cmd[512];
        snprintf(io_cmd,
            sizeof(io_cmd),
            "for majmin in $(awk '$1 ~ /^(8|259|253):/ {print $1}' /proc/self/mountinfo 2>/dev/null); do "
            "  echo \"$majmin rbps=%lld wbps=%lld\" > %s/io.max 2>/dev/null || true; "
            "done",
            (long long)io_mbps * 1024LL * 1024LL, (long long)io_mbps * 1024LL * 1024LL, dir);
        IGNORE_RESULT(system(io_cmd));
    }
}

static void migrate_non_leaf_procs_to_leaf(const char *parent_dir, const char *leaf_dir) {
    char ppath[512], lpath[512];
    snprintf(ppath, sizeof(ppath), "%s/cgroup.procs", parent_dir);
    snprintf(lpath, sizeof(lpath), "%s/cgroup.procs", leaf_dir);
    FILE *fp = fopen(ppath, "r");
    if (!fp) return;
    long pid = 0;
    while (fscanf(fp, "%ld", &pid) == 1) {
        if (pid > 0) {
            FILE *lp = fopen(lpath, "a");
            if (lp) {
                fprintf(lp, "%ld\n", pid);
                fclose(lp);
            }
        }
    }
    fclose(fp);
}

int main(int argc, char *argv[]) {
    init_security_env();

    if (argc < 2) {
        send_json_error("cgroup", "Thieu lenh cgroup. Cu phap: cgroup <set-reseller|set-user|set-app|sync|attach|attach-child|stats|freeze> [args...]");
        return 1;
    }

    const char *action = argv[1];

    ensure_controllers("/sys/fs/cgroup");
    char init_root[1024];
    snprintf(init_root,
        sizeof(init_root),
        "mkdir -p %s %s 2>/dev/null || true",
        CGROUP_ROOT, SYSTEMD_CGROUP_ROOT);
    IGNORE_RESULT(system(init_root));
    ensure_controllers(CGROUP_ROOT);
    ensure_controllers(SYSTEMD_CGROUP_ROOT);

    if (strcmp(action, "set-reseller") == 0) {
        if (argc < 7) {
            send_json_error("cgroup", "Cu phap: cgroup set-reseller <reseller_id> <cpu> <mem_mb> <io> <pids>");
            return 1;
        }
        const char *reseller_id = argv[2];
        int cpu = atoi(argv[3]);
        long long mem_mb = atoll(argv[4]);
        int io_mbps = atoi(argv[5]);
        int pids = atoi(argv[6]);

        if (!is_safe_id(reseller_id)) {
            send_json_error("cgroup", "Reseller ID khong hop le");
            return 1;
        }

        char r_dir[512], r_sys_dir[512], r_leaf[512], r_sys_leaf[512];
        snprintf(r_dir, sizeof(r_dir), "%s/r%s", CGROUP_ROOT, reseller_id);
        snprintf(r_sys_dir, sizeof(r_sys_dir), "%s/presspanel-r%s.slice", SYSTEMD_CGROUP_ROOT, reseller_id);
        snprintf(r_leaf, sizeof(r_leaf), "%s/default", r_dir);
        snprintf(r_sys_leaf, sizeof(r_sys_leaf), "%s/default", r_sys_dir);

        char cmd[1024];
        snprintf(cmd, sizeof(cmd), "mkdir -p %s %s %s %s 2>/dev/null || true", r_dir, r_sys_dir, r_leaf, r_sys_leaf);
        IGNORE_RESULT(system(cmd));

        apply_limits_to_dir(r_dir, cpu, mem_mb, io_mbps, pids);
        apply_limits_to_dir(r_sys_dir, cpu, mem_mb, io_mbps, pids);
        ensure_controllers(r_dir);
        ensure_controllers(r_sys_dir);
        migrate_non_leaf_procs_to_leaf(r_dir, r_leaf);
        migrate_non_leaf_procs_to_leaf(r_sys_dir, r_sys_leaf);

        char sys_cmd[1024];
        snprintf(sys_cmd,
            sizeof(sys_cmd),
            "systemctl set-property presspanel-r%s.slice CPUQuota=%d%% MemoryMax=%lldM TasksMax=%d 2>/dev/null || true",
            reseller_id, cpu, mem_mb, pids);
        IGNORE_RESULT(system(sys_cmd));

        send_json_ok("\"message\":\"Da cap nhat nested cgroup reseller thanh cong\"");
        return 0;
    }
    else if (strcmp(action, "set-user") == 0) {
        if (argc < 8) {
            send_json_error("cgroup", "Cu phap: cgroup set-user <reseller_id> <username> <cpu> <mem_mb> <io> <pids>");
            return 1;
        }
        const char *reseller_id = argv[2];
        const char *username = argv[3];
        int cpu = atoi(argv[4]);
        long long mem_mb = atoll(argv[5]);
        int io_mbps = atoi(argv[6]);
        int pids = atoi(argv[7]);

        if (!is_safe_id(reseller_id) || !is_safe_id(username)) {
            send_json_error("cgroup", "Tham so ID hoac Username khong hop le");
            return 1;
        }

        int has_reseller = (strcmp(reseller_id, "0") != 0 && strcmp(reseller_id, "admin") != 0);
        char u_dir[512], u_sys_dir[512], u_leaf[512], u_sys_leaf[512];
        if (has_reseller) {
            snprintf(u_dir, sizeof(u_dir), "%s/r%s/u%s", CGROUP_ROOT, reseller_id, username);
            snprintf(u_sys_dir, sizeof(u_sys_dir), "%s/presspanel-r%s.slice/presspanel-r%s-u%s.slice", SYSTEMD_CGROUP_ROOT, reseller_id, reseller_id, username);
        } else {
            snprintf(u_dir, sizeof(u_dir), "%s/u%s", CGROUP_ROOT, username);
            snprintf(u_sys_dir, sizeof(u_sys_dir), "%s/presspanel-u%s.slice", SYSTEMD_CGROUP_ROOT, username);
        }
        snprintf(u_leaf, sizeof(u_leaf), "%s/default", u_dir);
        snprintf(u_sys_leaf, sizeof(u_sys_leaf), "%s/default", u_sys_dir);

        struct passwd *pw = getpwnam(username);
        uid_t uid = pw ? pw->pw_uid : 0;

        char init_cmd[2048];
        if (has_reseller) {
            snprintf(init_cmd,
                sizeof(init_cmd),
                "mkdir -p %s/r%s %s/presspanel-r%s.slice %s %s %s %s 2>/dev/null || true",
                CGROUP_ROOT, reseller_id, SYSTEMD_CGROUP_ROOT, reseller_id, u_dir, u_sys_dir, u_leaf, u_sys_leaf);
        } else {
            snprintf(init_cmd,
                sizeof(init_cmd),
                "mkdir -p %s %s %s %s 2>/dev/null || true",
                u_dir, u_sys_dir, u_leaf, u_sys_leaf);
        }
        IGNORE_RESULT(system(init_cmd));

        apply_limits_to_dir(u_dir, cpu, mem_mb, io_mbps, pids);
        apply_limits_to_dir(u_sys_dir, cpu, mem_mb, io_mbps, pids);
        ensure_controllers(u_dir);
        ensure_controllers(u_sys_dir);
        migrate_non_leaf_procs_to_leaf(u_dir, u_leaf);
        migrate_non_leaf_procs_to_leaf(u_sys_dir, u_sys_leaf);

        char sys_cmd[2048];
        if (has_reseller) {
            snprintf(sys_cmd,
                sizeof(sys_cmd),
                "if [ %u -gt 0 ]; then systemctl set-property user-%u.slice CPUQuota=%d%% MemoryMax=%lldM TasksMax=%d 2>/dev/null || true; fi; "
                "systemctl set-property presspanel-r%s-u%s.slice CPUQuota=%d%% MemoryMax=%lldM TasksMax=%d 2>/dev/null || true; "
                "for lscg in /usr/local/lsws/lsns/bin/lscgctl /usr/local/lsws/bin/lscgctl; do "
                "  if [ -x \"$lscg\" ]; then \"$lscg\" set %s --cpu=%d 2>/dev/null || true; fi; "
                "done",
                (unsigned int)uid, (unsigned int)uid, cpu, mem_mb, pids,
                reseller_id, username, cpu, mem_mb, pids,
                username, cpu);
        } else {
            snprintf(sys_cmd,
                sizeof(sys_cmd),
                "if [ %u -gt 0 ]; then systemctl set-property user-%u.slice CPUQuota=%d%% MemoryMax=%lldM TasksMax=%d 2>/dev/null || true; fi; "
                "systemctl set-property presspanel-u%s.slice CPUQuota=%d%% MemoryMax=%lldM TasksMax=%d 2>/dev/null || true; "
                "for lscg in /usr/local/lsws/lsns/bin/lscgctl /usr/local/lsws/bin/lscgctl; do "
                "  if [ -x \"$lscg\" ]; then \"$lscg\" set %s --cpu=%d 2>/dev/null || true; fi; "
                "done",
                (unsigned int)uid, (unsigned int)uid, cpu, mem_mb, pids,
                username, cpu, mem_mb, pids,
                username, cpu);
        }
        IGNORE_RESULT(system(sys_cmd));

        char sync_cmd[2048];
        snprintf(sync_cmd,
            sizeof(sync_cmd),
            "for cg in %s/cgroup.procs %s/cgroup.procs; do "
            "  if [ -f \"$cg\" ]; then "
            "    pgrep -u %s | while read -r p; do [ -n \"$p\" ] && echo \"$p\" > \"$cg\" 2>/dev/null || true; done; "
            "  fi; "
            "done",
            u_leaf, u_sys_leaf, username);
        IGNORE_RESULT(system(sync_cmd));

        send_json_ok("\"message\":\"Da cap nhat nested cgroup user thanh cong\"");
        return 0;
    }
    else if (strcmp(action, "set-app") == 0) {
        if (argc < 9) {
            send_json_error("cgroup", "Cu phap: cgroup set-app <reseller_id> <hosting_user> <app_user> <cpu> <mem_mb> <io> <pids>");
            return 1;
        }
        const char *reseller_id = argv[2];
        const char *hosting_user = argv[3];
        const char *app_user = argv[4];
        int cpu = atoi(argv[5]);
        long long mem_mb = atoll(argv[6]);
        int io_mbps = atoi(argv[7]);
        int pids = atoi(argv[8]);

        if (!is_safe_id(reseller_id) || !is_safe_id(hosting_user) || !is_safe_id(app_user)) {
            send_json_error("cgroup", "Tham so set-app khong hop le");
            return 1;
        }

        int has_reseller = (strcmp(reseller_id, "0") != 0 && strcmp(reseller_id, "admin") != 0);
        char a_dir[512], a_sys_dir[512];
        if (has_reseller) {
            snprintf(a_dir, sizeof(a_dir), "%s/r%s/u%s/a%s", CGROUP_ROOT, reseller_id, hosting_user, app_user);
            snprintf(a_sys_dir,
                sizeof(a_sys_dir),
                "%s/presspanel-r%s.slice/presspanel-r%s-u%s.slice/presspanel-r%s-u%s-a%s.slice",
                SYSTEMD_CGROUP_ROOT, reseller_id, reseller_id, hosting_user, reseller_id, hosting_user, app_user);
        } else {
            snprintf(a_dir, sizeof(a_dir), "%s/u%s/a%s", CGROUP_ROOT, hosting_user, app_user);
            snprintf(a_sys_dir,
                sizeof(a_sys_dir),
                "%s/presspanel-u%s.slice/presspanel-u%s-a%s.slice",
                SYSTEMD_CGROUP_ROOT, hosting_user, hosting_user, app_user);
        }

        char cmd[1536];
        snprintf(cmd, sizeof(cmd), "mkdir -p %s %s 2>/dev/null || true", a_dir, a_sys_dir);
        IGNORE_RESULT(system(cmd));
        apply_limits_to_dir(a_dir, cpu, mem_mb, io_mbps, pids);
        apply_limits_to_dir(a_sys_dir, cpu, mem_mb, io_mbps, pids);

        char sync_cmd[2048];
        snprintf(sync_cmd,
            sizeof(sync_cmd),
            "for cg in %s/cgroup.procs %s/cgroup.procs; do "
            "  if [ -f \"$cg\" ]; then "
            "    pgrep -u %s | while read -r p; do [ -n \"$p\" ] && echo \"$p\" > \"$cg\" 2>/dev/null || true; done; "
            "  fi; "
            "done",
            a_dir, a_sys_dir, app_user);
        IGNORE_RESULT(system(sync_cmd));

        send_json_ok("\"message\":\"Da cap nhat nested cgroup application thanh cong\"");
        return 0;
    }
    else if (strcmp(action, "sync") == 0) {
        const char *username = (argc >= 3) ? argv[2] : NULL;
        char cmd[4096];
        const char *attach_sh = get_attach_script();
        if (username && strlen(username) > 0) {
            if (!is_safe_id(username)) {
                send_json_error("cgroup", "Username khong hop le");
                return 1;
            }
            snprintf(cmd, sizeof(cmd),
                "if [ -x \"%s\" ]; then \"%s\" once %s 2>/dev/null || true; fi; "
                "for cg in /sys/fs/cgroup/presspanel/r*/u%s/default/cgroup.procs /sys/fs/cgroup/presspanel/r*/u%s/a*/cgroup.procs /sys/fs/cgroup/presspanel/u%s/default/cgroup.procs /sys/fs/cgroup/presspanel/u%s/a*/cgroup.procs /sys/fs/cgroup/presspanel/reseller_*/user_%s/cgroup.procs /sys/fs/cgroup/presspanel/user_%s/cgroup.procs; do "
                "  if [ -f \"$cg\" ]; then "
                "    pgrep -u %s | while read -r p; do [ -n \"$p\" ] && echo \"$p\" > \"$cg\" 2>/dev/null || true; done; "
                "  fi; "
                "done",
                attach_sh, attach_sh, username,
                username, username, username, username, username, username, username);
        } else {
            snprintf(cmd, sizeof(cmd),
                "if [ -x \"%s\" ]; then \"%s\" once 2>/dev/null || true; fi",
                attach_sh, attach_sh);
        }
        IGNORE_RESULT(system(cmd));
        send_json_ok("\"message\":\"Da dong bo tien trinh vao nested cgroups thanh cong\"");
        return 0;
    }
    else if (strcmp(action, "attach-child") == 0) {
        if (argc < 4) {
            send_json_error("cgroup", "Cu phap: cgroup attach-child <hosting_user> <child_user>");
            return 1;
        }
        const char *hosting_user = argv[2];
        const char *child_user = argv[3];
        if (!is_safe_id(hosting_user) || !is_safe_id(child_user)) {
            send_json_error("cgroup", "Tham so Username khong hop le");
            return 1;
        }
        char cmd[2048];
        snprintf(cmd, sizeof(cmd),
            "for hcg in /sys/fs/cgroup/presspanel/r*/u%s/default/cgroup.procs /sys/fs/cgroup/presspanel/u%s/default/cgroup.procs /sys/fs/cgroup/presspanel/reseller_*/user_%s/cgroup.procs /sys/fs/cgroup/presspanel/user_%s/cgroup.procs; do "
            "  if [ -f \"$hcg\" ]; then "
            "    pgrep -u %s | while read -r p; do [ -n \"$p\" ] && echo \"$p\" > \"$hcg\" 2>/dev/null || true; done; "
            "  fi; "
            "done",
            hosting_user, hosting_user, hosting_user, hosting_user, child_user);
        IGNORE_RESULT(system(cmd));
        send_json_ok("\"message\":\"Da gan tien trinh website con vao cgroup hosting user\"");
        return 0;
    }
    else if (strcmp(action, "attach") == 0) {
        if (argc < 4) {
            send_json_error("cgroup", "Cu phap: cgroup attach <username> <pid>");
            return 1;
        }
        const char *username = argv[2];
        int pid = atoi(argv[3]);
        if (!is_safe_id(username) || pid <= 0) {
            send_json_error("cgroup", "Tham so Username hoac PID khong hop le");
            return 1;
        }
        char cmd[1024];
        snprintf(cmd, sizeof(cmd),
            "for p in /sys/fs/cgroup/presspanel/r*/u%s/a*/cgroup.procs /sys/fs/cgroup/presspanel/r*/u%s/default/cgroup.procs /sys/fs/cgroup/presspanel/u%s/a*/cgroup.procs /sys/fs/cgroup/presspanel/u%s/default/cgroup.procs /sys/fs/cgroup/presspanel/reseller_*/user_%s/cgroup.procs /sys/fs/cgroup/presspanel/user_%s/cgroup.procs; do "
            "  if [ -f \"$p\" ]; then echo '%d' > \"$p\" 2>/dev/null || true; fi; "
            "done",
            username, username, username, username, username, username, pid);
        IGNORE_RESULT(system(cmd));
        send_json_ok("\"message\":\"Da gan pid vao cgroup\"");
        return 0;
    }
    else if (strcmp(action, "stats") == 0) {
        if (argc < 4) {
            send_json_error("cgroup", "Cu phap: cgroup stats <reseller_id> <username>");
            return 1;
        }
        const char *reseller_id = argv[2];
        const char *username = argv[3];
        if (!is_safe_id(reseller_id) || !is_safe_id(username)) {
            send_json_error("cgroup", "Tham so ID hoac Username khong hop le");
            return 1;
        }
        char path[512];
        snprintf(path, sizeof(path), "%s/r%s/u%s/memory.current", CGROUP_ROOT, reseller_id, username);
        long long mem_current = 0;
        FILE *fp = fopen(path, "r");
        if (fp) {
            if (fscanf(fp, "%lld", &mem_current) != 1) mem_current = 0;
            fclose(fp);
        }
        char extra[256];
        snprintf(extra, sizeof(extra), "\"username\":\"%s\",\"memory_bytes\":%lld,\"pids\":0", username, mem_current);
        send_json_ok(extra);
        return 0;
    }
    else if (strcmp(action, "freeze") == 0) {
        if (argc < 5) {
            send_json_error("cgroup", "Cu phap: cgroup freeze <reseller_id> <username> <0|1>");
            return 1;
        }
        const char *reseller_id = argv[2];
        const char *username = argv[3];
        int freeze_state = atoi(argv[4]);
        if (!is_safe_id(reseller_id) || !is_safe_id(username)) {
            send_json_error("cgroup", "Tham so ID hoac Username khong hop le");
            return 1;
        }
        char path[512];
        snprintf(path, sizeof(path), "%s/r%s/u%s/cgroup.freeze", CGROUP_ROOT, reseller_id, username);
        FILE *fp = fopen(path, "w");
        if (fp) {
            fprintf(fp, "%d\n", freeze_state ? 1 : 0);
            fclose(fp);
            send_json_ok(freeze_state ? "\"message\":\"Da dong bang tien trinh\"" : "\"message\":\"Da giai phong tien trinh\"");
            return 0;
        }
        send_json_error("cgroup", "Khong the thay doi trang thai dong bang cgroup");
        return 1;
    }

    send_json_error("cgroup", "Hanh dong khong hop le");
    return 1;
}
