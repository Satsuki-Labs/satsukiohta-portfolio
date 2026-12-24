#!/usr/bin/env bash
# 本番 VM（portfolio-web）に、重要なファイルの変更の監視を配置する。sudo で実行する。
# --init を付けるのは、最初に配置するときと、基準が消えた原因を調べ終わって作り直すときだけ。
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

PROGRAM="portfolio-file-watch.py"
SERVICE="portfolio-file-watch.service"
TIMER="portfolio-file-watch.timer"
BIN_DIR="/usr/local/sbin"
UNIT_DIR="/etc/systemd/system"
STATE_DIR="/var/lib/portfolio-file-watch"
STATE_FILE="${STATE_DIR}/state.json"
# プログラムが、通知の送信だけに失敗したときに返す終了コード。
NOTIFY_FAILED=3

timer_was_active=0
changing=0
keep_timer=0

cleanup() {
  local rc=$?
  # SSH の切断などでメッセージを出力できなくても、タイマーの再開か無効化は必ず行う。
  set +e
  trap '' INT TERM HUP PIPE
  if (( rc == 0 )); then
    return
  fi
  if (( ! changing )); then
    echo "[NG] 監視の反映を中止しました。ファイルは変更していません。" >&2
    if (( timer_was_active )); then
      systemctl start "${TIMER}" || echo "[NG] ${TIMER} を再開できませんでした。systemctl status ${TIMER} で確認してください。" >&2
    fi
  elif (( ! keep_timer )); then
    echo "[NG] 監視の反映に失敗しました。タイマーを無効にします。" >&2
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

# 0. 配置元と VM の前提を確認する。秘密情報はファイルの有無だけを調べる。
for cmd in install systemctl systemd-analyze /usr/bin/python3; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "[NG] 必要なコマンドがありません: ${cmd}" >&2
    exit 1
  fi
done
for src in "${SCRIPT_DIR}/${PROGRAM}" "${SCRIPT_DIR}/${SERVICE}" "${SCRIPT_DIR}/${TIMER}"; do
  if [[ ! -f "${src}" || ! -r "${src}" ]]; then
    echo "[NG] 配置元のファイルが見つからないか読めません: ${src}" >&2
    exit 1
  fi
done
if [[ ! -f "${BIN_DIR}/portfolio-notify.sh" || ! -x "${BIN_DIR}/portfolio-notify.sh" ]]; then
  echo "[NG] ${BIN_DIR}/portfolio-notify.sh を実行できません。" >&2
  exit 1
fi
for name in slack-relay-url slack-relay-key; do
  if [[ ! -f "/etc/credstore/${name}" || -L "/etc/credstore/${name}" ]]; then
    echo "[NG] /etc/credstore/${name} が通常ファイルとして存在しません。" >&2
    exit 1
  fi
done
has_state=0
if [[ -e "${STATE_FILE}" || -L "${STATE_FILE}" ]]; then
  has_state=1
fi
if (( ! has_state && ! init )); then
  echo "[NG] 比べる基準（${STATE_FILE}）がありません。" >&2
  echo "最初の配置なら --init を付けて実行してください。運用中に消えたときは、README の「基準がないとき」に従ってください。" >&2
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

# 2. プログラムとユニットを配置する。
changing=1
install -m 0755 -o root -g root -- "${SCRIPT_DIR}/${PROGRAM}" "${BIN_DIR}/${PROGRAM}"
install -m 0644 -o root -g root -- "${SCRIPT_DIR}/${SERVICE}" "${SCRIPT_DIR}/${TIMER}" "${UNIT_DIR}/"
if [[ ! -d "${STATE_DIR}" ]]; then
  install -d -m 0700 -o root -g root -- "${STATE_DIR}"
fi
systemd-analyze verify "${UNIT_DIR}/${SERVICE}" "${UNIT_DIR}/${TIMER}"
systemctl daemon-reload

# 3. タイマーを有効にする。開始は、1 回目の実行の結果を確かめてから行う。
systemctl enable "${TIMER}"
echo "[OK] プログラムとユニットを配置しました。"

# 4. 基準を作る。先に作ると、上で配置したユニットとリンクが「追加」として通知される。
if (( init && has_state )); then
  echo "基準（${STATE_FILE}）がすでにあるので、作り直しません。"
elif (( init )); then
  /usr/bin/python3 -I "${BIN_DIR}/${PROGRAM}" --init
  echo "[OK] 基準を作りました。"
fi

# 5. サービスを 1 回実行し、プログラムの終了コードで結果を判定する。
start_rc=0
systemctl start "${SERVICE}" || start_rc=$?
status="$(systemctl show -p ExecMainStatus --value "${SERVICE}")"
result="$(systemctl show -p Result --value "${SERVICE}")"
# ExecMainStatus は、プログラムを起動できなかったときも 0 や前回の値になるので、ほかの結果も確かめる。
if [[ "${start_rc}" -eq 0 && "${status}" == "0" ]]; then
  echo "[OK] ${SERVICE} が正常に終了しました。"
  start_timer
elif [[ "${result}" == "exit-code" && "${status}" == "${NOTIFY_FAILED}" ]]; then
  echo "[NG] 通知の送信に失敗しました。タイマーを開始し、1 分ごとに送り直します。" >&2
  start_timer
  keep_timer=1
  echo "sudo journalctl -u ${SERVICE} -n 50 --no-pager で原因を確認してください。" >&2
  exit 1
else
  echo "[NG] ${SERVICE} が成功しませんでした（Result=${result}, ExecMainStatus=${status}）。" >&2
  exit 1
fi
