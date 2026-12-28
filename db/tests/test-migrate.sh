#!/usr/bin/env bash
# db/migrate.sh の決まり（6 項目）を、本物の PostgreSQL 16 と本番と同じ認証設定で検証するテスト。
# 注意: 手元の検証用 VM や CI で実行する。本番 VM では動かさないこと。sudo で実行する。
# テスト用のクラスター（16/migtest）を作成し、終わったら削除する。既存のクラスター（16/main）は使わない。
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: Run this script with sudo." >&2
  exit 1
fi

if [[ "$(hostname -s 2>/dev/null || true)" != "portfolio-web" ]]; then
  echo "Error: hostname -s does not match portfolio-web. Aborting." >&2
  exit 1
fi

if [[ $# -ne 0 ]]; then
  printf 'Usage: %s\n' "$0" >&2
  exit 2
fi

for cmd in adduser getent install pg_createcluster pg_ctlcluster pg_dropcluster psql runuser; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "Error: Required command not found: ${cmd}" >&2
    exit 1
  fi
done

TEST_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
DB_DIR="$(cd -- "${TEST_DIR}/.." && pwd)"
PG_CONF_DIR=""
for candidate in "${DB_DIR}/../infra/server/postgres" "${DB_DIR}/../server/postgres"; do
  if [[ -f "${candidate}/pg_hba.conf" && -f "${candidate}/pg_ident.conf" ]]; then
    PG_CONF_DIR="$(cd -- "${candidate}" && pwd)"
    break
  fi
done
if [[ -z "${PG_CONF_DIR}" ]]; then
  echo "Error: pg_hba.conf と pg_ident.conf が見つかりません。" >&2
  exit 1
fi

CLUSTER="migtest"
if [[ -e "/etc/postgresql/16/${CLUSTER}" ]]; then
  echo "Error: 前回のテスト用クラスターが残っています。sudo pg_dropcluster --stop 16 ${CLUSTER} で削除してください。" >&2
  exit 1
fi

work=""
lock_pid=""
created_cluster=0
cleanup() {
  if [[ -n "${lock_pid}" ]]; then
    kill "${lock_pid}" 2>/dev/null || true
    wait "${lock_pid}" 2>/dev/null || true
  fi
  if (( created_cluster )); then
    pg_dropcluster --stop 16 "${CLUSTER}" || echo "Error: クラスター 16/${CLUSTER} を削除できませんでした。" >&2
  fi
  if [[ -n "${work}" ]]; then
    rm -rf -- "${work}"
  fi
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

echo "=== 準備 ==="
work="$(mktemp -d /tmp/portfolio-migrate-test.XXXXXXXXXX)"
chmod 0755 "${work}"
mkdir -p "${work}/migrations"
chmod 0755 "${work}/migrations"

if ! getent passwd portfolio_deploy >/dev/null; then
  adduser --system --group --no-create-home --home /nonexistent --shell /usr/sbin/nologin portfolio_deploy
fi

install -m 0755 "${DB_DIR}/migrate.sh" "${work}/migrate.sh"
install -m 0644 "${DB_DIR}/roles.sql" "${work}/roles.sql"
cp -- "${DB_DIR}/migrations/"*.sql "${work}/migrations/"
chmod 0644 "${work}/migrations/"*.sql

pg_createcluster --locale C.UTF-8 --start-conf manual 16 "${CLUSTER}" >/dev/null
created_cluster=1
printf '%s\n' "listen_addresses = ''" "shared_buffers = 16MB" "max_connections = 10" \
  >> "/etc/postgresql/16/${CLUSTER}/postgresql.conf"
for name in pg_hba.conf pg_ident.conf; do
  install -m 0640 -o postgres -g postgres "${PG_CONF_DIR}/${name}" "/etc/postgresql/16/${CLUSTER}/${name}"
done
pg_ctlcluster 16 "${CLUSTER}" start

run_sql() {
  PGCLUSTER="16/${CLUSTER}" runuser -u postgres -- psql -X -q -At -v ON_ERROR_STOP=1 "$@"
}

has_table() {
  [[ "$(run_sql -d portfolio -c "SELECT CASE WHEN to_regclass('public.$1') IS NOT NULL THEN 1 ELSE 0 END;")" == "1" ]]
}

has_migration() {
  [[ "$(run_sql -d portfolio -c "SELECT count(*) FROM public.schema_migrations WHERE migration_number = $1;")" == "1" ]]
}

table_owner() {
  run_sql -d portfolio -c "SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid = 'public.$1'::regclass;"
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

shopt -s nullglob
repo_migrations=("${DB_DIR}/migrations/"*.sql)
shopt -u nullglob
base_count="${#repo_migrations[@]}"
next_num=$((base_count + 1))

# 1. 空の DB に、今あるマイグレーションをすべて適用でき、テーブルの所有者がすべて portfolio_owner になる
test_apply_all_and_owner() {
  local rc=0 applied_count=0 max_num=0 table_count=0 wrong_owner=0
  PGCLUSTER="16/${CLUSTER}" bash "${DB_DIR}/migrate.sh" > "${work}/t1.log" 2>&1 || rc=$?
  [[ "${rc}" -eq 0 ]] || { fail "migrate.sh が失敗した (exit=${rc})"; return; }
  applied_count="$(run_sql -d portfolio -c "SELECT count(*) FROM public.schema_migrations;")" || return
  max_num="$(run_sql -d portfolio -c "SELECT COALESCE(max(migration_number), 0) FROM public.schema_migrations;")" || return
  [[ "${applied_count}" == "${base_count}" && "${max_num}" == "${base_count}" ]] \
    || { fail "適用件数(${applied_count})または最大番号(${max_num})が期待(${base_count})と一致しない"; return; }
  table_count="$(run_sql -d portfolio -c "SELECT count(*) FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p');")" || return
  wrong_owner="$(run_sql -d portfolio -c "SELECT count(*) FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p') AND relowner <> 'portfolio_owner'::regrole;")" || return
  (( table_count > 0 && wrong_owner == 0 )) \
    || { fail "テーブル数=${table_count}、portfolio_owner 以外の所有者=${wrong_owner}"; return; }
}

# 2. \!、COMMIT、RESET ROLE、囲みを抜ける文字列を含むファイルは失敗し、テーブルも番号も残らず、コマンドも実行されない
test_reject_dangerous_sql() {
  local num_str file rc
  printf -v num_str '%04d' "${next_num}"
  file="${work}/migrations/${num_str}_danger_test.sql"

  # \!
  cat > "${file}" <<SQL
CREATE TABLE evil_bang (id int);
\\! touch ${work}/pwned_bang
SQL
  chmod 0644 "${file}"
  rc=0
  PGCLUSTER="16/${CLUSTER}" bash "${work}/migrate.sh" --dir "${work}/migrations" > "${work}/t2_bang.log" 2>&1 || rc=$?
  rm -f -- "${file}"
  [[ "${rc}" -ne 0 ]] || { fail "\\! を含むファイルが成功した"; return; }
  ! has_table "evil_bang" || { fail "\\! でテーブルが残った"; return; }
  ! has_migration "${next_num}" || { fail "\\! で番号が残った"; return; }
  [[ ! -e "${work}/pwned_bang" ]] || { fail "\\! のコマンドが実行された"; return; }

  # COMMIT
  cat > "${file}" <<'SQL'
CREATE TABLE evil_commit (id int);
COMMIT;
SQL
  chmod 0644 "${file}"
  rc=0
  PGCLUSTER="16/${CLUSTER}" bash "${work}/migrate.sh" --dir "${work}/migrations" > "${work}/t2_commit.log" 2>&1 || rc=$?
  rm -f -- "${file}"
  [[ "${rc}" -ne 0 ]] || { fail "COMMIT を含むファイルが成功した"; return; }
  ! has_table "evil_commit" || { fail "COMMIT でテーブルが残った"; return; }
  ! has_migration "${next_num}" || { fail "COMMIT で番号が残った"; return; }

  # RESET ROLE
  cat > "${file}" <<'SQL'
CREATE TABLE evil_reset (id int);
RESET ROLE;
SQL
  chmod 0644 "${file}"
  rc=0
  PGCLUSTER="16/${CLUSTER}" bash "${work}/migrate.sh" --dir "${work}/migrations" > "${work}/t2_reset.log" 2>&1 || rc=$?
  rm -f -- "${file}"
  [[ "${rc}" -ne 0 ]] || { fail "RESET ROLE を含むファイルが成功した"; return; }
  ! has_table "evil_reset" || { fail "RESET ROLE でテーブルが残った"; return; }
  ! has_migration "${next_num}" || { fail "RESET ROLE で番号が残った"; return; }

  # 囲みを抜ける文字列（$portfolio_migration$）
  cat > "${file}" <<SQL
SELECT 1; \$portfolio_migration\$, true);
\\! touch ${work}/pwned_escape
SQL
  chmod 0644 "${file}"
  rc=0
  PGCLUSTER="16/${CLUSTER}" bash "${work}/migrate.sh" --dir "${work}/migrations" > "${work}/t2_escape.log" 2>&1 || rc=$?
  rm -f -- "${file}"
  [[ "${rc}" -ne 0 ]] || { fail "囲みを抜ける文字列を含むファイルが成功した"; return; }
  ! has_migration "${next_num}" || { fail "囲みを抜ける文字列で番号が残った"; return; }
  [[ ! -e "${work}/pwned_escape" ]] || { fail "囲みを抜ける文字列でコマンドが実行された"; return; }
}

# 3. SQL から、スーパーユーザーへの SET ROLE と COPY ... FROM PROGRAM ができない
test_reject_superuser_ops() {
  local num_str file rc
  printf -v num_str '%04d' "${next_num}"
  file="${work}/migrations/${num_str}_superuser_test.sql"

  # SET ROLE postgres
  cat > "${file}" <<'SQL'
SET ROLE postgres;
SQL
  chmod 0644 "${file}"
  rc=0
  PGCLUSTER="16/${CLUSTER}" bash "${work}/migrate.sh" --dir "${work}/migrations" > "${work}/t3_setrole.log" 2>&1 || rc=$?
  rm -f -- "${file}"
  [[ "${rc}" -ne 0 ]] || { fail "SET ROLE postgres が成功した"; return; }
  ! has_migration "${next_num}" || { fail "SET ROLE postgres で番号が残った"; return; }

  # COPY ... FROM PROGRAM
  cat > "${file}" <<'SQL'
CREATE TABLE evil_copy (line text);
COPY evil_copy FROM PROGRAM 'echo pwned';
SQL
  chmod 0644 "${file}"
  rc=0
  PGCLUSTER="16/${CLUSTER}" bash "${work}/migrate.sh" --dir "${work}/migrations" > "${work}/t3_copy.log" 2>&1 || rc=$?
  rm -f -- "${file}"
  [[ "${rc}" -ne 0 ]] || { fail "COPY ... FROM PROGRAM が成功した"; return; }
  ! has_table "evil_copy" || { fail "COPY ... FROM PROGRAM でテーブルが残った"; return; }
  ! has_migration "${next_num}" || { fail "COPY ... FROM PROGRAM で番号が残った"; return; }
}

# 4. ロックを 5 秒待っても取れなければ失敗し、もう一度実行すると続きから適用する
test_lock_timeout_and_retry() {
  local num_str file rc waited=0 locked=0
  printf -v num_str '%04d' "${next_num}"
  file="${work}/migrations/${num_str}_lock_retry_test.sql"

  cat > "${file}" <<'SQL'
LOCK TABLE public.deploys IN ACCESS EXCLUSIVE MODE;
CREATE TABLE lock_retry_ok (id int);
SQL
  chmod 0644 "${file}"

  PGCLUSTER="16/${CLUSTER}" runuser -u postgres -- psql -X -q -v ON_ERROR_STOP=1 -d portfolio <<'SQL' >/dev/null 2>&1 &
BEGIN;
LOCK TABLE public.deploys IN ACCESS EXCLUSIVE MODE;
SELECT pg_sleep(30);
COMMIT;
SQL
  lock_pid=$!

  for _ in $(seq 1 50); do
    locked="$(run_sql -d portfolio -c "SELECT count(*) FROM pg_locks WHERE relation = 'public.deploys'::regclass AND mode = 'AccessExclusiveLock' AND granted;")" || true
    if [[ "${locked}" == "1" ]]; then
      waited=1
      break
    fi
    sleep 0.1
  done
  [[ "${waited}" -eq 1 ]] || { fail "テスト用のロックを取得できなかった"; return; }

  rc=0
  PGCLUSTER="16/${CLUSTER}" bash "${work}/migrate.sh" --dir "${work}/migrations" > "${work}/t4_fail.log" 2>&1 || rc=$?
  run_sql -d portfolio -c "SELECT pg_terminate_backend(pid) FROM pg_locks WHERE relation = 'public.deploys'::regclass AND mode = 'AccessExclusiveLock' AND granted;" >/dev/null 2>&1 || true
  kill "${lock_pid}" 2>/dev/null || true
  wait "${lock_pid}" 2>/dev/null || true
  lock_pid=""

  # ロックの解放を待つ。
  for _ in $(seq 1 50); do
    locked="$(run_sql -d portfolio -c "SELECT count(*) FROM pg_locks WHERE relation = 'public.deploys'::regclass AND mode = 'AccessExclusiveLock' AND granted;")" || true
    [[ "${locked}" == "0" ]] && break
    sleep 0.1
  done

  [[ "${rc}" -ne 0 ]] || { fail "ロック待ちで失敗しなかった"; return; }
  ! has_table "lock_retry_ok" || { fail "ロック待ち失敗でテーブルが残った"; return; }
  ! has_migration "${next_num}" || { fail "ロック待ち失敗で番号が残った"; return; }

  rc=0
  PGCLUSTER="16/${CLUSTER}" bash "${work}/migrate.sh" --dir "${work}/migrations" > "${work}/t4_ok.log" 2>&1 || rc=$?
  [[ "${rc}" -eq 0 ]] || { fail "ロック解放後の再実行が失敗した (exit=${rc})"; return; }
  has_table "lock_retry_ok" || { fail "再実行後にテーブルがない"; return; }
  has_migration "${next_num}" || { fail "再実行後に番号が記録されていない"; return; }

  next_num=$((next_num + 1))
}

# 5. 2 つ目のファイルで失敗すると 1 つ目だけが残り、直すと続きから適用する
test_partial_failure_and_resume() {
  local num1="${next_num}" num2=$((next_num + 1))
  local num1_str num2_str file1 file2 rc
  printf -v num1_str '%04d' "${num1}"
  printf -v num2_str '%04d' "${num2}"
  file1="${work}/migrations/${num1_str}_partial_one.sql"
  file2="${work}/migrations/${num2_str}_partial_two.sql"

  printf 'CREATE TABLE partial_one_ok (id int);\n' > "${file1}"
  printf 'CREATE TABLE partial_two_bad (id int);\nINVALID SQL SYNTAX;\n' > "${file2}"
  chmod 0644 "${file1}" "${file2}"

  rc=0
  PGCLUSTER="16/${CLUSTER}" bash "${work}/migrate.sh" --dir "${work}/migrations" > "${work}/t5_fail.log" 2>&1 || rc=$?
  [[ "${rc}" -ne 0 ]] || { fail "2 つ目の不正な SQL が成功した"; return; }
  has_table "partial_one_ok" || { fail "1 つ目のテーブルが残っていない"; return; }
  has_migration "${num1}" || { fail "1 つ目の番号が残っていない"; return; }
  ! has_table "partial_two_bad" || { fail "2 つ目のテーブルが残った"; return; }
  ! has_migration "${num2}" || { fail "2 つ目の番号が残った"; return; }

  printf 'CREATE TABLE partial_two_ok (id int);\n' > "${file2}"
  chmod 0644 "${file2}"

  rc=0
  PGCLUSTER="16/${CLUSTER}" bash "${work}/migrate.sh" --dir "${work}/migrations" > "${work}/t5_ok.log" 2>&1 || rc=$?
  [[ "${rc}" -eq 0 ]] || { fail "2 つ目を直した後の再実行が失敗した (exit=${rc})"; return; }
  has_table "partial_two_ok" || { fail "2 つ目のテーブルがない"; return; }
  has_migration "${num2}" || { fail "2 つ目の番号が記録されていない"; return; }

  next_num=$((num2 + 1))
}

# 6. portfolio_deploy ユーザーが --dir で適用でき、--dir なしでは拒否される
test_portfolio_deploy_user() {
  local num_str file rc owner
  printf -v num_str '%04d' "${next_num}"
  file="${work}/migrations/${num_str}_deploy_user.sql"
  printf 'CREATE TABLE deploy_user_ok (id int);\n' > "${file}"
  chmod 0644 "${file}"

  rc=0
  PGCLUSTER="16/${CLUSTER}" runuser -u portfolio_deploy -- bash "${work}/migrate.sh" > "${work}/t6_nodir.log" 2>&1 || rc=$?
  [[ "${rc}" -ne 0 ]] || { fail "portfolio_deploy の --dir なしが成功した"; return; }
  ! has_table "deploy_user_ok" || { fail "--dir なしでテーブルが作られた"; return; }

  rc=0
  PGCLUSTER="16/${CLUSTER}" runuser -u portfolio_deploy -- bash "${work}/migrate.sh" --dir "${work}/migrations" > "${work}/t6_dir.log" 2>&1 || rc=$?
  [[ "${rc}" -eq 0 ]] || { fail "portfolio_deploy の --dir が失敗した (exit=${rc})"; return; }
  has_table "deploy_user_ok" || { fail "portfolio_deploy でテーブルが作られていない"; return; }
  has_migration "${next_num}" || { fail "portfolio_deploy で番号が記録されていない"; return; }
  owner="$(table_owner "deploy_user_ok")" || return
  [[ "${owner}" == "portfolio_owner" ]] || { fail "テーブル所有者が ${owner}（期待: portfolio_owner）"; return; }

  next_num=$((next_num + 1))
}

echo
echo "=== db/migrate.sh のテスト ==="
run_test "空の DB に、今あるマイグレーションをすべて適用でき、テーブルの所有者がすべて portfolio_owner になる" test_apply_all_and_owner
run_test "\\!、COMMIT、RESET ROLE、囲みを抜ける文字列を含むファイルは失敗し、テーブルも番号も残らず、コマンドも実行されない" test_reject_dangerous_sql
run_test "SQL から、スーパーユーザーへの SET ROLE と COPY ... FROM PROGRAM ができない" test_reject_superuser_ops
run_test "ロックを 5 秒待っても取れなければ失敗し、もう一度実行すると続きから適用する" test_lock_timeout_and_retry
run_test "2 つ目のファイルで失敗すると 1 つ目だけが残り、直すと続きから適用する" test_partial_failure_and_resume
run_test "portfolio_deploy ユーザーが --dir で適用でき、--dir なしでは拒否される" test_portfolio_deploy_user

echo
echo "=== 確認結果 ==="
printf 'OK: %d / NG: %d\n' "${ok_count}" "${ng_count}"
if (( ng_count > 0 || ok_count != 6 )); then
  exit 1
fi
