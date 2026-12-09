"""
PressPanel Hypervisor Capability & Runtime Abstraction Service.

Detects hardware KVM availability (/dev/kvm), CPU virtualization extensions,
Firecracker/Jailer binaries, guest kernel/rootfs artifacts, and bridge networking,
providing a deterministic fallback signal to standard Cgroups v2 + CageFS.
"""

import os
import platform
import shutil
from typing import Any, Dict, List, Optional


FC_BASE_DIR = "/var/lib/presspanel/fc"
FC_KERNEL_PATH = f"{FC_BASE_DIR}/vmlinux"
FC_ROOTFS_PATH = f"{FC_BASE_DIR}/rootfs.ext4"
FC_BRIDGE_NAME = "pp-fc0"
FC_BRIDGE_CIDR = "172.26.0.1/16"

_BIN_SEARCH_DIRS = ("/usr/local/bin", "/usr/bin", "/opt/presspanel/bin")


def _find_binary(name: str) -> Optional[str]:
    """Locate an executable binary in standard or PressPanel paths."""
    found = shutil.which(name)
    if found and os.access(found, os.X_OK):
        return found
    for d in _BIN_SEARCH_DIRS:
        cand = os.path.join(d, name)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _check_cpu_virt_flags() -> bool:
    """Check /proc/cpuinfo for Intel VT-x (vmx) or AMD-V (svm) flags."""
    cpuinfo = "/proc/cpuinfo"
    if not os.path.isfile(cpuinfo):
        return False
    try:
        with open(cpuinfo, "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                if line.lower().startswith("flags"):
                    tokens = line.split(":", 1)[1].split()
                    if "vmx" in tokens or "svm" in tokens:
                        return True
                    return False
    except OSError:
        return False
    return False


def _check_kvm_device() -> Dict[str, Any]:
    """Check whether /dev/kvm exists and is accessible for read/write."""
    kvm_path = "/dev/kvm"
    exists = os.path.exists(kvm_path)
    rw = os.access(kvm_path, os.R_OK | os.W_OK) if exists else False
    return {"exists": exists, "rw": rw, "path": kvm_path}


def _check_bridge_ready(bridge_name: str = FC_BRIDGE_NAME) -> bool:
    """Check whether the Firecracker host bridge interface is present."""
    return os.path.isdir(f"/sys/class/net/{bridge_name}")


def get_hypervisor_capabilities() -> Dict[str, Any]:
    """
    Inspect host readiness for Firecracker microVMs.

    Returns a structured capability dictionary with:
    - mode: 'firecracker_ready' | 'fallback_cgroups'
    - ready: bool
    - fallback_reason: str (empty when ready)
    """
    sys_name = platform.system().lower()
    arch = platform.machine().lower()
    arch_supported = arch in ("x86_64", "amd64", "aarch64", "arm64")

    kvm = _check_kvm_device()
    cpu_virt = _check_cpu_virt_flags() if sys_name == "linux" else False
    fc_bin = _find_binary("firecracker")
    jailer_bin = _find_binary("jailer")
    ip_bin = _find_binary("ip")
    iptables_bin = _find_binary("iptables")
    mkfs_bin = _find_binary("mkfs.ext4")

    kernel_exists = os.path.isfile(FC_KERNEL_PATH)
    rootfs_exists = os.path.isfile(FC_ROOTFS_PATH)
    bridge_ready = _check_bridge_ready()

    reasons: List[str] = []
    if sys_name != "linux":
        reasons.append(f"Host OS '{sys_name}' không hỗ trợ Linux KVM")
    if not arch_supported:
        reasons.append(f"Kiến trúc CPU '{arch}' chưa được hỗ trợ")
    if not kvm["exists"]:
        reasons.append("Không tìm thấy /dev/kvm (VPS chưa bật Nested Virtualization)")
    elif not kvm["rw"]:
        reasons.append("Không có quyền đọc/ghi /dev/kvm")
    if not fc_bin:
        reasons.append("Thiếu binary 'firecracker'")
    if not jailer_bin:
        reasons.append("Thiếu binary 'jailer'")
    if not kernel_exists:
        reasons.append(f"Chưa có guest kernel ({FC_KERNEL_PATH})")
    if not rootfs_exists:
        reasons.append(f"Chưa có base rootfs ({FC_ROOTFS_PATH})")
    if not bridge_ready:
        reasons.append(f"Chưa khởi tạo bridge mạng ({FC_BRIDGE_NAME})")

    ready = len(reasons) == 0
    return {
        "mode": "firecracker_ready" if ready else "fallback_cgroups",
        "ready": ready,
        "fallback_active": not ready,
        "fallback_mode": "cgroups_v2 + cagefs",
        "fallback_reason": "; ".join(reasons),
        "host": {
            "os": sys_name,
            "arch": arch,
            "arch_supported": arch_supported,
            "cpu_virt_flags": cpu_virt,
        },
        "kvm": kvm,
        "binaries": {
            "firecracker": fc_bin,
            "jailer": jailer_bin,
            "ip": ip_bin,
            "iptables": iptables_bin,
            "mkfs_ext4": mkfs_bin,
        },
        "artifacts": {
            "kernel_path": FC_KERNEL_PATH,
            "kernel_ready": kernel_exists,
            "rootfs_path": FC_ROOTFS_PATH,
            "rootfs_ready": rootfs_exists,
        },
        "network": {
            "bridge_name": FC_BRIDGE_NAME,
            "bridge_cidr": FC_BRIDGE_CIDR,
            "bridge_ready": bridge_ready,
        },
    }


def resolve_effective_isolation_mode(requested_mode: Optional[str]) -> Dict[str, Any]:
    """
    Resolve the effective isolation tier for a domain or service plan.

    If 'firecracker' is requested on a host without KVM readiness,
    automatically falls back to 'standard' (Cgroups v2 + CageFS).
    """
    req = (requested_mode or "standard").strip().lower()
    if req != "firecracker":
        return {"requested": req, "effective": "standard", "fallback": False, "reason": ""}

    caps = get_hypervisor_capabilities()
    if caps["ready"]:
        return {"requested": "firecracker", "effective": "firecracker", "fallback": False, "reason": ""}

    return {
        "requested": "firecracker",
        "effective": "standard",
        "fallback": True,
        "reason": caps["fallback_reason"],
    }
