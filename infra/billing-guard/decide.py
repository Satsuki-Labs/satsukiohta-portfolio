"""請求を自動で止める関数の判断と処理手順。

標準ライブラリのみを使い、Google Cloud の API 呼び出しは引数で受け取る。
"""

from __future__ import annotations

import base64
import calendar
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import re
from typing import Any
import urllib.request

ALLOWED_THRESHOLDS: tuple[tuple[float, str], ...] = (
    (0.8, "0.8"),
    (1.0, "1.0"),
    (1.5, "1.5"),
)
HTTP_TIMEOUT_SECONDS = 10
CONFIG_OBJECT_NAME = "notify.json"
STATE_OBJECT_NAME = "sent.json"
_POSITIVE_INT_RE = re.compile(r"^[0-9]+$")


class StateConflictError(Exception):
    """sent.json の書き込みで世代が一致しなかったときの例外。"""


@dataclass(frozen=True)
class Config:
    target_projects: tuple[str, ...]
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
    currency_code: str
    cost_interval_start: str
    cost_interval_start_dt: datetime
    alert_threshold_exceeded: str | None


@dataclass(frozen=True)
class RunResult:
    ok: bool
    ignored: bool
    config_error: bool
    failed_projects: tuple[str, ...]


def _normalize_threshold(value: Any) -> tuple[bool, str | None]:
    """しきい値の値を検証し、対象の段（0.8・1.0・1.5）の文字列にそろえる。"""
    if value is None:
        return True, None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False, None
    if not math.isfinite(value):
        return False, None
    for numeric, label in ALLOWED_THRESHOLDS:
        if math.isclose(float(value), numeric, rel_tol=0.0, abs_tol=1e-9):
            return True, label
    return True, None


def _format_threshold_percent(threshold: str | None) -> str:
    if threshold is None:
        return "なし"
    return f"{round(float(threshold) * 100)}%"


def parse_env(env: Mapping[str, str]) -> tuple[Config | None, str | None]:
    """環境変数を読み込み、欠けや形の誤りを確かめる。"""
    raw_targets = env.get("TARGET_PROJECTS")
    if not isinstance(raw_targets, str) or not raw_targets.strip():
        return None, "TARGET_PROJECTS is missing or empty"
    parts = [part.strip() for part in raw_targets.split(",")]
    if any(not part for part in parts):
        return None, "TARGET_PROJECTS contains an empty entry"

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

    raw_simulate = env.get("SIMULATE")
    if not isinstance(raw_simulate, str):
        return None, "SIMULATE is missing"
    sim_lower = raw_simulate.lower()
    if sim_lower == "true":
        simulate = True
    elif sim_lower == "false":
        simulate = False
    else:
        return None, "SIMULATE must be 'true' or 'false'"

    config_bucket = env.get("CONFIG_BUCKET")
    if not isinstance(config_bucket, str) or not config_bucket.strip():
        return None, "CONFIG_BUCKET is missing or empty"

    state_bucket = env.get("STATE_BUCKET")
    if not isinstance(state_bucket, str) or not state_bucket.strip():
        return None, "STATE_BUCKET is missing or empty"

    return (
        Config(
            target_projects=tuple(parts),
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
    try:
        start_dt = datetime.fromisoformat(cost_interval_start)
    except ValueError:
        return None, "costIntervalStart is not a valid ISO-8601 timestamp"
    if start_dt.tzinfo is None:
        return None, "costIntervalStart must include timezone information"

    threshold_ok, threshold = _normalize_threshold(
        payload.get("alertThresholdExceeded")
    )
    if not threshold_ok:
        return None, "alertThresholdExceeded is invalid"

    return (
        Notification(
            budget_id=budget_id.strip(),
            billing_account_id=billing_account_id.strip(),
            cost_amount=float(cost_amount),
            currency_code=currency_code.strip(),
            cost_interval_start=cost_interval_start.strip(),
            cost_interval_start_dt=start_dt.astimezone(timezone.utc),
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
    if not isinstance(slack_url, str) or not slack_url.startswith(
        ("https://", "http://")
    ):
        return None
    if not isinstance(hc_url, str) or not hc_url.startswith(
        ("https://", "http://")
    ):
        return None
    return NotifyConfig(slack_webhook_url=slack_url, healthcheck_url=hc_url)


def parse_sent_state(raw_text: str) -> tuple[str | None, set[str]] | None:
    """sent.json の中身を検証して読み込む。"""
    try:
        data = json.loads(raw_text)
    except ValueError:
        return None
    if not isinstance(data, Mapping):
        return None
    interval = data.get("costIntervalStart")
    thresholds = data.get("thresholds")
    if not isinstance(interval, str) or not interval.strip():
        return None
    if not isinstance(thresholds, list):
        return None
    parsed: set[str] = set()
    for item in thresholds:
        if isinstance(item, str):
            try:
                ok, normalized = _normalize_threshold(float(item))
            except ValueError:
                return None
        else:
            ok, normalized = _normalize_threshold(item)
        if not ok:
            return None
        if normalized is not None:
            parsed.add(normalized)
    return interval.strip(), parsed


def serialize_sent_state(
    cost_interval_start: str, sent_thresholds: set[str]
) -> str:
    return json.dumps(
        {
            "costIntervalStart": cost_interval_start,
            "thresholds": sorted(sent_thresholds, key=float),
        },
        ensure_ascii=False,
    )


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


def _format_threshold_message(notif: Notification) -> str:
    pct = _format_threshold_percent(notif.alert_threshold_exceeded)
    return (
        f"[billing-guard] 予算のしきい値に達しました: "
        f"額={notif.cost_amount:.2f} {notif.currency_code} / "
        f"しきい値={pct} ({notif.alert_threshold_exceeded}) / "
        f"対象月={notif.cost_interval_start}"
    )


def _format_project_message(
    notif: Notification, project_id: str, result_label: str
) -> str:
    pct = _format_threshold_percent(notif.alert_threshold_exceeded)
    return (
        f"[billing-guard] 請求停止の処理結果: "
        f"project={project_id} / 結果={result_label} / "
        f"額={notif.cost_amount:.2f} {notif.currency_code} / "
        f"しきい値={pct}"
    )


def handle_event(
    *,
    env: Mapping[str, str],
    message: Any,
    now_utc: datetime,
    read_config: Callable[[str, str], str | None],
    read_state: Callable[[str, str], tuple[str | None, int]],
    write_state: Callable[[str, str, str, int], None],
    is_billing_enabled: Callable[[str], bool],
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
            f"IGNORED: notification is not for the current month "
            f"(costIntervalStart={notif.cost_interval_start})"
        )
        return RunResult(
            ok=True, ignored=True, config_error=False, failed_projects=()
        )

    notify_cfg: NotifyConfig | None = None
    try:
        raw_notify = read_config(config.config_bucket, CONFIG_OBJECT_NAME)
        if raw_notify is None:
            log(
                "ERROR: notify.json not found; skipping Slack and Healthchecks.io"
            )
        else:
            notify_cfg = parse_notify_config(raw_notify)
            if notify_cfg is None:
                log(
                    "ERROR: notify.json is invalid; skipping Slack and Healthchecks.io"
                )
    except Exception as exc:
        log(
            f"ERROR: failed to read notify.json ({type(exc).__name__}); "
            "skipping Slack and Healthchecks.io"
        )

    will_stop = notif.cost_amount >= config.stop_amount_jpy
    if not will_stop:
        decision = "keep_billing"
    elif config.simulate:
        decision = "simulate_disable"
    else:
        decision = "disable_billing"

    log(
        f"RECEIVED: costAmount={notif.cost_amount} {notif.currency_code}, "
        f"threshold={notif.alert_threshold_exceeded}, decision={decision}"
    )

    slack_failed = False

    if notify_cfg is not None and notif.alert_threshold_exceeded is not None:
        sent_thresholds: set[str] = set()
        generation = 0
        try:
            raw_state, generation = read_state(
                config.state_bucket, STATE_OBJECT_NAME
            )
            if raw_state is not None:
                parsed_state = parse_sent_state(raw_state)
                if parsed_state is None:
                    log(
                        "ERROR: sent.json is invalid; resetting sent thresholds"
                    )
                else:
                    saved_interval, saved_thresholds = parsed_state
                    if saved_interval == notif.cost_interval_start:
                        sent_thresholds = saved_thresholds
                    else:
                        sent_thresholds = set()
        except Exception as exc:
            log(
                f"ERROR: failed to read sent.json ({type(exc).__name__}); "
                "treating thresholds as unsent"
            )

        tier = notif.alert_threshold_exceeded
        if tier not in sent_thresholds:
            try:
                send_slack(
                    notify_cfg.slack_webhook_url,
                    _format_threshold_message(notif),
                )
            except Exception as exc:
                log(
                    f"ERROR: failed to send threshold Slack notification "
                    f"({type(exc).__name__})"
                )
                slack_failed = True
            else:
                updated_thresholds = set(sent_thresholds)
                updated_thresholds.add(tier)
                try:
                    write_state(
                        config.state_bucket,
                        STATE_OBJECT_NAME,
                        serialize_sent_state(
                            notif.cost_interval_start, updated_thresholds
                        ),
                        generation,
                    )
                except StateConflictError:
                    log(
                        "INFO: sent.json generation conflict; "
                        "skipping write without resending Slack"
                    )
                except Exception as exc:
                    log(
                        f"ERROR: failed to write sent.json ({type(exc).__name__})"
                    )

    failed_projects: list[str] = []
    if will_stop:
        for project_id in config.target_projects:
            try:
                enabled = bool(is_billing_enabled(project_id))
            except Exception as exc:
                log(
                    f"ERROR: project={project_id} check_billing_failed="
                    f"{type(exc).__name__}; assuming billing is enabled"
                )
                enabled = True

            if not enabled:
                log(f"PROJECT: project={project_id} result=already_disabled")
                continue

            if config.simulate:
                log(f"PROJECT: project={project_id} result=simulate_disable")
                result_label = "SIMULATE（請求を外すはずだった）"
            else:
                try:
                    disable_billing(project_id)
                except Exception as exc:
                    log(
                        f"PROJECT: project={project_id} result=disable_failed "
                        f"error={type(exc).__name__}"
                    )
                    failed_projects.append(project_id)
                    result_label = "請求を外すのに失敗"
                else:
                    log(f"PROJECT: project={project_id} result=disabled")
                    result_label = "請求を外した"

            if notify_cfg is not None:
                try:
                    send_slack(
                        notify_cfg.slack_webhook_url,
                        _format_project_message(notif, project_id, result_label),
                    )
                except Exception as exc:
                    log(
                        f"ERROR: project={project_id} failed to send result "
                        f"to Slack ({type(exc).__name__})"
                    )
                    slack_failed = True

    if notify_cfg is not None and not slack_failed:
        try:
            send_healthcheck(notify_cfg.healthcheck_url)
        except Exception as exc:
            log(
                f"ERROR: failed to send Healthchecks.io ping "
                f"({type(exc).__name__})"
            )

    return RunResult(
        ok=len(failed_projects) == 0,
        ignored=False,
        config_error=False,
        failed_projects=tuple(failed_projects),
    )
