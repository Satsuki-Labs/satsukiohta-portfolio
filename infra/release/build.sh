#!/usr/bin/env bash
# 現在の commit の実行ファイル、マイグレーションの SQL、サイトの静的ファイルを、再現可能な tar.gz にまとめる。
# 標準出力にはアーカイブのパスだけを出す。
# 使い方: bash infra/release/build.sh dist
set -euo pipefail
export LC_ALL=C

# アーカイブに含めるプログラム（cmd/<名前> -> bin/portfolio-<名前>）。
# デプロイジョブなど pull 型で配布しないものはここに追加しない。
PROGRAMS=(api daily metrics)

if (( $# != 1 )) || [[ -z $1 ]]; then
  echo "出力先ディレクトリを 1 つ指定してください。" >&2
  exit 1
fi

out_dir=$1
if [[ $out_dir != /* ]]; then
  out_dir="${PWD}/${out_dir}"
fi

repo_root=$(git rev-parse --show-toplevel)
cd -- "$repo_root"

status_output=$(git status --porcelain)
if [[ -n $status_output ]]; then
  echo "作業ツリーに未コミットの変更があるため、ビルドを中止しました。" >&2
  exit 1
fi

sha=$(git rev-parse HEAD)
if [[ ! $sha =~ ^[0-9a-f]{40}$ ]]; then
  echo "HEAD の commit SHA を取得できませんでした。" >&2
  exit 1
fi

source_date_epoch=$(git log -1 --format=%ct)
if [[ ! $source_date_epoch =~ ^[0-9]+$ ]]; then
  echo "commit のタイムスタンプを取得できませんでした。" >&2
  exit 1
fi

mkdir -p -- "$out_dir"
out_dir=$(cd -- "$out_dir" && pwd)

tmp_dir=''
cleanup() {
  if [[ -n $tmp_dir ]]; then
    rm -rf -- "$tmp_dir"
  fi
}
trap cleanup EXIT

tmp_dir=$(mktemp -d)
mkdir -p -- "${tmp_dir}/bin"

for prog in "${PROGRAMS[@]}"; do
  echo "ビルド中: cmd/${prog}" >&2
  CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build \
    -trimpath \
    -ldflags='-s -w' \
    -o "${tmp_dir}/bin/portfolio-${prog}" \
    "./cmd/${prog}" >&2
  chmod 0755 -- "${tmp_dir}/bin/portfolio-${prog}"
done

echo "ビルド中: web" >&2
(
  cd -- "${repo_root}/web"
  export ASTRO_TELEMETRY_DISABLED=1 PORTFOLIO_COMMIT="$sha"
  npm ci --ignore-scripts
  npm run build
) >&2
cp -R -- "${repo_root}/web/dist" "${tmp_dir}/site"
find "${tmp_dir}/site" -type d -exec chmod 0755 {} +
find "${tmp_dir}/site" -type f -exec chmod 0644 {} +

mkdir -p -- "${tmp_dir}/db/migrations"
shopt -s nullglob
migration_files=("${repo_root}/db/migrations/"*.sql)
shopt -u nullglob
if (( ${#migration_files[@]} == 0 )); then
  echo "db/migrations/*.sql が見つかりませんでした。" >&2
  exit 1
fi
for sql_file in "${migration_files[@]}"; do
  if [[ -L "$sql_file" || ! -f "$sql_file" ]]; then
    echo "db/migrations/ に通常ファイル以外の .sql があります: ${sql_file}" >&2
    exit 1
  fi
done
cp -- "${migration_files[@]}" "${tmp_dir}/db/migrations/"
chmod 0755 -- "${tmp_dir}/db" "${tmp_dir}/db/migrations"
chmod 0644 -- "${tmp_dir}/db/migrations/"*.sql

printf '%s\n' "$sha" > "${tmp_dir}/VERSION"
chmod 0755 -- "${tmp_dir}/bin"
chmod 0644 -- "${tmp_dir}/VERSION"

archive_path="${out_dir}/portfolio-${sha}.tar.gz"
SOURCE_DATE_EPOCH="$source_date_epoch"
export SOURCE_DATE_EPOCH

tar \
  --sort=name \
  --mtime="@${SOURCE_DATE_EPOCH}" \
  --owner=0 \
  --group=0 \
  --numeric-owner \
  --format=gnu \
  -C "$tmp_dir" \
  -cf - VERSION bin db site | gzip -n -9 > "$archive_path"

printf '%s\n' "$archive_path"
