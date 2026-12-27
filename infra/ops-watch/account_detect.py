"""各サービスのアカウントでの権限・重要設定の変更検知処理。

標準ライブラリのみを使い、判定関数は外部 API を呼ばずにログや設定スナップショット、
設定、現在時刻だけから分類結果を返す。
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
from typing import Any
from urllib.parse import quote

from issues import JST, format_utc, parse_timestamp

ACCOUNT_DETECT_BUDGET_SECONDS = 25
WATCH_OVERALL_DEADLINE_SECONDS = 115
SOURCE_BUDGET_SECONDS = 12
CALL_TIMEOUT_SECONDS = 8.0

LOG_PAGE_SIZE = 1000
LOG_MAX_PAGES = 20
GITHUB_MAX_PAGES = 5
MIN_SPLIT_DURATION = timedelta(seconds=1)

LOG_LOOKBACK = timedelta(hours=24)
LOG_STEP = timedelta(hours=24)
NOTIFIED_RETENTION = timedelta(hours=25)
METADATA_PENDING_TIMEOUT = timedelta(minutes=15)
GUARD_LOST_NOTIFY_DELAY = timedelta(minutes=10)
GAP_OTHER_DELAY = timedelta(minutes=30)
GAP_DEADLINE_DELAY = timedelta(minutes=30)
GAP_REOPEN_SUPPRESS = timedelta(hours=24)
STATE_SAVE_INTERVAL = timedelta(hours=1)
TOKEN_CHECK_INTERVAL = timedelta(hours=24)
TOKEN_EXPIRY_WARN = timedelta(days=7)

VALID_SERVICES = frozenset({"gcp", "gcp_billing", "github", "cloudflare", "tailscale"})
ALL_SOURCES = ("gcp_admin", "gcp_prod", "gcp_billing", "github", "cloudflare", "tailscale")
LOG_SOURCES = frozenset({"gcp_admin", "gcp_prod", "gcp_billing", "cloudflare", "tailscale"})
GUARD_NAMES = ("billing-guard", "egress-guard", "ops-watch", "ops-button")
VALID_GUARD_NAMES = frozenset(GUARD_NAMES)

SOURCE_DISPLAY_NAMES = {
    "gcp_admin": "Google Cloud",
    "gcp_prod": "Google Cloud",
    "gcp_billing": "Google Cloud（請求先アカウント）",
    "github": "GitHub",
    "cloudflare": "Cloudflare",
    "tailscale": "Tailscale",
}

SOURCE_CATEGORIES = {
    "gcp_admin": 5,
    "gcp_prod": 5,
    "gcp_billing": 5,
    "github": 7,
    "cloudflare": 8,
    "tailscale": 9,
}

CATEGORY_SERVICE_LABELS = {
    5: "Google Cloud",
    6: "Oracle",
    7: "GitHub",
    8: "Cloudflare",
    9: "Tailscale",
}

SERVICE_CONSOLE_URLS = {
    5: "https://myaccount.google.com/device-activity",
    6: "https://cloud.oracle.com/",
    7: "https://github.com/settings/sessions",
    8: "https://dash.cloudflare.com/",
    9: "https://console.tailscale.com/admin/machines",
}

SERVICE_CONSOLE_LINK_LABELS = {
    5: "Google Cloud（お使いのデバイス → ログアウト）",
    6: "Oracle（Domains → ユーザー → パスワードのリセット）",
    7: "GitHub（See more → Revoke session）",
    8: "Cloudflare（My Profile → Sessions → Revoke）",
    9: "Tailscale（見覚えのない端末 → Remove）",
}

GUARD_EFFECT_LINES = {
    "billing-guard": "`billing-guard`: 費用が上限に達しても、prod の課金を止められないおそれがあります。",
    "egress-guard": "`egress-guard`: 送信量の上限を超えても、prod の VM を停止できないおそれがあります。",
    "ops-watch": "`ops-watch`: サイトの復旧、検知、返事がないときの VM の自動停止ができないおそれがあります。",
    "ops-button": "`ops-button`: Slack のボタンで、prod の VM を停止できないおそれがあります。",
}

WATCHED_METADATA_KEYS = frozenset({
    "ssh-keys",
    "sshKeys",
    "serial-port-enable",
    "enable-oslogin",
    "block-project-ssh-keys",
    "startup-script",
    "user-data",
})

GOOGLE_SERVICE_AGENT_DOMAINS = frozenset({
    "serverless-robot-prod",
    "gcf-admin-robot",
    "gcp-sa-cloudbuild",
    "gcp-sa-eventarc",
    "gcp-sa-pubsub",
    "gcp-sa-cloudscheduler",
    "gcp-sa-artifactregistry",
    "gcp-sa-logging",
    "gcp-sa-monitoring",
    "compute-system",
    "containerregistry",
})

FIXED_GOOGLE_SERVICE_AGENTS = frozenset({
    "service-agent-manager@system.gserviceaccount.com",
    "system@google.com",
})

GAP_REASON_CORRUPTED_GITHUB = "前回の設定の記録を読めず、比べられなかった"
GAP_REASON_MISSING_AUTH = "認証の値がない"
GAP_REASON_UNREADABLE = "30 分以上読み取れない"

_PREDEFINED_ROLE_RE = re.compile(r"^roles/[A-Za-z0-9.]{1,60}$")
_SERVICE_AGENT_RE = re.compile(r"^service-([0-9]+)@([a-z0-9-]+)\.iam\.gserviceaccount\.com$")
_LEGACY_SA_RE = re.compile(r"^([0-9]+)@(cloudservices|cloudbuild)\.gserviceaccount\.com$")
_DEFAULT_COMPUTE_SA_RE = re.compile(r"^([0-9]+)-compute@developer\.gserviceaccount\.com$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$")
_HEX32_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_SHA256_32_RE = re.compile(r"^[0-9a-f]{32}$")
_SHA256_64_RE = re.compile(r"^[0-9a-f]{64}$")
_DIGITS_RE = re.compile(r"^[0-9]+$")


class AccountLogPageLimitError(RuntimeError):
    """1 区間の監査ログが上限ページ数を超えた。"""

    def __init__(
        self,
        message: str = "log_page_limit",
        *,
        entries: list[dict[str, Any]] | None = None,
    ):
        super().__init__(message)
        self.entries = list(entries) if entries else []


class AccountLogPartialError(RuntimeError):
    """ページ取得の途中で失敗または締め切り超過した際の途中結果と原因例外を保持する。"""

    def __init__(self, entries: list[dict[str, Any]], cause: Exception):
        super().__init__(type(cause).__name__)
        self.entries = entries
        self.cause = cause


class AccountDetectDeadlineError(TimeoutError):
    """アカウント変更検知の締め切りを過ぎた。"""


class TailscaleTokenExchangeError(RuntimeError):
    """Tailscale の OIDC トークン交換が認証エラーになった。"""

    def __init__(self, status_code: int):
        super().__init__(f"HTTP{status_code}")
        self.status_code = status_code


@dataclass(frozen=True)
class AccountDetectConfig:
    services: frozenset[str] = field(default_factory=frozenset)
    billing_account_id: str = field(default="", repr=False)
    project_numbers: frozenset[str] = field(default_factory=frozenset, repr=False)
    guard_accounts: dict[str, str] = field(default_factory=dict, repr=False)
    guard_roles: dict[str, str] = field(default_factory=dict, repr=False)
    public_repo: str = field(default="", repr=False)
    private_repos: tuple[str, ...] = field(default=(), repr=False)
    cloudflare_account_id: str = field(default="", repr=False)
    tailscale_client_id: str = field(default="", repr=False)
    tailscale_audience: str = field(default="", repr=False)

    def enabled_sources(self) -> tuple[str, ...]:
        sources: list[str] = []
        if "gcp" in self.services:
            sources.extend(("gcp_admin", "gcp_prod"))
        if "gcp_billing" in self.services:
            sources.append("gcp_billing")
        if "github" in self.services:
            sources.append("github")
        if "cloudflare" in self.services:
            sources.append("cloudflare")
        if "tailscale" in self.services:
            sources.append("tailscale")
        return tuple(sources)


@dataclass(frozen=True)
class AccountClassification:
    action: str  # "notify" | "weekly" | "guard_removed" | "pending"
    category: int  # 5 | 7 | 8 | 9
    operation: str
    target_type: str
    occurred_at: datetime
    key: str
    reason: str
    roles: tuple[str, ...] = ()
    guard_name: str | None = None
    guard_role: str | None = None
    guard_unit_key: str | None = None


@dataclass(frozen=True)
class GuardTransition:
    unit_key: str
    is_remove: bool
    guard_name: str
    role: str
    occurred_at: datetime


@dataclass(frozen=True)
class AccountFindingCandidate:
    key: str
    category: int
    occurred_at: datetime
    description: str
    stop_eligible: bool
    service_url: str


@dataclass(frozen=True)
class AccountDetectRunResult:
    findings: list[AccountFindingCandidate]
    new_state: dict[str, Any] | None
    force_save: bool
    gap_notify_sources: list[str]
    gap_suppressed_sources: list[str]
    gap_recovered: bool
    guard_notify_keys: list[str]
    guard_recovered: bool
    token_expiry_alerts: list[tuple[str, datetime]]


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_prefix(text: str, length: int = 32) -> str:
    return sha256_hex(text)[:length]


def format_jst_short(dt: datetime) -> str:
    return dt.astimezone(JST).strftime("%m/%d %H:%M")


def _validate_repo(value: Any, err_name: str) -> str:
    if not isinstance(value, str) or not _REPO_RE.fullmatch(value):
        raise ValueError(err_name)
    repo_part = value.split("/", 1)[1]
    if repo_part in (".", ".."):
        raise ValueError(err_name)
    return value


def _validate_email(value: Any, err_name: str) -> str:
    if not isinstance(value, str) or value != value.strip() or not _EMAIL_RE.fullmatch(value):
        raise ValueError(err_name)
    return value


def parse_known_principals(raw: Any, *, required: bool) -> frozenset[str]:
    """環境変数 KNOWN_PRINCIPALS の JSON を検証し、小文字化したメールアドレス集合を返す。"""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if required:
            raise ValueError("KNOWN_PRINCIPALS")
        return frozenset()
    if not isinstance(raw, str):
        raise ValueError("KNOWN_PRINCIPALS")
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ValueError("KNOWN_PRINCIPALS") from exc
    if not isinstance(data, list):
        raise ValueError("KNOWN_PRINCIPALS")
    if required and not data:
        raise ValueError("KNOWN_PRINCIPALS")
    result: set[str] = set()
    for item in data:
        email = _validate_email(item, "KNOWN_PRINCIPALS")
        result.add(email.lower())
    return frozenset(result)


def parse_account_detect_env(
    raw_account_detect: Any,
    raw_known_principals: Any,
    *,
    button_url: str,
) -> tuple[AccountDetectConfig | None, frozenset[str]]:
    """環境変数 ACCOUNT_DETECT と KNOWN_PRINCIPALS を検証する。"""
    if raw_account_detect is None or (
        isinstance(raw_account_detect, str) and not raw_account_detect.strip()
    ):
        known = parse_known_principals(raw_known_principals, required=False)
        return None, known
    if not isinstance(raw_account_detect, str):
        raise ValueError("ACCOUNT_DETECT")
    try:
        data = json.loads(raw_account_detect)
    except ValueError as exc:
        raise ValueError("ACCOUNT_DETECT") from exc
    if not isinstance(data, dict):
        raise ValueError("ACCOUNT_DETECT")

    raw_services = data.get("services")
    if not isinstance(raw_services, list):
        raise ValueError("ACCOUNT_DETECT.services")
    services: set[str] = set()
    for item in raw_services:
        if not isinstance(item, str) or item not in VALID_SERVICES:
            raise ValueError("ACCOUNT_DETECT.services")
        services.add(item)

    if not services:
        known = parse_known_principals(raw_known_principals, required=False)
        return None, known

    if not button_url:
        raise ValueError("ACCOUNT_DETECT")

    if "gcp_billing" in services and "gcp" not in services:
        raise ValueError("ACCOUNT_DETECT.gcp_billing")

    project_numbers: set[str] = set()
    guard_accounts: dict[str, str] = {}
    guard_roles: dict[str, str] = {}
    billing_account_id = ""
    public_repo = ""
    private_repos: list[str] = []
    cloudflare_account_id = ""
    tailscale_client_id = ""
    tailscale_audience = ""

    known_principals = parse_known_principals(
        raw_known_principals, required=("gcp" in services)
    )

    if "gcp" in services:
        raw_nums = data.get("projectNumbers")
        if not isinstance(raw_nums, list) or not raw_nums:
            raise ValueError("ACCOUNT_DETECT.projectNumbers")
        for num in raw_nums:
            if not isinstance(num, str) or not _DIGITS_RE.fullmatch(num):
                raise ValueError("ACCOUNT_DETECT.projectNumbers")
            project_numbers.add(num)

        raw_ga = data.get("guardAccounts")
        if not isinstance(raw_ga, dict) or set(raw_ga.keys()) != VALID_GUARD_NAMES:
            raise ValueError("ACCOUNT_DETECT.guardAccounts")
        for k, v in raw_ga.items():
            guard_accounts[k] = _validate_email(v, "ACCOUNT_DETECT.guardAccounts").lower()

        raw_gr = data.get("guardRoles")
        if not isinstance(raw_gr, dict) or not raw_gr:
            raise ValueError("ACCOUNT_DETECT.guardRoles")
        for role_name, guard_name in raw_gr.items():
            if (
                not isinstance(role_name, str)
                or not role_name
                or any(ch.isspace() for ch in role_name)
                or guard_name not in VALID_GUARD_NAMES
            ):
                raise ValueError("ACCOUNT_DETECT.guardRoles")
            guard_roles[role_name] = guard_name

    if "gcp_billing" in services:
        ba = data.get("billingAccountId")
        if (
            not isinstance(ba, str)
            or not ba
            or any(ch.isspace() for ch in ba)
            or "/" in ba
        ):
            raise ValueError("ACCOUNT_DETECT.billingAccountId")
        billing_account_id = ba

    if "github" in services:
        public_repo = _validate_repo(data.get("publicRepo"), "ACCOUNT_DETECT.publicRepo")
        raw_priv = data.get("privateRepos")
        if not isinstance(raw_priv, list) or not raw_priv:
            raise ValueError("ACCOUNT_DETECT.privateRepos")
        for repo in raw_priv:
            private_repos.append(_validate_repo(repo, "ACCOUNT_DETECT.privateRepos"))

    if "cloudflare" in services:
        cf_id = data.get("cloudflareAccountId")
        if not isinstance(cf_id, str) or not _HEX32_RE.fullmatch(cf_id):
            raise ValueError("ACCOUNT_DETECT.cloudflareAccountId")
        cloudflare_account_id = cf_id

    if "tailscale" in services:
        ts_cid = data.get("tailscaleClientId")
        ts_aud = data.get("tailscaleAudience")
        for val, key_name in (
            (ts_cid, "ACCOUNT_DETECT.tailscaleClientId"),
            (ts_aud, "ACCOUNT_DETECT.tailscaleAudience"),
        ):
            if (
                not isinstance(val, str)
                or not val
                or len(val) > 200
                or any(ch.isspace() for ch in val)
            ):
                raise ValueError(key_name)
        tailscale_client_id = ts_cid
        tailscale_audience = ts_aud

    cfg = AccountDetectConfig(
        services=frozenset(services),
        billing_account_id=billing_account_id,
        project_numbers=frozenset(project_numbers),
        guard_accounts=guard_accounts,
        guard_roles=guard_roles,
        public_repo=public_repo,
        private_repos=tuple(private_repos),
        cloudflare_account_id=cloudflare_account_id,
        tailscale_client_id=tailscale_client_id,
        tailscale_audience=tailscale_audience,
    )
    return cfg, known_principals


def is_google_service_agent(email: str, project_numbers: frozenset[str]) -> bool:
    """Google が管理するサービスエージェントかどうかを判定する。"""
    lower = email.strip().lower()
    if not lower:
        return False
    if lower in FIXED_GOOGLE_SERVICE_AGENTS:
        return True
    m = _SERVICE_AGENT_RE.fullmatch(lower)
    if m is not None:
        return m.group(1) in project_numbers and m.group(2) in GOOGLE_SERVICE_AGENT_DOMAINS
    m2 = _LEGACY_SA_RE.fullmatch(lower)
    if m2 is not None:
        return m2.group(1) in project_numbers
    return False


def is_default_service_account(
    email: str,
    project_numbers: frozenset[str],
    project_ids: frozenset[str] = frozenset(),
) -> bool:
    """管理用または本番環境の既定のサービスアカウントかどうかを判定する。"""
    lower = email.strip().lower()
    if not lower:
        return False
    m = _DEFAULT_COMPUTE_SA_RE.fullmatch(lower)
    if m is not None:
        return m.group(1) in project_numbers
    suffix = "@appspot.gserviceaccount.com"
    if lower.endswith(suffix):
        proj = lower[: -len(suffix)]
        if not proj:
            return False
        normalized_ids = {
            p.strip().lower() for p in project_ids if isinstance(p, str) and p.strip()
        }
        return proj in normalized_ids
    return False


def _is_auto_grant_member(
    member: Any,
    project_numbers: frozenset[str],
    project_ids: frozenset[str] = frozenset(),
) -> bool:
    if not isinstance(member, str):
        return False
    lower = member.strip().lower()
    if not lower.startswith("serviceaccount:"):
        return False
    sa_email = lower[len("serviceaccount:"):]
    return is_google_service_agent(sa_email, project_numbers) or is_default_service_account(
        sa_email, project_numbers, project_ids
    )


def _is_known_gcp_principal(
    email: str,
    known_principals: frozenset[str],
    project_numbers: frozenset[str],
) -> bool:
    lower = email.strip().lower()
    if not lower:
        return False
    return lower in known_principals or is_google_service_agent(lower, project_numbers)


def _extract_recursive_deltas(
    node: Any,
    *,
    depth: int,
    binding_deltas: list[dict[str, str]],
    added_perms: list[str],
    removed_perms: list[str],
    metadata_keys: set[str],
) -> None:
    if depth > 6:
        return
    if isinstance(node, list):
        for item in node:
            _extract_recursive_deltas(
                item,
                depth=depth + 1,
                binding_deltas=binding_deltas,
                added_perms=added_perms,
                removed_perms=removed_perms,
                metadata_keys=metadata_keys,
            )
        return
    if not isinstance(node, dict):
        return
    for key, val in node.items():
        if key == "bindingDeltas" and isinstance(val, list):
            for item in val:
                if not isinstance(item, dict):
                    continue
                act = item.get("action")
                role = item.get("role")
                member = item.get("member")
                if isinstance(act, str) and act.upper() in ("ADD", "REMOVE"):
                    binding_deltas.append({
                        "action": act.upper(),
                        "role": role if isinstance(role, str) else "",
                        "member": member if isinstance(member, str) else "",
                    })
        elif key == "addedPermissions" and isinstance(val, list):
            for perm in val:
                if isinstance(perm, str) and perm:
                    added_perms.append(perm)
        elif key == "removedPermissions" and isinstance(val, list):
            for perm in val:
                if isinstance(perm, str) and perm:
                    removed_perms.append(perm)
        elif isinstance(key, str) and key.endswith("MetadataKeys") and isinstance(val, list):
            for mk in val:
                if isinstance(mk, str) and mk:
                    metadata_keys.add(mk)
        elif isinstance(val, (dict, list)):
            _extract_recursive_deltas(
                val,
                depth=depth + 1,
                binding_deltas=binding_deltas,
                added_perms=added_perms,
                removed_perms=removed_perms,
                metadata_keys=metadata_keys,
            )


def _classify_gcp_method(method_name: str) -> str:
    if not method_name:
        return "other"
    lower_full = method_name.lower()
    if lower_full == "google.ssh-serialport.v1.connect":
        return "serialport_connect"
    if lower_full == "google.ssh-serialport.v1.disconnect":
        return "serialport_disconnect"

    parts = lower_full.split(".")
    tail3 = ".".join(parts[-3:]) if len(parts) >= 3 else ".".join(parts)
    tail2 = ".".join(parts[-2:]) if len(parts) >= 2 else parts[-1]
    tail1 = parts[-1]

    if tail3 == "compute.instances.setmetadata":
        return "set_metadata"
    if tail3 == "compute.projects.setcommoninstancemetadata":
        return "set_common_metadata"
    if tail2 == "storage.setiampermissions":
        return "set_iam_policy"

    mapping = {
        "setiampolicy": "set_iam_policy",
        "updaterole": "update_role",
        "deleterole": "delete_role",
        "undeleterole": "undelete_role",
        "createworkloadidentitypoolprovider": "wif_provider",
        "updateworkloadidentitypoolprovider": "wif_provider",
        "assignresourcetobillingaccount": "assign_billing",
        "disableresourcebilling": "disable_billing",
        "createserviceaccount": "create_service_account",
        "createserviceaccountkey": "sa_key",
        "uploadserviceaccountkey": "sa_key",
    }
    return mapping.get(tail1, "other")


def _gcp_target_type(
    source: str,
    service_name: str,
    resource_name: str,
    method_kind: str,
) -> str:
    if source == "gcp_billing" or service_name == "cloudbilling.googleapis.com":
        return "請求先アカウント"
    project_label = (
        "管理用プロジェクト"
        if source == "gcp_admin"
        else ("本番環境プロジェクト" if source == "gcp_prod" else "プロジェクト")
    )
    svc = service_name.lower()
    if svc == "iam.googleapis.com":
        if method_kind == "sa_key" or "/serviceAccounts/" in resource_name:
            return "サービスアカウント"
        if method_kind in ("update_role", "delete_role", "undelete_role") or "/roles/" in resource_name:
            return "カスタムロール"
        if method_kind == "wif_provider" or "/workloadIdentityPools/" in resource_name:
            return "Workload Identity"
        return project_label
    if svc == "storage.googleapis.com":
        return "バケット"
    if svc == "run.googleapis.com":
        return "Cloud Run"
    if svc == "pubsub.googleapis.com":
        return "Pub/Sub"
    if svc == "secretmanager.googleapis.com":
        return "Secret Manager"
    if svc == "compute.googleapis.com":
        if method_kind == "set_metadata" or "/instances/" in resource_name:
            return "VM"
        return project_label
    return project_label


def _guard_iam_unit_key(resource_name: str, role: str, member_email_lower: str) -> str:
    return sha256_prefix(f"iam\0{resource_name}\0{role}\0{member_email_lower}")


def _guard_role_perm_unit_key(resource_name: str, permission: str) -> str:
    return sha256_prefix(f"role_perm\0{resource_name}\0{permission}")


def _guard_role_delete_unit_key(resource_name: str) -> str:
    return sha256_prefix(f"role_delete\0{resource_name}")


def _display_guard_role(role: str) -> str:
    if _PREDEFINED_ROLE_RE.fullmatch(role):
        return role
    return "カスタムロール"


def _evaluate_gcp_logs_with_guards(
    entries: list[dict[str, Any]],
    *,
    source: str,
    config: AccountDetectConfig,
    known_principals: frozenset[str],
    now: datetime,
    project_ids: frozenset[str] = frozenset(),
) -> tuple[list[AccountClassification], list[GuardTransition]]:
    """Google Cloud 監査ログを評価し、分類一覧と guard 権限遷移一覧を返す。"""
    project_ids_lower = frozenset(
        p.strip().lower() for p in project_ids if isinstance(p, str) and p.strip()
    )
    # 同じ insertId + timestamp の重複エントリをまとめる。
    deduped: list[tuple[int, datetime, dict[str, Any]]] = []
    seen_raw: set[tuple[str, str]] = set()
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        raw_ts = entry.get("timestamp")
        if not isinstance(raw_ts, str):
            continue
        try:
            ts = parse_timestamp(raw_ts)
        except ValueError:
            continue
        insert_id = entry.get("insertId")
        if isinstance(insert_id, str) and insert_id:
            rk = (insert_id, raw_ts)
            if rk in seen_raw:
                continue
            seen_raw.add(rk)
        deduped.append((idx, ts, entry))

    deduped.sort(key=lambda item: (item[1], item[0]))

    grouped_by_op: dict[str, list[tuple[datetime, dict[str, Any]]]] = {}
    ungrouped: list[list[tuple[datetime, dict[str, Any]]]] = []
    for _, ts, entry in deduped:
        op = entry.get("operation")
        op_id = op.get("id") if isinstance(op, dict) else None
        if isinstance(op_id, str) and op_id:
            grouped_by_op.setdefault(op_id, []).append((ts, entry))
        else:
            ungrouped.append([(ts, entry)])

    groups: list[tuple[datetime, str | None, list[tuple[datetime, dict[str, Any]]]]] = []
    for op_id, items in grouped_by_op.items():
        groups.append((items[0][0], op_id, items))
    for items in ungrouped:
        groups.append((items[0][0], None, items))
    groups.sort(key=lambda g: g[0])

    email_to_guard = {email.lower(): gname for gname, email in config.guard_accounts.items()}
    billing_guard_email = config.guard_accounts.get("billing-guard", "").lower()

    classifications: list[AccountClassification] = []
    guard_transitions: list[GuardTransition] = []

    for earliest_at, op_id, items in groups:
        method_name = ""
        service_name = ""
        resource_name = ""
        principal = ""
        response_email = ""
        status_code = 0
        has_op_last = False
        first_insert_id = ""
        first_ts_raw = ""

        binding_deltas: list[dict[str, str]] = []
        added_perms: list[str] = []
        removed_perms: list[str] = []
        metadata_keys: set[str] = set()

        for _, entry in items:
            if not first_insert_id and isinstance(entry.get("insertId"), str):
                first_insert_id = entry["insertId"]
            if not first_ts_raw and isinstance(entry.get("timestamp"), str):
                first_ts_raw = entry["timestamp"]
            op = entry.get("operation")
            if isinstance(op, dict) and op.get("last") is True:
                has_op_last = True
            payload = entry.get("protoPayload")
            if not isinstance(payload, dict):
                continue
            if not method_name and isinstance(payload.get("methodName"), str):
                method_name = payload["methodName"]
            if not service_name and isinstance(payload.get("serviceName"), str):
                service_name = payload["serviceName"]
            if not resource_name and isinstance(payload.get("resourceName"), str):
                resource_name = payload["resourceName"]
            if not principal:
                auth = payload.get("authenticationInfo")
                if isinstance(auth, dict) and isinstance(auth.get("principalEmail"), str):
                    p = auth["principalEmail"].strip()
                    if p:
                        principal = p
            if not response_email:
                resp = payload.get("response")
                if isinstance(resp, dict) and isinstance(resp.get("email"), str):
                    re_val = resp["email"].strip()
                    if re_val:
                        response_email = re_val
            st = payload.get("status")
            if isinstance(st, dict):
                code = st.get("code")
                if isinstance(code, int) and not isinstance(code, bool) and code != 0 and status_code == 0:
                    status_code = code
            for container_key in ("serviceData", "metadata"):
                if container_key in payload:
                    _extract_recursive_deltas(
                        payload[container_key],
                        depth=0,
                        binding_deltas=binding_deltas,
                        added_perms=added_perms,
                        removed_perms=removed_perms,
                        metadata_keys=metadata_keys,
                    )

        key = f"gcp:op:{op_id}" if op_id else f"gcp:{first_insert_id}:{first_ts_raw}"
        method_kind = _classify_gcp_method(method_name)
        target_type = _gcp_target_type(source, service_name, resource_name, method_kind)
        principal_lower = principal.lower()
        known = _is_known_gcp_principal(principal, known_principals, config.project_numbers)
        principal_is_sa = is_google_service_agent(principal, config.project_numbers)

        # 失敗した操作は、実行者が登録外のときだけ通知する（実行者が空のシリアルコンソール切断は週次）。
        if status_code != 0:
            if method_kind == "serialport_disconnect" and not principal:
                classifications.append(
                    AccountClassification(
                        action="weekly",
                        category=5,
                        operation="シリアルコンソールからの切断",
                        target_type=target_type,
                        occurred_at=earliest_at,
                        key=key,
                        reason="serialport_disconnect",
                    )
                )
            elif not known:
                classifications.append(
                    AccountClassification(
                        action="notify",
                        category=5,
                        operation="登録外の実行者による操作",
                        target_type=target_type,
                        occurred_at=earliest_at,
                        key=key,
                        reason="unknown_principal_failed",
                    )
                )
            else:
                classifications.append(
                    AccountClassification(
                        action="weekly",
                        category=5,
                        operation="失敗した操作",
                        target_type=target_type,
                        occurred_at=earliest_at,
                        key=key,
                        reason="failed_operation",
                    )
                )
            continue

        # 成功した操作について、止める仕組みの権限削除・復元を抽出する。
        op_guard_events: dict[str, tuple[bool, bool, str, str]] = {}
        # unit_key -> (has_remove, has_restore, guard_name, display_role)
        if method_kind == "set_iam_policy":
            for delta in binding_deltas:
                member = delta["member"]
                m_lower = member.strip().lower()
                if not m_lower.startswith("serviceaccount:"):
                    continue
                sa_email = m_lower[len("serviceaccount:"):]
                gname = email_to_guard.get(sa_email)
                if gname is None:
                    continue
                role = delta["role"]
                u_key = _guard_iam_unit_key(resource_name, role, sa_email)
                prev = op_guard_events.get(u_key, (False, False, gname, _display_guard_role(role)))
                if delta["action"] == "REMOVE":
                    op_guard_events[u_key] = (True, prev[1], gname, prev[3])
                elif delta["action"] == "ADD":
                    op_guard_events[u_key] = (prev[0], True, gname, prev[3])
        elif method_kind == "update_role" and resource_name in config.guard_roles:
            gname = config.guard_roles[resource_name]
            for perm in removed_perms:
                u_key = _guard_role_perm_unit_key(resource_name, perm)
                prev = op_guard_events.get(u_key, (False, False, gname, "カスタムロール"))
                op_guard_events[u_key] = (True, prev[1], gname, "カスタムロール")
            for perm in added_perms:
                u_key = _guard_role_perm_unit_key(resource_name, perm)
                prev = op_guard_events.get(u_key, (False, False, gname, "カスタムロール"))
                op_guard_events[u_key] = (prev[0], True, gname, "カスタムロール")
        elif method_kind == "delete_role" and resource_name in config.guard_roles:
            gname = config.guard_roles[resource_name]
            u_key = _guard_role_delete_unit_key(resource_name)
            op_guard_events[u_key] = (True, False, gname, "カスタムロール")
        elif method_kind == "undelete_role" and resource_name in config.guard_roles:
            gname = config.guard_roles[resource_name]
            u_key = _guard_role_delete_unit_key(resource_name)
            op_guard_events[u_key] = (False, True, gname, "カスタムロール")

        guard_removed_in_op: list[GuardTransition] = []
        for u_key, (has_rem, has_add, gname, grole) in op_guard_events.items():
            # 同じ記録に外す操作と打ち消す操作があれば、付け直したとみなす。
            is_remove = has_rem and not has_add
            tr = GuardTransition(
                unit_key=u_key,
                is_remove=is_remove,
                guard_name=gname,
                role=grole,
                occurred_at=earliest_at,
            )
            guard_transitions.append(tr)
            if is_remove:
                guard_removed_in_op.append(tr)

        # B（即時通知）/ 週次 / 判定待ち の分類
        emitted_main = False

        if method_kind == "set_iam_policy":
            if not binding_deltas:
                classifications.append(
                    AccountClassification(
                        action="notify",
                        category=5,
                        operation="権限の変更",
                        target_type=target_type,
                        occurred_at=earliest_at,
                        key=key,
                        reason="iam_no_delta",
                    )
                )
                emitted_main = True
            else:
                add_deltas = [d for d in binding_deltas if d["action"] == "ADD"]
                if add_deltas:
                    all_auto_members = all(
                        _is_auto_grant_member(d["member"], config.project_numbers, project_ids_lower)
                        for d in add_deltas
                    )
                    if principal_is_sa and all_auto_members:
                        classifications.append(
                            AccountClassification(
                                action="weekly",
                                category=5,
                                operation="権限の付与",
                                target_type=target_type,
                                occurred_at=earliest_at,
                                key=key,
                                reason="service_agent_grant",
                            )
                        )
                    else:
                        roles = tuple(
                            sorted({
                                d["role"]
                                for d in add_deltas
                                if _PREDEFINED_ROLE_RE.fullmatch(d["role"])
                            })
                        )
                        classifications.append(
                            AccountClassification(
                                action="notify",
                                category=5,
                                operation="権限の付与",
                                target_type=target_type,
                                occurred_at=earliest_at,
                                key=key,
                                reason="iam_grant",
                                roles=roles,
                            )
                        )
                    emitted_main = True
                elif not known:
                    classifications.append(
                        AccountClassification(
                            action="notify",
                            category=5,
                            operation="登録外の実行者による操作",
                            target_type=target_type,
                            occurred_at=earliest_at,
                            key=key,
                            reason="unknown_principal",
                        )
                    )
                    emitted_main = True
                elif not guard_removed_in_op:
                    classifications.append(
                        AccountClassification(
                            action="weekly",
                            category=5,
                            operation="権限の削除",
                            target_type=target_type,
                            occurred_at=earliest_at,
                            key=key,
                            reason="iam_remove_only",
                        )
                    )
                    emitted_main = True

        elif method_kind == "update_role":
            if not added_perms and not removed_perms:
                classifications.append(
                    AccountClassification(
                        action="notify",
                        category=5,
                        operation="カスタムロールの変更",
                        target_type=target_type,
                        occurred_at=earliest_at,
                        key=key,
                        reason="update_role_no_delta",
                    )
                )
                emitted_main = True
            elif added_perms:
                classifications.append(
                    AccountClassification(
                        action="notify",
                        category=5,
                        operation="カスタムロールへの権限の追加",
                        target_type=target_type,
                        occurred_at=earliest_at,
                        key=key,
                        reason="update_role_add",
                    )
                )
                emitted_main = True
            elif not known:
                classifications.append(
                    AccountClassification(
                        action="notify",
                        category=5,
                        operation="登録外の実行者による操作",
                        target_type=target_type,
                        occurred_at=earliest_at,
                        key=key,
                        reason="unknown_principal",
                    )
                )
                emitted_main = True
            elif not guard_removed_in_op:
                classifications.append(
                    AccountClassification(
                        action="weekly",
                        category=5,
                        operation="カスタムロールからの権限の削除",
                        target_type=target_type,
                        occurred_at=earliest_at,
                        key=key,
                        reason="update_role_remove_only",
                    )
                )
                emitted_main = True

        elif method_kind == "undelete_role":
            classifications.append(
                AccountClassification(
                    action="notify",
                    category=5,
                    operation="カスタムロールの復元",
                    target_type=target_type,
                    occurred_at=earliest_at,
                    key=key,
                    reason="undelete_role",
                )
            )
            emitted_main = True

        elif method_kind == "delete_role":
            if not known:
                classifications.append(
                    AccountClassification(
                        action="notify",
                        category=5,
                        operation="登録外の実行者による操作",
                        target_type=target_type,
                        occurred_at=earliest_at,
                        key=key,
                        reason="unknown_principal",
                    )
                )
                emitted_main = True
            elif not guard_removed_in_op:
                classifications.append(
                    AccountClassification(
                        action="weekly",
                        category=5,
                        operation="カスタムロールの削除",
                        target_type=target_type,
                        occurred_at=earliest_at,
                        key=key,
                        reason="delete_role",
                    )
                )
                emitted_main = True

        elif method_kind == "wif_provider":
            classifications.append(
                AccountClassification(
                    action="notify",
                    category=5,
                    operation="Workload Identity の設定の変更",
                    target_type=target_type,
                    occurred_at=earliest_at,
                    key=key,
                    reason="wif_provider_change",
                )
            )
            emitted_main = True

        elif method_kind == "assign_billing":
            if not known:
                classifications.append(
                    AccountClassification(
                        action="notify",
                        category=5,
                        operation="登録外の実行者による操作",
                        target_type=target_type,
                        occurred_at=earliest_at,
                        key=key,
                        reason="unknown_principal",
                    )
                )
            elif billing_guard_email and principal_lower == billing_guard_email:
                classifications.append(
                    AccountClassification(
                        action="weekly",
                        category=5,
                        operation="請求先アカウントの変更",
                        target_type=target_type,
                        occurred_at=earliest_at,
                        key=key,
                        reason="billing_guard_assign",
                    )
                )
            else:
                classifications.append(
                    AccountClassification(
                        action="notify",
                        category=5,
                        operation="請求先アカウントへのプロジェクトの紐付け",
                        target_type=target_type,
                        occurred_at=earliest_at,
                        key=key,
                        reason="billing_assign",
                    )
                )
            emitted_main = True

        elif method_kind == "disable_billing":
            if not known:
                classifications.append(
                    AccountClassification(
                        action="notify",
                        category=5,
                        operation="登録外の実行者による操作",
                        target_type=target_type,
                        occurred_at=earliest_at,
                        key=key,
                        reason="unknown_principal",
                    )
                )
            else:
                classifications.append(
                    AccountClassification(
                        action="weekly",
                        category=5,
                        operation="請求先アカウントの紐付け解除",
                        target_type=target_type,
                        occurred_at=earliest_at,
                        key=key,
                        reason="billing_disable",
                    )
                )
            emitted_main = True

        elif method_kind == "create_service_account":
            if not principal and is_default_service_account(
                response_email, config.project_numbers, project_ids_lower
            ):
                classifications.append(
                    AccountClassification(
                        action="weekly",
                        category=5,
                        operation="既定のサービスアカウントの作成",
                        target_type=target_type,
                        occurred_at=earliest_at,
                        key=key,
                        reason="default_service_account_create",
                    )
                )
            elif not known:
                classifications.append(
                    AccountClassification(
                        action="notify",
                        category=5,
                        operation="登録外の実行者による操作",
                        target_type=target_type,
                        occurred_at=earliest_at,
                        key=key,
                        reason="unknown_principal",
                    )
                )
            else:
                classifications.append(
                    AccountClassification(
                        action="weekly",
                        category=5,
                        operation="その他の操作",
                        target_type=target_type,
                        occurred_at=earliest_at,
                        key=key,
                        reason="other_operation",
                    )
                )
            emitted_main = True

        elif method_kind == "serialport_connect":
            if not known:
                classifications.append(
                    AccountClassification(
                        action="notify",
                        category=5,
                        operation="登録外の実行者による操作",
                        target_type=target_type,
                        occurred_at=earliest_at,
                        key=key,
                        reason="unknown_principal",
                    )
                )
            else:
                classifications.append(
                    AccountClassification(
                        action="weekly",
                        category=5,
                        operation="その他の操作",
                        target_type=target_type,
                        occurred_at=earliest_at,
                        key=key,
                        reason="other_operation",
                    )
                )
            emitted_main = True

        elif method_kind == "serialport_disconnect":
            if not principal or known:
                classifications.append(
                    AccountClassification(
                        action="weekly",
                        category=5,
                        operation="シリアルコンソールからの切断",
                        target_type=target_type,
                        occurred_at=earliest_at,
                        key=key,
                        reason="serialport_disconnect",
                    )
                )
            else:
                classifications.append(
                    AccountClassification(
                        action="notify",
                        category=5,
                        operation="登録外の実行者による操作",
                        target_type=target_type,
                        occurred_at=earliest_at,
                        key=key,
                        reason="unknown_principal",
                    )
                )
            emitted_main = True

        elif method_kind == "sa_key":
            classifications.append(
                AccountClassification(
                    action="notify",
                    category=5,
                    operation="サービスアカウント鍵の作成",
                    target_type=target_type,
                    occurred_at=earliest_at,
                    key=key,
                    reason="sa_key_create",
                )
            )
            emitted_main = True

        elif method_kind in ("set_metadata", "set_common_metadata"):
            if not known:
                classifications.append(
                    AccountClassification(
                        action="notify",
                        category=5,
                        operation="登録外の実行者による操作",
                        target_type=target_type,
                        occurred_at=earliest_at,
                        key=key,
                        reason="unknown_principal",
                    )
                )
            elif not metadata_keys:
                if op_id and not has_op_last and now - earliest_at < METADATA_PENDING_TIMEOUT:
                    classifications.append(
                        AccountClassification(
                            action="pending",
                            category=5,
                            operation="VM のメタデータの変更",
                            target_type=target_type,
                            occurred_at=earliest_at,
                            key=key,
                            reason="metadata_keys_pending",
                        )
                    )
                else:
                    classifications.append(
                        AccountClassification(
                            action="notify",
                            category=5,
                            operation="VM のメタデータの変更",
                            target_type=target_type,
                            occurred_at=earliest_at,
                            key=key,
                            reason="metadata_keys_unknown",
                        )
                    )
            elif metadata_keys & WATCHED_METADATA_KEYS:
                classifications.append(
                    AccountClassification(
                        action="notify",
                        category=5,
                        operation="VM のメタデータの変更",
                        target_type=target_type,
                        occurred_at=earliest_at,
                        key=key,
                        reason="metadata_watched_key",
                    )
                )
            else:
                classifications.append(
                    AccountClassification(
                        action="weekly",
                        category=5,
                        operation="VM のメタデータの変更",
                        target_type=target_type,
                        occurred_at=earliest_at,
                        key=key,
                        reason="metadata_other_key",
                    )
                )
            emitted_main = True

        else:
            if not known:
                classifications.append(
                    AccountClassification(
                        action="notify",
                        category=5,
                        operation="登録外の実行者による操作",
                        target_type=target_type,
                        occurred_at=earliest_at,
                        key=key,
                        reason="unknown_principal",
                    )
                )
            else:
                classifications.append(
                    AccountClassification(
                        action="weekly",
                        category=5,
                        operation="その他の操作",
                        target_type=target_type,
                        occurred_at=earliest_at,
                        key=key,
                        reason="other_operation",
                    )
                )
            emitted_main = True

        for tr in guard_removed_in_op:
            classifications.append(
                AccountClassification(
                    action="guard_removed",
                    category=5,
                    operation="止める仕組みの権限の削除",
                    target_type=target_type,
                    occurred_at=earliest_at,
                    key=f"{key}:guard:{tr.unit_key}",
                    reason="guard_permission_removed",
                    guard_name=tr.guard_name,
                    guard_role=tr.role,
                    guard_unit_key=tr.unit_key,
                )
            )
        if not emitted_main and not guard_removed_in_op:
            classifications.append(
                AccountClassification(
                    action="weekly",
                    category=5,
                    operation="その他の操作",
                    target_type=target_type,
                    occurred_at=earliest_at,
                    key=key,
                    reason="other_operation",
                )
            )

    return classifications, guard_transitions


def evaluate_gcp_logs(
    entries: list[dict[str, Any]],
    *,
    source: str,
    config: AccountDetectConfig,
    known_principals: frozenset[str],
    now: datetime,
    project_ids: frozenset[str] = frozenset(),
) -> list[AccountClassification]:
    """Google Cloud の管理アクティビティ監査ログを API 呼び出しなしで分類する。"""
    classifications, _ = _evaluate_gcp_logs_with_guards(
        entries,
        source=source,
        config=config,
        known_principals=known_principals,
        now=now,
        project_ids=project_ids,
    )
    return classifications


def _strip_url_keys(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _strip_url_keys(v) for k, v in obj.items() if k != "url"}
    if isinstance(obj, list):
        return [_strip_url_keys(v) for v in obj]
    return obj


def _canonical_json_sha256(obj: Any) -> str:
    encoded = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return sha256_hex(encoded)


def _normalize_github_environments(raw: Any) -> tuple[list[dict[str, Any]], datetime | None]:
    if not isinstance(raw, dict) or not isinstance(raw.get("environments"), list):
        raise ValueError("github_environments")
    latest_updated: datetime | None = None
    items: list[dict[str, Any]] = []
    for env in raw["environments"]:
        if not isinstance(env, dict) or not isinstance(env.get("name"), str):
            raise ValueError("github_environments.item")
        updated_raw = env.get("updated_at")
        if isinstance(updated_raw, str):
            try:
                dt = parse_timestamp(updated_raw)
                if latest_updated is None or dt > latest_updated:
                    latest_updated = dt
            except ValueError:
                pass
        raw_rules = env.get("protection_rules")
        if raw_rules is None:
            raw_rules = []
        if not isinstance(raw_rules, list):
            raise ValueError("github_environments.protection_rules")
        norm_rules: list[dict[str, Any]] = []
        for rule in raw_rules:
            if not isinstance(rule, dict):
                raise ValueError("github_environments.rule")
            raw_reviewers = rule.get("reviewers") or []
            if not isinstance(raw_reviewers, list):
                raise ValueError("github_environments.reviewers")
            reviewers: list[dict[str, Any]] = []
            for rev in raw_reviewers:
                if not isinstance(rev, dict):
                    raise ValueError("github_environments.reviewer")
                rev_obj = rev.get("reviewer")
                rev_id = rev_obj.get("id") if isinstance(rev_obj, dict) else None
                reviewers.append({"type": rev.get("type"), "id": rev_id})
            reviewers.sort(key=lambda r: (str(r.get("type") or ""), str(r.get("id") or "")))
            norm_rules.append({
                "type": rule.get("type"),
                "prevent_self_review": rule.get("prevent_self_review"),
                "wait_timer": rule.get("wait_timer"),
                "reviewers": reviewers,
            })
        norm_rules.sort(key=lambda r: json.dumps(r, sort_keys=True, ensure_ascii=False))
        items.append({
            "name": env["name"],
            "can_admins_bypass": env.get("can_admins_bypass"),
            "updated_at": updated_raw,
            "deployment_branch_policy": env.get("deployment_branch_policy"),
            "protection_rules": norm_rules,
        })
    items.sort(key=lambda e: e["name"])
    return items, latest_updated


def _normalize_github_deploy_branches(raw: Any) -> dict[str, list[dict[str, Any]]]:
    if not isinstance(raw, dict):
        raise ValueError("github_deploy_branches")
    result: dict[str, list[dict[str, Any]]] = {}
    for env_name in sorted(raw.keys()):
        if not isinstance(env_name, str):
            raise ValueError("github_deploy_branches.env")
        body = raw[env_name]
        if not isinstance(body, dict) or not isinstance(body.get("branch_policies"), list):
            raise ValueError("github_deploy_branches.policies")
        policies: list[dict[str, Any]] = []
        for pol in body["branch_policies"]:
            if not isinstance(pol, dict):
                raise ValueError("github_deploy_branches.policy")
            policies.append({
                "name": pol.get("name"),
                "type": pol.get("type"),
            })
        policies.sort(key=lambda p: (str(p.get("name") or ""), str(p.get("type") or "")))
        result[env_name] = policies
    return result


def _normalize_github_rulesets(raw: Any) -> tuple[list[dict[str, Any]], datetime | None]:
    if not isinstance(raw, list):
        raise ValueError("github_rulesets")
    latest_updated: datetime | None = None
    items: list[dict[str, Any]] = []
    for rs in raw:
        if not isinstance(rs, dict) or rs.get("id") is None:
            raise ValueError("github_rulesets.item")
        updated_raw = rs.get("updated_at")
        if isinstance(updated_raw, str):
            try:
                dt = parse_timestamp(updated_raw)
                if latest_updated is None or dt > latest_updated:
                    latest_updated = dt
            except ValueError:
                pass
        rec: dict[str, Any] = {
            "id": rs.get("id"),
            "target": rs.get("target"),
            "enforcement": rs.get("enforcement"),
            "updated_at": updated_raw,
            "conditions": rs.get("conditions"),
            "rules": rs.get("rules"),
        }
        if "bypass_actors" in rs:
            rec["bypass_actors"] = rs["bypass_actors"]
        items.append(rec)
    items.sort(key=lambda r: (int(r["id"]) if isinstance(r["id"], int) else 0, str(r["id"])))
    return items, latest_updated


def _normalize_github_main_rules(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("github_main_rules")
    branch_rules = raw.get("rules")
    branch_info = raw.get("branch")
    if not isinstance(branch_rules, list) or not isinstance(branch_info, dict):
        raise ValueError("github_main_rules.fields")
    norm_rules: list[dict[str, Any]] = []
    for rule in branch_rules:
        if not isinstance(rule, dict):
            raise ValueError("github_main_rules.rule")
        norm_rules.append({
            "type": rule.get("type"),
            "parameters": rule.get("parameters"),
            "ruleset_id": rule.get("ruleset_id"),
        })
    norm_rules.sort(key=lambda r: json.dumps(r, sort_keys=True, ensure_ascii=False))
    protection = branch_info.get("protection")
    return {
        "rules": norm_rules,
        "protected": branch_info.get("protected"),
        "protection": _strip_url_keys(protection) if protection is not None else None,
    }


def _normalize_github_collaborators(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        raise ValueError("github_collaborators")
    items: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict) or item.get("id") is None:
            raise ValueError("github_collaborators.item")
        items.append({"id": item.get("id"), "role_name": item.get("role_name")})
    items.sort(key=lambda x: (int(x["id"]) if isinstance(x["id"], int) else 0, str(x["id"])))
    return items


def _normalize_github_invitations(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        raise ValueError("github_invitations")
    items: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict) or item.get("id") is None:
            raise ValueError("github_invitations.item")
        items.append({"id": item.get("id"), "permissions": item.get("permissions")})
    items.sort(key=lambda x: (int(x["id"]) if isinstance(x["id"], int) else 0, str(x["id"])))
    return items


def _normalize_github_deploy_keys(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        raise ValueError("github_deploy_keys")
    items: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict) or item.get("id") is None:
            raise ValueError("github_deploy_keys.item")
        items.append({"id": item.get("id"), "read_only": item.get("read_only")})
    items.sort(key=lambda x: (int(x["id"]) if isinstance(x["id"], int) else 0, str(x["id"])))
    return items


GITHUB_ITEM_OPERATIONS = {
    "environments": "デプロイ用の承認者の変更",
    "deploy_branches": "デプロイできるブランチの変更",
    "rulesets": "main の保護の変更",
    "main_rules": "main の保護の変更",
    "collaborators": "共同編集者の変更",
    "invitations": "招待の変更",
    "deploy_keys": "デプロイキーの変更",
}


def evaluate_github_settings(
    fetched: dict[str, dict[str, Any]],
    prev_snapshot: dict[str, dict[str, str]],
    *,
    config: AccountDetectConfig,
    now: datetime,
    prev_covered_until: datetime | None = None,
) -> tuple[list[AccountClassification], dict[str, dict[str, str]]]:
    """GitHub の取得済み設定を前回スナップショットと比較し、分類一覧と新スナップショットを返す。

    fetched は {repo_lower: {item_name: raw_api_data}} の形式。
    取得できなかった項目は fetched に含めず、prev_snapshot のハッシュをそのまま残す。
    """
    pub_lower = config.public_repo.lower()
    active_repos = {pub_lower} | {r.lower() for r in config.private_repos}

    # 設定から外したリポジトリのハッシュは消す。
    new_snapshot: dict[str, dict[str, str]] = {
        repo_lower: dict(items)
        for repo_lower, items in prev_snapshot.items()
        if repo_lower in active_repos
    }

    # 同一リポジトリかつ同一操作種類（rulesets と main_rules）を 1 件にまとめるための集約辞書。
    changed_groups: dict[tuple[str, str, str], dict[str, Any]] = {}

    for repo_lower in sorted(active_repos):
        repo_fetched = fetched.get(repo_lower)
        if not isinstance(repo_fetched, dict):
            continue
        target_type = "公開リポジトリ" if repo_lower == pub_lower else "非公開リポジトリ"
        prev_repo_hashes = new_snapshot.setdefault(repo_lower, {})

        item_order = (
            ("environments", "deploy_branches", "rulesets", "main_rules", "collaborators", "invitations", "deploy_keys")
            if repo_lower == pub_lower
            else ("collaborators", "invitations", "deploy_keys")
        )
        for item_name in item_order:
            if item_name not in repo_fetched:
                continue
            raw_val = repo_fetched[item_name]
            updated_at: datetime | None = None
            if item_name == "environments":
                norm, updated_at = _normalize_github_environments(raw_val)
            elif item_name == "deploy_branches":
                norm = _normalize_github_deploy_branches(raw_val)
            elif item_name == "rulesets":
                norm, updated_at = _normalize_github_rulesets(raw_val)
            elif item_name == "main_rules":
                norm = _normalize_github_main_rules(raw_val)
            elif item_name == "collaborators":
                norm = _normalize_github_collaborators(raw_val)
            elif item_name == "invitations":
                norm = _normalize_github_invitations(raw_val)
            elif item_name == "deploy_keys":
                norm = _normalize_github_deploy_keys(raw_val)
            else:
                continue

            new_hash = _canonical_json_sha256(norm)
            old_hash = prev_repo_hashes.get(item_name)
            prev_repo_hashes[item_name] = new_hash

            # 前のハッシュがない項目（初回や新しく追加したリポジトリ）は記録するだけで通知しない。
            if old_hash is None or old_hash == new_hash:
                continue

            occurred_at = (
                updated_at
                if (
                    updated_at is not None
                    and prev_covered_until is not None
                    and updated_at > prev_covered_until
                )
                else now
            )
            op_label = GITHUB_ITEM_OPERATIONS[item_name]
            group_key = (repo_lower, op_label, target_type)
            entry = changed_groups.get(group_key)
            if entry is None:
                changed_groups[group_key] = {
                    "occurred_at": occurred_at,
                    "has_updated_at": updated_at is not None and occurred_at == updated_at,
                    "parts": [f"{item_name}:{old_hash}->{new_hash}"],
                }
            else:
                entry["parts"].append(f"{item_name}:{old_hash}->{new_hash}")
                if updated_at is not None and prev_covered_until is not None and updated_at > prev_covered_until:
                    if not entry["has_updated_at"] or updated_at > entry["occurred_at"]:
                        entry["occurred_at"] = updated_at
                        entry["has_updated_at"] = True

    classifications: list[AccountClassification] = []
    for (repo_lower, op_label, target_type), info in changed_groups.items():
        key_raw = f"github:{repo_lower}:{op_label}:" + "|".join(sorted(info["parts"]))
        classifications.append(
            AccountClassification(
                action="notify",
                category=7,
                operation=op_label,
                target_type=target_type,
                occurred_at=info["occurred_at"],
                key=key_raw,
                reason="github_setting_changed",
            )
        )

    return classifications, new_snapshot


def strip_cloudflare_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Cloudflare の監査ログから request / response 本文を取り除く。"""
    cleaned: dict[str, Any] = {}
    for k in ("id", "action", "actor", "raw"):
        if k in entry:
            cleaned[k] = deepcopy(entry[k])
    res = entry.get("resource")
    if isinstance(res, dict):
        cleaned["resource"] = {
            k: deepcopy(res[k])
            for k in ("product", "type", "scope")
            if k in res
        }
    return cleaned


def _match_cloudflare_uri(raw_uri: str) -> tuple[str | None, str]:
    path = raw_uri.split("?", 1)[0].split("#", 1)[0]
    if path == "/client/v4":
        path = ""
    elif path.startswith("/client/v4/"):
        path = path[len("/client/v4"):]
    segs = [s for s in path.split("/") if s]
    target_type = "ゾーン" if (segs and segs[0].lower() == "zones") else "アカウント"

    if len(segs) >= 2 and segs[0].lower() == "user" and segs[1].lower() == "tokens":
        return "API トークンの変更", target_type
    if len(segs) >= 3 and segs[0].lower() == "accounts" and segs[2].lower() == "tokens":
        return "API トークンの変更", target_type
    if len(segs) >= 3 and segs[0].lower() == "accounts" and segs[2].lower() == "members":
        return "メンバーの変更", target_type
    if len(segs) >= 3 and segs[0].lower() == "zones" and segs[2].lower() == "dns_records":
        return "DNS の変更", target_type
    if len(segs) >= 3 and segs[0].lower() in ("accounts", "zones") and segs[2].lower() == "workers":
        return "Worker の変更", target_type
    return None, target_type


def evaluate_cloudflare_logs(
    entries: list[dict[str, Any]],
    *,
    config: AccountDetectConfig,
    now: datetime,
) -> list[AccountClassification]:
    """Cloudflare Audit Logs v2 を API 呼び出しなしで分類する。"""
    del config
    classifications: list[AccountClassification] = []
    for raw_entry in entries:
        if not isinstance(raw_entry, dict):
            continue
        entry = strip_cloudflare_entry(raw_entry)
        action_obj = entry.get("action")
        if not isinstance(action_obj, dict):
            continue
        time_raw = action_obj.get("time")
        if not isinstance(time_raw, str):
            continue
        try:
            occurred_at = parse_timestamp(time_raw)
        except ValueError:
            continue

        action_type = str(action_obj.get("type") or "").lower()
        action_result = str(action_obj.get("result") or "").lower()
        raw_obj = entry.get("raw") if isinstance(entry.get("raw"), dict) else {}
        raw_method = str(raw_obj.get("method") or "").upper()
        raw_uri = str(raw_obj.get("uri") or "")
        status_code = raw_obj.get("status_code")
        res_obj = entry.get("resource") if isinstance(entry.get("resource"), dict) else {}
        product = str(res_obj.get("product") or "").lower()
        scope = str(res_obj.get("scope") or "").lower()

        entry_id = entry.get("id")
        if isinstance(entry_id, str) and entry_id:
            key = f"cf:{entry_id}"
        else:
            key = f"cf:{time_raw}:{raw_method}:{raw_uri}:{action_type}"

        op_label, target_type = _match_cloudflare_uri(raw_uri)
        if op_label is None:
            if not raw_uri and scope == "zones":
                target_type = "ゾーン"
            if "tokens" in product:
                op_label = "API トークンの変更"
            elif "members" in product:
                op_label = "メンバーの変更"
            elif "dns_records" in product:
                op_label = "DNS の変更"
            elif "workers" in product:
                op_label = "Worker の変更"

        is_failed = (
            action_result != "success"
            or (isinstance(status_code, int) and not isinstance(status_code, bool) and status_code >= 400)
        )
        if action_type == "view" or raw_method == "GET":
            classifications.append(
                AccountClassification(
                    action="weekly",
                    category=8,
                    operation=op_label or "参照操作",
                    target_type=target_type,
                    occurred_at=occurred_at,
                    key=key,
                    reason="cloudflare_read_only",
                )
            )
            continue
        if is_failed:
            classifications.append(
                AccountClassification(
                    action="weekly",
                    category=8,
                    operation=op_label or "失敗した操作",
                    target_type=target_type,
                    occurred_at=occurred_at,
                    key=key,
                    reason="cloudflare_failed",
                )
            )
            continue
        if op_label is None:
            classifications.append(
                AccountClassification(
                    action="weekly",
                    category=8,
                    operation="その他の操作",
                    target_type=target_type,
                    occurred_at=occurred_at,
                    key=key,
                    reason="other_operation",
                )
            )
            continue

        classifications.append(
            AccountClassification(
                action="notify",
                category=8,
                operation=op_label,
                target_type=target_type,
                occurred_at=occurred_at,
                key=key,
                reason="cloudflare_watched_change",
            )
        )

    return classifications


def evaluate_tailscale_logs(
    entries: list[dict[str, Any]],
    *,
    config: AccountDetectConfig,
    now: datetime,
) -> list[AccountClassification]:
    """Tailscale 設定監査ログを API 呼び出しなしで分類する。"""
    del config, now
    classifications: list[AccountClassification] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        event_time = entry.get("eventTime")
        if not isinstance(event_time, str):
            continue
        try:
            occurred_at = parse_timestamp(event_time)
        except ValueError:
            continue

        group_id = str(entry.get("eventGroupID") or "")
        act = str(entry.get("action") or "").upper()
        target = entry.get("target") if isinstance(entry.get("target"), dict) else {}
        t_id = str(target.get("id") or "")
        t_type = str(target.get("type") or "").upper()
        t_prop = str(target.get("property") or "")
        t_prop_upper = t_prop.upper()

        key = f"ts:{group_id}:{event_time}:{act}:{t_id}:{t_prop}"

        if entry.get("error"):
            classifications.append(
                AccountClassification(
                    action="weekly",
                    category=9,
                    operation="失敗した操作",
                    target_type="tailnet",
                    occurred_at=occurred_at,
                    key=key,
                    reason="tailscale_error",
                )
            )
            continue

        op_label: str | None = None
        if t_type == "NODE" and act == "CREATE":
            op_label = "端末の追加"
        elif t_type == "USER" and act in ("CREATE", "APPROVE"):
            op_label = "ユーザーの追加"
        elif t_type == "INVITE" and act in ("CREATE", "ACCEPT") and t_prop_upper == "TAILNET_INVITE":
            op_label = "ユーザーの追加"
        elif t_type == "TAILNET" and act == "UPDATE" and t_prop_upper == "ACL":
            op_label = "ACL の変更"

        if op_label is None:
            classifications.append(
                AccountClassification(
                    action="weekly",
                    category=9,
                    operation="その他の操作",
                    target_type="tailnet",
                    occurred_at=occurred_at,
                    key=key,
                    reason="other_operation",
                )
            )
            continue

        classifications.append(
            AccountClassification(
                action="notify",
                category=9,
                operation=op_label,
                target_type="tailnet",
                occurred_at=occurred_at,
                key=key,
                reason="tailscale_watched_change",
            )
        )

    return classifications


def _is_non_bool_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_failing(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("failing")
    parse_timestamp(raw["since"])
    if raw.get("kind") not in ("auth", "other"):
        raise ValueError("failing.kind")
    if not _is_non_bool_int(raw.get("count")) or raw["count"] < 1:
        raise ValueError("failing.count")
    if not isinstance(raw.get("reason"), str) or not raw["reason"]:
        raise ValueError("failing.reason")
    if raw.get("notifiedAt") is not None:
        parse_timestamp(raw["notifiedAt"])
    return {
        "since": raw["since"],
        "kind": raw["kind"],
        "count": raw["count"],
        "reason": raw["reason"],
        "notifiedAt": raw.get("notifiedAt"),
    }


def validate_source_state(source: str, raw: Any) -> dict[str, Any]:
    """1 ソース分の accountDetect 状態を検証し、正規化したコピーを返す。"""
    if not isinstance(raw, dict):
        raise ValueError(f"source.{source}")
    parse_timestamp(raw["enabledAt"])
    if raw.get("coveredUntil") is not None:
        parse_timestamp(raw["coveredUntil"])
    if raw.get("resumeFrom") is not None:
        parse_timestamp(raw["resumeFrom"])
    notified = raw.get("notified")
    if not isinstance(notified, dict):
        raise ValueError(f"source.{source}.notified")
    for k, v in notified.items():
        if not isinstance(k, str) or not _SHA256_32_RE.fullmatch(k) or not isinstance(v, str):
            raise ValueError(f"source.{source}.notified.item")
        parse_timestamp(v)
    failing = _validate_failing(raw.get("failing"))
    recovered_at = raw.get("recoveredAt")
    if recovered_at is not None:
        parse_timestamp(recovered_at)

    result: dict[str, Any] = {
        "enabledAt": raw["enabledAt"],
        "coveredUntil": raw.get("coveredUntil"),
        "resumeFrom": raw.get("resumeFrom"),
        "notified": dict(notified),
        "failing": failing,
        "recoveredAt": recovered_at,
    }
    if source == "github":
        snap = raw.get("snapshot")
        if not isinstance(snap, dict):
            raise ValueError("source.github.snapshot")
        clean_snap: dict[str, dict[str, str]] = {}
        for repo_key, items in snap.items():
            if not isinstance(repo_key, str) or not repo_key or not isinstance(items, dict):
                raise ValueError("source.github.snapshot.repo")
            clean_items: dict[str, str] = {}
            for item_key, h_val in items.items():
                if (
                    not isinstance(item_key, str)
                    or item_key not in GITHUB_ITEM_OPERATIONS
                    or not isinstance(h_val, str)
                    or not _SHA256_64_RE.fullmatch(h_val)
                ):
                    raise ValueError("source.github.snapshot.item")
                clean_items[item_key] = h_val
            clean_snap[repo_key] = clean_items
        result["snapshot"] = clean_snap
    return result


def validate_guard_lost(raw: Any) -> dict[str, dict[str, Any]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("guardLost")
    cleaned: dict[str, dict[str, Any]] = {}
    for k, item in raw.items():
        if not isinstance(k, str) or not _SHA256_32_RE.fullmatch(k) or not isinstance(item, dict):
            raise ValueError("guardLost.item")
        src = item.get("source")
        if src not in ("gcp_admin", "gcp_prod", "gcp_billing"):
            raise ValueError("guardLost.source")
        gname = item.get("guardName")
        if gname not in VALID_GUARD_NAMES:
            raise ValueError("guardLost.guardName")
        role = item.get("role")
        if not isinstance(role, str) or (role != "カスタムロール" and not _PREDEFINED_ROLE_RE.fullmatch(role)):
            raise ValueError("guardLost.role")
        parse_timestamp(item["occurredAt"])
        if item.get("notifiedAt") is not None:
            parse_timestamp(item["notifiedAt"])
        cleaned[k] = {
            "source": src,
            "guardName": gname,
            "role": role,
            "occurredAt": item["occurredAt"],
            "notifiedAt": item.get("notifiedAt"),
        }
    return cleaned


def validate_tokens_state(raw: Any) -> dict[str, dict[str, str | None]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("tokens")
    cleaned: dict[str, dict[str, str | None]] = {}
    for svc, item in raw.items():
        if svc not in ("github", "cloudflare") or not isinstance(item, dict):
            raise ValueError("tokens.item")
        checked = item.get("checkedAt")
        if checked is not None:
            parse_timestamp(checked)
        exp = item.get("expiryNotified")
        if exp is not None and not isinstance(exp, str):
            raise ValueError("tokens.expiryNotified")
        cleaned[svc] = {"checkedAt": checked, "expiryNotified": exp}
    return cleaned


def empty_source_state(source: str, *, enabled_at: datetime, covered_until: datetime | None) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "enabledAt": format_utc(enabled_at),
        "coveredUntil": format_utc(covered_until) if covered_until is not None else None,
        "resumeFrom": None,
        "notified": {},
        "failing": None,
        "recoveredAt": None,
    }
    if source == "github":
        rec["snapshot"] = {}
    return rec


def prepare_account_detect_for_mode_switch(raw: Any) -> dict[str, Any] | None:
    """simulate と on の切り替え時に accountDetect を引き継ぎ、再通知用の項目だけ初期化する。"""
    if not isinstance(raw, dict):
        return None
    copied = deepcopy(raw)
    sources = copied.get("sources")
    if isinstance(sources, dict):
        for src in sources.values():
            if isinstance(src, dict):
                src["failing"] = None
                src["recoveredAt"] = None
    guard_lost = copied.get("guardLost")
    if isinstance(guard_lost, dict):
        for item in guard_lost.values():
            if isinstance(item, dict):
                item["notifiedAt"] = None
    return copied


def _http_status_from_exc(exc: Exception) -> int | None:
    if isinstance(exc, TailscaleTokenExchangeError):
        return exc.status_code
    resp = getattr(exc, "response", None)
    status = getattr(resp, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return status
    return None


def _is_github_rate_limit_403(exc: Exception) -> bool:
    resp = getattr(exc, "response", None)
    if resp is None or getattr(resp, "status_code", None) != 403:
        return False
    headers = getattr(resp, "headers", None)
    if isinstance(headers, dict) or hasattr(headers, "items"):
        for k, v in headers.items():
            kl = str(k).lower()
            if kl == "retry-after" and str(v).strip():
                return True
            if kl == "x-ratelimit-remaining" and str(v).strip() == "0":
                return True
    text = getattr(resp, "text", None)
    if isinstance(text, str) and "rate limit" in text.lower():
        return True
    return False


def classify_source_exception(source: str, exc: Exception) -> tuple[str, str]:
    """例外を ('auth' | 'other', 表示理由) に分類する。"""
    if isinstance(exc, TailscaleTokenExchangeError):
        if exc.status_code in (400, 401, 403):
            return "auth", f"認証に失敗した（HTTP {exc.status_code}）"
        return "other", GAP_REASON_UNREADABLE

    status = _http_status_from_exc(exc)
    if status in (401, 403):
        if source == "github" and status == 403 and _is_github_rate_limit_403(exc):
            return "other", GAP_REASON_UNREADABLE
        return "auth", f"認証に失敗した（HTTP {status}）"
    return "other", GAP_REASON_UNREADABLE


def _safe_error_label(exc: Exception) -> str:
    status = _http_status_from_exc(exc)
    if status is not None:
        return f"HTTP{status}"
    name = type(exc).__name__
    if re.fullmatch(r"[A-Za-z0-9_]+", name):
        return name
    return "Error"


def _record_source_failure(
    src_state: dict[str, Any],
    *,
    kind: str,
    reason: str,
    now: datetime,
    immediate: bool = False,
) -> tuple[bool, bool]:
    """ソースの failing 状態を更新し、(should_notify_slack, suppressed_reoccur) を返す。"""
    prev = src_state.get("failing")
    if not isinstance(prev, dict):
        failing = {
            "since": format_utc(now),
            "kind": kind,
            "count": 1,
            "reason": reason,
            "notifiedAt": None,
        }
    else:
        notified_at = prev.get("notifiedAt")
        if notified_at is not None:
            failing = {
                "since": prev["since"],
                "kind": kind,
                "count": prev["count"],
                "reason": reason,
                "notifiedAt": notified_at,
            }
        else:
            count = prev["count"] + 1 if prev.get("kind") == kind else 1
            failing = {
                "since": prev["since"],
                "kind": kind,
                "count": count,
                "reason": reason,
                "notifiedAt": None,
            }
    src_state["failing"] = failing

    if failing.get("notifiedAt") is not None:
        return False, False

    since_dt = parse_timestamp(failing["since"])
    threshold_met = (
        immediate
        or (kind == "auth" and failing["count"] >= 2)
        or (kind == "other" and now - since_dt >= GAP_OTHER_DELAY)
    )
    if not threshold_met:
        return False, False

    rec_raw = src_state.get("recoveredAt")
    if isinstance(rec_raw, str) and now - parse_timestamp(rec_raw) <= GAP_REOPEN_SUPPRESS:
        failing["notifiedAt"] = format_utc(now)
        return False, True
    return True, False


def _order_sources(
    enabled_sources: tuple[str, ...],
    sources_state: dict[str, dict[str, Any]],
    now: datetime,
) -> list[str]:
    """failing のないソースを coveredUntil が古い順に並べ、その後に failing ソースをローテーションして並べる。"""
    healthy: list[tuple[datetime, int, str]] = []
    failing: list[str] = []
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    for idx, src in enumerate(enabled_sources):
        st = sources_state.get(src)
        if isinstance(st, dict) and st.get("failing") is not None:
            failing.append(src)
        else:
            cov_raw = st.get("coveredUntil") if isinstance(st, dict) else None
            cov_dt = parse_timestamp(cov_raw) if isinstance(cov_raw, str) else epoch
            healthy.append((cov_dt, idx, src))
    healthy.sort(key=lambda item: (item[0], item[1]))
    ordered = [src for _, _, src in healthy]
    if failing:
        slot = int(now.timestamp()) // 300
        offset = slot % len(failing)
        ordered.extend(failing[offset:] + failing[:offset])
    return ordered


def _last_entry_timestamp(source: str, entries: list[dict[str, Any]]) -> datetime | None:
    """古い順に返るログ一覧から、最後の有効な記録の時刻を返す。"""
    if source in ("gcp_admin", "gcp_prod", "gcp_billing"):
        for entry in reversed(entries):
            if not isinstance(entry, dict):
                continue
            raw_ts = entry.get("timestamp")
            if isinstance(raw_ts, str):
                try:
                    return parse_timestamp(raw_ts)
                except ValueError:
                    continue
        return None
    if source == "cloudflare":
        for entry in reversed(entries):
            if not isinstance(entry, dict):
                continue
            action_obj = entry.get("action")
            if not isinstance(action_obj, dict):
                continue
            raw_ts = action_obj.get("time")
            if isinstance(raw_ts, str):
                try:
                    return parse_timestamp(raw_ts)
                except ValueError:
                    continue
        return None
    return None


def _advance_progressed_end(
    progressed_end: datetime | None,
    last_ts: datetime | None,
    seg_start: datetime,
    seg_end: datetime,
) -> datetime | None:
    if last_ts is None:
        return progressed_end
    clamped = max(seg_start, min(last_ts, seg_end))
    if progressed_end is None or clamped > progressed_end:
        return clamped
    return progressed_end


def _read_log_window_with_split(
    fetch_fn: Any,
    *,
    source: str,
    now_fn: Any,
    window_start: datetime,
    window_end: datetime,
    source_deadline: datetime,
) -> tuple[bool, list[dict[str, Any]], datetime | None, Exception | None, bool]:
    """[window_start, window_end) のログを 20 ページ上限で分割しながら古い順に読む。

    ページ取得の途中で失敗・締め切り超過しても、読めたページの記録と最後の記録時刻を保持する。
    戻り値: (ok, entries, progressed_end, error, hit_deadline)
    """
    if window_start >= window_end:
        return True, [], window_end, None, False

    stack: list[tuple[datetime, datetime]] = [(window_start, window_end)]
    collected: list[dict[str, Any]] = []
    progressed_end: datetime | None = None
    split_fallback: tuple[list[dict[str, Any]], datetime | None, datetime, datetime] | None = None

    def apply_split_fallback() -> None:
        nonlocal progressed_end
        if split_fallback is None:
            return
        fb_entries, fb_ts, fb_start, fb_end = split_fallback
        if fb_entries and (
            progressed_end is None
            or (fb_ts is not None and fb_ts > progressed_end)
        ):
            collected.extend(fb_entries)
            progressed_end = _advance_progressed_end(
                progressed_end, fb_ts, fb_start, fb_end
            )

    while stack:
        if now_fn() >= source_deadline:
            apply_split_fallback()
            return True, collected, progressed_end, None, True

        seg_start, seg_end = stack.pop()
        try:
            entries = fetch_fn(seg_start, seg_end, source_deadline)
            if not isinstance(entries, list):
                raise ValueError("log_entries")
        except AccountLogPartialError as partial:
            if isinstance(partial.entries, list) and partial.entries:
                collected.extend(partial.entries)
                last_ts = _last_entry_timestamp(source, partial.entries)
                progressed_end = _advance_progressed_end(
                    progressed_end, last_ts, seg_start, seg_end
                )
            apply_split_fallback()
            cause = partial.cause
            if isinstance(cause, AccountDetectDeadlineError):
                return True, collected, progressed_end, None, True
            return False, collected, progressed_end, cause, False
        except AccountDetectDeadlineError:
            apply_split_fallback()
            return True, collected, progressed_end, None, True
        except AccountLogPageLimitError as exc:
            half = (seg_end - seg_start) / 2
            if half < MIN_SPLIT_DURATION:
                if exc.entries:
                    collected.extend(exc.entries)
                    last_ts = _last_entry_timestamp(source, exc.entries)
                    progressed_end = _advance_progressed_end(
                        progressed_end, last_ts, seg_start, seg_end
                    )
                apply_split_fallback()
                return False, collected, progressed_end, exc, False
            if exc.entries:
                fb_ts = _last_entry_timestamp(source, exc.entries)
                if split_fallback is None or (
                    fb_ts is not None
                    and (split_fallback[1] is None or fb_ts > split_fallback[1])
                ):
                    split_fallback = (exc.entries, fb_ts, seg_start, seg_end)
            mid = seg_start + half
            stack.append((mid, seg_end))
            stack.append((seg_start, mid))
            continue
        except Exception as exc:
            apply_split_fallback()
            return False, collected, progressed_end, exc, False

        collected.extend(entries)
        progressed_end = seg_end
        if (
            split_fallback is not None
            and split_fallback[1] is not None
            and progressed_end >= split_fallback[1]
        ):
            split_fallback = None

    return True, collected, progressed_end, None, False


def _fetch_github_settings_source(
    api: Any,
    *,
    config: AccountDetectConfig,
    token: str,
    now_fn: Any,
    source_deadline: datetime,
) -> tuple[dict[str, dict[str, Any]], list[Exception], str | None, bool]:
    """GitHub の対象リポジトリ設定を取得する。

    戻り値: (fetched_by_repo, errors, token_expiration_header, hit_deadline)
    """
    fetched: dict[str, dict[str, Any]] = {}
    errors: list[Exception] = []
    token_exp_header: str | None = None
    hit_deadline = False

    def call_get(
        path: str,
        *,
        params: dict[str, Any] | None = None,
        paginate: bool = False,
        list_key: str | None = None,
    ) -> Any:
        nonlocal token_exp_header
        if now_fn() >= source_deadline:
            raise AccountDetectDeadlineError("github_deadline")
        res = api.github_settings_get(
            path,
            token,
            params=params,
            paginate=paginate,
            list_key=list_key,
            max_pages=GITHUB_MAX_PAGES,
            deadline=source_deadline,
        )
        if isinstance(res, tuple) and len(res) == 2:
            data, exp_hdr = res
        else:
            data, exp_hdr = res, None
        if isinstance(exp_hdr, str) and exp_hdr.strip():
            token_exp_header = exp_hdr.strip()
        return data

    pub_repo = config.public_repo
    pub_lower = pub_repo.lower()
    pub_bucket = fetched.setdefault(pub_lower, {})

    # 1. environments と deploy_branches（公開リポジトリ）
    try:
        envs_data = call_get(
            f"/repos/{pub_repo}/environments",
            paginate=True,
            list_key="environments",
        )
        if not isinstance(envs_data, dict) or not isinstance(envs_data.get("environments"), list):
            raise ValueError("github_environments")
        pub_bucket["environments"] = envs_data

        custom_env_names: list[str] = []
        for env in envs_data["environments"]:
            if not isinstance(env, dict):
                continue
            pol = env.get("deployment_branch_policy")
            if isinstance(pol, dict) and pol.get("custom_branch_policies") is True:
                name = env.get("name")
                if isinstance(name, str) and name:
                    custom_env_names.append(name)

        try:
            branches_by_env: dict[str, Any] = {}
            for env_name in sorted(custom_env_names):
                encoded = quote(env_name, safe="")
                b_data = call_get(
                    f"/repos/{pub_repo}/environments/{encoded}/deployment-branch-policies",
                    paginate=True,
                    list_key="branch_policies",
                )
                branches_by_env[env_name] = b_data
            pub_bucket["deploy_branches"] = branches_by_env
        except AccountDetectDeadlineError:
            hit_deadline = True
        except Exception as exc:
            errors.append(exc)
    except AccountDetectDeadlineError:
        hit_deadline = True
    except Exception as exc:
        errors.append(exc)

    # 2. rulesets（公開リポジトリ）
    if not hit_deadline:
        try:
            rs_list = call_get(f"/repos/{pub_repo}/rulesets", paginate=True)
            if not isinstance(rs_list, list):
                raise ValueError("github_rulesets")
            details: list[dict[str, Any]] = []
            for rs in rs_list:
                if not isinstance(rs, dict) or rs.get("id") is None:
                    raise ValueError("github_rulesets.id")
                detail = call_get(f"/repos/{pub_repo}/rulesets/{rs['id']}")
                if not isinstance(detail, dict):
                    raise ValueError("github_rulesets.detail")
                details.append(detail)
            pub_bucket["rulesets"] = details
        except AccountDetectDeadlineError:
            hit_deadline = True
        except Exception as exc:
            errors.append(exc)

    # 3. main_rules（公開リポジトリ）
    if not hit_deadline:
        try:
            m_rules = call_get(f"/repos/{pub_repo}/rules/branches/main", paginate=True)
            m_branch = call_get(f"/repos/{pub_repo}/branches/main")
            if not isinstance(m_rules, list) or not isinstance(m_branch, dict):
                raise ValueError("github_main_rules")
            pub_bucket["main_rules"] = {"rules": m_rules, "branch": m_branch}
        except AccountDetectDeadlineError:
            hit_deadline = True
        except Exception as exc:
            errors.append(exc)

    # 4. collaborators / invitations / deploy_keys（公開・非公開すべて）
    all_repos: list[str] = [pub_repo]
    seen_lower = {pub_lower}
    for priv in config.private_repos:
        if priv.lower() not in seen_lower:
            seen_lower.add(priv.lower())
            all_repos.append(priv)

    for repo in all_repos:
        if hit_deadline:
            break
        bucket = fetched.setdefault(repo.lower(), {})
        for item_name, path, params in (
            ("collaborators", f"/repos/{repo}/collaborators", {"affiliation": "all"}),
            ("invitations", f"/repos/{repo}/invitations", None),
            ("deploy_keys", f"/repos/{repo}/keys", None),
        ):
            if hit_deadline:
                break
            try:
                data = call_get(path, params=params, paginate=True)
                if not isinstance(data, list):
                    raise ValueError(f"github_{item_name}")
                bucket[item_name] = data
            except AccountDetectDeadlineError:
                hit_deadline = True
            except Exception as exc:
                errors.append(exc)

    return fetched, errors, token_exp_header, hit_deadline


def _build_grouped_findings(
    notify_items: list[AccountClassification],
) -> list[AccountFindingCandidate]:
    """同じサービス・操作の種類・対象の種類の通知候補を 1 つの Finding にまとめる。"""
    groups: dict[tuple[int, str, str], list[AccountClassification]] = {}
    for cls in notify_items:
        g_key = (cls.category, cls.operation, cls.target_type)
        groups.setdefault(g_key, []).append(cls)

    findings: list[AccountFindingCandidate] = []
    for (category, operation, target_type), items in groups.items():
        earliest = min(c.occurred_at for c in items)
        svc_label = CATEGORY_SERVICE_LABELS[category]
        count = len(items)
        role_suffix = ""
        if category == 5 and operation == "権限の付与":
            roles = sorted({r for c in items for r in c.roles if _PREDEFINED_ROLE_RE.fullmatch(r)})
            if len(roles) == 1:
                role_suffix = f"（{roles[0]}）"
            elif len(roles) > 1:
                role_suffix = f"（{roles[0]} ほか）"
        desc = f"{format_jst_short(earliest)} {svc_label}：{operation}（{target_type}）{count} 件{role_suffix}"
        sorted_keys = sorted(c.key for c in items)
        finding_key = "acct:" + sha256_prefix(json.dumps(sorted_keys, ensure_ascii=False))
        findings.append(
            AccountFindingCandidate(
                key=finding_key,
                category=category,
                occurred_at=earliest,
                description=desc,
                stop_eligible=False,
                service_url=SERVICE_CONSOLE_URLS[category],
            )
        )
    findings.sort(key=lambda f: (f.occurred_at, f.category, f.description))
    return findings


def _parse_expiration_value(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith(" UTC"):
        text = text[:-4] + "+00:00"
    for fmt in ("%Y-%m-%d %H:%M:%S %z", "%Y-%m-%d %H:%M:%S%z"):
        try:
            return datetime.strptime(text, fmt).astimezone(timezone.utc)
        except ValueError:
            pass
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def run_account_detect(watch: Any) -> AccountDetectRunResult:
    """Watch から呼ばれる I/O 付きラッパー。

    例外はソース単位で捕捉してログ出力のみ行い、watch.error は呼ばない。
    新しい状態は watch.state に直接入れず戻り値で返す。
    """
    cfg = watch.cfg
    acct_cfg: AccountDetectConfig | None = cfg.account_detect
    if acct_cfg is None or not acct_cfg.services or not cfg.button_url:
        return AccountDetectRunResult(
            findings=[],
            new_state=None,
            force_save=False,
            gap_notify_sources=[],
            gap_suppressed_sources=[],
            gap_recovered=False,
            guard_notify_keys=[],
            guard_recovered=False,
            token_expiry_alerts=[],
        )

    now = watch.now()
    enabled_sources = acct_cfg.enabled_sources()
    enabled_set = set(enabled_sources)

    acct_deadline = min(
        now + timedelta(seconds=ACCOUNT_DETECT_BUDGET_SECONDS),
        watch.started + timedelta(seconds=WATCH_OVERALL_DEADLINE_SECONDS),
    )

    # 1. 既存の accountDetect 状態をソース単位で検証する。
    raw_ad = watch.state.get("accountDetect")
    prev_ad_valid = isinstance(raw_ad, dict)
    raw_sources = raw_ad.get("sources") if prev_ad_valid and isinstance(raw_ad.get("sources"), dict) else {}
    saved_at_raw = raw_ad.get("savedAt") if prev_ad_valid else None
    if saved_at_raw is not None:
        try:
            parse_timestamp(saved_at_raw)
        except (TypeError, ValueError):
            saved_at_raw = None

    try:
        prev_guard_lost = validate_guard_lost(raw_ad.get("guardLost") if prev_ad_valid else None)
    except (ValueError, KeyError, TypeError):
        watch.log("WARN: account_detect invalid_guard_lost_state")
        prev_guard_lost = {}

    try:
        prev_tokens = validate_tokens_state(raw_ad.get("tokens") if prev_ad_valid else None)
    except (ValueError, KeyError, TypeError):
        watch.log("WARN: account_detect invalid_tokens_state")
        prev_tokens = {}

    sources_state: dict[str, dict[str, Any]] = {}
    first_run_sources: set[str] = set()
    corrupted_github = False
    has_disabled_pruned = False

    if prev_ad_valid and isinstance(raw_ad.get("sources"), dict):
        if any(s not in enabled_set for s in raw_ad["sources"]):
            has_disabled_pruned = True
    if any(item["source"] not in enabled_set for item in prev_guard_lost.values()):
        has_disabled_pruned = True

    guard_lost: dict[str, dict[str, Any]] = {
        k: deepcopy(v)
        for k, v in prev_guard_lost.items()
        if v["source"] in enabled_set
    }
    tokens_state: dict[str, dict[str, str | None]] = deepcopy(prev_tokens)

    for src in enabled_sources:
        if raw_ad is not None and not prev_ad_valid:
            # accountDetect 全体が壊れていた場合は各ソースを破損扱いで初期化する。
            watch.log(f"WARN: account_detect source={src} error=InvalidState")
            if src == "github":
                sources_state[src] = empty_source_state(src, enabled_at=now, covered_until=None)
                corrupted_github = True
            else:
                sources_state[src] = empty_source_state(
                    src, enabled_at=now - LOG_LOOKBACK, covered_until=now - LOG_LOOKBACK
                )
            first_run_sources.add(src)
            continue

        if src not in raw_sources:
            sources_state[src] = empty_source_state(src, enabled_at=now, covered_until=now)
            first_run_sources.add(src)
            continue

        try:
            sources_state[src] = validate_source_state(src, raw_sources[src])
        except (ValueError, KeyError, TypeError):
            watch.log(f"WARN: account_detect source={src} error=InvalidState")
            if src == "github":
                sources_state[src] = empty_source_state(src, enabled_at=now, covered_until=None)
                corrupted_github = True
            else:
                sources_state[src] = empty_source_state(
                    src, enabled_at=now - LOG_LOOKBACK, covered_until=now - LOG_LOOKBACK
                )
            first_run_sources.add(src)

    # 比較用に初期スナップショットを保持する。
    prev_sources_cmp = deepcopy(sources_state)
    prev_guard_lost_cmp = deepcopy(guard_lost)
    prev_tokens_cmp = deepcopy(tokens_state)

    had_active_gap_before = any(
        isinstance(st.get("failing"), dict) and st["failing"].get("notifiedAt") is not None
        for st in sources_state.values()
    )
    had_notified_guard_before = any(
        item.get("notifiedAt") is not None for item in guard_lost.values()
    )

    notify_classifications: list[AccountClassification] = []
    gap_notify_sources: list[str] = []
    gap_suppressed_sources: list[str] = []
    recovered_any_gap_source = False
    restored_any_notified_guard = False
    reached_now_sources: set[str] = set()
    token_expiry_alerts: list[tuple[str, datetime]] = []

    ordered_sources = _order_sources(enabled_sources, sources_state, now)

    # notify_cfg は github / cloudflare を使うときだけ読む。
    notify_cfg: dict[str, str | None] | None = None
    notify_cfg_loaded = False

    def get_notify_cfg() -> dict[str, str | None] | None:
        nonlocal notify_cfg, notify_cfg_loaded
        if not notify_cfg_loaded:
            notify_cfg_loaded = True
            notify_cfg = watch.load_notify()
        return notify_cfg

    for src in ordered_sources:
        src_state = sources_state[src]
        is_brand_new = (
            src in first_run_sources
            and src not in raw_sources
            and (raw_ad is None or prev_ad_valid)
        )
        enabled_at = parse_timestamp(src_state["enabledAt"])

        cur_now = watch.now()
        if cur_now >= acct_deadline:
            # 締め切りで読めなかったソース
            cov_raw = src_state.get("coveredUntil")
            cov_dt = parse_timestamp(cov_raw) if isinstance(cov_raw, str) else None
            if cov_dt is not None and cur_now - cov_dt >= GAP_DEADLINE_DELAY:
                should_notify, suppressed = _record_source_failure(
                    src_state,
                    kind="other",
                    reason=GAP_REASON_UNREADABLE,
                    now=cur_now,
                )
                if should_notify:
                    gap_notify_sources.append(src)
                elif suppressed:
                    gap_suppressed_sources.append(src)
            continue

        source_deadline = min(cur_now + timedelta(seconds=SOURCE_BUDGET_SECONDS), acct_deadline)

        # ---- GitHub ----
        if src == "github":
            ncfg = get_notify_cfg()
            gh_token = ncfg.get("github_settings_token") if isinstance(ncfg, dict) else None
            if not gh_token:
                watch.log("WARN: account_detect source=github error=MissingToken")
                should_notify, suppressed = _record_source_failure(
                    src_state,
                    kind="auth",
                    reason=GAP_REASON_MISSING_AUTH,
                    now=cur_now,
                    immediate=corrupted_github,
                )
                if should_notify:
                    gap_notify_sources.append(src)
                elif suppressed:
                    gap_suppressed_sources.append(src)
                continue

            fetched, gh_errors, exp_hdr, hit_deadline = _fetch_github_settings_source(
                watch.api,
                config=acct_cfg,
                token=gh_token,
                now_fn=watch.now,
                source_deadline=source_deadline,
            )

            # 読めた項目は比べて通知し、スナップショットを更新する。
            prev_cov_raw = src_state.get("coveredUntil")
            prev_cov_dt = parse_timestamp(prev_cov_raw) if isinstance(prev_cov_raw, str) else None
            try:
                gh_cls, new_snap = evaluate_github_settings(
                    fetched,
                    src_state.get("snapshot") or {},
                    config=acct_cfg,
                    now=cur_now,
                    prev_covered_until=prev_cov_dt,
                )
                src_state["snapshot"] = new_snap
                if not is_brand_new and not corrupted_github:
                    for cls in gh_cls:
                        if cls.action == "notify":
                            notify_classifications.append(cls)
            except Exception as exc:
                gh_errors.append(exc)

            # GitHub 設定トークンの有効期限ヘッダー確認（追加の API 呼び出しはしない）。
            if exp_hdr:
                exp_dt = _parse_expiration_value(exp_hdr)
                if exp_dt is not None and exp_dt - cur_now < TOKEN_EXPIRY_WARN:
                    exp_key = format_utc(exp_dt)
                    tok_rec = tokens_state.setdefault("github", {"checkedAt": None, "expiryNotified": None})
                    if tok_rec.get("expiryNotified") != exp_key:
                        token_expiry_alerts.append(("github", exp_dt))

            if gh_errors:
                for exc in gh_errors:
                    watch.log(f"WARN: account_detect source=github error={_safe_error_label(exc)}")
                # auth エラーが 1 つでもあれば auth を優先する。
                chosen_kind = "other"
                chosen_reason = GAP_REASON_UNREADABLE
                for exc in gh_errors:
                    k, r = classify_source_exception("github", exc)
                    if k == "auth":
                        chosen_kind, chosen_reason = k, r
                        break
                    chosen_kind, chosen_reason = k, r
                should_notify, suppressed = _record_source_failure(
                    src_state,
                    kind=chosen_kind,
                    reason=GAP_REASON_CORRUPTED_GITHUB if corrupted_github else chosen_reason,
                    now=cur_now,
                    immediate=corrupted_github,
                )
                if should_notify:
                    gap_notify_sources.append(src)
                elif suppressed:
                    gap_suppressed_sources.append(src)
            elif hit_deadline:
                watch.log("WARN: account_detect source=github error=DeadlineExceeded")
                if corrupted_github:
                    should_notify, suppressed = _record_source_failure(
                        src_state,
                        kind="other",
                        reason=GAP_REASON_CORRUPTED_GITHUB,
                        now=cur_now,
                        immediate=True,
                    )
                    if should_notify:
                        gap_notify_sources.append(src)
                    elif suppressed:
                        gap_suppressed_sources.append(src)
                elif prev_cov_dt is not None and cur_now - prev_cov_dt >= GAP_DEADLINE_DELAY:
                    should_notify, suppressed = _record_source_failure(
                        src_state,
                        kind="other",
                        reason=GAP_REASON_UNREADABLE,
                        now=cur_now,
                    )
                    if should_notify:
                        gap_notify_sources.append(src)
                    elif suppressed:
                        gap_suppressed_sources.append(src)
            else:
                src_state["coveredUntil"] = format_utc(cur_now)
                reached_now_sources.add(src)
                if corrupted_github:
                    # 状態破損時はスナップショットを再構築しつつ、その回で検知不能通知を出す。
                    should_notify, suppressed = _record_source_failure(
                        src_state,
                        kind="other",
                        reason=GAP_REASON_CORRUPTED_GITHUB,
                        now=cur_now,
                        immediate=True,
                    )
                    if should_notify:
                        gap_notify_sources.append(src)
                    elif suppressed:
                        gap_suppressed_sources.append(src)
                elif src_state.get("failing") is not None:
                    prev_fail = src_state["failing"]
                    if (
                        prev_fail.get("reason") == GAP_REASON_CORRUPTED_GITHUB
                        and prev_fail.get("notifiedAt") is None
                    ):
                        gap_notify_sources.append(src)
                    else:
                        if prev_fail.get("notifiedAt") is not None:
                            src_state["recoveredAt"] = format_utc(cur_now)
                            recovered_any_gap_source = True
                        src_state["failing"] = None
            continue

        # ---- ログを読むソース（gcp_admin / gcp_prod / gcp_billing / cloudflare / tailscale）----
        cf_token: str | None = None
        if src == "cloudflare":
            ncfg = get_notify_cfg()
            cf_token = ncfg.get("cloudflare_api_token") if isinstance(ncfg, dict) else None
            if not cf_token:
                watch.log("WARN: account_detect source=cloudflare error=MissingToken")
                should_notify, suppressed = _record_source_failure(
                    src_state,
                    kind="auth",
                    reason=GAP_REASON_MISSING_AUTH,
                    now=cur_now,
                )
                if should_notify:
                    gap_notify_sources.append(src)
                elif suppressed:
                    gap_suppressed_sources.append(src)
                continue

        def make_fetcher(source_name: str, token_val: str | None):
            if source_name == "gcp_admin":
                res_name = f"projects/{cfg.admin}"
                return lambda s, e, dl: watch.api.list_account_audit_logs(
                    res_name, s, e, max_pages=LOG_MAX_PAGES, deadline=dl
                )
            if source_name == "gcp_prod":
                res_name = f"projects/{cfg.prod}"
                return lambda s, e, dl: watch.api.list_account_audit_logs(
                    res_name, s, e, max_pages=LOG_MAX_PAGES, deadline=dl
                )
            if source_name == "gcp_billing":
                res_name = f"billingAccounts/{acct_cfg.billing_account_id}"
                return lambda s, e, dl: watch.api.list_account_audit_logs(
                    res_name, s, e, max_pages=LOG_MAX_PAGES, deadline=dl
                )
            if source_name == "cloudflare":
                return lambda s, e, dl: watch.api.list_cloudflare_audit_logs(
                    acct_cfg.cloudflare_account_id,
                    token_val,
                    s,
                    e,
                    max_pages=LOG_MAX_PAGES,
                    deadline=dl,
                )
            if source_name == "tailscale":
                return lambda s, e, dl: watch.api.list_tailscale_config_logs(
                    acct_cfg.tailscale_client_id,
                    acct_cfg.tailscale_audience,
                    s,
                    e,
                    deadline=dl,
                )
            raise ValueError(source_name)

        fetcher = make_fetcher(src, cf_token)

        all_entries: list[dict[str, Any]] = []
        source_error: Exception | None = None
        source_hit_deadline = False
        covered_advanced = False

        # 1 回に coveredUntil の 24 時間前から min(coveredUntil + 24 時間, now) まで読み、今に着くまで繰り返す。
        while True:
            loop_now = watch.now()
            if loop_now >= source_deadline:
                source_hit_deadline = True
                break

            cov_raw = src_state.get("coveredUntil")
            cov_dt = parse_timestamp(cov_raw) if isinstance(cov_raw, str) else cur_now
            win_end = min(cov_dt + LOG_STEP, cur_now)
            resume_raw = src_state.get("resumeFrom")
            if isinstance(resume_raw, str):
                win_start = parse_timestamp(resume_raw)
            elif is_brand_new:
                win_start = cov_dt - LOG_LOOKBACK
            else:
                win_start = max(cov_dt - LOG_LOOKBACK, enabled_at)

            if win_start >= win_end:
                src_state["resumeFrom"] = None
                src_state["coveredUntil"] = format_utc(win_end)
                covered_advanced = True
                if win_end >= cur_now:
                    reached_now_sources.add(src)
                    break
                continue

            ok, chunk_entries, progressed_end, err, hit_dl = _read_log_window_with_split(
                fetcher,
                source=src,
                now_fn=watch.now,
                window_start=win_start,
                window_end=win_end,
                source_deadline=source_deadline,
            )
            all_entries.extend(chunk_entries)

            if not ok:
                source_error = err
                if progressed_end is not None and progressed_end < win_end:
                    src_state["resumeFrom"] = format_utc(progressed_end)
                break

            if hit_dl:
                source_hit_deadline = True
                if progressed_end is not None and progressed_end < win_end:
                    src_state["resumeFrom"] = format_utc(progressed_end)
                break

            # 区間の終わりまで読めた
            src_state["resumeFrom"] = None
            src_state["coveredUntil"] = format_utc(win_end)
            covered_advanced = True

            if win_end >= cur_now:
                reached_now_sources.add(src)
                break

        # 途中まででも読めた分を判定・通知する（初回は通知しない）。
        gcp_project_ids = frozenset(
            p.strip().lower()
            for p in (cfg.admin, cfg.prod)
            if isinstance(p, str) and p.strip()
        )
        if all_entries and not is_brand_new:
            guard_transitions: list[GuardTransition] = []
            try:
                if src in ("gcp_admin", "gcp_prod", "gcp_billing"):
                    cls_list, guard_transitions = _evaluate_gcp_logs_with_guards(
                        all_entries,
                        source=src,
                        config=acct_cfg,
                        known_principals=cfg.known_principals,
                        now=cur_now,
                        project_ids=gcp_project_ids,
                    )
                elif src == "cloudflare":
                    cls_list = evaluate_cloudflare_logs(
                        all_entries,
                        config=acct_cfg,
                        now=cur_now,
                    )
                else:
                    cls_list = evaluate_tailscale_logs(
                        all_entries,
                        config=acct_cfg,
                        now=cur_now,
                    )
            except Exception as exc:
                cls_list = []
                guard_transitions = []
                if source_error is None:
                    source_error = exc

            notified_map: dict[str, str] = src_state["notified"]
            for cls in cls_list:
                if cls.occurred_at < enabled_at:
                    continue
                if cls.action == "notify":
                    key_hash = sha256_prefix(cls.key)
                    if key_hash in notified_map:
                        continue
                    notified_map[key_hash] = format_utc(cls.occurred_at)
                    notify_classifications.append(cls)

            # guardLost の更新（時刻順に適用し、打ち消し操作を読んだときだけ消す）。
            for tr in guard_transitions:
                if tr.occurred_at < enabled_at:
                    continue
                existing = guard_lost.get(tr.unit_key)
                if tr.is_remove:
                    if existing is None:
                        guard_lost[tr.unit_key] = {
                            "source": src,
                            "guardName": tr.guard_name,
                            "role": tr.role,
                            "occurredAt": format_utc(tr.occurred_at),
                            "notifiedAt": None,
                        }
                else:
                    if existing is not None and tr.occurred_at >= parse_timestamp(existing["occurredAt"]):
                        if existing.get("notifiedAt") is not None:
                            restored_any_notified_guard = True
                        del guard_lost[tr.unit_key]

        # coveredUntil が進んだ回だけ、25 時間より前の notified キーを整理する（判定後に実行して重複通知を防ぐ）。
        if covered_advanced:
            final_cov_raw = src_state.get("coveredUntil")
            if isinstance(final_cov_raw, str):
                prune_cutoff = parse_timestamp(final_cov_raw) - NOTIFIED_RETENTION
                src_state["notified"] = {
                    k: v
                    for k, v in src_state["notified"].items()
                    if parse_timestamp(v) >= prune_cutoff
                }

        # 失敗・復旧の反映
        if source_error is not None:
            watch.log(f"WARN: account_detect source={src} error={_safe_error_label(source_error)}")
            kind, reason = classify_source_exception(src, source_error)
            should_notify, suppressed = _record_source_failure(
                src_state,
                kind=kind,
                reason=reason,
                now=cur_now,
            )
            if should_notify:
                gap_notify_sources.append(src)
            elif suppressed:
                gap_suppressed_sources.append(src)
        elif source_hit_deadline:
            watch.log(f"WARN: account_detect source={src} error=DeadlineExceeded")
            cov_raw = src_state.get("coveredUntil")
            cov_dt = parse_timestamp(cov_raw) if isinstance(cov_raw, str) else None
            if cov_dt is not None and cur_now - cov_dt >= GAP_DEADLINE_DELAY:
                should_notify, suppressed = _record_source_failure(
                    src_state,
                    kind="other",
                    reason=GAP_REASON_UNREADABLE,
                    now=cur_now,
                )
                if should_notify:
                    gap_notify_sources.append(src)
                elif suppressed:
                    gap_suppressed_sources.append(src)
        elif src in reached_now_sources:
            if src_state.get("failing") is not None:
                if src_state["failing"].get("notifiedAt") is not None:
                    src_state["recoveredAt"] = format_utc(cur_now)
                    recovered_any_gap_source = True
                src_state["failing"] = None

        # Cloudflare API トークンの期限確認（1 日に 1 回、失敗しても検知失敗に数えない）。
        if src == "cloudflare" and cf_token and watch.now() < source_deadline:
            tok_rec = tokens_state.get("cloudflare")
            last_checked_raw = tok_rec.get("checkedAt") if isinstance(tok_rec, dict) else None
            need_verify = (
                last_checked_raw is None
                or cur_now - parse_timestamp(last_checked_raw) >= TOKEN_CHECK_INTERVAL
            )
            if need_verify:
                try:
                    exp_raw = watch.api.verify_cloudflare_token(
                        cf_token, deadline=source_deadline
                    )
                except Exception as exc:
                    watch.log(f"WARN: account_detect token_check=cloudflare error={_safe_error_label(exc)}")
                else:
                    cf_tok_state = tokens_state.setdefault(
                        "cloudflare", {"checkedAt": None, "expiryNotified": None}
                    )
                    exp_dt = _parse_expiration_value(exp_raw)
                    if exp_dt is not None and exp_dt - cur_now < TOKEN_EXPIRY_WARN:
                        exp_key = format_utc(exp_dt)
                        if cf_tok_state.get("expiryNotified") != exp_key:
                            token_expiry_alerts.append(("cloudflare", exp_dt))
                        else:
                            cf_tok_state["checkedAt"] = format_utc(cur_now)
                    else:
                        cf_tok_state["checkedAt"] = format_utc(cur_now)

    # 2. guardLost のうち、10 分以上経過しかつ対象ソースを今まで読み終えている未通知分を集める。
    guard_notify_keys: list[str] = []
    for u_key, item in sorted(guard_lost.items()):
        if item.get("notifiedAt") is not None:
            continue
        if item["source"] not in reached_now_sources:
            continue
        if now - parse_timestamp(item["occurredAt"]) >= GUARD_LOST_NOTIFY_DELAY:
            guard_notify_keys.append(u_key)

    # 3. 復旧判定（全ソース復旧 / 全 guard 権限復元）
    any_active_gap_now = bool(gap_notify_sources) or any(
        isinstance(st.get("failing"), dict) and st["failing"].get("notifiedAt") is not None
        for st in sources_state.values()
    )
    gap_recovered = had_active_gap_before and recovered_any_gap_source and not any_active_gap_now

    any_active_guard_now = bool(guard_notify_keys) or any(
        item.get("notifiedAt") is not None for item in guard_lost.values()
    )
    guard_recovered = (
        had_notified_guard_before and restored_any_notified_guard and not any_active_guard_now
    )

    findings = _build_grouped_findings(notify_classifications)

    # 4. 状態保存が必要か判定する。
    def _important_source_changed(src_name: str) -> bool:
        prev_s = prev_sources_cmp.get(src_name)
        cur_s = sources_state.get(src_name)
        if prev_s is None or cur_s is None:
            return True
        for field_name in ("failing", "recoveredAt", "resumeFrom", "snapshot"):
            if prev_s.get(field_name) != cur_s.get(field_name):
                return True
        return False

    save_interval_elapsed = (
        saved_at_raw is None
        or now - parse_timestamp(saved_at_raw) >= STATE_SAVE_INTERVAL
    )
    force_save = (
        bool(findings)
        or bool(gap_notify_sources)
        or bool(gap_suppressed_sources)
        or gap_recovered
        or bool(guard_notify_keys)
        or guard_recovered
        or bool(token_expiry_alerts)
        or bool(first_run_sources)
        or has_disabled_pruned
        or guard_lost != prev_guard_lost_cmp
        or tokens_state != prev_tokens_cmp
        or any(_important_source_changed(s) for s in enabled_sources)
        or save_interval_elapsed
    )

    new_state: dict[str, Any] = {
        "sources": sources_state,
        "guardLost": guard_lost,
        "tokens": tokens_state,
        "savedAt": saved_at_raw,
    }

    return AccountDetectRunResult(
        findings=findings,
        new_state=new_state,
        force_save=force_save,
        gap_notify_sources=gap_notify_sources,
        gap_suppressed_sources=gap_suppressed_sources,
        gap_recovered=gap_recovered,
        guard_notify_keys=guard_notify_keys,
        guard_recovered=guard_recovered,
        token_expiry_alerts=token_expiry_alerts,
    )
