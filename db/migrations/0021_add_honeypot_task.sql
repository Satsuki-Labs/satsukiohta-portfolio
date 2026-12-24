-- ハニーポットの取り込みを日次ジョブの履歴に追加する。
ALTER TABLE daily_job_runs
  DROP CONSTRAINT daily_job_runs_task_check,
  ADD CONSTRAINT daily_job_runs_task_check
    CHECK (task IN ('resource_usage', 'nginx_access_log', 'kernel_log', 'uptimerobot',
      'cloudflare_http_requests', 'cloudflare_firewall_events', 'honeypot'));
