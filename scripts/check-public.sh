#!/usr/bin/env bash
# 公開禁止のパスとテキストの内容を検査する。IPv6 は誤検知を避けるため対象外。
# プライベートIPv4（10.0.0.0/8、172.16.0.0/12、192.168.0.0/16）は許可する。
# --staged はインデックス、--all は追跡中のファイルの作業ツリーを調べる。
set -euo pipefail
export LC_ALL=C
export GIT_LITERAL_PATHSPECS=1

ALLOWED_IPV4=(
  '0.0.0.0'
  '127.0.0.1'
  '169.254.169.254'
  '255.255.255.255'
)

if [[ $# != 1 || ( $1 != --staged && $1 != --all ) ]]; then
  printf 'Usage: %s --staged|--all\n' "$0" >&2
  exit 2
fi
mode=$1
cd "$(git rev-parse --show-toplevel)"
scratch=$(mktemp -d "${TMPDIR:-/tmp}/check-public.XXXXXXXX")
trap 'rm -rf -- "$scratch"' EXIT

if [[ $mode == --staged ]]; then
  git diff --cached --name-only --diff-filter=ACMR -z > "$scratch/paths"
  grep_mode=(--cached)
else
  git ls-files -z > "$scratch/paths"
  grep_mode=()
fi

failed=0
report() {
  # 検出した秘密の値そのものは表示しない。パスの検出は便宜上1行目とする。
  printf '%s:%d: %s\n' "$path" "$1" "$2" >&2
  failed=1
}

private_key_pattern='-----BEGIN[ A-Z]*PRIVATE[ ]KEY-----'
slack_pattern='hooks[.]slack[.]com/services/'
github_pattern='(^|[^[:alnum:]_])(gh[p]_|github[_]pat_)[[:alnum:]_]{10,}'
healthchecks_pattern='hc-ping[.]com/[[:xdigit:]]{8}(-[[:xdigit:]]{4}){3}-[[:xdigit:]]{12}'
ocid_pattern='ocid[1][.]'
r2_pattern='[[:xdigit:]]{32}[.]([[:alnum:]-]+[.])?r2[.]cloudflarestorage[.]com'

check_ipv4() {
  local rest=$1 candidate octet normalized valid allowed entry
  local -a octets numeric_octets
  # 数字とドットの連続全体を取るので、5区切りや範囲外の一部分を拾わない。
  while [[ $rest =~ [0-9.]+ ]]; do
    candidate=${BASH_REMATCH[0]}
    rest=${rest#*"$candidate"}
    # 末尾のドット1つは文の区切りとして除く。先頭や途中の続きは残す。
    candidate=${candidate%.}
    [[ $candidate =~ ^[0-9]+([.][0-9]+){3}$ ]] || continue
    IFS=. read -r -a octets <<< "$candidate"
    valid=1
    numeric_octets=()
    for octet in "${octets[@]}"; do
      # 先頭の0を除いてから比較し、8進数扱いや巨大な整数の桁あふれを避ける。
      normalized=${octet#"${octet%%[!0]*}"}
      normalized=${normalized:-0}
      if [[ ${#normalized} -gt 3 ]] || (( 10#$normalized > 255 )); then
        valid=0
        break
      fi
      numeric_octets+=("$((10#$normalized))")
    done
    (( valid )) || continue
    # 検証・正規化した数値でプライベートの範囲を比べる。
    if (( numeric_octets[0] == 10 ||
          (numeric_octets[0] == 172 && numeric_octets[1] >= 16 && numeric_octets[1] <= 31) ||
          (numeric_octets[0] == 192 && numeric_octets[1] == 168) )); then
      continue
    fi
    allowed=0
    for entry in "${ALLOWED_IPV4[@]}"; do
      if [[ $candidate == "$entry" ]]; then
        allowed=1
        break
      fi
    done
    if (( ! allowed )); then
      report "$line_number" '許可されていないIPv4アドレス'
    fi
  done
}

while IFS= read -r -d '' path; do
  case "/$path" in
    */docs/*|*/honeypot/*|*/ai-workspace/*|*/.terraform/*)
      report 1 '公開禁止のフォルダ'
      ;;
  esac
  case "${path##*/}" in
    .env|.env.*|*.pem|*.key|*.tfstate|*.tfstate.*|*.tfvars|*.tfplan|backend.hcl)
      report 1 '公開禁止のファイル名'
      ;;
  esac

  # -I はGitのバイナリ判定（diff属性を含む）に従う。
  # 一致なしはバイナリまたは空ファイル。読み出しエラーは検査成功にしない。
  if git grep -I --no-textconv -l "${grep_mode[@]}" -e '' -- "$path" > /dev/null; then
    if [[ $mode == --staged ]]; then
      git show ":$path" > "$scratch/content"
    else
      cat -- "$path" > "$scratch/content"
    fi
  else
    status=$?
    if [[ $status != 1 ]]; then
      printf '%s:1: ファイルの検査に失敗しました\n' "$path" >&2
      exit "$status"
    fi
    continue
  fi

  line_number=0
  while IFS= read -r line || [[ -n $line ]]; do
    line_number=$((line_number + 1))
    [[ ! $line =~ $private_key_pattern ]] || report "$line_number" '秘密鍵の見出し'
    [[ ! $line =~ $slack_pattern ]] || report "$line_number" 'Slack Webhook URL'
    [[ ! $line =~ $github_pattern ]] || report "$line_number" 'GitHubトークン'
    [[ ! $line =~ $healthchecks_pattern ]] || report "$line_number" 'Healthchecks.io URL'
    [[ ! $line =~ $ocid_pattern ]] || report "$line_number" 'Oracle Cloud ID'
    [[ ! $line =~ $r2_pattern ]] || report "$line_number" 'R2 state接続先'
    check_ipv4 "$line"
  done < "$scratch/content"
done < "$scratch/paths"

exit "$failed"
