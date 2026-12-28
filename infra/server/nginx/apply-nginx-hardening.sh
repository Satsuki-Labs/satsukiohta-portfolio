#!/usr/bin/env bash
# 本番 VM（portfolio-web）の nginx.service に systemd のハードニング設定（drop-in）を適用する。
# restart または reload に失敗したときは drop-in を動かす直前の状態に戻し、終了コード 1 で終わる。
# sudo で実行する。
set -euo pipefail

if [[ "$(hostname -s 2>/dev/null || true)" != "portfolio-web" ]]; then
  echo "Error: hostname -s does not match portfolio-web. Aborting." >&2
  exit 1
fi

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: Run this script with sudo." >&2
  exit 1
fi

if [[ $# -ne 0 ]]; then
  printf 'Usage: %s\n' "$0" >&2
  exit 2
fi

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
SRC_DROPIN="${SCRIPT_DIR}/portfolio-hardening.conf"
DROPIN_DIR="/etc/systemd/system/nginx.service.d"
DROPIN_FILE="${DROPIN_DIR}/portfolio-hardening.conf"

if ! command -v systemctl >/dev/null 2>&1; then
  echo "Error: Required command not found: systemctl" >&2
  exit 1
fi

if [[ ! -f "${SRC_DROPIN}" ]]; then
  echo "Error: 配置元の drop-in が見つかりません: ${SRC_DROPIN}" >&2
  exit 1
fi

work_dir="$(mktemp -d)"
trap 'rm -rf -- "${work_dir}"' EXIT
if [[ -f "${DROPIN_FILE}" ]]; then
  cp -p -- "${DROPIN_FILE}" "${work_dir}/portfolio-hardening.conf"
fi

# 前の drop-in があれば元に戻し、なければ削除する。
revert_dropin() {
  if [[ -f "${work_dir}/portfolio-hardening.conf" ]]; then
    install -m 0644 -o root -g root "${work_dir}/portfolio-hardening.conf" "${DROPIN_FILE}" || true
  else
    rm -f -- "${DROPIN_FILE}"
  fi
  rmdir --ignore-fail-on-non-empty "${DROPIN_DIR}" 2>/dev/null || true
  systemctl daemon-reload || true
  # 起動の失敗回数をリセットしてから起動する（StartLimitBurst に達して起動できなくなるのを防ぐ）。
  systemctl reset-failed nginx || true
  systemctl restart nginx || true
}

wait_nginx_active() {
  local state=""
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    state="$(systemctl is-active nginx.service 2>/dev/null || true)"
    if [[ "${state}" == "active" ]]; then
      return 0
    fi
    sleep 0.5
  done
  return 1
}

install -d -m 0755 -o root -g root "${DROPIN_DIR}"
install -m 0644 -o root -g root "${SRC_DROPIN}" "${DROPIN_FILE}"

reload_daemon_rc=0
systemctl daemon-reload || reload_daemon_rc=$?
if [[ "${reload_daemon_rc}" -ne 0 ]]; then
  printf '[NG] systemd daemon-reload: 失敗したため drop-in を元に戻します (exit=%d)\n' "${reload_daemon_rc}"
  revert_dropin
  exit 1
fi

restart_rc=0
systemctl restart nginx || restart_rc=$?
if [[ "${restart_rc}" -ne 0 ]] || ! wait_nginx_active; then
  state="$(systemctl is-active nginx.service 2>/dev/null || true)"
  printf '[NG] nginx restart: 起動に失敗したため drop-in を元に戻します (exit=%d, state=%s)\n' "${restart_rc}" "${state:-不明}"
  revert_dropin
  exit 1
fi
printf '[OK] nginx restart: 守りを適用して active であることを確認した\n'

reload_rc=0
systemctl reload nginx || reload_rc=$?
if [[ "${reload_rc}" -ne 0 ]] || ! wait_nginx_active; then
  state="$(systemctl is-active nginx.service 2>/dev/null || true)"
  printf '[NG] nginx reload: 読み直しに失敗したため drop-in を元に戻します (exit=%d, state=%s)\n' "${reload_rc}" "${state:-不明}"
  revert_dropin
  exit 1
fi
printf '[OK] nginx reload: 守りを適用した状態で設定の読み直しに成功した\n'

# systemd は drop-in の項目名の誤りを無視するため、有効になっている値を確認する。
settings="$(systemctl show nginx.service -p MemoryMax,MemorySwapMax,OOMPolicy,Restart,StartLimitBurst,StartLimitIntervalUSec 2>/dev/null | sort | paste -sd ' ' || true)"
expected="MemoryMax=100663296 MemorySwapMax=0 OOMPolicy=continue Restart=on-failure StartLimitBurst=5 StartLimitIntervalUSec=1min"
if [[ "${settings}" != "${expected}" ]]; then
  printf '[NG] nginx の設定値: 期待値=%s 実際=%s\n' "${expected}" "${settings:-不明}"
  exit 1
fi
printf '[OK] nginx の設定値: %s\n' "${settings}"
