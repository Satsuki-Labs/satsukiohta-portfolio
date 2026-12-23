#!/usr/bin/env bash
# 復号したダンプを標準入力から受け取り、空の DB portfolio に戻す。sudo で実行する。
# テーブルが 1 つでもある DB portfolio には、何も変更せずに終了する。
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: Run this script with sudo." >&2
  exit 1
fi

if [[ $# -ne 0 ]]; then
  printf 'Usage: ... | %s\n' "$0" >&2
  exit 2
fi

if [[ -t 0 ]]; then
  echo "Error: 復号したダンプを標準入力から渡してください。" >&2
  exit 2
fi

for cmd in runuser psql pg_restore; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "Error: Required command not found: ${cmd}" >&2
    exit 1
  fi
done

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
COUNT_ROWS="${SCRIPT_DIR}/count-rows.sh"

if [[ ! -f "${COUNT_ROWS}" || ! -r "${COUNT_ROWS}" ]]; then
  echo "Error: ${COUNT_ROWS} が見つからないか読めません。何も変更せずに終了します。" >&2
  exit 1
fi

# VM（~/server/backup と ~/db）とリポジトリ（infra/server/backup と db）の順に探す。
roles_sql=""
for candidate in "${SCRIPT_DIR}/../../db/roles.sql" "${SCRIPT_DIR}/../../../db/roles.sql"; do
  if [[ -f "${candidate}" && -r "${candidate}" ]]; then
    roles_sql="${candidate}"
    break
  fi
done
if [[ -z "${roles_sql}" ]]; then
  echo "Error: db/roles.sql が見つかりません。何も変更せずに終了します。" >&2
  exit 1
fi

run_psql() {
  runuser -u postgres -- psql -X -v ON_ERROR_STOP=1 "$@"
}

# 1. 既存のデータを上書きしないため、テーブルがないことを確認する。
#    標準入力のダンプを psql が読まないよう、/dev/null を渡す。
db_exists="$(run_psql -At -d postgres -c "SELECT count(*) FROM pg_database WHERE datname = 'portfolio'" < /dev/null)"
if [[ "${db_exists}" != "0" ]]; then
  table_count="$(run_psql -At -d portfolio -c "
    SELECT count(*)
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.relkind IN ('r', 'p') AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'" < /dev/null)"
  if [[ "${table_count}" != "0" ]]; then
    echo "Error: DB portfolio にテーブルが ${table_count} 個あります。何も変更せずに終了します。" >&2
    exit 1
  fi
fi

started="${SECONDS}"

# 2. ロールはダンプに含まれないため、先に作成する。
echo "=== roles.sql の適用 ==="
run_psql -q -d postgres -f - < "${roles_sql}"

# 3. 1 つのトランザクションで戻す。途中で失敗したら、テーブルは残らない。
echo "=== リストア ==="
if ! runuser -u postgres -- pg_restore --exit-on-error --single-transaction --no-password -d portfolio; then
  echo "Error: リストアに失敗しました。変更はロールバックされ、テーブルは残っていません。" >&2
  exit 1
fi
elapsed=$((SECONDS - started))

# 4. 結果を表示する。
echo "=== テーブルごとの件数 ==="
bash "${COUNT_ROWS}"
echo "=== 適用済みのマイグレーション ==="
run_psql -At -F '  ' -d portfolio \
  -c "SELECT to_char(migration_number, 'FM0000'), file_name FROM public.schema_migrations ORDER BY migration_number"
echo "=== 所要時間 ==="
printf '%d 秒\n' "${elapsed}"
