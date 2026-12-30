"""GitHub Issue の本文生成、監査ログの整形、作成・追記の手順。

標準ライブラリのみを使い、外部の呼び出しは引数で受け取る。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
from typing import Any

JST = timezone(timedelta(hours=9))
REOPEN_WINDOW = timedelta(hours=24)
DAILY_UPDATE_INTERVAL = timedelta(hours=24)
HISTORY_RETENTION = timedelta(days=60)
HISTORY_MAX_ITEMS = 1000
RETIRED_ISSUE_RETENTION = timedelta(days=60)
RETIRED_ISSUES_MAX = 50

HISTORY_KINDS = frozenset({
    "outage",
    "notice",
    "ack",
    "closed_review",
    "issue_deleted",
    "would_stop",
    "vm_stop",
    "gap_start",
    "gap_end",
    "mode",
})
HISTORY_NOTICE_KINDS = frozenset({
    "outage",
    "log_gap",
    "log_loss",
    "account_gap",
    "guard_permission",
    "intrusion",
    "token_expiry",
})
HISTORY_OUTAGE_CAUSES = frozenset({"outage", "guard", "manual"})
HISTORY_VM_STOP_BY = frozenset({"auto"})
HISTORY_GAP_SOURCES = frozenset({
    "gcp_admin",
    "gcp_prod",
    "gcp_billing",
    "github",
    "cloudflare",
    "tailscale",
})
HISTORY_MODES = frozenset({"simulate", "record", "on"})

RUNNING_STATUSES = frozenset({"RUNNING"})
TRANSITION_STATUSES = frozenset({
    "PENDING",
    "PROVISIONING",
    "STAGING",
    "STOPPING",
    "PENDING_STOP",
    "SUSPENDING",
    "REPAIRING",
})
STOPPED_STATUSES = frozenset({"TERMINATED", "STOPPED", "SUSPENDED"})
KNOWN_VM_STATUSES = RUNNING_STATUSES | TRANSITION_STATUSES | STOPPED_STATUSES

ALLOWED_AUDIT_METHODS = frozenset({
    "compute.instances.start",
    "compute.instances.stop",
    "compute.instances.suspend",
    "compute.instances.resume",
    "compute.instances.reset",
    "compute.instances.setMetadata",
    "compute.instances.hostError",
    "compute.instances.automaticRestart",
    "compute.instances.guestTerminate",
    "compute.instances.terminateOnHostMaintenance",
    "compute.instances.preempted",
})

STOP_AUDIT_METHODS = frozenset({
    "compute.instances.stop",
    "compute.instances.suspend",
})

_METHOD_PREFIX_RE = re.compile(r"^(?:v1|beta|alpha)\.")
_SAFE_ERROR_RE = re.compile(r"^[A-Za-z0-9_]+$")
_INTRUSION_ISSUE_KEY_RE = re.compile(r"^intrusion-[A-Za-z0-9_-]{8,64}$")

STATIC_ISSUE_KINDS = (
    "outage",
    "guard_stop",
    "log_gap",
    "log_loss",
    "account_gap",
    "guard_permission",
)
ACCOUNT_ISSUE_KINDS = frozenset({"account_gap", "guard_permission"})

ISSUE_TITLES = {
    "outage": "サイトが停止しました",
    "guard_stop": "自動停止により VM が停止しました",
    "log_gap": "prod の VM から調査用のログが届かなくなりました",
    "log_loss": "検知に使うログの一部が欠けました",
    "account_gap": "アカウントの変更を検知できていません",
    "guard_permission": "止める仕組みの権限が外されました",
    "intrusion_vm": "prod の VM で見覚えのない変更・ログインを検知",
    "intrusion_account": "アカウントの権限・重要な設定の変更を検知",
}


class IssueDeletedError(Exception):
    """GitHub の Issue が削除されている（HTTP 410）。"""


def validate_issue_status(
    data: Any,
    *,
    expected_number: int | None = None,
) -> dict[str, Any]:
    """GitHub Issue の number・state・state_reason を検証して返す。"""
    if not isinstance(data, dict):
        raise ValueError("issue")
    number = data.get("number")
    if type(number) is not int or number < 1:
        raise ValueError("issue.number")
    if expected_number is not None and number != expected_number:
        raise ValueError("issue.number")
    state = data.get("state")
    if state not in ("open", "closed"):
        raise ValueError("issue.state")
    state_reason = data.get("state_reason")
    if state_reason is not None and not isinstance(state_reason, str):
        raise ValueError("issue.state_reason")
    return {
        "number": number,
        "state": state,
        "state_reason": state_reason,
    }


def is_valid_issue_kind(kind: Any) -> bool:
    if not isinstance(kind, str):
        return False
    return kind in STATIC_ISSUE_KINDS or bool(_INTRUSION_ISSUE_KEY_RE.fullmatch(kind))


def parse_timestamp(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError("timezone")
    return dt.astimezone(timezone.utc)


def format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def format_jst(dt: datetime) -> str:
    return dt.astimezone(JST).strftime("%Y-%m-%d %H:%M JST")


def sanitize_vm_status(status: Any) -> str:
    if status is None or status == "取得できず":
        return "取得できず"
    if isinstance(status, str) and status in KNOWN_VM_STATUSES:
        return status
    return "不明"


def sanitize_error_name(name: Any) -> str:
    if isinstance(name, str) and _SAFE_ERROR_RE.fullmatch(name):
        return name
    return "Error"


def normalize_audit_method(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw:
        return None
    normalized = _METHOD_PREFIX_RE.sub("", raw)
    if normalized in ALLOWED_AUDIT_METHODS:
        return normalized
    return None


def _is_nonzero_status(entry: dict[str, Any]) -> bool:
    payload = entry.get("protoPayload")
    if not isinstance(payload, dict):
        return False
    status = payload.get("status")
    if not isinstance(status, dict):
        return False
    code = status.get("code")
    if code is None or code == 0 or code is False:
        return False
    return True


def _extract_principal_email(entry: dict[str, Any]) -> str | None:
    payload = entry.get("protoPayload")
    if not isinstance(payload, dict):
        return None
    auth = payload.get("authenticationInfo")
    if not isinstance(auth, dict):
        return None
    email = auth.get("principalEmail")
    if isinstance(email, str) and email:
        return email
    return None


def summarize_audit_operations(
    entries: list[dict[str, Any]],
    *,
    allowed_methods: frozenset[str] = ALLOWED_AUDIT_METHODS,
    include_principal: bool = False,
) -> list[dict[str, Any]]:
    """監査ログの開始・終了エントリを operation.id で対応付け、成功した許可操作だけを返す。

    include_principal=True は実行者比較（egress-guard との一致判定）の内部処理専用で、
    保存・出力には使わない。
    """
    grouped: dict[str, list[dict[str, Any]]] = {}
    ungrouped: list[list[dict[str, Any]]] = []

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        op = entry.get("operation")
        op_id = op.get("id") if isinstance(op, dict) else None
        if isinstance(op_id, str) and op_id:
            grouped.setdefault(op_id, []).append(entry)
        else:
            ungrouped.append([entry])

    operations: list[dict[str, Any]] = []
    for group in [*grouped.values(), *ungrouped]:
        if any(_is_nonzero_status(e) for e in group):
            continue

        method: str | None = None
        latest_at: datetime | None = None
        principal: str | None = None

        for entry in group:
            payload = entry.get("protoPayload")
            if method is None and isinstance(payload, dict):
                candidate = normalize_audit_method(payload.get("methodName"))
                if candidate is not None:
                    method = candidate
            raw_ts = entry.get("timestamp")
            if isinstance(raw_ts, str):
                try:
                    dt = parse_timestamp(raw_ts)
                except ValueError:
                    dt = None
                if dt is not None and (latest_at is None or dt > latest_at):
                    latest_at = dt
            if include_principal and principal is None:
                principal = _extract_principal_email(entry)

        if method is None or method not in allowed_methods or latest_at is None:
            continue

        record: dict[str, Any] = {"at": latest_at, "method": method}
        if include_principal:
            record["principal"] = principal
        operations.append(record)

    operations.sort(key=lambda item: item["at"], reverse=True)
    return operations


def format_bytes_human(value: int | float | None) -> str:
    if value is None:
        return "データなし"
    size = float(value)
    if size >= 1024**3:
        return f"{size / (1024**3):.2f} GiB"
    if size >= 1024**2:
        return f"{size / (1024**2):.1f} MiB"
    if size >= 1024:
        return f"{size / 1024:.1f} KiB"
    return f"{int(size)} B"


def format_memory_line(metrics: dict[str, Any]) -> str:
    if metrics.get("memory_error"):
        return f"取得できず（{sanitize_error_name(metrics['memory_error'])}）"
    used = metrics.get("ram_used")
    size = metrics.get("ram_size")
    if used is None and size is None:
        return "データなし"
    if used is not None and size is not None and size > 0:
        pct = (float(used) / float(size)) * 100.0
        return f"{format_bytes_human(used)} / {format_bytes_human(size)}（{pct:.1f}%）"
    return f"使用: {format_bytes_human(used)} / 合計: {format_bytes_human(size)}"


def format_sent_bytes_line(metrics: dict[str, Any]) -> str:
    if metrics.get("sent_error"):
        return f"取得できず（{sanitize_error_name(metrics['sent_error'])}）"
    sent = metrics.get("sent_bytes_60m")
    if sent is None:
        return "データなし"
    return format_bytes_human(sent)


def _is_int_list(value: Any, *, min_val: int = 1, max_val: int = 9) -> bool:
    return (
        isinstance(value, list)
        and all(type(x) is int and min_val <= x <= max_val for x in value)
    )


def validate_history_entry(item: Any) -> dict[str, Any]:
    """出来事履歴の 1 件を検証する。不正なら ValueError を送出する。"""
    if not isinstance(item, dict):
        raise ValueError("history.item")
    kind = item.get("k")
    if kind not in HISTORY_KINDS:
        raise ValueError("history.k")
    at = item.get("at")
    if not isinstance(at, str):
        raise ValueError("history.at")
    parse_timestamp(at)

    if kind == "outage":
        expected = {"k", "at", "end", "reset", "cause"}
        if set(item.keys()) != expected:
            raise ValueError("history.outage.keys")
        if not isinstance(item["end"], str):
            raise ValueError("history.outage.end")
        parse_timestamp(item["end"])
        if not isinstance(item["reset"], bool):
            raise ValueError("history.outage.reset")
        if item["cause"] not in HISTORY_OUTAGE_CAUSES:
            raise ValueError("history.outage.cause")
    elif kind == "notice":
        notice_kind = item.get("n")
        if notice_kind not in HISTORY_NOTICE_KINDS:
            raise ValueError("history.notice.n")
        if notice_kind == "intrusion":
            if set(item.keys()) != {"k", "at", "n", "cat"}:
                raise ValueError("history.notice.keys")
            if not _is_int_list(item["cat"]):
                raise ValueError("history.notice.cat")
        else:
            if set(item.keys()) != {"k", "at", "n"}:
                raise ValueError("history.notice.keys")
    elif kind in ("ack", "closed_review", "issue_deleted", "would_stop"):
        if set(item.keys()) != {"k", "at", "cat"}:
            raise ValueError(f"history.{kind}.keys")
        if not _is_int_list(item["cat"]):
            raise ValueError(f"history.{kind}.cat")
    elif kind == "vm_stop":
        if set(item.keys()) != {"k", "at", "by"}:
            raise ValueError("history.vm_stop.keys")
        if item["by"] not in HISTORY_VM_STOP_BY:
            raise ValueError("history.vm_stop.by")
    elif kind in ("gap_start", "gap_end"):
        if set(item.keys()) != {"k", "at", "src"}:
            raise ValueError(f"history.{kind}.keys")
        if item["src"] not in HISTORY_GAP_SOURCES:
            raise ValueError(f"history.{kind}.src")
    elif kind == "mode":
        if set(item.keys()) != {"k", "at", "mode"}:
            raise ValueError("history.mode.keys")
        if item["mode"] not in HISTORY_MODES:
            raise ValueError("history.mode.mode")
    return item


def validate_history(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, list):
        raise ValueError("history")
    for item in data:
        validate_history_entry(item)
    return data


def prune_history(history: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """60 日より古い履歴と、1,000 件を超えた古い履歴を除く。"""
    cutoff = now - HISTORY_RETENTION
    kept = [item for item in history if parse_timestamp(item["at"]) >= cutoff]
    if len(kept) > HISTORY_MAX_ITEMS:
        indexed = list(enumerate(kept))
        indexed.sort(key=lambda pair: (parse_timestamp(pair[1]["at"]), pair[0]))
        drop_indices = {idx for idx, _ in indexed[: len(kept) - HISTORY_MAX_ITEMS]}
        kept = [item for idx, item in enumerate(kept) if idx not in drop_indices]
    return kept


def append_history(state: dict[str, Any], kind: str, at: datetime, *, now: datetime | None = None, **fields: Any) -> None:
    """ops-state.json の history に 1 件追加し、保持期間と件数上限を適用する。"""
    entry: dict[str, Any] = {"k": kind, "at": format_utc(at)}
    entry.update(fields)
    validate_history_entry(entry)
    history = state.get("history")
    if not isinstance(history, list):
        history = []
    history.append(entry)
    state["history"] = prune_history(history, now if now is not None else at)


def validate_retired_issues(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, list):
        raise ValueError("retiredIssues")
    for item in data:
        if not isinstance(item, dict):
            raise ValueError("retiredIssues.item")
        if set(item.keys()) != {"kind", "number", "startedAt", "recoveredAt", "mode"}:
            raise ValueError("retiredIssues.keys")
        if item["kind"] not in STATIC_ISSUE_KINDS:
            raise ValueError("retiredIssues.kind")
        if type(item["number"]) is not int or item["number"] < 1:
            raise ValueError("retiredIssues.number")
        if not isinstance(item["startedAt"], str):
            raise ValueError("retiredIssues.startedAt")
        parse_timestamp(item["startedAt"])
        if not isinstance(item["recoveredAt"], str):
            raise ValueError("retiredIssues.recoveredAt")
        parse_timestamp(item["recoveredAt"])
        if item["mode"] not in ("record", "on"):
            raise ValueError("retiredIssues.mode")
    return data


def prune_retired_issues(items: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    cutoff = now - RETIRED_ISSUE_RETENTION
    kept = [item for item in items if parse_timestamp(item["recoveredAt"]) >= cutoff]
    if len(kept) > RETIRED_ISSUES_MAX:
        indexed = list(enumerate(kept))
        indexed.sort(key=lambda pair: (parse_timestamp(pair[1]["recoveredAt"]), pair[0]))
        drop_indices = {idx for idx, _ in indexed[: len(kept) - RETIRED_ISSUES_MAX]}
        kept = [item for idx, item in enumerate(kept) if idx not in drop_indices]
    return kept


def retire_issue_record(
    state: dict[str, Any],
    kind: str,
    rec: dict[str, Any],
    now: datetime,
) -> None:
    """復旧済みで番号のある Issue 記録を retiredIssues へ移す（B と simulate は除外）。"""
    if kind not in STATIC_ISSUE_KINDS:
        return
    num = rec.get("number")
    recovered_at = rec.get("recoveredAt")
    started_at = rec.get("startedAt")
    marker = rec.get("marker") or ""
    if type(num) is not int or num < 1:
        return
    if not isinstance(recovered_at, str) or not isinstance(started_at, str):
        return
    if isinstance(marker, str) and marker.startswith("ops-watch:simulate:"):
        return
    mode = "record" if isinstance(marker, str) and marker.startswith("ops-watch:record:") else "on"
    retired = state.get("retiredIssues")
    if not isinstance(retired, list):
        retired = []
    if any(r.get("number") == num and r.get("kind") == kind for r in retired):
        return
    retired.append({
        "kind": kind,
        "number": num,
        "startedAt": started_at,
        "recoveredAt": recovered_at,
        "mode": mode,
    })
    state["retiredIssues"] = prune_retired_issues(retired, now)


def issue_title(
    kind: str,
    simulate: bool,
    *,
    title_kind: str | None = None,
    is_test: bool = False,
    record: bool = False,
) -> str:
    base_key = title_kind if title_kind is not None else kind
    base = ISSUE_TITLES[base_key]
    if simulate or is_test:
        prefix = "[ops-watch / テスト]"
    elif record:
        prefix = "[ops-watch / 記録だけ]"
    else:
        prefix = "[ops-watch]"
    return f"{prefix} {base}"


def marker_comment(marker: str) -> str:
    return f"<!-- ops-watch-marker: {marker} -->"


def format_issue_body(
    *,
    now: datetime,
    simulate: bool,
    event_summary: str,
    auto_action: str,
    vm_status: str,
    last_start_at: datetime | None,
    audit_ops: list[dict[str, Any]] | None,
    audit_error: str | None,
    metrics: dict[str, Any],
    marker: str | None = None,
    record: bool = False,
) -> str:
    lines: list[str] = []
    if simulate:
        lines.append("テスト設定（simulate）による記録です。prod の VM のリセットは行っていません。")
        lines.append("")
    elif record:
        lines.append("記録だけの設定による記録です。Slack への通知、prod の VM のリセットと自動停止は行っていません。")
        lines.append("")

    lines.append(f"- 時刻: {format_jst(now)}")
    lines.append(f"- 出来事: {event_summary}")
    lines.append(f"- 自動で行ったこと: {auto_action}")
    lines.append(f"- VM の状態: {sanitize_vm_status(vm_status)}")
    last_start_text = format_jst(last_start_at) if last_start_at is not None else "取得できず"
    lines.append(f"- 最後の起動: {last_start_text}")
    lines.append(f"- メモリの使用量（直近 15 分の最新）: {format_memory_line(metrics)}")
    lines.append(f"- 送信量（直近 60 分の合計）: {format_sent_bytes_line(metrics)}")
    lines.append("- VM の中の情報（デプロイ、更新、ログの種類ごとの件数）: 未収集")
    lines.append("")
    lines.append("### 直近 24 時間の VM への操作")
    if audit_error is not None:
        lines.append(f"- 取得できず（{sanitize_error_name(audit_error)}）")
    elif not audit_ops:
        lines.append("- なし")
    else:
        for op in audit_ops:
            lines.append(f"- {format_jst(op['at'])} `{op['method']}`")

    if marker is not None:
        lines.append("")
        lines.append(marker_comment(marker))

    return "\n".join(lines)


def format_account_issue_body(
    *,
    now: datetime,
    simulate: bool,
    event_summary: str,
    auto_action: str,
    marker: str | None = None,
    record: bool = False,
) -> str:
    """アカウント検知の障害・権限削除用 Issue 本文を生成する。"""
    lines: list[str] = []
    if simulate:
        lines.append("テスト設定（simulate）による記録です。")
        lines.append("")
    elif record:
        lines.append("記録だけの設定による記録です。Slack への通知、prod の VM のリセットと自動停止は行っていません。")
        lines.append("")
    lines.append(f"- 時刻: {format_jst(now)}")
    lines.append(f"- 出来事: {event_summary}")
    lines.append(f"- 自動で行ったこと: {auto_action}")
    if marker is not None:
        lines.append("")
        lines.append(marker_comment(marker))
    return "\n".join(lines)


def needs_new_issue(rec: dict[str, Any], now: datetime) -> bool:
    """復旧から 24 時間を過ぎていれば、次の再発は新しい Issue にする。"""
    recovered_raw = rec.get("recoveredAt")
    return recovered_raw is not None and now - parse_timestamp(recovered_raw) > REOPEN_WINDOW


def ensure_issue_record(
    state: dict[str, Any],
    kind: str,
    now: datetime,
    simulate: bool,
    *,
    record: bool = False,
) -> tuple[dict[str, Any], bool]:
    """問題の種類ごとの Issue 記録を取得・作成する。新規作成なら True を返す。"""
    issues = state.setdefault("issues", {})
    rec = issues.get(kind)
    if rec is not None and not needs_new_issue(rec, now):
        rec["recoveredAt"] = None
        return rec, False

    if rec is not None and needs_new_issue(rec, now):
        retire_issue_record(state, kind, rec, now)

    if simulate:
        mode_part = "simulate:"
    elif record:
        mode_part = "record:"
    else:
        mode_part = ""
    marker = f"ops-watch:{mode_part}{kind}:{format_utc(now)}"
    new_rec: dict[str, Any] = {
        "marker": marker,
        "number": None,
        "startedAt": format_utc(now),
        "recoveredAt": None,
        "lastPostedAt": None,
        "pending": [],
    }
    issues[kind] = new_rec
    return new_rec, True


def queue_issue_update(
    state: dict[str, Any],
    *,
    kind: str,
    now: datetime,
    simulate: bool,
    event_summary: str,
    auto_action: str,
    context: dict[str, Any],
    recovered: bool = False,
    record: bool = False,
) -> None:
    """Issue への書き込み内容を pending に積む。"""
    if recovered:
        issues = state.get("issues")
        if not isinstance(issues, dict) or kind not in issues:
            return
        rec = issues[kind]
        if rec.get("recoveredAt") is not None:
            return
        rec["recoveredAt"] = format_utc(now)
    else:
        rec, _ = ensure_issue_record(state, kind, now, simulate, record=record)

    needs_marker = rec.get("number") is None and not rec.get("pending")
    if kind in ACCOUNT_ISSUE_KINDS:
        body = format_account_issue_body(
            now=now,
            simulate=simulate,
            event_summary=event_summary,
            auto_action=auto_action,
            marker=rec["marker"] if needs_marker else None,
            record=record,
        )
    else:
        body = format_issue_body(
            now=now,
            simulate=simulate,
            event_summary=event_summary,
            auto_action=auto_action,
            vm_status=context.get("vm_status"),
            last_start_at=context.get("last_start_at"),
            audit_ops=context.get("audit_ops"),
            audit_error=context.get("audit_error"),
            metrics=context.get("metrics") or {},
            marker=rec["marker"] if needs_marker else None,
            record=record,
        )
    rec.setdefault("pending", []).append(body)


def needs_daily_update(
    state: dict[str, Any],
    kind: str,
    now: datetime,
    active: bool,
) -> bool:
    if not active:
        return False
    issues = state.get("issues")
    if not isinstance(issues, dict) or kind not in issues:
        return False
    rec = issues[kind]
    if rec.get("recoveredAt") is not None:
        return False
    if rec.get("pending"):
        return False
    last_posted = rec.get("lastPostedAt")
    if not last_posted:
        return False
    return now - parse_timestamp(last_posted) >= DAILY_UPDATE_INTERVAL


def _checked_issue_number(value: Any) -> int:
    if type(value) is not int or value < 1:
        raise ValueError("issue.number")
    return value


def ensure_issue_created(
    *,
    kind: str,
    rec: dict[str, Any],
    simulate: bool,
    api: Any,
    token: str | None,
    now: datetime,
    save_state: Any,
    past_deadline: Any,
    on_error: Any,
    record: bool = False,
    timeout: int | float | None = None,
    retry: bool = True,
) -> tuple[bool, bool]:
    """未作成の Issue を 1 件だけ作成する（二重作成を防ぐ）。

    戻り値: (作成済みまたは作成できたか, 呼び出し側で後続処理を打ち切るべきか)
    """
    if rec.get("number") is not None:
        return True, False
    pending = rec.get("pending")
    if not isinstance(pending, list) or not pending:
        return False, False
    if past_deadline():
        on_error("github_deadline")
        return False, True
    if not token:
        on_error("github_token_missing")
        return False, True

    marker = rec["marker"]
    marker_tag = marker_comment(marker)
    previously_attempted = bool(rec.get("createAttempted"))
    if not previously_attempted:
        rec["createAttempted"] = True
        if not save_state():
            # 作成前の状態保存に失敗したら、二重作成を防ぐため作成しない。
            rec.pop("createAttempted", None)
            return False, True

    found_number = None
    if previously_attempted:
        if past_deadline():
            on_error("github_deadline")
            return False, True
        try:
            if timeout is None:
                found_number = api.find_issue(token, marker_tag)
            else:
                found_number = api.find_issue(
                    token, marker_tag, timeout=timeout, retry=retry
                )
            if found_number is not None:
                found_number = _checked_issue_number(found_number)
        except Exception as exc:
            on_error("github_find_issue", exc)
            return False, False

    if found_number is not None:
        rec["number"] = found_number
        rec.pop("createAttempted", None)
        if pending and marker_tag in pending[0]:
            pending.pop(0)
        rec["lastPostedAt"] = format_utc(now)
        save_state()
        return True, False

    if past_deadline():
        on_error("github_deadline")
        return False, True
    first_body = pending[0]
    if marker_tag not in first_body:
        first_body = f"{first_body}\n\n{marker_tag}"
    title = issue_title(
        kind,
        simulate,
        title_kind=rec.get("titleKind"),
        is_test=bool(rec.get("isTest")),
        record=record,
    )
    try:
        if timeout is None:
            created = api.create_issue(token, title, first_body)
        else:
            created = api.create_issue(token, title, first_body, timeout=timeout)
        created_number = _checked_issue_number(created["number"])
    except Exception as exc:
        on_error("github_create_issue", exc)
        return False, False
    rec["number"] = created_number
    rec.pop("createAttempted", None)
    pending.pop(0)
    rec["lastPostedAt"] = format_utc(now)
    save_state()
    return True, False


def sync_issues(
    *,
    state: dict[str, Any],
    simulate: bool,
    api: Any,
    token: str | None,
    now: datetime,
    save_state: Any,
    past_deadline: Any,
    on_error: Any,
    record: bool = False,
) -> None:
    """pending にある Issue の作成・追記・クローズを GitHub へ反映する。"""
    issues = state.get("issues")
    if not isinstance(issues, dict):
        return

    ordered_kinds = [k for k in STATIC_ISSUE_KINDS if k in issues]
    ordered_kinds.extend(k for k in issues if k not in STATIC_ISSUE_KINDS)

    for kind in ordered_kinds:
        rec = issues.get(kind)
        if not isinstance(rec, dict):
            continue
        pending = rec.get("pending")
        has_pending = isinstance(pending, list) and bool(pending)
        close_pending = bool(rec.get("closePending"))
        if not has_pending and not close_pending:
            continue

        if past_deadline():
            on_error("github_deadline")
            return
        if not token:
            on_error("github_token_missing")
            return

        if rec.get("number") is None and has_pending:
            ok, should_stop = ensure_issue_created(
                kind=kind,
                rec=rec,
                simulate=simulate,
                api=api,
                token=token,
                now=now,
                save_state=save_state,
                past_deadline=past_deadline,
                on_error=on_error,
                record=record,
            )
            if not ok:
                if should_stop:
                    return
                continue

        while isinstance(pending, list) and pending and rec.get("number") is not None:
            if past_deadline():
                on_error("github_deadline")
                return
            try:
                api.create_comment(token, int(rec["number"]), pending[0])
            except Exception as exc:
                on_error("github_create_comment", exc)
                break
            pending.pop(0)
            rec["lastPostedAt"] = format_utc(now)
            save_state()

        if (
            rec.get("closePending")
            and rec.get("number") is not None
            and (not isinstance(pending, list) or not pending)
        ):
            if past_deadline():
                on_error("github_deadline")
                return
            try:
                api.close_issue(token, int(rec["number"]))
            except Exception as exc:
                on_error("github_close_issue", exc)
                continue
            rec.pop("closePending", None)
            rec["closedAt"] = format_utc(now)
            save_state()
