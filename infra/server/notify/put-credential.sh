#!/usr/bin/env bash
# 本番 VM（portfolio-web）の /etc/credstore/ に秘密情報を 1 つずつ置く（または状態を確認する）。
# sudo で実行する。値を引数・環境変数・出力・履歴に出さない。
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

CREDSTORE_DIR="/etc/credstore"
ALLOWED_NAMES=(
  "slack-relay-url"
  "slack-relay-key"
  "hc-ping-health"
  "hc-ping-cert-check"
  "hc-ping-deploy"
  "hc-ping-metrics"
  "hc-ping-daily"
  "uptimerobot-api-key"
  "hc-ping-backup"
  "backup-write-url"
  "cloudflare-api-token"
  "honeypot-read-url"
)
allowed_names_text="$(printf '、%s' "${ALLOWED_NAMES[@]}")"
allowed_names_text="${allowed_names_text#、}"

if [[ $# -ne 1 ]]; then
  echo "put-credential: 引数は 1 つだけ指定してください（--list、${allowed_names_text} のいずれか）。" >&2
  exit 2
fi

arg="$1"

if [[ "${arg}" == "--list" ]]; then
  comparable=()
  for name in "${ALLOWED_NAMES[@]}"; do
    path="${CREDSTORE_DIR}/${name}"
    if [[ ! -e "${path}" && ! -L "${path}" ]]; then
      printf '%s: なし\n' "${name}"
    elif [[ ! -f "${path}" || -L "${path}" ]]; then
      printf '%s: 通常ファイルではない\n' "${name}"
    else
      meta="$(stat -c '%u:%g %a' "${path}" 2>/dev/null || true)"
      if [[ "${meta}" == "0:0 600" ]]; then
        printf '%s: あり（root:root 0600）\n' "${name}"
        comparable+=("${name}")
      else
        printf '%s: あり（持ち主または許可が root:root 0600 ではない: %s）\n' "${name}" "${meta:-不明}"
      fi
    fi
  done

  # 同じ値を 2 か所に貼り付けた誤りは形式の検査では見つからないため、中身を比べる。値やハッシュ値は出力しない。
  has_same=0
  compare_failed=0
  declare -A grouped=()
  for (( i = 0; i < ${#comparable[@]}; i++ )); do
    name="${comparable[i]}"
    if [[ -n "${grouped[${name}]:-}" ]]; then
      continue
    fi
    same_names="${name}"
    for other in "${comparable[@]:i+1}"; do
      cmp_status=0
      cmp -s -- "${CREDSTORE_DIR}/${name}" "${CREDSTORE_DIR}/${other}" 2>/dev/null || cmp_status=$?
      if (( cmp_status == 0 )); then
        same_names+=", ${other}"
        grouped["${other}"]=1
      elif (( cmp_status != 1 )); then
        compare_failed=1
      fi
    done
    if [[ "${same_names}" != "${name}" ]]; then
      has_same=1
      printf '同じ中身: %s\n' "${same_names}"
    fi
  done

  if (( compare_failed )); then
    printf '同じ中身: 比較に失敗\n'
  elif (( ! has_same )); then
    printf '同じ中身: なし\n'
  fi
  if (( has_same || compare_failed )); then
    exit 1
  fi
  exit 0
fi

valid_name=0
for name in "${ALLOWED_NAMES[@]}"; do
  if [[ "${arg}" == "${name}" ]]; then
    valid_name=1
    break
  fi
done

if (( ! valid_name )); then
  echo "put-credential: 受け付けない名前です（${allowed_names_text} のみ）。" >&2
  exit 2
fi

cred_name="${arg}"

printf '%s の値を貼り付けて Enter を押してください（画面には表示されません）: ' "${cred_name}" >&2
raw_value=""
if ! IFS= read -rs raw_value; then
  printf '\n' >&2
  if [[ -z "${raw_value}" ]]; then
    echo "put-credential: 値を読み取れませんでした。何も変更せず終了します。" >&2
    exit 1
  fi
else
  printf '\n' >&2
fi

# 前後の空白を落とす。
trimmed="${raw_value#"${raw_value%%[![:space:]]*}"}"
trimmed="${trimmed%"${trimmed##*[![:space:]]}"}"

if [[ -z "${trimmed}" ]]; then
  echo "put-credential: 値が空です。何も変更せず終了します。" >&2
  exit 1
fi

if [[ "${trimmed}" == *[[:space:]]* || "${trimmed}" == *'"'* || "${trimmed}" == *"\\"* || "${trimmed}" == *$'\n'* || "${trimmed}" == *$'\r'* ]]; then
  printf 'put-credential: %s に使用できない文字（空白・引用符・バックスラッシュ・改行）が含まれています。何も変更せず終了します。\n' "${cred_name}" >&2
  exit 1
fi

case "${cred_name}" in
  slack-relay-url)
    if [[ "${trimmed}" != https://*.workers.dev/notify ]]; then
      echo "put-credential: slack-relay-url は https:// で始まり .workers.dev/notify で終わる必要があります。何も変更せず終了します。" >&2
      exit 1
    fi
    host_part="${trimmed#https://}"
    host_part="${host_part%.workers.dev/notify}"
    if [[ -z "${host_part}" || "${host_part}" == */* ]]; then
      echo "put-credential: slack-relay-url のホスト名が不正です。何も変更せず終了します。" >&2
      exit 1
    fi
    ;;
  slack-relay-key)
    if [[ ${#trimmed} -lt 32 || ! "${trimmed}" =~ ^[A-Za-z0-9_-]+$ ]]; then
      echo "put-credential: slack-relay-key は 32 文字以上で英数字と -・_ のみである必要があります。何も変更せず終了します。" >&2
      exit 1
    fi
    ;;
  hc-ping-health|hc-ping-cert-check|hc-ping-deploy|hc-ping-metrics|hc-ping-daily|hc-ping-backup)
    # 入力は画面に表示されないため、2 回貼り付けても気づけるように、UUID 1 つだけの形式を確認する。
    if [[ ! "${trimmed}" =~ ^https://hc-ping\.com/[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$ ]]; then
      printf 'put-credential: %s は https://hc-ping.com/ の後ろに UUID が 1 つだけ続く URL である必要があります（2 回貼り付けていないかも確認してください）。何も変更せず終了します。\n' "${cred_name}" >&2
      exit 1
    fi
    ;;
  uptimerobot-api-key)
    if [[ ! "${trimmed}" =~ ^[A-Za-z0-9-]{20,}$ ]]; then
      echo "put-credential: uptimerobot-api-key は 20 文字以上の英数字とハイフンだけで指定してください。何も変更せず終了します。" >&2
      exit 1
    fi
    ;;
  cloudflare-api-token)
    # 先頭の種類の表示（cfut_ か cfat_）が 1 つだけあることを確かめ、2 回の貼り付けにも気づけるようにする。
    if [[ ! "${trimmed}" =~ ^cf(ut|at)_[A-Za-z0-9_-]{41,}$ || "${trimmed:5}" == *cfut_* || "${trimmed:5}" == *cfat_* ]]; then
      echo "put-credential: cloudflare-api-token は cfut_ か cfat_ で始まる API トークン 1 つだけである必要があります（2 回貼り付けていないかも確認してください）。何も変更せず終了します。" >&2
      exit 1
    fi
    ;;
  backup-write-url|honeypot-read-url)
    # 別の用途の URL を誤って配置すると、送信が成功し続けるなどして気づけないため、接続先とバケットを確認する。
    if [[ "${cred_name}" == "backup-write-url" ]]; then
      bucket="portfolio-db-backup"
    else
      bucket="portfolio-honeypot-transfer"
    fi
    url_regex='^https://[A-Za-z0-9.-]+\.oci\.customer-oci\.com/p/[^][:space:]"\?#/]+/n/[^][:space:]"\?#/]+/b/'"${bucket}"'/o/$'
    if [[ ! "${trimmed}" =~ ${url_regex} ]]; then
      echo "put-credential: ${cred_name} は、ホスト名が .oci.customer-oci.com で終わり、パスが /p/<トークン>/n/<ネームスペース>/b/${bucket}/o/ の https:// の URL である必要があります（2 回貼り付けていないかも確認してください）。何も変更せず終了します。" >&2
      exit 1
    fi
    ;;
esac

if [[ -L "${CREDSTORE_DIR}" ]]; then
  echo "put-credential: /etc/credstore がシンボリックリンクのため中止します。" >&2
  exit 1
fi

install -d -m 0700 -o root -g root "${CREDSTORE_DIR}"
chown root:root "${CREDSTORE_DIR}"
chmod 0700 "${CREDSTORE_DIR}"

tmp_file=""
cleanup() {
  if [[ -n "${tmp_file}" ]]; then
    rm -f -- "${tmp_file}"
  fi
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

tmp_file="$(mktemp "${CREDSTORE_DIR}/.tmp.XXXXXXXXXX")"
chown root:root "${tmp_file}"
chmod 0600 "${tmp_file}"
printf '%s\n' "${trimmed}" > "${tmp_file}"
mv -f -- "${tmp_file}" "${CREDSTORE_DIR}/${cred_name}"
tmp_file=""

printf 'put-credential: %s を置いた\n' "${cred_name}"
