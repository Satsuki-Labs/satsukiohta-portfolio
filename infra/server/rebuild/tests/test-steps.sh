#!/usr/bin/env bash
# infra/server/ にあるすべての apply-*.sh と setup-*.sh が rebuild.sh から呼ばれていることを確かめ、
# 続けて infra/server/rebuild/ のスクリプトを bash -n で検査する。
#
#   bash infra/server/rebuild/tests/test-steps.sh
set -euo pipefail

TEST_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REBUILD_DIR="$(cd -- "${TEST_DIR}/.." && pwd)"
SERVER_DIR="$(cd -- "${REBUILD_DIR}/.." && pwd)"
REBUILD_SH="${REBUILD_DIR}/rebuild.sh"

if [[ ! -f "${REBUILD_SH}" || ! -r "${REBUILD_SH}" ]]; then
  echo "[NG] rebuild.sh が見つからないか読めません: ${REBUILD_SH}" >&2
  exit 1
fi

failed=0
checked_scripts=0
missing=()

# 1. infra/server/ 配下のすべての apply-*.sh と setup-*.sh が rebuild.sh から呼ばれているか確認する。
while IFS= read -r script_path; do
  [[ -n "${script_path}" ]] || continue
  rel="${script_path#"${SERVER_DIR}/"}"
  checked_scripts=$((checked_scripts + 1))

  escaped_rel="${rel//./\\.}"
  # コメント行を除き、${SERVER_DIR}/<相対パス> としてスクリプトが参照されているか調べる。
  if ! grep -Eq "^[[:space:]]*[^#]*\\\$\{SERVER_DIR\}/${escaped_rel}([\"[:space:]]|$)" "${REBUILD_SH}"; then
    missing+=("${rel}")
  fi
done < <(find "${SERVER_DIR}" -type f \( -name 'apply-*.sh' -o -name 'setup-*.sh' \) | LC_ALL=C sort)

if (( checked_scripts == 0 )); then
  echo "[NG] infra/server/ に apply-*.sh / setup-*.sh が 1 件も見つかりません。" >&2
  failed=1
elif (( ${#missing[@]} > 0 )); then
  echo "[NG] rebuild.sh から呼ばれていない適用スクリプトがあります:" >&2
  printf '  - %s\n' "${missing[@]}" >&2
  failed=1
else
  printf '[OK] apply-*.sh / setup-*.sh の呼び出し確認（%d 件すべて呼ばれている）\n' "${checked_scripts}"
fi

# 2. infra/server/rebuild/ 配下のシェルスクリプトを bash -n で検査する。
syntax_checked=0
syntax_failed=0
while IFS= read -r sh_file; do
  [[ -n "${sh_file}" ]] || continue
  syntax_checked=$((syntax_checked + 1))
  if ! bash -n "${sh_file}"; then
    printf '[NG] bash -n に通りません: %s\n' "${sh_file#"${SERVER_DIR}/"}" >&2
    syntax_failed=1
    failed=1
  fi
done < <(find "${REBUILD_DIR}" -type f -name '*.sh' | LC_ALL=C sort)

if (( syntax_checked == 0 )); then
  echo "[NG] infra/server/rebuild/ に .sh ファイルが見つかりません。" >&2
  failed=1
elif (( ! syntax_failed )); then
  printf '[OK] infra/server/rebuild/ の構文検査（bash -n、%d 件）\n' "${syntax_checked}"
fi

if (( failed )); then
  exit 1
fi
