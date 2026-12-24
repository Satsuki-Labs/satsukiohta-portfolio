#!/usr/bin/env bash
# 死活監視のテーブルの制約と権限（12 項目）を、1 つのトランザクション内で検証して ROLLBACK するテスト。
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
    '日次ジョブ用ロールは、uptimerobot の履歴と、ダウン、復旧、応答時間、死活監視の確定値の行を追加できる',
    '同じインシデントのダウンと、同じダウンに対する復旧は、1 つずつしか追加できない（23505）',
    'ダウンの行だけがインシデントの ID を、復旧の行だけがダウンの行の ID を持つ（両方向。23514）',
    'down・recovered 以外のイベントは追加できない（23514）',
    '復旧の行は、存在しないダウンの行を参照できず、ダウン・復旧の行は、履歴にない ID を参照できない（23503）',
    '日次ジョブ用ロールは、outage_event_id を自分で決められない（42501。OVERRIDING SYSTEM VALUE を付けて試す）',
    '同じ時刻の 2 回目の応答時間、負の応答時間、5 分刻みでない時刻の応答時間は追加できない（23505、23514）',
    '死活監視の確定値は、範囲を外れた停止秒数、NaN、件数と NULL の組み合わせが合わない行を追加できない（23514）',
    '死活監視の確定値は、別の日の実行を参照できず（23503）、同じ日の 2 回目は追加できない（23505）',
    '日次ジョブ用ロールは、応答時間だけを削除でき、outage_events と daily_availability は書き換えも削除もできない',
    'API は、outage_events と daily_availability を参照できるが変更はできず、response_time_samples は参照できない',
    '使用率の取得用、日次ヘルスチェック用、デプロイ用のロールは、3 つのテーブルを参照も追加もできない'
  ];
  failures text[] := array_fill(NULL::text, ARRAY[12]);
  all_tables constant text[] := ARRAY['outage_events','response_time_samples','daily_availability'];
  run_id bigint;
  down_id bigint;
  other_id bigint;
  event_insert constant text := 'INSERT INTO outage_events (event, occurred_at, incident_id, down_event_id, daily_job_run_id) VALUES ';
  availability_insert constant text := 'INSERT INTO daily_availability VALUES ';
  r record;
  actual_state text;
  actual_constraint text;
  matched boolean;
  i integer;
BEGIN
  SET LOCAL ROLE portfolio_daily;
  INSERT INTO daily_job_runs (task, target_date, event, job_version)
    VALUES ('uptimerobot', '2001-01-01', 'started', repeat('a', 40)) RETURNING daily_job_run_id INTO run_id;
  INSERT INTO outage_events (event, occurred_at, incident_id, daily_job_run_id)
    VALUES ('down', '2001-01-01 10:00+09', 'first', run_id) RETURNING outage_event_id INTO down_id;
  INSERT INTO outage_events (event, occurred_at, incident_id, daily_job_run_id)
    VALUES ('down', '2001-01-01 11:00+09', 'second', run_id) RETURNING outage_event_id INTO other_id;
  RESET ROLE;

  FOR r IN
    SELECT * FROM (VALUES
      (1, 1, 'portfolio_daily', event_insert || format($q$('recovered', '2001-01-01 10:01+09', NULL, %s, %s)$q$, down_id, run_id), '00000', NULL),
      (1, 2, 'portfolio_daily', $q$INSERT INTO response_time_samples VALUES ('2001-01-01 09:00+09', 0)$q$, '00000', NULL),
      (1, 3, 'portfolio_daily', availability_insert || format($q$('2001-01-01', 60, 0, 0, 1, 288, %s)$q$, run_id), '00000', NULL),
      (1, 4, 'portfolio_daily', format($q$INSERT INTO daily_job_runs (task,target_date,event,started_run_id)
        VALUES ('uptimerobot','2001-01-01','succeeded',%s)$q$, run_id), '00000', NULL),

      (2, 1, 'portfolio_daily', event_insert || format($q$('down', now(), 'first', NULL, %s)$q$, run_id),
        '23505', 'outage_events_incident_id_key'),
      (2, 2, 'portfolio_daily', event_insert || format($q$('recovered', now(), NULL, %s, %s)$q$, down_id, run_id),
        '23505', 'outage_events_down_event_id_key'),

      (3, 1, 'portfolio_daily', event_insert || format($q$('down', now(), NULL, NULL, %s)$q$, run_id),
        '23514', 'outage_events_incident_id_presence_check'),
      (3, 2, 'portfolio_daily', event_insert || format($q$('recovered', now(), 'new', %s, %s)$q$, other_id, run_id),
        '23514', 'outage_events_incident_id_presence_check'),
      (3, 3, 'portfolio_daily', event_insert || format($q$('recovered', now(), NULL, NULL, %s)$q$, run_id),
        '23514', 'outage_events_down_event_id_presence_check'),
      (3, 4, 'portfolio_daily', event_insert || format($q$('down', now(), 'new', %s, %s)$q$, other_id, run_id),
        '23514', 'outage_events_down_event_id_presence_check'),
      (4, 1, 'portfolio_daily', event_insert || format($q$('unknown', now(), NULL, NULL, %s)$q$, run_id),
        '23514', 'outage_events_event_check'),

      (5, 1, 'portfolio_daily', event_insert || format($q$('recovered', now(), NULL, %s, %s)$q$, -down_id, run_id),
        '23503', 'outage_events_down_event_fkey'),
      (5, 2, 'portfolio_daily', event_insert || format($q$('down', now(), 'new', NULL, %s)$q$, -run_id),
        '23503', 'outage_events_daily_job_run_fkey'),
      (5, 3, 'portfolio_daily', event_insert || format($q$('recovered', now(), NULL, %s, %s)$q$, other_id, -run_id),
        '23503', 'outage_events_daily_job_run_fkey'),
      (6, 1, 'portfolio_daily', format($q$INSERT INTO outage_events (outage_event_id,event,occurred_at,incident_id,daily_job_run_id)
        OVERRIDING SYSTEM VALUE VALUES (-1,'down',now(),'new',%s)$q$, run_id), '42501', NULL),
      (7, 1, 'portfolio_daily', $q$INSERT INTO response_time_samples VALUES ('2001-01-01 09:00+09', 1)$q$,
        '23505', 'response_time_samples_pkey'),
      (7, 2, 'portfolio_daily', $q$INSERT INTO response_time_samples VALUES ('2001-01-01 09:05+09', -1)$q$,
        '23514', 'response_time_samples_response_time_ms_check'),
      (7, 3, 'portfolio_daily', $q$INSERT INTO response_time_samples VALUES ('2001-01-01 09:06+09', 1)$q$,
        '23514', 'response_time_samples_sampled_at_check'),

      (9, 1, 'portfolio_daily', availability_insert || format($q$('2001-01-02', 86400, NULL, NULL, 0, 288, %s)$q$, run_id),
        '23503', 'daily_availability_daily_job_run_fkey'),
      (9, 2, 'portfolio_daily', availability_insert || format($q$('2001-01-01', 0, NULL, NULL, 0, 288, %s)$q$, run_id),
        '23505', 'daily_availability_pkey'),
      (10, 1, 'portfolio_daily', $q$DELETE FROM response_time_samples WHERE sampled_at='2001-01-01 09:00+09' RETURNING true$q$, '00000', NULL),
      (11, 1, 'portfolio_api', 'SELECT count(*) FROM response_time_samples', '42501', NULL)
    ) AS cases(test_no, step_no, role_name, stmt, expected_state, expected_constraint)
    UNION ALL
    SELECT 8, row_number() OVER (), 'portfolio_daily',
      availability_insert || format($q$('2001-01-02', %s, %s)$q$, vals, run_id),
      '23514', 'daily_availability_' || suffix || '_check'
    FROM (VALUES
      ('-1, 0, 0, 1, 288', 'downtime_seconds'),
      ('86401, 0, 0, 1, 288', 'downtime_seconds'),
      ('0, ''NaN'', 0, 1, 288', 'response_time_ms'),
      ('0, 0, ''NaN'', 1, 288', 'response_time_ms'),
      ('0, 0, 0, 0, 288', 'values_presence'),
      ('0, NULL, 0, 1, 288', 'values_presence'),
      ('0, 0, NULL, 1, 288', 'values_presence'),
      ('0, 0, 0, -1, 288', 'sample_count'),
      ('0, NULL, NULL, 0, 0', 'sample_count')
    ) AS bad(vals, suffix)
    UNION ALL
    SELECT CASE WHEN role_name='portfolio_daily' THEN 10 ELSE 11 END, 1 + row_number() OVER (), role_name,
      s.statement, s.state, NULL
    FROM unnest(ARRAY['portfolio_daily','portfolio_api']) AS role_name,
      unnest(ARRAY['outage_events','daily_availability']) AS table_name,
      LATERAL (VALUES
        (format('SELECT count(t.*)>0 FROM %I t', table_name), '00000'),
        (format('SELECT NOT has_any_column_privilege(%L, ''UPDATE'')', table_name), '00000'),
        (format('DELETE FROM %I', table_name), '42501'),
        (CASE WHEN role_name='portfolio_api' THEN format('INSERT INTO %I DEFAULT VALUES', table_name) END, '42501')
      ) AS s(statement, state)
    WHERE s.statement IS NOT NULL
    UNION ALL
    SELECT 12, row_number() OVER (), role_name, s.statement, '42501', NULL
    FROM unnest(ARRAY['portfolio_metrics', 'portfolio_health', 'portfolio_deploy']) AS role_name,
      unnest(all_tables) AS table_name,
      LATERAL (VALUES
        (format('SELECT count(*) FROM %I', table_name)),
        (format('INSERT INTO %I DEFAULT VALUES', table_name))
      ) AS s(statement)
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

echo "=== 死活監視 制約・権限テスト ==="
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
if (( ng_count > 0 || ok_count != 12 )); then
  exit 1
fi
