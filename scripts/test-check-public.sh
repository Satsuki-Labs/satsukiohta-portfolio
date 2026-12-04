#!/usr/bin/env bash
# 各ケースを独立した一時リポジトリで実行する。秘密の形は実行時に組み立てる。
set -euo pipefail
export LC_ALL=C
export GIT_CONFIG_NOSYSTEM=1
export GIT_CONFIG_GLOBAL=/dev/null
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_PREFIX

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
checker=$script_dir/check-public.sh
scratch=$(mktemp -d "${TMPDIR:-/tmp}/test-check-public.XXXXXXXX")
trap 'rm -rf -- "$scratch"' EXIT
# 標準のignoreファイルも含め、利用者のGit設定を参照しない。
export HOME="$scratch/home"
export XDG_CONFIG_HOME="$HOME/.config"
mkdir -p -- "$XDG_CONFIG_HOME"
cases=0
checks=0
failures=0

new_repo() {
  cases=$((cases + 1))
  mkdir -- "$scratch/repo-$cases"
  cd -- "$scratch/repo-$cases"
  git init -q --template=
  git config user.name 'Public guard test'
  git config user.email 'test@example.invalid'
  git config core.autocrlf false
  git config core.hooksPath "$scratch/no-hooks"
  git config commit.gpgSign false
}

expect() {
  local mode=$1 expected=$2 diagnostic=${3:-} status=0
  checks=$((checks + 1))
  bash "$checker" "$mode" > "$scratch/output" 2>&1 || status=$?
  if [[ $status != "$expected" ]]; then
    printf 'FAIL: %s %s (expected=%s actual=%s)\n' "$label" "$mode" "$expected" "$status" >&2
    cat -- "$scratch/output" >&2
    failures=$((failures + 1))
  elif [[ -n $diagnostic ]] && ! grep -Fq -- "$diagnostic" "$scratch/output"; then
    printf 'FAIL: %s %s (missing diagnostic: %s)\n' "$label" "$mode" "$diagnostic" >&2
    cat -- "$scratch/output" >&2
    failures=$((failures + 1))
  elif [[ $expected == 0 && -s $scratch/output ]]; then
    printf 'FAIL: %s %s (unexpected diagnostic)\n' "$label" "$mode" >&2
    cat -- "$scratch/output" >&2
    failures=$((failures + 1))
  else
    printf 'PASS: %s %s (exit=%s)\n' "$label" "$mode" "$status"
  fi
}

text_case() {
  local expected=$1 path=$2 content=$3 reason=${4:-} line=${5:-1}
  new_repo
  mkdir -p -- "$(dirname -- "$path")"
  printf '%s\n' "$content" > "$path"
  git add -f -- ":(literal)$path"
  local diagnostic=''
  [[ -z $reason ]] || diagnostic="$path:$line: $reason"
  expect --staged "$expected" "$diagnostic"
  expect --all "$expected" "$diagnostic"
}

ip() { printf '%s.%s.%s.%s' "$@"; }
legacy_prefix='ghp'
fine_prefix='github_pat'
legacy_token="${legacy_prefix}_abcdefghij"
fine_token="${fine_prefix}_abcdefghij"
begin='-----BEGIN'
private='PRIVATE'
key='KEY-----'
slack_host='hooks.slack'
healthchecks_host='hc-ping'
uuid_head='01234567'
oracle_prefix='ocid1'
blocked_ip=$(ip 11 0 0 5)
allowed_ip=$(ip 127 0 0 1)

for path in docs/x.md backend/docs/x.md honeypot/x ai-workspace/x .terraform/x; do
  label="forbidden directory: $path"
  text_case 1 "$path" 'ordinary text' '公開禁止のフォルダ'
done
for path in .env backend/.env.local a.pem a.key terraform.tfstate terraform.tfstate.backup infra/prod.tfvars prod.tfplan infra/terraform/prod/e2.tfplan backend.hcl infra/terraform/prod/backend.hcl; do
  label="forbidden filename: $path"
  text_case 1 "$path" 'ordinary text' '公開禁止のファイル名'
done

label='private key without an algorithm'
text_case 1 sample.txt "$begin $private $key" '秘密鍵の見出し'
for algorithm in RSA OPENSSH; do
  label="private key with $algorithm"
  text_case 1 sample.txt "$begin $algorithm $private $key" '秘密鍵の見出し'
done
label='Slack webhook'
text_case 1 sample.txt "https://$slack_host.com/services/example" 'Slack Webhook URL'
label='legacy GitHub token'
text_case 1 sample.txt "$legacy_token" 'GitHubトークン'
label='fine grained GitHub token'
text_case 1 sample.txt "$fine_token" 'GitHubトークン'
label='Healthchecks URL'
text_case 1 sample.txt "https://$healthchecks_host.com/$uuid_head-89ab-cdef-0123-456789abcdef" 'Healthchecks.io URL'
label='Oracle Cloud ID'
text_case 1 sample.txt "$oracle_prefix.instance.region.example" 'Oracle Cloud ID'
r2_account='0123456789abcdef'
r2_host='r2'
r2_domain='cloudflarestorage'
for region in '' 'eu.'; do
  label="R2 state endpoint with region: ${region:-none}"
  text_case 1 sample.txt "https://$r2_account$r2_account.$region$r2_host.$r2_domain.com" 'R2 state接続先'
done
label='R2 account placeholder'
text_case 0 sample.txt "<account_id>.$r2_host.$r2_domain.com"
label='backend configuration example'
text_case 0 backend.hcl.example 'ordinary text'
label='tfplan example'
text_case 0 prod.tfplan.example 'ordinary text'
label='non-allowlisted IPv4'
text_case 1 sample.txt "$blocked_ip" '許可されていないIPv4アドレス'
label='non-allowlisted IPv4 at the end of a sentence'
text_case 1 sample.txt "see $blocked_ip." '許可されていないIPv4アドレス'
label='non-allowlisted IPv4 with port'
text_case 1 sample.txt "$(ip 203 0 113 7):8080" '許可されていないIPv4アドレス'
label='allowed then forbidden IPv4 on the same line'
text_case 1 sample.txt "$allowed_ip $blocked_ip" '許可されていないIPv4アドレス'
label='forbidden then allowed IPv4 on the same line'
text_case 1 sample.txt "$blocked_ip $allowed_ip" '許可されていないIPv4アドレス'
private_ip=$(ip 10 0 0 5)
label='private then forbidden IPv4 on the same line'
text_case 1 sample.txt "$private_ip $blocked_ip" '許可されていないIPv4アドレス'
label='forbidden then private IPv4 on the same line'
text_case 1 sample.txt "$blocked_ip $private_ip" '許可されていないIPv4アドレス'
for value in "$(ip 10 0 0 0)/16" "$(ip 10 255 255 255)" "$(ip 172 16 0 1)" "$(ip 172 31 255 255)" "$(ip 192 168 1 10)/24"; do
  label="private IPv4: $value"
  text_case 0 sample.txt "$value"
done
for value in "$(ip 172 15 0 1)" "$(ip 172 32 0 1)" "$(ip 192 169 0 1)" "$(ip 11 0 0 1)"; do
  label="IPv4 outside private ranges: $value"
  text_case 1 sample.txt "$value" '許可されていないIPv4アドレス'
done
label='line numbers in diagnostics'
text_case 1 sample.txt $'ordinary text\n'"$legacy_token" 'GitHubトークン' 2

for value in "$(ip 0 0 0 0)" "$(ip 0 0 0 0)/0" "$allowed_ip" "$allowed_ip:8080" "$(ip 169 254 169 254)" "$(ip 255 255 255 255)"; do
  label="allowlisted IPv4: $value"
  text_case 0 sample.txt "$value"
done
for value in "$(ip 0 0 0 0)" "$allowed_ip" "$(ip 169 254 169 254)" "$(ip 255 255 255 255)"; do
  label="allowlisted IPv4 at the end of a sentence: $value"
  text_case 0 sample.txt "see $value."
done
for value in '1.2.3' "$(ip 1 2 3 4).5" "$(ip 999 1 1 1)" "$(ip 1 256 1 1)" 'highp_value'; do
  label="ordinary value: $value"
  text_case 0 sample.txt "$value"
done
for value in "x$legacy_token" "_$fine_token" "${legacy_prefix}_abcdefghi"; do
  label='token boundary or insufficient length'
  text_case 0 sample.txt "$value"
done
label='ordinary README'
text_case 0 README.md '# Example project'
label='empty file'
new_repo
: > empty.txt
git add empty.txt
expect --staged 0
expect --all 0

label='binary with a NUL byte'
new_repo
printf '\0%s\n' "$legacy_token $blocked_ip" > image.dat
git add image.dat
expect --staged 0
expect --all 0

label='binary attribute without a NUL byte'
new_repo
printf '*.asset binary\n' > .gitattributes
printf '%s\n' "$legacy_token $blocked_ip" > image.asset
git add .gitattributes image.asset
expect --staged 0
expect --all 0

label='binary still has a forbidden filename'
new_repo
printf '\0%s\n' "$legacy_token" > secret.key
git add secret.key
expect --staged 1 'secret.key:1: 公開禁止のファイル名'
expect --all 1 'secret.key:1: 公開禁止のファイル名'

label='binary tfplan still has a forbidden filename'
new_repo
printf '\0%s\n' "$legacy_token" > prod.tfplan
git add prod.tfplan
expect --staged 1 'prod.tfplan:1: 公開禁止のファイル名'
expect --all 1 'prod.tfplan:1: 公開禁止のファイル名'

label='deleting a forbidden file'
new_repo
printf '%s\n' "$legacy_token" > .env
git add .env
git commit -q -m fixture
git rm -q -- .env
expect --staged 0
expect --all 0

label='a secret remains staged after the working tree is cleaned'
new_repo
printf '%s\n' "$legacy_token" > sample.txt
git add sample.txt
printf 'ordinary text\n' > sample.txt
expect --staged 1 'sample.txt:1: GitHubトークン'
expect --all 0

label='a working tree secret is not staged'
new_repo
printf 'ordinary text\n' > sample.txt
git add sample.txt
printf '%s\n' "$legacy_token" > sample.txt
expect --staged 0
expect --all 1 'sample.txt:1: GitHubトークン'

label='renamed text is still checked'
new_repo
printf '%s\n' "$legacy_token" > original.txt
git add original.txt
git commit -q -m fixture
git mv original.txt renamed.txt
expect --staged 1 'renamed.txt:1: GitHubトークン'
expect --all 1 'renamed.txt:1: GitHubトークン'

label='spaces and pathspec metacharacters in a filename'
text_case 1 'nested dir/[literal].txt' "$legacy_token" 'GitHubトークン'

printf '\n%d cases, %d checks, %d failures\n' "$cases" "$checks" "$failures"
(( failures == 0 ))
