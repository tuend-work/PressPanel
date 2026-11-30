#!/bin/bash
set -e

ACTION="${1:-install}"

case "$ACTION" in
  install)
    echo "==> [Rclone] Checking prerequisites (curl, unzip)..."
    if ! command -v curl >/dev/null 2>&1 || ! command -v unzip >/dev/null 2>&1; then
      if command -v apt-get >/dev/null 2>&1; then
        DEBIAN_FRONTEND=noninteractive apt-get install -y curl unzip ca-certificates >/dev/null 2>&1 || true
      elif command -v dnf >/dev/null 2>&1; then
        dnf install -y curl unzip ca-certificates >/dev/null 2>&1 || true
      elif command -v yum >/dev/null 2>&1; then
        yum install -y curl unzip ca-certificates >/dev/null 2>&1 || true
      fi
    fi

    echo "==> [Rclone] Installing official rclone binary..."
    if curl -fsSL https://rclone.org/install.sh | bash; then
      echo "==> [Rclone] Installed via official installer."
    else
      echo "==> [Rclone] Official installer failed, falling back to OS package manager..."
      if command -v apt-get >/dev/null 2>&1; then
        DEBIAN_FRONTEND=noninteractive apt-get update -y >/dev/null 2>&1 || true
        DEBIAN_FRONTEND=noninteractive apt-get install -y rclone
      elif command -v dnf >/dev/null 2>&1; then
        dnf install -y rclone
      elif command -v yum >/dev/null 2>&1; then
        yum install -y rclone
      else
        echo "[ERROR] Cannot install rclone automatically." >&2
        exit 1
      fi
    fi

    if command -v rclone >/dev/null 2>&1; then
      echo "==> [Rclone] Version: $(rclone version | head -n 1)"
    else
      echo "[ERROR] rclone binary not found after installation." >&2
      exit 1
    fi
    ;;

  remove|uninstall)
    echo "==> [Rclone] Removing rclone..."
    rm -f /usr/bin/rclone /usr/local/bin/rclone
    if command -v apt-get >/dev/null 2>&1; then
      DEBIAN_FRONTEND=noninteractive apt-get remove -y rclone >/dev/null 2>&1 || true
    elif command -v dnf >/dev/null 2>&1; then
      dnf remove -y rclone >/dev/null 2>&1 || true
    fi
    echo "==> [Rclone] Removed successfully."
    ;;

  *)
    echo "Usage: $0 {install|remove}" >&2
    exit 1
    ;;
esac
