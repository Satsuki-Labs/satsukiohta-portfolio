#!/usr/bin/env bash
# R2 の versions/ の一覧から、削除対象のオブジェクト名を選び出す。
# 標準入力は AWS CLI の --query 'Contents[].[LastModified,Key]' --output text 形式（タブ区切り）。
# LastModified は AWS CLI が出力する同じ形式（UTC の ISO 8601、例: 2026-12-21T09:00:00.000Z）の
# 文字列として辞書順で比較する。
set -euo pipefail
export LC_ALL=C

if (( $# != 2 )); then
  echo "保持するバージョン数と latest の SHA の 2 つを指定してください。" >&2
  exit 1
fi

keep_count=$1
latest_sha=$2

if [[ ! $keep_count =~ ^[1-9][0-9]*$ ]]; then
  echo "保持するバージョン数は 1 以上の整数で指定してください。" >&2
  exit 1
fi

if [[ ! $latest_sha =~ ^[0-9a-f]{40}$ ]]; then
  echo "latest の SHA は 40 文字の 16 進数（小文字）で指定してください。" >&2
  exit 1
fi

declare -A has_tar=()
declare -A has_sig=()
declare -A tar_time=()
declare -A seen_sha=()

while IFS= read -r line || [[ -n $line ]]; do
  line=${line%$'\r'}
  if [[ -z $line || $line == 'None' ]]; then
    continue
  fi
  if [[ $line != *$'\t'* ]]; then
    continue
  fi

  last_modified=${line%%$'\t'*}
  key=${line#*$'\t'}
  if [[ $key == *$'\t'* || -z $last_modified || -z $key ]]; then
    continue
  fi

  if [[ $key =~ ^versions/portfolio-([0-9a-f]{40})\.(tar\.gz|sigstore\.json)$ ]]; then
    sha=${BASH_REMATCH[1]}
    ext=${BASH_REMATCH[2]}
    seen_sha[$sha]=1
    if [[ $ext == 'tar.gz' ]]; then
      has_tar[$sha]=1
      tar_time[$sha]=$last_modified
    else
      has_sig[$sha]=1
    fi
  fi
done

if (( ${#seen_sha[@]} == 0 )); then
  exit 0
fi

records=''
for sha in "${!seen_sha[@]}"; do
  if [[ -n ${has_tar[$sha]:-} ]]; then
    records+=$'1\t'"${tar_time[$sha]}"$'\t'"${sha}"$'\n'
  else
    # .tar.gz がない .sigstore.json はいちばん古い扱いにする。
    records+=$'0\t-\t'"${sha}"$'\n'
  fi
done

sorted_records=$(printf '%s' "$records" | LC_ALL=C sort -t $'\t' -k1,1r -k2,2r -k3,3r)

rank=0
while IFS=$'\t' read -r _ _ sha; do
  if [[ -z $sha ]]; then
    continue
  fi
  rank=$((rank + 1))
  if (( rank <= keep_count )) || [[ $sha == "$latest_sha" ]]; then
    continue
  fi
  if [[ -n ${has_tar[$sha]:-} ]]; then
    printf 'versions/portfolio-%s.tar.gz\n' "$sha"
  fi
  if [[ -n ${has_sig[$sha]:-} ]]; then
    printf 'versions/portfolio-%s.sigstore.json\n' "$sha"
  fi
done <<< "$sorted_records"
