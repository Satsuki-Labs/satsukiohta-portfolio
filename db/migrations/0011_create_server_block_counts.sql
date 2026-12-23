-- 本番のサーバーでブロックした数と、分類に使う 2 つの参照テーブル。
-- 1 行は、JST の 1 日の、防御レイヤーと宛先ポート区分の組み合わせ。ブロックのない組み合わせの行は作らない。
-- host_firewall は、カーネルログに記録された数。ログの出力にはレート制限があり、超えた分は数えられない。
-- mTLS とレート制限、ポートを持たないパケットの宛先ポート区分は not_applicable にする。
-- 参照テーブルに行を追加できるのは、オーナーロールだけ。
CREATE TABLE defense_layers (
  defense_layer text PRIMARY KEY,
  display_name text NOT NULL,
  retired_date date,
  display_as text,
  CONSTRAINT defense_layers_display_as_fkey
    FOREIGN KEY (display_as) REFERENCES defense_layers (defense_layer)
);

CREATE TABLE destination_port_groups (
  destination_port_group text PRIMARY KEY,
  display_name text NOT NULL,
  retired_date date,
  display_as text,
  CONSTRAINT destination_port_groups_display_as_fkey
    FOREIGN KEY (display_as) REFERENCES destination_port_groups (destination_port_group)
);

INSERT INTO defense_layers (defense_layer, display_name) VALUES
  ('host_firewall', 'サーバーのファイアウォール'),
  ('mtls', 'mTLS'),
  ('rate_limit', 'レート制限'),
  ('cloud_firewall', 'クラウドのファイアウォール');

INSERT INTO destination_port_groups (destination_port_group, display_name) VALUES
  ('22', '22（SSH）'),
  ('23', '23（Telnet）'),
  ('80', '80（HTTP）'),
  ('443', '443（HTTPS）'),
  ('3389', '3389（RDP）'),
  ('other', 'その他'),
  ('not_applicable', '該当しない');

CREATE TABLE server_block_counts (
  target_date date,
  defense_layer text,
  destination_port_group text,
  block_count integer NOT NULL,
  daily_job_run_id bigint NOT NULL,
  CONSTRAINT server_block_counts_pkey
    PRIMARY KEY (target_date, defense_layer, destination_port_group),
  CONSTRAINT server_block_counts_defense_layer_fkey
    FOREIGN KEY (defense_layer) REFERENCES defense_layers (defense_layer),
  CONSTRAINT server_block_counts_destination_port_group_fkey
    FOREIGN KEY (destination_port_group) REFERENCES destination_port_groups (destination_port_group),
  CONSTRAINT server_block_counts_port_group_check
    CHECK (defense_layer NOT IN ('mtls', 'rate_limit') OR destination_port_group = 'not_applicable'),
  CONSTRAINT server_block_counts_block_count_check CHECK (block_count > 0),
  CONSTRAINT server_block_counts_daily_job_run_fkey
    FOREIGN KEY (daily_job_run_id, target_date)
    REFERENCES daily_job_runs (daily_job_run_id, target_date)
);

GRANT INSERT ON server_block_counts TO portfolio_daily;
GRANT SELECT ON server_block_counts, defense_layers, destination_port_groups TO portfolio_api;
