"""ハニーポットの異常検知、状態の更新、Slack 通知。"""

from dataclasses import dataclass
from datetime import datetime, timedelta
import math
import re
from urllib.parse import urlsplit

from decide import (
    FRESHNESS,
    JST,
    NOTIFY_INTERVAL,
    StateStore,
    Timeout,
    error_name,
    timestamp,
    utc,
)

DROPS_METRIC = "VnicEgressDropsSecurityList"
PACKETS_METRIC = "VnicToNetworkPackets"
BYTES_METRIC = "VnicToNetworkBytes"
CAUSES = (DROPS_METRIC, PACKETS_METRIC, BYTES_METRIC)
QUERY_WINDOW = timedelta(minutes=61)
CONFIRM_INTERVAL = 5
CONFIRM_RETRIES = 3

_REGION_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")
_OCID_RE = re.compile(r"[A-Za-z0-9._-]+")


@dataclass(frozen=True)
class OracleConfig:
    region: str
    domain_url: str
    client_id: str
    client_secret: str
    audience: str


@dataclass(frozen=True)
class HoneypotConfig:
    oracle: OracleConfig
    vnic_id: str
    compartment_id: str
    gateway_id: str
    drops_15m: int
    packets_5m: int
    bytes_60m: int


def _req_str(obj: dict, key: str, pattern: re.Pattern | None = None) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(key)
    if pattern and not pattern.fullmatch(value):
        raise ValueError(key)
    return value


def _req_pos_int(obj: dict, key: str) -> int:
    value = obj.get(key)
    if type(value) is not int or value < 1:
        raise ValueError(key)
    return value


def parse_honeypot_config(data: dict) -> HoneypotConfig:
    if not isinstance(data, dict):
        raise ValueError("config")
    oracle = data.get("oracle")
    limits = data.get("limits")
    if not isinstance(oracle, dict) or not isinstance(limits, dict):
        raise ValueError("config")
    raw_url = _req_str(oracle, "domain_url")
    url = urlsplit(raw_url)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.query
        or url.fragment
        or url.username is not None
        or url.password is not None
    ):
        raise ValueError("domain_url")
    return HoneypotConfig(
        oracle=OracleConfig(
            region=_req_str(oracle, "region", _REGION_RE),
            domain_url=raw_url.rstrip("/"),
            client_id=_req_str(oracle, "client_id"),
            client_secret=_req_str(oracle, "client_secret"),
            audience=_req_str(oracle, "audience"),
        ),
        vnic_id=_req_str(data, "vnic_id", _OCID_RE),
        compartment_id=_req_str(data, "compartment_id", _OCID_RE),
        gateway_id=_req_str(data, "gateway_id", _OCID_RE),
        drops_15m=_req_pos_int(limits, "drops_15m"),
        packets_5m=_req_pos_int(limits, "packets_5m"),
        bytes_60m=_req_pos_int(limits, "bytes_60m"),
    )


def validate_honeypot_state(data: dict, now: datetime) -> None:
    if not isinstance(data, dict):
        raise ValueError("state")
    for key in (
        "countFrom",
        "failingSince",
        "lastUnreadableNotification",
        "lastSimulateNotification",
    ):
        if key in data and timestamp(data[key]) > now:
            raise ValueError(key)
    if "gatewayDisabled" in data and type(data["gatewayDisabled"]) is not bool:
        raise ValueError("gatewayDisabled")
    for key in ("pendingCut", "unsentCut"):
        if key not in data:
            continue
        record = data[key]
        if not isinstance(record, dict):
            raise ValueError(key)
        timestamp(record["at"])
        if record.get("cause") not in CAUSES:
            raise ValueError(key)
        if type(record.get("value")) is not int or record["value"] < 0:
            raise ValueError(key)
    if "lastFailureNotification" in data:
        record = data["lastFailureNotification"]
        if not isinstance(record, dict):
            raise ValueError("lastFailureNotification")
        timestamp(record["at"])
        if not isinstance(record.get("reason"), str):
            raise ValueError("lastFailureNotification")


def mb(size: int) -> str:
    whole, fraction = divmod(size * 10 // 1_000_000, 10)
    return f"{whole}.{fraction}MB" if fraction else f"{whole}MB"


def _cause_text(cause: str, value: int) -> tuple[str, str]:
    if cause == DROPS_METRIC:
        return (
            f"直近 15 分で、拒否された外向きの通信が {value:,} 件ありました。",
            f"拒否された外向きの通信 {value:,} 件（直近 15 分）",
        )
    if cause == PACKETS_METRIC:
        return (
            f"直近 60 分のうちの 5 分間で、送信パケット数が {value:,} に達しました。",
            f"送信パケット数 {value:,}（直近 60 分のうちの 5 分間）",
        )
    if cause == BYTES_METRIC:
        text = mb(value)
        return (
            f"直近 60 分で、送信バイト数が {text} に達しました。",
            f"送信バイト数 {text}（直近 60 分）",
        )
    raise ValueError("cause")


def _failure_text(reason: str) -> tuple[str, str]:
    if reason == "Forbidden":
        return "権限不足のため、遮断を確認できませんでした。", "権限不足"
    if reason == "Unauthenticated":
        return "認証に失敗したため、遮断を確認できませんでした。", "認証失敗"
    if reason == "NotFound":
        return (
            "権限がないか、対象のインターネットゲートウェイが見つからないため、遮断を確認できませんでした。",
            "権限不足、または対象のインターネットゲートウェイが見つからない",
        )
    if reason in ("ReadTimeout", "ConnectTimeout", "Timeout"):
        return (
            "Oracle Cloud からの応答がタイムアウトしたため、遮断を確認できませんでした。",
            "Oracle Cloud からの応答がタイムアウト",
        )
    if reason in ("ServiceUnavailable", "ConnectionError", "TooManyRequests"):
        return (
            "Oracle Cloud 側の一時的なエラーのため、遮断を確認できませんでした。",
            "Oracle Cloud 側の一時的なエラー",
        )
    if reason == "StillEnabled":
        return (
            "無効にする要求の後も、インターネットゲートウェイが有効なままです。",
            "要求の後もインターネットゲートウェイが有効なまま",
        )
    return "予期しないエラーのため、遮断を確認できませんでした。", "予期しないエラー"


def _unreadable_text(target: str) -> tuple[str, str]:
    table = {
        "config": ("15 分以上、設定ファイルを読めていません。", "設定ファイル"),
        "auth": ("15 分以上、Oracle Cloud の認証に失敗しています。", "Oracle Cloud の認証"),
        "gateway": (
            "15 分以上、インターネットゲートウェイの状態を確認できていません。",
            "インターネットゲートウェイの状態",
        ),
        "metrics": ("15 分以上、計測値を読めていません。", "計測値"),
    }
    return table[target]


def cut_message(admin: str, cause: str, value: int, at: datetime) -> str:
    lead, detect = _cause_text(cause, value)
    return f"""<!channel> 🚨 *[egress-guard] ハニーポットをインターネットから遮断しました*

{lead}インターネットゲートウェイを無効にし、ハニーポットをインターネットから遮断しました（VM は動いたままです）。
急ぐ必要はありません。下のメモを AI に渡して原因を調べ、再開するかを決めてください（手順書: `infra/kill-switch/honeypot.md`）。

```
日時: {at.astimezone(JST):%Y-%m-%d %H:%M JST}
対象: ハニーポット（Oracle Cloud）
検知: {detect}
結果: インターネットゲートウェイを無効化済み（VM は稼働中）
再開時: 再開した後の値だけで判定する
ログ確認: gcloud logging read 'resource.labels.service_name="egress-guard"' --project {admin} --freshness=1d
手順書: infra/kill-switch/honeypot.md
```"""


def cut_failed_message(admin: str, cause: str, value: int, at: datetime, reason: str) -> str:
    lead, detect = _cause_text(cause, value)
    sentence, label = _failure_text(reason)
    return f"""<!channel> 🚨 *[egress-guard] ハニーポットの遮断を確認できませんでした*

{lead}{sentence}
急いで手順書（`infra/kill-switch/honeypot.md`）に沿って手動で遮断し、下のメモを AI に渡してください。

```
日時: {at.astimezone(JST):%Y-%m-%d %H:%M JST}
対象: ハニーポット（Oracle Cloud）
検知: {detect}
結果: 遮断を確認できず
理由: {label}（{reason}）
再試行: 5 分ごとに遮断を試みる
ログ確認: gcloud logging read 'resource.labels.service_name="egress-guard"' --project {admin} --freshness=1d
手順書: infra/kill-switch/honeypot.md
```"""


def unreadable_message(admin: str, target: str, at: datetime, since: datetime) -> str:
    lead, label = _unreadable_text(target)
    return f"""<!channel> ⚠️ *[egress-guard] ハニーポットの状態を 15 分以上確認できていません*

{lead}この間は異常があっても自動では遮断できません（Oracle Cloud のアラームは別に動いています）。
下のメモを AI に渡して原因を調べてください。

```
日時: {at.astimezone(JST):%Y-%m-%d %H:%M JST}
対象: ハニーポット（Oracle Cloud）
状況: 15 分以上確認できていない（開始: {since.astimezone(JST):%Y-%m-%d %H:%M JST}）
読めなかったもの: {label}
影響: 異常があっても自動遮断できない（Oracle Cloud のアラームは別に稼働中）
ログ確認: gcloud logging read 'resource.labels.service_name="egress-guard"' --project {admin} --freshness=1d
手順書: infra/kill-switch/honeypot.md
```"""


def simulate_message(cause: str, value: int) -> str:
    lead, _ = _cause_text(cause, value)
    return f"""<!channel> 🧪 *[egress-guard / テスト] ハニーポットの自動遮断テスト*

{lead}
テスト設定（simulate）のため、ハニーポットは遮断していません。"""


def aggregate_points(points) -> dict[datetime, int | float]:
    by_ts: dict[datetime, int | float] = {}
    for ts, value in points:
        if type(value) is bool or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise ValueError("metric_value")
        num = int(value) if isinstance(value, int) or float(value).is_integer() else value
        by_ts[ts] = by_ts.get(ts, 0) + num
    return by_ts


def _filter_points(
    by_ts: dict[datetime, int | float],
    now: datetime,
    window: timedelta,
    count_from: datetime | None,
) -> dict[datetime, int | float]:
    # タイムスタンプが集計区間の始端・終端のどちらでも再開前の値を含めない。
    min_ts = count_from + timedelta(minutes=1) if count_from is not None else None
    start = now - window
    return {
        ts: val
        for ts, val in by_ts.items()
        if start < ts <= now and (min_ts is None or ts >= min_ts)
    }


def _max_5m_sum(by_ts: dict[datetime, int | float]) -> int:
    if not by_ts:
        return 0
    window = timedelta(minutes=5)
    best = max(
        sum(v for ts, v in by_ts.items() if t - window < ts <= t)
        for t in by_ts
    )
    return int(best)


class HoneypotCheck:
    """ハニーポットの 1 回の確認と遮断を管理する。"""

    def __init__(
        self,
        mode,
        admin,
        read_state,
        write_state,
        read_config,
        oracle_factory,
        send,
        now,
        sleep,
        log,
        deadline,
    ):
        self.simulate = mode == "simulate"
        self.admin = admin
        self.read_config = read_config
        self.oracle_factory = oracle_factory
        self._send = send
        self.now = now
        self.sleep = sleep
        self.log = log
        self.deadline = deadline
        self.healthy = True
        self.gateway = "unknown"
        self.drops_15m = None
        self.packets_5m = None
        self.bytes_60m = None
        self.store = StateStore(
            read_state,
            write_state,
            lambda d: validate_honeypot_state(d, self.now()),
            self._state_error,
        )

    @property
    def state(self):
        return self.store.data

    def _state_error(self, action, exc=None):
        self.healthy = False
        self.log(f"ERROR: honeypot_{action} {error_name(exc) if exc else ''}".rstrip())

    def _check_deadline(self):
        if self.deadline is not None and self.now() >= self.deadline:
            raise Timeout("deadline")

    def _call_oracle(self, fn, *args):
        self._check_deadline()
        return fn(*args)

    def _send_slack(self, text: str) -> bool:
        if self._send(text):
            return True
        self.healthy = False
        return False

    def _clear_unreadable(self):
        self.state.pop("failingSince", None)
        self.state.pop("lastUnreadableNotification", None)

    def _send_unsent(self):
        record = self.state.get("unsentCut")
        if not record:
            return
        text = cut_message(self.admin, record["cause"], record["value"], timestamp(record["at"]))
        if self._send_slack(text):
            del self.state["unsentCut"]

    def _unreadable(self, target: str, exc: Exception | None = None):
        if exc:
            self.log(f"ERROR: honeypot_{target} {error_name(exc)}")
        now = self.now()
        if "failingSince" not in self.state:
            self.state["failingSince"] = utc(now)
        since = timestamp(self.state["failingSince"])
        if now - since >= FRESHNESS:
            last = self.state.get("lastUnreadableNotification")
            if not last or now - timestamp(last) >= NOTIFY_INTERVAL:
                if self._send_slack(unreadable_message(self.admin, target, now, since)):
                    self.state["lastUnreadableNotification"] = utc(self.now())
        return f"{target}_unavailable", 200

    def _cut_failed(self, reason: str, pending: dict):
        self.log(f"ERROR: honeypot_cut {reason}")
        now = self.now()
        last = self.state.get("lastFailureNotification")
        if (
            not last
            or last["reason"] != reason
            or now - timestamp(last["at"]) >= NOTIFY_INTERVAL
        ):
            text = cut_failed_message(
                self.admin, pending["cause"], pending["value"], now, reason
            )
            if self._send_slack(text):
                self.state["lastFailureNotification"] = {"at": utc(self.now()), "reason": reason}
        return "cut_failed", 500

    def _confirmed(self, pending: dict):
        at = utc(self.now())
        self.state["unsentCut"] = {
            "at": at,
            "cause": pending["cause"],
            "value": pending["value"],
        }
        self.state["gatewayDisabled"] = True
        self.state.pop("pendingCut", None)
        self.state.pop("lastFailureNotification", None)
        self._clear_unreadable()
        self.store.save()
        self._send_unsent()
        return "cut", 200

    def _get_gateway_bool(self, oracle) -> bool:
        value = self._call_oracle(oracle.get_gateway)
        if type(value) is not bool:
            raise ValueError("isEnabled")
        return value

    def _cut(self, oracle, cause: str, value: int, existing: dict | None = None):
        pending = existing if existing else {"at": utc(self.now()), "cause": cause, "value": value}
        self.state["pendingCut"] = pending
        self.store.save()
        try:
            self._call_oracle(oracle.disable_gateway)
        except Exception as exc:
            self.store.save()
            return self._cut_failed(error_name(exc), pending)

        for attempt in range(CONFIRM_RETRIES + 1):
            if attempt > 0:
                if self.deadline is not None:
                    rem = (self.deadline - self.now()).total_seconds()
                    if rem <= 0:
                        return self._cut_failed("Timeout", pending)
                    self.sleep(min(CONFIRM_INTERVAL, rem))
                    if self.now() >= self.deadline:
                        return self._cut_failed("Timeout", pending)
                else:
                    self.sleep(CONFIRM_INTERVAL)
            try:
                enabled = self._get_gateway_bool(oracle)
            except Exception as exc:
                return self._cut_failed(error_name(exc), pending)
            self.gateway = "enabled" if enabled else "disabled"
            if enabled is False:
                return self._confirmed(pending)
        return self._cut_failed("StillEnabled", pending)

    def _read_metrics(self, oracle, count_from: datetime | None) -> bool:
        """読めた計測値だけを集計し、すべて読めたかを返す。"""
        now = self.now()
        ok = True

        def read(metric):
            nonlocal ok
            try:
                return aggregate_points(self._call_oracle(oracle.metrics, metric, now - QUERY_WINDOW, now))
            except Exception as exc:
                self.log(f"ERROR: honeypot_metrics {metric} {error_name(exc)}")
                ok = False
                return None

        def within(points, minutes):
            return _filter_points(points, now, timedelta(minutes=minutes), count_from)

        drops = read(DROPS_METRIC)
        if drops is not None:
            self.drops_15m = int(sum(within(drops, 15).values()))
        packets = read(PACKETS_METRIC)
        if packets is not None:
            self.packets_5m = _max_5m_sum(within(packets, 60))
            if not any(now - FRESHNESS < ts <= now for ts in packets):
                self.log("ERROR: honeypot_metrics stale")
                ok = False
        sent = read(BYTES_METRIC)
        if sent is not None:
            self.bytes_60m = int(sum(within(sent, 60).values()))
        return ok

    def _triggered(self, cfg: HoneypotConfig) -> tuple[str, int] | None:
        if self.drops_15m is not None and self.drops_15m >= cfg.drops_15m:
            return DROPS_METRIC, self.drops_15m
        if self.packets_5m is not None and self.packets_5m >= cfg.packets_5m:
            return PACKETS_METRIC, self.packets_5m
        if self.bytes_60m is not None and self.bytes_60m >= cfg.bytes_60m:
            return BYTES_METRIC, self.bytes_60m
        return None

    def _notify_simulate(self, cause: str, value: int):
        now = self.now()
        last = self.state.get("lastSimulateNotification")
        if not last or now - timestamp(last) >= NOTIFY_INTERVAL:
            if self._send_slack(simulate_message(cause, value)):
                self.state["lastSimulateNotification"] = utc(self.now())
        return "simulate", 200

    def decide(self):
        self.store.load()
        pending = None if self.simulate else self.state.get("pendingCut")

        try:
            cfg = parse_honeypot_config(self.read_config())
        except Exception as exc:
            if pending:
                return self._cut_failed(error_name(exc), pending)
            return self._unreadable("config", exc)

        try:
            oracle = self.oracle_factory(cfg)
            self._call_oracle(oracle.authenticate)
        except Exception as exc:
            if pending:
                return self._cut_failed(error_name(exc), pending)
            return self._unreadable("auth", exc)

        try:
            enabled = self._get_gateway_bool(oracle)
        except Exception as exc:
            if pending:
                return self._cut_failed(error_name(exc), pending)
            return self._unreadable("gateway", exc)

        self.gateway = "enabled" if enabled else "disabled"

        if not enabled:
            self.state["gatewayDisabled"] = True
            if self.simulate:
                count_from = timestamp(self.state["countFrom"]) if "countFrom" in self.state else None
                if self._read_metrics(oracle, count_from):
                    self._clear_unreadable()
                return "idle", 200
            self._clear_unreadable()
            if pending:
                return self._confirmed(pending)
            self._send_unsent()
            return "idle", 200

        if pending:
            return self._cut(oracle, pending["cause"], pending["value"], existing=pending)

        if self.state.get("gatewayDisabled"):
            self.state["countFrom"] = utc(self.now())
            del self.state["gatewayDisabled"]

        if not self.simulate:
            self._send_unsent()

        count_from = timestamp(self.state["countFrom"]) if "countFrom" in self.state else None
        metrics_ok = self._read_metrics(oracle, count_from)
        triggered = self._triggered(cfg)

        if triggered is not None:
            cause, value = triggered
            if self.simulate:
                if metrics_ok:
                    self._clear_unreadable()
                return self._notify_simulate(cause, value)
            if metrics_ok:
                self._clear_unreadable()
            return self._cut(oracle, cause, value)

        if not metrics_ok:
            return self._unreadable("metrics")

        self._clear_unreadable()
        self.state.pop("lastFailureNotification", None)
        return "below_limit", 200

    def run(self):
        action, code = self.decide()
        self.store.save()
        self.log(
            f"honeypot gateway={self.gateway} drops15m={self.drops_15m} "
            f"packets5m={self.packets_5m} bytes60m={self.bytes_60m} action={action}"
        )
        return code, self.healthy


def run_honeypot(
    mode,
    admin,
    *,
    read_state,
    write_state,
    read_config,
    oracle_factory,
    send,
    now,
    sleep,
    log=print,
    deadline=None,
) -> tuple[int, bool]:
    if mode == "off":
        return 200, True
    if mode not in ("simulate", "on"):
        log("ERROR: invalid_honeypot_guard")
        return 200, False
    return HoneypotCheck(
        mode,
        admin,
        read_state,
        write_state,
        read_config,
        oracle_factory,
        send,
        now,
        sleep,
        log,
        deadline,
    ).run()
