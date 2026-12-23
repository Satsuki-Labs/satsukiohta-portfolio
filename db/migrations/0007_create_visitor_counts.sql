-- 訪問者数のテーブル。1 行は JST の 1 日で、API が日付の変わった後に 1 回だけ追加する。
-- 一度書いた数を書き換えられないように、UPDATE と DELETE はどのロールにも付与しない。

CREATE TABLE visitor_counts (
    target_date date PRIMARY KEY,
    page_view_count integer NOT NULL,
    visitor_count integer NOT NULL,
    visitor_limit_exceeded boolean NOT NULL,
    counting_started_at timestamptz NOT NULL,
    CONSTRAINT visitor_counts_visitor_count_check CHECK (visitor_count >= 0),
    CONSTRAINT visitor_counts_page_view_count_check CHECK (page_view_count >= visitor_count),
    CONSTRAINT visitor_counts_counting_started_at_check
        CHECK ((counting_started_at AT TIME ZONE 'Asia/Tokyo')::date = target_date)
);

GRANT SELECT, INSERT ON visitor_counts TO portfolio_api;
GRANT SELECT ON visitor_counts TO portfolio_health;
