#!/usr/bin/env bash
# migration-summary.sh の出力内容・HTML エスケープ・不正入力時の挙動を確かめるテスト。
set -euo pipefail
export LC_ALL=C

scripts=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
summary_script="${scripts}/migration-summary.sh"

tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export GIT_AUTHOR_NAME='Release Test' GIT_AUTHOR_EMAIL='release@example.invalid'
export GIT_COMMITTER_NAME="$GIT_AUTHOR_NAME" GIT_COMMITTER_EMAIL="$GIT_AUTHOR_EMAIL"

cases=0
failures=0

record_pass() {
  printf 'PASS: %s\n' "$1"
}

record_fail() {
  printf 'FAIL: %s (%s)\n' "$1" "$2" >&2
  failures=$((failures + 1))
}

init_repo() {
  local dir="$1"
  rm -rf -- "$dir"
  git init -q -b main "$dir"
  (
    cd -- "$dir"
    mkdir -p db/migrations infra/server/postgres
    printf 'CREATE TABLE t1 (id int);\n' > db/migrations/0001_init.sql
    printf 'CREATE TABLE t2 (id int);\n' > db/migrations/0002_second.sql
    printf -- '-- roles\n' > db/roles.sql
    printf 'portfolio portfolio_api portfolio_api\n' > infra/server/postgres/pg_ident.conf
    git add .
    git commit -qm initial
  )
}

# 1. 公開中の番号より大きいファイルがあるとき、件数・注意書き・ファイル名・エスケープ済みの SQL 全文が出る
cases=$((cases + 1))
label="公開中の番号より大きいファイルがあるとき、見出し・注意・HTML エスケープ済みの SQL 全文が出る"
repo="${tmp}/case1"
init_repo "$repo"
base_sha=$(git -C "$repo" rev-parse HEAD)
cat > "${repo}/db/migrations/0003_add_view.sql" <<'SQL'
CREATE TABLE html_test (note text);
INSERT INTO html_test VALUES ('<script>alert("x")</script> & </pre></code>');
SELECT 1 WHERE 1 < 2 AND 3 > 1;
SQL
printf 'CREATE TABLE t4 (id int);\n' > "${repo}/db/migrations/0004_fourth.sql"
git -C "$repo" add .
git -C "$repo" commit -qm "add 0003 and 0004"

out=$(cd -- "$repo" && bash "$summary_script" "$base_sha" 2)
if [[ $out == *'適用されるマイグレーション（2 件）'* ]] &&
   [[ $out == *'承認すると、本番環境の DB に自動で適用されます'* ]] &&
   [[ $out == *'0003_add_view.sql'* ]] &&
   [[ $out == *'0004_fourth.sql'* ]] &&
   [[ $out == *'<pre><code>'* ]] &&
   [[ $out == *'&lt;script&gt;alert("x")&lt;/script&gt; &amp; &lt;/pre&gt;&lt;/code&gt;'* ]] &&
   [[ $out == *'1 &lt; 2 AND 3 &gt; 1'* ]] &&
   [[ $out != *'<script>'* ]] &&
   [[ $out != *'新しいマイグレーションはありません'* ]] &&
   [[ $out != *'公開中のリリースに入っているファイルが変わっています'* ]] &&
   [[ $out != *'ロールと認証の設定は自動で反映されません'* ]]; then
  record_pass "$label"
else
  record_fail "$label" "出力が期待と一致しない"
  printf '%s\n' "$out" >&2
fi

# 2. 新しいマイグレーションがないとき、「新しいマイグレーションはありません」が出る
cases=$((cases + 1))
label="新しいマイグレーションがないとき、その旨が出る"
repo="${tmp}/case2"
init_repo "$repo"
base_sha=$(git -C "$repo" rev-parse HEAD)
git -C "$repo" commit -q --allow-empty -m "no migration change"

out=$(cd -- "$repo" && bash "$summary_script" "$base_sha" 2)
if [[ $out == *'新しいマイグレーションはありません'* ]] &&
   [[ $out != *'適用されるマイグレーション'* ]] &&
   [[ $out != *'公開中のリリースに入っているファイルが変わっています'* ]] &&
   [[ $out != *'ロールと認証の設定は自動で反映されません'* ]]; then
  record_pass "$label"
else
  record_fail "$label" "出力が期待と一致しない"
  printf '%s\n' "$out" >&2
fi

# 3. 公開中の番号以下のファイルが変わっている（変更・削除・追加・名前の変更）とき、警告とファイル名と SQL 全文が出る
cases=$((cases + 1))
label="公開中の番号以下のファイルが変わっている（変更・削除・追加・名前変更）とき、警告と内容が出る"
repo="${tmp}/case3"
init_repo "$repo"
printf 'CREATE TABLE t3 (id int);\n' > "${repo}/db/migrations/0003_third.sql"
printf 'CREATE TABLE t4 (id int);\n' > "${repo}/db/migrations/0004_fourth.sql"
git -C "$repo" add .
git -C "$repo" commit -qm "add 0003 and 0004"
base_sha=$(git -C "$repo" rev-parse HEAD)

# 0001 を変更、0002 を削除、0003 を名前変更、0005（公開中以下とする）を追加
printf 'CREATE TABLE t1 (id bigint); -- modified <tag>\n' > "${repo}/db/migrations/0001_init.sql"
git -C "$repo" rm -q db/migrations/0002_second.sql
git -C "$repo" mv db/migrations/0003_third.sql db/migrations/0003_third_renamed.sql
printf 'CREATE TABLE t5 (id int);\n' > "${repo}/db/migrations/0005_added.sql"
git -C "$repo" add .
git -C "$repo" commit -qm "modify existing migrations"

out=$(cd -- "$repo" && bash "$summary_script" "$base_sha" 5)
if [[ $out == *'公開中のリリースに入っているファイルが変わっています。本番環境に適用済みなら、変更は反映されません。前回の適用に失敗していれば、変更した内容が適用されます'* ]] &&
   [[ $out == *'0001_init.sql'* ]] &&
   [[ $out == *'modified &lt;tag&gt;'* ]] &&
   [[ $out != *'modified <tag>'* ]] &&
   [[ $out == *'0002_second.sql'* ]] &&
   [[ $out == *'0003_third.sql'* ]] &&
   [[ $out == *'0003_third_renamed.sql'* ]] &&
   [[ $out == *'CREATE TABLE t3 (id int);'* ]] &&
   [[ $out == *'0005_added.sql'* ]] &&
   [[ $out == *'CREATE TABLE t5 (id int);'* ]]; then
  record_pass "$label"
else
  record_fail "$label" "出力が期待と一致しない"
  printf '%s\n' "$out" >&2
fi

# 4. db/roles.sql または infra/server/postgres/ が変わっているとき、警告が出る
for target in "db/roles.sql" "infra/server/postgres/pg_ident.conf"; do
  cases=$((cases + 1))
  label="${target} が変わっているとき、ロールと認証の設定の警告が出る"
  repo="${tmp}/case4-${target//\//_}"
  init_repo "$repo"
  base_sha=$(git -C "$repo" rev-parse HEAD)
  printf '# changed\n' >> "${repo}/${target}"
  git -C "$repo" add .
  git -C "$repo" commit -qm "change ${target}"

  out=$(cd -- "$repo" && bash "$summary_script" "$base_sha" 2)
  if [[ $out == *'ロールと認証の設定は自動で反映されません。承認の前に VM で適用してください'* ]]; then
    record_pass "$label"
  else
    record_fail "$label" "警告が出ていない"
    printf '%s\n' "$out" >&2
  fi
done

# 5. 公開中の commit がわからない（空・形式不正・履歴にない・migration が不正）とき、確認できない旨が出て終了コード 0
repo="${tmp}/case5"
init_repo "$repo"
base_sha=$(git -C "$repo" rev-parse HEAD)
missing_sha="0000000000000000000000000000000000000000"

for tc in "empty:|" "bad_sha:notasha|2" "missing_sha:${missing_sha}|2" "bad_mig:${base_sha}|abc" "empty_mig:${base_sha}|"; do
  name="${tc%%:*}"
  rest="${tc#*:}"
  arg1="${rest%%|*}"
  arg2="${rest#*|}"
  cases=$((cases + 1))
  label="公開中の commit や migration が確認できないとき (${name})、案内を出して終了コード 0"
  rc=0
  out=$(cd -- "$repo" && bash "$summary_script" "$arg1" "$arg2") || rc=$?
  if (( rc == 0 )) && [[ $out == '確認できませんでした。差分の `db/migrations/` を確認してください' ]]; then
    record_pass "$label"
  else
    record_fail "$label" "rc=${rc}, out=${out}"
  fi
done

printf '\n%d cases, %d failures\n' "$cases" "$failures"
(( failures == 0 ))
