#!/usr/bin/env bash
# 本番 VM（portfolio-web）にデプロイジョブを配置する。sudo で実行する。
# 初回の実行まで成功したときだけ、タイマーを有効にする。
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

SRC_BIN="${SCRIPT_DIR}/portfolio-deploy"
DEPLOY_USER="portfolio_deploy"
SERVICE="portfolio-deploy.service"
TIMER="portfolio-deploy.timer"
RULE="50-portfolio-deploy.rules"
UNIT_DIR="/etc/systemd/system"
RULE_DIR="/etc/polkit-1/rules.d"
OPT_ROOT="/opt/portfolio"
MIGRATE_DST="/usr/local/sbin/portfolio-migrate.sh"

stop_unmet() {
  printf '[NG] %s 何も変更せずに終了します。\n' "$1" >&2
  exit 1
}

# 1. 配置元と VM の前提を確認する。1 つでも満たさなければ、タイマーも含めて何も変更しない。
for cmd in od adduser getent install systemctl systemd-analyze runuser psql; do
  command -v "${cmd}" >/dev/null 2>&1 || stop_unmet "必要なコマンドがありません: ${cmd}"
done
for src in "${SRC_BIN}" "${SCRIPT_DIR}/${SERVICE}" "${SCRIPT_DIR}/${TIMER}" "${SCRIPT_DIR}/${RULE}"; do
  [[ -f "${src}" && -r "${src}" ]] || stop_unmet "配置元のファイルが見つからないか読めません: ${src}"
done

# VM（~/server/deploy と ~/db）とリポジトリ（infra/server/deploy と db）の順に探す。
MIGRATE_SRC=""
for candidate in "${SCRIPT_DIR}/../../db/migrate.sh" "${SCRIPT_DIR}/../../../db/migrate.sh"; do
  if [[ -f "${candidate}" && ! -L "${candidate}" && -r "${candidate}" ]]; then
    MIGRATE_SRC="${candidate}"
    break
  fi
done
[[ -n "${MIGRATE_SRC}" ]] || stop_unmet "db/migrate.sh が見つかりません。"

elf_raw="$(od -An -tx1 -N20 -- "${SRC_BIN}" 2>/dev/null || true)"
elf_flat="${elf_raw//$'\n'/ }"
read -r -a elf_bytes <<< "${elf_flat}"
if (( ${#elf_bytes[@]} < 20 )) || \
   [[ "${elf_bytes[0]}" != "7f" || "${elf_bytes[1]}" != "45" || "${elf_bytes[2]}" != "4c" || "${elf_bytes[3]}" != "46" || \
      "${elf_bytes[4]}" != "02" || "${elf_bytes[5]}" != "01" || \
      "${elf_bytes[18]}" != "3e" || "${elf_bytes[19]}" != "00" ]]; then
  stop_unmet "${SRC_BIN} は ELF x86-64 の実行ファイルではありません。"
fi

if [[ "$(systemctl show -p LoadState --value portfolio-api.service)" != "loaded" ]]; then
  stop_unmet "先に apply-api.sh で API のユニットを配置してください。"
fi
for script in /usr/local/sbin/portfolio-notify.sh /usr/local/sbin/portfolio-ping.sh; do
  [[ -f "${script}" && -x "${script}" ]] || stop_unmet "${script} を実行できません。"
done
for name in slack-relay-url slack-relay-key hc-ping-deploy; do
  [[ -f "/etc/credstore/${name}" && ! -L "/etc/credstore/${name}" ]] \
    || stop_unmet "/etc/credstore/${name} が通常ファイルとして存在しません。"
done

sm_count="$(runuser -u postgres -- psql -X -At -v ON_ERROR_STOP=1 -d portfolio -c "
  SELECT count(*) FROM schema_migrations WHERE migration_number = 5 AND file_name = '0005_grant_schema_migrations.sql'")" \
  || stop_unmet "schema_migrations を確認できません。"
[[ "${sm_count}" == "1" ]] || stop_unmet "マイグレーション 0005 を確認できません。"

migrate_role_count="$(runuser -u postgres -- psql -X -At -v ON_ERROR_STOP=1 -d postgres -c "
  SELECT count(*) FROM pg_roles
  WHERE rolname = 'portfolio_migrate'
    AND rolcanlogin
    AND NOT rolsuper
    AND pg_has_role(oid, 'portfolio_owner', 'SET')
    AND NOT pg_has_role(oid, 'portfolio_owner', 'USAGE')")" \
  || stop_unmet "PostgreSQL のロール portfolio_migrate を確認できません。"
[[ "${migrate_role_count}" == "1" ]] \
  || stop_unmet "ロール portfolio_migrate がないか、権限の設定が足りません。先に apply-postgres.sh と db/migrate.sh --roles を実行してください。"

migrate_map_count="$(runuser -u postgres -- psql -X -At -v ON_ERROR_STOP=1 -d postgres -c "
  SELECT count(DISTINCT sys_name) FROM pg_ident_file_mappings
  WHERE map_name = 'portfolio'
    AND pg_username = 'portfolio_migrate'
    AND sys_name IN ('portfolio_deploy', 'postgres')
    AND error IS NULL")" \
  || stop_unmet "pg_ident.conf の対応を確認できません。"
[[ "${migrate_map_count}" == "2" ]] \
  || stop_unmet "pg_ident.conf に portfolio_migrate の対応がありません。先に apply-postgres.sh と db/migrate.sh --roles を実行してください。"

if [[ ! -d "${RULE_DIR}" ]] || ! systemctl is-active --quiet polkit.service; then
  stop_unmet "${RULE_DIR} がないか、polkit.service が稼働していません。"
fi
if [[ -L "${OPT_ROOT}" || -L "${OPT_ROOT}/releases" || -L "${OPT_ROOT}/assets" || -L "${OPT_ROOT}/assets/_astro" ]]; then
  stop_unmet "配置先がシンボリックリンクです。"
fi

passwd_entry=""
if passwd_entry="$(getent passwd "${DEPLOY_USER}" 2>/dev/null)"; then
  IFS=':' read -r _ _ user_uid _ _ user_home user_shell <<< "${passwd_entry}"
  if [[ "${user_home}" != "/nonexistent" || "${user_shell}" != "/usr/sbin/nologin" ]] || ! [[ "${user_uid}" =~ ^[0-9]+$ ]] || (( user_uid >= 1000 )); then
    stop_unmet "既存のユーザー ${DEPLOY_USER} の設定が想定と異なります（UID=${user_uid}, home=${user_home}, shell=${user_shell}）。"
  fi
  getent group "${DEPLOY_USER}" >/dev/null 2>&1 \
    || stop_unmet "既存のユーザー ${DEPLOY_USER} に対応するグループが見つかりません。"
fi

if [[ "$(systemctl show -p LoadState --value portfolio-backup.service)" != "loaded" ]]; then
  echo "[要確認] portfolio-backup.service が配置されていません。未適用のマイグレーションを自動で適用するには、後で apply-backup.sh を実行してください。"
fi
echo "[OK] 配置元と VM の前提を確認しました。"

# 2. 失敗したらタイマーを無効にする。ここから変更を始める。
cleanup() {
  local rc=$?
  trap '' INT TERM HUP
  if (( rc != 0 )); then
    echo "[NG] デプロイジョブの反映に失敗しました。タイマーを無効にします。" >&2
    if [[ -e "${UNIT_DIR}/${TIMER}" ]] || systemctl is-enabled --quiet "${TIMER}"; then
      systemctl disable --now "${TIMER}" || echo "[NG] ${TIMER} を無効にできませんでした。systemctl status ${TIMER} で確認してください。" >&2
    fi
    echo "サービスの実行で失敗した場合は、sudo journalctl -u ${SERVICE} -n 50 --no-pager でログを確認してください。" >&2
  fi
}
trap cleanup EXIT
trap 'exit 1' INT TERM HUP

if systemctl is-active --quiet "${TIMER}"; then
  systemctl stop "${TIMER}"
fi
while [[ -f "${UNIT_DIR}/${SERVICE}" ]]; do
  state="$(systemctl show -p ActiveState --value "${SERVICE}")"
  case "${state}" in
    activating|active|deactivating|reloading) sleep 1 ;;
    *) break ;;
  esac
done

# 3. OS ユーザーと配置先を用意する。既存バージョンの所有者は変えない。
if [[ -z "${passwd_entry}" ]]; then
  adduser --system --group --no-create-home --home /nonexistent --shell /usr/sbin/nologin "${DEPLOY_USER}"
fi

install -d -m 0755 -o "${DEPLOY_USER}" -g "${DEPLOY_USER}" "${OPT_ROOT}" "${OPT_ROOT}/releases" \
  "${OPT_ROOT}/assets" "${OPT_ROOT}/assets/_astro"
echo "[OK] ${DEPLOY_USER} と配置先を用意しました。"

# 4. 実行ファイル、マイグレーションスクリプト、ユニット、polkit のルールを配置する。
install -m 0755 -o root -g root -- "${SRC_BIN}" /usr/local/bin/portfolio-deploy
install -m 0755 -o root -g root -- "${MIGRATE_SRC}" "${MIGRATE_DST}"
install -m 0644 -o root -g root -- "${SCRIPT_DIR}/${SERVICE}" "${SCRIPT_DIR}/${TIMER}" "${UNIT_DIR}/"
install -m 0644 -o root -g root -- "${SCRIPT_DIR}/${RULE}" "${RULE_DIR}/"
systemd-analyze verify "${UNIT_DIR}/${SERVICE}" "${UNIT_DIR}/${TIMER}"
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
