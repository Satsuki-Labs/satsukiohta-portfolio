#!/usr/bin/env bash
# 本番 VM から Slack 中継 Worker へ 1 通の通知を送る（systemd サービスから実行）。
# 送信先の情報（URL と認証キー）を扱うのはこのスクリプトだけにする。
# 秘密の値は $CREDENTIALS_DIRECTORY から読み、引数・環境変数・出力に出さない。
set -euo pipefail
umask 077

if [[ $# -ne 0 ]]; then
  echo "portfolio-notify: 引数は受け付けません。本文は標準入力で渡してください。" >&2
  exit 2
fi

msg=""
IFS= read -r -d '' msg || true
if [[ -z "${msg//[[:space:]]/}" ]]; then
  echo "portfolio-notify: 通知する本文が空です。" >&2
  exit 2
fi

CRED_VALUE=""
read_credential() {
  local cred_name="$1"
  local cred_dir="${CREDENTIALS_DIRECTORY:-}"
  local cred_file raw trimmed

  if [[ -z "${cred_dir}" ]]; then
    printf 'portfolio-notify: CREDENTIALS_DIRECTORY が未設定です (%s)\n' "${cred_name}" >&2
    return 3
  fi

  cred_file="${cred_dir}/${cred_name}"
  if [[ ! -f "${cred_file}" || ! -r "${cred_file}" ]]; then
    printf 'portfolio-notify: 秘密情報のファイルが見つかりません (%s)\n' "${cred_name}" >&2
    return 3
  fi

  raw=""
  IFS= read -r -d '' raw < "${cred_file}" || true

  trimmed="${raw#"${raw%%[![:space:]]*}"}"
  trimmed="${trimmed%"${trimmed##*[![:space:]]}"}"

  if [[ -z "${trimmed}" ]]; then
    printf 'portfolio-notify: 秘密情報のファイルが空です (%s)\n' "${cred_name}" >&2
    return 3
  fi

  if [[ "${trimmed}" == *$'\n'* || "${trimmed}" == *$'\r'* || "${trimmed}" == *[[:space:]]* || "${trimmed}" == *'"'* || "${trimmed}" == *"\\"* ]]; then
    printf 'portfolio-notify: 秘密情報の形式が不正です (%s)\n' "${cred_name}" >&2
    return 3
  fi

  CRED_VALUE="${trimmed}"
  return 0
}

if ! read_credential "slack-relay-url"; then
  exit 3
fi
relay_url="${CRED_VALUE}"

if [[ "${relay_url}" != https://* || "${relay_url}" == "https://" ]]; then
  printf 'portfolio-notify: 送り先の URL は https:// で始まる必要があります (%s)\n' "slack-relay-url" >&2
  exit 3
fi

if ! read_credential "slack-relay-key"; then
  exit 3
fi
relay_key="${CRED_VALUE}"
CRED_VALUE=""

payload_rc=0
payload="$(printf '%s' "${msg}" | python3 -c 'import json, sys; sys.stdout.write(json.dumps({"text": sys.stdin.read()}, ensure_ascii=False))' 2>/dev/null)" || payload_rc=$?
if [[ "${payload_rc}" -ne 0 || -z "${payload}" ]]; then
  printf 'portfolio-notify: 本文の JSON 生成に失敗しました (python3 exit=%d)\n' "${payload_rc}" >&2
  exit 1
fi

curl_cfg=""
cleanup() {
  if [[ -n "${curl_cfg}" ]]; then
    rm -f -- "${curl_cfg}"
  fi
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

curl_cfg="$(mktemp "${TMPDIR:-/tmp}/portfolio-notify.XXXXXXXXXX")"
printf 'url = "%s"\nheader = "Authorization: Bearer %s"\n' "${relay_url}" "${relay_key}" > "${curl_cfg}"

curl_rc=0
curl -q \
  --proto =https \
  -K "${curl_cfg}" \
  -s \
  --fail \
  -o /dev/null \
  -A "portfolio-notify" \
  -H "Content-Type: application/json" \
  --connect-timeout 5 \
  --max-time 15 \
  --retry 2 \
  --retry-max-time 45 \
  --data-binary @- \
  <<< "${payload}" 2>/dev/null || curl_rc=$?

if [[ "${curl_rc}" -ne 0 ]]; then
  printf 'portfolio-notify: 送信に失敗しました (curl exit=%d)\n' "${curl_rc}" >&2
  exit 1
fi
