#!/usr/bin/env bash
# 本番 VM（portfolio-web）のファイアウォール（rules.v4 / rules.v6 と起動用ユニット）を適用する。
# 自動ロールバック（10分）を設定してから適用し、アドレスの取得と外部への疎通を確認する。sudo で実行する。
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
LIB_DIR="$(cd -- "${SCRIPT_DIR}/../lib" && pwd)"
CONFIRM_SCRIPT="${LIB_DIR}/confirm-change.sh"
CHECK_IPV6_SCRIPT="${SCRIPT_DIR}/../base/check-ipv6-reach.sh"
README_PATH="${SCRIPT_DIR}/README.md"

SRC_RULES_V4="${SCRIPT_DIR}/rules.v4"
SRC_RULES_V6="${SCRIPT_DIR}/rules.v6"
SRC_SCRIPT="${SCRIPT_DIR}/portfolio-firewall.sh"
SRC_SERVICE="${SCRIPT_DIR}/portfolio-firewall.service"

FW_ETC_DIR="/etc/portfolio/firewall"
TARGET_RULES_V4="${FW_ETC_DIR}/rules.v4"
TARGET_RULES_V6="${FW_ETC_DIR}/rules.v6"
TARGET_SCRIPT="/usr/local/sbin/portfolio-firewall.sh"
TARGET_SERVICE="/etc/systemd/system/portfolio-firewall.service"
SERVICE_NAME="portfolio-firewall.service"

ROLLBACK_NAME="firewall"
ROLLBACK_SECONDS=600

# shellcheck source=/dev/null
source "${LIB_DIR}/rollback.sh"

# 0. 必要なコマンドと配置元のファイルを確認する（パッケージはインストールしない）。
if ! command -v ipset >/dev/null 2>&1; then
  echo "Error: ipset コマンドが見つかりません。何も変更せずに終了します。" >&2
  echo "先に ${README_PATH} の「ipset を入れる」の手順を実行してから、もう一度動かしてください。" >&2
  exit 1
fi

for cmd in iptables ip6tables iptables-save ip6tables-save iptables-restore ip6tables-restore systemctl; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "Error: Required command not found: ${cmd}" >&2
    exit 1
  fi
done

for src in "${SRC_RULES_V4}" "${SRC_RULES_V6}" "${SRC_SCRIPT}" "${SRC_SERVICE}"; do
  if [[ ! -f "${src}" ]]; then
    echo "Error: Required source file not found: ${src}" >&2
    exit 1
  fi
done

# 1. 初回かどうかを判定し、初回なら未知のルールがないことを確認する。
is_first_time=0
if [[ ! -d "${FW_ETC_DIR}" ]]; then
  is_first_time=1
fi

if [[ "${is_first_time}" -eq 1 ]]; then
  ipt4_rules="$(iptables -S)"
  ipt6_rules="$(ip6tables -S)"
  if grep -Eq '^-(A|N) ' <<< "${ipt4_rules}" || grep -Eq '^-(A|N) ' <<< "${ipt6_rules}"; then
    echo "Error: 未知の iptables または ip6tables のルールがあります。何も変更せずに終了します。" >&2
    echo "現在のルール（iptables -S / ip6tables -S）を確認してください。" >&2
    exit 1
  fi
fi

# 2. ロールバック用のバックアップとロールバックスクリプトを作成する。
assert_rollback_not_active "${ROLLBACK_NAME}"

state_dir="$(rollback_state_dir "${ROLLBACK_NAME}")"
files_dir="${state_dir}/files"
rollback_script="${state_dir}/rollback.sh"

install -d -m 0700 "${state_dir}"
rm -rf -- "${files_dir}"
install -d -m 0700 "${files_dir}"

iptables-save > "${state_dir}/iptables.save"
ip6tables-save > "${state_dir}/ip6tables.save"
ipset save > "${state_dir}/ipset.save"

if [[ -d "${FW_ETC_DIR}" ]]; then
  cp -a -- "${FW_ETC_DIR}" "${files_dir}/etc_portfolio_firewall"
fi
if [[ -f "${TARGET_SCRIPT}" ]]; then
  cp -p -- "${TARGET_SCRIPT}" "${files_dir}/portfolio-firewall.sh"
fi
if [[ -f "${TARGET_SERVICE}" ]]; then
  cp -p -- "${TARGET_SERVICE}" "${files_dir}/portfolio-firewall.service"
fi

if systemctl is-enabled --quiet "${SERVICE_NAME}" 2>/dev/null; then
  printf 'yes\n' > "${state_dir}/unit-enabled"
else
  printf 'no\n' > "${state_dir}/unit-enabled"
fi
printf '%d\n' "${is_first_time}" > "${state_dir}/first-time"

cat <<'EOF' > "${rollback_script}"
#!/usr/bin/env bash
# apply-firewall.sh が作成した自動ロールバック用スクリプト。
# 締め出されているときに動くため、途中の1つが失敗しても残りを続ける（set -e は付けない）。
set -uo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: Must be run as root." >&2
  exit 1
fi

STATE_DIR="/var/lib/portfolio/rollback/firewall"
FILES_DIR="${STATE_DIR}/files"
SERVICE_NAME="portfolio-firewall.service"

rc=0
run_step() {
  if ! "$@"; then
    echo "Warning: rollback command failed: $*" >&2
    rc=1
  fi
}

first_time="0"
if [[ -f "${STATE_DIR}/first-time" ]]; then
  first_time="$(tr -d '[:space:]' < "${STATE_DIR}/first-time")"
fi

unit_enabled="no"
if [[ -f "${STATE_DIR}/unit-enabled" ]]; then
  unit_enabled="$(tr -d '[:space:]' < "${STATE_DIR}/unit-enabled")"
fi

flush_filter_tables() {
  run_step iptables -t filter -P INPUT ACCEPT
  run_step iptables -t filter -P FORWARD ACCEPT
  run_step iptables -t filter -P OUTPUT ACCEPT
  run_step iptables -t filter -F
  run_step iptables -t filter -X
  run_step ip6tables -t filter -P INPUT ACCEPT
  run_step ip6tables -t filter -P FORWARD ACCEPT
  run_step ip6tables -t filter -P OUTPUT ACCEPT
  run_step ip6tables -t filter -F
  run_step ip6tables -t filter -X
}

if [[ "${first_time}" == "1" ]]; then
  if [[ -f "/etc/systemd/system/${SERVICE_NAME}" ]]; then
    run_step systemctl disable "${SERVICE_NAME}"
    run_step systemctl stop "${SERVICE_NAME}"
  fi
  run_step rm -f -- "/etc/systemd/system/${SERVICE_NAME}"
  run_step rm -f -- /usr/local/sbin/portfolio-firewall.sh
  run_step rm -rf -- /etc/portfolio/firewall
  run_step systemctl daemon-reload
  systemctl reset-failed "${SERVICE_NAME}" 2>/dev/null || true

  flush_filter_tables

  if ipset list -n cloudflare-v6 >/dev/null 2>&1; then
    run_step ipset destroy cloudflare-v6
  fi
else
  if [[ -d "${FILES_DIR}/etc_portfolio_firewall" ]]; then
    run_step install -d -m 0755 /etc/portfolio/firewall
    for f in /etc/portfolio/firewall/* /etc/portfolio/firewall/.[!.]* /etc/portfolio/firewall/..?*; do
      [[ -e "${f}" || -L "${f}" ]] || continue
      base="${f##*/}"
      if [[ ! -e "${FILES_DIR}/etc_portfolio_firewall/${base}" && ! -L "${FILES_DIR}/etc_portfolio_firewall/${base}" ]]; then
        run_step rm -rf -- "${f}"
      fi
    done
    run_step cp -a -- "${FILES_DIR}/etc_portfolio_firewall/." /etc/portfolio/firewall/
  fi

  if [[ -f "${FILES_DIR}/portfolio-firewall.sh" ]]; then
    run_step install -d -m 0755 /usr/local/sbin
    run_step cp -p -- "${FILES_DIR}/portfolio-firewall.sh" /usr/local/sbin/portfolio-firewall.sh
  else
    run_step rm -f -- /usr/local/sbin/portfolio-firewall.sh
  fi

  if [[ -f "${FILES_DIR}/portfolio-firewall.service" ]]; then
    run_step cp -p -- "${FILES_DIR}/portfolio-firewall.service" "/etc/systemd/system/${SERVICE_NAME}"
  else
    if [[ -f "/etc/systemd/system/${SERVICE_NAME}" ]]; then
      run_step systemctl disable "${SERVICE_NAME}"
      run_step systemctl stop "${SERVICE_NAME}"
    fi
    run_step rm -f -- "/etc/systemd/system/${SERVICE_NAME}"
  fi

  run_step systemctl daemon-reload

  if [[ -f "${FILES_DIR}/portfolio-firewall.service" ]]; then
    if [[ "${unit_enabled}" == "yes" ]]; then
      run_step systemctl enable "${SERVICE_NAME}"
    else
      run_step systemctl disable "${SERVICE_NAME}"
    fi
  fi
  systemctl reset-failed "${SERVICE_NAME}" 2>/dev/null || true

  # 使われている ipset は削除できないため、先にルールを空にしてから復元する。
  flush_filter_tables

  if ipset list -n cloudflare-v6 >/dev/null 2>&1; then
    run_step ipset destroy cloudflare-v6
  fi

  if [[ -s "${STATE_DIR}/ipset.save" ]]; then
    if ! ipset restore -exist < "${STATE_DIR}/ipset.save"; then
      echo "Warning: ipset restore failed." >&2
      rc=1
    fi
  fi
  if [[ -s "${STATE_DIR}/iptables.save" ]]; then
    if ! iptables-restore < "${STATE_DIR}/iptables.save"; then
      echo "Warning: iptables-restore failed." >&2
      rc=1
    fi
  fi
  if [[ -s "${STATE_DIR}/ip6tables.save" ]]; then
    if ! ip6tables-restore < "${STATE_DIR}/ip6tables.save"; then
      echo "Warning: ip6tables-restore failed." >&2
      rc=1
    fi
  fi
fi

exit "${rc}"
EOF
chmod 0700 "${rollback_script}"

# 3. 10分後に自動ロールバックするタイマーを設定する。
arm_rollback "${ROLLBACK_NAME}" "${ROLLBACK_SECONDS}" "${rollback_script}"

# 以降（手順 4 と 5）は、途中で失敗しても必ず手順 6 の案内まで進める。
ok_count=0
warn_count=0
ng_count=0

report_ok() {
  ok_count=$((ok_count + 1))
  printf '[OK] %s: %s\n' "$1" "$2"
}

report_warn() {
  warn_count=$((warn_count + 1))
  printf '[要確認] %s: %s\n' "$1" "$2"
}

report_ng() {
  ng_count=$((ng_count + 1))
  printf '[NG] %s: %s\n' "$1" "$2"
}

start_time="$(date -u '+%Y-%m-%d %H:%M:%S UTC')"

# 4. ルールのファイル、起動用スクリプト、ユニットを配置し、有効化・再起動する。
echo "=== ファイアウォールの配置と反映 ==="
apply_ok=1
if ! install -d -m 0755 "${FW_ETC_DIR}"; then apply_ok=0; fi
if ! install -m 0644 -o root -g root "${SRC_RULES_V4}" "${TARGET_RULES_V4}"; then apply_ok=0; fi
if ! install -m 0644 -o root -g root "${SRC_RULES_V6}" "${TARGET_RULES_V6}"; then apply_ok=0; fi
if ! install -d -m 0755 /usr/local/sbin; then apply_ok=0; fi
if ! install -m 0755 -o root -g root "${SRC_SCRIPT}" "${TARGET_SCRIPT}"; then apply_ok=0; fi
if ! install -m 0644 -o root -g root "${SRC_SERVICE}" "${TARGET_SERVICE}"; then apply_ok=0; fi
if ! systemctl daemon-reload; then apply_ok=0; fi
if ! systemctl enable "${SERVICE_NAME}"; then apply_ok=0; fi
if ! systemctl restart "${SERVICE_NAME}"; then apply_ok=0; fi

if [[ "${apply_ok}" -eq 1 ]]; then
  report_ok "ユニットの配置と反映" "${SERVICE_NAME} を有効化して起動した"
else
  report_ng "ユニットの配置と反映" "配置または ${SERVICE_NAME} の起動に失敗した"
fi
echo

# 5. 反映後の確認を行う（どれが失敗しても止めずに最後まで進む）。
echo "=== 読み込まれたルールと ipset ==="
echo "--- iptables -S ---"
if ! iptables -S; then
  report_ng "iptables -S" "ルールの取得に失敗した"
fi
echo
echo "--- ip6tables -S ---"
if ! ip6tables -S; then
  report_ng "ip6tables -S" "ルールの取得に失敗した"
fi
echo

if ipset_out="$(ipset list cloudflare-v6 2>&1)"; then
  cf_count="$(awk -F':[[:space:]]*' '$1 == "Number of entries" { print $2; exit }' <<< "${ipset_out}")"
  report_ok "ipset cloudflare-v6" "存在あり (件数=${cf_count:-不明})"
else
  report_ng "ipset cloudflare-v6" "取得に失敗した"
fi
echo

echo "=== アドレスと DHCP の確認 ==="
v6_default_route="$(ip -6 route show default 2>/dev/null || true)"
primary_iface="$(awk '{ for (i = 1; i < NF; i++) if ($i == "dev") { print $(i + 1); exit } }' <<< "${v6_default_route}")"

if [[ -n "${primary_iface}" ]]; then
  v6_global_before="$(ip -6 addr show dev "${primary_iface}" scope global 2>/dev/null || true)"
else
  v6_global_before="$(ip -6 addr show scope global 2>/dev/null || true)"
fi
v6_count_before="$(awk '/inet6 / { c++ } END { print c + 0 }' <<< "${v6_global_before}")"
if (( v6_count_before >= 1 )); then
  report_ok "IPv6 グローバルアドレス（反映直後）" "あり (${v6_count_before} 件)"
else
  report_ng "IPv6 グローバルアドレス（反映直後）" "見つからない"
fi

if [[ -z "${primary_iface}" ]]; then
  report_ng "アドレスの受け取り（networkctl renew）" "既定の IPv6 経路の口を取得できなかった"
else
  renew_rc=0
  networkctl renew "${primary_iface}" >/dev/null 2>&1 || renew_rc=$?
  if [[ "${renew_rc}" -ne 0 ]]; then
    report_ng "アドレスの受け取り（networkctl renew ${primary_iface}）" "実行に失敗した (exit=${renew_rc})"
  else
    sleep 5
    v6_after="$(ip -6 addr show dev "${primary_iface}" scope global 2>/dev/null || true)"
    v4_after="$(ip -4 addr show dev "${primary_iface}" scope global 2>/dev/null || true)"
    v6_after_count="$(awk '/inet6 / { c++ } END { print c + 0 }' <<< "${v6_after}")"
    v4_after_count="$(awk '/inet / { c++ } END { print c + 0 }' <<< "${v4_after}")"
    if (( v6_after_count >= 1 && v4_after_count >= 1 )); then
      report_ok "アドレスの受け取り（networkctl renew ${primary_iface}）" "5秒後に IPv6 グローバル (${v6_after_count} 件) と IPv4 (${v4_after_count} 件) あり"
    else
      report_ng "アドレスの受け取り（networkctl renew ${primary_iface}）" "5秒後のアドレス不足 (IPv6=${v6_after_count}, IPv4=${v4_after_count})"
    fi
  fi
fi
echo

echo "=== カーネルログの確認（DHCP / DHCPv6 の破棄有無） ==="
klog_rc=0
klog_out="$(journalctl -k --no-pager --since "${start_time}" 2>/dev/null)" || klog_rc=$?
if [[ "${klog_rc}" -ne 0 ]]; then
  report_warn "カーネルログの確認" "journalctl -k の取得に失敗した (exit=${klog_rc})"
else
  drop6_546="$(awk '/portfolio-drop6 / && /(^|[[:space:]])DPT=546([[:space:]]|$)/ { c++ } END { print c + 0 }' <<< "${klog_out}")"
  drop4_68="$(awk '/portfolio-drop4 / && /(^|[[:space:]])DPT=68([[:space:]]|$)/ { c++ } END { print c + 0 }' <<< "${klog_out}")"
  if (( drop6_546 > 0 || drop4_68 > 0 )); then
    report_ng "アドレス受け取りの破棄ログ" "破棄ログあり (portfolio-drop6 DPT=546: ${drop6_546} 件, portfolio-drop4 DPT=68: ${drop4_68} 件)"
  else
    report_ok "アドレス受け取りの破棄ログ" "該当なし (portfolio-drop6 DPT=546: 0 件, portfolio-drop4 DPT=68: 0 件)"
  fi
fi
echo

echo "=== 外への到達確認（check-ipv6-reach.sh） ==="
if [[ -f "${CHECK_IPV6_SCRIPT}" ]]; then
  reach_rc=0
  bash "${CHECK_IPV6_SCRIPT}" || reach_rc=$?
  if [[ "${reach_rc}" -eq 0 ]]; then
    report_ok "外への到達確認" "check-ipv6-reach.sh がすべて OK"
  else
    report_ng "外への到達確認" "check-ipv6-reach.sh に NG あり (exit=${reach_rc})"
  fi
else
  report_ng "外への到達確認" "スクリプトが見つからない (${CHECK_IPV6_SCRIPT})"
fi
echo

# 6. 結果と次の手順を案内する。
echo "=== 確認結果 ==="
printf 'OK: %d / 要確認: %d / NG: %d\n' "${ok_count}" "${warn_count}" "${ng_count}"
echo

if (( ng_count > 0 )); then
  echo "NG がある。確定せず、10分後に戻るのを待つ。"
  exit 1
fi

if (( warn_count > 0 )); then
  echo "要確認の項目がある。内容を確認したうえで確定するか判断すること。"
fi
echo "今のセッションを閉じずに、別の端末から Tailscale で入れることを確かめ、"
echo "sudo ${CONFIRM_SCRIPT} firewall を打つ。打たなければ10分後に戻る。"
