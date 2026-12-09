"""
PressPanel Firecracker microVM Lifecycle & Unix-Socket Control Plane.

Communicates with Firecracker instances over their per-VM Unix domain socket
using standard library asyncio HTTP/1.1, and invokes scripts/fc_vm_ctl.sh
for host-side TAP, bridge, disk image, and jailer process orchestration.
"""

import asyncio
import json
import logging
import os
import re
from typing import Any, Dict, Optional, Tuple

from app.services.hypervisor_service import (
    FC_BRIDGE_NAME,
    FC_KERNEL_PATH,
    get_hypervisor_capabilities,
)

logger = logging.getLogger("presspanel.firecracker")

FC_RUN_DIR = "/run/presspanel/fc"
FC_VM_DATA_DIR = "/var/lib/presspanel/vms"
FC_CTL_SCRIPT = "/opt/presspanel/scripts/fc_vm_ctl.sh"

_VM_UUID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{2,31}$")


def sanitize_vm_uuid(vm_uuid: str) -> str:
    """Validate and normalize a microVM identifier for safe filesystem/tap naming."""
    cleaned = re.sub(r"[^a-z0-9_-]", "", (vm_uuid or "").lower())
    if not _VM_UUID_RE.match(cleaned):
        raise ValueError(f"Invalid microVM identifier: {vm_uuid!r}")
    return cleaned


def allocate_vm_network(vm_index: int) -> Dict[str, str]:
    """
    Derive deterministic IPv4, gateway, MAC, and TAP interface name from VM ID.
    Uses 172.26.0.0/16 subnet (172.26.0.1 is host bridge pp-fc0).
    """
    idx = max(2, int(vm_index) + 1)
    third_octet = (idx // 250) % 250
    fourth_octet = (idx % 250) + 2
    ip_addr = f"172.26.{third_octet}.{fourth_octet}"
    mac = f"AA:FC:00:00:{third_octet:02X}:{fourth_octet:02X}"
    tap_iface = f"fctap{int(vm_index)}"[:15]
    return {
        "ip_addr": ip_addr,
        "gateway": "172.26.0.1",
        "netmask": "255.255.0.0",
        "cidr": f"{ip_addr}/16",
        "mac": mac,
        "tap_iface": tap_iface,
        "bridge": FC_BRIDGE_NAME,
    }


def build_vm_machine_config(vcpu: int = 1, mem_mb: int = 256) -> Dict[str, Any]:
    """Build Firecracker /machine-config payload."""
    return {
        "vcpu_count": max(1, min(int(vcpu), 16)),
        "mem_size_mib": max(128, min(int(mem_mb), 32768)),
        "smt": False,
        "track_dirty_pages": False,
    }


def build_vm_boot_source(ip_addr: str, gateway: str = "172.26.0.1") -> Dict[str, Any]:
    """Build Firecracker /boot-source payload with static kernel IP configuration."""
    boot_args = (
        f"console=ttyS0 reboot=k panic=1 pci=off "
        f"ip={ip_addr}::{gateway}:255.255.0.0::eth0:off"
    )
    return {
        "kernel_image_path": FC_KERNEL_PATH,
        "boot_args": boot_args,
    }


def build_vm_drive_payload(
    drive_id: str,
    path_on_host: str,
    is_root_device: bool = False,
    is_read_only: bool = False,
    iops_limit: int = 0,
) -> Dict[str, Any]:
    """Build Firecracker /drives/<drive_id> payload with optional IOPS rate limiter."""
    payload: Dict[str, Any] = {
        "drive_id": drive_id,
        "path_on_host": path_on_host,
        "is_root_device": is_root_device,
        "is_read_only": is_read_only,
    }
    if iops_limit > 0:
        payload["rate_limiter"] = {
            "ops": {"size": int(iops_limit), "refill_time": 1000}
        }
    return payload


def build_vm_network_payload(tap_iface: str, mac_addr: str) -> Dict[str, Any]:
    """Build Firecracker /network-interfaces/eth0 payload."""
    return {
        "iface_id": "eth0",
        "guest_mac": mac_addr,
        "host_dev_name": tap_iface,
    }


async def fc_socket_request(
    socket_path: str,
    method: str,
    path: str,
    body: Optional[Dict[str, Any]] = None,
    timeout: float = 5.0,
) -> Tuple[int, Dict[str, Any]]:
    """
    Send a lightweight HTTP/1.1 request over a Firecracker Unix domain socket.
    Returns (status_code, parsed_json_or_raw_dict).
    """
    if not os.path.exists(socket_path):
        raise FileNotFoundError(f"Firecracker socket not found: {socket_path}")

    payload_bytes = json.dumps(body).encode("utf-8") if body is not None else b""
    headers = [
        f"{method.upper()} {path} HTTP/1.1",
        "Host: localhost",
        "Accept: application/json",
        "Connection: close",
    ]
    if body is not None:
        headers.append("Content-Type: application/json")
        headers.append(f"Content-Length: {len(payload_bytes)}")

    raw_req = ("\r\n".join(headers) + "\r\n\r\n").encode("utf-8") + payload_bytes

    reader, writer = await asyncio.wait_for(
        asyncio.open_unix_connection(socket_path),
        timeout=timeout,
    )
    try:
        writer.write(raw_req)
        await writer.drain()
        raw_resp = await asyncio.wait_for(reader.read(65536), timeout=timeout)
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass

    text = raw_resp.decode("utf-8", errors="replace")
    head, _, resp_body = text.partition("\r\n\r\n")
    status_line = head.splitlines()[0] if head else "HTTP/1.1 500"
    parts = status_line.split(" ", 2)
    status_code = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 500

    parsed: Dict[str, Any] = {}
    if resp_body.strip():
        try:
            parsed = json.loads(resp_body)
        except json.JSONDecodeError:
            parsed = {"raw": resp_body.strip()}
    return status_code, parsed


async def _run_fc_ctl(*args: str) -> Dict[str, Any]:
    """Execute scripts/fc_vm_ctl.sh with root/sudo if available."""
    script_path = FC_CTL_SCRIPT
    if not os.path.isfile(script_path):
        local_cand = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
            "scripts",
            "fc_vm_ctl.sh",
        )
        script_path = local_cand

    if os.name == "nt" or not os.path.isfile(script_path):
        return {
            "status": "dev_mock",
            "message": "fc_vm_ctl.sh khong kha dung tren moi truong dev nay",
            "args": list(args),
        }

    cmd = ["bash", script_path, *args]
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        cmd = ["sudo", "-n", *cmd]

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    out_str = stdout.decode("utf-8", errors="replace").strip()
    err_str = stderr.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        return {
            "status": "error",
            "returncode": proc.returncode,
            "message": err_str or out_str or f"fc_vm_ctl exited with {proc.returncode}",
        }
    for line in reversed(out_str.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                pass
    return {"status": "ok", "message": out_str}


async def provision_and_start_vm(vm: Dict[str, Any]) -> Dict[str, Any]:
    """
    Create host TAP/disk artifacts, boot Firecracker process, configure via UDS,
    and trigger InstanceStart. Falls back gracefully if KVM is unavailable.
    """
    caps = get_hypervisor_capabilities()
    if not caps["ready"]:
        return {
            "status": "fallback",
            "effective_mode": "standard",
            "message": f"KVM/Firecracker chua san sang ({caps['fallback_reason']}). Da fallback ve Cgroups v2.",
        }

    vm_uuid = sanitize_vm_uuid(vm["vm_uuid"])
    tap_iface = vm["tap_iface"]
    ip_addr = vm["ip_addr"]
    mac_addr = vm.get("mac_addr") or allocate_vm_network(int(vm["id"]))["mac"]
    vcpu = int(vm.get("vcpu") or 1)
    mem_mb = int(vm.get("mem_mb") or 256)
    disk_mb = int(vm.get("disk_mb") or 2048)
    socket_path = vm.get("socket_path") or f"{FC_RUN_DIR}/{vm_uuid}.sock"

    prep = await _run_fc_ctl(
        "prepare",
        vm_uuid,
        tap_iface,
        ip_addr,
        str(disk_mb),
        socket_path,
        str(vm.get("document_root") or ""),
    )
    if prep.get("status") == "error":
        return prep

    # Wait briefly for Firecracker API socket to appear
    for _ in range(20):
        if os.path.exists(socket_path):
            break
        await asyncio.sleep(0.1)

    if not os.path.exists(socket_path):
        return {"status": "error", "message": f"Firecracker socket timeout: {socket_path}"}

    rootfs_vm = f"{FC_VM_DATA_DIR}/{vm_uuid}/rootfs.ext4"
    data_vm = f"{FC_VM_DATA_DIR}/{vm_uuid}/data.ext4"

    steps = [
        ("PUT", "/machine-config", build_vm_machine_config(vcpu, mem_mb)),
        ("PUT", "/boot-source", build_vm_boot_source(ip_addr)),
        ("PUT", "/drives/rootfs", build_vm_drive_payload("rootfs", rootfs_vm, is_root_device=True, is_read_only=False)),
        ("PUT", "/drives/data", build_vm_drive_payload("data", data_vm, is_root_device=False, is_read_only=False, iops_limit=2000)),
        ("PUT", "/network-interfaces/eth0", build_vm_network_payload(tap_iface, mac_addr)),
        ("PUT", "/actions", {"action_type": "InstanceStart"}),
    ]
    for method, endpoint, payload in steps:
        code, resp = await fc_socket_request(socket_path, method, endpoint, payload)
        if code >= 400:
            return {
                "status": "error",
                "message": f"Firecracker API {endpoint} failed ({code}): {resp}",
            }

    if vm.get("domain_name"):
        await _run_fc_ctl(
            "proxy-vhost",
            vm_uuid,
            str(vm["domain_name"]),
            ip_addr,
            str(vm.get("app_port") or 8080),
        )

    return {"status": "ok", "message": f"MicroVM {vm_uuid} da khoi dong tai {ip_addr}"}


async def stop_vm(vm: Dict[str, Any]) -> Dict[str, Any]:
    """Gracefully stop a running microVM via SendCtrlAltDel, then cleanup process."""
    vm_uuid = sanitize_vm_uuid(vm["vm_uuid"])
    if vm.get("domain_name"):
        await _run_fc_ctl("unproxy-vhost", vm_uuid, str(vm["domain_name"]))
    socket_path = vm.get("socket_path") or f"{FC_RUN_DIR}/{vm_uuid}.sock"
    if os.path.exists(socket_path):
        try:
            await fc_socket_request(socket_path, "PUT", "/actions", {"action_type": "SendCtrlAltDel"})
            await asyncio.sleep(1.0)
        except Exception as exc:
            logger.debug("SendCtrlAltDel ignored for %s: %s", vm_uuid, exc)
    return await _run_fc_ctl("stop", vm_uuid, vm.get("tap_iface", ""))


async def delete_vm_artifacts(vm: Dict[str, Any]) -> Dict[str, Any]:
    """Stop microVM and remove its TAP interface, socket, and VM disk directory."""
    vm_uuid = sanitize_vm_uuid(vm["vm_uuid"])
    if vm.get("domain_name"):
        await _run_fc_ctl("unproxy-vhost", vm_uuid, str(vm["domain_name"]))
    return await _run_fc_ctl("destroy", vm_uuid, vm.get("tap_iface", ""), vm.get("ip_addr", ""))


async def get_vm_instance_info(socket_path: str) -> Dict[str, Any]:
    """Query Firecracker GET / for live instance state."""
    if not os.path.exists(socket_path):
        return {"state": "Stopped", "reachable": False}
    try:
        code, data = await fc_socket_request(socket_path, "GET", "/")
        if code == 200:
            return {"state": data.get("state", "Running"), "reachable": True, "raw": data}
    except Exception:
        pass
    return {"state": "Unknown", "reachable": False}
