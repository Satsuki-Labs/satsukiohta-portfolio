-- 外部からの死活監視の確定値。1 行は JST の 1 日。
-- 応答時間の生データが 1 件もない日は、件数を 0、平均と p95 を NULL にする。
-- 計測の間隔は数分ずれることがあるため、sample_count が expected_sample_count を超えても拒否しない。
CREATE TABLE daily_availability (
  target_date date PRIMARY KEY,
  downtime_seconds integer NOT NULL,
  response_time_ms_avg numeric(8, 2),
  response_time_ms_p95 numeric(8, 2),
  sample_count integer NOT NULL,
  expected_sample_count integer NOT NULL,
  daily_job_run_id bigint NOT NULL,
  CONSTRAINT daily_availability_downtime_seconds_check CHECK (downtime_seconds BETWEEN 0 AND 86400),
  CONSTRAINT daily_availability_response_time_ms_check
    CHECK (response_time_ms_avg BETWEEN 0 AND 999999.99 AND response_time_ms_p95 BETWEEN 0 AND 999999.99),
  CONSTRAINT daily_availability_sample_count_check CHECK (sample_count >= 0 AND expected_sample_count > 0),
  CONSTRAINT daily_availability_values_presence_check
    CHECK (num_nulls(response_time_ms_avg, response_time_ms_p95) = CASE WHEN sample_count = 0 THEN 2 ELSE 0 END),
  CONSTRAINT daily_availability_daily_job_run_fkey
    FOREIGN KEY (daily_job_run_id, target_date)
    REFERENCES daily_job_runs (daily_job_run_id, target_date)
);

GRANT SELECT, INSERT ON daily_availability TO portfolio_daily;
GRANT SELECT ON daily_availability TO portfolio_api;
