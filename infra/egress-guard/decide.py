"""送信量に基づく停止の判定、状態の更新、Slack 通知。"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re
from urllib.parse import urlsplit

JST = timezone(timedelta(hours=9))
NOTIFY_INTERVAL = timedelta(hours=6)
FRESHNESS = timedelta(minutes=15)
STOP_TIMEOUT = timedelta(minutes=10)


class StateConflictError(Exception):
    """読み取った後に状態ファイルの世代が変わった。"""


@dataclass(frozen=True)
class Config:
    prod: str
    zone: str
    name: str
    admin: str
    limit: int
    simulate: bool
    config_bucket: str
    state_bucket: str


def parse_env(env) -> Config:
    def required(key, pattern):
        value = env.get(key)
        if not isinstance(value, str) or not re.fullmatch(pattern, value):
            raise ValueError(key)
        return value

    project = r"[a-z][a-z0-9-]{4,28}[a-z0-9]"
    bucket = r"[a-z0-9][a-z0-9_-]{1,61}[a-z0-9]"
    return Config(
        required("PROD_PROJECT_ID", project),
        required("VM_ZONE", r"[a-z]+-[a-z]+[0-9]+-[a-z]"),
        required("VM_NAME", r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?"),
        required("ADMIN_PROJECT_ID", project),
        int(required("STOP_BYTES", r"[1-9][0-9]*")),
        required("SIMULATE", "true|false") == "true",
        required("CONFIG_BUCKET", bucket),
        required("STATE_BUCKET", bucket),
    )


def timestamp(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError("timezone")
    return dt.astimezone(timezone.utc)


def utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def gib(size: int) -> str:
    whole, fraction = divmod(size * 10 // (1024**3), 10)
    return f"{whole}.{fraction}GiB" if fraction else f"{whole}GiB"


def failure_text(reason: str) -> tuple[str, str]:
    if reason == "Forbidden":
        return "権限不足のため停止を確認できませんでした。", "権限不足"
    if reason == "Unauthenticated":
        return "認証に失敗したため停止を確認できませんでした。", "認証失敗"
    if reason == "NotFound":
        return "対象の VM が見つからず、停止を確認できませんでした。", "対象の VM が見つからない"
    if reason in ("ReadTimeout", "ConnectTimeout", "Timeout"):
        return (
            "Google Cloud からの応答がタイムアウトしたため停止を確認できませんでした。",
            "Google Cloud からの応答がタイムアウト",
        )
    if reason in ("ServiceUnavailable", "ConnectionError", "TooManyRequests"):
        return (
            "Google Cloud 側の一時的なエラーのため停止を確認できませんでした。",
            "Google Cloud 側の一時的なエラー",
        )
    if reason == "StopTimeout":
        return (
            "停止要求が受け付けられてから 10 分たっても停止を確認できませんでした。",
            "停止要求の受け付けから 10 分経過しても停止未完了",
        )
    return "予期しないエラーのため停止を確認できませんでした。", "予期しないエラー"


def message(cfg: Config, size: int, at: datetime, reason: str | None = None) -> str:
    amount, limit = gib(size), gib(cfg.limit)
    screen = f"<https://console.cloud.google.com/compute/instances?project={cfg.prod}|VM の画面>"
    if cfg.simulate:
        return f"""<!channel> 🧪 *[egress-guard / テスト] 送信量の上限超過時の通知テスト*

直近 24 時間の送信量が {amount} に達し、テスト用の上限（{limit}）を超えました。
テスト設定のため、prod の VM は止めていません。"""

    if reason:
        sentence, label = failure_text(reason)
        body = f"""<!channel> 🚨 *[egress-guard] 送信量が上限を超えましたが、prod の VM の停止を確認できませんでした*

直近 24 時間の送信量が {amount}（上限 {limit}）に達しましたが、{sentence}
急いで Google Cloud の{screen}から `{cfg.name}` を手動で停止し、下のメモを AI に渡してください。"""
        result = f"""結果: 停止を確認できず
理由: {label}（{reason}）
再試行: 5 分ごとに停止を試みる"""
    else:
        body = f"""<!channel> 🚨 *[egress-guard] 送信量が上限を超えたため、prod の VM を止めました*

直近 24 時間の送信量が {amount}（上限 {limit}）に達し、サイトが表示されなくなりました（ディスクのデータは残っています）。
下のメモを AI に渡して原因を調べてから、<https://github.com/Satsuki-Labs/satsukiohta-portfolio/blob/main/infra/terraform/admin/README.md#送信量で-vm-が止まった後に再開する手順|再開の手順>に沿って手動で再開してください。"""
        result = """結果: VM のみ停止済み（支払いアカウントからは切り離していない）
再開時: 送信量を 0 から数え直す"""
    return f"""{body}

```
日時: {at.astimezone(JST):%Y-%m-%d %H:%M JST}
対象: {cfg.prod} / {cfg.zone} / {cfg.name}
送信量: {amount}（直近 24 時間 / 上限 {limit}）
{result}
ログ確認: gcloud logging read 'resource.labels.service_name="egress-guard"' --project {cfg.admin} --freshness=1d
手順書: infra/terraform/admin/README.md「送信量で VM が止まった後に再開する手順」
```"""


def validate_state(data: dict, now: datetime) -> None:
    if not isinstance(data, dict):
        raise ValueError("state")
    for key in ("countFrom", "lastSimulateNotification"):
        if key in data and timestamp(data[key]) > now:
            raise ValueError(key)
    for key in ("pendingStop", "unsentStop", "lastFailureNotification"):
        if key not in data:
            continue
        record = data[key]
        timestamp(record["at"])
        if "acceptedAt" in record:
            timestamp(record["acceptedAt"])
        if key == "lastFailureNotification":
            if not isinstance(record["reason"], str):
                raise ValueError(key)
        elif type(record["bytes"]) is not int or record["bytes"] < 0:
            raise ValueError(key)


def error_name(exc: Exception) -> str:
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is None:
        return type(exc).__name__
    if 500 <= status < 600:
        return "ServiceUnavailable"
    return {
        401: "Unauthenticated", 403: "Forbidden", 404: "NotFound", 429: "TooManyRequests"
    }.get(status, f"HTTP{status}")


class Check:
    """1 回の実行で使う状態と、再試行・ハートビートの判定を管理する。"""

    def __init__(self, cfg, api, now, sleep, log):
        self.cfg = cfg
        self.api = api
        self.now = now
        self.sleep = sleep
        self.log = log
        self.healthy = True
        self.status = "unknown"
        self.total = None
        self.start = now() - timedelta(days=1)
        self.state = {}
        self.saved = {}
        self.generation = 0
        self.notify = None

    def error(self, action, exc=None):
        self.healthy = False
        self.log(f"ERROR: {action} {error_name(exc) if exc else ''}".rstrip())

    def read(self):
        data, generation = self.api.read_state()
        validate_state(data, self.now())
        return data, generation

    def save(self):
        if self.state == self.saved:
            return
        try:
            try:
                self.generation = self.api.write_state(self.state, self.generation)
            except StateConflictError:
                # 他の実行の変更は残し、今回の変更だけを新しい世代に適用する。
                latest, self.generation = self.read()
                merged = latest.copy()
                for key in self.saved.keys() - self.state.keys():
                    if latest.get(key) == self.saved[key]:
                        merged.pop(key, None)
                for key, value in self.state.items():
                    if value != self.saved.get(key):
                        merged[key] = value
                self.saved, self.state = latest, merged
                if merged != latest:
                    self.generation = self.api.write_state(merged, self.generation)
            self.saved = self.state.copy()
        except Exception as exc:
            self.error("write_state", exc)

    def load_notify(self):
        if self.notify is None:
            self.notify = self.api.read_config()
            for key in ("slack_webhook_url", "healthcheck_url"):
                url = urlsplit(self.notify[key])
                if url.scheme != "https" or not url.hostname:
                    raise ValueError(key)
        return self.notify

    def send(self, text):
        try:
            self.api.slack(self.load_notify()["slack_webhook_url"], text)
            return True
        except Exception as exc:
            self.error("config_or_slack", exc)
            return False

    def send_unsent(self):
        stop = self.state.get("unsentStop")
        if stop and self.send(message(self.cfg, stop["bytes"], timestamp(stop["at"]))):
            del self.state["unsentStop"]

    def confirmed(self):
        at = utc(self.now())
        pending = self.state.pop("pendingStop")
        self.total = pending["bytes"]
        self.state["countFrom"] = at
        self.state["unsentStop"] = {"at": at, "bytes": self.total}
        self.state.pop("lastFailureNotification", None)
        self.save()
        self.send_unsent()
        return "stopped", 200

    def failed(self, reason):
        self.log(f"ERROR: stop {reason}")
        last = self.state.get("lastFailureNotification")
        now = self.now()
        if (not last or last["reason"] != reason
                or now - timestamp(last["at"]) >= NOTIFY_INTERVAL):
            if self.send(message(self.cfg, self.total, now, reason)):
                self.state["lastFailureNotification"] = {
                    "at": utc(self.now()), "reason": reason
                }
        return "stop_failed", 500

    def wait_for_stop(self):
        deadline = self.now() + timedelta(seconds=180)
        pending = self.state["pendingStop"]
        timeout = timestamp(pending.get("acceptedAt", pending["at"])) + STOP_TIMEOUT
        while (now := self.now()) < deadline:
            if now >= timeout:
                return self.failed("StopTimeout")
            self.sleep(min(5, (min(deadline, timeout) - now).total_seconds()))
            try:
                self.status = self.api.get_vm()["status"]
            except Exception as exc:
                self.error("confirm_stop", exc)
                break
            if self.status == "TERMINATED":
                return self.confirmed()
        if self.now() >= timeout:
            return self.failed("StopTimeout")
        self.error("stop_unconfirmed")
        return "waiting", 500

    def stop(self):
        pending = self.state.get("pendingStop")
        self.state["pendingStop"] = (pending or {"at": utc(self.now())}) | {
            "bytes": self.total
        }
        self.save()
        try:
            self.api.stop_vm()
        except Exception as exc:
            self.save()
            return self.failed(error_name(exc))
        # 要求の失敗が続いた時間を StopTimeout に含めないよう、受け付けられた時刻から数える。
        self.state["pendingStop"] = {"acceptedAt": utc(self.now())} | self.state["pendingStop"]
        self.save()
        return self.wait_for_stop()

    def simulate(self):
        last = self.state.get("lastSimulateNotification")
        if not last or self.now() - timestamp(last) >= NOTIFY_INTERVAL:
            if self.send(message(self.cfg, self.total, self.now())):
                self.state["lastSimulateNotification"] = utc(self.now())
        return "simulate", 200

    def decide(self):
        try:
            self.state, self.generation = self.read()
            self.saved = self.state.copy()
        except Exception as exc:
            self.error("read_state", exc)

        try:
            vm = self.api.get_vm()
            self.status = vm["status"]
        except Exception as exc:
            self.error("get_vm", exc)
            return "vm_unavailable", 500

        now = self.now()
        self.start = now - timedelta(days=1)
        if "countFrom" in self.state:
            self.start = max(self.start, timestamp(self.state["countFrom"]))
        pending = self.state.get("pendingStop")
        if self.status == "TERMINATED":
            if self.cfg.simulate:
                return "idle", 200
            if pending:
                return self.confirmed()
            self.send_unsent()
            return "idle", 200
        if self.status in ("STOPPING", "PENDING_STOP"):
            if pending and not self.cfg.simulate:
                self.total = pending["bytes"]
                return self.wait_for_stop()
            return "idle", 200

        stale = False
        try:
            self.total, latest = self.api.sent_bytes(vm["id"], self.start, now)
            # 起動時刻は計測異常の判定にだけ使い、集計期間は短縮しない。
            if latest is None or latest < now - FRESHNESS:
                started = vm.get("lastStartTimestamp")
                if not started or timestamp(started) <= now - FRESHNESS:
                    self.error("missing_recent_metrics")
                    stale = True
        except Exception as exc:
            self.error("read_metrics", exc)
            if pending and not self.cfg.simulate:
                self.total = pending["bytes"]
                action, _ = self.stop()
                return action, 500
            return "metrics_unavailable", 500

        if self.total > self.cfg.limit:
            return self.simulate() if self.cfg.simulate else self.stop()
        if stale:
            # 値が欠けた合計では、上限以下になったと判断できない。停止の途中なら続ける。
            if pending and not self.cfg.simulate:
                self.total = pending["bytes"]
                return self.stop()
            return "stale_metrics", 200
        if not self.cfg.simulate:
            self.state.pop("pendingStop", None)
            self.state.pop("lastFailureNotification", None)
            self.send_unsent()
        return "below_limit", 200

    def run(self):
        action, code = self.decide()
        self.save()
        self.log(f"status={self.status} bytes={self.total} countFrom={utc(self.start)} "
                 f"limit={self.cfg.limit} action={action}")
        if self.healthy:
            try:
                self.api.ping(self.load_notify()["healthcheck_url"])
            except Exception as exc:
                self.error("config_or_ping", exc)
        return code


def handle_request(env, api_factory, now, sleep, log=print):
    try:
        cfg = parse_env(env)
    except (TypeError, ValueError):
        log("ERROR: invalid_environment")
        return 500
    return Check(cfg, api_factory(cfg), now, sleep, log).run()
