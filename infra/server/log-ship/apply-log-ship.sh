#!/usr/bin/env bash
# 本番 VM（portfolio-web）にログ送信の仕組みを配置する。sudo で実行する。
# --init を付けるのは、最初に配置するときと、状態ファイルを作り直すときだけ。
set -euo pipefail

if [[ "$(hostname -s 2>/dev/null || true)" != "portfolio-web" ]]; then
  echo "Error: hostname -s does not match portfolio-web. Aborting." >&2
  exit 1
fi

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: Run this script with sudo." >&2
  exit 1
fi

init=0
if [[ $# -eq 1 && "$1" == "--init" ]]; then
  init=1
elif [[ $# -ne 0 ]]; then
  printf 'Usage: %s [--init]\n' "$0" >&2
  exit 2
fi

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

SHIP_PROGRAM="portfolio-log-ship.py"
TOKEN_PROGRAM="portfolio-log-token.py"
SERVICE="portfolio-log-ship.service"
TIMER="portfolio-log-ship.timer"
LOG_USER="portfolio_logship"
BIN_DIR="/usr/local/sbin"
UNIT_DIR="/etc/systemd/system"
STATE_DIR="/var/lib/portfolio-log-ship"
STATE_FILE="${STATE_DIR}/state.json"
TOKEN_FILE="/run/portfolio-log-ship/token.json"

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
    echo "[NG] ログ送信の反映を中止しました。ファイルは変更していません。" >&2
    if (( timer_was_active )); then
      systemctl start "${TIMER}" || echo "[NG] ${TIMER} を再開できませんでした。systemctl status ${TIMER} で確認してください。" >&2
    fi
  else
    echo "[NG] ログ送信の反映に失敗しました。タイマーを無効にします。" >&2
    if [[ -e "${UNIT_DIR}/${TIMER}" ]] || systemctl is-enabled --quiet "${TIMER}"; then
      systemctl disable --now "${TIMER}" || echo "[NG] ${TIMER} を無効にできませんでした。systemctl status ${TIMER} で確認してください。" >&2
    fi
    echo "sudo journalctl -u ${SERVICE} -n 50 --no-pager でログを確認してください。" >&2
  fi
  exit 1
}
trap cleanup EXIT
trap 'exit 1' INT TERM HUP

start_timer() {
  systemctl start "${TIMER}"
  systemctl is-enabled --quiet "${TIMER}"
  systemctl is-active --quiet "${TIMER}"
  echo "[OK] ${TIMER}: active / enabled"
}

has_metadata_reject_rule() {
  local tool="$1" dest="$2" out
  out="$("${tool}" -S OUTPUT 2>/dev/null)" || return 1
  awk -v dest="${dest}" '
    /^-A OUTPUT / {
      has_dest = 0
      has_uid = 0
      has_reject = 0
      for (i = 1; i <= NF; i++) {
        if ($i == "-d" && $(i + 1) == dest) has_dest = 1
        if ($(i - 1) == "!" && $i == "--uid-owner" && $(i + 1) == "0") has_uid = 1
        if ($i == "-j" && $(i + 1) == "REJECT") has_reject = 1
      }
      if (has_dest && has_uid && has_reject) {
        found = 1
        exit 0
      }
    }
    END { exit(found ? 0 : 1) }
  ' <<< "${out}"
}

check_metadata_token_http_200() {
  /usr/bin/python3 -I - <<'PY'
import http.client
import sys

conn = http.client.HTTPConnection("169.254.169.254", 80, timeout=3)
try:
    conn.request(
        "GET",
        "/computeMetadata/v1/instance/service-accounts/default/token",
        headers={"Metadata-Flavor": "Google", "Connection": "close"},
    )
    resp = conn.getresponse()
    resp.read(65536)
    sys.exit(0 if resp.status == 200 else 1)
except Exception:
    sys.exit(1)
finally:
    conn.close()
PY
}

# 0. 配置元と VM の前提を確認する。
for cmd in install systemctl systemd-analyze /usr/bin/python3 adduser getent runuser iptables ip6tables stat awk; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "[NG] 必要なコマンドがありません: ${cmd}" >&2
    exit 1
  fi
done
for src in "${SCRIPT_DIR}/${SHIP_PROGRAM}" "${SCRIPT_DIR}/${TOKEN_PROGRAM}" "${SCRIPT_DIR}/${SERVICE}" "${SCRIPT_DIR}/${TIMER}"; do
  if [[ ! -f "${src}" || ! -r "${src}" ]]; then
    echo "[NG] 配置元のファイルが見つからないか読めません: ${src}" >&2
    exit 1
  fi
done
if ! has_metadata_reject_rule iptables "169.254.169.254/32"; then
  echo "[NG] iptables -S OUTPUT にメタデータサーバー（169.254.169.254/32）への接続を拒否する規則がありません。" >&2
  exit 1
fi
if ! has_metadata_reject_rule ip6tables "fd20:ce::254/128"; then
  echo "[NG] ip6tables -S OUTPUT にメタデータサーバー（fd20:ce::254/128）への接続を拒否する規則がありません。" >&2
  exit 1
fi
if ! check_metadata_token_http_200; then
  echo "[NG] メタデータサーバーからトークンを取得できません（HTTP 200 ではありません）。" >&2
  exit 1
fi
if ! getent group systemd-journal >/dev/null 2>&1; then
  echo "[NG] systemd-journal グループが見つかりません。" >&2
  exit 1
fi
has_state=0
if [[ -e "${STATE_FILE}" || -L "${STATE_FILE}" ]]; then
  has_state=1
fi
if (( ! has_state && ! init )); then
  echo "[NG] 状態ファイル（${STATE_FILE}）がありません。" >&2
  echo "最初の配置なら --init を付けて実行してください。" >&2
  exit 1
fi
echo "[OK] 配置元と VM の前提を確認しました。"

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

# 2. 専用ユーザーを用意し、プログラムとユニットを配置する。
changing=1
if passwd_entry="$(getent passwd "${LOG_USER}" 2>/dev/null)"; then
  IFS=':' read -r _ _ user_uid _ _ user_home user_shell <<< "${passwd_entry}"
  if [[ "${user_home}" != "/nonexistent" || "${user_shell}" != "/usr/sbin/nologin" ]] || ! [[ "${user_uid}" =~ ^[0-9]+$ ]] || (( user_uid >= 1000 )); then
    echo "Error: 既存のユーザー ${LOG_USER} の設定が想定と異なります（UID=${user_uid}, home=${user_home}, shell=${user_shell}）。" >&2
    exit 1
  fi
  if ! getent group "${LOG_USER}" >/dev/null 2>&1; then
    echo "Error: 既存のユーザー ${LOG_USER} に対応するグループが見つかりません。" >&2
    exit 1
  fi
else
  adduser --system --group --no-create-home --home /nonexistent --shell /usr/sbin/nologin "${LOG_USER}"
fi
echo "[OK] ${LOG_USER} を用意しました。"

install -m 0755 -o root -g root -- "${SCRIPT_DIR}/${SHIP_PROGRAM}" "${BIN_DIR}/${SHIP_PROGRAM}"
install -m 0755 -o root -g root -- "${SCRIPT_DIR}/${TOKEN_PROGRAM}" "${BIN_DIR}/${TOKEN_PROGRAM}"
install -m 0644 -o root -g root -- "${SCRIPT_DIR}/${SERVICE}" "${SCRIPT_DIR}/${TIMER}" "${UNIT_DIR}/"
install -d -m 0700 -o "${LOG_USER}" -g "${LOG_USER}" -- "${STATE_DIR}"
systemd-analyze verify "${UNIT_DIR}/${SERVICE}" "${UNIT_DIR}/${TIMER}"
systemctl daemon-reload

# 3. タイマーを有効にする。開始は 1 回目の実行の結果を確かめてから行う。
systemctl enable "${TIMER}"
echo "[OK] プログラムとユニットを配置しました。"

# 4. 初期状態を作る。
if (( init && has_state )); then
  echo "状態ファイル（${STATE_FILE}）がすでにあるので、作り直しません。"
elif (( init )); then
  runuser -u "${LOG_USER}" -g "${LOG_USER}" -G systemd-journal -- /usr/bin/python3 -I "${BIN_DIR}/${SHIP_PROGRAM}" --init
  echo "[OK] 初期状態を作りました。"
fi

# 5. サービスを 1 回実行し、トークンの権限と送信結果を確かめる。
start_rc=0
systemctl start "${SERVICE}" || start_rc=$?
status="$(systemctl show -p ExecMainStatus --value "${SERVICE}")"
result="$(systemctl show -p Result --value "${SERVICE}")"
if [[ "${start_rc}" -ne 0 || "${status}" != "0" || "${result}" != "success" ]]; then
  echo "[NG] ${SERVICE} が成功しませんでした（Result=${result}, ExecMainStatus=${status}）。" >&2
  exit 1
fi

if [[ ! -f "${TOKEN_FILE}" || -L "${TOKEN_FILE}" ]]; then
  echo "[NG] ${TOKEN_FILE} が通常ファイルとして存在しません。" >&2
  exit 1
fi
token_meta="$(stat -c '%U:%G %a' "${TOKEN_FILE}")"
if [[ "${token_meta}" != "${LOG_USER}:${LOG_USER} 400" ]]; then
  echo "[NG] ${TOKEN_FILE} の所有者または権限が想定と異なります（${token_meta}）。" >&2
  exit 1
fi

if ! /usr/bin/python3 -I - "${STATE_FILE}" <<'PY'
import json
import sys

with open(sys.argv[1], "r", encoding="utf-8") as f:
    state = json.load(f)
sys.exit(0 if state.get("send_failed") is False else 1)
PY
then
  echo "[NG] 初回実行で送信に失敗しています（${STATE_FILE} の send_failed が false ではありません）。" >&2
  exit 1
fi

echo "[OK] ${SERVICE} が正常に終了し、トークン権限と送信成功を確認しました。"
start_timer
