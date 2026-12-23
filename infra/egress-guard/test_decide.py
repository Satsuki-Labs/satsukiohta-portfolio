"""外部サービスを使わず、複数回の実行にまたがる停止と通知を確かめる。"""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest

from decide import StateConflictError, handle_request, message, parse_env, timestamp, utc

LIMIT = 5 * 1024**3
NOW = datetime(2026, 12, 28, 13, 15, tzinfo=timezone.utc)
ENV = {
    "PROD_PROJECT_ID": "example-prod",
    "ADMIN_PROJECT_ID": "example-admin",
    "VM_ZONE": "us-west1-b",
    "VM_NAME": "example-web",
    "CONFIG_BUCKET": "bucket-config",
    "STATE_BUCKET": "bucket-state",
    "STOP_BYTES": str(LIMIT),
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
