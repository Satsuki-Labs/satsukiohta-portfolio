-- デプロイの出来事を記録する表 deploys を、列と主キーだけの形で作成する。
-- 始まりと終わりを別の行として追記する構造とし、番号（deploy_id）と時刻（occurred_at）は DB が決める。

CREATE TABLE deploys (
  deploy_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  event text NOT NULL,
  occurred_at timestamptz NOT NULL DEFAULT now(),
  started_deploy_id bigint,
  previous_version text,
  new_version text
);
