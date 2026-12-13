#!/usr/bin/env bash
# 本番 VM から Slack への通知テストを 1 通送る（portfolio-notify-test.service から実行）。
set -euo pipefail

if [[ $# -ne 0 ]]; then
  echo "portfolio-notify-test: 引数は受け付けません。" >&2
  exit 2
fi

NOTIFY_BIN="${PORTFOLIO_NOTIFY_BIN:-/usr/local/sbin/portfolio-notify.sh}"

printf '%s\n\n%s' \
  '<!channel> 🧪 *[portfolio-web / テスト] 通知テスト*' \
  'prod の VM から Slack への通知テストです。このメッセージが届いていれば、通知の経路は正常につながっています（対応は不要です）。' \
  | "${NOTIFY_BIN}"
