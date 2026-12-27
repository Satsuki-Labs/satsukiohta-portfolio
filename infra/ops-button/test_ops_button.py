"""標準ライブラリのみで ops-button の検証、停止要求、記録、文面を確かめる。"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from urllib.parse import urlencode

from button import (
    ACTION_OWN_ACTION,
    ACTION_STOP_VM,
    MAX_BODY_BYTES,
    StateConflictError,
    format_ack_already_recorded_reply,
    format_ack_failed_reply,
    format_ack_recorded_reply,
    format_ack_vm_stopped_reply,
    format_stop_accepted_reply,
    format_stop_already_stopped_reply,
    format_stop_failed_reply,
    format_stop_in_progress_reply,
    format_stop_simulated_reply,
    format_utc,
    handle_request,
    parse_env,
)

NOW = datetime(2026, 12, 28, 13, 15, tzinfo=timezone.utc)
SECRET = "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6"
USER_ID = "U0123456789"
OTHER_USER_ID = "U9999999999"
ALERT_ID = "alert_token_0123456789abcdef"
RESPONSE_URL = "https://hooks.slack.com/actions/T00000000/000000000000/exampletoken"

ENV = {
    "PROD_PROJECT_ID": "example-prod",
    "VM_ZONE": "us-west1-b",
    "VM_NAME": "example-web",
    "MODE": "on",
    "ALLOWED_USER_ID": USER_ID,
    "CONFIG_BUCKET": "bucket-config",
    "STATE_BUCKET": "bucket-state",
}


def make_http_error(status_code: int, message: str = "http_error") -> Exception:
    exc = RuntimeError(message)
    exc.response = SimpleNamespace(status_code=status_code)
    return exc


def sign_body(secret: str, ts: int | str, raw_body: bytes) -> str:
    basestring = f"v0:{ts}:".encode("utf-8") + raw_body
    digest = hmac.new(secret.encode("utf-8"), basestring, hashlib.sha256).hexdigest()
    return f"v0={digest}"


def build_action_body(
    *,
    action_id: str = ACTION_STOP_VM,
    value: str = ALERT_ID,
    user_id: str = USER_ID,
    response_url: str = RESPONSE_URL,
    payload_type: str = "block_actions",
) -> bytes:
    payload = {
        "type": payload_type,
        "user": {"id": user_id},
        "response_url": response_url,
        "actions": [{"action_id": action_id, "value": value}],
    }
    return urlencode({"payload": json.dumps(payload)}).encode("utf-8")


class FakeApi:
    def __init__(self, *, now: datetime = NOW):
        self.now = now
        self.mono = 100.0
        self.slept: list[float] = []

        self.config: dict | None = {"signing_secret": SECRET}
        self.config_error: Exception | None = None
        self.config_calls = 0

        self.state: dict = {}
        self.generation = 0
        self.read_state_error: Exception | None = None
        self.write_state_errors: list[Exception | None] = []
        self.conflict_hook = None

        self.vm_status = "RUNNING"
        self.vm_error: Exception | None = None
        self.get_vm_calls = 0

        self.stop_calls = 0
        self.stop_errors: list[Exception | None] = []

        self.replies: list[tuple[str, dict]] = []
        self.reply_error: Exception | None = None

        self.logs: list[str] = []

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.mono += seconds

    def post(
        self,
        raw_body: bytes,
        *,
        headers: dict[str, str] | None = None,
        env: dict[str, str] | None = None,
        secret: str = SECRET,
        ts: int | str | None = None,
        signature: str | None = None,
        content_type: str = "application/x-www-form-urlencoded",
        method: str = "POST",
        body_too_large: bool = False,
    ) -> tuple[str, int]:
        req_ts = int(self.now.timestamp()) if ts is None else ts
        req_sig = sign_body(secret, req_ts, raw_body) if signature is None else signature
        req_headers = {
            "Content-Type": content_type,
            "Content-Length": str(len(raw_body)),
            "X-Slack-Request-Timestamp": str(req_ts),
            "X-Slack-Signature": req_sig,
        }
        if headers is not None:
            req_headers = headers
        return handle_request(
            ENV if env is None else env,
            method,
            req_headers,
            raw_body,
            lambda cfg: self,
            lambda: self.now,
            lambda: self.mono,
            self.sleep,
            self.logs.append,
            body_too_large=body_too_large,
        )

    def get(self, *, env: dict[str, str] | None = None) -> tuple[str, int]:
        return handle_request(
            ENV if env is None else env,
            "GET",
            {},
            b"",
            lambda cfg: self,
            lambda: self.now,
            lambda: self.mono,
            self.sleep,
            self.logs.append,
        )

    def read_config(self) -> dict:
        self.config_calls += 1
        if self.config_error is not None:
            raise self.config_error
        return deepcopy(self.config)

    def read_state(self) -> tuple[dict, int]:
        if self.read_state_error is not None:
            raise self.read_state_error
        return deepcopy(self.state), self.generation

    def write_state(self, state: dict, generation: int) -> int:
        if self.conflict_hook is not None:
            hook = self.conflict_hook
            self.conflict_hook = None
            hook(self)
        if self.write_state_errors:
            err = self.write_state_errors.pop(0)
            if err is not None:
                raise err
        if generation != self.generation:
            raise StateConflictError
        self.state = deepcopy(state)
        self.generation += 1
        return self.generation

    def get_vm(self) -> dict:
        self.get_vm_calls += 1
        if self.vm_error is not None:
            raise self.vm_error
        return {"status": self.vm_status}

    def stop_vm(self) -> None:
        self.stop_calls += 1
        if self.stop_errors:
            err = self.stop_errors.pop(0)
            if err is not None:
                raise err

    def send_reply(self, url: str, payload: dict) -> None:
        if self.reply_error is not None:
            raise self.reply_error
        self.replies.append((url, deepcopy(payload)))


class OpsButtonTest(unittest.TestCase):
    def test_正しい署名のVM停止で停止を1回要求し返信して200を返す(self):
        a = FakeApi()
        body = build_action_body(action_id=ACTION_STOP_VM, value="pinned")
        resp_body, code = a.post(body)
        self.assertEqual((resp_body, code), ("", 200))
        self.assertEqual(a.stop_calls, 1)
        self.assertEqual(len(a.replies), 1)
        url, payload = a.replies[0]
        self.assertEqual(url, RESPONSE_URL)
        self.assertEqual(payload["response_type"], "in_channel")
        self.assertIs(payload["replace_original"], False)
        self.assertIn("prod の VM の停止を要求しました", payload["text"])
        self.assertEqual(len(a.state["stops"]), 1)
        self.assertEqual(a.state["stops"][0]["alertId"], "pinned")
        self.assertEqual(a.state["stops"][0]["result"], "accepted")
        self.assertEqual(a.slept, [])

    def test_署名や時刻や押した人が違えば停止も記録もしない(self):
        body = build_action_body(action_id=ACTION_STOP_VM, value=ALERT_ID)

        # 署名が不正
        bad_sig = FakeApi()
        _, code = bad_sig.post(body, secret="z" * 32)
        self.assertEqual(code, 401)
        self.assertEqual((bad_sig.stop_calls, len(bad_sig.replies), bad_sig.state), (0, 0, {}))
        self.assertEqual(bad_sig.slept, [0.35])

        # 時刻が 5 分より前（301 秒前）
        old_ts = FakeApi()
        _, code = old_ts.post(body, ts=int(NOW.timestamp()) - 301)
        self.assertEqual(code, 401)
        self.assertEqual((old_ts.stop_calls, old_ts.config_calls), (0, 0))

        # 時刻が 5 分より先（301 秒後）
        future_ts = FakeApi()
        _, code = future_ts.post(body, ts=int(NOW.timestamp()) + 301)
        self.assertEqual(code, 401)
        self.assertEqual((future_ts.stop_calls, future_ts.config_calls), (0, 0))

        # 押した人が違う（ephemeral で拒否を返信し、停止も記録もしない）
        wrong_user = FakeApi()
        wrong_body = build_action_body(user_id=OTHER_USER_ID)
        resp_body, code = wrong_user.post(wrong_body)
        self.assertEqual((resp_body, code), ("", 200))
        self.assertEqual((wrong_user.stop_calls, wrong_user.state, wrong_user.logs), (0, {}, []))
        self.assertEqual(len(wrong_user.replies), 1)
        self.assertEqual(wrong_user.replies[0][1]["response_type"], "ephemeral")
        self.assertEqual(wrong_user.replies[0][1]["text"], "この操作は許可されていません。")
        self.assertEqual(wrong_user.slept, [0.35])

    def test_SigningSecretが空か形式不正なら空鍵で計算した署名でも拒否する(self):
        body = build_action_body()
        for bad_secret in ("", "short123", "a" * 31, "!" * 32):
            with self.subTest(bad_secret=bad_secret):
                a = FakeApi()
                a.config = {"signing_secret": bad_secret}
                _, code = a.post(body, secret=bad_secret)
                self.assertEqual(code, 401)
                self.assertEqual((a.stop_calls, len(a.replies)), (0, 0))

    def test_charset付きContentTypeを受け付け再送では二重処理せず連打では停止途中と返信する(self):
        a = FakeApi()
        body = build_action_body(action_id=ACTION_STOP_VM, value=ALERT_ID)
        ts = int(NOW.timestamp())
        sig = sign_body(SECRET, ts, body)

        _, code = a.post(
            body,
            ts=ts,
            signature=sig,
            content_type="Application/X-WWW-Form-Urlencoded; charset=utf-8",
        )
        self.assertEqual((code, a.stop_calls, len(a.replies)), (200, 1, 1))

        # 同じリクエストの再送：2 回目の停止も返信もしない
        _, code = a.post(body, ts=ts, signature=sig)
        self.assertEqual((code, a.stop_calls, len(a.replies)), (200, 1, 1))

        # 署名が違う連打（VM は STOPPING）：停止の途中と返信し、再度要求しない
        a.vm_status = "STOPPING"
        a.now += timedelta(seconds=2)
        _, code = a.post(body)
        self.assertEqual((code, a.stop_calls, len(a.replies)), (200, 1, 2))
        self.assertIn("すでに停止の途中です", a.replies[1][1]["text"])
        self.assertEqual(len(a.state["stops"]), 1)

    def test_状態の読み書きやVM状態の取得に失敗しても停止は要求する(self):
        body = build_action_body(action_id=ACTION_STOP_VM, value="pinned")

        # 状態読み取り失敗 + VM 取得失敗でも停止は要求する
        a = FakeApi()
        a.read_state_error = OSError("gcs_down")
        a.vm_error = make_http_error(503)
        _, code = a.post(body)
        self.assertEqual((code, a.stop_calls, len(a.replies)), (200, 1, 1))
        self.assertIn("停止を要求しました", a.replies[0][1]["text"])

        # 状態書き込み失敗でも停止は要求する
        b = FakeApi()
        b.write_state_errors = [OSError("w1"), OSError("w2")]
        _, code = b.post(body)
        self.assertEqual((code, b.stop_calls, len(b.replies)), (200, 1, 1))

    def test_停止要求の失敗時はリトライ対象のみ1回やり直し失敗を返信する(self):
        body = build_action_body(action_id=ACTION_STOP_VM, value=ALERT_ID)

        # 503 は 1 回やり直し、2 回目も失敗したら失敗返信と failed 記録
        a = FakeApi()
        a.stop_errors = [make_http_error(503), make_http_error(503)]
        _, code = a.post(body)
        self.assertEqual((code, a.stop_calls, len(a.replies)), (200, 2, 1))
        self.assertIn("停止要求に失敗しました", a.replies[0][1]["text"])
        self.assertIn("`HTTP 503`", a.replies[0][1]["text"])
        self.assertEqual(a.state["stops"][0]["result"], "failed")

        # タイムアウト後に 2 回目で成功すれば accepted
        b = FakeApi()
        b.stop_errors = [TimeoutError("slow"), None]
        _, code = b.post(body)
        self.assertEqual((code, b.stop_calls, len(b.replies)), (200, 2, 1))
        self.assertIn("停止を要求しました", b.replies[0][1]["text"])
        self.assertEqual(b.state["stops"][0]["result"], "accepted")

        # 403 はやり直さない
        c = FakeApi()
        c.stop_errors = [make_http_error(403)]
        _, code = c.post(body)
        self.assertEqual((code, c.stop_calls), (200, 1))
        self.assertIn("`HTTP 403`", c.replies[0][1]["text"])

    def test_自分の操作で通知IDを記録し停止せず失敗時は記録したと返信しない(self):
        body = build_action_body(action_id=ACTION_OWN_ACTION, value=ALERT_ID)

        # 初回の記録成功
        a = FakeApi()
        _, code = a.post(body)
        self.assertEqual((code, a.stop_calls, len(a.replies)), (200, 0, 1))
        first_ack_at = a.state["acks"][ALERT_ID]
        self.assertEqual(first_ack_at, format_utc(NOW))
        self.assertIn("「自分の操作」を記録しました", a.replies[0][1]["text"])
        self.assertIn("`RUNNING`", a.replies[0][1]["text"])

        # 2 回目（別署名）：最初の時刻を残し、すでに記録済みと返信
        a.now += timedelta(minutes=1)
        _, code = a.post(body)
        self.assertEqual((code, a.stop_calls, len(a.replies)), (200, 0, 2))
        self.assertEqual(a.state["acks"][ALERT_ID], first_ack_at)
        self.assertIn("すでに記録済みです", a.replies[1][1]["text"])

        # 書き込み失敗時は「記録しました」と返信せず、再操作を促す
        b = FakeApi()
        b.write_state_errors = [OSError("write_fail")]
        _, code = b.post(body)
        self.assertEqual((code, b.stop_calls, len(b.replies)), (200, 0, 1))
        self.assertNotIn("を記録しました", b.replies[0][1]["text"])
        self.assertIn("記録できませんでした", b.replies[0][1]["text"])

        # VM がすでに停止しているときは、停止済みである旨を返信
        c = FakeApi()
        c.vm_status = "TERMINATED"
        _, code = c.post(body)
        self.assertEqual((code, c.stop_calls, len(c.replies)), (200, 0, 1))
        self.assertIn("すでに停止しているか、停止の途中です", c.replies[0][1]["text"])

    def test_書き込み世代不一致なら読み直してほかの記録を消さずに書く(self):
        a = FakeApi()
        other_id = "other_alert_0123456789abcdef"

        def concurrent_update(api: FakeApi) -> None:
            api.state = {
                "acks": {other_id: format_utc(NOW - timedelta(seconds=10))},
                "stops": [],
                "seen": {},
            }
            api.generation += 1

        a.conflict_hook = concurrent_update
        body = build_action_body(action_id=ACTION_OWN_ACTION, value=ALERT_ID)
        _, code = a.post(body)
        self.assertEqual(code, 200)
        self.assertIn(other_id, a.state["acks"])
        self.assertIn(ALERT_ID, a.state["acks"])
        self.assertIn("記録しました", a.replies[0][1]["text"])

    def test_simulateでは停止を要求せず返信にテストと付ける(self):
        sim_env = ENV | {"MODE": "simulate"}
        a = FakeApi()
        body = build_action_body(action_id=ACTION_STOP_VM, value="pinned")
        _, code = a.post(body, env=sim_env)
        self.assertEqual((code, a.stop_calls, len(a.replies)), (200, 0, 1))
        self.assertEqual(a.state["stops"][0]["result"], "simulated")
        self.assertIn("🧪 *[ops-button / テスト]", a.replies[0][1]["text"])
        self.assertIn("停止していません", a.replies[0][1]["text"])

        # 「自分の操作」の返信にもテストと付く
        ack_body = build_action_body(action_id=ACTION_OWN_ACTION, value=ALERT_ID)
        a.now += timedelta(seconds=5)
        _, code = a.post(ack_body, env=sim_env)
        self.assertEqual(code, 200)
        self.assertTrue(a.replies[1][1]["text"].startswith("🧪 *[ops-button / テスト]"))

    def test_response_urlがSlackのURLでなければ送らない(self):
        bad_urls = [
            "http://hooks.slack.com/actions/T/B/X",
            "https://evil.example/actions/T/B/X",
            "https://hooks.slack.com:8443/actions/T/B/X",
            "https://user@hooks.slack.com/actions/T/B/X",
            "https://hooks.slack.com.evil.example/actions/T/B/X",
            "",
        ]
        for bad_url in bad_urls:
            with self.subTest(bad_url=bad_url):
                a = FakeApi()
                body = build_action_body(action_id=ACTION_STOP_VM, value="pinned", response_url=bad_url)
                _, code = a.post(body)
                self.assertEqual((code, a.stop_calls, len(a.replies)), (200, 1, 0))

    def test_大きすぎる本文や不正なメソッドや形式やpayloadやaction_idでは何もしない(self):
        valid_body = build_action_body()

        # 大きすぎる本文（Content-Length と実体長の両方）
        a = FakeApi()
        big_body = b"payload=" + b"x" * (MAX_BODY_BYTES + 1)
        resp_401_big, code = a.post(big_body)
        self.assertEqual((code, a.config_calls, a.stop_calls), (401, 0, 0))

        # ほかのメソッド（PUT）
        b = FakeApi()
        resp_401_put, code = b.post(valid_body, method="PUT")
        self.assertEqual((code, b.config_calls, b.stop_calls), (401, 0, 0))

        # ほかの Content-Type
        c = FakeApi()
        resp_401_ct, code = c.post(valid_body, content_type="application/json")
        self.assertEqual((code, c.config_calls, c.stop_calls), (401, 0, 0))

        # JSON でない payload
        d = FakeApi()
        resp_400_json, code = d.post(b"payload=not-json")
        self.assertEqual((code, d.stop_calls), (400, 0))

        # 知らない action_id
        e = FakeApi()
        resp_400_act, code = e.post(build_action_body(action_id="unknown_action"))
        self.assertEqual((code, e.stop_calls), (400, 0))

        # 「自分の操作」に pinned は不可（400）
        f = FakeApi()
        _, code = f.post(build_action_body(action_id=ACTION_OWN_ACTION, value="pinned"))
        self.assertEqual((code, f.stop_calls), (400, 0))

        # 桁の多い時刻ヘッダーや Content-Length でも、例外にせず、待ってから拒否し、ログを出さない
        for name in ("X-Slack-Request-Timestamp", "Content-Length"):
            h = FakeApi()
            ts = int(NOW.timestamp())
            headers = {
                "Content-Type": "application/x-www-form-urlencoded",
                "Content-Length": str(len(valid_body)),
                "X-Slack-Request-Timestamp": str(ts),
                "X-Slack-Signature": sign_body(SECRET, ts, valid_body),
            } | {name: "9" * 5000}
            _, code = h.post(valid_body, headers=headers)
            self.assertEqual((code, h.stop_calls, h.logs), (401, 0, []))
            self.assertAlmostEqual(sum(h.slept), 0.35)

        # 401 と 400 の応答本文は理由がわからないように同一
        self.assertEqual(resp_401_big, resp_401_put)
        self.assertEqual(resp_401_ct, resp_400_json)
        self.assertEqual(resp_400_json, resp_400_act)

        # 環境変数が不正なら 500
        g = FakeApi()
        _, code = g.post(valid_body, env=ENV | {"MODE": "invalid"})
        self.assertEqual((code, g.config_calls, g.stop_calls), (500, 0, 0))

    def test_GETはSigningSecretを読めれば200で読めなければ503を返す(self):
        a = FakeApi()
        body, code = a.get()
        self.assertEqual((body, code), ("", 200))
        self.assertEqual(a.slept, [0.35])

        b = FakeApi()
        b.config_error = OSError("gcs_down")
        body, code = b.get()
        self.assertEqual((body, code), ("", 503))
        self.assertEqual(b.slept, [0.35])

        c = FakeApi()
        c.config = {"signing_secret": "too_short"}
        body, code = c.get()
        self.assertEqual((body, code), ("", 503))

    def test_acksは7日stopsは60日seenは10分で消える(self):
        a = FakeApi()
        a.state = {
            "acks": {
                "expired_ack_0123456789": format_utc(NOW - timedelta(days=7, seconds=1)),
                "fresh_ack_0123456789ab": format_utc(NOW - timedelta(days=7)),
            },
            "stops": [
                {"at": format_utc(NOW - timedelta(days=60, seconds=1)), "alertId": "pinned", "result": "accepted"},
                {"at": format_utc(NOW - timedelta(days=60)), "alertId": "pinned", "result": "accepted"},
            ],
            "seen": {
                "expired_hash": format_utc(NOW - timedelta(minutes=10, seconds=1)),
                "fresh_hash": format_utc(NOW - timedelta(minutes=10)),
            },
        }
        a.generation = 1

        _, code = a.post(build_action_body(action_id=ACTION_OWN_ACTION, value=ALERT_ID))
        self.assertEqual(code, 200)
        self.assertNotIn("expired_ack_0123456789", a.state["acks"])
        self.assertIn("fresh_ack_0123456789ab", a.state["acks"])
        self.assertEqual(len(a.state["stops"]), 1)
        self.assertNotIn("expired_hash", a.state["seen"])
        self.assertIn("fresh_hash", a.state["seen"])

    def test_ログにURLや署名やSigningSecretやユーザーIDや本文が出ない(self):
        a = FakeApi()
        body = build_action_body(action_id=ACTION_STOP_VM, value=ALERT_ID)
        ts = int(NOW.timestamp())
        sig = sign_body(SECRET, ts, body)
        a.stop_errors = [
            RuntimeError(f"leaked {SECRET} {USER_ID} {RESPONSE_URL} {sig}"),
        ]
        _, code = a.post(body, ts=ts, signature=sig)
        self.assertEqual(code, 200)
        self.assertEqual(len(a.logs), 1)
        log_line = a.logs[0]
        for forbidden in (RESPONSE_URL, "hooks.slack.com", sig, SECRET, USER_ID, ALERT_ID, "leaked"):
            self.assertNotIn(forbidden, log_line)
        self.assertIn("action=ops_stop_vm", log_line)
        self.assertIn("elapsed_ms=", log_line)

    def test_pinned_messageのaction_idとvalueと文面がコードおよび仕様と一致する(self):
        pinned_path = Path(__file__).with_name("pinned-message.json")
        data = json.loads(pinned_path.read_text(encoding="utf-8"))
        self.assertIn("text", data)
        self.assertIn("blocks", data)
        section_text = data["blocks"][0]["text"]["text"]
        expected_pinned = (
            "*[非常用] prod の VM の緊急停止ボタン*\n\n"
            "通知が届いていないときや、`egress-guard` が停止に失敗したときなど、prod の VM を緊急で止めたいときに使います。\n"
            "「VM を停止」を押して確認ダイアログで承認すると、prod の VM の停止を要求します（サイトは停止しますが、ディスクのデータは残ります）。停止できたかは約 5 分以内にこのチャンネルへ投稿します。\n"
            "侵入の疑いで止めた場合は起動せず、Claude と残りの手順を進めてください（誤って押したときと、侵入ではないと確かめて原因を解消したときだけ、Google Cloud のコンソールから起動できます）。"
        )
        self.assertEqual(section_text, expected_pinned)

        btn = data["blocks"][1]["elements"][0]
        self.assertEqual(btn["action_id"], ACTION_STOP_VM)
        self.assertEqual(btn["value"], "pinned")
        self.assertEqual(btn["confirm"]["title"]["text"], "prod の VM を停止しますか？")
        self.assertEqual(btn["confirm"]["confirm"]["text"], "VM を停止する")
        self.assertEqual(btn["confirm"]["deny"]["text"], "キャンセル")

        cfg = parse_env(ENV)
        console = (
            "https://console.cloud.google.com/compute/instancesDetail/"
            "zones/us-west1-b/instances/example-web?project=example-prod"
        )
        self.assertEqual(
            format_stop_accepted_reply(cfg, NOW),
            "🚨 *[ops-button] prod の VM の停止を要求しました*\n"
            "2026-12-28 22:15 JST に停止要求を受け付けました。停止できたかは約 5 分以内に投稿します（もう一度押すと現在の状態を確認できます）。\n"
            "侵入の疑いで止めた場合は起動せず、Claude と残りの手順を進めてください。",
        )
        self.assertEqual(
            format_stop_already_stopped_reply(cfg, NOW, "TERMINATED"),
            "*[ops-button] prod の VM はすでに停止しています*\n"
            "2026-12-28 22:15 JST 時点で状態は `TERMINATED` のため、停止要求は送っていません。\n"
            f"侵入の疑いで止めた場合は起動しないでください（誤って押したか誤検知とわかったときだけ <{console}|Google Cloud のコンソール> から起動できます）。",
        )
        self.assertEqual(
            format_stop_in_progress_reply(cfg, NOW, "STOPPING"),
            "*[ops-button] prod の VM はすでに停止の途中です*\n"
            "2026-12-28 22:15 JST 時点で状態は `STOPPING` のため、追加の停止要求は送っていません。停止できたかは約 5 分以内に投稿します（もう一度押すと現在の状態を確認できます）。",
        )
        self.assertEqual(
            format_stop_failed_reply(cfg, NOW, "HTTP 503"),
            "🚨 *[ops-button] prod の VM の停止要求に失敗しました*\n"
            "2026-12-28 22:15 JST に停止を要求しましたが失敗しました（エラー: `HTTP 503`）。\n"
            f"急いで <{console}|Google Cloud のコンソール> から手動で prod の VM を停止してください。",
        )
        self.assertEqual(
            format_stop_simulated_reply(NOW),
            "🧪 *[ops-button / テスト] prod の VM の停止をテストしました*\n"
            "2026-12-28 22:15 JST にリクエストを受け付けました。テスト設定（simulate）のため、prod の VM は停止していません。",
        )
        self.assertEqual(
            format_ack_recorded_reply(cfg, NOW, "RUNNING"),
            "*[ops-button] 「自分の操作」を記録しました*\n"
            "2026-12-28 22:15 JST に記録しました（prod の VM の状態: `RUNNING`）。自動停止は行わず、次の確認で対象 Issue を閉じます。",
        )
        self.assertEqual(
            format_ack_already_recorded_reply(cfg, NOW, "RUNNING"),
            "*[ops-button] 「自分の操作」はすでに記録済みです*\n"
            "2026-12-28 22:15 JST 時点で記録済みです（prod の VM の状態: `RUNNING`）。追加の操作は不要です。",
        )
        self.assertEqual(
            format_ack_failed_reply(cfg, NOW),
            "⚠️ *[ops-button] 「自分の操作」を記録できませんでした*\n"
            "2026-12-28 22:15 JST に記録に失敗しました。自動停止が有効な場合は停止するおそれがあるため、もう一度「自分の操作」を押してください。",
        )
        self.assertEqual(
            format_ack_vm_stopped_reply(cfg, NOW, "TERMINATED"),
            "⚠️ *[ops-button] 「自分の操作」を記録しましたが、prod の VM はすでに停止しているか、停止の途中です*\n"
            "2026-12-28 22:15 JST 時点で prod の VM の状態は `TERMINATED` です（自動停止と重なった可能性があります）。\n"
            f"自分の操作だと確かめられたときだけ、<{console}|Google Cloud のコンソール> から起動できます。",
        )


if __name__ == "__main__":
    unittest.main()
