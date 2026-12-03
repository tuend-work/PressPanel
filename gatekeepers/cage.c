/*
 * PressPanel: cage.c - Hardened CageFS / Namespace / Seccomp / PID 1 Reaper
 * SUID Binary (chmod 4750 root:presspanel)
 * Supports cage_runtime_mode = strict | compat (default: strict)
 */

#define _GNU_SOURCE
#include "common.h"
#include <sched.h>
#include <sys/mount.h>
#include <sys/prctl.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <linux/seccomp.h>
#include <linux/filter.h>
#include <linux/audit.h>
#include <signal.h>

#ifndef AUDIT_ARCH_X86_64
#define AUDIT_ARCH_X86_64 0xc000003eU
#endif
#ifndef AUDIT_ARCH_AARCH64
#define AUDIT_ARCH_AARCH64 0xc00000b7U
#endif
#if defined(__x86_64__)
#define SECCOMP_ARCH AUDIT_ARCH_X86_64
#elif defined(__aarch64__)
#define SECCOMP_ARCH AUDIT_ARCH_AARCH64
#else
#define SECCOMP_ARCH 0U
#endif

static pid_t child_pid = 0;

static void forward_signal(int sig) {
    if (child_pid > 0) {
        kill(child_pid, sig);
    }
}

static int apply_cage_seccomp(int strict_mode) {
    /* Block dangerous kernel/module/clock/ptrace/reboot/kexec syscalls in child cage */
    struct sock_filter filter[] = {
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, arch)),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, SECCOMP_ARCH, 1, 0),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, nr)),
#ifdef __NR_ptrace
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, __NR_ptrace, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | EPERM),
#endif
#ifdef __NR_reboot
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, __NR_reboot, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | EPERM),
#endif
#ifdef __NR_kexec_load
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, __NR_kexec_load, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | EPERM),
#endif
#ifdef __NR_init_module
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, __NR_init_module, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | EPERM),
#endif
#ifdef __NR_finit_module
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, __NR_finit_module, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | EPERM),
#endif
#ifdef __NR_delete_module
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, __NR_delete_module, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | EPERM),
#endif
#ifdef __NR_swapon
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, __NR_swapon, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | EPERM),
#endif
#ifdef __NR_swapoff
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, __NR_swapoff, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | EPERM),
#endif
#ifdef __NR_mount
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, __NR_mount, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | EPERM),
#endif
#ifdef __NR_umount2
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, __NR_umount2, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | EPERM),
#endif
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
    };
    struct sock_fprog prog = {
        .len = (unsigned short)(sizeof(filter) / sizeof(filter[0])),
        .filter = filter,
    };
    if (strict_mode) {
        return prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &prog);
    }
    return 0;
}

int main(int argc, char *argv[]) {
    init_security_env();

    if (argc < 5) {
        send_json_error("cage", "Cu phap: cage exec <reseller_id> <username> <cmd> [args...] [--mode=strict|compat]");
        return 1;
    }

    const char *reseller_id = argv[2];
    const char *username = argv[3];
    const char *cmd = argv[4];
    int strict_mode = 1;
    const char *env_mode = getenv("PP_CAGE_MODE");
    if (env_mode && strcmp(env_mode, "compat") == 0) {
        strict_mode = 0;
    }

    int cmd_argc = 0;
    char *exec_args[256];
    for (int i = 4; i < argc && cmd_argc < 254; i++) {
        if (strcmp(argv[i], "--mode=compat") == 0) {
            strict_mode = 0;
            continue;
        }
        if (strcmp(argv[i], "--mode=strict") == 0) {
            strict_mode = 1;
            continue;
        }
        exec_args[cmd_argc++] = argv[i];
    }
    exec_args[cmd_argc] = NULL;
    if (cmd_argc == 0) {
        send_json_error("cage", "Thieu lenh thuc thi trong cage");
        return 1;
    }
    cmd = exec_args[0];

    if (!is_safe_id(reseller_id) || !is_safe_id(username)) {
        send_json_error("cage", "Tham so khong hop le");
        return 1;
    }

    if (is_system_user(username)) {
        send_json_error("cage", "Tu choi thao tac tren tai khoan he thong");
        return 1;
    }

    struct passwd *pw = getpwnam(username);
    if (!pw) {
        send_json_error("cage", "Khong tim thay user Linux tuong ung");
        return 1;
    }

    // 1. Gán vào Nested Cgroup leaf của User / App
    char cgroup_procs[512];
    const char *cg_candidates[6] = {NULL};
    char c1[256], c2[256], c3[256], c4[256], c5[256], c6[256];
    snprintf(c1, sizeof(c1), "/sys/fs/cgroup/presspanel/r%s/u%s/default/cgroup.procs", reseller_id, username);
    snprintf(c2, sizeof(c2), "/sys/fs/cgroup/presspanel/r%s/u%s/cgroup.procs", reseller_id, username);
    snprintf(c3, sizeof(c3), "/sys/fs/cgroup/presspanel/u%s/default/cgroup.procs", username);
    snprintf(c4, sizeof(c4), "/sys/fs/cgroup/presspanel/u%s/cgroup.procs", username);
    snprintf(c5, sizeof(c5), "/sys/fs/cgroup/presspanel.slice/presspanel-r%s.slice/presspanel-r%s-u%s.slice/default/cgroup.procs", reseller_id, reseller_id, username);
    snprintf(c6, sizeof(c6), "/sys/fs/cgroup/presspanel.slice/presspanel-u%s.slice/default/cgroup.procs", username);
    cg_candidates[0] = c1; cg_candidates[1] = c2; cg_candidates[2] = c3;
    cg_candidates[3] = c4; cg_candidates[4] = c5; cg_candidates[5] = c6;
    for (int i = 0; i < 6; i++) {
        if (cg_candidates[i]) {
            FILE *fp = fopen(cg_candidates[i], "a");
            if (fp) {
                fprintf(fp, "%d\n", getpid());
                fclose(fp);
                break;
            }
        }
    }
    (void)cgroup_procs;

    // 2. Tách Namespaces (strict with fallback to compat if nested ns blocked)
    int ns_flags = CLONE_NEWNS | CLONE_NEWPID | CLONE_NEWIPC | CLONE_NEWUTS;
    if (!strict_mode || unshare(ns_flags) != 0) {
        strict_mode = 0;
        if (unshare(CLONE_NEWNS | CLONE_NEWIPC | CLONE_NEWUTS) != 0) {
            unshare(CLONE_NEWNS);
        }
    }

    // Fork de tien trinh con nhan PID 1 ben trong PID Namespace moi
    pid_t pid = fork();
    if (pid < 0) {
        send_json_error("cage", "Fork that bai");
        return 1;
    }

    if (pid > 0) {
        // Parent: dong vai tro PID 1 Reaper de chuyen tiep signal va don dep zombie processes
        child_pid = pid;
        signal(SIGTERM, forward_signal);
        signal(SIGINT, forward_signal);
        signal(SIGHUP, forward_signal);

        int status;
        while (1) {
            pid_t wpid = waitpid(-1, &status, 0);
            if (wpid == pid) {
                if (WIFEXITED(status)) return WEXITSTATUS(status);
                if (WIFSIGNALED(status)) return 128 + WTERMSIG(status);
                return 1;
            }
            if (wpid < 0 && errno == ECHILD) break;
        }
        return 0;
    }

    // Child Process: thiet lap moi truong bao ve
    mount(NULL, "/", NULL, MS_REC | MS_PRIVATE, NULL);

    // Mount /proc voi hidepid=2 (fallback if unprivileged/container blocks hidepid)
    if (mount("proc", "/proc", "proc", MS_NOSUID | MS_NOEXEC | MS_NODEV, "hidepid=2") != 0) {
        mount("proc", "/proc", "proc", MS_NOSUID | MS_NOEXEC | MS_NODEV, NULL);
    }

    // Overlay LXCFS metrics if available in strict mode
    if (strict_mode && access("/var/lib/lxcfs/proc/meminfo", R_OK) == 0) {
        mount("/var/lib/lxcfs/proc/meminfo", "/proc/meminfo", NULL, MS_BIND, NULL);
    }
    if (strict_mode && access("/var/lib/lxcfs/proc/cpuinfo", R_OK) == 0) {
        mount("/var/lib/lxcfs/proc/cpuinfo", "/proc/cpuinfo", NULL, MS_BIND, NULL);
    }

    // Private /tmp bang tmpfs 256MB
    mount("tmpfs", "/tmp", "tmpfs", MS_NOSUID | MS_NODEV, "size=256M,mode=1777");

    // Chan leo thang dac quyen + Seccomp-BPF filter
    prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0);
    apply_cage_seccomp(strict_mode);

    // Ha quyen xuong UID/GID cua User
    if (setresgid(pw->pw_gid, pw->pw_gid, pw->pw_gid) != 0 ||
        setresuid(pw->pw_uid, pw->pw_uid, pw->pw_uid) != 0) {
        send_json_error("cage", "Khong the ha dac quyen xuong user");
        exit(1);
    }

    // Chuyen den thu muc /home/<user>/public_html hoac /home/<user>/domains neu ton tai
    char user_home[256];
    snprintf(user_home, sizeof(user_home), "/home/%s/public_html", pw->pw_name);
    if (chdir(user_home) != 0) {
        snprintf(user_home, sizeof(user_home), "/home/%s/domains", pw->pw_name);
        if (chdir(user_home) != 0 && chdir(pw->pw_dir) != 0) {
            IGNORE_RESULT(chdir("/"));
        }
    }

    // Thuc thi lenh muc tieu
    execvp(cmd, exec_args);

    perror("execvp");
    exit(127);
}

