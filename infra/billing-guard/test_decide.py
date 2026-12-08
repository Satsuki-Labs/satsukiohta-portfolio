"""decide.py の単体テスト（標準ライブラリのみ、外部通信なし）。"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
import unittest

from decide import StateConflictError, handle_event

FAKE_SLACK_URL = "https://example.invalid/slack"
FAKE_HC_URL = "https://example.invalid/healthcheck"
DEFAULT_INTERVAL = "2026-12-01T08:00:00Z"
DEFAULT_NOW = datetime(2026, 12, 15, 0, 0, 0, tzinfo=timezone.utc)


def make_env(**overrides: str) -> dict[str, str]:
    base = {
        "TARGET_PROJECTS": "proj-prod,proj-admin",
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
    cost_amount: float | int = 1500,
    budget_amount: float | int = 1000,
    currency_code: str = "JPY",
    cost_interval_start: str = DEFAULT_INTERVAL,
    alert_threshold_exceeded: float | None = 1.5,
    budget_id: str = "budget-test-001",
    billing_account_id: str = "acct-test-001",
) -> dict[str, object]:
    payload: dict[str, object] = {
        "budgetDisplayName": "portfolio",
        "costAmount": cost_amount,
        "budgetAmount": budget_amount,
        "currencyCode": currency_code,
        "costIntervalStart": cost_interval_start,
    }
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


class FakeEnvironment:
    """外部 I/O を記録するテスト用の偽実装。"""

    def __init__(
        self,
        *,
        notify_json: str | None = None,
        state_json: str | None = None,
        state_generation: int = 0,
        billing_enabled: dict[str, bool] | None = None,
        check_error_projects: set[str] | None = None,
        disable_error_projects: set[str] | None = None,
        fail_slack_on_calls: set[int] | None = None,
        state_conflict_on_write: bool = False,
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
        self.state_json = state_json
        self.state_generation = state_generation
        self.billing_enabled = (
            {"proj-prod": True, "proj-admin": True}
            if billing_enabled is None
            else dict(billing_enabled)
        )
        self.check_error_projects = set(check_error_projects or ())
        self.disable_error_projects = set(disable_error_projects or ())
        self.fail_slack_on_calls = set(fail_slack_on_calls or ())
        self.state_conflict_on_write = state_conflict_on_write

        self.events: list[tuple[str, object]] = []
        self.slack_messages: list[str] = []
        self.healthcheck_calls: list[str] = []
        self.disabled_projects: list[str] = []
        self.logs: list[str] = []
        self._slack_attempt = 0

    def read_config(self, bucket: str, name: str) -> str | None:
        self.events.append(("read_config", (bucket, name)))
        if self.notify_json == "__MISSING__":
            return None
        return self.notify_json

    def read_state(self, bucket: str, name: str) -> tuple[str | None, int]:
        self.events.append(("read_state", (bucket, name)))
        return self.state_json, self.state_generation

    def write_state(
        self, bucket: str, name: str, content: str, if_generation_match: int
    ) -> None:
        self.events.append(
            ("write_state", (bucket, name, if_generation_match, content))
        )
        if self.state_conflict_on_write:
            raise StateConflictError("generation mismatch")
        self.state_json = content
        self.state_generation += 1

    def is_billing_enabled(self, project_id: str) -> bool:
        self.events.append(("is_billing_enabled", project_id))
        if project_id in self.check_error_projects:
            raise RuntimeError("billing check error")
        return self.billing_enabled.get(project_id, False)

    def disable_billing(self, project_id: str) -> None:
        self.events.append(("disable_billing", project_id))
        if project_id in self.disable_error_projects:
            raise RuntimeError("disable error")
        self.disabled_projects.append(project_id)
        self.billing_enabled[project_id] = False

    def send_slack(self, webhook_url: str, text: str) -> None:
        self._slack_attempt += 1
        self.events.append(("send_slack", text))
        if self._slack_attempt in self.fail_slack_on_calls:
            raise OSError("slack send failed")
        self.slack_messages.append(text)

    def send_healthcheck(self, url: str) -> None:
        self.events.append(("send_healthcheck", url))
        self.healthcheck_calls.append(url)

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
            is_billing_enabled=self.is_billing_enabled,
            disable_billing=self.disable_billing,
            send_slack=self.send_slack,
            send_healthcheck=self.send_healthcheck,
            log=self.logs.append,
        )


class TestBillingGuardDecide(unittest.TestCase):
    def test_止める額未満の知らせでは請求を外さず止める額以上なら請求を外す(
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
        self.assertEqual(
            fake_at.disabled_projects, ["proj-prod", "proj-admin"]
        )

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
            make_env(TARGET_PROJECTS=""),
            make_env(TARGET_PROJECTS="proj-prod,"),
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

    def test_SIMULATEがtrueのときは請求を外さずログとSlackと合図を送る(
        self,
    ) -> None:
        fake = FakeEnvironment()
        res = fake.run(
            make_env(SIMULATE="true"),
            make_message(cost_amount=1600, alert_threshold_exceeded=None),
        )
        self.assertTrue(res.ok)
        self.assertEqual(fake.disabled_projects, [])
        self.assertEqual(len(fake.slack_messages), 2)
        self.assertEqual(fake.healthcheck_calls, [FAKE_HC_URL])
        self.assertTrue(
            any("simulate_disable" in line for line in fake.logs)
        )

    def test_SIMULATEがfalseなら大文字が混じっても請求を外す(self) -> None:
        fake = FakeEnvironment()
        res = fake.run(
            make_env(SIMULATE="FaLsE"),
            make_message(cost_amount=1600, alert_threshold_exceeded=None),
        )
        self.assertTrue(res.ok)
        self.assertEqual(
            fake.disabled_projects, ["proj-prod", "proj-admin"]
        )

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

    def test_対象プロジェクトを一覧の順番どおりに処理する(self) -> None:
        fake = FakeEnvironment(
            billing_enabled={"proj-a": True, "proj-b": True, "proj-c": True}
        )
        res = fake.run(
            make_env(TARGET_PROJECTS="proj-a,proj-b,proj-c"),
            make_message(cost_amount=1800, alert_threshold_exceeded=None),
        )
        self.assertTrue(res.ok)
        self.assertEqual(
            fake.disabled_projects, ["proj-a", "proj-b", "proj-c"]
        )

    def test_1500円未満では外さずしきい値の段をSlackに送って記録し合図を送る(
        self,
    ) -> None:
        fake = FakeEnvironment()
        res1 = fake.run(
            make_env(),
            make_message(cost_amount=850, alert_threshold_exceeded=0.8),
        )
        self.assertTrue(res1.ok)
        self.assertEqual(fake.disabled_projects, [])
        self.assertEqual(len(fake.slack_messages), 1)
        self.assertIn("80%", fake.slack_messages[0])
        self.assertEqual(
            json.loads(fake.state_json or "{}")["thresholds"], ["0.8"]
        )
        self.assertEqual(fake.healthcheck_calls, [FAKE_HC_URL])

        res2 = fake.run(
            make_env(),
            make_message(cost_amount=1050, alert_threshold_exceeded=1.0),
        )
        self.assertTrue(res2.ok)
        self.assertEqual(fake.disabled_projects, [])
        self.assertEqual(len(fake.slack_messages), 2)
        self.assertIn("100%", fake.slack_messages[1])
        self.assertEqual(
            json.loads(fake.state_json or "{}")["thresholds"], ["0.8", "1.0"]
        )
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

    def test_しきい値の段の記録を請求を外し始める前に済ませる(self) -> None:
        fake = FakeEnvironment()
        res = fake.run(
            make_env(),
            make_message(cost_amount=1500, alert_threshold_exceeded=1.5),
        )
        self.assertTrue(res.ok)
        names = [e[0] for e in fake.events]
        write_idx = names.index("write_state")
        first_check_idx = names.index("is_billing_enabled")
        first_disable_idx = names.index("disable_billing")
        self.assertLess(write_idx, first_check_idx)
        self.assertLess(write_idx, first_disable_idx)

    def test_1つ目のプロジェクトの結果をSlackに送ってから2つ目を外しにいく(
        self,
    ) -> None:
        fake = FakeEnvironment()
        res = fake.run(
            make_env(),
            make_message(cost_amount=1500, alert_threshold_exceeded=None),
        )
        self.assertTrue(res.ok)
        order = [
            (name, arg)
            for name, arg in fake.events
            if name in {"disable_billing", "send_slack", "send_healthcheck"}
        ]
        self.assertEqual(order[0], ("disable_billing", "proj-prod"))
        self.assertEqual(order[1][0], "send_slack")
        self.assertIn("proj-prod", str(order[1][1]))
        self.assertEqual(order[2], ("disable_billing", "proj-admin"))
        self.assertEqual(order[3][0], "send_slack")
        self.assertIn("proj-admin", str(order[3][1]))
        self.assertEqual(order[4], ("send_healthcheck", FAKE_HC_URL))

    def test_合図はすべてのプロジェクト処理とSlack送信の後に1回送る(
        self,
    ) -> None:
        fake = FakeEnvironment()
        res = fake.run(
            make_env(),
            make_message(cost_amount=1700, alert_threshold_exceeded=1.5),
        )
        self.assertTrue(res.ok)
        self.assertEqual(fake.healthcheck_calls, [FAKE_HC_URL])
        self.assertEqual(fake.events[-1], ("send_healthcheck", FAKE_HC_URL))

    def test_1つ目のプロジェクトで失敗しても2つ目を処理し最後に失敗を返す(
        self,
    ) -> None:
        fake = FakeEnvironment(disable_error_projects={"proj-prod"})
        res = fake.run(
            make_env(),
            make_message(cost_amount=1600, alert_threshold_exceeded=None),
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.failed_projects, ("proj-prod",))
        self.assertEqual(fake.disabled_projects, ["proj-admin"])
        self.assertEqual(len(fake.slack_messages), 2)
        self.assertIn("失敗", fake.slack_messages[0])
        self.assertIn("外した", fake.slack_messages[1])

    def test_請求が有効か確かめる処理が失敗したら有効とみなして外しにいく(
        self,
    ) -> None:
        fake = FakeEnvironment(check_error_projects={"proj-prod"})
        res = fake.run(
            make_env(),
            make_message(cost_amount=1600, alert_threshold_exceeded=None),
        )
        self.assertTrue(res.ok)
        self.assertEqual(
            fake.disabled_projects, ["proj-prod", "proj-admin"]
        )

    def test_請求がもう外れているプロジェクトには何もしない(self) -> None:
        fake = FakeEnvironment(
            billing_enabled={"proj-prod": False, "proj-admin": False}
        )
        res = fake.run(
            make_env(),
            make_message(cost_amount=1800, alert_threshold_exceeded=None),
        )
        self.assertTrue(res.ok)
        self.assertEqual(fake.disabled_projects, [])
        self.assertEqual(fake.slack_messages, [])
        self.assertEqual(fake.healthcheck_calls, [FAKE_HC_URL])

    def test_今の月でない知らせでは外さずSlackにも合図にも送らない(
        self,
    ) -> None:
        # 翌月の同じ日時ちょうどは「今の月でない」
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

        # 境目の1秒前はまだ「今の月」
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
        self.assertEqual(
            fake_before.disabled_projects, ["proj-prod", "proj-admin"]
        )

    def test_段ごとにSlackに1回だけ送り送れなかった段は次にまた送る(
        self,
    ) -> None:
        # 1回目は Slack 送信に失敗 -> sent.json には記録されず、合図も送らない
        fake = FakeEnvironment(fail_slack_on_calls={1})
        res1 = fake.run(
            make_env(),
            make_message(cost_amount=850, alert_threshold_exceeded=0.8),
        )
        self.assertTrue(res1.ok)
        self.assertEqual(fake.slack_messages, [])
        self.assertIsNone(fake.state_json)
        self.assertEqual(fake.healthcheck_calls, [])

        # 2回目は成功 -> Slack に1回送り、sent.json に記録し、合図を送る
        res2 = fake.run(
            make_env(),
            make_message(cost_amount=860, alert_threshold_exceeded=0.8),
        )
        self.assertTrue(res2.ok)
        self.assertEqual(len(fake.slack_messages), 1)
        self.assertEqual(
            json.loads(fake.state_json or "{}")["thresholds"], ["0.8"]
        )
        self.assertEqual(len(fake.healthcheck_calls), 1)

        # 3回目は同じ段なので Slack に送らず、合図だけ送る
        res3 = fake.run(
            make_env(),
            make_message(cost_amount=870, alert_threshold_exceeded=0.8),
        )
        self.assertTrue(res3.ok)
        self.assertEqual(len(fake.slack_messages), 1)
        self.assertEqual(len(fake.healthcheck_calls), 2)

    def test_sent_jsonの世代競合ではSlackを送り直さずログを出す(self) -> None:
        fake = FakeEnvironment(state_conflict_on_write=True)
        res = fake.run(
            make_env(),
            make_message(cost_amount=850, alert_threshold_exceeded=0.8),
        )
        self.assertTrue(res.ok)
        self.assertEqual(len(fake.slack_messages), 1)
        self.assertTrue(any("conflict" in line for line in fake.logs))

    def test_costIntervalStartが替わると送った段を数え直す(self) -> None:
        fake = FakeEnvironment(
            state_json=json.dumps(
                {
                    "costIntervalStart": "2026-11-01T08:00:00Z",
                    "thresholds": ["0.8", "1.0", "1.5"],
                }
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
        saved = json.loads(fake.state_json or "{}")
        self.assertEqual(saved["costIntervalStart"], "2026-12-01T08:00:00Z")
        self.assertEqual(saved["thresholds"], ["0.8"])
        write_events = [e for e in fake.events if e[0] == "write_state"]
        self.assertEqual(write_events[0][1][2], 7)

    def test_Slackに送るものがあって送れなかったときは合図を送らない(
        self,
    ) -> None:
        # 2回目の Slack 送信（proj-admin の結果）に失敗
        fake = FakeEnvironment(fail_slack_on_calls={2})
        res = fake.run(
            make_env(),
            make_message(cost_amount=1600, alert_threshold_exceeded=None),
        )
        self.assertTrue(res.ok)
        self.assertEqual(
            fake.disabled_projects, ["proj-prod", "proj-admin"]
        )
        self.assertEqual(len(fake.slack_messages), 1)
        self.assertEqual(fake.healthcheck_calls, [])

    def test_設定ファイルがなくても止める額以上なら請求を外す(self) -> None:
        for bad_config in ["__MISSING__", "not-json", '{"slack_webhook_url": ""}']:
            fake = FakeEnvironment(notify_json=bad_config)
            res = fake.run(
                make_env(),
                make_message(cost_amount=1500, alert_threshold_exceeded=1.5),
            )
            self.assertTrue(res.ok)
            self.assertEqual(
                fake.disabled_projects, ["proj-prod", "proj-admin"]
            )
            self.assertEqual(fake.slack_messages, [])
            self.assertEqual(fake.healthcheck_calls, [])

    def test_設定ファイルの_URL_が_https_でなければ_Slack_にも合図にも送らない(self) -> None:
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
            self.assertEqual(
                fake.disabled_projects, ["proj-prod", "proj-admin"]
            )
            self.assertEqual(fake.slack_messages, [])
            self.assertEqual(fake.healthcheck_calls, [])


if __name__ == "__main__":
    unittest.main()
