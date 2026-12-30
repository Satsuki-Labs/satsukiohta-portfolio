#!/usr/bin/env bash
# 本番 VM（portfolio-web）の rsyslog.service と syslog.socket を無効化・マスクして停止する（または --remove で元に戻す）。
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

mode="apply"
if [[ $# -eq 0 ]]; then
  mode="apply"
elif [[ $# -eq 1 && "$1" == "--remove" ]]; then
  mode="remove"
else
  printf 'Usage: %s [--remove]\n' "$0" >&2
  exit 2
fi

RSYSLOG_SERVICE="rsyslog.service"
SYSLOG_SOCKET="syslog.socket"
SYSLOG_ALIAS="/etc/systemd/system/syslog.service"
LOG_DIR="/var/log"

# 0. 前提を確認する（1 つでも満たさなければ何も変更せずに終了する）。
for cmd in systemctl pgrep logger journalctl cat grep sleep stat sort; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "Error: Required command not found: ${cmd}" >&2
    exit 1
  fi
done

# 状態の変数、戻すための関数、trap を、変更を始める前に用意する。
need_restore=0

get_unit_prop() {
  local prop="$1"
  local unit="$2"
  systemctl show -p "${prop}" --value "${unit}" 2>/dev/null || true
}

is_unit_stopped() {
  local active_state="$1"
  [[ "${active_state}" == "inactive" || "${active_state}" == "failed" ]]
}

is_already_off() {
  local r_file r_active s_file s_active
  r_file="$(get_unit_prop UnitFileState "${RSYSLOG_SERVICE}")"
  r_active="$(get_unit_prop ActiveState "${RSYSLOG_SERVICE}")"
  s_file="$(get_unit_prop UnitFileState "${SYSLOG_SOCKET}")"
  s_active="$(get_unit_prop ActiveState "${SYSLOG_SOCKET}")"

  [[ "${r_file}" == "masked" && "${s_file}" == "masked" ]] \
    && is_unit_stopped "${r_active}" \
    && is_unit_stopped "${s_active}" \
    && [[ ! -e "${SYSLOG_ALIAS}" && ! -L "${SYSLOG_ALIAS}" ]]
}

restore_rsyslog() {
  local best_effort="${1:-0}"
  local rc=0

  if ! systemctl unmask "${RSYSLOG_SERVICE}"; then
    rc=1
    echo "Warning: ${RSYSLOG_SERVICE} の unmask に失敗しました。" >&2
    if [[ "${best_effort}" -ne 1 ]]; then
      return 1
    fi
  fi
  if ! systemctl unmask "${SYSLOG_SOCKET}"; then
    rc=1
    echo "Warning: ${SYSLOG_SOCKET} の unmask に失敗しました。" >&2
    if [[ "${best_effort}" -ne 1 ]]; then
      return 1
    fi
  fi
  if ! systemctl enable "${RSYSLOG_SERVICE}"; then
    rc=1
    echo "Warning: ${RSYSLOG_SERVICE} の enable に失敗しました。" >&2
    if [[ "${best_effort}" -ne 1 ]]; then
      return 1
    fi
  fi
  if ! systemctl start "${SYSLOG_SOCKET}"; then
    rc=1
    echo "Warning: ${SYSLOG_SOCKET} の start に失敗しました。" >&2
    if [[ "${best_effort}" -ne 1 ]]; then
      return 1
    fi
  fi
  if ! systemctl start "${RSYSLOG_SERVICE}"; then
    rc=1
    echo "Warning: ${RSYSLOG_SERVICE} の start に失敗しました。" >&2
    if [[ "${best_effort}" -ne 1 ]]; then
      return 1
    fi
  fi

  return "${rc}"
}

cleanup() {
  local rc=$?
  # SSH の切断で表示に失敗しても、復元を最後まで続ける。
  set +e
  trap '' INT TERM HUP PIPE
  if [[ "${need_restore}" -eq 1 ]]; then
    echo "--remove と同じ処理で rsyslog を元に戻します。" >&2
    restore_rsyslog 1
  fi
  if [[ "${rc}" -ne 0 ]]; then
    exit 1
  fi
}

on_signal() {
  trap '' PIPE
  echo "Error: 中断シグナルを受けたため終了します。" >&2 || true
  exit 1
}

trap cleanup EXIT
trap on_signal INT TERM HUP PIPE

ok_count=0
ng_count=0

report_ok() {
  ok_count=$((ok_count + 1))
  printf '[OK] %s: %s\n' "$1" "$2"
}

report_ng() {
  ng_count=$((ng_count + 1))
  printf '[NG] %s: %s\n' "$1" "$2"
}

check_journald_probe() {
  local tag="portfolio-rsyslog-off-check"
  local uuid=""
  local probe_msg=""
  local logger_rc=0
  local i found=0

  if [[ -r /proc/sys/kernel/random/uuid ]]; then
    uuid="$(cat /proc/sys/kernel/random/uuid 2>/dev/null || true)"
  fi
  if [[ -z "${uuid}" ]]; then
    uuid="$$-${RANDOM}"
  fi
  probe_msg="${tag}-${uuid}"

  logger -t "${tag}" -- "${probe_msg}" || logger_rc=$?
  if [[ "${logger_rc}" -ne 0 ]]; then
    report_ng "journald 書き込み確認" "logger の実行に失敗した (exit=${logger_rc})"
    return
  fi

  for ((i = 0; i <= 10; i++)); do
    if grep -Fqx -- "${probe_msg}" < <(journalctl -t "${tag}" --since "-1 min" --no-pager -o cat 2>/dev/null); then
      found=1
      break
    fi
    if (( i < 10 )); then
      sleep 1
    fi
  done

  if [[ "${found}" -eq 1 ]]; then
    report_ok "journald 書き込み確認" "logger で書いた 1 行を journalctl で読めた"
  else
    report_ng "journald 書き込み確認" "10 秒以内に journalctl で読めなかった"
  fi
}

list_old_logs() {
  local f size
  local -a candidates=()
  local -a old_logs=()
  local -a sorted_logs=()

  shopt -s nullglob
  candidates=(
    "${LOG_DIR}/"syslog*
    "${LOG_DIR}/"kern.log*
    "${LOG_DIR}/"auth.log*
    "${LOG_DIR}/"mail.log*
    "${LOG_DIR}/"mail.err*
    "${LOG_DIR}/"user.log*
    "${LOG_DIR}/"cron.log*
    "${LOG_DIR}/"ufw.log*
  )
  shopt -u nullglob

  for f in "${candidates[@]}"; do
    if [[ -f "${f}" && ! -L "${f}" ]]; then
      old_logs+=("${f}")
    fi
  done

  echo
  echo "=== 残っている rsyslog のログファイル ==="
  if (( ${#old_logs[@]} == 0 )); then
    echo "なし"
    return
  fi

  mapfile -d '' -t sorted_logs < <(printf '%s\0' "${old_logs[@]}" | LC_ALL=C sort -zu)
  for f in "${sorted_logs[@]}"; do
    if size="$(stat -c %s -- "${f}" 2>/dev/null)"; then
      printf '%s (%s bytes)\n' "${f}" "${size}"
    else
      printf '%s (サイズ取得不可)\n' "${f}"
    fi
  done
}

if [[ "${mode}" == "apply" ]]; then
  echo "=== rsyslog の停止 ==="
  if is_already_off; then
    echo "すでに ${RSYSLOG_SERVICE} と ${SYSLOG_SOCKET} は masked で停止しており、${SYSLOG_ALIAS} もないため、変更は行いません。"
  else
    need_restore=1
    systemctl disable --now "${RSYSLOG_SERVICE}" "${SYSLOG_SOCKET}"
    systemctl mask "${RSYSLOG_SERVICE}" "${SYSLOG_SOCKET}"
    need_restore=0
  fi
  echo

  echo "=== 停止結果の確認 ==="

  for unit in "${RSYSLOG_SERVICE}" "${SYSLOG_SOCKET}"; do
    unit_file_state="$(get_unit_prop UnitFileState "${unit}")"
    active_state="$(get_unit_prop ActiveState "${unit}")"
    if [[ "${unit_file_state}" == "masked" ]] && is_unit_stopped "${active_state}"; then
      report_ok "${unit}" "UnitFileState=${unit_file_state}, ActiveState=${active_state}"
    else
      report_ng "${unit}" "期待値=masked/(inactive|failed), 実際=UnitFileState=${unit_file_state:-不明}, ActiveState=${active_state:-不明}"
    fi
  done

  pgrep_rc=0
  pgrep -x rsyslogd >/dev/null 2>&1 || pgrep_rc=$?
  if [[ "${pgrep_rc}" -eq 1 ]]; then
    report_ok "rsyslogd プロセス" "なし"
  elif [[ "${pgrep_rc}" -eq 0 ]]; then
    report_ng "rsyslogd プロセス" "動作中"
  else
    report_ng "rsyslogd プロセス" "pgrep の実行に失敗した (exit=${pgrep_rc})"
  fi

  if [[ ! -e "${SYSLOG_ALIAS}" && ! -L "${SYSLOG_ALIAS}" ]]; then
    report_ok "${SYSLOG_ALIAS}" "なし"
  else
    report_ng "${SYSLOG_ALIAS}" "残っている"
  fi

  check_journald_probe
  list_old_logs
else
  echo "=== rsyslog の復元 ==="
  restore_rsyslog 0
  echo

  echo "=== 復元結果の確認 ==="

  r_file="$(get_unit_prop UnitFileState "${RSYSLOG_SERVICE}")"
  r_active="$(get_unit_prop ActiveState "${RSYSLOG_SERVICE}")"
  if [[ "${r_file}" == "enabled" && "${r_active}" == "active" ]]; then
    report_ok "${RSYSLOG_SERVICE}" "UnitFileState=${r_file}, ActiveState=${r_active}"
  else
    report_ng "${RSYSLOG_SERVICE}" "期待値=enabled/active, 実際=UnitFileState=${r_file:-不明}, ActiveState=${r_active:-不明}"
  fi

  s_active="$(get_unit_prop ActiveState "${SYSLOG_SOCKET}")"
  if [[ "${s_active}" == "active" ]]; then
    report_ok "${SYSLOG_SOCKET}" "ActiveState=${s_active}"
  else
    report_ng "${SYSLOG_SOCKET}" "期待値=active, 実際=ActiveState=${s_active:-不明}"
  fi

  if [[ -L "${SYSLOG_ALIAS}" && -e "${SYSLOG_ALIAS}" ]]; then
    report_ok "${SYSLOG_ALIAS}" "リンク先のあるシンボリックリンクとして存在"
  elif [[ -L "${SYSLOG_ALIAS}" ]]; then
    report_ng "${SYSLOG_ALIAS}" "リンク先が存在しない（壊れたリンク）"
  elif [[ -e "${SYSLOG_ALIAS}" ]]; then
    report_ng "${SYSLOG_ALIAS}" "シンボリックリンクではない"
  else
    report_ng "${SYSLOG_ALIAS}" "存在しない"
  fi

  check_journald_probe
fi

echo
echo "=== 確認結果 ==="
printf 'OK: %d / NG: %d\n' "${ok_count}" "${ng_count}"
if (( ng_count > 0 )); then
  exit 1
fi
