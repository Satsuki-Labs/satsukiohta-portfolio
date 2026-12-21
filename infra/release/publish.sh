#!/usr/bin/env bash
# アーカイブと Sigstore bundle を R2 にアップロードし、再ダウンロードして署名を検証してから latest を更新する。
set -euo pipefail
export LC_ALL=C

if (( $# != 2 )); then
  echo "アーカイブと bundle のパスを 2 つ指定してください。" >&2
  exit 1
fi

archive_file=$1
bundle_file=$2

missing_vars=()
for var_name in \
  R2_ACCOUNT_ID \
  AWS_ACCESS_KEY_ID \
  AWS_SECRET_ACCESS_KEY \
  R2_BUCKET \
  GITHUB_REPOSITORY \
  GITHUB_SHA \
  GH_TOKEN; do
  if [[ -z ${!var_name:-} ]]; then
    missing_vars+=("$var_name")
  fi
done

if (( ${#missing_vars[@]} > 0 )); then
  echo "必須の環境変数が設定されていません: ${missing_vars[*]}" >&2
  exit 1
fi

if [[ ! $GITHUB_SHA =~ ^[0-9a-f]{40}$ ]]; then
  echo "GITHUB_SHA は 40 文字の 16 進数（小文字）である必要があります。" >&2
  exit 1
fi

if [[ ! -f $archive_file ]]; then
  echo "アーカイブファイルが存在しません: ${archive_file}" >&2
  exit 1
fi

if [[ ! -f $bundle_file ]]; then
  echo "bundle ファイルが存在しません: ${bundle_file}" >&2
  exit 1
fi

expected_archive_name="portfolio-${GITHUB_SHA}.tar.gz"
archive_basename=$(basename -- "$archive_file")
if [[ $archive_basename != "$expected_archive_name" ]]; then
  echo "アーカイブのファイル名が期待値と一致しません: ${archive_basename}" >&2
  exit 1
fi

export AWS_DEFAULT_REGION=auto
# R2 のドキュメントに、AWS CLI 2.23.0 以降が既定で付与するチェックサム（x-amz-checksum-*）への対応が明記されていない。
# 整合性は再ダウンロード後の cmp と署名検証で確認するため、チェックサムは API が要求する場合のみ付与する。
export AWS_REQUEST_CHECKSUM_CALCULATION=when_required
export AWS_RESPONSE_CHECKSUM_VALIDATION=when_required
endpoint_url="https://${R2_ACCOUNT_ID}.r2.cloudflarestorage.com"
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
select_script="${script_dir}/select-old-versions.sh"

aws_r2() {
  aws s3api "$@" --endpoint-url "$endpoint_url"
}

check_main_head_or_skip() {
  local warning_message=$1
  local main_sha
  main_sha=$(gh api "repos/${GITHUB_REPOSITORY}/commits/main" --jq .sha)
  if [[ ! $main_sha =~ ^[0-9a-f]{40}$ ]]; then
    echo "main ブランチの先頭 SHA を取得できませんでした。" >&2
    exit 1
  fi
  if [[ $main_sha != "$GITHUB_SHA" ]]; then
    printf '::warning::%s\n' "$warning_message"
    exit 0
  fi
}

tmp_dir=''
cleanup() {
  if [[ -n $tmp_dir ]]; then
    rm -rf -- "$tmp_dir"
  fi
}
trap cleanup EXIT

tmp_dir=$(mktemp -d)

# 1. main の先頭を確かめる。
check_main_head_or_skip "main が先に進んでいるため、このバージョンのアップロードをスキップします"

# 2. アーカイブと bundle をアップロードする。
archive_key="versions/portfolio-${GITHUB_SHA}.tar.gz"
bundle_key="versions/portfolio-${GITHUB_SHA}.sigstore.json"

aws_r2 put-object \
  --bucket "$R2_BUCKET" \
  --key "$archive_key" \
  --body "$archive_file" \
  --content-type application/gzip >/dev/null

aws_r2 put-object \
  --bucket "$R2_BUCKET" \
  --key "$bundle_key" \
  --body "$bundle_file" \
  --content-type application/json >/dev/null

# 3. アップロードした 2 ファイルを新しい一時ディレクトリに再ダウンロードし、一致と SHA-256 を確認する。
verify_dir="${tmp_dir}/verify"
mkdir -p -- "$verify_dir"
downloaded_archive="${verify_dir}/portfolio-${GITHUB_SHA}.tar.gz"
downloaded_bundle="${verify_dir}/portfolio-${GITHUB_SHA}.sigstore.json"

aws_r2 get-object \
  --bucket "$R2_BUCKET" \
  --key "$archive_key" \
  "$downloaded_archive" >/dev/null

aws_r2 get-object \
  --bucket "$R2_BUCKET" \
  --key "$bundle_key" \
  "$downloaded_bundle" >/dev/null

if ! cmp -s -- "$archive_file" "$downloaded_archive"; then
  echo "再ダウンロードしたアーカイブがアップロード元のファイルと一致しません。" >&2
  exit 1
fi

local_sha256=$(sha256sum -- "$archive_file")
local_sha256=${local_sha256%% *}
downloaded_sha256=$(sha256sum -- "$downloaded_archive")
downloaded_sha256=${downloaded_sha256%% *}
if [[ $local_sha256 != "$downloaded_sha256" ]]; then
  echo "再ダウンロードしたアーカイブの SHA-256 が一致しません。" >&2
  exit 1
fi

# 4. 再ダウンロードしたアーカイブと bundle の署名を検証する。
gh attestation verify "$downloaded_archive" \
  --bundle "$downloaded_bundle" \
  --repo "$GITHUB_REPOSITORY" \
  --signer-workflow "${GITHUB_REPOSITORY}/.github/workflows/release.yml" \
  --source-ref refs/heads/main \
  --source-digest "$GITHUB_SHA" \
  --deny-self-hosted-runners

# 5. アップロードと検証の間に main が進んでいないかをもう一度確かめる。
check_main_head_or_skip "main が先に進んでいるため、latest の更新をスキップします"

# 6. latest を更新し、再ダウンロードしてバイト単位で一致することを確認する。
latest_local="${tmp_dir}/latest.local"
latest_downloaded="${tmp_dir}/latest.downloaded"
printf '%s\n' "$GITHUB_SHA" > "$latest_local"

aws_r2 put-object \
  --bucket "$R2_BUCKET" \
  --key latest \
  --body "$latest_local" \
  --content-type text/plain >/dev/null

aws_r2 get-object \
  --bucket "$R2_BUCKET" \
  --key latest \
  "$latest_downloaded" >/dev/null

if ! cmp -s -- "$latest_local" "$latest_downloaded"; then
  echo "再ダウンロードした latest が書き込んだ内容と一致しません。" >&2
  exit 1
fi

# 7. 古いバージョンを削除する。
list_file="${tmp_dir}/versions-list.txt"
delete_file="${tmp_dir}/delete-list.txt"

aws_r2 list-objects-v2 \
  --bucket "$R2_BUCKET" \
  --prefix "versions/" \
  --query 'Contents[].[LastModified,Key]' \
  --output text > "$list_file"

bash "$select_script" 5 "$GITHUB_SHA" < "$list_file" > "$delete_file"

deleted_count=0
while IFS= read -r key || [[ -n $key ]]; do
  if [[ -z $key ]]; then
    continue
  fi
  aws_r2 delete-object \
    --bucket "$R2_BUCKET" \
    --key "$key" >/dev/null
  echo "削除しました: ${key}"
  deleted_count=$((deleted_count + 1))
done < "$delete_file"

archive_size=$(wc -c < "$archive_file")
archive_size=${archive_size//[[:space:]]/}

printf 'アップロードしたオブジェクト:\n'
printf '  %s\n' "$archive_key"
printf '  %s\n' "$bundle_key"
printf '  latest\n'
printf 'アーカイブの SHA-256: %s\n' "$local_sha256"
printf 'アーカイブのサイズ: %s bytes\n' "$archive_size"
printf '削除したオブジェクトの数: %d\n' "$deleted_count"
