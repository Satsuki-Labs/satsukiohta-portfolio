-- 日次ジョブの履歴に、UptimeRobot の取り込みを記録できるようにする。
ALTER TABLE daily_job_runs
  DROP CONSTRAINT daily_job_runs_task_check,
  ADD CONSTRAINT daily_job_runs_task_check
    CHECK (task IN ('resource_usage', 'nginx_access_log', 'kernel_log', 'uptimerobot'));
