#!/usr/bin/env bash
# VM の ipset（cloudflare-v6）から Nginx の set_real_ip_from 設定を生成する。
# 単体実行時は生成 → nginx -t → systemctl reload nginx を行い、nginx -t が失敗したら元に戻す。
# --no-reload を付けた場合は生成だけを行う（apply-nginx.sh から呼ぶ用途）。sudo で実行する。
set -euo pipefail

if [[ "$(hostname -s 2>/dev/null || true)" != "portfolio-web" ]]; then
  echo "Error: hostname -s does not match portfolio-web. Aborting." >&2
  exit 1
fi

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: Run this script with sudo." >&2
  exit 1
fi

no_reload=0
if [[ $# -eq 0 ]]; then
  no_reload=0
elif [[ $# -eq 1 && "$1" == "--no-reload" ]]; then
  no_reload=1
else
  printf 'Usage: %s [--no-reload]\n' "$0" >&2
  exit 2
fi

SET_NAME="cloudflare-v6"
TARGET_DIR="/etc/nginx/portfolio"
TARGET_FILE="${TARGET_DIR}/cloudflare-realip.conf"

if ! command -v ipset >/dev/null 2>&1; then
  echo "Error: Required command not found: ipset" >&2
  exit 1
fi

if [[ "${no_reload}" -eq 0 ]]; then
  for cmd in nginx systemctl; do
    if ! command -v "${cmd}" >/dev/null 2>&1; then
      echo "Error: Required command not found: ${cmd}" >&2
      exit 1
    fi
  done
fi

if ! ipset_save_out="$(ipset list "${SET_NAME}" -output save 2>/dev/null)"; then
  echo "Error: ipset ${SET_NAME} が見つかりません。何も変更せずに終了します。" >&2
  exit 1
fi

cidrs_text="$(awk -v set_name="${SET_NAME}" '
  $1 == "add" && $2 == set_name && NF >= 3 {
    print $3
  }
' <<< "${ipset_save_out}" | LC_ALL=C sort -u)"

if [[ -z "${cidrs_text}" ]]; then
  echo "Error: ipset ${SET_NAME} に範囲が1つもありません。何も変更せずに終了します。" >&2
  exit 1
fi

mapfile -t cidrs <<< "${cidrs_text}"
valid_cidrs=()
for cidr in "${cidrs[@]}"; do
  [[ -n "${cidr}" ]] || continue
  if [[ ! "${cidr}" =~ ^[0-9a-fA-F:]+/[0-9]+$ ]]; then
    echo "Error: ipset ${SET_NAME} に想定外のエントリが含まれています: ${cidr}" >&2
    exit 1
  fi
  valid_cidrs+=("${cidr}")
done

if (( ${#valid_cidrs[@]} == 0 )); then
  echo "Error: ipset ${SET_NAME} に有効な範囲が1つもありません。何も変更せずに終了します。" >&2
  exit 1
fi

tmp_dir="$(mktemp -d)"
cleanup() {
  rm -rf -- "${tmp_dir}"
}
trap cleanup EXIT

new_file="${tmp_dir}/cloudflare-realip.conf"
{
  echo "# このファイルは make-realip-conf.sh が ipset（${SET_NAME}）から生成したため、手で編集しないこと。"
  echo "# Cloudflare の範囲が変わったときは、ipset を入れ替えた後に make-realip-conf.sh を実行する。"
  echo
  for cidr in "${valid_cidrs[@]}"; do
    printf 'set_real_ip_from %s;\n' "${cidr}"
  done
  echo
  echo "real_ip_header CF-Connecting-IP;"
} > "${new_file}"

had_prev=0
prev_file="${tmp_dir}/prev.conf"
if [[ -f "${TARGET_FILE}" ]]; then
  had_prev=1
  cp -a -- "${TARGET_FILE}" "${prev_file}"
fi

restore_prev() {
  if [[ "${had_prev}" -eq 1 ]]; then
    install -m 0644 -o root -g root "${prev_file}" "${TARGET_FILE}"
  else
    rm -f -- "${TARGET_FILE}"
  fi
}

install -d -m 0755 -o root -g root "${TARGET_DIR}"
install -m 0644 -o root -g root "${new_file}" "${TARGET_FILE}"

if [[ "${no_reload}" -eq 1 ]]; then
  printf '%s を生成しました（%d 件、--no-reload）。\n' "${TARGET_FILE}" "${#valid_cidrs[@]}"
  exit 0
fi

if ! nginx -t; then
  echo "Error: nginx -t に失敗したため、${TARGET_FILE} を直前の状態に戻します。" >&2
  restore_prev
  exit 1
fi

if ! systemctl reload nginx; then
  echo "Error: systemctl reload nginx に失敗しました。" >&2
  exit 1
fi

printf '%s を更新し、nginx を読み直しました（%d 件）。\n' "${TARGET_FILE}" "${#valid_cidrs[@]}"
