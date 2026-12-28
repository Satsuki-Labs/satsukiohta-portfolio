#!/usr/bin/env bash
# 定期確認コマンドを実行し、出力をそのまま標準出力（journal）に出力したうえで、
# 結果に応じて Slack 通知と Healthchecks.io への ping を行う。
set -euo pipefail
umask 077
# bash 5.2+ の patsub_replacement により ${s//</&lt;} の & が一致文字列に展開されるのを防ぐ。
shopt -u patsub_replacement 2>/dev/null || true

NOTIFY_BIN="${PORTFOLIO_NOTIFY_BIN:-/usr/local/sbin/portfolio-notify.sh}"
PING_BIN="${PORTFOLIO_PING_BIN:-/usr/local/sbin/portfolio-ping.sh}"

check_name=""
ping_name=""
slack_on=""
weekly_warn=0
seen_sep=0

usage_error() {
  printf 'portfolio-run-report: 引数が不正です: %s\n' "$1" >&2
  exit 2
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --name)
      [[ $# -ge 2 ]] || usage_error "--name の値がありません"
      [[ -z "${check_name}" ]] || usage_error "--name が重複しています"
      check_name="$2"
      shift 2
      ;;
    --ping)
      [[ $# -ge 2 ]] || usage_error "--ping の値がありません"
      [[ -z "${ping_name}" ]] || usage_error "--ping が重複しています"
      ping_name="$2"
      shift 2
      ;;
    --slack-on)
      [[ $# -ge 2 ]] || usage_error "--slack-on の値がありません"
      [[ -z "${slack_on}" ]] || usage_error "--slack-on が重複しています"
      slack_on="$2"
      shift 2
      ;;
    --weekly-warn)
      (( ! weekly_warn )) || usage_error "--weekly-warn が重複しています"
      weekly_warn=1
      shift
      ;;
    --)
      shift
      seen_sep=1
      break
      ;;
    *)
      usage_error "未知の引数です: $1"
      ;;
  esac
done

[[ "${seen_sep}" -eq 1 && $# -ge 1 ]] || usage_error "-- の後ろに実行するコマンドがありません"
[[ "${check_name}" == "health" || "${check_name}" == "cert-check" || "${check_name}" == "backup" ]] || usage_error "--name は health、cert-check、backup のいずれかを指定してください"
[[ "${ping_name}" =~ ^hc-ping-[a-z0-9-]+$ ]] || usage_error "--ping は hc-ping- で始まる英小文字・数字・ハイフンを指定してください"
[[ "${slack_on}" == "ng" || "${slack_on}" == "warn" ]] || usage_error "--slack-on は ng または warn を指定してください"
if [[ "${check_name}" != "cert-check" && "${slack_on}" == "warn" ]]; then
  usage_error "--name ${check_name} では --slack-on warn を指定できません"
fi
if (( weekly_warn )) && [[ "${check_name}" != "health" ]]; then
  usage_error "--weekly-warn は --name health のときだけ指定できます"
fi
# 日本時間の曜日（1〜7。月曜が 1）を、テストで差し替えるための環境変数。
if [[ -n "${PORTFOLIO_REPORT_WEEKDAY+x}" && ! "${PORTFOLIO_REPORT_WEEKDAY}" =~ ^[1-7]$ ]]; then
  usage_error "PORTFOLIO_REPORT_WEEKDAY は 1〜7 を指定してください"
fi

cmd=("$@")

backup_runbook_path="infra/server/backup/README.md"
case "${check_name}" in
  health)
    unit_name="portfolio-health.service"
    runbook_path="infra/server/updates/README.md"
    ;;
  cert-check)
    unit_name="portfolio-cert-check.service"
    runbook_path="infra/server/nginx/README.md"
    ;;
  backup)
    unit_name="portfolio-backup.service"
    runbook_path="${backup_runbook_path}"
    ;;
esac

work_dir=""
trap 'if [[ -n "${work_dir}" ]]; then rm -rf -- "${work_dir}"; fi' EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

work_dir="$(mktemp -d "${TMPDIR:-/tmp}/portfolio-run-report.XXXXXXXXXX")"
out_file="${work_dir}/output.log"
msg_file="${work_dir}/message.txt"

# 1. コマンドを実行し、標準出力・標準エラーをまとめて受け取り、そのまま標準出力（journal）へ出す。
cmd_rc=0
{ "${cmd[@]}"; } > "${out_file}" 2>&1 || cmd_rc=$?
cat "${out_file}"

# 2. [NG] / [要確認] の行と、最後の集計行を拾う（字下げした細かい行は拾わない）。
ok_regex='^[^[:space:]:][^:]*: \[OK\] (.*)$'
ng_regex='^[^[:space:]:][^:]*: \[NG\] (.*)$'
warn_regex='^[^[:space:]:][^:]*: \[要確認\] (.*)$'
summary_regex='^[^[:space:]:][^:]*: OK: ([0-9]+) / 要確認: ([0-9]+) / NG: ([0-9]+)$'

declare -a ng_lines=()
declare -a warn_lines=()
excluded_ok=0
excluded_warn=0
excluded_ng=0
has_summary=0
sum_ok=""
sum_warn=""
sum_ng=""

while IFS= read -r line || [[ -n "${line}" ]]; do
  line="${line%$'\r'}"
  if [[ "${line}" =~ ${ng_regex} ]]; then
    if [[ "${check_name}" == "health" && "${BASH_REMATCH[1]}" == "日次の取り込み: "* ]]; then
      excluded_ng=$((excluded_ng + 1))
    else
      ng_lines+=("${BASH_REMATCH[1]}")
    fi
  elif [[ "${line}" =~ ${warn_regex} ]]; then
    if [[ "${check_name}" == "health" && "${BASH_REMATCH[1]}" == "日次の取り込み: "* ]]; then
      excluded_warn=$((excluded_warn + 1))
    else
      warn_lines+=("${BASH_REMATCH[1]}")
    fi
  elif [[ "${line}" =~ ${ok_regex} ]]; then
    if [[ "${check_name}" == "health" && "${BASH_REMATCH[1]}" == "日次の取り込み: "* ]]; then
      excluded_ok=$((excluded_ok + 1))
    fi
  elif [[ "${line}" =~ ${summary_regex} ]]; then
    has_summary=1
    sum_ok="${BASH_REMATCH[1]}"
    sum_warn="${BASH_REMATCH[2]}"
    sum_ng="${BASH_REMATCH[3]}"
  fi
done < "${out_file}"

if (( has_summary )); then
  sum_ok=$((sum_ok - excluded_ok))
  sum_warn=$((sum_warn - excluded_warn))
  sum_ng=$((sum_ng - excluded_ng))
  (( sum_ok >= 0 )) || sum_ok=0
  (( sum_warn >= 0 )) || sum_warn=0
  (( sum_ng >= 0 )) || sum_ng=0
fi

ng_count="${#ng_lines[@]}"
warn_count="${#warn_lines[@]}"

# 3. 送信する文面を決める（順番を変えない）。
kind=""
if [[ "${check_name}" == "backup" ]]; then
  # バックアップは、[NG] の行がなくても、失敗したら I を送る。
  if (( cmd_rc != 0 || ng_count >= 1 )); then
    kind="I"
  fi
elif (( ng_count >= 1 )); then
  if [[ "${check_name}" == "health" ]]; then
    kind="A"
  else
    kind="C"
  fi
elif (( cmd_rc != 0 )); then
  kind="D"
elif [[ "${slack_on}" == "warn" ]] && (( warn_count >= 1 )); then
  kind="B"
elif (( weekly_warn && warn_count >= 1 )); then
  # 月曜だけは、[NG] がなくても、[要確認] の行を週次点検の材料として送る。
  weekday="${PORTFOLIO_REPORT_WEEKDAY:-$(TZ=Asia/Tokyo date +%u)}"
  if [[ "${weekday}" == "1" ]]; then
    kind="R"
  fi
fi

escape_slack() {
  local s="$1"
  s="${s//&/&amp;}"
  s="${s//</&lt;}"
  s="${s//>/&gt;}"
  printf '%s' "${s}"
}

format_cert_body() {
  local body="$1"
  if [[ "${check_name}" != "cert-check" ]]; then
    printf '%s' "${body}"
    return
  fi
  case "${body}" in
    "/etc/ssl/portfolio/origin.crt:"*)
      printf 'サーバー証明書（/etc/ssl/portfolio/origin.crt）%s' "${body#/etc/ssl/portfolio/origin.crt}"
      ;;
    "/etc/nginx/portfolio/aop-client.crt:"*)
      printf 'mTLS クライアント証明書（/etc/nginx/portfolio/aop-client.crt）%s' "${body#/etc/nginx/portfolio/aop-client.crt}"
      ;;
    "/etc/nginx/portfolio/aop-ca.crt:"*)
      printf 'mTLS CA 証明書（/etc/nginx/portfolio/aop-ca.crt）%s' "${body#/etc/nginx/portfolio/aop-ca.crt}"
      ;;
    "/etc/portfolio/expires.d/honeypot-read-url:"*)
      printf 'ハニーポットの読み取り URL%s' "${body#/etc/portfolio/expires.d/honeypot-read-url}"
      ;;
    "/etc/portfolio/expires.d/backup-write-url:"*)
      printf 'DB のバックアップの書き込み URL%s' "${body#/etc/portfolio/expires.d/backup-write-url}"
      ;;
    *)
      printf '%s' "${body}"
      ;;
  esac
}

format_item() {
  local labeled
  labeled="$(format_cert_body "$1")"
  escape_slack "${labeled}"
}

write_bullet_lines() {
  local prefix="$1"
  local overflow_prefix="$2"
  shift 2
  local total=$#
  local idx=0
  local item formatted

  for item in "$@"; do
    if (( idx >= 10 )); then
      break
    fi
    formatted="$(format_item "${item}")"
    printf '%s%s\n' "${prefix}" "${formatted}"
    idx=$((idx + 1))
  done
  if (( total > 10 )); then
    printf '%sほか %d 件\n' "${overflow_prefix}" "$((total - 10))"
  fi
}

build_message() {
  local now_jst result_line summary_paren
  now_jst="$(TZ=Asia/Tokyo date '+%Y-%m-%d %H:%M JST')"

  if (( has_summary )); then
    result_line="OK ${sum_ok} / 要確認 ${sum_warn} / NG ${sum_ng}"
    summary_paren="（OK ${sum_ok} / 要確認 ${sum_warn} / NG ${sum_ng}）"
  else
    result_line="集計なし（要確認 ${warn_count} / NG ${ng_count}）"
    summary_paren="（集計なし）"
  fi

  case "${kind}" in
    A)
      printf '<!channel> 🚨 *[portfolio-web] 状態確認で異常が見つかりました*\n\n'
      printf 'prod の VM の状態確認で、異常が %d 件見つかりました。\n' "${ng_count}"
      printf '下のメモを AI に渡して、原因の確認と対応を進めてください。\n\n'
      printf '```\n'
      printf '日時: %s\n' "${now_jst}"
      printf '対象: portfolio-web（prod の VM / Tailscale 経由の SSH）\n'
      printf 'ユニット: %s\n' "${unit_name}"
      printf '結果: %s\n' "${result_line}"
      printf '異常:\n'
      write_bullet_lines "- [NG] " "- " "${ng_lines[@]}"
      if (( warn_count >= 1 )); then
        printf '要確認:\n'
        write_bullet_lines "- [要確認] " "- " "${warn_lines[@]}"
      fi
      printf 'ログ確認: sudo journalctl -u %s -n 50 --no-pager\n' "${unit_name}"
      printf '手順書: %s\n' "${runbook_path}"
      printf '```'
      ;;
    B)
      printf '<!channel> ⚠️ *[portfolio-web] 有効期限が近づいています*\n\n'
      printf 'prod の VM で、有効期限まで 60 日以内のものが %d 件あります%s。\n' "${warn_count}" "${summary_paren}"
      write_bullet_lines "・" "・" "${warn_lines[@]}"
      printf '\n証明書の期限が切れると、サイトが表示できなくなります。\n'
      printf 'DB のバックアップの書き込み URL の期限が切れると、DB のバックアップが止まります。サイトは引き続き稼働します。\n'
      printf 'ハニーポットの読み取り URL の期限が切れると、ハニーポットのデータの取り込みが止まります。サイトは引き続き稼働します。\n\n'
      printf '余裕のあるうちに、この通知を AI に渡して更新を進めてください（更新するまで毎朝届きます）。'
      ;;
    C)
      printf '<!channel> 🚨 *[portfolio-web] 有効期限の確認で異常が見つかりました*\n\n'
      printf 'prod の VM で、有効期限に関する異常が %d 件見つかりました。\n' "${ng_count}"
      printf '証明書が期限切れの場合は、サイトが表示できなくなっているおそれがあります。\n'
      printf 'DB のバックアップの書き込み URL が期限切れの場合は、DB のバックアップが止まります。サイトは引き続き稼働します。\n'
      printf 'ハニーポットの読み取り URL が期限切れの場合は、ハニーポットのデータの取り込みが止まります。サイトは引き続き稼働します。\n\n'
      printf 'すぐに下のメモを AI に渡して、状況の確認と対応を進めてください。\n\n'
      printf '```\n'
      printf '日時: %s\n' "${now_jst}"
      printf '対象: portfolio-web（prod の VM / Tailscale 経由の SSH）\n'
      printf 'ユニット: %s\n' "${unit_name}"
      printf '結果: %s\n' "${result_line}"
      printf '異常:\n'
      write_bullet_lines "- [NG] " "- " "${ng_lines[@]}"
      if (( warn_count >= 1 )); then
        printf '要確認:\n'
        write_bullet_lines "- [要確認] " "- " "${warn_lines[@]}"
      fi
      printf 'ログ確認: sudo journalctl -u %s -n 50 --no-pager\n' "${unit_name}"
      printf '手順書（証明書）: %s\n' "${runbook_path}"
      printf '手順書（DB のバックアップの書き込み URL）: %s\n' "${backup_runbook_path}"
      printf '手順書（ハニーポットの読み取り URL）: infra/server/daily/README.md\n'
      printf '```'
      ;;
    D)
      printf '<!channel> 🚨 *[portfolio-web] 定期確認が途中で終了しました*\n\n'
      printf 'prod の VM の定期確認が途中で終了したため、最後まで確認できませんでした。\n'
      printf '下のメモを AI に渡して、ログの確認と原因の調査を進めてください。\n\n'
      printf '```\n'
      printf '日時: %s\n' "${now_jst}"
      printf '対象: portfolio-web（prod の VM / Tailscale 経由の SSH）\n'
      printf 'ユニット: %s\n' "${unit_name}"
      printf '結果: 途中で終了（終了コード %d / [NG] の出力なし）\n' "${cmd_rc}"
      printf 'ログ確認: sudo journalctl -u %s -n 50 --no-pager\n' "${unit_name}"
      printf '```'
      ;;
    I)
      printf '<!channel> 🚨 *[portfolio-web] DB のバックアップに失敗しました*\n\n'
      printf 'prod の VM で、今日の分の DB のバックアップが取れていません。サイトは稼働しています。\n'
      printf '明日の 10:30 に自動で再実行します。取得済みのバックアップは、それぞれ取得から 30 日後に削除されます。\n\n'
      printf '下のメモを AI に渡して、原因の確認と対応を進めてください。\n\n'
      printf '```\n'
      printf '日時: %s\n' "${now_jst}"
      printf '対象: portfolio-web（prod の VM / Tailscale 経由の SSH）\n'
      printf 'ユニット: %s\n' "${unit_name}"
      if (( ng_count == 0 )); then
        printf '結果: 途中で終了（終了コード %d / [NG] の出力なし）\n' "${cmd_rc}"
      else
        if (( has_summary )); then
          result_line="OK ${sum_ok} / NG ${sum_ng}"
        fi
        printf '結果: %s\n' "${result_line}"
        printf '異常:\n'
        write_bullet_lines "- [NG] " "- " "${ng_lines[@]}"
      fi
      printf 'ログ確認: sudo journalctl -u %s -n 50 --no-pager\n' "${unit_name}"
      printf '手順書: %s\n' "${runbook_path}"
      printf '```'
      ;;
    R)
      printf '[portfolio-web] 週次点検: 要確認が %d 件あります\n\n' "${warn_count}"
      printf 'prod の VM の状態確認の結果です。異常（NG）はなく、急ぎの対応は不要です。\n'
      printf '対応するときは、下のメモを AI に渡して進めてください（解消するまで、毎週月曜に届きます）。\n\n'
      printf '```\n'
      printf '日時: %s\n' "${now_jst}"
      printf '対象: portfolio-web（prod の VM / Tailscale 経由の SSH）\n'
      printf 'ユニット: %s\n' "${unit_name}"
      printf '結果: %s\n' "${result_line}"
      printf '要確認:\n'
      write_bullet_lines "- [要確認] " "- " "${warn_lines[@]}"
      printf 'ログ確認: sudo journalctl -u %s -n 50 --no-pager\n' "${unit_name}"
      printf '手順書: %s\n' "${runbook_path}"
      printf '```'
      ;;
  esac
}

# 4. 送るものがあれば Slack へ送る。
notify_failed=0
if [[ -n "${kind}" ]]; then
  build_message > "${msg_file}"
  notify_rc=0
  "${NOTIFY_BIN}" < "${msg_file}" || notify_rc=$?
  if [[ "${notify_rc}" -ne 0 ]]; then
    notify_failed=1
    printf 'portfolio-run-report: Slack 通知の送信に失敗しました (exit=%d)\n' "${notify_rc}"
  fi
fi

# 5. 送るものがなかった、または Slack へ送れたときだけ Healthchecks.io へ ping を送る。
ping_failed=0
if (( ! notify_failed )); then
  ping_rc=0
  "${PING_BIN}" "${ping_name}" || ping_rc=$?
  if [[ "${ping_rc}" -ne 0 ]]; then
    ping_failed=1
    printf 'portfolio-run-report: Healthchecks.io への合図の送信に失敗しました (exit=%d)\n' "${ping_rc}"
  fi
fi

# 6. 終了コード：コマンドが 0 以外ならその値。コマンドが 0 で、Slack か ping が失敗したら 1。
if (( cmd_rc != 0 )); then
  exit "${cmd_rc}"
fi
if (( notify_failed || ping_failed )); then
  exit 1
fi
exit 0
