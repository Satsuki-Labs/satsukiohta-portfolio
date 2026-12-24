CREATE TABLE honeypot_network_types (
  network_type text PRIMARY KEY,
  display_name text NOT NULL,
  retired_date date,
  display_as text,
  CONSTRAINT honeypot_network_types_display_as_fkey
    FOREIGN KEY (display_as) REFERENCES honeypot_network_types (network_type)
);

CREATE TABLE honeypot_bot_families (
  bot_family text PRIMARY KEY,
  display_name text NOT NULL,
  retired_date date,
  display_as text,
  CONSTRAINT honeypot_bot_families_display_as_fkey
    FOREIGN KEY (display_as) REFERENCES honeypot_bot_families (bot_family)
);

CREATE TABLE honeypot_ssh_clients (
  ssh_client text PRIMARY KEY,
  display_name text NOT NULL,
  retired_date date,
  display_as text,
  CONSTRAINT honeypot_ssh_clients_display_as_fkey
    FOREIGN KEY (display_as) REFERENCES honeypot_ssh_clients (ssh_client)
);

CREATE TABLE honeypot_attack_types (
  attack_type text PRIMARY KEY,
  display_name text NOT NULL,
  retired_date date,
  display_as text,
  CONSTRAINT honeypot_attack_types_display_as_fkey
    FOREIGN KEY (display_as) REFERENCES honeypot_attack_types (attack_type)
);

CREATE TABLE honeypot_command_names (
  command_name text PRIMARY KEY,
  display_name text NOT NULL,
  retired_date date,
  display_as text,
  CONSTRAINT honeypot_command_names_display_as_fkey
    FOREIGN KEY (display_as) REFERENCES honeypot_command_names (command_name)
);

CREATE TABLE honeypot_days_seen_ranges (
  days_seen_range text PRIMARY KEY,
  display_name text NOT NULL,
  retired_date date,
  display_as text,
  CONSTRAINT honeypot_days_seen_ranges_display_as_fkey
    FOREIGN KEY (display_as) REFERENCES honeypot_days_seen_ranges (days_seen_range)
);

CREATE TABLE honeypot_session_count_ranges (
  session_count_range text PRIMARY KEY,
  display_name text NOT NULL,
  retired_date date,
  display_as text,
  CONSTRAINT honeypot_session_count_ranges_display_as_fkey
    FOREIGN KEY (display_as) REFERENCES honeypot_session_count_ranges (session_count_range)
);

CREATE TABLE honeypot_ruleset_versions (
  ruleset_version integer PRIMARY KEY,
  changed_date date NOT NULL,
  changed_categories text[] NOT NULL,
  description text NOT NULL,
  CONSTRAINT honeypot_ruleset_versions_version_check CHECK (ruleset_version >= 1),
  CONSTRAINT honeypot_ruleset_versions_categories_check CHECK (
    cardinality(changed_categories) > 0 AND
    changed_categories <@ ARRAY['attack_types', 'bot_families', 'ssh_clients', 'commands', 'network_types', 'source_ranges'])
);

INSERT INTO honeypot_attack_types (attack_type, display_name) VALUES
  ('connection_only', '接続しただけ'), ('login_only', 'ログインを試しただけ'), ('other', 'その他');
INSERT INTO honeypot_bot_families (bot_family, display_name) VALUES ('unknown', '不明');
INSERT INTO honeypot_ssh_clients (ssh_client, display_name) VALUES ('unknown', '不明'), ('other', 'その他');
INSERT INTO honeypot_network_types (network_type, display_name) VALUES ('unknown', '不明'), ('other', 'その他');
INSERT INTO honeypot_command_names (command_name, display_name) VALUES ('other', 'その他');

GRANT SELECT ON honeypot_network_types,
  honeypot_bot_families,
  honeypot_ssh_clients,
  honeypot_attack_types,
  honeypot_command_names,
  honeypot_days_seen_ranges,
  honeypot_session_count_ranges, honeypot_ruleset_versions TO portfolio_api;
