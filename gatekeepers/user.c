/*
 * PressPanel: user.c - Quản lý tài khoản Linux & Disk Quota
 * SUID Binary (chmod 4750 root:presspanel)
 */

#include "common.h"

static int is_valid_role(const char *role) {
    if (!role || !*role) return 0;
    return (strcmp(role, "admin") == 0 ||
            strcmp(role, "reseller") == 0 ||
            strcmp(role, "user") == 0 ||
            strcmp(role, "application") == 0 ||
            strcmp(role, "app") == 0);
}

static int is_ssh_allowed_role(const char *role, int allow_ssh) {
    if (!allow_ssh) return 0;
    if (!role || !*role) return 0;
    return (strcmp(role, "admin") == 0 ||
            strcmp(role, "application") == 0 ||
            strcmp(role, "app") == 0);
}

static int apply_login_shell(const char *username, const char *role, int allow_ssh) {
    char cmd[1024];
    if (is_ssh_allowed_role(role, allow_ssh)) {
        snprintf(cmd, sizeof(cmd),
            "usermod -s /bin/bash %s 2>/dev/null || usermod -s /bin/sh %s 2>/dev/null",
            username, username);
    } else {
        snprintf(cmd, sizeof(cmd),
            "usermod -s /usr/sbin/nologin %s 2>/dev/null || "
            "usermod -s /sbin/nologin %s 2>/dev/null || "
            "usermod -s /bin/false %s 2>/dev/null",
            username, username, username);
    }
    return system(cmd);
}

static void apply_disk_quotas(const char *username, int disk_mb) {
    char cmd[2048];
    snprintf(cmd, sizeof(cmd),
        "setquota -u %s 0 %dM 0 0 -a 2>/dev/null || true; "
        "setquota -g %s 0 %dM 0 0 -a 2>/dev/null || true; "
        "if command -v xfs_quota >/dev/null 2>&1; then "
        "  prj_id=$(awk -v u=\"%s\" -F: '$1==u {print $3}' /etc/projects 2>/dev/null | head -n1); "
        "  if [ -z \"$prj_id\" ]; then "
        "    max_id=$(awk -F: '$1 ~ /^[0-9]+$/ {if($1>m)m=$1} END{print (m<10000?10000:m+1)}' /etc/projects 2>/dev/null); "
        "    prj_id=${max_id:-10000}; "
        "    echo \"${prj_id}:/home/%s\" >> /etc/projects 2>/dev/null || true; "
        "    echo \"%s:${prj_id}\" >> /etc/projid 2>/dev/null || true; "
        "  fi; "
        "  [ -d /home/%s ] && xfs_quota -x -c \"project -s %s\" /home 2>/dev/null || true; "
        "  xfs_quota -x -c \"limit -p bsoft=0 bhard=%dm %s\" /home 2>/dev/null || true; "
        "fi",
        username, disk_mb, username, disk_mb,
        username, username, username, username, username, disk_mb, username);
    IGNORE_RESULT(system(cmd));
}

int main(int argc, char *argv[]) {
    init_security_env();

    if (argc < 3) {
        send_json_error("user", "Sai cu phap. Cu phap: user <create|delete|suspend|unsuspend|set-quota|set-shell> <username> [args...]");
        return 1;
    }

    const char *action = argv[1];
    const char *username = argv[2];

    if (!is_safe_id(username)) {
        send_json_error("user", "Ten username khong hop le (chi chap nhan a-z, 0-9, _, -)");
        return 1;
    }

    // Bảo vệ tuyệt đối tài khoản hệ thống (root, presspanel, wpc, nobody, www-data, UID < 1000)
    if (is_system_user(username)) {
        send_json_error("user", "Tu choi thao tac: Khong duoc phep thao tac tren tai khoan he thong");
        return 1;
    }

    if (strcmp(action, "create") == 0) {
        if (argc < 4) {
            send_json_error("user", "Thieu tham so disk_mb. Cu phap: user create <username> <disk_mb> [role] [allow_ssh] [home_dir]");
            return 1;
        }
        int disk_mb = atoi(argv[3]);
        if (disk_mb <= 0) disk_mb = 5120; // Default 5GB

        const char *role = (argc >= 5 && argv[4][0]) ? argv[4] : "user";
        if (!is_valid_role(role)) {
            send_json_error("user", "Role khong hop le (chi chap nhan admin, reseller, user, application)");
            return 1;
        }
        int allow_ssh = (argc >= 6 && (strcmp(argv[5], "1") == 0 || strcasecmp(argv[5], "true") == 0)) ? 1 : 0;
        const char *home_arg = (argc >= 7 && argv[6][0]) ? argv[6] : "";
        char home_path[256];
        if (home_arg[0]) {
            if (!is_safe_path(home_arg) || strncmp(home_arg, "/home/", 6) != 0) {
                send_json_error("user", "Duong dan home_dir khong hop le");
                return 1;
            }
            snprintf(home_path, sizeof(home_path), "%s", home_arg);
        } else {
            snprintf(home_path, sizeof(home_path), "/home/%s", username);
        }

        char cmd[2048];
        // 1. Kiểm tra xem user Linux đã tồn tại chưa
        snprintf(cmd, sizeof(cmd), "id -u %s >/dev/null 2>&1", username);
        if (system(cmd) != 0) {
            snprintf(cmd, sizeof(cmd),
                "useradd -m -d %s -s /usr/sbin/nologin %s 2>/dev/null || "
                "useradd -m -d %s -s /sbin/nologin %s 2>/dev/null || "
                "useradd -m -d %s -s /bin/false %s 2>/dev/null",
                home_path, username, home_path, username, home_path, username);
            if (system(cmd) != 0) {
                snprintf(cmd, sizeof(cmd),
                    "useradd -d %s -s /usr/sbin/nologin %s 2>/dev/null || "
                    "useradd -d %s -s /sbin/nologin %s 2>/dev/null || "
                    "useradd -d %s -s /bin/false %s 2>/dev/null",
                    home_path, username, home_path, username, home_path, username);
                if (system(cmd) != 0) {
                    send_json_error("user", "Khong the tao Linux user (ten da bi trung hoac he thong tu choi)");
                    return 1;
                }
            }
        }
        IGNORE_RESULT(apply_login_shell(username, role, allow_ssh));

        // Tạo cấu trúc thư mục chuẩn (liệt kê rõ ràng từng thư mục vì /bin/sh không hỗ trợ brace expansion {})
        snprintf(cmd, sizeof(cmd),
            "mkdir -p %s/domains %s/logs %s/tmp %s/ssl %s/backups && "
            "chown -R %s:%s %s 2>/dev/null || true && "
            "chmod 0711 %s && "
            "chmod 0711 %s/domains && "
            "chmod 0700 %s/logs %s/tmp %s/ssl %s/backups",
            home_path, home_path, home_path, home_path, home_path,
            username, username, home_path,
            home_path,
            home_path,
            home_path, home_path, home_path, home_path);
        IGNORE_RESULT(system(cmd));

        apply_disk_quotas(username, disk_mb);

        char extra[512];
        snprintf(extra, sizeof(extra),
            "\"username\":\"%s\",\"disk_mb\":%d,\"role\":\"%s\",\"allow_ssh\":%d,\"home_dir\":\"%s\"",
            username, disk_mb, role, is_ssh_allowed_role(role, allow_ssh) ? 1 : 0, home_path);
        send_json_ok(extra);
        return 0;
    }
    else if (strcmp(action, "set-shell") == 0) {
        const char *role = (argc >= 4 && argv[3][0]) ? argv[3] : "user";
        int allow_ssh = (argc >= 5 && (strcmp(argv[4], "1") == 0 || strcasecmp(argv[4], "true") == 0)) ? 1 : 0;
        if (!is_valid_role(role)) {
            send_json_error("user", "Role khong hop le");
            return 1;
        }
        if (apply_login_shell(username, role, allow_ssh) != 0) {
            send_json_error("user", "Khong the cap nhat login shell cho tai khoan");
            return 1;
        }
        char extra[256];
        snprintf(extra, sizeof(extra),
            "\"username\":\"%s\",\"role\":\"%s\",\"allow_ssh\":%d",
            username, role, is_ssh_allowed_role(role, allow_ssh) ? 1 : 0);
        send_json_ok(extra);
        return 0;
    }
    else if (strcmp(action, "delete") == 0) {
        char cmd[512];
        snprintf(cmd, sizeof(cmd), "userdel -r %s 2>/dev/null || userdel -f %s", username, username);
        if (system(cmd) != 0) {
            send_json_error("user", "Khong the xoa Linux user");
            return 1;
        }
        send_json_ok("\"message\":\"User da bi xoa\"");
        return 0;
    }
    else if (strcmp(action, "suspend") == 0) {
        char cmd[256];
        snprintf(cmd, sizeof(cmd), "usermod -L %s", username);
        if (system(cmd) != 0) {
            send_json_error("user", "Khong the khoa tai khoan");
            return 1;
        }
        send_json_ok("\"message\":\"Tai khoan da bi khoa\"");
        return 0;
    }
    else if (strcmp(action, "unsuspend") == 0) {
        char cmd[256];
        snprintf(cmd, sizeof(cmd), "usermod -U %s", username);
        if (system(cmd) != 0) {
            send_json_error("user", "Khong the mo khoa tai khoan");
            return 1;
        }
        send_json_ok("\"message\":\"Tai khoan da duoc mo khoa\"");
        return 0;
    }
    else if (strcmp(action, "set-quota") == 0) {
        if (argc < 4) {
            send_json_error("user", "Thieu tham so disk_mb. Cu phap: user set-quota <username> <disk_mb>");
            return 1;
        }
        int disk_mb = atoi(argv[3]);
        apply_disk_quotas(username, disk_mb);

        char extra[128];
        snprintf(extra, sizeof(extra), "\"username\":\"%s\",\"disk_mb\":%d", username, disk_mb);
        send_json_ok(extra);
        return 0;
    }

    send_json_error("user", "Hanh dong khong duoc ho tro");
    return 1;
}
