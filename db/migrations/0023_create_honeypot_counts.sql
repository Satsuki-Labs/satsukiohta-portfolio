CREATE TABLE honeypot_session_counts (
  target_date date,
  country text,
  network_type text,
  bot_family text,
  ssh_client text,
  login_succeeded boolean,
  attack_type_count smallint,
  session_count integer NOT NULL,
  daily_job_run_id bigint NOT NULL,
  CONSTRAINT honeypot_session_counts_pkey
    PRIMARY KEY (target_date, country, network_type, bot_family, ssh_client, login_succeeded, attack_type_count),
  CONSTRAINT honeypot_session_counts_country_fkey
    FOREIGN KEY (country) REFERENCES countries (country),
  CONSTRAINT honeypot_session_counts_network_type_fkey
    FOREIGN KEY (network_type) REFERENCES honeypot_network_types (network_type),
  CONSTRAINT honeypot_session_counts_bot_family_fkey
    FOREIGN KEY (bot_family) REFERENCES honeypot_bot_families (bot_family),
  CONSTRAINT honeypot_session_counts_ssh_client_fkey
    FOREIGN KEY (ssh_client) REFERENCES honeypot_ssh_clients (ssh_client),
  CONSTRAINT honeypot_session_counts_attack_type_count_check CHECK (attack_type_count > 0),
  CONSTRAINT honeypot_session_counts_session_count_check CHECK (session_count > 0),
  CONSTRAINT honeypot_session_counts_daily_job_run_fkey
    FOREIGN KEY (daily_job_run_id, target_date)
    REFERENCES daily_job_runs (daily_job_run_id, target_date)
);

CREATE TABLE honeypot_hourly_session_counts (
  target_date date,
  hour smallint,
  session_count integer NOT NULL,
  daily_job_run_id bigint NOT NULL,
  CONSTRAINT honeypot_hourly_session_counts_pkey
    PRIMARY KEY (target_date, hour),
  CONSTRAINT honeypot_hourly_session_counts_hour_check CHECK (hour BETWEEN 0 AND 23),
  CONSTRAINT honeypot_hourly_session_counts_session_count_check CHECK (session_count > 0),
  CONSTRAINT honeypot_hourly_session_counts_daily_job_run_fkey
    FOREIGN KEY (daily_job_run_id, target_date)
    REFERENCES daily_job_runs (daily_job_run_id, target_date)
);

CREATE TABLE honeypot_attack_type_counts (
  target_date date,
  attack_type text,
  session_count integer NOT NULL,
  daily_job_run_id bigint NOT NULL,
  CONSTRAINT honeypot_attack_type_counts_pkey
    PRIMARY KEY (target_date, attack_type),
  CONSTRAINT honeypot_attack_type_counts_attack_type_fkey
    FOREIGN KEY (attack_type) REFERENCES honeypot_attack_types (attack_type),
  CONSTRAINT honeypot_attack_type_counts_session_count_check CHECK (session_count > 0),
  CONSTRAINT honeypot_attack_type_counts_daily_job_run_fkey
    FOREIGN KEY (daily_job_run_id, target_date)
    REFERENCES daily_job_runs (daily_job_run_id, target_date)
);

CREATE TABLE honeypot_attack_type_pair_counts (
  target_date date,
  attack_type_a text,
  attack_type_b text,
  session_count integer NOT NULL,
  daily_job_run_id bigint NOT NULL,
  CONSTRAINT honeypot_attack_type_pair_counts_pkey
    PRIMARY KEY (target_date, attack_type_a, attack_type_b),
  CONSTRAINT honeypot_attack_type_pair_counts_attack_type_a_fkey
    FOREIGN KEY (attack_type_a) REFERENCES honeypot_attack_types (attack_type),
  CONSTRAINT honeypot_attack_type_pair_counts_attack_type_b_fkey
    FOREIGN KEY (attack_type_b) REFERENCES honeypot_attack_types (attack_type),
  CONSTRAINT honeypot_attack_type_pair_counts_session_count_check CHECK (session_count > 0),
  CONSTRAINT honeypot_attack_type_pair_counts_order_check CHECK (attack_type_a COLLATE "C" < attack_type_b COLLATE "C"),
  CONSTRAINT honeypot_attack_type_pair_counts_daily_job_run_fkey
    FOREIGN KEY (daily_job_run_id, target_date)
    REFERENCES daily_job_runs (daily_job_run_id, target_date)
);

CREATE TABLE honeypot_command_counts (
  target_date date,
  command_name text,
  command_count integer NOT NULL,
  daily_job_run_id bigint NOT NULL,
  CONSTRAINT honeypot_command_counts_pkey
    PRIMARY KEY (target_date, command_name),
  CONSTRAINT honeypot_command_counts_command_name_fkey
    FOREIGN KEY (command_name) REFERENCES honeypot_command_names (command_name),
  CONSTRAINT honeypot_command_counts_command_count_check CHECK (command_count > 0),
  CONSTRAINT honeypot_command_counts_daily_job_run_fkey
    FOREIGN KEY (daily_job_run_id, target_date)
    REFERENCES daily_job_runs (daily_job_run_id, target_date)
);

CREATE TABLE honeypot_source_counts (
  target_date date,
  days_seen_range text,
  session_count_range text,
  source_count integer NOT NULL,
  daily_job_run_id bigint NOT NULL,
  CONSTRAINT honeypot_source_counts_pkey
    PRIMARY KEY (target_date, days_seen_range, session_count_range),
  CONSTRAINT honeypot_source_counts_days_seen_range_fkey
    FOREIGN KEY (days_seen_range) REFERENCES honeypot_days_seen_ranges (days_seen_range),
  CONSTRAINT honeypot_source_counts_session_count_range_fkey
    FOREIGN KEY (session_count_range) REFERENCES honeypot_session_count_ranges (session_count_range),
  CONSTRAINT honeypot_source_counts_source_count_check CHECK (source_count > 0),
  CONSTRAINT honeypot_source_counts_daily_job_run_fkey
    FOREIGN KEY (daily_job_run_id, target_date)
    REFERENCES daily_job_runs (daily_job_run_id, target_date)
);

CREATE TABLE honeypot_daily_summaries (
  target_date date,
  accepting_seconds integer NOT NULL,
  login_failure_count integer NOT NULL,
  ruleset_version integer NOT NULL,
  daily_job_run_id bigint NOT NULL,
  CONSTRAINT honeypot_daily_summaries_pkey
    PRIMARY KEY (target_date),
  CONSTRAINT honeypot_daily_summaries_accepting_seconds_check CHECK (accepting_seconds BETWEEN 0 AND 86400),
  CONSTRAINT honeypot_daily_summaries_login_failure_count_check CHECK (login_failure_count >= 0),
  CONSTRAINT honeypot_daily_summaries_ruleset_version_fkey
    FOREIGN KEY (ruleset_version) REFERENCES honeypot_ruleset_versions (ruleset_version),
  CONSTRAINT honeypot_daily_summaries_daily_job_run_fkey
    FOREIGN KEY (daily_job_run_id, target_date)
    REFERENCES daily_job_runs (daily_job_run_id, target_date)
);

GRANT INSERT ON honeypot_session_counts,
  honeypot_hourly_session_counts,
  honeypot_attack_type_counts,
  honeypot_attack_type_pair_counts,
  honeypot_command_counts,
  honeypot_source_counts,
  honeypot_daily_summaries TO portfolio_daily;
GRANT SELECT ON honeypot_session_counts,
  honeypot_hourly_session_counts,
  honeypot_attack_type_counts,
  honeypot_attack_type_pair_counts,
  honeypot_command_counts,
  honeypot_source_counts,
  honeypot_daily_summaries TO portfolio_api;
