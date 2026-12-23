#!/usr/bin/env bash
# 本番 VM（portfolio-web）に使用率の取得のユニットを配置する。sudo で実行する。
# 初回の実行まで成功したときだけタイマーを有効にし、行が追加されることを確かめる。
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

BIN="/opt/portfolio/current/bin/portfolio-metrics"
METRICS_USER="portfolio_metrics"
SERVICE="portfolio-metrics.service"
TIMER="portfolio-metrics.timer"
UNIT_DIR="/etc/systemd/system"
# 1 回目の実行の直後と、前回から 90 秒を超えたときの定期実行では行を追加しないため、最長で約 150 秒かかる。
WAIT_SECONDS=180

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
    echo "[NG] 使用率の取得の反映を中止しました。ユニットは変更していません。" >&2
    if (( timer_was_active )); then
      systemctl start "${TIMER}" || echo "[NG] ${TIMER} を再開できませんでした。systemctl status ${TIMER} で確認してください。" >&2
    fi
  else
    echo "[NG] 使用率の取得の反映に失敗しました。タイマーを無効にします。" >&2
    if [[ -e "${UNIT_DIR}/${TIMER}" ]] || systemctl is-enabled --quiet "${TIMER}"; then
      systemctl disable --now "${TIMER}" || echo "[NG] ${TIMER} を無効にできませんでした。systemctl status ${TIMER} で確認してください。" >&2
    fi
    echo "sudo journalctl -u ${SERVICE} -n 50 --no-pager でログを確認してください。" >&2
  fi
  exit 1
}
trap cleanup EXIT
trap 'exit 1' INT TERM HUP

query() {
  runuser -u postgres -- psql -X -At -v ON_ERROR_STOP=1 -d portfolio -c "$1"
}

# 1. 定期実行を止め、実行中のジョブがあれば完了を待つ。
if systemctl is-active --quiet "${TIMER}"; then
  timer_was_active=1
  systemctl stop "${TIMER}"
fi
while [[ -f "${UNIT_DIR}/${SERVICE}" ]]; do
  state="$(systemctl show -p ActiveState --value "${SERVICE}")"
  case "${state}" in
    activating|active|deactivating|reloading) sleep 1 ;;
    *) break ;;
  esac
done

# 2. 配置元と VM の前提を確認する。秘密情報はファイルの有無だけを調べる。
for cmd in adduser getent install systemctl systemd-analyze runuser psql; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "[NG] 必要なコマンドがありません: ${cmd}" >&2
    exit 1
  fi
done
for src in "${SCRIPT_DIR}/${SERVICE}" "${SCRIPT_DIR}/${TIMER}"; do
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
for name in slack-relay-url slack-relay-key hc-ping-metrics; do
  if [[ ! -f "/etc/credstore/${name}" || -L "/etc/credstore/${name}" ]]; then
    echo "[NG] /etc/credstore/${name} が通常ファイルとして存在しません。" >&2
    exit 1
  fi
done
if [[ "$(query "SELECT count(*) FROM schema_migrations WHERE migration_number = 6 AND file_name = '0006_create_resource_usage_samples.sql'")" != "1" ]]; then
  echo "[NG] マイグレーション 0006 を確認できません。" >&2
  exit 1
fi
# 手順 1 で完了を待ったサービスが追加した行を、手順 6 で数えないよう、ここの時刻から数える。
started_at="$(query "SELECT now()")"
echo "[OK] 配置元と VM の前提を確認しました。"

# 3. OS ユーザーを用意する。
changing=1
if passwd_entry="$(getent passwd "${METRICS_USER}" 2>/dev/null)"; then
  IFS=':' read -r _ _ user_uid _ _ user_home user_shell <<< "${passwd_entry}"
  if [[ "${user_home}" != "/nonexistent" || "${user_shell}" != "/usr/sbin/nologin" ]] || ! [[ "${user_uid}" =~ ^[0-9]+$ ]] || (( user_uid >= 1000 )); then
    echo "Error: 既存のユーザー ${METRICS_USER} の設定が想定と異なります（UID=${user_uid}, home=${user_home}, shell=${user_shell}）。" >&2
    exit 1
  fi
  if ! getent group "${METRICS_USER}" >/dev/null 2>&1; then
    echo "Error: 既存のユーザー ${METRICS_USER} に対応するグループが見つかりません。" >&2
    exit 1
  fi
else
  adduser --system --group --no-create-home --home /nonexistent --shell /usr/sbin/nologin "${METRICS_USER}"
fi
echo "[OK] ${METRICS_USER} を用意しました。"

# 4. ユニットとタイマーを配置する。
install -m 0644 -o root -g root -- "${SCRIPT_DIR}/${SERVICE}" "${SCRIPT_DIR}/${TIMER}" "${UNIT_DIR}/"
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

# 6. 使用率の行が追加されるまで待つ。
echo "使用率の行が追加されるのを待っています（最大 ${WAIT_SECONDS} 秒）。"
deadline=$((SECONDS + WAIT_SECONDS))
until [[ "$(query "SELECT EXISTS (SELECT 1 FROM resource_usage_samples WHERE sampled_at > '${started_at}')")" == "t" ]]; do
  if (( SECONDS >= deadline )); then
    echo "[NG] ${WAIT_SECONDS} 秒以内に使用率の行が追加されませんでした。" >&2
    exit 1
  fi
  sleep 5
done
echo "[OK] 使用率の行が追加されました。"
