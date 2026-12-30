"""外部サービスを使わず、本番 VM の見覚えのないログイン・ファイル変更・デプロイ検知とログ欠けを確かめる。"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
import re
import sys
import types
from types import SimpleNamespace
import unittest
from unittest import mock

from alerts import format_log_loss_slack
from decide import StateConflictError, handle_request, parse_env
from issues import format_utc, parse_timestamp
from prod_detect import (
    LogPageLimitError,
    ProdDetectDeadlineError,
    apply_deploy_results,
    evaluate_logs,
    format_loss_summary,
    parse_known_logins,
    validate_prod_detect_state,
)

NOW = datetime(2026, 12, 28, 13, 15, tzinfo=timezone.utc)
EGRESS_SA = "egress-guard@example-admin.iam.gserviceaccount.com"
RELEASE_REPO = "example-org/example-site"
APPROVER_ID = 987654

KNOWN_FP = "SHA256:" + "A" * 43
UNKNOWN_FP = "SHA256:" + "B" * 43
KNOWN_IPV4 = ".".join(["198", "51", "100", "10"])
UNKNOWN_IPV4 = ".".join(["203", "0", "113", "99"])
KNOWN_IPV6 = ":".join(["2001", "db8", "", "1"])
KNOWN_IPV6_EXPANDED = ":".join(["2001", "0db8", "0000", "0000", "0000", "0000", "0000", "0001"])

COMMIT_SHA = "0123456789abcdef0123456789abcdef01234567"
DEPLOY_TARGET = f"42-{COMMIT_SHA}"
ARCHIVE_SHA = "a" * 64
OTHER_ARCHIVE_SHA = "b" * 64

KNOWN_LOGINS_JSON = json.dumps([
    {"fingerprint": KNOWN_FP, "addresses": [KNOWN_IPV4, KNOWN_IPV6_EXPANDED]}
])

ENV = {
    "PROD_PROJECT_ID": "example-prod",
    "VM_ZONE": "us-west1-b",
    "VM_NAME": "example-web",
    "ADMIN_PROJECT_ID": "example-admin",
    "MODE": "on",
    "SITE_URL": "https://check.example.invalid/api/health",
    "LOG_HEARTBEAT_FILTER": 'logName="projects/example-prod/logs/portfolio-heartbeat"',
    "ISSUE_REPO": "example-org/example-ops",
    "EGRESS_GUARD_EMAIL": EGRESS_SA,
    "CONFIG_BUCKET": "bucket-config",
    "STATE_BUCKET": "bucket-state",
    "AUTO_STOP": "true",
    "TEST_ALERT": "",
    "PROD_DETECT": "true",
    "KNOWN_LOGINS": KNOWN_LOGINS_JSON,
    "RELEASE_REPO": RELEASE_REPO,
    "DEPLOY_APPROVER_ID": str(APPROVER_ID),
}


def make_http_error(status_code: int, message: str = "http_error") -> Exception:
    exc = RuntimeError(message)
    exc.response = SimpleNamespace(status_code=status_code)
    return exc


def ev_entry(
    insert_id: str,
    ts: datetime,
    payload: dict,
    *,
    recv_ts: datetime | None = None,
    log_id: str = "portfolio-events",
) -> dict:
    return {
        "logName": f"projects/example-prod/logs/{log_id}",
        "timestamp": format_utc(ts),
        "receiveTimestamp": format_utc(ts if recv_ts is None else recv_ts),
        "insertId": insert_id,
        "jsonPayload": payload,
    }


def ssh_accepted(
    insert_id: str,
    ts: datetime,
    *,
    user: str = "satsuki",
    ip: str = KNOWN_IPV4,
    method: str = "publickey",
    fingerprint: str | None = KNOWN_FP,
    pid: int = 1001,
    boot_id: str = "boot-1",
    recv_ts: datetime | None = None,
) -> dict:
    payload: dict = {
        "kind": "login",
        "via": "ssh",
        "result": "accepted",
        "method": method,
        "user": user,
        "ip": ip,
        "port": 54321,
        "pid": pid,
        "boot_id": boot_id,
    }
    if fingerprint is not None:
        payload["key_type"] = "ED25519"
        payload["fingerprint"] = fingerprint
    return ev_entry(insert_id, ts, payload, recv_ts=recv_ts)


def ssh_session(
    insert_id: str,
    ts: datetime,
    result: str,
    *,
    user: str = "satsuki",
    pid: int = 1001,
    boot_id: str = "boot-1",
    recv_ts: datetime | None = None,
) -> dict:
    return ev_entry(
        insert_id,
        ts,
        {
            "kind": "login",
            "via": "ssh",
            "result": result,
            "user": user,
            "pid": pid,
            "boot_id": boot_id,
        },
        recv_ts=recv_ts,
    )


def console_session(
    insert_id: str,
    ts: datetime,
    result: str = "opened",
    *,
    user: str = "satsuki",
    pid: int = 2001,
    boot_id: str = "boot-1",
    recv_ts: datetime | None = None,
) -> dict:
    return ev_entry(
        insert_id,
        ts,
        {
            "kind": "login",
            "via": "console",
            "result": result,
            "user": user,
            "pid": pid,
            "boot_id": boot_id,
        },
        recv_ts=recv_ts,
    )


def logind_session(
    insert_id: str,
    ts: datetime,
    result: str = "opened",
    *,
    user: str = "satsuki",
    session: str = "42",
    boot_id: str = "boot-1",
    recv_ts: datetime | None = None,
) -> dict:
    return ev_entry(
        insert_id,
        ts,
        {
            "kind": "login",
            "via": "logind",
            "result": result,
            "user": user,
            "session": session,
            "boot_id": boot_id,
        },
        recv_ts=recv_ts,
    )


def file_event(
    insert_id: str,
    ts: datetime,
    path: str,
    *,
    change: str = "modified",
    file_type: str | None = "file",
    check: str | None = "none",
    package: str | None = None,
    since: datetime | None = None,
    accounts: str | None = None,
    recv_ts: datetime | None = None,
) -> dict:
    payload: dict = {"kind": "file", "change": change, "path": path}
    if file_type is not None:
        payload["type"] = file_type
    if check is not None:
        payload["check"] = check
    if package is not None:
        payload["package"] = package
    if since is not None:
        payload["since"] = format_utc(since)
    if accounts is not None:
        payload["accounts"] = accounts
    return ev_entry(insert_id, ts, payload, recv_ts=recv_ts)


def package_event(
    insert_id: str,
    ts: datetime,
    package: str,
    *,
    action: str = "upgrade",
    recv_ts: datetime | None = None,
) -> dict:
    return ev_entry(
        insert_id,
        ts,
        {
            "kind": "package",
            "action": action,
            "package": package,
            "old": "1.0-1",
            "new": "1.0-2",
        },
        recv_ts=recv_ts,
    )


def deploy_sha_event(
    insert_id: str,
    ts: datetime,
    *,
    target: str = DEPLOY_TARGET,
    sha256: str = ARCHIVE_SHA,
    recv_ts: datetime | None = None,
) -> dict:
    return ev_entry(
        insert_id,
        ts,
        {"kind": "deploy", "target": target, "sha256": sha256},
        recv_ts=recv_ts,
    )


def deploy_result_event(
    insert_id: str,
    ts: datetime,
    *,
    target: str = DEPLOY_TARGET,
    result: str = "rolled_back",
    recv_ts: datetime | None = None,
) -> dict:
    return ev_entry(
        insert_id,
        ts,
        {"kind": "deploy", "target": target, "result": result},
        recv_ts=recv_ts,
    )


def boot_event(
    insert_id: str,
    ts: datetime,
    event: str,
    *,
    boot_id: str = "boot-1",
    recv_ts: datetime | None = None,
) -> dict:
    return ev_entry(
        insert_id,
        ts,
        {"kind": "boot", "event": event, "boot_id": boot_id},
        recv_ts=recv_ts,
    )


def heartbeat_event(
    insert_id: str,
    ts: datetime,
    *,
    boot_id: str = "boot-1",
    sessions: int | None = 0,
    lost: int = 0,
    dropped: int = 0,
    unparsed: int = 0,
    unparsed_by_kind: dict | None = None,
    lost_dpkg_files: int = 0,
    recv_ts: datetime | None = None,
) -> dict:
    payload: dict = {
        "boot_id": boot_id,
        "uptime_seconds": 3600,
        "lag_seconds": 0,
        "dropped": dropped,
        "unparsed": unparsed,
        "unparsed_by_kind": {} if unparsed_by_kind is None else unparsed_by_kind,
        "lost": lost,
        "lost_dpkg_files": lost_dpkg_files,
    }
    if sessions is not None:
        payload["sessions"] = sessions
    return ev_entry(insert_id, ts, payload, recv_ts=recv_ts, log_id="portfolio-heartbeat")


def make_github_run(
    run_id: int = 100,
    *,
    head_sha: str = COMMIT_SHA,
    head_branch: str = "main",
    event: str = "push",
    path: str = ".github/workflows/release.yml",
    repo: str = RELEASE_REPO,
    run_attempt: int = 1,
    status: str = "completed",
) -> dict:
    return {
        "id": run_id,
        "event": event,
        "head_branch": head_branch,
        "head_sha": head_sha,
        "path": path,
        "head_repository": {"full_name": repo},
        "run_attempt": run_attempt,
        "status": status,
    }


def make_github_approval(
    *,
    state: str = "approved",
    user_id: int = APPROVER_ID,
    env_name: str = "github-pages",
) -> dict:
    return {
        "state": state,
        "user": {"id": user_id},
        "environments": [{"name": env_name}],
    }


def make_github_job(
    *,
    name: str = "deploy",
    run_attempt: int = 1,
    status: str = "completed",
    conclusion: str | None = "success",
) -> dict:
    return {
        "name": name,
        "run_attempt": run_attempt,
        "status": status,
        "conclusion": conclusion,
    }


_RECV_START_RE = re.compile(r'receiveTimestamp >= "([^"]+)"')
_RECV_END_RE = re.compile(r'receiveTimestamp < "([^"]+)"')


class FakeApi:
    def __init__(self, *, now: datetime = NOW, initialized: bool = True):
        self.now = now
        self.started = now - timedelta(days=2)
        self.site_ok = True
        self.site_error = "HTTP 503"
        self.vm_status = "RUNNING"
        self.vm_id = "1234567890"
        self.vm_error: Exception | None = None

        self.state: dict = {"mode": "on", "tokenCheckedAt": format_utc(now)}
        if initialized:
            self.state["prodDetect"] = {
                "cursor": format_utc(now - timedelta(minutes=5)),
                "enabledAt": format_utc(now - timedelta(hours=2)),
                "lastSavedAt": format_utc(now - timedelta(minutes=5)),
                "seenIds": {},
                "sessions": [],
                "authEvents": [],
                "packages": [],
                "pendingLogins": [],
                "pendingFiles": [],
                "pendingDeploys": [],
                "verifiedDeploys": [],
            }
        self.generation = 1
        self.write_count = 0
        self.write_state_errors: list[Exception | None] = []
        self.write_conflict = False

        self.egress_state: dict | None = None
        self.month_state: dict | None = None
        self.stop_audit_logs: list[dict] = []
        self.recent_audit_logs: list[dict] = []
        self.heartbeat_log_present = True
        self.ram_used: int | None = 512 * 1024**2
        self.ram_size: int | None = 1024 * 1024**2
        self.sent_bytes_60m: int = 10 * 1024**2

        self.config: dict = {
            "slack_webhook_url": "https://example.invalid/slack",
            "healthcheck_url": "https://example.invalid/hc",
            "github_token": "tok_example_value",
        }

        # Cloud Logging の模擬データ
        self.prod_logs: list[dict] = []
        self.prod_logs_error: Exception | None = None
        self.prod_logs_calls: list[tuple[datetime, datetime, str]] = []
        self.prod_logs_max_per_call: int | None = None
        self.prod_logs_delay: timedelta = timedelta(0)
        self.prod_logs_on_call = None

        # GitHub Actions 照合の模擬データ
        self.gh_runs_by_sha: dict[str, dict] = {}
        self.gh_artifacts_by_run: dict[int, dict] = {}
        self.gh_approvals_by_run: dict[int, list] = {}
        self.gh_jobs_by_run: dict[int, dict] = {}
        self.gh_error: Exception | None = None
        self.gh_runs_calls = 0

        self.reset_calls = 0
        self.stop_calls = 0
        self.slack_messages: list[tuple[datetime, str, list | None]] = []
        self.slack_error: Exception | None = None
        self.pings = 0
        self.issues: list[dict] = []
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

    def has_heartbeat_log(self, filter_expr: str, start: datetime) -> bool:
        return self.heartbeat_log_present

    def list_prod_logs(
        self,
        filter_expr: str,
        *,
        page_size: int = 1000,
        max_pages: int = 10,
        deadline: datetime | None = None,
    ) -> list[dict]:
        m_start = _RECV_START_RE.search(filter_expr)
        m_end = _RECV_END_RE.search(filter_expr)
        assert m_start and m_end
        seg_start = parse_timestamp(m_start.group(1))
        seg_end = parse_timestamp(m_end.group(1))
        if deadline is not None and self.now >= deadline:
            raise ProdDetectDeadlineError("prod_detect_deadline")
        self.prod_logs_calls.append((seg_start, seg_end, filter_expr))
        if self.prod_logs_on_call is not None:
            self.prod_logs_on_call(seg_start, seg_end, deadline)
        if self.prod_logs_delay:
            self.now += self.prod_logs_delay
        if self.prod_logs_error is not None:
            raise self.prod_logs_error
        matched = [
            deepcopy(e)
            for e in self.prod_logs
            if seg_start <= parse_timestamp(e["receiveTimestamp"]) < seg_end
        ]
        if self.prod_logs_max_per_call is not None and len(matched) > self.prod_logs_max_per_call:
            raise LogPageLimitError("log_page_limit")
        return matched

    def list_release_workflow_runs(
        self,
        repo: str,
        head_sha: str,
        token: str | None,
        *,
        deadline: datetime | None = None,
    ):
        self.gh_runs_calls += 1
        if deadline is not None and self.now >= deadline:
            raise ProdDetectDeadlineError("prod_detect_deadline")
        if self.gh_error is not None:
            raise self.gh_error
        return deepcopy(self.gh_runs_by_sha.get(head_sha, {"total_count": 0, "workflow_runs": []}))

    def list_workflow_run_artifacts(
        self,
        repo: str,
        run_id: int,
        token: str | None,
        *,
        deadline: datetime | None = None,
    ):
        if deadline is not None and self.now >= deadline:
            raise ProdDetectDeadlineError("prod_detect_deadline")
        if self.gh_error is not None:
            raise self.gh_error
        return deepcopy(self.gh_artifacts_by_run.get(run_id, {"total_count": 0, "artifacts": []}))

    def list_workflow_run_approvals(
        self,
        repo: str,
        run_id: int,
        token: str | None,
        *,
        deadline: datetime | None = None,
    ):
        if deadline is not None and self.now >= deadline:
            raise ProdDetectDeadlineError("prod_detect_deadline")
        if self.gh_error is not None:
            raise self.gh_error
        return deepcopy(self.gh_approvals_by_run.get(run_id, []))

    def list_workflow_run_jobs(
        self,
        repo: str,
        run_id: int,
        token: str | None,
        *,
        deadline: datetime | None = None,
    ):
        if deadline is not None and self.now >= deadline:
            raise ProdDetectDeadlineError("prod_detect_deadline")
        if self.gh_error is not None:
            raise self.gh_error
        return deepcopy(self.gh_jobs_by_run.get(run_id, {"total_count": 0, "jobs": []}))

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

    def close_alert_issue(self, alert_id: str, reason: str | None = "completed") -> None:
        issue_key = self.state["alerts"][alert_id]["issueKey"]
        num = self.state["issues"][issue_key]["number"]
        for issue in self.issues:
            if issue["number"] == num:
                issue["closed"] = True
                issue["state_reason"] = reason
                return
        raise RuntimeError("issue_not_found")

    def get_issue(self, token: str, number: int) -> dict:
        for issue in self.issues:
            if issue["number"] == number:
                return {
                    "number": issue["number"],
                    "state": "closed" if issue["closed"] else "open",
                    "state_reason": issue.get("state_reason"),
                }
        raise make_http_error(404)

    def list_closed_issues(self, token: str, since: datetime) -> tuple[list[dict], bool]:
        closed = [
            {
                "number": i["number"],
                "state": "closed",
                "state_reason": i.get("state_reason"),
            }
            for i in self.issues
            if i["closed"]
        ]
        return closed, False

    def find_issue(self, token: str, marker_tag: str, *, timeout=None, retry: bool = True) -> int | None:
        return next((i["number"] for i in self.issues if marker_tag in i["body"]), None)

    def create_issue(self, token: str, title: str, body: str, *, timeout=None) -> dict:
        num = len(self.issues) + 1
        self.issues.append({
            "number": num,
            "title": title,
            "body": body,
            "comments": [],
            "closed": False,
            "state_reason": None,
        })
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
                issue["closed"] = True
                return
        raise RuntimeError("issue_not_found")


def first_alert(api: FakeApi) -> tuple[str, dict]:
    aid = next(iter(api.state["alerts"].keys()))
    return aid, api.state["alerts"][aid]


class ProdDetectLoginTest(unittest.TestCase):
    # 仕様 3 節の表: 登録済みの鍵と PC は週次（IPv6 の表記揺れも正規化して一致）
    def test_登録済みの鍵とPCのSSHログインは通知せず週次に分類する(self):
        known = parse_known_logins(KNOWN_LOGINS_JSON)
        t0 = NOW - timedelta(minutes=2)
        entries = [
            ssh_accepted("acc-v4", t0, ip=KNOWN_IPV4, pid=101),
            ssh_session("open-v4", t0, "opened", pid=101),
            logind_session("ld-v4", t0 + timedelta(seconds=1), "opened"),
            ssh_accepted("acc-v6", t0 + timedelta(seconds=20), ip=KNOWN_IPV6, pid=102),
            ssh_session("open-v6", t0 + timedelta(seconds=20), "opened", pid=102),
        ]
        res = evaluate_logs(entries, None, known_logins=known, now=NOW)
        self.assertEqual([c.action for c in res.classifications], ["weekly", "weekly"])
        self.assertEqual(res.new_state["pendingLogins"], [])

    # 仕様 3 節の表: 登録していない鍵と PC・公開鍵以外・フィンガープリントなし・シリアルコンソールは即通知かつ自動停止対象
    def test_未登録の鍵やIPや公開鍵以外やフィンガープリントなしやコンソールログインは即通知し自動停止対象にする(self):
        known = parse_known_logins(KNOWN_LOGINS_JSON)
        t0 = NOW - timedelta(minutes=2)
        cases = [
            ("unknown_fp", ssh_accepted("k1", t0, fingerprint=UNKNOWN_FP)),
            ("unknown_ip", ssh_accepted("k2", t0, ip=UNKNOWN_IPV4)),
            ("password", ssh_accepted("k3", t0, method="password", fingerprint=None)),
            ("no_fp", ssh_accepted("k4", t0, method="publickey", fingerprint=None)),
            ("console", console_session("k5", t0, "opened")),
        ]
        for label, entry in cases:
            with self.subTest(label=label):
                res = evaluate_logs([entry], None, known_logins=known, now=NOW)
                self.assertEqual(len(res.classifications), 1)
                c = res.classifications[0]
                self.assertEqual((c.action, c.category, c.stop_eligible), ("notify", 1, True))
                self.assertNotIn(KNOWN_FP, c.description)
                self.assertNotIn(UNKNOWN_FP, c.description)

    # 仕様 3 節の表: 認証の記録がない SSH opened / logind opened は次の定期実行で通知し、accepted が別回で届けば通知しない
    def test_認証記録がないSSHとlogindログインは次の回で通知し別回で認証が届けば通知しない(self):
        # SSH opened のみ -> 1 回目は通知せず、2 回目で通知（自動停止対象）
        a = FakeApi()
        t1 = NOW - timedelta(minutes=2)
        a.prod_logs.append(ssh_session("ssh-open-1", t1, "opened", pid=500))
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.slack_messages), 0)
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.slack_messages), 1)
        _, rec = first_alert(a)
        self.assertEqual((rec["categories"], rec["stopEligible"]), ([1], True))

        # logind opened のみ -> 1 回目は通知せず、2 回目で通知（自動停止対象）
        b = FakeApi()
        b.prod_logs.append(logind_session("ld-open-1", t1, "opened", user="satsuki"))
        self.assertEqual(b.run(), 200)
        self.assertEqual(len(b.slack_messages), 0)
        b.advance(minutes=5)
        self.assertEqual(b.run(), 200)
        self.assertEqual(len(b.slack_messages), 1)
        _, rec_b = first_alert(b)
        self.assertEqual((rec_b["categories"], rec_b["stopEligible"]), ([1], True))

        # accepted が 1 回目、opened が 2 回目に分かれたとき -> 通知しない
        c = FakeApi()
        c.prod_logs.append(ssh_accepted("split-acc-1", t1, pid=600))
        self.assertEqual(c.run(), 200)
        self.assertEqual(len(c.slack_messages), 0)
        c.advance(minutes=5)
        c.prod_logs.append(ssh_session("split-open-1", t1 + timedelta(seconds=1), "opened", pid=600, recv_ts=c.now - timedelta(minutes=1)))
        self.assertEqual(c.run(), 200)
        self.assertEqual(len(c.slack_messages), 0)

        # opened が 1 回目、accepted が 2 回目に分かれたとき -> 通知せず登録済みセッションとして扱う
        d = FakeApi()
        d.prod_logs.append(ssh_session("rev-open-1", t1 + timedelta(seconds=1), "opened", pid=700, recv_ts=t1 + timedelta(seconds=2)))
        self.assertEqual(d.run(), 200)
        self.assertEqual(len(d.slack_messages), 0)
        d.advance(minutes=5)
        d.prod_logs.append(ssh_accepted("rev-acc-1", t1, pid=700, recv_ts=d.now - timedelta(minutes=1)))
        self.assertEqual(d.run(), 200)
        self.assertEqual(len(d.slack_messages), 0)
        self.assertTrue(any(s["trusted"] for s in d.state["prodDetect"]["sessions"]))

    # 再起動後の PID 再利用と前セッション終了
    def test_再起動で前のブートのセッションを閉じ同じPIDでも別ブートの認証とは結び付けない(self):
        a = FakeApi()
        t0 = NOW - timedelta(minutes=3)
        a.prod_logs.extend([
            ssh_accepted("b1-acc", t0, pid=1001, boot_id="boot-1"),
            ssh_session("b1-open", t0, "opened", pid=1001, boot_id="boot-1"),
            boot_event("b2-start", t0 + timedelta(seconds=30), "started", boot_id="boot-2"),
            # boot-2 の再起動後に同じ PID=1001 で認証なし opened
            ssh_session("b2-open", t0 + timedelta(seconds=40), "opened", pid=1001, boot_id="boot-2"),
            # boot-2 の起動後にログインなしとみなされるファイル変更
            file_event(
                "b2-file",
                t0 + timedelta(seconds=50),
                "/etc/nginx/nginx.conf",
                since=t0 + timedelta(seconds=35),
            ),
        ])
        self.assertEqual(a.run(), 200)
        # boot-1 のセッションは閉じられ、b2-file はログインなしとして自動停止対象で通知される
        self.assertEqual(len(a.slack_messages), 1)
        aid1, rec1 = first_alert(a)
        self.assertEqual((rec1["categories"], rec1["stopEligible"]), ([3], True))
        # 1 件目を自分の操作にしてから次の実行へ進めると、boot-2 の認証なし opened も別通知になる
        a.close_alert_issue(aid1)
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.slack_messages), 2)
        self.assertEqual(len(a.state["alerts"]), 2)
        cats = sorted(al["categories"] for al in a.state["alerts"].values())
        self.assertEqual(cats, [[1], [3]])


class ProdDetectFileTest(unittest.TestCase):
    # 仕様 4-2 節の表（4 行 × 2 列 = 8 パターンすべて）
    def test_仕様4の2節の4行2列の判定表と一致する(self):
        known = parse_known_logins(KNOWN_LOGINS_JSON)
        t_base = NOW - timedelta(minutes=3)
        t_since = t_base - timedelta(minutes=1)

        auth_path = "/etc/ssh/sshd_config"
        other_path = "/etc/nginx/nginx.conf"

        # 行 1: 更新による変更（match + 同じパッケージの更新記録）-> 権限・そのほかとも週次
        for label, path, pkg, expected_cat in (
            ("row1_auth", auth_path, "openssh-server", 2),
            ("row1_other", other_path, "nginx-common", 3),
        ):
            with self.subTest(case=label):
                entries = [
                    package_event("p1", t_base - timedelta(minutes=2), f"{pkg}:amd64"),
                    file_event("f1", t_base, path, check="match", package=pkg, since=t_since),
                ]
                res = evaluate_logs(entries, None, known_logins=known, now=NOW)
                self.assertEqual(len(res.classifications), 1)
                c = res.classifications[0]
                self.assertEqual((c.action, c.category, c.stop_eligible), ("weekly", expected_cat, False))

        # 行 2: 登録した鍵と PC でログインしている間の変更 -> 権限は通知（停止なし）、そのほかは週次
        for label, path, expected in (
            ("row2_auth", auth_path, ("notify", 2, False)),
            ("row2_other", other_path, ("weekly", 3, False)),
        ):
            with self.subTest(case=label):
                entries = [
                    ssh_accepted("a1", t_base - timedelta(minutes=5)),
                    ssh_session("o1", t_base - timedelta(minutes=5), "opened"),
                    file_event("f1", t_base, path, check="none", since=t_since),
                ]
                res = evaluate_logs(entries, None, known_logins=known, now=NOW)
                file_cls = [c for c in res.classifications if c.log_kind == "file"]
                self.assertEqual(len(file_cls), 1)
                c = file_cls[0]
                self.assertEqual((c.action, c.category, c.stop_eligible), expected)

        # 行 3: 更新で変わりうる変更（4-3 節）-> 権限・そのほかとも通知（停止なし）
        for label, path, pkg, expected_cat in (
            ("row3_auth", auth_path, "openssh-server", 2),
            ("row3_other", other_path, "nginx-common", 3),
        ):
            with self.subTest(case=label):
                entries = [
                    package_event("p1", t_base - timedelta(minutes=2), f"{pkg}:all"),
                    file_event("f1", t_base, path, check="mismatch", package=pkg, since=t_since),
                ]
                res = evaluate_logs(entries, None, known_logins=known, now=NOW)
                self.assertEqual(len(res.classifications), 1)
                c = res.classifications[0]
                self.assertEqual((c.action, c.category, c.stop_eligible), ("notify", expected_cat, False))

        # 行 4: どれでもない -> 権限・そのほかとも通知（停止対象）
        for label, path, expected_cat in (
            ("row4_auth", auth_path, 2),
            ("row4_other", other_path, 3),
        ):
            with self.subTest(case=label):
                entries = [
                    file_event("f1", t_base, path, check="none", since=t_since),
                ]
                res = evaluate_logs(entries, None, known_logins=known, now=NOW)
                self.assertEqual(len(res.classifications), 1)
                c = res.classifications[0]
                self.assertEqual((c.action, c.category, c.stop_eligible), ("notify", expected_cat, True))

    # 仕様 4-1 節: ディレクトリ match、.ucf-dist 等の除外ファイル、パッケージ記録の遅延到着
    def test_ディレクトリ一致やucf_distとパッケージ記録が遅れて届いた場合を更新による変更と判定する(self):
        known = parse_known_logins(KNOWN_LOGINS_JSON)
        t0 = NOW - timedelta(minutes=2)
        t_since = t0 - timedelta(minutes=1)

        # ディレクトリ match はどのパッケージの更新記録でも週次
        res_dir = evaluate_logs(
            [
                package_event("p1", t0 - timedelta(minutes=1), "curl:amd64"),
                file_event("f1", t0, "/etc/nginx/conf.d", file_type="directory", check="match", since=t_since),
            ],
            None,
            known_logins=known,
            now=NOW,
        )
        self.assertEqual(res_dir.classifications[0].action, "weekly")

        # .ucf-dist は対象ディレクトリ内かつ更新記録があれば週次
        res_dist = evaluate_logs(
            [
                package_event("p2", t0 - timedelta(minutes=1), "openssh-server:amd64"),
                file_event("f2", t0, "/etc/ssh/sshd_config.ucf-dist", change="added", check="none", since=t_since),
            ],
            None,
            known_logins=known,
            now=NOW,
        )
        self.assertEqual(res_dist.classifications[0].action, "weekly")

        # Nginx の更新中の一時ファイルは週次。すべての名前を読み込みうる sites-enabled だけは停止の対象
        for path, expected in (
            ("/etc/nginx/nginx.conf.dpkg-new", ("weekly", False)),
            ("/etc/nginx/sites-enabled/default.dpkg-new", ("notify", True)),
        ):
            with self.subTest(path=path):
                res_nginx = evaluate_logs(
                    [
                        package_event("p4", t0 - timedelta(minutes=1), "nginx-common:all"),
                        file_event("f4", t0, path, change="deleted", check="none", since=t_since),
                    ],
                    None,
                    known_logins=known,
                    now=NOW,
                )
                cls = res_nginx.classifications[0]
                self.assertEqual((cls.action, cls.stop_eligible), expected)

        # match なのにパッケージ記録がまだ届いていない -> 1 回目は待機、次の回でパッケージが届けば週次
        r1 = evaluate_logs(
            [file_event("f3", t0, "/etc/nginx/nginx.conf", check="match", package="nginx-common", since=t_since)],
            None,
            known_logins=known,
            now=NOW,
        )
        self.assertEqual(r1.classifications, [])
        r2 = evaluate_logs(
            [package_event("p3", t0 - timedelta(seconds=30), "nginx-common:all")],
            r1.new_state,
            known_logins=known,
            now=NOW + timedelta(minutes=5),
        )
        self.assertEqual(len(r2.classifications), 1)
        self.assertEqual(r2.classifications[0].action, "weekly")

    # 仕様 4-3 節の表と「外さないもの」
    def test_仕様4の3節の自動停止を外す条件と外さないパスを正しく判定する(self):
        known = parse_known_logins(KNOWN_LOGINS_JSON)
        t0 = NOW - timedelta(minutes=2)
        t_since = t0 - timedelta(minutes=1)

        # 1. パッケージに属するファイルとリンク（削除含む）-> 自動停止を外す
        for label, ftype, change in (
            ("pkg_file_mod", "file", "modified"),
            ("pkg_file_del", "file", "deleted"),
            ("pkg_link_del", "link", "deleted"),
        ):
            with self.subTest(case=label):
                res = evaluate_logs(
                    [
                        package_event("p1", t0 - timedelta(minutes=1), "nginx-common:all"),
                        file_event("f1", t0, "/etc/nginx/nginx.conf", change=change, file_type=ftype, check="mismatch", package="nginx-common", since=t_since),
                    ],
                    None,
                    known_logins=known,
                    now=NOW,
                )
                c = res.classifications[0]
                self.assertEqual((c.action, c.stop_eligible), ("notify", False))

        # 2. /etc/passwd・/etc/group: 更新あり＋unchanged は停止外、added または不明は停止対象
        for path in ("/etc/passwd", "/etc/group"):
            for accounts, expected_stop in (("unchanged", False), ("added", True), (None, True)):
                with self.subTest(path=path, accounts=accounts):
                    res = evaluate_logs(
                        [
                            package_event("p1", t0 - timedelta(minutes=1), "openssh-server:amd64"),
                            file_event("f1", t0, path, check="none", since=t_since, accounts=accounts),
                        ],
                        None,
                        known_logins=known,
                        now=NOW,
                    )
                    c = res.classifications[0]
                    self.assertEqual((c.action, c.stop_eligible), ("notify", expected_stop))

        # 3. /etc/pam.d/common-*: libpam- 更新ありは停止外、他パッケージ更新のみは停止対象
        for pam_path in (
            "/etc/pam.d/common-account",
            "/etc/pam.d/common-auth",
            "/etc/pam.d/common-password",
            "/etc/pam.d/common-session",
            "/etc/pam.d/common-session-noninteractive",
        ):
            for pkg, expected_stop in (("libpam-runtime:all", False), ("curl:amd64", True)):
                with self.subTest(pam_path=pam_path, pkg=pkg):
                    res = evaluate_logs(
                        [
                            package_event("p1", t0 - timedelta(minutes=1), pkg),
                            file_event("f1", t0, pam_path, check="none", since=t_since),
                        ],
                        None,
                        known_logins=known,
                        now=NOW,
                    )
                    c = res.classifications[0]
                    self.assertEqual((c.action, c.stop_eligible), ("notify", expected_stop))

        # 外さないもの: パッケージ更新がありパッケージに属していても、中身不一致なら自動停止の対象
        never_exempt_paths = (
            "/root/.ssh/authorized_keys",
            "/home/satsuki/.ssh/authorized_keys",
            "/etc/sudoers",
            "/etc/sudoers.d/portfolio",
            "/etc/ld.so.preload",
            "/etc/credstore/secret",
            "/etc/portfolio/env",
            "/usr/local/sbin/portfolio-file-watch",
        )
        for path in never_exempt_paths:
            with self.subTest(never_exempt=path):
                res = evaluate_logs(
                    [
                        package_event("p1", t0 - timedelta(minutes=1), "sudo:amd64"),
                        file_event("f1", t0, path, check="mismatch", package="sudo", since=t_since),
                    ],
                    None,
                    known_logins=known,
                    now=NOW,
                )
                c = res.classifications[0]
                self.assertEqual((c.action, c.stop_eligible), ("notify", True))

    # ログイン直後とログアウト直前の変更、遅れて届いたファイル変更、自分の操作で承認したセッション
    def test_ログイン直後とログアウト直前と遅れて届いた変更と自分の操作済みセッションを正しく判定する(self):
        known = parse_known_logins(KNOWN_LOGINS_JSON)
        t_login = NOW - timedelta(minutes=10)
        t_logout = NOW - timedelta(minutes=5)

        # ログイン直後の走査（since < t_login < at）とログアウト直前の走査（since < t_logout < at）
        r1 = evaluate_logs(
            [
                ssh_accepted("a1", t_login),
                ssh_session("o1", t_login, "opened"),
                file_event("f-after-login", t_login + timedelta(seconds=20), "/etc/nginx/nginx.conf", since=t_login - timedelta(seconds=40)),
                ssh_session("c1", t_logout, "closed"),
                file_event("f-before-logout", t_logout + timedelta(seconds=20), "/etc/nginx/nginx.conf", since=t_logout - timedelta(seconds=40)),
                # ログアウト後の変更（since > t_logout）は通知かつ停止対象
                file_event("f-after-logout", t_logout + timedelta(minutes=2), "/etc/nginx/nginx.conf", since=t_logout + timedelta(minutes=1)),
            ],
            None,
            known_logins=known,
            now=NOW,
        )
        by_key = {c.key: c for c in r1.classifications if c.log_kind == "file"}
        self.assertEqual(by_key["f-after-login"].action, "weekly")
        self.assertEqual(by_key["f-before-logout"].action, "weekly")
        self.assertEqual((by_key["f-after-logout"].action, by_key["f-after-logout"].stop_eligible), ("notify", True))

        # 2 時間遅れて届いた、ログアウト前のファイル変更も閉じたセッション（24 時間保持）で週次になる
        r2 = evaluate_logs(
            [
                file_event(
                    "f-delayed",
                    t_logout - timedelta(minutes=1),
                    "/etc/nginx/nginx.conf",
                    since=t_logout - timedelta(minutes=2),
                    recv_ts=NOW + timedelta(hours=2),
                )
            ],
            r1.new_state,
            known_logins=known,
            now=NOW + timedelta(hours=2),
        )
        self.assertEqual(len(r2.classifications), 1)
        self.assertEqual(r2.classifications[0].action, "weekly")

        # Issue を閉じて「自分の操作」とした未登録ログインのセッションは、登録済みと同じに扱う
        a = FakeApi()
        t_u = NOW - timedelta(minutes=2)
        a.prod_logs.extend([
            ssh_accepted("unreg-acc", t_u, fingerprint=UNKNOWN_FP, pid=900),
            ssh_session("unreg-open", t_u, "opened", pid=900),
        ])
        self.assertEqual(a.run(), 200)
        aid, _ = first_alert(a)
        a.close_alert_issue(aid)
        a.advance(minutes=5)
        a.prod_logs.append(
            file_event(
                "f-acked-sess",
                a.now - timedelta(minutes=1),
                "/etc/nginx/nginx.conf",
                since=a.now - timedelta(minutes=2),
                recv_ts=a.now - timedelta(minutes=1),
            )
        )
        self.assertEqual(a.run(), 200)
        # 新たなアラートは増えない（最初のログインの 1 通だけ）
        self.assertEqual(len(a.slack_messages), 1)

    # busy の後に結果が届いたとき（match / accounts=added 引き継ぎ）と届かないとき（30 分で unknown）
    def test_busyの後に結果が届いたときと30分届かないときを正しく扱う(self):
        known = parse_known_logins(KNOWN_LOGINS_JSON)
        t0 = NOW - timedelta(minutes=2)
        t_since = t0 - timedelta(minutes=1)

        # 1. busy の後に match + package が届けば週次
        r1 = evaluate_logs(
            [file_event("b1", t0, "/etc/nginx/nginx.conf", check="busy", since=t_since)],
            None,
            known_logins=known,
            now=NOW,
        )
        self.assertEqual(r1.classifications, [])
        self.assertEqual(len(r1.new_state["pendingFiles"]), 1)

        r2 = evaluate_logs(
            [
                package_event("p1", t0, "nginx-common:all"),
                file_event("b1-res", t0 + timedelta(minutes=1), "/etc/nginx/nginx.conf", check="match", package="nginx-common", since=t_since),
            ],
            r1.new_state,
            known_logins=known,
            now=NOW + timedelta(minutes=5),
        )
        self.assertEqual(len(r2.classifications), 1)
        self.assertEqual(r2.classifications[0].action, "weekly")
        self.assertEqual(r2.new_state["pendingFiles"], [])

        # 2. busy 時に accounts=added が付いていれば、後続の結果で unchanged でも停止対象のまま
        r3 = evaluate_logs(
            [file_event("b2", t0, "/etc/passwd", check="busy", since=t_since, accounts="added")],
            None,
            known_logins=known,
            now=NOW,
        )
        r4 = evaluate_logs(
            [
                package_event("p2", t0, "openssh-server:amd64"),
                file_event("b2-res", t0 + timedelta(minutes=1), "/etc/passwd", check="none", since=t_since, accounts="unchanged"),
            ],
            r3.new_state,
            known_logins=known,
            now=NOW + timedelta(minutes=5),
        )
        self.assertEqual((r4.classifications[0].action, r4.classifications[0].stop_eligible), ("notify", True))

        # 3. busy のまま 30 分結果が届かなければ unknown として判定する
        r5 = evaluate_logs(
            [file_event("b3", t0, "/etc/nginx/nginx.conf", check="busy", since=t_since)],
            None,
            known_logins=known,
            now=NOW,
        )
        r6 = evaluate_logs([], r5.new_state, known_logins=known, now=NOW + timedelta(minutes=25))
        self.assertEqual(r6.classifications, [])
        r7 = evaluate_logs([], r6.new_state, known_logins=known, now=NOW + timedelta(minutes=30))
        self.assertEqual(len(r7.classifications), 1)
        self.assertEqual((r7.classifications[0].action, r7.classifications[0].stop_eligible), ("notify", True))
        self.assertEqual(r7.new_state["pendingFiles"], [])


class ProdDetectDeployTest(unittest.TestCase):
    # 仕様 5-2 節の表: 承認済み（再照合キャッシュ含む）、ロールバックは通知しない
    def test_承認済みデプロイは週次となり同じSHA256は再照合せずロールバックも通知しない(self):
        a = FakeApi()
        t0 = NOW - timedelta(minutes=2)
        a.prod_logs.extend([
            deploy_sha_event("dep-1", t0),
            deploy_result_event("dep-rb", t0 + timedelta(seconds=10), result="rolled_back"),
        ])
        a.gh_runs_by_sha[COMMIT_SHA] = {"total_count": 1, "workflow_runs": [make_github_run(100)]}
        a.gh_artifacts_by_run[100] = {
            "total_count": 1,
            "artifacts": [{"name": f"release-sha256-{ARCHIVE_SHA}-attempt-1"}],
        }
        a.gh_approvals_by_run[100] = [make_github_approval()]
        a.gh_jobs_by_run[100] = {"total_count": 1, "jobs": [make_github_job(run_attempt=1)]}

        self.assertEqual(a.run(), 200)
        self.assertEqual((len(a.slack_messages), a.gh_runs_calls), (0, 1))
        self.assertIn(ARCHIVE_SHA, a.state["prodDetect"]["verifiedDeploys"])

        # 同じ SHA-256 の再デプロイでは GitHub API を呼ばない
        a.advance(minutes=5)
        a.prod_logs.append(deploy_sha_event("dep-2", a.now - timedelta(minutes=1)))
        self.assertEqual(a.run(), 200)
        self.assertEqual((len(a.slack_messages), a.gh_runs_calls), (0, 1))

    # 承認済みの実行をビルドから再実行して承認待ちでも、同じ SHA-256 の別試行で公開ジョブが成功していれば承認済み
    def test_同じSHA256の成果物が複数試行にあり最初の試行で公開ジョブが成功していれば承認済みと判定する(self):
        for run_status in ("waiting", "completed"):
            with self.subTest(run_status=run_status):
                a = FakeApi()
                a.prod_logs.append(deploy_sha_event("dep-rerun", NOW - timedelta(minutes=2)))
                a.gh_runs_by_sha[COMMIT_SHA] = {
                    "total_count": 1,
                    "workflow_runs": [make_github_run(110, run_attempt=2, status=run_status)],
                }
                a.gh_artifacts_by_run[110] = {
                    "total_count": 2,
                    "artifacts": [
                        {"name": f"release-sha256-{ARCHIVE_SHA}-attempt-1"},
                        {"name": f"release-sha256-{ARCHIVE_SHA}-attempt-2"},
                    ],
                }
                a.gh_approvals_by_run[110] = [make_github_approval()]
                a.gh_jobs_by_run[110] = {
                    "total_count": 1,
                    "jobs": [make_github_job(run_attempt=1, status="completed", conclusion="success")],
                }
                self.assertEqual(a.run(), 200)
                self.assertEqual(len(a.slack_messages), 0)
                self.assertIn(ARCHIVE_SHA, a.state["prodDetect"]["verifiedDeploys"])

    # 仕様 5-2 節の表: 見つからない（承認なし・フォーク・ブランチ違い・承認者違い・成果物なし）-> 通知かつ停止対象
    def test_承認済み成果物が見つからないデプロイは通知し自動停止対象にする(self):
        cases = [
            ("no_runs", [], {}, {}, {}),
            ("wrong_branch", [make_github_run(101, head_branch="feat")], {101: [f"release-sha256-{ARCHIVE_SHA}-attempt-1"]}, {101: [make_github_approval()]}, {101: [make_github_job()]}),
            ("fork_repo", [make_github_run(102, repo="evil/example-site")], {102: [f"release-sha256-{ARCHIVE_SHA}-attempt-1"]}, {102: [make_github_approval()]}, {102: [make_github_job()]}),
            ("wrong_approver", [make_github_run(103)], {103: [f"release-sha256-{ARCHIVE_SHA}-attempt-1"]}, {103: [make_github_approval(user_id=111111)]}, {103: [make_github_job()]}),
            ("wrong_env", [make_github_run(104)], {104: [f"release-sha256-{ARCHIVE_SHA}-attempt-1"]}, {104: [make_github_approval(env_name="staging")]}, {104: [make_github_job()]}),
            ("rejected", [make_github_run(105)], {105: [f"release-sha256-{ARCHIVE_SHA}-attempt-1"]}, {105: [make_github_approval(state="rejected")]}, {105: [make_github_job()]}),
        ]
        for label, runs, arts, approvals, jobs in cases:
            with self.subTest(case=label):
                a = FakeApi()
                a.prod_logs.append(deploy_sha_event("dep-nf", NOW - timedelta(minutes=2)))
                a.gh_runs_by_sha[COMMIT_SHA] = {"total_count": len(runs), "workflow_runs": runs}
                for rid, names in arts.items():
                    a.gh_artifacts_by_run[rid] = {"total_count": len(names), "artifacts": [{"name": n} for n in names]}
                for rid, aps in approvals.items():
                    a.gh_approvals_by_run[rid] = aps
                for rid, jlist in jobs.items():
                    a.gh_jobs_by_run[rid] = {"total_count": len(jlist), "jobs": jlist}

                self.assertEqual(a.run(), 200)
                self.assertEqual(len(a.slack_messages), 1)
                _, rec = first_alert(a)
                self.assertEqual((rec["categories"], rec["stopEligible"]), ([4], True))

    # 仕様 5-2 節の表: 判定できない（別 SHA 混在、ジョブ失敗、attempt 不足、成果物 100 件超）-> 照合できない通知（停止なし）
    # 実行中ジョブは次回再確認し、成功すれば通知しない
    def test_判定できないデプロイは停止対象外で通知し実行中ジョブは次回再確認する(self):
        # 1. 別 SHA-256 混在
        a = FakeApi()
        a.prod_logs.append(deploy_sha_event("dep-mix", NOW - timedelta(minutes=2)))
        a.gh_runs_by_sha[COMMIT_SHA] = {"total_count": 1, "workflow_runs": [make_github_run(200)]}
        a.gh_artifacts_by_run[200] = {
            "total_count": 2,
            "artifacts": [
                {"name": f"release-sha256-{ARCHIVE_SHA}-attempt-1"},
                {"name": f"release-sha256-{OTHER_ARCHIVE_SHA}-attempt-2"},
            ],
        }
        a.gh_approvals_by_run[200] = [make_github_approval()]
        a.gh_jobs_by_run[200] = {"total_count": 1, "jobs": [make_github_job(run_attempt=2)]}
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.slack_messages), 1)
        _, rec = first_alert(a)
        self.assertEqual((rec["categories"], rec["stopEligible"]), ([4], False))
        self.assertIn("照合できない", a.slack_messages[0][2][1]["text"]["text"])

        # 2. 成果物の total_count > 100（一覧を全部読めない）
        b = FakeApi()
        b.prod_logs.append(deploy_sha_event("dep-trunc", NOW - timedelta(minutes=2)))
        b.gh_runs_by_sha[COMMIT_SHA] = {"total_count": 1, "workflow_runs": [make_github_run(201)]}
        b.gh_artifacts_by_run[201] = {"total_count": 105, "artifacts": []}
        self.assertEqual(b.run(), 200)
        self.assertEqual(len(b.slack_messages), 1)
        _, rec_b = first_alert(b)
        self.assertEqual((rec_b["categories"], rec_b["stopEligible"]), ([4], False))

        # 3. deploy ジョブの attempt が成果物の attempt より小さい（前の試行の成功）
        c = FakeApi()
        c.prod_logs.append(deploy_sha_event("dep-att", NOW - timedelta(minutes=2)))
        c.gh_runs_by_sha[COMMIT_SHA] = {"total_count": 1, "workflow_runs": [make_github_run(202, run_attempt=2)]}
        c.gh_artifacts_by_run[202] = {
            "total_count": 1,
            "artifacts": [{"name": f"release-sha256-{ARCHIVE_SHA}-attempt-2"}],
        }
        c.gh_approvals_by_run[202] = [make_github_approval()]
        c.gh_jobs_by_run[202] = {"total_count": 1, "jobs": [make_github_job(run_attempt=1)]}
        self.assertEqual(c.run(), 200)
        self.assertEqual(len(c.slack_messages), 1)
        _, rec_c = first_alert(c)
        self.assertEqual((rec_c["categories"], rec_c["stopEligible"]), ([4], False))

        # 4. deploy ジョブがまだ実行中 -> この回は通知せず、次回完了していれば承認済み
        d = FakeApi()
        d.prod_logs.append(deploy_sha_event("dep-ip", NOW - timedelta(minutes=2)))
        d.gh_runs_by_sha[COMMIT_SHA] = {"total_count": 1, "workflow_runs": [make_github_run(203, status="in_progress")]}
        d.gh_artifacts_by_run[203] = {
            "total_count": 1,
            "artifacts": [{"name": f"release-sha256-{ARCHIVE_SHA}-attempt-1"}],
        }
        d.gh_approvals_by_run[203] = [make_github_approval()]
        d.gh_jobs_by_run[203] = {"total_count": 1, "jobs": [make_github_job(status="in_progress", conclusion=None)]}
        self.assertEqual(d.run(), 200)
        self.assertEqual(len(d.slack_messages), 0)

        d.advance(minutes=5)
        d.gh_runs_by_sha[COMMIT_SHA] = {"total_count": 1, "workflow_runs": [make_github_run(203, status="completed")]}
        d.gh_jobs_by_run[203] = {"total_count": 1, "jobs": [make_github_job(status="completed", conclusion="success")]}
        self.assertEqual(d.run(), 200)
        self.assertEqual(len(d.slack_messages), 0)
        self.assertIn(ARCHIVE_SHA, d.state["prodDetect"]["verifiedDeploys"])

    # 仕様 5-2 節の表: 接続できない -> 1 時間まではハートビート停止、1 時間後に停止対象外で 1 回通知し以後ハートビート再開、
    # 24 時間以内に回復して「見つからない」とわかったら停止対象として再通知
    def test_GitHubに接続できない間は1時間後に照合できない通知を出し回復後に見つからなければ停止対象として再通知する(self):
        a = FakeApi()
        a.prod_logs.append(deploy_sha_event("dep-down", NOW - timedelta(minutes=2)))
        a.gh_error = make_http_error(503)

        # 初回（0 分）：通知せず、ハートビート停止（500）。ただしログ判定と cursor は保存される
        self.assertEqual(a.run(), 500)
        self.assertEqual((len(a.slack_messages), a.pings), (0, 0))
        self.assertEqual(len(a.state["prodDetect"]["pendingDeploys"]), 1)

        # 55 分後：まだ通知せず、ハートビート停止
        a.advance(minutes=55)
        self.assertEqual(a.run(), 500)
        self.assertEqual((len(a.slack_messages), a.pings), (0, 0))

        # 60 分後：「照合できない」を停止対象外で 1 回通知し、以後はそのデプロイでハートビートを止めない
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual((len(a.slack_messages), a.pings), (1, 1))
        _, rec1 = first_alert(a)
        self.assertEqual((rec1["categories"], rec1["stopEligible"]), ([4], False))

        # 65 分後：再通知せず、ハートビート継続
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual((len(a.slack_messages), a.pings), (1, 2))

        # 2 時間後に GitHub が復旧し、承認済み成果物が見つからない -> 別キーで停止対象として再通知
        a.advance(hours=1)
        a.gh_error = None
        a.gh_runs_by_sha[COMMIT_SHA] = {"total_count": 0, "workflow_runs": []}
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.slack_messages), 2)
        stop_flags = sorted(al["stopEligible"] for al in a.state["alerts"].values())
        self.assertEqual(stop_flags, [False, True])

    # 24 時間以上前のデプロイログが遅れて届き初回照合に失敗しても、firstSeenAt から 24 時間は保持して再試行する
    def test_24時間以上遅れて届いたデプロイログも初回照合失敗からfirstSeenAt基準で24時間保持し再試行する(self):
        a = FakeApi()
        old_deploy_at = NOW - timedelta(hours=30)
        a.prod_logs.append(
            deploy_sha_event("dep-delayed", old_deploy_at, recv_ts=NOW - timedelta(minutes=1))
        )
        a.gh_error = make_http_error(503)

        # 初回（0 分）：at からは 30 時間超だが firstSeenAt からは 0 分なので pendingDeploys に残る
        self.assertEqual(a.run(), 500)
        self.assertEqual((len(a.slack_messages), a.pings), (0, 0))
        self.assertEqual(len(a.state["prodDetect"]["pendingDeploys"]), 1)

        # 1 時間後：照合できない通知を 1 回出し、pendingDeploys にも残る
        a.advance(hours=1)
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.slack_messages), 1)
        self.assertEqual(len(a.state["prodDetect"]["pendingDeploys"]), 1)
        _, rec1 = first_alert(a)
        self.assertEqual((rec1["categories"], rec1["stopEligible"]), ([4], False))

        # 23 時間後（firstSeenAt + 23h）：GitHub 復旧後に見つからなければ停止対象として再通知する
        a.advance(hours=22)
        a.gh_error = None
        a.gh_runs_by_sha[COMMIT_SHA] = {"total_count": 0, "workflow_runs": []}
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.slack_messages), 2)
        self.assertEqual(a.state["prodDetect"]["pendingDeploys"], [])
        stop_flags = sorted(al["stopEligible"] for al in a.state["alerts"].values())
        self.assertEqual(stop_flags, [False, True])

        # apply_deploy_results 単体でも、unreachable / in_progress / 未照合の打ち切りが firstSeenAt 基準である
        base_state = {
            "pendingDeploys": [
                {
                    "target": DEPLOY_TARGET,
                    "sha256": ARCHIVE_SHA,
                    "at": format_utc(NOW - timedelta(hours=30)),
                    "firstSeenAt": format_utc(NOW),
                    "unableNotified": True,
                }
            ],
            "verifiedDeploys": [],
        }
        for outcome_map in (
            {(DEPLOY_TARGET, ARCHIVE_SHA): "unreachable"},
            {(DEPLOY_TARGET, ARCHIVE_SHA): "in_progress"},
            {},
        ):
            _, kept_state, _ = apply_deploy_results(
                base_state, outcome_map, now=NOW + timedelta(hours=23, minutes=59)
            )
            self.assertEqual(len(kept_state["pendingDeploys"]), 1)
            _, dropped_state, _ = apply_deploy_results(
                base_state, outcome_map, now=NOW + timedelta(hours=24)
            )
            self.assertEqual(dropped_state["pendingDeploys"], [])


class ProdDetectOperationsTest(unittest.TestCase):
    # 同じログの重複、遅れて届いたログ、止まっていた後の区間分割と 1 秒未満エラー
    def test_重複ログを除きページ上限を超えたら区間を半分にして古い順に読み1秒未満なら位置を進めない(self):
        # 1. 重複ログ（10 分の重なりで同じ insertId が返っても 1 回しか通知しない）
        a = FakeApi()
        t0 = NOW - timedelta(minutes=2)
        a.prod_logs.append(ssh_accepted("dup-1", t0, fingerprint=UNKNOWN_FP))
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.slack_messages), 1)
        aid, _ = first_alert(a)
        a.close_alert_issue(aid)
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual((len(a.slack_messages), len(a.state["alerts"])), (1, 1))

        # 2. 止まっていた後の再開で上限超過 -> 区間を半分にして古い順にすべて読む
        b = FakeApi()
        b.state["prodDetect"]["cursor"] = format_utc(NOW - timedelta(hours=4))
        b.state["prodDetect"]["enabledAt"] = format_utc(NOW - timedelta(hours=5))
        b.prod_logs_max_per_call = 1
        b.prod_logs.extend([
            ssh_accepted("old-1", NOW - timedelta(hours=3), fingerprint=UNKNOWN_FP),
            ssh_accepted("old-2", NOW - timedelta(hours=1), fingerprint=UNKNOWN_FP),
        ])
        self.assertEqual(b.run(), 200)
        self.assertEqual(len(b.slack_messages), 1)
        _, rec_b = first_alert(b)
        self.assertEqual(sorted(rec_b["keys"]), ["old-1", "old-2"])

        # 3. 1 秒未満に分割しても上限超過 -> エラーにして位置を進めない
        c = FakeApi()
        orig_cursor = c.state["prodDetect"]["cursor"]
        c.prod_logs_max_per_call = 1
        same_ts = NOW - timedelta(minutes=1)
        c.prod_logs.extend([
            ssh_accepted("burst-1", same_ts, fingerprint=UNKNOWN_FP),
            ssh_accepted("burst-2", same_ts, fingerprint=UNKNOWN_FP),
        ])
        self.assertEqual(c.run(), 500)
        self.assertEqual(c.state["prodDetect"]["cursor"], orig_cursor)
        self.assertEqual(c.pings, 0)

    # 最初の読み取りが 2 回に分かれたとき（有効化時刻までは通知せずセッションだけ構築し、到達後は通知する）
    def test_最初の読み取りが2回に分かれても有効化時刻まで通知せず到達後の操作は通知する(self):
        a = FakeApi(initialized=False)
        t_enabled_end = NOW - timedelta(seconds=15)
        # 過去 24 時間の未登録ログインと、継続中の登録済みセッション
        a.prod_logs.extend([
            ssh_accepted("pre-unreg", NOW - timedelta(hours=20), fingerprint=UNKNOWN_FP),
            ssh_accepted("pre-known", NOW - timedelta(hours=3), pid=111),
            ssh_session("pre-known-open", NOW - timedelta(hours=3), "opened", pid=111),
        ])
        # 1 回目はページ分割後に 90 秒期限に達して前半だけ読める状況を作る
        a.prod_logs_max_per_call = 1
        a.prod_logs_delay = timedelta(seconds=50)
        self.assertEqual(a.run(), 500)
        self.assertEqual(len(a.slack_messages), 0)
        first_cursor = parse_timestamp(a.state["prodDetect"]["cursor"])
        self.assertLess(first_cursor, t_enabled_end)

        # 2 回目：残りの過去分と有効化時刻以降の新しい未登録ログインを読む
        a.prod_logs_max_per_call = None
        a.prod_logs_delay = timedelta(0)
        a.advance(minutes=5)
        a.prod_logs.append(
            ssh_accepted("post-unreg", a.now - timedelta(minutes=1), fingerprint=UNKNOWN_FP)
        )
        self.assertEqual(a.run(), 200)
        # 過去分の pre-unreg は通知されず、有効化後の post-unreg だけ通知される
        self.assertEqual(len(a.slack_messages), 1)
        _, rec = first_alert(a)
        self.assertEqual(rec["keys"], ["post-unreg"])
        # 過去 24 時間から構築した継続中セッションが残っている
        self.assertTrue(any(s["trusted"] and s["endedAt"] is None for s in a.state["prodDetect"]["sessions"]))

    # 状態の保存に失敗した次の回で、見逃さず、二重にもならないこと
    def test_状態保存に失敗した次の回で見逃さず二重通知にもならない(self):
        a = FakeApi()
        orig_cursor = a.state["prodDetect"]["cursor"]
        a.prod_logs.append(ssh_accepted("save-fail-1", NOW - timedelta(minutes=2), fingerprint=UNKNOWN_FP))
        a.write_conflict = True
        self.assertEqual(a.run(), 500)
        # 保存失敗時は通知せず、cursor も alerts も進まない
        self.assertEqual(len(a.slack_messages), 0)
        self.assertNotIn("alerts", a.state)
        self.assertEqual(a.state["prodDetect"]["cursor"], orig_cursor)

        # 次の回で保存が成功すると、見逃さず 1 回だけ通知される
        a.write_conflict = False
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual((len(a.slack_messages), len(a.state["alerts"])), (1, 1))

        # さらに次の回で二重通知にならない（1 件目は自分の操作で確定させる）
        aid, _ = first_alert(a)
        a.close_alert_issue(aid)
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual((len(a.slack_messages), len(a.state["alerts"])), (1, 1))

    # 壊れた prodDetect だけ捨てて 24 時間前から読み直し・エラー記録・通知あり、既通知キーは重複除外
    def test_prodDetectだけが壊れていたら捨てて24時間前から読み直しサイト確認と自動停止は続ける(self):
        a = FakeApi()
        a.state["prodDetect"] = {"cursor": "not-a-timestamp"}
        a.site_ok = False
        a.prod_logs.append(ssh_accepted("corrupt-1", NOW - timedelta(hours=2), fingerprint=UNKNOWN_FP))
        self.assertEqual(a.run(), 500)
        # ハートビートは止まるが、サイト失敗カウントと侵入通知の両方が動く
        self.assertEqual((a.pings, a.state["outage"]["count"], len(a.slack_messages)), (0, 1, 1))
        # 1 件目を自分の操作にしたあと、もう一度 prodDetect が壊れても既通知キーは重複通知しない
        aid, _ = first_alert(a)
        a.close_alert_issue(aid)
        a.site_ok = True
        a.state["prodDetect"] = "broken"
        a.advance(minutes=5)
        self.assertEqual(a.run(), 500)
        self.assertEqual((len(a.slack_messages), len(a.state["alerts"])), (1, 1))
        # 正常化した prodDetect が保存され、次の回は 200
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual((len(a.slack_messages), a.pings), (1, 1))

    # ハートビートだけで変化がなければ 1 時間たつまで状態を書かない。mode 切替で prodDetect は引き継ぎ logLoss は捨てる
    def test_静かな回は1時間たつまで状態を書かずmode切替でprodDetectを引き継ぐ(self):
        a = FakeApi()
        a.prod_logs.append(heartbeat_event("hb-1", NOW - timedelta(minutes=1)))
        self.assertEqual(a.run(), 200)
        self.assertEqual(a.write_count, 0)

        # 1 時間たてば 1 回保存される
        a.advance(hours=1)
        a.prod_logs.append(heartbeat_event("hb-2", a.now - timedelta(minutes=1)))
        self.assertEqual(a.run(), 200)
        self.assertEqual(a.write_count, 1)

        # simulate へ切り替えても prodDetect は残り、logLoss は捨てられる
        a.state["logLoss"] = {
            "detectedAt": format_utc(a.now),
            "lastLossAt": format_utc(a.now),
            "notifiedAt": format_utc(a.now),
            "counts": {"lost": 1, "dropped": 0, "lost_dpkg_files": 0, "unparsed_by_kind": {}},
        }
        a.advance(minutes=5)
        self.assertEqual(a.run(ENV | {"MODE": "simulate", "AUTO_STOP": "false"}), 200)
        self.assertIn("prodDetect", a.state)
        self.assertNotIn("logLoss", a.state)

    # ログの欠け（仕様 6 節）と Slack 文面（spec-ops-watch 13-9 節 9）
    def test_ログの欠けを1回通知してIssueを作り30分の正常ハートビートで復旧し24時間以内の再発は通知抑制する(self):
        a = FakeApi()
        a.prod_logs.append(
            heartbeat_event(
                "hb-loss-1",
                NOW - timedelta(minutes=1),
                lost=3,
                dropped=1,
                lost_dpkg_files=1,
                unparsed=5,
                unparsed_by_kind={"login": 1},
            )
        )
        self.assertEqual(a.run(), 200)
        self.assertEqual((len(a.slack_messages), len(a.issues)), (1, 1))
        self.assertEqual(a.issues[0]["title"], "[ops-watch] 検知に使うログの一部が欠けました")
        self.assertIn(
            "journal から消えた: 3 件、Cloud Logging に拒否された: 1 件、dpkg.log を読めなかった: 1 回、形式不一致（login）: 1 件",
            a.slack_messages[0][1],
        )

        # unparsed のみ（unparsed_by_kind が空）は欠けとみなさない。欠け継続中は再通知しない
        a.advance(minutes=5)
        a.prod_logs.append(heartbeat_event("hb-loss-2", a.now - timedelta(minutes=1), lost=1))
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.slack_messages), 1)

        # 25 分後の正常ハートビートではまだ復旧しない
        a.advance(minutes=25)
        a.prod_logs.append(heartbeat_event("hb-ok-1", a.now - timedelta(minutes=1), unparsed=10))
        self.assertEqual(a.run(), 200)
        self.assertIn("logLoss", a.state)

        # 30 分経過後の正常ハートビートで復旧し Issue に追記
        a.advance(minutes=5)
        a.prod_logs.append(heartbeat_event("hb-ok-2", a.now - timedelta(minutes=1)))
        self.assertEqual(a.run(), 200)
        self.assertNotIn("logLoss", a.state)
        self.assertIn("30 分間", a.issues[0]["comments"][-1])

        # 24 時間以内の再発は通知せず同じ Issue に追記
        a.advance(hours=1)
        a.prod_logs.append(heartbeat_event("hb-loss-3", a.now - timedelta(minutes=1), dropped=2))
        self.assertEqual(a.run(), 200)
        self.assertEqual((len(a.slack_messages), len(a.issues)), (1, 1))
        self.assertIn("再び欠けました", a.issues[0]["comments"][-1])

        # 文面が spec-ops-watch 13-9 節 9 と完全一致する
        cfg = parse_env(ENV)
        summary = format_loss_summary({
            "lost": 3,
            "dropped": 1,
            "lost_dpkg_files": 1,
            "unparsed_by_kind": {"login": 1},
        })
        expected = """<!channel> ⚠️ *[ops-watch] 見覚えのない操作の検知に使うログの一部が欠けました*

prod の VM のログの一部が欠落しました（journal から消えた: 3 件、Cloud Logging に拒否された: 1 件、dpkg.log を読めなかった: 1 回、形式不一致（login）: 1 件）。その間のログイン、ファイルの変更、デプロイを検知できていないおそれがあります。自動では何もしていません。
今日中に対応してください。
まず、Claude のスレッドに「この通知を調べて」と書いて、この通知を貼ってください。

```
日時: 2026-12-28 22:15 JST
対象: example-prod / us-west1-b / example-web
状態: 検知に使うログの欠落（journal から消えた: 3 件、Cloud Logging に拒否された: 1 件、dpkg.log を読めなかった: 1 回、形式不一致（login）: 1 件）
行ったこと: 通知のみ
Issue: 未作成（この通知の後に作る）
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project example-admin --freshness=1d
```"""
        self.assertEqual(format_log_loss_slack(cfg, now=NOW, loss_summary=summary), expected)

    # 設定検証・秘密情報（IP・フィンガープリント）が状態・Issue・ログに出ないこと
    def test_設定の検証と状態やIssueやログにIPとフィンガープリントが出ないこと(self):
        # PROD_DETECT=false なら他 3 つが空でも通り、Cloud Logging も GitHub も読まない
        env_off = ENV | {
            "PROD_DETECT": "false",
            "KNOWN_LOGINS": "",
            "RELEASE_REPO": "",
            "DEPLOY_APPROVER_ID": "",
        }
        a = FakeApi()
        a.prod_logs_error = RuntimeError("must_not_be_called")
        a.gh_error = RuntimeError("must_not_be_called")
        self.assertEqual(a.run(env_off), 200)
        self.assertEqual((len(a.prod_logs_calls), a.gh_runs_calls), (0, 0))

        # PROD_DETECT=true の不正な設定は 500 かつログに KNOWN_LOGINS の値が出ない
        bad_envs = [
            ENV | {"LOG_HEARTBEAT_FILTER": ""},
            ENV | {"LOG_HEARTBEAT_FILTER": "   "},
            ENV | {"KNOWN_LOGINS": "[]"},
            ENV | {"KNOWN_LOGINS": json.dumps([{"fingerprint": "bad", "addresses": [KNOWN_IPV4]}])},
            ENV | {"KNOWN_LOGINS": json.dumps([{"fingerprint": KNOWN_FP, "addresses": [KNOWN_IPV4 + "/32"]}])},
            ENV | {"RELEASE_REPO": ""},
            ENV | {"DEPLOY_APPROVER_ID": "abc"},
        ]
        for bad in bad_envs:
            b = FakeApi()
            self.assertEqual(b.run(bad), 500)
            self.assertNotIn(KNOWN_FP, "\n".join(b.logs))
            self.assertNotIn(KNOWN_IPV4, "\n".join(b.logs))

        # 未登録ログインを処理した後も、状態・Issue・ログに IP アドレスとフィンガープリントが残らない
        c = FakeApi()
        c.prod_logs.append(ssh_accepted("sec-1", NOW - timedelta(minutes=2), ip=UNKNOWN_IPV4, fingerprint=UNKNOWN_FP))
        self.assertEqual(c.run(), 200)
        state_text = json.dumps(c.state, ensure_ascii=False)
        issue_text = "\n".join(i["title"] + "\n" + i["body"] for i in c.issues)
        log_text = "\n".join(c.logs)
        for forbidden in (KNOWN_FP, UNKNOWN_FP, KNOWN_IPV4, UNKNOWN_IPV4):
            self.assertNotIn(forbidden, state_text)
            self.assertNotIn(forbidden, issue_text)
            self.assertNotIn(forbidden, log_text)

    # 途中区間の取得中に締め切りを過ぎたら、その区間を捨てて前に読み終えた区間までを使う
    def test_途中区間の取得中に締め切りを過ぎたらその区間を捨てて前に読み終えた区間まで進める(self):
        a = FakeApi()
        a.state["prodDetect"]["cursor"] = format_utc(NOW - timedelta(hours=4))
        a.state["prodDetect"]["enabledAt"] = format_utc(NOW - timedelta(hours=5))
        a.prod_logs_max_per_call = 1
        a.prod_logs.extend([
            ssh_accepted("seg-1", NOW - timedelta(hours=3), fingerprint=UNKNOWN_FP),
            ssh_accepted("seg-2", NOW - timedelta(hours=1), fingerprint=UNKNOWN_FP),
        ])

        def timeout_on_second_half(seg_start: datetime, seg_end: datetime, deadline: datetime | None) -> None:
            # 1 回目は全区間（上限超過で分割）、2 回目は前半（成功）、3 回目の後半でページ取得中に時間切れ
            if len(a.prod_logs_calls) == 3:
                raise ProdDetectDeadlineError("prod_detect_deadline")

        a.prod_logs_on_call = timeout_on_second_half
        self.assertEqual(a.run(), 500)
        # 前半の seg-1 だけが通知され、cursor は前半の終わりまで進む
        self.assertEqual(len(a.slack_messages), 1)
        aid1, rec1 = first_alert(a)
        self.assertEqual(rec1["keys"], ["seg-1"])
        progressed = parse_timestamp(a.state["prodDetect"]["cursor"])
        self.assertGreater(progressed, NOW - timedelta(hours=4))
        self.assertLess(progressed, NOW - timedelta(seconds=15))

        # 次の回で後半の seg-2 を読み、seg-1 は重複通知しない
        a.close_alert_issue(aid1)
        a.prod_logs_on_call = None
        a.prod_logs_max_per_call = None
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.slack_messages), 2)
        all_keys = sorted(k for al in a.state["alerts"].values() for k in al["keys"])
        self.assertEqual(all_keys, ["seg-1", "seg-2"])

    # ログを 1 区間も読めなかった回は、判定待ちのログインとファイルを確定させず、状態を変えず通知もしない
    def test_ログを1区間も読めなかった回は判定待ちのログインとファイルを確定せず状態を変えず通知もしない(self):
        a = FakeApi()
        t1 = NOW - timedelta(minutes=2)
        a.prod_logs.extend([
            ssh_session("pend-ssh-1", t1, "opened", pid=801),
            file_event(
                "pend-file-1",
                t1,
                "/etc/nginx/nginx.conf",
                check="match",
                package="nginx-common",
                since=t1 - timedelta(minutes=1),
            ),
        ])
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.slack_messages), 0)
        self.assertEqual(len(a.state["prodDetect"]["pendingLogins"]), 1)
        self.assertEqual(len(a.state["prodDetect"]["pendingFiles"]), 1)
        state_after_run1 = deepcopy(a.state)
        writes_after_run1 = a.write_count

        # 1) 同じ時刻で再実行し読む区間がない（read_start >= read_end）-> 状態を変えず通知しない
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.slack_messages), 0)
        self.assertEqual(a.state, state_after_run1)
        self.assertEqual(a.write_count, writes_after_run1)

        # 2) 5 分後に最初の区間で時間切れ（1 区間も読めない）-> 状態を変えず通知しない
        a.advance(minutes=5)
        a.prod_logs_error = ProdDetectDeadlineError("prod_detect_deadline")
        self.assertEqual(a.run(), 500)
        self.assertEqual(len(a.slack_messages), 0)
        self.assertEqual(a.state, state_after_run1)
        self.assertEqual(a.write_count, writes_after_run1)

        # 3) 次の回で正常に読め、遅延した accepted と package が届けば通知せず解消する
        a.prod_logs_error = None
        a.advance(minutes=5)
        a.prod_logs.extend([
            ssh_accepted("pend-acc-1", t1, pid=801, recv_ts=a.now - timedelta(minutes=1)),
            package_event("pend-pkg-1", t1 - timedelta(seconds=30), "nginx-common:all", recv_ts=a.now - timedelta(minutes=1)),
        ])
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.slack_messages), 0)
        self.assertEqual(a.state["prodDetect"]["pendingLogins"], [])
        self.assertEqual(a.state["prodDetect"]["pendingFiles"], [])

    # 遅延ログがバッチをまたいでも、発生時刻と受信時刻のどちらかが保持期間内なら authEvents / sessions / packages を残す
    def test_遅延ログがバッチをまたいでも受信時刻の保持期間内はauthEventsとsessionsとpackagesを残し必須項目を検証する(self):
        known = parse_known_logins(KNOWN_LOGINS_JSON)

        # 1. authEvents: 2 時間前の正規 SSH accepted と opened が別バッチで届いても誤判定しない
        t_auth = NOW - timedelta(hours=2)
        r_auth1 = evaluate_logs(
            [ssh_accepted("delay-acc", t_auth, pid=901, recv_ts=NOW - timedelta(minutes=1))],
            None,
            known_logins=known,
            now=NOW,
            cursor_end=NOW,
        )
        self.assertEqual(len(r_auth1.new_state["authEvents"]), 1)
        self.assertEqual(
            r_auth1.new_state["authEvents"][0]["receivedAt"],
            format_utc(NOW - timedelta(minutes=1)),
        )
        r_auth2 = evaluate_logs(
            [ssh_session("delay-open", t_auth + timedelta(seconds=1), "opened", pid=901, recv_ts=NOW + timedelta(minutes=4))],
            r_auth1.new_state,
            known_logins=known,
            now=NOW + timedelta(minutes=5),
            cursor_end=NOW + timedelta(minutes=5),
        )
        self.assertEqual(r_auth2.classifications, [])
        self.assertEqual(r_auth2.new_state["pendingLogins"], [])
        self.assertTrue(any(s["trusted"] for s in r_auth2.new_state["sessions"]))
        # 発生時刻も受信時刻も保持期間（1 時間）を過ぎたら削除される
        r_auth3 = evaluate_logs(
            [],
            r_auth2.new_state,
            known_logins=known,
            now=NOW + timedelta(hours=1, minutes=10),
            cursor_end=NOW + timedelta(hours=1, minutes=10),
        )
        self.assertEqual(r_auth3.new_state["authEvents"], [])

        # 2. sessions / packages: 30 時間前のセッション終了・パッケージ更新とファイル変更が別バッチで届いても週次になる
        t_sess_start = NOW - timedelta(hours=30)
        t_sess_end = NOW - timedelta(hours=28)
        t_pkg = NOW - timedelta(hours=30)
        r_old1 = evaluate_logs(
            [
                ssh_accepted("old-acc", t_sess_start, pid=902, recv_ts=NOW - timedelta(minutes=1)),
                ssh_session("old-open", t_sess_start, "opened", pid=902, recv_ts=NOW - timedelta(minutes=1)),
                ssh_session("old-close", t_sess_end, "closed", pid=902, recv_ts=NOW - timedelta(minutes=1)),
                package_event("old-pkg", t_pkg, "nginx-common:all", recv_ts=NOW - timedelta(minutes=1)),
            ],
            None,
            known_logins=known,
            now=NOW,
            cursor_end=NOW,
        )
        self.assertEqual(len(r_old1.new_state["sessions"]), 1)
        self.assertEqual(
            r_old1.new_state["sessions"][0]["endedReceivedAt"],
            format_utc(NOW - timedelta(minutes=1)),
        )
        self.assertEqual(len(r_old1.new_state["packages"]), 1)
        self.assertEqual(
            r_old1.new_state["packages"][0]["receivedAt"],
            format_utc(NOW - timedelta(minutes=1)),
        )
        r_old2 = evaluate_logs(
            [
                file_event(
                    "old-file-sess",
                    t_sess_start + timedelta(hours=1),
                    "/etc/nginx/nginx.conf",
                    since=t_sess_start + timedelta(minutes=59),
                    recv_ts=NOW + timedelta(minutes=4),
                ),
                file_event(
                    "old-file-pkg",
                    t_pkg + timedelta(minutes=1),
                    "/etc/nginx/conf.d/site.conf",
                    check="match",
                    package="nginx-common",
                    since=t_pkg,
                    recv_ts=NOW + timedelta(minutes=4),
                ),
            ],
            r_old1.new_state,
            known_logins=known,
            now=NOW + timedelta(minutes=5),
            cursor_end=NOW + timedelta(minutes=5),
        )
        self.assertEqual([c.action for c in r_old2.classifications], ["weekly", "weekly"])
        # 発生時刻も受信時刻も保持期間（24 時間）を過ぎたら削除される
        r_old3 = evaluate_logs(
            [],
            r_old2.new_state,
            known_logins=known,
            now=NOW + timedelta(hours=24, minutes=10),
            cursor_end=NOW + timedelta(hours=24, minutes=10),
        )
        self.assertEqual(r_old3.new_state["sessions"], [])
        self.assertEqual(r_old3.new_state["packages"], [])

        # 3. 検証では receivedAt / endedReceivedAt を必須項目として扱う
        valid_state = r_old1.new_state
        validate_prod_detect_state(valid_state)

        missing_auth_recv = deepcopy(valid_state)
        del missing_auth_recv["authEvents"][0]["receivedAt"]
        with self.assertRaises(ValueError):
            validate_prod_detect_state(missing_auth_recv)

        missing_pkg_recv = deepcopy(valid_state)
        del missing_pkg_recv["packages"][0]["receivedAt"]
        with self.assertRaises(ValueError):
            validate_prod_detect_state(missing_pkg_recv)

        missing_sess_recv = deepcopy(valid_state)
        del missing_sess_recv["sessions"][0]["endedReceivedAt"]
        with self.assertRaises(ValueError):
            validate_prod_detect_state(missing_sess_recv)

        null_ended_recv_on_closed = deepcopy(valid_state)
        null_ended_recv_on_closed["sessions"][0]["endedReceivedAt"] = None
        with self.assertRaises(ValueError):
            validate_prod_detect_state(null_ended_recv_on_closed)

        non_null_ended_recv_on_open = deepcopy(valid_state)
        non_null_ended_recv_on_open["sessions"][0]["endedAt"] = None
        with self.assertRaises(ValueError):
            validate_prod_detect_state(non_null_ended_recv_on_open)

    # 範囲の最後（read_end）まで読めなかった回は、判定待ちのログインとファイルの変更を確定せず次の回へ持ち越す
    def test_範囲の最後まで読めなかった回は判定待ちのログインとファイルの変更を確定せず次の回へ持ち越す(self):
        a = FakeApi()
        t1 = NOW - timedelta(minutes=2)
        a.prod_logs.extend([
            ssh_session("pend-ssh-p3", t1, "opened", pid=811),
            logind_session("pend-ld-p3", t1, "opened", user="other"),
            file_event(
                "pend-wait-p3",
                t1,
                "/etc/nginx/nginx.conf",
                check="match",
                package="nginx-common",
                since=t1 - timedelta(minutes=1),
            ),
            file_event(
                "pend-busy-p3",
                t1,
                "/etc/ssh/sshd_config",
                check="busy",
                since=t1 - timedelta(minutes=1),
            ),
        ])
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.slack_messages), 0)
        self.assertEqual(len(a.state["prodDetect"]["pendingLogins"]), 2)
        self.assertEqual(len(a.state["prodDetect"]["pendingFiles"]), 2)
        cursor_after_run1 = parse_timestamp(a.state["prodDetect"]["cursor"])

        # 2 回目（30 分後）：前半（prev_cursor より少し先）だけ読めて後半で 90 秒締め切りに達する
        a.advance(minutes=30)
        t_partial = cursor_after_run1 + timedelta(minutes=2)
        a.prod_logs.append(ssh_accepted("partial-unreg", t_partial, fingerprint=UNKNOWN_FP))
        run2_calls = 0

        def partial_read_then_deadline(seg_start: datetime, seg_end: datetime, deadline: datetime | None) -> None:
            nonlocal run2_calls
            run2_calls += 1
            if run2_calls == 1:
                raise LogPageLimitError("log_page_limit")
            if run2_calls == 3:
                raise ProdDetectDeadlineError("prod_detect_deadline")

        a.prod_logs_on_call = partial_read_then_deadline
        self.assertEqual(a.run(), 500)
        # 読めた分の未登録ログインだけを通知し、判定待ちは 30 分経過した busy も含めて持ち越す
        self.assertEqual(len(a.slack_messages), 1)
        aid1, rec1 = first_alert(a)
        self.assertEqual(sorted(rec1["keys"]), ["partial-unreg"])
        self.assertEqual(
            sorted(pl["insertId"] for pl in a.state["prodDetect"]["pendingLogins"]),
            ["pend-ld-p3", "pend-ssh-p3"],
        )
        self.assertEqual(
            sorted(pf["insertId"] for pf in a.state["prodDetect"]["pendingFiles"]),
            ["pend-busy-p3", "pend-wait-p3"],
        )
        cursor_after_run2 = parse_timestamp(a.state["prodDetect"]["cursor"])
        self.assertGreater(cursor_after_run2, cursor_after_run1)
        self.assertLess(cursor_after_run2, a.now - timedelta(seconds=15))

        # 3 回目（5 分後）：重なり区間（prev_cursor 以前）だけ読めて次で締め切りに達した場合も持ち越す
        a.close_alert_issue(aid1)
        a.advance(minutes=5)
        run3_calls = 0

        def overlap_only_then_deadline(seg_start: datetime, seg_end: datetime, deadline: datetime | None) -> None:
            nonlocal run3_calls
            run3_calls += 1
            if run3_calls in (1, 2):
                raise LogPageLimitError("log_page_limit")
            if run3_calls == 4:
                raise ProdDetectDeadlineError("prod_detect_deadline")

        a.prod_logs_on_call = overlap_only_then_deadline
        self.assertEqual(a.run(), 500)
        self.assertEqual(len(a.slack_messages), 1)
        self.assertEqual(
            sorted(pl["insertId"] for pl in a.state["prodDetect"]["pendingLogins"]),
            ["pend-ld-p3", "pend-ssh-p3"],
        )
        self.assertEqual(
            sorted(pf["insertId"] for pf in a.state["prodDetect"]["pendingFiles"]),
            ["pend-busy-p3", "pend-wait-p3"],
        )
        self.assertEqual(parse_timestamp(a.state["prodDetect"]["cursor"]), cursor_after_run2)

        # 4 回目（5 分後）：read_end まで読めた回で、遅延した accepted と package は解消し、未照合の logind と busy を確定する
        a.prod_logs_on_call = None
        a.advance(minutes=5)
        a.prod_logs.extend([
            ssh_accepted("pend-acc-p3", t1, pid=811, recv_ts=a.now - timedelta(minutes=1)),
            package_event("pend-pkg-p3", t1 - timedelta(seconds=30), "nginx-common:all", recv_ts=a.now - timedelta(minutes=1)),
        ])
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.slack_messages), 2)
        self.assertEqual(a.state["prodDetect"]["pendingLogins"], [])
        self.assertEqual(a.state["prodDetect"]["pendingFiles"], [])
        all_keys = sorted(k for al in a.state["alerts"].values() for k in al["keys"])
        self.assertEqual(all_keys, ["partial-unreg", "pend-busy-p3", "pend-ld-p3"])

    # ログの欠けの Slack 送信が失敗したまま 30 分たっても、通知を送り終えるまで復旧扱いにしない
    def test_ログの欠けのSlack送信が失敗したまま30分たっても通知を送り終えるまで復旧扱いにしない(self):
        a = FakeApi()
        a.prod_logs.append(heartbeat_event("hb-loss-retry-1", NOW - timedelta(minutes=1), lost=2))
        a.slack_error = RuntimeError("slack_down")
        self.assertEqual(a.run(), 500)
        self.assertEqual((len(a.slack_messages), len(a.issues)), (0, 1))
        self.assertIsNone(a.state["logLoss"]["notifiedAt"])

        # 30 分後に Slack が復旧し正常ハートビートが届いた回：まず欠け通知を送り、まだ復旧扱いにしない
        a.slack_error = None
        a.advance(minutes=30)
        a.prod_logs.append(heartbeat_event("hb-clean-retry-1", a.now - timedelta(minutes=1)))
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.slack_messages), 1)
        self.assertIn("journal から消えた: 2 件", a.slack_messages[0][1])
        self.assertIn("logLoss", a.state)
        self.assertIsNotNone(a.state["logLoss"]["notifiedAt"])
        self.assertEqual(a.issues[0]["comments"], [])

        # 次の回の正常ハートビートで初めて復旧完了になり、Issue に追記される
        a.advance(minutes=5)
        a.prod_logs.append(heartbeat_event("hb-clean-retry-2", a.now - timedelta(minutes=1)))
        self.assertEqual(a.run(), 200)
        self.assertEqual(len(a.slack_messages), 1)
        self.assertNotIn("logLoss", a.state)
        self.assertEqual(len(a.issues[0]["comments"]), 1)
        self.assertIn("30 分間", a.issues[0]["comments"][0])

    # 途中までしか読めなかった回は、ログの欠けを復旧扱いにせず、進んだ位置は保存する
    def test_途中までしか読めなかった回はログの欠けを復旧扱いにせず進んだ位置を保存する(self):
        a = FakeApi()
        a.prod_logs.append(heartbeat_event("hb-part-loss", NOW - timedelta(minutes=1), lost=2))
        self.assertEqual(a.run(), 200)
        self.assertIsNotNone(a.state["logLoss"]["notifiedAt"])
        cursor_before = parse_timestamp(a.state["prodDetect"]["cursor"])

        a.advance(minutes=35)
        a.prod_logs.append(heartbeat_event("hb-part-clean", cursor_before + timedelta(minutes=2)))
        calls = 0

        def half_then_deadline(seg_start: datetime, seg_end: datetime, deadline: datetime | None) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise LogPageLimitError("log_page_limit")
            if calls == 3:
                raise ProdDetectDeadlineError("prod_detect_deadline")

        a.prod_logs_on_call = half_then_deadline
        self.assertEqual(a.run(), 500)
        self.assertIn("logLoss", a.state)
        self.assertGreater(parse_timestamp(a.state["prodDetect"]["cursor"]), cursor_before)

        # 残りに欠けがあれば続いているものとして扱い、通知を増やさない
        a.prod_logs_on_call = None
        a.prod_logs.append(heartbeat_event("hb-part-loss-2", a.now - timedelta(minutes=5), lost=1))
        a.advance(minutes=5)
        self.assertEqual(a.run(), 200)
        self.assertIn("logLoss", a.state)
        self.assertEqual((len(a.slack_messages), a.issues[0]["comments"]), (1, []))


def _load_main_module():
    try:
        import main as ops_main
        return ops_main
    except ModuleNotFoundError:
        pass

    stub_names = (
        "functions_framework",
        "google",
        "google.api_core",
        "google.api_core.exceptions",
        "google.auth",
        "google.auth.transport",
        "google.auth.transport.requests",
        "google.cloud",
        "google.cloud.storage",
        "google.cloud.storage.retry",
        "requests",
    )
    saved = {name: sys.modules.get(name) for name in stub_names}
    try:
        def make_mod(name: str, **attrs):
            mod = types.ModuleType(name)
            for k, v in attrs.items():
                setattr(mod, k, v)
            return mod

        class _Retry:
            def with_timeout(self, _timeout):
                return self

        class _NotFound(Exception):
            pass

        class _PreconditionFailed(Exception):
            pass

        class _RequestException(Exception):
            pass

        class _HTTPError(_RequestException):
            def __init__(self, *args, response=None):
                super().__init__(*args)
                self.response = response

        class _ConnectionError(_RequestException):
            pass

        class _Timeout(_RequestException):
            pass

        ff = make_mod("functions_framework", http=lambda fn: fn)
        g_exc = make_mod(
            "google.api_core.exceptions",
            NotFound=_NotFound,
            PreconditionFailed=_PreconditionFailed,
        )
        g_api_core = make_mod("google.api_core", exceptions=g_exc)
        g_auth_req = make_mod("google.auth.transport.requests", AuthorizedSession=object)
        g_auth_tr = make_mod("google.auth.transport", requests=g_auth_req)
        g_auth = make_mod("google.auth", default=lambda **kw: (None, None), transport=g_auth_tr)
        g_retry = make_mod("google.cloud.storage.retry", DEFAULT_RETRY=_Retry())
        g_storage = make_mod("google.cloud.storage", Client=object, retry=g_retry)
        g_cloud = make_mod("google.cloud", storage=g_storage)
        google_mod = make_mod("google", api_core=g_api_core, auth=g_auth, cloud=g_cloud)
        req_mod = make_mod(
            "requests",
            RequestException=_RequestException,
            HTTPError=_HTTPError,
            ConnectionError=_ConnectionError,
            Timeout=_Timeout,
            request=lambda *a, **kw: None,
            get=lambda *a, **kw: None,
            post=lambda *a, **kw: None,
        )

        stubs = {
            "functions_framework": ff,
            "google": google_mod,
            "google.api_core": g_api_core,
            "google.api_core.exceptions": g_exc,
            "google.auth": g_auth,
            "google.auth.transport": g_auth_tr,
            "google.auth.transport.requests": g_auth_req,
            "google.cloud": g_cloud,
            "google.cloud.storage": g_storage,
            "google.cloud.storage.retry": g_retry,
            "requests": req_mod,
        }
        for name, mod in stubs.items():
            sys.modules[name] = mod

        main_path = Path(__file__).with_name("main.py")
        spec = importlib.util.spec_from_file_location("_ops_watch_main_test", main_path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        for name, prev in saved.items():
            if prev is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = prev


class ProdDetectApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ops_main = _load_main_module()

    def _make_api(self, current: list[datetime], sleeps: list[float]):
        cfg = parse_env(ENV)
        return self.ops_main.Api(
            cfg,
            now=lambda: current[0],
            sleeper=sleeps.append,
        )

    # 締め切りを過ぎたら、各ページ・各再試行・認証なしの読み直しの前に新しい要求を送らず例外にする
    def test_締め切りを過ぎたらページ取得や再試行や認証なしの読み直しを送らず例外にする(self):
        req_mod = self.ops_main.requests
        deadline = NOW + timedelta(seconds=90)

        # 1. list_prod_logs: 1 ページ目の応答で締め切りを過ぎたら 2 ページ目を送らない
        current = [NOW]
        sleeps: list[float] = []
        api = self._make_api(current, sleeps)
        gcp_calls = 0

        def gcp_next_page(*args, **kwargs):
            nonlocal gcp_calls
            gcp_calls += 1
            current[0] += timedelta(seconds=95)
            return SimpleNamespace(
                status_code=200,
                json=lambda: {"entries": [{"insertId": "e1"}], "nextPageToken": "p2"},
            )

        api.session = SimpleNamespace(request=gcp_next_page)
        with self.assertRaises(ProdDetectDeadlineError):
            api.list_prod_logs("filter", deadline=deadline)
        self.assertEqual(gcp_calls, 1)

        # 2. list_prod_logs: 1 回目のタイムアウトで締め切りを過ぎたら再試行も sleep もせず例外にする
        current = [NOW]
        sleeps = []
        api = self._make_api(current, sleeps)
        gcp_calls = 0

        def gcp_timeout(*args, **kwargs):
            nonlocal gcp_calls
            gcp_calls += 1
            current[0] += timedelta(seconds=95)
            raise req_mod.Timeout("slow")

        api.session = SimpleNamespace(request=gcp_timeout)
        with self.assertRaises(ProdDetectDeadlineError):
            api.list_prod_logs("filter", deadline=deadline)
        self.assertEqual((gcp_calls, sleeps), (1, []))

        # 3. _github_release_get: 1 回目のタイムアウトで締め切りを過ぎたら再試行しない
        current = [NOW]
        sleeps = []
        api = self._make_api(current, sleeps)
        gh_calls = 0

        def gh_timeout(*args, **kwargs):
            nonlocal gh_calls
            gh_calls += 1
            current[0] += timedelta(seconds=95)
            raise req_mod.Timeout("slow")

        with mock.patch.object(req_mod, "request", side_effect=gh_timeout):
            with self.assertRaises(ProdDetectDeadlineError):
                api.list_release_workflow_runs(RELEASE_REPO, COMMIT_SHA, "tok", deadline=deadline)
        self.assertEqual((gh_calls, sleeps), (1, []))

        # 4. _github_release_get: 403 の後に締め切りを過ぎていれば認証なしの読み直しを送らない
        current = [NOW]
        sleeps = []
        api = self._make_api(current, sleeps)
        gh_calls = 0

        def gh_403(*args, **kwargs):
            nonlocal gh_calls
            gh_calls += 1
            current[0] += timedelta(seconds=95)
            return SimpleNamespace(status_code=403, json=lambda: {})

        with mock.patch.object(req_mod, "request", side_effect=gh_403):
            with self.assertRaises(ProdDetectDeadlineError):
                api.list_release_workflow_runs(RELEASE_REPO, COMMIT_SHA, "tok", deadline=deadline)
        self.assertEqual(gh_calls, 1)

    # requests.Timeout の再試行は検知の呼び出しだけにし、既存 API 呼び出しは ConnectionError だけ再試行する
    def test_Timeoutの再試行は検知の呼び出しだけに行い既存のAPI呼び出しは再試行しない(self):
        req_mod = self.ops_main.requests

        # 1. 既存の GCP 呼び出し（get_vm）: Timeout は再試行しない、ConnectionError は再試行する
        current = [NOW]
        sleeps: list[float] = []
        api = self._make_api(current, sleeps)
        calls = 0

        def gcp_only_timeout(*args, **kwargs):
            nonlocal calls
            calls += 1
            raise req_mod.Timeout("timeout")

        api.session = SimpleNamespace(request=gcp_only_timeout)
        with self.assertRaises(req_mod.Timeout):
            api.get_vm()
        self.assertEqual((calls, sleeps), (1, []))

        calls = 0
        sleeps = []
        api = self._make_api(current, sleeps)

        def gcp_conn_then_ok(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise req_mod.ConnectionError("reset")
            return SimpleNamespace(status_code=200, json=lambda: {"id": "1", "status": "RUNNING"})

        api.session = SimpleNamespace(request=gcp_conn_then_ok)
        self.assertEqual(api.get_vm()["status"], "RUNNING")
        self.assertEqual(calls, 2)

        # 2. 検知の GCP 呼び出し（list_prod_logs）: Timeout は 2 回まで再試行する
        calls = 0
        sleeps = []
        api = self._make_api(current, sleeps)

        def gcp_timeout_then_ok(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise req_mod.Timeout("timeout")
            return SimpleNamespace(status_code=200, json=lambda: {"entries": []})

        api.session = SimpleNamespace(request=gcp_timeout_then_ok)
        self.assertEqual(api.list_prod_logs("filter"), [])
        self.assertEqual(calls, 2)

        # 3. 既存の GitHub 呼び出し（check_github_token）: Timeout は再試行しない、ConnectionError は再試行する
        calls = 0
        sleeps = []
        api = self._make_api(current, sleeps)

        def gh_only_timeout(*args, **kwargs):
            nonlocal calls
            calls += 1
            raise req_mod.Timeout("timeout")

        with mock.patch.object(req_mod, "request", side_effect=gh_only_timeout):
            with self.assertRaises(req_mod.Timeout):
                api.check_github_token("tok")
        self.assertEqual((calls, sleeps), (1, []))

        calls = 0
        sleeps = []
        api = self._make_api(current, sleeps)

        def gh_conn_then_ok(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise req_mod.ConnectionError("reset")
            return SimpleNamespace(status_code=200, headers={}, json=lambda: [])

        with mock.patch.object(req_mod, "request", side_effect=gh_conn_then_ok):
            self.assertIsNone(api.check_github_token("tok"))
        self.assertEqual(calls, 2)

        # 4. 検知の GitHub 呼び出し（list_release_workflow_runs）: Timeout は 2 回まで再試行する
        calls = 0
        sleeps = []
        api = self._make_api(current, sleeps)

        def gh_timeout_then_ok(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise req_mod.Timeout("timeout")
            return SimpleNamespace(status_code=200, json=lambda: {"total_count": 0, "workflow_runs": []})

        with mock.patch.object(req_mod, "request", side_effect=gh_timeout_then_ok):
            resp = api.list_release_workflow_runs(RELEASE_REPO, COMMIT_SHA, "tok")
        self.assertEqual(resp["total_count"], 0)
        self.assertEqual(calls, 2)


if __name__ == "__main__":
    unittest.main()
