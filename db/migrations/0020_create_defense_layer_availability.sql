-- 防御レイヤーごとの、ブロック数の取得可否期間。1 行は、防御レイヤー、取得できるか、当てはまり始める日。
-- その日に当てはまるのは、effective_date がその日以前の行のうち、最新の行。
-- 取得できるかどうかが変わるたびに行を追加する。取得できなかった日が、後から 0 件に見えないようにするため。
-- 行を追加できるのは、オーナーロールだけ。UPDATE と DELETE はどのロールにも付与しない。
CREATE TABLE defense_layer_availability (
  defense_layer text,
  effective_date date,
  is_available boolean NOT NULL,
  acquisition_method text,
  unavailable_reason text,
  CONSTRAINT defense_layer_availability_pkey PRIMARY KEY (defense_layer, effective_date),
  CONSTRAINT defense_layer_availability_defense_layer_fkey
    FOREIGN KEY (defense_layer) REFERENCES defense_layers (defense_layer),
  -- 取得できる行だけが取得する機能を、取得できない行だけが理由を持つ。
  CONSTRAINT defense_layer_availability_acquisition_method_check
    CHECK (is_available = (acquisition_method IS NOT NULL)),
  CONSTRAINT defense_layer_availability_unavailable_reason_check
    CHECK (is_available = (unavailable_reason IS NULL))
);

INSERT INTO defense_layer_availability
  (defense_layer, effective_date, is_available, acquisition_method, unavailable_reason) VALUES
  ('host_firewall', '2026-12-24', true, 'iptables のログ', NULL),
  ('mtls', '2026-12-24', true, 'Nginx のアクセスログ', NULL),
  ('rate_limit', '2026-12-24', true, 'Nginx のアクセスログ', NULL),
  ('cloud_firewall', '2026-12-24', false, NULL, 'ログの費用に上限がないため、取得していない');

GRANT SELECT ON defense_layer_availability TO portfolio_api;
