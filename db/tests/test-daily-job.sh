#!/usr/bin/env bash
# 日次ジョブの履歴と日次の集計のテーブルの制約と権限（18 項目）を、1 つのトランザクション内で検証して ROLLBACK するテスト。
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

-- 開始の行を追加し、DB が採番した ID を返す。
CREATE FUNCTION pg_temp.add_run(task text, target_date date) RETURNS bigint LANGUAGE sql AS $f$
  INSERT INTO daily_job_runs (task, target_date, event, job_version)
  VALUES ($1, $2, 'started', repeat('a', 40))
  RETURNING daily_job_run_id
$f$;

-- 使用率の確定値を追加する文を返す。値の 12 カラムは base_value にそろえる。changed_column を指定すると、そのカラムの値だけを changed_value に替える。
CREATE FUNCTION pg_temp.usage_insert(
  target_date date, run_id bigint, sample_count integer,
  changed_column text DEFAULT NULL, changed_value text DEFAULT NULL, base_value text DEFAULT '50'
) RETURNS text LANGUAGE sql AS $f$
  SELECT format(
    'INSERT INTO daily_resource_usage (target_date, daily_job_run_id, sample_count, expected_sample_count, %s) VALUES (%L, %s, %s, 1440, %s)',
    string_agg(v.column_name, ', ' ORDER BY v.column_name), $1, $2, $3,
    string_agg(CASE WHEN v.column_name = $4 THEN $5 ELSE $6 END, ', ' ORDER BY v.column_name))
  FROM (
    SELECT metric || '_' || stat AS column_name
    FROM unnest(ARRAY['cpu_percent', 'memory_percent', 'disk_percent', 'load_average']) AS metric,
      unnest(ARRAY['avg', 'max', 'p95']) AS stat
  ) AS v
$f$;

DO $$
DECLARE
  names text[] := ARRAY[
    '日次ジョブ用ロールは、開始と終了の行を追加でき、ID と時刻は DB が設定する',
    '日次ジョブ用ロールは、履歴の ID と時刻を自分で決められない（42501）',
    '終了の行は、別の処理や別の日の開始の行を参照できない（23503）',
    '1 つの開始の行に、終了の行は 1 つだけ追加できる（23505）',
    '同じ処理の同じ日に、成功の行は 1 つだけ追加できる。失敗した後の成功は追加できる（23505）',
    '終了の行だけが開始の行の ID を、開始の行だけがバージョンを、失敗の行だけが理由を持つ（23514）',
    '決めた以外の処理名とイベント、40 桁の 16 進でないバージョン、コードの形式に合わない失敗の理由は追加できない（23514）',
    '使用率の確定値は、値がそろった行と、件数が 0 で値がすべて NULL の行を追加できる',
    '使用率の確定値は、件数が 1 以上なのに値が欠けた行と、件数が 0 なのに値がある行を追加できない（23514）',
    '使用率の確定値は、範囲を外れた値、NaN、最大より大きい平均と p95、あるはずの件数を超えた件数を追加できない（23514）',
    '処理時間ごとのリクエスト数は、決めた区間の下限以外と、0 件の行を追加できない（23514）',
    'ブロック数は、参照テーブルにない防御レイヤーと宛先ポート区分（23503）、not_applicable 以外の区分にした mTLS とレート制限の行、0 件の行（23514）を追加できない',
    '確定値と件数の行は、履歴にない ID と、別の日の実行を参照できず（23503）、同じ主キーの 2 回目は追加できない（23505）。履歴の ID と件数を NULL にできない（23502）',
    '日次ジョブ用ロールは、履歴と使用率の確定値を参照できるが、件数の 2 つのテーブルと参照テーブルは参照できない',
    '日次ジョブ用ロールは、6 つのテーブルのどれも書き換えと削除ができず、参照テーブルに行を追加できない',
    'API は、6 つのテーブルを参照できるが、追加も書き換えも削除もできない',
    '使用率の取得用とデプロイ用のロールは 6 つのテーブルを参照も追加もできず、日次ヘルスチェック用のロールは daily_job_runs の許可された 5 カラムだけを読めて、ほかと書き込みは拒否される',
    '対象日が JST で当日以降の履歴は追加できず（23514）、前日の履歴は追加できる'
  ];
  failures text[] := array_fill(NULL::text, ARRAY[18]);
  all_tables constant text[] := ARRAY['daily_job_runs', 'daily_resource_usage', 'nginx_request_duration_counts',
    'server_block_counts', 'defense_layers', 'destination_port_groups'];

  -- 検証に使う開始の行。名前の末尾は 2001 年 1 月の日。
  usage_run_1 constant bigint := pg_temp.add_run('resource_usage', '2001-01-01');
  usage_run_2 constant bigint := pg_temp.add_run('resource_usage', '2001-01-02');
  usage_run_3 constant bigint := pg_temp.add_run('resource_usage', '2001-01-03');
  usage_run_4 constant bigint := pg_temp.add_run('resource_usage', '2001-01-04');
  nginx_run_1a constant bigint := pg_temp.add_run('nginx_access_log', '2001-01-01');
  nginx_run_1b constant bigint := pg_temp.add_run('nginx_access_log', '2001-01-01');
  nginx_run_1c constant bigint := pg_temp.add_run('nginx_access_log', '2001-01-01');
  kernel_run_1 constant bigint := pg_temp.add_run('kernel_log', '2001-01-01');

  run_insert constant text :=
    'INSERT INTO daily_job_runs (task, target_date, event, started_run_id, job_version, failure_reason) VALUES ';
  nginx_insert constant text := 'INSERT INTO nginx_request_duration_counts VALUES ';
  block_insert constant text := 'INSERT INTO server_block_counts VALUES ';
  r record;
  actual_state text;
  actual_constraint text;
  matched boolean;
  i integer;
BEGIN
  -- 同じ項目の文を順に実行する。成功を期待する SELECT と RETURNING は真偽値を 1 つ返す。
  FOR r IN
    SELECT * FROM (VALUES
      (1, 1, 'portfolio_daily', run_insert || format(
        $q$('kernel_log', '2001-01-02', 'started', NULL, repeat('a', 40), NULL) RETURNING daily_job_run_id > %s AND occurred_at = now()$q$,
        kernel_run_1), '00000', NULL),
      (1, 2, 'portfolio_daily', run_insert ||
        $q$('kernel_log', '2001-01-02', 'succeeded', (SELECT daily_job_run_id FROM daily_job_runs WHERE task = 'kernel_log' AND target_date = '2001-01-02'), NULL, NULL) RETURNING daily_job_run_id > started_run_id AND occurred_at = now()$q$,
        '00000', NULL),

      (2, 1, 'portfolio_daily',
        $q$INSERT INTO daily_job_runs (daily_job_run_id, task, target_date, event, job_version) OVERRIDING SYSTEM VALUE VALUES (1, 'kernel_log', '2001-01-03', 'started', repeat('a', 40))$q$,
        '42501', NULL),
      (2, 2, 'portfolio_daily',
        $q$INSERT INTO daily_job_runs (task, target_date, event, occurred_at, job_version) VALUES ('kernel_log', '2001-01-03', 'started', now(), repeat('a', 40))$q$,
        '42501', NULL),

      (3, 1, 'portfolio_daily', run_insert || format($q$('resource_usage', '2001-01-01', 'succeeded', %s, NULL, NULL)$q$, kernel_run_1),
        '23503', 'daily_job_runs_started_run_fkey'),
      (3, 2, 'portfolio_daily', run_insert || format($q$('kernel_log', '2001-01-03', 'succeeded', %s, NULL, NULL)$q$, kernel_run_1),
        '23503', 'daily_job_runs_started_run_fkey'),

      (4, 1, 'portfolio_daily', run_insert || format($q$('nginx_access_log', '2001-01-01', 'failed', %s, NULL, 'timeout')$q$, nginx_run_1a),
        '00000', NULL),
      (4, 2, 'portfolio_daily', run_insert || format($q$('nginx_access_log', '2001-01-01', 'failed', %s, NULL, 'timeout')$q$, nginx_run_1a),
        '23505', 'daily_job_runs_started_run_id_key'),

      -- 4 で失敗した日に、別の実行で成功を追加する。
      (5, 1, 'portfolio_daily', run_insert || format($q$('nginx_access_log', '2001-01-01', 'succeeded', %s, NULL, NULL)$q$, nginx_run_1b),
        '00000', NULL),
      (5, 2, 'portfolio_daily', run_insert || format($q$('nginx_access_log', '2001-01-01', 'succeeded', %s, NULL, NULL)$q$, nginx_run_1c),
        '23505', 'daily_job_runs_succeeded_key'),

      (6, 1, 'portfolio_daily', run_insert || $q$('kernel_log', '2001-01-01', 'succeeded', NULL, NULL, NULL)$q$,
        '23514', 'daily_job_runs_started_link_check'),
      (6, 2, 'portfolio_daily', run_insert || format($q$('kernel_log', '2001-01-01', 'started', %s, repeat('a', 40), NULL)$q$, kernel_run_1),
        '23514', 'daily_job_runs_started_link_check'),
      (6, 3, 'portfolio_daily', run_insert || $q$('kernel_log', '2001-01-01', 'started', NULL, NULL, NULL)$q$,
        '23514', 'daily_job_runs_job_version_presence_check'),
      (6, 4, 'portfolio_daily', run_insert || format($q$('kernel_log', '2001-01-01', 'succeeded', %s, repeat('a', 40), NULL)$q$, kernel_run_1),
        '23514', 'daily_job_runs_job_version_presence_check'),
      (6, 5, 'portfolio_daily', run_insert || format($q$('kernel_log', '2001-01-01', 'failed', %s, NULL, NULL)$q$, kernel_run_1),
        '23514', 'daily_job_runs_failure_reason_presence_check'),
      (6, 6, 'portfolio_daily', run_insert || format($q$('kernel_log', '2001-01-01', 'succeeded', %s, NULL, 'timeout')$q$, kernel_run_1),
        '23514', 'daily_job_runs_failure_reason_presence_check'),

      (7, 1, 'portfolio_daily', run_insert || $q$('unknown_task', '2001-01-01', 'started', NULL, repeat('a', 40), NULL)$q$,
        '23514', 'daily_job_runs_task_check'),
      (7, 2, 'portfolio_daily', run_insert || format($q$('kernel_log', '2001-01-01', 'rolled_back', %s, NULL, NULL)$q$, kernel_run_1),
        '23514', 'daily_job_runs_event_check'),
      (7, 3, 'portfolio_daily', run_insert || $q$('kernel_log', '2001-01-01', 'started', NULL, repeat('a', 39), NULL)$q$,
        '23514', 'daily_job_runs_job_version_format_check'),
      (7, 4, 'portfolio_daily', run_insert || $q$('kernel_log', '2001-01-01', 'started', NULL, repeat('g', 40), NULL)$q$,
        '23514', 'daily_job_runs_job_version_format_check'),
      (7, 5, 'portfolio_daily', run_insert || format($q$('kernel_log', '2001-01-01', 'failed', %s, NULL, 'could not open the log file')$q$, kernel_run_1),
        '23514', 'daily_job_runs_failure_reason_format_check'),
      (7, 6, 'portfolio_daily', run_insert || format($q$('kernel_log', '2001-01-01', 'failed', %s, NULL, repeat('a', 64))$q$, kernel_run_1),
        '23514', 'daily_job_runs_failure_reason_format_check'),

      -- 範囲の両端の値。
      (8, 1, 'portfolio_daily', pg_temp.usage_insert('2001-01-01', usage_run_1, 1440, base_value => '0'), '00000', NULL),
      (8, 3, 'portfolio_daily', pg_temp.usage_insert('2001-01-04', usage_run_4, 1, base_value => '100'), '00000', NULL),
      (8, 2, 'portfolio_daily', format(
        $q$INSERT INTO daily_resource_usage (target_date, sample_count, expected_sample_count, daily_job_run_id) VALUES ('2001-01-02', 0, 1440, %s)$q$,
        usage_run_2), '00000', NULL),

      -- 9 と 10 の残りは、下の UNION ALL でカラムごとに作る。
      (9, 1, 'portfolio_daily', format(
        $q$INSERT INTO daily_resource_usage (target_date, sample_count, expected_sample_count, daily_job_run_id) VALUES ('2001-01-03', 1, 1440, %s)$q$,
        usage_run_3), '23514', 'daily_resource_usage_values_presence_check'),
      (9, 2, 'portfolio_daily', pg_temp.usage_insert('2001-01-03', usage_run_3, 0),
        '23514', 'daily_resource_usage_values_presence_check'),
      (10, 1, 'portfolio_daily', pg_temp.usage_insert('2001-01-03', usage_run_3, 1441),
        '23514', 'daily_resource_usage_sample_count_check'),
      (10, 201, 'portfolio_daily', pg_temp.usage_insert('2001-01-03', usage_run_3, -1),
        '23514', 'daily_resource_usage_sample_count_check'),
      (10, 202, 'portfolio_daily', format(
        $q$INSERT INTO daily_resource_usage (target_date, sample_count, expected_sample_count, daily_job_run_id) VALUES ('2001-01-03', 0, 0, %s)$q$,
        usage_run_3), '23514', 'daily_resource_usage_sample_count_check'),

      (11, 1, 'portfolio_daily', format(
        $q$INSERT INTO nginx_request_duration_counts SELECT '2001-01-01', ms, 1, %s FROM unnest(ARRAY[0, 5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000]) AS ms$q$,
        nginx_run_1b), '00000', NULL),
      (11, 2, 'portfolio_daily', nginx_insert || format($q$('2001-01-01', 7, 1, %s)$q$, nginx_run_1b),
        '23514', 'nginx_request_duration_counts_duration_from_ms_check'),
      (11, 3, 'portfolio_daily', nginx_insert || format($q$('2001-01-01', 5, 0, %s)$q$, nginx_run_1b),
        '23514', 'nginx_request_duration_counts_request_count_check'),

      (12, 1, 'portfolio_daily', block_insert || format(
        $q$('2001-01-01', 'host_firewall', '22', 3, %s), ('2001-01-01', 'mtls', 'not_applicable', 1, %s)$q$, kernel_run_1, kernel_run_1),
        '00000', NULL),
      (12, 2, 'portfolio_daily', block_insert || format($q$('2001-01-01', 'unknown_layer', '22', 1, %s)$q$, kernel_run_1),
        '23503', 'server_block_counts_defense_layer_fkey'),
      (12, 3, 'portfolio_daily', block_insert || format($q$('2001-01-01', 'host_firewall', '8080', 1, %s)$q$, kernel_run_1),
        '23503', 'server_block_counts_destination_port_group_fkey'),
      (12, 4, 'portfolio_daily', block_insert || format($q$('2001-01-01', 'host_firewall', '23', 0, %s)$q$, kernel_run_1),
        '23514', 'server_block_counts_block_count_check'),
      (12, 5, 'portfolio_daily', block_insert || format($q$('2001-01-01', 'mtls', '443', 1, %s)$q$, kernel_run_1),
        '23514', 'server_block_counts_port_group_check'),
      (12, 6, 'portfolio_daily', block_insert || format($q$('2001-01-01', 'rate_limit', '443', 1, %s)$q$, kernel_run_1),
        '23514', 'server_block_counts_port_group_check'),

      -- ID は 1 から採番されるので、符号を反転した ID は履歴にない。
      (13, 1, 'portfolio_daily', pg_temp.usage_insert('2001-01-03', -usage_run_3, 1440),
        '23503', 'daily_resource_usage_daily_job_run_fkey'),
      (13, 2, 'portfolio_daily', pg_temp.usage_insert('2001-01-03', usage_run_1, 1440),
        '23503', 'daily_resource_usage_daily_job_run_fkey'),
      (13, 3, 'portfolio_daily', pg_temp.usage_insert('2001-01-01', usage_run_1, 1440),
        '23505', 'daily_resource_usage_pkey'),
      (13, 4, 'portfolio_daily', nginx_insert || format($q$('2001-01-03', 5, 1, %s)$q$, -nginx_run_1b),
        '23503', 'nginx_request_duration_counts_daily_job_run_fkey'),
      (13, 5, 'portfolio_daily', nginx_insert || format($q$('2001-01-03', 5, 1, %s)$q$, nginx_run_1b),
        '23503', 'nginx_request_duration_counts_daily_job_run_fkey'),
      (13, 6, 'portfolio_daily', nginx_insert || format($q$('2001-01-01', 5, 1, %s)$q$, nginx_run_1b),
        '23505', 'nginx_request_duration_counts_pkey'),
      (13, 7, 'portfolio_daily', block_insert || format($q$('2001-01-03', 'host_firewall', '22', 1, %s)$q$, -kernel_run_1),
        '23503', 'server_block_counts_daily_job_run_fkey'),
      (13, 8, 'portfolio_daily', block_insert || format($q$('2001-01-03', 'host_firewall', '22', 1, %s)$q$, kernel_run_1),
        '23503', 'server_block_counts_daily_job_run_fkey'),
      (13, 9, 'portfolio_daily', block_insert || format($q$('2001-01-01', 'host_firewall', '22', 1, %s)$q$, kernel_run_1),
        '23505', 'server_block_counts_pkey'),
      -- 複合外部キーは、カラムが 1 つでも NULL なら検証されない。CHECK も NULL を拒否しない。
      (13, 10, 'portfolio_daily',
        $q$INSERT INTO daily_resource_usage (target_date, sample_count, expected_sample_count) VALUES ('2001-01-03', 0, 1440)$q$, '23502', NULL),
      (13, 11, 'portfolio_daily', nginx_insert || $q$('2001-01-03', 5, 1, NULL)$q$, '23502', NULL),
      (13, 12, 'portfolio_daily', nginx_insert || format($q$('2001-01-01', 5, NULL, %s)$q$, nginx_run_1b), '23502', NULL),
      (13, 13, 'portfolio_daily', block_insert || $q$('2001-01-03', 'host_firewall', '22', 1, NULL)$q$, '23502', NULL),
      (13, 14, 'portfolio_daily', block_insert || format($q$('2001-01-01', 'host_firewall', '23', NULL, %s)$q$, kernel_run_1), '23502', NULL),

      (18, 1, 'portfolio_daily', run_insert ||
        $q$('kernel_log', (now() AT TIME ZONE 'Asia/Tokyo')::date, 'started', NULL, repeat('a', 40), NULL)$q$,
        '23514', 'daily_job_runs_target_date_check'),
      (18, 2, 'portfolio_daily', run_insert ||
        $q$('kernel_log', (now() AT TIME ZONE 'Asia/Tokyo')::date + 1, 'started', NULL, repeat('a', 40), NULL)$q$,
        '23514', 'daily_job_runs_target_date_check'),
      (18, 3, 'portfolio_daily', run_insert ||
        $q$('kernel_log', (now() AT TIME ZONE 'Asia/Tokyo')::date - 1, 'started', NULL, repeat('a', 40), NULL)$q$,
        '00000', NULL),
      -- 実行する時刻によらず JST で区切ることを確かめるため、時刻を指定できる postgres で、JST の 0:00 の前後を試す。
      (18, 4, 'postgres',
        $q$INSERT INTO daily_job_runs (task, target_date, event, occurred_at, job_version) VALUES ('kernel_log', '2001-01-04', 'started', '2001-01-04 14:59:59+00', repeat('a', 40))$q$,
        '23514', 'daily_job_runs_target_date_check'),
      (18, 5, 'postgres',
        $q$INSERT INTO daily_job_runs (task, target_date, event, occurred_at, job_version) VALUES ('kernel_log', '2001-01-04', 'started', '2001-01-04 15:00:00+00', repeat('a', 40))$q$,
        '00000', NULL)
    ) AS cases(test_no, step_no, role_name, stmt, expected_state, expected_constraint)

    -- 値の 12 カラムのそれぞれを NULL にする。
    UNION ALL
    SELECT 9, 2 + row_number() OVER (), 'portfolio_daily',
      pg_temp.usage_insert('2001-01-03', usage_run_3, 1440, metric || '_' || stat, 'NULL'),
      '23514', 'daily_resource_usage_values_presence_check'
    FROM unnest(ARRAY['cpu_percent', 'memory_percent', 'disk_percent', 'load_average']) AS metric,
      unnest(ARRAY['avg', 'max', 'p95']) AS stat

    -- 値の 12 カラムのそれぞれを、範囲外の値と NaN にする。load_average の上限は、CHECK の前に型が拒否する。
    UNION ALL
    SELECT 10, 1 + row_number() OVER (), 'portfolio_daily',
      pg_temp.usage_insert('2001-01-03', usage_run_3, 1440, metric || '_' || stat, bad_value),
      '23514', format('daily_resource_usage_%s_check', metric)
    FROM unnest(ARRAY['cpu_percent', 'memory_percent', 'disk_percent', 'load_average']) AS metric,
      unnest(ARRAY['avg', 'max', 'p95']) AS stat,
      unnest(ARRAY['-0.01', '100.01', '''NaN''']) AS bad_value
    WHERE NOT (metric = 'load_average' AND bad_value = '100.01')

    -- 平均と p95 のそれぞれを、最大（50）より大きくする。
    UNION ALL
    SELECT 10, 100 + row_number() OVER (), 'portfolio_daily',
      pg_temp.usage_insert('2001-01-03', usage_run_3, 1440, metric || '_' || stat, '50.01'),
      '23514', 'daily_resource_usage_values_order_check'
    FROM unnest(ARRAY['cpu_percent', 'memory_percent', 'disk_percent', 'load_average']) AS metric,
      unnest(ARRAY['avg', 'p95']) AS stat

    -- 権限。SELECT count(*) と INSERT ... DEFAULT VALUES は、どれか 1 つのカラムにでも権限があれば 42501 にならない。
    -- UPDATE は指定したカラムの権限しか確かめないので、has_any_column_privilege ですべてのカラムを確かめる。
    UNION ALL
    SELECT 14, row_number() OVER (), 'portfolio_daily',
      CASE WHEN readable THEN format('SELECT count(t.*) > 0 FROM %I AS t', table_name)
        ELSE format('SELECT count(*) FROM %I', table_name) END,
      CASE WHEN readable THEN '00000' ELSE '42501' END, NULL
    FROM (SELECT table_name, table_name IN ('daily_job_runs', 'daily_resource_usage') AS readable
      FROM unnest(all_tables) AS table_name) AS t
    UNION ALL
    SELECT 15, row_number() OVER (), 'portfolio_daily', s.statement, s.state, NULL
    FROM unnest(all_tables) AS table_name,
      LATERAL (VALUES
        (format('SELECT NOT has_any_column_privilege(%L, ''UPDATE'')', table_name), '00000'),
        (format('DELETE FROM %I', table_name), '42501'),
        (CASE WHEN table_name IN ('defense_layers', 'destination_port_groups')
          THEN format('INSERT INTO %I DEFAULT VALUES', table_name) END, '42501')
      ) AS s(statement, state)
    WHERE s.statement IS NOT NULL
    UNION ALL
    SELECT 16, row_number() OVER (), 'portfolio_api', s.statement, s.state, NULL
    FROM unnest(all_tables) AS table_name,
      LATERAL (VALUES
        (format('SELECT count(t.*) > 0 FROM %I AS t', table_name), '00000'),
        (format('INSERT INTO %I DEFAULT VALUES', table_name), '42501'),
        (format('SELECT NOT has_any_column_privilege(%L, ''UPDATE'')', table_name), '00000'),
        (format('DELETE FROM %I', table_name), '42501')
      ) AS s(statement, state)
    UNION ALL
    SELECT 17, row_number() OVER (), role_name, s.statement, '42501', NULL
    FROM unnest(ARRAY['portfolio_metrics', 'portfolio_deploy']) AS role_name,
      unnest(all_tables) AS table_name,
      LATERAL (VALUES
        (format('SELECT count(*) FROM %I', table_name)),
        (format('INSERT INTO %I DEFAULT VALUES', table_name))
      ) AS s(statement)
    UNION ALL
    SELECT 17, 100 + row_number() OVER (), 'portfolio_health', s.statement, '42501', NULL
    FROM unnest(all_tables) AS table_name,
      LATERAL (VALUES
        (format('SELECT count(*) FROM %I', table_name)),
        (format('INSERT INTO %I DEFAULT VALUES', table_name))
      ) AS s(statement)
    WHERE table_name <> 'daily_job_runs'
    UNION ALL
    SELECT 17, 200 + row_number() OVER (), 'portfolio_health', s.statement, s.state, NULL
    FROM (VALUES
      ('SELECT count(*) >= 0 FROM (SELECT task, target_date, event, occurred_at, failure_reason FROM daily_job_runs) AS t', '00000'),
      ('SELECT * FROM daily_job_runs', '42501'),
      ('SELECT daily_job_run_id FROM daily_job_runs', '42501'),
      ('SELECT started_run_id FROM daily_job_runs', '42501'),
      ('SELECT job_version FROM daily_job_runs', '42501'),
      ('INSERT INTO daily_job_runs DEFAULT VALUES', '42501'),
      ('SELECT NOT has_any_column_privilege(''daily_job_runs'', ''UPDATE'')', '00000'),
      ('DELETE FROM daily_job_runs', '42501')
    ) AS s(statement, state)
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

echo "=== 日次の集計 制約・権限テスト ==="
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
if (( ng_count > 0 || ok_count != 18 )); then
  exit 1
fi
