"""外部サービスを使わず、複数回の実行にまたがる ops-watch の動作を確かめる。"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest

from decide import (
    StateConflictError,
    format_log_gap_slack,
    format_outage_slack,
    format_token_expiry_slack,
    handle_request,
    parse_env,
)
from issues import format_utc

NOW = datetime(2026, 12, 28, 13, 15, tzinfo=timezone.utc)
EGRESS_SA = "egress-guard@example-admin.iam.gserviceaccount.com"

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
    "BUTTON_URL": "",
    "AUTO_STOP": "false",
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

        self.state: dict = {}
        self.generation = 0
        self.write_count = 0
        self.read_state_error: Exception | None = None
        self.write_state_errors: list[Exception | None] = []
        self.write_conflict = False

        # None は 404（ファイルなし）を表す。
        self.egress_state: dict | None = None
        self.egress_state_error: Exception | None = None
        self.month_state: dict | None = None
        self.month_state_error: Exception | None = None

        self.stop_audit_logs: list[dict] = []
        self.stop_audit_error: Exception | None = None
        self.recent_audit_logs: list[dict] = []
        self.recent_audit_error: Exception | None = None
        self.heartbeat_log_present = True
        self.heartbeat_log_error: Exception | None = None
        self.heartbeat_log_calls = 0

        self.ram_used: int | None = 512 * 1024**2
        self.ram_size: int | None = 1024 * 1024**2
        self.memory_error: Exception | None = None
        self.sent_bytes_60m: int = 10 * 1024**2
        self.sent_bytes_error: Exception | None = None

        self.config: dict = {
            "slack_webhook_url": "https://example.invalid/slack",
            "healthcheck_url": "https://example.invalid/hc",
            "github_token": "tok_example_value",
        }
        self.config_error: Exception | None = None

        self.reset_calls = 0
        self.reset_error: Exception | None = None
        self.slack_messages: list[tuple[datetime, str]] = []
        self.slack_error: Exception | None = None
        self.pings = 0
        self.ping_error: Exception | None = None

        self.issues: list[dict] = []
        self.issue_create_calls = 0
        self.issue_comment_calls = 0
        self.issue_list_calls = 0
        self.token_check_calls = 0
        self.github_create_error: Exception | None = None
        self.github_comment_error: Exception | None = None
        self.github_list_error: Exception | None = None
        self.github_token_error: Exception | None = None
        self.github_token_expiration: str | None = None

        self.logs: list[str] = []
        self.delay_on_get_vm: timedelta = timedelta(0)
        self.delay_on_check_site: timedelta = timedelta(0)

    def advance(self, **kwargs) -> None:
        self.now += timedelta(**kwargs)

    def run(self, env: dict | None = None) -> int:
        return handle_request(
            ENV if env is None else env,
            lambda cfg: self,
            lambda: self.now,
            self.logs.append,
        )

    def check_site(self, url: str) -> tuple[bool, str | None]:
        if self.delay_on_check_site:
            self.now += self.delay_on_check_site
        if self.site_ok:
            return True, None
        return False, self.site_error

    def get_vm(self) -> dict:
        if self.delay_on_get_vm:
            self.now += self.delay_on_get_vm
        if self.vm_error is not None:
            raise self.vm_error
        return {
            "id": self.vm_id,
            "status": self.vm_status,
            "lastStartTimestamp": format_utc(self.started),
        }

    def reset_vm(self) -> None:
        self.reset_calls += 1
        if self.reset_error is not None:
            raise self.reset_error

    def read_state(self) -> tuple[dict, int]:
        if self.read_state_error is not None:
            raise self.read_state_error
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
        if self.egress_state_error is not None:
            raise self.egress_state_error
        return deepcopy(self.egress_state)

    def read_month_state(self) -> dict | None:
        if self.month_state_error is not None:
            raise self.month_state_error
        return deepcopy(self.month_state)

    def list_stop_audit_logs(self, instance_id: str, start: datetime) -> list[dict]:
        if self.stop_audit_error is not None:
            raise self.stop_audit_error
        return deepcopy(self.stop_audit_logs)

    def list_recent_audit_logs(self, instance_id: str, start: datetime) -> list[dict]:
        if self.recent_audit_error is not None:
            raise self.recent_audit_error
        return deepcopy(self.recent_audit_logs)

    def has_heartbeat_log(self, filter_expr: str, start: datetime) -> bool:
        self.heartbeat_log_calls += 1
        if self.heartbeat_log_error is not None:
            raise self.heartbeat_log_error
        return self.heartbeat_log_present

    def read_memory_metrics(self, instance_id: str, start: datetime, end: datetime):
        if self.memory_error is not None:
            raise self.memory_error
        return self.ram_used, self.ram_size

    def read_sent_bytes(self, instance_id: str, start: datetime, end: datetime) -> int:
        if self.sent_bytes_error is not None:
            raise self.sent_bytes_error
        return self.sent_bytes_60m

    def read_config(self) -> dict:
        if self.config_error is not None:
            raise self.config_error
        return deepcopy(self.config)

    def slack(self, url: str, text: str) -> None:
        if self.slack_error is not None:
            raise self.slack_error
        self.slack_messages.append((self.now, text))

    def ping(self, url: str) -> None:
        if self.ping_error is not None:
            raise self.ping_error
        self.pings += 1

    def check_github_token(self, token: str) -> str | None:
        self.token_check_calls += 1
        if self.github_token_error is not None:
            raise self.github_token_error
        return self.github_token_expiration

    def find_issue(self, token: str, marker_tag: str) -> int | None:
        self.issue_list_calls += 1
        if self.github_list_error is not None:
            raise self.github_list_error
        return next((i["number"] for i in self.issues if marker_tag in i["body"]), None)

    def create_issue(self, token: str, title: str, body: str) -> dict:
        self.issue_create_calls += 1
        if self.github_create_error is not None:
            raise self.github_create_error
        num = len(self.issues) + 1
        self.issues.append({"number": num, "title": title, "body": body, "comments": []})
        return {"number": num}

    def create_comment(self, token: str, number: int, body: str) -> None:
        self.issue_comment_calls += 1
        if self.github_comment_error is not None:
            raise self.github_comment_error
        for issue in self.issues:
            if issue["number"] == number:
                issue["comments"].append(body)
                return
        raise RuntimeError("issue_not_found")


class OpsWatchTest(unittest.TestCase):
    # 1. 1 回の失敗では何もしない。5 分後にも失敗したら、RUNNING のときだけ 1 回リセットする
    def test_1回の失敗では何もしないが5分後にも失敗すればRUNNINGのときだけ1回リセットする(self):
        a = FakeApi()
        a.site_ok = False
        self.assertEqual(a.run(), 200)
        self.assertEqual((a.reset_calls, len(a.slack_messages), len(a.issues)), (0, 0, 0))

        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual(a.reset_calls, 1)
        self.assertEqual(len(a.slack_messages), 0)
        self.assertEqual(len(a.issues), 1)
        self.assertEqual(a.state["outage"]["stage"], "reset")
        self.assertEqual(a.state["lastResetAt"], format_utc(a.now))

        # RUNNING でない（STOPPING）ときはリセットしない。
        b = FakeApi()
        b.site_ok = False
        b.vm_status = "STOPPING"
        self.assertEqual(b.run(), 200)
        b.advance(minutes=5)
        self.assertEqual(b.run(), 200)
        self.assertEqual((b.reset_calls, len(b.slack_messages)), (0, 0))

    # 2. 4 分以内の 2 回目の失敗は数えず、15 分以上たった失敗は 1 回目から数え直す
    def test_4分以内の2回目の失敗は数えず15分以上たった失敗は1回目から数え直す(self):
        a = FakeApi()
        a.site_ok = False
        self.assertEqual(a.run(), 200)
        # 3 分 59 秒後は数えない。
        a.advance(minutes=3, seconds=59)
        self.assertEqual(a.run(), 200)
        self.assertEqual(a.reset_calls, 0)
        self.assertEqual(a.state["outage"]["count"], 1)

        # 最初の失敗から 15 分たったら 1 回目から数え直す（リセットしない）。
        a.now = NOW + timedelta(minutes=15)
        self.assertEqual(a.run(), 200)
        self.assertEqual(a.reset_calls, 0)
        self.assertEqual(a.state["outage"]["count"], 1)
        self.assertEqual(a.state["outage"]["firstFailedAt"], format_utc(a.now))

        # さらに 5 分後に失敗すれば 2 回目としてリセットする。
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual(a.reset_calls, 1)

    # 3. リセットの次の確認で成功したら通知せず、Issue に復旧を書く
    def test_リセットの次の確認で成功したら通知せずIssueに復旧を書く(self):
        a = FakeApi()
        a.site_ok = False
        a.run()
        a.advance(minutes=5)
        a.run()
        self.assertEqual((a.reset_calls, len(a.slack_messages), len(a.issues)), (1, 0, 1))

        a.advance(minutes=5)
        a.site_ok = True
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.slack_messages), 0)
        self.assertEqual(len(a.issues), 1)
        self.assertEqual(len(a.issues[0]["comments"]), 1)
        self.assertIn("復旧", a.issues[0]["comments"][0])
        self.assertNotIn("outage", a.state)
        self.assertIn("lastResetAt", a.state)

    # 4. リセットの次の確認でも失敗したら 1 回だけ通知し、続いている間は送り直さない
    def test_リセットの次の確認でも失敗したら1回だけ通知し続いている間は送り直さない(self):
        a = FakeApi()
        a.site_ok = False
        a.run()
        a.advance(minutes=5)
        a.run()
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual((a.reset_calls, len(a.slack_messages)), (1, 1))
        self.assertIn("1 回リセットしました", a.slack_messages[0][1])

        # 続いている間は通知を送り直さない。
        for _ in range(3):
            a.advance(minutes=5)
            self.assertEqual(a.run(), 200)
        self.assertEqual((a.reset_calls, len(a.slack_messages)), (1, 1))

    # リセットの後に VM の状態を一度読めなくても、この障害でリセットしたことを忘れない
    def test_リセットの後にVMの状態を一度読めなくても2回目のリセットをせずリセット済みと通知する(self):
        for mode, text in (("on", "1 回リセットしましたが"), ("simulate", "次の確認でも失敗しました")):
            with self.subTest(mode=mode):
                env = ENV | {"MODE": mode}
                a = FakeApi()
                a.site_ok = False
                a.run(env)
                a.advance(minutes=5)
                a.run(env)
                a.advance(minutes=5)
                a.vm_error = make_http_error(503)
                a.run(env)
                self.assertEqual(len(a.slack_messages), 0)

                a.advance(minutes=5)
                a.vm_error = None
                a.run(env)
                self.assertEqual(a.reset_calls, 1 if mode == "on" else 0)
                self.assertEqual(len(a.slack_messages), 1)
                self.assertIn(text, a.slack_messages[0][1])

    # 5. 24 時間以内に別の障害でリセットしていれば、リセットせずに通知する。24 時間を過ぎていればリセットする
    def test_24時間以内に別の障害でリセットしていればリセットせず通知し24時間を過ぎていればリセットする(self):
        a = FakeApi()
        a.site_ok = False
        a.run()
        a.advance(minutes=5)
        a.run()
        self.assertEqual(a.reset_calls, 1)
        # 一度復旧する。
        a.advance(minutes=5)
        a.site_ok = True
        a.run()

        # リセットから 23 時間 50 分後に別の障害。
        a.now = NOW + timedelta(minutes=5) + timedelta(hours=23, minutes=50)
        a.site_ok = False
        a.run()
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual(a.reset_calls, 1)
        self.assertEqual(len(a.slack_messages), 1)
        self.assertIn("直近 24 時間以内にリセット済み", a.slack_messages[0][1])

        # 復旧後、最初のリセットから 24 時間 1 分過ぎた障害ではリセットする。
        a.advance(minutes=5)
        a.site_ok = True
        a.run()
        a.now = NOW + timedelta(minutes=5) + timedelta(hours=24, minutes=1)
        a.site_ok = False
        a.run()
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual(a.reset_calls, 2)

    # 6. egress-guard が止めたとき、billing-guard が止めたときは、リセットも通知もせず、Issue を作る。
    #    billing-guard の停止の記録が残ったまま VM を再開した後の障害では、いつもどおりリセットする
    def test_egressやbillingが止めたときはIssueだけ作り再開後の障害ではリセットする(self):
        # egress-guard が停止したケース
        a = FakeApi()
        a.site_ok = False
        a.vm_status = "TERMINATED"
        a.stop_audit_logs = [
            {
                "timestamp": format_utc(NOW - timedelta(minutes=2)),
                "operation": {"id": "op-egress", "first": True},
                "protoPayload": {
                    "methodName": "v1.compute.instances.stop",
                    "status": {},
                    "authenticationInfo": {"principalEmail": EGRESS_SA},
                },
            },
            {
                "timestamp": format_utc(NOW - timedelta(minutes=1)),
                "operation": {"id": "op-egress", "last": True},
                "protoPayload": {
                    "methodName": "v1.compute.instances.stop",
                    "status": {},
                },
            },
        ]
        a.run()
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual((a.reset_calls, len(a.slack_messages), len(a.issues)), (0, 0, 1))
        self.assertIn("egress-guard", a.issues[0]["body"])

        # billing-guard が停止したケース（TERMINATED）
        b = FakeApi()
        b.site_ok = False
        b.vm_status = "TERMINATED"
        b.month_state = {
            "costIntervalStart": "2026-12-01T08:00:00Z",
            "stopped": {"amountJpy": 3200, "at": format_utc(NOW - timedelta(minutes=3))},
        }
        b.run()
        b.advance(minutes=5)
        self.assertEqual(b.run(), 200)
        self.assertEqual((b.reset_calls, len(b.slack_messages), len(b.issues)), (0, 0, 1))
        self.assertIn("billing-guard", b.issues[0]["body"])

        # billing-guard の停止記録が残ったまま VM を再開し（lastStartTimestamp > stopped.at）、
        # 後日サイト障害が起きたら、いつもどおりリセットする。
        b.advance(hours=1)
        b.started = b.now - timedelta(minutes=10)
        b.vm_status = "RUNNING"
        b.site_ok = True
        b.run()

        b.advance(minutes=10)
        b.site_ok = False
        b.run()
        b.advance(minutes=5)
        self.assertEqual(b.run(), 200)
        self.assertEqual(b.reset_calls, 1)

    # 7. egress-guard が停止の途中のときは、リセットしない
    def test_egressが停止の途中のときはリセットせず次の確認でもRUNNINGなら通知する(self):
        a = FakeApi()
        a.site_ok = False
        a.egress_state = {"pendingStop": {"at": format_utc(NOW - timedelta(minutes=1)), "bytes": 100}}
        a.run()
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual((a.reset_calls, len(a.slack_messages)), (0, 0))

        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual((a.reset_calls, len(a.slack_messages)), (0, 1))
        self.assertIn("自動停止の途中", a.slack_messages[0][1])

    # 8. 手動で停止したときは、リセット、通知、Issue のどれもしない
    def test_手動で停止したときはリセットも通知もIssueもしない(self):
        a = FakeApi()
        a.site_ok = False
        a.vm_status = "TERMINATED"
        a.stop_audit_logs = [
            {
                "timestamp": format_utc(NOW - timedelta(minutes=2)),
                "operation": {"id": "op-manual", "first": True},
                "protoPayload": {
                    "methodName": "v1.compute.instances.stop",
                    "status": {},
                    "authenticationInfo": {"principalEmail": "owner@example.invalid"},
                },
            },
            {
                "timestamp": format_utc(NOW - timedelta(minutes=1)),
                "operation": {"id": "op-manual", "last": True},
                "protoPayload": {"methodName": "v1.compute.instances.stop", "status": {}},
            },
        ]
        a.run()
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual((a.reset_calls, len(a.slack_messages), len(a.issues)), (0, 0, 0))

    # 停止した VM を起動した直後は、サイトの起動を待っている間の 1 回の失敗ではリセットしない
    def test_停止していたVMを起動した後も2回続けて失敗するまでリセットせず停止のIssueには復旧を書く(self):
        for who, issues in ((EGRESS_SA, 1), ("owner@example.invalid", 0)):
            with self.subTest(who=who):
                a = FakeApi()
                a.site_ok = False
                a.vm_status = "TERMINATED"
                a.stop_audit_logs = [
                    {
                        "timestamp": format_utc(NOW - timedelta(minutes=1)),
                        "protoPayload": {
                            "methodName": "v1.compute.instances.stop",
                            "status": {},
                            "authenticationInfo": {"principalEmail": who},
                        },
                    },
                ]
                a.run()
                a.advance(minutes=5)
                a.run()
                self.assertEqual(len(a.issues), issues)

                a.advance(hours=1)
                a.vm_status = "RUNNING"
                a.started = a.now - timedelta(minutes=1)
                self.assertEqual(a.run(), 200)
                self.assertEqual((a.reset_calls, len(a.slack_messages)), (0, 0))

                a.advance(minutes=5)
                a.site_ok = True
                self.assertEqual(a.run(), 200)
                self.assertEqual((a.reset_calls, len(a.slack_messages), len(a.issues)), (0, 0, issues))
                if issues:
                    self.assertIn("復旧", a.issues[0]["comments"][-1])

    # 自動停止（egress-guard、billing-guard）が続いている間に、VM の状態を一時的に読めなくても通知しない
    def test_自動停止の間にVMの状態を読めなくなっても通知もIssueへの追記もしない(self):
        a = FakeApi()
        a.site_ok = False
        a.vm_status = "TERMINATED"
        a.month_state = {
            "costIntervalStart": "2026-12-01T08:00:00Z",
            "stopped": {"amountJpy": 3200, "at": format_utc(NOW - timedelta(minutes=3))},
        }
        a.run()
        a.advance(minutes=5)
        a.run()
        a.vm_error = make_http_error(503)
        for _ in range(3):
            a.advance(minutes=5)
            self.assertEqual(a.run(), 500)
        a.vm_error = None
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual((a.reset_calls, len(a.slack_messages), len(a.issues)), (0, 0, 1))
        self.assertEqual(a.issues[0]["comments"], [])

    # 9. 手動の停止の記録がない停止は、リセットせずに通知する。
    #    失敗した停止の操作（終了エントリだけにエラーがあるものを含む）は、手動の停止とみなさない
    def test_手動停止の記録がない停止や失敗した停止操作はリセットせず通知する(self):
        a = FakeApi()
        a.site_ok = False
        a.vm_status = "TERMINATED"
        # 開始エントリは成功扱いだが、終了エントリに非 0 のエラーコードがある。
        a.stop_audit_logs = [
            {
                "timestamp": format_utc(NOW - timedelta(minutes=3)),
                "operation": {"id": "op-failed", "first": True},
                "protoPayload": {
                    "methodName": "v1.compute.instances.stop",
                    "status": {},
                    "authenticationInfo": {"principalEmail": "owner@example.invalid"},
                },
            },
            {
                "timestamp": format_utc(NOW - timedelta(minutes=2)),
                "operation": {"id": "op-failed", "last": True},
                "protoPayload": {
                    "methodName": "v1.compute.instances.stop",
                    "status": {"code": 7, "message": "PERMISSION_DENIED"},
                },
            },
        ]
        a.run()
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual((a.reset_calls, len(a.slack_messages), len(a.issues)), (0, 1, 1))
        self.assertIn("監査ログに停止操作の記録がない", a.slack_messages[0][1])

    # 10. 起動、停止、修復の途中は 30 分まで待ち、超えたら通知する
    def test_起動や停止や修復の途中は30分まで待ち超えたら通知する(self):
        for status in ("STAGING", "STOPPING", "REPAIRING"):
            with self.subTest(status=status):
                a = FakeApi()
                a.site_ok = False
                a.vm_status = status
                a.run()
                # 5 分〜30 分ちょうどまでは待つ。
                for mins in (5, 15, 30):
                    a.now = NOW + timedelta(minutes=mins)
                    self.assertEqual(a.run(), 200)
                    self.assertEqual((a.reset_calls, len(a.slack_messages)), (0, 0))
                # 30 分を超えたら通知する。
                a.now = NOW + timedelta(minutes=30, seconds=1)
                self.assertEqual(a.run(), 200)
                self.assertEqual((a.reset_calls, len(a.slack_messages)), (0, 1))
                self.assertIn("30 分以上経過", a.slack_messages[0][1])

    # 11. 状態ファイルがない（404）ときは、記録がないものとして扱う。
    #     VM、2 つの関数の状態、監査ログのどれかを読めないときはリセットしない。
    #     仕様の 3 節のとおりに通知し、ハートビートを送らない
    def test_404は記録なしとして扱いVMや他関数状態や監査ログを読めなければリセットせず通知しハートビートを送らない(self):
        # 404（None）なら通常どおりリセットできる。
        ok_api = FakeApi()
        ok_api.site_ok = False
        ok_api.egress_state = None
        ok_api.month_state = None
        ok_api.run()
        ok_api.advance(minutes=5)
        self.assertEqual(ok_api.run(), 200)
        self.assertEqual((ok_api.reset_calls, ok_api.pings), (1, 2))

        # egress-state.json を読めない（RUNNING）→ 即通知・リセットなし・ハートビートなし
        eg = FakeApi()
        eg.site_ok = False
        eg.egress_state_error = OSError("storage")
        eg.run()
        eg.advance(minutes=5)
        self.assertEqual(eg.run(), 500)
        self.assertEqual((eg.reset_calls, len(eg.slack_messages), eg.pings), (0, 1, 1))
        self.assertIn("egress-guard` か `billing-guard` の状態を確認できない", eg.slack_messages[0][1])

        # month-state.json を読めない（RUNNING）→ 即通知・リセットなし・ハートビートなし
        mo = FakeApi()
        mo.site_ok = False
        mo.month_state_error = OSError("storage")
        mo.run()
        mo.advance(minutes=5)
        self.assertEqual(mo.run(), 500)
        self.assertEqual((mo.reset_calls, len(mo.slack_messages), mo.pings), (0, 1, 1))

        # VM を読めない → 次の確認でも失敗したら通知・リセットなし・ハートビートなし
        vm = FakeApi()
        vm.site_ok = False
        vm.vm_error = make_http_error(503)
        vm.run()
        vm.advance(minutes=5)
        self.assertEqual(vm.run(), 500)
        self.assertEqual((vm.reset_calls, len(vm.slack_messages)), (0, 0))
        vm.advance(minutes=5)
        self.assertEqual(vm.run(), 500)
        self.assertEqual((vm.reset_calls, len(vm.slack_messages), vm.pings), (0, 1, 1))
        self.assertIn("VM の状態を取得できない", vm.slack_messages[0][1])

        # 停止中に監査ログを読めない → 次の確認でも決められなければ通知・リセットなし・ハートビートなし
        au = FakeApi()
        au.site_ok = False
        au.vm_status = "TERMINATED"
        au.stop_audit_error = RuntimeError("log_page_limit")
        au.run()
        au.advance(minutes=5)
        self.assertEqual(au.run(), 500)
        self.assertEqual((au.reset_calls, len(au.slack_messages)), (0, 0))
        au.advance(minutes=5)
        self.assertEqual(au.run(), 500)
        self.assertEqual((au.reset_calls, len(au.slack_messages), au.pings), (0, 1, 1))
        self.assertIn("止まった理由を確認できません", au.slack_messages[0][1])

    # 12. リセットの時刻を状態に書けなければ、リセットしない。
    #     リセットの要求がエラーになっても、もう一度リセットしない
    def test_リセット時刻を状態に書けなければリセットせず要求エラーでも二度目はリセットしない(self):
        # 書き込み失敗時はリセットしない。
        a = FakeApi()
        a.site_ok = False
        a.run()
        a.advance(minutes=5)
        a.write_conflict = True
        self.assertEqual(a.run(), 500)
        self.assertEqual(a.reset_calls, 0)
        self.assertNotIn("lastResetAt", a.state)

        # 書き込み成功後にリセット要求がエラーになっても、次の実行でもう一度リセットせず通知する。
        b = FakeApi()
        b.site_ok = False
        b.run()
        b.advance(minutes=5)
        b.reset_error = make_http_error(500)
        self.assertEqual(b.run(), 500)
        self.assertEqual(b.reset_calls, 1)
        self.assertEqual(b.state["outage"]["stage"], "reset")

        b.advance(minutes=5)
        b.reset_error = None
        self.assertEqual(b.run(), 200)
        self.assertEqual(b.reset_calls, 1)
        self.assertEqual(len(b.slack_messages), 1)

    # 13. 自分の状態を読めないときは、リセットも通知もせず、ハートビートを送らない
    def test_自分の状態を読めないときはリセットも通知もせずハートビートを送らない(self):
        a = FakeApi()
        a.site_ok = False
        a.read_state_error = OSError("gcs_down")
        self.assertEqual(a.run(), 500)
        a.advance(minutes=5)
        self.assertEqual(a.run(), 500)
        self.assertEqual((a.reset_calls, len(a.slack_messages), len(a.issues), a.pings), (0, 0, 0, 0))

    # 14. Slack に送れなければ、ハートビートを送らず、次の実行で送り直す
    def test_Slackに送れなければハートビートを送らず次の実行で送り直す(self):
        a = FakeApi()
        a.site_ok = False
        a.run()
        a.advance(minutes=5)
        a.run()
        a.advance(minutes=5)
        a.slack_error = OSError("slack_down")
        self.assertEqual(a.run(), 500)
        self.assertEqual((len(a.slack_messages), a.pings), (0, 2))

        a.advance(minutes=5)
        a.slack_error = None
        self.assertEqual(a.run(), 200)
        self.assertEqual((len(a.slack_messages), a.pings), (1, 3))

    # 15. 同じ問題が続く間と、復旧から 24 時間以内の再発は、同じ Issue に足す。
    #     24 時間を過ぎた再発は、新しい Issue にする
    def test_継続中と復旧後24時間以内の再発は同じIssueに足し24時間超は新しいIssueにする(self):
        a = FakeApi()
        a.site_ok = False
        a.run()
        a.advance(minutes=5)
        a.run()  # リセット → Issue #1 作成
        a.advance(minutes=5)
        a.run()  # 通知 → Issue #1 コメント 1
        a.advance(minutes=5)
        a.site_ok = True
        a.run()  # 復旧 → Issue #1 コメント 2
        self.assertEqual(len(a.issues), 1)
        self.assertEqual(len(a.issues[0]["comments"]), 2)

        # 復旧から 23 時間後に再発 → 同じ Issue #1 に追記
        a.advance(hours=23)
        a.site_ok = False
        a.run()
        a.advance(minutes=5)
        a.run()  # 24h クールダウン内なので即通知 → Issue #1 コメント 3
        self.assertEqual(len(a.issues), 1)
        self.assertEqual(len(a.issues[0]["comments"]), 3)

        # 再度復旧
        a.advance(minutes=5)
        a.site_ok = True
        a.run()  # Issue #1 コメント 4
        self.assertEqual(len(a.issues[0]["comments"]), 4)

        # 復旧から 24 時間 1 分後に再発 → 新しい Issue #2
        a.advance(hours=24, minutes=1)
        a.site_ok = False
        a.run()
        a.advance(minutes=5)
        a.run()
        self.assertEqual(len(a.issues), 2)

    # 新しい Issue にする再発の通知には、前の Issue の URL を書かない
    def test_24時間を過ぎた再発の通知には前のIssueのURLを書かない(self):
        a = FakeApi()
        a.site_ok = False
        a.vm_status = "TERMINATED"
        a.run()
        a.advance(minutes=5)
        a.run()
        a.advance(minutes=5)
        a.site_ok = True
        a.run()
        a.advance(hours=25)
        a.site_ok = False
        a.run()
        a.advance(minutes=5)
        a.run()
        self.assertEqual((len(a.slack_messages), len(a.issues)), (2, 2))
        self.assertNotIn("/issues/1", a.slack_messages[1][1])
        self.assertIn("未作成", a.slack_messages[1][1])

    # 16. 続いている間の追記は、進んだときと 1 日 1 回だけにする
    def test_続いている間の追記は進んだときと1日1回だけにする(self):
        a = FakeApi()
        a.site_ok = False
        a.run()
        a.advance(minutes=5)
        a.run()  # リセット（Issue 作成）
        a.advance(minutes=5)
        a.run()  # 通知（コメント 1）
        self.assertEqual(len(a.issues[0]["comments"]), 1)

        # 23 時間 55 分の間は何回実行しても追記しない。
        for _ in range(3):
            a.advance(hours=7)
            self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.issues[0]["comments"]), 1)

        # 最後の投稿から 24 時間たったら 1 回だけ追記する。
        a.advance(hours=3)
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.issues[0]["comments"]), 2)

        # 直後の実行では追記しない。
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.issues[0]["comments"]), 2)

    # 17. Issue を作った直後に状態を書けなくても、次の実行で 2 件目を作らない
    def test_Issueを作った直後に状態を書けなくても次の実行で2件目を作らない(self):
        a = FakeApi()
        a.site_ok = False
        a.run()
        a.advance(minutes=5)
        # 1 回目（リセット前保存）OK、2 回目（Slack 後保存は変更なしでスキップ）、
        # 2 回目の実書き込み（Issue 作成前の createAttempted 保存）OK、
        # 3 回目の実書き込み（Issue 作成直後の番号保存）でエラー、
        # 4 回目の実書き込み（run 末尾の保存）でもエラーにする。
        a.write_state_errors = [None, None, OSError("save_fail"), OSError("save_fail")]
        self.assertEqual(a.run(), 500)
        self.assertEqual(len(a.issues), 1)
        self.assertIsNone(a.state["issues"]["outage"]["number"])

        # 次の実行では marker で既存の Issue #1 を見つけ、2 件目を作らない。
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.issues), 1)
        self.assertEqual(a.issue_create_calls, 1)
        self.assertEqual(a.state["issues"]["outage"]["number"], 1)

    # 18. GitHub に書けなくても、リセットと通知は行う。ハートビートは送らず、次の実行で書く
    def test_GitHubに書けなくてもリセットと通知を行いハートビートを送らず次の実行で書く(self):
        a = FakeApi()
        a.site_ok = False
        a.github_create_error = make_http_error(503)
        a.run()
        a.advance(minutes=5)
        self.assertEqual(a.run(), 500)
        self.assertEqual((a.reset_calls, len(a.issues), a.pings), (1, 0, 1))
        self.assertTrue(a.state["issues"]["outage"]["pending"])

        # 次の実行も GitHub は落ちたままだが、Slack 通知は送られる。
        a.advance(minutes=5)
        self.assertEqual(a.run(), 500)
        self.assertEqual((len(a.slack_messages), len(a.issues), a.pings), (1, 0, 1))

        # GitHub が回復したら、溜まっていた文が Issue とコメントに書かれる。
        a.advance(minutes=5)
        a.github_create_error = None
        self.assertEqual(a.run(), 200)
        self.assertEqual((len(a.issues), len(a.issues[0]["comments"]), a.pings), (1, 1, 2))
        self.assertEqual(a.state["issues"]["outage"]["pending"], [])

    # 19. 監査ログ、API のエラー、サイトの応答に入れた IP アドレス、メールアドレス、
    #     任意の文字列、トークン、URL が、Issue、Slack、ログのどれにも出ない
    def test_外部由来のIPやメールや任意文字列やトークンやURLがIssueやSlackやログに出ない(self):
        secret_ip = "203." + "0.113.42"
        secret_email = "attacker@evil.example"
        secret_text = "INJECTED_ARBITRARY_STRING_999"
        secret_token = "github" + "_pat_" + "SECRETTOKEN123456"
        secret_url = "https://" + "hooks.slack.com/" + "services/T11/B22/SECRET"
        secret_hc = "https://hc-ping.invalid/secret-uuid-path"

        a = FakeApi()
        a.config = {
            "slack_webhook_url": secret_url,
            "healthcheck_url": secret_hc,
            "github_token": secret_token,
        }
        a.site_ok = False
        # 不正なサイトエラー文字列を返しても、許可値に丸められる。
        a.site_error = f"ERROR {secret_ip} {secret_text} {secret_url}"
        a.recent_audit_logs = [
            {
                "timestamp": format_utc(NOW - timedelta(minutes=10)),
                "operation": {"id": "op-1", "first": True},
                "protoPayload": {
                    "methodName": "v1.compute.instances.reset",
                    "status": {},
                    "authenticationInfo": {"principalEmail": secret_email},
                    "requestMetadata": {"callerIp": secret_ip},
                    "request": {"note": secret_text},
                },
            },
            {
                "timestamp": format_utc(NOW - timedelta(minutes=5)),
                "protoPayload": {
                    "methodName": f"v1.custom.{secret_text}",
                    "status": {},
                },
            },
        ]
        a.memory_error = RuntimeError(f"boom {secret_ip} {secret_email} {secret_token} {secret_url}")
        a.sent_bytes_error = ValueError(f"bad {secret_text} {secret_hc}")

        a.run()
        a.advance(minutes=5)
        a.run()
        a.advance(minutes=5)
        a.run()

        outputs = [
            *a.logs,
            *(msg for _, msg in a.slack_messages),
            *(i["title"] + "\n" + i["body"] + "\n" + "\n".join(i["comments"]) for i in a.issues),
        ]
        combined = "\n".join(outputs)
        for forbidden in (secret_ip, secret_email, secret_text, secret_token, secret_url, secret_hc):
            self.assertNotIn(forbidden, combined)
        # ログには SITE_URL も出力しない。
        self.assertNotIn(ENV["SITE_URL"], "\n".join(a.logs))

    # 20. ログのフィルターが空なら、ログの途絶を判定しない。設定があれば、30 分の途絶で 1 回通知して
    #     Issue を作り、起動とリセットから 30 分以内、サイトの障害中、VM が RUNNING でないときは判定しない
    def test_ログの途絶は条件を満たすときだけ1回通知しIssueを作り除外条件では判定しない(self):
        # フィルターが空なら判定しない。
        a = FakeApi()
        a.heartbeat_log_present = False
        self.assertEqual(a.run(ENV | {"LOG_HEARTBEAT_FILTER": ""}), 200)
        self.assertEqual((a.heartbeat_log_calls, len(a.slack_messages), len(a.issues)), (0, 0, 0))

        env_with_filter = ENV | {"LOG_HEARTBEAT_FILTER": 'logName:"portfolio-heartbeat"'}

        # 起動から 30 分以内は判定しない。
        b = FakeApi()
        b.heartbeat_log_present = False
        b.started = NOW - timedelta(minutes=30)
        self.assertEqual(b.run(env_with_filter), 200)
        self.assertEqual((b.heartbeat_log_calls, len(b.slack_messages)), (0, 0))

        # リセットから 30 分以内は判定しない。
        c = FakeApi()
        c.heartbeat_log_present = False
        c.state = {"mode": "on", "lastResetAt": format_utc(NOW - timedelta(minutes=30))}
        self.assertEqual(c.run(env_with_filter), 200)
        self.assertEqual((c.heartbeat_log_calls, len(c.slack_messages)), (0, 0))

        # サイトの障害中は判定しない。
        d = FakeApi()
        d.site_ok = False
        d.heartbeat_log_present = False
        self.assertEqual(d.run(env_with_filter), 200)
        self.assertEqual((d.heartbeat_log_calls, len(d.slack_messages)), (0, 0))

        # VM が RUNNING でないときは判定しない。
        e = FakeApi()
        e.vm_status = "TERMINATED"
        e.heartbeat_log_present = False
        self.assertEqual(e.run(env_with_filter), 200)
        self.assertEqual((e.heartbeat_log_calls, len(e.slack_messages)), (0, 0))

        # 条件を満たせば 1 回だけ通知し Issue を作り、復旧したら Issue に書く。
        f = FakeApi()
        f.heartbeat_log_present = False
        self.assertEqual(f.run(env_with_filter), 200)
        self.assertEqual((len(f.slack_messages), len(f.issues)), (1, 1))
        self.assertIn("調査用のログが届かなくなりました", f.slack_messages[0][1])

        f.advance(minutes=5)
        self.assertEqual(f.run(env_with_filter), 200)
        self.assertEqual(len(f.slack_messages), 1)

        f.advance(minutes=5)
        f.heartbeat_log_present = True
        self.assertEqual(f.run(env_with_filter), 200)
        self.assertEqual(len(f.issues[0]["comments"]), 1)
        self.assertIn("再開", f.issues[0]["comments"][0])

    # 21. トークンの期限まで 7 日を切ったら 1 回だけ通知する。ヘッダーがなければ通知しない。
    #     トークンが使えなければハートビートを送らない
    def test_トークン期限まで7日を切ったら1回通知しヘッダーなしは通知せず無効ならハートビートを送らない(self):
        # 7 日未満で 1 回だけ通知。
        a = FakeApi()
        a.github_token_expiration = "2027-01-04 00:00:00 UTC"
        self.assertEqual(a.run(), 200)
        self.assertEqual((len(a.slack_messages), a.pings), (1, 1))
        self.assertIn("GitHub トークンの期限まで 7 日を切りました", a.slack_messages[0][1])

        # 翌日も期限が同じなら再通知しない。
        a.advance(hours=24)
        self.assertEqual(a.run(), 200)
        self.assertEqual((len(a.slack_messages), a.pings), (1, 2))

        # ヘッダーがなければ通知しない。
        b = FakeApi()
        b.github_token_expiration = None
        self.assertEqual(b.run(), 200)
        self.assertEqual((len(b.slack_messages), b.pings), (0, 1))

        # トークンが使えなければハートビートを送らない。
        c = FakeApi()
        c.github_token_error = make_http_error(401)
        self.assertEqual(c.run(), 500)
        self.assertEqual(c.pings, 0)

    # 22. simulate ではリセットせず、Slack と Issue に「テスト」と付ける。
    #     on に切り替えた後の障害は、すぐにリセットでき、新しい Issue になる
    def test_simulateではリセットせずテストと付けonに切り替え後はすぐリセットし新しいIssueになる(self):
        sim_env = ENV | {"MODE": "simulate"}
        a = FakeApi()
        a.site_ok = False
        a.run(sim_env)
        a.advance(minutes=5)
        a.run(sim_env)  # リセット条件を満たすがリセットせず、テスト Issue 作成
        self.assertEqual((a.reset_calls, len(a.issues)), (0, 1))
        self.assertIn("テスト", a.issues[0]["title"])
        self.assertIn("テスト", a.issues[0]["body"])
        self.assertNotIn("lastResetAt", a.state)

        a.advance(minutes=5)
        a.run(sim_env)  # テスト通知
        self.assertEqual((a.reset_calls, len(a.slack_messages)), (0, 1))
        self.assertIn("🧪 *[ops-watch / テスト]", a.slack_messages[0][1])
        self.assertIn("テスト設定のためリセットは実行せず", a.slack_messages[0][1])

        # on に切り替えると simulate の状態が捨てられ、新しい障害ですぐリセットし新しい Issue になる。
        a.advance(minutes=5)
        a.run(ENV)
        a.advance(minutes=5)
        self.assertEqual(a.run(ENV), 200)
        self.assertEqual((a.reset_calls, len(a.issues)), (1, 2))
        self.assertNotIn("テスト", a.issues[1]["title"])

    # 23. 何も起きていない実行と、障害が続いているだけの実行では、状態を書かない
    def test_何も起きていない実行と障害が続いているだけの実行では状態を書かない(self):
        # 初期状態でトークン確認済みなら、何も起きていない実行は状態を書かない。
        a = FakeApi()
        a.state = {"mode": "on", "tokenCheckedAt": format_utc(NOW)}
        self.assertEqual(a.run(), 200)
        self.assertEqual(a.write_count, 0)

        # {} から始めて何も起きておらずトークン確認に失敗したときも、mode だけを書かない。
        b = FakeApi()
        b.github_token_error = make_http_error(500)
        self.assertEqual(b.run(), 500)
        self.assertEqual(b.write_count, 0)

        # 障害が続いているだけの実行（notified 継続中）では状態を書かない。
        c = FakeApi()
        c.site_ok = False
        c.run()
        c.advance(minutes=5)
        c.run()
        c.advance(minutes=5)
        c.run()
        writes_before = c.write_count
        c.advance(minutes=5)
        self.assertEqual(c.run(), 200)
        self.assertEqual(c.write_count, writes_before)

    # 24. サイトの確認に失敗しただけなら、ハートビートを送る
    def test_サイトの確認に失敗しただけならハートビートを送る(self):
        a = FakeApi()
        a.site_ok = False
        a.site_error = "タイムアウト"
        self.assertEqual(a.run(), 200)
        self.assertEqual(a.pings, 1)

    # 25. 文面が仕様と一致する
    def test_Slackの文面が仕様12節とすべて一致する(self):
        cfg = parse_env(ENV)
        sim_cfg = parse_env(ENV | {"MODE": "simulate"})
        first_failed = datetime(2026, 12, 28, 13, 0, tzinfo=timezone.utc)
        reset_at = datetime(2026, 12, 28, 13, 5, tzinfo=timezone.utc)
        last_reset_at = datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc)
        last_start = datetime(2026, 12, 27, 0, 0, tzinfo=timezone.utc)
        expires_at = datetime(2027, 1, 3, 0, 0, tzinfo=timezone.utc)

        cases = [
            (
                "reset_failed",
                "RUNNING",
                "prod の VM を 1 回リセットしましたが、次の確認でも復旧していません。",
                "1 回リセット済み（2026-12-28 22:05 JST）、復旧せず",
            ),
            (
                "recent_reset",
                "RUNNING",
                "直近 24 時間以内にリセット済みのため、今回はリセットしていません。",
                "リセットなし（直近 24 時間以内にリセット済み: 2026-12-28 19:00 JST）",
            ),
            (
                "stopped_no_manual",
                "TERMINATED",
                "prod の VM が停止（`TERMINATED`）しており、監査ログに停止操作の記録がないため、リセットしていません。",
                "リセットなし（VM 停止中・監査ログに停止操作なし）",
            ),
            (
                "vm_unavailable",
                "取得できず",
                "prod の VM の状態を取得できないため、リセットしていません。",
                "リセットなし（VM の状態を取得できず）",
            ),
            (
                "guard_state_unavailable",
                "RUNNING",
                "`egress-guard` か `billing-guard` の状態を確認できないため、リセットしていません。",
                "リセットなし（egress-guard か billing-guard の状態を確認できず）",
            ),
            (
                "stop_reason_unknown",
                "STOPPED",
                "prod の VM が停止（`STOPPED`）していますが、監査ログか `billing-guard` の状態を読めず、止まった理由を確認できません。リセットはしていません。",
                "リセットなし（VM 停止中・止まった理由を確認できず）",
            ),
            (
                "guard_stopping_running",
                "RUNNING",
                "`egress-guard` の自動停止の途中、または `billing-guard` の停止記録があるまま prod の VM が `RUNNING` のため、リセットしていません。",
                "リセットなし（自動停止の進行中または停止記録ありのまま RUNNING）",
            ),
            (
                "transition_timeout",
                "REPAIRING",
                "prod の VM が起動・停止・修復の途中（`REPAIRING`）のまま最初の失敗から 30 分以上経過したため、リセットせずに通知しています。",
                "リセットなし（起動・停止・修復の途中のまま 30 分経過）",
            ),
        ]
        for reason, vm_status, sentence, memo in cases:
            with self.subTest(reason=reason):
                expected = f"""<!channel> 🚨 *[ops-watch] サイトが停止し、自動復旧できませんでした*

`https://check.example.invalid/api/health` のヘルスチェックに連続で失敗しました。{sentence}
急ぎで対応してください（止まっている間、稼働率が下がり続けます）。
まず、Claude のスレッドに「この通知を調べて」と書いて、この通知を貼ってください。

```
日時: 2026-12-28 22:15 JST
対象: example-prod / us-west1-b / example-web（https://check.example.invalid/api/health）
状態: ヘルスチェック連続失敗（開始: 2026-12-28 22:00 JST / VM: {vm_status} / エラー: HTTP 503）
行ったこと: {memo}
Issue: 未作成（この通知の後に作る）
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project example-admin --freshness=1d
```"""
                actual = format_outage_slack(
                    cfg,
                    now=NOW,
                    first_failed_at=first_failed,
                    vm_status=vm_status,
                    error_type="HTTP 503",
                    reason=reason,
                    reset_at=reset_at,
                    last_reset_at=last_reset_at,
                )
                self.assertEqual(actual, expected)

        # simulate のリセット条件文面
        sim_expected = """<!channel> 🧪 *[ops-watch / テスト] サイトが停止し、自動復旧できませんでした*

テスト設定（simulate）による通知です。prod の VM のリセットは行っていません。
`https://check.example.invalid/api/health` のヘルスチェックに連続で失敗しました。テスト設定のためリセットは実行せず、次の確認でも失敗しました。
急ぎで対応してください（止まっている間、稼働率が下がり続けます）。
まず、Claude のスレッドに「この通知を調べて」と書いて、この通知を貼ってください。

```
日時: 2026-12-28 22:15 JST
対象: example-prod / us-west1-b / example-web（https://check.example.invalid/api/health）
状態: ヘルスチェック連続失敗（開始: 2026-12-28 22:00 JST / VM: RUNNING / エラー: タイムアウト）
行ったこと: リセットなし（テスト設定）
Issue: https://github.com/example-org/example-ops/issues/1
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project example-admin --freshness=1d
```"""
        self.assertEqual(
            format_outage_slack(
                sim_cfg,
                now=NOW,
                first_failed_at=first_failed,
                vm_status="RUNNING",
                error_type="タイムアウト",
                reason="reset_failed",
                issue_url="https://github.com/example-org/example-ops/issues/1",
            ),
            sim_expected,
        )

        # ログの途絶（E）
        log_gap_expected = """<!channel> ⚠️ *[ops-watch] prod の VM から調査用のログが届かなくなりました*

prod の VM は `RUNNING` ですが、直近 30 分間、Cloud Logging にハートビートのログが届いていません。自動復旧は行っていません。
今日中に対応してください（途絶えている間のログは後から取得できません）。
まず、Claude のスレッドに「この通知を調べて」と書いて、この通知を貼ってください。

```
日時: 2026-12-28 22:15 JST
対象: example-prod / us-west1-b / example-web
状態: VM は RUNNING だが直近 30 分間ハートビートログなし（最終起動: 2026-12-27 09:00 JST）
行ったこと: 自動復旧なし（通知のみ）
Issue: 未作成（この通知の後に作る）
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project example-admin --freshness=1d
```"""
        self.assertEqual(
            format_log_gap_slack(cfg, now=NOW, last_start_at=last_start),
            log_gap_expected,
        )

        # GitHub トークンの期限（E）
        token_expected = """<!channel> ⚠️ *[ops-watch] GitHub トークンの期限まで 7 日を切りました（期限: 2027-01-03）*

`example-org/example-ops` の Issue 操作に使う GitHub の fine-grained PAT の有効期限まで 7 日を切りました（期限: 2027-01-03 09:00 JST）。自動更新は行っていません。
2027-01-03 までに対応してください（期限切れ後は作り直しが必要です）。
まず、Claude のスレッドに「この通知を調べて」と書いて、この通知を貼ってください。

```
日時: 2026-12-28 22:15 JST
対象: example-org/example-ops 用 GitHub fine-grained PAT（設定ファイル: ops-notify.json）
状態: 有効期限まで 7 日未満（期限: 2027-01-03 09:00 JST）
行ったこと: 自動更新なし（通知のみ）
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project example-admin --freshness=1d
```"""
        self.assertEqual(
            format_token_expiry_slack(cfg, now=NOW, expires_at=expires_at),
            token_expected,
        )

        # simulate 時のログ途絶・トークン期限（⚠️ が 🧪 に変わり、先頭行が足される）
        sim_log_gap = format_log_gap_slack(sim_cfg, now=NOW, last_start_at=last_start)
        self.assertTrue(
            sim_log_gap.startswith(
                "<!channel> 🧪 *[ops-watch / テスト] prod の VM から調査用のログが届かなくなりました*\n\n"
                "テスト設定（simulate）による通知です。prod の VM のリセットは行っていません。\n"
            )
        )
        sim_token = format_token_expiry_slack(sim_cfg, now=NOW, expires_at=expires_at)
        self.assertTrue(
            sim_token.startswith(
                "<!channel> 🧪 *[ops-watch / テスト] GitHub トークンの期限まで 7 日を切りました（期限: 2027-01-03）*\n\n"
                "テスト設定（simulate）による通知です。prod の VM のリセットは行っていません。\n"
            )
        )

    # 26. 外部の呼び出しが遅く、130 秒を過ぎたら、GitHub などの新しい呼び出しを始めず、
    #     Slack への送信と状態の保存は行う
    def test_130秒を過ぎたらGitHubなどの新しい呼び出しを始めずSlack送信と状態保存は行う(self):
        a = FakeApi()
        a.site_ok = False
        a.run()
        a.advance(minutes=5)
        a.run()  # リセット済み
        issue_creates_before = a.issue_create_calls
        issue_comments_before = a.issue_comment_calls
        token_checks_before = a.token_check_calls

        a.advance(minutes=5)
        # get_vm に 131 秒かかった状況を作る。
        a.delay_on_get_vm = timedelta(seconds=131)
        self.assertEqual(a.run(), 500)

        # Slack への送信と状態の保存は行われる。
        self.assertEqual(len(a.slack_messages), 1)
        self.assertEqual(a.state["outage"]["stage"], "notified")
        self.assertIn("notifiedAt", a.state["outage"])
        # GitHub への新しい呼び出しは始まらない。
        self.assertEqual(a.issue_create_calls, issue_creates_before)
        self.assertEqual(a.issue_comment_calls, issue_comments_before)
        self.assertEqual(a.token_check_calls, token_checks_before)
        # pending には保存され、次の実行で書かれる。
        self.assertTrue(a.state["issues"]["outage"]["pending"])
        self.assertEqual(a.pings, 2)

    # 27. billing-guard の記録があっても、VM を取得できない理由が HTTP 4xx でなければ、
    #     次の確認でも失敗したときに通知する。前の月の記録は使わない
    def test_VM取得失敗が4xxでない場合と前月のbilling記録では次の確認で通知する(self):
        # HTTP 4xx かつ今月の停止記録あり → Issue だけ（通知なし）
        g = FakeApi()
        g.site_ok = False
        g.vm_error = make_http_error(403)
        g.month_state = {
            "costIntervalStart": "2026-12-01T08:00:00Z",
            "stopped": {"amountJpy": 3500, "at": "2026-12-28T12:00:00Z"},
        }
        g.run()
        g.advance(minutes=5)
        self.assertEqual(g.run(), 500)
        self.assertEqual((len(g.slack_messages), len(g.issues)), (0, 1))

        # HTTP 503（4xx でない）＋今月の停止記録あり → 次の確認で通知
        a = FakeApi()
        a.site_ok = False
        a.vm_error = make_http_error(503)
        a.month_state = {
            "costIntervalStart": "2026-12-01T08:00:00Z",
            "stopped": {"amountJpy": 3500, "at": "2026-12-28T12:00:00Z"},
        }
        a.run()
        a.advance(minutes=5)
        self.assertEqual(a.run(), 500)
        self.assertEqual(len(a.slack_messages), 0)
        a.advance(minutes=5)
        self.assertEqual(a.run(), 500)
        self.assertEqual(len(a.slack_messages), 1)
        self.assertIn("VM の状態を取得できない", a.slack_messages[0][1])

        # HTTP 403 だが前の月の記録 → 前の月の記録は使わず、次の確認で通知
        b = FakeApi()
        b.site_ok = False
        b.vm_error = make_http_error(403)
        b.month_state = {
            "costIntervalStart": "2026-11-01T07:00:00Z",
            "stopped": {"amountJpy": 3500, "at": "2026-11-28T12:00:00Z"},
        }
        b.run()
        b.advance(minutes=5)
        self.assertEqual(b.run(), 500)
        self.assertEqual(len(b.slack_messages), 0)
        b.advance(minutes=5)
        self.assertEqual(b.run(), 500)
        self.assertEqual(len(b.slack_messages), 1)


if __name__ == "__main__":
    unittest.main()
