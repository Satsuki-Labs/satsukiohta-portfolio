#!/usr/bin/env bash
# 本番 VM（portfolio-web）の DB portfolio にロール作成とマイグレーションを適用する。
# sudo で実行する。引数: なし / --status / --show / --step
set -euo pipefail

if [[ "$(hostname -s 2>/dev/null || true)" != "portfolio-web" ]]; then
  echo "Error: hostname -s does not match portfolio-web. Aborting." >&2
  exit 1
fi

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: Run this script with sudo." >&2
  exit 1
fi

mode="apply"
if [[ $# -eq 0 ]]; then
  mode="apply"
elif [[ $# -eq 1 ]]; then
  case "$1" in
    --status) mode="status" ;;
    --show)   mode="show" ;;
    --step)   mode="step" ;;
    *)
      printf 'Usage: %s [--status|--show|--step]\n' "$0" >&2
      exit 2
      ;;
  esac
else
  printf 'Usage: %s [--status|--show|--step]\n' "$0" >&2
  exit 2
fi

for cmd in runuser psql cat; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "Error: Required command not found: ${cmd}" >&2
    exit 1
  fi
done

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ROLES_SQL="${SCRIPT_DIR}/roles.sql"
MIGRATIONS_DIR="${SCRIPT_DIR}/migrations"

# 0. 適用前の前提を確認する（満たさなければ何も変更せずに終了する）。
if [[ ! -f "${ROLES_SQL}" || ! -r "${ROLES_SQL}" ]]; then
  echo "Error: ${ROLES_SQL} が見つからないか読めません。何も変えずに終了します。" >&2
  exit 1
fi

if [[ ! -d "${MIGRATIONS_DIR}" ]]; then
  echo "Error: ${MIGRATIONS_DIR} が見つかりません。何も変えずに終了します。" >&2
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
  if [[ ! -f "${entry}" || ! -r "${entry}" ]]; then
    echo "Error: 読み取り可能なファイルではありません: ${entry}" >&2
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

run_psql() {
  runuser -u postgres -- psql -X -v ON_ERROR_STOP=1 "$@"
}

show_current_state() {
  echo "=== 今の形（DB portfolio） ==="
  echo "--- \\dt ---"
  run_psql -d portfolio -c '\dt'

  local tables="" tbl=""
  tables="$(run_psql -At -d portfolio -c "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename;")"
  while IFS= read -r tbl; do
    [[ -n "${tbl}" ]] || continue
    if [[ ! "${tbl}" =~ ^[abcdefghijklmnopqrstuvwxyz0-9_]+$ ]]; then
      echo "Error: 想定外の表名が見つかりました: ${tbl}" >&2
      exit 1
    fi
    printf -- '--- \\d public.%s ---\n' "${tbl}"
    run_psql -d portfolio -c "\\d public.${tbl}"
  done <<< "${tables}"

  echo "--- \\dp ---"
  run_psql -d portfolio -c '\dp'

  echo "--- schema_migrations ---"
  run_psql -d portfolio -c 'SELECT * FROM public.schema_migrations ORDER BY migration_number;'
}

# 1. DB portfolio と public.schema_migrations の状態を読み取る。
declare -A applied_name=()
applied_nums=()

db_exists="$(run_psql -At -d postgres -c "SELECT count(*) FROM pg_database WHERE datname = 'portfolio';")"
if [[ "${db_exists}" == "1" ]]; then
  has_sm="$(run_psql -At -d portfolio -c "SELECT CASE WHEN to_regclass('public.schema_migrations') IS NOT NULL THEN 1 ELSE 0 END;")"
  if [[ "${has_sm}" == "1" ]]; then
    sm_rows="$(run_psql -At -F $'\t' -d portfolio -c "SELECT migration_number, file_name FROM public.schema_migrations ORDER BY migration_number;")"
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

# 3. roles.sql を DB postgres で実行する（何度実行しても同じ結果になる）。
echo "=== roles.sql の適用 ==="
run_psql -d postgres -f - < "${ROLES_SQL}"
echo

# 4. 未適用の番号を小さい順に 1 つずつ適用する。
if (( ${#pending_nums[@]} == 0 )); then
  echo "適用済みの番号: ${#applied_nums[@]} 件（最新: $(printf '%04d' "${total_files}")）"
  echo "流すものはありません。"
  exit 0
fi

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

  printf '=== 適用中: %s ===\n' "${base}"
  # ロックを待つ間、そのテーブルを使う API も待たされるため、待ち時間を制限する。
  if ! run_psql --single-transaction -d portfolio \
    -c "SET LOCAL lock_timeout = '5s'" \
    -c "SET ROLE portfolio_owner" \
    -f - \
    -c "INSERT INTO public.schema_migrations (migration_number, file_name) VALUES (${p_num}, '${base}');" \
    < "${sql_path}"; then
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
