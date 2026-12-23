#!/usr/bin/env bash
# DB portfolio のテーブルごとの件数を、名前の順に表示する。読み取り専用。sudo で実行する。
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: Run this script with sudo." >&2
  exit 1
fi

if [[ $# -ne 0 ]]; then
  printf 'Usage: %s\n' "$0" >&2
  exit 2
fi

# すべてのテーブルを同じ時点で数えるため、1 つのトランザクションで実行する。
runuser -u postgres -- psql -X -q -At -F ': ' -v ON_ERROR_STOP=1 -d portfolio -f - <<'SQL'
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SELECT format('SELECT %L, count(*) FROM %I.%I', n.nspname || '.' || c.relname, n.nspname, c.relname)
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p')
  AND NOT c.relispartition
  AND n.nspname !~ '^pg_'
  AND n.nspname <> 'information_schema'
ORDER BY (n.nspname || '.' || c.relname) COLLATE "C"
\gexec
COMMIT;
SQL
