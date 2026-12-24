#!/usr/bin/env bash
# Cloudflare の統計のテーブルの制約と権限（6 項目）を、1 つのトランザクション内で検証して ROLLBACK するテスト。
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
    '日次ジョブ用ロールは、Cloudflare の 2 つの処理の履歴と、ブロック数、ステータスコード別の件数の行を追加できる',
    'ブロック数は、参照テーブルにないアクション、検知元、国の行を追加できない（23503）',
    'ブロック数とステータスコード別の件数は、0 件の行を追加できない（23514）',
    'ブロック数とステータスコード別の件数は、別の日の実行を参照できない（23503）',
    '日次ジョブ用ロールは、2 つの件数のテーブルを参照も書き換えも削除もできず、参照テーブルは参照も変更もできない',
    'API は、5 つのテーブルを参照できるが、追加も書き換えも削除もできない'
  ];
  failures text[] := array_fill(NULL::text, ARRAY[6]);
  all_tables constant text[] := ARRAY['cloudflare_block_counts', 'cloudflare_status_counts',
    'countries', 'cloudflare_actions', 'cloudflare_sources'];
  requests_run bigint;
  events_run bigint;
  block_insert constant text := 'INSERT INTO cloudflare_block_counts (target_date, cloudflare_action, cloudflare_source, country, event_count, daily_job_run_id) VALUES ';
  status_insert constant text := 'INSERT INTO cloudflare_status_counts (target_date, status_code, request_count, daily_job_run_id) VALUES ';
  r record;
  actual_state text;
  actual_constraint text;
  matched boolean;
  i integer;
BEGIN
  SET LOCAL ROLE portfolio_daily;
  INSERT INTO daily_job_runs (task, target_date, event, job_version)
    VALUES ('cloudflare_http_requests', '2001-01-01', 'started', repeat('a', 40)) RETURNING daily_job_run_id INTO requests_run;
  INSERT INTO daily_job_runs (task, target_date, event, job_version)
    VALUES ('cloudflare_firewall_events', '2001-01-01', 'started', repeat('a', 40)) RETURNING daily_job_run_id INTO events_run;
  RESET ROLE;

  FOR r IN
    SELECT * FROM (VALUES
      (1, 1, 'portfolio_daily', block_insert || format($q$('2001-01-01', 'block', 'firewallcustom', 'JP', 1, %s)$q$, events_run), '00000', NULL),
      (1, 2, 'portfolio_daily', status_insert || format($q$('2001-01-01', 200, 1, %s)$q$, requests_run), '00000', NULL),

      (2, 1, 'portfolio_daily', block_insert || format($q$('2001-01-01', 'unknown_action', 'firewallcustom', 'JP', 1, %s)$q$, events_run),
        '23503', 'cloudflare_block_counts_cloudflare_action_fkey'),
      (2, 2, 'portfolio_daily', block_insert || format($q$('2001-01-01', 'block', 'unknown_source', 'JP', 1, %s)$q$, events_run),
        '23503', 'cloudflare_block_counts_cloudflare_source_fkey'),
      (2, 3, 'portfolio_daily', block_insert || format($q$('2001-01-01', 'block', 'firewallcustom', 'ZZ', 1, %s)$q$, events_run),
        '23503', 'cloudflare_block_counts_country_fkey'),

      (3, 1, 'portfolio_daily', block_insert || format($q$('2001-01-01', 'block', 'firewallcustom', 'US', 0, %s)$q$, events_run),
        '23514', 'cloudflare_block_counts_event_count_check'),
      (3, 2, 'portfolio_daily', status_insert || format($q$('2001-01-01', 404, 0, %s)$q$, requests_run), '23514', NULL),

      (4, 1, 'portfolio_daily', block_insert || format($q$('2001-01-02', 'block', 'firewallcustom', 'JP', 1, %s)$q$, events_run),
        '23503', 'cloudflare_block_counts_daily_job_run_fkey'),
      (4, 2, 'portfolio_daily', status_insert || format($q$('2001-01-02', 200, 1, %s)$q$, requests_run), '23503', NULL)
    ) AS cases(test_no, step_no, role_name, stmt, expected_state, expected_constraint)
    UNION ALL
    SELECT CASE WHEN role_name='portfolio_daily' THEN 5 ELSE 6 END, row_number() OVER (), role_name, s.statement, s.state, NULL
    FROM unnest(ARRAY['portfolio_daily', 'portfolio_api']) AS role_name,
      unnest(all_tables) AS table_name,
      LATERAL (VALUES
        (format('SELECT count(t.*)>0 FROM %I t', table_name), CASE WHEN role_name='portfolio_api' THEN '00000' ELSE '42501' END),
        (format('SELECT NOT has_any_column_privilege(%L, ''UPDATE'')', table_name), '00000'),
        (format('DELETE FROM %I', table_name), '42501'),
        (CASE WHEN role_name='portfolio_api' OR table_name NOT LIKE '%\_counts'
          THEN format('INSERT INTO %I DEFAULT VALUES', table_name) END, '42501')
      ) AS s(statement, state)
    WHERE s.statement IS NOT NULL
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

echo "=== Cloudflare の統計 制約・権限テスト ==="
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
