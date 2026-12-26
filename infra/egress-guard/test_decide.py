"""外部サービスを使わず、複数回の実行にまたがる停止と通知を確かめる。"""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest

from decide import StateConflictError, handle_request, message, parse_env, timestamp, utc

LIMIT = 5 * 1024**3
MONTH_LIMIT = 100 * 1024**3
NOW = datetime(2026, 12, 28, 13, 15, tzinfo=timezone.utc)
ENV = {
    "PROD_PROJECT_ID": "example-prod",
    "ADMIN_PROJECT_ID": "example-admin",
    "VM_ZONE": "us-west1-b",
    "VM_NAME": "example-web",
    "CONFIG_BUCKET": "bucket-config",
    "STATE_BUCKET": "bucket-state",
    "STOP_BYTES": str(LIMIT),
    "MONTH_STOP_BYTES": str(MONTH_LIMIT),
    "SIMULATE": "false",
}


class FakeApi:
    def __init__(self):
        self.now = NOW
        self.started = NOW - timedelta(days=2)
        self.status = "RUNNING"
        self.points = [(NOW, LIMIT + 1)]
        self.state = {}
        self.generation = 0
        self.stops = 0
        self.messages = []
        self.pings = 0
        self.logs = []
        self.stop_error = None
        self.stop_delay = 5
        self.terminated_at = None
        self.read_error = self.config_error = self.metrics_error = self.slack_error = False
        self.month_metrics_error = False
        self.month_bytes_value = 0
        self.month_points = None
        self.month_queries = []
        self.write_errors = 0

    def check(self, env=ENV):
        return handle_request(env, lambda cfg: self, lambda: self.now, self.sleep, self.logs.append)

    def sleep(self, seconds):
        self.now += timedelta(seconds=seconds)

    def get_vm(self):
        if self.terminated_at and self.now >= self.terminated_at:
            self.status = "TERMINATED"
            self.terminated_at = None
        return {"id": "123", "status": self.status, "lastStartTimestamp": utc(self.started)}

    def sent_bytes(self, instance_id, start, end):
        if self.metrics_error:
            raise OSError
        points = [(t, n) for t, n in self.points if start < t <= end]
        return sum(n for _, n in points), max((t for t, _ in points), default=None)

    def month_bytes(self, start, end):
        self.month_queries.append((start, end))
        if self.month_metrics_error:
            raise OSError
        if self.month_points is not None:
            return sum(n for t, n in self.month_points if start <= t < end)
        return self.month_bytes_value

    def stop_vm(self):
        self.stops += 1
        if self.stop_error:
            exc = RuntimeError()
            exc.response = SimpleNamespace(status_code=self.stop_error)
            raise exc
        self.status = "STOPPING"
        self.terminated_at = self.now + timedelta(seconds=self.stop_delay)

    def read_state(self):
        if self.read_error:
            raise OSError
        return deepcopy(self.state), self.generation

    def write_state(self, state, generation):
        if self.write_errors:
            self.write_errors -= 1
            raise OSError
        if generation != self.generation:
            raise StateConflictError
        self.state = deepcopy(state)
        self.generation += 1
        return self.generation

    def read_config(self):
        if self.config_error:
            raise OSError
        return {"slack_webhook_url": "https://example.invalid/slack",
                "healthcheck_url": "https://example.invalid/check"}

    def slack(self, url, text):
        if self.slack_error:
            raise OSError
        self.messages.append((self.now, text))

    def ping(self, url):
        self.pings += 1


class EgressTest(unittest.TestCase):
    def setUp(self):
        self.api = FakeApi()

    def test_5GiBちょうどなら停止せず1バイト超えれば停止を要求する(self):
        a = self.api
        a.points = [(NOW - timedelta(hours=24), 10), (NOW, LIMIT)]
        self.assertEqual(a.check(), 200)
        self.assertEqual(a.stops, 0)
        self.assertEqual(a.pings, 1)
        a.points.append((NOW - timedelta(hours=1), 1))
        self.assertEqual(a.check(), 200)
        self.assertEqual(a.stops, 1)

    def test_TERMINATEDを確認してから停止を1回だけ通知する(self):
        a = self.api
        a.stop_delay = 30
        self.assertEqual(a.check(), 200)
        self.assertEqual(a.check(), 200)
        self.assertEqual(len(a.messages), 1)
        self.assertEqual(a.messages[0][0], NOW + timedelta(seconds=30))
        self.assertIn("VM を止めました", a.messages[0][1])
        self.assertEqual(timestamp(a.state["countFrom"]), a.messages[0][0])

    def test_再開後の送信量だけで再び上限を超えたら停止する(self):
        a = self.api
        a.check()
        a.sleep(60)
        a.started, a.status = a.now, "RUNNING"
        a.points.append((a.now, 1))
        self.assertEqual(a.check(), 200)
        self.assertEqual(a.stops, 1)
        a.points.append((a.now, LIMIT))
        a.check()
        self.assertEqual(a.stops, 2)
        self.assertEqual(len(a.messages), 2)

    def test_状態を読めなければ24時間分で判定して停止しハートビートを送らない(self):
        a = self.api
        a.read_error = True
        a.points = [(NOW - timedelta(hours=23), LIMIT), (NOW, 1)]
        self.assertEqual(a.check(), 200)
        self.assertEqual(a.stops, 1)
        self.assertEqual(a.pings, 0)

    def test_停止を確認する前に実行が終わっても次回に記録して通知する(self):
        a = self.api
        a.stop_delay = 200
        self.assertEqual(a.check(), 500)
        self.assertEqual(a.now, NOW + timedelta(seconds=180))
        self.assertEqual(a.messages, [])
        self.assertIn("pendingStop", a.state)
        a.sleep(30)
        self.assertEqual(a.check(), 200)
        self.assertNotIn("pendingStop", a.state)
        self.assertEqual(timestamp(a.state["countFrom"]), a.now)
        self.assertIn("VM を止めました", a.messages[0][1])

    def test_停止を毎回試み同じ失敗は6時間ごとに理由が変わればすぐ通知する(self):
        a = self.api
        for seconds, status, count in (
            (0, 403, 1), (300, 403, 1), (301, 404, 2),
            (301 + 21599, 404, 2), (301 + 21600, 404, 3),
        ):
            a.now = NOW + timedelta(seconds=seconds)
            a.points.append((a.now, 1))
            a.stop_error = status
            self.assertEqual(a.check(), 500)
            self.assertEqual(len(a.messages), count)
        self.assertEqual(a.stops, 5)
        self.assertEqual(a.pings, 5)
        self.assertIn("Forbidden", a.messages[0][1])
        self.assertIn("NotFound", a.messages[1][1])

    def test_停止通知を送れなければハートビートを送らず次回に送り直す(self):
        a = self.api
        a.slack_error = True
        self.assertEqual(a.check(), 200)
        self.assertIn("unsentStop", a.state)
        self.assertEqual(a.pings, 0)
        a.slack_error = False
        a.sleep(300)
        self.assertEqual(a.check(), 200)
        self.assertNotIn("unsentStop", a.state)
        self.assertEqual(len(a.messages), 1)
        self.assertIn("22:15 JST", a.messages[0][1])
        self.assertEqual(a.pings, 1)

    def test_最初の停止要求から10分たっても停止していなければ通知する(self):
        a = self.api
        a.stop_delay = 900
        self.assertEqual(a.check(), 500)
        a.sleep(300)
        a.status = "PENDING_STOP"
        self.assertEqual(a.check(), 500)
        self.assertEqual(a.stops, 1)
        self.assertEqual(len(a.messages), 1)
        self.assertEqual(a.messages[0][0], NOW + timedelta(minutes=10))
        self.assertIn("StopTimeout", a.messages[0][1])

    def test_手動で停止中または停止済みのVMには何もせず通知しない(self):
        a = self.api
        for a.status in ("PENDING_STOP", "STOPPING", "TERMINATED"):
            self.assertEqual(a.check(), 200)
        self.assertEqual((a.stops, a.messages, a.generation), (0, [], 0))
        self.assertEqual(a.pings, 3)

    def test_直近15分の値がないときは起動から15分以上なら計測異常にする(self):
        a = self.api
        a.points = []
        a.started = NOW - timedelta(minutes=14)
        self.assertEqual(a.check(), 200)
        self.assertEqual(a.pings, 1)
        a.started = NOW - timedelta(minutes=15)
        self.assertEqual(a.check(), 200)
        a.started = NOW - timedelta(days=1)
        a.points = [(NOW - timedelta(minutes=16), LIMIT)]
        self.assertEqual(a.check(), 200)
        self.assertEqual((a.pings, a.stops), (1, 0))

    def test_直近15分の値がなくても読めた合計が上限を超えていれば停止する(self):
        a = self.api
        a.points = [(NOW - timedelta(minutes=16), LIMIT + 1)]
        self.assertEqual(a.check(), 200)
        self.assertEqual((a.pings, a.stops), (0, 1))

    def test_停止の途中なら直近15分の値がなくても停止を要求する(self):
        a = self.api
        a.state = {"pendingStop": {"at": utc(NOW), "bytes": LIMIT + 1}}
        a.points = []
        self.assertEqual(a.check(), 200)
        self.assertEqual((a.pings, a.stops), (0, 1))
        self.assertIn("VM を止めました", a.messages[0][1])

    def test_停止の要求の失敗が続いても受け付けられてから10分たつまで時間切れにしない(self):
        a = self.api
        a.stop_error = 403
        self.assertEqual(a.check(), 500)
        a.sleep(900)
        a.points.append((a.now, 1))
        a.stop_error = None
        self.assertEqual(a.check(), 200)
        self.assertEqual(len(a.messages), 2)
        self.assertIn("VM を止めました", a.messages[1][1])

    def test_状態ファイルの世代が変わっていてもほかの実行の変更を消さずに停止を記録する(self):
        a = self.api
        other = {"at": utc(NOW), "reason": "Forbidden"}
        read = a.read_state

        def read_then_change():
            result = read()
            a.read_state = read
            a.state["lastSimulateNotification"] = utc(NOW)
            a.generation += 1
            return result

        a.state = {"lastFailureNotification": other}
        a.read_state = read_then_change
        a.stop_delay = 200
        self.assertEqual(a.check(), 500)
        self.assertEqual(a.state["lastSimulateNotification"], utc(NOW))
        self.assertEqual(a.state["lastFailureNotification"], other)
        self.assertEqual(a.state["pendingStop"]["bytes"], LIMIT + 1)

    def test_テスト設定では停止せず停止記録を変えず6時間に1回だけ通知する(self):
        a = self.api
        original = {
            "countFrom": utc(NOW - timedelta(hours=1)),
            "pendingStop": {"at": utc(NOW), "bytes": LIMIT + 1},
            "unsentStop": {"at": utc(NOW), "bytes": LIMIT + 1},
        }
        a.state = deepcopy(original)
        for seconds, count in ((0, 1), (21599, 1), (21600, 2)):
            a.now = NOW + timedelta(seconds=seconds)
            a.points.append((a.now, 1))
            self.assertEqual(a.check(ENV | {"SIMULATE": "true"}), 200)
            self.assertEqual(len(a.messages), count)
            self.assertIn("テスト設定", a.messages[-1][1])
        self.assertEqual(a.stops, 0)
        for key, value in original.items():
            self.assertEqual(a.state[key], value)

    def test_設定ファイルを読めなくても停止する(self):
        a = self.api
        a.config_error = True
        self.assertEqual(a.check(), 200)
        self.assertEqual(a.stops, 1)
        self.assertIn("unsentStop", a.state)
        self.assertEqual(a.pings, 0)

    def test_何も変わらなければ状態ファイルに書かない(self):
        a = self.api
        a.points = [(NOW, 0)]
        self.assertEqual(a.check(), 200)
        self.assertEqual(a.generation, 0)

    def test_環境変数が欠けているか不正なら停止を要求しない(self):
        a = self.api
        for key in ENV:
            for value in (None, "", "bad/value"):
                with self.subTest(key=key, value=value):
                    env = ENV.copy()
                    if value is None:
                        del env[key]
                    else:
                        env[key] = value
                    self.assertEqual(a.check(env), 500)
        for value in ("0", "-1", "5.0"):
            self.assertEqual(a.check(ENV | {"STOP_BYTES": value}), 500)
        self.assertEqual(a.check(ENV | {"SIMULATE": "False"}), 500)
        self.assertEqual((a.stops, a.messages, a.pings, a.generation), (0, [], 0, 0))

    def test_停止記録の書き込みに失敗しても終了までに書き直し次回に通知する(self):
        a = self.api
        a.write_errors = 2
        a.stop_delay = 200
        self.assertEqual(a.check(), 500)
        self.assertIn("pendingStop", a.state)
        self.assertEqual(a.pings, 0)
        a.sleep(60)
        self.assertEqual(a.check(), 200)
        self.assertEqual(len(a.messages), 1)
        self.assertIn("VM を止めました", a.messages[0][1])

    def test_停止の途中なら送信量を読めなくても停止を要求する(self):
        a = self.api
        a.state = {"pendingStop": {"at": utc(NOW), "bytes": LIMIT + 1}}
        a.metrics_error = True
        self.assertEqual(a.check(), 500)
        self.assertEqual(a.stops, 1)
        self.assertEqual(a.pings, 0)
        self.assertIn("VM を止めました", a.messages[0][1])

    def test_停止と失敗とテストの通知全文が理由ごとに仕様と一致する(self):
        size = 52 * 1024**3 // 10 + 1
        cfg = parse_env(ENV)
        simulate = parse_env(ENV | {"SIMULATE": "true", "STOP_BYTES": "107374183"})
        stopped = """<!channel> 🚨 *[egress-guard] 送信量が上限を超えたため、prod の VM を止めました*

直近 24 時間の送信量が 5.2GiB（上限 5GiB）に達し、サイトが表示されなくなりました（ディスクのデータは残っています）。
下のメモを AI に渡して原因を調べてから、<https://github.com/Satsuki-Labs/satsukiohta-portfolio/blob/main/infra/terraform/admin/README.md#送信量で-vm-が止まった後に再開する手順|再開の手順>に沿って手動で再開してください。

```
日時: 2026-12-28 22:15 JST
対象: example-prod / us-west1-b / example-web
送信量: 5.2GiB（直近 24 時間 / 上限 5GiB）
結果: VM のみ停止済み（支払いアカウントからは切り離していない）
再開時: 送信量を 0 から数え直す
ログ確認: gcloud logging read 'resource.labels.service_name="egress-guard"' --project example-admin --freshness=1d
手順書: infra/terraform/admin/README.md「送信量で VM が止まった後に再開する手順」
```"""
        failed = """<!channel> 🚨 *[egress-guard] 送信量が上限を超えましたが、prod の VM の停止を確認できませんでした*

直近 24 時間の送信量が 5.2GiB（上限 5GiB）に達しましたが、権限不足のため停止を確認できませんでした。
急いで Google Cloud の<https://console.cloud.google.com/compute/instances?project=example-prod|VM の画面>から `example-web` を手動で停止し、下のメモを AI に渡してください。

```
日時: 2026-12-28 22:15 JST
対象: example-prod / us-west1-b / example-web
送信量: 5.2GiB（直近 24 時間 / 上限 5GiB）
結果: 停止を確認できず
理由: 権限不足（Forbidden）
再試行: 5 分ごとに停止を試みる
ログ確認: gcloud logging read 'resource.labels.service_name="egress-guard"' --project example-admin --freshness=1d
手順書: infra/terraform/admin/README.md「送信量で VM が止まった後に再開する手順」
```"""
        test = """<!channel> 🧪 *[egress-guard / テスト] 送信量の上限超過時の通知テスト*

直近 24 時間の送信量が 0.2GiB に達し、テスト用の上限（0.1GiB）を超えました。
テスト設定のため、prod の VM は止めていません。"""
        self.assertEqual(message(cfg, size, NOW), stopped)
        self.assertEqual(message(simulate, 214748365, NOW), test)
        reasons = {
            ('Forbidden',): (
                "権限不足のため停止を確認できませんでした。",
                "権限不足",
            ),
            ('Unauthenticated',): (
                "認証に失敗したため停止を確認できませんでした。",
                "認証失敗",
            ),
            ('NotFound',): (
                "対象の VM が見つからず、停止を確認できませんでした。",
                "対象の VM が見つからない",
            ),
            ('ReadTimeout', 'Timeout', 'ConnectTimeout'): (
                "Google Cloud からの応答がタイムアウトしたため停止を確認できませんでした。",
                "Google Cloud からの応答がタイムアウト",
            ),
            ('ServiceUnavailable', 'TooManyRequests', 'ConnectionError'): (
                "Google Cloud 側の一時的なエラーのため停止を確認できませんでした。",
                "Google Cloud 側の一時的なエラー",
            ),
            ('StopTimeout',): (
                "停止要求が受け付けられてから 10 分たっても停止を確認できませんでした。",
                "停止要求の受け付けから 10 分経過しても停止未完了",
            ),
            ('HTTP400', 'ValueError'): (
                "予期しないエラーのため停止を確認できませんでした。",
                "予期しないエラー",
            ),
        }
        for names, (sentence, label) in reasons.items():
            for reason in names:
                with self.subTest(reason=reason):
                    expected = failed.replace(
                        "権限不足のため停止を確認できませんでした。", sentence
                    ).replace("権限不足（Forbidden）", f"{label}（{reason}）")
                    self.assertEqual(message(cfg, size, NOW, reason), expected)

    def test_1か月の合計が上限ちょうどなら停止せず1バイト超えれば24時間が上限以下でも停止する(self):
        a = self.api
        a.points = [(NOW, 0)]
        a.month_bytes_value = MONTH_LIMIT
        self.assertEqual(a.check(), 200)
        self.assertEqual((a.stops, a.pings), (0, 1))
        a.month_bytes_value = MONTH_LIMIT + 1
        self.assertEqual(a.check(), 200)
        self.assertEqual(a.stops, 1)
        self.assertEqual(a.state["monthLimit"], {"month": "2026-12", "bytes": 110 * 1024**3})

    def test_1か月の上限で停止後に再開すると同じ合計では停止せず引き上げた上限を超えれば再停止する(self):
        a = self.api
        a.points = [(NOW, 0)]
        a.month_bytes_value = MONTH_LIMIT + 1
        self.assertEqual(a.check(), 200)
        self.assertEqual(a.stops, 1)
        a.sleep(60)
        a.started, a.status = a.now, "RUNNING"
        self.assertEqual(a.check(), 200)
        self.assertEqual(a.stops, 1)
        a.month_bytes_value = 110 * 1024**3
        self.assertEqual(a.check(), 200)
        self.assertEqual(a.stops, 1)
        a.month_bytes_value = 110 * 1024**3 + 1
        self.assertEqual(a.check(), 200)
        self.assertEqual(a.stops, 2)
        self.assertEqual(a.state["monthLimit"], {"month": "2026-12", "bytes": 120 * 1024**3})

    def test_引き上げた上限は120GiBを超えず合計が120GiBを超えていれば再開しても再停止する(self):
        a = self.api
        a.points = [(NOW, 0)]
        a.month_bytes_value = 120 * 1024**3 + 1
        self.assertEqual(a.check(), 200)
        self.assertEqual(a.stops, 1)
        self.assertEqual(a.state["monthLimit"], {"month": "2026-12", "bytes": 120 * 1024**3})
        a.sleep(60)
        a.started, a.status = a.now, "RUNNING"
        self.assertEqual(a.check(), 200)
        self.assertEqual(a.stops, 2)
        self.assertEqual(a.state["monthLimit"], {"month": "2026-12", "bytes": 120 * 1024**3})
        self.assertIn("そのまま再開すると、もう一度停止します", a.messages[-1][1])

    def test_月の区切りは毎月1日08時UTCで月が変わると合計は0から数え直され上限は元に戻る(self):
        a = self.api
        a.state = {"monthLimit": {"month": "2026-12", "bytes": 120 * 1024**3}}
        a.month_points = [
            (datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc), 105 * 1024**3),
            (datetime(2027, 1, 1, 7, 30, tzinfo=timezone.utc), 10 * 1024**3),
        ]
        for at in (
            datetime(2027, 1, 1, 0, 0, tzinfo=timezone.utc),
            datetime(2027, 1, 1, 7, 59, 59, tzinfo=timezone.utc),
        ):
            a.now = at
            a.points = [(at, 0)]
            self.assertEqual(a.check(), 200)
            self.assertEqual(a.stops, 0)
        # 2027-01-01 08:00 UTC 以降は 2027-01 として 0 から数え直され、上限は 100GiB に戻る。
        a.now = datetime(2027, 1, 1, 8, 0, tzinfo=timezone.utc)
        a.points = [(a.now, 0)]
        self.assertEqual(a.check(), 200)
        self.assertEqual(a.stops, 0)
        a.month_points.append((a.now, MONTH_LIMIT + 1))
        self.assertEqual(a.check(), 200)
        self.assertEqual(a.stops, 1)
        self.assertEqual(a.state["monthLimit"], {"month": "2027-01", "bytes": 110 * 1024**3})

    def test_24時間の上限で停止したときは1か月の上限を上げない(self):
        a = self.api
        a.points = [(NOW, LIMIT + 1)]
        a.month_bytes_value = 10 * 1024**3
        self.assertEqual(a.check(), 200)
        self.assertEqual(a.stops, 1)
        self.assertNotIn("monthLimit", a.state)
        self.assertIn("直近 24 時間の送信量が", a.messages[0][1])

    def test_どちらかの合計を読めなくてももう片方が上限を超えていれば停止し1か月を読めなければ500とハートビートなし(self):
        # 24 時間を読めなくても 1 か月が超えていれば停止する。
        a = FakeApi()
        a.metrics_error = True
        a.month_bytes_value = MONTH_LIMIT + 1
        self.assertEqual(a.check(), 200)
        self.assertEqual((a.stops, a.pings), (1, 0))
        self.assertEqual(a.state["monthLimit"]["bytes"], 110 * 1024**3)

        # 1 か月を読めなくても 24 時間が超えていれば停止し、500 を返してハートビートを送らない。
        b = FakeApi()
        b.month_metrics_error = True
        b.points = [(NOW, LIMIT + 1)]
        self.assertEqual(b.check(), 500)
        self.assertEqual((b.stops, b.pings), (1, 0))

        # 1 か月を読めず 24 時間が上限以下なら 500 でハートビートを送らない。
        c = FakeApi()
        c.month_metrics_error = True
        c.points = [(NOW, 0)]
        self.assertEqual(c.check(), 500)
        self.assertEqual((c.stops, c.pings), (0, 0))

        # 停止の途中なら 1 か月を読めなくても記録を消さずに停止をやり直す。
        d = FakeApi()
        d.month_metrics_error = True
        d.points = [(NOW, 0)]
        d.state = {
            "pendingStop": {
                "at": utc(NOW),
                "bytes": MONTH_LIMIT + 1,
                "cause": "month",
                "limit": MONTH_LIMIT,
                "month": "2026-12",
            }
        }
        self.assertEqual(d.check(), 500)
        self.assertEqual((d.stops, d.pings), (1, 0))
        self.assertIn("1 か月の送信量が", d.messages[0][1])

    def test_causeのないpendingStopとunsentStopを読める(self):
        a = FakeApi()
        a.state = {"pendingStop": {"at": utc(NOW), "bytes": LIMIT + 1}}
        a.status = "TERMINATED"
        self.assertEqual(a.check(), 200)
        self.assertIn("直近 24 時間の送信量が 5GiB（上限 5GiB）", a.messages[0][1])

        b = FakeApi()
        b.state = {"unsentStop": {"at": utc(NOW), "bytes": LIMIT + 1}}
        b.points = [(NOW, 0)]
        self.assertEqual(b.check(), 200)
        self.assertNotIn("unsentStop", b.state)
        self.assertIn("直近 24 時間の送信量が 5GiB（上限 5GiB）", b.messages[0][1])

    def test_テスト設定では停止せずmonthLimitを変えない(self):
        a = self.api
        original = {"month": "2026-12", "bytes": 110 * 1024**3}
        a.state = {"monthLimit": dict(original)}
        a.points = [(NOW, 0)]
        a.month_bytes_value = 110 * 1024**3 + 1
        self.assertEqual(a.check(ENV | {"SIMULATE": "true"}), 200)
        self.assertEqual(a.stops, 0)
        self.assertEqual(a.state["monthLimit"], original)
        self.assertIn("1 か月の送信量が", a.messages[0][1])
        self.assertIn("テスト設定のため、prod の VM は止めていません。", a.messages[0][1])

    def test_1か月の通知全文が仕様と一致する(self):
        cfg = parse_env(ENV)
        simulate = parse_env(ENV | {"SIMULATE": "true", "MONTH_STOP_BYTES": "107374183"})
        normal = """<!channel> 🚨 *[egress-guard] 送信量が上限を超えたため、prod の VM を止めました*

1 か月の送信量が 101.2GiB（上限 100GiB）に達し、サイトが表示されなくなりました（ディスクのデータは残っています）。
再開した後の上限は 110GiB です（毎月 1 日 17:00 JST に数え直し、上限は 100GiB に戻ります）。
下のメモを AI に渡して原因を調べてから、<https://github.com/Satsuki-Labs/satsukiohta-portfolio/blob/main/infra/terraform/admin/README.md#送信量で-vm-が止まった後に再開する手順|再開の手順>に沿って手動で再開してください。

```
日時: 2026-12-28 22:15 JST
対象: example-prod / us-west1-b / example-web
送信量: 101.2GiB（1 か月 / 上限 100GiB）
結果: VM のみ停止済み（支払いアカウントからは切り離していない）
再開時: 上限は 110GiB（毎月 1 日 17:00 JST に数え直し、100GiB に戻る）
ログ確認: gcloud logging read 'resource.labels.service_name="egress-guard"' --project example-admin --freshness=1d
手順書: infra/terraform/admin/README.md「送信量で VM が止まった後に再開する手順」
```"""
        over = """<!channel> 🚨 *[egress-guard] 送信量が上限を超えたため、prod の VM を止めました*

1 か月の送信量が 121.3GiB（上限 120GiB）に達し、サイトが表示されなくなりました（ディスクのデータは残っています）。
再開した後の上限（120GiB）も超えているので、そのまま再開すると、もう一度停止します（毎月 1 日 17:00 JST に数え直し、上限は 100GiB に戻ります）。
下のメモを AI に渡して原因を調べてから、<https://github.com/Satsuki-Labs/satsukiohta-portfolio/blob/main/infra/terraform/admin/README.md#送信量で-vm-が止まった後に再開する手順|再開の手順>を確認してください。

```
日時: 2026-12-28 22:15 JST
対象: example-prod / us-west1-b / example-web
送信量: 121.3GiB（1 か月 / 上限 120GiB）
結果: VM のみ停止済み（支払いアカウントからは切り離していない）
再開時: 上限 120GiB を超えているので再停止する。再開するなら、手順書に沿って状態ファイルの monthLimit を先に書き換える（毎月 1 日 17:00 JST に数え直し、100GiB に戻る）
ログ確認: gcloud logging read 'resource.labels.service_name="egress-guard"' --project example-admin --freshness=1d
手順書: infra/terraform/admin/README.md「送信量で VM が止まった後に再開する手順」
```"""
        failed = """<!channel> 🚨 *[egress-guard] 送信量が上限を超えましたが、prod の VM の停止を確認できませんでした*

1 か月の送信量が 101.2GiB（上限 100GiB）に達しましたが、権限不足のため停止を確認できませんでした。
急いで Google Cloud の<https://console.cloud.google.com/compute/instances?project=example-prod|VM の画面>から `example-web` を手動で停止し、下のメモを AI に渡してください。

```
日時: 2026-12-28 22:15 JST
対象: example-prod / us-west1-b / example-web
送信量: 101.2GiB（1 か月 / 上限 100GiB）
結果: 停止を確認できず
理由: 権限不足（Forbidden）
再試行: 5 分ごとに停止を試みる
ログ確認: gcloud logging read 'resource.labels.service_name="egress-guard"' --project example-admin --freshness=1d
手順書: infra/terraform/admin/README.md「送信量で VM が止まった後に再開する手順」
```"""
        test = """<!channel> 🧪 *[egress-guard / テスト] 送信量の上限超過時の通知テスト*

1 か月の送信量が 0.2GiB に達し、テスト用の上限（0.1GiB）を超えました。
テスト設定のため、prod の VM は止めていません。"""

        size_normal = 1012 * 1024**3 // 10 + 1
        size_over = 1213 * 1024**3 // 10 + 1
        self.assertEqual(
            message(cfg, size_normal, NOW, cause="month", limit=MONTH_LIMIT, next_limit=110 * 1024**3),
            normal,
        )
        self.assertEqual(
            message(cfg, size_over, NOW, cause="month", limit=120 * 1024**3, next_limit=120 * 1024**3),
            over,
        )
        self.assertEqual(
            message(cfg, size_normal, NOW, "Forbidden", cause="month", limit=MONTH_LIMIT),
            failed,
        )
        self.assertEqual(message(simulate, 214748365, NOW, cause="month"), test)
        month_changed_text = message(
            cfg,
            size_over,
            NOW,
            cause="month",
            limit=120 * 1024**3,
            next_limit=MONTH_LIMIT,
            month_changed=True,
        )
        self.assertIn("再開した後の上限は 100GiB です", month_changed_text)
        self.assertNotIn("再停止する", month_changed_text)

    def test_両方の上限を超えたら1か月の上限で停止したものとして扱う(self):
        a = self.api
        a.points = [(NOW, LIMIT + 1)]
        a.month_bytes_value = MONTH_LIMIT + 1
        self.assertEqual(a.check(), 200)
        self.assertEqual(a.stops, 1)
        self.assertEqual(a.state["monthLimit"], {"month": "2026-12", "bytes": 110 * 1024**3})
        self.assertIn("1 か月の送信量が", a.messages[0][1])

    def test_手順書で120GiBより上げた上限はもう一度停止しても下がらない(self):
        a = self.api
        raised = 150 * 1024**3
        a.state = {"monthLimit": {"month": "2026-12", "bytes": raised}}
        a.points = [(NOW, 0)]
        a.month_bytes_value = raised + 1
        self.assertEqual(a.check(), 200)
        self.assertEqual(a.stops, 1)
        self.assertEqual(a.state["monthLimit"], {"month": "2026-12", "bytes": raised})

    def test_停止の途中に手動で引き上げた上限は状態の書き込みが競合しても下がらない(self):
        a = self.api
        raised = {"month": "2026-12", "bytes": 150 * 1024**3}
        a.points = [(NOW, 0)]
        a.month_bytes_value = MONTH_LIMIT + 1
        orig_sleep = a.sleep

        def sleep_and_raise_limit(seconds):
            orig_sleep(seconds)
            a.state["monthLimit"] = dict(raised)
            a.generation += 1

        a.sleep = sleep_and_raise_limit
        self.assertEqual(a.check(), 200)
        self.assertEqual(a.stops, 1)
        self.assertEqual(a.state["monthLimit"], raised)
        self.assertIn("countFrom", a.state)

    def test_前回の停止の記録を更新する書き込みが反映された後に失敗しても停止の通知を繰り返さない(self):
        # 世代の衝突の後の読み直しも失敗すると、書き込もうとした内容を次の保存まで持ち越す。
        for error, reread_fails in ((OSError, False), (StateConflictError, False), (StateConflictError, True)):
            for failing_write in (1, 2, 3):
                with self.subTest(error=error, reread_fails=reread_fails, failing_write=failing_write):
                    a = FakeApi()
                    a.points = [(NOW, LIMIT + 2)]
                    a.state = {"pendingStop": {"at": utc(NOW - timedelta(minutes=5)), "bytes": LIMIT + 1}}
                    orig_write, orig_read = a.write_state, a.read_state
                    writes = 0

                    def write_then_fail(state, generation):
                        nonlocal writes
                        writes += 1
                        result = orig_write(state, generation)
                        if writes == failing_write:
                            a.read_error = reread_fails
                            raise error
                        return result

                    def read_once_failing():
                        try:
                            return orig_read()
                        finally:
                            a.read_error = False

                    a.write_state, a.read_state = write_then_fail, read_once_failing
                    self.assertEqual(a.check(), 200)
                    self.assertEqual(a.state.keys(), {"countFrom"})
                    self.assertEqual(a.check(), 200)
                    self.assertEqual((a.stops, len(a.messages)), (1, 1))

    def test_前の月に上限を超え月が変わってから停止を確認したとき新しい月の上限は上がらない(self):
        a = self.api
        a.now = datetime(2027, 1, 1, 8, 5, tzinfo=timezone.utc)
        a.status = "TERMINATED"
        a.state = {
            "pendingStop": {
                "at": "2027-01-01T07:55:00Z",
                "bytes": 121 * 1024**3,
                "cause": "month",
                "limit": 120 * 1024**3,
                "month": "2026-12",
            }
        }
        a.month_bytes_value = 0
        self.assertEqual(a.check(), 200)
        self.assertNotIn("monthLimit", a.state)
        self.assertIn("1 か月の送信量が 121GiB（上限 120GiB）", a.messages[0][1])
        self.assertIn("再開した後の上限は 100GiB です", a.messages[0][1])
        self.assertNotIn("再停止する", a.messages[0][1])

    def test_停止を確認したときの合計が増えていれば増えた後の合計より大きい上限にする(self):
        a = self.api
        a.points = [(NOW, 0)]
        a.month_bytes_value = 101 * 1024**3
        orig_stop = a.stop_vm

        def stop_and_grow():
            orig_stop()
            a.month_bytes_value = 112 * 1024**3

        a.stop_vm = stop_and_grow
        self.assertEqual(a.check(), 200)
        self.assertEqual(a.state["monthLimit"], {"month": "2026-12", "bytes": 120 * 1024**3})
        self.assertIn("1 か月の送信量が 112GiB（上限 100GiB）", a.messages[0][1])
        self.assertIn("再開した後の上限は 120GiB です", a.messages[0][1])

    def test_month_bytesに渡す範囲は毎時0分から始まり1時間の倍数の長さになる(self):
        cases = (
            (datetime(2026, 12, 28, 13, 15, tzinfo=timezone.utc),
             datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc),
             datetime(2026, 12, 28, 14, 0, tzinfo=timezone.utc)),
            (datetime(2026, 12, 28, 13, 0, tzinfo=timezone.utc),
             datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc),
             datetime(2026, 12, 28, 14, 0, tzinfo=timezone.utc)),
            (datetime(2027, 1, 1, 7, 59, 59, tzinfo=timezone.utc),
             datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc),
             datetime(2027, 1, 1, 8, 0, tzinfo=timezone.utc)),
            (datetime(2027, 1, 1, 8, 0, tzinfo=timezone.utc),
             datetime(2027, 1, 1, 8, 0, tzinfo=timezone.utc),
             datetime(2027, 1, 1, 9, 0, tzinfo=timezone.utc)),
        )
        for now, expected_start, expected_end in cases:
            with self.subTest(now=now):
                a = FakeApi()
                a.now = now
                a.points = [(now, 0)]
                self.assertEqual(a.check(), 200)
                start, end = a.month_queries[-1]
                self.assertEqual((start, end), (expected_start, expected_end))
                self.assertEqual((start.minute, start.second, start.microsecond), (0, 0, 0))
                self.assertEqual((end.minute, end.second, end.microsecond), (0, 0, 0))
                self.assertGreater(end, start)
                self.assertEqual(int((end - start).total_seconds()) % 3600, 0)

    def test_設定した上限を下げて試した後に元に戻すと設定した上限で判定する(self):
        a = self.api
        a.points = [(NOW, 0)]
        lowered = 100 * 1024**2
        a.month_bytes_value = lowered + 1
        self.assertEqual(a.check(ENV | {"MONTH_STOP_BYTES": str(lowered)}), 200)
        self.assertEqual(a.stops, 1)
        self.assertLess(a.state["monthLimit"]["bytes"], MONTH_LIMIT)
        a.sleep(60)
        a.started, a.status = a.now, "RUNNING"
        a.month_bytes_value = MONTH_LIMIT
        self.assertEqual(a.check(), 200)
        self.assertEqual(a.stops, 1)
        a.month_bytes_value = MONTH_LIMIT + 1
        self.assertEqual(a.check(), 200)
        self.assertEqual(a.stops, 2)
