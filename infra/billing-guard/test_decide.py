"""decide.py の単体テスト（標準ライブラリのみ、外部通信なし）。"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import json
import unittest

from decide import BillingState, StateConflictError, handle_event

FAKE_SLACK_URL = "https://example.invalid/slack"
FAKE_HC_URL = "https://example.invalid/healthcheck"
DEFAULT_INTERVAL = "2026-12-01T08:00:00Z"
DEFAULT_NOW = datetime(2026, 12, 8, 13, 15, 0, tzinfo=timezone.utc)  # 2026-12-08 22:15 JST


def make_env(**overrides: str) -> dict[str, str]:
    base = {
        "TARGET_PROJECT_ID": "example-prod",
        "ADMIN_PROJECT_ID": "example-admin",
        "IS_TEST_TARGET": "false",
        "STOP_AMOUNT_JPY": "1500",
        "BUDGET_ID": "budget-test-001",
        "BILLING_ACCOUNT_ID": "acct-test-001",
        "SIMULATE": "false",
        "CONFIG_BUCKET": "bucket-config",
        "STATE_BUCKET": "bucket-state",
    }
    base.update(overrides)
    return base


def make_message(
    *,
    cost_amount: float | int = 1600,
    budget_amount: object = 1000,
    include_budget_amount: bool = True,
    currency_code: str = "JPY",
    cost_interval_start: str = DEFAULT_INTERVAL,
    alert_threshold_exceeded: float | None = 1.5,
    budget_id: str = "budget-test-001",
    billing_account_id: str = "acct-test-001",
) -> dict[str, object]:
    payload: dict[str, object] = {
        "budgetDisplayName": "portfolio",
        "costAmount": cost_amount,
        "currencyCode": currency_code,
        "costIntervalStart": cost_interval_start,
    }
    if include_budget_amount:
        payload["budgetAmount"] = budget_amount
    if alert_threshold_exceeded is not None:
        payload["alertThresholdExceeded"] = alert_threshold_exceeded
    encoded = base64.b64encode(json.dumps(payload).encode("utf-8")).decode(
        "ascii"
    )
    return {
        "attributes": {
            "budgetId": budget_id,
            "billingAccountId": billing_account_id,
            "schemaVersion": "1.0",
        },
        "data": encoded,
    }


def make_state_json(
    *,
    cost_interval_start: str = DEFAULT_INTERVAL,
    sent_thresholds: list[str] | None = None,
    stopped: dict[str, object] | None = None,
    last_failure: dict[str, object] | None = None,
    last_growth: dict[str, object] | None = None,
) -> str:
    return json.dumps(
        {
            "costIntervalStart": cost_interval_start,
            "sentThresholds": sent_thresholds or [],
            "stopped": stopped,
            "lastFailureNotification": last_failure,
            "lastGrowthNotification": last_growth,
        },
        ensure_ascii=False,
    )


def make_named_exception(name: str) -> Exception:
    exc_cls = type(name, (Exception,), {})
    return exc_cls("simulated failure")


class FakeEnvironment:
    """外部 I/O を記録するテスト用の偽実装。"""

    def __init__(
        self,
        *,
        notify_json: str | None = None,
        monthly_limit_json: str | None = None,
        monthly_limit_read_error: Exception | None = None,
        state_json: str | None = None,
        state_generation: int = 0,
        state_read_error: Exception | None = None,
        state_write_error: Exception | None = None,
        billing_state: BillingState | Exception = BillingState.ENABLED,
        disable_error: Exception | None = None,
        fail_slack_on_calls: set[int] | None = None,
        conflict_writes: list[tuple[str | None, int]] | None = None,
        always_conflict_write: bool = False,
    ) -> None:
        self.notify_json = (
            json.dumps(
                {
                    "slack_webhook_url": FAKE_SLACK_URL,
                    "healthcheck_url": FAKE_HC_URL,
                }
            )
            if notify_json is None
            else notify_json
        )
        self.monthly_limit_json = monthly_limit_json
        self.monthly_limit_read_error = monthly_limit_read_error
        self.state_json = state_json
        self.state_generation = state_generation
        self.state_read_error = state_read_error
        self.state_write_error = state_write_error
        self.billing_state = billing_state
        self.disable_error = disable_error
        self.fail_slack_on_calls = set(fail_slack_on_calls or ())
        self.conflict_writes = list(conflict_writes or ())
        self.always_conflict_write = always_conflict_write

        self.events: list[tuple[str, object]] = []
        self.slack_messages: list[str] = []
        self.healthcheck_calls: list[str] = []
        self.disabled_projects: list[str] = []
        self.checked_projects: list[str] = []
        self.logs: list[str] = []
        self._slack_attempt = 0

    def read_config(self, bucket: str, name: str) -> str | None:
        self.events.append(("read_config", (bucket, name)))
        if name == "notify.json":
            if self.notify_json == "__MISSING__":
                return None
            return self.notify_json
        if name == "monthly-limit.json":
            if self.monthly_limit_read_error is not None:
                raise self.monthly_limit_read_error
            return self.monthly_limit_json
        return None

    def read_state(self, bucket: str, name: str) -> tuple[str | None, int]:
        self.events.append(("read_state", (bucket, name)))
        if self.state_read_error is not None:
            raise self.state_read_error
        return self.state_json, self.state_generation

    def write_state(
        self, bucket: str, name: str, content: str, if_generation_match: int
    ) -> int:
        self.events.append(
            ("write_state", (bucket, name, if_generation_match, content))
        )
        if self.state_write_error is not None:
            raise self.state_write_error
        if self.always_conflict_write:
            self.state_generation += 1
            raise StateConflictError("generation mismatch")
        if self.conflict_writes:
            next_state_json, next_gen = self.conflict_writes.pop(0)
            self.state_json = next_state_json
            self.state_generation = next_gen
            raise StateConflictError("generation mismatch")
        if if_generation_match != self.state_generation:
            raise StateConflictError("generation mismatch")
        self.state_json = content
        self.state_generation += 1
        return self.state_generation

    def check_billing_state(self, project_id: str) -> BillingState:
        self.events.append(("check_billing_state", project_id))
        self.checked_projects.append(project_id)
        if isinstance(self.billing_state, Exception):
            raise self.billing_state
        return self.billing_state

    def disable_billing(self, project_id: str) -> None:
        self.events.append(("disable_billing", project_id))
        if self.disable_error is not None:
            raise self.disable_error
        self.disabled_projects.append(project_id)
        self.billing_state = BillingState.DISABLED

    def send_slack(self, webhook_url: str, text: str) -> None:
        self._slack_attempt += 1
        self.events.append(("send_slack", text))
        if self._slack_attempt in self.fail_slack_on_calls:
            raise OSError("slack send failed")
        self.slack_messages.append(text)

    def send_healthcheck(self, url: str) -> None:
        self.events.append(("send_healthcheck", url))
        self.healthcheck_calls.append(url)

    def parsed_state(self) -> dict[str, object]:
        assert self.state_json is not None
        return json.loads(self.state_json)

    def run(
        self,
        env: dict[str, str],
        message: object,
        now_utc: datetime = DEFAULT_NOW,
    ):
        return handle_event(
            env=env,
            message=message,
            now_utc=now_utc,
            read_config=self.read_config,
            read_state=self.read_state,
            write_state=self.write_state,
            check_billing_state=self.check_billing_state,
            disable_billing=self.disable_billing,
            send_slack=self.send_slack,
            send_healthcheck=self.send_healthcheck,
            log=self.logs.append,
        )


class TestBillingGuardDecide(unittest.TestCase):
    # --- 1. 基本の知らせ検証と環境変数 ---

    def test_止める額未満の知らせでは請求を外さず止める額以上なら本番だけを外す(
        self,
    ) -> None:
        fake_below = FakeEnvironment()
        res_below = fake_below.run(
            make_env(),
            make_message(
                cost_amount=1499.99,
                budget_amount=100,
                alert_threshold_exceeded=None,
            ),
        )
        self.assertTrue(res_below.ok)
        self.assertEqual(fake_below.disabled_projects, [])

        fake_at = FakeEnvironment()
        res_at = fake_at.run(
            make_env(),
            make_message(
                cost_amount=1500,
                budget_amount=999999,
                alert_threshold_exceeded=None,
            ),
        )
        self.assertTrue(res_at.ok)
        self.assertEqual(fake_at.disabled_projects, ["example-prod"])

    def test_予算IDまたは請求先アカウントIDまたは通貨が違う知らせは無視し何も送らない(
        self,
    ) -> None:
        cases = [
            make_message(budget_id="other-budget"),
            make_message(billing_account_id="other-acct"),
            make_message(currency_code="USD"),
        ]
        for msg in cases:
            with self.subTest(msg=msg["attributes"]):
                fake = FakeEnvironment()
                res = fake.run(make_env(), msg)
                self.assertTrue(res.ignored)
                self.assertEqual(fake.events, [])
                self.assertEqual(fake.disabled_projects, [])
                self.assertEqual(fake.slack_messages, [])
                self.assertEqual(fake.healthcheck_calls, [])

    def test_形のおかしい知らせでは何もせずに無視する(self) -> None:
        malformed_messages: list[object] = [
            None,
            {},
            {"attributes": {}, "data": "not-base64!!!"},
            {
                "attributes": {
                    "budgetId": "budget-test-001",
                    "billingAccountId": "acct-test-001",
                },
                "data": base64.b64encode(b"not-json").decode("ascii"),
            },
            {
                "attributes": {
                    "budgetId": "budget-test-001",
                    "billingAccountId": "acct-test-001",
                },
                "data": base64.b64encode(
                    json.dumps(
                        {
                            "costAmount": "1500",
                            "currencyCode": "JPY",
                            "costIntervalStart": DEFAULT_INTERVAL,
                        }
                    ).encode("utf-8")
                ).decode("ascii"),
            },
            {
                "attributes": {
                    "budgetId": "budget-test-001",
                    "billingAccountId": "acct-test-001",
                },
                "data": base64.b64encode(
                    json.dumps(
                        {
                            "costAmount": 1500,
                            "currencyCode": "JPY",
                            "costIntervalStart": "invalid-date",
                        }
                    ).encode("utf-8")
                ).decode("ascii"),
            },
        ]
        for bad_msg in malformed_messages:
            fake = FakeEnvironment()
            res = fake.run(make_env(), bad_msg)
            self.assertTrue(res.ignored)
            self.assertEqual(fake.events, [])
            self.assertEqual(fake.healthcheck_calls, [])

    def test_環境変数がないか形がおかしいときは知らせを読まず何もせず終わる(
        self,
    ) -> None:
        bad_envs = [
            {},
            make_env(TARGET_PROJECT_ID=""),
            make_env(ADMIN_PROJECT_ID=""),
            make_env(TARGET_PROJECT_ID="same-proj", ADMIN_PROJECT_ID="same-proj"),
            make_env(IS_TEST_TARGET=""),
            make_env(IS_TEST_TARGET="yes"),
            make_env(STOP_AMOUNT_JPY="0"),
            make_env(STOP_AMOUNT_JPY="abc"),
            make_env(BUDGET_ID=""),
            make_env(BILLING_ACCOUNT_ID=""),
            make_env(CONFIG_BUCKET=""),
            make_env(STATE_BUCKET=""),
        ]
        for bad_env in bad_envs:
            fake = FakeEnvironment()
            res = fake.run(bad_env, make_message(cost_amount=2000))
            self.assertTrue(res.config_error)
            self.assertFalse(res.ok)
            self.assertEqual(fake.events, [])
            self.assertEqual(fake.disabled_projects, [])
            self.assertEqual(fake.healthcheck_calls, [])

    def test_SIMULATEがfalseなら大文字が混じっても請求を外す(self) -> None:
        fake = FakeEnvironment()
        res = fake.run(
            make_env(SIMULATE="FaLsE"),
            make_message(cost_amount=1600, alert_threshold_exceeded=None),
        )
        self.assertTrue(res.ok)
        self.assertEqual(fake.disabled_projects, ["example-prod"])

    def test_SIMULATEがないかtrueとfalse以外の値のときは外さずに終わる(
        self,
    ) -> None:
        env_missing = make_env()
        del env_missing["SIMULATE"]
        for bad_env in [
            env_missing,
            make_env(SIMULATE=""),
            make_env(SIMULATE="0"),
            make_env(SIMULATE="no"),
        ]:
            fake = FakeEnvironment()
            res = fake.run(bad_env, make_message(cost_amount=2000))
            self.assertTrue(res.config_error)
            self.assertEqual(fake.disabled_projects, [])
            self.assertEqual(fake.events, [])

    # --- 2. 請求の状態と、止める額に届いたかの組み合わせ（6通り） ---

    def test_つながっていて止める額以上で止められたら記録を書き止めたを送り段は送らない(
        self,
    ) -> None:
        fake = FakeEnvironment(
            billing_state=BillingState.ENABLED,
            state_json=make_state_json(
                sent_thresholds=["0.8"],
                last_failure={
                    "at": "2026-12-08T10:00:00Z",
                    "reason": "ServiceUnavailable",
                },
                last_growth={
                    "at": "2026-12-08T09:00:00Z",
                    "amountJpy": 1550.0,
                },
            ),
            state_generation=5,
        )
        res = fake.run(
            make_env(),
            make_message(cost_amount=1600, alert_threshold_exceeded=1.0),
        )
        self.assertTrue(res.ok)
        self.assertEqual(fake.disabled_projects, ["example-prod"])
        self.assertEqual(len(fake.slack_messages), 1)
        self.assertIn("prod の VM を止めました", fake.slack_messages[0])
        state = fake.parsed_state()
        self.assertEqual(state["sentThresholds"], ["0.8"])
        self.assertEqual(
            state["stopped"],
            {"amountJpy": 1600.0, "at": "2026-12-08T13:15:00Z"},
        )
        self.assertIsNone(state["lastFailureNotification"])
        self.assertIsNone(state["lastGrowthNotification"])
        # 外す -> 記録 -> Slack -> 合図の順
        event_names = [e[0] for e in fake.events]
        self.assertLess(
            event_names.index("disable_billing"),
            event_names.index("write_state"),
        )
        self.assertLess(
            event_names.index("write_state"),
            event_names.index("send_slack"),
        )
        self.assertEqual(fake.events[-1], ("send_healthcheck", FAKE_HC_URL))

    def test_つながっていて止める額以上で止められなかったら前の停止と増え続けを消し失敗を送る(
        self,
    ) -> None:
        fake = FakeEnvironment(
            billing_state=BillingState.ENABLED,
            disable_error=make_named_exception("PermissionDenied"),
            state_json=make_state_json(
                sent_thresholds=["0.8", "1.0"],
                stopped={"amountJpy": 1500.0, "at": "2026-12-07T00:00:00Z"},
                last_growth={"amountJpy": 1700.0, "at": "2026-12-07T08:00:00Z"},
            ),
            state_generation=3,
        )
        res = fake.run(
            make_env(),
            make_message(cost_amount=1600, alert_threshold_exceeded=1.5),
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.failed_projects, ("example-prod",))
        self.assertEqual(len(fake.slack_messages), 1)
        self.assertIn("prod の VM を止められませんでした", fake.slack_messages[0])
        state = fake.parsed_state()
        self.assertIsNone(state["stopped"])
        self.assertIsNone(state["lastGrowthNotification"])
        self.assertEqual(
            state["lastFailureNotification"],
            {"at": "2026-12-08T13:15:00Z", "reason": "PermissionDenied"},
        )
        self.assertEqual(fake.healthcheck_calls, [FAKE_HC_URL])

    def test_つながっていて止める額より小さければ停止と失敗と増え続けを消し段を送る(
        self,
    ) -> None:
        fake = FakeEnvironment(
            billing_state=BillingState.ENABLED,
            state_json=make_state_json(
                sent_thresholds=[],
                stopped={"amountJpy": 1600.0, "at": "2026-12-07T00:00:00Z"},
                last_failure={
                    "at": "2026-12-07T01:00:00Z",
                    "reason": "PermissionDenied",
                },
                last_growth={"amountJpy": 1800.0, "at": "2026-12-07T07:00:00Z"},
            ),
            state_generation=4,
        )
        res = fake.run(
            make_env(),
            make_message(cost_amount=850, alert_threshold_exceeded=0.8),
        )
        self.assertTrue(res.ok)
        self.assertEqual(fake.disabled_projects, [])
        self.assertEqual(len(fake.slack_messages), 1)
        self.assertIn("予算の 80% に達しました", fake.slack_messages[0])
        state = fake.parsed_state()
        self.assertIsNone(state["stopped"])
        self.assertIsNone(state["lastFailureNotification"])
        self.assertIsNone(state["lastGrowthNotification"])
        self.assertEqual(state["sentThresholds"], ["0.8"])
        self.assertEqual(fake.healthcheck_calls, [FAKE_HC_URL])

    def test_100パーセントの通知が未送信なら150パーセントの予算通知で月に1回だけ送る(
        self,
    ) -> None:
        fake = FakeEnvironment(
            billing_state=BillingState.ENABLED,
            monthly_limit_json=json.dumps(
                {"month": "2026-12", "stop_amount_jpy": 3000}
            ),
        )
        res = fake.run(
            make_env(),
            make_message(cost_amount=1600, alert_threshold_exceeded=1.5),
        )
        self.assertTrue(res.ok)
        self.assertEqual(fake.disabled_projects, [])
        self.assertEqual(len(fake.slack_messages), 1)
        self.assertIn("予算の 100% に達しました", fake.slack_messages[0])
        self.assertEqual(fake.healthcheck_calls, [FAKE_HC_URL])
        fake.run(make_env(), make_message(cost_amount=1700, alert_threshold_exceeded=1.5))
        self.assertEqual(len(fake.slack_messages), 1)
        self.assertEqual(fake.disabled_projects, [])

    def test_停止しきい値が3000円なら3000円で停止する(self) -> None:
        fake = FakeEnvironment(billing_state=BillingState.ENABLED)
        res = fake.run(
            make_env(STOP_AMOUNT_JPY="3000"),
            make_message(cost_amount=3000, alert_threshold_exceeded=3.0),
        )
        self.assertTrue(res.ok)
        self.assertEqual(fake.disabled_projects, ["example-prod"])
        self.assertEqual(len(fake.slack_messages), 1)
        self.assertIn("prod の VM を止めました", fake.slack_messages[0])

    def test_外れていて止める額以上なら失敗を消し止めた記録がなければ作って送らない(
        self,
    ) -> None:
        fake = FakeEnvironment(
            billing_state=BillingState.DISABLED,
            state_json=make_state_json(
                last_failure={
                    "at": "2026-12-08T10:00:00Z",
                    "reason": "PermissionDenied",
                }
            ),
            state_generation=2,
        )
        res = fake.run(
            make_env(),
            make_message(cost_amount=1800, alert_threshold_exceeded=1.5),
        )
        self.assertTrue(res.ok)
        self.assertEqual(fake.disabled_projects, [])
        self.assertEqual(fake.slack_messages, [])
        state = fake.parsed_state()
        self.assertIsNone(state["lastFailureNotification"])
        self.assertEqual(
            state["stopped"],
            {"amountJpy": 1800.0, "at": "2026-12-08T13:15:00Z"},
        )
        self.assertIsNone(state["lastGrowthNotification"])
        self.assertEqual(fake.healthcheck_calls, [FAKE_HC_URL])

    def test_外れていて止める額より小さくても増え続けと段の知らせの両方を見る(
        self,
    ) -> None:
        stopped_at = DEFAULT_NOW - timedelta(hours=7)
        fake = FakeEnvironment(
            billing_state=BillingState.DISABLED,
            monthly_limit_json=json.dumps(
                {"month": "2026-12", "stop_amount_jpy": 3000}
            ),
            state_json=make_state_json(
                sent_thresholds=[],
                stopped={
                    "amountJpy": 900.0,
                    "at": stopped_at.isoformat().replace("+00:00", "Z"),
                },
                last_failure={
                    "at": "2026-12-08T01:00:00Z",
                    "reason": "ServiceUnavailable",
                },
            ),
            state_generation=2,
        )
        res = fake.run(
            make_env(),
            make_message(cost_amount=1050, alert_threshold_exceeded=1.0),
        )
        self.assertTrue(res.ok)
        self.assertEqual(fake.disabled_projects, [])
        self.assertEqual(len(fake.slack_messages), 2)
        self.assertIn("prod 停止後も費用が増え続けています", fake.slack_messages[0])
        self.assertIn("予算の 100% に達しました", fake.slack_messages[1])
        state = fake.parsed_state()
        self.assertIsNone(state["lastFailureNotification"])
        self.assertEqual(state["sentThresholds"], ["1.0"])
        self.assertEqual(
            state["lastGrowthNotification"],
            {"at": "2026-12-08T13:15:00Z", "amountJpy": 1050.0},
        )
        self.assertEqual(fake.healthcheck_calls, [FAKE_HC_URL])

    def test_わからないで止める額以上は止めにいき失敗しても前の記録を消さない(
        self,
    ) -> None:
        # 失敗時：前の stopped と lastGrowthNotification を残したまま失敗通知を送る
        fake_fail = FakeEnvironment(
            billing_state=BillingState.UNKNOWN,
            disable_error=make_named_exception("DeadlineExceeded"),
            state_json=make_state_json(
                stopped={"amountJpy": 1600.0, "at": "2026-12-08T01:00:00Z"},
                last_growth={
                    "amountJpy": 1800.0,
                    "at": "2026-12-08T07:00:00Z",
                },
            ),
            state_generation=5,
        )
        res_fail = fake_fail.run(
            make_env(),
            make_message(cost_amount=1900, alert_threshold_exceeded=None),
        )
        self.assertFalse(res_fail.ok)
        self.assertEqual(res_fail.failed_projects, ("example-prod",))
        self.assertEqual(len(fake_fail.slack_messages), 1)
        self.assertIn("応答の時間切れ", fake_fail.slack_messages[0])
        state_fail = fake_fail.parsed_state()
        self.assertEqual(
            state_fail["stopped"],
            {"amountJpy": 1600.0, "at": "2026-12-08T01:00:00Z"},
        )
        self.assertEqual(
            state_fail["lastGrowthNotification"],
            {"amountJpy": 1800.0, "at": "2026-12-08T07:00:00Z"},
        )
        self.assertEqual(
            state_fail["lastFailureNotification"],
            {"at": "2026-12-08T13:15:00Z", "reason": "DeadlineExceeded"},
        )

        # 成功時（check が例外を投げた場合も含む）：止めた額と時刻を記録し失敗と増え続けを消す
        fake_ok = FakeEnvironment(
            billing_state=RuntimeError("check failed"),
            state_json=make_state_json(
                last_failure={
                    "at": "2026-12-08T10:00:00Z",
                    "reason": "DeadlineExceeded",
                },
                last_growth={
                    "amountJpy": 1700.0,
                    "at": "2026-12-08T09:00:00Z",
                },
            ),
            state_generation=5,
        )
        res_ok = fake_ok.run(
            make_env(),
            make_message(cost_amount=1900, alert_threshold_exceeded=None),
        )
        self.assertTrue(res_ok.ok)
        self.assertEqual(fake_ok.disabled_projects, ["example-prod"])
        state_ok = fake_ok.parsed_state()
        self.assertEqual(
            state_ok["stopped"],
            {"amountJpy": 1900.0, "at": "2026-12-08T13:15:00Z"},
        )
        self.assertIsNone(state_ok["lastFailureNotification"])
        self.assertIsNone(state_ok["lastGrowthNotification"])

    def test_わからないで止める額より小さければ記録を変えず増え続けを見ず段だけ送る(
        self,
    ) -> None:
        stopped_at = DEFAULT_NOW - timedelta(hours=10)
        fake = FakeEnvironment(
            billing_state=BillingState.UNKNOWN,
            monthly_limit_json=json.dumps(
                {"month": "2026-12", "stop_amount_jpy": 3000}
            ),
            state_json=make_state_json(
                sent_thresholds=[],
                stopped={
                    "amountJpy": 800.0,
                    "at": stopped_at.isoformat().replace("+00:00", "Z"),
                },
                last_failure={
                    "at": "2026-12-08T01:00:00Z",
                    "reason": "PermissionDenied",
                },
            ),
            state_generation=3,
        )
        res = fake.run(
            make_env(),
            make_message(cost_amount=1050, alert_threshold_exceeded=1.0),
        )
        self.assertTrue(res.ok)
        self.assertEqual(fake.disabled_projects, [])
        self.assertEqual(len(fake.slack_messages), 1)
        self.assertIn("予算の 100% に達しました", fake.slack_messages[0])
        state = fake.parsed_state()
        # 増え続けは送られず、stopped / lastFailureNotification は残る
        self.assertEqual(
            state["stopped"],
            {
                "amountJpy": 800.0,
                "at": stopped_at.isoformat().replace("+00:00", "Z"),
            },
        )
        self.assertEqual(
            state["lastFailureNotification"],
            {"at": "2026-12-08T01:00:00Z", "reason": "PermissionDenied"},
        )
        self.assertIsNone(state["lastGrowthNotification"])
        self.assertEqual(state["sentThresholds"], ["1.0"])

    # --- 3. 試しの3通り（＋止める額未満） ---

    def test_試し1_SIMULATEがtrueなら請求確認も記録もせず停止テストを送る(
        self,
    ) -> None:
        for is_test in ("false", "true"):
            with self.subTest(is_test_target=is_test):
                fake = FakeEnvironment(billing_state=BillingState.DISABLED)
                res = fake.run(
                    make_env(SIMULATE="true", IS_TEST_TARGET=is_test),
                    make_message(cost_amount=1600, alert_threshold_exceeded=None),
                )
                self.assertTrue(res.ok)
                self.assertEqual(fake.disabled_projects, [])
                self.assertEqual(fake.checked_projects, [])
                self.assertIsNone(fake.state_json)
                self.assertFalse(
                    any(e[0] in {"read_state", "write_state"} for e in fake.events)
                )
                self.assertEqual(len(fake.slack_messages), 1)
                self.assertIn("prod の VM の停止テスト", fake.slack_messages[0])
                self.assertEqual(fake.healthcheck_calls, [FAKE_HC_URL])

    def test_試し2_使い捨てでSIMULATEがfalseなら記録せず外してテスト完了を送る(
        self,
    ) -> None:
        fake = FakeEnvironment(billing_state=BillingState.DISABLED)
        res = fake.run(
            make_env(
                TARGET_PROJECT_ID="example-test",
                IS_TEST_TARGET="true",
                SIMULATE="false",
            ),
            make_message(cost_amount=1600, alert_threshold_exceeded=None),
        )
        self.assertTrue(res.ok)
        self.assertEqual(fake.disabled_projects, ["example-test"])
        self.assertEqual(fake.checked_projects, [])
        self.assertIsNone(fake.state_json)
        self.assertFalse(
            any(e[0] in {"read_state", "write_state"} for e in fake.events)
        )
        self.assertEqual(len(fake.slack_messages), 1)
        self.assertIn("テスト用プロジェクトを止めました", fake.slack_messages[0])
        self.assertEqual(fake.healthcheck_calls, [FAKE_HC_URL])

    def test_試し3_使い捨てで外せなければ毎回失敗テスト文を送り記録は触らない(
        self,
    ) -> None:
        fake = FakeEnvironment(
            disable_error=make_named_exception("PermissionDenied")
        )
        env = make_env(
            TARGET_PROJECT_ID="example-test",
            IS_TEST_TARGET="true",
            SIMULATE="false",
        )
        res1 = fake.run(env, make_message(cost_amount=1600), now_utc=DEFAULT_NOW)
        res2 = fake.run(
            env,
            make_message(cost_amount=1600),
            now_utc=DEFAULT_NOW + timedelta(minutes=5),
        )
        self.assertFalse(res1.ok)
        self.assertFalse(res2.ok)
        self.assertEqual(res1.failed_projects, ("example-test",))
        self.assertEqual(len(fake.slack_messages), 2)
        self.assertEqual(fake.checked_projects, [])
        self.assertFalse(
            any(e[0] in {"read_state", "write_state"} for e in fake.events)
        )
        self.assertEqual(len(fake.healthcheck_calls), 2)

    def test_試しの設定で止める額より小さいときは記録せず届くたびに段を送る(
        self,
    ) -> None:
        fake = FakeEnvironment()
        env = make_env(SIMULATE="true")
        fake.run(env, make_message(cost_amount=850, alert_threshold_exceeded=0.8))
        fake.run(env, make_message(cost_amount=860, alert_threshold_exceeded=0.8))
        self.assertEqual(len(fake.slack_messages), 2)
        self.assertEqual(fake.checked_projects, [])
        self.assertFalse(
            any(e[0] in {"read_state", "write_state"} for e in fake.events)
        )

    # --- 4. 失敗の知らせ ---

    def test_失敗の知らせの6時間ルールと理由変更とSlack失敗時の扱い(self) -> None:
        t0 = DEFAULT_NOW
        fake = FakeEnvironment(
            billing_state=BillingState.ENABLED,
            disable_error=make_named_exception("PermissionDenied"),
        )
        # 1回目：すぐ送る
        fake.run(make_env(), make_message(cost_amount=1600), now_utc=t0)
        self.assertEqual(len(fake.slack_messages), 1)
        self.assertEqual(
            fake.parsed_state()["lastFailureNotification"],
            {"at": "2026-12-08T13:15:00Z", "reason": "PermissionDenied"},
        )
        self.assertEqual(len(fake.healthcheck_calls), 1)

        # 2回目（3時間後・同じ理由）：送らず時刻も書き換えないが、合図は送る
        fake.run(
            make_env(),
            make_message(cost_amount=1650),
            now_utc=t0 + timedelta(hours=3),
        )
        self.assertEqual(len(fake.slack_messages), 1)
        self.assertEqual(
            fake.parsed_state()["lastFailureNotification"],
            {"at": "2026-12-08T13:15:00Z", "reason": "PermissionDenied"},
        )
        self.assertEqual(len(fake.healthcheck_calls), 2)

        # 3回目（4時間後・理由が変わった）：6時間を待たずにすぐ送る
        fake.disable_error = make_named_exception("ServiceUnavailable")
        t_change = t0 + timedelta(hours=4)
        fake.run(make_env(), make_message(cost_amount=1700), now_utc=t_change)
        self.assertEqual(len(fake.slack_messages), 2)
        self.assertIn("一時的なエラー", fake.slack_messages[1])
        self.assertEqual(
            fake.parsed_state()["lastFailureNotification"],
            {
                "at": t_change.isoformat().replace("+00:00", "Z"),
                "reason": "ServiceUnavailable",
            },
        )

        # 4回目（さらに6時間後・同じ理由・ただし Slack 送信失敗）：時刻を書き換えず合図も送らない
        fake.fail_slack_on_calls = {3}
        t_fail_slack = t_change + timedelta(hours=6)
        fake.run(
            make_env(), make_message(cost_amount=1750), now_utc=t_fail_slack
        )
        self.assertEqual(len(fake.slack_messages), 2)
        self.assertEqual(
            fake.parsed_state()["lastFailureNotification"],
            {
                "at": t_change.isoformat().replace("+00:00", "Z"),
                "reason": "ServiceUnavailable",
            },
        )
        self.assertEqual(len(fake.healthcheck_calls), 3)

        # 5回目（その直後・Slack 回復）：前回の成功から6時間以上たっているので送り、時刻を書き換える
        fake.fail_slack_on_calls = set()
        t_recover = t_fail_slack + timedelta(minutes=1)
        fake.run(make_env(), make_message(cost_amount=1760), now_utc=t_recover)
        self.assertEqual(len(fake.slack_messages), 3)
        self.assertEqual(
            fake.parsed_state()["lastFailureNotification"],
            {
                "at": t_recover.isoformat().replace("+00:00", "Z"),
                "reason": "ServiceUnavailable",
            },
        )
        self.assertEqual(len(fake.healthcheck_calls), 4)

    def test_止められなかった理由の例外マッピングが仕様どおりである(self) -> None:
        cases = [
            ("PermissionDenied", "権限不足"),
            ("Forbidden", "権限不足"),
            ("Unauthenticated", "認証の失敗"),
            ("NotFound", "プロジェクトが見つからない"),
            ("DeadlineExceeded", "Google Cloud からの応答の時間切れ"),
            ("TimeoutError", "Google Cloud からの応答の時間切れ"),
            ("RetryError", "Google Cloud からの応答の時間切れ"),
            ("ServiceUnavailable", "Google Cloud の側の一時的なエラー"),
            ("InternalServerError", "Google Cloud の側の一時的なエラー"),
            ("TooManyRequests", "Google Cloud の側の一時的なエラー"),
            ("ResourceExhausted", "Google Cloud の側の一時的なエラー"),
            ("CustomWeirdError", "予期しないエラー"),
        ]
        for exc_name, expected_phrase in cases:
            with self.subTest(exc_name=exc_name):
                fake = FakeEnvironment(
                    billing_state=BillingState.ENABLED,
                    disable_error=make_named_exception(exc_name),
                )
                fake.run(make_env(), make_message(cost_amount=1600))
                self.assertEqual(len(fake.slack_messages), 1)
                self.assertIn(
                    f"{expected_phrase}のため支払いアカウントから切り離せませんでした。",
                    fake.slack_messages[0],
                )
                self.assertIn(
                    f"結果: 切り離しに失敗（{exc_name}）",
                    fake.slack_messages[0],
                )

    # --- 5. 増え続けの知らせ ---

    def test_増え続けの知らせの金額と時間の条件および記録の更新(self) -> None:
        t0 = DEFAULT_NOW
        fake = FakeEnvironment(
            billing_state=BillingState.DISABLED,
            state_json=make_state_json(
                stopped={
                    "amountJpy": 1600.0,
                    "at": t0.isoformat().replace("+00:00", "Z"),
                }
            ),
            state_generation=1,
        )

        # 6時間後でも増え方が ¥100 未満 -> 送らない
        fake.run(
            make_env(),
            make_message(cost_amount=1699.99),
            now_utc=t0 + timedelta(hours=6),
        )
        self.assertEqual(fake.slack_messages, [])

        # ¥100 以上増えても 6時間未満 -> 送らない
        fake.run(
            make_env(),
            make_message(cost_amount=2100),
            now_utc=t0 + timedelta(hours=5, minutes=59, seconds=59),
        )
        self.assertEqual(fake.slack_messages, [])
        self.assertEqual(len(fake.healthcheck_calls), 2)

        # 両方を満たすが Slack 送信失敗 -> 記録を書き換えず合図も送らない
        fake.fail_slack_on_calls = {1}
        t1 = t0 + timedelta(hours=6)
        fake.run(make_env(), make_message(cost_amount=2100), now_utc=t1)
        self.assertEqual(fake.slack_messages, [])
        self.assertIsNone(fake.parsed_state()["lastGrowthNotification"])
        self.assertEqual(len(fake.healthcheck_calls), 2)

        # 両方を満たし Slack 成功 -> 送り、額と時刻を記録し合図も送る
        fake.fail_slack_on_calls = set()
        fake.run(make_env(), make_message(cost_amount=2100), now_utc=t1)
        self.assertEqual(len(fake.slack_messages), 1)
        self.assertEqual(
            fake.parsed_state()["lastGrowthNotification"],
            {"at": t1.isoformat().replace("+00:00", "Z"), "amountJpy": 2100.0},
        )
        self.assertEqual(len(fake.healthcheck_calls), 3)

        # 次の増え続けは前回知らせた額（¥2,100）から ¥100 以上かつ 6時間以上後
        t2 = t1 + timedelta(hours=6)
        fake.run(make_env(), make_message(cost_amount=2199), now_utc=t2)
        self.assertEqual(len(fake.slack_messages), 1)

        fake.run(make_env(), make_message(cost_amount=2200), now_utc=t2)
        self.assertEqual(len(fake.slack_messages), 2)
        # 停止時の額は最初の ¥1,600 のまま
        self.assertIn("（停止時 ¥1,600）", fake.slack_messages[1])
        self.assertEqual(
            fake.parsed_state()["lastGrowthNotification"],
            {"at": t2.isoformat().replace("+00:00", "Z"), "amountJpy": 2200.0},
        )

    # --- 6. つなぎ直しの流れ（通し） ---

    def test_つなぎ直しの流れを通しで処理し新しい上限で再び止める(self) -> None:
        t0 = DEFAULT_NOW
        fake = FakeEnvironment(billing_state=BillingState.ENABLED)

        # 1. ¥1,600 で止める
        res1 = fake.run(make_env(), make_message(cost_amount=1600), now_utc=t0)
        self.assertTrue(res1.ok)
        self.assertEqual(fake.disabled_projects, ["example-prod"])
        self.assertEqual(
            fake.parsed_state()["stopped"],
            {"amountJpy": 1600.0, "at": t0.isoformat().replace("+00:00", "Z")},
        )

        # 2. 6時間後に ¥2,100 で増え続けの記録も付いた状態にする
        t1 = t0 + timedelta(hours=6)
        fake.run(make_env(), make_message(cost_amount=2100), now_utc=t1)
        self.assertIsNotNone(fake.parsed_state()["lastGrowthNotification"])

        # 3. その月だけの止める額（¥3,000）を置き、本番をつなぎ直す
        fake.monthly_limit_json = json.dumps(
            {"month": "2026-12", "stop_amount_jpy": 3000}
        )
        fake.billing_state = BillingState.ENABLED
        t2 = t1 + timedelta(hours=1)
        res3 = fake.run(
            make_env(),
            make_message(cost_amount=2200, alert_threshold_exceeded=None),
            now_utc=t2,
        )
        self.assertTrue(res3.ok)
        self.assertEqual(len(fake.disabled_projects), 1)
        state_after_relink = fake.parsed_state()
        self.assertIsNone(state_after_relink["stopped"])
        self.assertIsNone(state_after_relink["lastFailureNotification"])
        self.assertIsNone(state_after_relink["lastGrowthNotification"])

        # 4. 新しい上限 ¥3,000 を超えて ¥3,100 に達したらまた止める
        t3 = t2 + timedelta(hours=2)
        res4 = fake.run(
            make_env(),
            make_message(cost_amount=3100, alert_threshold_exceeded=None),
            now_utc=t3,
        )
        self.assertTrue(res4.ok)
        self.assertEqual(fake.disabled_projects, ["example-prod", "example-prod"])
        state_re_stopped = fake.parsed_state()
        self.assertEqual(
            state_re_stopped["stopped"],
            {"amountJpy": 3100.0, "at": t3.isoformat().replace("+00:00", "Z")},
        )
        self.assertIsNone(state_re_stopped["lastGrowthNotification"])
        self.assertIn("上限 ¥3,000", fake.slack_messages[-1])

    # --- 7. 月の扱い ---

    def test_今の月でない知らせでは外さずSlackにも合図にも送らない(
        self,
    ) -> None:
        boundary = datetime(2027, 1, 1, 8, 0, 0, tzinfo=timezone.utc)
        fake_at_boundary = FakeEnvironment()
        res_at = fake_at_boundary.run(
            make_env(),
            make_message(
                cost_amount=2000,
                cost_interval_start="2026-12-01T08:00:00Z",
                alert_threshold_exceeded=1.5,
            ),
            now_utc=boundary,
        )
        self.assertTrue(res_at.ignored)
        self.assertEqual(fake_at_boundary.disabled_projects, [])
        self.assertEqual(fake_at_boundary.slack_messages, [])
        self.assertEqual(fake_at_boundary.healthcheck_calls, [])

        before_boundary = datetime(2027, 1, 1, 7, 59, 59, tzinfo=timezone.utc)
        fake_before = FakeEnvironment()
        res_before = fake_before.run(
            make_env(),
            make_message(
                cost_amount=2000,
                cost_interval_start="2026-12-01T08:00:00Z",
                alert_threshold_exceeded=1.5,
            ),
            now_utc=before_boundary,
        )
        self.assertFalse(res_before.ignored)
        self.assertEqual(fake_before.disabled_projects, ["example-prod"])

    def test_記録より古いcostIntervalStartの知らせは捨てる(self) -> None:
        fake = FakeEnvironment(
            state_json=make_state_json(
                cost_interval_start="2026-12-01T08:00:00Z"
            ),
            state_generation=5,
        )
        # 2026-11-01T08:00:00Z の翌月は 2026-12-01T08:00:00Z なので、夏時間ずれ等で1時間遅れても
        # 記録（2026-12-01T08:00:00Z）より古ければ必ず捨てる
        res = fake.run(
            make_env(),
            make_message(
                cost_amount=2000,
                cost_interval_start="2026-11-01T07:00:00Z",
            ),
            now_utc=datetime(2026, 12, 1, 6, 30, 0, tzinfo=timezone.utc),
        )
        self.assertTrue(res.ignored)
        self.assertEqual(fake.disabled_projects, [])
        self.assertEqual(fake.checked_projects, [])
        self.assertEqual(fake.slack_messages, [])
        self.assertEqual(fake.healthcheck_calls, [])

    def test_新しい月の知らせは送るものがなくても空の記録をすぐに保存する(
        self,
    ) -> None:
        fake = FakeEnvironment(
            state_json=make_state_json(
                cost_interval_start="2026-11-01T08:00:00Z",
                sent_thresholds=["0.8", "1.0"],
                stopped={"amountJpy": 1600.0, "at": "2026-11-20T00:00:00Z"},
            ),
            state_generation=7,
        )
        res = fake.run(
            make_env(),
            make_message(
                cost_amount=100,
                cost_interval_start="2026-12-01T08:00:00Z",
                alert_threshold_exceeded=None,
            ),
        )
        self.assertTrue(res.ok)
        self.assertEqual(fake.slack_messages, [])
        self.assertEqual(
            fake.parsed_state(),
            {
                "costIntervalStart": "2026-12-01T08:00:00Z",
                "sentThresholds": [],
                "stopped": None,
                "stopNotificationPending": False,
                "lastFailureNotification": None,
                "lastGrowthNotification": None,
            },
        )
        self.assertEqual(fake.healthcheck_calls, [FAKE_HC_URL])

    def test_costIntervalStartが替わると送った段を数え直す(self) -> None:
        fake = FakeEnvironment(
            state_json=make_state_json(
                cost_interval_start="2026-11-01T08:00:00Z",
                sent_thresholds=["0.8", "1.0"],
            ),
            state_generation=7,
        )
        res = fake.run(
            make_env(),
            make_message(
                cost_amount=820,
                cost_interval_start="2026-12-01T08:00:00Z",
                alert_threshold_exceeded=0.8,
            ),
        )
        self.assertTrue(res.ok)
        self.assertEqual(len(fake.slack_messages), 1)
        saved = fake.parsed_state()
        self.assertEqual(saved["costIntervalStart"], "2026-12-01T08:00:00Z")
        self.assertEqual(saved["sentThresholds"], ["0.8"])

    # --- 8. その月だけの止める額（monthly-limit.json） ---

    def test_その月だけの止める額は月が合えば効き不正や月違いでは1500円で止める(
        self,
    ) -> None:
        # 月が合って 1500 より大きい整数 -> 効く
        fake_valid = FakeEnvironment(
            monthly_limit_json=json.dumps(
                {"month": "2026-12", "stop_amount_jpy": 3000}
            )
        )
        fake_valid.run(
            make_env(),
            make_message(cost_amount=2500, alert_threshold_exceeded=None),
        )
        self.assertEqual(fake_valid.disabled_projects, [])

        # 月が違う -> 既定の ¥1,500 で止め、ERROR は出さない
        fake_other_month = FakeEnvironment(
            monthly_limit_json=json.dumps(
                {"month": "2026-11", "stop_amount_jpy": 3000}
            )
        )
        fake_other_month.run(
            make_env(),
            make_message(cost_amount=1600, alert_threshold_exceeded=None),
        )
        self.assertEqual(fake_other_month.disabled_projects, ["example-prod"])
        self.assertFalse(
            any("monthly-limit.json" in line for line in fake_other_month.logs)
        )

        # 不正な値・壊れた JSON・読み取り失敗 -> 既定の ¥1,500 で止め、ERROR を出す
        invalid_cases: list[tuple[str | None, Exception | None]] = [
            (json.dumps({"month": "2026-12", "stop_amount_jpy": 1500}), None),
            (json.dumps({"month": "2026-12", "stop_amount_jpy": 1000}), None),
            (json.dumps({"month": "2026-12", "stop_amount_jpy": True}), None),
            (json.dumps({"month": "2026-12", "stop_amount_jpy": 2500.5}), None),
            ("not-json", None),
            (None, OSError("gcs read error")),
        ]
        for raw, read_err in invalid_cases:
            with self.subTest(raw=raw, read_err=read_err):
                fake = FakeEnvironment(
                    monthly_limit_json=raw,
                    monthly_limit_read_error=read_err,
                )
                fake.run(
                    make_env(),
                    make_message(cost_amount=1600, alert_threshold_exceeded=None),
                )
                self.assertEqual(fake.disabled_projects, ["example-prod"])
                self.assertTrue(
                    any(
                        line.startswith("ERROR:") and "monthly-limit.json" in line
                        for line in fake.logs
                    )
                )

    # --- 9. budgetAmount がない・不正な知らせ ---

    def test_budgetAmountが不正でも止める額以上なら止め段の知らせだけを送らない(
        self,
    ) -> None:
        bad_budgets: list[tuple[bool, object]] = [
            (False, None),
            (True, None),
            (True, True),
            (True, "1000"),
            (True, 0),
            (True, -500),
        ]
        for include, val in bad_budgets:
            with self.subTest(include=include, val=val):
                # 止める額以上 -> 止めに行く
                fake_stop = FakeEnvironment()
                res_stop = fake_stop.run(
                    make_env(),
                    make_message(
                        cost_amount=1600,
                        include_budget_amount=include,
                        budget_amount=val,
                        alert_threshold_exceeded=None,
                    ),
                )
                self.assertTrue(res_stop.ok)
                self.assertEqual(fake_stop.disabled_projects, ["example-prod"])
                self.assertTrue(
                    any(
                        line.startswith("ERROR:") and "budgetAmount" in line
                        for line in fake_stop.logs
                    )
                )

                # 80% 段 -> 送らず記録にも書かず ERROR を出し合図は送る
                fake_tier = FakeEnvironment()
                res_tier = fake_tier.run(
                    make_env(),
                    make_message(
                        cost_amount=850,
                        include_budget_amount=include,
                        budget_amount=val,
                        alert_threshold_exceeded=0.8,
                    ),
                )
                self.assertTrue(res_tier.ok)
                self.assertEqual(fake_tier.slack_messages, [])
                self.assertEqual(fake_tier.parsed_state()["sentThresholds"], [])
                self.assertEqual(fake_tier.healthcheck_calls, [FAKE_HC_URL])
                self.assertTrue(
                    any(
                        line.startswith("ERROR:") and "budgetAmount" in line
                        for line in fake_tier.logs
                    )
                )

    # --- 10. Slack 文面の完全一致・切り捨て・日本時間・エスケープ ---

    def test_全8種類のSlack文面が期待値と1字も違わない(self) -> None:
        # 1) 80%
        fake_80 = FakeEnvironment()
        fake_80.run(
            make_env(),
            make_message(
                cost_amount=850,
                budget_amount=1000,
                alert_threshold_exceeded=0.8,
            ),
        )
        expected_80 = (
            "<!channel> ⚠️ *[billing-guard] 費用が予算の 80% に達しました*\n"
            "\n"
            "2026年12月：¥850（予算 ¥1,000 / ¥1,500 で自動停止）\n"
            "まだ何も止めていません。心当たりがなければ、Google Cloud の<https://console.cloud.google.com/billing/reports|費用の内訳>を確認してください。"
        )
        self.assertEqual(fake_80.slack_messages, [expected_80])

        # 2) 100%（切り捨てと1桁月の確認も含む）
        fake_100 = FakeEnvironment()
        fake_100.run(
            make_env(),
            make_message(
                cost_amount=1050,
                budget_amount=1000,
                alert_threshold_exceeded=1.0,
            ),
        )
        expected_100 = (
            "<!channel> ⚠️ *[billing-guard] 費用が予算の 100% に達しました*\n"
            "\n"
            "2026年12月：¥1,050（予算 ¥1,000 / あと ¥450 で自動停止）\n"
            "まだ何も止めていません。早めに Google Cloud の<https://console.cloud.google.com/billing/reports|費用の内訳>で原因を確認してください。"
        )
        self.assertEqual(fake_100.slack_messages, [expected_100])

        # 切り捨て（¥1,499.9 -> ¥1,499、あと ¥1）と 1桁月（2026年1月）
        fake_floor = FakeEnvironment()
        fake_floor.run(
            make_env(),
            make_message(
                cost_amount=1499.9,
                budget_amount=1000,
                cost_interval_start="2026-01-01T08:00:00Z",
                alert_threshold_exceeded=1.0,
            ),
            now_utc=datetime(2026, 1, 15, 0, 0, 0, tzinfo=timezone.utc),
        )
        self.assertIn(
            "2026年1月：¥1,499（予算 ¥1,000 / あと ¥1 で自動停止）",
            fake_floor.slack_messages[0],
        )

        # 3) prod を止めた
        fake_stopped = FakeEnvironment()
        fake_stopped.run(
            make_env(),
            make_message(cost_amount=1600, alert_threshold_exceeded=1.5),
            now_utc=datetime(2026, 12, 8, 13, 15, 0, tzinfo=timezone.utc),
        )
        expected_stopped = (
            "<!channel> 🚨 *[billing-guard] prod の VM を止めました*\n"
            "\n"
            "¥1,600 に達したため、支払いアカウントから切り離して有料サービスを止めました。\n"
            "<https://console.cloud.google.com/billing/reports|費用の内訳>を確認し、下のメモを AI に渡して原因を調べてください（戻すときは<https://github.com/Satsuki-Labs/satsukiohta-portfolio/blob/main/infra/terraform/admin/README.md#請求が止まった後に復旧する手順|復旧手順>を確認）。\n"
            "\n"
            "```\n"
            "日時: 2026-12-08 22:15 JST\n"
            "対象: example-prod\n"
            "支払いアカウント: acct-test-001\n"
            "費用: ¥1,600（2026年12月 / 上限 ¥1,500）\n"
            "結果: 支払いアカウントから切り離し済み\n"
            "復旧手順: infra/terraform/admin/README.md「請求が止まった後に復旧する手順」\n"
            "```"
        )
        self.assertEqual(fake_stopped.slack_messages, [expected_stopped])

        # 4) prod を止められなかった
        fake_failed = FakeEnvironment(
            disable_error=make_named_exception("PermissionDenied")
        )
        fake_failed.run(
            make_env(),
            make_message(cost_amount=1600, alert_threshold_exceeded=1.5),
            now_utc=datetime(2026, 12, 8, 13, 15, 0, tzinfo=timezone.utc),
        )
        expected_failed = (
            "<!channel> 🚨 *[billing-guard] prod の VM を止められませんでした*\n"
            "\n"
            "¥1,600 に達しましたが、権限不足のため支払いアカウントから切り離せませんでした。\n"
            "急いで Google Cloud の<https://console.cloud.google.com/billing/manage|支払いアカウントの管理画面>から手動で切り離し、下のメモを AI に渡してください（<https://console.cloud.google.com/billing/reports|費用の内訳>）。\n"
            "\n"
            "```\n"
            "日時: 2026-12-08 22:15 JST\n"
            "対象: example-prod\n"
            "支払いアカウント: acct-test-001\n"
            "費用: ¥1,600（2026年12月 / 上限 ¥1,500）\n"
            "結果: 切り離しに失敗（PermissionDenied）\n"
            "ログ確認: gcloud logging read 'resource.labels.service_name=\"billing-guard\"' --project example-admin --freshness=1d\n"
            "手順書: infra/terraform/admin/README.md\n"
            "```"
        )
        self.assertEqual(fake_failed.slack_messages, [expected_failed])

        # 5) prod 停止後も費用が増え続けている
        fake_growth = FakeEnvironment(
            billing_state=BillingState.DISABLED,
            state_json=make_state_json(
                stopped={"amountJpy": 1600.0, "at": "2026-12-08T13:15:00Z"}
            ),
            state_generation=1,
        )
        fake_growth.run(
            make_env(),
            make_message(cost_amount=2100, alert_threshold_exceeded=None),
            now_utc=datetime(2026, 12, 8, 19, 15, 0, tzinfo=timezone.utc),  # 2026-12-09 04:15 JST
        )
        expected_growth = (
            "<!channel> 🚨 *[billing-guard] prod 停止後も費用が増え続けています*\n"
            "\n"
            "prod の VM を止めた後も費用が増え、¥2,100 に達しました（停止時 ¥1,600）。通知システムは自動では止まりません。\n"
            "<https://console.cloud.google.com/billing/reports|費用の内訳>で通知システム側の費用を確認し、増えていれば<https://console.cloud.google.com/billing/manage|支払いアカウントの管理画面>から手動で切り離して、下のメモを AI に渡してください。\n"
            "\n"
            "```\n"
            "日時: 2026-12-09 04:15 JST\n"
            "対象: example-admin（prod は切り離し済み）\n"
            "支払いアカウント: acct-test-001\n"
            "費用: ¥2,100（2026年12月 / 停止時 ¥1,600 / 上限 ¥1,500）\n"
            "状況: prod 停止後も費用が増加中（通知システムは自動停止しない設定）\n"
            "ログ確認: gcloud logging read 'resource.labels.service_name=\"billing-guard\"' --project example-admin --freshness=1d\n"
            "手順書: infra/terraform/admin/README.md\n"
            "```"
        )
        self.assertEqual(fake_growth.slack_messages, [expected_growth])

        # 6) 停止テスト（SIMULATE=true）
        fake_sim = FakeEnvironment()
        fake_sim.run(
            make_env(SIMULATE="true"),
            make_message(cost_amount=1600, alert_threshold_exceeded=None),
        )
        expected_sim = (
            "<!channel> 🧪 *[billing-guard / テスト] prod の VM の停止テスト*\n"
            "\n"
            "テスト設定のため、何も止めていません。本番では ¥1,600（上限 ¥1,500）で支払いアカウントから切り離し、有料サービスを止めます。"
        )
        self.assertEqual(fake_sim.slack_messages, [expected_sim])

        # 7) 使い捨てプロジェクトを止めた
        fake_test_ok = FakeEnvironment()
        fake_test_ok.run(
            make_env(
                TARGET_PROJECT_ID="example-test",
                IS_TEST_TARGET="true",
                SIMULATE="false",
            ),
            make_message(cost_amount=1600, alert_threshold_exceeded=None),
        )
        expected_test_ok = (
            "<!channel> 🧪 *[billing-guard / テスト] テスト用プロジェクトを止めました*\n"
            "\n"
            "`example-test` を支払いアカウントから実際に切り離しました（¥1,600 / 上限 ¥1,500）。\n"
            "prod の VM・通知システムに影響はありません。Google Cloud の<https://console.cloud.google.com/billing/manage|支払いアカウントの管理画面>で確認してください。"
        )
        self.assertEqual(fake_test_ok.slack_messages, [expected_test_ok])

        # 8) 使い捨てプロジェクトを止められなかった
        fake_test_fail = FakeEnvironment(
            disable_error=make_named_exception("PermissionDenied")
        )
        fake_test_fail.run(
            make_env(
                TARGET_PROJECT_ID="example-test",
                IS_TEST_TARGET="true",
                SIMULATE="false",
            ),
            make_message(cost_amount=1600, alert_threshold_exceeded=None),
        )
        expected_test_fail = (
            "<!channel> 🧪 *[billing-guard / テスト] テスト用プロジェクトを止められませんでした*\n"
            "\n"
            "¥1,600 に達しましたが、権限不足のため `example-test` を支払いアカウントから切り離せませんでした（PermissionDenied）。\n"
            "prod の VM・通知システムに影響はありません。"
        )
        self.assertEqual(fake_test_fail.slack_messages, [expected_test_fail])

    def test_Slackの値に含まれる特殊文字をエスケープする(self) -> None:
        fake = FakeEnvironment(
            disable_error=make_named_exception("Bad<Err>&Name>")
        )
        fake.run(make_env(), make_message(cost_amount=1600))
        self.assertIn(
            "結果: 切り離しに失敗（Bad&lt;Err&gt;&amp;Name&gt;）",
            fake.slack_messages[0],
        )

    # --- 11. 記録の書き込み競合・壊れた記録 ---

    def test_記録の書き込みがぶつかったら読み直して変更分だけを当て直す(
        self,
    ) -> None:
        # 初期状態は 0.8 未送信。書き込み時に別回が 0.8 を書き終えた状態に競合 ->
        # 読み直して自分の 1.0 だけを足し、両方残る。Slack は送り直さない。
        fake = FakeEnvironment(
            state_json=make_state_json(sent_thresholds=[]),
            state_generation=1,
            conflict_writes=[
                (make_state_json(sent_thresholds=["0.8"]), 2),
            ],
        )
        res = fake.run(
            make_env(),
            make_message(cost_amount=1050, alert_threshold_exceeded=1.0),
        )
        self.assertTrue(res.ok)
        self.assertEqual(len(fake.slack_messages), 1)
        self.assertEqual(
            fake.parsed_state()["sentThresholds"], ["0.8", "1.0"]
        )
        write_events = [e for e in fake.events if e[0] == "write_state"]
        self.assertEqual(len(write_events), 2)

    def test_記録の書き込みがぶつかり読み直した先が新しい月なら書かない(
        self,
    ) -> None:
        newer_state = make_state_json(
            cost_interval_start="2027-01-01T08:00:00Z",
            sent_thresholds=["0.8"],
        )
        fake = FakeEnvironment(
            state_json=make_state_json(
                cost_interval_start="2026-12-01T08:00:00Z"
            ),
            state_generation=3,
            conflict_writes=[(newer_state, 4)],
        )
        res = fake.run(
            make_env(),
            make_message(
                cost_amount=1050,
                cost_interval_start="2026-12-01T08:00:00Z",
                alert_threshold_exceeded=1.0,
            ),
        )
        self.assertTrue(res.ok)
        # 新しい月のファイルを上書きしていない
        self.assertEqual(fake.state_json, newer_state)
        write_events = [e for e in fake.events if e[0] == "write_state"]
        self.assertEqual(len(write_events), 1)

    def test_1回の知らせで2回書く道の1回目が新しい月とぶつかっても新しい月を上書きしない(
        self,
    ) -> None:
        newer_state = make_state_json(
            cost_interval_start="2027-01-01T08:00:00Z",
            sent_thresholds=["0.8"],
        )
        fake = FakeEnvironment(
            billing_state=BillingState.ENABLED,
            state_json=make_state_json(
                cost_interval_start="2026-12-01T08:00:00Z",
                sent_thresholds=[],
                stopped={"amountJpy": 1600.0, "at": "2026-12-07T00:00:00Z"},
            ),
            state_generation=3,
            conflict_writes=[(newer_state, 4)],
        )
        res = fake.run(
            make_env(),
            make_message(
                cost_amount=850,
                cost_interval_start="2026-12-01T08:00:00Z",
                alert_threshold_exceeded=0.8,
            ),
        )
        self.assertTrue(res.ok)
        self.assertEqual(len(fake.slack_messages), 1)
        self.assertIn("予算の 80% に達しました", fake.slack_messages[0])
        self.assertEqual(fake.healthcheck_calls, [FAKE_HC_URL])
        self.assertEqual(fake.state_json, newer_state)
        write_events = [e for e in fake.events if e[0] == "write_state"]
        self.assertEqual(len(write_events), 1)

    def test_書き込み競合後の読み直しが空や破損や古い月なら変更がなくても書き直す(
        self,
    ) -> None:
        cases: list[tuple[str, str | None, int]] = [
            ("missing", None, 0),
            ("broken", "not-json", 4),
            (
                "older_month",
                make_state_json(
                    cost_interval_start="2026-11-01T08:00:00Z",
                    sent_thresholds=["0.8"],
                ),
                4,
            ),
        ]
        for label, conflict_json, conflict_gen in cases:
            with self.subTest(case=label):
                fake = FakeEnvironment(
                    billing_state=BillingState.ENABLED,
                    state_json=make_state_json(
                        cost_interval_start="2026-12-01T08:00:00Z",
                        stopped={
                            "amountJpy": 1600.0,
                            "at": "2026-12-07T00:00:00Z",
                        },
                    ),
                    state_generation=3,
                    conflict_writes=[(conflict_json, conflict_gen)],
                )
                res = fake.run(
                    make_env(),
                    make_message(
                        cost_amount=200,
                        cost_interval_start="2026-12-01T08:00:00Z",
                        alert_threshold_exceeded=None,
                    ),
                )
                self.assertTrue(res.ok)
                self.assertEqual(
                    fake.parsed_state(),
                    {
                        "costIntervalStart": "2026-12-01T08:00:00Z",
                        "sentThresholds": [],
                        "stopped": None,
                        "stopNotificationPending": False,
                        "lastFailureNotification": None,
                        "lastGrowthNotification": None,
                    },
                )
                write_events = [
                    e for e in fake.events if e[0] == "write_state"
                ]
                self.assertEqual(len(write_events), 2)

    def test_新しい月の空記録保存がぶつかり同じ月なら空で上書きしない(
        self,
    ) -> None:
        concurrent_same_month = make_state_json(
            cost_interval_start="2026-12-01T08:00:00Z",
            sent_thresholds=["0.8"],
        )
        fake = FakeEnvironment(
            state_json=make_state_json(
                cost_interval_start="2026-11-01T08:00:00Z"
            ),
            state_generation=5,
            conflict_writes=[(concurrent_same_month, 6)],
        )
        res = fake.run(
            make_env(),
            make_message(
                cost_amount=850,
                cost_interval_start="2026-12-01T08:00:00Z",
                alert_threshold_exceeded=0.8,
            ),
        )
        self.assertTrue(res.ok)
        # 既に 0.8 が送られた同じ月の記録を引き継いだので、二重送信も上書きもしない
        self.assertEqual(fake.slack_messages, [])
        self.assertEqual(fake.state_json, concurrent_same_month)

    def test_競合が続くときは3回まで書き直して止める(self) -> None:
        fake = FakeEnvironment(
            state_json=make_state_json(),
            state_generation=1,
            always_conflict_write=True,
        )
        res = fake.run(
            make_env(),
            make_message(cost_amount=850, alert_threshold_exceeded=0.8),
        )
        self.assertTrue(res.ok)
        self.assertEqual(len(fake.slack_messages), 1)
        write_events = [e for e in fake.events if e[0] == "write_state"]
        # 初回1回 + 書き直し3回 = 計4回
        self.assertEqual(len(write_events), 4)
        self.assertTrue(any("retries" in line for line in fake.logs))

    def test_記録ファイルがない壊れている読めないときも止める判断を続ける(
        self,
    ) -> None:
        # ない：ERROR を出さずに止める
        fake_missing = FakeEnvironment(state_json=None, state_generation=0)
        fake_missing.run(make_env(), make_message(cost_amount=1600))
        self.assertEqual(fake_missing.disabled_projects, ["example-prod"])
        self.assertFalse(
            any("month-state.json" in line for line in fake_missing.logs)
        )

        # 壊れている：ERROR を出して空扱いし止める
        fake_broken = FakeEnvironment(state_json="not-json", state_generation=2)
        fake_broken.run(make_env(), make_message(cost_amount=1600))
        self.assertEqual(fake_broken.disabled_projects, ["example-prod"])
        self.assertTrue(
            any(
                line.startswith("ERROR:") and "month-state.json" in line
                for line in fake_broken.logs
            )
        )

        # 読めない：ERROR を出して空扱いし止める
        fake_unreadable = FakeEnvironment(
            state_read_error=OSError("read failed")
        )
        fake_unreadable.run(make_env(), make_message(cost_amount=1600))
        self.assertEqual(fake_unreadable.disabled_projects, ["example-prod"])
        self.assertTrue(
            any(
                line.startswith("ERROR:") and "month-state.json" in line
                for line in fake_unreadable.logs
            )
        )

    # --- 12. 既存仕様の維持（段の1回送信・Slack失敗時の合図・notify.json） ---

    def test_段ごとにSlackに1回だけ送り送れなかった段は次にまた送る(
        self,
    ) -> None:
        fake = FakeEnvironment(fail_slack_on_calls={1})
        res1 = fake.run(
            make_env(),
            make_message(cost_amount=850, alert_threshold_exceeded=0.8),
        )
        self.assertTrue(res1.ok)
        self.assertEqual(fake.slack_messages, [])
        self.assertEqual(fake.parsed_state()["sentThresholds"], [])
        self.assertEqual(fake.healthcheck_calls, [])

        res2 = fake.run(
            make_env(),
            make_message(cost_amount=860, alert_threshold_exceeded=0.8),
        )
        self.assertTrue(res2.ok)
        self.assertEqual(len(fake.slack_messages), 1)
        self.assertEqual(fake.parsed_state()["sentThresholds"], ["0.8"])
        self.assertEqual(len(fake.healthcheck_calls), 1)

        res3 = fake.run(
            make_env(),
            make_message(cost_amount=870, alert_threshold_exceeded=0.8),
        )
        self.assertTrue(res3.ok)
        self.assertEqual(len(fake.slack_messages), 1)
        self.assertEqual(len(fake.healthcheck_calls), 2)

    def test_しきい値も止める額も届かない知らせではSlackに送らず合図だけ送る(
        self,
    ) -> None:
        fake = FakeEnvironment()
        res = fake.run(
            make_env(),
            make_message(cost_amount=200, alert_threshold_exceeded=None),
        )
        self.assertTrue(res.ok)
        self.assertEqual(fake.disabled_projects, [])
        self.assertEqual(fake.slack_messages, [])
        self.assertEqual(fake.healthcheck_calls, [FAKE_HC_URL])

    def test_Slackに送るものがあって送れなかったときは合図を送らず停止記録は残す(
        self,
    ) -> None:
        fake = FakeEnvironment(fail_slack_on_calls={1})
        res = fake.run(
            make_env(),
            make_message(cost_amount=1600, alert_threshold_exceeded=None),
        )
        self.assertTrue(res.ok)
        self.assertEqual(fake.disabled_projects, ["example-prod"])
        self.assertEqual(fake.slack_messages, [])
        self.assertEqual(fake.healthcheck_calls, [])
        self.assertEqual(
            fake.parsed_state()["stopped"],
            {"amountJpy": 1600.0, "at": "2026-12-08T13:15:00Z"},
        )

    def test_停止の通知は送れるまで次の予算通知で再送し送れたら再送しない(
        self,
    ) -> None:
        fake = FakeEnvironment(fail_slack_on_calls={1, 2})
        for minutes, cost in ((0, 1600), (30, 1610)):
            fake.run(
                make_env(),
                make_message(cost_amount=cost, alert_threshold_exceeded=1.5),
                now_utc=DEFAULT_NOW + timedelta(minutes=minutes),
            )
        self.assertEqual(fake.slack_messages, [])
        self.assertEqual(fake.healthcheck_calls, [])

        for minutes, cost in ((60, 1620), (90, 1630)):
            fake.run(
                make_env(),
                make_message(cost_amount=cost, alert_threshold_exceeded=1.5),
                now_utc=DEFAULT_NOW + timedelta(minutes=minutes),
            )
        self.assertEqual(len(fake.slack_messages), 1)
        # 再送でも、金額と時刻は停止した時点のものにする。
        self.assertIn("prod の VM を止めました", fake.slack_messages[0])
        self.assertIn("費用: ¥1,600", fake.slack_messages[0])
        self.assertIn("日時: 2026-12-08 22:15 JST", fake.slack_messages[0])
        self.assertEqual(len(fake.healthcheck_calls), 2)
        self.assertEqual(fake.disabled_projects, ["example-prod"])

    def test_stopNotificationPendingがない古い記録では停止の通知を再送しない(self) -> None:
        fake = FakeEnvironment(
            billing_state=BillingState.DISABLED,
            state_json=make_state_json(
                stopped={"amountJpy": 1600.0, "at": "2026-12-08T10:00:00Z"}
            ),
            state_generation=1,
        )
        fake.run(make_env(), make_message(cost_amount=1610))
        self.assertEqual(fake.slack_messages, [])
        self.assertEqual(fake.healthcheck_calls, [FAKE_HC_URL])

    def test_請求の状態の確認や設定と記録の読み書きに失敗したらpingを送らない(
        self,
    ) -> None:
        cases = {
            "請求の状態が不明": {"billing_state": BillingState.UNKNOWN},
            "請求の状態の確認で例外が起きる": {"billing_state": RuntimeError("x")},
            "止める額の設定を読めない": {
                "monthly_limit_read_error": OSError("x")
            },
            "記録を読めない": {"state_read_error": OSError("x")},
            "記録を書けない": {"state_write_error": OSError("x")},
        }
        for name, kwargs in cases.items():
            with self.subTest(name):
                fake = FakeEnvironment(**kwargs)
                res = fake.run(
                    make_env(),
                    make_message(cost_amount=200, alert_threshold_exceeded=None),
                )
                self.assertTrue(res.ok)
                self.assertEqual(fake.disabled_projects, [])
                self.assertEqual(fake.healthcheck_calls, [])

    def test_記録を書けなくても止める額以上なら請求を止めて停止の通知を送る(self) -> None:
        newer = make_state_json(cost_interval_start="2027-01-01T08:00:00Z")
        cases = {
            "書き込みが失敗する": {"state_write_error": OSError("x")},
            "記録が新しい月に進んでいる": {
                "state_json": make_state_json(),
                "state_generation": 1,
                "conflict_writes": [(newer, 2)],
            },
        }
        for name, kwargs in cases.items():
            with self.subTest(name):
                fake = FakeEnvironment(**kwargs)
                fake.run(make_env(), make_message(cost_amount=1600))
                self.assertEqual(fake.disabled_projects, ["example-prod"])
                self.assertEqual(len(fake.slack_messages), 1)
                self.assertIn("prod の VM を止めました", fake.slack_messages[0])

    def test_設定ファイルがなくても止める額以上なら請求を外し停止を記録する(
        self,
    ) -> None:
        for bad_config in [
            "__MISSING__",
            "not-json",
            '{"slack_webhook_url": ""}',
        ]:
            fake = FakeEnvironment(notify_json=bad_config)
            res = fake.run(
                make_env(),
                make_message(cost_amount=1500, alert_threshold_exceeded=1.5),
            )
            self.assertTrue(res.ok)
            self.assertEqual(fake.disabled_projects, ["example-prod"])
            self.assertEqual(fake.slack_messages, [])
            self.assertEqual(fake.healthcheck_calls, [])
            self.assertEqual(
                fake.parsed_state()["stopped"],
                {"amountJpy": 1500.0, "at": "2026-12-08T13:15:00Z"},
            )

    def test_設定ファイルの_URL_が_https_でなければ_Slack_にも合図にも送らない(
        self,
    ) -> None:
        for bad_config in [
            '{"slack_webhook_url": "http://example.invalid/slack", '
            '"healthcheck_url": "https://example.invalid/healthcheck"}',
            '{"slack_webhook_url": "https://example.invalid/slack", '
            '"healthcheck_url": "http://example.invalid/healthcheck"}',
        ]:
            fake = FakeEnvironment(notify_json=bad_config)
            res = fake.run(
                make_env(),
                make_message(cost_amount=1500, alert_threshold_exceeded=1.5),
            )
            self.assertTrue(res.ok)
            self.assertEqual(fake.disabled_projects, ["example-prod"])
            self.assertEqual(fake.slack_messages, [])
            self.assertEqual(fake.healthcheck_calls, [])


if __name__ == "__main__":
    unittest.main()
