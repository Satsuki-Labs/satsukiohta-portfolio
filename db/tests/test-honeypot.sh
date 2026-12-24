#!/usr/bin/env bash
# ハニーポットのテーブルの制約と権限（6 項目）を、1 つのトランザクション内で検証して ROLLBACK するテスト。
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
    '日次ジョブは 7 つの確定値に行を追加できる',
    '参照テーブルにない値と不正な分類の配列は拒否される',
    'セッション数、コマンド数、送信元数が 0 の行は拒否される',
    '履歴と異なる対象日、逆順または同じ種類の組は拒否される',
    '日次ジョブは確定値の追加以外の権限を持たない',
    'API は参照だけができる'
  ];
  failures text[] := array_fill(NULL::text, ARRAY[6]);
  counts constant text[] := ARRAY['honeypot_session_counts',
    'honeypot_hourly_session_counts',
    'honeypot_attack_type_counts',
    'honeypot_attack_type_pair_counts',
    'honeypot_command_counts',
    'honeypot_source_counts',
    'honeypot_daily_summaries'];
  refs constant text[] := ARRAY['honeypot_network_types',
    'honeypot_bot_families',
    'honeypot_ssh_clients',
    'honeypot_attack_types',
    'honeypot_command_names',
    'honeypot_days_seen_ranges',
    'honeypot_session_count_ranges',
    'honeypot_ruleset_versions'];
  run_id bigint;
  r record;
  actual_state text;
  actual_constraint text;
  matched boolean;
  i integer;
BEGIN
  INSERT INTO honeypot_days_seen_ranges VALUES ('test_days','テスト');
  INSERT INTO honeypot_session_count_ranges VALUES ('test_sessions','テスト');
  INSERT INTO honeypot_ruleset_versions VALUES (999999,'2001-01-01',ARRAY['commands'],'テスト');
  SET LOCAL ROLE portfolio_daily;
  INSERT INTO daily_job_runs (task,target_date,event,job_version)
    VALUES ('honeypot','2001-01-01','started',repeat('a',40)) RETURNING daily_job_run_id INTO run_id;
  RESET ROLE;

  FOR r IN
    SELECT * FROM (VALUES
      (1, 1, 'portfolio_daily', format($q$INSERT INTO honeypot_session_counts VALUES ('2001-01-01','JP','unknown','unknown','unknown',true,1,1,%s)$q$, run_id), '00000', NULL),
      (1, 2, 'portfolio_daily', format($q$INSERT INTO honeypot_hourly_session_counts VALUES ('2001-01-01',0,1,%s)$q$, run_id), '00000', NULL),
      (1, 3, 'portfolio_daily', format($q$INSERT INTO honeypot_attack_type_counts VALUES ('2001-01-01','other',1,%s)$q$, run_id), '00000', NULL),
      (1, 4, 'portfolio_daily', format($q$INSERT INTO honeypot_attack_type_pair_counts VALUES ('2001-01-01','connection_only','login_only',1,%s)$q$, run_id), '00000', NULL),
      (1, 5, 'portfolio_daily', format($q$INSERT INTO honeypot_command_counts VALUES ('2001-01-01','other',1,%s)$q$, run_id), '00000', NULL),
      (1, 6, 'portfolio_daily', format($q$INSERT INTO honeypot_source_counts VALUES ('2001-01-01','test_days','test_sessions',1,%s)$q$, run_id), '00000', NULL),
      (1, 7, 'portfolio_daily', format($q$INSERT INTO honeypot_daily_summaries VALUES ('2001-01-01',86400,0,999999,%s)$q$, run_id), '00000', NULL),
      (2, 8, 'portfolio_daily', format($q$INSERT INTO honeypot_command_counts VALUES ('2001-01-01','missing',1,%s)$q$, run_id), '23503', NULL),
      (2, 9, 'portfolio_daily', format($q$INSERT INTO honeypot_attack_type_counts VALUES ('2001-01-01','missing',1,%s)$q$, run_id), '23503', NULL),
      (3, 10, 'portfolio_daily', format($q$INSERT INTO honeypot_hourly_session_counts VALUES ('2001-01-01',1,0,%s)$q$, run_id), '23514', NULL),
      (3, 11, 'portfolio_daily', format($q$INSERT INTO honeypot_command_counts VALUES ('2001-01-01','other',0,%s)$q$, run_id), '23514', NULL),
      (3, 12, 'portfolio_daily', format($q$INSERT INTO honeypot_source_counts VALUES ('2001-01-01','test_days','test_sessions',0,%s)$q$, run_id), '23514', NULL),
      (4, 13, 'portfolio_daily', format($q$INSERT INTO honeypot_hourly_session_counts VALUES ('2001-01-02',1,1,%s)$q$, run_id), '23503', NULL),
      (4, 14, 'portfolio_daily', format($q$INSERT INTO honeypot_attack_type_pair_counts VALUES ('2001-01-01','other','login_only',1,%s)$q$, run_id), '23514', NULL),
      (4, 15, 'portfolio_daily', format($q$INSERT INTO honeypot_attack_type_pair_counts VALUES ('2001-01-01','other','other',1,%s)$q$, run_id), '23514', NULL),
      (2, 16, current_user::text, $q$INSERT INTO honeypot_ruleset_versions VALUES (2,'2001-01-01','{}','テスト')$q$, '23514', NULL),
      (2, 17, current_user::text, $q$INSERT INTO honeypot_ruleset_versions VALUES (2,'2001-01-01','{invalid}','テスト')$q$, '23514', NULL)
    ) AS cases(test_no, step_no, role_name, stmt, expected_state, expected_constraint)
    UNION ALL
    SELECT CASE WHEN role_name='portfolio_daily' THEN 5 ELSE 6 END, row_number() OVER (), role_name,
      format('SELECT has_any_column_privilege(%L, %L) = %L::boolean AND NOT has_table_privilege(%L, ''DELETE,TRUNCATE,TRIGGER'')',
        tbl, perm, (role_name='portfolio_api' AND perm='SELECT') OR
        (role_name='portfolio_daily' AND tbl=ANY(counts) AND perm='INSERT'), tbl), '00000', NULL
    FROM unnest(ARRAY['portfolio_daily','portfolio_api']) AS role_name,
      unnest(counts || refs) AS tbl, unnest(ARRAY['SELECT','INSERT','UPDATE','REFERENCES']) AS perm
    UNION ALL
    SELECT 6, row_number() OVER (), 'portfolio_api', format('SELECT has_table_privilege(%L, ''SELECT'')', tbl), '00000', NULL
    FROM unnest(counts || refs) AS tbl
    ORDER BY test_no, step_no
  LOOP
    EXECUTE format('SET LOCAL ROLE %I', r.role_name);
    actual_state := '00000';
    actual_constraint := NULL;
    matched := true;
    BEGIN
      IF r.expected_state = '00000' AND (r.stmt LIKE 'SELECT%' OR r.stmt LIKE '% RETURNING %') THEN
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

echo "=== ハニーポット 制約・権限テスト ==="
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
if (( ng_count > 0 || ok_count != 6 )); then
  exit 1
fi
