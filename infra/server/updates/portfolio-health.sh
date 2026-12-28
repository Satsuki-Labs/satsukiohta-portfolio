#!/usr/bin/env bash
# 本番 VM（portfolio-web）の状態を確認する（portfolio-health.service から実行）。確認する対象は変更しない。
# 記録するのは、Cloudflare の IP アドレスの一覧を最後に取得できた時刻だけ
# （/var/lib/portfolio-health/cloudflare-ips-last-success。portfolio-cloudflare-ips.py が更新する）。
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
import_ng=0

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

# 名前を 10 個まで ", " 区切りで並べ、超えた分は「ほか」と書く。
list_names() {
  local shown
  shown="$(join_comma_space "${@:1:10}")"
  if (( $# > 10 )); then
    shown="${shown} ほか"
  fi
  printf '%s' "${shown}"
}

# 9. 未適用の更新（apt list --upgradable の一覧を、セキュリティ更新、<codename>-updates、Ubuntu 以外に分ける）
#    行の形は「パッケージ名/suite,suite バージョン ...」。Ubuntu の最初のリリース（<codename>）には更新が
#    入らないため、-security も -updates も付かないものは、Ubuntu 以外のリポジトリの更新とみなす。
check_upgradable_packages() {
  local label="入っていない更新"
  local codename="" apt_out="" apt_rc=0 line pkg suites count joined
  local -a security=() updates=() others=() groups=()

  # shellcheck source=/dev/null
  codename="$(. /etc/os-release 2>/dev/null && printf '%s' "${VERSION_CODENAME:-}")" || codename=""
  if [[ -z "${codename}" ]]; then
    report_ng "${label}" "/etc/os-release から codename を読めない"
    return
  fi

  apt_out="$(LC_ALL=C apt list --upgradable 2>/dev/null)" || apt_rc=$?
  if [[ "${apt_rc}" -ne 0 ]]; then
    report_ng "${label}" "apt list --upgradable の実行に失敗した (exit=${apt_rc})"
    return
  fi

  while IFS= read -r line; do
    [[ "${line}" == */* ]] || continue
    pkg="${line%%/*}"
    suites="${line#*/}"
    suites=",${suites%% *},"
    if [[ "${suites}" == *",${codename}-security,"* ]]; then
      security+=("${pkg}")
    elif [[ "${suites}" == *",${codename}-updates,"* ]]; then
      updates+=("${pkg}")
    else
      others+=("${pkg}")
    fi
  done <<< "${apt_out}"

  count=$(( ${#security[@]} + ${#updates[@]} + ${#others[@]} ))
  if (( count == 0 )); then
    report_ok "${label}" "0 件"
    return
  fi

  if (( ${#security[@]} > 0 )); then
    groups+=("セキュリティ更新 ${#security[@]} 件: $(list_names "${security[@]}")")
  fi
  if (( ${#updates[@]} > 0 )); then
    groups+=("${codename}-updates ${#updates[@]} 件: $(list_names "${updates[@]}")")
  fi
  if (( ${#others[@]} > 0 )); then
    groups+=("Ubuntu 以外 ${#others[@]} 件: $(list_names "${others[@]}")")
  fi
  joined="$(printf ' / %s' "${groups[@]}")"
  report_warn "${label}" "${count} 件（${joined# / }）"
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

# 12. Cloudflare の IP アドレスの一覧（違いと、取得・検証の結果を 2 項目に分けて出力する）
check_cloudflare_ips() {
  local list_label="Cloudflare の IP アドレスの一覧"
  local fetch_label="Cloudflare の IP アドレスの一覧の取得"
  local program="/usr/local/sbin/portfolio-cloudflare-ips.py"
  local out="" rc=0 line1="" line2=""
  local list_rest="" list_level="" list_desc=""
  local fetch_rest="" fetch_level="" fetch_desc=""
  local -a lines=()

  if [[ ! -f "${program}" ]]; then
    report_warn "${list_label}" "${program} が存在しないため照合できない"
    report_ng "${fetch_label}" "${program} が存在しない"
    return
  fi
  out="$(/usr/bin/python3 -I "${program}" check)" || rc=$?
  if [[ "${rc}" -ne 0 ]]; then
    report_warn "${list_label}" "${program} が異常終了したため照合できない"
    report_ng "${fetch_label}" "${program} が異常終了した (exit=${rc})"
    return
  fi

  # 出力は「list<TAB><ok|warn|ng><TAB><説明>」と「fetch<TAB><ok|warn|ng><TAB><説明>」の 2 行。
  mapfile -t lines <<< "${out}"
  if [[ -z "${out}" || "${#lines[@]}" -ne 2 ]]; then
    report_warn "${list_label}" "${program} の出力の形が違うため照合できない"
    report_ng "${fetch_label}" "${program} の出力の形が違う"
    return
  fi
  line1="${lines[0]}"
  line2="${lines[1]}"
  if [[ "${line1}" == list$'\t'*$'\t'* && "${line2}" == fetch$'\t'*$'\t'* ]]; then
    list_rest="${line1#list$'\t'}"
    list_level="${list_rest%%$'\t'*}"
    list_desc="${list_rest#*$'\t'}"
    fetch_rest="${line2#fetch$'\t'}"
    fetch_level="${fetch_rest%%$'\t'*}"
    fetch_desc="${fetch_rest#*$'\t'}"
  fi
  if [[ ! "${list_level}" =~ ^(ok|warn|ng)$ || -z "${list_desc}" || "${list_desc}" == *$'\t'* || \
        ! "${fetch_level}" =~ ^(ok|warn|ng)$ || -z "${fetch_desc}" || "${fetch_desc}" == *$'\t'* ]]; then
    report_warn "${list_label}" "${program} の出力の形が違うため照合できない"
    report_ng "${fetch_label}" "${program} の出力の形が違う"
    return
  fi

  case "${list_level}" in
    ok) report_ok "${list_label}" "${list_desc}" ;;
    warn) report_warn "${list_label}" "${list_desc}" ;;
    ng) report_ng "${list_label}" "${list_desc}" ;;
  esac
  case "${fetch_level}" in
    ok) report_ok "${fetch_label}" "${fetch_desc}" ;;
    warn) report_warn "${fetch_label}" "${fetch_desc}" ;;
    ng) report_ng "${fetch_label}" "${fetch_desc}" ;;
  esac
}

# 13. 使われていないシークレット（/etc/credstore/ の直下にあって、どのユニットの LoadCredential= にもないもの）
#     ファイルの中身は開かない。put-credential.sh が強制終了されると、値の入った .tmp.* が残りうるので、
#     . で始まるものも調べる。使用中のものを「使われていない」と知らせないように、ユニットを読めなければ NG にする。
check_unused_credentials() {
  local label="使われていないシークレット"
  local path name names_out find_rc=0 awk_rc=0
  local -a unit_files=() unused=()
  local -A used=()

  while IFS= read -r -d '' path; do
    # リンク先のないシンボリックリンクは、systemd も読まないので飛ばす。
    if [[ -L "${path}" && ! -e "${path}" ]]; then
      continue
    fi
    unit_files+=("${path}")
  done < <(find /etc/systemd/system/ \( -name '*.service' -o -path '*.service.d/*.conf' \) ! -type d -print0 2>/dev/null)
  wait "$!" || find_rc=$?
  if [[ "${find_rc}" -ne 0 ]]; then
    report_ng "${label}" "/etc/systemd/system/ のユニットの検索に失敗した (exit=${find_rc})"
    return
  fi

  if (( ${#unit_files[@]} > 0 )); then
    # 値は「名前」か「名前:パス」。パスがあれば、/etc/credstore/ の中のファイル名を使う。
    names_out="$(awk '
      /^[[:space:]]*LoadCredential[[:space:]]*=/ {
        value = $0
        sub(/^[^=]*=[[:space:]]*/, "", value)
        sub(/[[:space:]]+$/, "", value)
        if (index(value, ":") > 0) {
          value = substr(value, index(value, ":") + 1)
          sub(/^\/etc\/credstore\//, "", value)
        }
        if (value != "" && index(value, "/") == 0) {
          print value
        }
      }
    ' "${unit_files[@]}" 2>/dev/null)" || awk_rc=$?
    if [[ "${awk_rc}" -ne 0 ]]; then
      report_ng "${label}" "ユニットの読み取りに失敗した (exit=${awk_rc})"
      return
    fi
    while IFS= read -r name; do
      [[ -n "${name}" ]] || continue
      # 「@」や「*」という名前が、配列全体の指定と解釈されないように、前に文字を付ける。
      used["name:${name}"]=1
    done <<< "${names_out}"
  fi
  if (( ${#used[@]} == 0 )); then
    report_ng "${label}" "LoadCredential= を書いたユニットが 1 つも見つからない"
    return
  fi

  while IFS= read -r -d '' name; do
    if [[ -z "${used["name:${name}"]+x}" ]]; then
      unused+=("${name//[^A-Za-z0-9._-]/?}")
    fi
  done < <(find /etc/credstore/ -mindepth 1 -maxdepth 1 -printf '%f\0' 2>/dev/null)
  wait "$!" || find_rc=$?
  if [[ "${find_rc}" -ne 0 ]]; then
    report_ng "${label}" "/etc/credstore/ を読めない (exit=${find_rc})"
    return
  fi

  if (( ${#unused[@]} == 0 )); then
    report_ok "${label}" "なし"
  else
    mapfile -t unused < <(printf '%s\n' "${unused[@]}" | LC_ALL=C sort)
    report_warn "${label}" "${#unused[@]} 件（$(list_names "${unused[@]}")）"
  fi
}

# 14. 日次の取り込み（前日の日次ジョブの実行結果と、手動での取り込みが必要な日）
check_import_status() {
  local label="日次の取り込み"
  local program="/usr/local/sbin/portfolio-import-status.py"
  local out="" rc=0 level="" description=""

  if [[ ! -f "${program}" ]]; then
    import_ng=1
    report_ng "${label}" "${program} が存在しない"
    return
  fi
  out="$(/usr/bin/python3 -I "${program}")" || rc=$?
  if [[ "${rc}" -ne 0 ]]; then
    import_ng=1
    report_ng "${label}" "${program} が異常終了した (exit=${rc})"
    return
  fi

  # 出力は「ok、warn、ng のどれか」<TAB>「説明」の 1 行。
  level="${out%%$'\t'*}"
  description="${out#*$'\t'}"
  if [[ "${out}" != *$'\t'* || "${out}" == *$'\n'* || -z "${description}" || "${description}" == *$'\t'* ]]; then
    level=""
  fi
  case "${level}" in
    ok) report_ok "${label}" "${description}" ;;
    warn) report_warn "${label}" "${description}" ;;
    ng)
      import_ng=1
      report_ng "${label}" "${description}"
      ;;
    *)
      import_ng=1
      report_ng "${label}" "${program} の出力の形が違う"
      ;;
  esac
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
check_cloudflare_ips
check_unused_credentials
check_import_status

printf 'portfolio-health: OK: %d / 要確認: %d / NG: %d\n' "${ok_count}" "${warn_count}" "${ng_count}"

# Slack への通知と Healthchecks.io への ping は portfolio-run-report.sh が行う。
# 「日次の取り込み」だけが NG のときは、終了コードを 0 にする。
if (( ng_count > import_ng )); then
  exit 1
fi
