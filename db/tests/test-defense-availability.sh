#!/usr/bin/env bash
# 防御レイヤーの取得可否期間のテーブルの制約と権限（3 項目）を、1 つのトランザクション内で検証して ROLLBACK するテスト。
# 注意: 手元の検証用 VM や CI で実行する。本番 VM では動かさないこと。sudo で実行する。
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: Run this script with sudo." >&2
  exit 1
fi

if [[ $# -ne 0 ]]; then
  printf 'Usage: %s\n' "$0" >&2
  exit 2
fi

for cmd in runuser psql; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "Error: Required command not found: ${cmd}" >&2
    exit 1
  fi
done

psql_rc=0
result_rows="$(runuser -u postgres -- psql -X -q -v ON_ERROR_STOP=1 -At -F $'\t' -d portfolio <<'SQL'
BEGIN;

DO $$
DECLARE
  names text[] := ARRAY[
    'API は、取得可否期間を参照できるが、追加も書き換えも削除もできない',
    '日次ジョブ用ロールは、取得可否期間を参照も追加もできない',
    '取得できる行には取得する機能、取得できない行には理由が必要で、両方を持つ行は追加できない（23514）'
  ];
  failures text[] := array_fill(NULL::text, ARRAY[3]);
  insert_row constant text := 'INSERT INTO defense_layer_availability (defense_layer, effective_date, is_available, acquisition_method, unavailable_reason) VALUES ';
  r record;
  actual_state text;
  actual_constraint text;
  matched boolean;
  i integer;
BEGIN
  FOR r IN
    SELECT * FROM (VALUES
      (1, 1, 'portfolio_api', 'SELECT count(t.*)>0 FROM defense_layer_availability t', '00000', NULL),
      (1, 2, 'portfolio_api', insert_row || $q$('mtls', '2001-01-01', true, 'test', NULL)$q$, '42501', NULL),
      (1, 3, 'portfolio_api', $q$SELECT NOT has_any_column_privilege('defense_layer_availability', 'UPDATE')$q$, '00000', NULL),
      (1, 4, 'portfolio_api', 'DELETE FROM defense_layer_availability', '42501', NULL),

      (2, 1, 'portfolio_daily', 'SELECT count(t.*)>0 FROM defense_layer_availability t', '42501', NULL),
      (2, 2, 'portfolio_daily', insert_row || $q$('mtls', '2001-01-01', true, 'test', NULL)$q$, '42501', NULL),

      (3, 1, 'portfolio_owner', insert_row || $q$('mtls', '2001-01-01', true, 'test', NULL)$q$, '00000', NULL),
      (3, 2, 'portfolio_owner', insert_row || $q$('mtls', '2001-01-02', false, NULL, 'test')$q$, '00000', NULL),
      (3, 3, 'portfolio_owner', insert_row || $q$('mtls', '2001-01-03', true, NULL, NULL)$q$,
        '23514', 'defense_layer_availability_acquisition_method_check'),
      (3, 4, 'portfolio_owner', insert_row || $q$('mtls', '2001-01-03', false, NULL, NULL)$q$,
        '23514', 'defense_layer_availability_unavailable_reason_check'),
      (3, 5, 'portfolio_owner', insert_row || $q$('mtls', '2001-01-03', true, 'test', 'test')$q$,
        '23514', 'defense_layer_availability_unavailable_reason_check'),
      (3, 6, 'portfolio_owner', insert_row || $q$('mtls', '2001-01-03', false, 'test', 'test')$q$,
        '23514', 'defense_layer_availability_acquisition_method_check')
    ) AS cases(test_no, step_no, role_name, stmt, expected_state, expected_constraint)
    ORDER BY test_no, step_no
  LOOP
    EXECUTE format('SET LOCAL ROLE %I', r.role_name);
    actual_state := '00000';
    actual_constraint := NULL;
    matched := true;
    BEGIN
      IF r.expected_state = '00000' AND r.stmt LIKE 'SELECT%' THEN
        EXECUTE r.stmt INTO STRICT matched;
      ELSE
        EXECUTE r.stmt;
      END IF;
    EXCEPTION WHEN OTHERS THEN
      GET STACKED DIAGNOSTICS actual_state = RETURNED_SQLSTATE, actual_constraint = CONSTRAINT_NAME;
    END;
    RESET ROLE;
    IF actual_state <> r.expected_state OR matched IS NOT TRUE
       OR (r.expected_constraint IS NOT NULL AND actual_constraint IS DISTINCT FROM r.expected_constraint) THEN
      failures[r.test_no] := concat_ws(' / ', failures[r.test_no],
        format('%s-%s %s 期待=%s %s 実際=%s %s 値の一致=%s 文=%s', r.test_no, r.step_no,
          r.role_name, r.expected_state, r.expected_constraint, actual_state, actual_constraint, matched, r.stmt));
    END IF;
  END LOOP;

  CREATE TEMP TABLE _test_results (seq integer PRIMARY KEY, status text, name text, detail text) ON COMMIT DROP;
  FOR i IN 1 .. array_length(names, 1) LOOP
    INSERT INTO _test_results VALUES (i, CASE WHEN failures[i] IS NULL THEN 'OK' ELSE 'NG' END,
      names[i], coalesce(failures[i], '期待どおり'));
  END LOOP;
END
$$;

SELECT status, name, detail FROM _test_results ORDER BY seq;

ROLLBACK;
SQL
)" || psql_rc=$?

if [[ "${psql_rc}" -ne 0 ]]; then
  echo "Error: テスト SQL の実行に失敗しました (exit=${psql_rc})。" >&2
  exit 1
fi

ok_count=0
ng_count=0

echo "=== 防御レイヤーの取得可否期間 制約・権限テスト ==="
while IFS=$'\t' read -r st test_name detail; do
  [[ -n "${st}" ]] || continue
  if [[ "${st}" == "OK" ]]; then
    ok_count=$((ok_count + 1))
    printf '[OK] %s: %s\n' "${test_name}" "${detail}"
  else
    ng_count=$((ng_count + 1))
    printf '[NG] %s: %s\n' "${test_name}" "${detail}"
  fi
done <<< "${result_rows}"

echo
echo "=== 確認結果 ==="
printf 'OK: %d / NG: %d\n' "${ok_count}" "${ng_count}"
if (( ng_count > 0 || ok_count != 3 )); then
  exit 1
fi
