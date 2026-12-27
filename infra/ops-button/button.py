"""Slack のボタンリクエストを検証し、VM の停止要求や「自分の操作」の記録を行う。

標準ライブラリのみを使い、時計・待機・外部 API の呼び出しは引数で受け取る。
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import re
from typing import Any, Mapping
from urllib.parse import parse_qs, urlsplit

JST = timezone(timedelta(hours=9))

MAX_BODY_BYTES = 64 * 1024
TIMESTAMP_TOLERANCE_SECONDS = 300
MIN_ERROR_RESPONSE_SECONDS = 0.35

ACK_TTL = timedelta(days=7)
STOP_TTL = timedelta(days=60)
SEEN_TTL = timedelta(minutes=10)
STATE_CONFLICT_MAX_ATTEMPTS = 3

ACTION_STOP_VM = "ops_stop_vm"
ACTION_OWN_ACTION = "ops_own_action"
ALLOWED_ACTIONS = frozenset({ACTION_STOP_VM, ACTION_OWN_ACTION})

STOPPED_STATUSES = frozenset({"TERMINATED", "STOPPED", "SUSPENDED"})
STOPPING_STATUSES = frozenset({"STOPPING", "PENDING_STOP", "SUSPENDING"})
KNOWN_VM_STATUSES = STOPPED_STATUSES | STOPPING_STATUSES | frozenset({
    "RUNNING",
    "PENDING",
    "PROVISIONING",
    "STAGING",
    "REPAIRING",
})

INVALID_RESPONSE_BODY = "invalid request"

_PROJECT_RE = r"[a-z][a-z0-9-]{4,28}[a-z0-9]"
_ZONE_RE = r"[a-z]+-[a-z]+[0-9]+-[a-z]"
_VM_NAME_RE = r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?"
_BUCKET_RE = r"[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]"
_USER_ID_RE = r"[UW][A-Z0-9]+"
_SIGNATURE_RE = re.compile(r"^v0=[0-9a-f]{64}$")
_SIGNING_SECRET_RE = re.compile(r"^[A-Za-z0-9]{32,}$")
_ALERT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
# 桁数を制限する。桁の多い数字を int() に渡すと例外になり、拒否の待ち時間を通らないため。
_DIGITS_RE = re.compile(r"[0-9]{1,12}")


class StateConflictError(Exception):
    """読み取った後に ops-button-state.json の世代が変わった。"""


@dataclass(frozen=True)
class Config:
    prod: str
    zone: str
    name: str
    mode: str
    allowed_user_id: str
    config_bucket: str
    state_bucket: str

    @property
    def simulate(self) -> bool:
        return self.mode == "simulate"

    @property
    def console_url(self) -> str:
        return (
            "https://console.cloud.google.com/compute/instancesDetail/"
            f"zones/{self.zone}/instances/{self.name}?project={self.prod}"
        )


def parse_env(env: Mapping[str, Any]) -> Config:
    def required(key: str, pattern: str) -> str:
        value = env.get(key)
        if not isinstance(value, str) or not re.fullmatch(pattern, value):
            raise ValueError(key)
        return value

    return Config(
        prod=required("PROD_PROJECT_ID", _PROJECT_RE),
        zone=required("VM_ZONE", _ZONE_RE),
        name=required("VM_NAME", _VM_NAME_RE),
        mode=required("MODE", r"simulate|on"),
        allowed_user_id=required("ALLOWED_USER_ID", _USER_ID_RE),
        config_bucket=required("CONFIG_BUCKET", _BUCKET_RE),
        state_bucket=required("STATE_BUCKET", _BUCKET_RE),
    )


def parse_signing_secret(raw: Any) -> str:
    if not isinstance(raw, dict):
        raise ValueError("config")
    secret = raw.get("signing_secret")
    if not isinstance(secret, str) or not _SIGNING_SECRET_RE.fullmatch(secret):
        raise ValueError("signing_secret")
    return secret


def is_valid_response_url(url: Any) -> bool:
    if not isinstance(url, str) or not url or any(ch.isspace() for ch in url):
        return False
    parsed = urlsplit(url)
    return (
        parsed.scheme == "https"
        and parsed.hostname == "hooks.slack.com"
        and parsed.port is None
        and parsed.username is None
        and parsed.password is None
        and parsed.netloc.lower() == "hooks.slack.com"
        and bool(parsed.path)
    )


def parse_timestamp(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError("timezone")
    return dt.astimezone(timezone.utc)


def format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def format_jst(dt: datetime) -> str:
    return dt.astimezone(JST).strftime("%Y-%m-%d %H:%M JST")


def sanitize_vm_status(status: Any) -> str:
    if status is None or status == "取得できず":
        return "取得できず"
    if isinstance(status, str) and status in KNOWN_VM_STATUSES:
        return status
    return "不明"


def format_stop_error(exc: Exception) -> str:
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status, int) and 100 <= status <= 599:
        return f"HTTP {status}"
    name = type(exc).__name__
    if isinstance(exc, TimeoutError) or "Timeout" in name:
        return "タイムアウト"
    return "接続の失敗"


def _apply_simulate_wrapper(text: str, simulate: bool) -> str:
    if not simulate:
        return text
    lines = text.split("\n")
    first = lines[0]
    if first.startswith("🧪 *[ops-button / テスト]"):
        return text
    if first.startswith("🚨 *[ops-button]"):
        lines[0] = first.replace("🚨 *[ops-button]", "🧪 *[ops-button / テスト]", 1)
    elif first.startswith("⚠️ *[ops-button]"):
        lines[0] = first.replace("⚠️ *[ops-button]", "🧪 *[ops-button / テスト]", 1)
    elif first.startswith("*[ops-button]"):
        lines[0] = first.replace("*[ops-button]", "🧪 *[ops-button / テスト]", 1)
    return "\n".join(lines)


def format_stop_accepted_reply(cfg: Config, now: datetime) -> str:
    text = (
        "🚨 *[ops-button] prod の VM の停止を要求しました*\n"
        f"{format_jst(now)} に停止要求を受け付けました。停止できたかは約 5 分以内に投稿します"
        "（もう一度押すと現在の状態を確認できます）。\n"
        "侵入の疑いで止めた場合は起動せず、Claude と残りの手順を進めてください。"
    )
    return _apply_simulate_wrapper(text, cfg.simulate)


def format_stop_already_stopped_reply(cfg: Config, now: datetime, vm_status: str) -> str:
    safe_status = sanitize_vm_status(vm_status)
    text = (
        "*[ops-button] prod の VM はすでに停止しています*\n"
        f"{format_jst(now)} 時点で状態は `{safe_status}` のため、停止要求は送っていません。\n"
        "侵入の疑いで止めた場合は起動しないでください"
        f"（誤って押したか誤検知とわかったときだけ <{cfg.console_url}|Google Cloud のコンソール> から起動できます）。"
    )
    return _apply_simulate_wrapper(text, cfg.simulate)


def format_stop_in_progress_reply(cfg: Config, now: datetime, vm_status: str) -> str:
    safe_status = sanitize_vm_status(vm_status)
    text = (
        "*[ops-button] prod の VM はすでに停止の途中です*\n"
        f"{format_jst(now)} 時点で状態は `{safe_status}` のため、追加の停止要求は送っていません。"
        "停止できたかは約 5 分以内に投稿します（もう一度押すと現在の状態を確認できます）。"
    )
    return _apply_simulate_wrapper(text, cfg.simulate)


def format_stop_failed_reply(cfg: Config, now: datetime, error_text: str) -> str:
    text = (
        "🚨 *[ops-button] prod の VM の停止要求に失敗しました*\n"
        f"{format_jst(now)} に停止を要求しましたが失敗しました（エラー: `{error_text}`）。\n"
        f"急いで <{cfg.console_url}|Google Cloud のコンソール> から手動で prod の VM を停止してください。"
    )
    return _apply_simulate_wrapper(text, cfg.simulate)


def format_stop_simulated_reply(now: datetime) -> str:
    return (
        "🧪 *[ops-button / テスト] prod の VM の停止をテストしました*\n"
        f"{format_jst(now)} にリクエストを受け付けました。テスト設定（simulate）のため、prod の VM は停止していません。"
    )


def format_ack_recorded_reply(cfg: Config, now: datetime, vm_status: str) -> str:
    safe_status = sanitize_vm_status(vm_status)
    text = (
        "*[ops-button] 「自分の操作」を記録しました*\n"
        f"{format_jst(now)} に記録しました（prod の VM の状態: `{safe_status}`）。"
        "自動停止は行わず、次の確認で対象 Issue を閉じます。"
    )
    return _apply_simulate_wrapper(text, cfg.simulate)


def format_ack_already_recorded_reply(cfg: Config, now: datetime, vm_status: str) -> str:
    safe_status = sanitize_vm_status(vm_status)
    text = (
        "*[ops-button] 「自分の操作」はすでに記録済みです*\n"
        f"{format_jst(now)} 時点で記録済みです（prod の VM の状態: `{safe_status}`）。追加の操作は不要です。"
    )
    return _apply_simulate_wrapper(text, cfg.simulate)


def format_ack_failed_reply(cfg: Config, now: datetime) -> str:
    text = (
        "⚠️ *[ops-button] 「自分の操作」を記録できませんでした*\n"
        f"{format_jst(now)} に記録に失敗しました。自動停止が有効な場合は停止するおそれがあるため、"
        "もう一度「自分の操作」を押してください。"
    )
    return _apply_simulate_wrapper(text, cfg.simulate)


def format_ack_vm_stopped_reply(cfg: Config, now: datetime, vm_status: str) -> str:
    safe_status = sanitize_vm_status(vm_status)
    text = (
        "⚠️ *[ops-button] 「自分の操作」を記録しましたが、prod の VM はすでに停止しているか、停止の途中です*\n"
        f"{format_jst(now)} 時点で prod の VM の状態は `{safe_status}` です（自動停止と重なった可能性があります）。\n"
        f"自分の操作だと確かめられたときだけ、<{cfg.console_url}|Google Cloud のコンソール> から起動できます。"
    )
    return _apply_simulate_wrapper(text, cfg.simulate)


def validate_state(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("state")
    acks = data.get("acks")
    if acks is not None:
        if not isinstance(acks, dict):
            raise ValueError("acks")
        for key, val in acks.items():
            if not isinstance(key, str) or not isinstance(val, str):
                raise ValueError("acks.item")
            parse_timestamp(val)
    stops = data.get("stops")
    if stops is not None:
        if not isinstance(stops, list):
            raise ValueError("stops")
        for item in stops:
            if not isinstance(item, dict):
                raise ValueError("stops.item")
            if not isinstance(item.get("at"), str) or not isinstance(item.get("alertId"), str):
                raise ValueError("stops.fields")
            if item.get("result") not in ("pending", "accepted", "failed", "simulated"):
                raise ValueError("stops.result")
            parse_timestamp(item["at"])
    seen = data.get("seen")
    if seen is not None:
        if not isinstance(seen, dict):
            raise ValueError("seen")
        for key, val in seen.items():
            if not isinstance(key, str) or not isinstance(val, str):
                raise ValueError("seen.item")
            parse_timestamp(val)
    return {
        "acks": dict(acks) if acks is not None else {},
        "stops": [dict(item) for item in stops] if stops is not None else [],
        "seen": dict(seen) if seen is not None else {},
    }


def prune_state(state: dict[str, Any], now: datetime) -> dict[str, Any]:
    acks = {
        k: v
        for k, v in state.get("acks", {}).items()
        if now - parse_timestamp(v) <= ACK_TTL
    }
    stops = [
        dict(item)
        for item in state.get("stops", [])
        if now - parse_timestamp(item["at"]) <= STOP_TTL
    ]
    seen = {
        k: v
        for k, v in state.get("seen", {}).items()
        if now - parse_timestamp(v) <= SEEN_TTL
    }
    return {"acks": acks, "stops": stops, "seen": seen}


def _header(headers: Mapping[str, str], target: str) -> str | None:
    lower = target.lower()
    for key, value in headers.items():
        if key.lower() == lower:
            return value
    return None


def is_content_length_ok(value: str) -> bool:
    stripped = value.strip()
    return bool(_DIGITS_RE.fullmatch(stripped)) and int(stripped) <= MAX_BODY_BYTES


def _is_form_urlencoded(content_type: str | None) -> bool:
    if not isinstance(content_type, str):
        return False
    media_type = content_type.split(";", 1)[0].strip().lower()
    return media_type == "application/x-www-form-urlencoded"


def _signature_hash(signature: str) -> str:
    return hashlib.sha256(signature.encode("utf-8")).hexdigest()


def _wait_remaining(started_mono: float, mono: Any, sleeper: Any) -> None:
    remaining = MIN_ERROR_RESPONSE_SECONDS - (mono() - started_mono)
    if remaining > 0:
        sleeper(remaining)


def _send_reply(api: Any, response_url: Any, text: str, *, ephemeral: bool = False) -> None:
    if not is_valid_response_url(response_url):
        return
    payload = {
        "response_type": "ephemeral" if ephemeral else "in_channel",
        "replace_original": False,
        "text": text,
    }
    try:
        api.send_reply(response_url, payload)
    except Exception:
        # 返信の失敗でボタン応答自体をエラーにしない。
        pass


def _update_state(
    api: Any,
    now: datetime,
    mutator: Any,
    *,
    initial: tuple[dict[str, Any], int] | None = None,
) -> tuple[bool, Any]:
    """世代一致条件付きで状態を更新する。世代不一致のみ読み直して合計 3 回まで試行する。"""
    loaded = initial
    for attempt in range(STATE_CONFLICT_MAX_ATTEMPTS):
        try:
            if loaded is None:
                raw_state, generation = api.read_state()
                state = validate_state(raw_state)
            else:
                state, generation = loaded
                loaded = None
        except Exception:
            return False, None

        pruned = prune_state(state, now)
        outcome = mutator(pruned)
        try:
            api.write_state(pruned, generation)
            return True, outcome
        except StateConflictError:
            if attempt == STATE_CONFLICT_MAX_ATTEMPTS - 1:
                return False, None
        except Exception:
            return False, None
    return False, None


def _read_vm_status(api: Any) -> str | None:
    try:
        vm = api.get_vm()
        if isinstance(vm, dict) and isinstance(vm.get("status"), str):
            return vm["status"]
    except Exception:
        return None
    return None


def _parse_action_payload(raw_body: bytes) -> tuple[str, str, str, Any] | None:
    try:
        decoded = raw_body.decode("utf-8")
    except UnicodeDecodeError:
        return None
    form = parse_qs(decoded, keep_blank_values=True, strict_parsing=False)
    payload_list = form.get("payload")
    if not payload_list or len(payload_list) != 1:
        return None
    try:
        payload = json.loads(payload_list[0])
    except ValueError:
        return None
    if not isinstance(payload, dict) or payload.get("type") != "block_actions":
        return None
    actions = payload.get("actions")
    if not isinstance(actions, list) or len(actions) != 1 or not isinstance(actions[0], dict):
        return None
    action = actions[0]
    action_id = action.get("action_id")
    value = action.get("value")
    if action_id not in ALLOWED_ACTIONS or not isinstance(value, str):
        return None
    if action_id == ACTION_OWN_ACTION:
        if not _ALERT_ID_RE.fullmatch(value):
            return None
    else:
        if value != "pinned" and not _ALERT_ID_RE.fullmatch(value):
            return None
    user = payload.get("user")
    if not isinstance(user, dict) or not isinstance(user.get("id"), str) or not user["id"]:
        return None
    return action_id, value, user["id"], payload.get("response_url")


def _is_retryable_stop_error(exc: Exception) -> bool:
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status, int):
        return status == 429 or 500 <= status < 600
    name = type(exc).__name__
    return (
        isinstance(exc, (TimeoutError, ConnectionError))
        or "Timeout" in name
        or "ConnectionError" in name
    )


def _call_stop_vm_with_retry(api: Any) -> Exception | None:
    """VM 停止を要求し、429・5xx・接続失敗・タイムアウトのみ 1 回やり直す。"""
    for attempt in range(2):
        try:
            api.stop_vm()
            return None
        except Exception as exc:
            if attempt == 1 or not _is_retryable_stop_error(exc):
                return exc
    return None


def _handle_stop_vm(
    cfg: Config,
    api: Any,
    now: datetime,
    value: str,
    sig_hash: str,
    response_url: Any,
) -> tuple[str, str]:
    now_str = format_utc(now)
    initial: tuple[dict[str, Any], int] | None = None
    try:
        raw_state, generation = api.read_state()
        state = validate_state(raw_state)
        pruned = prune_state(state, now)
        if sig_hash in pruned["seen"]:
            return "duplicate", "unchecked"
        initial = (state, generation)
    except Exception:
        initial = None

    vm_status_raw = _read_vm_status(api)
    vm_status_log = sanitize_vm_status(vm_status_raw)

    if vm_status_raw in STOPPED_STATUSES:
        _update_state(
            api,
            now,
            lambda st: st["seen"].__setitem__(sig_hash, now_str),
            initial=initial,
        )
        _send_reply(api, response_url, format_stop_already_stopped_reply(cfg, now, vm_status_raw))
        return "already_stopped", vm_status_log

    if vm_status_raw in STOPPING_STATUSES:
        _update_state(
            api,
            now,
            lambda st: st["seen"].__setitem__(sig_hash, now_str),
            initial=initial,
        )
        _send_reply(api, response_url, format_stop_in_progress_reply(cfg, now, vm_status_raw))
        return "already_stopping", vm_status_log

    if cfg.simulate:
        def mark_simulated(st: dict[str, Any]) -> None:
            st["seen"][sig_hash] = now_str
            st["stops"].append({"at": now_str, "alertId": value, "result": "simulated"})

        _update_state(api, now, mark_simulated, initial=initial)
        _send_reply(api, response_url, format_stop_simulated_reply(now))
        return "simulated", vm_status_log

    def mark_pending(st: dict[str, Any]) -> None:
        st["seen"][sig_hash] = now_str
        st["stops"].append({"at": now_str, "alertId": value, "result": "pending"})

    _update_state(api, now, mark_pending, initial=initial)

    stop_error = _call_stop_vm_with_retry(api)

    final_result = "accepted" if stop_error is None else "failed"

    def mark_final(st: dict[str, Any]) -> None:
        st["seen"][sig_hash] = now_str
        for entry in reversed(st["stops"]):
            if (
                entry.get("at") == now_str
                and entry.get("alertId") == value
                and entry.get("result") == "pending"
            ):
                entry["result"] = final_result
                return
        st["stops"].append({"at": now_str, "alertId": value, "result": final_result})

    _update_state(api, now, mark_final)

    if stop_error is None:
        _send_reply(api, response_url, format_stop_accepted_reply(cfg, now))
        return "accepted", vm_status_log

    error_text = format_stop_error(stop_error)
    _send_reply(api, response_url, format_stop_failed_reply(cfg, now, error_text))
    return f"failed:{type(stop_error).__name__}", vm_status_log


def _handle_own_action(
    cfg: Config,
    api: Any,
    now: datetime,
    value: str,
    sig_hash: str,
    response_url: Any,
) -> tuple[str, str]:
    now_str = format_utc(now)
    try:
        raw_state, generation = api.read_state()
        state = validate_state(raw_state)
    except Exception:
        _send_reply(api, response_url, format_ack_failed_reply(cfg, now))
        return "ack_read_failed", "unchecked"

    pruned = prune_state(state, now)
    if sig_hash in pruned["seen"]:
        return "duplicate", "unchecked"

    def record_ack(st: dict[str, Any]) -> bool:
        st["seen"][sig_hash] = now_str
        if value in st["acks"]:
            return True
        st["acks"][value] = now_str
        return False

    saved, already_recorded = _update_state(
        api,
        now,
        record_ack,
        initial=(deepcopy(state), generation),
    )
    if not saved:
        _send_reply(api, response_url, format_ack_failed_reply(cfg, now))
        return "ack_write_failed", "unchecked"

    vm_status_raw = _read_vm_status(api)
    vm_status_log = sanitize_vm_status(vm_status_raw)

    if already_recorded:
        _send_reply(api, response_url, format_ack_already_recorded_reply(cfg, now, vm_status_log))
        return "already_acked", vm_status_log

    if vm_status_raw in STOPPED_STATUSES or vm_status_raw in STOPPING_STATUSES:
        _send_reply(api, response_url, format_ack_vm_stopped_reply(cfg, now, vm_status_raw))
        return "acked_vm_stopped", vm_status_log

    _send_reply(api, response_url, format_ack_recorded_reply(cfg, now, vm_status_log))
    return "acked", vm_status_log


def handle_request(
    env: Mapping[str, Any],
    method: str,
    headers: Mapping[str, str],
    raw_body: bytes,
    api_factory: Any,
    now: Any,
    mono: Any,
    sleeper: Any,
    log: Any = print,
    *,
    body_too_large: bool = False,
) -> tuple[str, int]:
    try:
        cfg = parse_env(env)
    except (TypeError, ValueError):
        return "error", 500

    started_mono = mono()
    upper_method = (method or "").upper()

    if upper_method == "GET":
        api = api_factory(cfg)
        try:
            parse_signing_secret(api.read_config())
            ok = True
        except Exception:
            ok = False
        _wait_remaining(started_mono, mono, sleeper)
        return ("", 200) if ok else ("", 503)

    if upper_method != "POST":
        _wait_remaining(started_mono, mono, sleeper)
        return INVALID_RESPONSE_BODY, 401

    if not _is_form_urlencoded(_header(headers, "Content-Type")):
        _wait_remaining(started_mono, mono, sleeper)
        return INVALID_RESPONSE_BODY, 401

    content_length = _header(headers, "Content-Length")
    if content_length is not None and not is_content_length_ok(content_length):
        _wait_remaining(started_mono, mono, sleeper)
        return INVALID_RESPONSE_BODY, 401

    if body_too_large or len(raw_body) > MAX_BODY_BYTES:
        _wait_remaining(started_mono, mono, sleeper)
        return INVALID_RESPONSE_BODY, 401

    ts_header = _header(headers, "X-Slack-Request-Timestamp")
    if not isinstance(ts_header, str) or not _DIGITS_RE.fullmatch(ts_header):
        _wait_remaining(started_mono, mono, sleeper)
        return INVALID_RESPONSE_BODY, 401

    current_dt = now()
    if abs(int(current_dt.timestamp()) - int(ts_header)) > TIMESTAMP_TOLERANCE_SECONDS:
        _wait_remaining(started_mono, mono, sleeper)
        return INVALID_RESPONSE_BODY, 401

    sig_header = _header(headers, "X-Slack-Signature")
    if not isinstance(sig_header, str) or not _SIGNATURE_RE.fullmatch(sig_header):
        _wait_remaining(started_mono, mono, sleeper)
        return INVALID_RESPONSE_BODY, 401

    # 認証情報の取得と Cloud Storage の読み取りは、形式と時刻の検証を通った後に行う。
    api = api_factory(cfg)
    try:
        signing_secret = parse_signing_secret(api.read_config())
    except Exception:
        _wait_remaining(started_mono, mono, sleeper)
        return INVALID_RESPONSE_BODY, 401

    basestring = f"v0:{ts_header}:".encode("utf-8") + raw_body
    expected_sig = "v0=" + hmac.new(
        signing_secret.encode("utf-8"),
        basestring,
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(sig_header, expected_sig):
        _wait_remaining(started_mono, mono, sleeper)
        return INVALID_RESPONSE_BODY, 401

    parsed = _parse_action_payload(raw_body)
    if parsed is None:
        _wait_remaining(started_mono, mono, sleeper)
        return INVALID_RESPONSE_BODY, 400

    action_id, value, user_id, response_url = parsed
    if not hmac.compare_digest(user_id, cfg.allowed_user_id):
        _send_reply(api, response_url, "この操作は許可されていません。", ephemeral=True)
        _wait_remaining(started_mono, mono, sleeper)
        return "", 200

    sig_hash = _signature_hash(sig_header)
    if action_id == ACTION_STOP_VM:
        result, vm_status_log = _handle_stop_vm(cfg, api, current_dt, value, sig_hash, response_url)
    else:
        result, vm_status_log = _handle_own_action(cfg, api, current_dt, value, sig_hash, response_url)

    elapsed_ms = max(0, int((mono() - started_mono) * 1000))
    log(f"action={action_id} result={result} vm={vm_status_log} elapsed_ms={elapsed_ms}")
    return "", 200
