#!/usr/bin/env bash
# ==============================================================================
# PressPanel: firecracker_setup.sh - Cai dat & kiem tra ha tang Firecracker microVM
# Ho tro: --check (chi kiem tra, khong thay doi he thong) | --install
# ==============================================================================

set -uo pipefail

MODE="${1:---check}"
FC_VERSION="v1.10.1"
FC_DIR="/var/lib/presspanel/fc"
FC_RUN_DIR="/run/presspanel/fc"
FC_VM_DIR="/var/lib/presspanel/vms"
BRIDGE_NAME="pp-fc0"
BRIDGE_CIDR="172.26.0.1/16"
SUBNET_CIDR="172.26.0.0/16"

ARCH="$(uname -m)"
case "$ARCH" in
    x86_64|amd64) FC_ARCH="x86_64" ;;
    aarch64|arm64) FC_ARCH="aarch64" ;;
    *)
        echo "[-] Kien truc CPU khong duoc ho tro: $ARCH"
        exit 1
        ;;
esac

check_status() {
    local kvm_ok=0 fc_ok=0 jailer_ok=0 kernel_ok=0 rootfs_ok=0 bridge_ok=0
    [ -c /dev/kvm ] && [ -r /dev/kvm ] && [ -w /dev/kvm ] && kvm_ok=1
    command -v firecracker >/dev/null 2>&1 && fc_ok=1
    command -v jailer >/dev/null 2>&1 && jailer_ok=1
    [ -f "$FC_DIR/vmlinux" ] && kernel_ok=1
    [ -f "$FC_DIR/rootfs.ext4" ] && rootfs_ok=1
    ip link show "$BRIDGE_NAME" >/dev/null 2>&1 && bridge_ok=1

    echo "{\"kvm_ok\":$kvm_ok,\"firecracker_bin\":$fc_ok,\"jailer_bin\":$jailer_ok,\"kernel_ready\":$kernel_ok,\"rootfs_ready\":$rootfs_ok,\"bridge_ready\":$bridge_ok}"
}

setup_bridge_network() {
    mkdir -p "$FC_DIR" "$FC_RUN_DIR" "$FC_VM_DIR"
    if ! ip link show "$BRIDGE_NAME" >/dev/null 2>&1; then
        ip link add name "$BRIDGE_NAME" type bridge
        ip addr add "$BRIDGE_CIDR" dev "$BRIDGE_NAME"
        ip link set "$BRIDGE_NAME" up
    fi

    # Bat IP forwarding cho microVM truy cap outbound qua NAT
    sysctl -w net.ipv4.ip_forward=1 >/dev/null 2>&1 || true

    local wan_if
    wan_if="$(ip route show default 2>/dev/null | awk '/default/ {print $5; exit}')"
    if [ -n "$wan_if" ] && command -v iptables >/dev/null 2>&1; then
        iptables -t nat -C POSTROUTING -s "$SUBNET_CIDR" -o "$wan_if" -j MASQUERADE 2>/dev/null || \
            iptables -t nat -A POSTROUTING -s "$SUBNET_CIDR" -o "$wan_if" -j MASQUERADE

        # Cach ly inter-VM: chan microVM giao tiep cheo voi nhau, chi cho phep qua host/WAN
        iptables -C FORWARD -i "$BRIDGE_NAME" -o "$BRIDGE_NAME" -j DROP 2>/dev/null || \
            iptables -I FORWARD 1 -i "$BRIDGE_NAME" -o "$BRIDGE_NAME" -j DROP
        iptables -C FORWARD -i "$BRIDGE_NAME" -o "$wan_if" -j ACCEPT 2>/dev/null || \
            iptables -A FORWARD -i "$BRIDGE_NAME" -o "$wan_if" -j ACCEPT
        iptables -C FORWARD -i "$wan_if" -o "$BRIDGE_NAME" -m state --state RELATED,ESTABLISHED -j ACCEPT 2>/dev/null || \
            iptables -A FORWARD -i "$wan_if" -o "$BRIDGE_NAME" -m state --state RELATED,ESTABLISHED -j ACCEPT
    fi
}

install_firecracker() {
    if [ "$(id -u)" -ne 0 ]; then
        echo "[-] Can quyen root de cai dat Firecracker."
        exit 1
    fi

    mkdir -p "$FC_DIR" "$FC_RUN_DIR" "$FC_VM_DIR"

    if ! command -v firecracker >/dev/null 2>&1; then
        local url="https://github.com/firecracker-microvm/firecracker/releases/download/${FC_VERSION}/firecracker-${FC_VERSION}-${FC_ARCH}.tgz"
        local tmp_tgz="/tmp/firecracker-${FC_VERSION}.tgz"
        echo "[+] Tai Firecracker ${FC_VERSION} (${FC_ARCH})..."
        curl -fsSL "$url" -o "$tmp_tgz"
        local tmp_dir="/tmp/fc_extract_$$"
        mkdir -p "$tmp_dir"
        tar -xzf "$tmp_tgz" -C "$tmp_dir"
        local rel_dir
        rel_dir="$(find "$tmp_dir" -maxdepth 2 -type d -name "release-*" | head -n 1)"
        if [ -n "$rel_dir" ]; then
            install -m 0755 "${rel_dir}/firecracker-${FC_VERSION}-${FC_ARCH}" /usr/local/bin/firecracker
            install -m 0755 "${rel_dir}/jailer-${FC_VERSION}-${FC_ARCH}" /usr/local/bin/jailer
        fi
        rm -rf "$tmp_tgz" "$tmp_dir"
    fi

    setup_bridge_network
    echo "[+] Hoan tat thiet lap Firecracker & bridge ${BRIDGE_NAME}."
    check_status
}

case "$MODE" in
    --check) check_status ;;
    --install) install_firecracker ;;
    --network) setup_bridge_network ;;
    *)
        echo "Su dung: $0 [--check|--install|--network]"
        exit 1
        ;;
esac
