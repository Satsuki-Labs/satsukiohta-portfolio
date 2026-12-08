#!/usr/bin/env bash
# zram スワップ用のスクリプトと systemd ユニットを配置・有効化・起動する。
# 追加パッケージは入れず、vm.swappiness などのカーネル値も変更しない。sudo で実行する。
set -euo pipefail

if [[ "$(hostname -s 2>/dev/null || true)" != "portfolio-web" ]]; then
  echo "Error: hostname -s does not match portfolio-web. Aborting." >&2
  exit 1
fi

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: Run this script with sudo." >&2
  exit 1
fi

if ! modinfo zram >/dev/null 2>&1; then
  echo "Error: zram kernel module is not available. Stopping without installing packages." >&2
  exit 1
fi

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
SRC_SCRIPT="${SCRIPT_DIR}/portfolio-zram.sh"
SRC_SERVICE="${SCRIPT_DIR}/portfolio-zram.service"

if [[ ! -f "${SRC_SCRIPT}" || ! -f "${SRC_SERVICE}" ]]; then
  echo "Error: Required zram files are missing in ${SCRIPT_DIR}." >&2
  exit 1
fi

install -d -m 0755 /usr/local/sbin
install -m 0755 -o root -g root "${SRC_SCRIPT}" /usr/local/sbin/portfolio-zram.sh
install -m 0644 -o root -g root "${SRC_SERVICE}" /etc/systemd/system/portfolio-zram.service

systemctl daemon-reload
systemctl enable --now portfolio-zram.service

echo "=== swapon --show ==="
swapon --show
echo
echo "=== zramctl ==="
zramctl
