#!/usr/bin/env bash
# 本番 VM（portfolio-web）の DB portfolio にロール作成とマイグレーションを適用する。
# 使い方:
#   sudo db/migrate.sh [--status|--show|--step|--roles]
#   db/migrate.sh --dir <ディレクトリ> [--status|--show|--step]  （root または portfolio_deploy）
set -euo pipefail

if [[ "$(hostname -s 2>/dev/null || true)" != "portfolio-web" ]]; then
  echo "Error: hostname -s does not match portfolio-web. Aborting." >&2
  exit 1
fi

usage() {
  printf 'Usage: %s [--status|--show|--step|--roles] [--dir <directory>]\n' "$0" >&2
  exit 2
}

mode="apply"
mode_set=0
custom_dir=""
dir_set=0

while (( $# > 0 )); do
  case "$1" in
    --status|--show|--step|--roles)
      if (( mode_set )); then
        usage
      fi
      mode="${1#--}"
      mode_set=1
      shift
      ;;
    --dir)
      if (( dir_set )) || (( $# < 2 )) || [[ -z "$2" ]]; then
        usage
      fi
      custom_dir="$2"
      dir_set=1
      shift 2
      ;;
    *)
      usage
      ;;
  esac
done

if [[ "${mode}" == "roles" && "${dir_set}" -eq 1 ]]; then
  usage
fi

if [[ "${EUID}" -ne 0 ]]; then
  if (( dir_set == 0 )); then
    echo "Error: Run this script with sudo (or pass --dir as portfolio_deploy)." >&2
    exit 1
  fi
  current_user="$(id -un 2>/dev/null || true)"
  if [[ "${current_user}" != "portfolio_deploy" ]]; then
    echo "Error: Only root or portfolio_deploy can run this script." >&2
    exit 1
  fi
fi

if [[ "${EUID}" -eq 0 ]]; then
  required_cmds=(runuser psql cat)
else
  required_cmds=(psql cat)
fi
for cmd in "${required_cmds[@]}"; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "Error: Required command not found: ${cmd}" >&2
    exit 1
  fi
done

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ROLES_SQL="${SCRIPT_DIR}/roles.sql"

run_postgres_psql() {
  PGCLIENTENCODING=UTF8 runuser -u postgres -- psql -X --no-password -v ON_ERROR_STOP=1 "$@"
}

run_migrate_psql() {
  if [[ "${EUID}" -eq 0 ]]; then
    PGCLIENTENCODING=UTF8 runuser -u postgres -- psql -X --no-password -v ON_ERROR_STOP=1 -U portfolio_migrate -d portfolio "$@"
  else
    PGCLIENTENCODING=UTF8 psql -X --no-password -v ON_ERROR_STOP=1 -U portfolio_migrate -d portfolio "$@"
  fi
}

check_migrate_connection() {
  if ! run_migrate_psql -q -At -f - <<'SQL' >/dev/null; then
SET ROLE portfolio_owner;
SELECT 1;
SQL
    echo "Error: ロール portfolio_migrate で DB portfolio に接続して portfolio_owner になれません。先に apply-postgres.sh と migrate.sh --roles を実行してください。" >&2
    exit 1
  fi
}

# --roles は roles.sql だけを適用し、migrations/ と適用履歴は確かめない。
if [[ "${mode}" == "roles" ]]; then
  if [[ -L "${ROLES_SQL}" || ! -f "${ROLES_SQL}" || ! -r "${ROLES_SQL}" ]]; then
    echo "Error: ${ROLES_SQL} が見つからないか読めません。何も変えずに終了します。" >&2
    exit 1
  fi
  echo "=== roles.sql の適用 ==="
  run_postgres_psql -d postgres -f - < "${ROLES_SQL}"
  exit 0
fi

# 0. 適用前の前提を確認する（満たさなければ何も変更せずに終了する）。
if (( dir_set == 0 )); then
  if [[ -L "${ROLES_SQL}" || ! -f "${ROLES_SQL}" || ! -r "${ROLES_SQL}" ]]; then
    echo "Error: ${ROLES_SQL} が見つからないか読めません。何も変えずに終了します。" >&2
    exit 1
  fi
  MIGRATIONS_DIR="${SCRIPT_DIR}/migrations"
else
  # 末尾に / があると、シンボリックリンクの検査がリンク先を見るため取り除く。
  MIGRATIONS_DIR="${custom_dir%"${custom_dir##*[!/]}"}"
fi

if [[ -L "${MIGRATIONS_DIR}" || ! -d "${MIGRATIONS_DIR}" ]]; then
  echo "Error: ${MIGRATIONS_DIR} が見つからないかディレクトリではありません。何も変えずに終了します。" >&2
  exit 1
fi

shopt -s nullglob dotglob
entries=("${MIGRATIONS_DIR}"/*)
shopt -u nullglob dotglob

if (( ${#entries[@]} == 0 )); then
  echo "Error: ${MIGRATIONS_DIR} にマイグレーションファイルがありません。何も変えずに終了します。" >&2
  exit 1
fi

declare -A file_by_num=()
declare -A path_by_num=()
total_files=0

for entry in "${entries[@]}"; do
  if [[ -L "${entry}" || ! -f "${entry}" || ! -r "${entry}" ]]; then
    echo "Error: 読み取り可能な通常ファイルではありません: ${entry}" >&2
    exit 1
  fi
  base="$(basename -- "${entry}")"
  if [[ ! "${base}" =~ ^[0-9][0-9][0-9][0-9]_[abcdefghijklmnopqrstuvwxyz0-9_]+\.sql$ ]]; then
    echo "Error: ファイル名が規則（4桁番号_英小文字数字アンダースコア.sql）に合いません: ${base}" >&2
    exit 1
  fi
  num_str="${base%%_*}"
  num=$((10#${num_str}))
  if (( num <= 0 )); then
    echo "Error: マイグレーション番号は 0001 以上にしてください: ${base}" >&2
    exit 1
  fi
  if [[ -n "${file_by_num[${num}]+x}" ]]; then
    echo "Error: 同じマイグレーション番号が重複しています: ${file_by_num[${num}]} と ${base}" >&2
    exit 1
  fi
  file_by_num["${num}"]="${base}"
  path_by_num["${num}"]="${entry}"
  total_files=$((total_files + 1))
done

for ((i = 1; i <= total_files; i++)); do
  if [[ -z "${file_by_num[${i}]+x}" ]]; then
    printf 'Error: マイグレーション番号が 0001 から抜けなく続いていません（欠番: %04d）。何も変えずに終了します。\n' "${i}" >&2
    exit 1
  fi
done

show_current_state() {
  echo "=== 今の形（DB portfolio） ==="
  echo "--- \\dt ---"
  run_migrate_psql -q -f - <<'SQL'
SET ROLE portfolio_owner;
\dt
SQL

  local tables="" tbl=""
  tables="$(run_migrate_psql -q -At -f - <<'SQL'
SET ROLE portfolio_owner;
SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename;
SQL
  )"
  while IFS= read -r tbl; do
    [[ -n "${tbl}" ]] || continue
    if [[ ! "${tbl}" =~ ^[abcdefghijklmnopqrstuvwxyz0-9_]+$ ]]; then
      echo "Error: 想定外の表名が見つかりました: ${tbl}" >&2
      exit 1
    fi
    printf -- '--- \\d public.%s ---\n' "${tbl}"
    printf 'SET ROLE portfolio_owner;\n\\d public.%s\n' "${tbl}" | run_migrate_psql -q -f -
  done <<< "${tables}"

  echo "--- \\dp ---"
  run_migrate_psql -q -f - <<'SQL'
SET ROLE portfolio_owner;
\dp
SQL

  echo "--- schema_migrations ---"
  run_migrate_psql -q -f - <<'SQL'
SET ROLE portfolio_owner;
SELECT * FROM public.schema_migrations ORDER BY migration_number;
SQL
}

# 1. DB portfolio と public.schema_migrations の状態を読み取る。
declare -A applied_name=()
applied_nums=()

parse_sm_rows() {
  local sm_rows="$1" m_num="" m_file="" m_num_int=0
  while IFS=$'\t' read -r m_num m_file; do
    [[ -n "${m_num}" ]] || continue
    if [[ ! "${m_num}" =~ ^[0-9]+$ ]]; then
      echo "Error: public.schema_migrations に不正な番号があります: ${m_num}" >&2
      exit 1
    fi
    m_num_int=$((10#${m_num}))
    if (( m_num_int <= 0 )); then
      echo "Error: public.schema_migrations に不正な番号があります: ${m_num}" >&2
      exit 1
    fi
    applied_nums+=("${m_num_int}")
    applied_name["${m_num_int}"]="${m_file}"
  done <<< "${sm_rows}"
}

read_via_migrate() {
  check_migrate_connection
  local has_sm="" sm_rows=""
  has_sm="$(run_migrate_psql -q -At -f - <<'SQL'
SET ROLE portfolio_owner;
SELECT CASE WHEN to_regclass('public.schema_migrations') IS NOT NULL THEN 1 ELSE 0 END;
SQL
  )"
  if [[ "${has_sm}" == "1" ]]; then
    sm_rows="$(run_migrate_psql -q -At -F $'\t' -f - <<'SQL'
SET ROLE portfolio_owner;
SELECT migration_number, file_name FROM public.schema_migrations ORDER BY migration_number;
SQL
    )"
    parse_sm_rows "${sm_rows}"
  fi
}

if (( dir_set == 1 )); then
  read_via_migrate
else
  db_exists="$(run_postgres_psql -q -At -d postgres -c "SELECT count(*) FROM pg_database WHERE datname = 'portfolio';")"
  if [[ "${db_exists}" == "1" ]]; then
    has_migrate_role="$(run_postgres_psql -q -At -d postgres -c "SELECT count(*) FROM pg_roles WHERE rolname = 'portfolio_migrate';")"
    if [[ "${has_migrate_role}" == "1" ]]; then
      read_via_migrate
    else
      # portfolio_migrate がまだない環境（初回移行時など）だけ、root で --dir なしのときに postgres で読む。
      has_sm="$(run_postgres_psql -q -At -d portfolio -c "SELECT CASE WHEN to_regclass('public.schema_migrations') IS NOT NULL THEN 1 ELSE 0 END;")"
      if [[ "${has_sm}" == "1" ]]; then
        sm_rows="$(run_postgres_psql -q -At -F $'\t' -d portfolio -c "SELECT migration_number, file_name FROM public.schema_migrations ORDER BY migration_number;")"
        parse_sm_rows "${sm_rows}"
      fi
    fi
  fi
fi

# 2. 適用済みの番号と、migrations/ のファイルの整合を確認する（roles.sql を適用する前に検証する）。
for ((i = 1; i <= ${#applied_nums[@]}; i++)); do
  if [[ -z "${applied_name[${i}]+x}" ]]; then
    printf 'Error: 適用済みの番号が 0001 から抜けなく続いていません（欠番: %04d）。何も流さずに終了します。\n' "${i}" >&2
    exit 1
  fi
done

for m_num in "${applied_nums[@]}"; do
  if [[ -z "${file_by_num[${m_num}]+x}" ]]; then
    printf 'Error: 適用済みの番号 %04d（%s）に対応するファイルが見つかりません。何も流さずに終了します。\n' "${m_num}" "${applied_name[${m_num}]}" >&2
    exit 1
  fi
  if [[ "${applied_name[${m_num}]}" != "${file_by_num[${m_num}]}" ]]; then
    printf 'Error: 番号 %04d のファイル名が一致しません（DB: %s、ファイル: %s）。何も流さずに終了します。\n' \
      "${m_num}" "${applied_name[${m_num}]}" "${file_by_num[${m_num}]}" >&2
    exit 1
  fi
done

pending_nums=()
for ((i = 1; i <= total_files; i++)); do
  if [[ -z "${applied_name[${i}]+x}" ]]; then
    pending_nums+=("${i}")
  fi
done

if [[ "${mode}" == "status" ]]; then
  echo "=== マイグレーションの状態 ==="
  echo "適用済み:"
  if (( ${#applied_nums[@]} == 0 )); then
    echo "  なし"
  else
    for m_num in "${applied_nums[@]}"; do
      printf '  %04d  %s\n' "${m_num}" "${applied_name[${m_num}]}"
    done
  fi
  echo "未適用:"
  if (( ${#pending_nums[@]} == 0 )); then
    echo "  なし"
  else
    for p_num in "${pending_nums[@]}"; do
      printf '  %04d  %s\n' "${p_num}" "${file_by_num[${p_num}]}"
    done
  fi
  exit 0
fi

# 3. --dir がないときは roles.sql を DB postgres で実行する（何度実行しても同じ結果になる）。
if (( dir_set == 0 )); then
  echo "=== roles.sql の適用 ==="
  run_postgres_psql -d postgres -f - < "${ROLES_SQL}"
  echo
fi

# 4. 未適用の番号を小さい順に 1 つずつ適用する。
if (( ${#pending_nums[@]} == 0 )); then
  echo "適用済みの番号: ${#applied_nums[@]} 件（最新: $(printf '%04d' "${total_files}")）"
  echo "流すものはありません。"
  exit 0
fi

check_migrate_connection

newly_applied=()
for p_num in "${pending_nums[@]}"; do
  base="${file_by_num[${p_num}]}"
  sql_path="${path_by_num[${p_num}]}"

  if [[ "${mode}" == "step" ]]; then
    printf '=== 次に適用するファイル: %s ===\n' "${base}"
    cat -- "${sql_path}"
    echo
    if ! read -r -p "Enter を押すと ${base} を適用します（Ctrl+C で中断）: " _; then
      echo "入力が終了したため中断しました。" >&2
      exit 1
    fi
  fi

  if [[ ! -s "${sql_path}" ]]; then
    echo "Error: ${base} は空のファイルのため適用できません。以降の番号は流しません。" >&2
    exit 1
  fi
  if ! sql_raw="$(cat -- "${sql_path}" && printf 'x')"; then
    echo "Error: ${base} の読み込みに失敗しました。以降の番号は流しません。" >&2
    exit 1
  fi
  sql_body="${sql_raw%x}"
  if [[ -z "${sql_body//[[:space:]]/}" ]]; then
    echo "Error: ${base} は空のファイルのため適用できません。以降の番号は流しません。" >&2
    exit 1
  fi
  if [[ "${sql_body}" == *'$portfolio_migration$'* ]]; then
    echo "Error: ${base} に禁止された文字列（\$portfolio_migration\$）が含まれています。以降の番号は流しません。" >&2
    exit 1
  fi

  sql_payload=""
  printf -v sql_payload '%s\n' \
    '\set VERBOSITY terse' \
    'BEGIN;' \
    "SET LOCAL lock_timeout = '5s';" \
    "SET LOCAL statement_timeout = '60s';" \
    'SET LOCAL ROLE portfolio_owner;'
  sql_payload+='SELECT set_config('\''portfolio.migration'\'', $portfolio_migration$'
  sql_payload+="${sql_body}"
  sql_payload+=$'\n''$portfolio_migration$, true) \g /dev/null'$'\n'
  sql_payload+='DO $$ BEGIN'$'\n'
  sql_payload+='  EXECUTE current_setting('\''portfolio.migration'\'');'$'\n'
  sql_payload+='  IF current_user <> '\''portfolio_owner'\'' THEN RAISE EXCEPTION '\''current_user changed from portfolio_owner to %'\'', current_user; END IF;'$'\n'
  sql_payload+='END $$;'$'\n'
  sql_payload+="INSERT INTO public.schema_migrations (migration_number, file_name) VALUES (${p_num}, '${base}');"$'\n'
  sql_payload+='COMMIT;'

  printf '=== 適用中: %s ===\n' "${base}"
  # ロックを待つ間、そのテーブルを使う API も待たされるため、待ち時間を制限する。
  if ! printf '%s\n' "${sql_payload}" | run_migrate_psql -f -; then
    echo "Error: ${base} の適用に失敗しました（この番号は巻き戻されました）。以降の番号は流しません。" >&2
    echo "ロック待ちが 5 秒に達して停止した場合は、もう一度実行すると続きから適用します。" >&2
    exit 1
  fi
  newly_applied+=("${p_num}")
  echo

  if [[ "${mode}" == "show" || "${mode}" == "step" ]]; then
    show_current_state
    echo
  fi
done

# 5. 結果を出力して終了する。
echo "=== 完了 ==="
echo "今回適用した番号:"
for n_num in "${newly_applied[@]}"; do
  printf '  %04d  %s\n' "${n_num}" "${file_by_num[${n_num}]}"
done
echo "未適用の番号: なし"
