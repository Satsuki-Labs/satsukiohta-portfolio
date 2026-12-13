-- deploys 表に対して、デプロイ処理と API のロールに必要な最小限の権限だけを付与する。
-- deploy_id と occurred_at には INSERT を与えない（番号と時刻は DB が決め、処理には決めさせない）。
-- UPDATE・DELETE・TRUNCATE はどのロールにも与えず、schema_migrations にも権限を与えない。

GRANT SELECT ON deploys TO portfolio_deploy, portfolio_api;
GRANT INSERT (event, started_deploy_id, previous_version, new_version) ON deploys TO portfolio_deploy;
