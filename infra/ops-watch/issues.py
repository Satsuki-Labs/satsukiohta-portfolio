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
    "button_flood",
    "log_loss",
    "account_gap",
    "guard_permission",
)
ACCOUNT_ISSUE_KINDS = frozenset({"account_gap", "guard_permission"})

ISSUE_TITLES = {
    "outage": "サイトが停止しました",
    "guard_stop": "自動停止により VM が停止しました",
    "log_gap": "prod の VM から調査用のログが届かなくなりました",
    "button_flood": "ops-button へのリクエスト数の急増",
    "log_loss": "検知に使うログの一部が欠けました",
    "account_gap": "アカウントの変更を検知できていません",
    "guard_permission": "止める仕組みの権限が外されました",
    "intrusion_vm": "prod の VM で見覚えのない変更・ログインを検知",
    "intrusion_account": "アカウントの権限・重要な設定の変更を検知",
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


def issue_title(
    kind: str,
    simulate: bool,
    *,
    title_kind: str | None = None,
    is_test: bool = False,
) -> str:
    base_key = title_kind if title_kind is not None else kind
    base = ISSUE_TITLES[base_key]
    prefix = "[ops-watch / テスト]" if (simulate or is_test) else "[ops-watch]"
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
) -> str:
    lines: list[str] = []
    if simulate:
        lines.append("テスト設定（simulate）による記録です。prod の VM のリセットは行っていません。")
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
) -> str:
    """アカウント検知の障害・権限削除用 Issue 本文を生成する。"""
    lines: list[str] = []
    if simulate:
        lines.append("テスト設定（simulate）による記録です。")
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
) -> tuple[dict[str, Any], bool]:
    """問題の種類ごとの Issue 記録を取得・作成する。新規作成なら True を返す。"""
    issues = state.setdefault("issues", {})
    rec = issues.get(kind)
    if rec is not None and not needs_new_issue(rec, now):
        rec["recoveredAt"] = None
        return rec, False

    mode_part = "simulate:" if simulate else ""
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
        rec, _ = ensure_issue_record(state, kind, now, simulate)

    needs_marker = rec.get("number") is None and not rec.get("pending")
    if kind in ACCOUNT_ISSUE_KINDS:
        body = format_account_issue_body(
            now=now,
            simulate=simulate,
            event_summary=event_summary,
            auto_action=auto_action,
            marker=rec["marker"] if needs_marker else None,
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

        marker = rec["marker"]
        marker_tag = marker_comment(marker)

        if rec.get("number") is None and has_pending:
            previously_attempted = bool(rec.get("createAttempted"))
            if not previously_attempted:
                rec["createAttempted"] = True
                if not save_state():
                    # 作成前の状態保存に失敗したら、二重作成を防ぐため作成しない。
                    rec.pop("createAttempted", None)
                    return

            found_number = None
            if previously_attempted:
                if past_deadline():
                    on_error("github_deadline")
                    return
                try:
                    found_number = api.find_issue(token, marker_tag)
                except Exception as exc:
                    on_error("github_find_issue", exc)
                    continue

            if found_number is not None:
                rec["number"] = int(found_number)
                rec.pop("createAttempted", None)
                if pending and marker_tag in pending[0]:
                    pending.pop(0)
                rec["lastPostedAt"] = format_utc(now)
                save_state()
            else:
                if past_deadline():
                    on_error("github_deadline")
                    return
                first_body = pending[0]
                if marker_tag not in first_body:
                    first_body = f"{first_body}\n\n{marker_tag}"
                try:
                    created = api.create_issue(
                        token,
                        issue_title(
                            kind,
                            simulate,
                            title_kind=rec.get("titleKind"),
                            is_test=bool(rec.get("isTest")),
                        ),
                        first_body,
                    )
                except Exception as exc:
                    on_error("github_create_issue", exc)
                    continue
                rec["number"] = int(created["number"])
                rec.pop("createAttempted", None)
                pending.pop(0)
                rec["lastPostedAt"] = format_utc(now)
                save_state()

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
