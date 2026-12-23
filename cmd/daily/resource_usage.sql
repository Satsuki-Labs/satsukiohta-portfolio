-- 1 分ごとの使用率を JST の 1 日分にまとめ、確定値として 1 行保存する。
-- 生データが 1 件もない日も、件数が 0 で値が NULL の行を保存する。
-- $1: 対象日、$2: 対象日の 0:00、$3: 翌日の 0:00、$4: 日次ジョブの履歴の ID

INSERT INTO daily_resource_usage (
    target_date,
    cpu_percent_avg, cpu_percent_max, cpu_percent_p95,
    memory_percent_avg, memory_percent_max, memory_percent_p95,
    disk_percent_avg, disk_percent_max, disk_percent_p95,
    load_average_avg, load_average_max, load_average_p95,
    sample_count, expected_sample_count, daily_job_run_id
)
SELECT
    $1,
    avg(cpu_percent), max(cpu_percent), percentile_cont(0.95) WITHIN GROUP (ORDER BY cpu_percent),
    avg(memory_percent), max(memory_percent), percentile_cont(0.95) WITHIN GROUP (ORDER BY memory_percent),
    avg(disk_percent), max(disk_percent), percentile_cont(0.95) WITHIN GROUP (ORDER BY disk_percent),
    avg(load_average), max(load_average), percentile_cont(0.95) WITHIN GROUP (ORDER BY load_average),
    count(*), 1440, $4
FROM resource_usage_samples
WHERE sampled_at >= $2 AND sampled_at < $3;