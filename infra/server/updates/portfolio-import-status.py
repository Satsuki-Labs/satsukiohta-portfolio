#!/usr/bin/env python3
"""日次ジョブ（portfolio-daily）の前日の実行結果と、手動での取り込みが必要な日を確認する。

portfolio-health.sh から root で /usr/bin/python3 -I により実行する。
標準ライブラリだけを使う。結果を <ok|warn|ng><TAB><説明> の 1 行で標準出力に出し、
判定できたら終了コードは 0。DB や設定ファイルは変更せず、エラーの本文は出力しない。
"""

import argparse
from datetime import date, datetime, timedelta, timezone
import json
import os
import re
import subprocess
import sys

DEFAULT_ENV_FILE = "/etc/portfolio/daily.env"
DEFAULT_PSQL = "psql"
JST = timezone(timedelta(hours=9), "JST")

TASKS = (
    ("uptimerobot", "UPTIMEROBOT_START_DATE", 30),
    ("resource_usage", "RESOURCE_USAGE_START_DATE", 30),
    ("kernel_log", "KERNEL_LOG_START_DATE", 30),
    ("nginx_access_log", "NGINX_LOG_START_DATE", 27),
    ("cloudflare_http_requests", "CLOUDFLARE_HTTP_REQUESTS_START_DATE", 30),
    ("cloudflare_firewall_events", "CLOUDFLARE_FIREWALL_EVENTS_START_DATE", 30),
    ("honeypot", "HONEYPOT_START_DATE", 30),
)

KEY_RE = re.compile(r"^[A-Z0-9_]+$")
DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
POS_INT_RE = re.compile(r"^[0-9]+$")
REASON_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")

PSQL_TIMEOUT = 15
MAX_SHOWN_ITEMS = 3
MAX_DESC_CHARS = 250


class ConfigError(Exception):
    """daily.env を読めない、または形式が違う。"""


class DBError(Exception):
    """DB に接続できない、権限がない、または応答が想定と違う。"""


def parse_strict_date(value):
    if not isinstance(value, str) or not DATE_RE.fullmatch(value):
        raise ConfigError("invalid date")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ConfigError("invalid date") from None


def load_config(env_file):
    """daily.env をシェルとして実行せずに読み、(有効な処理の dict, mtime) を返す。"""
    try:
        with open(env_file, encoding="utf-8") as file:
            mtime = os.fstat(file.fileno()).st_mtime
            text = file.read()
    except (OSError, UnicodeDecodeError):
        raise ConfigError("cannot read") from None

    values = {}
    for raw_line in text.splitlines():
        line = raw_line.rstrip("\r")
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in line:
            raise ConfigError("missing equals")
        key, value = line.split("=", 1)
        if not KEY_RE.fullmatch(key):
            raise ConfigError("invalid key")
        values[key] = value

    enabled = {}
    monitor_id = values.get("UPTIMEROBOT_MONITOR_ID")
    if monitor_id is None:
        raise ConfigError("missing UPTIMEROBOT_MONITOR_ID")
    if monitor_id != "none":
        if not POS_INT_RE.fullmatch(monitor_id) or int(monitor_id) == 0:
            raise ConfigError("invalid UPTIMEROBOT_MONITOR_ID")
        start_val = values.get("UPTIMEROBOT_START_DATE")
        if start_val is None or start_val == "none":
            raise ConfigError("invalid UPTIMEROBOT_START_DATE")
        enabled["uptimerobot"] = (parse_strict_date(start_val), 30)

    for task, env_key, limit_days in TASKS[1:]:
        start_val = values.get(env_key)
        if start_val is None:
            raise ConfigError(f"missing {env_key}")
        if start_val == "none":
            continue
        enabled[task] = (parse_strict_date(start_val), limit_days)

    return enabled, mtime


def build_sql(enabled, now_epoch):
    """検証済みの処理名・開始日だけを使った 1 回分の照会 SQL を組み立てる。"""
    min_start = min(start for start, _ in enabled.values())
    min_start_str = min_start.isoformat()
    task_literals = ", ".join(f"'{task}'" for task in TASKS_ORDER if task in enabled)
    if now_epoch is None:
        now_expr = "CURRENT_TIMESTAMP"
    else:
        now_expr = f"to_timestamp({float(now_epoch)!r})"

    return f"""WITH params AS (
  SELECT {now_expr} AS ref_now,
         ({now_expr} AT TIME ZONE 'Asia/Tokyo')::date AS today
),
bounds AS (
  SELECT ref_now,
         today,
         (today::timestamp AT TIME ZONE 'Asia/Tokyo') AS today_start,
         today - 2 AS max_date
  FROM params
),
scoped AS (
  SELECT r.task, r.target_date, r.event, r.occurred_at, r.failure_reason, b.today_start
  FROM daily_job_runs r, bounds b
  WHERE r.target_date >= GREATEST(DATE '{min_start_str}', b.today - {max(limit for _, _, limit in TASKS)})
    AND r.target_date <= b.max_date
    AND r.task IN ({task_literals})
    AND r.occurred_at <= b.ref_now
),
latest_before AS (
  SELECT DISTINCT ON (task, target_date)
    task, target_date, event, failure_reason
  FROM scoped
  WHERE occurred_at < today_start
  ORDER BY task, target_date, occurred_at DESC,
    CASE WHEN event = 'started' THEN 0 ELSE 1 END DESC
),
rows_agg AS (
  SELECT
    s.task,
    s.target_date,
    bool_or(s.occurred_at < s.today_start) AS any_before,
    bool_or(s.occurred_at < s.today_start AND s.event = 'succeeded') AS ok_before,
    bool_or(s.event = 'succeeded') AS ok_now,
    lb.event AS last_event,
    lb.failure_reason AS last_reason
  FROM scoped s
  LEFT JOIN latest_before lb
    ON lb.task = s.task AND lb.target_date = s.target_date
  GROUP BY s.task, s.target_date, lb.event, lb.failure_reason
)
SELECT json_build_object(
  'today', to_char((SELECT today FROM bounds), 'YYYY-MM-DD'),
  'rows', COALESCE(
    (SELECT json_agg(json_build_object(
      'task', task,
      'target_date', to_char(target_date, 'YYYY-MM-DD'),
      'any_before', any_before,
      'ok_before', ok_before,
      'ok_now', ok_now,
      'last_event', last_event,
      'last_reason', last_reason
    )) FROM rows_agg),
    '[]'::json
  )
)::text;
"""


TASKS_ORDER = tuple(task for task, _, _ in TASKS)


def query_db(psql_cmd, enabled, now_epoch):
    """psql を 1 回だけ呼び、(today, {(task, target_date): row}) を返す。"""
    sql = build_sql(enabled, now_epoch)
    env = os.environ.copy()
    env["PGCONNECT_TIMEOUT"] = "5"
    env["PGOPTIONS"] = "-c statement_timeout=5000"
    cmd = [
        psql_cmd, "-X", "-w", "-At", "-v", "ON_ERROR_STOP=1",
        "-h", "/var/run/postgresql", "-U", "portfolio_health", "-d", "portfolio",
    ]
    try:
        result = subprocess.run(
            cmd,
            input=sql,
            capture_output=True,
            encoding="utf-8",
            env=env,
            timeout=PSQL_TIMEOUT,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        raise DBError("psql failed") from None

    if result.returncode != 0:
        raise DBError("psql exit nonzero")

    output = result.stdout.strip()
    if not output or "\n" in output:
        raise DBError("unexpected output")

    try:
        data = json.loads(output)
    except (ValueError, RecursionError):
        raise DBError("invalid json") from None

    if not isinstance(data, dict):
        raise DBError("invalid root")
    today_raw = data.get("today")
    if not isinstance(today_raw, str) or not DATE_RE.fullmatch(today_raw):
        raise DBError("invalid today")
    try:
        today = date.fromisoformat(today_raw)
    except ValueError:
        raise DBError("invalid today") from None

    raw_rows = data.get("rows")
    if not isinstance(raw_rows, list):
        raise DBError("invalid rows")

    rows = {}
    for item in raw_rows:
        if not isinstance(item, dict):
            raise DBError("invalid row")
        task = item.get("task")
        target_raw = item.get("target_date")
        if task not in enabled or not isinstance(target_raw, str) or not DATE_RE.fullmatch(target_raw):
            raise DBError("invalid row key")
        try:
            target = date.fromisoformat(target_raw)
        except ValueError:
            raise DBError("invalid target_date") from None
        for key in ("any_before", "ok_before", "ok_now"):
            if not isinstance(item.get(key), bool):
                raise DBError(f"invalid {key}")
        last_event = item.get("last_event")
        last_reason = item.get("last_reason")
        if last_event not in (None, "started", "succeeded", "failed"):
            raise DBError("invalid last_event")
        if last_reason is not None and not isinstance(last_reason, str):
            raise DBError("invalid last_reason")
        rows[(task, target)] = {
            "any_before": item["any_before"],
            "ok_before": item["ok_before"],
            "ok_now": item["ok_now"],
            "last_event": last_event,
            "last_reason": last_reason,
        }

    return today, rows


def failure_reason(row):
    if row is None or not row["any_before"]:
        return "no_record"
    if row["last_event"] == "failed":
        reason = row["last_reason"] or ""
        return reason if REASON_RE.fullmatch(reason) else "failed"
    if row["last_event"] == "started":
        return "interrupted"
    return "no_record"


def format_list(entries):
    shown = entries[:MAX_SHOWN_ITEMS]
    rest = len(entries) - len(shown)
    text = "、".join(shown)
    if rest > 0:
        text += f" ほか {rest} 件"
    return text


def truncate_description(text):
    if len(text) <= MAX_DESC_CHARS:
        return text
    return text[: MAX_DESC_CHARS - 1] + "…"


def evaluate(args):
    try:
        enabled, env_mtime = load_config(args.env_file)
    except ConfigError:
        return "ng", "設定（daily.env）を読めない"

    if not enabled:
        return "ok", "すべての取り込みを設定で止めている"

    try:
        today, rows = query_db(args.psql, enabled, args.now)
    except DBError:
        return "ng", "DB から実行履歴を読み取れない"

    max_target = today - timedelta(days=2)
    recent_start = today - timedelta(days=8)
    manual_end = today - timedelta(days=9)

    active_tasks = {task: spec for task, spec in enabled.items() if spec[0] <= max_target}
    if not active_tasks:
        return "ok", "対象の日はまだない"

    yesterday_10 = datetime(
        today.year, today.month, today.day, 10, 0, 0, tzinfo=JST
    ) - timedelta(days=1)
    config_changed = env_mtime >= yesterday_10.timestamp()

    ng_parts = []
    warn_parts = []

    if not config_changed:
        has_d2_record = any(
            (row := rows.get((task, max_target))) is not None and row["any_before"]
            for task in active_tasks
        )
        if not has_d2_record:
            ng_parts.append("前日に、日次ジョブが取り込みを始めた記録がない")

    has_no_record = False
    manual_items = []
    for task, (start, limit_days) in active_tasks.items():
        if start > manual_end:
            continue
        cur = max(start, today - timedelta(days=limit_days))
        while cur <= manual_end:
            row = rows.get((task, cur))
            if row is None or not row["ok_now"]:
                reason = failure_reason(row)
                if reason == "no_record" and config_changed:
                    has_no_record = True
                else:
                    remaining = limit_days - (today - cur).days
                    manual_items.append((cur, task, remaining))
            cur += timedelta(days=1)

    if manual_items:
        manual_items.sort(key=lambda item: (item[0], item[1]))
        min_remaining = min(item[2] for item in manual_items)
        entries = [f"{task} {d.isoformat()}" for d, task, _ in manual_items]
        ng_parts.append(
            f"手動での取り込みが必要な日が {len(manual_items)} 件（最も早い期限まで残り {min_remaining} 日。{format_list(entries)}）"
        )

    warn_items = []
    for task, (start, _) in active_tasks.items():
        cur = max(start, recent_start)
        while cur <= max_target:
            row = rows.get((task, cur))
            if row is None or not row["ok_before"]:
                reason = failure_reason(row)
                if reason == "no_record" and config_changed:
                    has_no_record = True
                else:
                    warn_items.append((cur, task, reason))
            cur += timedelta(days=1)

    if warn_items:
        warn_items.sort(key=lambda item: (item[0], item[1]))
        entries = [f"{task} {d.isoformat()} {reason}" for d, task, reason in warn_items]
        warn_parts.append(f"{len(warn_items)} 件を前日の実行で取り込めなかった（{format_list(entries)}）")

    if ng_parts:
        return "ng", truncate_description("。".join(ng_parts + warn_parts))
    if warn_parts:
        return "warn", truncate_description("。".join(warn_parts))
    if config_changed and has_no_record:
        return "warn", "設定が変わった後の結果がまだそろっていない"
    return "ok", "前日の実行で、対象の日をすべて取り込んだ"


def parse_args():
    parser = argparse.ArgumentParser(description="日次ジョブの前日の実行結果と未取り込み日を確認する")
    # 次の引数は、テストで差し替えるためのもの。
    parser.add_argument("--env-file", default=DEFAULT_ENV_FILE)
    parser.add_argument("--psql", default=DEFAULT_PSQL)
    parser.add_argument("--now", type=float, help="今の時刻（UNIX 時間）")
    return parser.parse_args()


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    args = parse_args()
    level, description = evaluate(args)
    print(f"{level}\t{description}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
