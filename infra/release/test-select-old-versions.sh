#!/usr/bin/env bash
# select-old-versions.sh のふるまいを確かめるテスト。
set -euo pipefail
export LC_ALL=C

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
target="${script_dir}/select-old-versions.sh"

scratch=''
cleanup() {
  if [[ -n $scratch ]]; then
    rm -rf -- "$scratch"
  fi
}
trap cleanup EXIT
scratch=$(mktemp -d)

cases=0
failures=0

# 40 文字の 16 進数（小文字）の SHA を作る。
make_sha() {
  local tag=$1
  printf '%s' "${tag}0000000000000000000000000000000000000000" | cut -c1-40
}

sha1=$(make_sha '11111111')
sha2=$(make_sha '22222222')
sha3=$(make_sha '33333333')
sha4=$(make_sha '44444444')
sha5=$(make_sha '55555555')
sha6=$(make_sha '66666666')
sha7=$(make_sha '77777777')

record_pass() {
  printf 'PASS: %s\n' "$1"
}

record_fail() {
  printf 'FAIL: %s (%s)\n' "$1" "$2" >&2
  failures=$((failures + 1))
}

assert_success() {
  local name=$1 keep=$2 latest=$3 input=$4 expected=$5
  local status=0
  cases=$((cases + 1))

  printf '%s' "$input" | bash "$target" "$keep" "$latest" > "${scratch}/stdout" 2> "${scratch}/stderr" || status=$?
  if (( status != 0 )); then
    record_fail "$name" "終了コードが 0 ではない: ${status}"
    cat -- "${scratch}/stderr" >&2
    return
  fi

  LC_ALL=C sort -- "${scratch}/stdout" > "${scratch}/actual"
  if [[ -z $expected ]]; then
    : > "${scratch}/expected"
  else
    printf '%s\n' "$expected" | LC_ALL=C sort > "${scratch}/expected"
  fi

  if ! cmp -s -- "${scratch}/expected" "${scratch}/actual"; then
    record_fail "$name" "標準出力が期待値と一致しない"
    printf '%s\n' '--- expected ---' >&2
    cat -- "${scratch}/expected" >&2
    printf '%s\n' '--- actual ---' >&2
    cat -- "${scratch}/actual" >&2
    return
  fi

  record_pass "$name"
}

assert_failure() {
  local name=$1 input=$2
  shift 2
  local status=0
  cases=$((cases + 1))

  printf '%s' "$input" | bash "$target" "$@" > "${scratch}/stdout" 2> "${scratch}/stderr" || status=$?
  if (( status == 0 )); then
    record_fail "$name" "失敗を期待したが終了コード 0 で成功した"
    return
  fi

  if [[ -s "${scratch}/stdout" ]]; then
    record_fail "$name" "失敗時に標準出力へ出力があった"
    cat -- "${scratch}/stdout" >&2
    return
  fi

  record_pass "$name"
}

# 1. 6 バージョンあるとき、いちばん古い 1 バージョンの 2 つのファイルだけを消す
# 新しさは .tar.gz の LastModified で決まることを確かめるため、SHA の順、行の順、時刻の順をそろえない。
# いちばん古い sha4 は、.sigstore.json だけを後から再アップロードした（どの .tar.gz より新しい）状態にする。
# .tar.gz の新しい順：sha3、sha5、sha2、sha6、sha1、sha4
input_6=$(
  printf '2026-12-02T00:00:00.000Z\tversions/portfolio-%s.tar.gz\n' "$sha1"
  printf '2026-12-02T00:00:01.000Z\tversions/portfolio-%s.sigstore.json\n' "$sha1"
  printf '2026-12-04T00:00:00.000Z\tversions/portfolio-%s.tar.gz\n' "$sha2"
  printf '2026-12-04T00:00:01.000Z\tversions/portfolio-%s.sigstore.json\n' "$sha2"
  printf '2026-12-06T00:00:00.000Z\tversions/portfolio-%s.tar.gz\n' "$sha3"
  printf '2026-12-06T00:00:01.000Z\tversions/portfolio-%s.sigstore.json\n' "$sha3"
  printf '2026-12-01T00:00:00.000Z\tversions/portfolio-%s.tar.gz\n' "$sha4"
  printf '2026-12-31T00:00:00.000Z\tversions/portfolio-%s.sigstore.json\n' "$sha4"
  printf '2026-12-05T00:00:00.000Z\tversions/portfolio-%s.tar.gz\n' "$sha5"
  printf '2026-12-05T00:00:01.000Z\tversions/portfolio-%s.sigstore.json\n' "$sha5"
  printf '2026-12-03T00:00:00.000Z\tversions/portfolio-%s.tar.gz\n' "$sha6"
  printf '2026-12-03T00:00:01.000Z\tversions/portfolio-%s.sigstore.json\n' "$sha6"
)
expected_1=$(
  printf 'versions/portfolio-%s.tar.gz\n' "$sha4"
  printf 'versions/portfolio-%s.sigstore.json\n' "$sha4"
)
assert_success \
  "6 バージョンあるとき、いちばん古い 1 バージョンの 2 つのファイルだけを消す" \
  5 "$sha3" "$input_6" "$expected_1"

# 2. latest が指すバージョンは、古くても消さない
assert_success \
  "latest が指すバージョンは、古くても消さない（6 バージョン中いちばん古い場合）" \
  5 "$sha4" "$input_6" ""

# .tar.gz の新しい順：sha7、sha3、sha5、sha2、sha6、sha1、sha4
input_7=$(
  printf '%s\n' "$input_6"
  printf '2026-12-07T00:00:00.000Z\tversions/portfolio-%s.tar.gz\n' "$sha7"
  printf '2026-12-07T00:00:01.000Z\tversions/portfolio-%s.sigstore.json\n' "$sha7"
)
expected_2=$(
  printf 'versions/portfolio-%s.tar.gz\n' "$sha1"
  printf 'versions/portfolio-%s.sigstore.json\n' "$sha1"
)
assert_success \
  "latest が指すバージョンは、古くても消さない（7 バージョン中いちばん古い場合）" \
  5 "$sha4" "$input_7" "$expected_2"

# 3. 5 バージョン以下なら、何も消さない
input_5=$(
  printf '2026-12-01T00:00:00.000Z\tversions/portfolio-%s.tar.gz\n' "$sha1"
  printf '2026-12-01T00:00:01.000Z\tversions/portfolio-%s.sigstore.json\n' "$sha1"
  printf '2026-12-02T00:00:00.000Z\tversions/portfolio-%s.tar.gz\n' "$sha2"
  printf '2026-12-02T00:00:01.000Z\tversions/portfolio-%s.sigstore.json\n' "$sha2"
  printf '2026-12-03T00:00:00.000Z\tversions/portfolio-%s.tar.gz\n' "$sha3"
  printf '2026-12-03T00:00:01.000Z\tversions/portfolio-%s.sigstore.json\n' "$sha3"
  printf '2026-12-04T00:00:00.000Z\tversions/portfolio-%s.tar.gz\n' "$sha4"
  printf '2026-12-04T00:00:01.000Z\tversions/portfolio-%s.sigstore.json\n' "$sha4"
  printf '2026-12-05T00:00:00.000Z\tversions/portfolio-%s.tar.gz\n' "$sha5"
  printf '2026-12-05T00:00:01.000Z\tversions/portfolio-%s.sigstore.json\n' "$sha5"
)
assert_success \
  "5 バージョン以下なら、何も消さない" \
  5 "$sha5" "$input_5" ""

# 4. 命名規則に合わない名前と latest は消さない
sha_upper='ABCDEF0123456789abcdef0123456789abcdef01'
sha_39='0123456789abcdef0123456789abcdef0123456'
sha_41='0123456789abcdef0123456789abcdef012345678'
input_invalid_names=$(
  printf '%s\n' "$input_6"
  printf '2026-11-01T00:00:00.000Z\tlatest\n'
  printf '2026-11-01T00:00:00.000Z\tversions/latest\n'
  printf '2026-11-01T00:00:00.000Z\tversions/portfolio-%s.tar.gz\n' "$sha_upper"
  printf '2026-11-01T00:00:00.000Z\tversions/portfolio-%s.sigstore.json\n' "$sha_upper"
  printf '2026-11-01T00:00:00.000Z\tversions/portfolio-%s.tar.gz\n' "$sha_39"
  printf '2026-11-01T00:00:00.000Z\tversions/portfolio-%s.tar.gz\n' "$sha_41"
  printf '2026-11-01T00:00:00.000Z\tversions/portfolio-%s.txt\n' "$sha1"
  printf '2026-11-01T00:00:00.000Z\tother/portfolio-%s.tar.gz\n' "$sha1"
)
assert_success \
  "命名規則に合わない名前と latest は消さない" \
  5 "$sha3" "$input_invalid_names" "$expected_1"

# 5. オブジェクトがないとき（空、または None）は、何も消さずに成功する
assert_success \
  "オブジェクトがないとき（空）は、何も消さずに成功する" \
  5 "$sha1" "" ""
assert_success \
  "オブジェクトがないとき（None）は、何も消さずに成功する" \
  5 "$sha1" $'None\n' ""

# 6. 保持するバージョン数や latest の SHA が不正なときは、何も出力せずに失敗する
assert_failure "保持するバージョン数が 0 のときは何も出さずに失敗する" "$input_6" 0 "$sha6"
assert_failure "保持するバージョン数が負数のときは何も出さずに失敗する" "$input_6" -1 "$sha6"
assert_failure "保持するバージョン数が整数でないときは何も出さずに失敗する" "$input_6" abc "$sha6"
assert_failure "latest の SHA に大文字が含まれるときは何も出さずに失敗する" "$input_6" 5 "$sha_upper"
assert_failure "latest の SHA が 39 文字のときは何も出さずに失敗する" "$input_6" 5 "$sha_39"
assert_failure "latest の SHA が 41 文字のときは何も出さずに失敗する" "$input_6" 5 "$sha_41"
assert_failure "引数が足りないときは何も出さずに失敗する" "$input_6" 5

# 7. バージョン数が保持する数を超えるとき、.tar.gz がない .sigstore.json は、いちばん古い扱いで消す。ただし latest の SHA なら残す
input_orphan_sig=$(
  printf '%s\n' "$input_5"
  # タイムスタンプが新しくても .tar.gz がないのでいちばん古い扱いになる。
  printf '2026-12-31T23:59:59.000Z\tversions/portfolio-%s.sigstore.json\n' "$sha6"
)
assert_success \
  "バージョン数が保持する数を超えるとき、.tar.gz がない .sigstore.json は、いちばん古い扱いで消す" \
  5 "$sha5" "$input_orphan_sig" "$(printf 'versions/portfolio-%s.sigstore.json\n' "$sha6")"

assert_success \
  "バージョン数が保持する数を超えるとき、.tar.gz がない .sigstore.json でも latest の SHA なら残す" \
  5 "$sha6" "$input_orphan_sig" ""

# 8. 片方のファイルしかないバージョンを消すときは、存在するファイル名だけを出力する
input_partial=$(
  printf '2026-12-01T00:00:00.000Z\tversions/portfolio-%s.tar.gz\n' "$sha1"
  printf '2026-12-02T00:00:00.000Z\tversions/portfolio-%s.sigstore.json\n' "$sha2"
  printf '2026-12-03T00:00:00.000Z\tversions/portfolio-%s.tar.gz\n' "$sha3"
  printf '2026-12-03T00:00:01.000Z\tversions/portfolio-%s.sigstore.json\n' "$sha3"
  printf '2026-12-04T00:00:00.000Z\tversions/portfolio-%s.tar.gz\n' "$sha4"
  printf '2026-12-04T00:00:01.000Z\tversions/portfolio-%s.sigstore.json\n' "$sha4"
  printf '2026-12-05T00:00:00.000Z\tversions/portfolio-%s.tar.gz\n' "$sha5"
  printf '2026-12-05T00:00:01.000Z\tversions/portfolio-%s.sigstore.json\n' "$sha5"
  printf '2026-12-06T00:00:00.000Z\tversions/portfolio-%s.tar.gz\n' "$sha6"
  printf '2026-12-06T00:00:01.000Z\tversions/portfolio-%s.sigstore.json\n' "$sha6"
  printf '2026-12-07T00:00:00.000Z\tversions/portfolio-%s.tar.gz\n' "$sha7"
  printf '2026-12-07T00:00:01.000Z\tversions/portfolio-%s.sigstore.json\n' "$sha7"
)
expected_8=$(
  printf 'versions/portfolio-%s.tar.gz\n' "$sha1"
  printf 'versions/portfolio-%s.sigstore.json\n' "$sha2"
)
assert_success \
  "片方のファイルしかないバージョンを消すときは、存在するファイル名だけを出力する" \
  5 "$sha7" "$input_partial" "$expected_8"

printf '\n%d cases, %d failures\n' "$cases" "$failures"
(( failures == 0 ))
