#!/usr/bin/env bash
# ==============================================================================
# PressPanel: fc_vm_ctl.sh - Quan ly vong doi TAP/Disk/Process cua Firecracker VM
# Cu phap:
#   fc_vm_ctl.sh prepare <vm_uuid> <tap_iface> <ip_addr> <disk_mb> <socket_path>
#   fc_vm_ctl.sh stop <vm_uuid> <tap_iface>
#   fc_vm_ctl.sh destroy <vm_uuid> <tap_iface> <ip_addr>
# ==============================================================================

set -uo pipefail

ACTION="${1:-}"
VM_UUID="${2:-}"
TAP_IFACE="${3:-}"
IP_ADDR="${4:-}"
DISK_MB="${5:-2048}"
SOCKET_PATH="${6:-/run/presspanel/fc/${VM_UUID}.sock}"

FC_BASE_DIR="/var/lib/presspanel/fc"
FC_VM_DIR="/var/lib/presspanel/vms/${VM_UUID}"
FC_RUN_DIR="/run/presspanel/fc"
BRIDGE_NAME="pp-fc0"
PID_FILE="${FC_RUN_DIR}/${VM_UUID}.pid"
LOG_FILE="${FC_RUN_DIR}/${VM_UUID}.log"

if [ -z "$VM_UUID" ] || [[ ! "$VM_UUID" =~ ^[a-z0-9][a-z0-9_-]{2,31}$ ]]; then
    echo '{"status":"error","message":"Invalid vm_uuid"}'
    exit 1
fi

prepare_vm() {
    if [ ! -c /dev/kvm ]; then
        echo '{"status":"error","message":"/dev/kvm khong ton tai tren he thong"}'
        exit 1
    fi

    local fc_bin
    fc_bin="$(command -v firecracker || echo /usr/local/bin/firecracker)"
    if [ ! -x "$fc_bin" ]; then
        echo '{"status":"error","message":"Khong tim thay binary firecracker"}'
        exit 1
    fi

    if [ ! -f "${FC_BASE_DIR}/rootfs.ext4" ]; then
        echo '{"status":"error","message":"Chua co base rootfs.ext4"}'
        exit 1
    fi

    mkdir -p "$FC_VM_DIR" "$FC_RUN_DIR"

    # CoW clone rootfs neu chua co
    if [ ! -f "${FC_VM_DIR}/rootfs.ext4" ]; then
        cp --reflink=auto "${FC_BASE_DIR}/rootfs.ext4" "${FC_VM_DIR}/rootfs.ext4"
    fi

    # Tao sparse data disk neu chua co
    if [ ! -f "${FC_VM_DIR}/data.ext4" ]; then
        truncate -s "${DISK_MB}M" "${FC_VM_DIR}/data.ext4"
        mkfs.ext4 -q -F "${FC_VM_DIR}/data.ext4"
    fi

    # Dam bao bridge ton tai
    if ! ip link show "$BRIDGE_NAME" >/dev/null 2>&1; then
        ip link add name "$BRIDGE_NAME" type bridge
        ip addr add 172.26.0.1/16 dev "$BRIDGE_NAME"
        ip link set "$BRIDGE_NAME" up
    fi

    # Tao TAP interface va gan vao bridge
    if [ -n "$TAP_IFACE" ]; then
        if ! ip link show "$TAP_IFACE" >/dev/null 2>&1; then
            ip tuntap add dev "$TAP_IFACE" mode tap
        fi
        ip link set "$TAP_IFACE" master "$BRIDGE_NAME"
        ip link set "$TAP_IFACE" up
    fi

    # Don socket cu neu con sot
    rm -f "$SOCKET_PATH"

    # Khoi chay Firecracker process o che do background
    nohup "$fc_bin" --api-sock "$SOCKET_PATH" >"$LOG_FILE" 2>&1 &
    local fc_pid=$!
    echo "$fc_pid" > "$PID_FILE"

    # Doi socket xuat hien va cap quyen cho user presspanel ket noi API socket
    for _ in $(seq 1 20); do
        if [ -S "$SOCKET_PATH" ]; then
            break
        fi
        sleep 0.1
    done
    if [ -S "$SOCKET_PATH" ]; then
        if id presspanel >/dev/null 2>&1; then
            chown presspanel:presspanel "$SOCKET_PATH" 2>/dev/null || true
        fi
        chmod 0660 "$SOCKET_PATH" 2>/dev/null || true
    fi

    echo "{\"status\":\"ok\",\"pid\":${fc_pid},\"socket\":\"${SOCKET_PATH}\"}"
}

stop_vm() {
    if [ -f "$PID_FILE" ]; then
        local pid
        pid="$(cat "$PID_FILE" 2>/dev/null || true)"
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            kill "$pid" 2>/dev/null || true
            sleep 0.5
            kill -9 "$pid" 2>/dev/null || true
        fi
        rm -f "$PID_FILE"
    fi
    rm -f "$SOCKET_PATH"
    if [ -n "$TAP_IFACE" ] && ip link show "$TAP_IFACE" >/dev/null 2>&1; then
        ip link set "$TAP_IFACE" down 2>/dev/null || true
        ip link del "$TAP_IFACE" 2>/dev/null || true
    fi
    echo '{"status":"ok","message":"MicroVM stopped"}'
}

destroy_vm() {
    stop_vm >/dev/null 2>&1 || true
    rm -rf "$FC_VM_DIR" "$LOG_FILE"
    echo '{"status":"ok","message":"MicroVM destroyed"}'
}

case "$ACTION" in
    prepare) prepare_vm ;;
    stop) stop_vm ;;
    destroy) destroy_vm ;;
    *)
        echo '{"status":"error","message":"Action khong hop le (prepare|stop|destroy)"}'
        exit 1
        ;;
esac
