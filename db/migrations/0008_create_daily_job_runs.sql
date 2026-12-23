-- 日次ジョブの実行履歴。ログの取り込みと確定値の集計を、処理と対象の日ごとに記録する。
-- 開始と終了を別の行として追加し、「0 件だった日」と「取り込めなかった日」を成功の行の有無で区別する。
-- 対象の日は、JST で前日までに限る。1 日が終わる前に集計した値を、確定値として保存しないため。
-- ID と時刻は DB が決める。UPDATE と DELETE はどのロールにも付与しない。
CREATE TABLE daily_job_runs (
  daily_job_run_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  task text NOT NULL,
  target_date date NOT NULL,
  event text NOT NULL,
  occurred_at timestamptz NOT NULL DEFAULT now(),
  started_run_id bigint,
  job_version text,
  failure_reason text,
  CONSTRAINT daily_job_runs_task_check
    CHECK (task IN ('resource_usage', 'nginx_access_log', 'kernel_log')),
  CONSTRAINT daily_job_runs_event_check
    CHECK (event IN ('started', 'succeeded', 'failed')),
  CONSTRAINT daily_job_runs_target_date_check
    CHECK (target_date < (occurred_at AT TIME ZONE 'Asia/Tokyo')::date),
  CONSTRAINT daily_job_runs_started_run_id_key UNIQUE (started_run_id),
  -- 次の 2 つは、対象の日を取り違えた行を拒否する複合外部キーの参照先。
  CONSTRAINT daily_job_runs_run_date_key UNIQUE (daily_job_run_id, target_date),
  CONSTRAINT daily_job_runs_run_task_date_key UNIQUE (daily_job_run_id, task, target_date),
  CONSTRAINT daily_job_runs_started_run_fkey
    FOREIGN KEY (started_run_id, task, target_date)
    REFERENCES daily_job_runs (daily_job_run_id, task, target_date),
  CONSTRAINT daily_job_runs_started_link_check
    CHECK ((event = 'started') = (started_run_id IS NULL)),
  CONSTRAINT daily_job_runs_job_version_presence_check
    CHECK ((event = 'started') = (job_version IS NOT NULL)),
  CONSTRAINT daily_job_runs_failure_reason_presence_check
    CHECK ((event = 'failed') = (failure_reason IS NOT NULL)),
  CONSTRAINT daily_job_runs_job_version_format_check
    CHECK (job_version ~ '^[0-9a-f]{40}$'),
  CONSTRAINT daily_job_runs_failure_reason_format_check
    CHECK (failure_reason ~ '^[a-z][a-z0-9_]{0,62}$')
);

-- 同じ処理の同じ日は、1 回しか成功しない。
CREATE UNIQUE INDEX daily_job_runs_succeeded_key
  ON daily_job_runs (task, target_date) WHERE event = 'succeeded';

GRANT SELECT ON daily_job_runs TO portfolio_daily, portfolio_api;
GRANT INSERT (task, target_date, event, started_run_id, job_version, failure_reason)
  ON daily_job_runs TO portfolio_daily;
