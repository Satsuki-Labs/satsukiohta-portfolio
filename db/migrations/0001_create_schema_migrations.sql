-- 適用済みのマイグレーション番号とファイル名を記録する表 schema_migrations を作成する。
-- 持ち主のロール（portfolio_owner）だけが読み書きし、処理用のロールには権限を与えない。

CREATE TABLE schema_migrations (
  migration_number integer PRIMARY KEY CHECK (migration_number > 0),
  file_name text NOT NULL,
  applied_at timestamptz NOT NULL DEFAULT now()
);
