-- DB portfolio と基本ロールを作成する（何度実行しても同じ結果になる）。
-- 実行方法: postgres ロールで DB postgres に接続して実行する（BEGIN / COMMIT は書かない）。
--
-- - 認証は Unix ソケットの peer 認証のみとし、ロールにパスワードは付けない。
-- - ロールを追加するときは、このファイルと infra/server/postgres/pg_ident.conf の
--   両方に追記し、apply-postgres.sh と migrate.sh --roles を実行する。

DO $$
BEGIN
  -- すべてのテーブルの所有者（ログイン不可）
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'portfolio_owner') THEN
    CREATE ROLE portfolio_owner
      NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
  END IF;

  -- デプロイ処理用ロール
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'portfolio_deploy') THEN
    CREATE ROLE portfolio_deploy
      LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
  END IF;

  -- API 用ロール
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'portfolio_api') THEN
    CREATE ROLE portfolio_api
      LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
  END IF;

  -- 使用率の取得用ロール
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'portfolio_metrics') THEN
    CREATE ROLE portfolio_metrics
      LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
  END IF;

  -- 日次ジョブ用ロール
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'portfolio_daily') THEN
    CREATE ROLE portfolio_daily
      LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
  END IF;

  -- 日次ヘルスチェック用ロール
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'portfolio_health') THEN
    CREATE ROLE portfolio_health
      LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
  END IF;

  -- バックアップ用ロール
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'portfolio_backup') THEN
    CREATE ROLE portfolio_backup
      LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
  END IF;

  -- マイグレーション適用用ロール（SET ROLE portfolio_owner でのみテーブルを変更する）
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'portfolio_migrate') THEN
    CREATE ROLE portfolio_migrate
      LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
  END IF;
END
$$;

SELECT 'CREATE DATABASE portfolio OWNER portfolio_owner'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'portfolio') \gexec

REVOKE ALL ON DATABASE portfolio FROM PUBLIC;
GRANT CONNECT ON DATABASE portfolio TO portfolio_deploy, portfolio_api,
  portfolio_metrics, portfolio_daily, portfolio_health, portfolio_backup,
  portfolio_migrate;

-- pg_dump はすべてのテーブルを読むため、テーブルごとではなく定義済みロールで付与する。
GRANT pg_read_all_data TO portfolio_backup;

-- SET ROLE portfolio_owner を実行するまで、テーブルの権限を持たせない。
GRANT portfolio_owner TO portfolio_migrate WITH INHERIT FALSE, SET TRUE;
