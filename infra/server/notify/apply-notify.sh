#!/usr/bin/env bash
# 本番 VM（portfolio-web）に通知用スクリプトと systemd drop-in を配置し、動作を確認する。
# sudo で実行する。何度実行しても同じ結果になる。--no-run を付けると配置と設定の確認だけ行う。
set -euo pipefail

if [[ "$(hostname -s 2>/dev/null || true)" != "portfolio-web" ]]; then
  echo "Error: hostname -s does not match portfolio-web. Aborting." >&2
  exit 1
fi

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: Run this script with sudo." >&2
  exit 1
fi

no_run=0
if [[ $# -eq 1 && "$1" == "--no-run" ]]; then
  no_run=1
elif [[ $# -ne 0 ]]; then
  echo "Error: 引数は無指定または --no-run のみ受け付けます。" >&2
  exit 2
fi

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

SRC_NOTIFY_SH="${SCRIPT_DIR}/portfolio-notify.sh"
SRC_PING_SH="${SCRIPT_DIR}/portfolio-ping.sh"
SRC_RUN_REPORT_SH="${SCRIPT_DIR}/portfolio-run-report.sh"
SRC_NOTIFY_TEST_SH="${SCRIPT_DIR}/portfolio-notify-test.sh"
SRC_NOTIFY_TEST_SVC="${SCRIPT_DIR}/portfolio-notify-test.service"
SRC_HEALTH_DROPIN="${SCRIPT_DIR}/portfolio-health.service.d/notify.conf"
SRC_CERT_DROPIN="${SCRIPT_DIR}/portfolio-cert-check.service.d/notify.conf"

CREDSTORE_DIR="/etc/credstore"
REQUIRED_CREDS=(
  "slack-relay-url"
  "slack-relay-key"
  "hc-ping-health"
  "hc-ping-cert-check"
)

# 0. 前提の確認（1 つでも満たさなければ何も変更せずに終了する。秘密の値は出さない）。
for cmd in curl python3 systemctl journalctl install stat; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "Error: Required command not found: ${cmd}" >&2
    exit 1
  fi
done

for src in \
  "${SRC_NOTIFY_SH}" \
  "${SRC_PING_SH}" \
  "${SRC_RUN_REPORT_SH}" \
  "${SRC_NOTIFY_TEST_SH}" \
  "${SRC_NOTIFY_TEST_SVC}" \
  "${SRC_HEALTH_DROPIN}" \
  "${SRC_CERT_DROPIN}"; do
  if [[ ! -f "${src}" ]]; then
    echo "Error: Required source file not found: ${src}" >&2
    exit 1
  fi
done

for target in \
  /etc/systemd/system/portfolio-health.service \
  /etc/systemd/system/portfolio-cert-check.service \
  /usr/local/sbin/portfolio-health.sh \
  /usr/local/sbin/portfolio-cert-check.sh; do
  if [[ ! -f "${target}" ]]; then
    echo "Error: Required target file not found: ${target}. Aborting without changes." >&2
    exit 1
  fi
done

if [[ ! -d "${CREDSTORE_DIR}" || -L "${CREDSTORE_DIR}" ]]; then
  echo "Error: ${CREDSTORE_DIR} does not exist or is a symlink. Aborting without changes." >&2
  exit 1
fi

dir_meta="$(stat -c '%u:%g %a' "${CREDSTORE_DIR}" 2>/dev/null || true)"
if [[ "${dir_meta}" != "0:0 700" ]]; then
  echo "Error: ${CREDSTORE_DIR} must be root:root 0700 (actual: ${dir_meta:-unknown}). Aborting without changes." >&2
  exit 1
fi

for cred_name in "${REQUIRED_CREDS[@]}"; do
  cred_path="${CREDSTORE_DIR}/${cred_name}"
  if [[ ! -f "${cred_path}" || -L "${cred_path}" ]]; then
    echo "Error: Credential file missing or not a regular file: ${cred_name}. Aborting without changes." >&2
    exit 1
  fi
  cred_meta="$(stat -c '%u:%g %a' "${cred_path}" 2>/dev/null || true)"
  if [[ "${cred_meta}" != "0:0 600" ]]; then
    echo "Error: Credential file ${cred_name} must be root:root 0600 (actual: ${cred_meta:-unknown}). Aborting without changes." >&2
    exit 1
  fi
done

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

# 1. スクリプトと systemd ユニット・drop-in を配置し、daemon-reload する。
echo "=== 配置と systemd 反映 ==="
apply_ok=1
if ! install -d -m 0755 -o root -g root /usr/local/sbin; then apply_ok=0; fi
if ! install -m 0755 -o root -g root "${SRC_NOTIFY_SH}" /usr/local/sbin/portfolio-notify.sh; then apply_ok=0; fi
if ! install -m 0755 -o root -g root "${SRC_PING_SH}" /usr/local/sbin/portfolio-ping.sh; then apply_ok=0; fi
if ! install -m 0755 -o root -g root "${SRC_RUN_REPORT_SH}" /usr/local/sbin/portfolio-run-report.sh; then apply_ok=0; fi
if ! install -m 0755 -o root -g root "${SRC_NOTIFY_TEST_SH}" /usr/local/sbin/portfolio-notify-test.sh; then apply_ok=0; fi
if ! install -d -m 0755 -o root -g root /etc/systemd/system; then apply_ok=0; fi
if ! install -m 0644 -o root -g root "${SRC_NOTIFY_TEST_SVC}" /etc/systemd/system/portfolio-notify-test.service; then apply_ok=0; fi
if ! install -d -m 0755 -o root -g root /etc/systemd/system/portfolio-health.service.d; then apply_ok=0; fi
if ! install -m 0644 -o root -g root "${SRC_HEALTH_DROPIN}" /etc/systemd/system/portfolio-health.service.d/notify.conf; then apply_ok=0; fi
if ! install -d -m 0755 -o root -g root /etc/systemd/system/portfolio-cert-check.service.d; then apply_ok=0; fi
if ! install -m 0644 -o root -g root "${SRC_CERT_DROPIN}" /etc/systemd/system/portfolio-cert-check.service.d/notify.conf; then apply_ok=0; fi
if ! systemctl daemon-reload; then apply_ok=0; fi

if [[ "${apply_ok}" -eq 1 ]]; then
  report_ok "配置と systemd 反映" "すべてのファイルを配置し、daemon-reload を完了した"
else
  report_ng "配置と systemd 反映" "配置または daemon-reload に失敗した"
fi
echo

# 2. 設定と動作を確認し、結果を出力する（どれが失敗しても最後まで進む）。
echo "=== 設定と動作の確認 ==="

check_exec_start() {
  local unit="$1"
  local out="" rc=0 line=""
  local -a exec_lines=()

  out="$(systemctl show -p ExecStart "${unit}" 2>/dev/null)" || rc=$?
  if [[ "${rc}" -ne 0 ]]; then
    report_ng "${unit} ExecStart" "systemctl show の実行に失敗した (exit=${rc})"
    return
  fi

  while IFS= read -r line; do
    if [[ "${line}" == ExecStart=* ]]; then
      exec_lines+=("${line}")
    fi
  done <<< "${out}"

  if [[ "${#exec_lines[@]}" -eq 1 && "${exec_lines[0]}" == *"path=/usr/local/sbin/portfolio-run-report.sh"* ]]; then
    report_ok "${unit} ExecStart" "ExecStart が 1 件のみで portfolio-run-report.sh を動かす形になっている"
  else
    report_ng "${unit} ExecStart" "ExecStart の件数=${#exec_lines[@]}（期待値=1, portfolio-run-report.sh 必須）"
  fi
}

check_service_run() {
  local unit="$1"
  local start_rc=0 prev_inv_id="" inv_id="" unit_result="" j_out="" j_rc=0 line=""
  local has_report_err=0

  prev_inv_id="$(systemctl show -p InvocationID --value "${unit}" 2>/dev/null || true)"

  systemctl start "${unit}" >/dev/null 2>&1 || start_rc=$?
  journalctl --sync >/dev/null 2>&1 || true

  inv_id="$(systemctl show -p InvocationID --value "${unit}" 2>/dev/null || true)"
  if [[ -z "${inv_id}" ]]; then
    report_ng "${unit}" "InvocationID を取得できなかった (start exit=${start_rc})"
    return
  fi
  if [[ -n "${prev_inv_id}" && "${inv_id}" == "${prev_inv_id}" ]]; then
    report_ng "${unit}" "InvocationID が実行前と同じため新しい実行を確認できなかった (start exit=${start_rc})"
    return
  fi

  unit_result="$(systemctl show -p Result --value "${unit}" 2>/dev/null || true)"
  if [[ "${unit_result}" != "success" && "${unit_result}" != "exit-code" ]]; then
    report_ng "${unit}" "ユニットの Result が異常 (${unit_result:-不明}, start exit=${start_rc})"
    return
  fi

  j_out="$(journalctl -q "_SYSTEMD_INVOCATION_ID=${inv_id}" -o cat 2>/dev/null)" || j_rc=$?
  if [[ "${j_rc}" -ne 0 ]]; then
    report_ng "${unit}" "journalctl の読み取りに失敗した (exit=${j_rc})"
    return
  fi
  if [[ -z "${j_out//[[:space:]]/}" ]]; then
    report_ng "${unit}" "この回の journal 出力が空だった (Result=${unit_result}, start exit=${start_rc})"
    return
  fi

  while IFS= read -r line; do
    if [[ "${line}" == "portfolio-run-report: "* ]]; then
      has_report_err=1
      break
    fi
  done <<< "${j_out}"

  if (( has_report_err )); then
    report_ng "${unit}" "通知または合図の送信に失敗した（journal に portfolio-run-report: 行あり、start exit=${start_rc}）"
  else
    report_ok "${unit}" "通知・合図の失敗なし (Result=${unit_result}, start exit=${start_rc})"
  fi
}

check_exec_start "portfolio-health.service"
check_exec_start "portfolio-cert-check.service"

if (( ! no_run )); then
  test_rc=0
  systemctl start portfolio-notify-test.service >/dev/null 2>&1 || test_rc=$?
  if [[ "${test_rc}" -eq 0 ]]; then
    report_ok "portfolio-notify-test.service" "通知テストの送信に成功した"
  else
    report_ng "portfolio-notify-test.service" "通知テストの実行に失敗した (exit=${test_rc})"
  fi

  check_service_run "portfolio-health.service"
  check_service_run "portfolio-cert-check.service"
else
  echo "（--no-run が指定されたため、systemctl start の 3 件は省略しました）"
fi
echo

# 3. 最後に OK と NG の数を出し、NG があれば 1 で終わる。
echo "=== 確認結果 ==="
printf 'OK: %d / NG: %d\n' "${ok_count}" "${ng_count}"
if (( ng_count > 0 )); then
  exit 1
fi
