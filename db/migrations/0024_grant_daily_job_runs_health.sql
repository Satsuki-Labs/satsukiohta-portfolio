-- 日次ヘルスチェックから、前日の実行結果と未取り込みの日を確認するために必要な 5 カラムだけの SELECT 権限を付与する。
GRANT SELECT (task, target_date, event, occurred_at, failure_reason) ON daily_job_runs TO portfolio_health;
