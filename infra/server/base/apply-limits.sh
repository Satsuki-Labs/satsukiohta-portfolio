#!/usr/bin/env bash
# 本番 VM（portfolio-web）の journald の上限設定と tailscaled の OOM 保護 drop-in を適用または削除する。
# sudo で実行する。tailscaled は再起動せず、choom で動いているプロセスに反映する。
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

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

SRC_JOURNALD="${SCRIPT_DIR}/portfolio-journald.conf"
SRC_TAILSCALED="${SCRIPT_DIR}/portfolio-tailscaled-oom.conf"

JOURNALD_DIR="/etc/systemd/journald.conf.d"
JOURNALD_DST="${JOURNALD_DIR}/portfolio.conf"
TAILSCALED_SERVICE="tailscaled.service"
TAILSCALED_DROPIN_DIR="/etc/systemd/system/${TAILSCALED_SERVICE}.d"
TAILSCALED_DST="${TAILSCALED_DROPIN_DIR}/portfolio-oom.conf"
JOURNALD_SERVICE="systemd-journald.service"

EXPECTED_MAX_USE="1G"
EXPECTED_MAX_RETENTION="90day"
EXPECTED_MAX_FILE="1week"
EXPECTED_OOM_ADJUST="-900"

# 0. 前提を確認する（1 つでも満たさなければ何も変更せずに終了する）。
for cmd in install mv rm cp rmdir mktemp systemctl systemd-analyze logger journalctl awk cat sleep grep; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "Error: Required command not found: ${cmd}" >&2
    exit 1
  fi
done

tailscaled_active=0
tailscaled_state="$(systemctl is-active "${TAILSCALED_SERVICE}" 2>/dev/null || true)"
if [[ "${tailscaled_state}" == "active" ]]; then
  tailscaled_active=1
fi

if [[ "${mode}" == "apply" ]]; then
  if ! command -v choom >/dev/null 2>&1; then
    echo "Error: Required command not found: choom" >&2
    exit 1
  fi
  for src in "${SRC_JOURNALD}" "${SRC_TAILSCALED}"; do
    if [[ ! -f "${src}" || ! -r "${src}" ]]; then
      echo "Error: 配置元のファイルが見つからないか読めません: ${src}" >&2
      exit 1
    fi
  done
  if [[ "${tailscaled_active}" -ne 1 ]]; then
    echo "Error: ${TAILSCALED_SERVICE} が active ではありません。何も変えずに終了します。" >&2
    exit 1
  fi
else
  if [[ "${tailscaled_active}" -eq 1 ]] && ! command -v choom >/dev/null 2>&1; then
    echo "Error: Required command not found: choom" >&2
    exit 1
  fi
fi

initial_tailscaled_pid=""
if [[ "${tailscaled_active}" -eq 1 ]]; then
  initial_tailscaled_pid="$(systemctl show -p MainPID --value "${TAILSCALED_SERVICE}" 2>/dev/null || true)"
  if ! [[ "${initial_tailscaled_pid}" =~ ^[1-9][0-9]*$ ]]; then
    if [[ "${mode}" == "apply" ]]; then
      echo "Error: ${TAILSCALED_SERVICE} の MainPID を取得できません。何も変えずに終了します。" >&2
      exit 1
    fi
    initial_tailscaled_pid=""
  fi
fi

# 状態の変数、戻すための関数、trap を、変更を始める前に用意する。
tmp_dir=""
prev_journald_present=0
prev_journald_dir_present=0
prev_tailscaled_present=0
prev_tailscaled_dir_present=0
need_restore=0

apply_choom() {
  local oom_val="" pid=""
  oom_val="$(systemctl show -p OOMScoreAdjust --value "${TAILSCALED_SERVICE}" 2>/dev/null || true)"
  if ! [[ "${oom_val}" =~ ^-?[0-9]+$ ]]; then
    echo "Error: ${TAILSCALED_SERVICE} の OOMScoreAdjust を取得できません (${oom_val:-空})。" >&2
    return 1
  fi
  pid="$(systemctl show -p MainPID --value "${TAILSCALED_SERVICE}" 2>/dev/null || true)"
  if ! [[ "${pid}" =~ ^[1-9][0-9]*$ ]]; then
    echo "Error: ${TAILSCALED_SERVICE} の MainPID を取得できません (${pid:-空})。" >&2
    return 1
  fi
  choom -p "${pid}" -n "${oom_val}" >/dev/null
}

# 起動の失敗回数を先にリセットする。systemd-journald は 10 秒以内に 5 回を超えて再起動すると failed になり、
# ソケットも止まって、VM 全体のログが記録されなくなるため。
restart_journald() {
  systemctl reset-failed systemd-journald.service systemd-journald.socket systemd-journald-dev-log.socket >/dev/null 2>&1 || true
  systemctl restart systemd-journald.service
}

restore_file() {
  local backup="$1"
  local dst="$2"
  local dst_dir="${dst%/*}"
  local dst_base="${dst##*/}"
  local file_tmp=""
  file_tmp="$(mktemp "${dst_dir}/.${dst_base}.restore.XXXXXX")" || return 1
  if ! cp -a --remove-destination -- "${backup}" "${file_tmp}"; then
    rm -f -- "${file_tmp}" || true
    return 1
  fi
  if ! mv -f -- "${file_tmp}" "${dst}"; then
    rm -f -- "${file_tmp}" || true
    return 1
  fi
}

restore_prev() {
  if [[ "${prev_journald_present}" -eq 1 ]]; then
    restore_file "${tmp_dir}/prev-journald.conf" "${JOURNALD_DST}" || echo "Warning: ${JOURNALD_DST} の復元に失敗しました。" >&2
  else
    rm -f -- "${JOURNALD_DST}" || echo "Warning: ${JOURNALD_DST} の削除に失敗しました。" >&2
    if [[ "${prev_journald_dir_present}" -eq 0 ]]; then
      rmdir --ignore-fail-on-non-empty -- "${JOURNALD_DIR}" 2>/dev/null || true
    fi
  fi

  if [[ "${prev_tailscaled_present}" -eq 1 ]]; then
    restore_file "${tmp_dir}/prev-tailscaled-oom.conf" "${TAILSCALED_DST}" || echo "Warning: ${TAILSCALED_DST} の復元に失敗しました。" >&2
  else
    rm -f -- "${TAILSCALED_DST}" || echo "Warning: ${TAILSCALED_DST} の削除に失敗しました。" >&2
    if [[ "${prev_tailscaled_dir_present}" -eq 0 ]]; then
      rmdir --ignore-fail-on-non-empty -- "${TAILSCALED_DROPIN_DIR}" 2>/dev/null || true
    fi
  fi

  systemctl daemon-reload || echo "Warning: systemctl daemon-reload に失敗しました。" >&2
  restart_journald || echo "Warning: systemctl restart systemd-journald に失敗しました。" >&2
  if [[ "${tailscaled_active}" -eq 1 ]]; then
    apply_choom || echo "Warning: ${TAILSCALED_SERVICE} への choom 反映に失敗しました。" >&2
  fi
}

cleanup() {
  local rc=$?
  # SSH の切断で表示に失敗しても、復元を最後まで続ける。
  set +e
  trap '' INT TERM HUP PIPE
  if [[ "${need_restore}" -eq 1 ]]; then
    echo "設定ファイルを実行前の状態に戻します。" >&2
    restore_prev
  fi
  if [[ -n "${tmp_dir}" && -d "${tmp_dir}" ]]; then
    rm -rf -- "${tmp_dir}" || true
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
  local tag="portfolio-limits-check"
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
  probe_msg="portfolio-limits-check-${uuid}"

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

get_journald_config_last_value() {
  local cat_output="$1"
  local key="$2"
  printf '%s\n' "${cat_output}" | awk -v k="${key}" '
    {
      line = $0
      sub(/\r$/, "", line)
      sub(/^[[:space:]]+/, "", line)
      if (line == "" || line ~ /^[#;]/) next
      if (line ~ /^\[/) {
        in_journal = (line ~ /^\[Journal\][[:space:]]*$/)
        next
      }
      if (!in_journal) next
      eq = index(line, "=")
      if (eq == 0) next
      name = substr(line, 1, eq - 1)
      sub(/[[:space:]]+$/, "", name)
      if (name == k) {
        val = substr(line, eq + 1)
        sub(/^[[:space:]]+/, "", val)
        sub(/[[:space:]]+$/, "", val)
        last = val
        found = 1
      }
    }
    END { if (found) print last }
  '
}

if [[ "${mode}" == "apply" ]]; then
  tmp_dir="$(mktemp -d)"
  if [[ -d "${JOURNALD_DIR}" ]]; then
    prev_journald_dir_present=1
  fi
  if [[ -L "${JOURNALD_DST}" || -e "${JOURNALD_DST}" ]]; then
    cp -a -- "${JOURNALD_DST}" "${tmp_dir}/prev-journald.conf"
    prev_journald_present=1
  fi
  if [[ -d "${TAILSCALED_DROPIN_DIR}" ]]; then
    prev_tailscaled_dir_present=1
  fi
  if [[ -L "${TAILSCALED_DST}" || -e "${TAILSCALED_DST}" ]]; then
    cp -a -- "${TAILSCALED_DST}" "${tmp_dir}/prev-tailscaled-oom.conf"
    prev_tailscaled_present=1
  fi

  echo "=== journald と tailscaled OOM 保護の反映 ==="
  need_restore=1
  if [[ ! -d "${JOURNALD_DIR}" ]]; then
    install -d -m 0755 -o root -g root -- "${JOURNALD_DIR}"
  fi
  install -m 0644 -o root -g root -- "${SRC_JOURNALD}" "${JOURNALD_DST}"
  if [[ ! -d "${TAILSCALED_DROPIN_DIR}" ]]; then
    install -d -m 0755 -o root -g root -- "${TAILSCALED_DROPIN_DIR}"
  fi
  install -m 0644 -o root -g root -- "${SRC_TAILSCALED}" "${TAILSCALED_DST}"

  systemctl daemon-reload
  restart_journald
  apply_choom
  need_restore=0
  echo

  echo "=== 反映結果の確認 ==="

  cat_rc=0
  cat_out="$(systemd-analyze cat-config systemd/journald.conf 2>/dev/null)" || cat_rc=$?
  if [[ "${cat_rc}" -ne 0 ]]; then
    report_ng "journald 設定値" "systemd-analyze cat-config に失敗した (exit=${cat_rc})"
  else
    for pair in "SystemMaxUse:${EXPECTED_MAX_USE}" "MaxRetentionSec:${EXPECTED_MAX_RETENTION}" "MaxFileSec:${EXPECTED_MAX_FILE}"; do
      key="${pair%%:*}"
      expected="${pair#*:}"
      actual="$(get_journald_config_last_value "${cat_out}" "${key}")"
      if [[ "${actual}" == "${expected}" ]]; then
        report_ok "journald ${key}" "${actual}"
      else
        report_ng "journald ${key}" "期待値=${expected}, 実際=${actual:-未設定}"
      fi
    done
  fi

  journald_state="$(systemctl is-active "${JOURNALD_SERVICE}" 2>/dev/null || true)"
  if [[ "${journald_state}" == "active" ]]; then
    report_ok "${JOURNALD_SERVICE}" "active"
  else
    report_ng "${JOURNALD_SERVICE}" "state=${journald_state:-不明}"
  fi

  check_journald_probe

  current_pid="$(systemctl show -p MainPID --value "${TAILSCALED_SERVICE}" 2>/dev/null || true)"
  show_oom="$(systemctl show -p OOMScoreAdjust --value "${TAILSCALED_SERVICE}" 2>/dev/null || true)"
  proc_oom=""
  if [[ "${current_pid}" =~ ^[1-9][0-9]*$ && -r "/proc/${current_pid}/oom_score_adj" ]]; then
    proc_oom="$(cat "/proc/${current_pid}/oom_score_adj" 2>/dev/null || true)"
  fi
  if [[ "${show_oom}" == "${EXPECTED_OOM_ADJUST}" && "${proc_oom}" == "${EXPECTED_OOM_ADJUST}" ]]; then
    report_ok "tailscaled OOMScoreAdjust" "systemd=${show_oom}, /proc=${proc_oom}"
  else
    report_ng "tailscaled OOMScoreAdjust" "期待値=${EXPECTED_OOM_ADJUST}, systemd=${show_oom:-不明}, /proc=${proc_oom:-不明}"
  fi

  if [[ "${current_pid}" == "${initial_tailscaled_pid}" ]]; then
    report_ok "tailscaled MainPID" "実行前と同じ (PID=${current_pid})"
  else
    report_ng "tailscaled MainPID" "実行前=${initial_tailscaled_pid}, 実行後=${current_pid:-不明}"
  fi
else
  echo "=== journald と tailscaled OOM 保護の削除 ==="
  rm -f -- "${JOURNALD_DST}" "${TAILSCALED_DST}"
  rmdir --ignore-fail-on-non-empty -- "${JOURNALD_DIR}" 2>/dev/null || true
  rmdir --ignore-fail-on-non-empty -- "${TAILSCALED_DROPIN_DIR}" 2>/dev/null || true

  systemctl daemon-reload
  restart_journald
  if [[ "${tailscaled_active}" -eq 1 ]]; then
    apply_choom
  fi
  echo

  echo "=== 削除結果の確認 ==="

  remaining=()
  for f in "${JOURNALD_DST}" "${TAILSCALED_DST}"; do
    if [[ -e "${f}" || -L "${f}" ]]; then
      remaining+=("${f}")
    fi
  done
  if (( ${#remaining[@]} == 0 )); then
    report_ok "設定ファイルの削除" "2 つのファイルが残っていない"
  else
    report_ng "設定ファイルの削除" "ファイルが残っている (${remaining[*]})"
  fi

  journald_state="$(systemctl is-active "${JOURNALD_SERVICE}" 2>/dev/null || true)"
  if [[ "${journald_state}" == "active" ]]; then
    report_ok "${JOURNALD_SERVICE}" "active"
  else
    report_ng "${JOURNALD_SERVICE}" "state=${journald_state:-不明}"
  fi

  check_journald_probe

  if [[ "${tailscaled_active}" -eq 1 ]]; then
    current_pid="$(systemctl show -p MainPID --value "${TAILSCALED_SERVICE}" 2>/dev/null || true)"
    show_oom="$(systemctl show -p OOMScoreAdjust --value "${TAILSCALED_SERVICE}" 2>/dev/null || true)"
    proc_oom=""
    if [[ "${current_pid}" =~ ^[1-9][0-9]*$ && -r "/proc/${current_pid}/oom_score_adj" ]]; then
      proc_oom="$(cat "/proc/${current_pid}/oom_score_adj" 2>/dev/null || true)"
    fi
    if [[ -n "${show_oom}" && "${proc_oom}" == "${show_oom}" ]]; then
      report_ok "tailscaled OOMScoreAdjust" "systemd=${show_oom}, /proc=${proc_oom}"
    else
      report_ng "tailscaled OOMScoreAdjust" "systemd=${show_oom:-不明}, /proc=${proc_oom:-不明}"
    fi

    if [[ -n "${initial_tailscaled_pid}" && "${current_pid}" == "${initial_tailscaled_pid}" ]]; then
      report_ok "tailscaled MainPID" "実行前と同じ (PID=${current_pid})"
    else
      report_ng "tailscaled MainPID" "実行前=${initial_tailscaled_pid:-不明}, 実行後=${current_pid:-不明}"
    fi
  fi
fi

echo
echo "=== 確認結果 ==="
printf 'OK: %d / NG: %d\n' "${ok_count}" "${ng_count}"
if (( ng_count > 0 )); then
  exit 1
fi
