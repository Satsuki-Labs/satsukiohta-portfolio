-- 1 分ごとの使用率とロードアベレージを保存する。
-- 計測時刻は DB が設定するため、取得処理は計測値だけを追加できる。
-- 日次ジョブは集計と保存期間を過ぎた行の削除、API は表示のための参照だけを行う。
CREATE TABLE resource_usage_samples (
  sampled_at timestamptz PRIMARY KEY DEFAULT date_trunc('minute', now()),
  cpu_percent numeric(5, 2) NOT NULL,
  memory_percent numeric(5, 2) NOT NULL,
  disk_percent numeric(5, 2) NOT NULL,
  load_average numeric(7, 2) NOT NULL,
  CONSTRAINT resource_usage_samples_cpu_percent_check CHECK (cpu_percent BETWEEN 0 AND 100),
  CONSTRAINT resource_usage_samples_memory_percent_check CHECK (memory_percent BETWEEN 0 AND 100),
  CONSTRAINT resource_usage_samples_disk_percent_check CHECK (disk_percent BETWEEN 0 AND 100),
  CONSTRAINT resource_usage_samples_load_average_check CHECK (load_average BETWEEN 0 AND 99999.99)
);

GRANT INSERT (cpu_percent, memory_percent, disk_percent, load_average)
  ON resource_usage_samples TO portfolio_metrics;
GRANT SELECT, DELETE ON resource_usage_samples TO portfolio_daily;
GRANT SELECT ON resource_usage_samples TO portfolio_api;
