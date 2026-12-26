"""外部サービスを使わず、ハニーポットの検知・遮断・通知と Oracle 署名を確かめる。"""

import base64
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
import requests

from decide import StateConflictError, handle_request, timestamp, utc
from honeypot import (
    BYTES_METRIC,
    DROPS_METRIC,
    PACKETS_METRIC,
    cut_failed_message,
    cut_message,
    mb,
    parse_honeypot_config,
    run_honeypot,
    simulate_message,
    unreadable_message,
)
from oracle import OracleClient, public_key_pem_body, sign_request
from test_decide import ENV as BASE_ENV, FakeApi as BaseFakeApi, LIMIT as PROD_LIMIT, NOW

DROPS_LIMIT = 5
PACKETS_LIMIT = 20
BYTES_LIMIT = 2_500_000

SECRET_VALUES = {
    "client_id": "secret-client-id-xyz",
    "client_secret": "secret-client-pass-xyz",
    "audience": "secret-audience-xyz",
    "domain_url": "https://id-secret.example.invalid",
    "vnic_id": "example.vnic.secret1",
    "compartment_id": "example.compartment.secret2",
    "gateway_id": "example.internetgateway.secret3",
}


def sample_config(**overrides):
    cfg = {
        "oracle": {
            "region": "example-region-1",
            "domain_url": SECRET_VALUES["domain_url"] + "/",
            "client_id": SECRET_VALUES["client_id"],
            "client_secret": SECRET_VALUES["client_secret"],
            "audience": SECRET_VALUES["audience"],
        },
        "vnic_id": SECRET_VALUES["vnic_id"],
        "compartment_id": SECRET_VALUES["compartment_id"],
        "gateway_id": SECRET_VALUES["gateway_id"],
        "limits": {
            "drops_15m": DROPS_LIMIT,
            "packets_5m": PACKETS_LIMIT,
            "bytes_60m": BYTES_LIMIT,
        },
    }
    cfg.update(overrides)
    return cfg


def http_error(status: int, detail: str = ""):
    exc = requests.HTTPError(detail)
    exc.response = SimpleNamespace(status_code=status)
    return exc


class FakeOracle:
    def __init__(self, harness):
        self.h = harness

    def authenticate(self):
        self.h.auth_calls += 1
        if self.h.call_delay:
            self.h.sleep(self.h.call_delay)
        if self.h.auth_error:
            raise self.h.auth_error

    def get_gateway(self):
        self.h.get_gateway_calls += 1
        if self.h.call_delay:
            self.h.sleep(self.h.call_delay)
        if self.h.gateway_error:
            raise self.h.gateway_error
        if self.h.gateway_sequence:
            self.h.gateway_enabled = self.h.gateway_sequence.pop(0)
        return self.h.gateway_enabled

    def disable_gateway(self):
        self.h.disable_calls += 1
        if self.h.call_delay:
            self.h.sleep(self.h.call_delay)
        if self.h.disable_error:
            raise self.h.disable_error
        if self.h.disable_sets_disabled:
            self.h.gateway_enabled = False
        return self.h.gateway_enabled

    def metrics(self, name, start, end):
        self.h.metric_queries.append((name, start, end))
        if self.h.call_delay:
            self.h.sleep(self.h.call_delay)
        if name in self.h.metric_errors:
            raise self.h.metric_errors[name]
        return list(self.h.metrics_data.get(name, []))


class Harness(BaseFakeApi):
    """本番 VM とハニーポットの両方を通しで模擬する。"""

    def __init__(self):
        super().__init__()
        # 既定では本番 VM は上限以下にしておく。
        self.points = [(NOW, 0)]
        self.hp_config = sample_config()
        self.hp_state = {}
        self.hp_generation = 0
        self.hp_config_calls = 0
        self.hp_state_read_calls = 0
        self.hp_config_error = None
        self.hp_state_read_error = None
        self.hp_state_write_errors = 0
        self.auth_calls = 0
        self.get_gateway_calls = 0
        self.disable_calls = 0
        self.auth_error = None
        self.gateway_error = None
        self.disable_error = None
        self.disable_sets_disabled = True
        self.gateway_enabled = True
        self.gateway_sequence = []
        self.metric_errors = {}
        self.metric_queries = []
        self.call_delay = 0
        self.metrics_data = {
            DROPS_METRIC: [],
            PACKETS_METRIC: [(NOW - timedelta(minutes=1), 1)],
            BYTES_METRIC: [],
        }

    def read_hp_config(self):
        self.hp_config_calls += 1
        if self.hp_config_error:
            raise self.hp_config_error
        return deepcopy(self.hp_config)

    def read_hp_state(self):
        self.hp_state_read_calls += 1
        if self.hp_state_read_error:
            raise self.hp_state_read_error
        return deepcopy(self.hp_state), self.hp_generation

    def write_hp_state(self, state, generation):
        if self.hp_state_write_errors:
            self.hp_state_write_errors -= 1
            raise OSError("write")
        if generation != self.hp_generation:
            raise StateConflictError
        self.hp_state = deepcopy(state)
        self.hp_generation += 1
        return self.hp_generation

    def run_all(self, mode="on", env_overrides=None, honeypot_override=None):
        env = BASE_ENV | {"HONEYPOT_GUARD": mode}
        if env_overrides:
            env.update(env_overrides)
        if mode is None:
            env.pop("HONEYPOT_GUARD", None)

        def hp_runner(env_, check, deadline):
            return run_honeypot(
                env_.get("HONEYPOT_GUARD"),
                check.cfg.admin,
                read_state=lambda: self.read_hp_state(),
                write_state=lambda s, g: self.write_hp_state(s, g),
                read_config=lambda: self.read_hp_config(),
                oracle_factory=lambda cfg: FakeOracle(self),
                send=check.send,
                now=check.now,
                sleep=check.sleep,
                log=check.log,
                deadline=deadline,
            )

        return handle_request(
            env,
            lambda cfg: self,
            lambda: self.now,
            self.sleep,
            self.logs.append,
            honeypot=honeypot_override or hp_runner,
        )


class HoneypotTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness()

    def test_3つの条件はちょうどの値で遮断し1少なければ遮断しない(self):
        cases = (
            (DROPS_METRIC, DROPS_LIMIT, "拒否された外向きの通信"),
            (PACKETS_METRIC, PACKETS_LIMIT, "送信パケット数"),
            (BYTES_METRIC, BYTES_LIMIT, "送信バイト数"),
        )
        for metric, limit, label in cases:
            with self.subTest(metric=metric):
                h = Harness()
                h.metrics_data[metric] = [(NOW - timedelta(minutes=1), limit - 1)]
                self.assertEqual(h.run_all(), 200)
                self.assertEqual(h.disable_calls, 0)
                self.assertEqual(h.messages, [])
                self.assertEqual(h.pings, 1)

                h.metrics_data[metric] = [(NOW - timedelta(minutes=1), limit)]
                self.assertEqual(h.run_all(), 200)
                self.assertEqual(h.disable_calls, 1)
                self.assertFalse(h.gateway_enabled)
                self.assertEqual(len(h.messages), 1)
                self.assertIn(label, h.messages[0][1])

        # 複数条件を同時に満たしたときは、拒否通信 → パケット数 → バイト数の順で 1 つ目を書く。
        h = Harness()
        h.metrics_data = {
            DROPS_METRIC: [(NOW - timedelta(minutes=1), DROPS_LIMIT)],
            PACKETS_METRIC: [(NOW - timedelta(minutes=1), PACKETS_LIMIT)],
            BYTES_METRIC: [(NOW - timedelta(minutes=1), BYTES_LIMIT)],
        }
        self.assertEqual(h.run_all(), 200)
        self.assertIn("拒否された外向きの通信", h.messages[0][1])

    def test_ゲートウェイが無効になったことを確かめるまで遮断したを送らず確かめたら1回だけ送る(self):
        h = self.h
        h.metrics_data[DROPS_METRIC] = [(NOW - timedelta(minutes=1), DROPS_LIMIT)]
        h.disable_sets_disabled = False
        # 最初の確認(True) → 遮断後の確認 1回目(True)、2回目(True)、3回目(False)
        h.gateway_sequence = [True, True, True, False]
        self.assertEqual(h.run_all(), 200)
        self.assertEqual(h.disable_calls, 1)
        self.assertEqual(len(h.messages), 1)
        self.assertIn("ハニーポットをインターネットから遮断しました", h.messages[0][1])
        self.assertEqual(h.now, NOW + timedelta(seconds=10))
        # 次の実行では無効のままなので再送しない。
        self.assertEqual(h.run_all(), 200)
        self.assertEqual(len(h.messages), 1)

        # 3 回読み直しても有効なままなら「遮断した」を送らず StillEnabled で 500 を返す。
        h2 = Harness()
        h2.metrics_data[DROPS_METRIC] = [(NOW - timedelta(minutes=1), DROPS_LIMIT)]
        h2.disable_sets_disabled = False
        h2.gateway_sequence = [True, True, True, True, True]
        self.assertEqual(h2.run_all(), 500)
        self.assertEqual(len(h2.messages), 1)
        self.assertIn("StillEnabled", h2.messages[0][1])
        self.assertNotIn("インターネットから遮断しました", h2.messages[0][1])
        self.assertEqual(h2.now, NOW + timedelta(seconds=15))

    def test_再開直後は再開前の値で遮断せず手動遮断後も同じで再開後に条件を満たせば再遮断する(self):
        # 自動遮断後の再開
        h = self.h
        h.metrics_data[DROPS_METRIC] = [(NOW - timedelta(minutes=1), DROPS_LIMIT)]
        self.assertEqual(h.run_all(), 200)
        self.assertEqual(h.disable_calls, 1)

        h.sleep(300)
        h.gateway_enabled = True
        # 再開検知時刻ちょうどと、その前の値は数えない。
        h.metrics_data[DROPS_METRIC].append((h.now, DROPS_LIMIT))
        h.metrics_data[PACKETS_METRIC] = [(h.now, 1)]
        self.assertEqual(h.run_all(), 200)
        self.assertEqual(h.disable_calls, 1)
        self.assertIn("countFrom", h.hp_state)
        self.assertNotIn("gatewayDisabled", h.hp_state)

        # countFrom の 1 分後以降の値で条件を満たせば再遮断する。
        restarted_at = h.now
        h.sleep(300)
        h.metrics_data[DROPS_METRIC].append((restarted_at + timedelta(minutes=1), DROPS_LIMIT))
        h.metrics_data[PACKETS_METRIC].append((h.now, 1))
        self.assertEqual(h.run_all(), 200)
        self.assertEqual(h.disable_calls, 2)
        self.assertEqual(len(h.messages), 2)

        # 手動遮断後の再開も同じ
        m = Harness()
        m.gateway_enabled = False
        m.metrics_data[DROPS_METRIC] = [(NOW - timedelta(minutes=1), DROPS_LIMIT)]
        self.assertEqual(m.run_all(), 200)
        self.assertTrue(m.hp_state.get("gatewayDisabled"))
        m.sleep(300)
        m.gateway_enabled = True
        m.metrics_data[PACKETS_METRIC] = [(m.now, 1)]
        self.assertEqual(m.run_all(), 200)
        self.assertEqual(m.disable_calls, 0)
        restarted_manual = m.now
        m.sleep(300)
        m.metrics_data[DROPS_METRIC].append((restarted_manual + timedelta(minutes=1), DROPS_LIMIT))
        m.metrics_data[PACKETS_METRIC].append((m.now, 1))
        self.assertEqual(m.run_all(), 200)
        self.assertEqual(m.disable_calls, 1)

    def test_人が無効にしたゲートウェイには何もせず通知もしない(self):
        h = self.h
        h.gateway_enabled = False
        h.metrics_data[DROPS_METRIC] = [(NOW - timedelta(minutes=1), DROPS_LIMIT)]
        self.assertEqual(h.run_all(), 200)
        self.assertEqual(h.disable_calls, 0)
        self.assertEqual(h.metric_queries, [])
        self.assertEqual(h.messages, [])
        self.assertEqual(h.pings, 1)

    def test_遮断の要求に失敗したら500を返して知らせ同じ理由は6時間送らず理由が変われば送り次回やり直す(self):
        h = self.h
        h.metrics_data[DROPS_METRIC] = [(NOW - timedelta(minutes=1), DROPS_LIMIT)]
        schedule = (
            (0, 403, 1),
            (300, 403, 1),
            (301, 404, 2),
            (301 + 21599, 404, 2),
            (301 + 21600, 404, 3),
        )
        for seconds, status, expected_count in schedule:
            h.now = NOW + timedelta(seconds=seconds)
            h.points = [(h.now, 0)]
            h.disable_error = http_error(status)
            self.assertEqual(h.run_all(), 500)
            self.assertEqual(len(h.messages), expected_count)
        self.assertEqual(h.disable_calls, 5)
        self.assertEqual(h.pings, 5)
        self.assertIn("Forbidden", h.messages[0][1])
        self.assertIn("NotFound", h.messages[1][1])

        # 次の実行で遮断が成功すれば完了し、失敗の記録も消える。
        h.now = NOW + timedelta(seconds=301 + 21600 + 300)
        h.points = [(h.now, 0)]
        h.disable_error = None
        self.assertEqual(h.run_all(), 200)
        self.assertEqual(h.disable_calls, 6)
        self.assertNotIn("pendingCut", h.hp_state)
        self.assertNotIn("lastFailureNotification", h.hp_state)
        self.assertIn("インターネットから遮断しました", h.messages[-1][1])

    def test_前の実行が確認の前に終わっても次の実行が遮断を完了させるか完了を記録する(self):
        # ケース 1: ゲートウェイがまだ有効 → 計測値を読まずに遮断をやり直して完了する
        a = Harness()
        a.hp_state = {
            "pendingCut": {"at": utc(NOW - timedelta(minutes=5)), "cause": DROPS_METRIC, "value": DROPS_LIMIT}
        }
        a.gateway_enabled = True
        self.assertEqual(a.run_all(), 200)
        self.assertEqual(a.metric_queries, [])
        self.assertEqual(a.disable_calls, 1)
        self.assertNotIn("pendingCut", a.hp_state)
        self.assertTrue(a.hp_state.get("gatewayDisabled"))
        self.assertIn("インターネットから遮断しました", a.messages[0][1])

        # ケース 2: ゲートウェイがすでに無効 → 遮断を呼ばずに完了を記録して通知する
        b = Harness()
        b.hp_state = {
            "pendingCut": {"at": utc(NOW - timedelta(minutes=5)), "cause": DROPS_METRIC, "value": DROPS_LIMIT}
        }
        b.gateway_enabled = False
        self.assertEqual(b.run_all(), 200)
        self.assertEqual(b.disable_calls, 0)
        self.assertNotIn("pendingCut", b.hp_state)
        self.assertTrue(b.hp_state.get("gatewayDisabled"))
        self.assertIn("インターネットから遮断しました", b.messages[0][1])

        # ケース 3: pendingCut があるのにゲートウェイを読めない → 遮断確認失敗として 500 を返し「確認できていない」は送らない
        c = Harness()
        c.hp_state = {
            "pendingCut": {"at": utc(NOW - timedelta(minutes=5)), "cause": DROPS_METRIC, "value": DROPS_LIMIT}
        }
        c.gateway_error = http_error(403)
        self.assertEqual(c.run_all(), 500)
        self.assertEqual(len(c.messages), 1)
        self.assertIn("遮断を確認できませんでした", c.messages[0][1])
        self.assertNotIn("15 分以上確認できていません", c.messages[0][1])

    def test_遮断したをSlackに送れなければハートビートを送らず次回に送り直し再開後でも送り直す(self):
        # 無効のまま次回に送り直す
        a = Harness()
        a.metrics_data[DROPS_METRIC] = [(NOW - timedelta(minutes=1), DROPS_LIMIT)]
        a.slack_error = True
        self.assertEqual(a.run_all(), 200)
        self.assertIn("unsentCut", a.hp_state)
        self.assertEqual(a.pings, 0)
        a.slack_error = False
        a.sleep(300)
        a.points = [(a.now, 0)]
        self.assertEqual(a.run_all(), 200)
        self.assertNotIn("unsentCut", a.hp_state)
        self.assertEqual(len(a.messages), 1)
        self.assertIn("22:15 JST", a.messages[0][1])
        self.assertEqual(a.pings, 1)

        # 次回の前にゲートウェイが再開されていても送り直す
        b = Harness()
        b.metrics_data[DROPS_METRIC] = [(NOW - timedelta(minutes=1), DROPS_LIMIT)]
        b.slack_error = True
        self.assertEqual(b.run_all(), 200)
        self.assertIn("unsentCut", b.hp_state)
        self.assertEqual(b.pings, 0)
        b.slack_error = False
        b.sleep(300)
        b.gateway_enabled = True
        b.points = [(b.now, 0)]
        b.metrics_data[PACKETS_METRIC] = [(b.now, 1)]
        self.assertEqual(b.run_all(), 200)
        self.assertNotIn("unsentCut", b.hp_state)
        self.assertEqual(len(b.messages), 1)
        self.assertIn("インターネットから遮断しました", b.messages[0][1])
        self.assertEqual(b.pings, 1)

    def test_読めない状態が15分続いたら知らせ6時間は送り直さず復旧後の別の失敗は6時間未満でも知らせる(self):
        cases = (
            ("config", "設定ファイル", lambda h: setattr(h, "hp_config_error", OSError("cfg"))),
            ("auth", "Oracle Cloud の認証", lambda h: setattr(h, "auth_error", http_error(401))),
            ("gateway", "インターネットゲートウェイの状態", lambda h: setattr(h, "gateway_error", http_error(503))),
            ("metrics", "計測値", lambda h: h.metric_errors.__setitem__(PACKETS_METRIC, http_error(503))),
            ("stale_packets", "計測値", lambda h: h.metrics_data.__setitem__(PACKETS_METRIC, [])),
        )
        for name, label, break_fn in cases:
            with self.subTest(target=name):
                h = Harness()
                break_fn(h)
                # 開始時は通知しない
                self.assertEqual(h.run_all(), 200)
                self.assertEqual(h.disable_calls, 0)
                self.assertEqual(h.messages, [])
                self.assertEqual(h.pings, 1)
                # 14 分 59 秒では通知しない
                h.now = NOW + timedelta(minutes=14, seconds=59)
                h.points = [(h.now, 0)]
                self.assertEqual(h.run_all(), 200)
                self.assertEqual(h.messages, [])
                # 15 分で通知する
                h.now = NOW + timedelta(minutes=15)
                h.points = [(h.now, 0)]
                self.assertEqual(h.run_all(), 200)
                self.assertEqual(len(h.messages), 1)
                self.assertIn(f"読めなかったもの: {label}", h.messages[0][1])
                # 6 時間未満は再送しない
                h.now = NOW + timedelta(minutes=15) + timedelta(hours=6) - timedelta(seconds=1)
                h.points = [(h.now, 0)]
                self.assertEqual(h.run_all(), 200)
                self.assertEqual(len(h.messages), 1)
                # 6 時間たったら再送する
                h.now = NOW + timedelta(minutes=15) + timedelta(hours=6)
                h.points = [(h.now, 0)]
                self.assertEqual(h.run_all(), 200)
                self.assertEqual(len(h.messages), 2)

        # 読めるようになった後の別の失敗は、6 時間たっていなくても 15 分続いたら知らせる。
        h = Harness()
        h.hp_config_error = OSError("cfg")
        h.run_all()
        h.now = NOW + timedelta(minutes=15)
        h.points = [(h.now, 0)]
        h.run_all()
        self.assertEqual(len(h.messages), 1)
        # 復旧
        h.hp_config_error = None
        h.now = NOW + timedelta(minutes=30)
        h.points = [(h.now, 0)]
        h.metrics_data[PACKETS_METRIC] = [(h.now, 1)]
        h.run_all()
        self.assertNotIn("failingSince", h.hp_state)
        self.assertNotIn("lastUnreadableNotification", h.hp_state)
        # 別の失敗（ゲートウェイ）が 15 分続く（前回の通知からまだ 1 時間未満）
        h.gateway_error = http_error(503)
        h.now = NOW + timedelta(minutes=35)
        h.points = [(h.now, 0)]
        h.run_all()
        h.now = NOW + timedelta(minutes=50)
        h.points = [(h.now, 0)]
        h.run_all()
        self.assertEqual(len(h.messages), 2)
        self.assertIn("インターネットゲートウェイの状態", h.messages[1][1])

        # 設定ファイルの形が不正なときも「設定ファイルを読めない」として扱う。
        invalid_configs = [
            sample_config(limits={"drops_15m": True, "packets_5m": 1, "bytes_60m": 1}),
            sample_config(limits={"drops_15m": 1.5, "packets_5m": 1, "bytes_60m": 1}),
            sample_config(limits={"drops_15m": 0, "packets_5m": 1, "bytes_60m": 1}),
            sample_config(limits={"drops_15m": 1, "packets_5m": 1}),
        ]
        bad_http = sample_config()
        bad_http["oracle"]["domain_url"] = "http://id-secret.example.invalid"
        bad_region = sample_config()
        bad_region["oracle"]["region"] = "Example_Region"
        invalid_configs.extend([bad_http, bad_region])
        for bad in invalid_configs:
            with self.assertRaises(ValueError):
                parse_honeypot_config(bad)

    def test_直近15分の値がなくても読めた分が条件を満たせば遮断する(self):
        h = self.h
        h.metrics_data = {
            DROPS_METRIC: [],
            PACKETS_METRIC: [(NOW - timedelta(minutes=30), PACKETS_LIMIT)],
            BYTES_METRIC: [],
        }
        self.assertEqual(h.run_all(), 200)
        self.assertEqual(h.disable_calls, 1)
        self.assertIn("インターネットから遮断しました", h.messages[0][1])

        # 一部の計測値の API が失敗しても、読めた分が条件を満たせば遮断する。
        h2 = Harness()
        h2.metric_errors[DROPS_METRIC] = http_error(503)
        h2.metrics_data[BYTES_METRIC] = [(NOW - timedelta(minutes=20), BYTES_LIMIT)]
        self.assertEqual(h2.run_all(), 200)
        self.assertEqual(h2.disable_calls, 1)

    def test_状態ファイルを読めなくても条件を満たせば遮断しハートビートを送らない(self):
        h = self.h
        h.hp_state_read_error = OSError("state")
        h.metrics_data[DROPS_METRIC] = [(NOW - timedelta(minutes=1), DROPS_LIMIT)]
        self.assertEqual(h.run_all(), 200)
        self.assertEqual(h.disable_calls, 1)
        self.assertEqual(len(h.messages), 1)
        self.assertEqual(h.pings, 0)

    def test_simulateでは遮断せず6時間に1回まで通知しpendingCutとunsentCutを変えず無効でも計測値を読む(self):
        h = self.h
        original_pending = {"at": utc(NOW), "cause": DROPS_METRIC, "value": DROPS_LIMIT}
        original_unsent = {"at": utc(NOW), "cause": PACKETS_METRIC, "value": PACKETS_LIMIT}
        h.hp_state = {
            "pendingCut": deepcopy(original_pending),
            "unsentCut": deepcopy(original_unsent),
        }
        h.metrics_data[DROPS_METRIC] = [(NOW - timedelta(minutes=1), DROPS_LIMIT)]

        for seconds, expected_count in ((0, 1), (21599, 1), (21600, 2)):
            h.now = NOW + timedelta(seconds=seconds)
            h.points = [(h.now, 0)]
            h.metrics_data[DROPS_METRIC] = [(h.now - timedelta(minutes=1), DROPS_LIMIT)]
            h.metrics_data[PACKETS_METRIC] = [(h.now - timedelta(minutes=1), 1)]
            self.assertEqual(h.run_all(mode="simulate"), 200)
            self.assertEqual(len(h.messages), expected_count)
            self.assertIn("テスト設定（simulate）", h.messages[-1][1])
        self.assertEqual(h.disable_calls, 0)
        self.assertEqual(h.hp_state["pendingCut"], original_pending)
        self.assertEqual(h.hp_state["unsentCut"], original_unsent)

        # ゲートウェイが無効でも計測値を読み、通知はしない。計測値失敗時は failingSince を消さない。
        d = Harness()
        d.gateway_enabled = False
        d.hp_state = {"failingSince": utc(NOW - timedelta(minutes=30))}
        d.metrics_data[DROPS_METRIC] = [(NOW - timedelta(minutes=1), DROPS_LIMIT)]
        d.metric_errors[BYTES_METRIC] = http_error(503)
        self.assertEqual(d.run_all(mode="simulate"), 200)
        self.assertEqual(len(d.metric_queries), 3)
        self.assertEqual(d.messages, [])
        self.assertIn("failingSince", d.hp_state)
        self.assertTrue(d.hp_state.get("gatewayDisabled"))

    def test_offではOracleにも設定ファイルにもアクセスしない(self):
        h = self.h
        self.assertEqual(h.run_all(mode="off"), 200)
        self.assertEqual(h.hp_config_calls, 0)
        self.assertEqual(h.hp_state_read_calls, 0)
        self.assertEqual(h.auth_calls, 0)
        self.assertEqual(h.get_gateway_calls, 0)
        self.assertEqual(h.pings, 1)

        # 欠けているか不正な値なら、本番 VM の確認は行い、ハニーポットは行わずハートビートを送らない。
        for bad_mode in (None, "", "invalid"):
            with self.subTest(mode=bad_mode):
                b = Harness()
                b.points = [(NOW, PROD_LIMIT + 1)]
                self.assertEqual(b.run_all(mode=bad_mode), 200)
                self.assertEqual(b.stops, 1)
                self.assertEqual(b.hp_config_calls, 0)
                self.assertEqual(b.auth_calls, 0)
                self.assertEqual(b.pings, 0)
                self.assertTrue(any("invalid_honeypot_guard" in line for line in b.logs))

    def test_ハニーポットの確認で想定していない例外が起きても本番VMの停止とHTTP応答は変わらずハートビートを送らない(self):
        def boom(env, check, deadline):
            raise RuntimeError(SECRET_VALUES["client_secret"])

        h = self.h
        h.points = [(NOW, PROD_LIMIT + 1)]
        self.assertEqual(h.run_all(honeypot_override=boom), 200)
        self.assertEqual(h.stops, 1)
        self.assertEqual(h.pings, 0)
        self.assertFalse(any(SECRET_VALUES["client_secret"] in line for line in h.logs))

        # 本番側が 500 のときも 500 のまま変わらない。
        h2 = Harness()
        h2.metrics_error = True
        self.assertEqual(h2.run_all(honeypot_override=boom), 500)
        self.assertEqual(h2.pings, 0)

    def test_本番VMの確認に200秒以上かかったらハニーポットを確認せず遅いAPIでも制限時間前に保存と通知を終える(self):
        # 本番 VM の確認に 200 秒かかった場合
        slow_prod = Harness()
        orig_get_vm = slow_prod.get_vm

        def slow_vm():
            slow_prod.sleep(200)
            return orig_get_vm()

        slow_prod.get_vm = slow_vm
        self.assertEqual(slow_prod.run_all(), 200)
        self.assertEqual(slow_prod.hp_config_calls, 0)
        self.assertEqual(slow_prod.auth_calls, 0)
        self.assertEqual(slow_prod.hp_generation, 0)
        self.assertEqual(slow_prod.pings, 1)

        # 本番 VM は 190 秒で終わり、Oracle の API 応答が遅くて 250 秒を超えた場合
        slow_oci = Harness()
        orig_get_vm2 = slow_oci.get_vm

        def vm_190s():
            slow_oci.sleep(190)
            return orig_get_vm2()

        slow_oci.get_vm = vm_190s
        slow_oci.hp_state = {
            "pendingCut": {"at": utc(NOW - timedelta(minutes=5)), "cause": DROPS_METRIC, "value": DROPS_LIMIT}
        }
        # authenticate に 65 秒かかり、255 秒に達するため次の get_gateway は新しく始めない。
        slow_oci.call_delay = 65
        self.assertEqual(slow_oci.run_all(), 500)
        self.assertEqual(slow_oci.auth_calls, 1)
        self.assertEqual(slow_oci.get_gateway_calls, 0)
        self.assertLess((slow_oci.now - NOW).total_seconds(), 300)
        self.assertEqual(len(slow_oci.messages), 1)
        self.assertIn("Timeout", slow_oci.messages[0][1])
        self.assertIn("lastFailureNotification", slow_oci.hp_state)

    def test_ログと応答と通知に設定ファイルのシークレットとOCIDとURLが出ない(self):
        # 遮断成功、遮断失敗（例外本文に秘密情報を含む）、読めない通知、simulate のすべてを調べる。
        scenarios = []

        a = Harness()
        a.metrics_data[DROPS_METRIC] = [(NOW - timedelta(minutes=1), DROPS_LIMIT)]
        scenarios.append((a, a.run_all()))

        b = Harness()
        b.metrics_data[DROPS_METRIC] = [(NOW - timedelta(minutes=1), DROPS_LIMIT)]
        b.disable_error = http_error(403, " ".join(SECRET_VALUES.values()))
        scenarios.append((b, b.run_all()))

        c = Harness()
        c.auth_error = RuntimeError(" ".join(SECRET_VALUES.values()))
        c.hp_state = {"failingSince": utc(NOW - timedelta(minutes=20))}
        scenarios.append((c, c.run_all()))

        d = Harness()
        d.metrics_data[BYTES_METRIC] = [(NOW - timedelta(minutes=1), BYTES_LIMIT)]
        scenarios.append((d, d.run_all(mode="simulate")))

        for h, code in scenarios:
            texts = list(h.logs) + [m for _, m in h.messages] + [str(code)]
            joined = "\n".join(texts)
            for key, secret in SECRET_VALUES.items():
                self.assertNotIn(secret, joined, msg=f"{key} leaked")

    def test_文面が仕様と一致する(self):
        admin = "example-admin"
        at = NOW
        since = NOW - timedelta(minutes=20)

        cut_expected = """<!channel> 🚨 *[egress-guard] ハニーポットをインターネットから遮断しました*

直近 15 分で、拒否された外向きの通信が 15 件ありました。インターネットゲートウェイを無効にし、ハニーポットをインターネットから遮断しました（VM は動いたままです）。
急ぐ必要はありません。下のメモを AI に渡して原因を調べ、再開するかを決めてください（手順書: `infra/kill-switch/honeypot.md`）。

```
日時: 2026-12-28 22:15 JST
対象: ハニーポット（Oracle Cloud）
検知: 拒否された外向きの通信 15 件（直近 15 分）
結果: インターネットゲートウェイを無効化済み（VM は稼働中）
再開時: 再開した後の値だけで判定する
ログ確認: gcloud logging read 'resource.labels.service_name="egress-guard"' --project example-admin --freshness=1d
手順書: infra/kill-switch/honeypot.md
```"""
        self.assertEqual(cut_message(admin, DROPS_METRIC, 15, at), cut_expected)

        # パケット数（3 桁カンマ）とバイト数（MB 切り捨て・.0 省略）の条件文
        pkt_msg = cut_message(admin, PACKETS_METRIC, 12345, at)
        self.assertIn("直近 60 分のうちの 5 分間で、送信パケット数が 12,345 に達しました。", pkt_msg)
        self.assertIn("検知: 送信パケット数 12,345（直近 60 分のうちの 5 分間）", pkt_msg)

        bytes_msg = cut_message(admin, BYTES_METRIC, 12_399_999, at)
        self.assertIn("直近 60 分で、送信バイト数が 12.3MB に達しました。", bytes_msg)
        self.assertIn("検知: 送信バイト数 12.3MB（直近 60 分）", bytes_msg)
        self.assertEqual(mb(12_000_000), "12MB")

        failed_expected = """<!channel> 🚨 *[egress-guard] ハニーポットの遮断を確認できませんでした*

直近 15 分で、拒否された外向きの通信が 15 件ありました。権限不足のため、遮断を確認できませんでした。
急いで手順書（`infra/kill-switch/honeypot.md`）に沿って手動で遮断し、下のメモを AI に渡してください。

```
日時: 2026-12-28 22:15 JST
対象: ハニーポット（Oracle Cloud）
検知: 拒否された外向きの通信 15 件（直近 15 分）
結果: 遮断を確認できず
理由: 権限不足（Forbidden）
再試行: 5 分ごとに遮断を試みる
ログ確認: gcloud logging read 'resource.labels.service_name="egress-guard"' --project example-admin --freshness=1d
手順書: infra/kill-switch/honeypot.md
```"""
        self.assertEqual(cut_failed_message(admin, DROPS_METRIC, 15, at, "Forbidden"), failed_expected)

        reasons = {
            ("Forbidden",): ("権限不足のため、遮断を確認できませんでした。", "権限不足"),
            ("Unauthenticated",): ("認証に失敗したため、遮断を確認できませんでした。", "認証失敗"),
            ("NotFound",): (
                "権限がないか、対象のインターネットゲートウェイが見つからないため、遮断を確認できませんでした。",
                "権限不足、または対象のインターネットゲートウェイが見つからない",
            ),
            ("ReadTimeout", "ConnectTimeout", "Timeout"): (
                "Oracle Cloud からの応答がタイムアウトしたため、遮断を確認できませんでした。",
                "Oracle Cloud からの応答がタイムアウト",
            ),
            ("ServiceUnavailable", "ConnectionError", "TooManyRequests"): (
                "Oracle Cloud 側の一時的なエラーのため、遮断を確認できませんでした。",
                "Oracle Cloud 側の一時的なエラー",
            ),
            ("StillEnabled",): (
                "無効にする要求の後も、インターネットゲートウェイが有効なままです。",
                "要求の後もインターネットゲートウェイが有効なまま",
            ),
            ("HTTP400", "ValueError"): (
                "予期しないエラーのため、遮断を確認できませんでした。",
                "予期しないエラー",
            ),
        }
        for names, (sentence, label) in reasons.items():
            for reason in names:
                with self.subTest(reason=reason):
                    expected = failed_expected.replace(
                        "権限不足のため、遮断を確認できませんでした。", sentence
                    ).replace("権限不足（Forbidden）", f"{label}（{reason}）")
                    self.assertEqual(cut_failed_message(admin, DROPS_METRIC, 15, at, reason), expected)

        unreadable_expected = """<!channel> ⚠️ *[egress-guard] ハニーポットの状態を 15 分以上確認できていません*

15 分以上、計測値を読めていません。この間は異常があっても自動では遮断できません（Oracle Cloud のアラームは別に動いています）。
下のメモを AI に渡して原因を調べてください。

```
日時: 2026-12-28 22:15 JST
対象: ハニーポット（Oracle Cloud）
状況: 15 分以上確認できていない（開始: 2026-12-28 21:55 JST）
読めなかったもの: 計測値
影響: 異常があっても自動遮断できない（Oracle Cloud のアラームは別に稼働中）
ログ確認: gcloud logging read 'resource.labels.service_name="egress-guard"' --project example-admin --freshness=1d
手順書: infra/kill-switch/honeypot.md
```"""
        self.assertEqual(unreadable_message(admin, "metrics", at, since), unreadable_expected)

        targets = (
            ("config", "15 分以上、設定ファイルを読めていません。", "設定ファイル"),
            ("auth", "15 分以上、Oracle Cloud の認証に失敗しています。", "Oracle Cloud の認証"),
            (
                "gateway",
                "15 分以上、インターネットゲートウェイの状態を確認できていません。",
                "インターネットゲートウェイの状態",
            ),
            ("metrics", "15 分以上、計測値を読めていません。", "計測値"),
        )
        for target, lead, label in targets:
            with self.subTest(target=target):
                expected = unreadable_expected.replace(
                    "15 分以上、計測値を読めていません。", lead
                ).replace("読めなかったもの: 計測値", f"読めなかったもの: {label}")
                self.assertEqual(unreadable_message(admin, target, at, since), expected)

        simulate_expected = """<!channel> 🧪 *[egress-guard / テスト] ハニーポットの自動遮断テスト*

直近 15 分で、拒否された外向きの通信が 15 件ありました。
テスト設定（simulate）のため、ハニーポットは遮断していません。"""
        self.assertEqual(simulate_message(DROPS_METRIC, 15), simulate_expected)

    def test_5分間の合計は1分ごとの値を5つまでしか足さず計測値が欠けていても同じ(self):
        # 6 分連続で各 4 パケット → 5 分間の最大は 20（6 つ足すと 24）。上限を 21 にして遮断しないことを確かめる。
        h = self.h
        h.hp_config["limits"]["packets_5m"] = 21
        h.metrics_data[PACKETS_METRIC] = [
            (NOW - timedelta(minutes=m), 4) for m in range(6)
        ]
        self.assertEqual(h.run_all(), 200)
        self.assertEqual(h.disable_calls, 0)
        self.assertTrue(any("packets5m=20 " in line for line in h.logs))

        # 途中の 1 分が欠けているときは、5 分間の枠に入る 4 点（16）だけを足し、6 分前の点は足さない。
        h2 = Harness()
        h2.hp_config["limits"]["packets_5m"] = 20
        h2.metrics_data[PACKETS_METRIC] = [
            (NOW - timedelta(minutes=m), 4) for m in (0, 1, 3, 4, 5)
        ]
        self.assertEqual(h2.run_all(), 200)
        self.assertEqual(h2.disable_calls, 0)
        self.assertTrue(any("packets5m=16 " in line for line in h2.logs))

        # 同じ時刻の点が複数あるときは足し合わせる。
        h3 = Harness()
        h3.hp_config["limits"]["packets_5m"] = 20
        h3.metrics_data[PACKETS_METRIC] = [
            (NOW - timedelta(minutes=1), 10),
            (NOW - timedelta(minutes=1), 10),
        ]
        self.assertEqual(h3.run_all(), 200)
        self.assertEqual(h3.disable_calls, 1)

    def test_状態ファイルの世代が衝突してもほかの変更を消さずに保存する(self):
        h = self.h
        other = utc(NOW - timedelta(minutes=10))
        orig_read = h.read_hp_state

        def read_and_bump():
            result = orig_read()
            h.read_hp_state = orig_read
            h.hp_state["lastSimulateNotification"] = other
            h.hp_generation += 1
            return result

        h.read_hp_state = read_and_bump
        h.gateway_enabled = False
        self.assertEqual(h.run_all(), 200)
        self.assertEqual(h.hp_state["lastSimulateNotification"], other)
        self.assertTrue(h.hp_state["gatewayDisabled"])

    def test_状態の書き込みが反映された後に失敗しても遮断と通知を繰り返さない(self):
        old = {"at": utc(NOW - timedelta(hours=1)), "cause": DROPS_METRIC, "value": 1}
        states = (
            {},
            {"pendingCut": old},
            {"pendingCut": old, "unsentCut": old},
            {"unsentCut": old, "countFrom": utc(NOW - timedelta(minutes=30))},
        )
        # Cloud Storage のライブラリが再試行すると、反映された書き込みが世代の衝突になる。
        for state in states:
            for error in (OSError, StateConflictError):
                for failing_write in (1, 2):
                    with self.subTest(state=state, error=error, failing_write=failing_write):
                        h = Harness()
                        h.hp_state = deepcopy(state)
                        h.metrics_data[DROPS_METRIC] = [(NOW - timedelta(minutes=1), DROPS_LIMIT)]
                        orig_write = h.write_hp_state
                        writes = 0

                        def write_then_fail(state_, generation):
                            nonlocal writes
                            writes += 1
                            result = orig_write(state_, generation)
                            if writes == failing_write:
                                raise error
                            return result

                        h.write_hp_state = write_then_fail
                        self.assertEqual(h.run_all(), 200)
                        self.assertEqual(h.hp_state.keys() - {"countFrom"}, {"gatewayDisabled"})
                        sent = len(h.messages)
                        h.sleep(300)
                        h.points = [(h.now, 0)]
                        h.gateway_enabled = True
                        h.metrics_data = {PACKETS_METRIC: [(h.now, 1)]}
                        self.assertEqual(h.run_all(), 200)
                        self.assertEqual(h.disable_calls, 1)
                        self.assertEqual(len(h.messages), sent)


class OracleClientTest(unittest.TestCase):
    def test_GETとPOSTの署名形式が仕様と一致し公開鍵で検証できる(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        key_id = "ST$example-token"

        # 公開鍵本体は PEM のヘッダー、フッター、改行を除いた文字列と一致する。
        pem = key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        ).decode("ascii")
        self.assertEqual(public_key_pem_body(key), "".join(pem.splitlines()[1:-1]))

        # GET 署名
        get_url = "https://iaas.example-region-1.oraclecloud.com/20160918/internetGateways/example-gateway"
        get_headers = sign_request(key, key_id, "GET", get_url, date=NOW)
        self.assertEqual(get_headers["date"], "Mon, 28 Dec 2026 13:15:00 GMT")
        self.assertIn('headers="date (request-target) host"', get_headers["authorization"])
        self.assertIn('keyId="ST$example-token"', get_headers["authorization"])
        sig_b64 = get_headers["authorization"].split('signature="')[1].rstrip('"')
        signing_get = (
            "date: Mon, 28 Dec 2026 13:15:00 GMT\n"
            "(request-target): get /20160918/internetGateways/example-gateway\n"
            "host: iaas.example-region-1.oraclecloud.com"
        ).encode("utf-8")
        key.public_key().verify(base64.b64decode(sig_b64), signing_get, padding.PKCS1v15(), hashes.SHA256())

        # POST 署名（クエリと本文を含む）
        body = b'{"isEnabled": false}'
        post_url = (
            "https://telemetry.example-region-1.oraclecloud.com/20180401/metrics/actions/"
            "summarizeMetricsData?compartmentId=example-compartment"
        )
        post_headers = sign_request(key, key_id, "POST", post_url, body=body, date=NOW)
        expected_sha = base64.b64encode(hashlib.sha256(body).digest()).decode("ascii")
        self.assertEqual(post_headers["x-content-sha256"], expected_sha)
        self.assertEqual(post_headers["content-length"], str(len(body)))
        self.assertEqual(post_headers["content-type"], "application/json")
        self.assertIn(
            'headers="date (request-target) host content-length content-type x-content-sha256"',
            post_headers["authorization"],
        )
        sig_b64 = post_headers["authorization"].split('signature="')[1].rstrip('"')
        signing_post = (
            "date: Mon, 28 Dec 2026 13:15:00 GMT\n"
            "(request-target): post /20180401/metrics/actions/summarizeMetricsData?compartmentId=example-compartment\n"
            "host: telemetry.example-region-1.oraclecloud.com\n"
            f"content-length: {len(body)}\n"
            "content-type: application/json\n"
            f"x-content-sha256: {expected_sha}"
        ).encode("utf-8")
        key.public_key().verify(base64.b64decode(sig_b64), signing_post, padding.PKCS1v15(), hashes.SHA256())

    def test_一時的なエラーだけ3回まで再試行しリダイレクトとisEnabled欠損を失敗にする(self):
        cfg = parse_honeypot_config(sample_config())
        responses = []
        calls = []

        class FakeSession:
            def request(self, method, url, **kwargs):
                calls.append((method, url, kwargs))
                item = responses.pop(0)
                if isinstance(item, Exception):
                    raise item
                return item

        def resp(status, payload=None):
            return SimpleNamespace(status_code=status, json=lambda: payload)

        now = NOW
        sleeps = []

        def fake_sleep(sec):
            nonlocal now
            sleeps.append(sec)
            now += timedelta(seconds=sec)

        client = OracleClient(
            cfg,
            deadline=NOW + timedelta(seconds=250),
            now=lambda: now,
            sleep=fake_sleep,
            session=FakeSession(),
            fetch_id_token=lambda req, aud: "dummy-jwt",
        )

        # トークン交換：429 → ConnectionError → 200 の 3 回目で成功
        responses.extend([resp(429), requests.ConnectionError("net"), resp(200, {"token": "upst-1"})])
        client.authenticate()
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, [1, 2])
        self.assertFalse(calls[0][2]["allow_redirects"])
        self.assertEqual(calls[0][2]["timeout"], (5, 10))

        # 3xx はリダイレクトに従わず即失敗（再試行しない）
        calls.clear()
        responses.append(resp(302, {}))
        with self.assertRaises(requests.HTTPError):
            client.get_gateway()
        self.assertEqual(len(calls), 1)

        # isEnabled が欠けているか bool でなければ失敗
        responses.append(resp(200, {}))
        with self.assertRaises(ValueError):
            client.get_gateway()
        responses.append(resp(200, {"isEnabled": "false"}))
        with self.assertRaises(ValueError):
            client.disable_gateway()

        # PUT は署名したバイト列をそのまま data= で送る
        calls.clear()
        responses.append(resp(200, {"isEnabled": False}))
        self.assertFalse(client.disable_gateway())
        sent_body = calls[0][2]["data"]
        self.assertIsInstance(sent_body, bytes)
        self.assertEqual(json.loads(sent_body.decode("utf-8")), {"isEnabled": False})
        expected_sha = base64.b64encode(hashlib.sha256(sent_body).digest()).decode("ascii")
        self.assertEqual(calls[0][2]["headers"]["x-content-sha256"], expected_sha)

        # ID トークンの取得のタイムアウトも残り時間に収め、残りがなければ始めない
        with patch("oracle.GoogleRequest.__call__") as send:
            for remaining in (4, 0):
                now = NOW + timedelta(seconds=250 - remaining)
                client._fetch_id_token = lambda req, aud: req("http://metadata.invalid", timeout=120)
                with self.assertRaises(ValueError if remaining else TimeoutError):
                    client.authenticate()
            send.assert_called_once()
            self.assertEqual(send.call_args.kwargs["timeout"], (4, 4))

        # 250 秒の制限時間に近いときはタイムアウトと待ち時間を残り時間に収める
        calls.clear()
        sleeps.clear()
        now = NOW + timedelta(seconds=247)
        responses.extend([resp(503), resp(200, {"isEnabled": True})])
        self.assertTrue(client.get_gateway())
        self.assertEqual(calls[0][2]["timeout"], (3.0, 3.0))
        self.assertEqual(sleeps, [1])
        self.assertEqual(calls[1][2]["timeout"], (2.0, 2.0))


if __name__ == "__main__":
    unittest.main()
