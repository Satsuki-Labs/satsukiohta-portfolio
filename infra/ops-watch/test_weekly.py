"""外部サービスを使わず、週次レポート、record モード、history、Issue クローズの動作を確かめる。"""

from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import json
from types import SimpleNamespace
import unittest
from unittest import mock

from account_detect import prepare_account_detect_for_mode_switch, validate_tokens_state
from alerts import Finding
from decide import StateConflictError, handle_request, parse_env, parse_notify, validate_state
from issues import (
    JST,
    ensure_issue_record,
    format_utc,
    issue_title,
    parse_timestamp,
    validate_history,
)
import main
import prod_detect
import weekly

EGRESS_SA = "egress-guard@example-admin.iam.gserviceaccount.com"
ADMIN_SA = "ops-watch@example-admin.iam.gserviceaccount.com"
BILLING_SA = "billing-guard@example-admin.iam.gserviceaccount.com"
FP_KNOWN = "SHA256:" + "A" * 43
IP_KNOWN = "10.0.0.10"

BASE_ENV = {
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
    "AUTO_STOP": "false",
    "TEST_ALERT": "",
    "PROD_DETECT": "false",
    "KNOWN_LOGINS": "[]",
    "RELEASE_REPO": "example-org/example-site",
    "DEPLOY_APPROVER_ID": "",
    "WEEKLY_REPORT": "true",
    "MANUAL_EXPIRIES": "[]",
}

ACCOUNT_DETECT_JSON = json.dumps({
    "services": ["gcp", "github", "cloudflare", "tailscale"],
    "projectNumbers": ["111111111111", "222222222222"],
    "guardAccounts": {
        "billing-guard": BILLING_SA,
        "egress-guard": EGRESS_SA,
        "ops-watch": ADMIN_SA,
    },
    "guardRoles": {"projects/example-prod/roles/stopVm": "egress-guard"},
    "publicRepo": "example-org/example-site",
    "privateRepos": ["example-org/example-ops"],
    "cloudflareAccountId": "0123456789abcdef0123456789abcdef",
    "tailscaleClientId": "ts-client-id",
    "tailscaleAudience": "api://tailscale-example",
})

FULL_DETECT_ENV = BASE_ENV | {
    "PROD_DETECT": "true",
    "KNOWN_LOGINS": json.dumps([{"fingerprint": FP_KNOWN, "addresses": [IP_KNOWN]}]),
    "DEPLOY_APPROVER_ID": "12345",
    "ACCOUNT_DETECT": ACCOUNT_DETECT_JSON,
    "KNOWN_PRINCIPALS": json.dumps(["owner@example.invalid"]),
}


def make_http_error(status_code: int, message: str = "http_error") -> Exception:
    exc = RuntimeError(message)
    exc.response = SimpleNamespace(status_code=status_code)
    return exc


def jst_dt(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=JST).astimezone(timezone.utc)


def make_daily_entry(
    date_str: str,
    recv_ts: datetime,
    *,
    health_lines: list[str] | None = None,
    cert_lines: list[str] | None = None,
    mem_mib: int = 412,
    mem_at: str | None = None,
    disk_pct: int = 38,
) -> dict:
    payload: dict = {
        "date": date_str,
        "disk_used_percent": disk_pct,
        "mem_available_min_mib": mem_mib,
    }
    if mem_at is not None:
        payload["mem_available_min_at"] = mem_at
    if health_lines is not None:
        payload["health"] = {
            "ok": sum(1 for l in health_lines if l.startswith("[OK]")),
            "warn": sum(1 for l in health_lines if l.startswith("[要確認]")),
            "ng": sum(1 for l in health_lines if l.startswith("[NG]")),
            "lines": health_lines,
        }
    if cert_lines is not None:
        payload["cert_check"] = {
            "ok": sum(1 for l in cert_lines if l.startswith("[OK]")),
            "warn": sum(1 for l in cert_lines if l.startswith("[要確認]")),
            "ng": sum(1 for l in cert_lines if l.startswith("[NG]")),
            "lines": cert_lines,
        }
    return {
        "logName": "projects/example-prod/logs/portfolio-daily",
        "receiveTimestamp": format_utc(recv_ts),
        "timestamp": format_utc(recv_ts),
        "jsonPayload": payload,
    }


def make_guard_run_entry(ts: datetime, service: str = "ops-watch", text: str = "site=ok vm=RUNNING failures=0 action=ok", insert_id: str = "") -> dict:
    return {
        "logName": "projects/example-admin/logs/run.googleapis.com%2Fstdout",
        "timestamp": format_utc(ts),
        "insertId": insert_id or f"{service}-{ts.timestamp()}",
        "resource": {"type": "cloud_run_revision", "labels": {"service_name": service}},
        "textPayload": text,
    }


class FakeWeeklyApi:
    def __init__(self, *, now: datetime):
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
        self.write_conflict = False

        self.weekly_state: dict = {}
        self.weekly_generation = 0
        self.weekly_read_calls = 0
        self.weekly_write_calls = 0
        self.weekly_read_error: Exception | None = None
        self.weekly_write_error: Exception | None = None
        self.weekly_write_conflict = False

        self.egress_state: dict | None = None
        self.month_state: dict | None = None
        self.month_state_error: Exception | None = None
        self.heartbeat_log_present = True

        self.config: dict = {
            "slack_webhook_url": "https://example.invalid/slack",
            "healthcheck_url": "https://example.invalid/hc",
            "github_token": "tok_example_value",
        }
        self.config_error: Exception | None = None

        self.reset_calls = 0
        self.stop_calls = 0
        self.slack_messages: list[tuple[datetime, str, list | None]] = []
        self.slack_error: Exception | None = None
        self.weekly_slack_messages: list[tuple[datetime, str, list | None]] = []
        self.weekly_slack_results: list[str] = []
        self.pings = 0

        self.issues: list[dict] = []
        self.issue_comments: list[tuple[int, str]] = []
        self.closed_issues: list[int] = []
        self.open_issues_error: Exception | None = None
        self.get_issue_error: Exception | None = None
        self.comment_error: Exception | None = None
        self.close_error: Exception | None = None
        self.github_token_expiration: str | None = None

        self.log_pages_handler = None
        self.audit_logs: list[dict] = []
        self.cloudflare_logs: list[dict] = []
        self.tailscale_logs: list[dict] = []
        self.account_log_error: Exception | None = None
        self.healthchecks_list: list[dict] = []
        self.healthcheck_flips: dict[str, list[dict]] = {}
        self.pulls_pages: list[list[dict]] = [[]]
        self.logs: list[str] = []

        self.stop_audit_logs: list[dict] = []
        self.recent_audit_logs: list[dict] = []
        self.ram_used: int | None = 512 * 1024**2
        self.ram_size: int | None = 1024 * 1024**2
        self.sent_bytes_60m: int = 10 * 1024**2
        self.prod_logs: list[dict] = []
        self.github_settings_data: dict = {}
        self.cloudflare_token_expires: str | None = None

    def advance(self, **kwargs) -> None:
        self.now += timedelta(**kwargs)

    def run(self, env: dict | None = None, detectors=()) -> int:
        return handle_request(
            BASE_ENV if env is None else env,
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
        return {"id": self.vm_id, "status": self.vm_status, "lastStartTimestamp": format_utc(self.started)}

    def get_vm_weekly(self, *, deadline=None) -> dict:
        return self.get_vm()

    def reset_vm(self) -> None:
        self.reset_calls += 1

    def stop_vm(self) -> None:
        self.stop_calls += 1

    def read_config(self) -> dict:
        if self.config_error is not None:
            raise self.config_error
        return deepcopy(self.config)

    def read_state(self) -> tuple[dict, int]:
        return deepcopy(self.state), self.generation

    def write_state(self, state: dict, generation: int) -> int:
        if self.write_conflict or generation != self.generation:
            raise StateConflictError
        self.write_count += 1
        self.generation += 1
        self.state = deepcopy(state)
        return self.generation

    def read_weekly_state(self, *, deadline=None) -> tuple[dict, int]:
        self.weekly_read_calls += 1
        if self.weekly_read_error is not None:
            raise self.weekly_read_error
        return deepcopy(self.weekly_state), self.weekly_generation

    def write_weekly_state(self, state: dict, generation: int, *, deadline=None) -> int:
        if self.weekly_write_error is not None:
            raise self.weekly_write_error
        if self.weekly_write_conflict or generation != self.weekly_generation:
            raise StateConflictError
        self.weekly_write_calls += 1
        self.weekly_generation += 1
        self.weekly_state = deepcopy(state)
        return self.weekly_generation

    def read_egress_state(self) -> dict | None:
        return deepcopy(self.egress_state)

    def read_month_state(self) -> dict | None:
        return deepcopy(self.month_state)

    def read_month_state_weekly(self, *, deadline=None) -> dict | None:
        if self.month_state_error is not None:
            raise self.month_state_error
        return deepcopy(self.month_state)

    def has_heartbeat_log(self, filter_expr: str, start: datetime) -> bool:
        return self.heartbeat_log_present

    def list_stop_audit_logs(self, instance_id: str, start: datetime) -> list[dict]:
        return deepcopy(self.stop_audit_logs)

    def list_recent_audit_logs(self, instance_id: str, start: datetime) -> list[dict]:
        return deepcopy(self.recent_audit_logs)

    def read_memory_metrics(self, instance_id: str, start: datetime, end: datetime):
        return self.ram_used, self.ram_size

    def read_sent_bytes(self, instance_id: str, start: datetime, end: datetime) -> int:
        return self.sent_bytes_60m

    def list_prod_logs(self, filter_expr: str, *, page_size=1000, max_pages=10, deadline=None) -> list[dict]:
        return deepcopy(self.prod_logs)

    def list_log_page_weekly(self, resource_name: str, filter_expr: str, *, page_size=1000, page_token=None, order_by="timestamp asc", deadline=None):
        if self.log_pages_handler is not None:
            return self.log_pages_handler(resource_name, filter_expr, page_token)
        return [], None

    def list_account_audit_logs(self, resource_name: str, start: datetime, end: datetime, *, max_pages=20, deadline=None):
        if self.account_log_error is not None:
            raise self.account_log_error
        return deepcopy(self.audit_logs)

    def list_cloudflare_audit_logs(self, account_id: str, token: str, start: datetime, end: datetime, *, max_pages=20, deadline=None):
        if self.account_log_error is not None:
            raise self.account_log_error
        return deepcopy(self.cloudflare_logs)

    def verify_cloudflare_token(self, token: str, *, deadline=None) -> str | None:
        return self.cloudflare_token_expires

    def list_tailscale_config_logs(self, client_id: str, audience: str, start: datetime, end: datetime, *, deadline=None):
        if self.account_log_error is not None:
            raise self.account_log_error
        return deepcopy(self.tailscale_logs)

    def github_settings_get(self, path: str, token: str, *, params=None, paginate=False, list_key=None, max_pages=5, deadline=None):
        if path in self.github_settings_data:
            return deepcopy(self.github_settings_data[path]), self.github_token_expiration
        if path.endswith("/environments"):
            return {"environments": []}, self.github_token_expiration
        if path.endswith("/branches/main"):
            return {"protected": True}, self.github_token_expiration
        return [], self.github_token_expiration

    def list_healthchecks(self, api_key: str, *, deadline=None):
        return deepcopy(self.healthchecks_list)

    def list_healthcheck_flips(self, api_key: str, unique_key: str, start: datetime, end: datetime, *, deadline=None):
        return deepcopy(self.healthcheck_flips.get(unique_key, []))

    def list_closed_pulls_page(self, repo: str, *, page=1, per_page=100, token=None, deadline=None):
        if page - 1 < len(self.pulls_pages):
            return deepcopy(self.pulls_pages[page - 1])
        return []

    def list_open_issues_page(self, token: str, *, page=1, per_page=100, deadline=None):
        if self.open_issues_error is not None:
            raise self.open_issues_error
        if page == 1:
            return [deepcopy(i) for i in self.issues if i.get("state", "open") == "open"]
        return []

    def get_issue_weekly(self, token: str, number: int, *, deadline=None):
        if self.get_issue_error is not None:
            raise self.get_issue_error
        for item in self.issues:
            if item["number"] == number:
                return deepcopy(item)
        return {"number": number, "state": "closed"}

    def create_comment_weekly(self, token: str, number: int, body: str, *, deadline=None):
        if self.comment_error is not None:
            raise self.comment_error
        self.issue_comments.append((number, body))

    def close_issue_weekly(self, token: str, number: int, *, deadline=None):
        if self.close_error is not None:
            raise self.close_error
        self.closed_issues.append(number)
        for item in self.issues:
            if item["number"] == number:
                item["state"] = "closed"

    def get_issue(self, token: str, number: int) -> dict:
        for item in self.issues:
            if item["number"] == number:
                return {
                    "number": item["number"],
                    "state": item.get("state", "open"),
                    "state_reason": item.get("state_reason"),
                }
        raise make_http_error(404)

    def list_closed_issues(self, token: str, since: datetime) -> tuple[list[dict], bool]:
        closed = [
            {
                "number": item["number"],
                "state": "closed",
                "state_reason": item.get("state_reason"),
            }
            for item in self.issues
            if item.get("state") == "closed"
        ]
        return closed, False

    def find_issue(self, token: str, marker_tag: str, *, timeout=None, retry: bool = True) -> int | None:
        for item in self.issues:
            if marker_tag in (item.get("body") or ""):
                return item["number"]
        return None

    def create_issue(self, token: str, title: str, body: str, *, timeout=None) -> dict:
        num = len(self.issues) + 1
        self.issues.append({
            "number": num,
            "title": title,
            "body": body,
            "state": "open",
            "state_reason": None,
        })
        return {"number": num}

    def create_comment(self, token: str, number: int, body: str) -> None:
        self.issue_comments.append((number, body))

    def close_issue(self, token: str, number: int) -> None:
        self.closed_issues.append(number)
        for item in self.issues:
            if item["number"] == number:
                item["state"] = "closed"

    def check_github_token(self, token: str) -> str | None:
        return self.github_token_expiration

    def slack(self, url: str, text: str, blocks=None) -> None:
        if self.slack_error is not None:
            raise self.slack_error
        self.slack_messages.append((self.now, text, blocks))

    def slack_weekly(self, url: str, text: str, blocks=None, *, deadline=None) -> str:
        res = self.weekly_slack_results.pop(0) if self.weekly_slack_results else "ok"
        if res == "ok":
            self.weekly_slack_messages.append((self.now, text, blocks))
        return res

    def ping(self, url: str) -> None:
        self.pings += 1


def outage_history(start: datetime, *, minutes: int, cause: str = "outage") -> dict:
    return {
        "k": "outage",
        "at": format_utc(start),
        "end": format_utc(start + timedelta(minutes=minutes)),
        "reset": False,
        "cause": cause,
    }


def _make_counted_week(monday: date, *, daily_summary=None, failed_sources=None, prod_counts=None, guard_gap=300, has_hb=True, enabled=None) -> dict:
    failed_set = set(failed_sources or [])
    en = enabled or ["prod_status", "guard_log", "pulls"]
    days: dict[str, dict] = {}
    for i in range(7):
        d = monday + timedelta(days=i)
        d_str = d.isoformat()
        rec: dict = {"_enabled": list(en), "_recordEligible": True}
        for src in en:
            if src in failed_set:
                rec[src] = {
                    "status": "failed",
                    "firstFailedAt": format_utc(jst_dt(d.year, d.month, d.day, 6)),
                    "retryAt": None,
                }
            elif src == "prod_status":
                rec[src] = {
                    "status": "counted",
                    "counts": {
                        "daily": deepcopy(daily_summary) if daily_summary else None,
                        "serviceEvents": {"failed": 0, "start_failed": 0, "oom": 0},
                        "backupFailed": 0,
                        "hasHeartbeat": has_hb,
                    },
                }
            elif src == "guard_log":
                start_utc, end_utc = weekly.day_bounds_utc(d_str)
                rec[src] = {
                    "status": "counted",
                    "counts": {
                        "cutCount": 0,
                        "firstRunAt": format_utc(start_utc + timedelta(minutes=2)),
                        "lastRunAt": format_utc(end_utc - timedelta(minutes=2)),
                        "maxGapSeconds": guard_gap,
                    },
                }
            elif src == "pulls":
                rec[src] = {"status": "counted", "counts": {"merged": 0}}
            elif src == "prod":
                rec[src] = {
                    "status": "counted",
                    "counts": prod_counts or {
                        "logins": 0,
                        "lastLoginAt": None,
                        "fileChanges": {},
                        "approvedDeploys": 0,
                        "deployResults": {},
                    },
                }
            else:
                rec[src] = {"status": "counted", "counts": {"weekly": 0}}
        days[d_str] = rec
    return days


class WeeklyConfigTest(unittest.TestCase):
    def setUp(self):
        weekly.clear_next_action_cache()

    def test_WEEKLY_REPORTとMANUAL_EXPIRIESの検証(self):
        cfg = parse_env(BASE_ENV)
        self.assertTrue(cfg.weekly_report)
        self.assertEqual(cfg.manual_expiries, ())

        with self.assertRaises(ValueError):
            parse_env(BASE_ENV | {"WEEKLY_REPORT": "yes"})
        with self.assertRaises(ValueError):
            parse_env(BASE_ENV | {"MANUAL_EXPIRIES": '[{"name": "bad", "date": "2027-02-30"}]'})
        with self.assertRaises(ValueError):
            parse_env(BASE_ENV | {"MANUAL_EXPIRIES": '[{"name": " lead", "date": "2027-03-01"}]'})
        with self.assertRaises(ValueError):
            parse_env(BASE_ENV | {"MANUAL_EXPIRIES": json.dumps([{"name": "a" * 61, "date": "2027-03-01"}])})
        with self.assertRaises(ValueError):
            parse_env(BASE_ENV | {"MANUAL_EXPIRIES": json.dumps([{"name": "a\nb", "date": "2027-03-01"}])})

        parsed = parse_env(BASE_ENV | {"MANUAL_EXPIRIES": json.dumps([{"name": "受け渡し URL", "date": "2027-12-24"}])})
        self.assertEqual(parsed.manual_expiries, (("受け渡し URL", "2027-12-24"),))

        notify = parse_notify({
            "slack_webhook_url": "https://example.invalid/slack",
            "healthcheck_url": "https://example.invalid/hc",
            "github_token": "ghp_example",
            "healthchecks_api_key": "  hc_ro_key  ",
        })
        self.assertEqual(notify["healthchecks_api_key"], "hc_ro_key")

    def test_WEEKLY_REPORTがfalseのときは何も読み書きしない(self):
        now = jst_dt(2026, 12, 28, 8, 0)
        api = FakeWeeklyApi(now=now)
        env = BASE_ENV | {"WEEKLY_REPORT": "false"}
        self.assertEqual(api.run(env), 200)
        self.assertEqual(api.weekly_read_calls, 0)
        self.assertEqual(api.weekly_write_calls, 0)
        self.assertEqual(api.weekly_slack_messages, [])
        self.assertEqual(api.pings, 1)


class WeeklyReportContentTest(unittest.TestCase):
    def setUp(self):
        weekly.clear_next_action_cache()

    def test_何もない週_いろいろあった週_VM停止中_読めない週を正しく区別する(self):
        mon = date(2026, 12, 21)
        prev_mon = mon - timedelta(days=7)
        now = jst_dt(2026, 12, 28, 8, 0)
        cfg = parse_env(BASE_ENV)
        daily_ok = {
            "date": "2026-12-27",
            "health": {"ok": 13, "warn": 1, "ng": 0, "lines": [{"level": "要確認", "name": "入っていない更新", "count": 3}]},
            "cert_check": {"ok": 3, "warn": 0, "ng": 0, "lines": [{"level": "OK", "name": "Origin CA の証明書", "days": 90}]},
            "mem_available_min_mib": 412,
            "disk_used_percent": 38,
        }

        # 何もない週（closed_review があっても短い形になる）
        ws_quiet = weekly.empty_weekly_state(jst_dt(2026, 12, 1))
        ws_quiet["days"] = _make_counted_week(prev_mon, daily_summary=daily_ok) | _make_counted_week(mon, daily_summary=daily_ok)
        line, blocks, cands, keep = weekly.build_weekly_report(
            cfg=cfg,
            weekly_state=ws_quiet,
            ops_state={
                "history": [
                    {
                        "k": "closed_review",
                        "at": format_utc(jst_dt(2026, 12, 24, 15, 30)),
                        "cat": [7],
                    }
                ]
            },
            monday=mon,
            enabled_sources=["prod_status", "guard_log", "pulls"],
            open_issues=[],
            monday_daily=None,
            new_thresholds=[],
            now=now,
        )
        full_text = "\n".join(b["text"]["text"] for b in blocks)
        self.assertIn("対応は不要です", line)
        self.assertIn("今週の記録", full_text)
        self.assertIn("調査を終えてクローズした通知: 1 件（12/24 15:30 アカウント）", full_text)
        self.assertIn("7 日分すべて届いています", full_text)
        self.assertEqual(cands, [])
        self.assertEqual(keep, [])

        # 読めないソースがある週（0 件と区別）
        ws_partial = weekly.empty_weekly_state(jst_dt(2026, 12, 1))
        ws_partial["days"] = _make_counted_week(mon, daily_summary=None, failed_sources=["pulls"], has_hb=False)
        line2, blocks2, _, _ = weekly.build_weekly_report(
            cfg=cfg,
            weekly_state=ws_partial,
            ops_state={"history": []},
            monday=mon,
            enabled_sources=["prod_status", "guard_log", "pulls"],
            open_issues=None,
            monday_daily=None,
            new_thresholds=[],
            now=now,
        )
        text2 = "\n".join(b["text"]["text"] for b in blocks2)
        self.assertIn("わかっている範囲では、対応は不要です", line2)
        self.assertIn("確認できませんでした", text2)
        self.assertIn("VM のログが届いていない日", text2)

        # いろいろあった週
        ws_busy = weekly.empty_weekly_state(jst_dt(2026, 12, 1))
        ws_busy["days"] = _make_counted_week(
            mon,
            daily_summary={
                "date": "2026-12-27",
                "health": {"ok": 12, "warn": 0, "ng": 1, "lines": [{"level": "NG", "name": "訪問者数"}]},
                "cert_check": {"ok": 2, "warn": 1, "ng": 0, "lines": [{"level": "要確認", "name": "Origin CA の証明書", "days": 10}]},
                "mem_available_min_mib": 288,
                "disk_used_percent": 41,
            },
        )
        ops_busy = {
            "history": [
                {
                    "k": "outage",
                    "at": format_utc(jst_dt(2026, 12, 22, 10, 0)),
                    "end": format_utc(jst_dt(2026, 12, 22, 10, 20)),
                    "reset": True,
                    "cause": "outage",
                },
                {
                    "k": "ack",
                    "at": format_utc(jst_dt(2026, 12, 23, 21, 14)),
                    "cat": [2],
                },
                {
                    "k": "closed_review",
                    "at": format_utc(jst_dt(2026, 12, 24, 9, 5)),
                    "cat": [1],
                },
                {
                    "k": "issue_deleted",
                    "at": format_utc(jst_dt(2026, 12, 25, 8, 0)),
                    "cat": [1],
                },
            ],
            "tokenExpiresAt": format_utc(now + timedelta(days=5)),
        }
        open_issues = [
            {"number": 41, "state": "open", "created_at": format_utc(jst_dt(2026, 12, 23)), "body": "<!-- ops-watch-marker: ops-watch:intrusion-abcd1234:2026-12-23T00:00:00Z -->"},
            {"number": 42, "state": "open", "created_at": format_utc(jst_dt(2026, 12, 23)), "body": "<!-- ops-watch-marker: ops-watch:simulate:intrusion-simu1234:2026-12-23T00:00:00Z -->"},
            {"number": 43, "state": "open", "created_at": format_utc(jst_dt(2026, 12, 23)), "body": "<!-- ops-watch-marker: ops-watch:record:intrusion-reco1234:2026-12-23T00:00:00Z -->"},
            {"number": 44, "state": "open", "created_at": format_utc(jst_dt(2026, 12, 23)), "body": "no marker"},
        ]
        line3, blocks3, _, _ = weekly.build_weekly_report(
            cfg=cfg,
            weekly_state=ws_busy,
            ops_state=ops_busy,
            monday=mon,
            enabled_sources=["prod_status", "guard_log", "pulls"],
            open_issues=open_issues,
            monday_daily=None,
            new_thresholds=["0.8"],
            now=now,
        )
        text3 = "\n".join(b["text"]["text"] for b in blocks3)
        self.assertIn("対応が 5 件あります", line3)
        self.assertIn("返事の前に Issue が削除された通知: 1 件（12/25 08:00 本番環境）", text3)
        self.assertIn("#41", text3)
        self.assertNotIn("#42", text3)
        self.assertIn("記録だけ 1 件", text3)
        self.assertIn("そのほか 1 件", text3)
        self.assertIn("費用のしきい値超過: 0.8", text3)
        self.assertIn("調査を終えてクローズした通知: 1 件（12/24 09:05 本番環境）", text3)

    def test_更新によるファイル変更は理由の表示名で件数を載せる(self):
        at = jst_dt(2026, 12, 23, 3)

        def entry(insert_id: str, payload: dict, ts: datetime) -> dict:
            return {
                "logName": "projects/example-prod/logs/portfolio-events",
                "insertId": insert_id,
                "timestamp": format_utc(ts),
                "receiveTimestamp": format_utc(ts),
                "jsonPayload": payload,
            }

        result = prod_detect.evaluate_logs(
            [
                entry("p1", {"kind": "package", "action": "upgrade", "package": "example:amd64", "old": "1", "new": "2"}, at - timedelta(seconds=40)),
                entry("f1", {"kind": "file", "change": "modified", "path": "/usr/bin/example", "check": "match", "package": "example", "since": format_utc(at - timedelta(minutes=1)), "type": "file"}, at),
            ],
            prod_detect.empty_prod_detect_state(enabled_at=None),
            known_logins=(),
            now=at + timedelta(hours=6),
            acked_keys=set(),
            cursor_end=at + timedelta(hours=6),
            finalize_pending=True,
        )
        reasons = [c.reason for c in result.classifications if c.action == "weekly"]
        self.assertEqual([weekly.FILE_REASON_LABELS.get(r) for r in reasons], ["更新によるファイル変更"])

    def test_未回答の通知は本番環境とアカウントを区別して表示する(self):
        issues = [
            {"number": n, "body": f"<!-- ops-watch-marker: ops-watch:intrusion-abcd123{n}:2026-12-23T00:00:00Z -->"}
            for n in (1, 2)
        ]
        ops_state = {"issues": {
            "intrusion-abcd1231": {"number": 1, "titleKind": "intrusion_vm"},
            "intrusion-abcd1232": {"number": 2, "titleKind": "intrusion_account"},
        }}
        labels = [i["label"] for i in weekly.classify_open_issues(issues, ops_state)["unansweredB"]]
        self.assertEqual(labels, [
            weekly.ISSUE_KIND_LABELS["intrusion_vm"],
            weekly.ISSUE_KIND_LABELS["intrusion_account"],
        ])

    def test_文字数とブロックの上限を超えずメンションをそのまま送らない(self):
        cfg = parse_env(BASE_ENV | {
            "MANUAL_EXPIRIES": json.dumps([
                {"name": f"<!channel> <https://evil.invalid|x> {i}", "date": "2026-12-20"}
                for i in range(15)
            ])
        })
        mon = date(2026, 12, 21)
        now = jst_dt(2026, 12, 28, 8, 0)
        raw_daily = {
            "date": "2026-12-27",
            "health": {
                "ok": 0,
                "warn": 20,
                "ng": 0,
                "lines": [
                    "[要確認] <!channel> <https://evil.invalid|click>: secret_command --token=xyz"
                    for _ in range(20)
                ],
            },
            "cert_check": {
                "ok": 0,
                "warn": 1,
                "ng": 0,
                "lines": ["[要確認] /etc/secret/path.pem: 残り 5 日"],
            },
        }
        sanitized = weekly.parse_daily_summary(raw_daily, "2026-12-27")
        self.assertIsNotNone(sanitized)
        serialized = json.dumps(sanitized, ensure_ascii=False)
        self.assertNotIn("<!channel>", serialized)
        self.assertNotIn("secret_command", serialized)
        self.assertNotIn("/etc/secret/path.pem", serialized)
        self.assertIn("一覧にない項目", serialized)
        self.assertIn("証明書か URL（名前を判定できないもの）", serialized)

        ws = weekly.empty_weekly_state(jst_dt(2026, 12, 1))
        ws["days"] = _make_counted_week(mon, daily_summary=sanitized)
        open_issues = [
            {
                "number": 100 + i,
                "state": "open",
                "created_at": format_utc(jst_dt(2026, 12, 23)),
                "body": f"<!-- ops-watch-marker: ops-watch:intrusion-key{i:05d}:2026-12-23T00:00:00Z -->",
            }
            for i in range(25)
        ]
        line, blocks, _, _ = weekly.build_weekly_report(
            cfg=cfg,
            weekly_state=ws,
            ops_state={"history": []},
            monday=mon,
            enabled_sources=["prod_status", "guard_log", "pulls"],
            open_issues=open_issues,
            monday_daily=None,
            new_thresholds=[],
            now=now,
        )
        total = sum(len(b["text"]["text"]) for b in blocks)
        self.assertLessEqual(total, weekly.SLACK_TOTAL_LIMIT)
        for b in blocks:
            self.assertLessEqual(len(b["text"]["text"]), weekly.SLACK_SECTION_LIMIT)
            self.assertTrue(b["text"].get("verbatim"))
        joined = "\n".join(b["text"]["text"] for b in blocks)
        self.assertNotIn("<!channel>", joined)
        self.assertNotIn("<https://evil.invalid", joined)
        self.assertIn("&lt;https://evil.invalid|x&gt;", joined)
        self.assertIn("7 日中 7 日", joined)
        self.assertIn("対応が必要な項目", joined)
        self.assertIn("期限切れ", joined)
        self.assertIn("ほか", joined)

    def test_週と日の境目の前後1秒がちょうど1回数えられる(self):
        day_str = "2026-12-27"
        start_utc, end_utc = weekly.day_bounds_utc(day_str)

        api = FakeWeeklyApi(now=jst_dt(2026, 12, 28, 8, 0))
        api.healthchecks_list = [{"name": "daily-job", "unique_key": "uk-1"}]
        api.healthcheck_flips = {
            "uk-1": [
                {"timestamp": format_utc(start_utc - timedelta(seconds=1)), "up": 0},
                {"timestamp": format_utc(start_utc), "up": 0},
                {"timestamp": format_utc(end_utc - timedelta(seconds=1)), "up": 0},
                {"timestamp": format_utc(end_utc), "up": 0},
            ]
        }
        hc = weekly._count_healthchecks_day(api, api_key="ro", date_str=day_str, deadline=api.now + timedelta(seconds=10))
        self.assertEqual(hc["totalDown"], 2)
        # 読み書き用の API キーの応答は、0 件ではなく失敗にする
        api.healthchecks_list = [{"name": "daily-job", "ping_url": "https://example.invalid/x"}]
        with self.assertRaises(ValueError):
            weekly._count_healthchecks_day(api, api_key="rw", date_str=day_str, deadline=api.now + timedelta(seconds=10))

        api.pulls_pages = [[
            {"updated_at": format_utc(end_utc), "merged_at": format_utc(end_utc)},
            {"updated_at": format_utc(end_utc - timedelta(seconds=1)), "merged_at": format_utc(end_utc - timedelta(seconds=1))},
            {"updated_at": format_utc(start_utc), "merged_at": format_utc(start_utc)},
            {"updated_at": format_utc(start_utc - timedelta(seconds=1)), "merged_at": format_utc(start_utc - timedelta(seconds=1))},
        ]]
        cfg = parse_env(BASE_ENV)
        pr = weekly._count_pulls_day(cfg, api, date_str=day_str, token=None, deadline=api.now + timedelta(seconds=10))
        self.assertEqual(pr["merged"], 2)

        # 遅れて届いた毎日の要約（受信時刻が対象日）
        late_daily = make_daily_entry("2026-12-27", end_utc - timedelta(seconds=1), mem_mib=300)
        wrong_date_daily = make_daily_entry("2026-12-26", end_utc - timedelta(seconds=1), mem_mib=100)
        api.log_pages_handler = lambda res, flt, tok: ([wrong_date_daily, late_daily], None)
        ps = weekly._count_prod_status_day(cfg, api, vm_id="1234567890", date_str=day_str, deadline=api.now + timedelta(seconds=10), now_fn=lambda: api.now)
        self.assertEqual(ps["daily"]["mem_available_min_mib"], 300)

        # 分割した区間の境目で 2 回返された記録と、範囲の外の記録
        ops = [
            SimpleNamespace(action="weekly", key=key, occurred_at=at)
            for key, at in (("a", start_utc), ("a", start_utc), ("b", end_utc - timedelta(seconds=1)), ("c", end_utc))
        ]
        with mock.patch.object(weekly, "evaluate_cloudflare_logs", return_value=ops):
            cf = weekly._count_account_source_day(
                parse_env(FULL_DETECT_ENV), api, source="cloudflare", date_str=day_str, cf_token="example",
                deadline=api.now + timedelta(seconds=10), now_fn=lambda: api.now,
            )
        self.assertEqual(cf["weekly"], 2)

    def _report_text(self, monday: date, now: datetime, ops_state: dict, days: dict | None = None) -> str:
        ws = weekly.empty_weekly_state(jst_dt(2026, 12, 1))
        ws["days"] = days if days is not None else _make_counted_week(monday)
        _, blocks, _, _ = weekly.build_weekly_report(
            cfg=parse_env(BASE_ENV), weekly_state=ws, ops_state=ops_state, monday=monday,
            enabled_sources=["prod_status", "guard_log", "pulls"], open_issues=[], monday_daily=None,
            new_thresholds=[], now=now,
        )
        return "\n".join(b["text"]["text"] for b in blocks)

    def test_週をまたいだサイト停止は復旧した週に1回だけ数える(self):
        start = jst_dt(2026, 12, 27, 23)
        ongoing = {"outage": {"stage": "notified", "count": 3, "firstFailedAt": format_utc(start)}, "history": []}
        first = self._report_text(date(2026, 12, 21), jst_dt(2026, 12, 28, 7, 30), ongoing)
        self.assertIn("続いている問題（サイト停止）", first)
        self.assertNotIn("サイト停止、", first)

        recovered = {"history": [outage_history(start, minutes=540)]}
        late_first = self._report_text(date(2026, 12, 21), jst_dt(2026, 12, 28, 9, 30), recovered)
        self.assertNotIn("サイト停止", late_first)
        second = self._report_text(date(2026, 12, 28), jst_dt(2027, 1, 4, 7, 30), recovered)
        self.assertIn("サイト停止: 1 回（前週 0 回）、合計 540 分", second)

    def test_手動の停止と自動停止はサイト停止の回数に入れない(self):
        text = self._report_text(date(2026, 12, 21), jst_dt(2026, 12, 28, 7, 30), {
            "outage": {"stage": "manual", "count": 5, "firstFailedAt": format_utc(jst_dt(2026, 12, 28, 1))},
            "history": [
                outage_history(jst_dt(2026, 12, 22), minutes=60, cause="manual"),
                outage_history(jst_dt(2026, 12, 23), minutes=30, cause="guard"),
            ],
        })
        self.assertIn("手動での VM 停止: 1 回、合計 60 分", text)
        self.assertIn("自動停止による VM 停止: 1 回、合計 30 分", text)
        self.assertNotIn("サイト停止", text)

    def test_VMが1週間止まっていても前の週の要約から期限を警告する(self):
        daily = {
            "date": "2026-12-20", "health": {"ok": 1, "warn": 0, "ng": 0, "lines": []},
            "cert_check": {"ok": 1, "warn": 0, "ng": 0, "lines": [{"level": "OK", "name": "Origin CA の証明書", "days": 20}]},
        }
        days = _make_counted_week(date(2026, 12, 14), daily_summary=daily) | _make_counted_week(date(2026, 12, 21), has_hb=False)
        text = self._report_text(date(2026, 12, 21), jst_dt(2026, 12, 28, 7, 30), {"history": []}, days)
        self.assertIn("Origin CA の証明書（期限 1/9、残り 12 日）", text)
        self.assertIn("最新は 12/20 分", text)

    def test_週の途中で解消したNGも載せる(self):
        def daily(level: str) -> dict:
            return {"health": {"ok": 1, "warn": 0, "ng": 0, "lines": [{"level": level, "name": "更新の失敗"}]}}

        days = _make_counted_week(date(2026, 12, 21), daily_summary=daily("OK"))
        for d_str in ("2026-12-22", "2026-12-23"):
            days[d_str]["prod_status"]["counts"]["daily"] = daily("NG")
        text = self._report_text(date(2026, 12, 21), jst_dt(2026, 12, 28, 7, 30), {"history": []}, days)
        self.assertIn("解消した NG: 更新の失敗（7 日中 2 日）", text)
        self.assertNotIn("対応が必要な項目", text)

    def test_要約にヘルスチェックと期限の確認が入らない日は残っている問題を解消したと書かない(self):
        mon = date(2026, 12, 21)
        days = _make_counted_week(mon, daily_summary={
            "health": {"ok": 0, "warn": 0, "ng": 7, "lines": [{"level": "NG", "name": "更新の失敗"}]},
            "cert_check": {"ok": 1, "warn": 0, "ng": 0, "lines": [{"level": "OK", "name": "Origin CA の証明書", "days": 5}]},
        })
        days["2026-12-27"]["prod_status"]["counts"]["daily"] = {"missing": ["health", "cert_check"]}
        text = self._report_text(mon, jst_dt(2026, 12, 28, 7, 30), {"history": []}, days)
        self.assertIn("日次サマリーの NG（12/26）: 更新の失敗", text)
        self.assertIn("Origin CA の証明書（期限 12/31、残り 3 日）", text)
        self.assertIn("日次ヘルスチェック: 12/27 分が確認できませんでした", text)
        self.assertNotIn("解消した NG", text)

        # 抜けた日の前後で 7 日続いたら、続いているものとして数える
        records = [
            {"date": f"2026-12-{d}", "prod_status": {"daily": {"missing": ["health"]} if d == 24 else days["2026-12-21"]["prod_status"]["counts"]["daily"]}}
            for d in range(20, 28)
        ]
        self.assertEqual(weekly.evaluate_unimplemented_conditions(records)["upgrade_failed"], ["2026-12-27"])

    def test_遮断に失敗したログは遮断の回数に入れない(self):
        at = jst_dt(2026, 12, 27, 12)
        entries = [
            make_guard_run_entry(at + timedelta(minutes=i), "egress-guard", f"honeypot drops15m=1 action={action}")
            for i, action in enumerate(("cut_failed", "cut_failed", "cut"))
        ]
        api = FakeWeeklyApi(now=jst_dt(2026, 12, 28, 8))
        api.log_pages_handler = lambda res, flt, tok: (entries, None)
        counts = weekly._count_guard_log_day(
            parse_env(BASE_ENV), api, date_str="2026-12-27", prev_last_run_at=None,
            deadline=api.now + timedelta(seconds=10), now_fn=lambda: api.now,
        )
        self.assertEqual(counts["cutCount"], 1)

    def test_未実装の通知条件は継続中を1件と数え要約なしの日をスキップする(self):
        def make_rec(d: str, health: list[dict] | None = None, cert: list[dict] | None = None, disk: int = 40, backup: int = 0, deploy_res: dict | None = None, has_daily: bool = True):
            ps: dict = {"backupFailed": backup, "daily": None}
            if has_daily:
                ps["daily"] = {
                    "date": d,
                    "health": {"lines": health or []},
                    "cert_check": {"lines": cert or []},
                    "disk_used_percent": disk,
                }
            rec: dict = {"date": d, "prod_status": ps}
            if deploy_res is not None:
                rec["prod"] = {"deployResults": deploy_res}
            return rec

        records = [
            make_rec("2026-12-01", health=[{"level": "NG", "name": "更新の失敗"}], backup=1),
            make_rec("2026-12-02", has_daily=False, backup=1),
            make_rec("2026-12-03", health=[{"level": "NG", "name": "更新の失敗"}], backup=1),
            make_rec("2026-12-04", health=[{"level": "NG", "name": "更新の失敗"}], backup=1),
            make_rec("2026-12-05", health=[{"level": "NG", "name": "更新の失敗"}]),
            make_rec("2026-12-06", health=[{"level": "NG", "name": "更新の失敗"}]),
            make_rec("2026-12-07", health=[{"level": "NG", "name": "更新の失敗"}]),
            make_rec("2026-12-08", health=[{"level": "NG", "name": "更新の失敗"}], disk=95, cert=[{"level": "要確認", "name": "Origin CA の証明書", "days": 6}], deploy_res={"failed": 1}),
            make_rec("2026-12-09", health=[{"level": "NG", "name": "更新の失敗"}], disk=95),
        ]
        res = weekly.evaluate_unimplemented_conditions(records)
        self.assertEqual(len(res["backup_failed"]), 1)
        self.assertEqual(len(res["upgrade_failed"]), 1)
        self.assertEqual(res["upgrade_failed"], ["2026-12-08"])
        self.assertEqual(len(res["disk_over_90"]), 1)
        self.assertEqual(res["expiry_under_7d"], ["2026-12-08"])
        self.assertEqual(res["rollback_failed"], ["2026-12-08"])

    def test_Cloudflare一覧の2項目分離と取得失敗のはさみ込みと旧形式要約(self):
        def rec(d: str, lines: list[dict]) -> dict:
            return {"date": d, "prod_status": {"daily": {"date": d, "health": {"lines": lines}}}}

        # 新形式: 違いの後に取得失敗（一覧は要確認）をはさんでも cf_ip_mismatch は 1 件、OK をはさむと 2 件。
        records = [
            rec("2026-12-01", [
                {"level": "NG", "name": "Cloudflare の IP アドレスの一覧"},
                {"level": "OK", "name": "Cloudflare の IP アドレスの一覧の取得"},
            ]),
            rec("2026-12-02", [
                {"level": "要確認", "name": "Cloudflare の IP アドレスの一覧"},
                {"level": "要確認", "name": "Cloudflare の IP アドレスの一覧の取得"},
            ]),
            rec("2026-12-03", [
                {"level": "NG", "name": "Cloudflare の IP アドレスの一覧"},
                {"level": "NG", "name": "Cloudflare の IP アドレスの一覧の取得"},
            ]),
            rec("2026-12-04", [
                {"level": "OK", "name": "Cloudflare の IP アドレスの一覧"},
                {"level": "要確認", "name": "Cloudflare の IP アドレスの一覧の取得"},
            ]),
            rec("2026-12-05", [
                {"level": "NG", "name": "Cloudflare の IP アドレスの一覧"},
                {"level": "NG", "name": "Cloudflare の IP アドレスの一覧の取得"},
            ]),
            rec("2026-12-06", [
                {"level": "要確認", "name": "Cloudflare の IP アドレスの一覧"},
                {"level": "NG", "name": "Cloudflare の IP アドレスの一覧の取得"},
            ]),
            rec("2026-12-07", [
                {"level": "要確認", "name": "Cloudflare の IP アドレスの一覧"},
                {"level": "要確認", "name": "Cloudflare の IP アドレスの一覧の取得"},
            ]),
            rec("2026-12-08", [
                {"level": "要確認", "name": "Cloudflare の IP アドレスの一覧"},
                {"level": "要確認", "name": "Cloudflare の IP アドレスの一覧の取得"},
            ]),
        ]
        res = weekly.evaluate_unimplemented_conditions(records)
        self.assertEqual(res["cf_ip_mismatch"], ["2026-12-01", "2026-12-05"])
        # 要確認と NG が混在しても 7 日連続（12/2〜12/8）で 1 件。
        self.assertEqual(res["cf_ip_fetch_failed"], ["2026-12-08"])

        # 旧形式（一覧の取得の行がない）は元の判定どおり。
        old_records = [
            rec(f"2026-12-{d:02d}", [{"level": "要確認", "name": "Cloudflare の IP アドレスの一覧"}])
            for d in range(1, 8)
        ] + [rec("2026-12-08", [{"level": "NG", "name": "Cloudflare の IP アドレスの一覧"}])]
        old_res = weekly.evaluate_unimplemented_conditions(old_records)
        self.assertEqual(old_res["cf_ip_fetch_failed"], ["2026-12-07"])
        self.assertEqual(old_res["cf_ip_mismatch"], ["2026-12-08"])

    def test_日次の取り込みの期限判定とレポート表示(self):
        parsed = weekly.parse_daily_summary(
            {
                "date": "2026-12-27",
                "health": {
                    "ok": 0,
                    "warn": 1,
                    "ng": 1,
                    "lines": [
                        "[NG] 日次の取り込み: 手動での取り込みが必要な日が 2 件（最も早い期限まで残り 7 日。kernel_log 2026-12-05 ほか 1 件）",
                        "[要確認] 日次の取り込み: 2 件を前日の実行で取り込めなかった（uptimerobot 2026-12-25 network_error）",
                    ],
                },
            },
            "2026-12-27",
        )
        self.assertEqual(
            parsed["health"]["lines"],
            [
                {"level": "NG", "name": "日次の取り込み", "days": 7},
                {"level": "要確認", "name": "日次の取り込み", "count": 2},
            ],
        )
        # ほかの項目は残り日数を入れても days を持たない。
        other = weekly.parse_daily_summary(
            {"date": "2026-12-27", "health": {"ok": 0, "warn": 0, "ng": 1, "lines": ["[NG] 訪問者数: 残り 3 日"]}},
            "2026-12-27",
        )
        self.assertNotIn("days", other["health"]["lines"][0])

        def rec(d: str, lines: list[dict]) -> dict:
            return {"date": d, "prod_status": {"daily": {"date": d, "health": {"lines": lines}}}}

        records = [
            rec("2026-12-01", [{"level": "NG", "name": "日次の取り込み", "days": 8}]),
            rec("2026-12-02", [{"level": "要確認", "name": "日次の取り込み", "days": 5}]),
            rec("2026-12-03", [{"level": "NG", "name": "日次の取り込み", "days": 7}]),
            rec("2026-12-04", [{"level": "NG", "name": "日次の取り込み", "days": 6}]),
            rec("2026-12-05", [{"level": "OK", "name": "日次の取り込み"}]),
            rec("2026-12-06", [{"level": "NG", "name": "日次の取り込み", "days": 0}]),
        ]
        self.assertEqual(weekly.evaluate_unimplemented_conditions(records)["import_deadline"], ["2026-12-03", "2026-12-06"])

        mon = date(2026, 12, 21)
        days = _make_counted_week(mon, daily_summary=parsed)
        days["2026-12-22"]["prod_status"]["counts"]["daily"] = {
            "date": "2026-12-22",
            "health": {"ok": 0, "warn": 0, "ng": 1, "lines": [{"level": "NG", "name": "日次の取り込み"}]},
        }
        text = self._report_text(mon, jst_dt(2026, 12, 28, 8), {"history": []}, days)
        self.assertIn("日次サマリーの NG（12/27）: 日次の取り込み", text)
        self.assertIn("要確認: 日次の取り込み 2 件（7 日中 6 日）", text)

        # 週の途中で解消した NG にも載る。
        days_resolved = _make_counted_week(
            mon,
            daily_summary={"date": "2026-12-27", "health": {"ok": 1, "warn": 0, "ng": 0, "lines": [{"level": "OK", "name": "日次の取り込み"}]}},
        )
        days_resolved["2026-12-23"]["prod_status"]["counts"]["daily"] = {
            "date": "2026-12-23",
            "health": {"ok": 0, "warn": 0, "ng": 1, "lines": [{"level": "NG", "name": "日次の取り込み"}]},
        }
        resolved_text = self._report_text(mon, jst_dt(2026, 12, 28, 8), {"history": []}, days_resolved)
        self.assertIn("解消した NG: 日次の取り込み（7 日中 1 日）", resolved_text)


class WeeklyReliabilityAndHeartbeatTest(unittest.TestCase):
    def setUp(self):
        weekly.clear_next_action_cache()

    def test_Slackの失敗と時間切れで抜けずに1回だけ再送し2通にならない(self):
        mon = date(2026, 12, 21)
        now = jst_dt(2026, 12, 28, 9, 40)
        api = FakeWeeklyApi(now=now)
        ws = weekly.empty_weekly_state(jst_dt(2026, 12, 1))
        ws["days"] = _make_counted_week(mon)
        api.weekly_state = ws
        api.weekly_generation = 1

        # 1 回目: 確実な失敗 -> sending が消える
        api.weekly_slack_results = ["failed"]
        self.assertEqual(api.run(), 200)
        self.assertIsNone(api.weekly_state["report"]["sending"])
        self.assertIsNone(api.weekly_state["report"]["lastWeek"])
        self.assertEqual(len(api.weekly_slack_messages), 0)

        # 2 回目: 結果不明（ReadTimeout 相当） -> sending(attempt=1) が残る
        weekly.clear_next_action_cache()
        api.advance(minutes=5)
        api.weekly_slack_results = ["unknown"]
        self.assertEqual(api.run(), 200)
        self.assertEqual(api.weekly_state["report"]["sending"]["attempt"], 1)
        self.assertIsNone(api.weekly_state["report"]["lastWeek"])

        # 3 回目: 再送文付きで送れて lastWeek が入る
        weekly.clear_next_action_cache()
        api.advance(minutes=5)
        api.weekly_slack_results = ["ok"]
        self.assertEqual(api.run(), 200)
        self.assertEqual(api.weekly_state["report"]["lastWeek"], mon.isoformat())
        self.assertIsNone(api.weekly_state["report"]["sending"])
        self.assertEqual(len(api.weekly_slack_messages), 1)
        sent_text = api.weekly_slack_messages[0][2][0]["text"]["text"]
        self.assertIn("再送。同じ内容が 2 通届いていることがあります", sent_text)

        # 4 回目: 送信済みなので送らない
        weekly.clear_next_action_cache()
        api.advance(minutes=5)
        self.assertEqual(api.run(), 200)
        self.assertEqual(len(api.weekly_slack_messages), 1)

    def test_2回続けて結果がわからなければ3通目を送らない(self):
        mon = date(2026, 12, 21)
        api = FakeWeeklyApi(now=jst_dt(2026, 12, 28, 9, 40))
        api.weekly_state = weekly.empty_weekly_state(jst_dt(2026, 12, 1))
        api.weekly_state["days"] = _make_counted_week(mon)
        api.weekly_generation = 1
        api.weekly_slack_results = ["unknown", "unknown"]
        for _ in range(4):
            self.assertEqual(api.run(), 200)
            api.advance(minutes=5)
        self.assertEqual(api.weekly_slack_results, [])
        self.assertEqual(api.weekly_slack_messages, [])
        self.assertEqual(api.weekly_state["report"]["lastWeek"], mon.isoformat())

    def test_JSONとして読めない状態は初期化してハートビートを止めない(self):
        api = FakeWeeklyApi(now=jst_dt(2026, 12, 28, 13, 0))
        api.weekly_state = None
        api.weekly_generation = 1
        self.assertEqual(api.run(), 200)
        self.assertEqual(api.pings, 1)
        self.assertEqual(api.weekly_state["report"]["lastWeek"], None)
        self.assertEqual(api.weekly_slack_messages, [])

    def test_保存に失敗したときはSlackを送らない(self):
        mon = date(2026, 12, 21)
        api = FakeWeeklyApi(now=jst_dt(2026, 12, 28, 9, 40))
        ws = weekly.empty_weekly_state(jst_dt(2026, 12, 1))
        ws["days"] = _make_counted_week(mon)
        api.weekly_state = ws
        api.weekly_generation = 1
        api.weekly_write_conflict = True

        self.assertEqual(api.run(), 200)
        self.assertEqual(api.weekly_slack_messages, [])

    def test_5時より前に処理を終えても当日の5時に前日の分を数える(self):
        state = weekly.empty_weekly_state(jst_dt(2026, 12, 23))
        state["report"]["lastWeek"] = "2026-12-14"
        state["days"] = _make_counted_week(date(2026, 12, 7)) | _make_counted_week(date(2026, 12, 14)) | {
            d: rec for d, rec in _make_counted_week(date(2026, 12, 21)).items() if d < "2026-12-23"
        }
        cfg = parse_env(BASE_ENV)

        def next_at(now):
            return weekly._compute_next_action_at(cfg, state, None, now)

        self.assertEqual(next_at(jst_dt(2026, 12, 24, 3)), jst_dt(2026, 12, 24, 5))
        self.assertEqual(next_at(jst_dt(2026, 12, 23, 6)), jst_dt(2026, 12, 24, 5))

    def test_費用のしきい値を読めなければ確認できなかったと書く(self):
        api = FakeWeeklyApi(now=jst_dt(2026, 12, 28, 9, 40))
        api.weekly_state = weekly.empty_weekly_state(jst_dt(2026, 12, 1))
        api.weekly_state["days"] = _make_counted_week(date(2026, 12, 21))
        api.weekly_generation = 1
        api.month_state_error = make_http_error(503)
        self.assertEqual(api.run(), 200)
        text = "\n".join(b["text"]["text"] for b in api.weekly_slack_messages[0][2])
        self.assertIn("費用のしきい値: 超過したかを確認できませんでした", text)

    def test_送信の後の保存に失敗したらIssueを閉じず次の実行で読み直す(self):
        old = format_utc(jst_dt(2026, 12, 23))
        api = FakeWeeklyApi(now=jst_dt(2026, 12, 28, 9, 40))
        api.weekly_state = weekly.empty_weekly_state(jst_dt(2026, 12, 1))
        api.weekly_state["days"] = _make_counted_week(date(2026, 12, 21))
        api.weekly_generation = 1
        api.issues = [{"number": 1, "state": "open", "body": "<!-- ops-watch-marker: ops-watch:log_gap:2026-12-23T00:00:00Z -->"}]
        api.state["issues"] = {"log_gap": {
            "marker": "ops-watch:log_gap:2026-12-23T00:00:00Z", "number": 1, "startedAt": old,
            "recoveredAt": old, "lastPostedAt": old, "pending": [],
        }}
        original = api.slack_weekly

        def send_then_break(*args, **kwargs):
            api.weekly_write_error = make_http_error(503)
            return original(*args, **kwargs)

        api.slack_weekly = send_then_break
        self.assertEqual(api.run(), 200)
        self.assertEqual((api.issue_comments, api.closed_issues), ([], []))

        api.slack_weekly, api.weekly_write_error = original, None
        api.advance(minutes=5)
        self.assertEqual(api.run(), 200)
        self.assertEqual(api.weekly_state["report"]["lastWeek"], "2026-12-21")
        self.assertIn("再送。", api.weekly_slack_messages[1][2][0]["text"]["text"])
        self.assertEqual((len(api.issue_comments), api.closed_issues), (1, [1]))

    def test_時間切れで送信を始めなかったときは未送信として扱う(self):
        def expired(deadline):
            raise TimeoutError("weekly_deadline")

        result = main.Api.slack_weekly(SimpleNamespace(_weekly_call_timeout=expired), "https://example.invalid", "x")
        self.assertEqual(result, "failed")

    def test_ほかの処理が60秒を超えてレポートを始められなくても未送信ならハートビートを止める(self):
        api = FakeWeeklyApi(now=jst_dt(2026, 12, 28, 12, 5))
        api.weekly_state = weekly.empty_weekly_state(jst_dt(2026, 12, 1))
        api.weekly_generation = 1

        def slow_check(url):
            api.advance(seconds=70)
            return True, None

        api.check_site = slow_check
        self.assertEqual(api.run(), 200)
        self.assertEqual((api.pings, api.weekly_slack_messages), (0, []))

    def test_月曜12時を過ぎて未送信ならハートビートが止まり読めなければ停止する(self):
        mon = date(2026, 12, 21)
        api = FakeWeeklyApi(now=jst_dt(2026, 12, 28, 12, 5))
        ws = weekly.empty_weekly_state(jst_dt(2026, 12, 1))
        ws["days"] = _make_counted_week(mon)
        api.weekly_state = ws
        api.weekly_generation = 1
        api.weekly_slack_results = ["failed"]

        self.assertEqual(api.run(), 200)
        self.assertEqual(api.pings, 0)

        # ops-weekly.json を読めない（403）ときもハートビートを止め、サイト確認は動く
        weekly.clear_next_action_cache()
        api2 = FakeWeeklyApi(now=jst_dt(2026, 12, 28, 8, 0))
        api2.weekly_read_error = make_http_error(403)
        self.assertEqual(api2.run(), 200)
        self.assertEqual(api2.pings, 0)

    def test_レポート処理が例外を出してもサイト確認とハートビートは動く(self):
        api = FakeWeeklyApi(now=jst_dt(2026, 12, 28, 8, 0))
        api.weekly_state = weekly.empty_weekly_state(jst_dt(2026, 12, 1))
        api.weekly_state["report"]["lastWeek"] = "2026-12-21"
        api.weekly_generation = 1
        # 内部処理で例外が出るように不正な handler を設定
        def boom(res, flt, tok):
            raise RuntimeError("boom secret detail")
        api.log_pages_handler = boom

        self.assertEqual(api.run(), 200)
        self.assertEqual(api.pings, 1)
        self.assertFalse(any("boom secret detail" in line for line in api.logs))

    def test_壊れたweekly状態でもreportを引き継ぐ(self):
        logs: list[str] = []
        raw = {
            "days": "broken",
            "enabledAt": format_utc(jst_dt(2026, 12, 1)),
            "report": {
                "lastWeek": "2026-12-21",
                "sending": None,
                "mondayDaily": None,
                "lateStartedAt": None,
            },
        }
        repaired = weekly.load_weekly_state_safely(raw, jst_dt(2026, 12, 28, 8, 0), logs.append)
        self.assertEqual(repaired["report"]["lastWeek"], "2026-12-21")
        self.assertEqual(repaired["days"], {})
        self.assertEqual(repaired["enabledAt"], format_utc(jst_dt(2026, 12, 1)))
        self.assertTrue(any("weekly_invalid_state" in l for l in logs))


class RecordModeAndHistoryTest(unittest.TestCase):
    def setUp(self):
        weekly.clear_next_action_cache()

    def test_recordモードでSlackを送らずhistoryに記録しリセットと停止をしない(self):
        now = jst_dt(2026, 12, 28, 10, 0)
        api = FakeWeeklyApi(now=now)
        api.state = {}
        api.generation = 0
        env = BASE_ENV | {"MODE": "record", "WEEKLY_REPORT": "false"}

        # サイト連続失敗 -> リセットしない・通知を送らない・Issue は [記録だけ]
        api.site_ok = False
        self.assertEqual(api.run(env), 200)
        api.advance(minutes=5)
        self.assertEqual(api.run(env), 200)
        api.advance(minutes=5)
        self.assertEqual(api.run(env), 200)

        self.assertEqual(api.reset_calls, 0)
        self.assertEqual(api.slack_messages, [])
        self.assertNotIn("lastResetAt", api.state)
        self.assertTrue(any("[ops-watch / 記録だけ]" in i["title"] for i in api.issues))
        self.assertTrue(all("テスト" not in i["title"] for i in api.issues))
        self.assertTrue(any("ops-watch:record:outage:" in i["body"] for i in api.issues))

        # 復旧 -> outage が history に reset=False で入る
        api.site_ok = True
        api.advance(minutes=5)
        self.assertEqual(api.run(env), 200)
        outages = [h for h in api.state["history"] if h["k"] == "outage"]
        self.assertEqual(len(outages), 1)
        self.assertFalse(outages[0]["reset"])
        self.assertEqual(outages[0]["cause"], "outage")
        notices = [h for h in api.state["history"] if h["k"] == "notice"]
        self.assertTrue(any(n["n"] == "outage" for n in notices))

        # ops_test_alert は record でも「テスト」と書き notice に入れない
        env_test = env | {"TEST_ALERT": "try1"}
        api.advance(minutes=5)
        self.assertEqual(api.run(env_test), 200)
        self.assertEqual(api.slack_messages, [])
        self.assertEqual(api.stop_calls, 0)
        test_issue = [i for i in api.issues if "ops-watch:simulate:" in i["body"]]
        self.assertEqual(len(test_issue), 1)
        self.assertIn("テスト", test_issue[0]["title"])
        intrusion_notices = [h for h in api.state["history"] if h["k"] == "notice" and h["n"] == "intrusion"]
        self.assertEqual(intrusion_notices, [])

        # 試験の通知が自動停止の条件まで進んでも、記録の回数に入れない
        for _ in range(36):
            api.advance(minutes=5)
            self.assertEqual(api.run(env_test), 200)
        self.assertTrue(api.state.get("wouldStop"))
        self.assertEqual([h for h in api.state["history"] if h["k"] == "would_stop"], [])

    def test_recordからonに切り替えてもBは再通知せず期限は再通知する(self):
        now = jst_dt(2026, 12, 28, 10, 0)
        ad_state = {
            "sources": {
                "gcp_admin": {
                    "enabledAt": format_utc(now - timedelta(days=1)),
                    "coveredUntil": format_utc(now),
                    "resumeFrom": None,
                    "notified": {"0" * 32: format_utc(now - timedelta(minutes=10))},
                    "failing": {"since": format_utc(now), "kind": "auth", "count": 2, "reason": "認証に失敗した（HTTP 401）", "notifiedAt": format_utc(now), "starved": False},
                    "recoveredAt": None,
                }
            },
            "guardLost": {},
            "tokens": {
                "github": {
                    "checkedAt": format_utc(now),
                    "expiryNotified": format_utc(now + timedelta(days=3)),
                    "expiresAt": format_utc(now + timedelta(days=3)),
                }
            },
            "savedAt": format_utc(now),
        }
        migrated = prepare_account_detect_for_mode_switch(ad_state, from_mode="record")
        self.assertIsNotNone(migrated)
        self.assertIn("0" * 32, migrated["sources"]["gcp_admin"]["notified"])
        self.assertIsNone(migrated["sources"]["gcp_admin"]["failing"])
        self.assertIsNone(migrated["tokens"]["github"]["expiryNotified"])
        self.assertIsNone(migrated["tokens"]["github"]["checkedAt"])

        # simulate からの切り替えでは expiryNotified を引き継ぐ
        migrated_sim = prepare_account_detect_for_mode_switch(ad_state, from_mode="simulate")
        self.assertIsNotNone(migrated_sim["tokens"]["github"]["expiryNotified"])

        # history が壊れていても空に直して処理は継続する
        api = FakeWeeklyApi(now=now)
        api.state = {"mode": "on", "tokenCheckedAt": format_utc(now), "history": "corrupt"}
        self.assertEqual(api.run(BASE_ENV | {"WEEKLY_REPORT": "false"}), 200)
        self.assertEqual(api.state["history"], [])
        self.assertTrue(any("invalid_history" in l for l in api.logs))

    def test_検知できないままモードを切り替えても2週間の記録が止まらない(self):
        now = jst_dt(2026, 12, 20, 10)
        api = FakeWeeklyApi(now=now)
        api.state = {
            "mode": "simulate",
            "tokenCheckedAt": format_utc(now),
            "history": [{"k": "gap_start", "at": format_utc(now - timedelta(hours=3)), "src": "gcp_admin"}],
            "accountDetect": {
                "sources": {"gcp_admin": {
                    "enabledAt": format_utc(now - timedelta(days=1)), "coveredUntil": format_utc(now),
                    "resumeFrom": None, "notified": {}, "recoveredAt": None,
                    "failing": {"since": format_utc(now), "kind": "auth", "count": 2, "reason": "認証に失敗した（HTTP 401）", "notifiedAt": format_utc(now), "starved": False},
                }},
                "guardLost": {}, "tokens": {}, "savedAt": format_utc(now),
            },
        }
        self.assertEqual(api.run(BASE_ENV | {"MODE": "record", "WEEKLY_REPORT": "false"}), 200)
        ws = weekly.empty_weekly_state(jst_dt(2026, 12, 1))
        ws["recordStartedAt"] = format_utc(now)
        ws["days"] = _make_counted_week(date(2026, 12, 21))
        self.assertEqual(weekly.compute_record_progress(ws, api.state["history"], jst_dt(2026, 12, 28, 8))["days"], 7)

    def test_検知できない時間が1時間未満の日は14日に数え1時間以上の日は数えない(self):
        mon = date(2026, 12, 21)
        state = weekly.empty_weekly_state(jst_dt(2026, 12, 1))
        state["recordStartedAt"] = format_utc(jst_dt(2026, 12, 20))
        state["days"] = _make_counted_week(mon)

        def days_with_gap(minutes: int) -> int:
            start = jst_dt(2026, 12, 23, 10)
            history = [
                {"k": "gap_start", "at": format_utc(start), "src": "tailscale"},
                {"k": "gap_end", "at": format_utc(start + timedelta(minutes=minutes)), "src": "tailscale"},
            ]
            return weekly.compute_record_progress(state, history, jst_dt(2026, 12, 28, 8))["days"]

        self.assertEqual(days_with_gap(5), 7)
        self.assertEqual(days_with_gap(60), 6)

    def test_retiredIssuesの移動と24時間再発判定(self):
        t0 = jst_dt(2026, 12, 20, 10, 0)
        t1 = t0 + timedelta(hours=25)
        state: dict = {
            "issues": {
                "outage": {
                    "marker": "ops-watch:outage:2026-12-20T01:00:00Z",
                    "number": 10,
                    "startedAt": format_utc(t0),
                    "recoveredAt": format_utc(t0 + timedelta(minutes=10)),
                    "lastPostedAt": format_utc(t0 + timedelta(minutes=10)),
                    "pending": [],
                }
            }
        }
        ensure_issue_record(state, "outage", t1, False)
        self.assertEqual(len(state["retiredIssues"]), 1)
        self.assertEqual(state["retiredIssues"][0]["number"], 10)
        self.assertEqual(state["retiredIssues"][0]["mode"], "on")
        validate_state(state)

        # simulate の Issue は移さない
        state2: dict = {
            "issues": {
                "outage": {
                    "marker": "ops-watch:simulate:outage:2026-12-20T01:00:00Z",
                    "number": 11,
                    "startedAt": format_utc(t0),
                    "recoveredAt": format_utc(t0 + timedelta(minutes=10)),
                    "lastPostedAt": format_utc(t0 + timedelta(minutes=10)),
                    "pending": [],
                }
            }
        }
        ensure_issue_record(state2, "outage", t1, False)
        self.assertNotIn("retiredIssues", state2)


class IssueClosingTest(unittest.TestCase):
    def setUp(self):
        weekly.clear_next_action_cache()

    def test_決めた条件のIssueだけを閉じBと権限削除とsimulateと3回以上停止は閉じない(self):
        now = jst_dt(2026, 12, 28, 10, 0)
        old = format_utc(now - timedelta(hours=30))
        ops_state = {
            "issues": {
                "log_gap": {
                    "marker": "ops-watch:log_gap:2026-12-25T00:00:00Z",
                    "number": 1,
                    "startedAt": old,
                    "recoveredAt": old,
                    "lastPostedAt": old,
                    "pending": [],
                },
                "guard_permission": {
                    "marker": "ops-watch:guard_permission:2026-12-25T00:00:00Z",
                    "number": 2,
                    "startedAt": old,
                    "recoveredAt": old,
                    "lastPostedAt": old,
                    "pending": [],
                },
                "intrusion-abcdefgh1234": {
                    "marker": "ops-watch:intrusion-abcdefgh1234:2026-12-25T00:00:00Z",
                    "number": 3,
                    "startedAt": old,
                    "recoveredAt": old,
                    "lastPostedAt": old,
                    "pending": [],
                },
                "outage": {
                    "marker": "ops-watch:outage:2026-12-25T00:00:00Z",
                    "number": 4,
                    "startedAt": old,
                    "recoveredAt": old,
                    "lastPostedAt": old,
                    "pending": [],
                },
                "log_loss": {
                    "marker": "ops-watch:simulate:log_loss:2026-12-25T00:00:00Z",
                    "number": 5,
                    "startedAt": old,
                    "recoveredAt": old,
                    "lastPostedAt": old,
                    "pending": [],
                },
            }
        }
        ops_state["history"] = [
            outage_history(jst_dt(2026, 12, 25, hour), minutes=20) for hour in (1, 5, 9)
        ]
        cands, keep = weekly.find_close_candidates(ops_state, [], now, open_numbers={1, 2, 3, 4, 5})
        self.assertEqual([c["number"] for c in cands], [1])
        self.assertEqual(keep, [4])

        # 復旧から 24 時間たっていなくても、繰り返した週の Issue は閉じない対象に入れる
        ops_state["issues"]["outage"]["recoveredAt"] = format_utc(now - timedelta(hours=2))
        self.assertEqual(weekly.find_close_candidates(ops_state, [], now, open_numbers={1, 4})[1], [4])

        # すでに閉じた Issue は候補に出さず、一覧を読めなければ次の週に回す
        self.assertEqual(weekly.find_close_candidates(ops_state, [], now, open_numbers={4})[0], [])
        self.assertEqual(weekly.find_close_candidates(ops_state, [], now, open_numbers=None)[0], [])

    def test_コメント後のクローズ失敗時に再実行で同じコメントを二重投稿しない(self):
        now = jst_dt(2026, 12, 28, 10, 0)
        api = FakeWeeklyApi(now=now)
        api.issues = [{"number": 10, "state": "open", "body": "<!-- ops-watch-marker: ops-watch:log_gap:2026-12-25T00:00:00Z -->"}]
        ws = weekly.empty_weekly_state(jst_dt(2026, 12, 1))
        ws["report"]["lastWeek"] = "2026-12-21"
        ws["closing"] = [{"number": 10, "kind": "log_gap", "commented": False}]
        api.weekly_state = ws
        api.weekly_generation = 1

        api.close_error = make_http_error(500)
        self.assertEqual(api.run(), 200)
        self.assertEqual(len(api.issue_comments), 1)
        self.assertEqual(api.closed_issues, [])
        self.assertTrue(api.weekly_state["closing"][0]["commented"])

        weekly.clear_next_action_cache()
        api.close_error = None
        api.advance(minutes=5)
        self.assertEqual(api.run(), 200)
        self.assertEqual(len(api.issue_comments), 1)
        self.assertEqual(api.closed_issues, [10])
        self.assertEqual(api.weekly_state["closing"], [])


if __name__ == "__main__":
    unittest.main()
