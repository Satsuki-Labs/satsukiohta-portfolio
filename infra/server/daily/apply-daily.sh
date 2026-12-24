#!/usr/bin/env bash
# 本番 VM（portfolio-web）に日次ジョブのユニットを配置する。sudo で実行する。
# 初回の実行まで成功したときだけタイマーを有効にする。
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

BIN="/opt/portfolio/current/bin/portfolio-daily"
DAILY_USER="portfolio_daily"
SERVICE="portfolio-daily@auto.service"
TEMPLATE="portfolio-daily@.service"
ENV_FILE="/etc/portfolio/daily.env"
SETTINGS=(UPTIMEROBOT_MONITOR_ID RESOURCE_USAGE_START_DATE KERNEL_LOG_START_DATE NGINX_LOG_START_DATE
  CLOUDFLARE_HTTP_REQUESTS_START_DATE CLOUDFLARE_FIREWALL_EVENTS_START_DATE HONEYPOT_START_DATE)
TIMER="portfolio-daily.timer"
UNIT_DIR="/etc/systemd/system"

timer_was_active=0
changing=0

cleanup() {
  local rc=$?
  # SSH の切断などでメッセージを出力できなくても、タイマーの再開か無効化は必ず行う。
  set +e
  trap '' INT TERM HUP PIPE
  if (( rc == 0 )); then
    return
  fi
  if (( ! changing )); then
    echo "[NG] 日次ジョブの反映を中止しました。ユニットは変更していません。" >&2
    if (( timer_was_active )); then
      systemctl start "${TIMER}" || echo "[NG] ${TIMER} を再開できませんでした。systemctl status ${TIMER} で確認してください。" >&2
    fi
  else
    echo "[NG] 日次ジョブの反映に失敗しました。タイマーを無効にします。" >&2
    if [[ -e "${UNIT_DIR}/${TIMER}" ]] || systemctl is-enabled --quiet "${TIMER}"; then
      systemctl disable --now "${TIMER}" || echo "[NG] ${TIMER} を無効にできませんでした。systemctl status ${TIMER} で確認してください。" >&2
    fi
    echo "sudo journalctl -u ${SERVICE} -n 50 --no-pager でログを確認してください。" >&2
  fi
  exit 1
}
trap cleanup EXIT
trap 'exit 1' INT TERM HUP

# 同じ設定が複数あれば、systemd と同じく最後の値を使う。
setting() {
  sed -n "s/^$1=//p" "${ENV_FILE}" | tail -n 1
}

valid_setting() {
  local value
  value="$(setting "$1")"
  if [[ "${value}" == "none" ]]; then
    return 0
  fi
  if [[ "$1" == "UPTIMEROBOT_MONITOR_ID" ]]; then
    [[ "${value}" =~ ^[0-9]+$ ]]
  else
    [[ "${value}" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ && "$(date -d "${value}" +%F 2>/dev/null)" == "${value}" ]]
  fi
}

query() {
  runuser -u postgres -- psql -X -At -v ON_ERROR_STOP=1 -d portfolio -c "$1"
}

# 再適用時は、設定を失った状態でタイマーやユニットを変更しない。
if [[ -L "${ENV_FILE}" || ( -e "${ENV_FILE}" && ! -f "${ENV_FILE}" ) ]]; then
  echo "[NG] ${ENV_FILE} が通常ファイルではありません。" >&2
  exit 1
fi
if [[ ! -f "${ENV_FILE}" && ( -e "${UNIT_DIR}/${TIMER}" || -L "${UNIT_DIR}/${TIMER}" ) ]]; then
  echo "[NG] ${ENV_FILE} がありません。設定を復元してから再実行してください。" >&2
  exit 1
fi
if [[ -f "${ENV_FILE}" ]]; then
  missing=()
  settings_ok=1
  for name in "${SETTINGS[@]}"; do
    if ! grep -q "^${name}=" "${ENV_FILE}"; then
      missing+=("${name}=none")
      settings_ok=0
    elif ! valid_setting "${name}"; then
      echo "[NG] ${ENV_FILE} の ${name} の形式が正しくありません。" >&2
      settings_ok=0
    fi
  done
  if (( ${#missing[@]} > 0 )); then
    echo "[NG] ${ENV_FILE} に次の行を足してから再実行してください。" >&2
    printf '%s\n' "${missing[@]}" >&2
  fi
  if (( ! settings_ok )); then
    exit 1
  fi
fi

# 1. 定期実行を止め、実行中のジョブがあれば完了を待つ。
if systemctl is-active --quiet "${TIMER}"; then
  timer_was_active=1
  systemctl stop "${TIMER}"
fi
while true; do
  running="$(systemctl list-units --no-legend --no-pager --plain --state=activating,active,deactivating,reloading 'portfolio-daily@*.service')"
  [[ -n "${running}" ]] || break
  sleep 1
done

# 2. 配置元と VM の前提を確認する。秘密情報はファイルの有無だけを調べる。
for cmd in adduser getent install systemctl systemd-analyze runuser psql grep; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "[NG] 必要なコマンドがありません: ${cmd}" >&2
    exit 1
  fi
done
for src in "${SCRIPT_DIR}/${TEMPLATE}" "${SCRIPT_DIR}/${TIMER}"; do
  if [[ ! -f "${src}" || ! -r "${src}" ]]; then
    echo "[NG] 配置元のファイルが見つからないか読めません: ${src}" >&2
    exit 1
  fi
done
for file in "${BIN}" /usr/local/sbin/portfolio-notify.sh /usr/local/sbin/portfolio-ping.sh; do
  if [[ ! -f "${file}" || ! -x "${file}" ]]; then
    echo "[NG] ${file} を実行できません。" >&2
    exit 1
  fi
done
for dir in /var/log/nginx /var/log/journal; do
  if [[ ! -d "${dir}" ]]; then
    echo "[NG] ${dir} がありません。" >&2
    exit 1
  fi
done
for name in slack-relay-url slack-relay-key hc-ping-daily uptimerobot-api-key cloudflare-api-token honeypot-read-url; do
  if [[ ! -f "/etc/credstore/${name}" || -L "/etc/credstore/${name}" ]]; then
    echo "[NG] /etc/credstore/${name} が通常ファイルとして存在しません。" >&2
    exit 1
  fi
done
applied="$(query "SELECT count(*) FROM schema_migrations WHERE (migration_number, file_name) IN (
  (12, '0012_add_uptimerobot_task.sql'), (13, '0013_create_outage_events.sql'),
  (14, '0014_create_response_time_samples.sql'), (15, '0015_create_daily_availability.sql'),
  (16, '0016_add_response_time_samples_sampled_at_check.sql'), (17, '0017_add_cloudflare_tasks.sql'),
  (18, '0018_create_cloudflare_block_counts.sql'), (19, '0019_create_cloudflare_status_counts.sql'),
  (21, '0021_add_honeypot_task.sql'), (22, '0022_create_honeypot_references.sql'),
  (23, '0023_create_honeypot_counts.sql'))")"
if [[ "${applied}" != "11" ]]; then
  echo "[NG] マイグレーション 0012〜0019、0021〜0023 を確認できません。" >&2
  exit 1
fi
echo "[OK] 配置元と VM の前提を確認しました。"

# 3. OS ユーザーを用意する。
changing=1
if passwd_entry="$(getent passwd "${DAILY_USER}" 2>/dev/null)"; then
  IFS=':' read -r _ _ user_uid _ _ user_home user_shell <<< "${passwd_entry}"
  if [[ "${user_home}" != "/nonexistent" || "${user_shell}" != "/usr/sbin/nologin" ]] || ! [[ "${user_uid}" =~ ^[0-9]+$ ]] || (( user_uid >= 1000 )); then
    echo "Error: 既存のユーザー ${DAILY_USER} の設定が想定と異なります（UID=${user_uid}, home=${user_home}, shell=${user_shell}）。" >&2
    exit 1
  fi
  if ! getent group "${DAILY_USER}" >/dev/null 2>&1; then
    echo "Error: 既存のユーザー ${DAILY_USER} に対応するグループが見つかりません。" >&2
    exit 1
  fi
else
  adduser --system --group --no-create-home --home /nonexistent --shell /usr/sbin/nologin "${DAILY_USER}"
fi
echo "[OK] ${DAILY_USER} を用意しました。"

# 4. 初回だけ、取り込みを無効にした設定ファイルを作成する。既存の設定ファイルは source しない。
if [[ ! -e "${ENV_FILE}" ]]; then
  if [[ ! -d /etc/portfolio ]]; then
    install -d -m 0755 -o root -g root /etc/portfolio
  fi
  (set -C; printf '%s=none\n' "${SETTINGS[@]}" > "${ENV_FILE}")
  chown root:root "${ENV_FILE}"
  chmod 0644 "${ENV_FILE}"
fi
for name in "${SETTINGS[@]}"; do
  case "${name}" in
    UPTIMEROBOT_MONITOR_ID) label="UptimeRobot の取り込み" ;;
    RESOURCE_USAGE_START_DATE) label="使用率の集計" ;;
    KERNEL_LOG_START_DATE) label="iptables のログの取り込み" ;;
    NGINX_LOG_START_DATE) label="Nginx のログの取り込み" ;;
    CLOUDFLARE_HTTP_REQUESTS_START_DATE) label="Cloudflare のステータスコード別の件数の取り込み" ;;
    CLOUDFLARE_FIREWALL_EVENTS_START_DATE) label="Cloudflare のブロック数の取り込み" ;;
    HONEYPOT_START_DATE) label="ハニーポットの取り込み" ;;
  esac
  if [[ "$(setting "${name}")" == "none" ]]; then
    echo "[OK] ${label}は無効です。"
  else
    echo "[OK] ${label}は有効です。"
  fi
done

install -m 0644 -o root -g root -- "${SCRIPT_DIR}/${TEMPLATE}" "${SCRIPT_DIR}/${TIMER}" "${UNIT_DIR}/"
systemd-analyze verify "${UNIT_DIR}/${TEMPLATE}" "${UNIT_DIR}/${TIMER}"
systemctl daemon-reload

# 5. oneshot の終了と結果を確認してからタイマーを起動する。
systemctl start "${SERVICE}"
if [[ "$(systemctl show -p Result --value "${SERVICE}")" != "success" ]]; then
  echo "[NG] ${SERVICE} が成功しませんでした。" >&2
  exit 1
fi
echo "[OK] ${SERVICE} が正常に終了しました。"
systemctl enable --now "${TIMER}"
systemctl is-enabled --quiet "${TIMER}"
systemctl is-active --quiet "${TIMER}"
echo "[OK] ${TIMER}: active / enabled"
