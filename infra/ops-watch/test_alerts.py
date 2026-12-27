"""外部サービスを使わず、ops-watch の見覚えのない変更・ログイン通知と自動停止を確かめる。"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest

from alerts import (
    Finding,
    format_auto_stop_requested_slack,
    format_button_flood_slack,
    format_button_unhealthy_slack,
    format_intrusion_first_slack,
    format_intrusion_second_slack,
    format_stop_not_completed_slack,
    format_vm_stopped_slack,
)
from decide import StateConflictError, format_outage_slack, handle_request, parse_env
from issues import format_utc

NOW = datetime(2026, 12, 28, 13, 15, tzinfo=timezone.utc)
EGRESS_SA = "egress-guard@example-admin.iam.gserviceaccount.com"
BUTTON_URL = "https://ops-button.example.invalid"

ENV = {
    "PROD_PROJECT_ID": "example-prod",
    "VM_ZONE": "us-west1-b",
    "VM_NAME": "example-web",
    "ADMIN_PROJECT_ID": "example-admin",
    "MODE": "on",
    "SITE_URL": "https://check.example.invalid/api/health",
    "LOG_HEARTBEAT_FILTER": "",
    "ISSUE_REPO": "example-org/example-ops",
    "EGRESS_GUARD_EMAIL": EGRESS_SA,
    "CONFIG_BUCKET": "bucket-config",
    "STATE_BUCKET": "bucket-state",
    "BUTTON_URL": BUTTON_URL,
    "AUTO_STOP": "true",
    "TEST_ALERT": "",
    "PROD_DETECT": "false",
    "KNOWN_LOGINS": "[]",
    "RELEASE_REPO": "example-org/example-site",
    "DEPLOY_APPROVER_ID": "",
}


def make_http_error(status_code: int, message: str = "http_error") -> Exception:
    exc = RuntimeError(message)
    exc.response = SimpleNamespace(status_code=status_code)
    return exc


class FakeApi:
    def __init__(self, *, now: datetime = NOW):
        self.now = now
        self.started = now - timedelta(days=2)
        self.site_ok = True
        self.site_error = "HTTP 503"
        self.vm_status = "RUNNING"
        self.vm_id = "1234567890"
        self.vm_error: Exception | None = None

        self.state: dict = {"mode": "on", "tokenCheckedAt": format_utc(now)}
        self.generation = 1
        self.write_count = 0
        self.write_state_errors: list[Exception | None] = []
        self.write_conflict = False

        self.egress_state: dict | None = None
        self.month_state: dict | None = None
        self.stop_audit_logs: list[dict] = []
        self.recent_audit_logs: list[dict] = []
        self.ram_used: int | None = 512 * 1024**2
        self.ram_size: int | None = 1024 * 1024**2
        self.sent_bytes_60m: int = 10 * 1024**2

        self.button_state: dict | None = {"acks": {}, "stops": [], "seen": {}}
        self.button_state_error: Exception | None = None
        self.button_state_reads = 0
        self.on_button_state_read = None
        self.button_health_ok = True
        self.button_health_error: Exception | None = None
        self.button_request_count = 12
        self.button_request_count_error: Exception | None = None

        self.config: dict = {
            "slack_webhook_url": "https://example.invalid/slack",
            "healthcheck_url": "https://example.invalid/hc",
            "github_token": "tok_example_value",
        }

        self.reset_calls = 0
        self.stop_calls = 0
        self.stop_error: Exception | None = None
        self.slack_messages: list[tuple[datetime, str, list | None]] = []
        self.slack_error: Exception | None = None
        self.pings = 0

        self.issues: list[dict] = []
        self.github_close_error: Exception | None = None
        self.logs: list[str] = []

    def advance(self, **kwargs) -> None:
        self.now += timedelta(**kwargs)

    def run(self, env: dict | None = None, detectors=()) -> int:
        return handle_request(
            ENV if env is None else env,
            lambda cfg: self,
            lambda: self.now,
            self.logs.append,
            detectors=detectors,
        )

    def check_site(self, url: str) -> tuple[bool, str | None]:
        return (True, None) if self.site_ok else (False, self.site_error)

    def get_vm(self) -> dict:
        if self.vm_error is not None:
            raise self.vm_error
        return {
            "id": self.vm_id,
            "status": self.vm_status,
            "lastStartTimestamp": format_utc(self.started),
        }

    def reset_vm(self) -> None:
        self.reset_calls += 1

    def stop_vm(self) -> None:
        self.stop_calls += 1
        if self.stop_error is not None:
            raise self.stop_error

    def check_button_health(self, url: str) -> bool:
        if self.button_health_error is not None:
            raise self.button_health_error
        return self.button_health_ok

    def read_button_state(self) -> dict | None:
        self.button_state_reads += 1
        if self.on_button_state_read is not None:
            self.on_button_state_read(self)
        if self.button_state_error is not None:
            raise self.button_state_error
        return deepcopy(self.button_state)

    def read_button_request_count(self, start: datetime, end: datetime) -> int:
        if self.button_request_count_error is not None:
            raise self.button_request_count_error
        return self.button_request_count

    def read_state(self) -> tuple[dict, int]:
        return deepcopy(self.state), self.generation

    def write_state(self, state: dict, generation: int) -> int:
        if self.write_state_errors:
            err = self.write_state_errors.pop(0)
            if err is not None:
                raise err
        if self.write_conflict or generation != self.generation:
            raise StateConflictError
        self.state = deepcopy(state)
        self.generation += 1
        self.write_count += 1
        return self.generation

    def read_egress_state(self) -> dict | None:
        return deepcopy(self.egress_state)

    def read_month_state(self) -> dict | None:
        return deepcopy(self.month_state)

    def list_stop_audit_logs(self, instance_id: str, start: datetime) -> list[dict]:
        return deepcopy(self.stop_audit_logs)

    def list_recent_audit_logs(self, instance_id: str, start: datetime) -> list[dict]:
        return deepcopy(self.recent_audit_logs)

    def read_memory_metrics(self, instance_id: str, start: datetime, end: datetime):
        return self.ram_used, self.ram_size

    def read_sent_bytes(self, instance_id: str, start: datetime, end: datetime) -> int:
        return self.sent_bytes_60m

    def read_config(self) -> dict:
        return deepcopy(self.config)

    def slack(self, url: str, text: str, blocks=None) -> None:
        if self.slack_error is not None:
            raise self.slack_error
        self.slack_messages.append((self.now, text, deepcopy(blocks)))

    def ping(self, url: str) -> None:
        self.pings += 1

    def check_github_token(self, token: str) -> str | None:
        return None

    def find_issue(self, token: str, marker_tag: str) -> int | None:
        return next((i["number"] for i in self.issues if marker_tag in i["body"]), None)

    def create_issue(self, token: str, title: str, body: str) -> dict:
        num = len(self.issues) + 1
        self.issues.append({
            "number": num,
            "title": title,
            "body": body,
            "comments": [],
            "closed": False,
        })
        return {"number": num}

    def create_comment(self, token: str, number: int, body: str) -> None:
        for issue in self.issues:
            if issue["number"] == number:
                issue["comments"].append(body)
                return
        raise RuntimeError("issue_not_found")

    def close_issue(self, token: str, number: int) -> None:
        if self.github_close_error is not None:
            raise self.github_close_error
        for issue in self.issues:
            if issue["number"] == number:
                issue["closed"] = True
                return
        raise RuntimeError("issue_not_found")


def vm_finding(key: str = "login-1", desc: str = "unknown ssh login", *, category: int = 1, stop_eligible: bool = True):
    return Finding(
        key=key,
        category=category,
        occurred_at=NOW - timedelta(minutes=1),
        description=desc,
        stop_eligible=stop_eligible,
    )


def first_alert_id(api: FakeApi) -> str:
    return next(iter(api.state["alerts"].keys()))


class OpsWatchAlertsTest(unittest.TestCase):
    # 1. 見つけたら 1 通目を送り、返事がなければ約 5 分後に 2 通目を送り、約 10 分後に停止を 1 回要求し、次の実行で止まったことを知らせる
    def test_検知から1通目と5分後の2通目と10分後の自動停止と停止確認まで順に進む(self):
        a = FakeApi()
        self.assertEqual(a.run(detectors=(lambda api, now: [vm_finding()],)), 200)
        self.assertEqual((len(a.slack_messages), a.stop_calls, len(a.issues)), (1, 0, 1))
        self.assertIsNotNone(a.slack_messages[0][2])

        # 5 分後：2 通目
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual((len(a.slack_messages), a.stop_calls), (2, 0))
        self.assertIn("【再通知】", a.slack_messages[1][1])

        # 10 分後：停止を 1 回要求し、要求したことを通知
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual((a.stop_calls, len(a.slack_messages)), (1, 3))
        self.assertIn("停止を要求しました", a.slack_messages[2][1])

        # 次の実行：VM が TERMINATED なら停止確認を通知
        a.advance(minutes=5)
        a.vm_status = "TERMINATED"
        self.assertEqual(a.run(), 200)
        self.assertEqual((a.stop_calls, len(a.slack_messages)), (1, 4))
        self.assertIn("停止を確認しました（自動停止）", a.slack_messages[3][1])
        self.assertFalse(a.issues[0]["closed"])

    # 2. 1 通目の後、または 2 通目の後に「自分の操作」が押されたら、停止せず、Issue に書いて閉じる
    def test_1通目または2通目の後に自分の操作が押されたら停止せずIssueに書いて閉じる(self):
        for ack_after_second in (False, True):
            with self.subTest(ack_after_second=ack_after_second):
                a = FakeApi()
                a.run(detectors=(lambda api, now: [vm_finding()],))
                aid = first_alert_id(a)
                if ack_after_second:
                    a.advance(minutes=5)
                    a.run()
                    self.assertEqual(len(a.slack_messages), 2)

                a.advance(minutes=5)
                a.button_state["acks"][aid] = format_utc(a.now - timedelta(minutes=1))
                # クローズ失敗時はハートビートを止め、次の実行で閉じる
                a.github_close_error = make_http_error(503)
                self.assertEqual(a.run(), 500)
                self.assertEqual(a.stop_calls, 0)
                self.assertFalse(a.issues[0]["closed"])

                a.advance(minutes=5)
                a.github_close_error = None
                self.assertEqual(a.run(), 200)
                self.assertEqual(a.stop_calls, 0)
                self.assertTrue(a.issues[0]["closed"])
                self.assertTrue(any("自分の操作" in c for c in a.issues[0]["comments"]))

    # 3. 自動停止が無効なら、停止せず、止めるはずだった時刻を状態、Issue、ログに残す。後から有効にしても、その通知では停止しない
    def test_自動停止が無効なら停止せずwouldStopとIssueとログに記録し後から有効にしても停止しない(self):
        env_off = ENV | {"AUTO_STOP": "false"}
        a = FakeApi()
        a.run(env_off, detectors=(lambda api, now: [vm_finding()],))
        a.advance(minutes=5)
        a.run(env_off)
        # 10 分後に AUTO_STOP を true にしても、この通知では停止しない
        a.advance(minutes=5)
        self.assertEqual(a.run(ENV), 200)
        self.assertEqual(a.stop_calls, 0)
        self.assertEqual(len(a.state["wouldStop"]), 1)
        self.assertTrue(any("would_stop" in line for line in a.logs))
        self.assertTrue(any("自動停止が有効であれば" in c for c in a.issues[0]["comments"]))

    def test_返事を待つ間に自動停止を無効にしたら停止を要求しない(self):
        env_off = ENV | {"AUTO_STOP": "false"}
        # 1 通目の後と、停止の要求が失敗してやり直している間のどちらでもやめる
        a = FakeApi()
        a.run(detectors=(lambda api, now: [vm_finding()],))
        a.advance(minutes=5)
        a.run(env_off)
        self.assertIn("自動では停止しません", a.slack_messages[1][2][0]["text"]["text"])
        a.advance(minutes=5)
        self.assertEqual(a.run(env_off), 200)
        self.assertEqual((a.stop_calls, len(a.state["wouldStop"])), (0, 1))

        b = FakeApi()
        b.stop_error = make_http_error(503)
        b.run(detectors=(lambda api, now: [vm_finding()],))
        for _ in range(2):
            b.advance(minutes=5)
            b.run()
        self.assertEqual(b.stop_calls, 1)
        b.advance(minutes=5)
        self.assertEqual(b.run(env_off), 200)
        self.assertEqual(b.stop_calls, 1)

    def test_自動停止の後に自分の操作が押されたらIssueを閉じる(self):
        a = FakeApi()
        a.run(detectors=(lambda api, now: [vm_finding()],))
        aid = first_alert_id(a)
        for _ in range(2):
            a.advance(minutes=5)
            a.run()
        a.vm_status = "TERMINATED"
        a.advance(minutes=5)
        a.run()
        self.assertFalse(a.issues[0]["closed"])
        a.button_state["acks"][aid] = format_utc(a.now)
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertTrue(a.issues[0]["closed"])
        self.assertEqual((a.stop_calls, len(a.slack_messages)), (1, 4))

    def test_止まらなかったボタン停止から30分を過ぎて別の理由で止まったら通知する(self):
        for result in ("failed", "accepted"):
            for runs_before_stop in (0, 1):
                with self.subTest(result=result, runs_before_stop=runs_before_stop):
                    a = FakeApi()
                    a.button_state["stops"] = [
                        {"at": format_utc(a.now), "alertId": "pinned", "result": result}
                    ]
                    a.advance(minutes=5)
                    a.run()
                    self.assertEqual(len(a.slack_messages), 1)
                    a.advance(minutes=25)
                    for _ in range(runs_before_stop):
                        a.advance(minutes=5)
                        a.run()
                    a.vm_status, a.site_ok = "TERMINATED", False
                    for _ in range(2):
                        a.advance(minutes=5)
                        a.run()
                    self.assertEqual((a.reset_calls, len(a.slack_messages)), (0, 2))
                    self.assertIn("停止操作の記録がない", a.slack_messages[1][1])

    def test_やり直した停止が受け付けられても要求の通知を重ねず期限切れなら要求の記録を残さない(self):
        a = FakeApi()
        a.stop_error = make_http_error(503)
        a.run(detectors=(lambda api, now: [vm_finding()],))
        for _ in range(2):
            a.advance(minutes=5)
            a.run()
        self.assertEqual((a.stop_calls, len(a.slack_messages)), (1, 2))
        a.stop_error = None
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual((a.stop_calls, len(a.slack_messages)), (2, 3))
        self.assertIn("止まっていません", a.slack_messages[2][1])
        self.assertTrue(any("停止を要求しました。" in c for c in a.issues[0]["comments"]))

        b = FakeApi()
        b.run(detectors=(lambda api, now: [vm_finding()],))
        b.advance(minutes=5)
        b.run()
        b.advance(minutes=5)
        reads = b.button_state_reads

        def slow_second_read(api):
            if api.button_state_reads == reads + 2:
                api.advance(seconds=140)

        b.on_button_state_read = slow_second_read
        b.run()
        self.assertEqual(b.stop_calls, 0)
        self.assertIsNone(b.state["alerts"][first_alert_id(b)]["stopRequestedAt"])

    # 4. 1 通目か 2 通目を送れなければ、送れてから時間を数える
    def test_1通目や2通目の送信に失敗したら送れた時刻から時間を数える(self):
        a = FakeApi()
        a.slack_error = OSError("slack_down")
        self.assertEqual(a.run(detectors=(lambda api, now: [vm_finding()],)), 500)
        self.assertEqual(len(a.slack_messages), 0)

        # 5 分後に Slack 回復 → ここで 1 通目が送られる
        a.advance(minutes=5)
        a.slack_error = None
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.slack_messages), 1)

        # 1 通目から 3 分後では 2 通目を送らない
        a.advance(minutes=3)
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.slack_messages), 1)

        # 1 通目から 5 分後で 2 通目送信に失敗
        a.advance(minutes=2)
        a.slack_error = OSError("slack_down")
        self.assertEqual(a.run(), 500)
        self.assertEqual((len(a.slack_messages), a.stop_calls), (1, 0))

        # さらに 5 分後に回復 → 2 通目が送られるが、まだ停止しない
        a.advance(minutes=5)
        a.slack_error = None
        self.assertEqual(a.run(), 200)
        self.assertEqual((len(a.slack_messages), a.stop_calls), (2, 0))

        # 2 通目から 3 分後はまだ停止しない
        a.advance(minutes=3)
        self.assertEqual(a.run(), 200)
        self.assertEqual(a.stop_calls, 0)

        # 2 通目から 4 分後（1 通目から 14 分後）で停止する
        a.advance(minutes=1)
        self.assertEqual(a.run(), 200)
        self.assertEqual(a.stop_calls, 1)

    # 5. ops-button の状態を読めないか、GET が 200 でなければ、停止しない。2 回続いたら 1 回だけ知らせ、直ったら、返事がなければ停止する
    def test_button状態を読めないかGET失敗なら停止せず2回続いたら1回通知し回復後に停止する(self):
        for failure_mode in ("state_404", "health_503"):
            with self.subTest(failure_mode=failure_mode):
                a = FakeApi()
                a.run(detectors=(lambda api, now: [vm_finding()],))
                a.advance(minutes=5)
                a.run()  # 2 通目送信済み

                if failure_mode == "state_404":
                    a.button_state = None
                else:
                    a.button_health_ok = False

                # 1 回目の失敗（10 分時点）：停止せず、まだ「ボタンを使えない」も送らない
                a.advance(minutes=5)
                self.assertEqual(a.run(), 500)
                self.assertEqual((a.stop_calls, len(a.slack_messages)), (0, 2))

                # 2 回目の失敗：1 回だけ通知、停止しない
                a.advance(minutes=5)
                self.assertEqual(a.run(), 500)
                self.assertEqual((a.stop_calls, len(a.slack_messages)), (0, 3))
                self.assertIn("停止ボタンを使えません", a.slack_messages[2][1])

                # 3 回目の失敗：再通知しない、停止しない
                a.advance(minutes=5)
                self.assertEqual(a.run(), 500)
                self.assertEqual((a.stop_calls, len(a.slack_messages)), (0, 3))

                # 回復したら返事がないので停止する
                a.button_state = {"acks": {}, "stops": [], "seen": {}}
                a.button_health_ok = True
                a.advance(minutes=5)
                self.assertEqual(a.run(), 200)
                self.assertEqual(a.stop_calls, 1)

    # 6. 状態を保存できなければ、通知も停止の要求もしない
    def test_状態を保存できなければ通知も停止要求もしない(self):
        a = FakeApi()
        a.write_conflict = True
        self.assertEqual(a.run(detectors=(lambda api, now: [vm_finding()],)), 500)
        self.assertEqual((len(a.slack_messages), a.stop_calls), (0, 0))
        self.assertNotIn("alerts", a.state)

        b = FakeApi()
        b.run(detectors=(lambda api, now: [vm_finding()],))
        b.advance(minutes=5)
        b.run()
        b.advance(minutes=5)
        b.write_conflict = True
        self.assertEqual(b.run(), 500)
        self.assertEqual(b.stop_calls, 0)
        aid = first_alert_id(b)
        self.assertIsNone(b.state["alerts"][aid]["stopRequestedAt"])

    # 7. 停止の直前に「自分の操作」が押されていれば、停止しない。要求に失敗した後のやり直しでも同じ
    def test_停止直前や再試行直前に自分の操作が押されていれば停止しない(self):
        # 初回停止直前の再読み込みで ack を検知
        a = FakeApi()
        a.run(detectors=(lambda api, now: [vm_finding()],))
        aid = first_alert_id(a)
        a.advance(minutes=5)
        a.run()

        reads_before = a.button_state_reads

        def inject_ack_on_second_read(api: FakeApi) -> None:
            if api.button_state_reads == reads_before + 2:
                api.button_state["acks"][aid] = format_utc(api.now)

        a.on_button_state_read = inject_ack_on_second_read
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual(a.stop_calls, 0)
        self.assertTrue(a.issues[0]["closed"])

        # 1 回目の停止要求失敗後、次の実行の再試行直前に ack を検知
        b = FakeApi()
        b.run(detectors=(lambda api, now: [vm_finding()],))
        bid = first_alert_id(b)
        b.advance(minutes=5)
        b.run()
        b.advance(minutes=5)
        b.stop_error = make_http_error(503)
        self.assertEqual(b.run(), 500)
        self.assertEqual(b.stop_calls, 1)

        b.stop_error = None
        reads_b = b.button_state_reads

        def inject_ack_on_retry_read(api: FakeApi) -> None:
            if api.button_state_reads == reads_b + 2:
                api.button_state["acks"][bid] = format_utc(api.now)

        b.on_button_state_read = inject_ack_on_retry_read
        b.advance(minutes=5)
        self.assertEqual(b.run(), 200)
        self.assertEqual(b.stop_calls, 1)
        self.assertTrue(b.issues[0]["closed"])

    # 8. 停止の要求が失敗したら、次の実行でやり直す。4 分以上止まらなければ、1 回だけ知らせる
    def test_停止要求が失敗したら次の実行でやり直し4分以上止まらなければ1回だけ知らせる(self):
        a = FakeApi()
        a.run(detectors=(lambda api, now: [vm_finding()],))
        a.advance(minutes=5)
        a.run()
        a.advance(minutes=5)
        a.stop_error = make_http_error(503)
        self.assertEqual(a.run(), 500)
        self.assertEqual(a.stop_calls, 1)

        # 5 分後（4 分以上経過）：再試行し、「止まっていません」を 1 回通知
        a.advance(minutes=5)
        self.assertEqual(a.run(), 500)
        self.assertEqual(a.stop_calls, 2)
        not_stopped_msgs = [m for _, m, _ in a.slack_messages if "止まっていません" in m]
        self.assertEqual(len(not_stopped_msgs), 1)

        # さらに 5 分後：再試行は続けるが、「止まっていません」は送り直さない
        a.advance(minutes=5)
        a.stop_error = None
        self.assertEqual(a.run(), 200)
        self.assertEqual(a.stop_calls, 3)
        not_stopped_msgs = [m for _, m, _ in a.slack_messages if "止まっていません" in m]
        self.assertEqual(len(not_stopped_msgs), 1)

    # 9. VM が途中で停止するか、停止して起動したら、停止を要求しない
    def test_途中でVMが停止するか初回通知後に起動したら停止を要求しない(self):
        a = FakeApi()
        a.run(detectors=(lambda api, now: [vm_finding()],))
        a.advance(minutes=5)
        a.vm_status = "TERMINATED"
        self.assertEqual(a.run(), 200)
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual((a.stop_calls, len(a.slack_messages)), (0, 1))

        b = FakeApi()
        b.run(detectors=(lambda api, now: [vm_finding()],))
        b.advance(minutes=5)
        b.started = b.now - timedelta(minutes=1)
        self.assertEqual(b.run(), 200)
        b.advance(minutes=5)
        self.assertEqual(b.run(), 200)
        self.assertEqual((b.stop_calls, len(b.slack_messages)), (0, 1))

    # 10. 停止の対象でない通知は、2 通目も停止もしない
    def test_停止対象外の通知は2通目も停止もしない(self):
        # B 5〜9（アカウント権限変更）
        a = FakeApi()
        acct = Finding(
            key="gh-1",
            category=7,
            occurred_at=NOW,
            description="branch protection changed",
            stop_eligible=False,
            service_url="https://github.com/settings/security",
        )
        self.assertEqual(a.run(detectors=(lambda api, now: [acct],)), 200)
        self.assertEqual(len(a.slack_messages), 1)
        self.assertEqual(len(a.slack_messages[0][2][2]["elements"]), 1)
        self.assertIn("アカウントの権限・重要な設定の変更を検知", a.issues[0]["title"])

        for _ in range(3):
            a.advance(minutes=5)
            self.assertEqual(a.run(), 200)
        self.assertEqual((len(a.slack_messages), a.stop_calls), (1, 0))

        # B 2 で stop_eligible=False の場合も 2 通目・停止しない
        b = FakeApi()
        non_stop = vm_finding(key="perm-1", category=2, stop_eligible=False)
        self.assertEqual(b.run(detectors=(lambda api, now: [non_stop],)), 200)
        for _ in range(3):
            b.advance(minutes=5)
            self.assertEqual(b.run(), 200)
        self.assertEqual((len(b.slack_messages), b.stop_calls), (1, 0))

    # 11. 「VM を停止」が押され、VM が止まったら知らせる。4 分以上止まらなければ、1 回だけ知らせる。simulated は知らせない
    def test_ボタンで停止が押されVM停止で通知し4分超未停止なら1回通知しsimulatedは知らせない(self):
        # simulated は知らせない
        s = FakeApi()
        s.button_state["stops"].append({
            "at": format_utc(NOW - timedelta(minutes=5)),
            "alertId": "pinned",
            "result": "simulated",
        })
        self.assertEqual(s.run(), 200)
        self.assertEqual(len(s.slack_messages), 0)

        # accepted 後に 4 分以上 RUNNING なら 1 回だけ未停止を通知し、止まったら停止確認を通知
        a = FakeApi()
        a.button_state["stops"].append({
            "at": format_utc(NOW - timedelta(minutes=5)),
            "alertId": "pinned",
            "result": "accepted",
        })
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.slack_messages), 1)
        self.assertIn("止まっていません", a.slack_messages[0][1])
        self.assertIn("Issue: なし", a.slack_messages[0][1])

        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.slack_messages), 1)

        a.advance(minutes=5)
        a.vm_status = "TERMINATED"
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.slack_messages), 2)
        self.assertIn("停止を確認しました（ボタン操作）", a.slack_messages[1][1])

    # 12. ボタンか自動停止の後に、リセットも「停止操作の記録がない」の通知もしない。
    #     VM を起動した後の障害では、いつもどおりリセットする。
    #     ボタンの停止で、要求してから 30 分を過ぎても RUNNING なら、いつもどおり判定する。
    #     自動停止の要求を続けている間は、30 分を過ぎてもリセットしない。
    #     ops-button の状態を読めなければ、リセットしない
    def test_ボタンや自動停止とリセットの関係およびbutton状態読取失敗時のリセット抑止(self):
        # ボタン停止（failed を含む）後に VM 停止：リセットも「停止操作の記録がない」通知もしない
        a = FakeApi()
        a.site_ok = False
        a.vm_status = "TERMINATED"
        a.button_state["stops"].append({
            "at": format_utc(NOW - timedelta(minutes=1)),
            "alertId": "pinned",
            "result": "failed",
        })
        a.run()
        a.advance(minutes=5)
        a.run()
        self.assertEqual(a.reset_calls, 0)
        outage_msgs = [m for _, m, _ in a.slack_messages if "サイトが停止し" in m]
        self.assertEqual(outage_msgs, [])

        # VM を起動した後の障害では、いつもどおりリセットする
        a.advance(hours=1)
        a.started = a.now - timedelta(minutes=5)
        a.vm_status = "RUNNING"
        a.site_ok = True
        a.run()
        a.advance(minutes=10)
        a.site_ok = False
        a.run()
        a.advance(minutes=5)
        a.run()
        self.assertEqual(a.reset_calls, 1)

        # ボタン停止後に RUNNING のまま：30 分以内はリセットせず、30 分超でリセットする
        b = FakeApi()
        b.site_ok = False
        b.button_state["stops"].append({
            "at": format_utc(NOW),
            "alertId": "pinned",
            "result": "accepted",
        })
        b.run()
        b.advance(minutes=5)
        b.run()
        self.assertEqual(b.reset_calls, 0)
        b.now = NOW + timedelta(minutes=30)
        b.run()
        self.assertEqual(b.reset_calls, 0)
        b.now = NOW + timedelta(minutes=30, seconds=1)
        b.run()
        self.assertEqual(b.reset_calls, 1)

        # 自動停止を要求し続けている間は、30 分を過ぎてもリセットしない
        c = FakeApi()
        c.run(detectors=(lambda api, now: [vm_finding()],))
        c.advance(minutes=5)
        c.run()
        c.advance(minutes=5)
        c.stop_error = make_http_error(503)
        c.run()  # stage=stopping
        c.site_ok = False
        for _ in range(8):
            c.advance(minutes=5)
            c.run()
        self.assertEqual(c.reset_calls, 0)

        # ops-button の状態を読めなければ、RUNNING ではリセットせず専用文面で通知
        d = FakeApi()
        d.site_ok = False
        d.button_state = None
        d.run()
        d.advance(minutes=5)
        self.assertEqual(d.run(), 500)
        self.assertEqual(d.reset_calls, 0)
        self.assertEqual(len(d.slack_messages), 1)
        self.assertIn("`ops-button` の状態を確認できないため、リセットしていません。", d.slack_messages[0][1])

        # ops-button の状態を読めず TERMINATED かつ監査ログに停止記録なし：1 回待ち、2 回目で通知
        e = FakeApi()
        e.site_ok = False
        e.vm_status = "TERMINATED"
        e.button_state = None
        e.run()
        e.advance(minutes=5)
        e.run()
        self.assertEqual(len(e.slack_messages), 0)
        e.advance(minutes=5)
        e.run()
        self.assertEqual(len(e.slack_messages), 1)
        self.assertIn("`ops-button` の状態も読めないため", e.slack_messages[0][1])

    # 13. egress-guard の pendingStop があっても、返事がなければ停止を要求する
    def test_egressのpendingStopがあっても返事がなければ停止を要求する(self):
        a = FakeApi()
        a.egress_state = {"pendingStop": {"at": format_utc(NOW - timedelta(minutes=2)), "bytes": 100}}
        a.run(detectors=(lambda api, now: [vm_finding()],))
        a.advance(minutes=5)
        a.run()
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual(a.stop_calls, 1)

    # 14. 同じキーは 7 日間、もう一度通知しない。同じ実行のものは 1 つにまとめ、後の実行のものは別の通知にする
    def test_同じキーは7日間再通知せず同じ実行は1つにまとめ後の実行は別の通知にする(self):
        a = FakeApi()
        f1 = vm_finding(key="k1", desc="event 1")
        f2 = vm_finding(key="k2", desc="event 2")
        self.assertEqual(a.run(detectors=(lambda api, now: [f1, f2],)), 200)
        self.assertEqual((len(a.slack_messages), len(a.state["alerts"])), (1, 1))

        # 同じキーは再通知されない
        a.advance(days=1)
        a.button_state["acks"][first_alert_id(a)] = format_utc(a.now)
        self.assertEqual(a.run(detectors=(lambda api, now: [f1],)), 200)
        self.assertEqual(len(a.slack_messages), 1)

        # 後の実行の新しいキーは別の通知になる
        f3 = vm_finding(key="k3", desc="event 3")
        a.advance(minutes=5)
        self.assertEqual(a.run(detectors=(lambda api, now: [f3],)), 200)
        self.assertEqual((len(a.slack_messages), len(a.state["alerts"])), (2, 2))
        for aid in a.state["alerts"]:
            a.button_state["acks"][aid] = format_utc(a.now)

        # 7 日を過ぎれば同じキーを再び通知できる
        a.advance(days=7, seconds=1)
        self.assertEqual(a.run(detectors=(lambda api, now: [f1],)), 200)
        self.assertEqual(len(a.slack_messages), 3)

    # 15. 説明の <!channel>、<https://…|…>、改行、長い文字列、& の連続が、メンションやリンクにならず、1 ブロック 3,000 文字を超えない
    def test_説明の特殊文字列や改行や長い文字列やアンパサンド連続が安全化され3000文字を超えない(self):
        a = FakeApi()
        evil_findings = [
            vm_finding(key="e1", desc="<!channel> <https://evil.example|click>\nline2\r\t" + "A" * 200),
            *[vm_finding(key=f"amp-{i}", desc="&" * 200) for i in range(10)],
        ]
        self.assertEqual(a.run(detectors=(lambda api, now: evil_findings,)), 200)
        blocks = a.slack_messages[0][2]
        details_block = blocks[1]["text"]
        self.assertIs(details_block["verbatim"], True)
        text = details_block["text"]
        self.assertNotIn("<!channel>", text)
        self.assertNotIn("<https://evil.example|click>", text)
        self.assertIn("&lt;!channel&gt;", text)
        self.assertIn("&lt;https://evil.example|click&gt;", text)
        self.assertIn("ほか ", text)
        self.assertLessEqual(len(text), 3000)
        self.assertLessEqual(len(text), 1500)

    # 16. 説明と通知の ID が、Issue（目印のコメントを含む）とログに出ない
    def test_説明と通知IDがIssueと目印コメントとログに出ない(self):
        a = FakeApi()
        secret_desc = "ATTACKER_SECRET_DESC_987654"
        a.run(detectors=(lambda api, now: [vm_finding(key="sec-1", desc=secret_desc)],))
        aid = first_alert_id(a)
        a.advance(minutes=5)
        a.run()
        a.advance(minutes=5)
        a.button_state["acks"][aid] = format_utc(a.now)
        a.run()

        issue_text = "\n".join(
            i["title"] + "\n" + i["body"] + "\n" + "\n".join(i["comments"])
            for i in a.issues
        )
        log_text = "\n".join(a.logs)
        for forbidden in (secret_desc, aid):
            self.assertNotIn(forbidden, issue_text)
            self.assertNotIn(forbidden, log_text)
        # Issue に他の Issue 用項目（メモリや監査ログ一覧）を含めない
        self.assertNotIn("メモリの使用量", issue_text)
        self.assertNotIn("直近 24 時間の VM への操作", issue_text)

    # 17. ops-button へのリクエストが 600 回を超えたら 1 回だけ通知し、Issue を作る。計測値を読めなければハートビートを送らない
    def test_リクエスト数が600回超で1回通知しIssueを作り計測値読取失敗ならハートビートを送らない(self):
        a = FakeApi()
        a.button_request_count = 601
        self.assertEqual(a.run(), 200)
        self.assertEqual((len(a.slack_messages), len(a.issues), a.pings), (1, 1, 1))
        self.assertIn("リクエスト数が急増", a.slack_messages[0][1])
        self.assertIn("ops-button へのリクエスト数の急増", a.issues[0]["title"])

        # 続いている間は再通知しない
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.slack_messages), 1)

        # 600 回以下に戻ったら Issue に復旧を書き、24 時間以内の再発は通知せず同じ Issue に追記
        a.advance(minutes=5)
        a.button_request_count = 12
        self.assertEqual(a.run(), 200)
        self.assertIn("600 回以下に戻りました", a.issues[0]["comments"][-1])

        a.advance(hours=1)
        a.button_request_count = 700
        self.assertEqual(a.run(), 200)
        self.assertEqual((len(a.slack_messages), len(a.issues)), (1, 1))

        # 計測値を読めなければハートビートを送らない
        b = FakeApi()
        b.button_request_count_error = make_http_error(503)
        self.assertEqual(b.run(), 500)
        self.assertEqual(b.pings, 0)

    # 18. ops_test_alert の値につき 1 回だけ、テストの通知を送る
    def test_ops_test_alertの値につき1回だけテスト通知を送りMODEがonでもテストと付く(self):
        env_test = ENV | {"AUTO_STOP": "false", "TEST_ALERT": "trial-1"}
        a = FakeApi()
        self.assertEqual(a.run(env_test), 200)
        self.assertEqual((len(a.slack_messages), len(a.issues)), (1, 1))
        self.assertIn("🧪 *[ops-watch / テスト]", a.slack_messages[0][1])
        self.assertIn("[ops-watch / テスト]", a.issues[0]["title"])

        # 同じ値では 2 回目を作らない
        a.advance(minutes=1)
        self.assertEqual(a.run(env_test), 200)
        self.assertEqual((len(a.slack_messages), len(a.state["alerts"])), (1, 1))

        # 値を変えるともう 1 回作る
        a.advance(minutes=1)
        self.assertEqual(a.run(env_test | {"TEST_ALERT": "trial-2"}), 200)
        self.assertEqual((len(a.slack_messages), len(a.state["alerts"])), (2, 2))

    # 19. simulate では停止しない。検知処理が失敗しても、サイトの確認は行う
    def test_simulateでは停止せず検知処理が失敗してもサイト確認は行う(self):
        sim_env = ENV | {"MODE": "simulate", "AUTO_STOP": "false"}
        a = FakeApi()
        a.run(sim_env, detectors=(lambda api, now: [vm_finding()],))
        a.advance(minutes=5)
        a.run(sim_env)
        a.advance(minutes=5)
        self.assertEqual(a.run(sim_env), 200)
        self.assertEqual(a.stop_calls, 0)
        self.assertIn("🧪 *[ops-watch / テスト]", a.slack_messages[0][1])

        def broken_detector(api, now):
            raise RuntimeError("detector_boom")

        b = FakeApi()
        b.site_ok = False
        self.assertEqual(b.run(detectors=(broken_detector,)), 500)
        self.assertEqual(b.pings, 0)
        self.assertEqual(b.state["outage"]["count"], 1)

    # 20. BUTTON_URL が空なら、今と同じ動作をする。何も起きていない実行では、状態を書かない
    def test_BUTTON_URLが空なら何もしないで何も起きていない実行では状態を書かない(self):
        env_no_btn = ENV | {"BUTTON_URL": "", "AUTO_STOP": "false"}
        a = FakeApi()
        a.button_state_error = OSError("should_not_be_called")
        a.button_health_error = OSError("should_not_be_called")
        a.button_request_count_error = OSError("should_not_be_called")
        self.assertEqual(a.run(env_no_btn, detectors=(lambda api, now: [vm_finding()],)), 200)
        self.assertEqual((a.write_count, len(a.slack_messages), a.pings), (0, 0, 1))

        # BUTTON_URL ありでも何も起きていなければ状態を書かない
        b = FakeApi()
        self.assertEqual(b.run(), 200)
        self.assertEqual((b.write_count, b.pings), (0, 1))

        # 環境変数の不正（AUTO_STOP=true かつ MODE=simulate または BUTTON_URL=""）は 500
        self.assertEqual(b.run(ENV | {"MODE": "simulate", "AUTO_STOP": "true"}), 500)
        self.assertEqual(b.run(ENV | {"BUTTON_URL": "", "AUTO_STOP": "true"}), 500)

    # 21. 文面が仕様と一致する
    def test_Slackの文面が仕様とすべて一致する(self):
        cfg = parse_env(ENV)
        sim_cfg = parse_env(ENV | {"MODE": "simulate", "AUTO_STOP": "false"})
        console = (
            "https://console.cloud.google.com/compute/instancesDetail/"
            "zones/us-west1-b/instances/example-web?project=example-prod"
        )
        aid = "alert_token_0123456789abcdef"

        # 1. B 1〜4・1 通目（自動停止あり）
        _, blocks1 = format_intrusion_first_slack(
            cfg,
            now=NOW,
            alert_id=aid,
            categories=[1],
            detected_at=NOW,
            details_text="・テスト",
            stop_eligible=True,
            will_auto_stop=True,
        )
        expected1 = """<!channel> 🚨 *[ops-watch] prod の VM で見覚えのない変更・ログインを検知しました*

prod の VM で、見覚えのない変更またはログインを検知しました（下の検知内容を確認してください）。まだ VM は停止していません。2026-12-28 22:25 JST ごろまでに「自分の操作」が押されなければ、prod の VM を自動で停止します。
急ぎで確認してください。自分の操作なら「自分の操作」、違うか判断できなければ「VM を停止」を押してください。

```
日時: 2026-12-28 22:15 JST
対象: example-prod / us-west1-b / example-web
状態: prod の VM へのログイン（検知: 2026-12-28 22:15 JST）
行ったこと: 通知のみ（返事がなければ 2026-12-28 22:25 JST ごろに自動停止）
Issue: 未作成（この通知の後に作る）
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project example-admin --freshness=1d
```"""
        self.assertEqual(blocks1[0]["text"]["text"], expected1)

        # 2. 2 通目（自動停止あり・なし）
        _, blocks2_on = format_intrusion_second_slack(
            cfg, alert_id=aid, first_notified_at=NOW, will_auto_stop=True
        )
        self.assertEqual(
            blocks2_on[0]["text"]["text"],
            "<!channel> 🚨 *[ops-watch] 【再通知】見覚えのない変更・ログインへの返事がありません*\n\n"
            "2026-12-28 22:15 JST の通知から約 5 分経過しましたが、返事がありません。2026-12-28 22:25 JST ごろまでに「自分の操作」が押されなければ、prod の VM を自動で停止します。\n"
            "急ぎで確認し、「自分の操作」または「VM を停止」を押してください。",
        )
        _, blocks2_off = format_intrusion_second_slack(
            cfg, alert_id=aid, first_notified_at=NOW, will_auto_stop=False
        )
        self.assertEqual(
            blocks2_off[0]["text"]["text"],
            "<!channel> 🚨 *[ops-watch] 【再通知】見覚えのない変更・ログインへの返事がありません*\n\n"
            "2026-12-28 22:15 JST の通知から約 5 分経過しましたが、返事がありません。自動停止は無効のため、返事がなくても prod の VM は自動では停止しません。\n"
            "急ぎで確認し、「自分の操作」または「VM を停止」を押してください。",
        )

        # 3. B 5〜9
        _, blocks3 = format_intrusion_first_slack(
            cfg,
            now=NOW,
            alert_id=aid,
            categories=[7],
            detected_at=NOW,
            details_text="・テスト",
            stop_eligible=False,
            will_auto_stop=False,
            service_links=[(7, "https://github.com/settings/security")],
        )
        expected3 = """<!channel> 🚨 *[ops-watch] アカウントの権限・重要な設定が変更されました*

各サービスのアカウントで、権限や重要な設定の変更を検知しました（下の検知内容を確認してください）。自動停止は行っていません（prod の VM を止めても防げないため）。
急ぎで確認してください。自分の操作なら「自分の操作」を押し、違えば、次の画面で、見覚えのないセッションをログアウトするか、端末を削除してください：<https://github.com/settings/security|GitHub（See more → Revoke session）>

```
日時: 2026-12-28 22:15 JST
対象: GitHub の権限・設定の変更
状態: 権限・設定の変更を検知（検知: 2026-12-28 22:15 JST）
行ったこと: 通知のみ（自動停止の対象外）
Issue: 未作成（この通知の後に作る）
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project example-admin --freshness=1d
```"""
        self.assertEqual(blocks3[0]["text"]["text"], expected3)

        # 4. 自動停止要求
        expected4 = f"""<!channel> 🚨 *[ops-watch] 返事がなかったため、prod の VM の停止を要求しました*

2026-12-28 22:15 JST の通知に返事がなかったため、prod の VM の停止を要求しました。停止できたかは約 5 分以内に投稿します（自動では起動しません）。
急ぎで対応してください。侵入の疑いがあるため起動せず、まず Claude のスレッドに「この通知を調べて」と書いてこの通知を貼り、残りの手順を進めてください（誤検知とわかったときだけ <{console}|Google Cloud のコンソール> から起動できます）。

```
日時: 2026-12-28 22:25 JST
対象: example-prod / us-west1-b / example-web
状態: 返事なしのため自動停止を要求（初回通知: 2026-12-28 22:15 JST）
行ったこと: prod の VM の停止を要求済み（約 5 分以内に停止を確認）
Issue: 未作成（この通知の後に作る）
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project example-admin --freshness=1d
```"""
        self.assertEqual(
            format_auto_stop_requested_slack(cfg, now=NOW + timedelta(minutes=10), first_notified_at=NOW),
            expected4,
        )

        # 5. 止まっていない（自動・ボタン）
        expected5_auto = f"""<!channel> 🚨 *[ops-watch] 停止を要求しましたが、prod の VM が止まっていません*

2026-12-28 22:15 JST に停止を要求してから 4 分以上経過しましたが、prod の VM が停止していません（現在の状態: `RUNNING`）。止まるまで 5 分ごとに停止の要求を続けます。
急ぎで対応してください。<{console}|Google Cloud のコンソール> から手動で prod の VM を停止してください。その後、Claude のスレッドに「この通知を調べて」と書いてこの通知を貼ってください。

```
日時: 2026-12-28 22:20 JST
対象: example-prod / us-west1-b / example-web
状態: 停止要求から 4 分以上経過後も未停止（要求: 2026-12-28 22:15 JST / VM: RUNNING / 契機: 自動停止）
行ったこと: 5 分ごとに停止要求を継続中
Issue: 未作成（この通知の後に作る）
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project example-admin --freshness=1d
```"""
        self.assertEqual(
            format_stop_not_completed_slack(
                cfg,
                now=NOW + timedelta(minutes=5),
                stop_requested_at=NOW,
                vm_status="RUNNING",
                source="auto",
            ),
            expected5_auto,
        )

        # 6. ボタンを使えない
        expected6 = f"""<!channel> 🚨 *[ops-watch] 返事待ちの通知がありますが、停止ボタンを使えません*

返事待ちの通知（2026-12-28 22:15 JST）がありますが、`ops-button` の動作を 2 回続けて確認できませんでした。返事を受け取れないため、ボタンが使えるようになるまで prod の VM は自動では停止しません。
急ぎで確認してください。自分の操作でなければ、<{console}|Google Cloud のコンソール> から手動で prod の VM を停止してください。その後、Claude のスレッドに「この通知を調べて」と書いてこの通知を貼ってください。

```
日時: 2026-12-28 22:25 JST
対象: example-prod / us-west1-b / example-web（ops-button）
状態: 返事待ちの通知あり、ops-button を 2 回続けて確認できず（応答がない）
行ったこと: 通知のみ（ボタンが使えるようになるまで自動では停止しない）
Issue: 未作成（この通知の後に作る）
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project example-admin --freshness=1d
```"""
        self.assertEqual(
            format_button_unhealthy_slack(
                cfg,
                now=NOW + timedelta(minutes=10),
                first_notified_at=NOW,
                reason="応答がない",
                will_auto_stop=True,
            ),
            expected6,
        )
        self.assertEqual(
            format_button_unhealthy_slack(
                cfg,
                now=NOW + timedelta(minutes=10),
                first_notified_at=NOW,
                reason="応答がない",
            ),
            expected6.replace(
                "返事を受け取れないため、ボタンが使えるようになるまで prod の VM は自動では停止しません。",
                "自動停止は無効のため、prod の VM は自動では停止しません。",
            ).replace("通知のみ（ボタンが使えるようになるまで自動では停止しない）", "通知のみ（自動停止は無効）"),
        )

        # 7. VM が止まった（ボタン・自動）
        self.assertEqual(
            format_vm_stopped_slack(cfg, now=NOW, vm_status="TERMINATED", source="button"),
            "🚨 *[ops-watch] prod の VM の停止を確認しました（ボタン操作）*\n"
            f"2026-12-28 22:15 JST 時点で状態は `TERMINATED` です。侵入の疑いで止めた場合は起動せず、Claude と残りの手順を進めてください（誤って押したか誤検知とわかったときだけ <{console}|Google Cloud のコンソール> から起動できます）。",
        )
        self.assertEqual(
            format_vm_stopped_slack(cfg, now=NOW, vm_status="TERMINATED", source="auto"),
            "🚨 *[ops-watch] prod の VM の停止を確認しました（自動停止）*\n"
            f"2026-12-28 22:15 JST 時点で状態は `TERMINATED` です。原因を確認するまで起動せず、Claude と残りの手順を進めてください（誤検知とわかったときだけ <{console}|Google Cloud のコンソール> から起動できます）。",
        )

        # 8. リクエスト急増
        expected8 = """<!channel> ⚠️ *[ops-watch] ops-button へのリクエスト数が急増しています*

`ops-button` へのリクエストが直近 60 分で 650 回に達しました（普段は 12 回ほど）。自動では何もしていません。
続くと費用が増え、`billing-guard` が prod の課金を止めるおそれがあります。今日中に対応してください。
まず、Claude のスレッドに「この通知を調べて」と書いて、この通知を貼ってください。

```
日時: 2026-12-28 22:15 JST
対象: example-admin / ops-button
状態: 直近 60 分のリクエスト数が 650 回（しきい値: 600 回 / 普段: 12 回ほど）
行ったこと: 通知のみ
Issue: 未作成（この通知の後に作る）
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project example-admin --freshness=1d
```"""
        self.assertEqual(format_button_flood_slack(cfg, now=NOW, count=650), expected8)

        # 9. テスト時の先頭行（simulate、ops_test_alert + auto_stop=true、ops_test_alert + auto_stop=false）
        sim_msg = format_vm_stopped_slack(sim_cfg, now=NOW, vm_status="TERMINATED", source="auto")
        self.assertTrue(
            sim_msg.startswith(
                "🧪 *[ops-watch / テスト] prod の VM の停止を確認しました（自動停止）*\n"
                "テスト設定（simulate）による通知です。prod の VM の自動停止・リセットは行いません。\n"
            )
        )
        _, test_on_blocks = format_intrusion_first_slack(
            cfg,
            now=NOW,
            alert_id=aid,
            categories=[1],
            detected_at=NOW,
            details_text="・テスト",
            stop_eligible=True,
            will_auto_stop=True,
            is_test_alert=True,
        )
        self.assertIn(
            "試験用の入力（ops_test_alert）によるテスト通知です（自動停止が有効なため、実際に prod の VM を停止します）。",
            test_on_blocks[0]["text"]["text"],
        )
        _, test_off_blocks = format_intrusion_first_slack(
            cfg,
            now=NOW,
            alert_id=aid,
            categories=[1],
            detected_at=NOW,
            details_text="・テスト",
            stop_eligible=True,
            will_auto_stop=False,
            is_test_alert=True,
        )
        self.assertIn(
            "試験用の入力（ops_test_alert）によるテスト通知です（自動停止は無効です）。",
            test_off_blocks[0]["text"]["text"],
        )

        # ops-button 状態読取失敗時の 2 つのサイト停止文面
        btn_run_outage = format_outage_slack(
            cfg,
            now=NOW,
            first_failed_at=NOW - timedelta(minutes=10),
            vm_status="RUNNING",
            error_type="HTTP 503",
            reason="button_state_unavailable",
        )
        self.assertIn("`ops-button` の状態を確認できないため、リセットしていません。", btn_run_outage)
        self.assertIn("リセットなし（ops-button の状態を確認できず）", btn_run_outage)

        btn_stop_outage = format_outage_slack(
            cfg,
            now=NOW,
            first_failed_at=NOW - timedelta(minutes=10),
            vm_status="TERMINATED",
            error_type="HTTP 503",
            reason="stop_reason_button_unavailable",
        )
        self.assertIn(
            "prod の VM が停止（`TERMINATED`）していますが、監査ログに停止操作の記録がなく、`ops-button` の状態も読めないため、止まった理由を確認できません。リセットはしていません。",
            btn_stop_outage,
        )
        self.assertIn("リセットなし（VM 停止中・止まった理由を確認できず）", btn_stop_outage)


if __name__ == "__main__":
    unittest.main()
