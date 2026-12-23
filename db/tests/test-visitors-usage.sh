#!/usr/bin/env bash
# 使用率と訪問者数の制約と権限（15 項目）を、1 つのトランザクション内で検証して ROLLBACK するテスト。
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
    '使用率の取得用ロールは、計測値の行を追加でき、時刻は DB が分単位で設定する',
    '同じ分の 2 回目の使用率は追加できない（23505）',
    '使用率の取得用ロールは、時刻を自分で決められない（42501）',
    '使用率の範囲を外れた値と NaN は追加できない（4 つのカラムのそれぞれ。23514）',
    '使用率の取得用ロールは、行を参照できず、書き換えも削除もできない',
    '日次ジョブ用ロールは、使用率の行を参照でき削除もできるが、追加と書き換えはできない',
    'API は、使用率の行を参照できるが、追加も書き換えも削除もできない',
    'API は、訪問者数の行を追加、参照できる。0 人の日の行も追加できる',
    '同じ日の 2 回目の訪問者数は追加できず、ON CONFLICT (target_date) DO NOTHING なら最初の行が残る',
    '表示数より多い訪問者数と、負の訪問者数は追加できない（23514）',
    '数え始めの時刻が、JST で別の日の行は追加できない（JST の 0:00 ちょうどは追加でき、その 1 秒前は追加できない）',
    'API は、訪問者数の行を書き換えられず、削除もできない',
    '日次ヘルスチェック用ロールは、訪問者数の行を参照できるが、追加も書き換えも削除もできない',
    '使用率の取得用と日次ジョブ用のロールは、訪問者数の行を参照できず、追加もできない',
    '新しい 3 つのロールは、テーブルも一時テーブルも作れない'
  ];
  failures text[] := array_fill(NULL::text, ARRAY[15]);
  usage_insert constant text :=
    'INSERT INTO resource_usage_samples (cpu_percent, memory_percent, disk_percent, load_average) VALUES ';
  sample constant text := usage_insert || '(0, 50, 100, 99999.99)';
  sample_read constant text := $q$
    SELECT EXISTS (SELECT 1 FROM resource_usage_samples
      WHERE sampled_at = date_trunc('minute', now())
        AND (cpu_percent, memory_percent, disk_percent, load_average) = (0, 50, 100, 99999.99))
  $q$;
  sample_update constant text := 'UPDATE resource_usage_samples SET cpu_percent = 5';
  sample_delete constant text := 'DELETE FROM resource_usage_samples';
  visit_insert constant text := 'INSERT INTO visitor_counts VALUES ';
  visit constant text := visit_insert || $q$('2001-01-01', 7, 3, false, '2001-01-01 12:00+09')$q$;
  visit_read constant text := $q$
    SELECT EXISTS (SELECT 1 FROM visitor_counts
      WHERE target_date = '2001-01-01' AND page_view_count = 7 AND visitor_count = 3
        AND NOT visitor_limit_exceeded AND counting_started_at = '2001-01-01 12:00+09')
  $q$;
  visit_update constant text := 'UPDATE visitor_counts SET visitor_count = 1';
  visit_delete constant text := 'DELETE FROM visitor_counts';
  r record;
  actual_state text;
  actual_constraint text;
  matched boolean;
  i integer;
BEGIN
  -- 検証用 DB に前回の計測値があっても、同じ分や日付の行と衝突しないようにする。
  DELETE FROM resource_usage_samples WHERE sampled_at = date_trunc('minute', now());
  DELETE FROM visitor_counts WHERE target_date BETWEEN '2001-01-01' AND '2001-01-04';

  -- 同じ項目の文を順に実行する。成功を期待する SELECT は真偽値を 1 つ返す。
  FOR r IN
    SELECT * FROM (VALUES
      (1, 1, 'portfolio_metrics', sample, '00000', NULL),
      (1, 2, 'postgres', sample_read, '00000', NULL),
      (2, 1, 'portfolio_metrics', sample, '23505', 'resource_usage_samples_pkey'),
      (3, 1, 'portfolio_metrics',
        'INSERT INTO resource_usage_samples VALUES (now(), 1, 2, 3, 4)', '42501', NULL),

      (4, 1, 'portfolio_metrics', usage_insert || '(-0.01, 0, 0, 0)', '23514', 'resource_usage_samples_cpu_percent_check'),
      (4, 2, 'portfolio_metrics', usage_insert || '(100.01, 0, 0, 0)', '23514', 'resource_usage_samples_cpu_percent_check'),
      (4, 3, 'portfolio_metrics', usage_insert || '(''NaN'', 0, 0, 0)', '23514', 'resource_usage_samples_cpu_percent_check'),
      (4, 4, 'portfolio_metrics', usage_insert || '(0, -0.01, 0, 0)', '23514', 'resource_usage_samples_memory_percent_check'),
      (4, 5, 'portfolio_metrics', usage_insert || '(0, 100.01, 0, 0)', '23514', 'resource_usage_samples_memory_percent_check'),
      (4, 6, 'portfolio_metrics', usage_insert || '(0, ''NaN'', 0, 0)', '23514', 'resource_usage_samples_memory_percent_check'),
      (4, 7, 'portfolio_metrics', usage_insert || '(0, 0, -0.01, 0)', '23514', 'resource_usage_samples_disk_percent_check'),
      (4, 8, 'portfolio_metrics', usage_insert || '(0, 0, 100.01, 0)', '23514', 'resource_usage_samples_disk_percent_check'),
      (4, 9, 'portfolio_metrics', usage_insert || '(0, 0, ''NaN'', 0)', '23514', 'resource_usage_samples_disk_percent_check'),
      (4, 10, 'portfolio_metrics', usage_insert || '(0, 0, 0, -0.01)', '23514', 'resource_usage_samples_load_average_check'),
      (4, 11, 'portfolio_metrics', usage_insert || '(0, 0, 0, ''NaN'')', '23514', 'resource_usage_samples_load_average_check'),

      (5, 1, 'portfolio_metrics', 'SELECT * FROM resource_usage_samples', '42501', NULL),
      (5, 2, 'portfolio_metrics', sample_update, '42501', NULL),
      (5, 3, 'portfolio_metrics', sample_delete, '42501', NULL),

      (6, 1, 'portfolio_daily', sample_read, '00000', NULL),
      (6, 2, 'portfolio_daily', sample, '42501', NULL),
      (6, 3, 'portfolio_daily', sample_update, '42501', NULL),
      (6, 4, 'portfolio_daily', sample_delete || $q$ WHERE sampled_at = date_trunc('minute', now()) RETURNING true$q$, '00000', NULL),
      (6, 5, 'portfolio_metrics', sample, '00000', NULL),

      (7, 1, 'portfolio_api', sample_read, '00000', NULL),
      (7, 2, 'portfolio_api', sample, '42501', NULL),
      (7, 3, 'portfolio_api', sample_update, '42501', NULL),
      (7, 4, 'portfolio_api', sample_delete, '42501', NULL),

      (8, 1, 'portfolio_api', visit, '00000', NULL),
      (8, 2, 'portfolio_api', visit_read, '00000', NULL),
      (8, 3, 'portfolio_api', visit_insert ||
        $q$('2001-01-02', 0, 0, false, '2001-01-02 09:00+09') RETURNING visitor_count = 0 AND page_view_count = 0$q$, '00000', NULL),

      (9, 1, 'portfolio_api', visit, '23505', 'visitor_counts_pkey'),
      (9, 2, 'portfolio_api', visit_insert ||
        $q$('2001-01-01', 9, 4, true, '2001-01-01 13:00+09') ON CONFLICT (target_date) DO NOTHING$q$, '00000', NULL),
      (9, 3, 'portfolio_api', visit_read, '00000', NULL),

      (10, 1, 'portfolio_api', visit_insert || $q$('2001-01-03', 1, 2, false, '2001-01-03 12:00+09')$q$,
        '23514', 'visitor_counts_page_view_count_check'),
      (10, 2, 'portfolio_api', visit_insert || $q$('2001-01-03', 0, -1, false, '2001-01-03 12:00+09')$q$,
        '23514', 'visitor_counts_visitor_count_check'),

      (11, 1, 'portfolio_api', visit_insert || $q$('2001-01-04', 1, 1, false, '2001-01-03 14:59:59+00')$q$,
        '23514', 'visitor_counts_counting_started_at_check'),
      (11, 2, 'portfolio_api', visit_insert || $q$('2001-01-04', 1, 1, false, '2001-01-03 15:00:00+00')$q$, '00000', NULL),

      (12, 1, 'portfolio_api', visit_update, '42501', NULL),
      (12, 2, 'portfolio_api', visit_delete, '42501', NULL),

      (13, 1, 'portfolio_health', visit_read, '00000', NULL),
      (13, 2, 'portfolio_health', visit, '42501', NULL),
      (13, 3, 'portfolio_health', visit_update, '42501', NULL),
      (13, 4, 'portfolio_health', visit_delete, '42501', NULL),

      (14, 1, 'portfolio_metrics', 'SELECT * FROM visitor_counts', '42501', NULL),
      (14, 2, 'portfolio_metrics', visit, '42501', NULL),
      (14, 3, 'portfolio_daily', 'SELECT * FROM visitor_counts', '42501', NULL),
      (14, 4, 'portfolio_daily', visit, '42501', NULL),

      (15, 1, 'portfolio_metrics', 'CREATE TABLE public.test_metrics (id int)', '42501', NULL),
      (15, 2, 'portfolio_metrics', 'CREATE TEMP TABLE temp_metrics (id int)', '42501', NULL),
      (15, 3, 'portfolio_daily', 'CREATE TABLE public.test_daily (id int)', '42501', NULL),
      (15, 4, 'portfolio_daily', 'CREATE TEMP TABLE temp_daily (id int)', '42501', NULL),
      (15, 5, 'portfolio_health', 'CREATE TABLE public.test_health (id int)', '42501', NULL),
      (15, 6, 'portfolio_health', 'CREATE TEMP TABLE temp_health (id int)', '42501', NULL)
    ) AS cases(test_no, step_no, role_name, stmt, expected_state, expected_constraint)
    ORDER BY test_no, step_no
  LOOP
    EXECUTE format('SET LOCAL ROLE %I', r.role_name);
    actual_state := '00000';
    actual_constraint := NULL;
    matched := true;
    BEGIN
      IF r.expected_state = '00000' AND (ltrim(r.stmt, E' \n') LIKE 'SELECT%' OR r.stmt LIKE '% RETURNING %') THEN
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
        format('%s-%s %s 期待=%s %s 実際=%s %s 値の一致=%s', r.test_no, r.step_no,
          r.role_name, r.expected_state, r.expected_constraint, actual_state, actual_constraint, matched));
    END IF;
  END LOOP;

  -- 一時テーブルの作成権限を検証してから結果を格納する。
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

echo "=== 使用率と訪問者数 制約・権限テスト ==="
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
if (( ng_count > 0 || ok_count != 15 )); then
  exit 1
fi
