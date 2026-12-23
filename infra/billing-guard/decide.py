"""請求を自動で止める関数の判断と処理手順。

標準ライブラリのみを使い、Google Cloud の API 呼び出しは引数で受け取る。
"""

from __future__ import annotations

import base64
import calendar
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
import json
import math
import re
from typing import Any
import urllib.request

ALLOWED_THRESHOLDS: tuple[tuple[float, str], ...] = (
    (0.8, "0.8"),
    (1.0, "1.0"),
)
ALLOWED_THRESHOLD_LABELS: frozenset[str] = frozenset(
    label for _, label in ALLOWED_THRESHOLDS
)
HTTP_TIMEOUT_SECONDS = 10
CONFIG_OBJECT_NAME = "notify.json"
MONTHLY_LIMIT_OBJECT_NAME = "monthly-limit.json"
STATE_OBJECT_NAME = "month-state.json"
MAX_STATE_WRITE_RETRIES = 3
NOTIFICATION_COOLDOWN = timedelta(hours=6)
GROWTH_MIN_INCREASE_JPY = Decimal("100")
JST = timezone(timedelta(hours=9))

REPORTS_URL = "https://console.cloud.google.com/billing/reports"
MANAGE_URL = "https://console.cloud.google.com/billing/manage"
RECOVERY_GUIDE_URL = (
    "https://github.com/Satsuki-Labs/satsukiohta-portfolio/blob/main/"
    "infra/terraform/admin/README.md#請求が止まった後に復旧する手順"
)

FAILURE_REASON_MAP: dict[str, str] = {
    "PermissionDenied": "権限不足",
    "Forbidden": "権限不足",
    "Unauthenticated": "認証の失敗",
    "NotFound": "プロジェクトが見つからない",
    "DeadlineExceeded": "Google Cloud からの応答の時間切れ",
    "TimeoutError": "Google Cloud からの応答の時間切れ",
    "RetryError": "Google Cloud からの応答の時間切れ",
    "ServiceUnavailable": "Google Cloud の側の一時的なエラー",
    "InternalServerError": "Google Cloud の側の一時的なエラー",
    "TooManyRequests": "Google Cloud の側の一時的なエラー",
    "ResourceExhausted": "Google Cloud の側の一時的なエラー",
}
DEFAULT_FAILURE_REASON = "予期しないエラー"

_POSITIVE_INT_RE = re.compile(r"^[0-9]+$")
_YEAR_MONTH_RE = re.compile(r"^[0-9]{4}-(0[1-9]|1[0-2])$")


class BillingState(Enum):
    """対象プロジェクトの請求が現在つながっているかの確認結果。"""

    ENABLED = "enabled"
    DISABLED = "disabled"
    UNKNOWN = "unknown"


class StateConflictError(Exception):
    """month-state.json の書き込みで世代が一致しなかったときの例外。"""


@dataclass(frozen=True)
class Config:
    target_project_id: str
    admin_project_id: str
    is_test_target: bool
    stop_amount_jpy: int
    budget_id: str
    billing_account_id: str
    simulate: bool
    config_bucket: str
    state_bucket: str


@dataclass(frozen=True)
class NotifyConfig:
    slack_webhook_url: str
    healthcheck_url: str


@dataclass(frozen=True)
class Notification:
    budget_id: str
    billing_account_id: str
    cost_amount: float
    budget_amount: float | None
    currency_code: str
    cost_interval_start: str
    cost_interval_start_dt: datetime
    alert_threshold_exceeded: str | None


@dataclass(frozen=True)
class StoppedRecord:
    amount_jpy: float
    at: datetime


@dataclass(frozen=True)
class FailureNotificationRecord:
    at: datetime
    reason: str


@dataclass(frozen=True)
class GrowthNotificationRecord:
    at: datetime
    amount_jpy: float


@dataclass(frozen=True)
class MonthState:
    cost_interval_start: str
    cost_interval_start_dt: datetime
    sent_thresholds: frozenset[str] = frozenset()
    stopped: StoppedRecord | None = None
    # 請求先のリンクは解除したが、停止の通知を Slack に送れていない。
    stop_notification_pending: bool = False
    last_failure_notification: FailureNotificationRecord | None = None
    last_growth_notification: GrowthNotificationRecord | None = None


@dataclass(frozen=True)
class RunResult:
    ok: bool
    ignored: bool
    config_error: bool
    failed_projects: tuple[str, ...]


def _parse_bool_env(env: Mapping[str, str], name: str) -> tuple[bool | None, str | None]:
    raw = env.get(name)
    if not isinstance(raw, str):
        return None, f"{name} is missing"
    lowered = raw.lower()
    if lowered == "true":
        return True, None
    if lowered == "false":
        return False, None
    return None, f"{name} must be 'true' or 'false'"


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc)


def _format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _normalize_threshold(value: Any) -> tuple[bool, str | None]:
    """しきい値の値を検証し、Slack に送る段（0.8・1.0）の文字列にそろえる。"""
    if value is None:
        return True, None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False, None
    if not math.isfinite(value):
        return False, None
    # 予算通知には超えたしきい値のうち最大のものだけが入る。
    if value > 1.0:
        return True, "1.0"
    for numeric, label in ALLOWED_THRESHOLDS:
        if math.isclose(float(value), numeric, rel_tol=0.0, abs_tol=1e-9):
            return True, label
    return True, None


def _parse_budget_amount(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return float(value)


def _escape_slack(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _floor_jpy(amount: float | int) -> int:
    return math.floor(amount)


def _format_jpy(amount: float | int) -> str:
    return f"¥{_floor_jpy(amount):,}"


def _format_jst_datetime(dt: datetime) -> str:
    return dt.astimezone(JST).strftime("%Y-%m-%d %H:%M JST")


def _format_year_month(cost_interval_start_dt: datetime) -> str:
    start_utc = cost_interval_start_dt.astimezone(timezone.utc)
    return f"{start_utc.year}年{start_utc.month}月"


def _failure_reason_text(exc_name: str) -> str:
    return FAILURE_REASON_MAP.get(exc_name, DEFAULT_FAILURE_REASON)


def parse_env(env: Mapping[str, str]) -> tuple[Config | None, str | None]:
    """環境変数を読み込み、欠けや形の誤りを確かめる。"""
    target_project_id = env.get("TARGET_PROJECT_ID")
    if not isinstance(target_project_id, str) or not target_project_id.strip():
        return None, "TARGET_PROJECT_ID is missing or empty"

    admin_project_id = env.get("ADMIN_PROJECT_ID")
    if not isinstance(admin_project_id, str) or not admin_project_id.strip():
        return None, "ADMIN_PROJECT_ID is missing or empty"

    if target_project_id.strip() == admin_project_id.strip():
        return None, "TARGET_PROJECT_ID must not equal ADMIN_PROJECT_ID"

    is_test_target, test_err = _parse_bool_env(env, "IS_TEST_TARGET")
    if is_test_target is None:
        return None, test_err

    raw_stop = env.get("STOP_AMOUNT_JPY")
    if not isinstance(raw_stop, str) or not _POSITIVE_INT_RE.fullmatch(raw_stop):
        return None, "STOP_AMOUNT_JPY must be a positive integer string"
    stop_amount_jpy = int(raw_stop)
    if stop_amount_jpy <= 0:
        return None, "STOP_AMOUNT_JPY must be greater than zero"

    budget_id = env.get("BUDGET_ID")
    if not isinstance(budget_id, str) or not budget_id.strip():
        return None, "BUDGET_ID is missing or empty"

    billing_account_id = env.get("BILLING_ACCOUNT_ID")
    if not isinstance(billing_account_id, str) or not billing_account_id.strip():
        return None, "BILLING_ACCOUNT_ID is missing or empty"

    simulate, sim_err = _parse_bool_env(env, "SIMULATE")
    if simulate is None:
        return None, sim_err

    config_bucket = env.get("CONFIG_BUCKET")
    if not isinstance(config_bucket, str) or not config_bucket.strip():
        return None, "CONFIG_BUCKET is missing or empty"

    state_bucket = env.get("STATE_BUCKET")
    if not isinstance(state_bucket, str) or not state_bucket.strip():
        return None, "STATE_BUCKET is missing or empty"

    return (
        Config(
            target_project_id=target_project_id.strip(),
            admin_project_id=admin_project_id.strip(),
            is_test_target=is_test_target,
            stop_amount_jpy=stop_amount_jpy,
            budget_id=budget_id.strip(),
            billing_account_id=billing_account_id.strip(),
            simulate=simulate,
            config_bucket=config_bucket.strip(),
            state_bucket=state_bucket.strip(),
        ),
        None,
    )


def parse_notification(message: Any) -> tuple[Notification | None, str | None]:
    """Pub/Sub の message から属性と JSON を取り出して検証する。"""
    if not isinstance(message, Mapping):
        return None, "message is not a mapping"

    attributes = message.get("attributes")
    if not isinstance(attributes, Mapping):
        return None, "message.attributes is missing or not a mapping"

    budget_id = attributes.get("budgetId")
    billing_account_id = attributes.get("billingAccountId")
    if not isinstance(budget_id, str) or not budget_id.strip():
        return None, "attributes.budgetId is missing or invalid"
    if not isinstance(billing_account_id, str) or not billing_account_id.strip():
        return None, "attributes.billingAccountId is missing or invalid"

    raw_data = message.get("data")
    if not isinstance(raw_data, (str, bytes)) or not raw_data:
        return None, "message.data is missing or empty"

    try:
        decoded_bytes = base64.b64decode(raw_data, validate=True)
        decoded_text = decoded_bytes.decode("utf-8")
        payload = json.loads(decoded_text)
    except Exception:
        return None, "message.data is not valid base64 UTF-8 JSON"

    if not isinstance(payload, Mapping):
        return None, "payload JSON is not an object"

    cost_amount = payload.get("costAmount")
    if isinstance(cost_amount, bool) or not isinstance(cost_amount, (int, float)):
        return None, "costAmount is missing or not a number"
    if not math.isfinite(cost_amount):
        return None, "costAmount is not finite"

    currency_code = payload.get("currencyCode")
    if not isinstance(currency_code, str) or not currency_code.strip():
        return None, "currencyCode is missing or invalid"

    cost_interval_start = payload.get("costIntervalStart")
    if not isinstance(cost_interval_start, str) or not cost_interval_start.strip():
        return None, "costIntervalStart is missing or invalid"
    start_dt = _parse_iso_utc(cost_interval_start)
    if start_dt is None:
        return None, "costIntervalStart is not a valid timezone-aware ISO-8601 timestamp"

    threshold_ok, threshold = _normalize_threshold(
        payload.get("alertThresholdExceeded")
    )
    if not threshold_ok:
        return None, "alertThresholdExceeded is invalid"

    budget_amount = _parse_budget_amount(payload.get("budgetAmount"))

    return (
        Notification(
            budget_id=budget_id.strip(),
            billing_account_id=billing_account_id.strip(),
            cost_amount=float(cost_amount),
            budget_amount=budget_amount,
            currency_code=currency_code.strip(),
            cost_interval_start=cost_interval_start.strip(),
            cost_interval_start_dt=start_dt,
            alert_threshold_exceeded=threshold,
        ),
        None,
    )


def is_current_month(cost_interval_start_dt: datetime, now_utc: datetime) -> bool:
    """今の時刻（UTC）が costIntervalStart の翌月の同じ日時より前かを返す。"""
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


def parse_notify_config(raw_text: str) -> NotifyConfig | None:
    """notify.json の中身を検証して読み込む。"""
    try:
        data = json.loads(raw_text)
    except ValueError:
        return None
    if not isinstance(data, Mapping):
        return None
    slack_url = data.get("slack_webhook_url")
    hc_url = data.get("healthcheck_url")
    if not isinstance(slack_url, str) or not slack_url.startswith("https://"):
        return None
    if not isinstance(hc_url, str) or not hc_url.startswith("https://"):
        return None
    return NotifyConfig(slack_webhook_url=slack_url, healthcheck_url=hc_url)


def resolve_effective_stop_amount(
    *,
    config: Config,
    cost_interval_start_dt: datetime,
    read_config: Callable[[str, str], str | None],
    log: Callable[[str], None],
) -> int:
    """monthly-limit.json を読み、その月に効いている止める額を返す。"""
    default_amount = config.stop_amount_jpy
    try:
        raw_text = read_config(config.config_bucket, MONTHLY_LIMIT_OBJECT_NAME)
    except Exception as exc:
        log(
            f"ERROR: failed to read {MONTHLY_LIMIT_OBJECT_NAME} "
            f"({type(exc).__name__}); using default stop amount"
        )
        return default_amount

    if raw_text is None:
        return default_amount

    try:
        data = json.loads(raw_text)
    except ValueError:
        log(
            f"ERROR: {MONTHLY_LIMIT_OBJECT_NAME} is not valid JSON; "
            "using default stop amount"
        )
        return default_amount

    if not isinstance(data, Mapping):
        log(
            f"ERROR: {MONTHLY_LIMIT_OBJECT_NAME} must be a JSON object; "
            "using default stop amount"
        )
        return default_amount

    month = data.get("month")
    if not isinstance(month, str) or not _YEAR_MONTH_RE.fullmatch(month):
        log(
            f"ERROR: {MONTHLY_LIMIT_OBJECT_NAME} has invalid month; "
            "using default stop amount"
        )
        return default_amount

    expected_month = cost_interval_start_dt.astimezone(timezone.utc).strftime("%Y-%m")
    if month != expected_month:
        return default_amount

    stop_amount = data.get("stop_amount_jpy")
    if (
        isinstance(stop_amount, bool)
        or not isinstance(stop_amount, int)
        or stop_amount <= default_amount
    ):
        log(
            f"ERROR: {MONTHLY_LIMIT_OBJECT_NAME} has invalid stop_amount_jpy; "
            "using default stop amount"
        )
        return default_amount

    return stop_amount


def empty_month_state(notif: Notification) -> MonthState:
    return MonthState(
        cost_interval_start=notif.cost_interval_start,
        cost_interval_start_dt=notif.cost_interval_start_dt,
    )


def parse_month_state(raw_text: str) -> MonthState | None:
    """month-state.json の中身を検証して読み込む。"""
    try:
        data = json.loads(raw_text)
    except ValueError:
        return None
    if not isinstance(data, Mapping):
        return None

    interval = data.get("costIntervalStart")
    if not isinstance(interval, str) or not interval.strip():
        return None
    interval_dt = _parse_iso_utc(interval)
    if interval_dt is None:
        return None

    raw_thresholds = data.get("sentThresholds")
    if not isinstance(raw_thresholds, list):
        return None
    sent_thresholds: set[str] = set()
    for item in raw_thresholds:
        if not isinstance(item, str) or item not in ALLOWED_THRESHOLD_LABELS:
            return None
        sent_thresholds.add(item)

    stopped: StoppedRecord | None = None
    raw_stopped = data.get("stopped")
    if raw_stopped is not None:
        if not isinstance(raw_stopped, Mapping):
            return None
        amt = raw_stopped.get("amountJpy")
        at_dt = _parse_iso_utc(raw_stopped.get("at"))
        if (
            isinstance(amt, bool)
            or not isinstance(amt, (int, float))
            or not math.isfinite(amt)
            or at_dt is None
        ):
            return None
        stopped = StoppedRecord(amount_jpy=float(amt), at=at_dt)

    # この項目がない記録（項目を足す前のもの）は、送信済みとして扱う。
    stop_pending = data.get("stopNotificationPending", False)
    if not isinstance(stop_pending, bool):
        return None

    last_failure: FailureNotificationRecord | None = None
    raw_failure = data.get("lastFailureNotification")
    if raw_failure is not None:
        if not isinstance(raw_failure, Mapping):
            return None
        at_dt = _parse_iso_utc(raw_failure.get("at"))
        reason = raw_failure.get("reason")
        if at_dt is None or not isinstance(reason, str) or not reason.strip():
            return None
        last_failure = FailureNotificationRecord(at=at_dt, reason=reason.strip())

    last_growth: GrowthNotificationRecord | None = None
    raw_growth = data.get("lastGrowthNotification")
    if raw_growth is not None:
        if not isinstance(raw_growth, Mapping):
            return None
        at_dt = _parse_iso_utc(raw_growth.get("at"))
        amt = raw_growth.get("amountJpy")
        if (
            at_dt is None
            or isinstance(amt, bool)
            or not isinstance(amt, (int, float))
            or not math.isfinite(amt)
        ):
            return None
        last_growth = GrowthNotificationRecord(at=at_dt, amount_jpy=float(amt))

    return MonthState(
        cost_interval_start=interval.strip(),
        cost_interval_start_dt=interval_dt,
        sent_thresholds=frozenset(sent_thresholds),
        stopped=stopped,
        stop_notification_pending=stop_pending,
        last_failure_notification=last_failure,
        last_growth_notification=last_growth,
    )


def serialize_month_state(state: MonthState) -> str:
    payload: dict[str, Any] = {
        "costIntervalStart": state.cost_interval_start,
        "sentThresholds": sorted(state.sent_thresholds, key=float),
        "stopped": (
            None
            if state.stopped is None
            else {
                "amountJpy": state.stopped.amount_jpy,
                "at": _format_iso_utc(state.stopped.at),
            }
        ),
        "stopNotificationPending": state.stop_notification_pending,
        "lastFailureNotification": (
            None
            if state.last_failure_notification is None
            else {
                "at": _format_iso_utc(state.last_failure_notification.at),
                "reason": state.last_failure_notification.reason,
            }
        ),
        "lastGrowthNotification": (
            None
            if state.last_growth_notification is None
            else {
                "at": _format_iso_utc(state.last_growth_notification.at),
                "amountJpy": state.last_growth_notification.amount_jpy,
            }
        ),
    }
    return json.dumps(payload, ensure_ascii=False)


def post_slack(
    webhook_url: str, text: str, timeout: int = HTTP_TIMEOUT_SECONDS
) -> None:
    """Slack の Webhook に文を送る（標準ライブラリ urllib.request、待ち時間 10 秒）。"""
    body = json.dumps({"text": text}).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        resp.read()


def ping_healthcheck(
    healthcheck_url: str, timeout: int = HTTP_TIMEOUT_SECONDS
) -> None:
    """Healthchecks.io に合図を送る（標準ライブラリ urllib.request、待ち時間 10 秒）。"""
    req = urllib.request.Request(healthcheck_url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        resp.read()


def format_threshold_80_message(
    notif: Notification, effective_stop_amount: int
) -> str:
    assert notif.budget_amount is not None
    ym = _format_year_month(notif.cost_interval_start_dt)
    cost = _format_jpy(notif.cost_amount)
    budget = _format_jpy(notif.budget_amount)
    limit = _format_jpy(effective_stop_amount)
    return (
        "<!channel> ⚠️ *[billing-guard] 費用が予算の 80% に達しました*\n"
        "\n"
        f"{ym}：{cost}（予算 {budget} / {limit} で自動停止）\n"
        f"まだ何も止めていません。心当たりがなければ、Google Cloud の<{REPORTS_URL}|費用の内訳>を確認してください。"
    )


def format_threshold_100_message(
    notif: Notification, effective_stop_amount: int
) -> str:
    assert notif.budget_amount is not None
    ym = _format_year_month(notif.cost_interval_start_dt)
    cost = _format_jpy(notif.cost_amount)
    budget = _format_jpy(notif.budget_amount)
    remaining_jpy = max(0, effective_stop_amount - _floor_jpy(notif.cost_amount))
    remaining = f"¥{remaining_jpy:,}"
    return (
        "<!channel> ⚠️ *[billing-guard] 費用が予算の 100% に達しました*\n"
        "\n"
        f"{ym}：{cost}（予算 {budget} / あと {remaining} で自動停止）\n"
        f"まだ何も止めていません。早めに Google Cloud の<{REPORTS_URL}|費用の内訳>で原因を確認してください。"
    )


def format_prod_stopped_message(
    *,
    config: Config,
    notif: Notification,
    effective_stop_amount: int,
    now_utc: datetime,
) -> str:
    cost = _format_jpy(notif.cost_amount)
    limit = _format_jpy(effective_stop_amount)
    ym = _format_year_month(notif.cost_interval_start_dt)
    jst = _format_jst_datetime(now_utc)
    target = _escape_slack(config.target_project_id)
    billing_account = _escape_slack(config.billing_account_id)
    return (
        "<!channel> 🚨 *[billing-guard] prod の VM を止めました*\n"
        "\n"
        f"{cost} に達したため、支払いアカウントから切り離して有料サービスを止めました。\n"
        f"<{REPORTS_URL}|費用の内訳>を確認し、下のメモを AI に渡して原因を調べてください（戻すときは<{RECOVERY_GUIDE_URL}|復旧手順>を確認）。\n"
        "\n"
        "```\n"
        f"日時: {jst}\n"
        f"対象: {target}\n"
        f"支払いアカウント: {billing_account}\n"
        f"費用: {cost}（{ym} / 上限 {limit}）\n"
        "結果: 支払いアカウントから切り離し済み\n"
        "復旧手順: infra/terraform/admin/README.md「請求が止まった後に復旧する手順」\n"
        "```"
    )


def format_prod_stop_failed_message(
    *,
    config: Config,
    notif: Notification,
    effective_stop_amount: int,
    now_utc: datetime,
    exc_name: str,
) -> str:
    cost = _format_jpy(notif.cost_amount)
    limit = _format_jpy(effective_stop_amount)
    ym = _format_year_month(notif.cost_interval_start_dt)
    jst = _format_jst_datetime(now_utc)
    target = _escape_slack(config.target_project_id)
    admin = _escape_slack(config.admin_project_id)
    billing_account = _escape_slack(config.billing_account_id)
    safe_exc = _escape_slack(exc_name)
    reason_text = _escape_slack(_failure_reason_text(exc_name))
    return (
        "<!channel> 🚨 *[billing-guard] prod の VM を止められませんでした*\n"
        "\n"
        f"{cost} に達しましたが、{reason_text}のため支払いアカウントから切り離せませんでした。\n"
        f"急いで Google Cloud の<{MANAGE_URL}|支払いアカウントの管理画面>から手動で切り離し、下のメモを AI に渡してください（<{REPORTS_URL}|費用の内訳>）。\n"
        "\n"
        "```\n"
        f"日時: {jst}\n"
        f"対象: {target}\n"
        f"支払いアカウント: {billing_account}\n"
        f"費用: {cost}（{ym} / 上限 {limit}）\n"
        f"結果: 切り離しに失敗（{safe_exc}）\n"
        f"ログ確認: gcloud logging read 'resource.labels.service_name=\"billing-guard\"' --project {admin} --freshness=1d\n"
        "手順書: infra/terraform/admin/README.md\n"
        "```"
    )


def format_growth_message(
    *,
    config: Config,
    notif: Notification,
    stopped_amount_jpy: float,
    effective_stop_amount: int,
    now_utc: datetime,
) -> str:
    cost = _format_jpy(notif.cost_amount)
    stopped_cost = _format_jpy(stopped_amount_jpy)
    limit = _format_jpy(effective_stop_amount)
    ym = _format_year_month(notif.cost_interval_start_dt)
    jst = _format_jst_datetime(now_utc)
    admin = _escape_slack(config.admin_project_id)
    billing_account = _escape_slack(config.billing_account_id)
    return (
        "<!channel> 🚨 *[billing-guard] prod 停止後も費用が増え続けています*\n"
        "\n"
        f"prod の VM を止めた後も費用が増え、{cost} に達しました（停止時 {stopped_cost}）。通知システムは自動では止まりません。\n"
        f"<{REPORTS_URL}|費用の内訳>で通知システム側の費用を確認し、増えていれば<{MANAGE_URL}|支払いアカウントの管理画面>から手動で切り離して、下のメモを AI に渡してください。\n"
        "\n"
        "```\n"
        f"日時: {jst}\n"
        f"対象: {admin}（prod は切り離し済み）\n"
        f"支払いアカウント: {billing_account}\n"
        f"費用: {cost}（{ym} / 停止時 {stopped_cost} / 上限 {limit}）\n"
        "状況: prod 停止後も費用が増加中（通知システムは自動停止しない設定）\n"
        f"ログ確認: gcloud logging read 'resource.labels.service_name=\"billing-guard\"' --project {admin} --freshness=1d\n"
        "手順書: infra/terraform/admin/README.md\n"
        "```"
    )


def format_simulate_stop_message(
    notif: Notification, effective_stop_amount: int
) -> str:
    cost = _format_jpy(notif.cost_amount)
    limit = _format_jpy(effective_stop_amount)
    return (
        "<!channel> 🧪 *[billing-guard / テスト] prod の VM の停止テスト*\n"
        "\n"
        f"テスト設定のため、何も止めていません。本番では {cost}（上限 {limit}）で支払いアカウントから切り離し、有料サービスを止めます。"
    )


def format_test_target_stopped_message(
    config: Config, notif: Notification, effective_stop_amount: int
) -> str:
    target = _escape_slack(config.target_project_id)
    cost = _format_jpy(notif.cost_amount)
    limit = _format_jpy(effective_stop_amount)
    return (
        "<!channel> 🧪 *[billing-guard / テスト] テスト用プロジェクトを止めました*\n"
        "\n"
        f"`{target}` を支払いアカウントから実際に切り離しました（{cost} / 上限 {limit}）。\n"
        f"prod の VM・通知システムに影響はありません。Google Cloud の<{MANAGE_URL}|支払いアカウントの管理画面>で確認してください。"
    )


def format_test_target_stop_failed_message(
    config: Config, notif: Notification, exc_name: str
) -> str:
    target = _escape_slack(config.target_project_id)
    cost = _format_jpy(notif.cost_amount)
    safe_exc = _escape_slack(exc_name)
    reason_text = _escape_slack(_failure_reason_text(exc_name))
    return (
        "<!channel> 🧪 *[billing-guard / テスト] テスト用プロジェクトを止められませんでした*\n"
        "\n"
        f"{cost} に達しましたが、{reason_text}のため `{target}` を支払いアカウントから切り離せませんでした（{safe_exc}）。\n"
        "prod の VM・通知システムに影響はありません。"
    )


def _load_notify_config(
    config: Config,
    read_config: Callable[[str, str], str | None],
    log: Callable[[str], None],
) -> NotifyConfig | None:
    try:
        raw_notify = read_config(config.config_bucket, CONFIG_OBJECT_NAME)
        if raw_notify is None:
            log(
                f"ERROR: {CONFIG_OBJECT_NAME} not found; "
                "skipping Slack and Healthchecks.io"
            )
            return None
        parsed = parse_notify_config(raw_notify)
        if parsed is None:
            log(
                f"ERROR: {CONFIG_OBJECT_NAME} is invalid; "
                "skipping Slack and Healthchecks.io"
            )
            return None
        return parsed
    except Exception as exc:
        log(
            f"ERROR: failed to read {CONFIG_OBJECT_NAME} "
            f"({type(exc).__name__}); skipping Slack and Healthchecks.io"
        )
        return None


def _try_send_slack(
    *,
    notify_cfg: NotifyConfig | None,
    text: str,
    label: str,
    send_slack: Callable[[str, str], None],
    log: Callable[[str], None],
) -> bool:
    """Slack に送信し、成功したかを返す。"""
    if notify_cfg is None:
        return False
    try:
        send_slack(notify_cfg.slack_webhook_url, text)
    except Exception as exc:
        log(f"ERROR: failed to send {label} to Slack ({type(exc).__name__})")
        return False
    return True


def _send_healthcheck_if_ok(
    *,
    notify_cfg: NotifyConfig | None,
    has_error: bool,
    send_healthcheck: Callable[[str], None],
    log: Callable[[str], None],
) -> None:
    """この実行で `ERROR:` のログが 1 行も出なかったときだけ、Healthchecks.io へ ping を送る。"""
    if notify_cfg is not None and not has_error:
        try:
            send_healthcheck(notify_cfg.healthcheck_url)
        except Exception as exc:
            log(
                "ERROR: failed to send Healthchecks.io ping "
                f"({type(exc).__name__})"
            )


def _format_tier_message(
    notif: Notification, effective_stop_amount: int
) -> str | None:
    if notif.alert_threshold_exceeded == "0.8":
        return format_threshold_80_message(notif, effective_stop_amount)
    if notif.alert_threshold_exceeded == "1.0":
        return format_threshold_100_message(notif, effective_stop_amount)
    return None


def _should_send_failure_notification(
    state: MonthState, reason: str, now_utc: datetime
) -> bool:
    prev = state.last_failure_notification
    if prev is None:
        return True
    if prev.reason != reason:
        return True
    return (now_utc - prev.at) >= NOTIFICATION_COOLDOWN


def _should_send_growth_notification(
    state: MonthState, cost_amount: float, now_utc: datetime
) -> bool:
    if state.stopped is None:
        return False
    if state.last_growth_notification is not None:
        base_amount = state.last_growth_notification.amount_jpy
        base_at = state.last_growth_notification.at
    else:
        base_amount = state.stopped.amount_jpy
        base_at = state.stopped.at
    increase = Decimal(str(cost_amount)) - Decimal(str(base_amount))
    return increase >= GROWTH_MIN_INCREASE_JPY and (
        now_utc - base_at
    ) >= NOTIFICATION_COOLDOWN


class _ErrorTrackingLog:
    """受け取った行をログに出し、`ERROR:` で始まる行が出たかを記録する。"""

    def __init__(self, log: Callable[[str], None]) -> None:
        self._log = log
        self.has_error = False

    def __call__(self, line: str) -> None:
        if line.startswith("ERROR:"):
            self.has_error = True
        self._log(line)


def _write_new_month_empty_state(
    *,
    config: Config,
    notif: Notification,
    initial_generation: int,
    read_state: Callable[[str, str], tuple[str | None, int]],
    write_state: Callable[[str, str, str, int], int | None],
    log: Callable[[str], None],
) -> tuple[MonthState, int, bool]:
    """新しい月の空の記録を保存する。戻り値は (state, generation, ignore_notification)。"""
    empty = empty_month_state(notif)
    generation = initial_generation
    for attempt in range(MAX_STATE_WRITE_RETRIES + 1):
        try:
            new_gen = write_state(
                config.state_bucket,
                STATE_OBJECT_NAME,
                serialize_month_state(empty),
                generation,
            )
            return empty, (generation if new_gen is None else new_gen), False
        except StateConflictError:
            log(
                f"INFO: {STATE_OBJECT_NAME} generation conflict on new-month init "
                f"(attempt={attempt + 1})"
            )
            if attempt >= MAX_STATE_WRITE_RETRIES:
                break
            try:
                raw_re, re_gen = read_state(config.state_bucket, STATE_OBJECT_NAME)
            except Exception as exc:
                log(
                    f"ERROR: failed to re-read {STATE_OBJECT_NAME} "
                    f"({type(exc).__name__})"
                )
                return empty, generation, False
            if raw_re is not None:
                re_state = parse_month_state(raw_re)
                if re_state is not None:
                    if re_state.cost_interval_start_dt > notif.cost_interval_start_dt:
                        log(
                            f"IGNORED: {STATE_OBJECT_NAME} already moved to a newer month"
                        )
                        return re_state, re_gen, True
                    if re_state.cost_interval_start_dt == notif.cost_interval_start_dt:
                        return re_state, re_gen, False
                else:
                    log(
                        f"ERROR: {STATE_OBJECT_NAME} is invalid on re-read; "
                        "retrying empty month init"
                    )
            generation = re_gen
        except Exception as exc:
            log(
                f"ERROR: failed to write {STATE_OBJECT_NAME} ({type(exc).__name__})"
            )
            return empty, generation, False

    log(
        f"ERROR: failed to write {STATE_OBJECT_NAME} after "
        f"{MAX_STATE_WRITE_RETRIES} retries (StateConflictError)"
    )
    return empty, generation, False


def _commit_state_patch(
    *,
    config: Config,
    notif: Notification,
    state: MonthState,
    generation: int,
    patch: Callable[[MonthState], MonthState],
    read_state: Callable[[str, str], tuple[str | None, int]],
    write_state: Callable[[str, str, str, int], int | None],
    log: Callable[[str], None],
) -> tuple[MonthState, int, bool]:
    """変更分だけを当てて month-state.json を書く。競合時は読み直して3回まで書き直す。

    戻り値は (state, generation, newer_month_detected)。
    """
    current_state = state
    current_gen = generation
    updated = current_state
    force_write = False
    for attempt in range(MAX_STATE_WRITE_RETRIES + 1):
        updated = patch(current_state)
        if updated == current_state and not force_write:
            return current_state, current_gen, False
        try:
            new_gen = write_state(
                config.state_bucket,
                STATE_OBJECT_NAME,
                serialize_month_state(updated),
                current_gen,
            )
            return updated, (current_gen if new_gen is None else new_gen), False
        except StateConflictError:
            log(
                f"INFO: {STATE_OBJECT_NAME} generation conflict "
                f"(attempt={attempt + 1})"
            )
            if attempt >= MAX_STATE_WRITE_RETRIES:
                break
            try:
                raw_re, re_gen = read_state(config.state_bucket, STATE_OBJECT_NAME)
            except Exception as exc:
                log(
                    f"ERROR: failed to re-read {STATE_OBJECT_NAME} "
                    f"({type(exc).__name__})"
                )
                return updated, current_gen, False
            if raw_re is None:
                current_state = empty_month_state(notif)
                current_gen = re_gen
                force_write = True
                continue
            re_state = parse_month_state(raw_re)
            if re_state is None:
                log(
                    f"ERROR: {STATE_OBJECT_NAME} is invalid on re-read; "
                    "treating state as empty"
                )
                current_state = empty_month_state(notif)
                current_gen = re_gen
                force_write = True
                continue
            if re_state.cost_interval_start_dt > notif.cost_interval_start_dt:
                log(
                    f"INFO: {STATE_OBJECT_NAME} moved to a newer month; "
                    "skipping write"
                )
                return current_state, current_gen, True
            if re_state.cost_interval_start_dt < notif.cost_interval_start_dt:
                current_state = empty_month_state(notif)
                current_gen = re_gen
                force_write = True
                continue
            current_state = re_state
            current_gen = re_gen
            force_write = False
        except Exception as exc:
            log(
                f"ERROR: failed to write {STATE_OBJECT_NAME} ({type(exc).__name__})"
            )
            return updated, current_gen, False

    log(
        f"ERROR: failed to write {STATE_OBJECT_NAME} after "
        f"{MAX_STATE_WRITE_RETRIES} retries (StateConflictError)"
    )
    return updated, current_gen, False


def _handle_test_mode(
    *,
    config: Config,
    notif: Notification,
    effective_stop_amount: int,
    notify_cfg: NotifyConfig | None,
    disable_billing: Callable[[str], None],
    send_slack: Callable[[str, str], None],
    send_healthcheck: Callable[[str], None],
    log: _ErrorTrackingLog,
) -> RunResult:
    """試しのとき（SIMULATE=true または IS_TEST_TARGET=true）の動き。"""
    at_or_above = notif.cost_amount >= effective_stop_amount
    if not at_or_above:
        branch = "test_below_limit"
    elif config.simulate:
        branch = "test_simulate_stop"
    else:
        branch = "test_target_stop"

    log(
        f"RECEIVED: costAmount={notif.cost_amount} {notif.currency_code}, "
        f"threshold={notif.alert_threshold_exceeded}, "
        f"effective_stop_amount={effective_stop_amount}, "
        f"billing_state=not_checked, branch={branch}"
    )

    failed_projects: list[str] = []

    if branch == "test_below_limit":
        if notif.alert_threshold_exceeded is not None and notif.budget_amount is not None:
            tier_msg = _format_tier_message(notif, effective_stop_amount)
            if tier_msg is not None:
                _try_send_slack(
                    notify_cfg=notify_cfg,
                    text=tier_msg,
                    label=f"threshold {notif.alert_threshold_exceeded} notification",
                    send_slack=send_slack,
                    log=log,
                )
    elif branch == "test_simulate_stop":
        log(f"PROJECT: project={config.target_project_id} result=simulate_disable")
        _try_send_slack(
            notify_cfg=notify_cfg,
            text=format_simulate_stop_message(notif, effective_stop_amount),
            label="simulate stop notification",
            send_slack=send_slack,
            log=log,
        )
    else:
        # SIMULATE=false かつ IS_TEST_TARGET=true かつ止める額以上
        try:
            disable_billing(config.target_project_id)
        except Exception as exc:
            exc_name = type(exc).__name__
            log(
                f"PROJECT: project={config.target_project_id} "
                f"result=disable_failed error={exc_name}"
            )
            failed_projects.append(config.target_project_id)
            _try_send_slack(
                notify_cfg=notify_cfg,
                text=format_test_target_stop_failed_message(
                    config, notif, exc_name
                ),
                label="test target stop failed notification",
                send_slack=send_slack,
                log=log,
            )
        else:
            log(f"PROJECT: project={config.target_project_id} result=disabled")
            _try_send_slack(
                notify_cfg=notify_cfg,
                text=format_test_target_stopped_message(
                    config, notif, effective_stop_amount
                ),
                label="test target stopped notification",
                send_slack=send_slack,
                log=log,
            )

    _send_healthcheck_if_ok(
        notify_cfg=notify_cfg,
        has_error=log.has_error,
        send_healthcheck=send_healthcheck,
        log=log,
    )
    return RunResult(
        ok=len(failed_projects) == 0,
        ignored=False,
        config_error=False,
        failed_projects=tuple(failed_projects),
    )


def handle_event(
    *,
    env: Mapping[str, str],
    message: Any,
    now_utc: datetime,
    read_config: Callable[[str, str], str | None],
    read_state: Callable[[str, str], tuple[str | None, int]],
    write_state: Callable[[str, str, str, int], int | None],
    check_billing_state: Callable[[str], BillingState],
    disable_billing: Callable[[str], None],
    send_slack: Callable[[str, str], None] = post_slack,
    send_healthcheck: Callable[[str], None] = ping_healthcheck,
    log: Callable[[str], None] = print,
) -> RunResult:
    """予算の知らせを判定し、Slack 通知・請求停止・Healthchecks.io 合図を順に実行する。"""
    config, env_err = parse_env(env)
    if config is None:
        log(f"ERROR: invalid environment configuration: {env_err}")
        return RunResult(
            ok=False, ignored=True, config_error=True, failed_projects=()
        )

    # 1. 知らせを確かめる
    notif, parse_err = parse_notification(message)
    if notif is None:
        log(f"IGNORED: malformed notification: {parse_err}")
        return RunResult(
            ok=True, ignored=True, config_error=False, failed_projects=()
        )

    if (
        notif.budget_id != config.budget_id
        or notif.billing_account_id != config.billing_account_id
    ):
        log("IGNORED: budgetId or billingAccountId does not match")
        return RunResult(
            ok=True, ignored=True, config_error=False, failed_projects=()
        )

    if notif.currency_code != "JPY":
        log(f"IGNORED: currencyCode is not JPY ({notif.currency_code})")
        return RunResult(
            ok=True, ignored=True, config_error=False, failed_projects=()
        )

    if not is_current_month(notif.cost_interval_start_dt, now_utc):
        log(
            "IGNORED: notification is not for the current month "
            f"(costIntervalStart={notif.cost_interval_start})"
        )
        return RunResult(
            ok=True, ignored=True, config_error=False, failed_projects=()
        )

    if notif.budget_amount is None:
        log(
            "ERROR: budgetAmount is missing or invalid; "
            "skipping 80%/100% tier notifications"
        )

    # ここから先で `ERROR:` のログが出たかを記録し、最後に Healthchecks.io へ ping を送るかを判定する。
    log = _ErrorTrackingLog(log)

    # 2. その月に効いている止める額を決める
    effective_stop_amount = resolve_effective_stop_amount(
        config=config,
        cost_interval_start_dt=notif.cost_interval_start_dt,
        read_config=read_config,
        log=log,
    )

    # 3. 試しのとき（SIMULATE=true、または IS_TEST_TARGET=true）
    if config.simulate or config.is_test_target:
        notify_cfg = _load_notify_config(config, read_config, log)
        return _handle_test_mode(
            config=config,
            notif=notif,
            effective_stop_amount=effective_stop_amount,
            notify_cfg=notify_cfg,
            disable_billing=disable_billing,
            send_slack=send_slack,
            send_healthcheck=send_healthcheck,
            log=log,
        )

    # 4. 月を見る（month-state.json）
    state: MonthState
    generation = 0
    need_init_write = False
    try:
        raw_state, generation = read_state(config.state_bucket, STATE_OBJECT_NAME)
    except Exception as exc:
        log(
            f"ERROR: failed to read {STATE_OBJECT_NAME} ({type(exc).__name__}); "
            "treating state as empty"
        )
        state = empty_month_state(notif)
        generation = 0
    else:
        if raw_state is None:
            state = empty_month_state(notif)
            need_init_write = True
        else:
            parsed_state = parse_month_state(raw_state)
            if parsed_state is None:
                log(
                    f"ERROR: {STATE_OBJECT_NAME} is invalid; "
                    "treating state as empty"
                )
                state = empty_month_state(notif)
                need_init_write = True
            elif parsed_state.cost_interval_start_dt > notif.cost_interval_start_dt:
                log(
                    "IGNORED: notification costIntervalStart is older than "
                    f"{STATE_OBJECT_NAME}"
                )
                return RunResult(
                    ok=True,
                    ignored=True,
                    config_error=False,
                    failed_projects=(),
                )
            elif parsed_state.cost_interval_start_dt < notif.cost_interval_start_dt:
                state = empty_month_state(notif)
                need_init_write = True
            else:
                state = parsed_state

    if need_init_write:
        state, generation, should_ignore = _write_new_month_empty_state(
            config=config,
            notif=notif,
            initial_generation=generation,
            read_state=read_state,
            write_state=write_state,
            log=log,
        )
        if should_ignore:
            return RunResult(
                ok=True, ignored=True, config_error=False, failed_projects=()
            )

    notify_cfg = _load_notify_config(config, read_config, log)

    # 5. 本番の請求が今つながっているかを毎回確かめる
    try:
        billing_state = check_billing_state(config.target_project_id)
    except Exception as exc:
        log(
            f"ERROR: project={config.target_project_id} "
            f"check_billing_failed={type(exc).__name__}"
        )
        billing_state = BillingState.UNKNOWN
    if billing_state == BillingState.UNKNOWN:
        log(f"ERROR: project={config.target_project_id} billing state is unknown")

    at_or_above = notif.cost_amount >= effective_stop_amount
    branch = (
        f"{billing_state.value}_"
        f"{'at_or_above_limit' if at_or_above else 'below_limit'}"
    )
    log(
        f"RECEIVED: costAmount={notif.cost_amount} {notif.currency_code}, "
        f"threshold={notif.alert_threshold_exceeded}, "
        f"effective_stop_amount={effective_stop_amount}, "
        f"billing_state={billing_state.value}, branch={branch}"
    )

    failed_projects: list[str] = []

    state_write_disabled = False

    def commit(patch: Callable[[MonthState], MonthState]) -> None:
        nonlocal state, generation, state_write_disabled
        if state_write_disabled:
            return
        state, generation, newer_month = _commit_state_patch(
            config=config,
            notif=notif,
            state=state,
            generation=generation,
            patch=patch,
            read_state=read_state,
            write_state=write_state,
            log=log,
        )
        if newer_month:
            state_write_disabled = True

    def maybe_send_tier() -> None:
        tier = notif.alert_threshold_exceeded
        if tier is None or tier in state.sent_thresholds:
            return
        if notif.budget_amount is None:
            return
        tier_msg = _format_tier_message(notif, effective_stop_amount)
        if tier_msg is None:
            return
        sent_ok = _try_send_slack(
            notify_cfg=notify_cfg,
            text=tier_msg,
            label=f"threshold {tier} notification",
            send_slack=send_slack,
            log=log,
        )
        if sent_ok:
            commit(
                lambda base: replace(
                    base, sent_thresholds=base.sent_thresholds | {tier}
                )
            )

    def send_stop_notification(record: StoppedRecord) -> None:
        """停止した時点の金額と時刻で停止の通知を送り、成功したら未送信のフラグを下ろす。"""
        sent_ok = _try_send_slack(
            notify_cfg=notify_cfg,
            text=format_prod_stopped_message(
                config=config,
                notif=replace(notif, cost_amount=record.amount_jpy),
                effective_stop_amount=effective_stop_amount,
                now_utc=record.at,
            ),
            label="prod stopped notification",
            send_slack=send_slack,
            log=log,
        )
        if sent_ok:
            commit(lambda base: replace(base, stop_notification_pending=False))

    def attempt_disable(*, clear_stopped_on_failure: bool) -> None:
        try:
            disable_billing(config.target_project_id)
        except Exception as exc:
            exc_name = type(exc).__name__
            log(
                f"PROJECT: project={config.target_project_id} "
                f"result=disable_failed error={exc_name}"
            )
            failed_projects.append(config.target_project_id)
            if clear_stopped_on_failure:
                commit(
                    lambda base: replace(
                        base,
                        stopped=None,
                        stop_notification_pending=False,
                        last_growth_notification=None,
                    )
                )
            if _should_send_failure_notification(state, exc_name, now_utc):
                sent_ok = _try_send_slack(
                    notify_cfg=notify_cfg,
                    text=format_prod_stop_failed_message(
                        config=config,
                        notif=notif,
                        effective_stop_amount=effective_stop_amount,
                        now_utc=now_utc,
                        exc_name=exc_name,
                    ),
                    label="stop failed notification",
                    send_slack=send_slack,
                    log=log,
                )
                if sent_ok:
                    record = FailureNotificationRecord(
                        at=now_utc, reason=exc_name
                    )
                    commit(
                        lambda base: replace(
                            base, last_failure_notification=record
                        )
                    )
        else:
            log(f"PROJECT: project={config.target_project_id} result=disabled")
            stopped_record = StoppedRecord(
                amount_jpy=notif.cost_amount, at=now_utc
            )
            commit(
                lambda base: replace(
                    base,
                    stopped=stopped_record,
                    stop_notification_pending=True,
                    last_failure_notification=None,
                    last_growth_notification=None,
                )
            )
            send_stop_notification(stopped_record)

    def handle_already_disabled() -> None:
        log(
            f"PROJECT: project={config.target_project_id} "
            "result=already_disabled"
        )
        if state.stopped is None:
            fallback_stopped = StoppedRecord(
                amount_jpy=notif.cost_amount, at=now_utc
            )
            commit(
                lambda base: replace(
                    base,
                    last_failure_notification=None,
                    stopped=(
                        fallback_stopped
                        if base.stopped is None
                        else base.stopped
                    ),
                    last_growth_notification=(
                        None
                        if base.stopped is None
                        else base.last_growth_notification
                    ),
                )
            )
        elif state.last_failure_notification is not None:
            commit(lambda base: replace(base, last_failure_notification=None))

        if state.stopped is not None and state.stop_notification_pending:
            send_stop_notification(state.stopped)

        if _should_send_growth_notification(state, notif.cost_amount, now_utc):
            assert state.stopped is not None
            sent_ok = _try_send_slack(
                notify_cfg=notify_cfg,
                text=format_growth_message(
                    config=config,
                    notif=notif,
                    stopped_amount_jpy=state.stopped.amount_jpy,
                    effective_stop_amount=effective_stop_amount,
                    now_utc=now_utc,
                ),
                label="growth notification",
                send_slack=send_slack,
                log=log,
            )
            if sent_ok:
                growth_record = GrowthNotificationRecord(
                    at=now_utc, amount_jpy=notif.cost_amount
                )
                commit(
                    lambda base: replace(
                        base, last_growth_notification=growth_record
                    )
                )

    # 6. 請求の状態と、止める額に届いたかの組み合わせ（6通り）
    if billing_state == BillingState.ENABLED and at_or_above:
        attempt_disable(clear_stopped_on_failure=True)
    elif billing_state == BillingState.ENABLED and not at_or_above:
        commit(
            lambda base: replace(
                base,
                stopped=None,
                stop_notification_pending=False,
                last_failure_notification=None,
                last_growth_notification=None,
            )
        )
        maybe_send_tier()
    elif billing_state == BillingState.DISABLED and at_or_above:
        handle_already_disabled()
    elif billing_state == BillingState.DISABLED and not at_or_above:
        handle_already_disabled()
        maybe_send_tier()
    elif billing_state == BillingState.UNKNOWN and at_or_above:
        attempt_disable(clear_stopped_on_failure=False)
    else:
        # BillingState.UNKNOWN and not at_or_above
        maybe_send_tier()

    # 7. Healthchecks.io への合図
    _send_healthcheck_if_ok(
        notify_cfg=notify_cfg,
        has_error=log.has_error,
        send_healthcheck=send_healthcheck,
        log=log,
    )

    return RunResult(
        ok=len(failed_projects) == 0,
        ignored=False,
        config_error=False,
        failed_projects=tuple(failed_projects),
    )
