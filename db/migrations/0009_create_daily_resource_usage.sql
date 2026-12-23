-- 使用率とロードアベレージの確定値。1 行は JST の 1 日。
-- 生データが 1 件もない日も行を作り、件数を 0、値を NULL にする。
CREATE TABLE daily_resource_usage (
  target_date date PRIMARY KEY,
  cpu_percent_avg numeric(5, 2),
  cpu_percent_max numeric(5, 2),
  cpu_percent_p95 numeric(5, 2),
  memory_percent_avg numeric(5, 2),
  memory_percent_max numeric(5, 2),
  memory_percent_p95 numeric(5, 2),
  disk_percent_avg numeric(5, 2),
  disk_percent_max numeric(5, 2),
  disk_percent_p95 numeric(5, 2),
  load_average_avg numeric(7, 2),
  load_average_max numeric(7, 2),
  load_average_p95 numeric(7, 2),
  sample_count integer NOT NULL,
  expected_sample_count integer NOT NULL,
  daily_job_run_id bigint NOT NULL,
  CONSTRAINT daily_resource_usage_cpu_percent_check
    CHECK (cpu_percent_avg BETWEEN 0 AND 100 AND cpu_percent_max BETWEEN 0 AND 100
      AND cpu_percent_p95 BETWEEN 0 AND 100),
  CONSTRAINT daily_resource_usage_memory_percent_check
    CHECK (memory_percent_avg BETWEEN 0 AND 100 AND memory_percent_max BETWEEN 0 AND 100
      AND memory_percent_p95 BETWEEN 0 AND 100),
  CONSTRAINT daily_resource_usage_disk_percent_check
    CHECK (disk_percent_avg BETWEEN 0 AND 100 AND disk_percent_max BETWEEN 0 AND 100
      AND disk_percent_p95 BETWEEN 0 AND 100),
  CONSTRAINT daily_resource_usage_load_average_check
    CHECK (load_average_avg BETWEEN 0 AND 99999.99 AND load_average_max BETWEEN 0 AND 99999.99
      AND load_average_p95 BETWEEN 0 AND 99999.99),
  CONSTRAINT daily_resource_usage_sample_count_check
    CHECK (expected_sample_count > 0 AND sample_count BETWEEN 0 AND expected_sample_count),
  CONSTRAINT daily_resource_usage_values_presence_check
    CHECK (num_nulls(
      cpu_percent_avg, cpu_percent_max, cpu_percent_p95,
      memory_percent_avg, memory_percent_max, memory_percent_p95,
      disk_percent_avg, disk_percent_max, disk_percent_p95,
      load_average_avg, load_average_max, load_average_p95
    ) = CASE WHEN sample_count = 0 THEN 12 ELSE 0 END),
  -- 集計のときに、平均、最大、p95 のカラムを取り違えた行を拒否する。
  CONSTRAINT daily_resource_usage_values_order_check
    CHECK (cpu_percent_avg <= cpu_percent_max AND cpu_percent_p95 <= cpu_percent_max
      AND memory_percent_avg <= memory_percent_max AND memory_percent_p95 <= memory_percent_max
      AND disk_percent_avg <= disk_percent_max AND disk_percent_p95 <= disk_percent_max
      AND load_average_avg <= load_average_max AND load_average_p95 <= load_average_max),
  CONSTRAINT daily_resource_usage_daily_job_run_fkey
    FOREIGN KEY (daily_job_run_id, target_date)
    REFERENCES daily_job_runs (daily_job_run_id, target_date)
);

GRANT SELECT, INSERT ON daily_resource_usage TO portfolio_daily;
GRANT SELECT ON daily_resource_usage TO portfolio_api;
