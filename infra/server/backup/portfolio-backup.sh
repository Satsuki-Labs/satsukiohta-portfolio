#!/usr/bin/env bash
# 本番 VM（portfolio-web）の DB portfolio を pg_dump で書き出し、age で暗号化して
# Oracle の Object Storage に送る（portfolio-backup.service から portfolio_backup で実行）。
# 送信先の URL は $CREDENTIALS_DIRECTORY から読み、引数・環境変数・出力に出さない。
# テストでは PORTFOLIO_BACKUP_TEST_URL で、送信先を 127.0.0.1 の HTTP サーバーに変更できる。
set -euo pipefail
umask 077

if [[ $# -ne 0 ]]; then
  printf 'portfolio-backup: Usage: %s\n' "$0" >&2
  exit 2
fi

RECIPIENT_FILE="/etc/portfolio/backup-recipient.txt"
CRED_NAME="backup-write-url"
# リトライの前に待つ秒数。最初の 1 回と合わせて、最大 4 回試す。
RETRY_WAITS=(10 30 90)
# put-credential.sh と同じ条件で、別の用途の URL でないことを確認する。
URL_REGEX='^https://[A-Za-z0-9.-]+\.oci\.customer-oci\.com/p/[^][:space:]"\?#/]+/n/[^][:space:]"\?#/]+/b/portfolio-db-backup/o/$'
TEST_URL_REGEX='^http://127\.0\.0\.1:[0-9]+/[^][:space:]"\?#]*/$'

ok_count=0
ng_count=0

report_ok() {
  ok_count=$((ok_count + 1))
  printf 'portfolio-backup: [OK] %s: %s\n' "$1" "$2"
}

report_ng() {
  ng_count=$((ng_count + 1))
  printf 'portfolio-backup: [NG] %s: %s\n' "$1" "$2"
}

# 集計の行を出力して終了する。portfolio-run-report.sh が読むため、要確認が 0 でも省略しない。
finish() {
  printf 'portfolio-backup: OK: %d / 要確認: 0 / NG: %d\n' "${ok_count}" "${ng_count}"
  if (( ng_count > 0 )); then
    exit 1
  fi
  exit 0
}

work_dir=""
trap 'if [[ -n "${work_dir}" ]]; then rm -rf -- "${work_dir}"; fi' EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

# 1. 公開鍵と、適用済みのマイグレーションの記録を確認する。
if [[ ! -f "${RECIPIENT_FILE}" || -L "${RECIPIENT_FILE}" || ! -r "${RECIPIENT_FILE}" ]]; then
  report_ng "書き出し" "${RECIPIENT_FILE} が通常のファイルとして存在しないか、読み取れない"
  finish
fi
recipient=""
IFS= read -r -d '' recipient < "${RECIPIENT_FILE}" || true
recipient="${recipient%$'\n'}"
# X25519 の公開鍵だけを受け付ける。プラグインの公開鍵（age1<名前>1...）は、文字の種類と長さが一致しない。
if [[ ! "${recipient}" =~ ^age1[023456789acdefghjklmnpqrstuvwxyz]{58}$ ]]; then
  report_ng "書き出し" "${RECIPIENT_FILE} の内容が X25519 の公開鍵 1 行だけではない"
  finish
fi

migration_rc=0
migration_count="$(PGOPTIONS='-c lock_timeout=60s' psql -X -At --no-password -v ON_ERROR_STOP=1 -d portfolio \
  -c 'SELECT count(*) FROM public.schema_migrations')" || migration_rc=$?
if (( migration_rc != 0 )); then
  report_ng "書き出し" "適用済みのマイグレーションの記録を読み取れない (psql exit=${migration_rc})"
  finish
fi
if [[ ! "${migration_count}" =~ ^[0-9]+$ ]] || (( migration_count < 1 )); then
  report_ng "書き出し" "適用済みのマイグレーションの記録がない（空の DB とみなす）"
  finish
fi

# 2. 書き出した内容をパイプで age に渡し、暗号化したファイルだけを書く。
work_dir="$(mktemp -d "${TMPDIR:-/tmp}/portfolio-backup.XXXXXXXXXX")"
enc_file="${work_dir}/dump.age"
curl_cfg="${work_dir}/curl.conf"

dump_started="${SECONDS}"
pipe_rc=(0 0)
pg_dump -Fc --no-password --lock-wait-timeout=60s -d portfolio \
  | age -R "${RECIPIENT_FILE}" > "${enc_file}" || pipe_rc=("${PIPESTATUS[@]}")
if (( pipe_rc[0] != 0 || pipe_rc[1] != 0 )); then
  report_ng "書き出し" "失敗 (pg_dump exit=${pipe_rc[0]}, age exit=${pipe_rc[1]})"
  finish
fi
dump_bytes="$(stat -c %s -- "${enc_file}")"
report_ok "書き出し" "${dump_bytes} バイト、$((SECONDS - dump_started)) 秒"

# 3. 送信先を読み取る。
url_prefix=""
curl_proto="=https"
if [[ -n "${PORTFOLIO_BACKUP_TEST_URL:-}" ]]; then
  if [[ ! "${PORTFOLIO_BACKUP_TEST_URL}" =~ ${TEST_URL_REGEX} ]]; then
    report_ng "送信" "PORTFOLIO_BACKUP_TEST_URL の形式が不正"
    finish
  fi
  url_prefix="${PORTFOLIO_BACKUP_TEST_URL}"
  curl_proto="=http"
else
  cred_file="${CREDENTIALS_DIRECTORY:-}/${CRED_NAME}"
  if [[ -z "${CREDENTIALS_DIRECTORY:-}" || ! -f "${cred_file}" || ! -r "${cred_file}" ]]; then
    report_ng "送信" "シークレットのファイルが見つからない (${CRED_NAME})"
    finish
  fi
  raw=""
  IFS= read -r -d '' raw < "${cred_file}" || true
  url_prefix="${raw#"${raw%%[![:space:]]*}"}"
  url_prefix="${url_prefix%"${url_prefix##*[![:space:]]}"}"
  if [[ ! "${url_prefix}" =~ ${URL_REGEX} ]]; then
    report_ng "送信" "シークレットの形式が不正 (${CRED_NAME})"
    finish
  fi
fi

# 4. ファイルを送信する。200 だけを成功とする。
content_md5="$(openssl dgst -md5 -binary "${enc_file}" | openssl base64)"
attempt=0
last_error=""
while :; do
  attempt=$((attempt + 1))
  # 前の送信が実は成功していても保持ルールで拒否されないよう、毎回新しい名前にする。
  object_name="portfolio-$(date -u +%Y%m%dT%H%M%SZ).dump.age"
  printf 'url = "%s%s"\n' "${url_prefix}" "${object_name}" > "${curl_cfg}"

  http_code=""
  curl_rc=0
  http_code="$(curl -q \
    --proto "${curl_proto}" \
    -K "${curl_cfg}" \
    -s \
    -o /dev/null \
    -w '%{http_code}' \
    -A "portfolio-backup" \
    -H "Content-MD5: ${content_md5}" \
    -T "${enc_file}" \
    --connect-timeout 10 \
    --max-time 150 \
    2>/dev/null)" || curl_rc=$?

  if [[ "${curl_rc}" -eq 0 && "${http_code}" == "200" ]]; then
    report_ok "送信" "${object_name}（試行 ${attempt} 回）"
    finish
  fi

  if [[ "${http_code}" =~ ^[1-9][0-9][0-9]$ && "${http_code}" != "200" ]]; then
    last_error="HTTP ${http_code}"
  else
    last_error="curl の終了コード ${curl_rc}"
  fi

  # 401、403、404 は、リトライしても成功しない。
  case "${http_code}" in
    401|403|404) break ;;
  esac
  if (( attempt > ${#RETRY_WAITS[@]} )); then
    break
  fi
  sleep "${RETRY_WAITS[attempt - 1]}"
done

report_ng "送信" "${last_error}"
finish
