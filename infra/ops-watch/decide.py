"""サイトの外からの確認、VM リセットの判定、状態管理、Slack 通知の文面。

標準ライブラリのみを使い、外部の呼び出しは引数で受け取る。
"""

from __future__ import annotations

from copy import deepcopy
import calendar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import re
from typing import Any
import unicodedata
from urllib.parse import urlsplit

from account_detect import (
    AccountDetectConfig,
    parse_account_detect_env,
    failing_account_sources,
    prepare_account_detect_for_mode_switch,
)
from alerts import (
    BUTTON_STOP_GRACE,
    STOPPING_STATUSES,
    AlertCoordinator,
    get_recent_ops_stop_status,
    is_valid_https_url,
    validate_alerts_state,
)
from issues import (
    ACCOUNT_ISSUE_KINDS,
    ISSUE_TITLES,
    JST,
    KNOWN_VM_STATUSES,
    RUNNING_STATUSES,
    STOP_AUDIT_METHODS,
    STOPPED_STATUSES,
    TRANSITION_STATUSES,
    append_history,
    format_jst,
    format_utc,
    is_valid_issue_kind,
    needs_daily_update,
    needs_new_issue,
    parse_timestamp,
    queue_issue_update,
    retire_issue_record,
    sanitize_error_name,
    sanitize_vm_status,
    summarize_audit_operations,
    sync_issues,
    validate_history,
    validate_retired_issues,
)
from prod_detect import parse_known_logins

DEADLINE_SECONDS = 130
MIN_FAIL_GAP = timedelta(minutes=4)
MAX_FAIL_GAP = timedelta(minutes=15)
RESET_COOLDOWN = timedelta(hours=24)
TRANSITION_WAIT_LIMIT = timedelta(minutes=30)
LOG_GAP_WINDOW = timedelta(minutes=30)
LOG_GAP_WINDOW_MINUTES = 30
TOKEN_CHECK_INTERVAL = timedelta(hours=24)
TOKEN_EXPIRY_WARN = timedelta(days=7)

_ALLOWED_ERROR_TYPES = frozenset({"タイムアウト", "接続の失敗", "レスポンス形式が不正"})
_HTTP_ERROR_RE = re.compile(r"^HTTP [1-5][0-9]{2}$")
_VALID_STAGES = frozenset({"counting", "reset", "waiting", "notified", "guard", "manual"})
_VALID_MODES = frozenset({"simulate", "record", "on"})
_PROJECT_RE = r"[a-z][a-z0-9-]{4,28}[a-z0-9]"
_BUCKET_RE = r"[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]"
_ZONE_RE = r"[a-z]+-[a-z]+[0-9]+-[a-z]"
_VM_NAME_RE = r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?"
_REPO_RE = r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+"
_EMAIL_RE = r"[^@\s]+@[^@\s]+\.[^@\s]+"
_TEST_ALERT_RE = r"[A-Za-z0-9-]{1,32}"
_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


class StateConflictError(Exception):
    """読み取った後に ops-state.json の世代が変わった。"""


@dataclass(frozen=True)
class Config:
    prod: str
    zone: str
    name: str
    admin: str
    mode: str
    site_url: str
    log_heartbeat_filter: str
    issue_repo: str
    egress_guard_email: str
    config_bucket: str
    state_bucket: str
    button_url: str = ""
    auto_stop: bool = False
    test_alert: str = ""
    prod_detect: bool = False
    known_logins: tuple[tuple[str, frozenset[str]], ...] = field(default=(), repr=False)
    release_repo: str = ""
    deploy_approver_id: int | None = None
    account_detect: AccountDetectConfig | None = field(default=None, repr=False)
    known_principals: frozenset[str] = field(default=frozenset(), repr=False)
    weekly_report: bool = False
    manual_expiries: tuple[tuple[str, str], ...] = ()

    @property
    def simulate(self) -> bool:
        return self.mode == "simulate"

    @property
    def record(self) -> bool:
        return self.mode == "record"


def parse_manual_expiries(raw: Any) -> tuple[tuple[str, str], ...]:
    """環境変数 MANUAL_EXPIRIES の JSON を検証し、(名前, YYYY-MM-DD) のタプルを返す。"""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return ()
    if not isinstance(raw, str):
        raise ValueError("MANUAL_EXPIRIES")
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ValueError("MANUAL_EXPIRIES") from exc
    if not isinstance(data, list):
        raise ValueError("MANUAL_EXPIRIES")
    result: list[tuple[str, str]] = []
    for item in data:
        if not isinstance(item, dict) or set(item.keys()) != {"name", "date"}:
            raise ValueError("MANUAL_EXPIRIES")
        name = item["name"]
        date_str = item["date"]
        if not isinstance(name, str) or not (1 <= len(name) <= 60) or name != name.strip():
            raise ValueError("MANUAL_EXPIRIES")
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F or unicodedata.category(ch).startswith("C") for ch in name):
            raise ValueError("MANUAL_EXPIRIES")
        if not isinstance(date_str, str) or not _DATE_RE.fullmatch(date_str):
            raise ValueError("MANUAL_EXPIRIES")
        try:
            datetime.strptime(date_str, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError("MANUAL_EXPIRIES") from exc
        result.append((name, date_str))
    return tuple(result)


def parse_env(env) -> Config:
    def required(key: str, pattern: str) -> str:
        value = env.get(key)
        if not isinstance(value, str) or not re.fullmatch(pattern, value):
            raise ValueError(key)
        return value

    site_url = env.get("SITE_URL")
    if not isinstance(site_url, str) or not site_url or any(ch.isspace() for ch in site_url):
        raise ValueError("SITE_URL")
    parsed_url = urlsplit(site_url)
    if parsed_url.scheme != "https" or not parsed_url.hostname or parsed_url.username or parsed_url.password:
        raise ValueError("SITE_URL")

    log_filter = env.get("LOG_HEARTBEAT_FILTER")
    if not isinstance(log_filter, str):
        raise ValueError("LOG_HEARTBEAT_FILTER")
    log_filter = log_filter.strip()

    issue_repo = required("ISSUE_REPO", _REPO_RE)
    repo_part = issue_repo.split("/", 1)[1]
    if repo_part in (".", ".."):
        raise ValueError("ISSUE_REPO")

    mode = required("MODE", r"simulate|record|on")

    button_url = env.get("BUTTON_URL")
    if not isinstance(button_url, str):
        raise ValueError("BUTTON_URL")
    button_url = button_url.strip()
    if button_url and not is_valid_https_url(button_url):
        raise ValueError("BUTTON_URL")

    weekly_raw = env.get("WEEKLY_REPORT")
    if weekly_raw is None:
        weekly_report = False
    elif weekly_raw in ("true", "false"):
        weekly_report = weekly_raw == "true"
    else:
        raise ValueError("WEEKLY_REPORT")
    if weekly_report and not button_url:
        raise ValueError("WEEKLY_REPORT")

    manual_expiries = parse_manual_expiries(env.get("MANUAL_EXPIRIES"))

    auto_stop_raw = env.get("AUTO_STOP")
    if auto_stop_raw not in ("true", "false"):
        raise ValueError("AUTO_STOP")
    auto_stop = auto_stop_raw == "true"
    if auto_stop and (mode != "on" or not button_url):
        raise ValueError("AUTO_STOP")

    test_alert = env.get("TEST_ALERT")
    if not isinstance(test_alert, str):
        raise ValueError("TEST_ALERT")
    if test_alert and not re.fullmatch(_TEST_ALERT_RE, test_alert):
        raise ValueError("TEST_ALERT")

    prod_detect_raw = env.get("PROD_DETECT")
    if prod_detect_raw not in ("true", "false"):
        raise ValueError("PROD_DETECT")
    prod_detect = prod_detect_raw == "true"

    if prod_detect:
        if not button_url or not log_filter:
            raise ValueError("PROD_DETECT")
        known_logins = parse_known_logins(env.get("KNOWN_LOGINS"))
        release_repo = required("RELEASE_REPO", _REPO_RE)
        release_repo_part = release_repo.split("/", 1)[1]
        if release_repo_part in (".", ".."):
            raise ValueError("RELEASE_REPO")
        deploy_approver_id = int(required("DEPLOY_APPROVER_ID", r"[0-9]+"))
    else:
        for opt_key in ("KNOWN_LOGINS", "RELEASE_REPO", "DEPLOY_APPROVER_ID"):
            opt_val = env.get(opt_key)
            if opt_val is not None and not isinstance(opt_val, str):
                raise ValueError(opt_key)
        known_logins = ()
        release_repo = env.get("RELEASE_REPO") or ""
        deploy_approver_id = None

    account_detect, known_principals = parse_account_detect_env(
        env.get("ACCOUNT_DETECT"),
        env.get("KNOWN_PRINCIPALS"),
        button_url=button_url,
    )

    return Config(
        prod=required("PROD_PROJECT_ID", _PROJECT_RE),
        zone=required("VM_ZONE", _ZONE_RE),
        name=required("VM_NAME", _VM_NAME_RE),
        admin=required("ADMIN_PROJECT_ID", _PROJECT_RE),
        mode=mode,
        site_url=site_url,
        log_heartbeat_filter=log_filter,
        issue_repo=issue_repo,
        egress_guard_email=required("EGRESS_GUARD_EMAIL", _EMAIL_RE),
        config_bucket=required("CONFIG_BUCKET", _BUCKET_RE),
        state_bucket=required("STATE_BUCKET", _BUCKET_RE),
        button_url=button_url,
        auto_stop=auto_stop,
        test_alert=test_alert,
        prod_detect=prod_detect,
        known_logins=known_logins,
        release_repo=release_repo,
        deploy_approver_id=deploy_approver_id,
        account_detect=account_detect,
        known_principals=known_principals,
        weekly_report=weekly_report,
        manual_expiries=manual_expiries,
    )


def parse_notify(raw: Any) -> dict[str, str | None]:
    if not isinstance(raw, dict):
        raise ValueError("config")
    for key in ("slack_webhook_url", "healthcheck_url"):
        val = raw.get(key)
        if not isinstance(val, str):
            raise ValueError(key)
        parsed = urlsplit(val)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError(key)
    token = raw.get("github_token")
    if not isinstance(token, str) or not token.strip():
        raise ValueError("github_token")
    result: dict[str, str | None] = {
        "slack_webhook_url": raw["slack_webhook_url"],
        "healthcheck_url": raw["healthcheck_url"],
        "github_token": token.strip(),
    }
    for opt_key in ("github_settings_token", "cloudflare_api_token", "healthchecks_api_key"):
        opt_val = raw.get(opt_key)
        if isinstance(opt_val, str) and opt_val.strip():
            result[opt_key] = opt_val.strip()
        else:
            result[opt_key] = None
    return result


def sanitize_site_error_type(value: Any) -> str:
    if isinstance(value, str):
        if value in _ALLOWED_ERROR_TYPES or _HTTP_ERROR_RE.fullmatch(value):
            return value
    return "接続の失敗"


def error_name(exc: Exception) -> str:
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status, int):
        if 500 <= status < 600:
            return "ServiceUnavailable"
        return {
            401: "Unauthenticated",
            403: "Forbidden",
            404: "NotFound",
            429: "TooManyRequests",
        }.get(status, f"HTTP{status}")
    return sanitize_error_name(type(exc).__name__)


def is_http_4xx(exc: Exception) -> bool:
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return isinstance(status, int) and 400 <= status < 500


def is_current_month(cost_interval_start_dt: datetime, now_utc: datetime) -> bool:
    """billing-guard と同じ判定：今の時刻（UTC）が翌月の同じ日時より前か。"""
    start_utc = cost_interval_start_dt.astimezone(timezone.utc)
    current_utc = now_utc.astimezone(timezone.utc)
    if start_utc.month == 12:
        next_year = start_utc.year + 1
        next_month = 1
    else:
        next_year = start_utc.year
        next_month = start_utc.month + 1
    max_day = calendar.monthrange(next_year, next_month)[1]
    next_month_start = start_utc.replace(
        year=next_year,
        month=next_month,
        day=min(start_utc.day, max_day),
    )
    return current_utc < next_month_start


def parse_token_expiration(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith(" UTC"):
        text = text[:-4] + "+00:00"
    for fmt in ("%Y-%m-%d %H:%M:%S %z", "%Y-%m-%d %H:%M:%S%z"):
        try:
            return datetime.strptime(text, fmt).astimezone(timezone.utc)
        except ValueError:
            pass
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def validate_state(data: Any) -> None:
    if not isinstance(data, dict):
        raise ValueError("state")
    if "mode" in data and data["mode"] not in _VALID_MODES:
        raise ValueError("mode")
    if "lastResetAt" in data and data["lastResetAt"] is not None:
        parse_timestamp(data["lastResetAt"])
    if "tokenCheckedAt" in data and data["tokenCheckedAt"] is not None:
        parse_timestamp(data["tokenCheckedAt"])
    if "tokenExpiryNotified" in data and data["tokenExpiryNotified"] is not None:
        if not isinstance(data["tokenExpiryNotified"], str):
            raise ValueError("tokenExpiryNotified")
    if "tokenExpiresAt" in data and data["tokenExpiresAt"] is not None:
        if not isinstance(data["tokenExpiresAt"], str):
            raise ValueError("tokenExpiresAt")
        parse_timestamp(data["tokenExpiresAt"])
    if "outage" in data and data["outage"] is not None:
        o = data["outage"]
        if not isinstance(o, dict):
            raise ValueError("outage")
        parse_timestamp(o["firstFailedAt"])
        parse_timestamp(o["lastFailedAt"])
        if type(o.get("count")) is not int or o["count"] < 1:
            raise ValueError("outage.count")
        if o.get("stage") not in _VALID_STAGES:
            raise ValueError("outage.stage")
        for key in ("resetAt", "notifiedAt"):
            if o.get(key) is not None:
                parse_timestamp(o[key])
        if "resetRequested" in o and not isinstance(o["resetRequested"], bool):
            raise ValueError("outage.resetRequested")
        if o.get("waitReason") is not None and not isinstance(o["waitReason"], str):
            raise ValueError("outage.waitReason")
        pn = o.get("pendingNotification")
        if pn is not None:
            if not isinstance(pn, dict):
                raise ValueError("outage.pendingNotification")
            for k in ("reason", "vmStatus", "errorType"):
                if not isinstance(pn.get(k), str):
                    raise ValueError(f"outage.pendingNotification.{k}")
    if "logGap" in data and data["logGap"] is not None:
        lg = data["logGap"]
        if not isinstance(lg, dict):
            raise ValueError("logGap")
        parse_timestamp(lg["detectedAt"])
        if lg.get("notifiedAt") is not None:
            parse_timestamp(lg["notifiedAt"])
    if "issues" in data and data["issues"] is not None:
        issues = data["issues"]
        if not isinstance(issues, dict):
            raise ValueError("issues")
        for kind, rec in issues.items():
            if not is_valid_issue_kind(kind) or not isinstance(rec, dict):
                raise ValueError("issues.kind")
            if not isinstance(rec.get("marker"), str) or not rec["marker"]:
                raise ValueError("issues.marker")
            num = rec.get("number")
            if num is not None and (type(num) is not int or num < 1):
                raise ValueError("issues.number")
            parse_timestamp(rec["startedAt"])
            for key in ("recoveredAt", "lastPostedAt", "closedAt"):
                if rec.get(key) is not None:
                    parse_timestamp(rec[key])
            pending = rec.get("pending")
            if not isinstance(pending, list) or not all(isinstance(x, str) for x in pending):
                raise ValueError("issues.pending")
            if "createAttempted" in rec and not isinstance(rec["createAttempted"], bool):
                raise ValueError("issues.createAttempted")
            if "closePending" in rec and not isinstance(rec["closePending"], bool):
                raise ValueError("issues.closePending")
            if "isTest" in rec and not isinstance(rec["isTest"], bool):
                raise ValueError("issues.isTest")
            if "titleKind" in rec and rec["titleKind"] not in ISSUE_TITLES:
                raise ValueError("issues.titleKind")
    if "history" in data and data["history"] is not None:
        validate_history(data["history"])
    if "retiredIssues" in data and data["retiredIssues"] is not None:
        validate_retired_issues(data["retiredIssues"])
    validate_alerts_state(data)


def validate_egress_state(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("egress_state")
    pending = data.get("pendingStop")
    if pending is not None and not isinstance(pending, dict):
        raise ValueError("egress_state.pendingStop")
    return data


def validate_month_state(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("month_state")
    if not data:
        return {}
    interval = data.get("costIntervalStart")
    if not isinstance(interval, str):
        raise ValueError("month_state.costIntervalStart")
    parse_timestamp(interval)
    stopped = data.get("stopped")
    if stopped is not None:
        if not isinstance(stopped, dict) or not isinstance(stopped.get("at"), str):
            raise ValueError("month_state.stopped")
        parse_timestamp(stopped["at"])
    return data


def _apply_simulate_wrapper(text: str, simulate: bool) -> str:
    if not simulate:
        return text
    lines = text.split("\n")
    lines[0] = lines[0].replace("🚨 *[ops-watch]", "🧪 *[ops-watch / テスト]")
    lines[0] = lines[0].replace("⚠️ *[ops-watch]", "🧪 *[ops-watch / テスト]")
    # 1 行目の直後の空行の次（本文先頭）に 1 行足す。
    lines.insert(
        2,
        "テスト設定（simulate）による通知です。prod の VM のリセットは行っていません。",
    )
    return "\n".join(lines)


def outage_auto_action_text(
    reason: str,
    *,
    simulate: bool,
    vm_status: str,
    reset_at: datetime | None = None,
    last_reset_at: datetime | None = None,
) -> tuple[str, str]:
    safe_status = sanitize_vm_status(vm_status)
    if reason == "reset_failed":
        if simulate:
            return (
                "テスト設定のためリセットは実行せず、次の確認でも失敗しました。",
                "リセットなし（テスト設定）",
            )
        reset_jst = format_jst(reset_at) if reset_at is not None else "不明"
        return (
            "prod の VM を 1 回リセットしましたが、次の確認でも復旧していません。",
            f"1 回リセット済み（{reset_jst}）、復旧せず",
        )
    if reason == "recent_reset":
        last_jst = format_jst(last_reset_at) if last_reset_at is not None else "不明"
        return (
            "直近 24 時間以内にリセット済みのため、今回はリセットしていません。",
            f"リセットなし（直近 24 時間以内にリセット済み: {last_jst}）",
        )
    if reason == "stopped_no_manual":
        return (
            f"prod の VM が停止（`{safe_status}`）しており、監査ログに停止操作の記録がないため、リセットしていません。",
            "リセットなし（VM 停止中・監査ログに停止操作なし）",
        )
    if reason == "vm_unavailable":
        return (
            "prod の VM の状態を取得できないため、リセットしていません。",
            "リセットなし（VM の状態を取得できず）",
        )
    if reason == "guard_state_unavailable":
        return (
            "`egress-guard` か `billing-guard` の状態を確認できないため、リセットしていません。",
            "リセットなし（egress-guard か billing-guard の状態を確認できず）",
        )
    if reason == "button_state_unavailable":
        return (
            "`ops-button` の状態を確認できないため、リセットしていません。",
            "リセットなし（ops-button の状態を確認できず）",
        )
    if reason == "stop_reason_button_unavailable":
        return (
            f"prod の VM が停止（`{safe_status}`）していますが、監査ログに停止操作の記録がなく、`ops-button` の状態も読めないため、止まった理由を確認できません。リセットはしていません。",
            "リセットなし（VM 停止中・止まった理由を確認できず）",
        )
    if reason == "stop_reason_unknown":
        return (
            f"prod の VM が停止（`{safe_status}`）していますが、監査ログか `billing-guard` の状態を読めず、止まった理由を確認できません。リセットはしていません。",
            "リセットなし（VM 停止中・止まった理由を確認できず）",
        )
    if reason == "guard_stopping_running":
        return (
            "`egress-guard` の自動停止の途中、または `billing-guard` の停止記録があるまま prod の VM が `RUNNING` のため、リセットしていません。",
            "リセットなし（自動停止の進行中または停止記録ありのまま RUNNING）",
        )
    if reason == "transition_timeout":
        return (
            f"prod の VM が起動・停止・修復の途中（`{safe_status}`）のまま最初の失敗から 30 分以上経過したため、リセットせずに通知しています。",
            "リセットなし（起動・停止・修復の途中のまま 30 分経過）",
        )
    raise ValueError(f"unknown reason: {reason}")


def format_outage_slack(
    cfg: Config,
    *,
    now: datetime,
    first_failed_at: datetime,
    vm_status: str,
    error_type: str,
    reason: str,
    issue_url: str | None = None,
    reset_at: datetime | None = None,
    last_reset_at: datetime | None = None,
) -> str:
    safe_status = sanitize_vm_status(vm_status)
    safe_error = sanitize_site_error_type(error_type)
    sentence, memo = outage_auto_action_text(
        reason,
        simulate=cfg.simulate,
        vm_status=safe_status,
        reset_at=reset_at,
        last_reset_at=last_reset_at,
    )
    issue_text = issue_url if issue_url else "未作成（この通知の後に作る）"
    text = f"""<!channel> 🚨 *[ops-watch] サイトが停止し、自動復旧できませんでした*

`{cfg.site_url}` のヘルスチェックに連続で失敗しました。{sentence}
急ぎで対応してください（止まっている間、稼働率が下がり続けます）。
まず、Claude のスレッドに「この通知を調べて」と書いて、この通知を貼ってください。

```
日時: {format_jst(now)}
対象: {cfg.prod} / {cfg.zone} / {cfg.name}（{cfg.site_url}）
状態: ヘルスチェック連続失敗（開始: {format_jst(first_failed_at)} / VM: {safe_status} / エラー: {safe_error}）
行ったこと: {memo}
Issue: {issue_text}
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project {cfg.admin} --freshness=1d
```"""
    return _apply_simulate_wrapper(text, cfg.simulate)


def format_log_gap_slack(
    cfg: Config,
    *,
    now: datetime,
    last_start_at: datetime | None,
    issue_url: str | None = None,
    window_minutes: int = LOG_GAP_WINDOW_MINUTES,
) -> str:
    last_start_text = format_jst(last_start_at) if last_start_at is not None else "取得できず"
    issue_text = issue_url if issue_url else "未作成（この通知の後に作る）"
    text = f"""<!channel> ⚠️ *[ops-watch] prod の VM から調査用のログが届かなくなりました*

prod の VM は `RUNNING` ですが、直近 {window_minutes} 分間、Cloud Logging にハートビートのログが届いていません。自動復旧は行っていません。
今日中に対応してください（途絶えている間のログは後から取得できません）。
まず、Claude のスレッドに「この通知を調べて」と書いて、この通知を貼ってください。

```
日時: {format_jst(now)}
対象: {cfg.prod} / {cfg.zone} / {cfg.name}
状態: VM は RUNNING だが直近 {window_minutes} 分間ハートビートログなし（最終起動: {last_start_text}）
行ったこと: 自動復旧なし（通知のみ）
Issue: {issue_text}
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project {cfg.admin} --freshness=1d
```"""
    return _apply_simulate_wrapper(text, cfg.simulate)


def format_token_expiry_slack(
    cfg: Config,
    *,
    now: datetime,
    expires_at: datetime,
) -> str:
    expires_date = expires_at.astimezone(JST).strftime("%Y-%m-%d")
    expires_at_jst = format_jst(expires_at)
    text = f"""<!channel> ⚠️ *[ops-watch] GitHub トークンの期限まで 7 日を切りました（期限: {expires_date}）*

`{cfg.issue_repo}` の Issue 操作に使う GitHub の fine-grained PAT の有効期限まで 7 日を切りました（期限: {expires_at_jst}）。自動更新は行っていません。
{expires_date} までに対応してください（期限切れ後は作り直しが必要です）。
まず、Claude のスレッドに「この通知を調べて」と書いて、この通知を貼ってください。

```
日時: {format_jst(now)}
対象: {cfg.issue_repo} 用 GitHub fine-grained PAT（設定ファイル: ops-notify.json）
状態: 有効期限まで 7 日未満（期限: {expires_at_jst}）
行ったこと: 自動更新なし（通知のみ）
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project {cfg.admin} --freshness=1d
```"""
    return _apply_simulate_wrapper(text, cfg.simulate)


def _strip_mode(data: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in data.items() if k != "mode"}


class Watch:
    """1 回の実行の状態、判定、通知、Issue 同期を管理する。"""

    def __init__(self, cfg: Config, api: Any, now: Any, log: Any, detectors: tuple[Any, ...] = ()):
        self.cfg = cfg
        self.api = api
        self.now = now
        self.log = log
        self.detectors = tuple(detectors)
        self.started = now()
        self.deadline = self.started + timedelta(seconds=DEADLINE_SECONDS)
        self.healthy = True
        self.state: dict[str, Any] = {}
        self.saved_state: dict[str, Any] = {}
        self.generation = 0
        self.notify_cfg: dict[str, str | None] | None = None
        self.notify_load_failed = False

        # ログ出力用のサマリ
        self.site_result = "skipped"
        self.vm_status_log = "unchecked"
        self.action = "none"

        # 実行中のキャッシュ（同じ実行内で VM や状態を何度も取らないため）
        self._vm_fetched = False
        self._vm: dict[str, Any] | None = None
        self._vm_error: Exception | None = None
        self._egress_fetched = False
        self._egress_state: dict[str, Any] | None = None
        self._month_fetched = False
        self._month_state: dict[str, Any] | None = None
        self._context_fetched = False
        self._issue_context: dict[str, Any] | None = None
        self._alerts = AlertCoordinator(self)

    def past_deadline(self) -> bool:
        return self.now() >= self.deadline

    def error(self, action: str, exc: Exception | None = None) -> None:
        self.healthy = False
        if exc is None:
            self.log(f"ERROR: {action}")
        else:
            self.log(f"ERROR: {action} {error_name(exc)}")

    def load_state(self) -> bool:
        try:
            data, generation = self.api.read_state()
            original_data = deepcopy(data)
            if isinstance(data, dict) and "history" in data and data["history"] is not None:
                try:
                    validate_history(data["history"])
                except (ValueError, KeyError, TypeError):
                    self.log("WARN: invalid_history")
                    data = dict(data)
                    data["history"] = []
            validate_state(data)
        except Exception as exc:
            self.error("read_state", exc)
            return False

        self.generation = generation
        self.saved_state = original_data

        prev_mode = data.get("mode")
        if prev_mode is not None and prev_mode != self.cfg.mode:
            # mode が変わったら引き継ぐべき項目だけ残し、alerts や buttonFlood・logLoss 等は捨てる。
            kept: dict[str, Any] = {}
            for keep_key in (
                "lastResetAt",
                "testAlertHandled",
                "buttonStop",
                "wouldStop",
                "prodDetect",
                "history",
                "retiredIssues",
            ):
                if keep_key in data and data[keep_key] is not None:
                    kept[keep_key] = deepcopy(data[keep_key])
            if isinstance(data.get("issues"), dict):
                for kind, rec in data["issues"].items():
                    if isinstance(rec, dict):
                        retire_issue_record(kept, kind, rec, self.now())
            if "accountDetect" in data and data["accountDetect"] is not None:
                migrated = prepare_account_detect_for_mode_switch(
                    data["accountDetect"],
                    from_mode=prev_mode,
                )
                if migrated is not None:
                    kept["accountDetect"] = migrated
            self.state = kept
            # 切り替えで「検知できていない」の状態を消すので、履歴でもそこで終わりにする。
            for src in failing_account_sources(data.get("accountDetect")):
                append_history(self.state, "gap_end", self.now(), src=src)
            append_history(self.state, "mode", self.now(), mode=self.cfg.mode)
        else:
            self.state = deepcopy(data)
            if prev_mode is None:
                append_history(self.state, "mode", self.now(), mode=self.cfg.mode)
        return True

    def _only_initial_mode_change(self) -> bool:
        if self.saved_state:
            return False
        cur = _strip_mode(self.state)
        if set(cur.keys()) != {"history"}:
            return False
        hist = cur["history"]
        return isinstance(hist, list) and len(hist) == 1 and hist[0].get("k") == "mode"

    def save_state(self) -> bool:
        # mode 以外の値が変わっていないときは書かない（初回の mode 履歴だけのときも保留する）。
        if _strip_mode(self.state) == _strip_mode(self.saved_state):
            return True
        if self._only_initial_mode_change():
            return True

        to_write = deepcopy(self.state)
        to_write["mode"] = self.cfg.mode
        try:
            self.generation = self.api.write_state(to_write, self.generation)
        except StateConflictError as exc:
            self.error("write_state_conflict", exc)
            return False
        except Exception as exc:
            self.error("write_state", exc)
            return False

        self.state["mode"] = self.cfg.mode
        self.saved_state = deepcopy(to_write)
        return True

    def load_notify(self) -> dict[str, str | None] | None:
        if self.notify_cfg is not None:
            return self.notify_cfg
        if self.notify_load_failed:
            return None
        try:
            self.notify_cfg = parse_notify(self.api.read_config())
            return self.notify_cfg
        except Exception as exc:
            self.notify_load_failed = True
            self.error("read_config", exc)
            return None

    def send_slack(
        self,
        text: str,
        blocks: list[dict[str, Any]] | None = None,
        *,
        notice: str | None = None,
        categories: list[int] | None = None,
    ) -> bool:
        cfg = self.load_notify()
        if cfg is None:
            return False
        if not self.cfg.record:
            try:
                if blocks is None:
                    self.api.slack(cfg["slack_webhook_url"], text)
                else:
                    self.api.slack(cfg["slack_webhook_url"], text, blocks=blocks)
            except Exception as exc:
                self.error("slack", exc)
                return False
        if notice is not None:
            if notice == "intrusion":
                append_history(
                    self.state,
                    "notice",
                    self.now(),
                    n=notice,
                    cat=sorted({int(c) for c in (categories or [])}),
                )
            else:
                append_history(self.state, "notice", self.now(), n=notice)
        return True

    def get_vm(self) -> tuple[dict[str, Any] | None, Exception | None]:
        if self._vm_fetched:
            return self._vm, self._vm_error
        self._vm_fetched = True
        if self.past_deadline():
            self.error("vm_deadline")
            self._vm_error = TimeoutError("deadline")
            self.vm_status_log = "unavailable"
            return None, self._vm_error
        try:
            vm = self.api.get_vm()
            if not isinstance(vm, dict) or not isinstance(vm.get("status"), str):
                raise ValueError("vm")
            self._vm = vm
            self.vm_status_log = sanitize_vm_status(vm.get("status"))
        except Exception as exc:
            self.error("get_vm", exc)
            self._vm_error = exc
            self.vm_status_log = "unavailable"
        return self._vm, self._vm_error

    def _vm_last_start(self, vm: dict[str, Any] | None) -> datetime | None:
        if not vm:
            return None
        raw = vm.get("lastStartTimestamp")
        if not isinstance(raw, str):
            return None
        try:
            return parse_timestamp(raw)
        except ValueError:
            return None

    def get_egress_state(self) -> tuple[bool, dict[str, Any]]:
        if self._egress_fetched:
            return (self._egress_state is not None), (self._egress_state or {})
        self._egress_fetched = True
        if self.past_deadline():
            self.error("egress_state_deadline")
            return False, {}
        try:
            raw = self.api.read_egress_state()
            self._egress_state = validate_egress_state({} if raw is None else raw)
            return True, self._egress_state
        except Exception as exc:
            self.error("read_egress_state", exc)
            return False, {}

    def get_month_state(self) -> tuple[bool, dict[str, Any]]:
        if self._month_fetched:
            return (self._month_state is not None), (self._month_state or {})
        self._month_fetched = True
        if self.past_deadline():
            self.error("month_state_deadline")
            return False, {}
        try:
            raw = self.api.read_month_state()
            self._month_state = validate_month_state({} if raw is None else raw)
            return True, self._month_state
        except Exception as exc:
            self.error("read_month_state", exc)
            return False, {}

    def _billing_stopped_for_vm(
        self,
        month_ok: bool,
        month_state: dict[str, Any],
        last_start: datetime | None,
        *,
        vm_unavailable: bool = False,
    ) -> bool:
        if not month_ok or not month_state:
            return False
        stopped = month_state.get("stopped")
        if not isinstance(stopped, dict) or not isinstance(stopped.get("at"), str):
            return False
        if vm_unavailable or last_start is None:
            interval = month_state.get("costIntervalStart")
            if not isinstance(interval, str):
                return False
            return is_current_month(parse_timestamp(interval), self.now())
        stopped_at = parse_timestamp(stopped["at"])
        return stopped_at > last_start

    def _who_stopped_vm(self, vm: dict[str, Any], last_start: datetime | None) -> tuple[bool, str | None]:
        """監査ログで直近の停止操作の実行者を判定する。('egress-guard' | 'manual' | None)"""
        if self.past_deadline():
            self.error("audit_stop_deadline")
            return False, None
        instance_id = vm.get("id")
        if not isinstance(instance_id, (str, int)) or not re.fullmatch(r"[0-9]+", str(instance_id)):
            self.error("audit_stop_invalid_id")
            return False, None
        start = last_start if last_start is not None else (self.now() - timedelta(days=1))
        try:
            entries = self.api.list_stop_audit_logs(str(instance_id), start)
        except Exception as exc:
            self.error("read_stop_audit_logs", exc)
            return False, None

        ops = summarize_audit_operations(
            entries,
            allowed_methods=STOP_AUDIT_METHODS,
            include_principal=True,
        )
        for op in ops:
            if last_start is not None and op["at"] <= last_start:
                continue
            principal = op.get("principal")
            if principal == self.cfg.egress_guard_email:
                return True, "egress-guard"
            return True, "manual"
        return True, None

    def _issue_url_for(self, kind: str) -> str | None:
        issues = self.state.get("issues")
        if not isinstance(issues, dict):
            return None
        rec = issues.get(kind)
        if not isinstance(rec, dict):
            return None
        if needs_new_issue(rec, self.now()):
            return None
        num = rec.get("number")
        if isinstance(num, int):
            return f"https://github.com/{self.cfg.issue_repo}/issues/{num}"
        return None

    def _collect_issue_context(self) -> dict[str, Any]:
        if self._context_fetched and self._issue_context is not None:
            return self._issue_context
        self._context_fetched = True

        vm, _ = self.get_vm()
        vm_status = vm.get("status") if vm else None
        last_start = self._vm_last_start(vm)
        instance_id = str(vm["id"]) if vm and vm.get("id") is not None else None
        valid_id = instance_id is not None and bool(re.fullmatch(r"[0-9]+", instance_id))

        audit_ops: list[dict[str, Any]] | None = None
        audit_error: str | None = None
        metrics: dict[str, Any] = {}

        if not valid_id:
            audit_error = "VmUnavailable"
            metrics["memory_error"] = "VmUnavailable"
            metrics["sent_error"] = "VmUnavailable"
        else:
            if self.past_deadline():
                self.error("audit_24h_deadline")
                audit_error = "Timeout"
            else:
                try:
                    raw_entries = self.api.list_recent_audit_logs(
                        instance_id, self.now() - timedelta(hours=24)
                    )
                    audit_ops = summarize_audit_operations(raw_entries, include_principal=False)
                except Exception as exc:
                    self.error("read_recent_audit_logs", exc)
                    audit_error = error_name(exc)

            if self.past_deadline():
                self.error("metrics_deadline")
                metrics["memory_error"] = "Timeout"
                metrics["sent_error"] = "Timeout"
            else:
                try:
                    used, size = self.api.read_memory_metrics(
                        instance_id, self.now() - timedelta(minutes=15), self.now()
                    )
                    metrics["ram_used"] = used
                    metrics["ram_size"] = size
                except Exception as exc:
                    self.error("read_memory_metrics", exc)
                    metrics["memory_error"] = error_name(exc)

                if self.past_deadline():
                    self.error("sent_metrics_deadline")
                    metrics["sent_error"] = "Timeout"
                else:
                    try:
                        metrics["sent_bytes_60m"] = self.api.read_sent_bytes(
                            instance_id, self.now() - timedelta(hours=1), self.now()
                        )
                    except Exception as exc:
                        self.error("read_sent_bytes", exc)
                        metrics["sent_error"] = error_name(exc)

        self._issue_context = {
            "vm_status": vm_status,
            "last_start_at": last_start,
            "audit_ops": audit_ops,
            "audit_error": audit_error,
            "metrics": metrics,
        }
        return self._issue_context

    def _schedule_outage_notify(
        self,
        outage: dict[str, Any],
        reason: str,
        vm_status: str,
        error_type: str,
        issue_event: tuple[str, str] | None = None,
    ) -> None:
        outage["stage"] = "notified"
        outage.pop("waitReason", None)
        outage["pendingNotification"] = {
            "reason": reason,
            "vmStatus": sanitize_vm_status(vm_status),
            "errorType": sanitize_site_error_type(error_type),
        }
        self.action = f"notify_{reason}"
        if issue_event is not None:
            self._queued_issue_events.append(("outage", issue_event[0], issue_event[1], False))

    def _handle_site_ok(self) -> None:
        self.site_result = "ok"
        outage = self.state.get("outage")
        if outage is not None:
            if outage.get("count", 0) >= 2:
                stage = outage.get("stage")
                wait_reason = outage.get("waitReason")
                if stage == "guard" or (stage == "waiting" and wait_reason == "guard_stopping"):
                    cause = "guard"
                elif stage == "manual":
                    cause = "manual"
                else:
                    cause = "outage"
                if self.cfg.simulate or self.cfg.record:
                    reset_done = False
                elif "resetRequested" in outage:
                    reset_done = bool(outage["resetRequested"])
                else:
                    reset_done = outage.get("resetAt") is not None
                append_history(
                    self.state,
                    "outage",
                    parse_timestamp(outage["firstFailedAt"]),
                    now=self.now(),
                    end=format_utc(self.now()),
                    reset=reset_done,
                    cause=cause,
                )
            # 停止の後に VM を起動したときなど、段階が変わった後でも、続いている Issue のすべてに復旧を書く。
            issues = self.state.get("issues") or {}
            for kind in ("outage", "guard_stop"):
                if kind in issues and issues[kind].get("recoveredAt") is None:
                    self._queued_issue_events.append(
                        (kind, "サイトの応答が復旧しました。", "復旧を確認（通知なし）", True)
                    )
            del self.state["outage"]
            self.action = "recovered"
        else:
            self.action = "ok"

    def _restart_counting(self) -> None:
        """この失敗を、新しい障害の 1 回目として数える。"""
        now = format_utc(self.now())
        self.state["outage"] = {
            "firstFailedAt": now,
            "lastFailedAt": now,
            "count": 1,
            "stage": "counting",
        }
        self.action = "restarted_counting"

    def _handle_site_failure(self, error_type: str) -> None:
        safe_error = sanitize_site_error_type(error_type)
        self.site_result = f"fail({safe_error})"
        now = self.now()
        outage = self.state.get("outage")

        if outage is None:
            self._restart_counting()
            self.action = "first_failure"
            return

        stage = outage["stage"]
        last_failed = parse_timestamp(outage["lastFailedAt"])
        elapsed = now - last_failed

        if stage == "counting":
            if elapsed < MIN_FAIL_GAP:
                self.action = "ignored_short_gap"
                return
            if elapsed >= MAX_FAIL_GAP:
                self._restart_counting()
                return
            outage["count"] += 1
            outage["lastFailedAt"] = format_utc(now)
        elif stage == "reset":
            if elapsed < MIN_FAIL_GAP:
                self.action = "waiting_after_reset"
                return
            outage["count"] += 1
            outage["lastFailedAt"] = format_utc(now)
        elif stage == "notified":
            self.action = "already_notified"
            return
        elif stage == "manual":
            # 手動停止が継続している間は状態を変えず何もしない。
            vm, _ = self.get_vm()
            if vm is None or vm.get("status") in STOPPED_STATUSES or vm.get("status") in TRANSITION_STATUSES:
                self.action = "manual_stopped"
                return
            self._restart_counting()
            return
        elif stage == "guard":
            # guard による停止が継続している間は状態を変えない。
            vm, _ = self.get_vm()
            if vm is None or vm.get("status") in STOPPED_STATUSES or vm.get("status") in TRANSITION_STATUSES:
                self.action = "guard_stopped"
                return
            self._restart_counting()
            return
        elif stage == "waiting":
            if elapsed < MIN_FAIL_GAP:
                self.action = "waiting"
                return

        self._judge_outage(outage, safe_error)

    def _judge_outage(self, outage: dict[str, Any], error_type: str) -> None:
        now = self.now()
        vm, vm_err = self.get_vm()
        vm_status = vm.get("status") if vm else None

        # 1. VM の状態を取得できない（API エラーまたは未知のステータス）
        if vm is None or vm_status not in KNOWN_VM_STATUSES:
            month_ok, month_state = self.get_month_state()
            billing_stopped = self._billing_stopped_for_vm(
                month_ok, month_state, None, vm_unavailable=True
            )
            if vm_err is not None and is_http_4xx(vm_err) and billing_stopped:
                outage["stage"] = "guard"
                outage.pop("waitReason", None)
                self.action = "guard_billing_4xx"
                self._queued_issue_events.append((
                    "guard_stop",
                    "VM の状態を取得できず（HTTP 4xx）、billing-guard の当月の停止記録があります。",
                    "リセットなし・通知なし（billing-guard による停止と判定）",
                    False,
                ))
                return

            if outage.get("stage") == "waiting" and outage.get("waitReason") == "vm_unavailable":
                self._schedule_outage_notify(
                    outage,
                    "vm_unavailable",
                    "取得できず",
                    error_type,
                    ("サイトの連続失敗時に VM の状態を取得できない状態が続いています。", "リセットなし・通知"),
                )
            else:
                outage["stage"] = "waiting"
                outage["waitReason"] = "vm_unavailable"
                outage["lastFailedAt"] = format_utc(now)
                self.action = "wait_vm_unavailable"
            return

        last_start = self._vm_last_start(vm)
        active_auto_stop = False
        latest_ops_stop_at: datetime | None = None
        if self.cfg.button_url:
            active_auto_stop, latest_ops_stop_at = get_recent_ops_stop_status(
                self.state,
                self._alerts.button_state_ok,
                self._alerts.button_state,
                last_start,
                now,
            )

        # 2. 移行中
        if vm_status in TRANSITION_STATUSES:
            if vm_status in STOPPING_STATUSES and (
                active_auto_stop or latest_ops_stop_at is not None
            ):
                outage["stage"] = "manual"
                outage.pop("waitReason", None)
                self.action = "ops_stopping"
                return
            first_failed = parse_timestamp(outage["firstFailedAt"])
            if now - first_failed > TRANSITION_WAIT_LIMIT:
                self._schedule_outage_notify(
                    outage,
                    "transition_timeout",
                    vm_status,
                    error_type,
                    (
                        f"VM が移行中（{vm_status}）のまま最初の失敗から 30 分を超えました。",
                        "リセットなし・通知",
                    ),
                )
            else:
                if outage.get("stage") != "waiting" or outage.get("waitReason") != "transition":
                    outage["stage"] = "waiting"
                    outage["waitReason"] = "transition"
                self.action = "wait_transition"
            return

        # 3. 停止中
        if vm_status in STOPPED_STATUSES:
            if active_auto_stop or latest_ops_stop_at is not None:
                outage["stage"] = "manual"
                outage.pop("waitReason", None)
                self.action = "ops_stop"
                return

            month_ok, month_state = self.get_month_state()
            billing_stopped = self._billing_stopped_for_vm(month_ok, month_state, last_start)
            audit_ok, stopped_by = self._who_stopped_vm(vm, last_start)

            if stopped_by == "egress-guard" or billing_stopped:
                outage["stage"] = "guard"
                outage.pop("waitReason", None)
                who = "egress-guard" if stopped_by == "egress-guard" else "billing-guard"
                self.action = f"guard_{who}"
                self._queued_issue_events.append((
                    "guard_stop",
                    f"{who} により VM が停止（{vm_status}）しています。",
                    f"リセットなし・通知なし（{who} が通知）",
                    False,
                ))
                return

            if not (month_ok and audit_ok):
                if outage.get("stage") == "waiting" and outage.get("waitReason") == "stop_reason_unknown":
                    self._schedule_outage_notify(
                        outage,
                        "stop_reason_unknown",
                        vm_status,
                        error_type,
                        (
                            f"VM が停止（{vm_status}）していますが、監査ログまたは billing-guard の状態を読めず理由を確認できません。",
                            "リセットなし・通知",
                        ),
                    )
                else:
                    outage["stage"] = "waiting"
                    outage["waitReason"] = "stop_reason_unknown"
                    outage["lastFailedAt"] = format_utc(now)
                    self.action = "wait_stop_reason"
                return

            if stopped_by == "manual":
                outage["stage"] = "manual"
                outage.pop("waitReason", None)
                self.action = "manual_stop"
                return

            if self.cfg.button_url and not self._alerts.button_state_ok:
                if (
                    outage.get("stage") == "waiting"
                    and outage.get("waitReason") == "stop_reason_button_unavailable"
                ):
                    self._schedule_outage_notify(
                        outage,
                        "stop_reason_button_unavailable",
                        vm_status,
                        error_type,
                        (
                            f"VM が停止（{vm_status}）していますが、監査ログに停止操作の記録がなく ops-button の状態も読めません。",
                            "リセットなし・通知",
                        ),
                    )
                else:
                    outage["stage"] = "waiting"
                    outage["waitReason"] = "stop_reason_button_unavailable"
                    outage["lastFailedAt"] = format_utc(now)
                    self.action = "wait_stop_reason_button"
                return

            # 停止の操作の記録がない（VM 内からのシャットダウン、Google 側の障害など）
            self._schedule_outage_notify(
                outage,
                "stopped_no_manual",
                vm_status,
                error_type,
                (
                    f"VM が停止（{vm_status}）しており、監査ログに停止操作の記録がありません。",
                    "リセットなし・通知",
                ),
            )
            return

        # 4. 稼働中（RUNNING）
        if active_auto_stop or (
            latest_ops_stop_at is not None and now - latest_ops_stop_at <= BUTTON_STOP_GRACE
        ):
            if outage.get("stage") != "waiting" or outage.get("waitReason") != "ops_stop_pending":
                outage["stage"] = "waiting"
                outage["waitReason"] = "ops_stop_pending"
            self.action = "wait_ops_stop"
            return

        if self.cfg.button_url and not self._alerts.button_state_ok:
            self._schedule_outage_notify(
                outage,
                "button_state_unavailable",
                vm_status,
                error_type,
                (
                    "ops-button の状態を確認できないためリセットを見送りました。",
                    "リセットなし・通知",
                ),
            )
            return
        egress_ok, egress_state = self.get_egress_state()
        month_ok, month_state = self.get_month_state()
        egress_pending = egress_ok and bool(egress_state.get("pendingStop"))
        billing_stopped = self._billing_stopped_for_vm(month_ok, month_state, last_start)

        if egress_pending or billing_stopped:
            if outage.get("stage") == "waiting" and outage.get("waitReason") == "guard_stopping":
                self._schedule_outage_notify(
                    outage,
                    "guard_stopping_running",
                    vm_status,
                    error_type,
                    (
                        "自動停止の途中または停止記録があるまま VM が RUNNING で応答しません。",
                        "リセットなし・通知",
                    ),
                )
            else:
                outage["stage"] = "waiting"
                outage["waitReason"] = "guard_stopping"
                outage["lastFailedAt"] = format_utc(now)
                self.action = "wait_guard_stopping"
            return

        if not (egress_ok and month_ok):
            self._schedule_outage_notify(
                outage,
                "guard_state_unavailable",
                vm_status,
                error_type,
                (
                    "egress-guard または billing-guard の状態を確認できないためリセットを見送りました。",
                    "リセットなし・通知",
                ),
            )
            return

        # 途中で段階が waiting に変わっても、この障害でリセットしたことは resetAt に残る。
        if outage.get("resetAt") is not None:
            if self.cfg.simulate:
                event_msg = "テスト設定のためリセットせず、次の確認でも失敗しました。"
                auto_msg = "通知（テスト設定）"
            elif self.cfg.record:
                event_msg = "記録だけの設定のためリセットせず、次の確認でも失敗しました。"
                auto_msg = "通知（記録だけ）"
            else:
                event_msg = "リセット後の確認でもサイトが復旧していません。"
                auto_msg = "通知（自動復旧せず）"
            self._schedule_outage_notify(
                outage,
                "reset_failed",
                vm_status,
                error_type,
                (event_msg, auto_msg),
            )
            return

        last_reset_raw = self.state.get("lastResetAt")
        if last_reset_raw is not None:
            last_reset_at = parse_timestamp(last_reset_raw)
            if now - last_reset_at <= RESET_COOLDOWN:
                self._schedule_outage_notify(
                    outage,
                    "recent_reset",
                    vm_status,
                    error_type,
                    (
                        "直近 24 時間以内にリセット済みのためリセットを見送りました。",
                        "リセットなし・通知",
                    ),
                )
                return

        # リセットを実行する（simulate と record ではリセットせず状態だけ進める）
        outage["stage"] = "reset"
        outage["resetAt"] = format_utc(now)
        outage.pop("waitReason", None)

        if self.cfg.simulate or self.cfg.record:
            if self.cfg.simulate:
                self.action = "simulate_reset"
                auto_text = "リセットなし（テスト設定）"
            else:
                self.action = "record_reset"
                auto_text = "リセットなし（記録だけ）"
            self._queued_issue_events.append((
                "outage",
                "サイトのヘルスチェックに 2 回続けて失敗しました。",
                auto_text,
                False,
            ))
            return

        outage["resetRequested"] = True
        self.state["lastResetAt"] = format_utc(now)
        # リセット要求の前に状態を必ず保存する。書けなければリセットしない。
        if not self.save_state():
            # ロールバックして次回の実行に任せる。
            self.state = deepcopy(self.saved_state)
            self.action = "reset_aborted_state_save_failed"
            return

        try:
            self.api.reset_vm()
            self.action = "reset_vm"
        except Exception as exc:
            # 要求は 1 回だけ送り、エラーでもリセット済みとして数える（状態は保存済み）。
            self.error("reset_vm", exc)
            self.action = "reset_vm_error"

        self._queued_issue_events.append((
            "outage",
            "サイトのヘルスチェックに 2 回続けて失敗しました。",
            "VM のリセットを 1 回要求",
            False,
        ))

    def _check_log_gap(self) -> None:
        if not self.cfg.log_heartbeat_filter:
            return
        if self.state.get("outage") is not None:
            return

        vm, _ = self.get_vm()
        if vm is None or vm.get("status") not in RUNNING_STATUSES:
            return

        now = self.now()
        last_start = self._vm_last_start(vm)
        if last_start is not None and now - last_start <= LOG_GAP_WINDOW:
            return

        last_reset_raw = self.state.get("lastResetAt")
        if last_reset_raw is not None:
            if now - parse_timestamp(last_reset_raw) <= LOG_GAP_WINDOW:
                return

        if self.past_deadline():
            self.error("heartbeat_log_deadline")
            return

        try:
            has_log = self.api.has_heartbeat_log(
                self.cfg.log_heartbeat_filter,
                now - LOG_GAP_WINDOW,
            )
        except Exception as exc:
            self.error("read_heartbeat_log", exc)
            return

        if has_log:
            if self.state.get("logGap") is not None:
                del self.state["logGap"]
                self._queued_issue_events.append((
                    "log_gap",
                    "VM からのハートビートログが再開しました。",
                    "復旧を確認（通知なし）",
                    True,
                ))
        else:
            if self.state.get("logGap") is None:
                self.state["logGap"] = {
                    "detectedAt": format_utc(now),
                    "notifiedAt": None,
                }
                self._queued_issue_events.append((
                    "log_gap",
                    f"VM は RUNNING ですが、直近 {LOG_GAP_WINDOW_MINUTES} 分間ハートビートログが届いていません。",
                    "自動復旧なし（通知のみ）",
                    False,
                ))

    def _send_pending_slack_notifications(self) -> None:
        now = self.now()
        outage = self.state.get("outage")
        if isinstance(outage, dict) and outage.get("pendingNotification"):
            pending = outage["pendingNotification"]
            reset_at = parse_timestamp(outage["resetAt"]) if outage.get("resetAt") else None
            last_reset_at = (
                parse_timestamp(self.state["lastResetAt"])
                if self.state.get("lastResetAt")
                else None
            )
            text = format_outage_slack(
                self.cfg,
                now=now,
                first_failed_at=parse_timestamp(outage["firstFailedAt"]),
                vm_status=pending["vmStatus"],
                error_type=pending["errorType"],
                reason=pending["reason"],
                issue_url=self._issue_url_for("outage"),
                reset_at=reset_at,
                last_reset_at=last_reset_at,
            )
            if self.send_slack(text, notice="outage"):
                del outage["pendingNotification"]
                outage["notifiedAt"] = format_utc(now)

        log_gap = self.state.get("logGap")
        if isinstance(log_gap, dict) and log_gap.get("notifiedAt") is None:
            vm = self._vm
            last_start = self._vm_last_start(vm)
            text = format_log_gap_slack(
                self.cfg,
                now=now,
                last_start_at=last_start,
                issue_url=self._issue_url_for("log_gap"),
            )
            if self.send_slack(text, notice="log_gap"):
                log_gap["notifiedAt"] = format_utc(now)

    def _process_issues_and_token(self) -> None:
        now = self.now()

        # 継続中 Issue の 1 日 1 回追記判定
        outage = self.state.get("outage")
        acct_state = self.state.get("accountDetect")
        acct_sources = acct_state.get("sources") if isinstance(acct_state, dict) else None
        acct_guard_lost = acct_state.get("guardLost") if isinstance(acct_state, dict) else None
        account_gap_active = isinstance(acct_sources, dict) and any(
            isinstance(src, dict)
            and isinstance(src.get("failing"), dict)
            and src["failing"].get("notifiedAt") is not None
            for src in acct_sources.values()
        )
        guard_perm_active = isinstance(acct_guard_lost, dict) and any(
            isinstance(item, dict) and item.get("notifiedAt") is not None
            for item in acct_guard_lost.values()
        )
        active_map = {
            "outage": isinstance(outage, dict) and outage.get("stage") in ("reset", "notified", "waiting"),
            "guard_stop": isinstance(outage, dict) and outage.get("stage") == "guard",
            "log_gap": self.state.get("logGap") is not None,
            "button_flood": self.state.get("buttonFlood") is not None,
            "log_loss": self.state.get("logLoss") is not None,
            "account_gap": account_gap_active,
            "guard_permission": guard_perm_active,
        }
        daily_summary = {
            "outage": "サイトの停止が継続しています（1 日 1 回の記録）。",
            "guard_stop": "自動停止による VM の停止が継続しています（1 日 1 回の記録）。",
            "log_gap": "VM からのハートビートログの途絶が継続しています（1 日 1 回の記録）。",
            "button_flood": "ops-button へのリクエスト数の急増が継続しています（1 日 1 回の記録）。",
            "log_loss": "検知に使うログの一部の欠落が継続しています（1 日 1 回の記録）。",
            "account_gap": "アカウントの変更を検知できていない状態が継続しています（1 日 1 回の記録）。",
            "guard_permission": "止める仕組みの権限が外された状態が継続しています（1 日 1 回の記録）。",
        }
        for kind, is_active in active_map.items():
            if needs_daily_update(self.state, kind, now, is_active):
                self._queued_issue_events.append((kind, daily_summary[kind], "継続監視中", False))

        # イベントがあればコンテキストを 1 回収集して pending に積む（アカウント検知系は VM 情報を使わない）
        if self._queued_issue_events:
            need_vm_context = any(
                kind not in ACCOUNT_ISSUE_KINDS for kind, _, _, _ in self._queued_issue_events
            )
            context = self._collect_issue_context() if need_vm_context else {}
            for kind, summary, auto_action, recovered in self._queued_issue_events:
                queue_issue_update(
                    self.state,
                    kind=kind,
                    now=now,
                    simulate=self.cfg.simulate,
                    event_summary=summary,
                    auto_action=auto_action,
                    context={} if kind in ACCOUNT_ISSUE_KINDS else context,
                    recovered=recovered,
                    record=self.cfg.record,
                )
            self._queued_issue_events.clear()

        # pending の Issue・クローズ待ちがあるか、1 日 1 回のトークン確認が必要かをチェック
        issues = self.state.get("issues")
        has_pending_issues = isinstance(issues, dict) and any(
            isinstance(rec, dict) and (bool(rec.get("pending")) or bool(rec.get("closePending")))
            for rec in issues.values()
        )
        token_checked_raw = self.state.get("tokenCheckedAt")
        need_token_check = (
            token_checked_raw is None
            or now - parse_timestamp(token_checked_raw) >= TOKEN_CHECK_INTERVAL
        )

        if not has_pending_issues and not need_token_check:
            return

        if self.past_deadline():
            self.error("github_deadline")
            return

        notify_cfg = self.load_notify()
        token = notify_cfg["github_token"] if notify_cfg else None

        if has_pending_issues:
            sync_issues(
                state=self.state,
                simulate=self.cfg.simulate,
                api=self.api,
                token=token,
                now=now,
                save_state=self.save_state,
                past_deadline=self.past_deadline,
                on_error=self.error,
                record=self.cfg.record,
            )

        if need_token_check:
            if self.past_deadline():
                self.error("token_check_deadline")
                return
            if not token:
                self.error("token_check_no_token")
                return
            try:
                exp_header = self.api.check_github_token(token)
            except Exception as exc:
                self.error("github_token_check", exc)
                return

            expires_at = parse_token_expiration(exp_header)
            self.state["tokenExpiresAt"] = (
                format_utc(expires_at) if expires_at is not None else None
            )
            if expires_at is not None and expires_at - now < TOKEN_EXPIRY_WARN:
                exp_key = format_utc(expires_at)
                if self.state.get("tokenExpiryNotified") != exp_key:
                    text = format_token_expiry_slack(
                        self.cfg, now=now, expires_at=expires_at
                    )
                    if not self.send_slack(text, notice="token_expiry"):
                        # Slack 送信失敗時は tokenCheckedAt を更新せず、次の実行で再通知する。
                        return
                    self.state["tokenExpiryNotified"] = exp_key
            self.state["tokenCheckedAt"] = format_utc(now)

    def _send_ping(self) -> None:
        if not self.healthy:
            return
        if self.cfg.weekly_report:
            import weekly

            if weekly.should_hold_heartbeat(self):
                return
        cfg = self.load_notify()
        if cfg is None:
            return
        try:
            self.api.ping(cfg["healthcheck_url"])
        except Exception as exc:
            self.error("ping", exc)

    def run(self) -> int:
        self._queued_issue_events: list[tuple[str, str, str, bool]] = []

        # 1. 状態を読む
        if not self.load_state():
            self.action = "state_unreadable"
            self._log_summary()
            return 500

        # 2. ops-button の状態と動作の確認
        self._alerts.check_button_health_and_state()

        # 3. 続いている通知の処理（返事、2 通目、停止、止まったかの確認）
        self._alerts.process_ongoing()
        # 状態が変わっていれば、サイト確認（リセット前のロールバックがあり得る処理）の前に保存する。
        self.save_state()

        # 4. サイトの確認と判定（リセット前に状態を保存する）
        if self.past_deadline():
            self.error("site_check_deadline")
            self.site_result = "skipped_deadline"
            self.action = "deadline"
        else:
            site_ok, site_error = self.api.check_site(self.cfg.site_url)
            if site_ok:
                self._handle_site_ok()
            else:
                self._handle_site_failure(site_error or "接続の失敗")

        # 5. 検知処理
        self._alerts.run_detectors(self.detectors)

        # 6. ログの途絶の確認
        self._check_log_gap()

        # 7. ops-button のリクエスト数確認
        self._alerts.check_button_request_count()

        # 8. Slack 送信（新しい通知の前に状態を保存する）
        self._send_pending_slack_notifications()
        self._alerts.send_notifications()

        # 9. 状態を保存する（Slack 後、GitHub 前）
        self.save_state()

        # 10. Issue とトークン確認
        self._process_issues_and_token()

        # 11. 状態を保存する（GitHub 後）
        self.save_state()

        # 12. ハートビート（週次レポートが有効なら、判定用に先に状態を読む）
        if self.cfg.weekly_report:
            import weekly

            weekly.prefetch_for_heartbeat(self)
        self._send_ping()

        # 13. 週次レポート（例外は内部で捕捉し、戻り値に影響させない）
        if self.cfg.weekly_report:
            import weekly

            weekly.maybe_run_weekly(self)

        self._log_summary()
        return 200 if self.healthy else 500

    def _log_summary(self) -> None:
        outage = self.state.get("outage")
        failures = outage.get("count", 0) if isinstance(outage, dict) else 0
        self.log(
            f"site={self.site_result} vm={self.vm_status_log} "
            f"failures={failures} action={self.action}"
        )


def handle_request(env, api_factory, now, log=print, detectors=()) -> int:
    try:
        cfg = parse_env(env)
    except (TypeError, ValueError):
        log("ERROR: invalid_environment")
        return 500
    watch = Watch(cfg, api_factory(cfg), now, log, detectors=detectors)
    return watch.run()
