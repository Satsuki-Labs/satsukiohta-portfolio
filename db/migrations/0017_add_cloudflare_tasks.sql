-- 日次ジョブの履歴に、Cloudflare の統計の取り込みを記録できるようにする。取得元のデータセットごとに処理を分ける。
ALTER TABLE daily_job_runs
  DROP CONSTRAINT daily_job_runs_task_check,
  ADD CONSTRAINT daily_job_runs_task_check
    CHECK (task IN ('resource_usage', 'nginx_access_log', 'kernel_log', 'uptimerobot',
      'cloudflare_http_requests', 'cloudflare_firewall_events'));
