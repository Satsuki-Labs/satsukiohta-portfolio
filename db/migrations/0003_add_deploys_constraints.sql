-- deploys 表に、出来事の種類・始まりと終わりの対応・版の形式を守る制約を追加する。
-- 1 つの始まりの行に対して終わりの行は 1 つまでとし、版は始まりの行にだけ 40 桁の小文字 16 進で持たせる。

ALTER TABLE deploys
  ADD CONSTRAINT deploys_event_check
    CHECK (event IN ('started', 'succeeded', 'failed', 'rolled_back')),
  ADD CONSTRAINT deploys_started_deploy_id_fkey
    FOREIGN KEY (started_deploy_id) REFERENCES deploys (deploy_id),
  ADD CONSTRAINT deploys_started_deploy_id_key
    UNIQUE (started_deploy_id),
  ADD CONSTRAINT deploys_started_link_check
    CHECK ((event = 'started') = (started_deploy_id IS NULL)),
  ADD CONSTRAINT deploys_new_version_presence_check
    CHECK ((event = 'started') = (new_version IS NOT NULL)),
  ADD CONSTRAINT deploys_previous_version_presence_check
    CHECK (event = 'started' OR previous_version IS NULL),
  ADD CONSTRAINT deploys_new_version_format_check
    CHECK (new_version ~ '^[0-9a-f]{40}$'),
  ADD CONSTRAINT deploys_previous_version_format_check
    CHECK (previous_version ~ '^[0-9a-f]{40}$');
