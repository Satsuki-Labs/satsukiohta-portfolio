"""外部サービスを使わず、各サービスのアカウント変更検知と通知・状態管理を確かめる。"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
import sys
import types
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from account_detect import (
    AccountDetectDeadlineError,
    AccountDetectRunResult,
    AccountFindingCandidate,
    AccountLogPageLimitError,
    TailscaleTokenExchangeError,
    evaluate_cloudflare_logs,
    evaluate_gcp_logs,
    evaluate_github_settings,
    evaluate_tailscale_logs,
    parse_account_detect_env,
    strip_cloudflare_entry,
)
from alerts import (
    format_account_gap_slack,
    format_account_token_expiry_slack,
    format_guard_permission_slack,
    format_intrusion_first_slack,
)
from decide import StateConflictError, handle_request, parse_env, parse_notify
from issues import format_utc

NOW = datetime(2026, 12, 28, 13, 15, tzinfo=timezone.utc)

BILLING_SA = "billing-guard@example-admin.iam.gserviceaccount.com"
EGRESS_SA = "egress-guard@example-admin.iam.gserviceaccount.com"
WATCH_SA = "ops-watch@example-admin.iam.gserviceaccount.com"
OWNER_EMAIL = "owner@example.invalid"

GUARD_ACCOUNTS = {
    "billing-guard": BILLING_SA,
    "egress-guard": EGRESS_SA,
    "ops-watch": WATCH_SA,
}
GUARD_ROLES = {
    "projects/example-prod/roles/egressStopVm": "egress-guard",
    "projects/example-prod/roles/opsWatchStopVm": "ops-watch",
    "projects/example-admin/roles/opsWatchReadAdminLogs": "ops-watch",
}

ACCOUNT_DETECT_DICT = {
    "services": ["gcp", "gcp_billing", "github", "cloudflare", "tailscale"],
    "billingAccountId": "012345-6789AB-CDEF01",
    "projectNumbers": ["111111111111", "222222222222"],
    "guardAccounts": GUARD_ACCOUNTS,
    "guardRoles": GUARD_ROLES,
    "publicRepo": "example-org/example-site",
    "privateRepos": ["example-org/example-ops", "example-org/example-docs"],
    "cloudflareAccountId": "0123456789abcdef0123456789abcdef",
    "tailscaleClientId": "ts-client-example",
    "tailscaleAudience": "api.tailscale.com/c/example",
}

KNOWN_PRINCIPALS_LIST = [
    OWNER_EMAIL,
    BILLING_SA,
    EGRESS_SA,
    WATCH_SA,
]

BASE_ENV = {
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
    "AUTO_STOP": "false",
    "TEST_ALERT": "",
    "PROD_DETECT": "false",
    "KNOWN_LOGINS": "[]",
    "RELEASE_REPO": "example-org/example-site",
    "DEPLOY_APPROVER_ID": "",
    "ACCOUNT_DETECT": json.dumps(ACCOUNT_DETECT_DICT),
    "KNOWN_PRINCIPALS": json.dumps(KNOWN_PRINCIPALS_LIST),
}


def make_http_error(
    status_code: int,
    *,
    headers: dict[str, str] | None = None,
    text: str = "",
) -> Exception:
    exc = RuntimeError(f"http_{status_code}")
    exc.response = SimpleNamespace(
        status_code=status_code,
        headers=headers or {},
        text=text,
    )
    return exc


def gcp_entry(
    insert_id: str,
    ts: datetime,
    *,
    method: str,
    service: str = "cloudresourcemanager.googleapis.com",
    resource: str = "projects/example-admin",
    principal: str = OWNER_EMAIL,
    status_code: int = 0,
    service_data: dict | None = None,
    metadata: dict | None = None,
    response: dict | None = None,
    op_id: str | None = None,
    op_first: bool = False,
    op_last: bool = False,
) -> dict:
    payload: dict = {
        "methodName": method,
        "serviceName": service,
        "resourceName": resource,
        "authenticationInfo": {"principalEmail": principal},
    }
    if status_code != 0:
        payload["status"] = {"code": status_code}
    if service_data is not None:
        payload["serviceData"] = service_data
    if metadata is not None:
        payload["metadata"] = metadata
    if response is not None:
        payload["response"] = response
    entry: dict = {
        "insertId": insert_id,
        "timestamp": format_utc(ts),
        "protoPayload": payload,
    }
    if op_id is not None:
        entry["operation"] = {"id": op_id, "first": op_first, "last": op_last}
    return entry


def cf_entry(
    entry_id: str,
    ts: datetime,
    *,
    uri: str,
    method: str = "POST",
    status_code: int = 200,
    action_type: str = "create",
    action_result: str = "success",
    product: str = "members",
    scope: str = "accounts",
    request_body: dict | None = None,
    response_body: dict | None = None,
) -> dict:
    res: dict = {"product": product, "type": "string", "scope": scope}
    if request_body is not None:
        res["request"] = request_body
    if response_body is not None:
        res["response"] = response_body
    return {
        "id": entry_id,
        "action": {
            "type": action_type,
            "result": action_result,
            "time": format_utc(ts),
        },
        "actor": {"context": "dash", "type": "user", "email": "actor@example.invalid"},
        "raw": {"method": method, "status_code": status_code, "uri": uri},
        "resource": res,
    }


def ts_entry(
    group_id: str,
    ts: datetime,
    *,
    action: str,
    target_type: str,
    target_id: str = "target-1",
    target_name: str = "node-secret-name",
    target_property: str = "",
    error: str = "",
) -> dict:
    rec: dict = {
        "eventGroupID": group_id,
        "eventTime": format_utc(ts),
        "action": action,
        "actor": {"id": "actor-1", "type": "USER", "loginName": "actor@example.invalid"},
        "target": {
            "id": target_id,
            "name": target_name,
            "type": target_type,
            "property": target_property,
        },
    }
    if error:
        rec["error"] = error
    return rec


def default_github_data() -> dict[str, dict]:
    return {
        "example-org/example-site": {
            "environments": {
                "environments": [
                    {
                        "name": "github-pages",
                        "can_admins_bypass": False,
                        "updated_at": "2026-12-20T00:00:00Z",
                        "deployment_branch_policy": {
                            "protected_branches": False,
                            "custom_branch_policies": True,
                        },
                        "protection_rules": [
                            {
                                "type": "required_reviewers",
                                "prevent_self_review": False,
                                "wait_timer": None,
                                "reviewers": [
                                    {"type": "User", "reviewer": {"id": 1001, "login": "owner-login"}}
                                ],
                            }
                        ],
                    }
                ]
            },
            "deploy_branches": {
                "github-pages": {
                    "branch_policies": [{"name": "main", "type": "branch"}]
                }
            },
            "rulesets": [
                {
                    "id": 10,
                    "target": "branch",
                    "enforcement": "active",
                    "updated_at": "2026-12-20T00:00:00Z",
                    "conditions": {"ref_name": {"include": ["refs/heads/main"]}},
                    "rules": [{"type": "pull_request"}],
                }
            ],
            "main_rules": {
                "rules": [{"type": "pull_request", "parameters": {}, "ruleset_id": 10}],
                "branch": {
                    "name": "main",
                    "commit": {"sha": "1111111111111111111111111111111111111111"},
                    "protected": False,
                    "protection": {"enabled": False, "url": "https://api.github.com/example"},
                },
            },
            "collaborators": [{"id": 1001, "role_name": "admin", "login": "owner-login"}],
            "invitations": [],
            "deploy_keys": [],
        },
        "example-org/example-ops": {
            "collaborators": [{"id": 1001, "role_name": "admin"}],
            "invitations": [],
            "deploy_keys": [],
        },
        "example-org/example-docs": {
            "collaborators": [{"id": 1001, "role_name": "admin"}],
            "invitations": [],
            "deploy_keys": [],
        },
    }


class FakeAccountApi:
    def __init__(self, *, now: datetime = NOW):
        self.now = now
        self.started = now - timedelta(days=2)
        self.site_ok = True
        self.vm_status = "RUNNING"
        self.vm_id = "1234567890"

        self.state: dict = {"mode": "on", "tokenCheckedAt": format_utc(now)}
        self.generation = 1
        self.write_count = 0
        self.write_conflict = False
        self.write_state_errors: list[Exception | None] = []

        self.config: dict = {
            "slack_webhook_url": "https://example.invalid/slack",
            "healthcheck_url": "https://example.invalid/hc",
            "github_token": "tok_issue_example",
            "github_settings_token": "tok_settings_example",
            "cloudflare_api_token": "tok_cf_example",
        }

        # 監査ログの格納先（resource_name -> list[entry]）
        self.gcp_logs: dict[str, list[dict]] = {
            "projects/example-admin": [],
            "projects/example-prod": [],
            f"billingAccounts/{ACCOUNT_DETECT_DICT['billingAccountId']}": [],
        }
        self.gcp_errors: dict[str, Exception | None] = {}
        self.gcp_split_limit: dict[str, int] = {}  # resource -> 1 区間あたり上限件数
        self.gcp_delay: dict[str, timedelta] = {}
        self.gcp_calls: list[tuple[str, datetime, datetime]] = []

        self.github_data: dict[str, dict] = default_github_data()
        self.github_errors: dict[str, Exception] = {}  # path substring -> Exception
        self.github_exp_header: str | None = None
        self.github_delay: timedelta = timedelta(0)

        self.cloudflare_logs: list[dict] = []
        self.cloudflare_error: Exception | None = None
        self.cloudflare_split_limit: int | None = None
        self.cloudflare_delay: timedelta = timedelta(0)
        self.cloudflare_token_expires: str | None = None
        self.cloudflare_verify_error: Exception | None = None
        self.cloudflare_verify_calls = 0

        self.tailscale_logs: list[dict] = []
        self.tailscale_error: Exception | None = None
        self.tailscale_delay: timedelta = timedelta(0)

        self.slack_messages: list[tuple[datetime, str, list | None]] = []
        self.slack_error: Exception | None = None
        self.pings = 0
        self.issues: list[dict] = []
        self.logs: list[str] = []

    def advance(self, **kwargs) -> None:
        self.now += timedelta(**kwargs)

    def run(self, env: dict | None = None) -> int:
        return handle_request(
            BASE_ENV if env is None else env,
            lambda cfg: self,
            lambda: self.now,
            self.logs.append,
        )

    def check_site(self, url: str) -> tuple[bool, str | None]:
        return (True, None) if self.site_ok else (False, "HTTP 503")

    def get_vm(self) -> dict:
        return {
            "id": self.vm_id,
            "status": self.vm_status,
            "lastStartTimestamp": format_utc(self.started),
        }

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

    # ---- アカウント変更検知用 API ----
    def list_account_audit_logs(
        self,
        resource_name: str,
        start: datetime,
        end: datetime,
        *,
        max_pages: int = 20,
        deadline: datetime | None = None,
    ) -> list[dict]:
        self.gcp_calls.append((resource_name, start, end))
        if resource_name in self.gcp_delay:
            self.now += self.gcp_delay[resource_name]
        if deadline is not None and self.now >= deadline:
            raise AccountDetectDeadlineError("deadline")
        err = self.gcp_errors.get(resource_name)
        if err is not None:
            raise err
        matched = [
            deepcopy(e)
            for e in self.gcp_logs.get(resource_name, [])
            if start <= datetime.fromisoformat(e["timestamp"].replace("Z", "+00:00")) < end
        ]
        limit = self.gcp_split_limit.get(resource_name)
        if limit is not None and len(matched) > limit:
            raise AccountLogPageLimitError("page_limit")
        return matched

    def github_settings_get(
        self,
        path: str,
        token: str,
        *,
        params: dict | None = None,
        paginate: bool = False,
        list_key: str | None = None,
        max_pages: int = 5,
        deadline: datetime | None = None,
    ):
        if self.github_delay:
            self.now += self.github_delay
        if deadline is not None and self.now >= deadline:
            raise AccountDetectDeadlineError("deadline")
        for needle, err in self.github_errors.items():
            if needle in path:
                raise err

        parts = path.strip("/").split("/")
        repo = f"{parts[1]}/{parts[2]}".lower()
        rdata = self.github_data[repo]
        rest = "/".join(parts[3:])
        if rest == "environments":
            return deepcopy(rdata["environments"]), self.github_exp_header
        if rest.startswith("environments/") and rest.endswith("/deployment-branch-policies"):
            env_name = parts[4]
            return deepcopy(rdata["deploy_branches"][env_name]), self.github_exp_header
        if rest == "rulesets":
            return [{"id": r["id"]} for r in rdata["rulesets"]], self.github_exp_header
        if rest.startswith("rulesets/"):
            rid = int(parts[4])
            for r in rdata["rulesets"]:
                if r["id"] == rid:
                    return deepcopy(r), self.github_exp_header
            raise make_http_error(404)
        if rest == "rules/branches/main":
            return deepcopy(rdata["main_rules"]["rules"]), self.github_exp_header
        if rest == "branches/main":
            return deepcopy(rdata["main_rules"]["branch"]), self.github_exp_header
        if rest == "collaborators":
            return deepcopy(rdata["collaborators"]), self.github_exp_header
        if rest == "invitations":
            return deepcopy(rdata["invitations"]), self.github_exp_header
        if rest == "keys":
            return deepcopy(rdata["deploy_keys"]), self.github_exp_header
        raise RuntimeError(f"unexpected path: {path}")

    def list_cloudflare_audit_logs(
        self,
        account_id: str,
        token: str,
        start: datetime,
        end: datetime,
        *,
        max_pages: int = 20,
        deadline: datetime | None = None,
    ) -> list[dict]:
        if self.cloudflare_delay:
            self.now += self.cloudflare_delay
        if deadline is not None and self.now >= deadline:
            raise AccountDetectDeadlineError("deadline")
        if self.cloudflare_error is not None:
            raise self.cloudflare_error
        matched = [
            strip_cloudflare_entry(e)
            for e in self.cloudflare_logs
            if start <= datetime.fromisoformat(e["action"]["time"].replace("Z", "+00:00")) < end
        ]
        if self.cloudflare_split_limit is not None and len(matched) > self.cloudflare_split_limit:
            raise AccountLogPageLimitError("page_limit")
        return matched

    def verify_cloudflare_token(self, token: str, *, deadline: datetime | None = None) -> str | None:
        self.cloudflare_verify_calls += 1
        if self.cloudflare_verify_error is not None:
            raise self.cloudflare_verify_error
        return self.cloudflare_token_expires

    def list_tailscale_config_logs(
        self,
        client_id: str,
        audience: str,
        start: datetime,
        end: datetime,
        *,
        deadline: datetime | None = None,
    ) -> list[dict]:
        if self.tailscale_delay:
            self.now += self.tailscale_delay
        if deadline is not None and self.now >= deadline:
            raise AccountDetectDeadlineError("deadline")
        if self.tailscale_error is not None:
            raise self.tailscale_error
        return [
            deepcopy(e)
            for e in self.tailscale_logs
            if start <= datetime.fromisoformat(e["eventTime"].replace("Z", "+00:00")) < end
        ]


def make_acct_cfg():
    cfg, known = parse_account_detect_env(
        json.dumps(ACCOUNT_DETECT_DICT),
        json.dumps(KNOWN_PRINCIPALS_LIST),
    )
    assert cfg is not None
    return cfg, known


class AccountDetectClassificationTest(unittest.TestCase):
    def test_GoogleCloudの検知対象操作をすべて通知し週次や自動処理や攻撃者SAを正しく判定する(self):
        cfg, known = make_acct_cfg()
        t = NOW - timedelta(minutes=2)

        # 検知対象の操作（すべて notify）
        notify_entries = [
            gcp_entry(
                "iam-add",
                t,
                method="SetIamPolicy",
                service="cloudresourcemanager.googleapis.com",
                resource="projects/example-admin",
                service_data={
                    "policyDelta": {
                        "bindingDeltas": [
                            {"action": "ADD", "role": "roles/editor", "member": "user:other@example.invalid"}
                        ]
                    }
                },
            ),
            gcp_entry(
                "gcs-iam",
                t,
                method="storage.setIamPermissions",
                service="storage.googleapis.com",
                resource="projects/_/buckets/example-bucket",
                service_data={
                    "nested": {
                        "policyDelta": {
                            "bindingDeltas": [
                                {"action": "ADD", "role": "roles/storage.objectAdmin", "member": "user:other@example.invalid"}
                            ]
                        }
                    }
                },
            ),
            gcp_entry(
                "iam-no-delta",
                t,
                method="google.iam.v1.IAMPolicy.SetIamPolicy",
                service="run.googleapis.com",
                resource="projects/example-admin/locations/us-west1/services/ops-watch",
            ),
            gcp_entry(
                "role-add",
                t,
                method="google.iam.admin.v1.UpdateRole",
                service="iam.googleapis.com",
                resource="projects/example-admin/roles/customRole",
                metadata={"addedPermissions": ["compute.instances.start"]},
            ),
            gcp_entry(
                "role-no-delta",
                t,
                method="google.iam.admin.v1.UpdateRole",
                service="iam.googleapis.com",
                resource="projects/example-admin/roles/customRole",
            ),
            gcp_entry(
                "role-undelete",
                t,
                method="google.iam.admin.v1.UndeleteRole",
                service="iam.googleapis.com",
                resource="projects/example-admin/roles/customRole",
            ),
            gcp_entry(
                "wif-create",
                t,
                method="google.iam.v1.WorkloadIdentityPools.CreateWorkloadIdentityPoolProvider",
                service="iam.googleapis.com",
                resource="projects/111111111111/locations/global/workloadIdentityPools/p/providers/g",
            ),
            gcp_entry(
                "wif-update",
                t,
                method="google.iam.v1.WorkloadIdentityPools.UpdateWorkloadIdentityPoolProvider",
                service="iam.googleapis.com",
                resource="projects/111111111111/locations/global/workloadIdentityPools/p/providers/g",
            ),
            gcp_entry(
                "sa-key-create",
                t,
                method="google.iam.admin.v1.CreateServiceAccountKey",
                service="iam.googleapis.com",
                resource="projects/example-admin/serviceAccounts/sa@example-admin.iam.gserviceaccount.com",
            ),
            gcp_entry(
                "sa-key-upload",
                t,
                method="google.iam.admin.v1.UploadServiceAccountKey",
                service="iam.googleapis.com",
                resource="projects/example-admin/serviceAccounts/sa@example-admin.iam.gserviceaccount.com",
            ),
            gcp_entry(
                "meta-ssh",
                t,
                method="v1.compute.instances.setMetadata",
                service="compute.googleapis.com",
                resource="projects/example-prod/zones/us-west1-b/instances/example-web",
                metadata={"modifiedMetadataKeys": ["ssh-keys"]},
            ),
            gcp_entry(
                "meta-project-serial",
                t,
                method="beta.compute.projects.setCommonInstanceMetadata",
                service="compute.googleapis.com",
                resource="projects/example-prod",
                metadata={"addedMetadataKeys": ["serial-port-enable"]},
            ),
            gcp_entry(
                "meta-unknown-no-op",
                t,
                method="v1.compute.instances.setMetadata",
                service="compute.googleapis.com",
                resource="projects/example-prod/zones/us-west1-b/instances/example-web",
            ),
            gcp_entry(
                "unknown-principal",
                t,
                method="v1.compute.instances.start",
                service="compute.googleapis.com",
                principal="intruder@evil.example",
            ),
            gcp_entry(
                "empty-principal",
                t,
                method="v1.compute.instances.start",
                service="compute.googleapis.com",
                principal="",
            ),
            gcp_entry(
                "unknown-failed",
                t,
                method="v1.compute.instances.stop",
                service="compute.googleapis.com",
                principal="intruder@evil.example",
                status_code=7,
            ),
            gcp_entry(
                "attacker-sa-wrong-num",
                t,
                method="v1.compute.instances.start",
                service="compute.googleapis.com",
                principal="service-999999999999@gcp-sa-cloudbuild.iam.gserviceaccount.com",
            ),
            gcp_entry(
                "attacker-sa-wrong-proj",
                t,
                method="v1.compute.instances.start",
                service="compute.googleapis.com",
                principal="x@attacker-proj.iam.gserviceaccount.com",
            ),
            gcp_entry(
                "attacker-sa-unknown-domain",
                t,
                method="v1.compute.instances.start",
                service="compute.googleapis.com",
                principal="service-111111111111@custom-attacker.iam.gserviceaccount.com",
            ),
        ]
        res = evaluate_gcp_logs(
            notify_entries,
            source="gcp_admin",
            config=cfg,
            known_principals=known,
            now=NOW,
        )
        self.assertEqual(len(res), len(notify_entries))
        self.assertTrue(all(c.action == "notify" and c.category == 5 for c in res))

        # 請求先アカウント：付与と紐付けは notify、billing-guard の Assign と Disable は weekly
        billing_entries = [
            gcp_entry(
                "b-iam-add",
                t,
                method="SetIamPolicy",
                service="cloudbilling.googleapis.com",
                resource="billingAccounts/012345-6789AB-CDEF01",
                service_data={
                    "policyDelta": {
                        "bindingDeltas": [
                            {"action": "ADD", "role": "roles/billing.admin", "member": "user:other@example.invalid"}
                        ]
                    }
                },
            ),
            gcp_entry(
                "b-assign-user",
                t,
                method="google.cloud.billing.v1.CloudBilling.AssignResourceToBillingAccount",
                service="cloudbilling.googleapis.com",
                principal=OWNER_EMAIL,
            ),
            gcp_entry(
                "b-assign-guard",
                t,
                method="google.cloud.billing.v1.CloudBilling.AssignResourceToBillingAccount",
                service="cloudbilling.googleapis.com",
                principal=BILLING_SA,
            ),
            gcp_entry(
                "b-disable",
                t,
                method="google.cloud.billing.v1.CloudBilling.DisableResourceBilling",
                service="cloudbilling.googleapis.com",
                principal=OWNER_EMAIL,
            ),
        ]
        b_res = evaluate_gcp_logs(
            billing_entries,
            source="gcp_billing",
            config=cfg,
            known_principals=known,
            now=NOW,
        )
        self.assertEqual([c.action for c in b_res], ["notify", "notify", "weekly", "weekly"])
        self.assertTrue(all(c.target_type == "請求先アカウント" for c in b_res))

        # 週次（通知しない）操作
        weekly_entries = [
            gcp_entry(
                "remove-only",
                t,
                method="SetIamPolicy",
                service_data={
                    "policyDelta": {
                        "bindingDeltas": [
                            {"action": "REMOVE", "role": "roles/viewer", "member": "user:other@example.invalid"}
                        ]
                    }
                },
            ),
            gcp_entry(
                "meta-other",
                t,
                method="v1.compute.instances.setMetadata",
                service="compute.googleapis.com",
                metadata={"modifiedMetadataKeys": ["google-logging-enabled"]},
            ),
            gcp_entry(
                "known-failed",
                t,
                method="SetIamPolicy",
                principal=OWNER_EMAIL,
                status_code=7,
            ),
            gcp_entry(
                "sa-to-sa-grant",
                t,
                method="SetIamPolicy",
                principal="service-agent-manager@system.gserviceaccount.com",
                service_data={
                    "policyDelta": {
                        "bindingDeltas": [
                            {
                                "action": "ADD",
                                "role": "roles/run.serviceAgent",
                                "member": "serviceAccount:service-111111111111@serverless-robot-prod.iam.gserviceaccount.com",
                            }
                        ]
                    }
                },
            ),
            gcp_entry(
                "legacy-sa-other",
                t,
                method="v1.compute.instances.list",
                service="compute.googleapis.com",
                principal="222222222222@cloudservices.gserviceaccount.com",
            ),
        ]
        w_res = evaluate_gcp_logs(
            weekly_entries,
            source="gcp_prod",
            config=cfg,
            known_principals=known,
            now=NOW,
        )
        self.assertEqual([c.action for c in w_res], ["weekly"] * len(weekly_entries))

        # setMetadata の開始エントリだけでキー不明：15 分未満は pending、15 分経過または last=True なら notify
        pending_entry = [
            gcp_entry(
                "meta-start",
                NOW - timedelta(minutes=10),
                method="v1.compute.instances.setMetadata",
                service="compute.googleapis.com",
                op_id="op-meta-1",
                op_first=True,
                op_last=False,
            )
        ]
        p_res = evaluate_gcp_logs(pending_entry, source="gcp_prod", config=cfg, known_principals=known, now=NOW)
        self.assertEqual([c.action for c in p_res], ["pending"])

        p_after_15m = evaluate_gcp_logs(
            pending_entry,
            source="gcp_prod",
            config=cfg,
            known_principals=known,
            now=NOW + timedelta(minutes=5),
        )
        self.assertEqual([c.action for c in p_after_15m], ["notify"])

    def test_GitHubの検知対象項目とmain保護の統合とコミットSHA無視と未取得項目の保護(self):
        cfg, _ = make_acct_cfg()
        initial = default_github_data()
        cls0, snap0 = evaluate_github_settings(initial, {}, config=cfg, now=NOW)
        self.assertEqual(cls0, [])

        # コミット SHA だけが変わっても main_rules は通知しない
        same_but_commit = deepcopy(initial)
        same_but_commit["example-org/example-site"]["main_rules"]["branch"]["commit"]["sha"] = "2" * 40
        cls_commit, snap1 = evaluate_github_settings(same_but_commit, snap0, config=cfg, now=NOW + timedelta(minutes=5))
        self.assertEqual(cls_commit, [])
        self.assertEqual(snap1, snap0)

        # 全項目を変更する（rulesets と main_rules の両方が変わったら 1 件にまとめる）
        changed = deepcopy(initial)
        changed["example-org/example-site"]["environments"]["environments"][0]["can_admins_bypass"] = True
        changed["example-org/example-site"]["environments"]["environments"][0]["updated_at"] = format_utc(NOW + timedelta(minutes=3))
        changed["example-org/example-site"]["deploy_branches"]["github-pages"]["branch_policies"].append(
            {"name": "dev", "type": "branch"}
        )
        changed["example-org/example-site"]["rulesets"][0]["enforcement"] = "disabled"
        changed["example-org/example-site"]["rulesets"][0]["updated_at"] = format_utc(NOW + timedelta(minutes=4))
        changed["example-org/example-site"]["main_rules"]["rules"] = []
        changed["example-org/example-site"]["collaborators"].append({"id": 2002, "role_name": "write"})
        changed["example-org/example-site"]["invitations"].append({"id": 3003, "permissions": "write"})
        changed["example-org/example-ops"]["deploy_keys"].append({"id": 4004, "read_only": False})

        cls_changed, snap2 = evaluate_github_settings(
            changed,
            snap1,
            config=cfg,
            now=NOW + timedelta(minutes=5),
            prev_covered_until=NOW,
        )
        ops = sorted((c.operation, c.target_type) for c in cls_changed)
        self.assertEqual(
            ops,
            sorted([
                ("デプロイ用の承認者の変更", "公開リポジトリ"),
                ("デプロイできるブランチの変更", "公開リポジトリ"),
                ("main の保護の変更", "公開リポジトリ"),
                ("共同編集者の変更", "公開リポジトリ"),
                ("招待の変更", "公開リポジトリ"),
                ("デプロイキーの変更", "非公開リポジトリ"),
            ]),
        )
        env_cls = next(c for c in cls_changed if c.operation == "デプロイ用の承認者の変更")
        self.assertEqual(env_cls.occurred_at, NOW + timedelta(minutes=3))

        # 読めなかった項目（fetched に含めない）は前のハッシュを保持し通知しない
        partial_cls, snap3 = evaluate_github_settings(
            {"example-org/example-site": {"deploy_keys": [{"id": 9999, "read_only": True}]}},
            snap2,
            config=cfg,
            now=NOW + timedelta(minutes=10),
        )
        self.assertEqual(len(partial_cls), 1)
        self.assertEqual(partial_cls[0].operation, "デプロイキーの変更")
        self.assertEqual(
            snap3["example-org/example-site"]["environments"],
            snap2["example-org/example-site"]["environments"],
        )

    def test_CloudflareのURIセグメント判定とproductフォールバックと週次除外(self):
        cfg, _ = make_acct_cfg()
        t = NOW - timedelta(minutes=1)
        entries = [
            cf_entry("t1", t, uri="/client/v4/user/tokens?foo=1", product="other"),
            cf_entry("t2", t, uri="/accounts/abc/tokens/tok1", product="other"),
            cf_entry("m1", t, uri="/accounts/abc/members", product="members"),
            cf_entry("d1", t, uri="/zones/z1/dns_records/r1", product="dns"),
            cf_entry("w1", t, uri="/accounts/abc/workers/scripts/s1", product="workers"),
            cf_entry("w2", t, uri="/zones/z1/workers/routes", product="workers"),
            cf_entry("fb1", t, uri="/unknown/path", product="api_tokens_v2"),
            # 以下は週次
            cf_entry("bad-prefix", t, uri="/user/tokensx", product="other"),
            cf_entry("view-op", t, uri="/accounts/abc/members", action_type="view"),
            cf_entry("get-op", t, uri="/accounts/abc/members", method="GET"),
            cf_entry("fail-res", t, uri="/accounts/abc/members", action_result="failure"),
            cf_entry("fail-403", t, uri="/accounts/abc/members", status_code=403),
            cf_entry("other-op", t, uri="/accounts/abc/rules", product="rules"),
        ]
        res = evaluate_cloudflare_logs(entries, config=cfg, now=NOW)
        notified = [(c.operation, c.target_type) for c in res if c.action == "notify"]
        self.assertEqual(
            notified,
            [
                ("API トークンの変更", "アカウント"),
                ("API トークンの変更", "アカウント"),
                ("メンバーの変更", "アカウント"),
                ("DNS の変更", "ゾーン"),
                ("Worker の変更", "アカウント"),
                ("Worker の変更", "ゾーン"),
                ("API トークンの変更", "アカウント"),
            ],
        )
        weekly_ids = [c.key for c in res if c.action == "weekly"]
        self.assertEqual(
            weekly_ids,
            ["cf:bad-prefix", "cf:view-op", "cf:get-op", "cf:fail-res", "cf:fail-403", "cf:other-op"],
        )

    def test_Tailscaleの検知対象操作とエラーや対象外操作の週次判定(self):
        cfg, _ = make_acct_cfg()
        t = NOW - timedelta(minutes=1)
        entries = [
            ts_entry("g1", t, action="CREATE", target_type="NODE"),
            ts_entry("g2", t, action="CREATE", target_type="USER"),
            ts_entry("g3", t, action="APPROVE", target_type="USER"),
            ts_entry("g4", t, action="CREATE", target_type="INVITE", target_property="TAILNET_INVITE"),
            ts_entry("g5", t, action="ACCEPT", target_type="INVITE", target_property="TAILNET_INVITE"),
            ts_entry("g6", t, action="UPDATE", target_type="TAILNET", target_property="ACL"),
            # 以下は週次
            ts_entry("g7", t, action="CREATE", target_type="NODE", error="permission denied"),
            ts_entry("g8", t, action="CREATE", target_type="INVITE", target_property="SHARE_INVITE"),
            ts_entry("g9", t, action="CREATE", target_type="API_KEY"),
            ts_entry("g10", t, action="UPDATE", target_type="NODE", target_property="KEY_EXPIRY"),
        ]
        res = evaluate_tailscale_logs(entries, config=cfg, now=NOW)
        notified = [(c.operation, c.target_type) for c in res if c.action == "notify"]
        self.assertEqual(
            notified,
            [
                ("端末の追加", "tailnet"),
                ("ユーザーの追加", "tailnet"),
                ("ユーザーの追加", "tailnet"),
                ("ユーザーの追加", "tailnet"),
                ("ユーザーの追加", "tailnet"),
                ("ACL の変更", "tailnet"),
            ],
        )
        self.assertEqual(sum(1 for c in res if c.action == "weekly"), 4)


class AccountDetectWorkflowTest(unittest.TestCase):
    def test_初回は通知せずsimulateからonに切り替えても同じ変更を二重通知しない(self):
        sim_env = BASE_ENV | {"MODE": "simulate"}
        api = FakeAccountApi()
        # 有効化前の過去ログは初回でも次回でも通知しない
        api.gcp_logs["projects/example-admin"].append(
            gcp_entry("before-enable", NOW - timedelta(minutes=30), method="google.iam.admin.v1.CreateServiceAccountKey", service="iam.googleapis.com")
        )
        self.assertEqual(api.run(sim_env), 200)
        self.assertEqual((len(api.slack_messages), api.pings), (0, 1))

        # simulate 中に新しい変更と guard 権限削除が起きたら通知する
        api.advance(minutes=5)
        t_ev = api.now - timedelta(minutes=1)
        api.gcp_logs["projects/example-admin"].extend([
            gcp_entry("after-enable", t_ev, method="google.iam.admin.v1.CreateServiceAccountKey", service="iam.googleapis.com"),
            gcp_entry(
                "sim-guard-rem",
                t_ev,
                method="SetIamPolicy",
                resource="projects/example-admin",
                service_data={
                    "policyDelta": {
                        "bindingDeltas": [
                            {"action": "REMOVE", "role": "roles/viewer", "member": f"serviceAccount:{WATCH_SA}"}
                        ]
                    }
                },
            ),
        ])
        self.assertEqual(api.run(sim_env), 200)
        self.assertEqual(len(api.slack_messages), 1)
        api.advance(minutes=10)
        self.assertEqual(api.run(sim_env), 200)
        self.assertEqual(len(api.slack_messages), 2)
        self.assertIn("ops-watch の権限が外されました", api.slack_messages[1][1])

        # on に切り替えても B の同じ変更は再通知せず、外れたままの guardLost だけもう一度通知する
        api.advance(minutes=5)
        self.assertEqual(api.run(BASE_ENV), 200)
        self.assertEqual(len(api.slack_messages), 3)
        self.assertIn("ops-watch の権限が外されました", api.slack_messages[2][1])
        self.assertNotIn("テスト", api.slack_messages[2][1])

    def test_遅延ログと重複とページ分割と3日および8日停止後の再開と状態保存失敗で見逃しも二重通知もない(self):
        # 1) 遅延到着・重複・ページ分割・状態保存失敗
        api = FakeAccountApi()
        self.assertEqual(api.run(), 200)

        # 一度 2 時間後まで読み終えて coveredUntil を進める
        api.advance(hours=2)
        self.assertEqual(api.run(), 200)

        # さらに 2 時間後に、前回の coveredUntil より前（3 時間前・enabledAt より後）の遅延ログが届く
        api.advance(hours=2)
        t_late = api.now - timedelta(hours=3)
        # ページ分割を起こすため 1 区間上限を 2 件にし、3 件のログ（うち 1 件重複）を入れる
        api.gcp_split_limit["projects/example-admin"] = 2
        dup_entry = gcp_entry("dup-1", t_late + timedelta(seconds=10), method="google.iam.admin.v1.CreateServiceAccountKey", service="iam.googleapis.com")
        api.gcp_logs["projects/example-admin"].extend([
            gcp_entry("k-1", t_late, method="google.iam.admin.v1.CreateServiceAccountKey", service="iam.googleapis.com"),
            dup_entry,
            deepcopy(dup_entry),
            gcp_entry("k-3", t_late + timedelta(seconds=20), method="google.iam.admin.v1.CreateServiceAccountKey", service="iam.googleapis.com"),
        ])
        # 状態保存に失敗した回は通知しない
        api.write_conflict = True
        self.assertEqual(api.run(), 500)
        self.assertEqual(len(api.slack_messages), 0)

        # 次の回で状態保存が成功すれば 1 回だけ通知され、重複は 3 件にまとまる
        api.write_conflict = False
        api.advance(minutes=5)
        self.assertEqual(api.run(), 200)
        self.assertEqual(len(api.slack_messages), 1)
        details = api.slack_messages[0][2][1]["text"]["text"]
        self.assertIn("3 件", details)

        # 次の実行で 24 時間読み直しても二重通知しない
        api.advance(minutes=5)
        self.assertEqual(api.run(), 200)
        self.assertEqual(len(api.slack_messages), 1)

        # 2) 3 日停止後と 8 日停止後の再開（1 日ずつ区切って見逃しも二重通知もない）
        for gap_days in (3, 8):
            with self.subTest(gap_days=gap_days):
                b = FakeAccountApi()
                self.assertEqual(b.run(), 200)
                for day in range(1, gap_days + 1):
                    b.tailscale_logs.append(
                        ts_entry(
                            f"day-{day}",
                            NOW + timedelta(days=day, hours=-1),
                            action="CREATE",
                            target_type="NODE",
                        )
                    )
                b.advance(days=gap_days)
                self.assertEqual(b.run(), 200)
                self.assertEqual(len(b.slack_messages), 1)
                self.assertIn(f"{gap_days} 件", b.slack_messages[0][2][1]["text"]["text"])

                # 直後の再実行で二重通知しない
                b.advance(minutes=5)
                self.assertEqual(b.run(), 200)
                self.assertEqual(len(b.slack_messages), 1)

    def test_40件の権限付与が1通の数行にまとまりロール名フォーマットも仕様どおり(self):
        api = FakeAccountApi()
        self.assertEqual(api.run(), 200)
        api.advance(minutes=5)
        for i in range(40):
            role = "roles/run.invoker" if i < 20 else "roles/viewer"
            api.gcp_logs["projects/example-admin"].append(
                gcp_entry(
                    f"grant-{i}",
                    api.now - timedelta(minutes=2) + timedelta(seconds=i),
                    method="SetIamPolicy",
                    service="cloudresourcemanager.googleapis.com",
                    resource="projects/example-admin",
                    service_data={
                        "policyDelta": {
                            "bindingDeltas": [
                                {"action": "ADD", "role": role, "member": f"user:u{i}@example.invalid"}
                            ]
                        }
                    },
                )
            )
        self.assertEqual(api.run(), 200)
        self.assertEqual(len(api.slack_messages), 1)
        details = api.slack_messages[0][2][1]["text"]["text"]
        self.assertEqual(len(details.splitlines()), 1)
        self.assertIn("Google Cloud：権限の付与（管理用プロジェクト）40 件（roles/run.invoker ほか）", details)

    def test_1ソースが失敗やタイムアウトや認証エラーでも他ソースは検知しハートビートを送り条件到達で1回通知し復旧をIssueに書く(self):
        api = FakeAccountApi()
        self.assertEqual(api.run(), 200)

        # Cloudflare 401（1 回目）、Tailscale 503（1 回目）、GitHub 403 レート制限（auth ではない）
        api.advance(minutes=5)
        api.cloudflare_error = make_http_error(401)
        api.tailscale_error = make_http_error(503)
        api.github_errors["/environments"] = make_http_error(
            403, headers={"X-RateLimit-Remaining": "0"}, text="API rate limit exceeded"
        )
        # GCP は正常に検知できる
        api.gcp_logs["projects/example-prod"].append(
            gcp_entry("prod-key-1", api.now - timedelta(minutes=1), method="google.iam.admin.v1.CreateServiceAccountKey", service="iam.googleapis.com")
        )
        self.assertEqual(api.run(), 200)
        self.assertEqual(api.pings, 2)  # ハートビートは止まらない
        # GCP の B 通知だけが送られ、まだ E 通知（検知できていない）は送られない
        self.assertEqual(len(api.slack_messages), 1)
        self.assertIn("アカウントの権限・重要な設定が変更されました", api.slack_messages[0][1])
        self.assertEqual(api.state["accountDetect"]["sources"]["github"]["failing"]["kind"], "other")

        # 5 分後：Cloudflare 401 が 2 回連続 → 1 回だけ通知、GitHub と Tailscale はまだ 30 分未満なので通知しない
        api.advance(minutes=5)
        self.assertEqual(api.run(), 200)
        self.assertEqual(api.pings, 3)
        self.assertEqual(len(api.slack_messages), 2)
        self.assertIn("Cloudflare での権限・設定の変更を検知できていません", api.slack_messages[1][1])
        self.assertIn("認証に失敗した（HTTP 401）", api.slack_messages[1][1])
        gap_issue = next(i for i in api.issues if "アカウントの変更を検知できていません" in i["title"])

        # さらに 5 分後：Cloudflare は通知済みなので再通知せず count も増えない
        count_after_notify = api.state["accountDetect"]["sources"]["cloudflare"]["failing"]["count"]
        api.advance(minutes=5)
        self.assertEqual(api.run(), 200)
        self.assertEqual(len(api.slack_messages), 2)
        self.assertEqual(
            api.state["accountDetect"]["sources"]["cloudflare"]["failing"]["count"],
            count_after_notify,
        )

        # 開始から 30 分経過：GitHub（レート制限）と Tailscale（503）が 1 通にまとまって通知される
        api.advance(minutes=20)
        self.assertEqual(api.run(), 200)
        self.assertEqual(len(api.slack_messages), 3)
        self.assertIn("GitHub", api.slack_messages[2][1])
        self.assertIn("Tailscale", api.slack_messages[2][1])
        self.assertIn("30 分以上読み取れない", api.slack_messages[2][1])

        # 全部復旧したら Issue に復旧を書く
        api.cloudflare_error = None
        api.tailscale_error = None
        api.github_errors.clear()
        api.advance(minutes=5)
        self.assertEqual(api.run(), 200)
        self.assertTrue(any("復旧" in c for c in gap_issue["comments"]))

        # 24 時間以内の再発（Cloudflare 401 × 2）は Slack に送らず Issue に追記する
        api.cloudflare_error = make_http_error(401)
        api.advance(hours=1)
        self.assertEqual(api.run(), 200)
        api.advance(minutes=5)
        self.assertEqual(api.run(), 200)
        self.assertEqual(len(api.slack_messages), 3)
        self.assertTrue(any("再び検知できていません" in c for c in gap_issue["comments"]))

    def test_Tailscaleトークン交換400は認証エラー扱いになりGitHub状態破損は即通知して次回復旧する(self):
        api = FakeAccountApi()
        self.assertEqual(api.run(), 200)

        api.advance(minutes=5)
        api.tailscale_error = TailscaleTokenExchangeError(400)
        api.state["accountDetect"]["sources"]["github"] = "corrupted"
        self.assertEqual(api.run(), 200)
        # GitHub 破損はその回で即座に通知される
        self.assertEqual(len(api.slack_messages), 1)
        self.assertIn("前回の設定の記録を読めず、比べられなかった", api.slack_messages[0][1])

        # 次回：GitHub は復旧、Tailscale は 2 回連続の 400 で認証エラー通知
        api.advance(minutes=5)
        self.assertEqual(api.run(), 200)
        self.assertEqual(len(api.slack_messages), 2)
        self.assertIn("Tailscale", api.slack_messages[1][1])
        self.assertIn("認証に失敗した（HTTP 400）", api.slack_messages[1][1])
        self.assertIsNone(api.state["accountDetect"]["sources"]["github"]["failing"])

    def test_止める仕組みの権限が外されたら10分後に通知し元に戻ったらIssueに書き付け直しでは通知しない(self):
        api = FakeAccountApi()
        self.assertEqual(api.run(), 200)

        # 1) 1 回の apply での付け直し（同一記録）と、2 回の実行にまたがる付け直し（10 分以内）は通知しない
        api.advance(minutes=5)
        t0 = api.now - timedelta(minutes=1)
        api.gcp_logs["projects/example-prod"].extend([
            gcp_entry(
                "same-entry-readd",
                t0,
                method="SetIamPolicy",
                resource="projects/example-prod",
                service_data={
                    "policyDelta": {
                        "bindingDeltas": [
                            {"action": "REMOVE", "role": "roles/viewer", "member": f"serviceAccount:{EGRESS_SA}"},
                            {"action": "ADD", "role": "roles/viewer", "member": f"serviceAccount:{EGRESS_SA}"},
                        ]
                    }
                },
            ),
            gcp_entry(
                "cross-run-remove",
                t0,
                method="google.iam.admin.v1.UpdateRole",
                service="iam.googleapis.com",
                resource="projects/example-prod/roles/egressStopVm",
                metadata={"removedPermissions": ["compute.instances.stop"]},
            ),
        ])
        self.assertEqual(api.run(), 200)
        # B 通知（same-entry-readd の ADD）は 1 通出るが、E 通知（権限が外された）は出ない
        guard_msgs = [m for _, m, _ in api.slack_messages if "の権限が外されました" in m]
        self.assertEqual(guard_msgs, [])

        # 5 分後に付け直された（10 分未満）→ E 通知は出ない
        api.advance(minutes=5)
        api.gcp_logs["projects/example-prod"].append(
            gcp_entry(
                "cross-run-readd",
                api.now - timedelta(minutes=1),
                method="google.iam.admin.v1.UpdateRole",
                service="iam.googleapis.com",
                resource="projects/example-prod/roles/egressStopVm",
                metadata={"addedPermissions": ["compute.instances.stop"]},
            )
        )
        self.assertEqual(api.run(), 200)
        self.assertEqual(api.state["accountDetect"]["guardLost"], {})
        guard_msgs = [m for _, m, _ in api.slack_messages if "の権限が外されました" in m]
        self.assertEqual(guard_msgs, [])

        # 2) 外されたまま 10 分以上経過（REMOVE + DeleteRole）→ 1 通にまとめて通知し、元に戻ったら Issue に復旧を書く
        api.advance(minutes=5)
        t_rem = api.now - timedelta(minutes=1)
        api.gcp_logs["projects/example-prod"].extend([
            gcp_entry(
                "perm-rem-1",
                t_rem,
                method="SetIamPolicy",
                resource="projects/example-prod",
                service_data={
                    "policyDelta": {
                        "bindingDeltas": [
                            {"action": "REMOVE", "role": "roles/compute.viewer", "member": f"serviceAccount:{BILLING_SA}"}
                        ]
                    }
                },
            ),
            gcp_entry(
                "perm-del-role",
                t_rem,
                method="google.iam.admin.v1.DeleteRole",
                service="iam.googleapis.com",
                resource="projects/example-prod/roles/opsWatchStopVm",
            ),
        ])
        self.assertEqual(api.run(), 200)
        self.assertEqual(len(api.state["accountDetect"]["guardLost"]), 2)
        guard_msgs = [m for _, m, _ in api.slack_messages if "の権限が外されました" in m]
        self.assertEqual(guard_msgs, [])

        # 10 分経過後に 1 通で通知され、guard_permission Issue が作られる
        api.advance(minutes=10)
        self.assertEqual(api.run(), 200)
        guard_msgs = [m for _, m, _ in api.slack_messages if "の権限が外されました" in m]
        self.assertEqual(len(guard_msgs), 1)
        self.assertIn("billing-guard、ops-watch の権限が外されました", guard_msgs[0])
        self.assertIn("roles/compute.viewer、カスタムロール", guard_msgs[0])
        g_issue = next(i for i in api.issues if "止める仕組みの権限が外されました" in i["title"])
        self.assertNotIn("メモリの使用量", g_issue["body"])

        # 1 つだけ戻してもまだ復旧ではない
        api.advance(minutes=5)
        api.gcp_logs["projects/example-prod"].append(
            gcp_entry(
                "perm-restore-1",
                api.now - timedelta(minutes=1),
                method="SetIamPolicy",
                resource="projects/example-prod",
                service_data={
                    "policyDelta": {
                        "bindingDeltas": [
                            {"action": "ADD", "role": "roles/compute.viewer", "member": f"serviceAccount:{BILLING_SA}"}
                        ]
                    }
                },
            )
        )
        self.assertEqual(api.run(), 200)
        self.assertEqual(g_issue["comments"], [])

        # 残りも UndeleteRole で元に戻ったら Issue に復旧を書く
        api.advance(minutes=5)
        api.gcp_logs["projects/example-prod"].append(
            gcp_entry(
                "perm-restore-2",
                api.now - timedelta(minutes=1),
                method="google.iam.admin.v1.UndeleteRole",
                service="iam.googleapis.com",
                resource="projects/example-prod/roles/opsWatchStopVm",
            )
        )
        self.assertEqual(api.run(), 200)
        self.assertEqual(api.state["accountDetect"]["guardLost"], {})
        self.assertTrue(any("復旧" in c for c in g_issue["comments"]))

    def test_通知とIssueとログと状態にメールやIPや名前やCloudflare本文が出ない(self):
        secret_email = "secret-user@private.example"
        secret_ip = "198." + "51.100.77"
        secret_name = "SUPER_SECRET_MACHINE_NAME_42"
        secret_cf_body = "CF_SECRET_TOKEN_VALUE_XYZ987"
        secret_resource = "projects/example-admin/serviceAccounts/secret-sa-name-99"

        api = FakeAccountApi()
        self.assertEqual(api.run(), 200)
        api.advance(minutes=5)
        t = api.now - timedelta(minutes=1)
        api.gcp_logs["projects/example-admin"].append(
            gcp_entry(
                "leak-gcp",
                t,
                method="SetIamPolicy",
                resource=secret_resource,
                principal=secret_email,
                service_data={
                    "policyDelta": {
                        "bindingDeltas": [
                            {"action": "REMOVE", "role": "roles/viewer", "member": f"serviceAccount:{EGRESS_SA}"}
                        ]
                    },
                    "extraIp": secret_ip,
                },
            )
        )
        api.cloudflare_logs.append(
            cf_entry(
                "leak-cf",
                t,
                uri="/user/tokens",
                request_body={"value": secret_cf_body, "ip": secret_ip},
                response_body={"token": secret_cf_body, "email": secret_email},
            )
        )
        api.tailscale_logs.append(
            ts_entry("leak-ts", t, action="CREATE", target_type="NODE", target_name=secret_name)
        )

        self.assertEqual(api.run(), 200)
        api.advance(minutes=10)
        self.assertEqual(api.run(), 200)

        all_outputs = "\n".join([
            *api.logs,
            json.dumps(api.state, ensure_ascii=False),
            *(msg + "\n" + json.dumps(blks, ensure_ascii=False) for _, msg, blks in api.slack_messages),
            *(i["title"] + "\n" + i["body"] + "\n" + "\n".join(i["comments"]) for i in api.issues),
        ])
        for forbidden in (secret_email, secret_ip, secret_name, secret_cf_body, secret_resource):
            self.assertNotIn(forbidden, all_outputs)

    def test_GitHubとCloudflareのトークン期限7日未満で1回通知し確認失敗は検知失敗に数えない(self):
        api = FakeAccountApi()
        exp_soon = NOW + timedelta(days=5)
        api.github_exp_header = exp_soon.strftime("%Y-%m-%d %H:%M:%S UTC")
        api.cloudflare_verify_error = make_http_error(503)

        self.assertEqual(api.run(), 200)
        # GitHub 設定トークンの期限通知が 1 通送られ、Cloudflare verify 失敗は failing に数えない
        self.assertEqual(len(api.slack_messages), 1)
        self.assertIn("GitHub の設定を読むトークンの期限まで 7 日を切りました", api.slack_messages[0][1])
        self.assertIsNone(api.state["accountDetect"]["sources"]["cloudflare"]["failing"])
        self.assertEqual(api.pings, 1)

        # 次回 Cloudflare verify が回復して 6 日後の期限を返す → Cloudflare だけ通知（GitHub は再通知しない）
        api.advance(minutes=5)
        api.cloudflare_verify_error = None
        api.cloudflare_token_expires = format_utc(NOW + timedelta(days=6))
        self.assertEqual(api.run(), 200)
        self.assertEqual(len(api.slack_messages), 2)
        self.assertIn("Cloudflare の API トークンの期限まで 7 日を切りました", api.slack_messages[1][1])

        # 同日の次回は verify を再度呼ばない
        calls_before = api.cloudflare_verify_calls
        api.advance(hours=1)
        self.assertEqual(api.run(), 200)
        self.assertEqual(api.cloudflare_verify_calls, calls_before)
        self.assertEqual(len(api.slack_messages), 2)

    def test_設定の検証とparse_notifyの任意トークンとConfigのrepr非表示と文面一致(self):
        cfg = parse_env(BASE_ENV)
        cfg_repr = repr(cfg)
        self.assertNotIn(OWNER_EMAIL, cfg_repr)
        self.assertNotIn(ACCOUNT_DETECT_DICT["cloudflareAccountId"], cfg_repr)
        self.assertNotIn(ACCOUNT_DETECT_DICT["billingAccountId"], cfg_repr)

        # gcp_billing だけ有効（gcp なし）はエラー
        bad_billing = deepcopy(ACCOUNT_DETECT_DICT)
        bad_billing["services"] = ["gcp_billing"]
        with self.assertRaises(ValueError):
            parse_env(BASE_ENV | {"ACCOUNT_DETECT": json.dumps(bad_billing)})

        # 有効にしていないサービスの値は空でも通る
        only_ts = {"services": ["tailscale"], "tailscaleClientId": "cid", "tailscaleAudience": "aud", "cloudflareAccountId": ""}
        ts_cfg = parse_env(BASE_ENV | {"ACCOUNT_DETECT": json.dumps(only_ts), "KNOWN_PRINCIPALS": "[]"})
        self.assertEqual(ts_cfg.account_detect.services, frozenset({"tailscale"}))

        # parse_notify は任意のトークンが欠落・空・非文字列でも None にしエラーにしない
        parsed = parse_notify({
            "slack_webhook_url": "https://example.invalid/slack",
            "healthcheck_url": "https://example.invalid/hc",
            "github_token": "tok_ok",
            "github_settings_token": "   ",
            "cloudflare_api_token": 12345,
        })
        self.assertIsNone(parsed["github_settings_token"])
        self.assertIsNone(parsed["cloudflare_api_token"])

        # 検知できていない通知の文面（複数サービスと Google Cloud 統合）
        gap_msg = format_account_gap_slack(
            cfg,
            now=NOW,
            service_reasons=[
                ("Google Cloud", "認証に失敗した（HTTP 403）"),
                ("Google Cloud", "認証に失敗した（HTTP 403）"),
                ("Cloudflare", "30 分以上読み取れない"),
            ],
        )
        expected_gap = """<!channel> ⚠️ *[ops-watch] Google Cloud、Cloudflare での権限・設定の変更を検知できていません*

Google Cloud、Cloudflare の権限や設定の変更を確かめられません（Google Cloud: 認証に失敗した（HTTP 403）、Cloudflare: 30 分以上読み取れない）。その間に変更があっても、通知は届きません。自動では何もしていません。
トークンや権限を変えた覚えがなければ、アカウントを乗っ取られたおそれがあるので、急いで対応してください。覚えがあれば、今日中に対応してください。
まず、Claude のスレッドに「この通知を調べて」と書いて、この通知を貼ってください。

```
日時: 2026-12-28 22:15 JST
対象: Google Cloud、Cloudflare
状態: 検知できていない（Google Cloud: 認証に失敗した（HTTP 403）、Cloudflare: 30 分以上読み取れない）
行ったこと: 通知のみ
Issue: 未作成（この通知の後に作る）
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project example-admin --freshness=1d
```"""
        self.assertEqual(gap_msg, expected_gap)

        # 止める仕組みの権限削除通知の文面
        guard_msg = format_guard_permission_slack(
            cfg,
            now=NOW,
            guard_names=["ops-watch", "billing-guard"],
            removed_roles=["カスタムロール", "roles/billing.viewer"],
            detected_at=NOW,
        )
        expected_guard = """<!channel> ⚠️ *[ops-watch] billing-guard、ops-watch の権限が外されました*

費用や侵入に備えて止める仕組みから、権限が外されています。
`billing-guard`: 費用が上限に達しても、prod の課金を止められないおそれがあります。
`ops-watch`: サイトの障害からの復旧、侵入やアカウントの変更の検知、返事がないときの VM の自動停止ができないおそれがあります。
自動では何もしていません。急ぎで確認してください。自分の作業なら、権限を元に戻してください。身に覚えがなければアカウントを乗っ取られたおそれがあるので、<https://myaccount.google.com/device-activity|Google アカウント（お使いのデバイス）> で、見覚えのないデバイスからログアウトした後、Claude のスレッドに「この通知を調べて」と書いて、この通知を貼ってください。

```
日時: 2026-12-28 22:15 JST
対象: billing-guard、ops-watch
状態: 権限の削除（roles/billing.viewer、カスタムロール。検知: 2026-12-28 22:15 JST）
行ったこと: 通知のみ
Issue: 未作成（この通知の後に作る）
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project example-admin --freshness=1d
```"""
        self.assertEqual(guard_msg, expected_guard)

        # Google Cloud のアカウント変更通知リンク名
        _, gcp_blocks = format_intrusion_first_slack(
            cfg,
            now=NOW,
            categories=[5],
            detected_at=NOW,
            details_text="・テスト",
            stop_eligible=False,
            will_auto_stop=False,
            service_links=[(5, "https://myaccount.google.com/device-activity")],
            issue_url="https://github.com/example-org/example-ops/issues/1",
        )
        self.assertIn(
            "見覚えのないセッションをログアウトするか、端末を削除してください："
            "<https://myaccount.google.com/device-activity|Google アカウント（お使いのデバイス → ログアウト）>",
            gcp_blocks[0]["text"]["text"],
        )

        # トークン期限文面
        exp_at = datetime(2027, 1, 3, 0, 0, tzinfo=timezone.utc)
        cf_tok_msg = format_account_token_expiry_slack(
            cfg, now=NOW, token_kind="cloudflare", expires_at=exp_at
        )
        expected_cf_tok = """<!channel> ⚠️ *[ops-watch] Cloudflare の API トークンの期限まで 7 日を切りました（期限: 2027-01-03）*

Cloudflare の監査ログを読む API トークンの有効期限まで 7 日を切りました（期限: 2027-01-03 09:00 JST）。自動更新は行っていません。
2027-01-03 までに対応してください（期限切れ後は作り直しが必要です）。
まず、Claude のスレッドに「この通知を調べて」と書いて、この通知を貼ってください。

```
日時: 2026-12-28 22:15 JST
対象: ops-watch / Cloudflare の API トークン（設定ファイル: ops-notify.json）
状態: 有効期限まで 7 日未満（期限: 2027-01-03 09:00 JST）
行ったこと: 自動更新なし（通知のみ）
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project example-admin --freshness=1d
```"""
        self.assertEqual(cf_tok_msg, expected_cf_tok)

    def test_静かな回は1時間たつまで状態を書かず締め切り超過時は途中位置をresumeFromに残し別ソースを続ける(self):
        api = FakeAccountApi()
        self.assertEqual(api.run(), 200)
        writes_after_init = api.write_count

        # 5 分後の静かな回では状態を書かない
        api.advance(minutes=5)
        self.assertEqual(api.run(), 200)
        self.assertEqual(api.write_count, writes_after_init)

        # 1 時間たったら 1 回だけ状態を書く
        api.advance(minutes=55)
        self.assertEqual(api.run(), 200)
        self.assertEqual(api.write_count, writes_after_init + 1)

        # gcp_admin が 12 秒タイムアウトしても、ほかのソース（tailscale）は検知する
        api.advance(minutes=5)
        api.gcp_delay["projects/example-admin"] = timedelta(seconds=13)
        api.tailscale_logs.append(
            ts_entry("after-timeout", api.now - timedelta(minutes=1), action="CREATE", target_type="NODE")
        )
        self.assertEqual(api.run(), 200)
        self.assertEqual(len(api.slack_messages), 1)
        self.assertIn("Tailscale：端末の追加", api.slack_messages[0][2][1]["text"]["text"])

    def test_サービスエージェントから既定のSAへの権限付与は週次になり既定のSA自身の操作や別プロジェクトの既定SAへの付与は通知する(self):
        api = FakeAccountApi()
        self.assertEqual(api.run(), 200)
        api.advance(minutes=5)
        t = api.now - timedelta(minutes=2)
        sa_agent = "service-agent-manager@system.gserviceaccount.com"

        api.gcp_logs["projects/example-admin"].extend([
            # サービスエージェントから管理用・本番環境の既定 SA への付与は週次
            gcp_entry(
                "auto-compute-sa",
                t,
                method="SetIamPolicy",
                principal=sa_agent,
                service_data={
                    "policyDelta": {
                        "bindingDeltas": [
                            {
                                "action": "ADD",
                                "role": "roles/editor",
                                "member": "serviceAccount:111111111111-compute@developer.gserviceaccount.com",
                            },
                            {
                                "action": "ADD",
                                "role": "roles/editor",
                                "member": "serviceAccount:example-admin@appspot.gserviceaccount.com",
                            },
                            {
                                "action": "ADD",
                                "role": "roles/editor",
                                "member": "serviceAccount:example-prod@appspot.gserviceaccount.com",
                            },
                        ]
                    }
                },
            ),
            # 別プロジェクト番号・別プロジェクト ID の既定 SA への付与は通知する
            gcp_entry(
                "wrong-compute-num",
                t + timedelta(seconds=1),
                method="SetIamPolicy",
                principal=sa_agent,
                service_data={
                    "policyDelta": {
                        "bindingDeltas": [
                            {
                                "action": "ADD",
                                "role": "roles/editor",
                                "member": "serviceAccount:999999999999-compute@developer.gserviceaccount.com",
                            }
                        ]
                    }
                },
            ),
            gcp_entry(
                "wrong-appspot-id",
                t + timedelta(seconds=2),
                method="SetIamPolicy",
                principal=sa_agent,
                service_data={
                    "policyDelta": {
                        "bindingDeltas": [
                            {
                                "action": "ADD",
                                "role": "roles/editor",
                                "member": "serviceAccount:other-project@appspot.gserviceaccount.com",
                            }
                        ]
                    }
                },
            ),
            # 既定 SA と一般ユーザーが混ざる付与は通知する
            gcp_entry(
                "mixed-default-and-user",
                t + timedelta(seconds=3),
                method="SetIamPolicy",
                principal=sa_agent,
                service_data={
                    "policyDelta": {
                        "bindingDeltas": [
                            {
                                "action": "ADD",
                                "role": "roles/editor",
                                "member": "serviceAccount:example-admin@appspot.gserviceaccount.com",
                            },
                            {
                                "action": "ADD",
                                "role": "roles/editor",
                                "member": "user:other@example.invalid",
                            },
                        ]
                    }
                },
            ),
            # 既定 SA 自身は登録済み実行者とみなさず、操作したら通知する
            gcp_entry(
                "default-compute-actor",
                t + timedelta(seconds=4),
                method="v1.compute.instances.start",
                service="compute.googleapis.com",
                principal="111111111111-compute@developer.gserviceaccount.com",
            ),
            gcp_entry(
                "default-appspot-actor",
                t + timedelta(seconds=5),
                method="v1.compute.instances.start",
                service="compute.googleapis.com",
                principal="example-prod@appspot.gserviceaccount.com",
            ),
        ])

        self.assertEqual(api.run(), 200)
        self.assertEqual(len(api.slack_messages), 1)
        details = api.slack_messages[0][2][1]["text"]["text"]
        self.assertIn("権限の付与（管理用プロジェクト）3 件", details)
        self.assertIn("登録外の実行者による操作（管理用プロジェクト）2 件", details)

    def test_実行者が空のCreateServiceAccountは既定のSA作成だけ週次にしそれ以外は通知する(self):
        api = FakeAccountApi()
        self.assertEqual(api.run(), 200)
        api.advance(minutes=5)
        t = api.now - timedelta(minutes=2)

        api.gcp_logs["projects/example-admin"].extend([
            # 既定 SA 作成は週次
            gcp_entry(
                "csa-default-compute",
                t,
                method="google.iam.admin.v1.CreateServiceAccount",
                service="iam.googleapis.com",
                principal="",
                response={"email": "222222222222-compute@developer.gserviceaccount.com"},
            ),
            gcp_entry(
                "csa-default-appspot",
                t + timedelta(seconds=1),
                method="google.iam.admin.v1.CreateServiceAccount",
                service="iam.googleapis.com",
                principal="",
                response={"email": "example-admin@appspot.gserviceaccount.com"},
            ),
            # 既定 SA 以外・別プロジェクト・response 欠落・登録外の非空実行者は通知する
            gcp_entry(
                "csa-custom-sa",
                t + timedelta(seconds=2),
                method="google.iam.admin.v1.CreateServiceAccount",
                service="iam.googleapis.com",
                principal="",
                response={"email": "custom@example-admin.iam.gserviceaccount.com"},
            ),
            gcp_entry(
                "csa-other-appspot",
                t + timedelta(seconds=3),
                method="google.iam.admin.v1.CreateServiceAccount",
                service="iam.googleapis.com",
                principal="",
                response={"email": "other-project@appspot.gserviceaccount.com"},
            ),
            gcp_entry(
                "csa-empty-response",
                t + timedelta(seconds=4),
                method="google.iam.admin.v1.CreateServiceAccount",
                service="iam.googleapis.com",
                principal="",
            ),
            gcp_entry(
                "csa-unknown-actor",
                t + timedelta(seconds=5),
                method="google.iam.admin.v1.CreateServiceAccount",
                service="iam.googleapis.com",
                principal="intruder@example.invalid",
                response={"email": "example-admin@appspot.gserviceaccount.com"},
            ),
        ])

        self.assertEqual(api.run(), 200)
        self.assertEqual(len(api.slack_messages), 1)
        details = api.slack_messages[0][2][1]["text"]["text"]
        self.assertIn("登録外の実行者による操作（管理用プロジェクト）4 件", details)

    def test_実行者が空のシリアルコンソール接続は通知し切断は週次にする(self):
        api = FakeAccountApi()
        self.assertEqual(api.run(), 200)
        api.advance(minutes=5)
        t = api.now - timedelta(minutes=2)

        api.gcp_logs["projects/example-prod"].extend([
            gcp_entry(
                "serial-connect",
                t,
                method="google.ssh-serialport.v1.connect",
                service="ssh-serialport.googleapis.com",
                resource="projects/example-prod/zones/us-west1-b/instances/example-web",
                principal="",
            ),
            gcp_entry(
                "serial-disconnect",
                t + timedelta(seconds=10),
                method="google.ssh-serialport.v1.disconnect",
                service="ssh-serialport.googleapis.com",
                resource="projects/example-prod/zones/us-west1-b/instances/example-web",
                principal="",
            ),
        ])

        self.assertEqual(api.run(), 200)
        self.assertEqual(len(api.slack_messages), 1)
        details = api.slack_messages[0][2][1]["text"]["text"]
        self.assertIn("登録外の実行者による操作（本番環境プロジェクト）1 件", details)

    def test_ページ途中で失敗したとき読めたページの記録を捨てずに通知しresumeFromから再開しても二重通知しない(self):
        ops_main = _load_main_module()
        cfg = parse_env(BASE_ENV)
        api = FakeAccountApi()
        self.assertEqual(api.run(), 200)

        api.advance(minutes=10)
        t1 = api.now - timedelta(minutes=8)
        t2 = api.now - timedelta(minutes=6)
        t3 = api.now - timedelta(minutes=4)

        gcp_p1_a = gcp_entry("gcp-p1-a", t1, method="google.iam.admin.v1.CreateServiceAccountKey", service="iam.googleapis.com")
        gcp_p1_b = gcp_entry("gcp-p1-b", t2, method="google.iam.admin.v1.CreateServiceAccountKey", service="iam.googleapis.com")
        gcp_p2 = gcp_entry("gcp-p2", t3, method="google.iam.admin.v1.CreateServiceAccountKey", service="iam.googleapis.com")

        cf_p1_a = cf_entry("cf-p1-a", t1, uri="/user/tokens")
        cf_p1_b = cf_entry("cf-p1-b", t2, uri="/user/tokens")
        cf_p2 = cf_entry("cf-p2", t3, uri="/user/tokens")

        gcp_responses = [
            _FakeHttpResponse(200, {"entries": [gcp_p1_a, gcp_p1_b], "nextPageToken": "tok-2"}),
            _FakeHttpResponse(500, {}),
        ]
        cf_responses = [
            _FakeHttpResponse(200, {"success": True, "result": [cf_p1_a, cf_p1_b], "result_info": {"cursor": "cur-2"}}),
            _FakeHttpResponse(500, {}),
        ]
        real_api = ops_main.Api(cfg, now=lambda: api.now)
        real_api.__dict__["session"] = SimpleNamespace(request=lambda *a, **kw: gcp_responses.pop(0))
        real_api.__dict__["cloudflare_session"] = SimpleNamespace(get=lambda *a, **kw: cf_responses.pop(0))

        orig_gcp = api.list_account_audit_logs
        api.list_account_audit_logs = (
            lambda res, s, e, max_pages=20, deadline=None: (
                real_api.list_account_audit_logs(res, s, e, max_pages=max_pages, deadline=deadline)
                if res == "projects/example-admin"
                else orig_gcp(res, s, e, max_pages=max_pages, deadline=deadline)
            )
        )
        api.list_cloudflare_audit_logs = real_api.list_cloudflare_audit_logs

        # 1 回目：2 ページ目で失敗するが、1 ページ目の記録を通知し resumeFrom と failing を残す
        self.assertEqual(api.run(), 200)
        self.assertEqual(len(api.slack_messages), 1)
        details1 = api.slack_messages[0][2][1]["text"]["text"]
        self.assertIn("Google Cloud：サービスアカウント鍵の作成（サービスアカウント）2 件", details1)
        self.assertIn("Cloudflare：API トークンの変更（アカウント）2 件", details1)

        gcp_st = api.state["accountDetect"]["sources"]["gcp_admin"]
        cf_st = api.state["accountDetect"]["sources"]["cloudflare"]
        self.assertEqual(gcp_st["resumeFrom"], format_utc(t2))
        self.assertEqual(cf_st["resumeFrom"], format_utc(t2))
        self.assertEqual(gcp_st["failing"]["count"], 1)
        self.assertEqual(cf_st["failing"]["count"], 1)

        # 2 回目：resumeFrom（t2）から再開し、境界の記録が再び返っても二重通知せず残りだけを通知する
        gcp_seen_filters: list[str] = []
        cf_seen_since: list[str] = []

        def gcp_resume_req(_method, _url, **kw):
            gcp_seen_filters.append(kw["json"]["filter"])
            return _FakeHttpResponse(200, {"entries": [gcp_p1_b, gcp_p2]})

        def cf_resume_get(_url, **kw):
            cf_seen_since.append(kw["params"]["since"])
            return _FakeHttpResponse(200, {"success": True, "result": [cf_p1_b, cf_p2], "result_info": {}})

        real_api.__dict__["session"] = SimpleNamespace(request=gcp_resume_req)
        real_api.__dict__["cloudflare_session"] = SimpleNamespace(get=cf_resume_get)

        api.advance(minutes=5)
        self.assertEqual(api.run(), 200)
        self.assertEqual(len(api.slack_messages), 2)
        details2 = api.slack_messages[1][2][1]["text"]["text"]
        self.assertIn("Google Cloud：サービスアカウント鍵の作成（サービスアカウント）1 件", details2)
        self.assertIn("Cloudflare：API トークンの変更（アカウント）1 件", details2)
        self.assertTrue(any(format_utc(t2) in f for f in gcp_seen_filters))
        self.assertEqual(cf_seen_since, [format_utc(t2)])
        self.assertIsNone(api.state["accountDetect"]["sources"]["gcp_admin"]["resumeFrom"])
        self.assertIsNone(api.state["accountDetect"]["sources"]["cloudflare"]["resumeFrom"])
        self.assertIsNone(api.state["accountDetect"]["sources"]["gcp_admin"]["failing"])
        self.assertIsNone(api.state["accountDetect"]["sources"]["cloudflare"]["failing"])

    def test_ページ途中で締め切りになったとき読めたページの記録を捨てずに通知しresumeFromから再開しても二重通知しない(self):
        ops_main = _load_main_module()
        cfg = parse_env(BASE_ENV)
        api = FakeAccountApi()
        self.assertEqual(api.run(), 200)

        api.advance(minutes=10)
        t1 = api.now - timedelta(minutes=8)
        t2 = api.now - timedelta(minutes=6)
        t3 = api.now - timedelta(minutes=4)

        gcp_p1_a = gcp_entry("dl-p1-a", t1, method="google.iam.admin.v1.CreateServiceAccountKey", service="iam.googleapis.com")
        gcp_p1_b = gcp_entry("dl-p1-b", t2, method="google.iam.admin.v1.CreateServiceAccountKey", service="iam.googleapis.com")
        gcp_p2 = gcp_entry("dl-p2", t3, method="google.iam.admin.v1.CreateServiceAccountKey", service="iam.googleapis.com")

        real_api = ops_main.Api(cfg, now=lambda: api.now)

        def slow_first_page(*_args, **_kwargs):
            # 1 ページ目の応答中にソース予算（12 秒）を使い切り、2 ページ目開始時に締め切り超過させる
            api.advance(seconds=13)
            return _FakeHttpResponse(200, {"entries": [gcp_p1_a, gcp_p1_b], "nextPageToken": "tok-2"})

        real_api.__dict__["session"] = SimpleNamespace(request=slow_first_page)
        orig_gcp = api.list_account_audit_logs
        api.list_account_audit_logs = (
            lambda res, s, e, max_pages=20, deadline=None: (
                real_api.list_account_audit_logs(res, s, e, max_pages=max_pages, deadline=deadline)
                if res == "projects/example-admin"
                else orig_gcp(res, s, e, max_pages=max_pages, deadline=deadline)
            )
        )

        self.assertEqual(api.run(), 200)
        self.assertEqual(len(api.slack_messages), 1)
        details1 = api.slack_messages[0][2][1]["text"]["text"]
        self.assertIn("Google Cloud：サービスアカウント鍵の作成（サービスアカウント）2 件", details1)
        gcp_st = api.state["accountDetect"]["sources"]["gcp_admin"]
        self.assertEqual(gcp_st["resumeFrom"], format_utc(t2))
        self.assertIsNotNone(gcp_st["failing"])
        self.assertEqual(gcp_st["failing"]["kind"], "other")
        self.assertEqual(gcp_st["failing"]["count"], 1)
        self.assertIsNone(gcp_st["failing"]["notifiedAt"])

        # 再開した回では境界の記録（t2）を二重通知せず、残りの 1 件だけを通知する
        real_api.__dict__["session"] = SimpleNamespace(
            request=lambda *_a, **_kw: _FakeHttpResponse(200, {"entries": [gcp_p1_b, gcp_p2]})
        )
        api.advance(minutes=5)
        self.assertEqual(api.run(), 200)
        self.assertEqual(len(api.slack_messages), 2)
        details2 = api.slack_messages[1][2][1]["text"]["text"]
        self.assertIn("Google Cloud：サービスアカウント鍵の作成（サービスアカウント）1 件", details2)
        self.assertIsNone(api.state["accountDetect"]["sources"]["gcp_admin"]["resumeFrom"])
        self.assertIsNone(api.state["accountDetect"]["sources"]["gcp_admin"]["failing"])

    def test_アカウント検知全体の例外でエラーとして記録しハートビートを止める(self):
        api = FakeAccountApi()
        with patch("alerts.run_account_detect", side_effect=RuntimeError("unexpected_bug")):
            code = api.run()
        self.assertEqual(code, 500)
        self.assertEqual(api.pings, 0)
        self.assertTrue(any("ERROR: account_detect RuntimeError" in line for line in api.logs))

    def test_アカウント検知のFinding検証に1件落ちてもエラーを記録しつつほかの通知を続ける(self):
        api = FakeAccountApi()
        invalid_cand = AccountFindingCandidate(
            key="acct:invalid-cat",
            category=99,
            occurred_at=NOW,
            description="不正なカテゴリの検知",
            stop_eligible=False,
            service_url="https://example.invalid/console",
        )
        valid_cand = AccountFindingCandidate(
            key="acct:valid-1",
            category=9,
            occurred_at=NOW,
            description="12/28 22:15 Tailscale：端末の追加（tailnet）1 件",
            stop_eligible=False,
            service_url="https://console.tailscale.com/admin/machines",
        )
        fake_res = AccountDetectRunResult(
            findings=[invalid_cand, valid_cand],
            new_state=None,
            force_save=False,
            gap_notify_sources=[],
            gap_suppressed_sources=[],
            gap_recovered=False,
            guard_notify_keys=[],
            guard_recovered=False,
            token_expiry_alerts=[],
        )
        with patch("alerts.run_account_detect", return_value=fake_res):
            code = api.run()
        self.assertEqual(code, 500)
        self.assertEqual(api.pings, 0)
        self.assertTrue(any("ERROR: account_detect_finding ValueError" in line for line in api.logs))
        self.assertEqual(len(api.slack_messages), 1)
        details = api.slack_messages[0][2][1]["text"]["text"]
        self.assertIn("Tailscale：端末の追加（tailnet）1 件", details)

    def test_GitHubの設定を変更して戻したあとに同じ変更をもう一度しても3回目も通知する(self):
        api = FakeAccountApi()
        self.assertEqual(api.run(), 200)
        self.assertEqual(len(api.slack_messages), 0)

        # 1 回目の変更：デプロイキーを追加
        api.advance(minutes=5)
        api.github_data["example-org/example-ops"]["deploy_keys"] = [{"id": 5001, "read_only": True}]
        self.assertEqual(api.run(), 200)
        self.assertEqual(len(api.slack_messages), 1)
        self.assertIn("GitHub：デプロイキーの変更（非公開リポジトリ）1 件", api.slack_messages[0][2][1]["text"]["text"])

        # 2 回目の変更：元に戻す
        api.advance(minutes=5)
        api.github_data["example-org/example-ops"]["deploy_keys"] = []
        self.assertEqual(api.run(), 200)
        self.assertEqual(len(api.slack_messages), 2)
        self.assertIn("GitHub：デプロイキーの変更（非公開リポジトリ）1 件", api.slack_messages[1][2][1]["text"]["text"])

        # 3 回目の変更：同じデプロイキーをもう一度追加（7 日以内でも通知する）
        api.advance(minutes=5)
        api.github_data["example-org/example-ops"]["deploy_keys"] = [{"id": 5001, "read_only": True}]
        self.assertEqual(api.run(), 200)
        self.assertEqual(len(api.slack_messages), 3)
        self.assertIn("GitHub：デプロイキーの変更（非公開リポジトリ）1 件", api.slack_messages[2][2][1]["text"]["text"])

    def test_accountDetectのsourcesが辞書でないときは初回扱いにせず全ソースを状態破損として扱う(self):
        for broken_state in ({}, {"sources": None}):
            with self.subTest(broken_state=broken_state):
                api = FakeAccountApi()
                self.assertEqual(api.run(), 200)

                api.advance(hours=2)
                api.gcp_logs["projects/example-admin"].append(
                    gcp_entry(
                        "within-24h",
                        api.now - timedelta(hours=1),
                        method="google.iam.admin.v1.CreateServiceAccountKey",
                        service="iam.googleapis.com",
                    )
                )
                api.state["accountDetect"] = deepcopy(broken_state)

                self.assertEqual(api.run(), 200)
                # ログを読むソースは 24 時間前から読み直して通知し、GitHub は状態破損を即通知する
                self.assertEqual(len(api.slack_messages), 2)
                b_details = [
                    blks[1]["text"]["text"]
                    for _, _, blks in api.slack_messages
                    if blks is not None
                ]
                self.assertTrue(
                    any("Google Cloud：サービスアカウント鍵の作成（サービスアカウント）1 件" in d for d in b_details)
                )
                self.assertTrue(
                    any("前回の設定の記録を読めず、比べられなかった" in text for _, text, _ in api.slack_messages)
                )

    def test_GitHubの状態が不正な回に全体の締め切りで番が来なくても必ず通知し次回復旧する(self):
        api = FakeAccountApi()
        self.assertEqual(api.run(), 200)

        api.advance(minutes=5)
        api.state["accountDetect"]["sources"]["github"] = "corrupted"
        github_called = False
        orig_github_get = api.github_settings_get

        def tracking_github_get(*args, **kwargs):
            nonlocal github_called
            github_called = True
            return orig_github_get(*args, **kwargs)

        # サイト確認の時点で Watch の全体締め切り（115 秒）を超えさせ、GitHub の番が来ないようにする
        orig_check_site = api.check_site

        def slow_check_site(url: str):
            api.advance(seconds=116)
            return orig_check_site(url)

        with patch.object(api, "check_site", side_effect=slow_check_site), patch.object(
            api, "github_settings_get", side_effect=tracking_github_get
        ):
            self.assertEqual(api.run(), 200)

        self.assertFalse(github_called)
        self.assertEqual(len(api.slack_messages), 1)
        self.assertIn("GitHub での権限・設定の変更を検知できていません", api.slack_messages[0][1])
        self.assertIn("前回の設定の記録を読めず、比べられなかった", api.slack_messages[0][1])
        gh_fail = api.state["accountDetect"]["sources"]["github"]["failing"]
        self.assertIsNotNone(gh_fail)
        self.assertIsNotNone(gh_fail["notifiedAt"])
        gap_issue = next(i for i in api.issues if "アカウントの変更を検知できていません" in i["title"])

        # 次の回で GitHub を読み取れたら、スナップショットを作り直して復旧とする
        api.advance(minutes=5)
        self.assertEqual(api.run(), 200)
        self.assertIsNone(api.state["accountDetect"]["sources"]["github"]["failing"])
        self.assertTrue(any("復旧" in c for c in gap_issue["comments"]))

    def test_ops_notify_jsonを読めないときはauthではなくotherの失敗として扱う(self):
        api = FakeAccountApi()
        self.assertEqual(api.run(), 200)
        self.assertEqual(api.pings, 1)

        with patch.object(api, "read_config", side_effect=RuntimeError("config_read_error")):
            api.advance(minutes=5)
            self.assertEqual(api.run(), 500)
            self.assertEqual(api.pings, 1)
            for src in ("github", "cloudflare"):
                failing = api.state["accountDetect"]["sources"][src]["failing"]
                self.assertIsNotNone(failing)
                self.assertEqual(failing["kind"], "other")
                self.assertEqual(failing["count"], 1)
                self.assertEqual(failing["reason"], "30 分以上読み取れない")
                self.assertIsNone(failing["notifiedAt"])

            # 2 回連続でも auth 扱いにならず、30 分未満なので通知対象にならない
            api.advance(minutes=5)
            self.assertEqual(api.run(), 500)
            for src in ("github", "cloudflare"):
                failing = api.state["accountDetect"]["sources"][src]["failing"]
                self.assertEqual(failing["kind"], "other")
                self.assertEqual(failing["count"], 2)
                self.assertIsNone(failing["notifiedAt"])

        self.assertEqual(len(api.slack_messages), 0)

        # ops-notify.json が読めるようになったら復旧する
        api.advance(minutes=5)
        self.assertEqual(api.run(), 200)
        self.assertEqual(api.pings, 2)
        self.assertIsNone(api.state["accountDetect"]["sources"]["github"]["failing"])
        self.assertIsNone(api.state["accountDetect"]["sources"]["cloudflare"]["failing"])

    def test_前の処理が時間を使い切る状態が30分続くと1回だけ通知し1回だけなら通知しない(self):
        # 1 回だけ前の処理が全体の締め切りを使い切っても通知しない
        api_once = FakeAccountApi()
        self.assertEqual(api_once.run(), 200)

        def make_slow_check_site(target: FakeAccountApi):
            orig = target.check_site

            def slow_check_site(url: str):
                target.advance(seconds=116)
                return orig(url)

            return slow_check_site

        api_once.now = NOW + timedelta(minutes=5)
        with patch.object(api_once, "check_site", side_effect=make_slow_check_site(api_once)):
            self.assertEqual(api_once.run(), 200)
        self.assertEqual(len(api_once.slack_messages), 0)
        for src in ("gcp_admin", "gcp_prod", "gcp_billing", "github", "cloudflare", "tailscale"):
            fail = api_once.state["accountDetect"]["sources"][src]["failing"]
            self.assertIsNotNone(fail)
            self.assertEqual(fail["kind"], "other")
            self.assertIs(fail["starved"], True)
            self.assertIsNone(fail["notifiedAt"])

        api_once.now = NOW + timedelta(minutes=10)
        self.assertEqual(api_once.run(), 200)
        self.assertEqual(len(api_once.slack_messages), 0)
        for src in ("gcp_admin", "gcp_prod", "gcp_billing", "github", "cloudflare", "tailscale"):
            self.assertIsNone(api_once.state["accountDetect"]["sources"][src]["failing"])

        # 30 分続けて番が来ない状態が続くと 30 分到達時に 1 回だけ通知し、その後は再通知しない
        api_cont = FakeAccountApi()
        self.assertEqual(api_cont.run(), 200)
        base = NOW + timedelta(minutes=5)
        with patch.object(api_cont, "check_site", side_effect=make_slow_check_site(api_cont)):
            for elapsed_min in (0, 5, 10, 15, 20, 25):
                api_cont.now = base + timedelta(minutes=elapsed_min)
                self.assertEqual(api_cont.run(), 200)
                self.assertEqual(len(api_cont.slack_messages), 0)

            api_cont.now = base + timedelta(minutes=30)
            self.assertEqual(api_cont.run(), 200)
            self.assertEqual(len(api_cont.slack_messages), 1)
            self.assertIn("30 分以上読み取れない", api_cont.slack_messages[0][1])

            api_cont.now = base + timedelta(minutes=35)
            self.assertEqual(api_cont.run(), 200)
            self.assertEqual(len(api_cont.slack_messages), 1)

    def test_番が来なかっただけのソースは次の回に遅かったソースより先に読む(self):
        api = FakeAccountApi()
        self.assertEqual(api.run(), 200)

        # gcp_admin と gcp_prod が 13 秒ずつ消費してアカウント検知予算を使い切り、他ソースは番が来ない
        api.advance(minutes=5)
        api.gcp_delay["projects/example-admin"] = timedelta(seconds=13)
        api.gcp_delay["projects/example-prod"] = timedelta(seconds=13)
        self.assertEqual(api.run(), 200)

        sources = api.state["accountDetect"]["sources"]
        self.assertIs(sources["gcp_admin"]["failing"]["starved"], False)
        self.assertIs(sources["gcp_prod"]["failing"]["starved"], False)
        for src in ("gcp_billing", "github", "cloudflare", "tailscale"):
            self.assertIs(sources[src]["failing"]["starved"], True)

        # starved キーがない従来の failing 状態も false とみなして後ろに回る
        del sources["gcp_prod"]["failing"]["starved"]

        # 次の回で各ソースの呼び出し順を記録する
        api.gcp_delay.clear()
        api.advance(minutes=5)
        call_order: list[str] = []

        orig_gcp = api.list_account_audit_logs
        orig_gh = api.github_settings_get
        orig_cf = api.list_cloudflare_audit_logs
        orig_ts = api.list_tailscale_config_logs

        def record_src(name: str) -> None:
            if name not in call_order:
                call_order.append(name)

        def tracked_gcp(res, s, e, max_pages=20, deadline=None):
            if res == "projects/example-admin":
                record_src("gcp_admin")
            elif res == "projects/example-prod":
                record_src("gcp_prod")
            else:
                record_src("gcp_billing")
            return orig_gcp(res, s, e, max_pages=max_pages, deadline=deadline)

        def tracked_gh(*args, **kwargs):
            record_src("github")
            return orig_gh(*args, **kwargs)

        def tracked_cf(*args, **kwargs):
            record_src("cloudflare")
            return orig_cf(*args, **kwargs)

        def tracked_ts(*args, **kwargs):
            record_src("tailscale")
            return orig_ts(*args, **kwargs)

        # tailscale は今回読んで失敗させる（starved が false に変わり、その後番が来なくても戻らないことを確かめる）
        api.tailscale_error = make_http_error(503)
        with patch.object(api, "list_account_audit_logs", side_effect=tracked_gcp), patch.object(
            api, "github_settings_get", side_effect=tracked_gh
        ), patch.object(
            api, "list_cloudflare_audit_logs", side_effect=tracked_cf
        ), patch.object(
            api, "list_tailscale_config_logs", side_effect=tracked_ts
        ):
            self.assertEqual(api.run(), 200)

        self.assertEqual(set(call_order[:4]), {"gcp_billing", "github", "cloudflare", "tailscale"})
        self.assertEqual(set(call_order[4:]), {"gcp_admin", "gcp_prod"})
        self.assertIs(api.state["accountDetect"]["sources"]["tailscale"]["failing"]["starved"], False)

        # 失敗済みの tailscale が次の回に全体の締め切りで番が来なくても、starved は false のまま戻らない
        orig_check_site = api.check_site

        def slow_check_site(url: str):
            api.advance(seconds=116)
            return orig_check_site(url)

        api.advance(minutes=5)
        with patch.object(api, "check_site", side_effect=slow_check_site):
            self.assertEqual(api.run(), 200)
        self.assertIs(api.state["accountDetect"]["sources"]["tailscale"]["failing"]["starved"], False)


class _FakeHttpResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload
        self.headers: dict[str, str] = {}
        self.text = json.dumps(payload, ensure_ascii=False)

    def json(self) -> dict:
        return deepcopy(self._payload)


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
            Session=object,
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
        spec = importlib.util.spec_from_file_location("_ops_watch_account_main_test", main_path)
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


if __name__ == "__main__":
    unittest.main()
