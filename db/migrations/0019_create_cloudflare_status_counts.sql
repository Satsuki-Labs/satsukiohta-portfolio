-- Cloudflare のステータスコード別の件数。1 行は、JST の 1 日の、1 つのステータスコード。
-- request_count は、サンプリングを補正した推定値。リクエストのないステータスコードの行は作らない。

CREATE TABLE cloudflare_status_counts (
    target_date date,
    status_code smallint,
    request_count integer NOT NULL,
    daily_job_run_id bigint NOT NULL,
    CONSTRAINT cloudflare_status_counts_pkey PRIMARY KEY (target_date, status_code),
    CONSTRAINT cloudflare_status_counts_status_code_check CHECK (status_code BETWEEN 0 AND 999),
    CONSTRAINT cloudflare_status_counts_request_count_check CHECK (request_count > 0),
    CONSTRAINT cloudflare_status_counts_daily_job_run_fkey
        FOREIGN KEY (daily_job_run_id, target_date)
        REFERENCES daily_job_runs (daily_job_run_id, target_date)
);

GRANT INSERT ON cloudflare_status_counts TO portfolio_daily;
GRANT SELECT ON cloudflare_status_counts TO portfolio_api;
