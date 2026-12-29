#!/usr/bin/env bash
# バックアップ、リストア、URL の期限の監視の決まり（11 項目）を、本物の PostgreSQL と age で検証するテスト。
# 注意: 手元の検証用 VM で実行する。本番 VM では動かさないこと。sudo で実行する。
# テスト用のクラスターを 2 つ作成し、終わったら削除する。既存のクラスター（16/main）は使わない。
# /etc/portfolio と /etc/systemd/system は、このテストだけに見えるマウントで置き換え、実物を変更しない。
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: Run this script with sudo." >&2
  exit 1
fi

TEST_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

if [[ $# -eq 0 ]]; then
  exec unshare --mount --propagation private -- bash "${TEST_DIR}/${BASH_SOURCE[0]##*/}" --in-namespace
elif [[ $# -ne 1 || "$1" != "--in-namespace" ]]; then
  printf 'Usage: %s\n' "$0" >&2
  exit 2
fi
cd /

for cmd in adduser age age-keygen curl openssl pg_createcluster pg_dropcluster pg_dump pg_restore psql python3 runuser unshare; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "Error: Required command not found: ${cmd}" >&2
    exit 1
  fi
done

BACKUP_DIR="$(cd -- "${TEST_DIR}/.." && pwd)"
SERVER_DIR="$(cd -- "${BACKUP_DIR}/.." && pwd)"
DB_DIR=""
for candidate in "${SERVER_DIR}/../db" "${SERVER_DIR}/../../db"; do
  if [[ -f "${candidate}/roles.sql" ]]; then
    DB_DIR="$(cd -- "${candidate}" && pwd)"
    break
  fi
done
if [[ -z "${DB_DIR}" ]]; then
  echo "Error: db/roles.sql が見つかりません。" >&2
  exit 1
fi

SRC_CLUSTER="bktest_src"
DST_CLUSTER="bktest_dst"
for cluster in "${SRC_CLUSTER}" "${DST_CLUSTER}"; do
  if [[ -e "/etc/postgresql/16/${cluster}" ]]; then
    echo "Error: 前回のテスト用クラスターが残っています。sudo pg_dropcluster --stop 16 ${cluster} で削除してください。" >&2
    exit 1
  fi
done

work=""
server_pid=""
created_clusters=()
cleanup() {
  local cluster
  if [[ -n "${server_pid}" ]]; then
    kill "${server_pid}" 2>/dev/null || true
  fi
  for cluster in "${created_clusters[@]}"; do
    pg_dropcluster --stop 16 "${cluster}" || echo "Error: クラスター 16/${cluster} を削除できませんでした。" >&2
  done
  if [[ -n "${work}" ]]; then
    rm -rf -- "${work}"
  fi
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

# ---- 準備 ----
echo "=== 準備 ==="
work="$(mktemp -d /tmp/portfolio-backup-test.XXXXXXXXXX)"
chmod 0755 "${work}"
mkdir -p /etc/portfolio
mount -t tmpfs -o mode=0755 tmpfs /etc/portfolio

if ! getent passwd portfolio_backup >/dev/null; then
  adduser --system --group --no-create-home --home /nonexistent --shell /usr/sbin/nologin portfolio_backup
fi
# ホームディレクトリの中のスクリプトは portfolio_backup から読めないため、コピーして実行する。
install -m 0755 "${BACKUP_DIR}/portfolio-backup.sh" "${SERVER_DIR}/notify/portfolio-run-report.sh" "${work}/"

age-keygen -o "${work}/key.txt" 2>/dev/null
age-keygen -o "${work}/other-key.txt" 2>/dev/null
age-keygen -y "${work}/key.txt" > /etc/portfolio/backup-recipient.txt
secret_key="$(grep '^AGE-SECRET-KEY-' "${work}/key.txt")"

for cluster in "${SRC_CLUSTER}" "${DST_CLUSTER}"; do
  pg_createcluster --locale C.UTF-8 --start-conf manual 16 "${cluster}" >/dev/null
  created_clusters+=("${cluster}")
  # conf.d/ にファイルを足すと、pg_dropcluster で削除されずに残る。
  printf '%s\n' "listen_addresses = ''" "shared_buffers = 16MB" "max_connections = 10" \
    >> "/etc/postgresql/16/${cluster}/postgresql.conf"
  # 本番と同じ認証設定で、portfolio_backup の接続も確認する。
  for name in pg_hba.conf pg_ident.conf; do
    install -m 0640 -o postgres -g postgres "${SERVER_DIR}/postgres/${name}" "/etc/postgresql/16/${cluster}/${name}"
  done
  pg_ctlcluster 16 "${cluster}" start
done

run_sql() {
  local cluster="$1"
  shift
  PGCLUSTER="16/${cluster}" runuser -u postgres -- psql -X -q -At -v ON_ERROR_STOP=1 "$@"
}

PGCLUSTER="16/${SRC_CLUSTER}" bash "${DB_DIR}/migrate.sh" >/dev/null
run_sql "${SRC_CLUSTER}" -d portfolio <<'SQL'
INSERT INTO deploys (event, new_version) SELECT 'started', repeat('a', 40) FROM generate_series(1, 3);
INSERT INTO resource_usage_samples
  SELECT now() - g * interval '1 minute', random() * 100, random() * 100, random() * 100, random()
  FROM generate_series(1, 20000) g;
SQL

# Oracle の代わりの HTTP サーバー。statuses の先頭から順に返し、なくなったら 200 を返す。
# Oracle と同じく、Content-MD5 が本文と一致しなければ 400 を返す。
srv="${work}/server"
mkdir "${srv}"
cat > "${work}/server.py" <<'PY'
import base64, hashlib, http.server, os, sys

root = sys.argv[1]


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_PUT(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        with open(f"{root}/statuses") as f:
            statuses = f.read().split()
        status = int(statuses.pop(0)) if statuses else 200
        with open(f"{root}/statuses", "w") as f:
            f.write(" ".join(statuses))
        digest = base64.b64encode(hashlib.md5(body).digest()).decode()
        if self.headers.get("Content-MD5") != digest:
            status = 400
        with open(f"{root}/body", "wb") as f:
            f.write(body)
        with open(f"{root}/paths", "a") as f:
            f.write(self.path + "\n")
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
with open(f"{root}/port.tmp", "w") as f:
    f.write(str(server.server_port))
os.rename(f"{root}/port.tmp", f"{root}/port")
server.serve_forever()
PY
python3 "${work}/server.py" "${srv}" &
server_pid=$!
for _ in {1..50}; do
  [[ -f "${srv}/port" ]] && break
  sleep 0.1
done
URL_PATH="/p/leaktest-token/n/leaktest-namespace/b/portfolio-db-backup/o/"
TEST_URL="http://127.0.0.1:$(cat "${srv}/port")${URL_PATH}"

reset_server() {
  printf '%s' "$*" > "${srv}/statuses"
  rm -f -- "${srv}/body"
  : > "${srv}/paths"
}
request_count() {
  wc -l < "${srv}/paths"
}

backup_rc=0
run_backup() {
  backup_rc=0
  PGCLUSTER="16/${SRC_CLUSTER}" PORTFOLIO_BACKUP_TEST_URL="${TEST_URL}" \
    runuser -u portfolio_backup -- "${work}/portfolio-backup.sh" > "${work}/backup.log" 2>&1 || backup_rc=$?
}

restore_rc=0
restore_file() {
  local rcs=(0 0 0)
  printf '%s\n' "${secret_key}" \
    | bash "${BACKUP_DIR}/decrypt-backup.sh" "$1" 2> "${work}/decrypt.log" \
    | PGCLUSTER="16/${DST_CLUSTER}" bash "${BACKUP_DIR}/restore-db.sh" > "${work}/restore.log" 2>&1 \
    || rcs=("${PIPESTATUS[@]}")
  # 復号の失敗と区別するため、restore-db.sh の終了コードだけを見る。
  restore_rc="${rcs[2]}"
}

count_rows() {
  PGCLUSTER="16/$1" bash "${BACKUP_DIR}/count-rows.sh"
}
drop_restored_db() {
  run_sql "${DST_CLUSTER}" -d postgres -c 'DROP DATABASE IF EXISTS portfolio'
}
restored_tables() {
  if [[ "$(run_sql "${DST_CLUSTER}" -d postgres -c "SELECT count(*) FROM pg_database WHERE datname = 'portfolio'")" == "1" ]]; then
    run_sql "${DST_CLUSTER}" -d portfolio -c "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1"
  fi
}

# DB、テーブル、カラムの権限と、所有者を並べる。
privileges() {
  run_sql "$1" -d portfolio <<'SQL'
WITH acl AS (
  SELECT 'database' AS kind, datname::text AS name, datacl AS acl FROM pg_database WHERE datname = 'portfolio'
  UNION ALL
  SELECT 'relation', c.relname::text, c.relacl FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace
  UNION ALL
  SELECT 'column', c.relname || '.' || a.attname, a.attacl
  FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid WHERE c.relnamespace = 'public'::regnamespace
)
SELECT kind, name, CASE x.grantee WHEN 0 THEN 'PUBLIC' ELSE pg_get_userbyid(x.grantee)::text END AS role,
  x.privilege_type AS privilege, x.is_grantable::text
FROM acl, aclexplode(acl.acl) x
UNION ALL
SELECT 'owner', relname::text, pg_get_userbyid(relowner)::text, relkind::text, ''
FROM pg_class WHERE relnamespace = 'public'::regnamespace
ORDER BY 1, 2, 3, 4, 5;
SQL
}

ok_count=0
ng_count=0
detail=""
fail() {
  detail="$1"
  return 1
}
run_test() {
  detail=""
  if "$2"; then
    ok_count=$((ok_count + 1))
    printf '[OK] %s\n' "$1"
  else
    ng_count=$((ng_count + 1))
    printf '[NG] %s: %s\n' "$1" "${detail:-途中のコマンドが失敗した}"
  fi
}

# ---- テスト（run_test の中では set -e が効かないため、失敗は明示的に返す） ----
good="${work}/good.age"

test_round_trip() {
  local src_rows dst_rows src_acl dst_acl
  reset_server 200
  run_backup
  [[ "${backup_rc}" -eq 0 ]] || { fail "バックアップが失敗した (exit=${backup_rc})"; return; }
  cp -- "${srv}/body" "${good}" || return
  restore_file "${good}"
  [[ "${restore_rc}" -eq 0 ]] || { fail "リストアが失敗した (exit=${restore_rc})"; return; }
  src_rows="$(count_rows "${SRC_CLUSTER}")" || return
  dst_rows="$(count_rows "${DST_CLUSTER}")" || return
  [[ "${src_rows}" == *"public.resource_usage_samples: 20000"* && "${src_rows}" == "${dst_rows}" ]] \
    || { fail "件数が一致しない"; return; }
  src_acl="$(privileges "${SRC_CLUSTER}")" || return
  dst_acl="$(privileges "${DST_CLUSTER}")" || return
  [[ -n "${src_acl}" && "${src_acl}" == "${dst_acl}" ]] || { fail "権限が一致しない"; return; }
}

test_keep_existing_tables() {
  local tables
  drop_restored_db || return
  run_sql "${DST_CLUSTER}" -d postgres -c 'CREATE DATABASE portfolio' || return
  run_sql "${DST_CLUSTER}" -d portfolio -c 'CREATE TABLE existing_table (id int)' || return
  restore_file "${good}"
  [[ "${restore_rc}" -ne 0 ]] || { fail "リストアが成功した"; return; }
  tables="$(restored_tables)" || return
  [[ "${tables}" == "existing_table" ]] || { fail "テーブルが変わった"; return; }
}

test_broken_files() {
  local size file tables
  size="$(stat -c %s "${good}")" || return
  head -c "$((size / 2))" "${good}" > "${work}/half.age" || return
  head -c "$((size - 1))" "${good}" > "${work}/last-byte.age" || return
  age -d -i "${work}/key.txt" "${good}" \
    | age -r "$(age-keygen -y "${work}/other-key.txt")" > "${work}/other-key.age" || return
  for file in half last-byte other-key; do
    drop_restored_db || return
    restore_file "${work}/${file}.age"
    [[ "${restore_rc}" -ne 0 ]] || { fail "${file}.age のリストアが成功した"; return; }
    tables="$(restored_tables)" || return
    [[ -z "${tables}" ]] || { fail "${file}.age のリストアでテーブルが残った"; return; }
  done
}

test_retry_with_new_name() {
  local paths first second
  local name_regex='/portfolio-[0-9]{8}T[0-9]{6}Z\.dump\.age$'
  reset_server 500 200
  run_backup
  [[ "${backup_rc}" -eq 0 ]] || { fail "リトライしても失敗した (exit=${backup_rc})"; return; }
  mapfile -t paths < "${srv}/paths"
  [[ "${#paths[@]}" -eq 2 ]] || { fail "リクエストが ${#paths[@]} 回だった"; return; }
  first="${paths[0]}"
  second="${paths[1]}"
  [[ "${first}" =~ ${name_regex} && "${second}" =~ ${name_regex} && "${first}" != "${second}" ]] \
    || { fail "名前が同じか、形式が違う"; return; }
}

test_no_retry_when_denied() {
  local status
  for status in 403 401; do
    reset_server "${status}"
    run_backup
    [[ "${backup_rc}" -eq 1 ]] || { fail "${status} の終了コードが ${backup_rc} だった"; return; }
    [[ "$(request_count)" -eq 1 ]] || { fail "${status} でリクエストが $(request_count) 回だった"; return; }
  done
}

# 実際のジョブと同じく portfolio-run-report.sh から実行し、journal への出力と Slack の本文の両方を調べる。
# 接続できない場合はリトライの待ち時間（合計 130 秒）がかかる。
test_no_url_in_output() {
  local url expected out="${work}/notify"
  install -d -o portfolio_backup -g portfolio_backup "${out}" || return
  printf '#!/bin/sh\ncat > %s/message\n' "${out}" > "${work}/notify-stub" || return
  chmod 0755 "${work}/notify-stub" || return
  for url in "${TEST_URL}" "http://127.0.0.1:1${URL_PATH}"; do
    reset_server 403
    expected="HTTP 403"
    [[ "${url}" == "${TEST_URL}" ]] || expected="curl の終了コード 7"
    rm -f -- "${out}/message"
    PGCLUSTER="16/${SRC_CLUSTER}" PORTFOLIO_BACKUP_TEST_URL="${url}" \
      PORTFOLIO_NOTIFY_BIN="${work}/notify-stub" PORTFOLIO_PING_BIN=/bin/true \
      runuser -u portfolio_backup -- "${work}/portfolio-run-report.sh" --name backup --ping hc-ping-backup --slack-on ng \
      -- "${work}/portfolio-backup.sh" > "${work}/report.log" 2>&1
    grep -qF -- "[NG] 送信: ${expected}" "${work}/report.log" || { fail "出力に失敗の理由がない（${expected}）"; return; }
    grep -qF -- "[NG] 送信: ${expected}" "${out}/message" || { fail "Slack の本文に失敗の理由がない（${expected}）"; return; }
    if grep -qE 'leaktest|127\.0\.0\.1|http:|/p/|/o/' "${work}/report.log" "${out}/message"; then
      fail "出力か Slack の本文に URL が含まれる（${expected}）"
      return
    fi
  done
}

# 行レベルセキュリティのあるテーブルは portfolio_backup が書き出せず、pg_dump がデータの途中で失敗する。
test_dump_failure() {
  run_sql "${SRC_CLUSTER}" -d portfolio \
    -c 'CREATE TABLE dump_failure (id int)' \
    -c 'ALTER TABLE dump_failure ENABLE ROW LEVEL SECURITY' || return
  reset_server 200
  run_backup
  run_sql "${SRC_CLUSTER}" -d portfolio -c 'DROP TABLE dump_failure' || return
  [[ "${backup_rc}" -eq 1 ]] || { fail "終了コードが ${backup_rc} だった"; return; }
  # age は途中までの入力でも成功するので、pg_dump の失敗を見落とすと、壊れたファイルを送ることになる。
  grep -qE 'pg_dump exit=[1-9][0-9]*, age exit=0' "${work}/backup.log" || { fail "想定した失敗になっていない"; return; }
  [[ "$(request_count)" -eq 0 ]] || { fail "送信した"; return; }
}

test_empty_db() {
  local state
  for state in "記録が 0 件" "テーブルがない"; do
    if [[ "${state}" == "記録が 0 件" ]]; then
      run_sql "${SRC_CLUSTER}" -d portfolio -c 'TRUNCATE schema_migrations' || return
    else
      run_sql "${SRC_CLUSTER}" -d postgres -c 'DROP DATABASE portfolio' || return
      run_sql "${SRC_CLUSTER}" -d postgres < "${DB_DIR}/roles.sql" 2>/dev/null || return
    fi
    reset_server 200
    run_backup
    [[ "${backup_rc}" -eq 1 ]] || { fail "${state}：終了コードが ${backup_rc} だった"; return; }
    [[ "$(request_count)" -eq 0 ]] || { fail "${state}：送信した"; return; }
  done
}

EXPIRES_DIR="/etc/portfolio/expires.d"
EXPIRES_FILE="${EXPIRES_DIR}/backup-write-url"
now_epoch="$(date -u -d "$(date -u +%Y-%m-%d)" +%s)"
openssl req -x509 -newkey rsa:2048 -nodes -subj /CN=backup-test -days 3650 \
  -keyout "${work}/cert-key.txt" -out "${work}/cert.crt" 2>/dev/null

# 引数が applied なら、バックアップのタイマーが配置済みの状態で実行する。
cert_rc=0
run_cert_check() {
  cert_rc=0
  # shellcheck disable=SC2016
  unshare --mount --propagation private -- bash -euc '
    mount -t tmpfs tmpfs /etc/systemd/system
    if [[ "$1" == applied ]]; then touch /etc/systemd/system/portfolio-backup.timer; fi
    exec bash "$2"
  ' _ "$1" "${SERVER_DIR}/nginx/portfolio-cert-check.sh" > "${work}/cert.log" 2>&1 || cert_rc=$?
}

test_expiry_date() {
  local offset expected expected_rc
  export CERT_CHECK_FILES="${work}/cert.crt" CERT_CHECK_NOW="${now_epoch}"
  mkdir -p "${EXPIRES_DIR}" || return
  while read -r offset expected_rc expected; do
    date -u -d "@$((now_epoch + offset * 86400))" +%Y-%m-%d > "${EXPIRES_FILE}" || return
    run_cert_check applied
    [[ "${cert_rc}" -eq "${expected_rc}" ]] || { fail "${offset} 日後の期限で終了コードが ${cert_rc} だった"; return; }
    grep -qxF -- "portfolio-cert-check: ${expected}" "${work}/cert.log" || { fail "${offset} 日後の期限の判定が違う"; return; }
  done <<EXPECTED
61 0 [OK] ${EXPIRES_FILE}: 残り 61 日
60 0 [要確認] ${EXPIRES_FILE}: 残り 60 日
-1 1 [NG] ${EXPIRES_FILE}: 期限切れ
EXPECTED
}

test_missing_expiry_file() {
  export CERT_CHECK_FILES="${work}/cert.crt" CERT_CHECK_NOW="${now_epoch}"
  rm -rf -- "${EXPIRES_DIR}"
  run_cert_check not-applied
  if [[ "${cert_rc}" -ne 0 || "$(wc -l < "${work}/cert.log")" -ne 2 ]] \
    || ! grep -qxF 'portfolio-cert-check: OK: 1 / 要確認: 0 / NG: 0' "${work}/cert.log"; then
    fail "適用する前の結果が、証明書だけの結果と違う"
    return
  fi
  run_cert_check applied
  if [[ "${cert_rc}" -ne 1 ]] || ! grep -qF "[NG] ${EXPIRES_FILE}: " "${work}/cert.log"; then
    fail "適用した後に、ファイルがないことを検知しない"
    return
  fi
}

test_decrypt_recipient_out() {
  local rc=0 out_dir="${work}/recipient-test"
  mkdir -p "${out_dir}" || return

  # 成功時：復号結果と公開鍵の両方が期待どおりに作られる。
  printf '%s\n' "${secret_key}" \
    | bash "${BACKUP_DIR}/decrypt-backup.sh" --recipient-out "${out_dir}/ok.txt" "${good}" \
      > "${out_dir}/plain.dump" 2> "${out_dir}/ok.err" || rc=$?
  [[ "${rc}" -eq 0 ]] || { fail "復号が失敗した (exit=${rc})"; return; }
  cmp -s /etc/portfolio/backup-recipient.txt "${out_dir}/ok.txt" || { fail "書き出した公開鍵が一致しない"; return; }
  if grep -q 'AGE-SECRET-KEY-' "${out_dir}/ok.txt" "${out_dir}/ok.err"; then
    fail "公開鍵ファイルまたはエラー出力に秘密鍵が含まれる"
    return
  fi
  [[ -s "${out_dir}/plain.dump" ]] || { fail "復号結果が空"; return; }

  # 復号失敗時：途中の公開鍵ファイルを残さない。
  rc=0
  printf '%s\n' "${secret_key}" \
    | bash "${BACKUP_DIR}/decrypt-backup.sh" --recipient-out "${out_dir}/fail.txt" "${work}/other-key.age" \
      > "${out_dir}/fail.dump" 2> "${out_dir}/fail.err" || rc=$?
  [[ "${rc}" -ne 0 ]] || { fail "別の鍵のファイルで成功した"; return; }
  [[ ! -e "${out_dir}/fail.txt" ]] || { fail "復号失敗時に公開鍵ファイルが残った"; return; }
  if compgen -G "${out_dir}/.recipient.tmp.*" >/dev/null; then
    fail "復号失敗時に一時ファイルが残った"
    return
  fi

  # 公開鍵を作れないとき：復号を始めずに失敗する。
  rc=0
  printf '%s\n' "${secret_key}" \
    | bash "${BACKUP_DIR}/decrypt-backup.sh" --recipient-out "${out_dir}/missing/no.txt" "${good}" \
      > "${out_dir}/no.dump" 2> "${out_dir}/no.err" || rc=$?
  [[ "${rc}" -ne 0 ]] || { fail "出力先ディレクトリがないのに成功した"; return; }
  [[ ! -s "${out_dir}/no.dump" ]] || { fail "公開鍵を作れないのに復号の出力があった"; return; }

  # age-keygen -y が失敗するときも、復号を始めずに失敗する。
  mkdir -p "${out_dir}/badbin" || return
  printf '#!/bin/sh\nexit 1\n' > "${out_dir}/badbin/age-keygen" || return
  chmod 0755 "${out_dir}/badbin/age-keygen" || return
  rc=0
  printf '%s\n' "${secret_key}" \
    | PATH="${out_dir}/badbin:${PATH}" bash "${BACKUP_DIR}/decrypt-backup.sh" --recipient-out "${out_dir}/badkg.txt" "${good}" \
      > "${out_dir}/badkg.dump" 2> "${out_dir}/badkg.err" || rc=$?
  [[ "${rc}" -ne 0 ]] || { fail "age-keygen が失敗したのに成功した"; return; }
  [[ ! -e "${out_dir}/badkg.txt" ]] || { fail "age-keygen 失敗時に公開鍵ファイルが残った"; return; }
  [[ ! -s "${out_dir}/badkg.dump" ]] || { fail "age-keygen 失敗時に復号の出力があった"; return; }
}

echo
echo "=== バックアップとリストアのテスト（3 分ほどかかる） ==="
run_test "送ったファイルを復号して空のクラスターに戻すと、件数と権限が元と一致する" test_round_trip
run_test "テーブルがある DB には、リストアしない" test_keep_existing_tables
run_test "途中で切れたファイルと、別の鍵で暗号化したファイルは、リストアが失敗し、テーブルが残らない" test_broken_files
run_test "--recipient-out は復号に成功したときだけ公開鍵を書き、失敗や作成不可のときは残さない" test_decrypt_recipient_out
run_test "500 の後にリトライするときは、前と違う名前を使う" test_retry_with_new_name
run_test "403 と 401 では、リトライせずに失敗で終わる" test_no_retry_when_denied
run_test "失敗したときの出力とログに、URL が含まれない" test_no_url_in_output
run_test "pg_dump が途中で失敗したら、何も送らず、失敗で終わる" test_dump_failure
run_test "適用済みのマイグレーションの記録がない DB は、何も送らず、失敗で終わる" test_empty_db
run_test "期限まで 60 日以内なら [要確認]、過ぎていれば [NG] になる" test_expiry_date
run_test "期限のファイルがないとき、適用する前なら証明書の監視の結果は変わらず、適用した後なら [NG] になる" test_missing_expiry_file

echo
echo "=== 確認結果 ==="
printf 'OK: %d / NG: %d\n' "${ok_count}" "${ng_count}"
if (( ng_count > 0 || ok_count != 11 )); then
  exit 1
fi
