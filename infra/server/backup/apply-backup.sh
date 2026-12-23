#!/usr/bin/env bash
# 本番 VM（portfolio-web）に DB のバックアップのジョブを配置する。sudo で実行する。
# 何度実行しても同じ結果になる。サービスの実行まで成功したときだけ、タイマーを有効にする。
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
SERVER_DIR="$(cd -- "${SCRIPT_DIR}/.." && pwd)"

BACKUP_USER="portfolio_backup"
SCRIPT="portfolio-backup.sh"
SERVICE="portfolio-backup.service"
TIMER="portfolio-backup.timer"
BIN_DIR="/usr/local/sbin"
UNIT_DIR="/etc/systemd/system"
CREDSTORE_DIR="/etc/credstore"
CONF_DIR="/etc/portfolio"
RECIPIENT_FILE="${CONF_DIR}/backup-recipient.txt"
EXPIRES_DIR="${CONF_DIR}/expires.d"
EXPIRES_FILE="${EXPIRES_DIR}/backup-write-url"

stop_unmet() {
  printf '[NG] %s 何も変更せずに終了します。\n' "$1" >&2
  exit 1
}

# 1. 前提を確認する。1 つでも満たさなければ、タイマーも含めて何も変更しない。
for cmd in adduser age cmp curl getent install openssl pg_dump psql runuser stat systemctl systemd-analyze; do
  command -v "${cmd}" >/dev/null 2>&1 || stop_unmet "必要なコマンドがありません: ${cmd}"
done
for name in "${SCRIPT}" "${SERVICE}" "${TIMER}"; do
  [[ -f "${SCRIPT_DIR}/${name}" && -r "${SCRIPT_DIR}/${name}" ]] \
    || stop_unmet "配置元のファイルが見つからないか読めません: ${SCRIPT_DIR}/${name}"
done

# 配置済みのスクリプトが古いと、バックアップの結果や URL の期限が正しく通知されない。
check_deployed() {
  local src="$1" name="${1##*/}" apply_script="$2"
  [[ -f "${src}" && -r "${src}" ]] || stop_unmet "比較するファイルが見つからないか読めません: ${src}"
  cmp -s -- "${src}" "${BIN_DIR}/${name}" \
    || stop_unmet "${BIN_DIR}/${name} がないか、${src} と一致しません。先に ${apply_script} を実行してください。"
}
check_deployed "${SERVER_DIR}/notify/portfolio-run-report.sh" "apply-notify.sh"
check_deployed "${SERVER_DIR}/nginx/portfolio-cert-check.sh" "apply-nginx.sh"
for name in portfolio-run-report.sh portfolio-notify.sh portfolio-ping.sh; do
  [[ -f "${BIN_DIR}/${name}" && -x "${BIN_DIR}/${name}" ]] \
    || stop_unmet "${BIN_DIR}/${name} を実行できません。先に apply-notify.sh を実行してください。"
done

role_count="$(runuser -u postgres -- psql -X -At -v ON_ERROR_STOP=1 -d postgres -c "
  SELECT count(*) FROM pg_roles
  WHERE rolname = '${BACKUP_USER}' AND rolcanlogin AND pg_has_role(oid, 'pg_read_all_data', 'USAGE')")" \
  || stop_unmet "PostgreSQL のロールを確認できません。"
[[ "${role_count}" == "1" ]] \
  || stop_unmet "ロール ${BACKUP_USER} がないか、権限が足りません。先に db/migrate.sh を実行してください。"
map_count="$(runuser -u postgres -- psql -X -At -v ON_ERROR_STOP=1 -d postgres -c "
  SELECT count(*) FROM pg_ident_file_mappings
  WHERE map_name = 'portfolio' AND sys_name = '${BACKUP_USER}' AND pg_username = '${BACKUP_USER}' AND error IS NULL")" \
  || stop_unmet "pg_ident.conf の対応を確認できません。"
[[ "${map_count}" == "1" ]] \
  || stop_unmet "pg_ident.conf に ${BACKUP_USER} の対応がありません。先に apply-postgres.sh を実行してください。"

[[ -d "${CREDSTORE_DIR}" && ! -L "${CREDSTORE_DIR}" && "$(stat -c '%u:%g %a' "${CREDSTORE_DIR}")" == "0:0 700" ]] \
  || stop_unmet "${CREDSTORE_DIR} が root:root 0700 のディレクトリではありません。"
for name in backup-write-url slack-relay-url slack-relay-key hc-ping-backup; do
  path="${CREDSTORE_DIR}/${name}"
  [[ -f "${path}" && ! -L "${path}" && "$(stat -c '%u:%g %a' "${path}")" == "0:0 600" ]] \
    || stop_unmet "${path} が root:root 0600 の通常のファイルではありません。put-credential.sh で配置してください。"
done

is_root_only_writable() {
  local uid="" mode=""
  read -r uid mode < <(stat -c '%u %a' -- "$1") || return 1
  [[ "${uid}" == "0" ]] && (( (8#${mode} & 8#022) == 0 ))
}
# ディレクトリに書き込めると、ファイルを置き換えられるため、ディレクトリも確認する。
for path in "${CONF_DIR}" "${EXPIRES_DIR}"; do
  [[ -d "${path}" && ! -L "${path}" ]] || stop_unmet "${path} がディレクトリとして存在しません。"
  is_root_only_writable "${path}" || stop_unmet "${path} を root 以外も書き換えられます。"
done
for path in "${RECIPIENT_FILE}" "${EXPIRES_FILE}"; do
  [[ -f "${path}" && ! -L "${path}" ]] || stop_unmet "${path} が通常のファイルとして存在しません。"
  is_root_only_writable "${path}" || stop_unmet "${path} を root 以外も書き換えられます。"
done

if passwd_entry="$(getent passwd "${BACKUP_USER}" 2>/dev/null)"; then
  IFS=':' read -r _ _ user_uid _ _ user_home user_shell <<< "${passwd_entry}"
  if [[ "${user_home}" != "/nonexistent" || "${user_shell}" != "/usr/sbin/nologin" ]] || ! [[ "${user_uid}" =~ ^[0-9]+$ ]] || (( user_uid >= 1000 )); then
    stop_unmet "既存のユーザー ${BACKUP_USER} の設定が想定と異なります（UID=${user_uid}, home=${user_home}, shell=${user_shell}）。"
  fi
  getent group "${BACKUP_USER}" >/dev/null 2>&1 \
    || stop_unmet "既存のユーザー ${BACKUP_USER} に対応するグループが見つかりません。"
fi
echo "[OK] 配置元と VM の前提を確認しました。"

# 2. 失敗したら、タイマーを実行前の状態に戻す。有効だったタイマーは止めない。
timer_was_enabled=0
timer_was_active=0
if systemctl is-enabled --quiet "${TIMER}" 2>/dev/null; then
  timer_was_enabled=1
fi
if systemctl is-active --quiet "${TIMER}"; then
  timer_was_active=1
fi
timer_changed=0

cleanup() {
  local rc=$?
  trap '' INT TERM HUP
  if (( rc != 0 )); then
    echo "[NG] バックアップのジョブの反映に失敗しました。" >&2
    if (( timer_changed && ! timer_was_enabled )); then
      systemctl disable "${TIMER}" || echo "[NG] ${TIMER} を無効に戻せませんでした。" >&2
    fi
    if (( timer_changed && ! timer_was_active )); then
      systemctl stop "${TIMER}" || echo "[NG] ${TIMER} を停止できませんでした。" >&2
    fi
    echo "サービスの実行で失敗した場合は、sudo journalctl -u ${SERVICE} -n 50 --no-pager でログを確認してください。" >&2
  fi
}
trap cleanup EXIT
trap 'exit 1' INT TERM HUP

# 3. OS ユーザーを用意し、実行ファイルとユニットを配置する。
if [[ -z "${passwd_entry}" ]]; then
  adduser --system --group --no-create-home --home /nonexistent --shell /usr/sbin/nologin "${BACKUP_USER}"
fi
install -m 0755 -o root -g root -- "${SCRIPT_DIR}/${SCRIPT}" "${BIN_DIR}/"
install -m 0644 -o root -g root -- "${SCRIPT_DIR}/${SERVICE}" "${SCRIPT_DIR}/${TIMER}" "${UNIT_DIR}/"
systemd-analyze verify "${UNIT_DIR}/${SERVICE}" "${UNIT_DIR}/${TIMER}"
systemctl daemon-reload
echo "[OK] ${BACKUP_USER} とファイルを用意しました。"

# 4. 実行中のバックアップがあれば完了を待ち、配置したファイルで 1 回実行する。
while :; do
  state="$(systemctl show -p ActiveState --value "${SERVICE}")"
  case "${state}" in
    activating|active|deactivating|reloading) sleep 1 ;;
    *) break ;;
  esac
done
systemctl start "${SERVICE}"
if [[ "$(systemctl show -p Result --value "${SERVICE}")" != "success" ]]; then
  echo "[NG] ${SERVICE} が成功しませんでした。" >&2
  exit 1
fi
echo "[OK] ${SERVICE} が正常に終了しました。"

# 5. タイマーを有効にする。
timer_changed=1
systemctl enable --now "${TIMER}"
systemctl is-enabled --quiet "${TIMER}"
systemctl is-active --quiet "${TIMER}"
echo "[OK] ${TIMER}: active / enabled"
