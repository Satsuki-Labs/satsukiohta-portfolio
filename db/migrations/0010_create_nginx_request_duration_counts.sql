-- Nginx の処理時間ごとのリクエスト数（ヒストグラム）。1 行は、JST の 1 日の、処理時間の 1 つの区間。
-- duration_from_ms は区間の下限（ミリ秒）。下限以上、次の区間の下限未満を数え、10000 の区間に上限はない。
-- リクエストのない区間の行は作らない。

CREATE TABLE nginx_request_duration_counts (
    target_date date,
    duration_from_ms integer NOT NULL,
    request_count integer NOT NULL,
    daily_job_run_id bigint NOT NULL,
    CONSTRAINT nginx_request_duration_counts_pkey PRIMARY KEY (target_date, duration_from_ms),
    CONSTRAINT nginx_request_duration_counts_duration_from_ms_check
        CHECK (duration_from_ms IN (0, 5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000)),
    CONSTRAINT nginx_request_duration_counts_request_count_check CHECK (request_count > 0),
    CONSTRAINT nginx_request_duration_counts_daily_job_run_fkey
        FOREIGN KEY (daily_job_run_id, target_date)
        REFERENCES daily_job_runs (daily_job_run_id, target_date)
);

GRANT INSERT ON nginx_request_duration_counts TO portfolio_daily;
GRANT SELECT ON nginx_request_duration_counts TO portfolio_api;
