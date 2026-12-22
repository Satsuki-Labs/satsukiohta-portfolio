#!/usr/bin/env bash
# Healthchecks.io へ ping（GET）を 1 回送る（systemd サービスから実行）。
# 秘密の値（Ping URL）は $CREDENTIALS_DIRECTORY から読み、引数・環境変数・出力に出さない。
set -euo pipefail
umask 077

if [[ $# -ne 1 ]]; then
  echo "portfolio-ping: 秘密情報の名前を 1 つだけ指定してください（hc-ping- で始まる英小文字・数字・ハイフン）。" >&2
  exit 2
fi

cred_name="$1"
if [[ ! "${cred_name}" =~ ^hc-ping-[a-z0-9-]+$ ]]; then
  echo "portfolio-ping: 秘密情報の名前が不正です（hc-ping- で始まる英小文字・数字・ハイフンのみ）。" >&2
  exit 2
fi

cred_dir="${CREDENTIALS_DIRECTORY:-}"
if [[ -z "${cred_dir}" ]]; then
  printf 'portfolio-ping: CREDENTIALS_DIRECTORY が未設定です (%s)\n' "${cred_name}" >&2
  exit 3
fi

cred_file="${cred_dir}/${cred_name}"
if [[ ! -f "${cred_file}" || ! -r "${cred_file}" ]]; then
  printf 'portfolio-ping: 秘密情報のファイルが見つかりません (%s)\n' "${cred_name}" >&2
  exit 3
fi

raw=""
IFS= read -r -d '' raw < "${cred_file}" || true

ping_url="${raw#"${raw%%[![:space:]]*}"}"
ping_url="${ping_url%"${ping_url##*[![:space:]]}"}"

if [[ -z "${ping_url}" ]]; then
  printf 'portfolio-ping: 秘密情報のファイルが空です (%s)\n' "${cred_name}" >&2
  exit 3
fi

if [[ "${ping_url}" == *$'\n'* || "${ping_url}" == *$'\r'* || "${ping_url}" == *[[:space:]]* || "${ping_url}" == *'"'* || "${ping_url}" == *"\\"* ]]; then
  printf 'portfolio-ping: 秘密情報の形式が不正です (%s)\n' "${cred_name}" >&2
  exit 3
fi

if [[ "${ping_url}" != https://hc-ping.com/* || "${ping_url}" == "https://hc-ping.com/" ]]; then
  printf 'portfolio-ping: Healthchecks.io の URL ではありません (%s)\n' "${cred_name}" >&2
  exit 3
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

curl_cfg="$(mktemp "${TMPDIR:-/tmp}/portfolio-ping.XXXXXXXXXX")"
printf 'url = "%s"\n' "${ping_url}" > "${curl_cfg}"

curl_rc=0
curl -q \
  --proto =https \
  -K "${curl_cfg}" \
  -s \
  --fail \
  -o /dev/null \
  -A "portfolio-ping" \
  --connect-timeout 5 \
  --max-time 10 \
  --retry 5 \
  --retry-max-time 60 \
  2>/dev/null || curl_rc=$?

if [[ "${curl_rc}" -ne 0 ]]; then
  printf 'portfolio-ping: 合図の送信に失敗しました (curl exit=%d)\n' "${curl_rc}" >&2
  exit 1
fi
