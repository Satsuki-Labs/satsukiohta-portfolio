#!/usr/bin/env bash
# 本番 VM（portfolio-web）の状態を読み取り専用で確認する（portfolio-health.service から実行）。
# 配置時に apply-updates.sh がホスト名を確認するため、ここではホスト名を確認しない。root で実行する。
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "portfolio-health: Error: Must be run as root." >&2
  exit 1
fi

if [[ $# -ne 0 ]]; then
  printf 'portfolio-health: Usage: %s\n' "$0" >&2
  exit 2
fi

now_epoch="$(date +%s)"
ok_count=0
warn_count=0
ng_count=0

report_ok() {
  ok_count=$((ok_count + 1))
  printf 'portfolio-health: [OK] %s: %s\n' "$1" "$2"
}

report_warn() {
  warn_count=$((warn_count + 1))
  printf 'portfolio-health: [要確認] %s: %s\n' "$1" "$2"
}

report_ng() {
  ng_count=$((ng_count + 1))
  printf 'portfolio-health: [NG] %s: %s\n' "$1" "$2"
}

# 配列の要素を ", " 区切りで連結する（IFS は先頭1文字しか使わないため専用関数で行う）。
join_comma_space() {
  local first=1 item
  for item in "$@"; do
    if (( first )); then
      printf '%s' "${item}"
      first=0
    else
      printf ', %s' "${item}"
    fi
  done
}

# 1. 更新が動いているか（/var/lib/apt/periodic/ の stamp が 36 時間より新しいか）
#    update-stamp はパッケージ一覧の取得、upgrade-stamp は更新のインストールが成功したときに更新される。
#    インストールは古い一覧のままでも成功するため、両方を見る。
check_apt_stamp() {
  local label="$1" stamp="/var/lib/apt/periodic/$2"
  local mtime age_sec age_hours

  if [[ ! -e "${stamp}" ]]; then
    report_ng "${label}" "${stamp} が存在しない"
    return
  fi
  if ! mtime="$(stat -c %Y "${stamp}" 2>/dev/null)"; then
    report_ng "${label}" "${stamp} の時刻を取得できない"
    return
  fi

  age_sec=$((now_epoch - mtime))
  age_hours=$((age_sec / 3600))
  if (( age_sec < 129600 )); then
    report_ok "${label}" "最後の成功は約 ${age_hours} 時間前（36時間未満）"
  else
    report_ng "${label}" "最後の成功が約 ${age_hours} 時間前（36時間以上前）"
  fi
}

# 2. 更新の失敗（unattended-upgrades.log の直近 26 時間以内に ERROR があるか）
check_unattended_log() {
  local log_file="/var/log/unattended-upgrades/unattended-upgrades.log"
  local cutoff_epoch cutoff_utc awk_out awk_rc=0
  local error_count=0 first_line=1
  local -a error_lines=()

  if [[ ! -e "${log_file}" ]]; then
    report_warn "更新の失敗" "${log_file} が存在しない"
    return
  fi
  if [[ ! -r "${log_file}" ]]; then
    report_ng "更新の失敗" "${log_file} を読めない"
    return
  fi

  cutoff_epoch=$((now_epoch - 93600))
  if ! cutoff_utc="$(date -u -d "@${cutoff_epoch}" '+%Y-%m-%d %H:%M:%S' 2>/dev/null)"; then
    report_ng "更新の失敗" "比較基準時刻の計算に失敗した"
    return
  fi

  awk_out="$(awk -v cutoff="${cutoff_utc}" '
    /^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9] [0-9][0-9]:[0-9][0-9]:[0-9][0-9]/ {
      ts = substr($0, 1, 19)
      if (ts > cutoff && index($0, " ERROR ") > 0) {
        c++
        if (c <= 3) {
          lines[c] = $0
        }
      }
    }
    END {
      print c + 0
      limit = (c < 3 ? c : 3)
      for (i = 1; i <= limit; i++) {
        print lines[i]
      }
    }
  ' "${log_file}" 2>/dev/null)" || awk_rc=$?

  if [[ "${awk_rc}" -ne 0 ]]; then
    report_ng "更新の失敗" "${log_file} の解析に失敗した (exit=${awk_rc})"
    return
  fi

  while IFS= read -r line; do
    if [[ "${first_line}" -eq 1 ]]; then
      error_count="${line}"
      first_line=0
    else
      error_lines+=("${line}")
    fi
  done <<< "${awk_out}"

  if [[ ! "${error_count}" =~ ^[0-9]+$ ]]; then
    report_ng "更新の失敗" "${log_file} の解析結果が不正である"
    return
  fi

  if (( error_count > 0 )); then
    report_ng "更新の失敗" "直近26時間に ERROR が ${error_count} 件ある"
    for line in "${error_lines[@]}"; do
      printf 'portfolio-health:   %s\n' "${line}"
    done
  else
    report_ok "更新の失敗" "直近26時間に ERROR はない"
  fi
}

# 3. パッケージの状態（dpkg --audit の出力が空か）
check_dpkg_audit() {
  local audit_out audit_rc=0

  audit_out="$(dpkg --audit 2>&1)" || audit_rc=$?
  if [[ "${audit_rc}" -ne 0 ]]; then
    report_ng "パッケージの状態" "dpkg --audit の実行に失敗した (exit=${audit_rc})"
    return
  fi

  if [[ -n "${audit_out//[[:space:]]/}" ]]; then
    report_ng "パッケージの状態" "途中で止まったパッケージがある"
    while IFS= read -r line; do
      [[ -n "${line}" ]] || continue
      printf 'portfolio-health:   %s\n' "${line}"
    done <<< "${audit_out}"
  else
    report_ok "パッケージの状態" "途中で止まったパッケージはない"
  fi
}

# 4. 再起動待ち（/run/reboot-required の有無と経過時間）
check_reboot_required() {
  local reboot_req="/run/reboot-required"
  local reboot_pkgs="/run/reboot-required.pkgs"
  local mtime age_sec age_hours

  if [[ ! -e "${reboot_req}" ]]; then
    report_ok "再起動待ち" "再起動待ちはない"
    return
  fi
  if ! mtime="$(stat -c %Y "${reboot_req}" 2>/dev/null)"; then
    report_ng "再起動待ち" "${reboot_req} の時刻を取得できない"
    return
  fi

  age_sec=$((now_epoch - mtime))
  age_hours=$((age_sec / 3600))
  if (( age_sec < 108000 )); then
    report_warn "再起動待ち" "再起動が必要（作成から約 ${age_hours} 時間・次の 0:10 に再起動する）"
  else
    report_ng "再起動待ち" "再起動待ちが約 ${age_hours} 時間続いており、0:10 の再起動が持ち越され続けている"
  fi

  if [[ -r "${reboot_pkgs}" ]]; then
    while IFS= read -r pkg || [[ -n "${pkg}" ]]; do
      [[ -n "${pkg}" ]] || continue
      printf 'portfolio-health:   対象パッケージ: %s\n' "${pkg}"
    done < "${reboot_pkgs}"
  fi
}

# 5. 再起動のタイマー（portfolio-reboot.timer が active か）
check_reboot_timer() {
  local state=""

  if ! command -v systemctl >/dev/null 2>&1; then
    report_ng "再起動のタイマー" "systemctl コマンドが見つからない"
    return
  fi

  state="$(systemctl is-active portfolio-reboot.timer 2>/dev/null || true)"
  if [[ "${state}" == "active" ]]; then
    report_ok "再起動のタイマー" "portfolio-reboot.timer は active"
  else
    report_ng "再起動のタイマー" "portfolio-reboot.timer が active ではない (state=${state:-不明})"
  fi
}

# 6. apt のタイマー（apt-daily.timer と apt-daily-upgrade.timer がどちらも active か）
check_apt_timers() {
  local state_daily="" state_upgrade=""

  if ! command -v systemctl >/dev/null 2>&1; then
    report_ng "apt のタイマー" "systemctl コマンドが見つからない"
    return
  fi

  state_daily="$(systemctl is-active apt-daily.timer 2>/dev/null || true)"
  state_upgrade="$(systemctl is-active apt-daily-upgrade.timer 2>/dev/null || true)"
  if [[ "${state_daily}" == "active" && "${state_upgrade}" == "active" ]]; then
    report_ok "apt のタイマー" "apt-daily.timer と apt-daily-upgrade.timer はどちらも active"
  else
    report_ng "apt のタイマー" "active ではない (apt-daily.timer=${state_daily:-不明}, apt-daily-upgrade.timer=${state_upgrade:-不明})"
  fi
}

# 7. ファイアウォール（portfolio-firewall.service と IPv4/IPv6 INPUT の既定方針）
check_firewall() {
  local fw_state="" ipt4_out="" ipt6_out="" ipt4_first="" ipt6_first=""
  local ipt4_rc=0 ipt6_rc=0
  local -a reasons=()

  if command -v systemctl >/dev/null 2>&1; then
    fw_state="$(systemctl is-active portfolio-firewall.service 2>/dev/null || true)"
    if [[ "${fw_state}" != "active" ]]; then
      reasons+=("portfolio-firewall.service=${fw_state:-不明}")
    fi
  else
    reasons+=("systemctl コマンドが見つからない")
  fi

  ipt4_out="$(iptables -S INPUT 2>/dev/null)" || ipt4_rc=$?
  if [[ "${ipt4_rc}" -ne 0 ]]; then
    reasons+=("iptables -S INPUT 失敗 (exit=${ipt4_rc})")
  else
    ipt4_first="${ipt4_out%%$'\n'*}"
    if [[ "${ipt4_first}" != "-P INPUT DROP" ]]; then
      reasons+=("iptables INPUT 1行目=${ipt4_first:-空}")
    fi
  fi

  ipt6_out="$(ip6tables -S INPUT 2>/dev/null)" || ipt6_rc=$?
  if [[ "${ipt6_rc}" -ne 0 ]]; then
    reasons+=("ip6tables -S INPUT 失敗 (exit=${ipt6_rc})")
  else
    ipt6_first="${ipt6_out%%$'\n'*}"
    if [[ "${ipt6_first}" != "-P INPUT DROP" ]]; then
      reasons+=("ip6tables INPUT 1行目=${ipt6_first:-空}")
    fi
  fi

  if (( ${#reasons[@]} == 0 )); then
    report_ok "ファイアウォール" "portfolio-firewall.service=active, IPv4/IPv6 INPUT=-P INPUT DROP"
  else
    local joined
    joined="$(join_comma_space "${reasons[@]}")"
    report_ng "ファイアウォール" "${joined}"
  fi
}

# 8. 失敗しているユニット（自分自身 portfolio-health.service を除いて空か）
check_failed_units() {
  local failed_out="" failed_rc=0 unit_name=""
  local -a failed_units=()

  failed_out="$(systemctl --failed --no-legend --plain 2>/dev/null)" || failed_rc=$?
  if [[ "${failed_rc}" -ne 0 ]]; then
    report_ng "失敗しているユニット" "systemctl --failed の実行に失敗した (exit=${failed_rc})"
    return
  fi

  while IFS= read -r line; do
    [[ -n "${line//[[:space:]]/}" ]] || continue
    read -r unit_name _ <<< "${line}"
    if [[ -n "${unit_name}" && "${unit_name}" != "portfolio-health.service" ]]; then
      failed_units+=("${unit_name}")
    fi
  done <<< "${failed_out}"

  if (( ${#failed_units[@]} == 0 )); then
    report_ok "失敗しているユニット" "なし"
  else
    local joined
    joined="$(join_comma_space "${failed_units[@]}")"
    report_ng "失敗しているユニット" "${joined}"
  fi
}

# 9. 未適用の更新（apt list --upgradable の一覧）
check_upgradable_packages() {
  local apt_out="" apt_rc=0
  local -a pkgs=() shown=()

  apt_out="$(LC_ALL=C apt list --upgradable 2>/dev/null)" || apt_rc=$?
  if [[ "${apt_rc}" -ne 0 ]]; then
    report_ng "入っていない更新" "apt list --upgradable の実行に失敗した (exit=${apt_rc})"
    return
  fi

  while IFS= read -r line; do
    if [[ "${line}" == */* ]]; then
      pkgs+=("${line%%/*}")
    fi
  done <<< "${apt_out}"

  local count=${#pkgs[@]}
  if (( count == 0 )); then
    report_ok "入っていない更新" "0 件"
  else
    shown=("${pkgs[@]:0:10}")
    local joined
    joined="$(join_comma_space "${shown[@]}")"
    if (( count > 10 )); then
      joined="${joined} ほか"
    fi
    report_warn "入っていない更新" "${count} 件 (${joined})"
  fi
}

# 10. 訪問者数（JST の前日の行と、ハッシュ数の上限超過の有無）
check_visitors() {
  local exceeded
  if ! exceeded="$(PGCONNECT_TIMEOUT=5 PGOPTIONS='-c statement_timeout=5000' \
    psql -X -w -At -v ON_ERROR_STOP=1 -h /var/run/postgresql -U portfolio_health -d portfolio \
      -c "SELECT visitor_limit_exceeded FROM visitor_counts
          WHERE target_date = (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Tokyo')::date - 1" 2>/dev/null)"; then
    report_ng "訪問者数" "DB から前日の集計を読み取れない"
    return
  fi
  case "${exceeded}" in
    f) report_ok "訪問者数" "前日の行があり、ハッシュ数は上限以内" ;;
    t) report_ng "訪問者数" "前日のハッシュ数が上限を超えた" ;;
    "") report_ng "訪問者数" "前日の行がない" ;;
    *) report_ng "訪問者数" "DB の応答が不正" ;;
  esac
}

# 11. 重要なファイルの変更の監視（portfolio-file-watch.timer が active で、最後の成功が 10 分より新しいか）
check_file_watch() {
  local label="重要なファイルの変更の監視"
  local stamp="/var/lib/portfolio-file-watch/last-success"
  local state="" mtime current age_sec age_min uptime_sec

  state="$(systemctl is-active portfolio-file-watch.timer 2>/dev/null || true)"
  if [[ "${state}" != "active" ]]; then
    report_ng "${label}" "portfolio-file-watch.timer が active ではない (state=${state:-不明})"
    return
  fi
  if [[ ! -e "${stamp}" ]]; then
    report_ng "${label}" "${stamp} が存在しない"
    return
  fi
  if ! mtime="$(stat -c %Y "${stamp}" 2>/dev/null)"; then
    report_ng "${label}" "${stamp} の時刻を取得できない"
    return
  fi

  # ここまでの確認に時間がかかることがあるので、開始時の now_epoch ではなく、現在の時刻と比べる。
  current="$(date +%s)"
  age_sec=$((current - mtime))
  age_min=$((age_sec / 60))
  if (( age_sec < -60 )); then
    report_ng "${label}" "${stamp} の時刻が未来になっている"
    return
  fi
  if (( age_sec < 600 )); then
    report_ok "${label}" "timer は active、最後の成功は約 ${age_min} 分前（10分未満）"
    return
  fi

  # 再起動の直後は、まだ最初の走査が終わっていないことがある。
  if read -r uptime_sec _ < /proc/uptime && (( ${uptime_sec%%.*} < 600 )); then
    report_warn "${label}" "最後の成功が約 ${age_min} 分前（VM の起動から10分未満）"
  else
    report_ng "${label}" "最後の成功が約 ${age_min} 分前（10分以上前）"
  fi
}

check_apt_stamp "パッケージ一覧の取得" update-stamp
check_apt_stamp "更新の実行" upgrade-stamp
check_unattended_log
check_dpkg_audit
check_reboot_required
check_reboot_timer
check_apt_timers
check_firewall
check_failed_units
check_upgradable_packages
check_visitors
check_file_watch

printf 'portfolio-health: OK: %d / 要確認: %d / NG: %d\n' "${ok_count}" "${warn_count}" "${ng_count}"

# Slack への通知と Healthchecks.io への ping は portfolio-run-report.sh が行う。

if (( ng_count > 0 )); then
  exit 1
fi
