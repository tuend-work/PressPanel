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
DOC_ROOT="${7:-}"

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

    # Dong bo ma nguon website tu host DOC_ROOT vao data.ext4 neu co
    if [ -n "$DOC_ROOT" ] && [ -d "$DOC_ROOT" ]; then
        local data_mnt="/mnt/fc_data_${VM_UUID}"
        mkdir -p "$data_mnt"
        if mount -o loop "${FC_VM_DIR}/data.ext4" "$data_mnt" 2>/dev/null; then
            mkdir -p "${data_mnt}/public_html"
            if command -v rsync >/dev/null 2>&1; then
                rsync -a --delete "${DOC_ROOT%/}/" "${data_mnt}/public_html/" || true
            else
                cp -a "${DOC_ROOT%/}/." "${data_mnt}/public_html/" || true
            fi
            chown -R 33:33 "${data_mnt}/public_html" 2>/dev/null || true
            sync
            umount "$data_mnt" 2>/dev/null || true
        fi
        rmdir "$data_mnt" 2>/dev/null || true
    fi

    # Don tien trinh cu neu con sot
    if [ -f "$PID_FILE" ]; then
        local old_pid
        old_pid="$(cat "$PID_FILE" 2>/dev/null || true)"
        if [ -n "$old_pid" ] && kill -0 "$old_pid" 2>/dev/null; then
            kill -9 "$old_pid" 2>/dev/null || true
        fi
        rm -f "$PID_FILE"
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

    # Khoi chay Firecracker trong transient systemd service rieng de khong bi kill khi restart presspanel.service
    if command -v systemd-run >/dev/null 2>&1; then
        systemctl reset-failed "presspanel-fc-${VM_UUID}.service" 2>/dev/null || true
        systemd-run --quiet --unit="presspanel-fc-${VM_UUID}" --service-type=simple --slice=presspanel-fc.slice \
            -p "StandardOutput=append:${LOG_FILE}" -p "StandardError=append:${LOG_FILE}" \
            "$fc_bin" --api-sock "$SOCKET_PATH"
        local fc_pid
        fc_pid="$(systemctl show -p MainPID --value "presspanel-fc-${VM_UUID}.service" 2>/dev/null || echo 0)"
        echo "$fc_pid" > "$PID_FILE"
    else
        nohup "$fc_bin" --api-sock "$SOCKET_PATH" >"$LOG_FILE" 2>&1 &
        local fc_pid=$!
        echo "$fc_pid" > "$PID_FILE"
    fi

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
    if command -v systemctl >/dev/null 2>&1; then
        systemctl stop "presspanel-fc-${VM_UUID}.service" 2>/dev/null || true
    fi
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

proxy_vhost() {
    local domain="${3:-}"
    local vm_ip="${4:-}"
    local vm_port="${5:-8080}"
    if [ -z "$domain" ] || [ -z "$vm_ip" ]; then
        echo '{"status":"error","message":"Missing domain or vm_ip"}'
        exit 1
    fi
    local vh_conf="/usr/local/lsws/conf/vhosts/${domain}/vhconf.conf"
    if [ -f "$vh_conf" ]; then
        [ -f "${vh_conf}.pre_fc" ] || cp -a "$vh_conf" "${vh_conf}.pre_fc"
        python3 - "$vh_conf" "$vm_ip" "$vm_port" <<'PYEOF'
import sys, re
path, ip, port = sys.argv[1], sys.argv[2], sys.argv[3]
with open(path, "r", encoding="utf-8") as f:
    txt = f.read()
# Remove any previous fc_vm_backend block
txt = re.sub(r"\n?# BEGIN_FC_PROXY[\s\S]*?# END_FC_PROXY\n?", "\n", txt)
block = f"""
# BEGIN_FC_PROXY
extprocessor fc_vm_backend {{
  type                    proxy
  address                 {ip}:{port}
  maxConns                100
  pcKeepAliveTimeout      60
  initTimeout             60
  retryTimeout            0
  respBuffer              0
}}

context / {{
  type                    proxy
  handler                 fc_vm_backend
  addDefaultCharset       off
}}
# END_FC_PROXY
"""
with open(path, "w", encoding="utf-8") as f:
    f.write(txt.rstrip() + "\n" + block)
PYEOF
        systemctl reload lsws 2>/dev/null || /usr/local/lsws/bin/lswsctrl reload 2>/dev/null || true
    fi
    echo "{\"status\":\"ok\",\"message\":\"OLS proxied ${domain} -> ${vm_ip}:${vm_port}\"}"
}

unproxy_vhost() {
    local domain="${3:-}"
    if [ -z "$domain" ]; then
        echo '{"status":"ok"}'
        return
    fi
    local vh_conf="/usr/local/lsws/conf/vhosts/${domain}/vhconf.conf"
    if [ -f "${vh_conf}.pre_fc" ]; then
        mv -f "${vh_conf}.pre_fc" "$vh_conf"
        systemctl reload lsws 2>/dev/null || /usr/local/lsws/bin/lswsctrl reload 2>/dev/null || true
    elif [ -f "$vh_conf" ]; then
        python3 - "$vh_conf" <<'PYEOF'
import sys, re
path = sys.argv[1]
with open(path, "r", encoding="utf-8") as f:
    txt = f.read()
txt = re.sub(r"\n?# BEGIN_FC_PROXY[\s\S]*?# END_FC_PROXY\n?", "\n", txt)
with open(path, "w", encoding="utf-8") as f:
    f.write(txt)
PYEOF
        systemctl reload lsws 2>/dev/null || /usr/local/lsws/bin/lswsctrl reload 2>/dev/null || true
    fi
    echo "{\"status\":\"ok\",\"message\":\"OLS restored ${domain}\"}"
}

case "$ACTION" in
    prepare) prepare_vm ;;
    stop) stop_vm ;;
    destroy) destroy_vm ;;
    proxy-vhost) proxy_vhost "$@" ;;
    unproxy-vhost) unproxy_vhost "$@" ;;
    *)
        echo '{"status":"error","message":"Action khong hop le (prepare|stop|destroy|proxy-vhost|unproxy-vhost)"}'
        exit 1
        ;;
esac
