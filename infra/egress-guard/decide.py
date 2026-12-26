"""送信量に基づく停止の判定、状態の更新、Slack 通知。"""

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re
from urllib.parse import urlsplit

JST = timezone(timedelta(hours=9))
NOTIFY_INTERVAL = timedelta(hours=6)
FRESHNESS = timedelta(minutes=15)
STOP_TIMEOUT = timedelta(minutes=10)
HONEYPOT_SKIP_AFTER = timedelta(seconds=200)
HONEYPOT_DEADLINE = timedelta(seconds=250)
MONTH_STEP = 10 * 1024**3
MONTH_PATTERN = r"\d{4}-(?:0[1-9]|1[0-2])"


class StateConflictError(Exception):
    """読み取った後に状態ファイルの世代が変わった。"""


class Timeout(TimeoutError):
    """制限時間に達した。"""


class StateStore:
    """状態ファイルの読み書きと、世代衝突時のマージを扱う。"""

    def __init__(self, read_fn, write_fn, validate_fn, on_error):
        self._read = read_fn
        self._write = write_fn
        self._validate = validate_fn
        self._on_error = on_error
        self.data = {}
        self.saved = {}
        self.attempts = []  # 書き込もうとして、反映されたかがわからない内容
        self.generation = 0

    def _load_validated(self):
        data, generation = self._read()
        self._validate(data)
        return data, generation

    def _put(self, data):
        self.attempts.append(deepcopy(data))
        self.generation = self._write(data, self.generation)

    def load(self):
        try:
            self.data, self.generation = self._load_validated()
            self.saved = deepcopy(self.data)
            return True
        except Exception as exc:
            self._on_error("read_state", exc)
            return False

    def save(self):
        if self.data == self.saved and not self.attempts:
            return
        try:
            try:
                self._put(self.data)
            except StateConflictError:
                # 他の実行の変更は残し、今回の変更だけを新しい世代に適用する。
                # 失敗した書き込みが反映されていることもあるので、書き込もうとした内容とも比べる。
                latest, self.generation = self._load_validated()
                known = [self.saved, *self.attempts]
                merged = deepcopy(latest)
                for key in set().union(*known) - self.data.keys():
                    if key not in self.saved or any(latest.get(key) == old.get(key) for old in known):
                        merged.pop(key, None)
                for key, value in self.data.items():
                    if any(value != old.get(key) for old in known):
                        merged[key] = deepcopy(value)
                # 手動で引き上げた上限を、古い状態から計算した値で下げない。
                ours, theirs = merged.get("monthLimit"), latest.get("monthLimit")
                if ours and theirs and ours["month"] == theirs["month"]:
                    merged["monthLimit"] = max(ours, theirs, key=lambda r: r["bytes"])
                self.saved, self.data, self.attempts = latest, merged, []
                if merged != latest:
                    self._put(merged)
            self.saved, self.attempts = deepcopy(self.data), []
        except Exception as exc:
            self._on_error("write_state", exc)


@dataclass(frozen=True)
class Config:
    prod: str
    zone: str
    name: str
    admin: str
    limit: int
    month_limit: int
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
        int(required("MONTH_STOP_BYTES", r"[1-9][0-9]*")),
        required("SIMULATE", "true|false") == "true",
        required("CONFIG_BUCKET", bucket),
        required("STATE_BUCKET", bucket),
    )


def month_start(now: datetime) -> datetime:
    # 予算の区切り（太平洋時間の 1 日 0 時、標準時 UTC-8）に合わせる。
    dt = now.astimezone(timezone.utc)
    start = datetime(dt.year, dt.month, 1, 8, tzinfo=timezone.utc)
    if dt < start:
        prev = start - timedelta(days=1)
        start = datetime(prev.year, prev.month, 1, 8, tzinfo=timezone.utc)
    return start


def next_hour(now: datetime) -> datetime:
    # API は endTime からさかのぼって 1 時間ごとに区切るため、次の正時を渡す。
    dt = now.astimezone(timezone.utc)
    return dt.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)


def effective_month_limit(cfg: Config, state: dict, month: str) -> int:
    saved = state.get("monthLimit")
    if saved and saved["month"] == month:
        return max(cfg.month_limit, saved["bytes"])
    return cfg.month_limit


def raised_month_limit(base_limit: int, total: int) -> int:
    step1 = base_limit + MONTH_STEP
    step2 = base_limit + MONTH_STEP * 2
    return step1 if total < step1 else step2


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


def message(
    cfg: Config,
    size: int,
    at: datetime,
    reason: str | None = None,
    *,
    cause: str = "day",
    limit: int | None = None,
    next_limit: int | None = None,
    month_changed: bool = False,
) -> str:
    if cause == "month":
        period = "1 か月"
        limit_bytes = cfg.month_limit if limit is None else limit
    else:
        period = "直近 24 時間"
        limit_bytes = cfg.limit if limit is None else limit
    amount, limit_text = gib(size), gib(limit_bytes)
    screen = f"<https://console.cloud.google.com/compute/instances?project={cfg.prod}|VM の画面>"
    if cfg.simulate:
        return f"""<!channel> 🧪 *[egress-guard / テスト] 送信量の上限超過時の通知テスト*

{period}の送信量が {amount} に達し、テスト用の上限（{limit_text}）を超えました。
テスト設定のため、prod の VM は止めていません。"""

    if reason:
        sentence, label = failure_text(reason)
        body = f"""<!channel> 🚨 *[egress-guard] 送信量が上限を超えましたが、prod の VM の停止を確認できませんでした*

{period}の送信量が {amount}（上限 {limit_text}）に達しましたが、{sentence}
急いで Google Cloud の{screen}から `{cfg.name}` を手動で停止し、下のメモを AI に渡してください。"""
        result = f"""結果: 停止を確認できず
理由: {label}（{reason}）
再試行: 5 分ごとに停止を試みる"""
    elif cause == "month":
        base_text = gib(cfg.month_limit)
        next_bytes = cfg.month_limit if next_limit is None else next_limit
        next_text = gib(next_bytes)
        over_next = not month_changed and next_limit is not None and size > next_limit
        if over_next:
            guide = (
                f"再開した後の上限（{next_text}）も超えているので、そのまま再開すると、もう一度停止します"
                f"（毎月 1 日 17:00 JST に数え直し、上限は {base_text} に戻ります）。\n"
                "下のメモを AI に渡して原因を調べてから、"
                "<https://github.com/Satsuki-Labs/satsukiohta-portfolio/blob/main/infra/terraform/admin/README.md#送信量で-vm-が止まった後に再開する手順|再開の手順>を確認してください。"
            )
            restart = (
                f"再開時: 上限 {next_text} を超えているので再停止する。"
                "再開するなら、手順書に沿って状態ファイルの monthLimit を先に書き換える"
                f"（毎月 1 日 17:00 JST に数え直し、{base_text} に戻る）"
            )
        else:
            guide = (
                f"再開した後の上限は {next_text} です"
                f"（毎月 1 日 17:00 JST に数え直し、上限は {base_text} に戻ります）。\n"
                "下のメモを AI に渡して原因を調べてから、"
                "<https://github.com/Satsuki-Labs/satsukiohta-portfolio/blob/main/infra/terraform/admin/README.md#送信量で-vm-が止まった後に再開する手順|再開の手順>に沿って手動で再開してください。"
            )
            restart = (
                f"再開時: 上限は {next_text}"
                f"（毎月 1 日 17:00 JST に数え直し、{base_text} に戻る）"
            )
        body = f"""<!channel> 🚨 *[egress-guard] 送信量が上限を超えたため、prod の VM を止めました*

1 か月の送信量が {amount}（上限 {limit_text}）に達し、サイトが表示されなくなりました（ディスクのデータは残っています）。
{guide}"""
        result = f"""結果: VM のみ停止済み（支払いアカウントからは切り離していない）
{restart}"""
    else:
        body = f"""<!channel> 🚨 *[egress-guard] 送信量が上限を超えたため、prod の VM を止めました*

直近 24 時間の送信量が {amount}（上限 {limit_text}）に達し、サイトが表示されなくなりました（ディスクのデータは残っています）。
下のメモを AI に渡して原因を調べてから、<https://github.com/Satsuki-Labs/satsukiohta-portfolio/blob/main/infra/terraform/admin/README.md#送信量で-vm-が止まった後に再開する手順|再開の手順>に沿って手動で再開してください。"""
        result = """結果: VM のみ停止済み（支払いアカウントからは切り離していない）
再開時: 送信量を 0 から数え直す"""
    return f"""{body}

```
日時: {at.astimezone(JST):%Y-%m-%d %H:%M JST}
対象: {cfg.prod} / {cfg.zone} / {cfg.name}
送信量: {amount}（{period} / 上限 {limit_text}）
{result}
ログ確認: gcloud logging read 'resource.labels.service_name="egress-guard"' --project {cfg.admin} --freshness=1d
手順書: infra/terraform/admin/README.md「送信量で VM が止まった後に再開する手順」
```"""


def validate_month(value) -> None:
    if not isinstance(value, str) or not re.fullmatch(MONTH_PATTERN, value):
        raise ValueError("month")


def validate_state(data: dict, now: datetime) -> None:
    if not isinstance(data, dict):
        raise ValueError("state")
    for key in ("countFrom", "lastSimulateNotification"):
        if key in data and timestamp(data[key]) > now:
            raise ValueError(key)
    if "monthLimit" in data:
        record = data["monthLimit"]
        if not isinstance(record, dict):
            raise ValueError("monthLimit")
        validate_month(record["month"])
        if type(record["bytes"]) is not int or record["bytes"] < 1:
            raise ValueError("monthLimit")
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
        else:
            if type(record["bytes"]) is not int or record["bytes"] < 0:
                raise ValueError(key)
            cause = record.get("cause", "day")
            if cause not in ("day", "month"):
                raise ValueError(key)
            if "limit" in record and (type(record["limit"]) is not int or record["limit"] < 1):
                raise ValueError(key)
            if cause == "month":
                if "limit" not in record:
                    raise ValueError(key)
                if key == "pendingStop":
                    validate_month(record["month"])
                elif key == "unsentStop":
                    if type(record["nextLimit"]) is not int or record["nextLimit"] < 1:
                        raise ValueError(key)
                    if "monthChanged" in record and not isinstance(record["monthChanged"], bool):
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
        self.day_total = None
        self.month_total = None
        self.cause = "day"
        self.limit = cfg.limit
        self.month_limit = cfg.month_limit
        self.month = None
        self.start = now() - timedelta(days=1)
        self.store = StateStore(
            lambda: self.api.read_state(),
            lambda state, gen: self.api.write_state(state, gen),
            lambda d: validate_state(d, self.now()),
            self.error,
        )
        self.notify = None

    @property
    def state(self):
        return self.store.data

    def error(self, action, exc=None):
        self.healthy = False
        self.log(f"ERROR: {action} {error_name(exc) if exc else ''}".rstrip())

    def save(self):
        self.store.save()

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

    def load_pending(self, pending):
        self.cause = pending.get("cause", "day")
        self.total = pending["bytes"]
        self.limit = pending.get("limit", self.cfg.limit)
        self.month = pending.get("month")

    def send_unsent(self):
        stop = self.state.get("unsentStop")
        if not stop:
            return
        text = message(
            self.cfg,
            stop["bytes"],
            timestamp(stop["at"]),
            cause=stop.get("cause", "day"),
            limit=stop.get("limit"),
            next_limit=stop.get("nextLimit"),
            month_changed=stop.get("monthChanged", False),
        )
        if self.send(text):
            del self.state["unsentStop"]

    def confirmed(self):
        at_dt = self.now()
        at = utc(at_dt)
        pending = self.state.pop("pendingStop")
        cause = pending.get("cause", "day")
        total = pending["bytes"]
        limit = pending.get("limit", self.cfg.limit)
        unsent = {"at": at, "bytes": total, "cause": cause, "limit": limit}
        if cause == "month":
            current_month = month_start(at_dt).strftime("%Y-%m")
            if pending["month"] == current_month:
                try:
                    refreshed = self.api.month_bytes(month_start(at_dt), next_hour(at_dt))
                    total = max(total, refreshed)
                except Exception as exc:
                    self.error("read_month_metrics", exc)
                saved = self.state.get("monthLimit")
                existing = saved["bytes"] if saved and saved["month"] == current_month else 0
                next_limit = max(existing, raised_month_limit(self.cfg.month_limit, total))
                self.state["monthLimit"] = {"month": current_month, "bytes": next_limit}
                unsent["bytes"] = total
                unsent["nextLimit"] = next_limit
            else:
                # 停止確認前に月が変わったため、新しい月の上限は上げない。
                unsent["nextLimit"] = self.cfg.month_limit
                unsent["monthChanged"] = True
        self.total = total
        self.cause = cause
        self.limit = limit
        self.state["countFrom"] = at
        self.state["unsentStop"] = unsent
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
            if self.send(message(
                self.cfg, self.total, now, reason, cause=self.cause, limit=self.limit
            )):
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
        base = {"at": pending["at"]} if pending else {"at": utc(self.now())}
        if pending and "acceptedAt" in pending:
            base["acceptedAt"] = pending["acceptedAt"]
        record = base | {"bytes": self.total, "cause": self.cause, "limit": self.limit}
        if self.cause == "month":
            record["month"] = self.month
        self.state["pendingStop"] = record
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
            if self.send(message(
                self.cfg, self.total, self.now(), cause=self.cause, limit=self.limit
            )):
                self.state["lastSimulateNotification"] = utc(self.now())
        return "simulate", 200

    def decide(self):
        self.store.load()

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
        m_start = month_start(now)
        self.month = m_start.strftime("%Y-%m")
        self.month_limit = effective_month_limit(self.cfg, self.state, self.month)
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
                self.load_pending(pending)
                return self.wait_for_stop()
            return "idle", 200

        day_ok = True
        stale = False
        try:
            self.day_total, latest = self.api.sent_bytes(vm["id"], self.start, now)
            # 起動時刻は計測異常の判定にだけ使い、集計期間は短縮しない。
            if latest is None or latest < now - FRESHNESS:
                started = vm.get("lastStartTimestamp")
                if not started or timestamp(started) <= now - FRESHNESS:
                    self.error("missing_recent_metrics")
                    stale = True
        except Exception as exc:
            day_ok = False
            self.error("read_metrics", exc)

        month_ok = True
        try:
            self.month_total = self.api.month_bytes(m_start, next_hour(now))
        except Exception as exc:
            month_ok = False
            self.error("read_month_metrics", exc)

        self.total = self.day_total
        # 両方の上限を超えたときは、1 か月の上限で停止したものとして扱う。
        if month_ok and self.month_total > self.month_limit:
            self.cause = "month"
            self.total = self.month_total
            self.limit = self.month_limit
            return self.simulate() if self.cfg.simulate else self.stop()
        if day_ok and self.day_total > self.cfg.limit:
            self.cause = "day"
            self.total = self.day_total
            self.limit = self.cfg.limit
            action, code = self.simulate() if self.cfg.simulate else self.stop()
            return action, (500 if not month_ok else code)
        if not (day_ok and month_ok):
            if pending and not self.cfg.simulate:
                self.load_pending(pending)
                action, _ = self.stop()
                return action, 500
            return "metrics_unavailable", 500
        if stale:
            # 値が欠けた合計では、上限以下になったと判断できない。停止の途中なら続ける。
            if pending and not self.cfg.simulate:
                self.load_pending(pending)
                return self.stop()
            return "stale_metrics", 200
        if not self.cfg.simulate:
            self.state.pop("pendingStop", None)
            self.state.pop("lastFailureNotification", None)
            self.send_unsent()
        return "below_limit", 200

    def send_ping(self):
        if self.healthy:
            try:
                self.api.ping(self.load_notify()["healthcheck_url"])
            except Exception as exc:
                self.error("config_or_ping", exc)

    def run(self, ping=True):
        action, code = self.decide()
        self.save()
        self.log(f"status={self.status} bytes={self.day_total} monthBytes={self.month_total} "
                 f"countFrom={utc(self.start)} limit={self.cfg.limit} "
                 f"monthLimit={self.month_limit} action={action}")
        if ping:
            self.send_ping()
        return code


def handle_request(env, api_factory, now, sleep, log=print, honeypot=None):
    try:
        cfg = parse_env(env)
    except (TypeError, ValueError):
        log("ERROR: invalid_environment")
        return 500
    started = now()
    check = Check(cfg, api_factory(cfg), now, sleep, log)
    code = check.run(ping=False)
    if honeypot is not None:
        if now() - started >= HONEYPOT_SKIP_AFTER:
            if env.get("HONEYPOT_GUARD") != "off":
                log("honeypot action=skipped_time_limit")
        else:
            deadline = started + HONEYPOT_DEADLINE
            try:
                hp_code, hp_healthy = honeypot(env, check, deadline)
            except Exception as exc:
                check.error("honeypot_unexpected", exc)
            else:
                if hp_code != 200:
                    code = 500
                if not hp_healthy:
                    check.healthy = False
    check.send_ping()
    return code
