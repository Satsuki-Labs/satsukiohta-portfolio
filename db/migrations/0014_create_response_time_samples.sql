-- UptimeRobot が約 5 分ごとに計測した応答時間の生データ。30 日を過ぎ、確定値ができた日の分から削除する。
CREATE TABLE response_time_samples (
  sampled_at timestamptz PRIMARY KEY,
  response_time_ms integer NOT NULL,
  CONSTRAINT response_time_samples_response_time_ms_check CHECK (response_time_ms >= 0)
);

GRANT SELECT, INSERT, DELETE ON response_time_samples TO portfolio_daily;
