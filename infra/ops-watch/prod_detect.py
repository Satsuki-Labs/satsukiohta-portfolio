"""本番 VM への見覚えのないログイン、ファイル変更、デプロイの検知処理。

標準ライブラリのみを使い、判定処理（evaluate_logs / apply_deploy_results）は
外部 API を呼ばずにログ一覧と状態だけで分類と新しい状態を返す。
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
import ipaddress
import json
import posixpath
import re
from typing import Any

from issues import format_utc, parse_timestamp

PROD_DETECT_DEADLINE_SECONDS = 90
PROD_DETECT_TIMEOUT_SECONDS = 10
PROD_DETECT_MAX_ATTEMPTS = 2
LOG_PAGE_SIZE = 1000
LOG_MAX_PAGES = 10
LOG_OVERLAP = timedelta(minutes=10)
LOG_END_LAG = timedelta(seconds=15)
LOG_BOOTSTRAP_WINDOW = timedelta(hours=24)
LOG_TIMESTAMP_LOOKBACK = timedelta(days=31)
SEEN_ID_RETENTION = timedelta(minutes=15)
SESSION_RETENTION = timedelta(hours=24)
AUTH_EVENT_RETENTION = timedelta(hours=1)
PACKAGE_RETENTION = timedelta(hours=24)
PACKAGE_MATCH_LOOKBACK = timedelta(hours=1)
LOGIND_MATCH_WINDOW = timedelta(seconds=10)
BUSY_FILE_TIMEOUT = timedelta(minutes=30)
DEPLOY_PENDING_RETENTION = timedelta(hours=24)
DEPLOY_UNABLE_NOTIFY_DELAY = timedelta(hours=1)
VERIFIED_DEPLOYS_MAX = 20
STATE_SAVE_INTERVAL = timedelta(hours=1)
LOG_LOSS_RECOVERY_WINDOW = timedelta(minutes=30)
MIN_SPLIT_DURATION = timedelta(seconds=1)
MAX_DESC_PATH_CHARS = 50

_FINGERPRINT_RE = re.compile(r"^SHA256:[A-Za-z0-9+/]{43}$")
_DEPLOY_TARGET_RE = re.compile(r"^(\d+)-([0-9a-f]{40})$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ARTIFACT_NAME_RE = re.compile(r"^release-sha256-([0-9a-f]{64})-attempt-([1-9][0-9]*)$")
_INSTANCE_ID_RE = re.compile(r"^[0-9]+$")

OTHER_FILE_PREFIXES = (
    "/etc/systemd/system/",
    "/usr/local/bin/",
    "/usr/local/sbin/",
    "/etc/nginx/",
    "/etc/portfolio/",
)
OTHER_FILE_DIRS = frozenset(p.rstrip("/") for p in OTHER_FILE_PREFIXES)

DIST_SUFFIXES = (".ucf-dist", ".dpkg-dist", ".dpkg-old", ".dpkg-new")
DIST_ALLOWED_PREFIXES = (
    "/etc/ssh/",
    "/etc/sudoers.d/",
    "/etc/pam.d/",
    "/etc/apt/apt.conf.d/",
    "/etc/update-motd.d/",
    "/etc/polkit-1/rules.d/",
    "/etc/systemd/system/",
    "/etc/cron.d/",
    "/etc/cron.hourly/",
    "/etc/cron.daily/",
    "/etc/cron.weekly/",
    "/etc/cron.monthly/",
    "/etc/cron.yearly/",
    "/etc/nginx/",
)
# include で、すべての名前のファイルを読み込む設定がありうるディレクトリ
DIST_EXCLUDED_PREFIXES = ("/etc/nginx/sites-enabled/",)

PAM_COMMON_FILES = frozenset({
    "/etc/pam.d/common-account",
    "/etc/pam.d/common-auth",
    "/etc/pam.d/common-password",
    "/etc/pam.d/common-session",
    "/etc/pam.d/common-session-noninteractive",
})

UNPARSED_KINDS = ("login", "file", "package", "deploy")

CHANGE_LABELS = {
    "added": "追加",
    "modified": "変更",
    "deleted": "削除",
}

_VALID_AUTH_KINDS = frozenset({"accepted", "ssh_opened", "console_opened"})
_VALID_SESSION_VIAS = frozenset({"ssh", "console", "logind"})
_VALID_PENDING_LOGIN_VIAS = frozenset({"ssh", "logind"})
_VALID_PENDING_FILE_REASONS = frozenset({"busy", "wait_package"})
_VALID_FILE_CHANGES = frozenset({"added", "modified", "deleted"})
_VALID_FILE_TYPES = frozenset({"file", "link", "directory", "other"})
_VALID_FILE_CHECKS = frozenset({"match", "mismatch", "none", "busy", "unknown"})
_VALID_ACCOUNTS = frozenset({"added", "unchanged"})


class LogPageLimitError(RuntimeError):
    """Cloud Logging の 1 区間が上限ページ数を超えた。"""


class ProdDetectDeadlineError(TimeoutError):
    """検知処理の締め切り（90 秒）を過ぎた。"""


@dataclass(frozen=True)
class Classification:
    action: str  # "notify" | "weekly"
    category: int  # 1 | 2 | 3 | 4
    stop_eligible: bool
    reason: str
    key: str
    occurred_at: datetime
    lines: tuple[str, ...]
    log_kind: str  # "login" | "file" | "deploy"


@dataclass(frozen=True)
class EvalResult:
    classifications: list[Classification]
    new_state: dict[str, Any]
    deploys_to_verify: list[dict[str, Any]]
    heartbeat_losses: list[dict[str, Any]]
    has_clean_heartbeat: bool
    has_non_heartbeat_logs: bool


def normalize_ip(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw or "/" in raw or raw != raw.strip():
        return None
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        return None


def parse_known_logins(raw: Any) -> tuple[tuple[str, frozenset[str]], ...]:
    """環境変数 KNOWN_LOGINS の JSON を検証し、(fingerprint, frozenset(ip)) のタプルにする。"""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("KNOWN_LOGINS")
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ValueError("KNOWN_LOGINS") from exc
    if not isinstance(data, list) or not data:
        raise ValueError("KNOWN_LOGINS")

    entries: list[tuple[str, frozenset[str]]] = []
    for item in data:
        if not isinstance(item, dict):
            raise ValueError("KNOWN_LOGINS")
        fp = item.get("fingerprint")
        if not isinstance(fp, str) or not _FINGERPRINT_RE.fullmatch(fp):
            raise ValueError("KNOWN_LOGINS")
        addrs = item.get("addresses")
        if not isinstance(addrs, list) or not addrs:
            raise ValueError("KNOWN_LOGINS")
        normalized: set[str] = set()
        for addr in addrs:
            ip = normalize_ip(addr)
            if ip is None:
                raise ValueError("KNOWN_LOGINS")
            normalized.add(ip)
        entries.append((fp, frozenset(normalized)))
    return tuple(entries)


def _known_login_pairs(
    known_logins: tuple[tuple[str, frozenset[str]], ...],
) -> frozenset[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()
    for fp, addrs in known_logins:
        for ip in addrs:
            pairs.add((fp, ip))
    return frozenset(pairs)


def empty_prod_detect_state(*, enabled_at: str | None = None) -> dict[str, Any]:
    return {
        "cursor": None,
        "enabledAt": enabled_at,
        "lastSavedAt": None,
        "seenIds": {},
        "sessions": [],
        "authEvents": [],
        "packages": [],
        "pendingLogins": [],
        "pendingFiles": [],
        "pendingDeploys": [],
        "verifiedDeploys": [],
    }


def _is_non_bool_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_prod_detect_state(data: Any) -> dict[str, Any]:
    """ops-state.json の prodDetect 部分を検証し、正規化したコピーを返す。"""
    if not isinstance(data, dict):
        raise ValueError("prodDetect")

    cursor = data.get("cursor")
    if cursor is not None:
        if not isinstance(cursor, str):
            raise ValueError("prodDetect.cursor")
        parse_timestamp(cursor)

    enabled_at = data.get("enabledAt")
    if enabled_at is not None:
        if not isinstance(enabled_at, str):
            raise ValueError("prodDetect.enabledAt")
        parse_timestamp(enabled_at)

    last_saved_at = data.get("lastSavedAt")
    if last_saved_at is not None:
        if not isinstance(last_saved_at, str):
            raise ValueError("prodDetect.lastSavedAt")
        parse_timestamp(last_saved_at)

    seen_ids = data.get("seenIds")
    if not isinstance(seen_ids, dict):
        raise ValueError("prodDetect.seenIds")
    for k, v in seen_ids.items():
        if not isinstance(k, str) or not k or not isinstance(v, str):
            raise ValueError("prodDetect.seenIds.item")
        parse_timestamp(v)

    sessions = data.get("sessions")
    if not isinstance(sessions, list):
        raise ValueError("prodDetect.sessions")
    for s in sessions:
        if not isinstance(s, dict):
            raise ValueError("prodDetect.sessions.item")
        if not isinstance(s.get("id"), str) or not s["id"]:
            raise ValueError("prodDetect.sessions.id")
        if s.get("via") not in _VALID_SESSION_VIAS:
            raise ValueError("prodDetect.sessions.via")
        if s.get("bootId") is not None and not isinstance(s.get("bootId"), str):
            raise ValueError("prodDetect.sessions.bootId")
        if s.get("pid") is not None and not _is_non_bool_int(s.get("pid")):
            raise ValueError("prodDetect.sessions.pid")
        if not isinstance(s.get("user"), str):
            raise ValueError("prodDetect.sessions.user")
        if s.get("sessionId") is not None and not isinstance(s.get("sessionId"), str):
            raise ValueError("prodDetect.sessions.sessionId")
        parse_timestamp(s["startedAt"])
        if s.get("endedAt") is not None:
            if not isinstance(s["endedAt"], str):
                raise ValueError("prodDetect.sessions.endedAt")
            parse_timestamp(s["endedAt"])
            if not isinstance(s.get("endedReceivedAt"), str):
                raise ValueError("prodDetect.sessions.endedReceivedAt")
            parse_timestamp(s["endedReceivedAt"])
        else:
            if "endedReceivedAt" not in s or s["endedReceivedAt"] is not None:
                raise ValueError("prodDetect.sessions.endedReceivedAt")
        if not isinstance(s.get("trusted"), bool):
            raise ValueError("prodDetect.sessions.trusted")
        akeys = s.get("alertKeys")
        if not isinstance(akeys, list) or not all(isinstance(x, str) and x for x in akeys):
            raise ValueError("prodDetect.sessions.alertKeys")

    auth_events = data.get("authEvents")
    if not isinstance(auth_events, list):
        raise ValueError("prodDetect.authEvents")
    for ev in auth_events:
        if not isinstance(ev, dict):
            raise ValueError("prodDetect.authEvents.item")
        if ev.get("kind") not in _VALID_AUTH_KINDS:
            raise ValueError("prodDetect.authEvents.kind")
        if ev.get("bootId") is not None and not isinstance(ev.get("bootId"), str):
            raise ValueError("prodDetect.authEvents.bootId")
        if ev.get("pid") is not None and not _is_non_bool_int(ev.get("pid")):
            raise ValueError("prodDetect.authEvents.pid")
        if not isinstance(ev.get("user"), str):
            raise ValueError("prodDetect.authEvents.user")
        parse_timestamp(ev["at"])
        if not isinstance(ev.get("receivedAt"), str):
            raise ValueError("prodDetect.authEvents.receivedAt")
        parse_timestamp(ev["receivedAt"])
        if not isinstance(ev.get("trusted"), bool):
            raise ValueError("prodDetect.authEvents.trusted")
        if not isinstance(ev.get("insertId"), str) or not ev["insertId"]:
            raise ValueError("prodDetect.authEvents.insertId")

    packages = data.get("packages")
    if not isinstance(packages, list):
        raise ValueError("prodDetect.packages")
    for p in packages:
        if not isinstance(p, dict):
            raise ValueError("prodDetect.packages.item")
        if not isinstance(p.get("package"), str) or not p["package"]:
            raise ValueError("prodDetect.packages.package")
        parse_timestamp(p["at"])
        if not isinstance(p.get("receivedAt"), str):
            raise ValueError("prodDetect.packages.receivedAt")
        parse_timestamp(p["receivedAt"])

    pending_logins = data.get("pendingLogins")
    if not isinstance(pending_logins, list):
        raise ValueError("prodDetect.pendingLogins")
    for pl in pending_logins:
        if not isinstance(pl, dict):
            raise ValueError("prodDetect.pendingLogins.item")
        if not isinstance(pl.get("insertId"), str) or not pl["insertId"]:
            raise ValueError("prodDetect.pendingLogins.insertId")
        if pl.get("via") not in _VALID_PENDING_LOGIN_VIAS:
            raise ValueError("prodDetect.pendingLogins.via")
        if pl.get("bootId") is not None and not isinstance(pl.get("bootId"), str):
            raise ValueError("prodDetect.pendingLogins.bootId")
        if pl.get("pid") is not None and not _is_non_bool_int(pl.get("pid")):
            raise ValueError("prodDetect.pendingLogins.pid")
        if not isinstance(pl.get("user"), str):
            raise ValueError("prodDetect.pendingLogins.user")
        if pl.get("session") is not None and not isinstance(pl.get("session"), str):
            raise ValueError("prodDetect.pendingLogins.session")
        parse_timestamp(pl["at"])
        parse_timestamp(pl["firstSeenAt"])

    pending_files = data.get("pendingFiles")
    if not isinstance(pending_files, list):
        raise ValueError("prodDetect.pendingFiles")
    for pf in pending_files:
        if not isinstance(pf, dict):
            raise ValueError("prodDetect.pendingFiles.item")
        if not isinstance(pf.get("insertId"), str) or not pf["insertId"]:
            raise ValueError("prodDetect.pendingFiles.insertId")
        if pf.get("reason") not in _VALID_PENDING_FILE_REASONS:
            raise ValueError("prodDetect.pendingFiles.reason")
        parse_timestamp(pf["at"])
        parse_timestamp(pf["firstSeenAt"])
        if pf.get("change") not in _VALID_FILE_CHANGES:
            raise ValueError("prodDetect.pendingFiles.change")
        if not isinstance(pf.get("path"), str) or not pf["path"]:
            raise ValueError("prodDetect.pendingFiles.path")
        if pf.get("type") is not None and pf.get("type") not in _VALID_FILE_TYPES:
            raise ValueError("prodDetect.pendingFiles.type")
        if pf.get("check") is not None and pf.get("check") not in _VALID_FILE_CHECKS:
            raise ValueError("prodDetect.pendingFiles.check")
        if pf.get("package") is not None and not isinstance(pf.get("package"), str):
            raise ValueError("prodDetect.pendingFiles.package")
        if pf.get("since") is not None:
            parse_timestamp(pf["since"])
        if pf.get("accounts") is not None and pf.get("accounts") not in _VALID_ACCOUNTS:
            raise ValueError("prodDetect.pendingFiles.accounts")

    pending_deploys = data.get("pendingDeploys")
    if not isinstance(pending_deploys, list):
        raise ValueError("prodDetect.pendingDeploys")
    for pd in pending_deploys:
        if not isinstance(pd, dict):
            raise ValueError("prodDetect.pendingDeploys.item")
        if not isinstance(pd.get("target"), str) or not pd["target"]:
            raise ValueError("prodDetect.pendingDeploys.target")
        if not isinstance(pd.get("sha256"), str) or not _SHA256_RE.fullmatch(pd["sha256"]):
            raise ValueError("prodDetect.pendingDeploys.sha256")
        parse_timestamp(pd["at"])
        parse_timestamp(pd["firstSeenAt"])
        if not isinstance(pd.get("unableNotified"), bool):
            raise ValueError("prodDetect.pendingDeploys.unableNotified")

    verified_deploys = data.get("verifiedDeploys")
    if not isinstance(verified_deploys, list) or not all(
        isinstance(x, str) and _SHA256_RE.fullmatch(x) for x in verified_deploys
    ):
        raise ValueError("prodDetect.verifiedDeploys")

    return deepcopy(data)


def build_prod_logs_filter(
    prod_project: str,
    instance_id: str,
    start: datetime,
    end: datetime,
) -> str:
    """仕様 2 節の Cloud Logging フィルターを組み立てる（区間は [start, end)）。"""
    ts_lower = format_utc(start - LOG_TIMESTAMP_LOOKBACK)
    events_log = f"projects/{prod_project}/logs/portfolio-events"
    hb_log = f"projects/{prod_project}/logs/portfolio-heartbeat"
    return (
        'resource.type="gce_instance" '
        f'AND resource.labels.instance_id="{instance_id}" '
        f'AND receiveTimestamp >= "{format_utc(start)}" '
        f'AND receiveTimestamp < "{format_utc(end)}" '
        f'AND timestamp >= "{ts_lower}" '
        "AND ("
        f'(logName="{events_log}" AND ('
        '(jsonPayload.kind="login" AND '
        '(jsonPayload.result="accepted" OR jsonPayload.result="opened" OR jsonPayload.result="closed")) '
        'OR jsonPayload.kind="file" '
        'OR jsonPayload.kind="package" '
        'OR jsonPayload.kind="deploy" '
        'OR jsonPayload.kind="boot"'
        ")) "
        f'OR logName="{hb_log}"'
        ")"
    )


def shorten_path(path: str, max_len: int = MAX_DESC_PATH_CHARS) -> str:
    if len(path) <= max_len:
        return path
    head = (max_len - 3) // 2
    tail = max_len - 3 - head
    return f"{path[:head]}...{path[-tail:]}"


def _strip_package_arch(pkg: Any) -> str | None:
    if not isinstance(pkg, str) or not pkg:
        return None
    base = pkg.split(":", 1)[0]
    return base if base else None


def _normalize_path(raw: str) -> str:
    if not raw.startswith("/"):
        return raw
    return posixpath.normpath(raw)


def _file_category(norm_path: str) -> int:
    if norm_path in OTHER_FILE_DIRS or any(norm_path.startswith(p) for p in OTHER_FILE_PREFIXES):
        return 3
    return 2


def _is_dist_update_file(norm_path: str, file_type: str | None) -> bool:
    if file_type == "directory":
        return False
    if not any(norm_path.endswith(suffix) for suffix in DIST_SUFFIXES):
        return False
    if norm_path.startswith("/etc/crontab."):
        return True
    if norm_path.startswith(DIST_EXCLUDED_PREFIXES):
        return False
    return any(norm_path.startswith(prefix) for prefix in DIST_ALLOWED_PREFIXES)


def _is_never_exempt_from_stop(norm_path: str) -> bool:
    base = posixpath.basename(norm_path)
    if base in ("authorized_keys", "authorized_keys2"):
        return True
    if norm_path == "/etc/sudoers" or norm_path == "/etc/sudoers.d" or norm_path.startswith("/etc/sudoers.d/"):
        return True
    if norm_path == "/etc/ld.so.preload":
        return True
    if norm_path == "/etc/credstore" or norm_path.startswith("/etc/credstore/"):
        return True
    if norm_path == "/etc/portfolio" or norm_path.startswith("/etc/portfolio/"):
        return True
    if norm_path == "/usr/local" or norm_path.startswith("/usr/local/"):
        return True
    return False


def _is_heartbeat_entry(entry: dict[str, Any], payload: dict[str, Any]) -> bool:
    log_name = entry.get("logName")
    if isinstance(log_name, str):
        if log_name.endswith("/logs/portfolio-heartbeat"):
            return True
        if log_name.endswith("/logs/portfolio-events"):
            return False
    return "kind" not in payload and "uptime_seconds" in payload


def _event_sort_priority(is_hb: bool, payload: dict[str, Any]) -> int:
    if is_hb:
        return 8
    kind = payload.get("kind")
    if kind == "login":
        result = payload.get("result")
        via = payload.get("via")
        if result == "accepted":
            return 0
        if result == "opened":
            return 1 if via in ("ssh", "console") else 2
        if result == "closed":
            return 7
        return 9
    if kind == "package":
        return 3
    if kind == "boot":
        return 4
    if kind == "file":
        return 5
    if kind == "deploy":
        return 6
    return 9


def _parse_entry_sort_key(
    idx: int,
    entry: dict[str, Any],
    fallback_now: datetime,
) -> tuple[datetime, int, int]:
    payload = entry.get("jsonPayload")
    if not isinstance(payload, dict):
        return fallback_now, 10, idx
    raw_ts = entry.get("timestamp")
    try:
        ts = parse_timestamp(raw_ts) if isinstance(raw_ts, str) else fallback_now
    except ValueError:
        ts = fallback_now
    is_hb = _is_heartbeat_entry(entry, payload)
    # 同じ時刻なら accepted -> opened(ssh/console -> logind) -> package -> boot -> file -> deploy -> closed -> heartbeat
    prio = _event_sort_priority(is_hb, payload)
    return ts, prio, idx


def _mark_session_ended(sess: dict[str, Any], at: datetime, received_at: datetime) -> None:
    if sess.get("endedAt") is None or parse_timestamp(sess["endedAt"]) > at:
        sess["endedAt"] = format_utc(at)
        prev_recv = (
            parse_timestamp(sess["endedReceivedAt"])
            if sess.get("endedReceivedAt") is not None
            else None
        )
        eff_recv = received_at if (prev_recv is None or received_at > prev_recv) else prev_recv
        sess["endedReceivedAt"] = format_utc(eff_recv)


def _close_sessions_by_boot_change(
    sessions: list[dict[str, Any]],
    new_boot_id: str,
    at: datetime,
    received_at: datetime,
) -> None:
    for sess in sessions:
        s_boot = sess.get("bootId")
        if s_boot is None or s_boot == new_boot_id:
            continue
        s_start = parse_timestamp(sess["startedAt"])
        if s_start > at:
            continue
        _mark_session_ended(sess, at, received_at)


def _close_sessions_before(
    sessions: list[dict[str, Any]],
    at: datetime,
    received_at: datetime,
    *,
    boot_id: str | None = None,
) -> None:
    for sess in sessions:
        if boot_id is not None and sess.get("bootId") is not None and sess["bootId"] != boot_id:
            continue
        s_start = parse_timestamp(sess["startedAt"])
        if s_start > at:
            continue
        _mark_session_ended(sess, at, received_at)


def _close_matching_session(
    sessions: list[dict[str, Any]],
    *,
    via: str,
    boot_id: str | None,
    pid: int | None,
    user: str,
    session_id: str | None,
    at: datetime,
    received_at: datetime,
) -> None:
    candidates: list[dict[str, Any]] = []
    for sess in sessions:
        if sess.get("via") != via:
            continue
        if boot_id is not None and sess.get("bootId") is not None and sess["bootId"] != boot_id:
            continue
        if via == "logind":
            if session_id is not None and sess.get("sessionId") is not None and sess["sessionId"] != session_id:
                continue
            if user and sess.get("user") and sess["user"] != user:
                continue
        else:
            if pid is not None and sess.get("pid") is not None:
                if sess["pid"] != pid:
                    continue
            elif user and sess.get("user") != user:
                continue
        s_start = parse_timestamp(sess["startedAt"])
        if s_start > at:
            continue
        candidates.append(sess)

    # まだ閉じられていないものがあれば最も新しいものを優先し、すでに閉じている場合もより早い時刻なら更新する。
    open_cands = [s for s in candidates if s.get("endedAt") is None]
    target_list = open_cands if open_cands else candidates
    if not target_list:
        return
    target = max(target_list, key=lambda s: parse_timestamp(s["startedAt"]))
    _mark_session_ended(target, at, received_at)


def _find_matching_accepted(
    auth_events: list[dict[str, Any]],
    *,
    boot_id: str | None,
    pid: int | None,
    at: datetime,
) -> dict[str, Any] | None:
    if boot_id is None or pid is None:
        return None
    matches = [
        ev
        for ev in auth_events
        if ev.get("kind") == "accepted"
        and ev.get("bootId") == boot_id
        and ev.get("pid") == pid
        and abs(at - parse_timestamp(ev["at"])) <= AUTH_EVENT_RETENTION
    ]
    if not matches:
        return None
    return min(matches, key=lambda ev: abs(at - parse_timestamp(ev["at"])))


def _has_matching_ssh_or_console_for_logind(
    auth_events: list[dict[str, Any]],
    *,
    boot_id: str | None,
    user: str,
    at: datetime,
) -> bool:
    if not user:
        return False
    for ev in auth_events:
        if ev.get("user") != user:
            continue
        if boot_id is not None and ev.get("bootId") is not None and ev["bootId"] != boot_id:
            continue
        if abs(at - parse_timestamp(ev["at"])) <= LOGIND_MATCH_WINDOW:
            return True
    return False


def _has_trusted_session_overlap(
    sessions: list[dict[str, Any]],
    since: datetime | None,
    at: datetime,
) -> bool:
    if since is None or since > at:
        return False
    for sess in sessions:
        if not sess.get("trusted"):
            continue
        s_start = parse_timestamp(sess["startedAt"])
        s_end = parse_timestamp(sess["endedAt"]) if sess.get("endedAt") is not None else None
        if s_start <= at and (s_end is None or s_end >= since):
            return True
    return False


def _packages_in_window(
    packages: list[dict[str, Any]],
    since: datetime | None,
    at: datetime,
) -> list[str]:
    win_base = since if (since is not None and since <= at) else at
    win_start = win_base - PACKAGE_MATCH_LOOKBACK
    found: list[str] = []
    for rec in packages:
        pkg_at = parse_timestamp(rec["at"])
        if win_start <= pkg_at <= at:
            found.append(rec["package"])
    return found


def _file_lines(category: int, change_jp: str, short_path: str, reason_jp: str) -> tuple[str, ...]:
    file_kind = "権限のファイル" if category == 2 else "ファイル"
    return (
        f"prod の VM の{file_kind}が{change_jp}された",
        f"{change_jp}されたファイル：{short_path}",
        reason_jp,
    )


def _classify_file_event(
    item: dict[str, Any],
    *,
    sessions: list[dict[str, Any]],
    packages: list[dict[str, Any]],
    allow_wait_package: bool,
) -> tuple[Classification | None, str | None]:
    """ファイル変更 1 件を判定する。

    戻り値: (Classification or None, defer_reason or None)
    """
    insert_id = item["insertId"]
    at = parse_timestamp(item["at"])
    since = parse_timestamp(item["since"]) if item.get("since") is not None else None
    change = item["change"]
    raw_path = item["path"]
    norm_path = _normalize_path(raw_path)
    file_type = item.get("type")
    check = item.get("check")
    file_pkg = _strip_package_arch(item.get("package"))
    accounts = item.get("accounts")
    category = _file_category(norm_path)

    change_jp = CHANGE_LABELS.get(change, "変更")
    short_path = shorten_path(raw_path)
    pkgs_in_win = _packages_in_window(packages, since, at)

    # 4-1 節: 更新による変更
    is_dist = _is_dist_update_file(norm_path, file_type)
    if check == "match":
        if file_type == "directory":
            matched_pkg = bool(pkgs_in_win)
        else:
            matched_pkg = file_pkg is not None and file_pkg in pkgs_in_win
        if matched_pkg:
            return (
                Classification(
                    action="weekly",
                    category=category,
                    stop_eligible=False,
                    reason="package_update_match",
                    key=insert_id,
                    occurred_at=at,
                    lines=(),
                    log_kind="file",
                ),
                None,
            )
        if allow_wait_package and (file_type == "directory" or file_pkg is not None):
            return None, "wait_package"

    if is_dist:
        if pkgs_in_win:
            return (
                Classification(
                    action="weekly",
                    category=category,
                    stop_eligible=False,
                    reason="package_update_dist",
                    key=insert_id,
                    occurred_at=at,
                    lines=(),
                    log_kind="file",
                ),
                None,
            )
        if allow_wait_package:
            return None, "wait_package"

    # 4-2 節 行 2: 登録した鍵と PC でログインしている間の変更
    if _has_trusted_session_overlap(sessions, since, at):
        if category == 3:
            return (
                Classification(
                    action="weekly",
                    category=3,
                    stop_eligible=False,
                    reason="logged_in_other_file",
                    key=insert_id,
                    occurred_at=at,
                    lines=(),
                    log_kind="file",
                ),
                None,
            )
        return (
            Classification(
                action="notify",
                category=2,
                stop_eligible=False,
                reason="logged_in_auth_file",
                key=insert_id,
                occurred_at=at,
                lines=_file_lines(2, change_jp, short_path, "ログイン中の権限ファイルの変更"),
                log_kind="file",
            ),
            None,
        )

    # 4-2 節 行 3 / 4-3 節: 更新で変わりうる変更（自動停止を外すもの）
    if not _is_never_exempt_from_stop(norm_path):
        # 1) パッケージに属するファイルとリンク（削除されたものを含む）で同じパッケージの更新記録がある
        if (
            file_type in ("file", "link")
            and file_pkg is not None
            and file_pkg in pkgs_in_win
        ):
            if change == "deleted":
                reason_jp = "更新の間の削除（パッケージに属する）"
            elif check == "mismatch":
                reason_jp = "更新の間の変更（パッケージの記録と一致しない）"
            else:
                reason_jp = "更新の間の変更（パッケージに属する）"
            return (
                Classification(
                    action="notify",
                    category=category,
                    stop_eligible=False,
                    reason="update_possible_package_file",
                    key=insert_id,
                    occurred_at=at,
                    lines=_file_lines(category, change_jp, short_path, reason_jp),
                    log_kind="file",
                ),
                None,
            )

        # 2) /etc/passwd・/etc/group でどれかのパッケージの更新記録があり、権限のあるユーザーが増えていない
        if (
            norm_path in ("/etc/passwd", "/etc/group")
            and pkgs_in_win
            and accounts == "unchanged"
        ):
            return (
                Classification(
                    action="notify",
                    category=category,
                    stop_eligible=False,
                    reason="update_possible_accounts_unchanged",
                    key=insert_id,
                    occurred_at=at,
                    lines=_file_lines(
                        category,
                        change_jp,
                        short_path,
                        "更新の間の変更（権限のあるユーザーは増えていない）",
                    ),
                    log_kind="file",
                ),
                None,
            )

        # 3) /etc/pam.d/common-* で libpam- で始まるパッケージの更新記録がある
        if (
            norm_path in PAM_COMMON_FILES
            and any(p.startswith("libpam-") for p in pkgs_in_win)
        ):
            return (
                Classification(
                    action="notify",
                    category=category,
                    stop_eligible=False,
                    reason="update_possible_pam_common",
                    key=insert_id,
                    occurred_at=at,
                    lines=_file_lines(
                        category,
                        change_jp,
                        short_path,
                        "更新の間の変更（libpam 更新中）",
                    ),
                    log_kind="file",
                ),
                None,
            )

    # 4-2 節 行 4: どれでもない（通知し、自動停止の対象）
    if norm_path in ("/etc/passwd", "/etc/group") and pkgs_in_win and accounts != "unchanged":
        reason_jp = "更新の間に権限のあるユーザーが増えたおそれ"
    elif check == "mismatch":
        reason_jp = "パッケージの記録と一致しない"
    elif check == "unknown":
        reason_jp = "パッケージの記録と照合できない"
    elif check == "match":
        reason_jp = "パッケージの更新の記録がない"
    else:
        reason_jp = "登録済みのログイン中でも、パッケージの更新中でもない変更"

    return (
        Classification(
            action="notify",
            category=category,
            stop_eligible=True,
            reason="unexpected_file_change",
            key=insert_id,
            occurred_at=at,
            lines=_file_lines(category, change_jp, short_path, reason_jp),
            log_kind="file",
        ),
        None,
    )


def extract_heartbeat_loss(payload: dict[str, Any]) -> dict[str, Any] | None:
    """ハートビートの欠け件数を取り出す。すべて 0 なら None を返す。"""
    lost = payload.get("lost") if _is_non_bool_int(payload.get("lost")) and payload["lost"] > 0 else 0
    dropped = payload.get("dropped") if _is_non_bool_int(payload.get("dropped")) and payload["dropped"] > 0 else 0
    lost_dpkg = (
        payload.get("lost_dpkg_files")
        if _is_non_bool_int(payload.get("lost_dpkg_files")) and payload["lost_dpkg_files"] > 0
        else 0
    )
    unparsed_by_kind: dict[str, int] = {}
    raw_ubk = payload.get("unparsed_by_kind")
    if isinstance(raw_ubk, dict):
        for kind in UNPARSED_KINDS:
            val = raw_ubk.get(kind)
            if _is_non_bool_int(val) and val > 0:
                unparsed_by_kind[kind] = val
    if not (lost or dropped or lost_dpkg or unparsed_by_kind):
        return None
    return {
        "lost": lost,
        "dropped": dropped,
        "lost_dpkg_files": lost_dpkg,
        "unparsed_by_kind": unparsed_by_kind,
    }


def merge_loss_counts(base: dict[str, Any], addition: dict[str, Any]) -> dict[str, Any]:
    merged_ubk: dict[str, int] = {}
    base_ubk = base.get("unparsed_by_kind") or {}
    add_ubk = addition.get("unparsed_by_kind") or {}
    for kind in UNPARSED_KINDS:
        total = int(base_ubk.get(kind, 0)) + int(add_ubk.get(kind, 0))
        if total > 0:
            merged_ubk[kind] = total
    return {
        "lost": int(base.get("lost", 0)) + int(addition.get("lost", 0)),
        "dropped": int(base.get("dropped", 0)) + int(addition.get("dropped", 0)),
        "lost_dpkg_files": int(base.get("lost_dpkg_files", 0)) + int(addition.get("lost_dpkg_files", 0)),
        "unparsed_by_kind": merged_ubk,
    }


def format_loss_summary(counts: dict[str, Any]) -> str:
    """仕様（spec-ops-watch 13-9 節 9）の {loss_summary} を組み立てる。"""
    parts: list[str] = []
    lost = counts.get("lost", 0)
    if _is_non_bool_int(lost) and lost > 0:
        parts.append(f"journal から消えた: {lost} 件")
    dropped = counts.get("dropped", 0)
    if _is_non_bool_int(dropped) and dropped > 0:
        parts.append(f"Cloud Logging に拒否された: {dropped} 件")
    lost_dpkg = counts.get("lost_dpkg_files", 0)
    if _is_non_bool_int(lost_dpkg) and lost_dpkg > 0:
        parts.append(f"dpkg.log を読めなかった: {lost_dpkg} 回")
    ubk = counts.get("unparsed_by_kind")
    if isinstance(ubk, dict):
        for kind in UNPARSED_KINDS:
            val = ubk.get(kind, 0)
            if _is_non_bool_int(val) and val > 0:
                parts.append(f"形式不一致（{kind}）: {val} 件")
    return "、".join(parts)


def parse_deploy_target(target: str) -> tuple[str, str] | None:
    m = _DEPLOY_TARGET_RE.fullmatch(target)
    if not m:
        return None
    return m.group(1), m.group(2)


def _deploy_lines(target: str, reason_jp: str) -> tuple[str, ...]:
    parsed = parse_deploy_target(target)
    if parsed is not None:
        release_num, commit_sha = parsed
        detail = f"番号：#{release_num}、コミット：{commit_sha[:7]}"
    else:
        detail = f"対象：{shorten_path(target, 30)}"
    return ("prod の VM でデプロイがあった", detail, reason_jp)


def deploy_finding_key(kind: str, target: str, sha256: str) -> str:
    return f"deploy:{kind}:{target}:{sha256}"


def apply_deploy_results(
    state: dict[str, Any],
    results: dict[tuple[str, str], str],
    *,
    now: datetime,
) -> tuple[list[Classification], dict[str, Any], bool]:
    """GitHub の照合結果を pendingDeploys に反映する（API 呼び出しなしの純粋関数）。

    results の値: "approved" | "not_found" | "ambiguous" | "in_progress" | "unreachable"
    戻り値: (classifications, new_state, should_stop_heartbeat)
    """
    new_state = deepcopy(state)
    classifications: list[Classification] = []
    remaining: list[dict[str, Any]] = []
    verified: list[str] = list(new_state.get("verifiedDeploys", []))
    should_stop_heartbeat = False

    for item in new_state.get("pendingDeploys", []):
        target = item["target"]
        sha256 = item["sha256"]
        at = parse_timestamp(item["at"])
        first_seen_at = parse_timestamp(item["firstSeenAt"])

        if sha256 in verified:
            classifications.append(
                Classification(
                    action="weekly",
                    category=4,
                    stop_eligible=False,
                    reason="deploy_verified_cached",
                    key=deploy_finding_key("verified", target, sha256),
                    occurred_at=at,
                    lines=(),
                    log_kind="deploy",
                )
            )
            continue

        outcome = results.get((target, sha256))
        if outcome is None:
            # 今回照合できなかった（時間切れなど）場合は次回へ持ち越す。
            if now - first_seen_at < DEPLOY_PENDING_RETENTION:
                remaining.append(item)
            continue

        if outcome == "approved":
            if sha256 in verified:
                verified.remove(sha256)
            verified.insert(0, sha256)
            del verified[VERIFIED_DEPLOYS_MAX:]
            classifications.append(
                Classification(
                    action="weekly",
                    category=4,
                    stop_eligible=False,
                    reason="deploy_approved",
                    key=deploy_finding_key("verified", target, sha256),
                    occurred_at=at,
                    lines=(),
                    log_kind="deploy",
                )
            )
            continue

        if outcome == "not_found":
            classifications.append(
                Classification(
                    action="notify",
                    category=4,
                    stop_eligible=True,
                    reason="deploy_not_found",
                    key=deploy_finding_key("not_found", target, sha256),
                    occurred_at=at,
                    lines=_deploy_lines(target, "承認済みの成果物が見つからない"),
                    log_kind="deploy",
                )
            )
            continue

        if outcome == "ambiguous":
            if not item.get("unableNotified"):
                classifications.append(
                    Classification(
                        action="notify",
                        category=4,
                        stop_eligible=False,
                        reason="deploy_ambiguous",
                        key=deploy_finding_key("unable", target, sha256),
                        occurred_at=at,
                        lines=_deploy_lines(target, "承認済みの成果物と照合できない"),
                        log_kind="deploy",
                    )
                )
            continue

        if outcome == "in_progress":
            if not item.get("unableNotified") and now - first_seen_at >= DEPLOY_UNABLE_NOTIFY_DELAY:
                item["unableNotified"] = True
                classifications.append(
                    Classification(
                        action="notify",
                        category=4,
                        stop_eligible=False,
                        reason="deploy_in_progress_timeout",
                        key=deploy_finding_key("unable", target, sha256),
                        occurred_at=at,
                        lines=_deploy_lines(target, "承認済みの成果物と照合できない"),
                        log_kind="deploy",
                    )
                )
            if now - first_seen_at < DEPLOY_PENDING_RETENTION:
                remaining.append(item)
            continue

        # outcome == "unreachable"
        if not item.get("unableNotified"):
            if now - first_seen_at >= DEPLOY_UNABLE_NOTIFY_DELAY:
                item["unableNotified"] = True
                classifications.append(
                    Classification(
                        action="notify",
                        category=4,
                        stop_eligible=False,
                        reason="deploy_unreachable",
                        key=deploy_finding_key("unable", target, sha256),
                        occurred_at=at,
                        lines=_deploy_lines(target, "承認済みの成果物と照合できない"),
                        log_kind="deploy",
                    )
                )
            else:
                # 1 時間たって「照合できない」と通知するまでは、ハートビートを止める。
                should_stop_heartbeat = True
        if now - first_seen_at < DEPLOY_PENDING_RETENTION:
            remaining.append(item)

    new_state["pendingDeploys"] = remaining
    new_state["verifiedDeploys"] = verified
    return classifications, new_state, should_stop_heartbeat


def evaluate_logs(
    entries: list[dict[str, Any]],
    prev_state: dict[str, Any] | None,
    *,
    known_logins: tuple[tuple[str, frozenset[str]], ...],
    now: datetime,
    acked_keys: frozenset[str] | set[str] = frozenset(),
    cursor_end: datetime | None = None,
    deploy_results: dict[tuple[str, str], str] | None = None,
    finalize_pending: bool = True,
) -> EvalResult:
    """ログ一覧を判定し、分類一覧と新しい状態を返す（API を呼ばない純粋関数）。"""
    state = deepcopy(prev_state) if prev_state is not None else empty_prod_detect_state()
    known_pairs = _known_login_pairs(known_logins)

    # すでに「自分の操作」が押されたログインを、登録済みセッションと同じに扱う。
    if acked_keys:
        for sess in state["sessions"]:
            if any(k in acked_keys for k in sess.get("alertKeys", [])):
                sess["trusted"] = True
        for ev in state["authEvents"]:
            if ev.get("insertId") in acked_keys:
                ev["trusted"] = True

    prev_pending_login_ids = {pl["insertId"] for pl in state["pendingLogins"]}
    prev_pending_file_ids = {
        pf["insertId"] for pf in state["pendingFiles"] if pf.get("reason") == "wait_package"
    }

    enabled_at_dt = (
        parse_timestamp(state["enabledAt"]) if state.get("enabledAt") is not None else None
    )

    classifications: list[Classification] = []
    heartbeat_losses: list[dict[str, Any]] = []
    has_clean_heartbeat = False
    has_non_heartbeat_logs = False

    # 1. timestamp 順（同刻は仕様の優先順）に処理する。
    indexed = list(enumerate(entries))
    indexed.sort(key=lambda pair: _parse_entry_sort_key(pair[0], pair[1], now))

    for _, entry in indexed:
        if not isinstance(entry, dict):
            continue
        payload = entry.get("jsonPayload")
        if not isinstance(payload, dict):
            continue
        insert_id = entry.get("insertId")
        if not isinstance(insert_id, str) or not insert_id:
            continue
        if insert_id in state["seenIds"]:
            continue

        raw_ts = entry.get("timestamp")
        if not isinstance(raw_ts, str):
            continue
        try:
            event_ts = parse_timestamp(raw_ts)
        except ValueError:
            continue

        raw_recv = entry.get("receiveTimestamp")
        if isinstance(raw_recv, str):
            try:
                recv_ts = parse_timestamp(raw_recv)
            except ValueError:
                recv_ts = event_ts
        else:
            recv_ts = event_ts

        state["seenIds"][insert_id] = format_utc(recv_ts)
        is_bootstrap = enabled_at_dt is not None and recv_ts < enabled_at_dt

        # ハートビート
        if _is_heartbeat_entry(entry, payload):
            boot_id = payload.get("boot_id") if isinstance(payload.get("boot_id"), str) and payload.get("boot_id") else None
            if boot_id is not None:
                _close_sessions_by_boot_change(state["sessions"], boot_id, event_ts, recv_ts)
            if _is_non_bool_int(payload.get("sessions")) and payload["sessions"] == 0:
                _close_sessions_before(state["sessions"], event_ts, recv_ts)
            if not is_bootstrap:
                loss = extract_heartbeat_loss(payload)
                if loss is not None:
                    heartbeat_losses.append(loss)
                else:
                    has_clean_heartbeat = True
            continue

        kind = payload.get("kind")
        if kind not in ("login", "file", "package", "deploy", "boot"):
            continue

        has_non_heartbeat_logs = True

        # boot
        if kind == "boot":
            boot_id = payload.get("boot_id") if isinstance(payload.get("boot_id"), str) and payload.get("boot_id") else None
            ev_name = payload.get("event")
            if boot_id is not None:
                _close_sessions_by_boot_change(state["sessions"], boot_id, event_ts, recv_ts)
            if ev_name == "shutdown":
                _close_sessions_before(state["sessions"], event_ts, recv_ts, boot_id=boot_id)
            elif ev_name == "started":
                # 起動完了の時点で、別ブート（または boot_id 不明）の古いセッションを閉じる。
                for sess in state["sessions"]:
                    if sess.get("bootId") is None and parse_timestamp(sess["startedAt"]) < event_ts:
                        _mark_session_ended(sess, event_ts, recv_ts)
            continue

        # package
        if kind == "package":
            pkg = _strip_package_arch(payload.get("package"))
            if pkg is not None:
                state["packages"].append({
                    "package": pkg,
                    "at": format_utc(event_ts),
                    "receivedAt": format_utc(recv_ts),
                })
            continue

        # login
        if kind == "login":
            via = payload.get("via")
            result = payload.get("result")
            if result not in ("accepted", "opened", "closed"):
                continue
            boot_id = payload.get("boot_id") if isinstance(payload.get("boot_id"), str) and payload.get("boot_id") else None
            pid = payload.get("pid") if _is_non_bool_int(payload.get("pid")) else None
            user = payload.get("user") if isinstance(payload.get("user"), str) else ""
            if boot_id is not None:
                _close_sessions_by_boot_change(state["sessions"], boot_id, event_ts, recv_ts)

            if via == "ssh" and result == "accepted":
                method = payload.get("method") if isinstance(payload.get("method"), str) else ""
                fp = payload.get("fingerprint") if isinstance(payload.get("fingerprint"), str) else None
                ip_norm = normalize_ip(payload.get("ip"))
                ip_display = ip_norm if ip_norm is not None else "不明"
                is_known = (
                    method == "publickey"
                    and fp is not None
                    and ip_norm is not None
                    and (fp, ip_norm) in known_pairs
                )
                trusted = is_known or (insert_id in acked_keys)
                state["authEvents"].append({
                    "kind": "accepted",
                    "bootId": boot_id,
                    "pid": pid,
                    "user": user,
                    "at": format_utc(event_ts),
                    "receivedAt": format_utc(recv_ts),
                    "trusted": trusted,
                    "insertId": insert_id,
                })
                # すでに pendingLogins にある同じ boot_id + pid の SSH opened と紐付ける。
                matched_open_ids: set[str] = set()
                new_pending_logins: list[dict[str, Any]] = []
                for pl in state["pendingLogins"]:
                    if (
                        pl["via"] == "ssh"
                        and boot_id is not None
                        and pid is not None
                        and pl.get("bootId") == boot_id
                        and pl.get("pid") == pid
                    ):
                        matched_open_ids.add(pl["insertId"])
                    else:
                        new_pending_logins.append(pl)
                state["pendingLogins"] = new_pending_logins
                if matched_open_ids:
                    for sess in state["sessions"]:
                        if any(k in matched_open_ids for k in sess.get("alertKeys", [])):
                            if insert_id not in sess["alertKeys"]:
                                sess["alertKeys"].append(insert_id)
                            if trusted:
                                sess["trusted"] = True

                if not is_bootstrap:
                    if is_known:
                        classifications.append(
                            Classification(
                                action="weekly",
                                category=1,
                                stop_eligible=False,
                                reason="known_ssh_login",
                                key=insert_id,
                                occurred_at=event_ts,
                                lines=(),
                                log_kind="login",
                            )
                        )
                    else:
                        if method != "publickey":
                            reason_jp = f"公開鍵以外の方法で認証された（{method or '不明'}）"
                        elif fp is None:
                            reason_jp = "鍵のフィンガープリントが記録にない"
                        else:
                            reason_jp = "鍵と接続元の組み合わせが、登録済みのものと違う"
                        classifications.append(
                            Classification(
                                action="notify",
                                category=1,
                                stop_eligible=True,
                                reason="unknown_ssh_login",
                                key=insert_id,
                                occurred_at=event_ts,
                                lines=(
                                    "prod の VM に SSH でログインがあった",
                                    f"ユーザー名：{user}、接続元：{ip_display}",
                                    reason_jp,
                                ),
                                log_kind="login",
                            )
                        )
                continue

            if via == "console" and result == "opened":
                trusted = insert_id in acked_keys
                state["authEvents"].append({
                    "kind": "console_opened",
                    "bootId": boot_id,
                    "pid": pid,
                    "user": user,
                    "at": format_utc(event_ts),
                    "receivedAt": format_utc(recv_ts),
                    "trusted": trusted,
                    "insertId": insert_id,
                })
                state["sessions"].append({
                    "id": f"console:{boot_id or ''}:{pid if pid is not None else ''}:{insert_id}",
                    "bootId": boot_id,
                    "pid": pid,
                    "via": "console",
                    "user": user,
                    "sessionId": None,
                    "startedAt": format_utc(event_ts),
                    "endedAt": None,
                    "endedReceivedAt": None,
                    "trusted": trusted,
                    "alertKeys": [insert_id],
                })
                if not is_bootstrap:
                    classifications.append(
                        Classification(
                            action="notify",
                            category=1,
                            stop_eligible=True,
                            reason="console_login",
                            key=insert_id,
                            occurred_at=event_ts,
                            lines=(
                                "prod の VM にシリアルコンソールでログインがあった",
                                f"ユーザー名：{user}",
                            ),
                            log_kind="login",
                        )
                    )
                continue

            if via == "ssh" and result == "opened":
                matched_acc = _find_matching_accepted(
                    state["authEvents"], boot_id=boot_id, pid=pid, at=event_ts
                )
                if matched_acc is not None:
                    trusted = bool(matched_acc["trusted"]) or (insert_id in acked_keys)
                    alert_keys = [matched_acc["insertId"], insert_id]
                else:
                    trusted = insert_id in acked_keys
                    alert_keys = [insert_id]
                state["authEvents"].append({
                    "kind": "ssh_opened",
                    "bootId": boot_id,
                    "pid": pid,
                    "user": user,
                    "at": format_utc(event_ts),
                    "receivedAt": format_utc(recv_ts),
                    "trusted": trusted,
                    "insertId": insert_id,
                })
                state["sessions"].append({
                    "id": f"ssh:{boot_id or ''}:{pid if pid is not None else ''}:{insert_id}",
                    "bootId": boot_id,
                    "pid": pid,
                    "via": "ssh",
                    "user": user,
                    "sessionId": None,
                    "startedAt": format_utc(event_ts),
                    "endedAt": None,
                    "endedReceivedAt": None,
                    "trusted": trusted,
                    "alertKeys": alert_keys,
                })
                if matched_acc is None and not is_bootstrap:
                    state["pendingLogins"].append({
                        "insertId": insert_id,
                        "via": "ssh",
                        "bootId": boot_id,
                        "pid": pid,
                        "user": user,
                        "session": None,
                        "at": format_utc(event_ts),
                        "firstSeenAt": format_utc(now),
                    })
                continue

            if via == "logind" and result == "opened":
                sess_id = payload.get("session") if isinstance(payload.get("session"), str) and payload.get("session") else None
                matched = _has_matching_ssh_or_console_for_logind(
                    state["authEvents"], boot_id=boot_id, user=user, at=event_ts
                )
                if not matched and not is_bootstrap:
                    trusted = insert_id in acked_keys
                    state["sessions"].append({
                        "id": f"logind:{boot_id or ''}:{sess_id or ''}:{insert_id}",
                        "bootId": boot_id,
                        "pid": None,
                        "via": "logind",
                        "user": user,
                        "sessionId": sess_id,
                        "startedAt": format_utc(event_ts),
                        "endedAt": None,
                        "endedReceivedAt": None,
                        "trusted": trusted,
                        "alertKeys": [insert_id],
                    })
                    state["pendingLogins"].append({
                        "insertId": insert_id,
                        "via": "logind",
                        "bootId": boot_id,
                        "pid": None,
                        "user": user,
                        "session": sess_id,
                        "at": format_utc(event_ts),
                        "firstSeenAt": format_utc(now),
                    })
                continue

            if result == "closed" and via in _VALID_SESSION_VIAS:
                sess_id = payload.get("session") if isinstance(payload.get("session"), str) and payload.get("session") else None
                _close_matching_session(
                    state["sessions"],
                    via=via,
                    boot_id=boot_id,
                    pid=pid,
                    user=user,
                    session_id=sess_id,
                    at=event_ts,
                    received_at=recv_ts,
                )
                continue
            continue

        # file
        if kind == "file":
            if is_bootstrap:
                continue
            change = payload.get("change")
            raw_path = payload.get("path")
            if change not in _VALID_FILE_CHANGES or not isinstance(raw_path, str) or not raw_path:
                continue
            file_type = payload.get("type") if payload.get("type") in _VALID_FILE_TYPES else None
            check = payload.get("check") if payload.get("check") in _VALID_FILE_CHECKS else None
            file_pkg = _strip_package_arch(payload.get("package"))
            raw_since = payload.get("since")
            since_str: str | None = None
            if isinstance(raw_since, str):
                try:
                    since_str = format_utc(parse_timestamp(raw_since))
                except ValueError:
                    since_str = None
            accounts = payload.get("accounts") if payload.get("accounts") in _VALID_ACCOUNTS else None

            norm_path = _normalize_path(raw_path)

            if check == "busy":
                existing_busy = [
                    pf
                    for pf in state["pendingFiles"]
                    if pf.get("reason") == "busy" and _normalize_path(pf["path"]) == norm_path
                ]
                earliest_first_seen = (
                    min(parse_timestamp(pf["firstSeenAt"]) for pf in existing_busy)
                    if existing_busy
                    else now
                )
                merged_accounts = accounts
                if any(pf.get("accounts") == "added" for pf in existing_busy):
                    merged_accounts = "added"
                state["pendingFiles"] = [
                    pf
                    for pf in state["pendingFiles"]
                    if not (pf.get("reason") == "busy" and _normalize_path(pf["path"]) == norm_path)
                ]
                state["pendingFiles"].append({
                    "insertId": insert_id,
                    "reason": "busy",
                    "at": format_utc(event_ts),
                    "firstSeenAt": format_utc(earliest_first_seen),
                    "change": change,
                    "path": raw_path,
                    "type": file_type,
                    "check": "busy",
                    "package": file_pkg,
                    "since": since_str,
                    "accounts": merged_accounts,
                })
                continue

            # busy の後に照合結果が届いたら、そのパスの busy 待ちを解消する。
            cleared_busy = [
                pf
                for pf in state["pendingFiles"]
                if pf.get("reason") == "busy" and _normalize_path(pf["path"]) == norm_path
            ]
            if cleared_busy:
                if any(pf.get("accounts") == "added" for pf in cleared_busy):
                    accounts = "added"
                if since_str is None:
                    for pf in cleared_busy:
                        if pf.get("since") is not None:
                            since_str = pf["since"]
                            break
                state["pendingFiles"] = [
                    pf
                    for pf in state["pendingFiles"]
                    if not (pf.get("reason") == "busy" and _normalize_path(pf["path"]) == norm_path)
                ]

            file_item = {
                "insertId": insert_id,
                "reason": "wait_package",
                "at": format_utc(event_ts),
                "firstSeenAt": format_utc(now),
                "change": change,
                "path": raw_path,
                "type": file_type,
                "check": check,
                "package": file_pkg,
                "since": since_str,
                "accounts": accounts,
            }
            cls, defer_reason = _classify_file_event(
                file_item,
                sessions=state["sessions"],
                packages=state["packages"],
                allow_wait_package=True,
            )
            if cls is not None:
                classifications.append(cls)
            elif defer_reason == "wait_package":
                state["pendingFiles"].append(file_item)
            continue

        # deploy
        if kind == "deploy":
            if is_bootstrap:
                continue
            sha256 = payload.get("sha256")
            target = payload.get("target")
            if not isinstance(sha256, str) or not _SHA256_RE.fullmatch(sha256):
                continue
            if not isinstance(target, str) or not target:
                continue
            if sha256 in state["verifiedDeploys"]:
                classifications.append(
                    Classification(
                        action="weekly",
                        category=4,
                        stop_eligible=False,
                        reason="deploy_verified_cached",
                        key=deploy_finding_key("verified", target, sha256),
                        occurred_at=event_ts,
                        lines=(),
                        log_kind="deploy",
                    )
                )
                continue
            already_pending = any(
                pd["target"] == target and pd["sha256"] == sha256
                for pd in state["pendingDeploys"]
            )
            if not already_pending:
                state["pendingDeploys"].append({
                    "target": target,
                    "sha256": sha256,
                    "at": format_utc(event_ts),
                    "firstSeenAt": format_utc(now),
                    "unableNotified": False,
                })
            continue

    # 2. 判定待ちログインの再確認（前の回から持ち越したものを今バッチの authEvents と照合して確定）
    remaining_pending_logins: list[dict[str, Any]] = []
    for pl in state["pendingLogins"]:
        pl_at = parse_timestamp(pl["at"])
        pl_id = pl["insertId"]
        if pl["via"] == "ssh":
            matched_acc = _find_matching_accepted(
                state["authEvents"], boot_id=pl.get("bootId"), pid=pl.get("pid"), at=pl_at
            )
            if matched_acc is not None:
                for sess in state["sessions"]:
                    if pl_id in sess.get("alertKeys", []):
                        if matched_acc["insertId"] not in sess["alertKeys"]:
                            sess["alertKeys"].append(matched_acc["insertId"])
                        if matched_acc.get("trusted"):
                            sess["trusted"] = True
                continue
            if finalize_pending and pl_id in prev_pending_login_ids:
                classifications.append(
                    Classification(
                        action="notify",
                        category=1,
                        stop_eligible=True,
                        reason="unauthenticated_ssh_login",
                        key=pl_id,
                        occurred_at=pl_at,
                        lines=(
                            "prod の VM に SSH でログインがあった",
                            f"ユーザー名：{pl['user']}、接続元：不明",
                            "認証の記録がないログイン",
                        ),
                        log_kind="login",
                    )
                )
                continue
            remaining_pending_logins.append(pl)
        else:
            # logind
            if _has_matching_ssh_or_console_for_logind(
                state["authEvents"], boot_id=pl.get("bootId"), user=pl["user"], at=pl_at
            ):
                # SSH/console と紐付いたので、重複する logind セッションは除く。
                state["sessions"] = [
                    s for s in state["sessions"] if not (s.get("via") == "logind" and pl_id in s.get("alertKeys", []))
                ]
                continue
            if finalize_pending and pl_id in prev_pending_login_ids:
                classifications.append(
                    Classification(
                        action="notify",
                        category=1,
                        stop_eligible=True,
                        reason="unauthenticated_logind_login",
                        key=pl_id,
                        occurred_at=pl_at,
                        lines=(
                            "prod の VM にログインがあった（systemd-logind）",
                            f"ユーザー名：{pl['user']}、接続元：不明",
                            "認証の記録がないログイン",
                        ),
                        log_kind="login",
                    )
                )
                continue
            remaining_pending_logins.append(pl)
    state["pendingLogins"] = remaining_pending_logins

    # 3. 判定待ちファイル変更の再確認（wait_package は次の回、busy は 30 分で unknown 扱い）
    remaining_pending_files: list[dict[str, Any]] = []
    for pf in state["pendingFiles"]:
        reason = pf.get("reason")
        if reason == "wait_package":
            should_finalize = finalize_pending and (pf["insertId"] in prev_pending_file_ids)
            cls, _ = _classify_file_event(
                pf,
                sessions=state["sessions"],
                packages=state["packages"],
                allow_wait_package=not should_finalize,
            )
            if cls is not None:
                classifications.append(cls)
            else:
                remaining_pending_files.append(pf)
        elif reason == "busy":
            first_seen = parse_timestamp(pf["firstSeenAt"])
            if finalize_pending and now - first_seen >= BUSY_FILE_TIMEOUT:
                timed_out = dict(pf)
                timed_out["check"] = "unknown"
                cls, _ = _classify_file_event(
                    timed_out,
                    sessions=state["sessions"],
                    packages=state["packages"],
                    allow_wait_package=False,
                )
                if cls is not None:
                    classifications.append(cls)
            else:
                remaining_pending_files.append(pf)
    state["pendingFiles"] = remaining_pending_files

    # 4. カーソル更新と古いデータの掃除（仕様 2 節の保持期間）
    if cursor_end is not None:
        prev_cursor = parse_timestamp(state["cursor"]) if state.get("cursor") is not None else None
        effective_cursor = cursor_end if (prev_cursor is None or cursor_end > prev_cursor) else prev_cursor
        state["cursor"] = format_utc(effective_cursor)
    else:
        effective_cursor = parse_timestamp(state["cursor"]) if state.get("cursor") is not None else now

    seen_cutoff = effective_cursor - SEEN_ID_RETENTION
    state["seenIds"] = {
        k: v for k, v in state["seenIds"].items() if parse_timestamp(v) > seen_cutoff
    }
    state["sessions"] = [
        s
        for s in state["sessions"]
        if s.get("endedAt") is None
        or effective_cursor - parse_timestamp(s["endedAt"]) <= SESSION_RETENTION
        or effective_cursor - parse_timestamp(s["endedReceivedAt"]) <= SESSION_RETENTION
    ]
    state["authEvents"] = [
        ev
        for ev in state["authEvents"]
        if effective_cursor - parse_timestamp(ev["at"]) <= AUTH_EVENT_RETENTION
        or effective_cursor - parse_timestamp(ev["receivedAt"]) <= AUTH_EVENT_RETENTION
    ]
    state["packages"] = [
        p
        for p in state["packages"]
        if effective_cursor - parse_timestamp(p["at"]) <= PACKAGE_RETENTION
        or effective_cursor - parse_timestamp(p["receivedAt"]) <= PACKAGE_RETENTION
    ]

    # 5. deploy_results が渡されていればデプロイ判定も一括反映する（週次レポート・単体テスト向け）
    if deploy_results is not None:
        deploy_cls, state, _ = apply_deploy_results(state, deploy_results, now=now)
        classifications.extend(deploy_cls)

    return EvalResult(
        classifications=classifications,
        new_state=state,
        deploys_to_verify=deepcopy(state["pendingDeploys"]),
        heartbeat_losses=heartbeat_losses,
        has_clean_heartbeat=has_clean_heartbeat,
        has_non_heartbeat_logs=has_non_heartbeat_logs,
    )


def verify_deploy_on_github(
    api: Any,
    *,
    repo: str,
    approver_id: int,
    target: str,
    sha256: str,
    token: str | None,
    past_deadline: Any,
    deadline: datetime | None = None,
) -> str:
    """1 件のデプロイを GitHub API で照合する。

    戻り値: "approved" | "not_found" | "ambiguous" | "in_progress" | "unreachable"
    """
    parsed = parse_deploy_target(target)
    if parsed is None:
        return "not_found"
    _, commit_sha = parsed

    if past_deadline():
        return "unreachable"
    try:
        runs_resp = api.list_release_workflow_runs(repo, commit_sha, token, deadline=deadline)
    except Exception:
        return "unreachable"

    if not isinstance(runs_resp, dict):
        return "unreachable"
    runs = runs_resp.get("workflow_runs")
    runs_total = runs_resp.get("total_count")
    if not isinstance(runs, list) or not _is_non_bool_int(runs_total) or runs_total < 0:
        return "unreachable"

    runs_truncated = runs_total > len(runs)
    saw_in_progress = False
    saw_ambiguous = False
    repo_lower = repo.lower()

    for run in runs:
        if not isinstance(run, dict):
            return "unreachable"
        # 条件 1: main ブランチ、自分のリポジトリ、push または workflow_dispatch、release.yml
        if run.get("head_branch") != "main":
            continue
        if run.get("head_sha") != commit_sha:
            continue
        if run.get("event") not in ("push", "workflow_dispatch"):
            continue
        if run.get("path") != ".github/workflows/release.yml":
            continue
        head_repo = run.get("head_repository")
        if not isinstance(head_repo, dict):
            continue
        full_name = head_repo.get("full_name")
        if not isinstance(full_name, str) or full_name.lower() != repo_lower:
            continue

        run_id = run.get("id")
        if not _is_non_bool_int(run_id) or run_id <= 0:
            return "unreachable"

        # 成果物一覧を取得
        if past_deadline():
            return "unreachable"
        try:
            art_resp = api.list_workflow_run_artifacts(repo, run_id, token, deadline=deadline)
        except Exception:
            return "unreachable"
        if not isinstance(art_resp, dict):
            return "unreachable"
        artifacts = art_resp.get("artifacts")
        art_total = art_resp.get("total_count")
        if not isinstance(artifacts, list) or not _is_non_bool_int(art_total) or art_total < 0:
            return "unreachable"
        art_truncated = art_total > len(artifacts)

        matched_attempts: list[int] = []
        has_other_sha = False
        for art in artifacts:
            if not isinstance(art, dict):
                return "unreachable"
            name = art.get("name")
            if not isinstance(name, str):
                continue
            if not name.startswith("release-sha256-"):
                continue
            m = _ARTIFACT_NAME_RE.fullmatch(name)
            if m and m.group(1) == sha256:
                matched_attempts.append(int(m.group(2)))
            else:
                has_other_sha = True

        if not matched_attempts:
            if art_truncated:
                saw_ambiguous = True
            continue

        # 承認の記録を取得（条件 3）
        if past_deadline():
            return "unreachable"
        try:
            approvals = api.list_workflow_run_approvals(repo, run_id, token, deadline=deadline)
        except Exception:
            return "unreachable"
        if not isinstance(approvals, list):
            return "unreachable"

        approved = False
        for ap in approvals:
            if not isinstance(ap, dict):
                return "unreachable"
            if ap.get("state") != "approved":
                continue
            user_obj = ap.get("user")
            if not isinstance(user_obj, dict):
                continue
            uid = user_obj.get("id")
            if not _is_non_bool_int(uid) or uid != approver_id:
                continue
            envs = ap.get("environments")
            if not isinstance(envs, list):
                continue
            if any(isinstance(e, dict) and e.get("name") == "github-pages" for e in envs):
                approved = True
                break

        if not approved:
            continue

        # SHA-256 と承認はある。異なる SHA-256 の混在や成果物一覧の切り捨ては「判定できない」。
        if has_other_sha or art_truncated:
            saw_ambiguous = True
            continue

        # ジョブ一覧を取得（条件 4）
        if past_deadline():
            return "unreachable"
        try:
            jobs_resp = api.list_workflow_run_jobs(repo, run_id, token, deadline=deadline)
        except Exception:
            return "unreachable"
        if not isinstance(jobs_resp, dict):
            return "unreachable"
        jobs = jobs_resp.get("jobs")
        jobs_total = jobs_resp.get("total_count")
        if not isinstance(jobs, list) or not _is_non_bool_int(jobs_total) or jobs_total < 0:
            return "unreachable"

        required_attempt = min(matched_attempts)
        deploy_succeeded = False
        deploy_in_progress = run.get("status") != "completed"
        for job in jobs:
            if not isinstance(job, dict):
                return "unreachable"
            if job.get("name") != "deploy":
                continue
            j_attempt = job.get("run_attempt")
            if job.get("status") != "completed":
                deploy_in_progress = True
            elif (
                job.get("conclusion") == "success"
                and _is_non_bool_int(j_attempt)
                and j_attempt >= required_attempt
            ):
                deploy_succeeded = True

        if deploy_succeeded:
            return "approved"
        if deploy_in_progress:
            saw_in_progress = True
        else:
            saw_ambiguous = True

    if saw_in_progress:
        return "in_progress"
    if saw_ambiguous or runs_truncated:
        return "ambiguous"
    return "not_found"


def _read_prod_logs_range(
    watch: Any,
    instance_id: str,
    read_start: datetime,
    read_end: datetime,
    detect_deadline: datetime,
) -> tuple[bool, list[dict[str, Any]], datetime | None]:
    """[read_start, read_end) のログを古い順に読む。

    戻り値: (ok, entries, progressed_end)
      - ok=False: API エラーまたは 1 秒未満への分割が発生（位置を進めない）
      - ok=True: progressed_end まで正常に読み終えた（90 秒超過で途中打ち切りの場合はそこまで）
    """
    if read_start >= read_end:
        return True, [], None

    stack: list[tuple[datetime, datetime]] = [(read_start, read_end)]
    collected: list[dict[str, Any]] = []
    progressed_end: datetime | None = None

    while stack:
        if watch.now() >= detect_deadline:
            watch.error("prod_detect_deadline")
            return True, collected, progressed_end

        seg_start, seg_end = stack.pop()
        filter_expr = build_prod_logs_filter(watch.cfg.prod, instance_id, seg_start, seg_end)
        try:
            entries = watch.api.list_prod_logs(
                filter_expr,
                page_size=LOG_PAGE_SIZE,
                max_pages=LOG_MAX_PAGES,
                deadline=detect_deadline,
            )
            if not isinstance(entries, list):
                raise ValueError("prod_logs")
        except ProdDetectDeadlineError:
            watch.error("prod_detect_deadline")
            return True, collected, progressed_end
        except LogPageLimitError:
            half = (seg_end - seg_start) / 2
            if half < MIN_SPLIT_DURATION:
                watch.error("prod_detect_log_limit")
                return False, [], None
            mid = seg_start + half
            # 古い区間から順に処理するよう、後半を先に積む。
            stack.append((mid, seg_end))
            stack.append((seg_start, mid))
            continue
        except Exception as exc:
            watch.error("list_prod_logs", exc)
            return False, [], None

        collected.extend(entries)
        progressed_end = seg_end

    return True, collected, progressed_end


def _state_needs_save(
    prev_state: dict[str, Any] | None,
    new_state: dict[str, Any],
    *,
    now: datetime,
    has_non_heartbeat_logs: bool,
    has_findings: bool,
    has_log_loss_change: bool,
    has_partial_progress: bool,
    was_reset: bool,
) -> bool:
    if prev_state is None or was_reset:
        return True
    if has_non_heartbeat_logs or has_findings or has_log_loss_change or has_partial_progress:
        return True
    for key in ("sessions", "pendingLogins", "pendingFiles", "pendingDeploys", "verifiedDeploys"):
        if prev_state.get(key) != new_state.get(key):
            return True
    last_saved = prev_state.get("lastSavedAt")
    if last_saved is None:
        return True
    return now - parse_timestamp(last_saved) >= STATE_SAVE_INTERVAL


def run_prod_detect(
    watch: Any,
    acked_keys: set[str],
) -> tuple[list[Classification], dict[str, Any] | None, list[dict[str, Any]], bool]:
    """Watch から呼ばれる I/O 付きラッパー。

    戻り値: (notify_classifications, new_state_to_save_or_None, heartbeat_losses, has_clean_heartbeat)
    """
    cfg = watch.cfg
    if not cfg.prod_detect:
        return [], None, [], False

    now = watch.now()
    detect_deadline = watch.started + timedelta(seconds=PROD_DETECT_DEADLINE_SECONDS)

    # 1. VM ID を取得する（取れなければエラーにして位置を進めない）。
    vm, _ = watch.get_vm()
    instance_id = str(vm["id"]) if vm and vm.get("id") is not None else None
    if not instance_id or not _INSTANCE_ID_RE.fullmatch(instance_id):
        if vm is not None:
            watch.error("prod_detect_invalid_vm_id")
        return [], None, [], False

    # 2. prodDetect の状態を検証する（不正なら捨てて 24 時間前から読み直し、エラー記録）。
    read_end = now - LOG_END_LAG
    raw_pd = watch.state.get("prodDetect")
    was_reset = False
    prev_state: dict[str, Any] | None
    if raw_pd is None:
        prev_state = None
        working_prev = empty_prod_detect_state(enabled_at=format_utc(read_end))
    else:
        try:
            prev_state = validate_prod_detect_state(raw_pd)
            working_prev = prev_state
        except (ValueError, KeyError, TypeError):
            watch.error("invalid_prod_detect_state")
            was_reset = True
            prev_state = None
            working_prev = empty_prod_detect_state(enabled_at=None)

    # 3. Cloud Logging から読む区間を決めて読み取る。
    prev_cursor_raw = working_prev.get("cursor")
    if prev_cursor_raw is None:
        read_start = now - LOG_BOOTSTRAP_WINDOW
    else:
        prev_cursor_dt = parse_timestamp(prev_cursor_raw)
        if prev_cursor_dt >= read_end:
            read_start = read_end
        else:
            read_start = prev_cursor_dt - LOG_OVERLAP

    ok, entries, progressed_end = _read_prod_logs_range(
        watch, instance_id, read_start, read_end, detect_deadline
    )
    if not ok or progressed_end is None:
        return [], None, [], False

    # 途中までしか読めなかった回は、判定待ちとログの欠けの復旧を確定しない（未読の範囲に続きがありうる）。
    reached_read_end = progressed_end >= read_end

    # 4. API なしの判定関数でログを評価する。
    eval_res = evaluate_logs(
        entries,
        working_prev,
        known_logins=cfg.known_logins,
        now=now,
        acked_keys=acked_keys,
        cursor_end=progressed_end,
        finalize_pending=reached_read_end,
    )

    classifications = list(eval_res.classifications)
    new_state = eval_res.new_state
    has_clean_heartbeat = eval_res.has_clean_heartbeat and reached_read_end

    # 5. 判定待ちデプロイを GitHub API で照合する（失敗してもログ判定結果は保存する）。
    if eval_res.deploys_to_verify:
        notify_cfg = watch.load_notify()
        token = notify_cfg["github_token"] if notify_cfg else None
        deploy_results: dict[tuple[str, str], str] = {}
        for item in eval_res.deploys_to_verify:
            key_pair = (item["target"], item["sha256"])
            outcome = verify_deploy_on_github(
                watch.api,
                repo=cfg.release_repo,
                approver_id=cfg.deploy_approver_id,
                target=item["target"],
                sha256=item["sha256"],
                token=token,
                past_deadline=lambda: watch.now() >= detect_deadline,
                deadline=detect_deadline,
            )
            deploy_results[key_pair] = outcome
        deploy_cls, new_state, stop_hb = apply_deploy_results(
            new_state, deploy_results, now=now
        )
        classifications.extend(deploy_cls)
        if stop_hb:
            watch.error("github_deploy_verify")

    notify_items = [c for c in classifications if c.action == "notify"]
    existing_log_loss = watch.state.get("logLoss")
    will_recover_log_loss = (
        not eval_res.heartbeat_losses
        and has_clean_heartbeat
        and isinstance(existing_log_loss, dict)
        and existing_log_loss.get("notifiedAt") is not None
        and now - parse_timestamp(existing_log_loss["lastLossAt"]) >= LOG_LOSS_RECOVERY_WINDOW
    )
    has_log_loss_change = bool(eval_res.heartbeat_losses) or will_recover_log_loss

    should_save = _state_needs_save(
        prev_state,
        new_state,
        now=now,
        has_non_heartbeat_logs=eval_res.has_non_heartbeat_logs,
        has_findings=bool(notify_items),
        has_log_loss_change=has_log_loss_change,
        has_partial_progress=(
            not reached_read_end and working_prev.get("cursor") != new_state.get("cursor")
        ),
        was_reset=was_reset,
    )
    if should_save:
        new_state["lastSavedAt"] = format_utc(now)
        state_to_save: dict[str, Any] | None = new_state
    else:
        state_to_save = None

    return notify_items, state_to_save, eval_res.heartbeat_losses, has_clean_heartbeat
