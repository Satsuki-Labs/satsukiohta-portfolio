#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

if (( $# != 2 )) || [[ -z $2 ]]; then
  echo "使い方: bash infra/release/make-site.sh <アーカイブ> <出力先>" >&2
  exit 1
fi
archive=$1
out=$2
root=$(git rev-parse --show-toplevel)
shallow=$(git rev-parse --is-shallow-repository)
if [[ $shallow != false ]]; then
  echo "リリース番号の計算には完全な履歴が必要です。" >&2
  exit 1
fi

sha=$(git rev-parse HEAD)
if [[ ${archive##*/} != "portfolio-$sha.tar.gz" || ! -f $archive ]]; then
  echo "HEAD に対応するアーカイブを指定してください。" >&2
  exit 1
fi
release=$(git rev-list --count --first-parent HEAD)

migration=-1
for file in "$root"/db/migrations/[0-9][0-9][0-9][0-9]_*.sql; do
  [[ -f $file ]] || continue
  name=${file##*/}
  number=$((10#${name:0:4}))
  if (( number > migration )); then
    migration=$number
  fi
done
if (( migration < 0 )); then
  echo "マイグレーションが見つかりません。" >&2
  exit 1
fi

mkdir -p -- "$out"
entries=$(find -H "$out" -mindepth 1 -maxdepth 1 -printf x -quit)
if [[ -n $entries ]]; then
  echo "出力先が空ではありません。" >&2
  exit 1
fi

target="$out/portfolio-$sha.tar.gz"
cp -- "$archive" "$target"
digest=$(sha256sum < "$target")
size=$(wc -c < "$target")
printf '{"release":%d,"commit":"%s","sha256":"%s","size":%d,"migration":%d}\n' \
  "$release" "$sha" "${digest%% *}" "$size" "$migration" > "$out/latest.json"
