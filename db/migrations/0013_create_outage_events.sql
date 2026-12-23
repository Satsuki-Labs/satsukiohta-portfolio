-- UptimeRobot が記録したダウンと復旧。1 行は、ダウンか復旧の 1 回。
-- ダウンと復旧を別の行にし、復旧の行が、対になるダウンの行を参照する。後から UPDATE しなくて済むようにするため。

CREATE TABLE outage_events (
    outage_event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event text NOT NULL,
    occurred_at timestamptz NOT NULL,
    incident_id text,
    down_event_id bigint,
    daily_job_run_id bigint NOT NULL,

    CONSTRAINT outage_events_event_check CHECK (event IN ('down', 'recovered')),

    -- 同じインシデントを 2 回取り込まない。1 つのダウンに復旧は 1 つまで
    CONSTRAINT outage_events_incident_id_key UNIQUE (incident_id),
    CONSTRAINT outage_events_down_event_id_key UNIQUE (down_event_id),

    -- ダウンの行だけが incident_id を、復旧の行だけが down_event_id を持つ
    CONSTRAINT outage_events_incident_id_presence_check
        CHECK ((event = 'down') = (incident_id IS NOT NULL)),
    CONSTRAINT outage_events_down_event_id_presence_check
        CHECK ((event = 'recovered') = (down_event_id IS NOT NULL)),

    -- 復旧の行は、同じテーブルのダウンの行を参照する
    CONSTRAINT outage_events_down_event_fkey
        FOREIGN KEY (down_event_id) REFERENCES outage_events (outage_event_id),
    CONSTRAINT outage_events_daily_job_run_fkey
        FOREIGN KEY (daily_job_run_id) REFERENCES daily_job_runs (daily_job_run_id)
);

GRANT SELECT ON outage_events TO portfolio_daily, portfolio_api;
GRANT INSERT (event, occurred_at, incident_id, down_event_id, daily_job_run_id)
    ON outage_events TO portfolio_daily;
    