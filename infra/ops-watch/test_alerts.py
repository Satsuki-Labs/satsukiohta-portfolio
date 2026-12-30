"""外部サービスを使わず、ops-watch の見覚えのない変更・ログイン通知、Issue での返事確認、自動停止を確かめる。"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest import mock

import requests

from alerts import (
    Finding,
    format_auto_stop_requested_slack,
    format_intrusion_first_slack,
    format_intrusion_second_slack,
    format_issue_link_slack,
    format_issue_unreadable_slack,
    format_stop_not_completed_slack,
    format_vm_stopped_slack,
    validate_alerts_state,
)
from decide import StateConflictError, Watch, handle_request, parse_env
from issues import IssueDeletedError, format_utc
import main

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

        self.config: dict = {
            "slack_webhook_url": "https://example.invalid/slack",
            "healthcheck_url": "https://example.invalid/hc",
            "github_token": "tok_example_value",
        }
        self.config_error: Exception | None = None
        self.config_reads = 0

        self.reset_calls = 0
        self.stop_calls = 0
        self.stop_error: Exception | None = None
        self.slack_messages: list[tuple[datetime, str, list | None]] = []
        self.slack_error: Exception | None = None
        self.pings = 0

        self.issues: list[dict] = []
        self.create_issue_calls = 0
        self.create_issue_error: Exception | None = None
        self.on_create_issue = None
        self.find_issue_calls = 0
        self.find_issue_error: Exception | None = None
        self.get_issue_calls: list[int] = []
        self.get_issue_error: Exception | None = None
        self.get_issue_errors_by_num: dict[int, Exception] = {}
        self.get_issue_raw_override: dict[int, object] = {}
        self.on_get_issue = None
        self.list_closed_issues_calls: list[datetime] = []
        self.list_closed_issues_error: Exception | None = None
        self.list_closed_issues_truncated = False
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

    def close_issue_externally(self, number: int, reason: str | None = "completed") -> None:
        for issue in self.issues:
            if issue["number"] == number:
                issue["state"] = "closed"
                issue["state_reason"] = reason
                return
        raise RuntimeError("issue_not_found")

    def delete_issue_externally(self, number: int) -> None:
        for issue in self.issues:
            if issue["number"] == number:
                issue["deleted"] = True
                return
        raise RuntimeError("issue_not_found")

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
        self.config_reads += 1
        if self.config_error is not None:
            raise self.config_error
        return deepcopy(self.config)

    def slack(self, url: str, text: str, blocks=None) -> None:
        if self.slack_error is not None:
            raise self.slack_error
        self.slack_messages.append((self.now, text, deepcopy(blocks)))

    def ping(self, url: str) -> None:
        self.pings += 1

    def check_github_token(self, token: str) -> str | None:
        return None

    def get_issue(self, token: str, number: int):
        self.get_issue_calls.append(number)
        if self.on_get_issue is not None:
            self.on_get_issue(self, number)
        if number in self.get_issue_errors_by_num:
            raise self.get_issue_errors_by_num[number]
        if self.get_issue_error is not None:
            raise self.get_issue_error
        if number in self.get_issue_raw_override:
            return deepcopy(self.get_issue_raw_override[number])
        for issue in self.issues:
            if issue["number"] == number:
                if issue.get("deleted"):
                    raise IssueDeletedError(f"issue_deleted:{number}")
                return {
                    "number": issue["number"],
                    "state": issue["state"],
                    "state_reason": issue["state_reason"],
                }
        raise make_http_error(404)

    def list_closed_issues(self, token: str, since: datetime) -> tuple[list[dict], bool]:
        self.list_closed_issues_calls.append(since)
        if self.list_closed_issues_error is not None:
            raise self.list_closed_issues_error
        closed = [
            {
                "number": i["number"],
                "state": "closed",
                "state_reason": i["state_reason"],
            }
            for i in self.issues
            if i["state"] == "closed" and not i.get("deleted")
        ]
        return closed, self.list_closed_issues_truncated

    def find_issue(self, token: str, marker_tag: str, *, timeout=None, retry: bool = True) -> int | None:
        self.find_issue_calls += 1
        if self.find_issue_error is not None:
            raise self.find_issue_error
        return next((i["number"] for i in self.issues if marker_tag in i["body"]), None)

    def create_issue(self, token: str, title: str, body: str, *, timeout=None) -> dict:
        self.create_issue_calls += 1
        if self.create_issue_error is not None:
            raise self.create_issue_error
        num = len(self.issues) + 1
        self.issues.append({
            "number": num,
            "title": title,
            "body": body,
            "comments": [],
            "state": "open",
            "state_reason": None,
            "deleted": False,
        })
        if self.on_create_issue is not None:
            self.on_create_issue(self, num)
        return {"number": num}

    def create_comment(self, token: str, number: int, body: str) -> None:
        for issue in self.issues:
            if issue["number"] == number:
                issue["comments"].append(body)
                return
        raise RuntimeError("issue_not_found")

    def close_issue(self, token: str, number: int) -> None:
        for issue in self.issues:
            if issue["number"] == number:
                issue["state"] = "closed"
                issue["state_reason"] = "completed"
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
    # Issue を作ってから Slack に送り、1 通目に Issue と VM の画面のリンクがある。
    #    返事がなければ約 5 分後に 2 通目、約 10 分後に自動停止、次の実行で停止確認を送る。
    def test_Issueを作ってからSlackに送り1通目にリンクがあり5分後再通知と10分後自動停止と停止確認まで進む(self):
        a = FakeApi()
        self.assertEqual(a.run(detectors=(lambda api, now: [vm_finding()],)), 200)
        self.assertEqual((len(a.slack_messages), a.stop_calls, len(a.issues)), (1, 0, 1))
        blocks = a.slack_messages[0][2]
        self.assertIsNotNone(blocks)
        self.assertEqual(len(blocks), 2)
        first_body = blocks[0]["text"]["text"]
        self.assertIn("<https://github.com/example-org/example-ops/issues/1|この通知の Issue>", first_body)
        self.assertIn(
            "<https://console.cloud.google.com/compute/instancesDetail/zones/us-west1-b/instances/example-web?project=example-prod|Google Cloud のコンソール>",
            first_body,
        )
        self.assertIn("自分の操作なら、この Issue を閉じてください。", a.issues[0]["body"])
        self.assertIn("検知しました。1 通目の通知を送信します。", a.issues[0]["body"])
        self.assertNotIn("1 通目の通知:", a.issues[0]["body"])
        self.assertTrue(any("1 通目の通知を送信しました。" in c for c in a.issues[0]["comments"]))

        aid = first_alert_id(a)
        rec = a.state["alerts"][aid]
        self.assertEqual(rec["firstNotifiedAt"], rec["linkSentAt"])
        self.assertEqual(rec["firstNotifiedAt"], rec["readableSince"])

        # 5 分後：2 通目
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual((len(a.slack_messages), a.stop_calls), (2, 0))
        self.assertIn("【再通知】", a.slack_messages[1][1])
        self.assertIn("<https://github.com/example-org/example-ops/issues/1|この通知の Issue>", a.slack_messages[1][1])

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
        self.assertEqual(a.issues[0]["state"], "open")

    # Issue を作れないと、リンクなしですぐに送り、時間がたっても停止しない。
    #    後で作れたらリンクを送り、そこから数えて 2 通目と停止に進む
    def test_Issueを作れないとリンクなしですぐに送り停止せず後で作れたらリンクから数えて2通目と停止に進む(self):
        a = FakeApi()
        a.create_issue_error = make_http_error(503)
        self.assertEqual(a.run(detectors=(lambda api, now: [vm_finding()],)), 500)
        self.assertEqual((len(a.slack_messages), len(a.issues), a.stop_calls, a.pings), (1, 0, 0, 0))
        first_body = a.slack_messages[0][2][0]["text"]["text"]
        self.assertIn("Issue を作れなかったため、返事はまだ受け取れません", first_body)
        self.assertIn("Issue: 未作成（作成できたら、リンクを知らせる）", first_body)
        aid = first_alert_id(a)
        self.assertEqual(a.state["alerts"][aid]["stage"], "waiting_link")
        self.assertIsNone(a.state["alerts"][aid]["linkSentAt"])

        # 15 分たっても Issue を作れなければ 2 通目も停止も進まない
        for _ in range(3):
            a.advance(minutes=5)
            self.assertEqual(a.run(), 500)
        self.assertEqual((len(a.slack_messages), a.stop_calls), (1, 0))

        # 20 分後に回復 → Issue を作成し、リンク通知（8）を送る
        a.create_issue_error = None
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual((len(a.issues), len(a.slack_messages), a.stop_calls), (1, 2, 0))
        self.assertIn("返事に使う Issue を作成しました", a.slack_messages[1][1])
        self.assertIn("<https://github.com/example-org/example-ops/issues/1|この通知の Issue>", a.slack_messages[1][1])
        self.assertTrue(any("Issue のリンクを知らせました。" in c for c in a.issues[0]["comments"]))
        self.assertEqual(a.state["alerts"][aid]["stage"], "waiting_second")

        # リンク通知から 3 分後はまだ 2 通目を送らない
        a.advance(minutes=3)
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.slack_messages), 2)

        # リンク通知から 5 分後に 2 通目（リンク通知時刻が基準）
        a.advance(minutes=2)
        self.assertEqual(a.run(), 200)
        self.assertEqual((len(a.slack_messages), a.stop_calls), (3, 0))
        self.assertIn("【再通知】", a.slack_messages[2][1])

        # リンク通知から 10 分後に停止
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual(a.stop_calls, 1)

    # 閉じられたら（completed / null）、2 通目も停止も行わず、履歴に ack が残る。
    #    Issue にコメントも closePending も付けず、1 通目送信前に閉じられたら Slack にも送らない
    def test_completedまたは理由なしで閉じられたら2通目も停止もせずackを履歴に残す(self):
        for reason in ("completed", None):
            for close_after_second in (False, True):
                with self.subTest(reason=reason, close_after_second=close_after_second):
                    a = FakeApi()
                    self.assertEqual(a.run(detectors=(lambda api, now: [vm_finding()],)), 200)
                    if close_after_second:
                        a.advance(minutes=5)
                        self.assertEqual(a.run(), 200)
                        self.assertEqual(len(a.slack_messages), 2)

                    comments_before = len(a.issues[0]["comments"])
                    a.close_issue_externally(1, reason=reason)
                    a.advance(minutes=5)
                    self.assertEqual(a.run(), 200)
                    self.assertEqual(a.stop_calls, 0)
                    aid = first_alert_id(a)
                    rec = a.state["alerts"][aid]
                    self.assertEqual(rec["stage"], "acked")
                    self.assertIsNotNone(rec["ackedAt"])
                    self.assertIsNone(rec["closedReviewAt"])
                    self.assertEqual(len(a.issues[0]["comments"]), comments_before)
                    ack_hist = [h for h in a.state["history"] if h["k"] == "ack"]
                    self.assertEqual(len(ack_hist), 1)
                    self.assertEqual(ack_hist[0]["cat"], [1])

        # 1 通目の Slack 送信前に Issue が閉じられていたら、閉じたと記録し Slack には送らない
        b = FakeApi()
        b.slack_error = OSError("slack_down")
        self.assertEqual(b.run(detectors=(lambda api, now: [vm_finding()],)), 500)
        self.assertEqual((len(b.issues), len(b.slack_messages)), (1, 0))
        b.slack_error = None
        b.close_issue_externally(1, reason="completed")
        b.advance(minutes=5)
        self.assertEqual(b.run(), 200)
        self.assertEqual(len(b.slack_messages), 0)
        bid = first_alert_id(b)
        self.assertEqual(b.state["alerts"][bid]["stage"], "acked")

    # not_planned（や未知の理由）で閉じられたら、停止せず、ack ではなく closed_review が残り、
    #    検知のキーは登録したセッションの扱いに入らない
    def test_not_planned等で閉じられたら停止せずclosed_reviewを残し登録セッション扱いに入れない(self):
        for reason in ("not_planned", "duplicate", "unknown_future_reason"):
            with self.subTest(reason=reason):
                a = FakeApi()
                self.assertEqual(a.run(detectors=(lambda api, now: [vm_finding(key="sess-key-1")],)), 200)
                a.advance(minutes=5)
                self.assertEqual(a.run(), 200)
                comments_before = len(a.issues[0]["comments"])

                a.close_issue_externally(1, reason=reason)
                a.advance(minutes=5)
                self.assertEqual(a.run(), 200)
                self.assertEqual(a.stop_calls, 0)
                aid = first_alert_id(a)
                rec = a.state["alerts"][aid]
                self.assertEqual(rec["stage"], "closed_review")
                self.assertIsNone(rec["ackedAt"])
                self.assertIsNotNone(rec["closedReviewAt"])
                self.assertEqual(len(a.issues[0]["comments"]), comments_before)
                self.assertEqual([h for h in a.state["history"] if h["k"] == "ack"], [])
                rev_hist = [h for h in a.state["history"] if h["k"] == "closed_review"]
                self.assertEqual(len(rev_hist), 1)
                self.assertEqual(rev_hist[0]["cat"], [1])
                # 検知の「登録したセッションと同じに扱う」集合には入らない
                w = Watch(parse_env(ENV), a, lambda: a.now, a.logs.append)
                self.assertTrue(w.load_state())
                self.assertEqual(w._alerts._acked_finding_keys(), set())

    # Issue を読めない間（404 を含む）は停止せず、ハートビートを送らない。
    #    2 回続くと 1 回だけ通知する。読めるようになった直後には停止しない
    def test_Issueを読めない間は停止せずハートビートを止め2回続くと1回通知し回復直後は停止しない(self):
        for err_kind in ("404", "503", "invalid_json"):
            with self.subTest(err_kind=err_kind):
                a = FakeApi()
                a.run(detectors=(lambda api, now: [vm_finding()],))
                a.advance(minutes=5)
                a.run()  # 2 通目送信済み
                pings_before = a.pings

                if err_kind == "404":
                    a.get_issue_error = make_http_error(404)
                elif err_kind == "503":
                    a.get_issue_error = make_http_error(503)
                else:
                    a.get_issue_raw_override[1] = {"number": 1, "state": "weird"}

                # 1 回目の失敗（10 分時点）：停止せず、ハートビートを送らず、まだ 6 は送らない
                a.advance(minutes=5)
                self.assertEqual(a.run(), 500)
                self.assertEqual((a.stop_calls, len(a.slack_messages), a.pings), (0, 2, pings_before))
                aid = first_alert_id(a)
                self.assertEqual(a.state["alerts"][aid]["readFailures"], 1)
                self.assertIsNone(a.state["alerts"][aid]["readableSince"])

                # 2 回目の失敗：1 回だけ 6 を通知、停止せず、ハートビートを止める
                a.advance(minutes=5)
                self.assertEqual(a.run(), 500)
                self.assertEqual((a.stop_calls, len(a.slack_messages), a.pings), (0, 3, pings_before))
                self.assertIn("Issue を確認できません", a.slack_messages[2][1])
                self.assertIn("を 2 回続けて確認できませんでした", a.slack_messages[2][1])
                self.assertTrue(a.state["alerts"][aid]["readFailureNotified"])

                # 3 回目の失敗：再通知しない、停止しない
                a.advance(minutes=5)
                self.assertEqual(a.run(), 500)
                self.assertEqual((a.stop_calls, len(a.slack_messages)), (0, 3))

                # 回復直後（readableSince が設定された直後）：まだ停止しない
                a.get_issue_error = None
                a.get_issue_raw_override.clear()
                a.advance(minutes=5)
                self.assertEqual(a.run(), 200)
                self.assertEqual(a.stop_calls, 0)
                self.assertEqual(a.state["alerts"][aid]["readFailures"], 0)
                self.assertIsNotNone(a.state["alerts"][aid]["readableSince"])

                # 回復から 3 分後：4 分未満なのでまだ停止しない
                a.advance(minutes=3)
                self.assertEqual(a.run(), 200)
                self.assertEqual(a.stop_calls, 0)

                # 回復から 4 分以上続けて読めたら停止する
                a.advance(minutes=2)
                self.assertEqual(a.run(), 200)
                self.assertEqual(a.stop_calls, 1)

        # 404 は残りの通知も読み、404 以外の失敗では残りを呼ばずすべて読めなかったとする
        m = FakeApi()
        self.assertEqual(m.run(detectors=(lambda api, now: [vm_finding(key="m1")],)), 200)
        m.advance(minutes=1)
        self.assertEqual(m.run(detectors=(lambda api, now: [vm_finding(key="m2")],)), 200)
        m.get_issue_calls.clear()
        m.get_issue_errors_by_num[1] = make_http_error(404)
        m.advance(minutes=5)
        self.assertEqual(m.run(), 500)
        self.assertEqual(sorted(m.get_issue_calls), [1, 2])

        m.get_issue_calls.clear()
        m.get_issue_errors_by_num.clear()
        m.get_issue_errors_by_num[1] = make_http_error(503)
        m.advance(minutes=5)
        self.assertEqual(m.run(), 500)
        self.assertEqual(m.get_issue_calls, [1])
        # 両方とも 2 回連続で読めなかった通知の条件（1 件目）または 1 回目の失敗が記録される
        read_failures = sorted(al["readFailures"] for al in m.state["alerts"].values())
        self.assertEqual(read_failures, [1, 2])

    # 停止の直前の読み直しで閉じていれば、停止を要求しない。読み直しに失敗しても要求しない
    def test_停止直前や再試行直前の読み直しで閉じているか失敗したら停止を要求しない(self):
        # 初回停止直前の読み直しで closed を検知
        a = FakeApi()
        a.run(detectors=(lambda api, now: [vm_finding()],))
        a.advance(minutes=5)
        a.run()

        calls_before = len(a.get_issue_calls)

        def close_on_second_read(api: FakeApi, number: int) -> None:
            if len(api.get_issue_calls) == calls_before + 2:
                api.close_issue_externally(number, reason="completed")

        a.on_get_issue = close_on_second_read
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual(a.stop_calls, 0)
        self.assertEqual(a.state["alerts"][first_alert_id(a)]["stage"], "acked")

        # 初回停止直前の読み直しに失敗したら要求しない
        b = FakeApi()
        b.run(detectors=(lambda api, now: [vm_finding()],))
        b.advance(minutes=5)
        b.run()
        calls_b = len(b.get_issue_calls)

        def fail_on_second_read(api: FakeApi, number: int) -> None:
            if len(api.get_issue_calls) == calls_b + 2:
                raise make_http_error(503)

        b.on_get_issue = fail_on_second_read
        b.advance(minutes=5)
        self.assertEqual(b.run(), 500)
        self.assertEqual(b.stop_calls, 0)
        self.assertIsNone(b.state["alerts"][first_alert_id(b)]["stopRequestedAt"])

        # 再試行直前の読み直しで closed を検知したら再試行しない
        c = FakeApi()
        c.run(detectors=(lambda api, now: [vm_finding()],))
        c.advance(minutes=5)
        c.run()
        c.advance(minutes=5)
        c.stop_error = make_http_error(503)
        self.assertEqual(c.run(), 500)
        self.assertEqual(c.stop_calls, 1)

        c.stop_error = None
        calls_c = len(c.get_issue_calls)

        def close_on_retry_read(api: FakeApi, number: int) -> None:
            if len(api.get_issue_calls) == calls_c + 2:
                api.close_issue_externally(number, reason="not_planned")

        c.on_get_issue = close_on_retry_read
        c.advance(minutes=5)
        self.assertEqual(c.run(), 200)
        self.assertEqual(c.stop_calls, 1)
        self.assertEqual(c.state["alerts"][first_alert_id(c)]["stage"], "closed_review")

    # 1 回目の実行が Issue を作った直後に終わっても、次の実行で Issue を二重に作らない
    def test_1回目の実行がIssueを作った直後に終わっても次の実行で二重に作らない(self):
        a = FakeApi()

        class CrashAfterCreate(BaseException):
            pass

        def crash_right_after_create(api: FakeApi, num: int) -> None:
            raise CrashAfterCreate("simulated_crash")

        a.on_create_issue = crash_right_after_create
        with self.assertRaises(CrashAfterCreate):
            a.run(detectors=(lambda api, now: [vm_finding()],))
        # GitHub 側には 1 件作られており、状態には createAttempted=True・number=None が保存済み
        self.assertEqual((len(a.issues), a.create_issue_calls, len(a.slack_messages)), (1, 1, 0))
        issue_key = a.state["alerts"][first_alert_id(a)]["issueKey"]
        self.assertIsNone(a.state["issues"][issue_key]["number"])
        self.assertTrue(a.state["issues"][issue_key]["createAttempted"])

        # 2 回目の実行：目印で既存 Issue を見つけ、create_issue は呼ばずに 1 通目を送る
        a.on_create_issue = None
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual((len(a.issues), a.create_issue_calls, a.find_issue_calls, len(a.slack_messages)), (1, 1, 1, 1))
        self.assertEqual(a.state["issues"][issue_key]["number"], 1)
        self.assertIn("<https://github.com/example-org/example-ops/issues/1|この通知の Issue>", a.slack_messages[0][2][0]["text"]["text"])

    # 停止の対象でない通知と、停止した後の通知も、閉じたら記録する
    def test_停止対象外の通知と停止後の通知も一覧取得で閉じたことを記録する(self):
        # 停止対象外（B 5〜9 アカウント権限変更）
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
        self.assertEqual((len(a.slack_messages), len(a.issues)), (1, 1))
        self.assertIn("アカウントの権限・重要な設定の変更を検知", a.issues[0]["title"])

        # 時間がたっても 2 通目も停止もしない
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual((len(a.slack_messages), a.stop_calls), (1, 0))
        self.assertEqual(len(a.get_issue_calls), 0)
        self.assertEqual(len(a.list_closed_issues_calls), 1)

        # 閉じたら ack として記録され、段階は notified_only のまま
        a.close_issue_externally(1, reason="completed")
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        aid = first_alert_id(a)
        self.assertEqual(a.state["alerts"][aid]["stage"], "notified_only")
        self.assertIsNotNone(a.state["alerts"][aid]["ackedAt"])
        self.assertEqual(len([h for h in a.state["history"] if h["k"] == "ack"]), 1)

        # 停止した後の通知も閉じたら記録する（段階は stopped のまま）
        b = FakeApi()
        b.run(detectors=(lambda api, now: [vm_finding()],))
        for _ in range(2):
            b.advance(minutes=5)
            b.run()
        b.vm_status = "TERMINATED"
        b.advance(minutes=5)
        b.run()
        bid = first_alert_id(b)
        self.assertEqual(b.state["alerts"][bid]["stage"], "stopped")

        b.close_issue_externally(1, reason="not_planned")
        b.advance(minutes=5)
        self.assertEqual(b.run(), 200)
        self.assertEqual(b.state["alerts"][bid]["stage"], "stopped")
        self.assertIsNotNone(b.state["alerts"][bid]["closedReviewAt"])
        self.assertEqual(len([h for h in b.state["history"] if h["k"] == "closed_review"]), 1)

    # ops_auto_stop が false なら、停止を要求せず wouldStop に残す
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

        # 返事を待つ間・再試行中に無効にしたら停止をやめる
        b = FakeApi()
        b.run(detectors=(lambda api, now: [vm_finding()],))
        b.advance(minutes=5)
        b.run(env_off)
        self.assertIn("自動では停止しません", b.slack_messages[1][1])
        b.advance(minutes=5)
        self.assertEqual(b.run(env_off), 200)
        self.assertEqual((b.stop_calls, len(b.state["wouldStop"])), (0, 1))

        c = FakeApi()
        c.stop_error = make_http_error(503)
        c.run(detectors=(lambda api, now: [vm_finding()],))
        for _ in range(2):
            c.advance(minutes=5)
            c.run()
        self.assertEqual(c.stop_calls, 1)
        c.advance(minutes=5)
        self.assertEqual(c.run(env_off), 200)
        self.assertEqual(c.stop_calls, 1)

    def test_Issueを読めない実行では2通目を送らず読めたら送る(self):
        a = FakeApi()
        a.run(detectors=(lambda api, now: [vm_finding()],))
        a.get_issue_error = make_http_error(503)
        a.advance(minutes=5)
        self.assertEqual(a.run(), 500)
        self.assertEqual(len(a.slack_messages), 1)

        a.get_issue_error = None
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.slack_messages), 2)
        self.assertIn("【再通知】", a.slack_messages[1][1])
        self.assertEqual(a.stop_calls, 0)

    # Issue が削除されていたら（410）、停止せず、1 回だけ通知し、ハートビートは送り続ける
    def test_Issueが削除されていたら停止せず1回だけ通知しハートビートは送り続ける(self):
        a = FakeApi()
        self.assertEqual(a.run(detectors=(lambda api, now: [vm_finding()],)), 200)
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        pings_before = a.pings

        a.delete_issue_externally(1)
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual((a.stop_calls, len(a.slack_messages), a.pings), (0, 3, pings_before + 1))
        self.assertIn("が削除されています", a.slack_messages[2][1])
        aid = first_alert_id(a)
        self.assertEqual(a.state["alerts"][aid]["stage"], "issue_deleted")
        self.assertTrue(a.state["alerts"][aid]["readFailureNotified"])

        # 次の実行でも停止せず、再通知もせず、ハートビートは送り続ける
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual((a.stop_calls, len(a.slack_messages), a.pings), (0, 3, pings_before + 2))
        self.assertEqual([h["cat"] for h in a.state["history"] if h["k"] == "issue_deleted"], [[1]])

    def test_Issueを読めないと知らせた後に削除がわかったら削除も1回知らせる(self):
        a = FakeApi()
        a.run(detectors=(lambda api, now: [vm_finding()],))
        a.get_issue_error = make_http_error(503)
        for _ in range(2):
            a.advance(minutes=5)
            a.run()
        self.assertIn("を 2 回続けて確認できませんでした", a.slack_messages[-1][1])

        a.get_issue_error = None
        a.delete_issue_externally(1)
        sent = len(a.slack_messages)
        for _ in range(3):
            a.advance(minutes=5)
            self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.slack_messages), sent + 1)
        self.assertIn("が削除されています", a.slack_messages[-1][1])
        self.assertEqual(a.stop_calls, 0)

    def test_1通目や2通目の送信に失敗したら送れた時刻から時間を数える(self):
        a = FakeApi()
        a.slack_error = OSError("slack_down")
        self.assertEqual(a.run(detectors=(lambda api, now: [vm_finding()],)), 500)
        self.assertEqual((len(a.slack_messages), len(a.issues)), (0, 1))

        # 5 分後に Slack 回復 → 既存 Issue を作り直さずに 1 通目を送る
        a.advance(minutes=5)
        a.slack_error = None
        self.assertEqual(a.run(), 200)
        self.assertEqual((len(a.slack_messages), a.create_issue_calls), (1, 1))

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

        # 2 通目から 4 分後で停止する
        a.advance(minutes=1)
        self.assertEqual(a.run(), 200)
        self.assertEqual(a.stop_calls, 1)

    def test_状態を保存できなければ通知も停止要求もしない(self):
        a = FakeApi()
        a.write_conflict = True
        self.assertEqual(a.run(detectors=(lambda api, now: [vm_finding()],)), 500)
        self.assertEqual((len(a.slack_messages), a.stop_calls, len(a.issues)), (0, 0, 0))
        self.assertNotIn("alerts", a.state)

        b = FakeApi()
        b.run(detectors=(lambda api, now: [vm_finding()],))
        b.advance(minutes=5)
        b.run()
        b.advance(minutes=5)
        b.write_conflict = True
        self.assertEqual(b.run(), 500)
        self.assertEqual(b.stop_calls, 0)
        self.assertIsNone(b.state["alerts"][first_alert_id(b)]["stopRequestedAt"])

    def test_停止要求が失敗したら次の実行でやり直し4分以上止まらなければ1回だけ知らせる(self):
        a = FakeApi()
        a.run(detectors=(lambda api, now: [vm_finding()],))
        a.advance(minutes=5)
        a.run()
        a.advance(minutes=5)
        a.stop_error = make_http_error(503)
        self.assertEqual(a.run(), 500)
        self.assertEqual((a.stop_calls, len(a.slack_messages)), (1, 2))

        # 5 分後（4 分以上経過）：再試行し、「止まっていません」を 1 回通知（要求通知は重ねない）
        a.advance(minutes=5)
        self.assertEqual(a.run(), 500)
        self.assertEqual(a.stop_calls, 2)
        not_stopped_msgs = [m for _, m, _ in a.slack_messages if "止まっていません" in m]
        self.assertEqual(len(not_stopped_msgs), 1)

        # さらに 5 分後：再試行が受け付けられても要求通知を重ねず、未停止通知も送り直さない
        a.advance(minutes=5)
        a.stop_error = None
        self.assertEqual(a.run(), 200)
        self.assertEqual((a.stop_calls, len(a.slack_messages)), (3, 3))
        self.assertTrue(any("停止を要求しました。" in c for c in a.issues[0]["comments"]))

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

        # waiting_link 中でも VM が止まっていればリンクを送らず vm_changed で終える
        c = FakeApi()
        c.create_issue_error = make_http_error(503)
        c.run(detectors=(lambda api, now: [vm_finding()],))
        c.create_issue_error = None
        c.vm_status = "TERMINATED"
        c.advance(minutes=5)
        self.assertEqual(c.run(), 200)
        self.assertEqual((len(c.slack_messages), c.state["alerts"][first_alert_id(c)]["stage"]), (1, "vm_changed"))

    def test_自動停止とリセットの関係およびegressのpendingStop中の自動停止(self):
        # 自動停止の要求継続中は 30 分を過ぎてもリセットしない
        a = FakeApi()
        a.run(detectors=(lambda api, now: [vm_finding()],))
        a.advance(minutes=5)
        a.run()
        a.advance(minutes=5)
        a.stop_error = make_http_error(503)
        a.run()
        a.site_ok = False
        for _ in range(8):
            a.advance(minutes=5)
            a.run()
        self.assertEqual(a.reset_calls, 0)

        # 自動停止で止まった後に「停止操作の記録がない」と通知せず、再起動後は通常どおりリセットする
        a.stop_error = None
        a.vm_status = "TERMINATED"
        a.advance(minutes=5)
        a.run()
        outage_msgs = [m for _, m, _ in a.slack_messages if "サイトが停止し" in m]
        self.assertEqual(outage_msgs, [])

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

        # egress-guard の pendingStop があっても返事がなければ自動停止を要求する
        b = FakeApi()
        b.egress_state = {"pendingStop": {"at": format_utc(NOW - timedelta(minutes=2)), "bytes": 100}}
        b.run(detectors=(lambda api, now: [vm_finding()],))
        b.advance(minutes=5)
        b.run()
        b.advance(minutes=5)
        self.assertEqual(b.run(), 200)
        self.assertEqual(b.stop_calls, 1)

    def test_同じキーは7日間再通知せず同じ実行は1つにまとめ後の実行は別の通知にする(self):
        a = FakeApi()
        f1 = vm_finding(key="k1", desc="event 1")
        f2 = vm_finding(key="k2", desc="event 2")
        self.assertEqual(a.run(detectors=(lambda api, now: [f1, f2],)), 200)
        self.assertEqual((len(a.slack_messages), len(a.state["alerts"])), (1, 1))

        # 同じキーは再通知されない
        a.advance(days=1)
        a.close_issue_externally(1, reason="completed")
        self.assertEqual(a.run(detectors=(lambda api, now: [f1],)), 200)
        self.assertEqual(len(a.slack_messages), 1)

        # 後の実行の新しいキーは別の通知になる
        f3 = vm_finding(key="k3", desc="event 3")
        a.advance(minutes=5)
        self.assertEqual(a.run(detectors=(lambda api, now: [f3],)), 200)
        self.assertEqual((len(a.slack_messages), len(a.state["alerts"])), (2, 2))
        a.close_issue_externally(2, reason="completed")

        # 7 日を過ぎれば同じキーを再び通知できる
        a.advance(days=7, seconds=1)
        self.assertEqual(a.run(detectors=(lambda api, now: [f1],)), 200)
        self.assertEqual(len(a.slack_messages), 3)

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

    def test_説明と通知IDがIssueと目印コメントとログに出ずrecord時は返事説明の2文を書かない(self):
        a = FakeApi()
        secret_desc = "ATTACKER_SECRET_DESC_987654"
        a.run(detectors=(lambda api, now: [vm_finding(key="sec-1", desc=secret_desc)],))
        aid = first_alert_id(a)
        a.advance(minutes=5)
        a.run()

        issue_text = "\n".join(
            i["title"] + "\n" + i["body"] + "\n" + "\n".join(i["comments"])
            for i in a.issues
        )
        log_text = "\n".join(a.logs)
        for forbidden in (secret_desc, aid):
            self.assertNotIn(forbidden, issue_text)
            self.assertNotIn(forbidden, log_text)
        self.assertNotIn("メモリの使用量", issue_text)
        self.assertNotIn("直近 24 時間の VM への操作", issue_text)
        self.assertTrue(
            a.issues[0]["body"].startswith(
                "自分の操作なら、この Issue を閉じてください。違うか、わからなければ、閉じずに Slack の通知の手順を進めてください。\n"
                "調査が終わって閉じるときは、閉じる理由に「not planned」を選んでください。\n"
            )
        )

        # record 時は 2 文を書かない
        b = FakeApi()
        b.run(ENV | {"MODE": "record", "AUTO_STOP": "false"}, detectors=(lambda api, now: [vm_finding()],))
        self.assertNotIn("自分の操作なら、この Issue を閉じてください。", b.issues[0]["body"])

    def test_ops_test_alertとsimulateと静かな実行と環境変数検証(self):
        env_test = ENV | {"AUTO_STOP": "false", "TEST_ALERT": "trial-1"}
        a = FakeApi()
        self.assertEqual(a.run(env_test), 200)
        self.assertEqual((len(a.slack_messages), len(a.issues)), (1, 1))
        self.assertIn("🧪 *[ops-watch / テスト]", a.slack_messages[0][1])
        self.assertIn("[ops-watch / テスト]", a.issues[0]["title"])
        self.assertIn("自分の操作なら、この Issue を閉じてください。", a.issues[0]["body"])

        # 同じ値では 2 回目を作らない
        a.advance(minutes=1)
        self.assertEqual(a.run(env_test), 200)
        self.assertEqual((len(a.slack_messages), len(a.state["alerts"])), (1, 1))

        # 値を変えるともう 1 回作る
        a.advance(minutes=1)
        self.assertEqual(a.run(env_test | {"TEST_ALERT": "trial-2"}), 200)
        self.assertEqual((len(a.slack_messages), len(a.state["alerts"])), (2, 2))

        # simulate では停止しない
        sim_env = ENV | {"MODE": "simulate", "AUTO_STOP": "false"}
        s = FakeApi()
        s.run(sim_env, detectors=(lambda api, now: [vm_finding()],))
        self.assertIn("自分の操作なら、この Issue を閉じてください。", s.issues[0]["body"])
        s.advance(minutes=5)
        s.run(sim_env)
        s.advance(minutes=5)
        self.assertEqual(s.run(sim_env), 200)
        self.assertEqual(s.stop_calls, 0)

        # 検知処理が失敗してもサイト確認は行う
        def broken_detector(api, now):
            raise RuntimeError("detector_boom")

        b = FakeApi()
        b.site_ok = False
        self.assertEqual(b.run(detectors=(broken_detector,)), 500)
        self.assertEqual((b.pings, b.state["outage"]["count"]), (0, 1))

        # 確認する通知がない静かな実行では状態を書かず、GitHub も呼ばない
        q = FakeApi()
        q.get_issue_error = RuntimeError("must_not_call")
        q.list_closed_issues_error = RuntimeError("must_not_call")
        self.assertEqual(q.run(), 200)
        self.assertEqual((q.write_count, q.pings, len(q.get_issue_calls), len(q.list_closed_issues_calls)), (0, 1, 0, 0))

        # 環境変数の不正（AUTO_STOP=true かつ MODE=simulate）は 500
        self.assertEqual(q.run(ENV | {"MODE": "simulate", "AUTO_STOP": "true"}), 500)

    def test_validate_alerts_stateは新項目の欠落と型不正を拒否する(self):
        base_rec = {
            "keys": ["k1"],
            "categories": [1],
            "occurredAt": format_utc(NOW),
            "detectedAt": format_utc(NOW),
            "stopEligible": True,
            "willAutoStop": True,
            "issueKey": "intrusion-abcdefgh1234",
            "stage": "waiting_link",
            "firstNotifiedAt": format_utc(NOW),
            "linkSentAt": None,
            "secondNotifiedAt": None,
            "stopRequestedAt": None,
            "ackedAt": None,
            "closedReviewAt": None,
            "stoppedAt": None,
            "readableSince": None,
            "readFailures": 0,
            "readFailureNotified": False,
        }
        validate_alerts_state({"alerts": {"alert_token_01234567": base_rec}})

        for missing_key in ("linkSentAt", "readableSince", "readFailures", "readFailureNotified", "closedReviewAt"):
            bad = deepcopy(base_rec)
            del bad[missing_key]
            with self.assertRaises(ValueError):
                validate_alerts_state({"alerts": {"alert_token_01234567": bad}})

        for field_name, bad_val in (
            ("readFailures", True),
            ("readFailures", -1),
            ("readFailureNotified", 1),
            ("linkSentAt", 123),
            ("readableSince", "not-a-date"),
            ("closedReviewAt", "not-a-date"),
        ):
            bad = deepcopy(base_rec)
            bad[field_name] = bad_val
            with self.assertRaises(ValueError):
                validate_alerts_state({"alerts": {"alert_token_01234567": bad}})

    def test_Apiのget_issueとlist_closed_issuesの検証と410と3ページ上限(self):
        cfg = parse_env(ENV)
        api = main.Api(cfg)

        def resp(status: int, body):
            r = mock.MagicMock()
            r.status_code = status
            r.json.return_value = body
            return r

        # get_issue 正常（未知の state_reason も許容、timeout=10、allow_redirects=False）
        with mock.patch("main.requests.request", return_value=resp(200, {"number": 5, "state": "closed", "state_reason": "future_reason", "extra": "ignored"})) as m_req:
            out = api.get_issue("tok", 5)
        self.assertEqual(out, {"number": 5, "state": "closed", "state_reason": "future_reason"})
        self.assertEqual(m_req.call_count, 1)
        self.assertEqual(m_req.call_args.kwargs["timeout"], 10)
        self.assertFalse(m_req.call_args.kwargs["allow_redirects"])

        # get_issue 410 は IssueDeletedError（リトライなし）
        with mock.patch("main.requests.request", return_value=resp(410, {})) as m_req:
            with self.assertRaises(IssueDeletedError):
                api.get_issue("tok", 5)
        self.assertEqual(m_req.call_count, 1)

        # get_issue 500 はリトライしない
        with mock.patch("main.requests.request", return_value=resp(500, {})) as m_req:
            with self.assertRaises(requests.HTTPError):
                api.get_issue("tok", 5)
        self.assertEqual(m_req.call_count, 1)

        # list_closed_issues: PR 除外、3 ページ目も 100 件なら truncated=True で読めた分を返す
        page_items = [
            {"number": i, "state": "closed", "state_reason": "completed"}
            for i in range(1, 100)
        ] + [{"number": 999, "state": "closed", "state_reason": None, "pull_request": {"url": "x"}}]
        with mock.patch("main.requests.request", side_effect=[resp(200, page_items)] * 3) as m_req:
            items, truncated = api.list_closed_issues("tok", NOW)
        self.assertTrue(truncated)
        self.assertEqual(len(items), 99 * 3)
        self.assertTrue(all(it["number"] != 999 for it in items))
        self.assertEqual(m_req.call_count, 3)
        self.assertEqual(m_req.call_args.kwargs["timeout"], 10)
        self.assertFalse(m_req.call_args.kwargs["allow_redirects"])

    def test_Slackの文面が仕様とすべて一致する(self):
        cfg = parse_env(ENV)
        sim_cfg = parse_env(ENV | {"MODE": "simulate", "AUTO_STOP": "false"})
        console = (
            "https://console.cloud.google.com/compute/instancesDetail/"
            "zones/us-west1-b/instances/example-web?project=example-prod"
        )
        issue_url = "https://github.com/example-org/example-ops/issues/12"

        # 1. B 1〜4・1 通目（Issue 作成成功・自動停止あり）
        _, blocks1 = format_intrusion_first_slack(
            cfg,
            now=NOW,
            categories=[1],
            detected_at=NOW,
            details_text="・テスト",
            stop_eligible=True,
            will_auto_stop=True,
            issue_url=issue_url,
        )
        expected1 = f"""<!channel> 🚨 *[ops-watch] prod の VM で見覚えのない変更・ログインを検知しました*

prod の VM で、見覚えのない変更またはログインを検知しました（下の検知内容を確認してください）。まだ VM は停止していません。2026-12-28 22:25 JST ごろまでにこの通知の Issue が閉じられなければ、prod の VM を自動で停止します。
急ぎで確認してください。自分の操作なら、<{issue_url}|この通知の Issue> を開いて閉じてください。違うか、わからなければ、<{console}|Google Cloud のコンソール> を開いて prod の VM を停止してください。

```
日時: 2026-12-28 22:15 JST
対象: example-prod / us-west1-b / example-web
状態: prod の VM へのログイン（検知: 2026-12-28 22:15 JST）
行ったこと: 通知のみ（返事がなければ 2026-12-28 22:25 JST ごろに自動停止）
Issue: {issue_url}
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project example-admin --freshness=1d
```"""
        self.assertEqual(blocks1[0]["text"]["text"], expected1)

        # 1b. B 1〜4・1 通目（Issue 作成失敗・自動停止有効）
        _, blocks1_fail = format_intrusion_first_slack(
            cfg,
            now=NOW,
            categories=[1],
            detected_at=NOW,
            details_text="・テスト",
            stop_eligible=True,
            will_auto_stop=True,
            issue_url=None,
        )
        expected1_fail = f"""<!channel> 🚨 *[ops-watch] prod の VM で見覚えのない変更・ログインを検知しました*

prod の VM で、見覚えのない変更またはログインを検知しました（下の検知内容を確認してください）。Issue のリンクを知らせるまで、prod の VM は自動では停止しません。
急ぎで確認してください。Issue を作れなかったため、返事はまだ受け取れません（作成できたら、別の投稿でリンクを知らせます）。自分の操作でないか、わからなければ、<{console}|Google Cloud のコンソール> を開いて prod の VM を停止してください。

```
日時: 2026-12-28 22:15 JST
対象: example-prod / us-west1-b / example-web
状態: prod の VM へのログイン（検知: 2026-12-28 22:15 JST）
行ったこと: 通知のみ（Issue のリンクを知らせるまで自動では停止しない）
Issue: 未作成（作成できたら、リンクを知らせる）
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project example-admin --freshness=1d
```"""
        self.assertEqual(blocks1_fail[0]["text"]["text"], expected1_fail)

        # 2. 2 通目（自動停止あり・なし）
        msg2_on = format_intrusion_second_slack(
            cfg, link_sent_at=NOW, issue_url=issue_url, will_auto_stop=True
        )
        self.assertEqual(
            msg2_on,
            "<!channel> 🚨 *[ops-watch] 【再通知】見覚えのない変更・ログインへの返事がありません*\n\n"
            "2026-12-28 22:15 JST の通知から約 5 分経過しましたが、返事がありません。2026-12-28 22:25 JST ごろまでにこの通知の Issue が閉じられなければ、prod の VM を自動で停止します。\n"
            f"急ぎで確認してください。自分の操作なら、<{issue_url}|この通知の Issue> を開いて閉じてください。違うか、わからなければ、<{console}|Google Cloud のコンソール> を開いて prod の VM を停止してください。",
        )
        msg2_off = format_intrusion_second_slack(
            cfg, link_sent_at=NOW, issue_url=issue_url, will_auto_stop=False
        )
        self.assertEqual(
            msg2_off,
            "<!channel> 🚨 *[ops-watch] 【再通知】見覚えのない変更・ログインへの返事がありません*\n\n"
            "2026-12-28 22:15 JST の通知から約 5 分経過しましたが、返事がありません。自動停止は無効のため、返事がなくても prod の VM は自動では停止しません。\n"
            f"急ぎで確認してください。自分の操作なら、<{issue_url}|この通知の Issue> を開いて閉じてください。違うか、わからなければ、<{console}|Google Cloud のコンソール> を開いて prod の VM を停止してください。",
        )

        # 3. B 5〜9（作成成功・作成失敗）
        _, blocks3 = format_intrusion_first_slack(
            cfg,
            now=NOW,
            categories=[7],
            detected_at=NOW,
            details_text="・テスト",
            stop_eligible=False,
            will_auto_stop=False,
            service_links=[(7, "https://github.com/settings/security")],
            issue_url=issue_url,
        )
        expected3 = f"""<!channel> 🚨 *[ops-watch] アカウントの権限・重要な設定が変更されました*

各サービスのアカウントで、権限や重要な設定の変更を検知しました（下の検知内容を確認してください）。自動停止は行っていません（prod の VM を止めても防げないため）。
急ぎで確認してください。自分の操作なら、<{issue_url}|この通知の Issue> を開いて閉じてください。違えば、次の画面で、見覚えのないセッションをログアウトするか、端末を削除してください：<https://github.com/settings/security|GitHub（See more → Revoke session）>

```
日時: 2026-12-28 22:15 JST
対象: GitHub の権限・設定の変更
状態: 権限・設定の変更を検知（検知: 2026-12-28 22:15 JST）
行ったこと: 通知のみ（自動停止の対象外）
Issue: {issue_url}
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
Issue: {issue_url}
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project example-admin --freshness=1d
```"""
        self.assertEqual(
            format_auto_stop_requested_slack(
                cfg, now=NOW + timedelta(minutes=10), first_notified_at=NOW, issue_url=issue_url
            ),
            expected4,
        )

        # 5. 止まっていない
        expected5 = f"""<!channel> 🚨 *[ops-watch] 停止を要求しましたが、prod の VM が止まっていません*

2026-12-28 22:15 JST に停止を要求してから 4 分以上経過しましたが、prod の VM が停止していません（現在の状態: `RUNNING`）。止まるまで 5 分ごとに停止の要求を続けます。
急ぎで対応してください。<{console}|Google Cloud のコンソール> から手動で prod の VM を停止してください。その後、Claude のスレッドに「この通知を調べて」と書いてこの通知を貼ってください。

```
日時: 2026-12-28 22:20 JST
対象: example-prod / us-west1-b / example-web
状態: 停止要求から 4 分以上経過後も未停止（要求: 2026-12-28 22:15 JST / VM: RUNNING）
行ったこと: 5 分ごとに停止要求を継続中
Issue: {issue_url}
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project example-admin --freshness=1d
```"""
        self.assertEqual(
            format_stop_not_completed_slack(
                cfg,
                now=NOW + timedelta(minutes=5),
                stop_requested_at=NOW,
                vm_status="RUNNING",
                issue_url=issue_url,
            ),
            expected5,
        )

        # 6. Issue を確認できない（読めない・削除・自動停止無効）
        expected6 = f"""<!channel> 🚨 *[ops-watch] 返事待ちの通知がありますが、Issue を確認できません*

返事待ちの通知（2026-12-28 22:15 JST）の Issue を 2 回続けて確認できませんでした。返事を受け取れないため、Issue を確認できるようになるまで prod の VM は自動では停止しません。
急ぎで確認してください。自分の操作でなければ、<{console}|Google Cloud のコンソール> から手動で prod の VM を停止してください。その後、Claude のスレッドに「この通知を調べて」と書いてこの通知を貼ってください。

```
日時: 2026-12-28 22:25 JST
対象: example-prod / us-west1-b / example-web
状態: 返事待ちの通知あり、Issue を 2 回続けて確認できませんでした
行ったこと: 通知のみ（Issue を確認できるようになるまで自動では停止しない）
Issue: {issue_url}
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project example-admin --freshness=1d
```"""
        self.assertEqual(
            format_issue_unreadable_slack(
                cfg,
                now=NOW + timedelta(minutes=10),
                first_notified_at=NOW,
                problem="unreadable",
                issue_url=issue_url,
                will_auto_stop=True,
            ),
            expected6,
        )
        self.assertEqual(
            format_issue_unreadable_slack(
                cfg,
                now=NOW + timedelta(minutes=10),
                first_notified_at=NOW,
                problem="deleted",
                issue_url=issue_url,
                will_auto_stop=True,
            ),
            expected6.replace("を 2 回続けて確認できませんでした", "が削除されています")
            .replace(
                "返事を受け取れないため、Issue を確認できるようになるまで prod の VM は自動では停止しません。",
                "返事を受け取れないため、prod の VM は自動では停止しません。",
            )
            .replace(
                "通知のみ（Issue を確認できるようになるまで自動では停止しない）",
                "通知のみ（Issue が削除されたため自動では停止しない）",
            ),
        )

        # 7. VM が止まった
        self.assertEqual(
            format_vm_stopped_slack(cfg, now=NOW, vm_status="TERMINATED"),
            "🚨 *[ops-watch] prod の VM の停止を確認しました（自動停止）*\n"
            f"2026-12-28 22:15 JST 時点で状態は `TERMINATED` です。原因を確認するまで起動せず、Claude と残りの手順を進めてください（誤検知とわかったときだけ <{console}|Google Cloud のコンソール> から起動できます）。",
        )

        # 8. 後から作成した Issue のリンク通知
        expected8 = f"""<!channel> 🚨 *[ops-watch] 返事に使う Issue を作成しました*

2026-12-28 22:15 JST の通知の Issue を作成しました。2026-12-28 22:30 JST ごろまでに閉じられなければ、prod の VM を自動で停止します。
自分の操作のときだけ、<{issue_url}|この通知の Issue> を開いて閉じてください。違うか、わからなければ、閉じずに 1 通目の手順を進めてください。"""
        self.assertEqual(
            format_issue_link_slack(
                cfg,
                now=NOW + timedelta(minutes=5),
                first_notified_at=NOW,
                issue_url=issue_url,
                stop_eligible=True,
                will_auto_stop=True,
            ),
            expected8,
        )

        # 10. テスト時の先頭行
        sim_msg = format_vm_stopped_slack(sim_cfg, now=NOW, vm_status="TERMINATED")
        self.assertTrue(
            sim_msg.startswith(
                "🧪 *[ops-watch / テスト] prod の VM の停止を確認しました（自動停止）*\n"
                "テスト設定（simulate）による通知です。prod の VM の自動停止・リセットは行いません。\n"
            )
        )
        _, test_on_blocks = format_intrusion_first_slack(
            cfg,
            now=NOW,
            categories=[1],
            detected_at=NOW,
            details_text="・テスト",
            stop_eligible=True,
            will_auto_stop=True,
            is_test_alert=True,
            issue_url=issue_url,
        )
        self.assertIn(
            "試験用の入力（ops_test_alert）によるテスト通知です（自動停止が有効なため、実際に prod の VM を停止します）。",
            test_on_blocks[0]["text"]["text"],
        )
        _, test_off_blocks = format_intrusion_first_slack(
            cfg,
            now=NOW,
            categories=[1],
            detected_at=NOW,
            details_text="・テスト",
            stop_eligible=True,
            will_auto_stop=False,
            is_test_alert=True,
            issue_url=issue_url,
        )
        self.assertIn(
            "試験用の入力（ops_test_alert）によるテスト通知です（自動停止は無効です）。",
            test_off_blocks[0]["text"]["text"],
        )


if __name__ == "__main__":
    unittest.main()
