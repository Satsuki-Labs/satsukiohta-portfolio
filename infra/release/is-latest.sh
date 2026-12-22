#!/usr/bin/env bash
set -euo pipefail

if (( $# == 0 )); then
  echo "確認するパスを指定してください。" >&2
  exit 2
fi

# revert で内容が元に戻った場合も、後続の変更として扱います。
# on.push.paths と同じく、* が / に一致しないように :(glob) を付けます。
count=$(git rev-list --count --first-parent HEAD..origin/main -- "${@/#/:(glob)}") || exit 2
[[ $count == 0 ]]
