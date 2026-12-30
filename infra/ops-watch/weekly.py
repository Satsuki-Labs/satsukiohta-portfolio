"""週次レポートの日次集計、レポート生成・送信、復旧済み Issue のクローズ処理。

標準ライブラリのみを使い、外部 API を呼ばない判定・集計・整形関数と、
Watch から呼び出される API 連携関数を分けて実装する。
"""

from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import re
from typing import Any
import unicodedata

from account_detect import (
    AccountLogPageLimitError,
    AccountLogPartialError,
    evaluate_cloudflare_logs,
    evaluate_gcp_logs,
    evaluate_tailscale_logs,
)
from issues import (
    JST,
    STATIC_ISSUE_KINDS,
    format_utc,
    parse_timestamp,
)
from prod_detect import (
    apply_deploy_results,
    build_prod_logs_filter,
    empty_prod_detect_state,
    evaluate_logs,
    validate_prod_detect_state,
    verify_deploy_on_github,
)

WEEKLY_START_CUTOFF_SECONDS = 60
WEEKLY_SEND_CUTOFF_SECONDS = 90
# 送信の処理を始めるのに要る残り時間。
WEEKLY_SEND_MIN_SECONDS = 15
# ハートビートの前に状態を読むのは、実行の開始からここまで。
WEEKLY_READ_CUTOFF_SECONDS = 100
WEEKLY_BUDGET_SECONDS = 25
WEEKLY_CALL_TIMEOUT_SECONDS = 10

DAY_COUNT_HOUR_JST = 5
REPORT_READY_HOUR_JST = 7
REPORT_READY_MINUTE_JST = 30
REPORT_FORCE_HOUR_JST = 9
REPORT_FORCE_MINUTE_JST = 30
REPORT_HEARTBEAT_HOLD_HOUR_JST = 12

LATE_SEND_DELAY = timedelta(hours=2)
INITIAL_LOOKBACK_DAYS = 14
MAX_RETRY_AGE_DAYS = 25
DAY_RETENTION_DAYS = 35
RETRY_INTERVAL = timedelta(hours=1)
PROD_DAY_GIVEUP_AGE = timedelta(hours=24)

LOG_PAGE_SIZE = 1000
LOG_MAX_PAGES_PER_RANGE = 2
MIN_LOG_SPLIT_DURATION = timedelta(minutes=1)
MAX_PULL_PAGES = 3
PULLS_PER_PAGE = 100
MAX_OPEN_ISSUES = 300
ISSUES_PER_PAGE = 100
CLOSE_PER_RUN_LIMIT = 5

SLACK_SECTION_LIMIT = 3000
SLACK_TOTAL_LIMIT = 3500
SLACK_LINE_LIMIT = 120
ISSUE_LIST_LIMIT = 10
WARN_LIST_LIMIT = 10
ACK_LIST_LIMIT = 5
EXPIRY_LIST_LIMIT = 10

OPS_WATCH_GAP_THRESHOLD = timedelta(hours=1)
EXPIRY_WARN_DAYS = 30
RECURRING_OUTAGE_THRESHOLD = 3
ISSUE_CLOSE_AFTER = timedelta(hours=24)
RECORD_TARGET_DAYS = 14

ALL_WEEKLY_SOURCES = (
    "prod",
    "prod_status",
    "gcp_admin",
    "gcp_prod",
    "gcp_billing",
    "cloudflare",
    "tailscale",
    "guard_log",
    "healthchecks",
    "pulls",
)

ACCOUNT_LOG_SOURCES = frozenset({
    "gcp_admin",
    "gcp_prod",
    "gcp_billing",
    "cloudflare",
    "tailscale",
})

REQUIRED_RECORD_SERVICES = frozenset({"gcp", "github", "cloudflare", "tailscale"})

AUTO_CLOSE_KINDS = frozenset({
    "outage",
    "guard_stop",
    "log_gap",
    "log_loss",
    "account_gap",
})

SOURCE_DISPLAY_NAMES = {
    "prod": "本番環境の操作ログ",
    "prod_status": "本番環境の日次サマリー・サービス状態",
    "gcp_admin": "Google Cloud（管理用）の操作",
    "gcp_prod": "Google Cloud（本番環境）の操作",
    "gcp_billing": "Google Cloud（請求先アカウント）の操作",
    "cloudflare": "Cloudflare の操作",
    "tailscale": "Tailscale の操作",
    "guard_log": "egress-guard・ops-watch の実行ログ",
    "healthchecks": "Healthchecks.io の停止履歴",
    "pulls": "公開リポジトリの PR",
}

ISSUE_KIND_LABELS = {
    "outage": "サイト停止",
    "guard_stop": "自動停止による VM 停止",
    "log_gap": "調査用のログの途絶",
    "log_loss": "検知用ログの欠落",
    "account_gap": "アカウント変更の検知不能",
    "guard_permission": "止める仕組みの権限削除",
    "intrusion_vm": "本番環境の見覚えのない変更・ログイン",
    "intrusion_account": "アカウントの権限・重要な設定の変更",
}

NOTICE_KIND_LABELS = {
    "outage": "サイト停止",
    "log_gap": "ログの途絶",
    "log_loss": "ログの欠落",
    "account_gap": "検知不能",
    "guard_permission": "権限削除",
    "intrusion": "見覚えのない変更・ログイン",
    "token_expiry": "トークンの期限",
}

FILE_REASON_LABELS = {
    "package_update_match": "更新によるファイル変更",
    "package_update_dist": "更新に伴う設定ファイルの退避",
    "logged_in_other_file": "ログイン中のファイル変更",
}

HEALTH_ITEM_NAMES = frozenset({
    "パッケージ一覧の取得",
    "更新の実行",
    "更新の失敗",
    "パッケージの状態",
    "再起動待ち",
    "再起動のタイマー",
    "apt のタイマー",
    "ファイアウォール",
    "失敗しているユニット",
    "入っていない更新",
    "訪問者数",
    "重要なファイルの変更の監視",
    "Cloudflare の IP アドレスの一覧",
    "Cloudflare の IP アドレスの一覧の取得",
    "使われていないシークレット",
    "日次の取り込み",
})

CERT_PATH_DISPLAY_NAMES = {
    "/etc/ssl/portfolio/origin.crt": "Origin CA の証明書",
    "/etc/nginx/portfolio/aop-ca.crt": "Cloudflare のクライアント証明書（CA）",
    "/etc/nginx/portfolio/aop-client.crt": "Cloudflare のクライアント証明書（証明書）",
    "/etc/portfolio/expires.d/backup-write-url": "DB のバックアップの書き込み URL",
    "/etc/portfolio/expires.d/honeypot-read-url": "受け渡し用バケットの読み取り URL",
}

UNIMPLEMENTED_CONDITION_LABELS = {
    "backup_failed": "DB のバックアップ失敗（3 日連続）",
    "upgrade_failed": "更新の失敗（7 日連続）",
    "reboot_pending": "再起動待ち（7 日連続）",
    "cf_ip_mismatch": "Cloudflare の IP アドレスの一覧の違い",
    "cf_ip_fetch_failed": "Cloudflare の IP アドレスの一覧の取得失敗（7 日連続）",
    "import_deadline": "取り込めない日の期限（残り 7 日以下）",
    "expiry_under_7d": "証明書・URL の期限（残り 7 日未満）",
    "disk_over_90": "ディスク使用率 90% 超",
    "file_watch_ng": "重要なファイルの変更の監視 NG",
    "rollback_failed": "ロールバックの失敗",
}

_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_SAFE_CHECK_NAME_RE = re.compile(r"^[A-Za-z0-9 ._-]{1,60}$")
_SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_DAILY_LINE_RE = re.compile(r"^\[(OK|要確認|NG)\] (.*)$")
_COUNT_PREFIX_RE = re.compile(r"^(\d+) 件")
_REMAINING_DAYS_RE = re.compile(r"残り (\d+) 日")
# 失敗したときの action=cut_failed は数えない。
_CUT_RE = re.compile(r"action=cut(?: |$)")
_MARKER_RE = re.compile(r"<!-- ops-watch-marker: (ops-watch:[^\s>]+) -->")

# 次に処理を行う時刻をバケット単位でメモリに保持し、不要な GCS 読み取りを避ける。
_NEXT_ACTION_AT: dict[str, datetime] = {}


class WeeklySaveError(RuntimeError):
    """ops-weekly.json を保存できなかった。次の実行で読み直してやり直す。"""


class WeeklyLogLimitError(RuntimeError):
    """区間を 1 分未満まで分割してもページ上限を超えた。"""


def clear_next_action_cache() -> None:
    """モジュール内の次回処理時刻キャッシュを消す。"""
    _NEXT_ACTION_AT.clear()


def _is_non_bool_int(value: Any) -> bool:
    return type(value) is int


def _is_valid_date_str(value: Any) -> bool:
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _format_short_date(d: date) -> str:
    return f"{d.month}/{d.day}"


def _format_short_jst(dt: datetime) -> str:
    local = dt.astimezone(JST)
    return f"{local.month}/{local.day} {local.hour:02d}:{local.minute:02d}"


def day_bounds_utc(date_str: str) -> tuple[datetime, datetime]:
    """日本時間の YYYY-MM-DD の 0:00 以上・翌日 0:00 未満を UTC で返す。"""
    d = date.fromisoformat(date_str)
    start_jst = datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=JST)
    end_jst = start_jst + timedelta(days=1)
    return start_jst.astimezone(timezone.utc), end_jst.astimezone(timezone.utc)


def week_start_for_date(d: date) -> date:
    """指定した日を含む週の月曜日を返す。"""
    return d - timedelta(days=d.weekday())


def last_finished_week(now: datetime) -> tuple[date, date]:
    """直近で終了した週（月曜〜日曜、日本時間）を返す。"""
    today_jst = now.astimezone(JST).date()
    this_monday = week_start_for_date(today_jst)
    last_monday = this_monday - timedelta(days=7)
    last_sunday = last_monday + timedelta(days=6)
    return last_monday, last_sunday


def week_dates(monday: date) -> list[str]:
    return [(monday + timedelta(days=i)).isoformat() for i in range(7)]


def is_counting_day_ready(date_str: str, now: datetime) -> bool:
    """対象日の翌朝 5:00 JST 以降かどうかを返す。"""
    d = date.fromisoformat(date_str)
    ready_jst = datetime(d.year, d.month, d.day, DAY_COUNT_HOUR_JST, 0, 0, tzinfo=JST) + timedelta(days=1)
    return now.astimezone(timezone.utc) >= ready_jst.astimezone(timezone.utc)


def sanitize_slack_text(text: Any, max_len: int = SLACK_LINE_LIMIT) -> str:
    """制御文字と改行を空白に変え、長さを切ってから Slack の特殊文字をエスケープする。"""
    raw = str(text) if text is not None else ""
    cleaned = "".join(
        " "
        if (ord(ch) < 0x20 or ord(ch) == 0x7F or unicodedata.category(ch).startswith("C"))
        else ch
        for ch in raw
    )
    trimmed = cleaned[:max_len]
    return trimmed.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def sanitize_check_name(raw: Any) -> str:
    """Healthchecks.io のチェック名を許可文字と長さで検証する。"""
    if isinstance(raw, str) and _SAFE_CHECK_NAME_RE.fullmatch(raw):
        return raw
    return "名前を表示できないチェック"


def format_issue_link(issue_repo: str, number: int) -> str:
    return f"<https://github.com/{issue_repo}/issues/{number}|#{number}>"


# ---- 状態の初期化と検証 ----


def empty_weekly_state(now: datetime | None = None) -> dict[str, Any]:
    return {
        "enabledAt": format_utc(now) if now is not None else None,
        "recordStartedAt": None,
        "days": {},
        "prodEval": None,
        "report": {
            "lastWeek": None,
            "sending": None,
            "mondayDaily": None,
            "lateStartedAt": None,
        },
        "closing": [],
        "keepOpen": [],
        "thresholds": {
            "month": None,
            "sent": [],
        },
    }


def _validate_report_state(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("report")
    last_week = raw.get("lastWeek")
    if last_week is not None and not _is_valid_date_str(last_week):
        raise ValueError("report.lastWeek")
    sending_raw = raw.get("sending")
    sending: dict[str, Any] | None = None
    if sending_raw is not None:
        if not isinstance(sending_raw, dict):
            raise ValueError("report.sending")
        if not _is_valid_date_str(sending_raw.get("week")):
            raise ValueError("report.sending.week")
        attempt = sending_raw.get("attempt")
        if not _is_non_bool_int(attempt) or attempt not in (1, 2):
            raise ValueError("report.sending.attempt")
        if not isinstance(sending_raw.get("at"), str):
            raise ValueError("report.sending.at")
        parse_timestamp(sending_raw["at"])
        missed = sending_raw.get("missedWeeks", [])
        if not isinstance(missed, list) or not all(isinstance(w, str) for w in missed):
            raise ValueError("report.sending.missedWeeks")
        late_notice = sending_raw.get("lateNotice", False)
        if not isinstance(late_notice, bool):
            raise ValueError("report.sending.lateNotice")
        sending = {
            "week": sending_raw["week"],
            "attempt": attempt,
            "at": sending_raw["at"],
            "lateNotice": late_notice,
            "missedWeeks": list(missed),
        }
    monday_raw = raw.get("mondayDaily")
    monday_daily: dict[str, Any] | None = None
    if monday_raw is not None:
        if not isinstance(monday_raw, dict):
            raise ValueError("report.mondayDaily")
        if not _is_valid_date_str(monday_raw.get("week")):
            raise ValueError("report.mondayDaily.week")
        summary = monday_raw.get("summary")
        if summary is not None and not isinstance(summary, dict):
            raise ValueError("report.mondayDaily.summary")
        monday_daily = {
            "week": monday_raw["week"],
            "summary": deepcopy(summary) if summary is not None else None,
        }
    late_raw = raw.get("lateStartedAt")
    if late_raw is not None:
        if not isinstance(late_raw, str):
            raise ValueError("report.lateStartedAt")
        parse_timestamp(late_raw)
    return {
        "lastWeek": last_week,
        "sending": sending,
        "mondayDaily": monday_daily,
        "lateStartedAt": late_raw,
    }


def validate_weekly_state(data: Any) -> dict[str, Any]:
    """ops-weekly.json の構造を検証し、正規化したコピーを返す。"""
    if not isinstance(data, dict):
        raise ValueError("weekly_state")
    if not data:
        return empty_weekly_state()

    enabled_at = data.get("enabledAt")
    if enabled_at is not None:
        if not isinstance(enabled_at, str):
            raise ValueError("enabledAt")
        parse_timestamp(enabled_at)

    record_started = data.get("recordStartedAt")
    if record_started is not None:
        if not isinstance(record_started, str):
            raise ValueError("recordStartedAt")
        parse_timestamp(record_started)

    days_raw = data.get("days")
    if not isinstance(days_raw, dict):
        raise ValueError("days")
    clean_days: dict[str, dict[str, Any]] = {}
    for date_key, day_val in days_raw.items():
        if not _is_valid_date_str(date_key) or not isinstance(day_val, dict):
            raise ValueError("days.item")
        clean_day: dict[str, Any] = {}
        for k, v in day_val.items():
            if k == "_enabled":
                if not isinstance(v, list) or not all(isinstance(s, str) for s in v):
                    raise ValueError("days._enabled")
                clean_day["_enabled"] = list(v)
                continue
            if k == "_recordEligible":
                if not isinstance(v, bool):
                    raise ValueError("days._recordEligible")
                clean_day["_recordEligible"] = v
                continue
            if k not in ALL_WEEKLY_SOURCES or not isinstance(v, dict):
                raise ValueError("days.source")
            st = v.get("status")
            if st not in ("counted", "failed", "disabled"):
                raise ValueError("days.status")
            rec: dict[str, Any] = {"status": st}
            if st == "counted":
                counts = v.get("counts")
                if not isinstance(counts, dict):
                    raise ValueError("days.counts")
                rec["counts"] = deepcopy(counts)
            for ts_key in ("firstFailedAt", "retryAt"):
                tv = v.get(ts_key)
                if tv is not None:
                    if not isinstance(tv, str):
                        raise ValueError(f"days.{ts_key}")
                    parse_timestamp(tv)
                    rec[ts_key] = tv
            clean_day[k] = rec
        clean_days[date_key] = clean_day

    prod_eval_raw = data.get("prodEval")
    prod_eval = validate_prod_detect_state(prod_eval_raw) if prod_eval_raw is not None else None

    report = _validate_report_state(data.get("report"))

    closing_raw = data.get("closing", [])
    if not isinstance(closing_raw, list):
        raise ValueError("closing")
    clean_closing: list[dict[str, Any]] = []
    for item in closing_raw:
        if not isinstance(item, dict):
            raise ValueError("closing.item")
        num = item.get("number")
        kind = item.get("kind")
        commented = item.get("commented", False)
        if not _is_non_bool_int(num) or num < 1:
            raise ValueError("closing.number")
        if kind not in AUTO_CLOSE_KINDS:
            raise ValueError("closing.kind")
        if not isinstance(commented, bool):
            raise ValueError("closing.commented")
        clean_closing.append({"number": num, "kind": kind, "commented": commented})

    keep_raw = data.get("keepOpen", [])
    if not isinstance(keep_raw, list) or not all(_is_non_bool_int(n) and n >= 1 for n in keep_raw):
        raise ValueError("keepOpen")

    th_raw = data.get("thresholds")
    if not isinstance(th_raw, dict):
        raise ValueError("thresholds")
    th_month = th_raw.get("month")
    if th_month is not None and not isinstance(th_month, str):
        raise ValueError("thresholds.month")
    th_sent = th_raw.get("sent", [])
    if not isinstance(th_sent, list) or not all(isinstance(s, str) for s in th_sent):
        raise ValueError("thresholds.sent")

    return {
        "enabledAt": enabled_at,
        "recordStartedAt": record_started,
        "days": clean_days,
        "prodEval": prod_eval,
        "report": report,
        "closing": clean_closing,
        "keepOpen": list(keep_raw),
        "thresholds": {
            "month": th_month,
            "sent": list(th_sent),
        },
    }


def load_weekly_state_safely(raw: Any, now: datetime, log: Any) -> dict[str, Any]:
    """状態を検証し、破損時は report と enabledAt だけ引き継いで初期化する。"""
    if isinstance(raw, dict) and not raw:
        return empty_weekly_state(now)
    try:
        state = validate_weekly_state(raw)
        if state["enabledAt"] is None:
            state["enabledAt"] = format_utc(now)
        return state
    except (ValueError, KeyError, TypeError):
        log("WARN: weekly_invalid_state")
        fresh = empty_weekly_state(now)
        if isinstance(raw, dict) and "report" in raw:
            try:
                fresh["report"] = _validate_report_state(raw["report"])
            except (ValueError, KeyError, TypeError):
                pass
        # 有効にした日を今日に変えると、まだ送っていない週のレポートが抜ける。
        if isinstance(raw, dict) and isinstance(raw.get("enabledAt"), str):
            try:
                fresh["enabledAt"] = format_utc(min(parse_timestamp(raw["enabledAt"]), now))
            except ValueError:
                pass
        return fresh


def prune_old_days(state: dict[str, Any], now: datetime) -> None:
    """35 日より古い日次集計を削除する。"""
    today_jst = now.astimezone(JST).date()
    cutoff = today_jst - timedelta(days=DAY_RETENTION_DAYS)
    days = state.get("days")
    if not isinstance(days, dict):
        return
    for key in list(days.keys()):
        if date.fromisoformat(key) < cutoff:
            del days[key]


# ---- 毎日の要約のサニタイズと未実装条件の判定 ----


def _split_daily_line(line: str) -> tuple[str, str, str] | None:
    m = _DAILY_LINE_RE.fullmatch(line.strip())
    if m is None:
        return None
    level, rest = m.group(1), m.group(2)
    if ": " in rest:
        name, desc = rest.split(": ", 1)
    else:
        name, desc = rest, ""
    return level, name.strip(), desc.strip()


def _sanitize_health_lines(raw_lines: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_lines, list):
        return []
    result: list[dict[str, Any]] = []
    for line in raw_lines:
        if not isinstance(line, str):
            continue
        parsed = _split_daily_line(line)
        if parsed is None:
            continue
        level, name, desc = parsed
        safe_name = name if name in HEALTH_ITEM_NAMES else "一覧にない項目"
        entry: dict[str, Any] = {"level": level, "name": safe_name}
        cm = _COUNT_PREFIX_RE.match(desc)
        if cm is not None:
            entry["count"] = int(cm.group(1))
        if safe_name == "日次の取り込み":
            dm = _REMAINING_DAYS_RE.search(desc)
            if dm is not None:
                entry["days"] = int(dm.group(1))
        result.append(entry)
    return result


def _sanitize_cert_lines(raw_lines: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_lines, list):
        return []
    result: list[dict[str, Any]] = []
    for line in raw_lines:
        if not isinstance(line, str):
            continue
        parsed = _split_daily_line(line)
        if parsed is None:
            continue
        level, raw_name, desc = parsed
        safe_name = CERT_PATH_DISPLAY_NAMES.get(
            raw_name, "証明書か URL（名前を判定できないもの）"
        )
        days: int | None = None
        if "期限切れ" in desc:
            days = 0
        else:
            dm = _REMAINING_DAYS_RE.search(desc)
            if dm is not None:
                days = int(dm.group(1))
        entry: dict[str, Any] = {"level": level, "name": safe_name}
        if days is not None:
            entry["days"] = days
        result.append(entry)
    return result


def parse_daily_summary(payload: Any, expected_date: str) -> dict[str, Any] | None:
    """portfolio-daily の jsonPayload を検証・サニタイズして返す。日付が違えば None。"""
    if not isinstance(payload, dict):
        return None
    if payload.get("date") != expected_date:
        return None

    summary: dict[str, Any] = {"date": expected_date}
    missing = payload.get("missing")
    if isinstance(missing, list):
        summary["missing"] = [m for m in missing if m in ("health", "cert_check")]

    health = payload.get("health")
    if isinstance(health, dict):
        summary["health"] = {
            "ok": int(health["ok"]) if _is_non_bool_int(health.get("ok")) and health["ok"] >= 0 else 0,
            "warn": int(health["warn"]) if _is_non_bool_int(health.get("warn")) and health["warn"] >= 0 else 0,
            "ng": int(health["ng"]) if _is_non_bool_int(health.get("ng")) and health["ng"] >= 0 else 0,
            "lines": _sanitize_health_lines(health.get("lines")),
        }

    cert = payload.get("cert_check")
    if isinstance(cert, dict):
        summary["cert_check"] = {
            "ok": int(cert["ok"]) if _is_non_bool_int(cert.get("ok")) and cert["ok"] >= 0 else 0,
            "warn": int(cert["warn"]) if _is_non_bool_int(cert.get("warn")) and cert["warn"] >= 0 else 0,
            "ng": int(cert["ng"]) if _is_non_bool_int(cert.get("ng")) and cert["ng"] >= 0 else 0,
            "lines": _sanitize_cert_lines(cert.get("lines")),
        }

    mem_mib = payload.get("mem_available_min_mib")
    if _is_non_bool_int(mem_mib) and mem_mib >= 0:
        summary["mem_available_min_mib"] = mem_mib
    mem_at = payload.get("mem_available_min_at")
    if isinstance(mem_at, str):
        try:
            summary["mem_available_min_at"] = format_utc(parse_timestamp(mem_at))
        except ValueError:
            pass

    disk = payload.get("disk_used_percent")
    if isinstance(disk, (int, float)) and not isinstance(disk, bool) and 0 <= disk <= 100:
        summary["disk_used_percent"] = float(disk) if isinstance(disk, float) else int(disk)

    return summary


def evaluate_unimplemented_conditions(day_records: list[dict[str, Any]]) -> dict[str, list[str]]:
    """毎日の要約とイベントの並びから、未実装の通知条件に当てはまった日を返す。

    続いている間は 1 件として数え、要約がない日・読めなかった日は日数にも継続判定にも入れない。
    """
    triggered: dict[str, list[str]] = {k: [] for k in UNIMPLEMENTED_CONDITION_LABELS}
    streaks: dict[str, int] = {
        "backup_failed": 0,
        "upgrade_failed": 0,
        "reboot_pending": 0,
        "cf_ip_fetch_failed": 0,
    }
    active: dict[str, bool] = {k: False for k in UNIMPLEMENTED_CONDITION_LABELS}

    def update_streak(cond: str, matched: bool, threshold: int, d_str: str) -> None:
        if matched:
            streaks[cond] += 1
            if streaks[cond] >= threshold and not active[cond]:
                active[cond] = True
                triggered[cond].append(d_str)
        else:
            streaks[cond] = 0
            active[cond] = False

    def update_instant(cond: str, matched: bool, d_str: str) -> None:
        if matched and not active[cond]:
            active[cond] = True
            triggered[cond].append(d_str)
        elif not matched:
            active[cond] = False

    for rec in day_records:
        d_str = rec.get("date")
        if not isinstance(d_str, str):
            continue

        # ロールバックの失敗は prod ソースの deployResults を参照する。
        prod_counts = rec.get("prod")
        if isinstance(prod_counts, dict):
            deploy_results = prod_counts.get("deployResults") or {}
            update_instant("rollback_failed", deploy_results.get("failed", 0) > 0, d_str)

        ps_counts = rec.get("prod_status")
        if not isinstance(ps_counts, dict):
            continue

        backup_failed = ps_counts.get("backupFailed", 0) > 0
        update_streak("backup_failed", backup_failed, 3, d_str)

        daily = ps_counts.get("daily")
        if not isinstance(daily, dict):
            # 要約がない日は日数にも継続判定の区切りにも使わない。
            continue

        # 要約に入らなかった確認は、要約がない日と同じに扱う。
        if isinstance(daily.get("health"), dict):
            by_name: dict[str, list[str]] = {}
            for item in daily["health"].get("lines") or []:
                if isinstance(item, dict) and isinstance(item.get("name"), str) and isinstance(item.get("level"), str):
                    by_name.setdefault(item["name"], []).append(item["level"])

            update_streak("upgrade_failed", "NG" in by_name.get("更新の失敗", []), 7, d_str)
            reboot_levels = by_name.get("再起動待ち", [])
            update_streak(
                "reboot_pending",
                ("要確認" in reboot_levels or "NG" in reboot_levels),
                7,
                d_str,
            )
            if "Cloudflare の IP アドレスの一覧の取得" in by_name:
                cf_list_levels = by_name.get("Cloudflare の IP アドレスの一覧", [])
                if "NG" in cf_list_levels:
                    update_instant("cf_ip_mismatch", True, d_str)
                elif "要確認" not in cf_list_levels:
                    update_instant("cf_ip_mismatch", False, d_str)
                # 「要確認」の日は比べられていないため、継続中の状態を変えない。
                cf_fetch_levels = by_name.get("Cloudflare の IP アドレスの一覧の取得", [])
                update_streak(
                    "cf_ip_fetch_failed",
                    ("要確認" in cf_fetch_levels or "NG" in cf_fetch_levels),
                    7,
                    d_str,
                )
            else:
                # 前のバージョンの要約（一覧の取得の行がない）は、元の判定で数える。
                cf_levels = by_name.get("Cloudflare の IP アドレスの一覧", [])
                update_instant("cf_ip_mismatch", "NG" in cf_levels, d_str)
                update_streak("cf_ip_fetch_failed", "要確認" in cf_levels, 7, d_str)

            has_import_deadline = any(
                isinstance(item, dict)
                and item.get("name") == "日次の取り込み"
                and item.get("level") == "NG"
                and _is_non_bool_int(item.get("days"))
                and item["days"] <= 7
                for item in daily["health"].get("lines") or []
            )
            update_instant("import_deadline", has_import_deadline, d_str)
            update_instant("file_watch_ng", "NG" in by_name.get("重要なファイルの変更の監視", []), d_str)

        if isinstance(daily.get("cert_check"), dict):
            has_urgent_expiry = any(
                isinstance(item, dict)
                and _is_non_bool_int(item.get("days"))
                and item["days"] < 7
                for item in daily["cert_check"].get("lines") or []
            )
            update_instant("expiry_under_7d", has_urgent_expiry, d_str)

        disk = daily.get("disk_used_percent")
        if isinstance(disk, (int, float)) and not isinstance(disk, bool):
            update_instant("disk_over_90", disk > 90, d_str)

    return triggered


# ---- Cloud Logging 分割読み取り ----


def read_log_range_split(
    fetch_page: Any,
    start: datetime,
    end: datetime,
    *,
    max_pages: int = LOG_MAX_PAGES_PER_RANGE,
    min_split: timedelta = MIN_LOG_SPLIT_DURATION,
    deadline: datetime | None = None,
    now_fn: Any = None,
) -> list[dict[str, Any]]:
    """[start, end) のログを 2 ページ上限で分割しながら読む。"""
    if start >= end:
        return []
    stack: list[tuple[datetime, datetime]] = [(start, end)]
    collected: list[dict[str, Any]] = []

    while stack:
        if deadline is not None and now_fn is not None and now_fn() >= deadline:
            raise TimeoutError("weekly_deadline")
        seg_start, seg_end = stack.pop()
        page_token: str | None = None
        exhausted = False
        seg_items: list[dict[str, Any]] = []

        for _ in range(max_pages):
            if deadline is not None and now_fn is not None and now_fn() >= deadline:
                raise TimeoutError("weekly_deadline")
            entries, next_token = fetch_page(seg_start, seg_end, page_token)
            if not isinstance(entries, list):
                raise ValueError("log_entries_list")
            seg_items.extend(entries)
            if not next_token:
                exhausted = True
                break
            page_token = next_token

        if not exhausted:
            half = (seg_end - seg_start) / 2
            if half < min_split:
                raise WeeklyLogLimitError("weekly_log_split_limit")
            mid = seg_start + half
            stack.append((mid, seg_end))
            stack.append((seg_start, mid))
            continue

        collected.extend(seg_items)

    return collected


def _read_account_log_split(
    fetch_window: Any,
    start: datetime,
    end: datetime,
    *,
    deadline: datetime,
    now_fn: Any,
) -> list[dict[str, Any]]:
    """既存の list_account_audit_logs / list_cloudflare_audit_logs を 2 ページ分割で呼ぶ。"""
    if start >= end:
        return []
    stack: list[tuple[datetime, datetime]] = [(start, end)]
    collected: list[dict[str, Any]] = []
    while stack:
        if now_fn() >= deadline:
            raise TimeoutError("weekly_deadline")
        seg_start, seg_end = stack.pop()
        try:
            entries = fetch_window(seg_start, seg_end, deadline)
            if not isinstance(entries, list):
                raise ValueError("account_log_entries")
        except AccountLogPageLimitError as exc:
            half = (seg_end - seg_start) / 2
            if half < MIN_LOG_SPLIT_DURATION:
                raise WeeklyLogLimitError("weekly_account_log_split_limit") from exc
            mid = seg_start + half
            stack.append((mid, seg_end))
            stack.append((seg_start, mid))
            continue
        except AccountLogPartialError as exc:
            raise exc.cause from exc
        collected.extend(entries)
    return collected


# ---- 各ソースの日次集計 ----


def enabled_sources_for_cfg(cfg: Any, notify_cfg: dict[str, str | None] | None) -> list[str]:
    sources: list[str] = []
    if cfg.prod_detect:
        sources.append("prod")
    if cfg.log_heartbeat_filter:
        sources.append("prod_status")
    if cfg.account_detect is not None:
        for src in cfg.account_detect.enabled_sources():
            if src in ACCOUNT_LOG_SOURCES:
                sources.append(src)
    sources.append("guard_log")
    if isinstance(notify_cfg, dict) and notify_cfg.get("healthchecks_api_key"):
        sources.append("healthchecks")
    if cfg.release_repo:
        sources.append("pulls")
    return sources


def is_cfg_record_eligible(cfg: Any) -> bool:
    if not cfg.prod_detect or cfg.account_detect is None:
        return False
    return REQUIRED_RECORD_SERVICES.issubset(cfg.account_detect.services)


def _acked_finding_keys_from_state(ops_state: dict[str, Any]) -> set[str]:
    keys: set[str] = set()
    alerts = ops_state.get("alerts")
    if not isinstance(alerts, dict):
        return keys
    for alert in alerts.values():
        if isinstance(alert, dict) and alert.get("ackedAt") is not None:
            keys.update(alert.get("keys", []))
    return keys


def _count_prod_day(
    cfg: Any,
    api: Any,
    *,
    vm_id: str,
    date_str: str,
    prod_eval: dict[str, Any] | None,
    acked_keys: set[str],
    token: str | None,
    deadline: datetime,
    now_fn: Any,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """prod の 1 日分を集計し、(counts, new_prod_eval) を返す。失敗時は (None, None)。"""
    start, end = day_bounds_utc(date_str)
    resource = f"projects/{cfg.prod}"

    def fetch_page(s: datetime, e: datetime, tok: str | None):
        f_expr = build_prod_logs_filter(cfg.prod, vm_id, s, e)
        return api.list_log_page_weekly(
            resource,
            f_expr,
            page_size=LOG_PAGE_SIZE,
            page_token=tok,
            order_by="timestamp asc",
            deadline=deadline,
        )

    entries = read_log_range_split(
        fetch_page,
        start,
        end,
        max_pages=LOG_MAX_PAGES_PER_RANGE,
        deadline=deadline,
        now_fn=now_fn,
    )

    working_prev = (
        deepcopy(prod_eval)
        if prod_eval is not None
        else empty_prod_detect_state(enabled_at=None)
    )
    eval_res = evaluate_logs(
        entries,
        working_prev,
        known_logins=cfg.known_logins,
        now=end,
        acked_keys=acked_keys,
        cursor_end=end,
        finalize_pending=True,
    )

    classifications = list(eval_res.classifications)
    new_prod_eval = eval_res.new_state

    if eval_res.deploys_to_verify:
        deploy_results: dict[tuple[str, str], str] = {}
        for item in eval_res.deploys_to_verify:
            outcome = verify_deploy_on_github(
                api,
                repo=cfg.release_repo,
                approver_id=cfg.deploy_approver_id,
                target=item["target"],
                sha256=item["sha256"],
                token=token,
                past_deadline=lambda: now_fn() >= deadline,
                deadline=deadline,
            )
            if outcome == "unreachable":
                return None, None
            deploy_results[(item["target"], item["sha256"])] = outcome
        deploy_cls, new_prod_eval, _ = apply_deploy_results(
            new_prod_eval, deploy_results, now=end
        )
        classifications.extend(deploy_cls)

    logins = 0
    last_login_at: datetime | None = None
    file_changes: dict[str, int] = {}
    approved_deploys = 0
    for cls in classifications:
        if cls.action != "weekly":
            continue
        if cls.log_kind == "login":
            logins += 1
            if last_login_at is None or cls.occurred_at > last_login_at:
                last_login_at = cls.occurred_at
        elif cls.log_kind == "file":
            file_changes[cls.reason] = file_changes.get(cls.reason, 0) + 1
        elif cls.log_kind == "deploy":
            approved_deploys += 1

    # deploy イベントの result 付き記録を insertId 重複除外して直接数える。
    seen_deploy_ids: set[str] = set()
    deploy_result_counts: dict[str, int] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        payload = entry.get("jsonPayload")
        if not isinstance(payload, dict) or payload.get("kind") != "deploy":
            continue
        raw_res = payload.get("result")
        if not isinstance(raw_res, str) or not raw_res:
            continue
        ins_id = entry.get("insertId")
        if isinstance(ins_id, str) and ins_id:
            if ins_id in seen_deploy_ids:
                continue
            seen_deploy_ids.add(ins_id)
        safe_res = raw_res if _SAFE_KEY_RE.fullmatch(raw_res) else "other"
        deploy_result_counts[safe_res] = deploy_result_counts.get(safe_res, 0) + 1

    counts: dict[str, Any] = {
        "logins": logins,
        "lastLoginAt": format_utc(last_login_at) if last_login_at is not None else None,
        "fileChanges": file_changes,
        "approvedDeploys": approved_deploys,
        "deployResults": deploy_result_counts,
    }
    return counts, new_prod_eval


def _build_prod_status_filter(prod_project: str, vm_id: str, start: datetime, end: datetime) -> str:
    daily_log = f"projects/{prod_project}/logs/portfolio-daily"
    events_log = f"projects/{prod_project}/logs/portfolio-events"
    hb_log = f"projects/{prod_project}/logs/portfolio-heartbeat"
    return (
        'resource.type="gce_instance" '
        f'AND resource.labels.instance_id="{vm_id}" '
        f'AND receiveTimestamp >= "{format_utc(start)}" '
        f'AND receiveTimestamp < "{format_utc(end)}" '
        "AND ("
        f'logName="{daily_log}" '
        f'OR (logName="{events_log}" AND jsonPayload.kind="service") '
        f'OR logName="{hb_log}"'
        ")"
    )


def _count_prod_status_day(
    cfg: Any,
    api: Any,
    *,
    vm_id: str,
    date_str: str,
    deadline: datetime,
    now_fn: Any,
) -> dict[str, Any]:
    start, end = day_bounds_utc(date_str)
    resource = f"projects/{cfg.prod}"
    daily_log_suffix = "/logs/portfolio-daily"
    hb_log_suffix = "/logs/portfolio-heartbeat"
    events_log_suffix = "/logs/portfolio-events"

    def fetch_page(s: datetime, e: datetime, tok: str | None):
        f_expr = _build_prod_status_filter(cfg.prod, vm_id, s, e)
        return api.list_log_page_weekly(
            resource,
            f_expr,
            page_size=LOG_PAGE_SIZE,
            page_token=tok,
            order_by="timestamp asc",
            deadline=deadline,
        )

    entries = read_log_range_split(
        fetch_page,
        start,
        end,
        max_pages=LOG_MAX_PAGES_PER_RANGE,
        deadline=deadline,
        now_fn=now_fn,
    )

    daily_candidates: list[tuple[str, str, int, dict[str, Any]]] = []
    service_events = {"failed": 0, "start_failed": 0, "oom": 0}
    backup_failed = 0
    has_heartbeat = False
    seen_service_ids: set[str] = set()

    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        log_name = entry.get("logName") or ""
        if log_name.endswith(hb_log_suffix):
            has_heartbeat = True
            continue
        if log_name.endswith(daily_log_suffix):
            parsed = parse_daily_summary(entry.get("jsonPayload"), date_str)
            if parsed is not None:
                recv_ts = str(entry.get("receiveTimestamp") or "")
                ev_ts = str(entry.get("timestamp") or "")
                daily_candidates.append((recv_ts, ev_ts, idx, parsed))
            continue
        if log_name.endswith(events_log_suffix):
            payload = entry.get("jsonPayload")
            if not isinstance(payload, dict) or payload.get("kind") != "service":
                continue
            ins_id = entry.get("insertId")
            if isinstance(ins_id, str) and ins_id:
                if ins_id in seen_service_ids:
                    continue
                seen_service_ids.add(ins_id)
            ev_name = payload.get("event")
            unit = payload.get("unit")
            if unit == "portfolio-backup.service" and ev_name == "failed":
                backup_failed += 1
            elif ev_name in service_events:
                service_events[ev_name] += 1

    chosen_daily: dict[str, Any] | None = None
    if daily_candidates:
        daily_candidates.sort(key=lambda item: (item[0], item[1], item[2]))
        chosen_daily = daily_candidates[-1][3]

    return {
        "daily": chosen_daily,
        "serviceEvents": service_events,
        "backupFailed": backup_failed,
        "hasHeartbeat": has_heartbeat,
    }


def _count_account_source_day(
    cfg: Any,
    api: Any,
    *,
    source: str,
    date_str: str,
    cf_token: str | None,
    deadline: datetime,
    now_fn: Any,
) -> dict[str, Any]:
    acct_cfg = cfg.account_detect
    if acct_cfg is None:
        raise ValueError("account_detect_disabled")
    start, end = day_bounds_utc(date_str)
    gcp_project_ids = frozenset(
        p.strip().lower() for p in (cfg.admin, cfg.prod) if isinstance(p, str) and p.strip()
    )

    if source in ("gcp_admin", "gcp_prod", "gcp_billing"):
        if source == "gcp_admin":
            res_name = f"projects/{cfg.admin}"
        elif source == "gcp_prod":
            res_name = f"projects/{cfg.prod}"
        else:
            res_name = f"billingAccounts/{acct_cfg.billing_account_id}"
        entries = _read_account_log_split(
            lambda s, e, dl: api.list_account_audit_logs(
                res_name, s, e, max_pages=LOG_MAX_PAGES_PER_RANGE, deadline=dl
            ),
            start,
            end,
            deadline=deadline,
            now_fn=now_fn,
        )
        cls_list = evaluate_gcp_logs(
            entries,
            source=source,
            config=acct_cfg,
            known_principals=cfg.known_principals,
            now=end,
            project_ids=gcp_project_ids,
        )
    elif source == "cloudflare":
        if not cf_token:
            raise ValueError("missing_cloudflare_token")
        entries = _read_account_log_split(
            lambda s, e, dl: api.list_cloudflare_audit_logs(
                acct_cfg.cloudflare_account_id,
                cf_token,
                s,
                e,
                max_pages=LOG_MAX_PAGES_PER_RANGE,
                deadline=dl,
            ),
            start,
            end,
            deadline=deadline,
            now_fn=now_fn,
        )
        cls_list = evaluate_cloudflare_logs(entries, config=acct_cfg, now=end)
    elif source == "tailscale":
        entries = api.list_tailscale_config_logs(
            acct_cfg.tailscale_client_id,
            acct_cfg.tailscale_audience,
            start,
            end,
            deadline=deadline,
        )
        cls_list = evaluate_tailscale_logs(entries, config=acct_cfg, now=end)
    else:
        raise ValueError(source)

    # API が境目の時刻を両側で返しても、二重に数えない。
    keys = {c.key for c in cls_list if c.action == "weekly" and start <= c.occurred_at < end}
    return {"weekly": len(keys)}


def _count_guard_log_day(
    cfg: Any,
    api: Any,
    *,
    date_str: str,
    prev_last_run_at: datetime | None,
    deadline: datetime,
    now_fn: Any,
) -> dict[str, Any]:
    start, end = day_bounds_utc(date_str)
    resource = f"projects/{cfg.admin}"
    log_name = f"projects/{cfg.admin}/logs/run.googleapis.com%2Fstdout"

    def fetch_page(s: datetime, e: datetime, tok: str | None):
        f_expr = (
            f'logName="{log_name}" '
            'AND resource.type="cloud_run_revision" '
            f'AND timestamp >= "{format_utc(s)}" '
            f'AND timestamp < "{format_utc(e)}" '
            'AND ((resource.labels.service_name="egress-guard" AND textPayload=~"action=cut( |$)") '
            'OR (resource.labels.service_name="ops-watch" AND textPayload=~"^site="))'
        )
        return api.list_log_page_weekly(
            resource,
            f_expr,
            page_size=LOG_PAGE_SIZE,
            page_token=tok,
            order_by="timestamp asc",
            deadline=deadline,
        )

    entries = read_log_range_split(
        fetch_page,
        start,
        end,
        max_pages=LOG_MAX_PAGES_PER_RANGE,
        deadline=deadline,
        now_fn=now_fn,
    )

    cut_count = 0
    run_times: list[datetime] = []
    seen_cut_ids: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        res = entry.get("resource") if isinstance(entry.get("resource"), dict) else {}
        labels = res.get("labels") if isinstance(res.get("labels"), dict) else {}
        svc = labels.get("service_name")
        text = entry.get("textPayload")
        if not isinstance(text, str):
            continue
        if svc == "egress-guard" and _CUT_RE.search(text):
            ins_id = entry.get("insertId")
            if isinstance(ins_id, str) and ins_id:
                if ins_id in seen_cut_ids:
                    continue
                seen_cut_ids.add(ins_id)
            cut_count += 1
        elif svc == "ops-watch" and text.startswith("site="):
            raw_ts = entry.get("timestamp")
            if isinstance(raw_ts, str):
                try:
                    dt = parse_timestamp(raw_ts)
                except ValueError:
                    continue
                if start <= dt < end:
                    run_times.append(dt)

    run_times.sort()
    first_run = run_times[0] if run_times else None
    last_run = run_times[-1] if run_times else None
    max_gap_sec = 0.0
    if not run_times:
        max_gap_sec = (end - start).total_seconds()
    else:
        boundary_start = prev_last_run_at if prev_last_run_at is not None else start
        gap_from_prev = (first_run - boundary_start).total_seconds()
        if gap_from_prev > max_gap_sec:
            max_gap_sec = gap_from_prev
        for i in range(1, len(run_times)):
            gap = (run_times[i] - run_times[i - 1]).total_seconds()
            if gap > max_gap_sec:
                max_gap_sec = gap
        gap_to_end = (end - last_run).total_seconds()
        if gap_to_end > max_gap_sec:
            max_gap_sec = gap_to_end

    return {
        "cutCount": cut_count,
        "firstRunAt": format_utc(first_run) if first_run is not None else None,
        "lastRunAt": format_utc(last_run) if last_run is not None else None,
        "maxGapSeconds": int(max_gap_sec),
    }


def _count_healthchecks_day(
    api: Any,
    *,
    api_key: str,
    date_str: str,
    deadline: datetime,
) -> dict[str, Any]:
    start, end = day_bounds_utc(date_str)
    checks = api.list_healthchecks(api_key, deadline=deadline)
    if not isinstance(checks, list):
        raise ValueError("healthchecks_list")

    per_check: list[dict[str, Any]] = []
    total_down = 0
    for chk in checks:
        unique_key = chk.get("unique_key") if isinstance(chk, dict) else None
        if not isinstance(unique_key, str) or not unique_key:
            # 読み書き用の API キーでは unique_key が返らない。0 件と書かないように失敗にする。
            raise ValueError("healthchecks_unique_key")
        flips = api.list_healthcheck_flips(
            api_key, unique_key, start, end, deadline=deadline
        )
        if not isinstance(flips, list):
            raise ValueError("healthcheck_flips")
        down_count = 0
        for flip in flips:
            if not isinstance(flip, dict):
                continue
            raw_ts = flip.get("timestamp")
            if not isinstance(raw_ts, str):
                continue
            try:
                dt = parse_timestamp(raw_ts)
            except ValueError:
                continue
            if start <= dt < end and flip.get("up") == 0 and not isinstance(flip.get("up"), bool):
                down_count += 1
        safe_name = sanitize_check_name(chk.get("name"))
        per_check.append({"name": safe_name, "down": down_count})
        total_down += down_count

    return {"checks": per_check, "totalDown": total_down}


def _count_pulls_day(
    cfg: Any,
    api: Any,
    *,
    date_str: str,
    token: str | None,
    deadline: datetime,
) -> dict[str, Any]:
    start, end = day_bounds_utc(date_str)
    merged = 0
    finished = False

    for page in range(1, MAX_PULL_PAGES + 1):
        try:
            items = api.list_closed_pulls_page(
                cfg.release_repo, page=page, per_page=PULLS_PER_PAGE, token=token, deadline=deadline
            )
        except Exception as exc:
            # トークンの対象に公開リポジトリが入っていないときは、トークンなしで読む。
            if token is None or getattr(getattr(exc, "response", None), "status_code", None) not in (401, 403, 404):
                raise
            token = None
            items = api.list_closed_pulls_page(
                cfg.release_repo, page=page, per_page=PULLS_PER_PAGE, token=None, deadline=deadline
            )
        if not isinstance(items, list):
            raise ValueError("pulls_list")
        reached_before_start = False
        for pr in items:
            if not isinstance(pr, dict):
                continue
            updated_raw = pr.get("updated_at")
            if isinstance(updated_raw, str):
                try:
                    updated_dt = parse_timestamp(updated_raw)
                except ValueError:
                    updated_dt = None
                if updated_dt is not None and updated_dt < start:
                    reached_before_start = True
            merged_raw = pr.get("merged_at")
            if isinstance(merged_raw, str):
                try:
                    merged_dt = parse_timestamp(merged_raw)
                except ValueError:
                    merged_dt = None
                if merged_dt is not None and start <= merged_dt < end:
                    merged += 1
        if len(items) < PULLS_PER_PAGE or reached_before_start:
            finished = True
            break

    if not finished:
        raise WeeklyLogLimitError("pulls_page_limit")
    return {"merged": merged}


# ---- 2 週間の記録の判定 ----


def compute_record_progress(
    weekly_state: dict[str, Any],
    history: list[dict[str, Any]],
    now: datetime,
) -> dict[str, Any]:
    """record 開始以降の数えられる日数と、期間内の通知・条件集計を返す。"""
    record_started_raw = weekly_state.get("recordStartedAt")
    if not isinstance(record_started_raw, str):
        return {
            "days": 0,
            "notices": {},
            "wouldStop": 0,
            "unimplemented": {k: [] for k in UNIMPLEMENTED_CONDITION_LABELS},
        }
    record_started = parse_timestamp(record_started_raw)

    # gap_start / gap_end から、検知不能になっていた期間 [s, e) の一覧を作る。
    gap_open: dict[str, datetime] = {}
    gap_intervals: list[tuple[datetime, datetime]] = []
    hist_sorted = sorted(history, key=lambda h: parse_timestamp(h["at"]))
    for h in hist_sorted:
        k = h.get("k")
        at = parse_timestamp(h["at"])
        if k == "gap_start":
            src = h.get("src")
            if isinstance(src, str) and src not in gap_open:
                gap_open[src] = at
        elif k == "gap_end":
            src = h.get("src")
            if isinstance(src, str) and src in gap_open:
                gap_intervals.append((gap_open.pop(src), at))
    for s_at in gap_open.values():
        gap_intervals.append((s_at, now))

    days_map = weekly_state.get("days") or {}
    countable_days = 0
    ordered_records: list[dict[str, Any]] = []
    for d_str in sorted(days_map.keys()):
        day_start, day_end = day_bounds_utc(d_str)
        if day_start < record_started:
            continue
        prev_guard = (days_map.get((date.fromisoformat(d_str) - timedelta(days=1)).isoformat()) or {}).get("guard_log") or {}
        prev_last_run = (prev_guard.get("counts") or {}).get("lastRunAt")
        day_data = days_map[d_str]
        rec_entry: dict[str, Any] = {"date": d_str}
        for s_name in ("prod", "prod_status"):
            s_rec = day_data.get(s_name)
            if isinstance(s_rec, dict) and s_rec.get("status") == "counted":
                rec_entry[s_name] = s_rec.get("counts")
        ordered_records.append(rec_entry)

        if not day_data.get("_recordEligible", False):
            continue
        enabled = day_data.get("_enabled")
        if not isinstance(enabled, list) or not enabled:
            continue
        all_counted = all(
            isinstance(day_data.get(src), dict) and day_data[src].get("status") == "counted"
            for src in enabled
        )
        if not all_counted:
            continue
        guard_rec = day_data.get("guard_log")
        if not isinstance(guard_rec, dict) or guard_rec.get("status") != "counted":
            continue
        g_counts = guard_rec.get("counts") or {}
        if not g_counts.get("firstRunAt") or g_counts.get("maxGapSeconds", 999999) >= OPS_WATCH_GAP_THRESHOLD.total_seconds():
            continue
        # 前の日を後から数えたときのために、日をまたぐ間隔をここでも確かめる。
        if (
            isinstance(prev_last_run, str)
            and parse_timestamp(g_counts["firstRunAt"]) - parse_timestamp(prev_last_run) >= OPS_WATCH_GAP_THRESHOLD
        ):
            continue
        # 1 時間未満の失敗は、復旧後に続きから読み直しているので、検知できていた日とする。
        overlaps_gap = any(
            e_at - s_at >= OPS_WATCH_GAP_THRESHOLD and s_at < day_end and e_at > day_start
            for s_at, e_at in gap_intervals
        )
        if overlaps_gap:
            continue
        countable_days += 1

    notices: dict[str, int] = {}
    would_stop = 0
    for h in history:
        at = parse_timestamp(h["at"])
        if at < record_started or at > now:
            continue
        if h.get("k") == "notice":
            n_kind = h.get("n")
            if isinstance(n_kind, str):
                notices[n_kind] = notices.get(n_kind, 0) + 1
        elif h.get("k") == "would_stop":
            would_stop += 1

    unimplemented = evaluate_unimplemented_conditions(ordered_records)
    return {
        "days": countable_days,
        "notices": notices,
        "wouldStop": would_stop,
        "unimplemented": unimplemented,
    }


# ---- Issue 分類とクローズ候補 ----


def extract_issue_marker(body: Any) -> str | None:
    if not isinstance(body, str):
        return None
    m = _MARKER_RE.search(body)
    return m.group(1) if m else None


def classify_open_issues(
    raw_issues: list[dict[str, Any]],
    ops_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """開いている Issue 一覧を本文の目印で分類する（GitHub のタイトルは使わない）。

    侵入の疑いの目印には本番環境かアカウントかの区別がないので、ops-state.json の記録で補う。
    """
    title_kinds: dict[int, str] = {}
    issue_records = (ops_state or {}).get("issues")
    if isinstance(issue_records, dict):
        for rec in issue_records.values():
            if isinstance(rec, dict) and _is_non_bool_int(rec.get("number")):
                title_kinds[rec["number"]] = str(rec.get("titleKind") or "")
    unanswered_b: list[dict[str, Any]] = []
    record_count = 0
    other_count = 0
    open_items: list[dict[str, Any]] = []

    for item in raw_issues:
        if not isinstance(item, dict) or "pull_request" in item:
            continue
        num = item.get("number")
        if not _is_non_bool_int(num) or num < 1:
            continue
        marker = extract_issue_marker(item.get("body"))
        if marker is None:
            other_count += 1
            open_items.append({"number": num, "label": "そのほか", "isRecord": False})
            continue
        if marker.startswith("ops-watch:simulate:"):
            continue
        if marker.startswith("ops-watch:record:"):
            record_count += 1
            open_items.append({"number": num, "label": "記録だけ", "isRecord": True})
            continue

        # ops-watch:<kind>:<timestamp>
        parts = marker.split(":", 2)
        kind_part = parts[1] if len(parts) >= 2 else ""
        created_raw = item.get("created_at")
        created_date = ""
        if isinstance(created_raw, str):
            try:
                created_dt = parse_timestamp(created_raw)
                created_date = _format_short_date(created_dt.astimezone(JST).date())
            except ValueError:
                created_date = ""

        if kind_part.startswith("intrusion-"):
            label = ISSUE_KIND_LABELS.get(title_kinds.get(num, ""), "見覚えのない変更・操作")
            unanswered_b.append({"number": num, "label": label, "date": created_date})
            open_items.append({"number": num, "label": label, "isRecord": False})
        elif kind_part in ISSUE_KIND_LABELS:
            open_items.append({"number": num, "label": ISSUE_KIND_LABELS[kind_part], "isRecord": False})
        else:
            other_count += 1
            open_items.append({"number": num, "label": "そのほか", "isRecord": False})

    return {
        "unansweredB": unanswered_b,
        "recordCount": record_count,
        "otherCount": other_count,
        "openItems": open_items,
    }


def outage_events(history: Any) -> list[tuple[datetime, datetime, dict[str, Any]]]:
    """履歴のサイト停止を (開始, 復旧, 記録) で返す。週には復旧した時刻で入れ、週をまたいでも 1 回だけ数える。"""
    events: list[tuple[datetime, datetime, dict[str, Any]]] = []
    for h in history if isinstance(history, list) else []:
        if not isinstance(h, dict) or h.get("k") != "outage":
            continue
        try:
            events.append((parse_timestamp(h["at"]), parse_timestamp(h["end"]), h))
        except (KeyError, ValueError, TypeError):
            continue
    return events


def recurring_outage_weeks(history: Any) -> list[tuple[datetime, datetime]]:
    """サイト停止が 3 回以上あった週の [開始, 終了) を返す。"""
    counts: dict[date, int] = {}
    for _, end_dt, h in outage_events(history):
        if h.get("cause") == "outage":
            monday = week_start_for_date(end_dt.astimezone(JST).date())
            counts[monday] = counts.get(monday, 0) + 1
    weeks = []
    for monday, cnt in counts.items():
        if cnt >= RECURRING_OUTAGE_THRESHOLD:
            week_start, _ = day_bounds_utc(monday.isoformat())
            weeks.append((week_start, week_start + timedelta(days=7)))
    return weeks


def find_close_candidates(
    ops_state: dict[str, Any],
    keep_open: list[int],
    now: datetime,
    *,
    open_numbers: set[int] | None,
) -> tuple[list[dict[str, Any]], list[int]]:
    """復旧から 24 時間たった自動クローズ候補と、keepOpen に足す outage 番号を返す。

    open_numbers は開いている Issue の番号。一覧を読めなかったとき（None）は、候補を出さず次の週に回す。
    """
    keep_set = set(keep_open)
    recurring_weeks = recurring_outage_weeks(ops_state.get("history"))
    candidates: list[dict[str, Any]] = []
    new_keep_open: list[int] = []
    seen_nums: set[int] = set()

    def consider(kind: str, num: Any, started_raw: Any, recovered_raw: Any, marker: str) -> None:
        if kind not in AUTO_CLOSE_KINDS:
            return
        if not _is_non_bool_int(num) or num < 1 or num in seen_nums:
            return
        if marker.startswith("ops-watch:simulate:"):
            return
        if num in keep_set or (open_numbers is not None and num not in open_numbers):
            return
        try:
            recovered_dt = parse_timestamp(recovered_raw) if isinstance(recovered_raw, str) else None
            started_dt = parse_timestamp(started_raw) if isinstance(started_raw, str) else recovered_dt
        except ValueError:
            return
        # 繰り返した週にかかった Issue は、続いている間や復旧の直後でも、閉じない対象に入れる。
        if kind == "outage" and any(
            (started_dt is None or started_dt < week_end) and (recovered_dt is None or recovered_dt >= week_start)
            for week_start, week_end in recurring_weeks
        ):
            seen_nums.add(num)
            new_keep_open.append(num)
            return
        if recovered_dt is None or now - recovered_dt < ISSUE_CLOSE_AFTER or open_numbers is None:
            return
        seen_nums.add(num)
        started_str = started_raw if isinstance(started_raw, str) else recovered_raw
        candidates.append({
            "number": num,
            "kind": kind,
            "startedAt": started_str,
        })

    issues = ops_state.get("issues")
    if isinstance(issues, dict):
        for kind, rec in issues.items():
            if isinstance(rec, dict):
                consider(
                    kind,
                    rec.get("number"),
                    rec.get("startedAt"),
                    rec.get("recoveredAt"),
                    str(rec.get("marker") or ""),
                )

    retired = ops_state.get("retiredIssues")
    if isinstance(retired, list):
        for rec in retired:
            if isinstance(rec, dict):
                mode = rec.get("mode")
                marker = "ops-watch:record:" if mode == "record" else "ops-watch:"
                consider(
                    rec.get("kind", ""),
                    rec.get("number"),
                    rec.get("startedAt"),
                    rec.get("recoveredAt"),
                    marker,
                )

    candidates.sort(key=lambda item: item["number"])
    return candidates, sorted(set(new_keep_open))


# ---- レポート集計と文面組み立て ----


def _aggregate_week(
    days_map: dict[str, dict[str, Any]],
    monday: date,
    enabled_sources: list[str],
) -> dict[str, Any]:
    dates = week_dates(monday)
    per_source: dict[str, dict[str, Any]] = {}
    for src in enabled_sources:
        counted_days = 0
        failed_dates: list[str] = []
        disabled_days = 0
        records: list[tuple[str, dict[str, Any]]] = []
        for d_str in dates:
            day = days_map.get(d_str) or {}
            rec = day.get(src)
            if not isinstance(rec, dict):
                failed_dates.append(d_str)
                continue
            st = rec.get("status")
            if st == "counted":
                counted_days += 1
                records.append((d_str, rec.get("counts") or {}))
            elif st == "disabled":
                disabled_days += 1
            else:
                failed_dates.append(d_str)
        per_source[src] = {
            "counted": counted_days,
            "failedDates": failed_dates,
            "disabled": disabled_days,
            "complete": counted_days == 7,
            "records": records,
        }

    # 合計値
    logins = 0
    last_login_at: datetime | None = None
    file_changes: dict[str, int] = {}
    approved_deploys = 0
    deploy_results: dict[str, int] = {}
    for _, c in per_source.get("prod", {}).get("records", []):
        logins += c.get("logins", 0)
        ll_raw = c.get("lastLoginAt")
        if isinstance(ll_raw, str):
            dt = parse_timestamp(ll_raw)
            if last_login_at is None or dt > last_login_at:
                last_login_at = dt
        for r_key, r_cnt in (c.get("fileChanges") or {}).items():
            file_changes[r_key] = file_changes.get(r_key, 0) + r_cnt
        approved_deploys += c.get("approvedDeploys", 0)
        for res_key, res_cnt in (c.get("deployResults") or {}).items():
            deploy_results[res_key] = deploy_results.get(res_key, 0) + res_cnt

    daily_summaries: list[tuple[str, dict[str, Any]]] = []
    backup_failed = 0
    service_events = {"failed": 0, "start_failed": 0, "oom": 0}
    no_heartbeat_dates: list[str] = []
    for d_str, c in per_source.get("prod_status", {}).get("records", []):
        backup_failed += c.get("backupFailed", 0)
        ev = c.get("serviceEvents") or {}
        for k in service_events:
            service_events[k] += ev.get(k, 0)
        if not c.get("hasHeartbeat", False):
            no_heartbeat_dates.append(d_str)
        daily = c.get("daily")
        if isinstance(daily, dict):
            daily_summaries.append((d_str, daily))

    gcp_ops = 0
    for src in ("gcp_admin", "gcp_prod", "gcp_billing"):
        for _, c in per_source.get(src, {}).get("records", []):
            gcp_ops += c.get("weekly", 0)
    cf_ops = sum(c.get("weekly", 0) for _, c in per_source.get("cloudflare", {}).get("records", []))
    ts_ops = sum(c.get("weekly", 0) for _, c in per_source.get("tailscale", {}).get("records", []))
    guard_cuts = sum(c.get("cutCount", 0) for _, c in per_source.get("guard_log", {}).get("records", []))
    hc_down = sum(c.get("totalDown", 0) for _, c in per_source.get("healthchecks", {}).get("records", []))
    hc_by_check: dict[str, int] = {}
    for _, c in per_source.get("healthchecks", {}).get("records", []):
        for item in c.get("checks") or []:
            nm = sanitize_check_name(item.get("name"))
            hc_by_check[nm] = hc_by_check.get(nm, 0) + int(item.get("down", 0))
    pulls_merged = sum(c.get("merged", 0) for _, c in per_source.get("pulls", {}).get("records", []))

    return {
        "monday": monday,
        "dates": dates,
        "sources": per_source,
        "logins": logins,
        "lastLoginAt": last_login_at,
        "fileChanges": file_changes,
        "approvedDeploys": approved_deploys,
        "deployResults": deploy_results,
        "dailySummaries": daily_summaries,
        "backupFailed": backup_failed,
        "serviceEvents": service_events,
        "noHeartbeatDates": no_heartbeat_dates,
        "gcpOps": gcp_ops,
        "cfOps": cf_ops,
        "tsOps": ts_ops,
        "guardCuts": guard_cuts,
        "hcDown": hc_down,
        "hcByCheck": hc_by_check,
        "pullsMerged": pulls_merged,
    }


def _collect_expiries(
    cfg: Any,
    ops_state: dict[str, Any],
    latest_daily: dict[str, Any] | None,
    latest_daily_date: str,
    now: datetime,
) -> list[dict[str, Any]]:
    """残り 30 日以下（期限切れを含む）の期限一覧を返す。"""
    items: list[dict[str, Any]] = []
    today_jst = now.astimezone(JST).date()

    # 1. 証明書・URL（最新の毎日の要約）
    if isinstance(latest_daily, dict):
        # 要約が古いときに日付がずれないよう、残り日数は要約の日付から数え直す。
        base_date = date.fromisoformat(latest_daily_date) if latest_daily_date else today_jst
        cert_lines = (latest_daily.get("cert_check") or {}).get("lines") or []
        for entry in cert_lines:
            raw_days = entry.get("days")
            if not _is_non_bool_int(raw_days):
                continue
            exp_date = base_date + timedelta(days=raw_days)
            days = (exp_date - today_jst).days
            if days <= EXPIRY_WARN_DAYS:
                items.append({
                    "name": entry.get("name", "証明書か URL（名前を判定できないもの）"),
                    "days": days,
                    "dateText": _format_short_date(exp_date),
                    "expired": days <= 0,
                })

    # 2. トークンの期限（ops-state.json）
    token_entries: list[tuple[str, str | None]] = [
        ("ops-watch の GitHub トークン", ops_state.get("tokenExpiresAt")),
    ]
    acct_state = ops_state.get("accountDetect")
    if isinstance(acct_state, dict) and isinstance(acct_state.get("tokens"), dict):
        toks = acct_state["tokens"]
        gh_set = toks.get("github")
        if isinstance(gh_set, dict):
            token_entries.append(("GitHub の設定を読むトークン", gh_set.get("expiresAt")))
        cf_tok = toks.get("cloudflare")
        if isinstance(cf_tok, dict):
            token_entries.append(("Cloudflare の API トークン", cf_tok.get("expiresAt")))

    for label, raw_ts in token_entries:
        if not isinstance(raw_ts, str):
            continue
        try:
            exp_dt = parse_timestamp(raw_ts)
        except ValueError:
            continue
        rem_days = int((exp_dt - now).total_seconds() // 86400)
        if exp_dt <= now:
            items.append({
                "name": label,
                "days": 0,
                "dateText": _format_short_date(exp_dt.astimezone(JST).date()),
                "expired": True,
            })
        elif rem_days <= EXPIRY_WARN_DAYS:
            items.append({
                "name": label,
                "days": rem_days,
                "dateText": _format_short_date(exp_dt.astimezone(JST).date()),
                "expired": False,
            })

    # 3. 手動の期限（日本時間のその日の 0:00 に切れる）
    for raw_name, date_str in getattr(cfg, "manual_expiries", ()):
        d = date.fromisoformat(date_str)
        exp_dt = datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=JST).astimezone(timezone.utc)
        safe_name = sanitize_slack_text(raw_name, max_len=60)
        if exp_dt <= now:
            items.append({
                "name": safe_name,
                "days": 0,
                "dateText": _format_short_date(d),
                "expired": True,
            })
        else:
            rem_days = int((exp_dt - now).total_seconds() // 86400)
            if rem_days <= EXPIRY_WARN_DAYS:
                items.append({
                    "name": safe_name,
                    "days": rem_days,
                    "dateText": _format_short_date(d),
                    "expired": False,
                })

    items.sort(key=lambda x: (not x["expired"], x["days"], x["name"]))
    return items


def _compare_suffix(cur_val: int, prev_val: int, cur_complete: bool, prev_complete: bool, unit: str, cur_days: int) -> str:
    if not cur_complete:
        return f"（7 日のうち {cur_days} 日分）"
    if not prev_complete:
        return "（前の週の記録なし）"
    return f"（前週 {prev_val} {unit}）"


def _build_section_block(title: str, lines: list[str], *, limit: int = SLACK_SECTION_LIMIT) -> dict[str, Any]:
    header = f"*{title}*"
    text = header if not lines else header + "\n" + "\n".join(lines)
    if len(text) > limit:
        kept = [header]
        cur_len = len(header)
        dropped = 0
        for idx, ln in enumerate(lines):
            reserve = 20
            if cur_len + 1 + len(ln) + reserve > limit:
                dropped = len(lines) - idx
                break
            kept.append(ln)
            cur_len += 1 + len(ln)
        if dropped > 0:
            kept.append(f"• ほか {dropped} 件")
        text = "\n".join(kept)[:limit]
    return {"type": "section", "text": {"type": "mrkdwn", "text": text, "verbatim": True}}


def _trim_blocks_to_total_limit(blocks: list[dict[str, Any]], total_limit: int = SLACK_TOTAL_LIMIT) -> list[dict[str, Any]]:
    def total_len(items: list[dict[str, Any]]) -> int:
        return sum(len(b["text"]["text"]) for b in items)

    if total_len(blocks) <= total_limit:
        return blocks

    result = deepcopy(blocks)
    # 後ろのブロックから行を削って、見出しと先頭（件数）は残す。
    for idx in range(len(result) - 1, 0, -1):
        if total_len(result) <= total_limit:
            break
        raw = result[idx]["text"]["text"]
        lines = raw.split("\n")
        if len(lines) <= 2:
            continue
        heading = lines[0]
        body = lines[1:]
        while len(body) > 1 and total_len(result) > total_limit:
            body.pop()
            excess = len(lines) - 1 - len(body)
            candidate = "\n".join([heading, *body, f"• ほか {excess} 件"])
            result[idx]["text"]["text"] = candidate
    # まだ超える場合は、後ろのセクションを 1 行（見出し＋省略）にする。
    for idx in range(len(result) - 1, 0, -1):
        if total_len(result) <= total_limit:
            break
        heading = result[idx]["text"]["text"].split("\n", 1)[0]
        overflow = total_len(result) - total_limit
        if overflow > 0:
            result[idx]["text"]["text"] = heading
    return result


def build_weekly_report(
    *,
    cfg: Any,
    weekly_state: dict[str, Any],
    ops_state: dict[str, Any],
    monday: date,
    enabled_sources: list[str],
    open_issues: list[dict[str, Any]] | None,
    monday_daily: dict[str, Any] | None,
    new_thresholds: list[str],
    now: datetime,
    late_notice: bool = False,
    missed_weeks: list[str] | None = None,
    resend_notice: bool = False,
    thresholds_failed: bool = False,
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]], list[int]]:
    """週次レポートの Slack 文面とクローズ候補を返す。

    戻り値: (first_line, blocks, close_candidates, new_keep_open)
    """
    sunday = monday + timedelta(days=6)
    period_text = f"{_format_short_date(monday)}〜{_format_short_date(sunday)}"
    prev_monday = monday - timedelta(days=7)

    days_map = weekly_state.get("days") or {}
    cur = _aggregate_week(days_map, monday, enabled_sources)
    prev = _aggregate_week(days_map, prev_monday, enabled_sources)

    week_start_utc, week_end_utc = day_bounds_utc(monday.isoformat())
    week_end_utc = week_start_utc + timedelta(days=7)

    history = ops_state.get("history") if isinstance(ops_state.get("history"), list) else []

    # 原因ごとの [回数, 分]。outage はサイト停止、guard は自動停止、manual は手動での停止。
    outage_stats = {cause: [0, 0] for cause in ("outage", "guard", "manual")}
    outage_reset_count = 0
    prev_outage_count = 0
    prev_start_utc = week_start_utc - timedelta(days=7)
    # 前の週から続いた停止や、翌週に復旧した停止も含めて、この週にサイトが止まっていたか。
    outage_in_week = False
    for h_at, end_dt, h in outage_events(history):
        outage_in_week = outage_in_week or (h_at < week_end_utc and end_dt >= week_start_utc)
        cause = h.get("cause")
        if cause not in outage_stats:
            continue
        if week_start_utc <= end_dt < week_end_utc:
            outage_stats[cause][0] += 1
            outage_stats[cause][1] += max(0, int((end_dt - h_at).total_seconds() // 60))
            if cause == "outage" and h.get("reset"):
                outage_reset_count += 1
        elif cause == "outage" and prev_start_utc <= end_dt < week_start_utc:
            prev_outage_count += 1
    outage_count, outage_minutes = outage_stats["outage"]
    ack_events: list[dict[str, Any]] = []
    closed_review_events: list[dict[str, Any]] = []
    for h in history:
        if not isinstance(h, dict):
            continue
        try:
            h_at = parse_timestamp(h["at"])
        except (KeyError, ValueError, TypeError):
            continue
        if not (week_start_utc <= h_at < week_end_utc):
            continue
        if h.get("k") == "ack":
            ack_events.append(h)
        elif h.get("k") == "closed_review":
            closed_review_events.append(h)

    recurring_outage = outage_count >= RECURRING_OUTAGE_THRESHOLD
    close_candidates, new_keep_open = find_close_candidates(
        ops_state,
        weekly_state.get("keepOpen") or [],
        now,
        open_numbers=(
            {i["number"] for i in open_issues if isinstance(i, dict) and _is_non_bool_int(i.get("number"))}
            if open_issues is not None
            else None
        ),
    )

    # 毎日の要約を新しい順に並べる。VM が 1 週間止まっていても期限の警告が消えないように、前の週までの要約も使う。
    dailies: list[tuple[str, dict[str, Any]]] = []
    if isinstance(monday_daily, dict):
        dailies.append((str(monday_daily.get("date") or ""), monday_daily))
    dailies += reversed(cur["dailySummaries"])
    for d_str in sorted((d for d in days_map if d < monday.isoformat()), reverse=True):
        daily = ((days_map[d_str].get("prod_status") or {}).get("counts") or {}).get("daily")
        if isinstance(daily, dict):
            dailies.append((d_str, daily))
    latest_daily_date = dailies[0][0] if dailies else ""
    # 要約に一部の確認が入らない日があるので、確認ごとに、それが入っている最新の要約を使う。
    health_date, latest_health = next(((d, x) for d, x in dailies if isinstance(x.get("health"), dict)), ("", None))
    cert_date, latest_cert = next(((d, x) for d, x in dailies if isinstance(x.get("cert_check"), dict)), ("", None))

    # Issue 分類
    issue_info = classify_open_issues(open_issues, ops_state) if open_issues is not None else None

    # 確認できなかった項目
    unreadable_lines: list[str] = []
    for src in enabled_sources:
        info = cur["sources"][src]
        if info["failedDates"]:
            short_dates = "・".join(_format_short_date(date.fromisoformat(d)) for d in info["failedDates"])
            unreadable_lines.append(
                f"• {SOURCE_DISPLAY_NAMES[src]}: {short_dates} 分が確認できませんでした"
            )
    for key, label in (("health", "日次ヘルスチェック"), ("cert_check", "証明書と URL の期限の確認")):
        missing_dates = sorted(d for d, x in dailies if d >= monday.isoformat() and key in (x.get("missing") or []))
        if missing_dates:
            short_dates = "・".join(_format_short_date(date.fromisoformat(d)) for d in missing_dates)
            unreadable_lines.append(f"• {label}: {short_dates} 分が確認できませんでした")
    if open_issues is None:
        unreadable_lines.append("• オープン中の Issue: 一覧を確認できませんでした")
    if thresholds_failed:
        unreadable_lines.append("• 費用のしきい値: 超過したかを確認できませんでした")

    # 続いている問題（ops-state.json）
    ongoing_labels: list[str] = []
    outage = ops_state.get("outage")
    # 失敗を数えている途中と、手動で止めている間は入れない（decide.py の継続中の判定と同じ）。
    ongoing_outage = isinstance(outage, dict) and outage.get("stage") in ("reset", "notified", "waiting", "guard")
    if ongoing_outage:
        ongoing_labels.append(ISSUE_KIND_LABELS["guard_stop" if outage.get("stage") == "guard" else "outage"])
    if ops_state.get("logGap") is not None:
        ongoing_labels.append("調査用のログの途絶")
    acct_state = ops_state.get("accountDetect")
    if isinstance(acct_state, dict):
        sources_st = acct_state.get("sources") or {}
        if any(isinstance(s, dict) and isinstance(s.get("failing"), dict) and s["failing"].get("notifiedAt") for s in sources_st.values()):
            ongoing_labels.append("アカウント変更の検知不能")
        guard_lost = acct_state.get("guardLost") or {}
        if any(isinstance(g, dict) and g.get("notifiedAt") for g in guard_lost.values()):
            ongoing_labels.append("止める仕組みの権限削除")

    # 期限（残り 30 日以下）
    expiries = _collect_expiries(cfg, ops_state, latest_cert, cert_date, now)

    # 最後の毎日の要約に残っている NG
    ng_items: list[str] = []
    ng_date = ""
    if latest_health is not None:
        for entry in latest_health["health"].get("lines") or []:
            if entry.get("level") == "NG":
                ng_items.append(entry.get("name", "一覧にない項目"))
        ng_date = health_date if ng_items else ""
    if latest_cert is not None:
        for entry in latest_cert["cert_check"].get("lines") or []:
            # 残り日数がわかるものは、期限の一覧で数えている。
            if entry.get("level") == "NG" and not _is_non_bool_int(entry.get("days")):
                ng_items.append(entry.get("name", "証明書か URL（名前を判定できないもの）"))

    # 2 週間の記録
    record_progress = (
        compute_record_progress(weekly_state, history, now)
        if cfg.record
        else None
    )

    # 対応が必要な項目
    action_lines: list[str] = []
    if issue_info is not None:
        unanswered_b = issue_info["unansweredB"]
        for b_item in unanswered_b[:ISSUE_LIST_LIMIT]:
            link = format_issue_link(cfg.issue_repo, b_item["number"])
            date_part = f"、{b_item['date']}" if b_item["date"] else ""
            action_lines.append(
                f"• 未回答の通知（Issue {link}「{sanitize_slack_text(b_item['label'], 60)}」{date_part}）: 自分の操作かを確認してください"
            )
        if len(unanswered_b) > ISSUE_LIST_LIMIT:
            action_lines.append(
                f"• 未回答の通知: ほか {len(unanswered_b) - ISSUE_LIST_LIMIT} 件"
            )
    for label in ongoing_labels:
        action_lines.append(f"• 続いている問題（{label}）: 状況を確認してください")
    for exp in expiries[:EXPIRY_LIST_LIMIT]:
        status_text = "期限切れ" if exp["expired"] else f"残り {exp['days']} 日"
        action_lines.append(
            f"• {exp['name']}（期限 {exp['dateText']}、{status_text}）: 更新してください"
        )
    if len(expiries) > EXPIRY_LIST_LIMIT:
        action_lines.append(f"• 期限が近い項目: ほか {len(expiries) - EXPIRY_LIST_LIMIT} 件")
    if ng_items:
        unique_ng = list(dict.fromkeys(ng_items))
        action_lines.append(
            f"• 日次サマリーの NG（{_format_short_date(date.fromisoformat(ng_date or cert_date))}）: {'、'.join(unique_ng[:10])}"
            + (f" ほか {len(unique_ng) - 10} 件" if len(unique_ng) > 10 else "")
        )
    # 続いているサイト停止は、上の「続いている問題」で数えている。自動停止とは別の問題なので、両方載せる。
    show_recurring = recurring_outage and not (ongoing_outage and outage.get("stage") != "guard")
    if show_recurring:
        action_lines.append(
            f"• 繰り返しているサイト停止（{outage_count} 回）: Claude に調査を依頼してください"
        )
    if record_progress is not None and record_progress["days"] >= RECORD_TARGET_DAYS:
        action_lines.append(
            f"• 2 週間の記録が完了（{record_progress['days']} 日分）: Claude に結果の確認を依頼してください"
        )

    header_action_count = (
        (len(issue_info["unansweredB"]) if issue_info is not None else 0)
        + len(ongoing_labels)
        + len(expiries)
        + (1 if ng_items else 0)
        + (1 if show_recurring else 0)
        + (1 if record_progress is not None and record_progress["days"] >= RECORD_TARGET_DAYS else 0)
    )

    if header_action_count > 0:
        status_phrase = f"対応が {header_action_count} 件あります"
    elif unreadable_lines:
        status_phrase = "わかっている範囲では、対応は不要です"
    else:
        status_phrase = "対応は不要です"

    title_prefix = "【テスト】" if cfg.simulate else ""
    first_line = f"{title_prefix}*ops-watch 週次レポート（{period_text}）｜{status_phrase}*"
    header_lines = [first_line]
    if resend_notice:
        header_lines.insert(0, "再送。同じ内容が 2 通届いていることがあります")
    if late_notice:
        header_lines.append("※定期の時刻より遅れて送信しています。")
    if missed_weeks:
        header_lines.append(f"※送信できなかった週: {'、'.join(missed_weeks)}")
    if not unreadable_lines and header_action_count == 0:
        header_lines.append("確認できなかった項目はありません。")

    blocks: list[dict[str, Any]] = [
        {"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(header_lines), "verbatim": True}}
    ]

    if action_lines:
        blocks.append(_build_section_block("対応が必要な項目", action_lines))

    if unreadable_lines:
        blocks.append(_build_section_block("確認できなかった項目", unreadable_lines))

    # 自動で処理した項目
    auto_lines: list[str] = []
    if outage_count > 0:
        note = "（リセットをしない状態での回数）" if cfg.record else ""
        # 履歴は、レポートを有効にした日からそろっている。
        enabled_raw = weekly_state.get("enabledAt")
        prev_known = isinstance(enabled_raw, str) and parse_timestamp(enabled_raw) <= prev_start_utc
        prev_text = f"前週 {prev_outage_count} 回" if prev_known else "前の週の記録なし"
        auto_lines.append(
            f"• サイト停止: {outage_count} 回{note}（{prev_text}）、合計 {outage_minutes} 分（うち強制再起動の後に復旧 {outage_reset_count} 回）"
        )
    if outage_stats["guard"][0] > 0:
        auto_lines.append(
            f"• {ISSUE_KIND_LABELS['guard_stop']}: {outage_stats['guard'][0]} 回、合計 {outage_stats['guard'][1]} 分"
        )
    if cur["guardCuts"] > 0:
        auto_lines.append(
            f"• ハニーポットの遮断: {cur['guardCuts']} 回"
            + _compare_suffix(cur["guardCuts"], prev["guardCuts"], cur["sources"]["guard_log"]["complete"], prev["sources"]["guard_log"]["complete"], "回", cur["sources"]["guard_log"]["counted"])
        )
    if cur["backupFailed"] > 0:
        ps = cur["sources"].get("prod_status") or {"complete": False, "counted": 0}
        pps = prev["sources"].get("prod_status") or {"complete": False}
        auto_lines.append(
            f"• DB バックアップ失敗: {cur['backupFailed']} 回"
            + _compare_suffix(cur["backupFailed"], prev["backupFailed"], ps["complete"], pps["complete"], "回", ps["counted"])
        )
    svc_ev = cur["serviceEvents"]
    if any(svc_ev.values()):
        parts = [f"{k} {v} 件" for k, v in svc_ev.items() if v > 0]
        auto_lines.append(f"• サービス異常イベント: {'、'.join(parts)}")
    if cur["hcDown"] > 0:
        h_info = cur["sources"]["healthchecks"]
        names = "、".join(f"{nm} {cnt} 回" for nm, cnt in sorted(cur["hcByCheck"].items()) if cnt > 0)
        auto_lines.append(
            f"• ジョブの停止: {cur['hcDown']} 回"
            + _compare_suffix(cur["hcDown"], prev["hcDown"], h_info["complete"], prev["sources"]["healthchecks"]["complete"], "回", h_info["counted"])
            + f"、{sanitize_slack_text(names, 80)}"
        )
    if new_thresholds:
        safe_th = "、".join(sanitize_slack_text(t, 20) for t in new_thresholds)
        auto_lines.append(f"• 費用のしきい値超過: {safe_th}")
    for reason_key, cnt in sorted(cur["fileChanges"].items()):
        label = FILE_REASON_LABELS.get(reason_key, "そのほかのファイル変更")
        p_info = cur["sources"].get("prod") or {"complete": False, "counted": 0}
        pp_info = prev["sources"].get("prod") or {"complete": False}
        auto_lines.append(
            f"• {label}: {cnt} 件"
            + _compare_suffix(cnt, prev["fileChanges"].get(reason_key, 0), p_info["complete"], pp_info["complete"], "件", p_info["counted"])
        )
    for res_key, cnt in sorted(cur["deployResults"].items()):
        auto_lines.append(f"• デプロイ結果（{sanitize_slack_text(res_key, 32)}）: {cnt} 件")
    if close_candidates:
        shown_close = []
        for item in close_candidates[:ISSUE_LIST_LIMIT]:
            label = ISSUE_KIND_LABELS.get(item["kind"], item["kind"])
            at_text = _format_short_jst(parse_timestamp(item["startedAt"]))
            shown_close.append(f"{format_issue_link(cfg.issue_repo, item['number'])} {label}、{at_text} 発生")
        if len(close_candidates) > ISSUE_LIST_LIMIT:
            shown_close.append(f"ほか {len(close_candidates) - ISSUE_LIST_LIMIT} 件")
        auto_lines.append(
            f"• 復旧したためクローズする Issue: {len(close_candidates)} 件（{' / '.join(shown_close)}）"
        )

    # 自分の操作
    own_lines: list[str] = []
    if ack_events:
        shown_acks = []
        for ev in ack_events[:ACK_LIST_LIMIT]:
            cats = ev.get("cat") or []
            cat_label = (
                "アカウント"
                if all(c >= 5 for c in cats)
                else "本番環境"
            )
            shown_acks.append(f"{_format_short_jst(parse_timestamp(ev['at']))} {cat_label}")
        if len(ack_events) > ACK_LIST_LIMIT:
            shown_acks.append(f"ほか {len(ack_events) - ACK_LIST_LIMIT} 件")
        own_lines.append(f"• 「自分の操作」としてクローズした通知: {len(ack_events)} 件（{'、'.join(shown_acks)}）")
    if closed_review_events:
        shown_reviews = []
        for ev in closed_review_events[:ACK_LIST_LIMIT]:
            cats = ev.get("cat") or []
            cat_label = (
                "アカウント"
                if all(c >= 5 for c in cats)
                else "本番環境"
            )
            shown_reviews.append(f"{_format_short_jst(parse_timestamp(ev['at']))} {cat_label}")
        if len(closed_review_events) > ACK_LIST_LIMIT:
            shown_reviews.append(f"ほか {len(closed_review_events) - ACK_LIST_LIMIT} 件")
        own_lines.append(f"• 調査を終えてクローズした通知: {len(closed_review_events)} 件（{'、'.join(shown_reviews)}）")

    if outage_stats["manual"][0] > 0:
        own_lines.append(
            f"• 手動での VM 停止: {outage_stats['manual'][0]} 回、合計 {outage_stats['manual'][1]} 分"
        )

    p_info = cur["sources"].get("prod")
    pp_info = prev["sources"].get("prod")
    if p_info is not None and cur["logins"] > 0:
        last_txt = f"、最終 {_format_short_jst(cur['lastLoginAt'])}" if cur["lastLoginAt"] else ""
        own_lines.append(
            f"• 本番環境へのログイン: {cur['logins']} 回"
            + _compare_suffix(cur["logins"], prev["logins"], p_info["complete"], bool(pp_info and pp_info["complete"]), "回", p_info["counted"]).rstrip("）")
            + f"{last_txt}）"
        )
    if p_info is not None and cur["approvedDeploys"] > 0:
        own_lines.append(
            f"• 承認済みデプロイ: {cur['approvedDeploys']} 回"
            + _compare_suffix(cur["approvedDeploys"], prev["approvedDeploys"], p_info["complete"], bool(pp_info and pp_info["complete"]), "回", p_info["counted"])
        )
    if cur["gcpOps"] > 0:
        gcp_srcs = [s for s in ("gcp_admin", "gcp_prod", "gcp_billing") if s in cur["sources"]]
        gcp_complete = all(cur["sources"][s]["complete"] for s in gcp_srcs)
        gcp_prev_complete = all(prev["sources"][s]["complete"] for s in gcp_srcs)
        gcp_days = min(cur["sources"][s]["counted"] for s in gcp_srcs)
        own_lines.append(
            f"• Google Cloud の操作: {cur['gcpOps']} 件"
            + _compare_suffix(cur["gcpOps"], prev["gcpOps"], gcp_complete, gcp_prev_complete, "件", gcp_days)
        )
    if cur["cfOps"] > 0:
        c_info = cur["sources"]["cloudflare"]
        own_lines.append(
            f"• Cloudflare の操作: {cur['cfOps']} 件"
            + _compare_suffix(cur["cfOps"], prev["cfOps"], c_info["complete"], prev["sources"]["cloudflare"]["complete"], "件", c_info["counted"])
        )
    if cur["tsOps"] > 0:
        t_info = cur["sources"]["tailscale"]
        own_lines.append(
            f"• Tailscale の操作: {cur['tsOps']} 件"
            + _compare_suffix(cur["tsOps"], prev["tsOps"], t_info["complete"], prev["sources"]["tailscale"]["complete"], "件", t_info["counted"])
        )
    if "pulls" in cur["sources"] and cur["pullsMerged"] > 0:
        pr_info = cur["sources"]["pulls"]
        own_lines.append(
            f"• PR のマージ: {cur['pullsMerged']} 件"
            + _compare_suffix(cur["pullsMerged"], prev["pullsMerged"], pr_info["complete"], prev["sources"]["pulls"]["complete"], "件", pr_info["counted"])
        )

    # 7 日分を数えて 0 件だった項目。数えられなかった日や VM のログがない日があれば、0 件とは書かない。
    vm_logs_complete = "prod_status" in cur["sources"] and cur["sources"]["prod_status"]["complete"] and not cur["noHeartbeatDates"]

    def is_complete(*names: str) -> bool:
        return all(n in cur["sources"] and cur["sources"][n]["complete"] for n in names)

    gcp_names = [s for s in ("gcp_admin", "gcp_prod", "gcp_billing") if s in cur["sources"]]
    zero_checks = [
        ("サイト停止", is_complete("guard_log") and not outage_in_week and not isinstance(outage, dict)),
        ("ハニーポットの遮断", is_complete("guard_log") and cur["guardCuts"] == 0),
        ("ジョブの停止", is_complete("healthchecks") and cur["hcDown"] == 0),
        ("バックアップ失敗", vm_logs_complete and cur["backupFailed"] == 0),
        ("本番環境へのログイン", vm_logs_complete and is_complete("prod") and cur["logins"] == 0),
        ("ファイル変更", vm_logs_complete and is_complete("prod") and not cur["fileChanges"]),
        ("デプロイ", vm_logs_complete and is_complete("prod") and not cur["approvedDeploys"] and not cur["deployResults"]),
        ("Google Cloud の操作", bool(gcp_names) and is_complete(*gcp_names) and cur["gcpOps"] == 0),
        ("Cloudflare の操作", is_complete("cloudflare") and cur["cfOps"] == 0),
        ("Tailscale の操作", is_complete("tailscale") and cur["tsOps"] == 0),
        ("PR のマージ", is_complete("pulls") and cur["pullsMerged"] == 0),
    ]
    zeros = [name for name, is_zero in zero_checks if is_zero]
    zero_lines = [f"• 0 件だった項目: {'、'.join(zeros)}"] if zeros else []

    is_quiet = not action_lines and not unreadable_lines and not auto_lines
    if is_quiet:
        quiet_lines = list(own_lines) + zero_lines
        if quiet_lines:
            blocks.append(_build_section_block("今週の記録", quiet_lines))
    else:
        if auto_lines:
            blocks.append(_build_section_block("自動で処理した項目", auto_lines))
        if own_lines:
            blocks.append(_build_section_block("自分の操作", own_lines))
        if zero_lines:
            blocks.append(_build_section_block("0 件だった項目", [f"• {'、'.join(zeros)}"]))

    # 記録だけの期間（record 時のみ）
    if record_progress is not None:
        rec_lines: list[str] = []
        n_total = sum(record_progress["notices"].values())
        if record_progress["notices"]:
            detail = "、".join(
                f"{NOTICE_KIND_LABELS.get(k, k)} {v} 件"
                for k, v in sorted(record_progress["notices"].items())
            )
            rec_lines.append(f"• 送らずに記録した通知: {n_total} 件（{detail}）")
        else:
            rec_lines.append("• 送らずに記録した通知: 0 件")
        rec_lines.append(f"• 自動停止の条件に当てはまった回数: {record_progress['wouldStop']} 回")
        unimp_parts = [
            f"{UNIMPLEMENTED_CONDITION_LABELS[k]} {len(dates)} 件"
            for k, dates in record_progress["unimplemented"].items()
            if dates
        ]
        if unimp_parts:
            rec_lines.append(f"• 未実装の通知条件: {'、'.join(unimp_parts)}")
        blocks.append(
            _build_section_block(
                f"記録だけの期間（{RECORD_TARGET_DAYS} 日のうち {record_progress['days']} 日目）",
                rec_lines,
            )
        )

    # 稼働・状態
    status_lines: list[str] = []
    if issue_info is not None:
        non_record = [i for i in issue_info["openItems"] if not i["isRecord"]]
        parts = []
        if non_record:
            links = [format_issue_link(cfg.issue_repo, i["number"]) for i in non_record[:ISSUE_LIST_LIMIT]]
            if len(non_record) > ISSUE_LIST_LIMIT:
                links.append(f"ほか {len(non_record) - ISSUE_LIST_LIMIT} 件")
            parts.append("、".join(links))
        if issue_info["recordCount"] > 0:
            parts.append(f"記録だけ {issue_info['recordCount']} 件")
        if issue_info["otherCount"] > 0:
            parts.append(f"そのほか {issue_info['otherCount']} 件")
        suffix = f"（{'、'.join(parts)}）" if parts else ""
        status_lines.append(f"• オープン中の Issue: {len(issue_info['openItems'])} 件{suffix}")
    else:
        status_lines.append("• オープン中の Issue: 確認できませんでした")

    if expiries:
        shown_exp = [
            f"{e['name']}（{'期限切れ' if e['expired'] else e['dateText']}）"
            for e in expiries[:EXPIRY_LIST_LIMIT]
        ]
        if len(expiries) > EXPIRY_LIST_LIMIT:
            shown_exp.append(f"ほか {len(expiries) - EXPIRY_LIST_LIMIT} 件")
        status_lines.append(f"• 30 日以内の期限: {'、'.join(shown_exp)}")
    else:
        status_lines.append("• 30 日以内の期限: なし")

    # 要確認の集計（項目名と日数のみ。同じ日の重複は 1 日と数える）
    warn_stats: dict[str, dict[str, Any]] = {}
    for _, daily in cur["dailySummaries"]:
        seen_today: set[str] = set()
        for entry in (daily.get("health") or {}).get("lines") or []:
            if entry.get("level") == "要確認":
                nm = entry.get("name", "一覧にない項目")
                st = warn_stats.setdefault(nm, {"days": 0, "count": None})
                if nm not in seen_today:
                    st["days"] += 1
                    seen_today.add(nm)
                if _is_non_bool_int(entry.get("count")):
                    st["count"] = entry["count"]
    # 週の途中で NG になり、最後の要約までに直ったもの（残っているものは「対応が必要な項目」に載る）
    resolved_ng: dict[str, int] = {}
    for _, daily in cur["dailySummaries"]:
        names = {e.get("name", "一覧にない項目") for e in (daily.get("health") or {}).get("lines") or [] if e.get("level") == "NG"}
        for nm in names - set(ng_items):
            resolved_ng[nm] = resolved_ng.get(nm, 0) + 1
    if resolved_ng:
        shown_ng = [f"{nm}（7 日中 {cnt} 日）" for nm, cnt in sorted(resolved_ng.items(), key=lambda kv: (-kv[1], kv[0]))]
        if len(shown_ng) > WARN_LIST_LIMIT:
            shown_ng = shown_ng[:WARN_LIST_LIMIT] + [f"ほか {len(resolved_ng) - WARN_LIST_LIMIT} 件"]
        status_lines.append(f"• 解消した NG: {'、'.join(shown_ng)}")

    if warn_stats:
        w_parts = []
        items_sorted = sorted(warn_stats.items(), key=lambda kv: (-kv[1]["days"], kv[0]))
        for nm, info in items_sorted[:WARN_LIST_LIMIT]:
            cnt_txt = f" {info['count']} 件" if info["count"] is not None else ""
            w_parts.append(f"{nm}{cnt_txt}（7 日中 {info['days']} 日）")
        if len(items_sorted) > WARN_LIST_LIMIT:
            w_parts.append(f"ほか {len(items_sorted) - WARN_LIST_LIMIT} 件")
        status_lines.append(f"• 要確認: {'、'.join(w_parts)}")

    if "prod_status" in cur["sources"]:
        summary_days = len(cur["dailySummaries"])
        if summary_days == 7:
            status_lines.append("• 日次サマリー: 7 日分すべて届いています")
        else:
            extra = f"（最新は {_format_short_date(date.fromisoformat(latest_daily_date))} 分）" if latest_daily_date else ""
            status_lines.append(f"• 日次サマリー: 7 日中 {summary_days} 日分が届いています{extra}")
        if cur["noHeartbeatDates"]:
            missed_hb = "・".join(_format_short_date(date.fromisoformat(d)) for d in cur["noHeartbeatDates"])
            status_lines.append(f"• VM のログが届いていない日: {missed_hb}（この日の本番環境の件数はわかりません）")

    # リソース（最小メモリ・最後のディスク使用率）
    mem_candidates: list[tuple[int, str | None]] = []
    disk_val: int | float | None = None
    for _, daily in cur["dailySummaries"]:
        m = daily.get("mem_available_min_mib")
        if _is_non_bool_int(m):
            mem_candidates.append((m, daily.get("mem_available_min_at")))
        d = daily.get("disk_used_percent")
        if isinstance(d, (int, float)) and not isinstance(d, bool):
            disk_val = d
    res_parts = []
    if mem_candidates:
        min_mem, min_at = min(mem_candidates, key=lambda x: x[0])
        at_txt = f"（{_format_short_jst(parse_timestamp(min_at))}）" if min_at else ""
        res_parts.append(f"空きメモリ最小 {min_mem}MiB{at_txt}")
    if disk_val is not None:
        res_parts.append(f"ディスク {disk_val}%")
    if res_parts:
        status_lines.append(f"• リソース: {'、'.join(res_parts)}")

    blocks.append(_build_section_block("稼働・状態", status_lines))

    # 無効なソースのまとめ
    disabled_sources = [SOURCE_DISPLAY_NAMES[s] for s in ALL_WEEKLY_SOURCES if s not in enabled_sources]
    if disabled_sources:
        blocks.append(
            _build_section_block("無効な項目", [f"• {'、'.join(disabled_sources)}"])
        )

    blocks = _trim_blocks_to_total_limit(blocks)
    return first_line, blocks, close_candidates, new_keep_open


# ---- I/O 連携（Watch から呼ばれる） ----


def _compute_next_action_at(
    cfg: Any,
    weekly_state: dict[str, Any],
    notify_cfg: dict[str, str | None] | None,
    now: datetime,
) -> datetime:
    """次に ops-weekly.json を読み直すべき時刻を返す。"""
    candidates: list[datetime] = []

    if weekly_state.get("closing") and not cfg.simulate:
        return now

    report = weekly_state["report"]
    if report.get("sending") is not None:
        return now

    enabled_at = parse_timestamp(weekly_state["enabledAt"]) if weekly_state.get("enabledAt") else now
    mon, sun = last_finished_week(now)
    _, sun_end = day_bounds_utc(sun.isoformat())
    today_jst = now.astimezone(JST).date()
    next_count_at = datetime(
        today_jst.year, today_jst.month, today_jst.day, DAY_COUNT_HOUR_JST, 0, 0, tzinfo=JST
    ).astimezone(timezone.utc)
    if now >= next_count_at:
        next_count_at += timedelta(days=1)
    candidates.append(next_count_at)

    # 未完了の日次集計があれば 5 分後（失敗単位は retryAt）
    enabled_sources = enabled_sources_for_cfg(cfg, notify_cfg)
    start_date = max(
        enabled_at.astimezone(JST).date() - timedelta(days=INITIAL_LOOKBACK_DAYS),
        today_jst - timedelta(days=MAX_RETRY_AGE_DAYS),
    )
    days_map = weekly_state.get("days") or {}
    prod_blocked = False
    d = start_date
    while d < today_jst:
        d_str = d.isoformat()
        if is_counting_day_ready(d_str, now):
            day_data = days_map.get(d_str) or {}
            for src in enabled_sources:
                # 本番環境のログは日の順に数えるので、前の日のやり直しを待つ間は、後の日を数えない。
                if src == "prod" and prod_blocked:
                    continue
                rec = day_data.get(src)
                if rec is None:
                    return now
                if rec.get("status") == "failed":
                    retry_raw = rec.get("retryAt")
                    if isinstance(retry_raw, str):
                        candidates.append(parse_timestamp(retry_raw))
                        prod_blocked = prod_blocked or src == "prod"
        d += timedelta(days=1)

    if sun_end > enabled_at and report.get("lastWeek") != mon.isoformat():
        monday_date = sun + timedelta(days=1)
        ready_at = datetime(
            monday_date.year, monday_date.month, monday_date.day,
            REPORT_READY_HOUR_JST, REPORT_READY_MINUTE_JST, 0, tzinfo=JST,
        ).astimezone(timezone.utc)
        if now >= ready_at:
            return now
        candidates.append(ready_at)

    return min(candidates) if candidates else (now + timedelta(hours=1))


def prefetch_for_heartbeat(watch: Any) -> None:
    """ハートビート前に必要なら ops-weekly.json を 1 回だけ読む。"""
    watch._weekly_prefetched = None
    watch._weekly_load_failed = False
    watch._weekly_generation = 0

    if not watch.cfg.weekly_report:
        return

    now = watch.now()
    cache_key = watch.cfg.state_bucket
    next_at = _NEXT_ACTION_AT.get(cache_key)
    if next_at is not None and now < next_at:
        return

    # レポートを始めない時刻を過ぎていても、未送信に気づくために読む。
    if now >= watch.started + timedelta(seconds=WEEKLY_READ_CUTOFF_SECONDS):
        watch.log("WARN: weekly_state_read_skipped")
        watch._weekly_load_failed = True
        return
    deadline = now + timedelta(seconds=WEEKLY_CALL_TIMEOUT_SECONDS)

    try:
        raw, gen = watch.api.read_weekly_state(deadline=deadline)
    except Exception as exc:
        watch.log(f"ERROR: read_weekly_state {type(exc).__name__}")
        watch._weekly_load_failed = True
        return

    watch._weekly_prefetched = load_weekly_state_safely(raw, now, watch.log)
    watch._weekly_generation = gen


def should_hold_heartbeat(watch: Any) -> bool:
    """送るべき週のレポートが月曜 12:00 JST を過ぎても未送信なら True を返す。"""
    if not watch.cfg.weekly_report:
        return False
    if getattr(watch, "_weekly_load_failed", False):
        return True
    state = getattr(watch, "_weekly_prefetched", None)
    if not isinstance(state, dict):
        return False
    now = watch.now()
    enabled_raw = state.get("enabledAt")
    if not isinstance(enabled_raw, str):
        return False
    enabled_at = parse_timestamp(enabled_raw)
    mon, sun = last_finished_week(now)
    _, sun_end = day_bounds_utc(sun.isoformat())
    if sun_end <= enabled_at:
        return False
    if state["report"].get("lastWeek") == mon.isoformat():
        return False
    monday_date = sun + timedelta(days=1)
    hold_jst = datetime(
        monday_date.year, monday_date.month, monday_date.day,
        REPORT_HEARTBEAT_HOLD_HOUR_JST, 0, 0, tzinfo=JST,
    ).astimezone(timezone.utc)
    return now >= hold_jst


def _save_weekly_state(watch: Any, state: dict[str, Any], generation: int, deadline: datetime) -> int:
    """状態を保存して新しい generation を返す。失敗したら、保存していない状態で続けないように例外にする。"""
    from decide import StateConflictError

    try:
        return watch.api.write_weekly_state(state, generation, deadline=deadline)
    except StateConflictError as exc:
        watch.log("WARN: weekly_state_conflict")
        raise WeeklySaveError from exc
    except Exception as exc:
        watch.log(f"WARN: write_weekly_state {type(exc).__name__}")
        raise WeeklySaveError from exc


def _fetch_open_issues(api: Any, token: str, deadline: datetime) -> list[dict[str, Any]] | None:
    items: list[dict[str, Any]] = []
    max_pages = MAX_OPEN_ISSUES // ISSUES_PER_PAGE
    try:
        for page in range(1, max_pages + 1):
            batch = api.list_open_issues_page(
                token, page=page, per_page=ISSUES_PER_PAGE, deadline=deadline
            )
            if not isinstance(batch, list):
                return None
            items.extend(batch)
            if len(batch) < ISSUES_PER_PAGE:
                break
        return items[:MAX_OPEN_ISSUES]
    except Exception:
        return None


def _fetch_monday_daily(
    cfg: Any,
    api: Any,
    *,
    vm_id: str,
    monday_str: str,
    deadline: datetime,
    now_fn: Any,
) -> dict[str, Any] | None:
    start, end = day_bounds_utc(monday_str)
    resource = f"projects/{cfg.prod}"
    daily_log = f"projects/{cfg.prod}/logs/portfolio-daily"

    def fetch_page(s: datetime, e: datetime, tok: str | None):
        f_expr = (
            'resource.type="gce_instance" '
            f'AND resource.labels.instance_id="{vm_id}" '
            f'AND logName="{daily_log}" '
            f'AND receiveTimestamp >= "{format_utc(s)}" '
            f'AND receiveTimestamp < "{format_utc(e)}"'
        )
        return api.list_log_page_weekly(
            resource,
            f_expr,
            page_size=LOG_PAGE_SIZE,
            page_token=tok,
            order_by="timestamp asc",
            deadline=deadline,
        )

    try:
        entries = read_log_range_split(
            fetch_page,
            start,
            end,
            max_pages=LOG_MAX_PAGES_PER_RANGE,
            deadline=deadline,
            now_fn=now_fn,
        )
    except Exception:
        return None

    candidates: list[tuple[str, str, int, dict[str, Any]]] = []
    for idx, entry in enumerate(entries):
        parsed = parse_daily_summary(entry.get("jsonPayload"), monday_str)
        if parsed is not None:
            candidates.append((str(entry.get("receiveTimestamp") or ""), str(entry.get("timestamp") or ""), idx, parsed))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    return candidates[-1][3]


def _run_daily_counting(
    watch: Any,
    state: dict[str, Any],
    generation: int,
    *,
    enabled_sources: list[str],
    notify_cfg: dict[str, str | None] | None,
    deadline: datetime,
) -> tuple[dict[str, Any], int]:
    cfg = watch.cfg
    now = watch.now()
    today_jst = now.astimezone(JST).date()
    enabled_at = parse_timestamp(state["enabledAt"])
    start_date = max(
        enabled_at.astimezone(JST).date() - timedelta(days=INITIAL_LOOKBACK_DAYS),
        today_jst - timedelta(days=MAX_RETRY_AGE_DAYS),
    )
    days_map = state.setdefault("days", {})
    failed_sources_this_run: set[str] = set()
    prod_blocked = False
    counted_in_this_run = False
    # 失敗の記録は、集計の時間を使い切った後でも残す。
    save_deadline = watch.started + timedelta(seconds=WEEKLY_SEND_CUTOFF_SECONDS)
    vm_id: str | None = None
    vm_lookup_failed = False

    def ensure_vm_id() -> str | None:
        nonlocal vm_id, vm_lookup_failed
        if vm_id is not None:
            return vm_id
        if vm_lookup_failed:
            return None
        try:
            vm = watch.api.get_vm_weekly(deadline=deadline)
            raw_id = vm.get("id") if isinstance(vm, dict) else None
            if raw_id is not None and re.fullmatch(r"[0-9]+", str(raw_id)):
                vm_id = str(raw_id)
                return vm_id
        except Exception:
            pass
        vm_lookup_failed = True
        return None

    acked_keys = _acked_finding_keys_from_state(watch.state)
    gh_token = notify_cfg.get("github_token") if isinstance(notify_cfg, dict) else None
    gh_settings_token = notify_cfg.get("github_settings_token") if isinstance(notify_cfg, dict) else None
    cf_token = notify_cfg.get("cloudflare_api_token") if isinstance(notify_cfg, dict) else None
    hc_key = notify_cfg.get("healthchecks_api_key") if isinstance(notify_cfg, dict) else None

    d = start_date
    while d < today_jst:
        if watch.now() >= deadline:
            break
        d_str = d.isoformat()
        if not is_counting_day_ready(d_str, watch.now()):
            break
        day_data = days_map.setdefault(d_str, {})
        # その日に有効だったソースを残すため、後から設定を変えても上書きしない。
        day_data.setdefault("_enabled", list(enabled_sources))
        day_data.setdefault("_recordEligible", is_cfg_record_eligible(cfg))

        for src in enabled_sources:
            if watch.now() >= deadline:
                return state, generation
            if src in failed_sources_this_run:
                continue
            if src == "prod" and prod_blocked:
                continue

            rec = day_data.get(src)
            if isinstance(rec, dict) and rec.get("status") == "counted":
                continue

            if isinstance(rec, dict) and rec.get("status") == "failed":
                retry_raw = rec.get("retryAt")
                if retry_raw is None:
                    continue
                if watch.now() < parse_timestamp(retry_raw):
                    if src == "prod":
                        first_failed = parse_timestamp(rec["firstFailedAt"])
                        if watch.now() - first_failed >= PROD_DAY_GIVEUP_AGE:
                            rec["retryAt"] = None
                            generation = _save_weekly_state(watch, state, generation, deadline)
                            continue
                        prod_blocked = True
                    continue

            try:
                if src == "prod":
                    vid = ensure_vm_id()
                    if vid is None:
                        raise RuntimeError("vm_id_unavailable")
                    counts, new_prod_eval = _count_prod_day(
                        cfg,
                        watch.api,
                        vm_id=vid,
                        date_str=d_str,
                        prod_eval=state.get("prodEval"),
                        acked_keys=acked_keys,
                        token=gh_token,
                        deadline=deadline,
                        now_fn=watch.now,
                    )
                    if counts is None:
                        raise RuntimeError("deploy_unreachable")
                    state["prodEval"] = new_prod_eval
                elif src == "prod_status":
                    vid = ensure_vm_id()
                    if vid is None:
                        raise RuntimeError("vm_id_unavailable")
                    counts = _count_prod_status_day(
                        cfg,
                        watch.api,
                        vm_id=vid,
                        date_str=d_str,
                        deadline=deadline,
                        now_fn=watch.now,
                    )
                elif src in ACCOUNT_LOG_SOURCES:
                    counts = _count_account_source_day(
                        cfg,
                        watch.api,
                        source=src,
                        date_str=d_str,
                        cf_token=cf_token,
                        deadline=deadline,
                        now_fn=watch.now,
                    )
                elif src == "guard_log":
                    prev_d_str = (d - timedelta(days=1)).isoformat()
                    prev_guard = (days_map.get(prev_d_str) or {}).get("guard_log") or {}
                    prev_last_raw = (prev_guard.get("counts") or {}).get("lastRunAt")
                    prev_last_dt = parse_timestamp(prev_last_raw) if isinstance(prev_last_raw, str) else None
                    counts = _count_guard_log_day(
                        cfg,
                        watch.api,
                        date_str=d_str,
                        prev_last_run_at=prev_last_dt,
                        deadline=deadline,
                        now_fn=watch.now,
                    )
                elif src == "healthchecks":
                    if not hc_key:
                        raise ValueError("missing_hc_key")
                    counts = _count_healthchecks_day(
                        watch.api,
                        api_key=hc_key,
                        date_str=d_str,
                        deadline=deadline,
                    )
                elif src == "pulls":
                    counts = _count_pulls_day(
                        cfg,
                        watch.api,
                        date_str=d_str,
                        token=gh_settings_token or gh_token,
                        deadline=deadline,
                    )
                else:
                    continue
            except Exception as exc:
                if watch.now() >= deadline and counted_in_this_run:
                    # 残り時間が足りなかっただけなので、失敗にせず、次の実行で始めから使って数える。
                    return state, generation
                watch.log(f"WARN: weekly_count source={src} date={d_str} error={type(exc).__name__}")
                failed_sources_this_run.add(src)
                cur_now = watch.now()
                first_failed_str = (
                    rec["firstFailedAt"]
                    if isinstance(rec, dict) and isinstance(rec.get("firstFailedAt"), str)
                    else format_utc(cur_now)
                )
                give_up = (
                    src == "prod"
                    and cur_now - parse_timestamp(first_failed_str) >= PROD_DAY_GIVEUP_AGE
                )
                day_data[src] = {
                    "status": "failed",
                    "firstFailedAt": first_failed_str,
                    "retryAt": None if give_up else format_utc(cur_now + RETRY_INTERVAL),
                }
                if src == "prod" and not give_up:
                    prod_blocked = True
                generation = _save_weekly_state(watch, state, generation, save_deadline)
                continue

            day_data[src] = {"status": "counted", "counts": counts}
            counted_in_this_run = True
            generation = _save_weekly_state(watch, state, generation, save_deadline)

        d += timedelta(days=1)

    return state, generation


def _diff_thresholds(
    state: dict[str, Any],
    month_state: dict[str, Any] | None,
) -> tuple[list[str], dict[str, Any]]:
    prev = state.get("thresholds") or {"month": None, "sent": []}
    if not isinstance(month_state, dict) or not month_state:
        return [], prev
    month = month_state.get("costIntervalStart")
    sent = month_state.get("sentThresholds")
    if not isinstance(month, str) or not isinstance(sent, list):
        return [], prev
    clean_sent = [str(x) for x in sent]
    if prev.get("month") != month:
        new_items = list(clean_sent)
    else:
        seen = set(prev.get("sent") or [])
        new_items = [x for x in clean_sent if x not in seen]
    return new_items, {"month": month, "sent": clean_sent}


def _maybe_send_report(
    watch: Any,
    state: dict[str, Any],
    generation: int,
    *,
    enabled_sources: list[str],
    notify_cfg: dict[str, str | None] | None,
    deadline: datetime,
) -> tuple[dict[str, Any], int]:
    cfg = watch.cfg
    now = watch.now()
    # 残り時間が短いと、情報の欠けたレポートになる。集計を終えた次の実行で始めから使う。
    if now + timedelta(seconds=WEEKLY_SEND_MIN_SECONDS) > deadline:
        return state, generation

    report = state["report"]
    # 送信の結果は、集計の時間を使い切った後でも残す。
    save_deadline = watch.started + timedelta(seconds=WEEKLY_SEND_CUTOFF_SECONDS + WEEKLY_CALL_TIMEOUT_SECONDS)
    enabled_at = parse_timestamp(state["enabledAt"])
    mon, sun = last_finished_week(now)
    _, sun_end = day_bounds_utc(sun.isoformat())
    if sun_end <= enabled_at:
        return state, generation

    week_str = mon.isoformat()
    if report.get("lastWeek") == week_str:
        return state, generation

    # 送れなかった週があれば列挙
    missed_weeks: list[str] = []
    if isinstance(report.get("lastWeek"), str):
        cursor = date.fromisoformat(report["lastWeek"]) + timedelta(days=7)
    else:
        # まだ 1 通も送っていなければ、有効にした日を含む週から数える。
        cursor = week_start_for_date(enabled_at.astimezone(JST).date())
    while cursor < mon:
        missed_weeks.append(f"{_format_short_date(cursor)}〜{_format_short_date(cursor + timedelta(days=6))}")
        cursor += timedelta(days=7)

    monday_date = sun + timedelta(days=1)
    now_jst = now.astimezone(JST)
    is_monday = now_jst.date() == monday_date
    is_past_monday = now_jst.date() > monday_date

    ready_at = datetime(
        monday_date.year, monday_date.month, monday_date.day,
        REPORT_READY_HOUR_JST, REPORT_READY_MINUTE_JST, 0, tzinfo=JST,
    ).astimezone(timezone.utc)
    force_at = datetime(
        monday_date.year, monday_date.month, monday_date.day,
        REPORT_FORCE_HOUR_JST, REPORT_FORCE_MINUTE_JST, 0, tzinfo=JST,
    ).astimezone(timezone.utc)

    if not is_past_monday and now < ready_at:
        return state, generation

    if is_past_monday and report.get("lateStartedAt") is None:
        report["lateStartedAt"] = format_utc(now)
        generation = _save_weekly_state(watch, state, generation, deadline)

    # 7 日分が確定済みか
    days_map = state.get("days") or {}
    all_days_terminal = True
    for d_str in week_dates(mon):
        day = days_map.get(d_str) or {}
        for src in enabled_sources:
            rec = day.get(src)
            if not isinstance(rec, dict):
                all_days_terminal = False
                break
            if rec.get("status") == "failed" and rec.get("retryAt") is not None:
                all_days_terminal = False
                break
        if not all_days_terminal:
            break

    # 月曜の毎日の要約は 7:30〜9:30 に実行のたびに 1 回だけ探す。
    monday_summary: dict[str, Any] | None = None
    existing_md = report.get("mondayDaily")
    if isinstance(existing_md, dict) and existing_md.get("week") == monday_date.isoformat():
        monday_summary = existing_md.get("summary")
    elif is_monday and ready_at <= now < force_at and cfg.log_heartbeat_filter:
        try:
            vm = watch.api.get_vm_weekly(deadline=deadline)
            vid = str(vm.get("id")) if isinstance(vm, dict) and vm.get("id") is not None else None
        except Exception:
            vid = None
        if vid and re.fullmatch(r"[0-9]+", vid):
            fetched_md = _fetch_monday_daily(
                cfg,
                watch.api,
                vm_id=vid,
                monday_str=monday_date.isoformat(),
                deadline=deadline,
                now_fn=watch.now,
            )
            if fetched_md is not None:
                monday_summary = fetched_md
                report["mondayDaily"] = {
                    "week": monday_date.isoformat(),
                    "summary": fetched_md,
                }
                generation = _save_weekly_state(watch, state, generation, deadline)

    if is_monday and now < force_at:
        need_monday_daily = bool(cfg.log_heartbeat_filter)
        if not all_days_terminal or (need_monday_daily and monday_summary is None):
            return state, generation
    elif is_past_monday:
        late_started = parse_timestamp(report["lateStartedAt"])
        if not all_days_terminal and now - late_started < LATE_SEND_DELAY:
            return state, generation

    if not isinstance(notify_cfg, dict):
        return state, generation

    # 送る直前の情報収集
    gh_token = notify_cfg.get("github_token")
    open_issues: list[dict[str, Any]] | None = None
    if gh_token:
        open_issues = _fetch_open_issues(watch.api, gh_token, deadline)
    if open_issues is None and is_monday and now < force_at:
        return state, generation

    month_state: dict[str, Any] | None = None
    month_state_failed = False
    try:
        month_state = watch.api.read_month_state_weekly(deadline=deadline)
    except Exception as exc:
        watch.log(f"WARN: weekly_read_month_state {type(exc).__name__}")
        month_state_failed = True
        if is_monday and now < force_at:
            return state, generation
    new_thresholds, next_thresholds = _diff_thresholds(state, month_state)

    sending = report.get("sending")
    is_resend = isinstance(sending, dict) and sending.get("week") == week_str
    if is_resend and sending["attempt"] >= 2:
        # 送り直しの途中でも止まった。3 通目は送らず、この週は終わりにする。
        watch.log("WARN: weekly_slack_unknown_after_retry")
        report["lastWeek"] = week_str
        report["sending"] = None
        report["lateStartedAt"] = None
        generation = _save_weekly_state(watch, state, generation, save_deadline)
        return state, generation
    attempt = 2 if is_resend else 1
    late_notice = bool(is_past_monday or (is_resend and sending.get("lateNotice")))
    if is_resend and sending.get("missedWeeks"):
        missed_weeks = list(sending["missedWeeks"])

    first_line, blocks, close_candidates, new_keep_open = build_weekly_report(
        cfg=cfg,
        weekly_state=state,
        ops_state=watch.state,
        monday=mon,
        enabled_sources=enabled_sources,
        open_issues=open_issues,
        monday_daily=monday_summary,
        new_thresholds=new_thresholds,
        now=watch.now(),
        late_notice=late_notice,
        missed_weeks=missed_weeks,
        resend_notice=is_resend,
        thresholds_failed=month_state_failed,
    )

    if watch.now() >= watch.started + timedelta(seconds=WEEKLY_SEND_CUTOFF_SECONDS):
        return state, generation

    # 送信前に「送信中」を保存する。保存できなければ送らない。
    report["sending"] = {
        "week": week_str,
        "attempt": attempt,
        "at": format_utc(watch.now()),
        "lateNotice": late_notice,
        "missedWeeks": list(missed_weeks),
    }
    generation = _save_weekly_state(watch, state, generation, deadline)

    result = watch.api.slack_weekly(
        notify_cfg["slack_webhook_url"],
        first_line,
        blocks=blocks,
        deadline=min(
            watch.now() + timedelta(seconds=WEEKLY_CALL_TIMEOUT_SECONDS),
            watch.started + timedelta(seconds=WEEKLY_SEND_CUTOFF_SECONDS),
        ),
    )

    def mark_sent() -> None:
        report["lastWeek"] = week_str
        report["sending"] = None
        report["lateStartedAt"] = None
        if month_state is not None:
            state["thresholds"] = next_thresholds
        keep_set = set(state["keepOpen"])
        for num in new_keep_open:
            if num not in keep_set:
                state["keepOpen"].append(num)
                keep_set.add(num)
        existing_closing = {item["number"] for item in state["closing"]}
        if not cfg.simulate:
            for cand in close_candidates:
                if cand["number"] not in existing_closing and cand["number"] not in keep_set:
                    state["closing"].append({
                        "number": cand["number"],
                        "kind": cand["kind"],
                        "commented": False,
                    })
                    existing_closing.add(cand["number"])

    if result == "ok":
        mark_sent()
        generation = _save_weekly_state(watch, state, generation, save_deadline)
    elif result == "failed":
        # 送り直しが失敗したときも、1 通目が届いているおそれは残るので、「再送」の扱いを続ける。
        report["sending"] = sending if is_resend else None
        generation = _save_weekly_state(watch, state, generation, save_deadline)
    # 結果がわからないときは「送信中」を残す。次の実行で、1 回目なら送り直し、2 回目なら終わりにする。

    return state, generation


def _process_closing_issues(
    watch: Any,
    state: dict[str, Any],
    generation: int,
    *,
    notify_cfg: dict[str, str | None] | None,
    deadline: datetime,
) -> tuple[dict[str, Any], int]:
    if watch.cfg.simulate:
        return state, generation
    closing = state.get("closing")
    if not closing or not isinstance(notify_cfg, dict):
        return state, generation
    token = notify_cfg.get("github_token")
    if not token:
        return state, generation

    active_issue_nums: set[int] = set()
    issues = watch.state.get("issues")
    if isinstance(issues, dict):
        for rec in issues.values():
            if not isinstance(rec, dict):
                continue
            recovered_raw = rec.get("recoveredAt")
            if recovered_raw is None or watch.now() - parse_timestamp(recovered_raw) < ISSUE_CLOSE_AFTER:
                num = rec.get("number")
                if _is_non_bool_int(num):
                    active_issue_nums.add(num)

    processed = 0
    for item in list(closing):
        if processed >= CLOSE_PER_RUN_LIMIT or watch.now() >= deadline:
            break
        num = item["number"]
        kind = item["kind"]

        # 24 時間以内に再発して同じ Issue が使われているなら、閉じずに外す。
        if num in active_issue_nums:
            closing.remove(item)
            generation = _save_weekly_state(watch, state, generation, deadline)
            continue

        processed += 1
        try:
            issue = watch.api.get_issue_weekly(token, num, deadline=deadline)
        except Exception as exc:
            if getattr(getattr(exc, "response", None), "status_code", None) not in (404, 410):
                watch.log(f"WARN: weekly_get_issue {type(exc).__name__}")
                continue
            # 削除された Issue は、閉じられたものとして外す。
            issue = {"state": "closed"}

        if isinstance(issue, dict) and issue.get("state") == "closed":
            closing.remove(item)
            generation = _save_weekly_state(watch, state, generation, deadline)
            continue

        if not item.get("commented"):
            label = ISSUE_KIND_LABELS.get(kind, kind)
            body = f"復旧から 24 時間以上経過し、週次レポートに掲載したためクローズします（{label}）。"
            try:
                watch.api.create_comment_weekly(token, num, body, deadline=deadline)
            except Exception as exc:
                watch.log(f"WARN: weekly_comment_issue {type(exc).__name__}")
                continue
            item["commented"] = True
            generation = _save_weekly_state(watch, state, generation, deadline)

        try:
            watch.api.close_issue_weekly(token, num, deadline=deadline)
        except Exception as exc:
            watch.log(f"WARN: weekly_close_issue {type(exc).__name__}")
            continue

        closing.remove(item)
        generation = _save_weekly_state(watch, state, generation, deadline)

    return state, generation


def _load_notify_quietly(watch: Any) -> dict[str, str | None] | None:
    """通知の設定を返す。レポートの処理での失敗は、監視の結果（watch.healthy）に影響させない。"""
    if watch.notify_cfg is None and not watch.notify_load_failed:
        from decide import parse_notify

        try:
            watch.notify_cfg = parse_notify(watch.api.read_config())
        except Exception as exc:
            watch.log(f"WARN: weekly_read_config {type(exc).__name__}")
    return watch.notify_cfg


def maybe_run_weekly(watch: Any) -> None:
    """Watch.run() の最後から呼ばれる週次レポート処理。例外は内部で捕捉する。"""
    if not watch.cfg.weekly_report:
        return
    try:
        if getattr(watch, "_weekly_load_failed", False):
            return
        state = getattr(watch, "_weekly_prefetched", None)
        if state is None:
            return
        generation = int(getattr(watch, "_weekly_generation", 0))
        now = watch.now()
        if now >= watch.started + timedelta(seconds=WEEKLY_START_CUTOFF_SECONDS):
            return

        deadline = min(
            now + timedelta(seconds=WEEKLY_BUDGET_SECONDS),
            watch.started + timedelta(seconds=WEEKLY_SEND_CUTOFF_SECONDS),
        )

        # recordStartedAt の更新
        meta_changed = False
        if watch.cfg.record:
            if state.get("recordStartedAt") is None:
                state["recordStartedAt"] = format_utc(watch.started)
                meta_changed = True
        elif state.get("recordStartedAt") is not None:
            state["recordStartedAt"] = None
            meta_changed = True
        before_days = len(state.get("days") or {})
        prune_old_days(state, now)
        if len(state.get("days") or {}) != before_days:
            meta_changed = True
        if meta_changed:
            generation = _save_weekly_state(watch, state, generation, deadline)

        notify_cfg = _load_notify_quietly(watch)
        if notify_cfg is None:
            # 設定を読めないと、数える項目とトークンが決まらない。次の実行でやり直す。
            return
        enabled_sources = enabled_sources_for_cfg(watch.cfg, notify_cfg)

        # 1. 前日までの集計
        state, generation = _run_daily_counting(
            watch,
            state,
            generation,
            enabled_sources=enabled_sources,
            notify_cfg=notify_cfg,
            deadline=deadline,
        )

        # 2. レポート送信（集計とは別に 25 秒まで使う）
        deadline = min(
            watch.now() + timedelta(seconds=WEEKLY_BUDGET_SECONDS),
            watch.started + timedelta(seconds=WEEKLY_SEND_CUTOFF_SECONDS),
        )
        state, generation = _maybe_send_report(
            watch,
            state,
            generation,
            enabled_sources=enabled_sources,
            notify_cfg=notify_cfg,
            deadline=deadline,
        )

        # 3. 復旧済み Issue のクローズ
        state, generation = _process_closing_issues(
            watch,
            state,
            generation,
            notify_cfg=notify_cfg,
            deadline=deadline,
        )

        _NEXT_ACTION_AT[watch.cfg.state_bucket] = _compute_next_action_at(
            watch.cfg, state, notify_cfg, watch.now()
        )
    except WeeklySaveError:
        # 理由は保存のときにログに書いている。_NEXT_ACTION_AT を変えないので、次の実行で読み直す。
        return
    except Exception as exc:
        watch.log(f"ERROR: weekly {type(exc).__name__}")
