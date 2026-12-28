#!/usr/bin/env bash
# 本番 VM（portfolio-web）の自動更新・条件付き再起動・日次ヘルスチェックを配置して有効化する。
# sudo で実行する。何度実行しても同じ結果になる。
set -euo pipefail

if [[ "$(hostname -s 2>/dev/null || true)" != "portfolio-web" ]]; then
  echo "Error: hostname -s does not match portfolio-web. Aborting." >&2
  exit 1
fi

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: Run this script with sudo." >&2
  exit 1
fi

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

SRC_APT_CONF="${SCRIPT_DIR}/52portfolio-unattended-upgrades"
SRC_APT_DAILY_DROPIN="${SCRIPT_DIR}/apt-daily.timer.d/portfolio.conf"
SRC_APT_UPGRADE_DROPIN="${SCRIPT_DIR}/apt-daily-upgrade.timer.d/portfolio.conf"
SRC_REBOOT_SH="${SCRIPT_DIR}/portfolio-reboot.sh"
SRC_REBOOT_SVC="${SCRIPT_DIR}/portfolio-reboot.service"
SRC_REBOOT_TMR="${SCRIPT_DIR}/portfolio-reboot.timer"
SRC_CLOUDFLARE_IPS="${SCRIPT_DIR}/../firewall/portfolio-cloudflare-ips.py"
SRC_IMPORT_STATUS="${SCRIPT_DIR}/portfolio-import-status.py"
SRC_HEALTH_SH="${SCRIPT_DIR}/portfolio-health.sh"
SRC_HEALTH_SVC="${SCRIPT_DIR}/portfolio-health.service"
SRC_HEALTH_TMR="${SCRIPT_DIR}/portfolio-health.timer"

AUTO_UPGRADES_FILE="/etc/apt/apt.conf.d/20auto-upgrades"

# 0. 必要なコマンド、配置元のファイル、イメージの前提を確認する（満たさなければ何も変更せずに終了する）。
for cmd in unattended-upgrade systemctl apt-config; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "Error: Required command not found: ${cmd}" >&2
    exit 1
  fi
done

for src in \
  "${SRC_APT_CONF}" \
  "${SRC_APT_DAILY_DROPIN}" \
  "${SRC_APT_UPGRADE_DROPIN}" \
  "${SRC_REBOOT_SH}" \
  "${SRC_REBOOT_SVC}" \
  "${SRC_REBOOT_TMR}" \
  "${SRC_CLOUDFLARE_IPS}" \
  "${SRC_IMPORT_STATUS}" \
  "${SRC_HEALTH_SH}" \
  "${SRC_HEALTH_SVC}" \
  "${SRC_HEALTH_TMR}"; do
  if [[ ! -f "${src}" ]]; then
    echo "Error: Required source file not found: ${src}" >&2
    exit 1
  fi
done

for setting in 'APT::Periodic::Update-Package-Lists "1";' 'APT::Periodic::Unattended-Upgrade "1";'; do
  if [[ ! -r "${AUTO_UPGRADES_FILE}" ]] || ! grep -Fq "${setting}" "${AUTO_UPGRADES_FILE}"; then
    echo "Error: ${AUTO_UPGRADES_FILE} does not have ${setting} Aborting without changes." >&2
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

# 1. 設定ファイル、drop-in、スクリプト、systemd ユニットを配置する。
# 2. daemon-reload を行い、apt タイマーの再起動と自作タイマーの有効化・起動を行う。
echo "=== 配置と反映 ==="
apply_ok=1
if ! install -d -m 0755 -o root -g root /etc/apt/apt.conf.d; then apply_ok=0; fi
if ! install -m 0644 -o root -g root "${SRC_APT_CONF}" /etc/apt/apt.conf.d/52portfolio-unattended-upgrades; then apply_ok=0; fi
if ! install -d -m 0755 -o root -g root /etc/systemd/system/apt-daily.timer.d; then apply_ok=0; fi
if ! install -m 0644 -o root -g root "${SRC_APT_DAILY_DROPIN}" /etc/systemd/system/apt-daily.timer.d/portfolio.conf; then apply_ok=0; fi
if ! install -d -m 0755 -o root -g root /etc/systemd/system/apt-daily-upgrade.timer.d; then apply_ok=0; fi
if ! install -m 0644 -o root -g root "${SRC_APT_UPGRADE_DROPIN}" /etc/systemd/system/apt-daily-upgrade.timer.d/portfolio.conf; then apply_ok=0; fi
if ! install -d -m 0755 -o root -g root /usr/local/sbin; then apply_ok=0; fi
if ! install -m 0755 -o root -g root "${SRC_REBOOT_SH}" /usr/local/sbin/portfolio-reboot.sh; then apply_ok=0; fi
# portfolio-health.sh から実行するので、先に配置する。
if ! install -m 0755 -o root -g root "${SRC_CLOUDFLARE_IPS}" /usr/local/sbin/portfolio-cloudflare-ips.py; then apply_ok=0; fi
if ! install -m 0755 -o root -g root "${SRC_IMPORT_STATUS}" /usr/local/sbin/portfolio-import-status.py; then apply_ok=0; fi
if ! install -m 0755 -o root -g root "${SRC_HEALTH_SH}" /usr/local/sbin/portfolio-health.sh; then apply_ok=0; fi
if ! install -d -m 0755 -o root -g root /etc/systemd/system; then apply_ok=0; fi
if ! install -m 0644 -o root -g root "${SRC_REBOOT_SVC}" /etc/systemd/system/portfolio-reboot.service; then apply_ok=0; fi
if ! install -m 0644 -o root -g root "${SRC_REBOOT_TMR}" /etc/systemd/system/portfolio-reboot.timer; then apply_ok=0; fi
if ! install -m 0644 -o root -g root "${SRC_HEALTH_SVC}" /etc/systemd/system/portfolio-health.service; then apply_ok=0; fi
if ! install -m 0644 -o root -g root "${SRC_HEALTH_TMR}" /etc/systemd/system/portfolio-health.timer; then apply_ok=0; fi

if ! systemctl daemon-reload; then apply_ok=0; fi
if ! systemctl restart apt-daily.timer apt-daily-upgrade.timer; then apply_ok=0; fi
if ! systemctl enable --now portfolio-reboot.timer portfolio-health.timer; then apply_ok=0; fi

if [[ "${apply_ok}" -eq 1 ]]; then
  report_ok "配置と systemd 反映" "すべてのファイルを配置し、タイマーを反映した"
else
  report_ng "配置と systemd 反映" "配置または systemd の反映に失敗した"
fi
echo

# 3. 反映結果を確認する（どれが失敗しても最後まで進む）。
echo "=== 設定とタイマーの確認 ==="
apt_dump_rc=0
apt_dump_out="$(apt-config dump 2>/dev/null)" || apt_dump_rc=$?
if [[ "${apt_dump_rc}" -ne 0 ]]; then
  report_ng "apt-config dump" "実行に失敗した (exit=${apt_dump_rc})"
elif grep -Fq 'Unattended-Upgrade::Automatic-Reboot "false";' <<< "${apt_dump_out}" && \
     grep -Fq 'Unattended-Upgrade::SyslogEnable "true";' <<< "${apt_dump_out}" && \
     grep -Fq 'APT::Update::Error-Mode "any";' <<< "${apt_dump_out}"; then
  report_ok "apt-config dump" 'Automatic-Reboot "false"、SyslogEnable "true"、Error-Mode "any" を確認した'
else
  report_ng "apt-config dump" 'Automatic-Reboot "false"、SyslogEnable "true"、Error-Mode "any" のどれかが見つからない'
fi

check_timer_calendar() {
  local timer="$1"
  local out="" rc=0
  local -a cal_lines=()

  out="$(systemctl show "${timer}" -p TimersCalendar 2>/dev/null)" || rc=$?
  if [[ "${rc}" -ne 0 ]]; then
    report_ng "${timer} TimersCalendar" "systemctl show の実行に失敗した (exit=${rc})"
    return
  fi

  while IFS= read -r line; do
    if [[ "${line}" == *"OnCalendar="* ]]; then
      cal_lines+=("${line}")
    fi
  done <<< "${out}"

  if [[ "${#cal_lines[@]}" -eq 1 && "${cal_lines[0]}" == *"Asia/Tokyo"* ]]; then
    report_ok "${timer} TimersCalendar" "OnCalendar= が1行のみで Asia/Tokyo を含む"
  else
    report_ng "${timer} TimersCalendar" "OnCalendar= の行数=${#cal_lines[@]} (期待値=1, Asia/Tokyo 必須)"
  fi
}

check_timer_calendar "apt-daily.timer"
check_timer_calendar "apt-daily-upgrade.timer"

for timer in apt-daily.timer apt-daily-upgrade.timer portfolio-reboot.timer portfolio-health.timer; do
  state="$(systemctl is-active "${timer}" 2>/dev/null || true)"
  if [[ "${state}" == "active" ]]; then
    report_ok "${timer}" "active"
  else
    report_ng "${timer}" "active ではない (state=${state:-不明})"
  fi
done
echo

echo "=== 次の実行時刻（systemctl list-timers） ==="
timers_rc=0
timers_out="$(systemctl list-timers --no-pager 2>/dev/null)" || timers_rc=$?
if [[ "${timers_rc}" -ne 0 ]]; then
  report_ng "systemctl list-timers" "実行に失敗した (exit=${timers_rc})"
else
  if ! grep -E '(^NEXT |(apt-daily|apt-daily-upgrade|portfolio-reboot|portfolio-health)\.timer)' <<< "${timers_out}"; then
    echo "（対象のタイマーが見つかりません）"
  fi
fi
echo

echo "=== portfolio-reboot.sh --dry-run ==="
reboot_dry_rc=0
/usr/local/sbin/portfolio-reboot.sh --dry-run || reboot_dry_rc=$?
if [[ "${reboot_dry_rc}" -eq 0 ]]; then
  report_ok "portfolio-reboot.sh --dry-run" "正常終了 (exit=0)"
else
  report_ng "portfolio-reboot.sh --dry-run" "失敗 (exit=${reboot_dry_rc})"
fi
echo

echo "=== portfolio-health.sh ==="
echo "注意: 以下の portfolio-health.sh の結果は VM の状態確認であり、apply-updates.sh の OK/NG 数には含めません。"
health_rc=0
/usr/local/sbin/portfolio-health.sh || health_rc=$?
echo "portfolio-health.sh 終了コード: ${health_rc}（apply-updates.sh の OK/NG 数には含めない）"
echo

# 4. OK と NG の数を出し、NG があれば 1 で終わる。
echo "=== 確認結果 ==="
printf 'OK: %d / NG: %d\n' "${ok_count}" "${ng_count}"
if (( ng_count > 0 )); then
  exit 1
fi
