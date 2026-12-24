#!/usr/bin/env bash
# portfolio-run-report.sh の、月曜の通知（週次点検の材料）の決まりを確かめるテスト。
#
#   bash infra/server/notify/tests/test-run-report.sh
#
# Slack への送信と Healthchecks.io への ping は、呼ばれたことを記録するスクリプトに替える。
set -euo pipefail

TEST_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
RUN_REPORT="${TEST_DIR}/../portfolio-run-report.sh"

work="$(mktemp -d "${TMPDIR:-/tmp}/test-run-report.XXXXXXXXXX")"
trap 'rm -rf -- "${work}"' EXIT

cat > "${work}/notify" <<EOF
#!/usr/bin/env bash
count=\$(find "${work}" -name 'sent.*' | wc -l)
cat > "${work}/sent.\${count}"
exit "\$(cat "${work}/notify-exit")"
EOF
cat > "${work}/ping" <<EOF
#!/usr/bin/env bash
echo "\$*" >> "${work}/pinged"
EOF
# 定期確認の代わりに、決めた出力を出す。[NG] の行があれば、本物と同じように 1 で終わる。
cat > "${work}/health" <<EOF
#!/usr/bin/env bash
cat "${work}/health-output"
! grep -Fq ': [NG] ' "${work}/health-output"
EOF
chmod +x "${work}/notify" "${work}/ping" "${work}/health"

ok_line='portfolio-health: [OK] 更新の失敗: 直近26時間に ERROR はない'
warn_lines='portfolio-health: [要確認] 入っていない更新: 1 件（Ubuntu 以外 1 件: tailscale）
portfolio-health: [要確認] 使われていないシークレット: 1 件（example-key）'
ng_line='portfolio-health: [NG] 再起動のタイマー: portfolio-reboot.timer が active ではない'

failed=0
fail() {
  failed=1
  printf '[NG] %s: %s\n' "${test_name}" "$1"
}

# run_report <曜日> <出力> [引数...]：前の記録を消して実行し、終了コードを rc に入れる。
run_report() {
  local weekday="$1" output="$2"
  shift 2
  rm -f -- "${work}"/sent.* "${work}/pinged"
  printf '%s\n' "${output}" > "${work}/health-output"
  rc=0
  PORTFOLIO_NOTIFY_BIN="${work}/notify" PORTFOLIO_PING_BIN="${work}/ping" PORTFOLIO_REPORT_WEEKDAY="${weekday}" \
    bash "${RUN_REPORT}" --name health --ping hc-ping-health --slack-on ng "$@" -- "${work}/health" \
    > "${work}/log" 2>&1 || rc=$?
}

expect_sent() {
  local actual
  actual="$(find "${work}" -name 'sent.*' | wc -l)"
  [[ "${actual}" -eq "$1" ]] || fail "送信の回数が ${actual} 回（期待値は $1 回）"
}

expect_in_message() {
  grep -Fxq -- "$1" "${work}/sent.0" 2>/dev/null || fail "送った文面に次の行がない: $1"
}

expect_ping() {
  local actual=no
  [[ ! -e "${work}/pinged" ]] || actual=yes
  [[ "${actual}" == "$1" ]] || fail "ping の有無が ${actual}（期待値は $1）"
}

expect_rc() {
  [[ "${rc}" -eq "$1" ]] || fail "終了コードが ${rc}（期待値は $1）"
}

echo 0 > "${work}/notify-exit"

test_name="月曜に「要確認」だけなら、すべての「要確認」の行を入れた R を 1 通送る"
run_report 1 "${ok_line}
${warn_lines}
portfolio-health: OK: 1 / 要確認: 2 / NG: 0" --weekly-warn
expect_sent 1
expect_in_message '[portfolio-web] 週次点検: 要確認が 2 件あります'
expect_in_message '結果: OK 1 / 要確認 2 / NG 0'
expect_in_message '- [要確認] 入っていない更新: 1 件（Ubuntu 以外 1 件: tailscale）'
expect_in_message '- [要確認] 使われていないシークレット: 1 件（example-key）'
expect_ping yes
expect_rc 0

test_name="月曜でも「要確認」がなければ送らない"
run_report 1 "${ok_line}" --weekly-warn
expect_sent 0
expect_ping yes
expect_rc 0

test_name="月曜に「NG」と「要確認」があれば A だけを 1 通送る"
run_report 1 "${ng_line}
${warn_lines}" --weekly-warn
expect_sent 1
expect_in_message '<!channel> 🚨 *[portfolio-web] 状態確認で異常が見つかりました*'
expect_in_message '- [要確認] 使われていないシークレット: 1 件（example-key）'
expect_rc 1

test_name="火曜〜日曜は「要確認」だけなら送らない"
for weekday in 2 3 4 5 6 7; do
  run_report "${weekday}" "${warn_lines}" --weekly-warn
  expect_sent 0
  expect_ping yes
  expect_rc 0
done

test_name="R の送信に失敗したら、ping を送らず、0 以外で終わる"
echo 1 > "${work}/notify-exit"
run_report 1 "${warn_lines}" --weekly-warn
expect_sent 1
expect_ping no
expect_rc 1
echo 0 > "${work}/notify-exit"

test_name="--weekly-warn がなければ、月曜でも送らない"
run_report 1 "${warn_lines}"
expect_sent 0
expect_ping yes
expect_rc 0

if (( failed )); then
  exit 1
fi
echo "[OK] portfolio-run-report.sh の月曜の通知"
