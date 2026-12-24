#!/usr/bin/env bash
# ハニーポットの受け渡し用バケットの読み取り用の URL で、指定したファイルを読めることと、一覧の取得と書き込みができないことを確かめる。
# 本番 VM（portfolio-web）で、確認用のファイル名を 1 つ指定し、sudo で実行する。
# URL、ホスト名、応答の本文と message は出力しない。
set -euo pipefail
umask 077

if [[ "$(hostname -s 2>/dev/null || true)" != "portfolio-web" ]]; then
  echo "Error: hostname -s does not match portfolio-web. Aborting." >&2
  exit 1
fi

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: Run this script with sudo." >&2
  exit 1
fi

if [[ $# -ne 1 || ! "$1" =~ ^check-[0-9]{8}T[0-9]{6}Z$ ]]; then
  echo "check-honeypot-url: 確認用のファイル名を 1 つだけ、check-20260102T030405Z の形式で指定してください。" >&2
  exit 2
fi
object_name="$1"

CRED_NAME="honeypot-read-url"
CRED_FILE="/etc/credstore/${CRED_NAME}"
# put-credential.sh と同じ条件。
URL_REGEX='^https://[A-Za-z0-9.-]+\.oci\.customer-oci\.com/p/[^][:space:]"\?#/]+/n/[^][:space:]"\?#/]+/b/portfolio-honeypot-transfer/o/$'

# 0. 前提を確認する（1 つでも違えば、通信せずに終了する）。
for cmd in curl python3 sha256sum stat systemd-run; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "Error: Required command not found: ${cmd}" >&2
    exit 1
  fi
done

if [[ ! -f "${CRED_FILE}" || -L "${CRED_FILE}" || "$(stat -c '%u:%g %a' "${CRED_FILE}")" != "0:0 600" ]]; then
  echo "Error: ${CRED_FILE} が root:root 0600 の通常のファイルとして存在しません。put-credential.sh で配置してください。" >&2
  exit 1
fi
url="$(< "${CRED_FILE}")"
if [[ ! "${url}" =~ ${URL_REGEX} ]]; then
  echo "Error: ${CRED_FILE} の形式が違います。put-credential.sh で配置し直してください。" >&2
  exit 1
fi
unset url

ng_count=0

report_ok() {
  printf '[OK] %s: %s\n' "$1" "$2"
}

report_ng() {
  ng_count=$((ng_count + 1))
  printf '[NG] %s: %s\n' "$1" "$2"
}

# request と read_check は、下の systemd-run で作るユニットの中で実行する。

# <ファイル名（空なら一覧の取得）> [書き込むファイル]。結果を http_code、curl_rc、result に入れる。
# 応答の本文は 1KB で打ち切り、超えたら curl の終了コードが 63 になる。
# shellcheck disable=SC2329
request() {
  local error_code=""
  local -a upload_args=()
  http_code=""
  curl_rc=0
  if [[ $# -eq 2 ]]; then
    upload_args=(-T "$2")
  fi
  rm -f -- "${work_dir}/body"
  printf 'url = "%s%s"\n' "${url_prefix}" "$1" > "${work_dir}/curl.conf"
  http_code="$(curl -q -6 --proto =https -K "${work_dir}/curl.conf" -s \
    -o "${work_dir}/body" -w '%{http_code}' "${upload_args[@]}" --max-filesize 1024 \
    --connect-timeout 10 --max-time 60 2>/dev/null)" || curl_rc=$?
  # 応答の message は、バケットやネームスペースの名前を含みうるので、code だけを取り出す。
  if [[ "${http_code}" != "200" ]]; then
    error_code="$(python3 -I -c '
import json, re, sys
with open(sys.argv[1], encoding="utf-8") as f:
    code = json.load(f)["code"]
if re.fullmatch("[A-Za-z]{1,64}", code):
    print(code)
' "${work_dir}/body" 2>/dev/null)" || error_code=""
    error_code="${error_code:-（code なし）}"
  fi
  result="HTTP ${http_code:-なし}${error_code:+ ${error_code}}、curl の終了コード ${curl_rc}"
}

# <確認用のファイル名>
# shellcheck disable=SC2329
read_check() {
  local cred_file stamp write_name
  cred_file="${CREDENTIALS_DIRECTORY:-}/honeypot-read-url"
  if [[ ! -r "${cred_file}" ]]; then
    report_ng "読み取り" "ユニットにシークレット honeypot-read-url が渡されていない"
    exit 1
  fi
  url_prefix="$(< "${cred_file}")"

  work_dir="$(mktemp -d)"
  trap 'rm -rf -- "${work_dir}"' EXIT

  # 読み取りに失敗したら、ここで終了する。URL が無効でも残りの 2 つは失敗の応答になり、拒否されたのかを区別できないため。
  printf 'ファイル名: %s\n' "$1"
  request "$1"
  if [[ "${curl_rc}" -ne 0 || "${http_code}" != "200" || ! -f "${work_dir}/body" ]]; then
    report_ng "読み取り（IPv6）" "${result}"
    exit 1
  fi
  report_ok "読み取り（IPv6）" "HTTP 200"
  printf 'SHA-256: %s\n' "$(sha256sum < "${work_dir}/body" | cut -d ' ' -f 1)"

  request ""
  if [[ "${curl_rc}" -eq 0 && "${http_code}" == "404" ]]; then
    report_ok "一覧の取得の拒否" "${result}"
  else
    report_ng "一覧の取得の拒否" "${result}"
  fi

  stamp="$(date -u +%Y%m%dT%H%M%SZ)"
  write_name="check-${stamp}-write"
  printf '%s\n' "${stamp}" > "${work_dir}/data"
  request "${write_name}" "${work_dir}/data"
  if [[ "${curl_rc}" -eq 0 && "${http_code}" == "404" ]]; then
    report_ok "書き込みの拒否" "${result}"
  else
    report_ng "書き込みの拒否" "${result}（書き込もうとしたファイル名: ${write_name}）"
  fi

  if (( ng_count > 0 )); then
    exit 1
  fi
}

# ユニットのユーザーは /home の下のファイルを読めないことがあるので、関数の定義を標準入力で渡す。
# URL は LoadCredential だけで渡す。ファイル名は、上で形式を確かめている。
unit_script="$(
  printf '%s\n' 'set -euo pipefail' 'umask 077' 'ng_count=0'
  declare -f report_ok report_ng request read_check
  printf 'read_check %s < /dev/null\n' "${object_name}"
)"

unit_rc=0
unit_out="$(systemd-run --quiet --wait --pipe --collect \
  -p DynamicUser=yes \
  -p LoadCredential="${CRED_NAME}" \
  /bin/bash -s <<< "${unit_script}")" || unit_rc=$?
if [[ -n "${unit_out}" ]]; then
  printf '%s\n' "${unit_out}"
fi
if [[ "${unit_rc}" -ne 0 ]]; then
  if [[ "${unit_out}" == *'[NG]'* ]]; then
    ng_count=$((ng_count + 1))
  else
    report_ng "読み取りの確認" "ユニットが途中で終了した（終了コード ${unit_rc}）"
  fi
elif [[ "${unit_out}" != *'[OK] 書き込みの拒否'* ]]; then
  # ユニットが SIGTERM で止められると、systemd-run --wait は 0 を返す。
  report_ng "読み取りの確認" "最後まで実行されていない"
fi

if (( ng_count > 0 )); then
  echo "[NG] があります。"
  exit 1
fi
echo "すべて [OK] です。SHA-256 が、ハニーポットの VM で書き込んだときに表示されたものと一致することを確認してください。"
