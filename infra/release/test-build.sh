#!/usr/bin/env bash
# build.sh の再現性・アーカイブ内容・実行ファイル形式を確かめるテスト。
set -euo pipefail
export LC_ALL=C

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
build_script="${script_dir}/build.sh"

repo_root=$(git rev-parse --show-toplevel)
cd -- "$repo_root"

status_output=$(git status --porcelain)
if [[ -n $status_output ]]; then
  echo "作業ツリーに未コミットの変更があるため、test-build.sh を実行できません。" >&2
  exit 1
fi

head_sha=$(git rev-parse HEAD)

scratch=''
cleanup() {
  if [[ -n $scratch ]]; then
    rm -rf -- "$scratch"
  fi
}
trap cleanup EXIT
scratch=$(mktemp -d)

out1="${scratch}/out1"
out2="${scratch}/out2"

archive1=$(bash "$build_script" "$out1")
sleep 1
archive2=$(bash "$build_script" "$out2")

expected_archive1="${out1}/portfolio-${head_sha}.tar.gz"
expected_archive2="${out2}/portfolio-${head_sha}.tar.gz"

if [[ $archive1 != "$expected_archive1" || ! -f $archive1 ]]; then
  echo "1 回目の build.sh の標準出力が期待値と一致しません: ${archive1}" >&2
  exit 1
fi

if [[ $archive2 != "$expected_archive2" || ! -f $archive2 ]]; then
  echo "2 回目の build.sh の標準出力が期待値と一致しません: ${archive2}" >&2
  exit 1
fi

cases=0
failures=0

record_pass() {
  printf 'PASS: %s\n' "$1"
}

record_fail() {
  printf 'FAIL: %s (%s)\n' "$1" "$2" >&2
  failures=$((failures + 1))
}

# 1. 同じ commit から 2 回作ったアーカイブは、同じバイト列になる
cases=$((cases + 1))
label1="同じ commit から 2 回作ったアーカイブは、同じバイト列になる"
if cmp -s -- "$archive1" "$archive2"; then
  record_pass "$label1"
else
  record_fail "$label1" "2 つのアーカイブのバイト列が一致しない"
fi

# 2. アーカイブの中身は VERSION、bin/portfolio-api、bin/portfolio-daily、bin/portfolio-metrics、site/ だけで、VERSION は今の commit の SHA
cases=$((cases + 1))
label2="アーカイブの中身は VERSION、bin/portfolio-api、bin/portfolio-daily、bin/portfolio-metrics、site/ だけで、VERSION は今の commit の SHA"
entries=$(tar -tzf "$archive1" | sed '/^site\/./d')
expected_entries=$(printf 'VERSION\nbin/\nbin/portfolio-api\nbin/portfolio-daily\nbin/portfolio-metrics\nsite/')

tar_verbose=$(tar -tvzf "$archive1")
detail_lines=()
while IFS= read -r line; do
  detail_lines+=("$line")
done <<< "$tar_verbose"

perm_ok=1
if (( ${#detail_lines[@]} < 6 )); then
  perm_ok=0
else
  read -r mode0 _ _ _ _ name0 <<< "${detail_lines[0]}"
  read -r mode1 _ _ _ _ name1 <<< "${detail_lines[1]}"
  read -r mode2 _ _ _ _ name2 <<< "${detail_lines[2]}"
  read -r mode3 _ _ _ _ name3 <<< "${detail_lines[3]}"
  read -r mode4 _ _ _ _ name4 <<< "${detail_lines[4]}"
  if [[ $mode0 != '-rw-r--r--' || $name0 != 'VERSION' ]]; then
    perm_ok=0
  fi
  if [[ $mode1 != 'drwxr-xr-x' || $name1 != 'bin/' ]]; then
    perm_ok=0
  fi
  if [[ $mode2 != '-rwxr-xr-x' || $name2 != 'bin/portfolio-api' ]]; then
    perm_ok=0
  fi
  if [[ $mode3 != '-rwxr-xr-x' || $name3 != 'bin/portfolio-daily' ]]; then
    perm_ok=0
  fi
  if [[ $mode4 != '-rwxr-xr-x' || $name4 != 'bin/portfolio-metrics' ]]; then
    perm_ok=0
  fi
  # site/ のファイル名はページの変更で変わるため、種類と権限だけを確かめる。
  for line in "${detail_lines[@]:5}"; do
    if [[ $line != '-rw-r--r-- '* && ! ( $line == 'drwxr-xr-x '* && $line == */ ) ]]; then
      perm_ok=0
    fi
  done
fi

extract_dir="${scratch}/extract"
mkdir -p -- "$extract_dir"
tar -xzf "$archive1" -C "$extract_dir"
printf '%s\n' "$head_sha" > "${scratch}/expected_version"

if [[ $entries != "$expected_entries" ]]; then
  record_fail "$label2" "アーカイブのエントリ一覧が期待値と一致しない"
  printf '%s\n' "$entries" >&2
elif (( perm_ok == 0 )); then
  record_fail "$label2" "アーカイブ内のパーミッションが期待値と一致しない"
  tar -tvzf "$archive1" >&2
elif ! cmp -s -- "${scratch}/expected_version" "${extract_dir}/VERSION"; then
  record_fail "$label2" "VERSION の内容が HEAD の commit SHA と一致しない"
else
  record_pass "$label2"
fi

# 3. bin/portfolio-api、bin/portfolio-daily、bin/portfolio-metrics は、それぞれ Linux amd64 の実行ファイル
for name in portfolio-api portfolio-daily portfolio-metrics; do
  cases=$((cases + 1))
  label3="bin/${name} は Linux amd64 の実行ファイル"
  bin="${extract_dir}/bin/${name}"

  elf_head_raw=$(od -An -tx1 -N 6 -- "$bin")
  read -ra elf_head_bytes <<< "$elf_head_raw"
  elf_machine_raw=$(od -An -tx1 -j 18 -N 2 -- "$bin")
  read -ra elf_machine_bytes <<< "$elf_machine_raw"

  if [[ ${elf_head_bytes[*]} == '7f 45 4c 46 02 01' && ${elf_machine_bytes[*]} == '3e 00' ]]; then
    record_pass "$label3"
  else
    record_fail "$label3" "ELF ヘッダーが期待値と一致しない (head=${elf_head_bytes[*]}, machine=${elf_machine_bytes[*]})"
  fi
done

# 4. ページに今の commit の SHA が入り、外部 CSS のファイルが含まれる
cases=$((cases + 1))
label4="ページに今の commit の SHA が入り、外部 CSS のファイルが含まれる"
index_html="${extract_dir}/site/index.html"
if [[ ! -f $index_html ]] || ! grep -Fq "<meta name=\"commit\" content=\"${head_sha}\">" "$index_html"; then
  record_fail "$label4" "site/index.html に HEAD の commit SHA がない"
elif ! compgen -G "${extract_dir}/site/_astro/*.css" > /dev/null; then
  record_fail "$label4" "site/_astro/ に CSS のファイルがない"
else
  record_pass "$label4"
fi

printf '\n%d cases, %d failures\n' "$cases" "$failures"
(( failures == 0 ))
