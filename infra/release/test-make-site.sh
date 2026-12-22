#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

scripts=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export GIT_AUTHOR_NAME='Release Test' GIT_AUTHOR_EMAIL='release@example.invalid'
export GIT_COMMITTER_NAME="$GIT_AUTHOR_NAME" GIT_COMMITTER_EMAIL="$GIT_AUTHOR_EMAIL"

git init -q -b main "$tmp/repo"
cd "$tmp/repo"
mkdir -p db/migrations cmd/api
touch db/migrations/{0001_init.sql,0008_update.sql,9999_ignore.txt}
echo initial > cmd/api/main.go
git add .
git commit -qm initial

make_site() {
  sha=$(git rev-parse HEAD)
  archive="portfolio-$sha.tar.gz"
  git archive --format=tar.gz -o "$archive" HEAD
  bash "$scripts/make-site.sh" "$archive" "$tmp/$1"
}

# 先に分岐したブランチに多くの commit があっても、マージごとに番号が 1 増えます。
git switch -qc early
for i in 1 2 3; do
  git commit -q --allow-empty -m "early $i"
done
git switch -q main
git commit -q --allow-empty -m advance
git switch -qc late
git commit -q --allow-empty -m late
git switch -q main
make_site before
git merge -q --no-ff early -m first
make_site first
git merge -q --no-ff late -m second
make_site second
grep -F '"release":2,' "$tmp/before/latest.json" >/dev/null
grep -F '"release":3,' "$tmp/first/latest.json" >/dev/null
grep -F '"release":4,' "$tmp/second/latest.json" >/dev/null
echo 'PASS: マージごとにリリース番号が 1 増えます。'

site="$tmp/second"
hash=$(sha256sum "$archive")
size=$(stat -c %s "$archive")
printf '{"release":4,"commit":"%s","sha256":"%s","size":%s,"migration":8}\n' \
  "$sha" "${hash%% *}" "$size" | cmp - "$site/latest.json"
echo 'PASS: latest.json がアーカイブとマイグレーションに一致します。'

shopt -s dotglob nullglob
files=("$site"/*)
(( ${#files[@]} == 2 ))
cmp "$archive" "$site/$archive"
echo 'PASS: 公開するのは latest.json とアーカイブだけです。'

git clone -q --no-local --depth 1 . "$tmp/shallow"
(
  cd "$tmp/shallow"
  if bash "$scripts/make-site.sh" "$tmp/repo/$archive" "$tmp/out"; then
    echo "shallow clone で公開用ファイルを作成できました。" >&2
    exit 1
  fi
  files=("$tmp/out"/*)
  (( ${#files[@]} == 0 ))
)
echo 'PASS: shallow clone では失敗し、何も出力しません。'

echo good > cmd/api/main.go
git commit -qam good
echo broken > cmd/api/main.go
git commit -qam broken
git revert --no-edit HEAD >/dev/null
git update-ref refs/remotes/origin/main HEAD
for rev in main~2 main~1 main; do
  git switch -q --detach "$rev"
  status=0
  bash "$scripts/is-latest.sh" 'cmd/api/**' || status=$?
  if [[ $rev == main ]]; then
    (( status == 0 ))
  else
    (( status == 1 ))
  fi
done
echo 'PASS: 変更を revert した場合も、最後の commit だけを公開できます。'
