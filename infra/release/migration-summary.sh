#!/usr/bin/env bash
# 公開中のリリースと HEAD を比べ、承認の前に確認するマイグレーションの要約を Markdown で出力する。
# 使い方: bash infra/release/migration-summary.sh <公開中の commit> <公開中の migration>
set -euo pipefail
export LC_ALL=C

fallback() {
  echo '確認できませんでした。差分の `db/migrations/` を確認してください'
  exit 0
}

if (( $# != 2 )); then
  fallback
fi

published_commit="$1"
published_migration_raw="$2"

if [[ ! $published_commit =~ ^[0-9a-f]{40}$ ]] || [[ ! $published_migration_raw =~ ^[0-9]+$ ]]; then
  fallback
fi

repo_root=$(git rev-parse --show-toplevel 2>/dev/null || true)
if [[ -z $repo_root ]]; then
  fallback
fi
cd -- "$repo_root"

if ! git cat-file -e "${published_commit}^{commit}" 2>/dev/null; then
  fallback
fi

published_migration=$((10#${published_migration_raw}))

escape_html() {
  sed 's/&/\&amp;/g; s/</\&lt;/g; s/>/\&gt;/g'
}

print_sql_block() {
  local path="$1"
  local base="${path##*/}"
  local escaped_base
  escaped_base=$(printf '%s' "$base" | escape_html)
  printf '### <code>%s</code>\n\n' "$escaped_base"
  printf '<pre><code>'
  git show "HEAD:${path}" | escape_html
  printf '</code></pre>\n\n'
}

# 1. 公開中の番号より大きいマイグレーションファイルを HEAD から集める。
new_files=()
while IFS= read -r path; do
  [[ -n $path ]] || continue
  base="${path##*/}"
  if [[ $base =~ ^([0-9]{4})_.*\.sql$ ]]; then
    num=$((10#${BASH_REMATCH[1]}))
    if (( num > published_migration )); then
      new_files+=("$path")
    fi
  fi
done < <(git -c core.quotepath=false ls-tree -r --name-only HEAD -- db/migrations/ | sort)

if (( ${#new_files[@]} > 0 )); then
  printf '## 適用されるマイグレーション（%d 件）\n\n' "${#new_files[@]}"
  printf '承認すると、本番環境の DB に自動で適用されます。\n\n'
  for path in "${new_files[@]}"; do
    print_sql_block "$path"
  done
else
  printf '新しいマイグレーションはありません\n\n'
fi

# 2. 公開中の番号以下のファイルが、公開中の commit と違うかを調べる。
changed_statuses=()
changed_paths=()
while IFS=$'\t' read -r status path; do
  [[ -n $status && -n $path ]] || continue
  base="${path##*/}"
  if [[ $base =~ ^([0-9]{4})_.*\.sql$ ]]; then
    num=$((10#${BASH_REMATCH[1]}))
    if (( num <= published_migration )); then
      changed_statuses+=("$status")
      changed_paths+=("$path")
    fi
  else
    changed_statuses+=("$status")
    changed_paths+=("$path")
  fi
done < <(git -c core.quotepath=false diff --no-renames --name-status "$published_commit" HEAD -- db/migrations/)

if (( ${#changed_paths[@]} > 0 )); then
  printf '> [!WARNING]\n'
  printf '> 公開中のリリースに入っているファイルが変わっています。本番環境に適用済みなら、変更は反映されません。前回の適用に失敗していれば、変更した内容が適用されます。\n\n'
  for idx in "${!changed_paths[@]}"; do
    status="${changed_statuses[$idx]}"
    path="${changed_paths[$idx]}"
    if [[ $status == D ]]; then
      escaped_base=$(printf '%s' "${path##*/}" | escape_html)
      printf '### <code>%s</code>（削除）\n\n' "$escaped_base"
    else
      print_sql_block "$path"
    fi
  done
fi

# 3. ロールや認証の設定が変わっているかを調べる。
roles_or_pg=$(git -c core.quotepath=false diff --no-renames --name-only "$published_commit" HEAD -- db/roles.sql infra/server/postgres/)
if [[ -n $roles_or_pg ]]; then
  printf '> [!WARNING]\n'
  printf '> ロールと認証の設定は自動で反映されません。承認の前に VM で適用してください。\n'
fi
