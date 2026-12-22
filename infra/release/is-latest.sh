#!/usr/bin/env bash
set -euo pipefail

if (( $# == 0 )); then
  echo "確認するパスを指定してください。" >&2
  exit 2
fi

# revert で内容が元に戻った場合も、後続の変更として扱います。
count=$(git rev-list --count --first-parent HEAD..origin/main -- "$@") || exit 2
[[ $count == 0 ]]
