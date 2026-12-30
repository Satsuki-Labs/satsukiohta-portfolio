"""見覚えのない変更・ログインの通知、Issue での返事待ち、自動停止。

標準ライブラリのみを使い、外部の呼び出しは引数で受け取る。
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
import re
import secrets
from typing import Any
import unicodedata
from urllib.parse import urlsplit

from account_detect import (
    GUARD_EFFECT_LINES,
    GUARD_NAMES,
    SERVICE_CONSOLE_LINK_LABELS,
    SOURCE_DISPLAY_NAMES,
    AccountDetectRunResult,
    failing_account_sources,
    run_account_detect,
)
from issues import (
    JST,
    STOPPED_STATUSES,
    IssueDeletedError,
    append_history,
    ensure_issue_created,
    format_jst,
    format_utc,
    marker_comment,
    needs_new_issue,
    parse_timestamp,
    sanitize_vm_status,
    validate_issue_status,
)
from prod_detect import (
    LOG_LOSS_RECOVERY_WINDOW,
    UNPARSED_KINDS,
    format_loss_summary,
    merge_loss_counts,
    run_prod_detect,
)

SECOND_NOTIFY_DELAY = timedelta(minutes=4)
AUTO_STOP_FROM_FIRST = timedelta(minutes=9)
AUTO_STOP_FROM_SECOND = timedelta(minutes=4)
ISSUE_READABLE_MIN = timedelta(minutes=4)
STOP_VERIFY_LIMIT = timedelta(minutes=4)
AUTO_STOP_GRACE = timedelta(minutes=30)
ALERT_RETENTION = timedelta(days=7)
WOULD_STOP_RETENTION = timedelta(days=60)
ALERT_GITHUB_TIMEOUT = 10
MAX_DESCRIPTION_CHARS = 120
MAX_DETAILS_BLOCK_CHARS = 1500

STOPPING_STATUSES = frozenset({"STOPPING", "PENDING_STOP", "SUSPENDING"})
VM_CATEGORIES = frozenset({1, 2, 3, 4})
ACCOUNT_CATEGORIES = frozenset({5, 6, 7, 8, 9})
ALL_CATEGORIES = VM_CATEGORIES | ACCOUNT_CATEGORIES

FINISHED_ALERT_STAGES = frozenset({
    "acked",
    "closed_review",
    "issue_deleted",
    "stopped",
    "vm_changed",
    "would_stop",
    "notified_only",
})
VALID_ALERT_STAGES = (
    frozenset({"pending_first", "waiting_link", "waiting_second", "waiting_stop", "stopping"})
    | FINISHED_ALERT_STAGES
)

CATEGORY_LABELS = {
    1: "prod の VM へのログイン",
    2: "prod の VM の権限のファイルの変更",
    3: "prod の VM のファイルの変更",
    4: "承認の記録がないデプロイ",
    5: "Google Cloud の権限・設定の変更",
    6: "Oracle の権限・設定の変更",
    7: "GitHub の権限・設定の変更",
    8: "Cloudflare の権限・設定の変更",
    9: "Tailscale の権限・設定の変更",
}

SERVICE_NAMES = {
    5: "Google Cloud",
    6: "Oracle",
    7: "GitHub",
    8: "Cloudflare",
    9: "Tailscale",
}

_ISSUE_KEY_RE = re.compile(r"^intrusion-[A-Za-z0-9_-]{8,64}$")
_ALERT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")


@dataclass(frozen=True)
class Finding:
    key: str
    category: int
    occurred_at: datetime
    description: str
    stop_eligible: bool
    service_url: str | None = None


def is_valid_https_url(url: Any) -> bool:
    if not isinstance(url, str) or not url or any(ch.isspace() for ch in url):
        return False
    parsed = urlsplit(url)
    return (
        parsed.scheme == "https"
        and bool(parsed.hostname)
        and parsed.username is None
        and parsed.password is None
    )


def validate_finding(item: Any) -> Finding:
    if not isinstance(item, Finding):
        raise ValueError("finding.type")
    if not isinstance(item.key, str) or not item.key:
        raise ValueError("finding.key")
    if type(item.category) is not int or item.category not in ALL_CATEGORIES:
        raise ValueError("finding.category")
    if not isinstance(item.occurred_at, datetime) or item.occurred_at.tzinfo is None:
        raise ValueError("finding.occurred_at")
    if not isinstance(item.description, str):
        raise ValueError("finding.description")
    if not isinstance(item.stop_eligible, bool):
        raise ValueError("finding.stop_eligible")
    if item.category in ACCOUNT_CATEGORIES:
        if item.service_url is not None and not is_valid_https_url(item.service_url):
            raise ValueError("finding.service_url")
    elif item.service_url is not None:
        raise ValueError("finding.service_url")
    return item


def console_url(cfg: Any) -> str:
    return (
        "https://console.cloud.google.com/compute/instancesDetail/"
        f"zones/{cfg.zone}/instances/{cfg.name}?project={cfg.prod}"
    )


def format_alert_categories(categories: list[int]) -> str:
    unique = sorted(c for c in set(categories) if c in CATEGORY_LABELS)
    return "、".join(CATEGORY_LABELS[c] for c in unique)


def sanitize_description(text: Any) -> str:
    raw = text if isinstance(text, str) else ""
    cleaned_chars = [
        " "
        if (ord(ch) < 0x20 or ord(ch) == 0x7F or unicodedata.category(ch).startswith("C"))
        else ch
        for ch in raw
    ]
    truncated = "".join(cleaned_chars)[:MAX_DESCRIPTION_CHARS]
    return (
        truncated.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def build_details_text(descriptions: list[str]) -> str:
    lines: list[str] = []
    total_len = 0
    total_items = len(descriptions)

    for idx, desc in enumerate(descriptions):
        item_line = f"・{sanitize_description(desc)}"
        remaining_after = total_items - (idx + 1)
        footer = f"\nほか {remaining_after} 件" if remaining_after > 0 else ""
        sep_len = 1 if lines else 0
        projected = total_len + sep_len + len(item_line) + len(footer)
        if projected > MAX_DETAILS_BLOCK_CHARS:
            remaining = total_items - idx
            lines.append(f"ほか {remaining} 件")
            break
        lines.append(item_line)
        total_len += sep_len + len(item_line)

    return "\n".join(lines)


def validate_alerts_state(data: dict[str, Any]) -> None:
    if "alerts" in data and data["alerts"] is not None:
        alerts = data["alerts"]
        if not isinstance(alerts, dict):
            raise ValueError("alerts")
        for alert_id, rec in alerts.items():
            if not isinstance(alert_id, str) or not _ALERT_ID_RE.fullmatch(alert_id):
                raise ValueError("alerts.id")
            if not isinstance(rec, dict):
                raise ValueError("alerts.rec")
            keys = rec.get("keys")
            if not isinstance(keys, list) or not all(isinstance(k, str) and k for k in keys):
                raise ValueError("alerts.keys")
            cats = rec.get("categories")
            if (
                not isinstance(cats, list)
                or not cats
                or not all(type(c) is int and c in ALL_CATEGORIES for c in cats)
            ):
                raise ValueError("alerts.categories")
            parse_timestamp(rec["occurredAt"])
            parse_timestamp(rec["detectedAt"])
            if not isinstance(rec.get("stopEligible"), bool):
                raise ValueError("alerts.stopEligible")
            if not isinstance(rec.get("willAutoStop"), bool):
                raise ValueError("alerts.willAutoStop")
            issue_key = rec.get("issueKey")
            if not isinstance(issue_key, str) or not _ISSUE_KEY_RE.fullmatch(issue_key):
                raise ValueError("alerts.issueKey")
            if rec.get("stage") not in VALID_ALERT_STAGES:
                raise ValueError("alerts.stage")
            for required_ts in ("linkSentAt", "readableSince", "closedReviewAt"):
                if required_ts not in rec:
                    raise ValueError(f"alerts.{required_ts}")
            for ts_key in (
                "firstNotifiedAt",
                "linkSentAt",
                "secondNotifiedAt",
                "stopRequestedAt",
                "ackedAt",
                "closedReviewAt",
                "stoppedAt",
                "readableSince",
            ):
                if rec.get(ts_key) is not None:
                    if not isinstance(rec[ts_key], str):
                        raise ValueError(f"alerts.{ts_key}")
                    parse_timestamp(rec[ts_key])
            if (
                "readFailures" not in rec
                or type(rec["readFailures"]) is not int
                or rec["readFailures"] < 0
            ):
                raise ValueError("alerts.readFailures")
            if (
                "readFailureNotified" not in rec
                or not isinstance(rec["readFailureNotified"], bool)
            ):
                raise ValueError("alerts.readFailureNotified")
            test_src = rec.get("testSource")
            if test_src is not None and test_src != "test_alert":
                raise ValueError("alerts.testSource")

    if "wouldStop" in data and data["wouldStop"] is not None:
        ws = data["wouldStop"]
        if not isinstance(ws, list) or not all(isinstance(t, str) for t in ws):
            raise ValueError("wouldStop")
        for t in ws:
            parse_timestamp(t)

    if "logLoss" in data and data["logLoss"] is not None:
        ll = data["logLoss"]
        if not isinstance(ll, dict):
            raise ValueError("logLoss")
        parse_timestamp(ll["detectedAt"])
        parse_timestamp(ll["lastLossAt"])
        if ll.get("notifiedAt") is not None:
            parse_timestamp(ll["notifiedAt"])
        counts = ll.get("counts")
        if not isinstance(counts, dict):
            raise ValueError("logLoss.counts")
        for key in ("lost", "dropped", "lost_dpkg_files"):
            val = counts.get(key)
            if type(val) is not int or val < 0:
                raise ValueError(f"logLoss.counts.{key}")
        ubk = counts.get("unparsed_by_kind")
        if not isinstance(ubk, dict):
            raise ValueError("logLoss.counts.unparsed_by_kind")
        for k, v in ubk.items():
            if k not in UNPARSED_KINDS or type(v) is not int or v < 0:
                raise ValueError("logLoss.counts.unparsed_by_kind.item")

    if "testAlertHandled" in data and data["testAlertHandled"] is not None:
        if not isinstance(data["testAlertHandled"], str):
            raise ValueError("testAlertHandled")


def apply_alert_test_wrapper(
    text: str,
    *,
    simulate: bool,
    is_test_alert: bool,
    will_auto_stop: bool,
) -> str:
    if not simulate and not is_test_alert:
        return text
    lines = text.split("\n")
    lines[0] = lines[0].replace("🚨 *[ops-watch]", "🧪 *[ops-watch / テスト]", 1)
    lines[0] = lines[0].replace("⚠️ *[ops-watch]", "🧪 *[ops-watch / テスト]", 1)

    if simulate:
        prefix = "テスト設定（simulate）による通知です。prod の VM の自動停止・リセットは行いません。"
    elif will_auto_stop:
        prefix = "試験用の入力（ops_test_alert）によるテスト通知です（自動停止が有効なため、実際に prod の VM を停止します）。"
    else:
        prefix = "試験用の入力（ops_test_alert）によるテスト通知です（自動停止は無効です）。"

    insert_idx = 2 if len(lines) > 1 and lines[1] == "" else 1
    lines.insert(insert_idx, prefix)
    return "\n".join(lines)


def format_intrusion_first_slack(
    cfg: Any,
    *,
    now: datetime,
    categories: list[int],
    detected_at: datetime,
    details_text: str,
    stop_eligible: bool,
    will_auto_stop: bool,
    is_test_alert: bool = False,
    service_links: list[tuple[int, str]] | None = None,
    issue_url: str | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    has_vm = any(c in VM_CATEGORIES for c in categories)
    category_text = format_alert_categories(categories)
    issue_text = issue_url if issue_url else "未作成（作成できたら、リンクを知らせる）"
    c_url = console_url(cfg)

    if has_vm:
        if issue_url:
            reply_sentence = (
                f"急ぎで確認してください。自分の操作なら、<{issue_url}|この通知の Issue> を開いて閉じてください。"
                f"違うか、わからなければ、<{c_url}|Google Cloud のコンソール> を開いて prod の VM を停止してください。"
            )
            if will_auto_stop:
                stop_at_jst = format_jst(now + timedelta(minutes=10))
                auto_sentence = (
                    f"まだ VM は停止していません。{stop_at_jst} ごろまでにこの通知の Issue が閉じられなければ、"
                    "prod の VM を自動で停止します。"
                )
                auto_memo = f"通知のみ（返事がなければ {stop_at_jst} ごろに自動停止）"
            elif stop_eligible:
                auto_sentence = "自動停止は無効のため、返事がなくても prod の VM は自動では停止しません。"
                auto_memo = "通知のみ（自動停止は無効）"
            else:
                auto_sentence = "自動停止の対象外のため、返事がなくても prod の VM は自動では停止しません。"
                auto_memo = "通知のみ（自動停止の対象外）"
        else:
            reply_sentence = (
                "急ぎで確認してください。Issue を作れなかったため、返事はまだ受け取れません"
                "（作成できたら、別の投稿でリンクを知らせます）。"
                f"自分の操作でないか、わからなければ、<{c_url}|Google Cloud のコンソール> を開いて prod の VM を停止してください。"
            )
            if will_auto_stop:
                auto_sentence = "Issue のリンクを知らせるまで、prod の VM は自動では停止しません。"
                auto_memo = "通知のみ（Issue のリンクを知らせるまで自動では停止しない）"
            elif stop_eligible:
                auto_sentence = "自動停止は無効のため、返事がなくても prod の VM は自動では停止しません。"
                auto_memo = "通知のみ（自動停止は無効）"
            else:
                auto_sentence = "自動停止の対象外のため、返事がなくても prod の VM は自動では停止しません。"
                auto_memo = "通知のみ（自動停止の対象外）"

        main_text = f"""<!channel> 🚨 *[ops-watch] prod の VM で見覚えのない変更・ログインを検知しました*

prod の VM で、見覚えのない変更またはログインを検知しました（下の検知内容を確認してください）。{auto_sentence}
{reply_sentence}

```
日時: {format_jst(now)}
対象: {cfg.prod} / {cfg.zone} / {cfg.name}
状態: {category_text}（検知: {format_jst(detected_at)}）
行ったこと: {auto_memo}
Issue: {issue_text}
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project {cfg.admin} --freshness=1d
```"""
    else:
        links_parts: list[str] = []
        seen_links: set[tuple[int, str]] = set()
        for cat, url in service_links or []:
            if cat in SERVICE_NAMES and is_valid_https_url(url) and (cat, url) not in seen_links:
                seen_links.add((cat, url))
                label = SERVICE_CONSOLE_LINK_LABELS.get(cat, SERVICE_NAMES[cat])
                links_parts.append(f"<{url}|{label}>")
        links_text = "、".join(links_parts) if links_parts else "各サービスの管理画面"

        if issue_url:
            reply_sentence = (
                f"急ぎで確認してください。自分の操作なら、<{issue_url}|この通知の Issue> を開いて閉じてください。"
                f"違えば、次の画面で、見覚えのないセッションをログアウトするか、端末を削除してください：{links_text}"
            )
        else:
            reply_sentence = (
                "急ぎで確認してください。Issue を作れなかったため、返事はまだ受け取れません"
                "（作成できたら、別の投稿でリンクを知らせます）。"
                f"自分の操作でなければ、次の画面で、見覚えのないセッションをログアウトするか、端末を削除してください：{links_text}"
            )

        main_text = f"""<!channel> 🚨 *[ops-watch] アカウントの権限・重要な設定が変更されました*

各サービスのアカウントで、権限や重要な設定の変更を検知しました（下の検知内容を確認してください）。自動停止は行っていません（prod の VM を止めても防げないため）。
{reply_sentence}

```
日時: {format_jst(now)}
対象: {category_text}
状態: 権限・設定の変更を検知（検知: {format_jst(detected_at)}）
行ったこと: 通知のみ（自動停止の対象外）
Issue: {issue_text}
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project {cfg.admin} --freshness=1d
```"""

    wrapped = apply_alert_test_wrapper(
        main_text,
        simulate=cfg.simulate,
        is_test_alert=is_test_alert,
        will_auto_stop=will_auto_stop,
    )
    blocks: list[dict[str, Any]] = [
        {"type": "section", "text": {"type": "mrkdwn", "text": wrapped}},
        {"type": "section", "text": {"type": "mrkdwn", "text": details_text, "verbatim": True}},
    ]
    return wrapped.split("\n", 1)[0], blocks


def format_intrusion_second_slack(
    cfg: Any,
    *,
    link_sent_at: datetime,
    issue_url: str,
    will_auto_stop: bool,
    is_test_alert: bool = False,
) -> str:
    link_jst = format_jst(link_sent_at)
    c_url = console_url(cfg)
    if will_auto_stop:
        stop_at_jst = format_jst(link_sent_at + timedelta(minutes=10))
        second_sentence = (
            f"{stop_at_jst} ごろまでにこの通知の Issue が閉じられなければ、prod の VM を自動で停止します。"
        )
    else:
        second_sentence = "自動停止は無効のため、返事がなくても prod の VM は自動では停止しません。"

    text = f"""<!channel> 🚨 *[ops-watch] 【再通知】見覚えのない変更・ログインへの返事がありません*

{link_jst} の通知から約 5 分経過しましたが、返事がありません。{second_sentence}
急ぎで確認してください。自分の操作なら、<{issue_url}|この通知の Issue> を開いて閉じてください。違うか、わからなければ、<{c_url}|Google Cloud のコンソール> を開いて prod の VM を停止してください。"""

    return apply_alert_test_wrapper(
        text,
        simulate=cfg.simulate,
        is_test_alert=is_test_alert,
        will_auto_stop=will_auto_stop,
    )


def format_auto_stop_requested_slack(
    cfg: Any,
    *,
    now: datetime,
    first_notified_at: datetime,
    issue_url: str | None = None,
    is_test_alert: bool = False,
    will_auto_stop: bool = True,
) -> str:
    first_jst = format_jst(first_notified_at)
    issue_text = issue_url if issue_url else "未作成（作成できたら、リンクを知らせる）"
    text = f"""<!channel> 🚨 *[ops-watch] 返事がなかったため、prod の VM の停止を要求しました*

{first_jst} の通知に返事がなかったため、prod の VM の停止を要求しました。停止できたかは約 5 分以内に投稿します（自動では起動しません）。
急ぎで対応してください。侵入の疑いがあるため起動せず、まず Claude のスレッドに「この通知を調べて」と書いてこの通知を貼り、残りの手順を進めてください（誤検知とわかったときだけ <{console_url(cfg)}|Google Cloud のコンソール> から起動できます）。

```
日時: {format_jst(now)}
対象: {cfg.prod} / {cfg.zone} / {cfg.name}
状態: 返事なしのため自動停止を要求（初回通知: {first_jst}）
行ったこと: prod の VM の停止を要求済み（約 5 分以内に停止を確認）
Issue: {issue_text}
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project {cfg.admin} --freshness=1d
```"""
    return apply_alert_test_wrapper(
        text,
        simulate=cfg.simulate,
        is_test_alert=is_test_alert,
        will_auto_stop=will_auto_stop,
    )


def format_stop_not_completed_slack(
    cfg: Any,
    *,
    now: datetime,
    stop_requested_at: datetime,
    vm_status: str,
    issue_url: str | None = None,
    is_test_alert: bool = False,
    will_auto_stop: bool = True,
) -> str:
    safe_status = sanitize_vm_status(vm_status)
    req_jst = format_jst(stop_requested_at)
    c_url = console_url(cfg)
    issue_text = issue_url if issue_url is not None else "未作成（作成できたら、リンクを知らせる）"
    text = f"""<!channel> 🚨 *[ops-watch] 停止を要求しましたが、prod の VM が止まっていません*

{req_jst} に停止を要求してから 4 分以上経過しましたが、prod の VM が停止していません（現在の状態: `{safe_status}`）。止まるまで 5 分ごとに停止の要求を続けます。
急ぎで対応してください。<{c_url}|Google Cloud のコンソール> から手動で prod の VM を停止してください。その後、Claude のスレッドに「この通知を調べて」と書いてこの通知を貼ってください。

```
日時: {format_jst(now)}
対象: {cfg.prod} / {cfg.zone} / {cfg.name}
状態: 停止要求から 4 分以上経過後も未停止（要求: {req_jst} / VM: {safe_status}）
行ったこと: 5 分ごとに停止要求を継続中
Issue: {issue_text}
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project {cfg.admin} --freshness=1d
```"""
    return apply_alert_test_wrapper(
        text,
        simulate=cfg.simulate,
        is_test_alert=is_test_alert,
        will_auto_stop=will_auto_stop,
    )


def format_issue_unreadable_slack(
    cfg: Any,
    *,
    now: datetime,
    first_notified_at: datetime,
    problem: str,
    issue_url: str | None = None,
    is_test_alert: bool = False,
    will_auto_stop: bool = False,
) -> str:
    first_jst = format_jst(first_notified_at)
    issue_text = issue_url if issue_url else "未作成（作成できたら、リンクを知らせる）"
    if problem == "deleted":
        issue_problem = "が削除されています"
    else:
        issue_problem = "を 2 回続けて確認できませんでした"

    if will_auto_stop and problem == "deleted":
        sentence = "返事を受け取れないため、prod の VM は自動では停止しません。"
        memo = "通知のみ（Issue が削除されたため自動では停止しない）"
    elif will_auto_stop:
        sentence = "返事を受け取れないため、Issue を確認できるようになるまで prod の VM は自動では停止しません。"
        memo = "通知のみ（Issue を確認できるようになるまで自動では停止しない）"
    else:
        sentence = "自動停止は無効のため、prod の VM は自動では停止しません。"
        memo = "通知のみ（自動停止は無効）"

    text = f"""<!channel> 🚨 *[ops-watch] 返事待ちの通知がありますが、Issue を確認できません*

返事待ちの通知（{first_jst}）の Issue {issue_problem}。{sentence}
急ぎで確認してください。自分の操作でなければ、<{console_url(cfg)}|Google Cloud のコンソール> から手動で prod の VM を停止してください。その後、Claude のスレッドに「この通知を調べて」と書いてこの通知を貼ってください。

```
日時: {format_jst(now)}
対象: {cfg.prod} / {cfg.zone} / {cfg.name}
状態: 返事待ちの通知あり、Issue {issue_problem}
行ったこと: {memo}
Issue: {issue_text}
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project {cfg.admin} --freshness=1d
```"""
    return apply_alert_test_wrapper(
        text,
        simulate=cfg.simulate,
        is_test_alert=is_test_alert,
        will_auto_stop=will_auto_stop,
    )


def format_vm_stopped_slack(
    cfg: Any,
    *,
    now: datetime,
    vm_status: str,
    is_test_alert: bool = False,
    will_auto_stop: bool = True,
) -> str:
    safe_status = sanitize_vm_status(vm_status)
    c_url = console_url(cfg)
    text = (
        "🚨 *[ops-watch] prod の VM の停止を確認しました（自動停止）*\n"
        f"{format_jst(now)} 時点で状態は `{safe_status}` です。"
        "原因を確認するまで起動せず、Claude と残りの手順を進めてください"
        f"（誤検知とわかったときだけ <{c_url}|Google Cloud のコンソール> から起動できます）。"
    )
    return apply_alert_test_wrapper(
        text,
        simulate=cfg.simulate,
        is_test_alert=is_test_alert,
        will_auto_stop=will_auto_stop,
    )


def format_issue_link_slack(
    cfg: Any,
    *,
    now: datetime,
    first_notified_at: datetime,
    issue_url: str,
    stop_eligible: bool,
    will_auto_stop: bool,
    is_test_alert: bool = False,
) -> str:
    first_jst = format_jst(first_notified_at)
    if will_auto_stop:
        stop_at_jst = format_jst(now + timedelta(minutes=10))
        auto_sentence = f"{stop_at_jst} ごろまでに閉じられなければ、prod の VM を自動で停止します。"
    elif stop_eligible:
        auto_sentence = "自動停止は無効のため、返事がなくても prod の VM は自動では停止しません。"
    else:
        auto_sentence = "自動停止の対象外のため、返事がなくても prod の VM は自動では停止しません。"

    text = f"""<!channel> 🚨 *[ops-watch] 返事に使う Issue を作成しました*

{first_jst} の通知の Issue を作成しました。{auto_sentence}
自分の操作のときだけ、<{issue_url}|この通知の Issue> を開いて閉じてください。違うか、わからなければ、閉じずに 1 通目の手順を進めてください。"""

    return apply_alert_test_wrapper(
        text,
        simulate=cfg.simulate,
        is_test_alert=is_test_alert,
        will_auto_stop=will_auto_stop,
    )


def format_log_loss_slack(
    cfg: Any,
    *,
    now: datetime,
    loss_summary: str,
    issue_url: str | None = None,
) -> str:
    issue_text = issue_url if issue_url else "未作成（この通知の後に作る）"
    text = f"""<!channel> ⚠️ *[ops-watch] 見覚えのない操作の検知に使うログの一部が欠けました*

prod の VM のログの一部が欠落しました（{loss_summary}）。その間のログイン、ファイルの変更、デプロイを検知できていないおそれがあります。自動では何もしていません。
今日中に対応してください。
まず、Claude のスレッドに「この通知を調べて」と書いて、この通知を貼ってください。

```
日時: {format_jst(now)}
対象: {cfg.prod} / {cfg.zone} / {cfg.name}
状態: 検知に使うログの欠落（{loss_summary}）
行ったこと: 通知のみ
Issue: {issue_text}
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project {cfg.admin} --freshness=1d
```"""
    return apply_alert_test_wrapper(
        text,
        simulate=cfg.simulate,
        is_test_alert=False,
        will_auto_stop=False,
    )


def _merge_gap_service_reasons(service_reasons: list[tuple[str, str]]) -> tuple[str, str]:
    """サービス表示名ごとに理由をまとめ、(services_text, gap_reason_text) を返す。"""
    grouped: dict[str, list[str]] = {}
    for svc_name, reason in service_reasons:
        reasons = grouped.setdefault(svc_name, [])
        if reason not in reasons:
            reasons.append(reason)
    services_text = "、".join(grouped.keys())
    if len(grouped) == 1:
        only_reasons = next(iter(grouped.values()))
        gap_reason_text = "・".join(only_reasons)
    else:
        gap_reason_text = "、".join(
            f"{svc}: {'・'.join(reasons)}" for svc, reasons in grouped.items()
        )
    return services_text, gap_reason_text


def format_account_gap_slack(
    cfg: Any,
    *,
    now: datetime,
    service_reasons: list[tuple[str, str]],
    issue_url: str | None = None,
) -> str:
    services_text, gap_reason_text = _merge_gap_service_reasons(service_reasons)
    issue_text = issue_url if issue_url else "未作成（この通知の後に作る）"
    text = f"""<!channel> ⚠️ *[ops-watch] {services_text} での権限・設定の変更を検知できていません*

{services_text} の権限や設定の変更を確かめられません（{gap_reason_text}）。その間に変更があっても、通知は届きません。自動では何もしていません。
トークンや権限を変えた覚えがなければ、アカウントを乗っ取られたおそれがあるので、急いで対応してください。覚えがあれば、今日中に対応してください。
まず、Claude のスレッドに「この通知を調べて」と書いて、この通知を貼ってください。

```
日時: {format_jst(now)}
対象: {services_text}
状態: 検知できていない（{gap_reason_text}）
行ったこと: 通知のみ
Issue: {issue_text}
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project {cfg.admin} --freshness=1d
```"""
    return apply_alert_test_wrapper(
        text,
        simulate=cfg.simulate,
        is_test_alert=False,
        will_auto_stop=False,
    )


def _order_guard_names(guard_names: list[str]) -> list[str]:
    present = set(guard_names)
    return [name for name in GUARD_NAMES if name in present]


def format_guard_permission_slack(
    cfg: Any,
    *,
    now: datetime,
    guard_names: list[str],
    removed_roles: list[str],
    detected_at: datetime,
    issue_url: str | None = None,
) -> str:
    ordered_guards = _order_guard_names(guard_names)
    guards_text = "、".join(ordered_guards)
    effects_text = "\n".join(GUARD_EFFECT_LINES[name] for name in ordered_guards)
    unique_roles = sorted(set(removed_roles), key=lambda r: (r == "カスタムロール", r))
    roles_text = "、".join(unique_roles)
    issue_text = issue_url if issue_url else "未作成（この通知の後に作る）"
    text = f"""<!channel> ⚠️ *[ops-watch] {guards_text} の権限が外されました*

費用や侵入に備えて止める仕組みから、権限が外されています。
{effects_text}
自動では何もしていません。急ぎで確認してください。自分の作業なら、権限を元に戻してください。身に覚えがなければアカウントを乗っ取られたおそれがあるので、<https://myaccount.google.com/device-activity|Google アカウント（お使いのデバイス）> で、見覚えのないデバイスからログアウトした後、Claude のスレッドに「この通知を調べて」と書いて、この通知を貼ってください。

```
日時: {format_jst(now)}
対象: {guards_text}
状態: 権限の削除（{roles_text}。検知: {format_jst(detected_at)}）
行ったこと: 通知のみ
Issue: {issue_text}
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project {cfg.admin} --freshness=1d
```"""
    return apply_alert_test_wrapper(
        text,
        simulate=cfg.simulate,
        is_test_alert=False,
        will_auto_stop=False,
    )


def format_account_token_expiry_slack(
    cfg: Any,
    *,
    now: datetime,
    token_kind: str,
    expires_at: datetime,
) -> str:
    if token_kind == "github":
        title_name = "GitHub の設定を読むトークン"
        purpose = "GitHub の設定の変更を検知するための fine-grained PAT "
        target = "ops-watch / GitHub の設定を読むトークン（設定ファイル: ops-notify.json）"
    elif token_kind == "cloudflare":
        title_name = "Cloudflare の API トークン"
        purpose = "Cloudflare の監査ログを読む API トークン"
        target = "ops-watch / Cloudflare の API トークン（設定ファイル: ops-notify.json）"
    else:
        raise ValueError(f"unknown token_kind: {token_kind}")

    expires_date = expires_at.astimezone(JST).strftime("%Y-%m-%d")
    expires_at_jst = format_jst(expires_at)
    text = f"""<!channel> ⚠️ *[ops-watch] {title_name}の期限まで 7 日を切りました（期限: {expires_date}）*

{purpose}の有効期限まで 7 日を切りました（期限: {expires_at_jst}）。自動更新は行っていません。
{expires_date} までに対応してください（期限切れ後は作り直しが必要です）。
まず、Claude のスレッドに「この通知を調べて」と書いて、この通知を貼ってください。

```
日時: {format_jst(now)}
対象: {target}
状態: 有効期限まで 7 日未満（期限: {expires_at_jst}）
行ったこと: 自動更新なし（通知のみ）
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project {cfg.admin} --freshness=1d
```"""
    if not cfg.simulate:
        return text
    lines = text.split("\n")
    lines[0] = lines[0].replace("⚠️ *[ops-watch]", "🧪 *[ops-watch / テスト]", 1)
    lines.insert(
        2,
        "テスト設定（simulate）による通知です。prod の VM のリセットは行っていません。",
    )
    return "\n".join(lines)


def _strip_mode_for_compare(data: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in data.items() if k != "mode"}


def format_intrusion_issue_body(
    *,
    now: datetime,
    simulate: bool,
    is_test_alert: bool,
    categories: list[int],
    occurred_at: datetime,
    detected_at: datetime,
    event_summary: str,
    first_notified_at: datetime | None = None,
    second_notified_at: datetime | None = None,
    stop_requested_at: datetime | None = None,
    stopped_at: datetime | None = None,
    marker: str | None = None,
    record: bool = False,
) -> str:
    """見覚えのない変更・ログイン用の Issue 本文を生成する。説明や通知 ID は含めない。"""
    lines: list[str] = []
    if marker is not None and not record:
        lines.append(
            "自分の操作なら、この Issue を閉じてください。違うか、わからなければ、閉じずに Slack の通知の手順を進めてください。"
        )
        lines.append("調査が終わって閉じるときは、閉じる理由に「not planned」を選んでください。")
        lines.append("")
    if is_test_alert:
        lines.append("試験用の入力（ops_test_alert）によるテスト記録です。")
        lines.append("")
    elif simulate:
        lines.append("テスト設定（simulate）による記録です。prod の VM の自動停止は行いません。")
        lines.append("")
    elif record:
        lines.append("記録だけの設定による記録です。Slack への通知、prod の VM のリセットと自動停止は行っていません。")
        lines.append("")

    lines.append(f"- 時刻: {format_jst(now)}")
    lines.append(f"- 種類: {format_alert_categories(categories)}")
    lines.append(f"- 起きた時刻: {format_jst(occurred_at)}")
    lines.append(f"- 検知時刻: {format_jst(detected_at)}")
    lines.append(f"- 出来事: {event_summary}")
    if first_notified_at is not None:
        lines.append(f"- 1 通目の通知: {format_jst(first_notified_at)}")
    if second_notified_at is not None:
        lines.append(f"- 2 通目の通知: {format_jst(second_notified_at)}")
    if stop_requested_at is not None:
        lines.append(f"- 停止要求: {format_jst(stop_requested_at)}")
    if stopped_at is not None:
        lines.append(f"- 停止確認: {format_jst(stopped_at)}")

    if marker is not None:
        lines.append("")
        lines.append(marker_comment(marker))

    return "\n".join(lines)


def queue_intrusion_issue_update(
    state: dict[str, Any],
    alert: dict[str, Any],
    *,
    now: datetime,
    simulate: bool,
    event_summary: str,
    record: bool = False,
) -> None:
    issue_key = alert["issueKey"]
    is_test = simulate or alert.get("testSource") == "test_alert"
    has_vm = any(c in VM_CATEGORIES for c in alert["categories"])
    title_kind = "intrusion_vm" if has_vm else "intrusion_account"

    issues = state.setdefault("issues", {})
    rec = issues.get(issue_key)
    if rec is None:
        if is_test:
            mode_part = "simulate:"
        elif record:
            mode_part = "record:"
        else:
            mode_part = ""
        rec = {
            "marker": f"ops-watch:{mode_part}{issue_key}:{format_utc(now)}",
            "number": None,
            "startedAt": format_utc(now),
            "recoveredAt": None,
            "lastPostedAt": None,
            "pending": [],
            "titleKind": title_kind,
            "isTest": is_test,
        }
        issues[issue_key] = rec

    needs_marker = rec.get("number") is None and not rec.get("pending")
    body = format_intrusion_issue_body(
        now=now,
        simulate=simulate,
        is_test_alert=alert.get("testSource") == "test_alert",
        categories=alert["categories"],
        occurred_at=parse_timestamp(alert["occurredAt"]),
        detected_at=parse_timestamp(alert["detectedAt"]),
        event_summary=event_summary,
        first_notified_at=(
            parse_timestamp(alert["firstNotifiedAt"])
            if alert.get("firstNotifiedAt")
            else None
        ),
        second_notified_at=(
            parse_timestamp(alert["secondNotifiedAt"])
            if alert.get("secondNotifiedAt")
            else None
        ),
        stop_requested_at=(
            parse_timestamp(alert["stopRequestedAt"])
            if alert.get("stopRequestedAt")
            else None
        ),
        stopped_at=(
            parse_timestamp(alert["stoppedAt"]) if alert.get("stoppedAt") else None
        ),
        marker=rec["marker"] if needs_marker else None,
        record=record,
    )
    rec.setdefault("pending", []).append(body)


def _issue_number_for_key(state: dict[str, Any], issue_key: str) -> int | None:
    issues = state.get("issues")
    if not isinstance(issues, dict):
        return None
    rec = issues.get(issue_key)
    if not isinstance(rec, dict):
        return None
    num = rec.get("number")
    if type(num) is int and num >= 1:
        return num
    return None


def _issue_url_for_key(state: dict[str, Any], issue_repo: str, issue_key: str) -> str | None:
    num = _issue_number_for_key(state, issue_key)
    if num is not None:
        return f"https://github.com/{issue_repo}/issues/{num}"
    return None


def get_recent_ops_stop_status(
    state: dict[str, Any],
    last_start: datetime | None,
    now: datetime,
) -> tuple[bool, datetime | None]:
    """VM の最終起動より後に自動停止要求があったかを返す。

    戻り値: (active_auto_stop, latest_stop_at)
      - active_auto_stop: 現在も自動停止の要求を継続中か（30 分を過ぎてもリセットしない）
      - latest_stop_at: 最終起動より後の最新の自動停止要求の時刻
    途中でやめた自動停止は、要求から 30 分までだけ数える。
    後で VM が別の理由で止まったときに、要求した停止とみなして通知を省かないため。
    """
    active_auto_stop = False
    latest_stop_at: datetime | None = None

    alerts = state.get("alerts")
    if isinstance(alerts, dict):
        for alert in alerts.values():
            if not isinstance(alert, dict):
                continue
            stop_req_raw = alert.get("stopRequestedAt")
            if not isinstance(stop_req_raw, str):
                continue
            stop_req_at = parse_timestamp(stop_req_raw)
            if last_start is not None and stop_req_at <= last_start:
                continue
            if alert.get("stage") == "stopping":
                active_auto_stop = True
            elif alert.get("stage") != "stopped" and now - stop_req_at > AUTO_STOP_GRACE:
                continue
            if latest_stop_at is None or stop_req_at > latest_stop_at:
                latest_stop_at = stop_req_at

    return active_auto_stop, latest_stop_at


class AlertCoordinator:
    """Watch から呼び出され、Issue での返事確認・返事待ち・自動停止・検知を行う。"""

    def __init__(self, watch: Any):
        self.watch = watch
        self._issue_read_ok: set[str] = set()
        self._issue_create_failed = False

        self._pending_alert_sends: list[dict[str, Any]] = []
        self._new_alerts_queue: list[tuple[str, dict[str, Any], str, list[tuple[int, str]], str | None]] = []
        self._pending_prod_detect_state: dict[str, Any] | None = None
        self._pending_log_loss_update: tuple[list[dict[str, Any]], bool] | None = None
        self._pending_account_result: AccountDetectRunResult | None = None
        self._clear_account_detect_state = False

    def _clear_pending_issue_comments(self, issue_key: str) -> None:
        issues = self.watch.state.get("issues")
        if not isinstance(issues, dict):
            return
        rec = issues.get(issue_key)
        if isinstance(rec, dict):
            rec["pending"] = []
            rec.pop("closePending", None)

    def _mark_alert_closed(self, alert: dict[str, Any], state_reason: str | None, now: datetime) -> None:
        keep_stages = ("stopped", "vm_changed", "would_stop", "notified_only")
        is_own_action = state_reason in ("completed", None)
        if is_own_action:
            alert["ackedAt"] = format_utc(now)
            if alert["stage"] not in keep_stages:
                alert["stage"] = "acked"
            if alert.get("testSource") != "test_alert":
                append_history(
                    self.watch.state,
                    "ack",
                    now,
                    cat=sorted({int(c) for c in alert["categories"]}),
                )
        else:
            alert["closedReviewAt"] = format_utc(now)
            if alert["stage"] not in keep_stages:
                alert["stage"] = "closed_review"
            if alert.get("testSource") != "test_alert":
                append_history(
                    self.watch.state,
                    "closed_review",
                    now,
                    cat=sorted({int(c) for c in alert["categories"]}),
                )
        alert.pop("pendingDetails", None)
        alert.pop("pendingServiceLinks", None)
        self._clear_pending_issue_comments(alert["issueKey"])
        self.watch.log(
            f"INFO: issue_closed reply={'own_action' if is_own_action else 'review_done'} issue={alert['issueKey']}"
        )

    def _mark_alert_issue_deleted(self, alert: dict[str, Any], now: datetime) -> None:
        alert["stage"] = "issue_deleted"
        # 読めないことを知らせた後でも、削除されたことは別に知らせる。
        alert["readFailureNotified"] = False
        if alert.get("testSource") != "test_alert":
            append_history(
                self.watch.state,
                "issue_deleted",
                now,
                cat=sorted({int(c) for c in alert["categories"]}),
            )
        alert.pop("pendingDetails", None)
        alert.pop("pendingServiceLinks", None)
        self._clear_pending_issue_comments(alert["issueKey"])

    def _record_issue_read_failure(self, alert: dict[str, Any]) -> None:
        alert["readFailures"] = int(alert.get("readFailures", 0)) + 1
        alert["readableSince"] = None

    def check_issue_replies(self) -> None:
        w = self.watch
        now = w.now()
        self._issue_read_ok.clear()
        self._prune_old_alerts_and_would_stop(now)

        alerts = w.state.get("alerts")
        if not isinstance(alerts, dict) or not alerts:
            return

        individual_alerts: list[tuple[str, dict[str, Any], int | None]] = []
        batch_alerts: list[tuple[str, dict[str, Any], int]] = []

        for alert_id, alert in list(alerts.items()):
            if not isinstance(alert, dict):
                continue
            if alert.get("ackedAt") is not None or alert.get("closedReviewAt") is not None:
                continue
            stage = alert.get("stage")
            if stage == "issue_deleted":
                continue
            issue_num = _issue_number_for_key(w.state, alert["issueKey"])
            if alert.get("stopEligible") and stage in ("waiting_second", "waiting_stop", "stopping"):
                individual_alerts.append((alert_id, alert, issue_num))
            elif issue_num is not None:
                batch_alerts.append((alert_id, alert, issue_num))

        if not individual_alerts and not batch_alerts:
            return

        notify_cfg = w.load_notify()
        token = notify_cfg["github_token"] if notify_cfg else None
        if not token:
            if not w.notify_load_failed:
                w.error("github_token_missing")
            for _, alert, _ in individual_alerts:
                self._record_issue_read_failure(alert)
            return

        abort_remaining = False
        for alert_id, alert, issue_num in individual_alerts:
            if abort_remaining:
                self._record_issue_read_failure(alert)
                continue
            if w.past_deadline():
                w.error("github_issue_deadline")
                self._record_issue_read_failure(alert)
                abort_remaining = True
                continue
            if issue_num is None:
                w.error("github_issue_number_missing")
                self._record_issue_read_failure(alert)
                continue
            try:
                raw = w.api.get_issue(token, issue_num)
                info = validate_issue_status(raw, expected_number=issue_num)
            except IssueDeletedError:
                self._mark_alert_issue_deleted(alert, now)
                continue
            except Exception as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                w.error("github_get_issue", exc)
                self._record_issue_read_failure(alert)
                if status != 404:
                    abort_remaining = True
                continue

            alert["readFailures"] = 0
            if alert.get("readableSince") is None:
                alert["readableSince"] = format_utc(now)
            self._issue_read_ok.add(alert_id)
            if info["state"] == "closed":
                self._mark_alert_closed(alert, info["state_reason"], now)

        if batch_alerts and not abort_remaining:
            if w.past_deadline():
                w.error("github_closed_issues_deadline")
                return
            since = min(parse_timestamp(a["detectedAt"]) for _, a, _ in batch_alerts)
            try:
                res = w.api.list_closed_issues(token, since)
                if not isinstance(res, tuple) or len(res) != 2:
                    raise ValueError("closed_issues_tuple")
                items, truncated = res
                if not isinstance(items, list) or not isinstance(truncated, bool):
                    raise ValueError("closed_issues_tuple")
                closed_by_num: dict[int, dict[str, Any]] = {}
                for item in items:
                    if not isinstance(item, dict):
                        raise ValueError("closed_issues_item")
                    if "pull_request" in item:
                        continue
                    info = validate_issue_status(item)
                    if info["state"] == "closed":
                        closed_by_num[info["number"]] = info
            except Exception as exc:
                w.error("github_list_closed_issues", exc)
                return
            if truncated:
                w.error("github_closed_issues_limit")
            for _, alert, issue_num in batch_alerts:
                if issue_num in closed_by_num:
                    self._mark_alert_closed(alert, closed_by_num[issue_num]["state_reason"], now)

    def _attempt_auto_stop(self, alert_id: str, alert: dict[str, Any], *, is_retry: bool) -> None:
        w = self.watch
        now = w.now()

        # 停止を要求するたびに、直前に必ず Issue を読み直す。
        if w.past_deadline():
            w.error("stop_vm_issue_deadline")
            self._record_issue_read_failure(alert)
            return
        notify_cfg = w.load_notify()
        token = notify_cfg["github_token"] if notify_cfg else None
        if not token:
            if not w.notify_load_failed:
                w.error("github_token_missing")
            self._record_issue_read_failure(alert)
            return
        issue_num = _issue_number_for_key(w.state, alert["issueKey"])
        if issue_num is None:
            w.error("github_issue_number_missing")
            self._record_issue_read_failure(alert)
            return
        try:
            raw = w.api.get_issue(token, issue_num)
            info = validate_issue_status(raw, expected_number=issue_num)
        except IssueDeletedError:
            self._mark_alert_issue_deleted(alert, now)
            return
        except Exception as exc:
            w.error("github_get_issue_fresh", exc)
            self._record_issue_read_failure(alert)
            return

        if info["state"] == "closed":
            self._mark_alert_closed(alert, info["state_reason"], now)
            return

        if w.past_deadline():
            w.error("stop_vm_deadline")
            return

        snapshot = deepcopy(w.state)
        if not is_retry:
            alert["stage"] = "stopping"
            alert["stopRequestedAt"] = format_utc(now)
            alert["stopRequestNotified"] = False
            alert["notStoppedNotified"] = False
            alert["stoppedNotified"] = False

        # 要求時刻を自分の状態に保存してから停止を要求する。保存できなければ要求しない。
        if not w.save_state():
            w.state = snapshot
            return

        try:
            w.api.stop_vm()
        except Exception as exc:
            w.error("stop_vm", exc)
            if not is_retry:
                queue_intrusion_issue_update(
                    w.state,
                    alert,
                    now=now,
                    simulate=w.cfg.simulate,
                    event_summary="返事がなかったため prod の VM の停止を要求しましたが、失敗しました。次の実行でやり直します。",
                    record=w.cfg.record,
                )
            return

        if not alert.get("stopAccepted"):
            alert["stopAccepted"] = True
            queue_intrusion_issue_update(
                w.state,
                alert,
                now=now,
                simulate=w.cfg.simulate,
                event_summary="返事がなかったため、prod の VM の停止を要求しました。",
                record=w.cfg.record,
            )
        # やり直したときは、止まっていないことの通知か、停止を確認した通知を送るので、ここでは送らない。
        if not is_retry:
            self._pending_alert_sends.append({"kind": "stop_requested", "alertId": alert_id})

    def process_ongoing(self) -> None:
        w = self.watch
        now = w.now()

        alerts = w.state.get("alerts")
        if isinstance(alerts, dict):
            for alert_id, alert in list(alerts.items()):
                self._process_single_alert(alert_id, alert, now)

        self._queue_read_failure_notifications()

    def _process_single_alert(self, alert_id: str, alert: dict[str, Any], now: datetime) -> None:
        w = self.watch
        stage = alert["stage"]

        # 返事を待つ間に自動停止が無効にされたら、この通知では停止しない。
        if not w.cfg.auto_stop and stage in (
            "pending_first",
            "waiting_link",
            "waiting_second",
            "waiting_stop",
        ):
            alert["willAutoStop"] = False

        # 1. 1 通目の再送待ち
        if stage == "pending_first":
            self._pending_alert_sends.append({"kind": "first_retry", "alertId": alert_id})
            return

        # 2. Issue のリンク通知待ち
        if stage == "waiting_link":
            if alert["stopEligible"]:
                vm, _ = w.get_vm()
                first_at = parse_timestamp(alert["firstNotifiedAt"])
                if vm is not None:
                    vm_status = vm.get("status")
                    last_start = w._vm_last_start(vm)
                    if vm_status in STOPPED_STATUSES:
                        alert["stage"] = "vm_changed"
                        queue_intrusion_issue_update(
                            w.state,
                            alert,
                            now=now,
                            simulate=w.cfg.simulate,
                            event_summary="確認時点で prod の VM が停止していたため、自動停止の待機を終了しました。",
                            record=w.cfg.record,
                        )
                        return
                    if last_start is not None and last_start > first_at:
                        alert["stage"] = "vm_changed"
                        queue_intrusion_issue_update(
                            w.state,
                            alert,
                            now=now,
                            simulate=w.cfg.simulate,
                            event_summary="初回通知より後に prod の VM が起動していたため、自動停止の待機を終了しました。",
                            record=w.cfg.record,
                        )
                        return
            self._pending_alert_sends.append({"kind": "issue_link", "alertId": alert_id})
            return

        # 3. 返事待ち（2 通目 / 自動停止）
        if stage in ("waiting_second", "waiting_stop"):
            vm, _ = w.get_vm()
            first_at = parse_timestamp(alert["firstNotifiedAt"])
            link_at = parse_timestamp(alert["linkSentAt"])
            if vm is not None:
                vm_status = vm.get("status")
                last_start = w._vm_last_start(vm)
                if vm_status in STOPPED_STATUSES:
                    alert["stage"] = "vm_changed"
                    queue_intrusion_issue_update(
                        w.state,
                        alert,
                        now=now,
                        simulate=w.cfg.simulate,
                        event_summary="確認時点で prod の VM が停止していたため、自動停止の待機を終了しました。",
                        record=w.cfg.record,
                    )
                    return
                if last_start is not None and last_start > first_at:
                    alert["stage"] = "vm_changed"
                    queue_intrusion_issue_update(
                        w.state,
                        alert,
                        now=now,
                        simulate=w.cfg.simulate,
                        event_summary="初回通知より後に prod の VM が起動していたため、自動停止の待機を終了しました。",
                        record=w.cfg.record,
                    )
                    return

            if stage == "waiting_second":
                # Issue を読めない実行では、返事がないとは言えないので送らない。
                if alert_id in self._issue_read_ok and now - link_at >= SECOND_NOTIFY_DELAY:
                    self._pending_alert_sends.append({"kind": "second", "alertId": alert_id})
                return

            # stage == "waiting_stop"
            second_at = parse_timestamp(alert["secondNotifiedAt"])
            readable_raw = alert.get("readableSince")
            if (
                now - link_at < AUTO_STOP_FROM_FIRST
                or now - second_at < AUTO_STOP_FROM_SECOND
                or readable_raw is None
                or now - parse_timestamp(readable_raw) < ISSUE_READABLE_MIN
            ):
                return
            if alert_id not in self._issue_read_ok or vm is None:
                return

            if not alert["willAutoStop"]:
                would_stop = w.state.setdefault("wouldStop", [])
                would_stop.append(format_utc(now))
                alert["stage"] = "would_stop"
                if alert.get("testSource") != "test_alert":
                    append_history(
                        w.state,
                        "would_stop",
                        now,
                        cat=sorted({int(c) for c in alert["categories"]}),
                    )
                w.log(f"INFO: would_stop issue={alert['issueKey']}")
                queue_intrusion_issue_update(
                    w.state,
                    alert,
                    now=now,
                    simulate=w.cfg.simulate,
                    event_summary="返事がありませんでした。自動停止が有効であれば、この時点で prod の VM を停止していました。",
                    record=w.cfg.record,
                )
                return

            self._attempt_auto_stop(alert_id, alert, is_retry=False)
            return

        # 4. 自動停止要求後の停止確認と再試行
        if stage == "stopping":
            vm, _ = w.get_vm()
            stop_req_at = parse_timestamp(alert["stopRequestedAt"])
            if vm is not None:
                vm_status = vm.get("status")
                last_start = w._vm_last_start(vm)
                if vm_status in STOPPED_STATUSES:
                    alert["stage"] = "stopped"
                    alert["stoppedAt"] = format_utc(now)
                    alert["pendingStoppedStatus"] = sanitize_vm_status(vm_status)
                    append_history(w.state, "vm_stop", now, by="auto")
                    queue_intrusion_issue_update(
                        w.state,
                        alert,
                        now=now,
                        simulate=w.cfg.simulate,
                        event_summary="自動停止により prod の VM が停止したことを確認しました。",
                        record=w.cfg.record,
                    )
                    self._pending_alert_sends.append({"kind": "auto_stopped", "alertId": alert_id})
                    return
                if last_start is not None and last_start > stop_req_at:
                    alert["stage"] = "vm_changed"
                    queue_intrusion_issue_update(
                        w.state,
                        alert,
                        now=now,
                        simulate=w.cfg.simulate,
                        event_summary="停止要求より後に prod の VM が起動していたため、停止確認を終了しました。",
                        record=w.cfg.record,
                    )
                    return

            if not w.cfg.auto_stop:
                alert["stage"] = "vm_changed"
                queue_intrusion_issue_update(
                    w.state,
                    alert,
                    now=now,
                    simulate=w.cfg.simulate,
                    event_summary="自動停止が無効にされたため、停止の要求をやめました。prod の VM が停止したことは確認できていません。",
                    record=w.cfg.record,
                )
                return

            if now - stop_req_at >= STOP_VERIFY_LIMIT and not alert.get("notStoppedNotified"):
                vm_status_str = sanitize_vm_status(vm.get("status") if vm else None)
                self._pending_alert_sends.append({
                    "kind": "auto_not_stopped",
                    "alertId": alert_id,
                    "vmStatus": vm_status_str,
                })

            readable_raw = alert.get("readableSince")
            if (
                alert_id in self._issue_read_ok
                and readable_raw is not None
                and now - parse_timestamp(readable_raw) >= ISSUE_READABLE_MIN
                and vm is not None
                and vm.get("status") not in STOPPING_STATUSES
            ):
                self._attempt_auto_stop(alert_id, alert, is_retry=True)
            return

        # 5. stopped の後、停止確認の Slack 通知だけ未送信なら再送する
        if stage == "stopped" and not alert.get("stoppedNotified"):
            self._pending_alert_sends.append({"kind": "auto_stopped", "alertId": alert_id})

    def _queue_read_failure_notifications(self) -> None:
        w = self.watch
        alerts = w.state.get("alerts")
        if not isinstance(alerts, dict):
            return

        unreadable: list[tuple[str, dict[str, Any]]] = []
        deleted: list[tuple[str, dict[str, Any]]] = []
        for alert_id, alert in alerts.items():
            if not isinstance(alert, dict):
                continue
            if alert.get("readFailureNotified") or alert.get("firstNotifiedAt") is None:
                continue
            stage = alert.get("stage")
            if (
                alert.get("stopEligible")
                and stage in ("waiting_second", "waiting_stop", "stopping")
                and int(alert.get("readFailures", 0)) >= 2
            ):
                unreadable.append((alert_id, alert))
            elif stage == "issue_deleted":
                deleted.append((alert_id, alert))

        for problem, group in (("unreadable", unreadable), ("deleted", deleted)):
            if not group:
                continue
            _, earliest = min(
                group,
                key=lambda pair: parse_timestamp(pair[1]["firstNotifiedAt"]),
            )
            self._pending_alert_sends.append({
                "kind": "issue_unreadable",
                "problem": problem,
                "alertIds": [aid for aid, _ in group],
                "firstNotifiedAt": earliest["firstNotifiedAt"],
                "issueKey": earliest["issueKey"],
                "isTestAlert": all(a.get("testSource") == "test_alert" for _, a in group),
                "willAutoStop": any(a.get("willAutoStop") for _, a in group),
            })

    def _prune_old_alerts_and_would_stop(self, now: datetime) -> None:
        w = self.watch
        alerts = w.state.get("alerts")
        issues = w.state.get("issues")
        if isinstance(alerts, dict):
            to_delete: list[tuple[str, str]] = []
            for alert_id, alert in alerts.items():
                if alert.get("stage") not in FINISHED_ALERT_STAGES:
                    continue
                if now - parse_timestamp(alert["detectedAt"]) <= ALERT_RETENTION:
                    continue
                issue_key = alert["issueKey"]
                issue_rec = issues.get(issue_key) if isinstance(issues, dict) else None
                if isinstance(issue_rec, dict) and (
                    issue_rec.get("pending") or issue_rec.get("closePending")
                ):
                    continue
                to_delete.append((alert_id, issue_key))
            for alert_id, issue_key in to_delete:
                del alerts[alert_id]
                if isinstance(issues, dict):
                    issues.pop(issue_key, None)

        would_stop = w.state.get("wouldStop")
        if isinstance(would_stop, list):
            kept = [t for t in would_stop if now - parse_timestamp(t) <= WOULD_STOP_RETENTION]
            if len(kept) != len(would_stop):
                w.state["wouldStop"] = kept

    def _active_dedup_keys(self, now: datetime) -> set[str]:
        keys: set[str] = set()
        alerts = self.watch.state.get("alerts")
        if not isinstance(alerts, dict):
            return keys
        for alert in alerts.values():
            if not isinstance(alert, dict):
                continue
            detected_at = parse_timestamp(alert["detectedAt"])
            if now - detected_at <= ALERT_RETENTION or alert.get("stage") not in FINISHED_ALERT_STAGES:
                keys.update(alert.get("keys", []))
        return keys

    def _queue_new_alert_from_findings(
        self,
        findings: list[Finding],
        *,
        now: datetime,
        test_source: str | None = None,
        test_alert_value: str | None = None,
    ) -> None:
        if not findings:
            return
        w = self.watch
        alert_id = secrets.token_urlsafe(24)
        issue_key = f"intrusion-{secrets.token_urlsafe(12)}"
        categories = sorted({f.category for f in findings})
        earliest_occurred = min(f.occurred_at for f in findings)
        stop_eligible = any(f.stop_eligible and f.category in VM_CATEGORIES for f in findings)
        will_auto_stop = stop_eligible and w.cfg.auto_stop and not w.cfg.simulate
        details_text = build_details_text([f.description for f in findings])
        service_links = [
            (f.category, f.service_url)
            for f in findings
            if f.category in ACCOUNT_CATEGORIES and f.service_url is not None
        ]

        record: dict[str, Any] = {
            "keys": [f.key for f in findings],
            "categories": categories,
            "occurredAt": format_utc(earliest_occurred),
            "detectedAt": format_utc(now),
            "stopEligible": stop_eligible,
            "willAutoStop": will_auto_stop,
            "issueKey": issue_key,
            "stage": "pending_first",
            "firstNotifiedAt": None,
            "linkSentAt": None,
            "secondNotifiedAt": None,
            "stopRequestedAt": None,
            "ackedAt": None,
            "closedReviewAt": None,
            "stoppedAt": None,
            "readableSince": None,
            "readFailures": 0,
            "readFailureNotified": False,
            "pendingDetails": details_text,
            "pendingServiceLinks": [[cat, url] for cat, url in service_links],
        }
        if test_source is not None:
            record["testSource"] = test_source

        self._new_alerts_queue.append((alert_id, record, details_text, service_links, test_alert_value))

    def _acked_finding_keys(self) -> set[str]:
        keys: set[str] = set()
        alerts = self.watch.state.get("alerts")
        if not isinstance(alerts, dict):
            return keys
        for alert in alerts.values():
            if isinstance(alert, dict) and alert.get("ackedAt") is not None:
                keys.update(alert.get("keys", []))
        return keys

    def _apply_log_loss_update(self, now: datetime) -> None:
        if self._pending_log_loss_update is None:
            return
        w = self.watch
        hb_losses, has_clean_hb = self._pending_log_loss_update
        if hb_losses:
            batch_counts: dict[str, Any] = {
                "lost": 0,
                "dropped": 0,
                "lost_dpkg_files": 0,
                "unparsed_by_kind": {},
            }
            for item in hb_losses:
                batch_counts = merge_loss_counts(batch_counts, item)

            loss = w.state.get("logLoss")
            if loss is None:
                issues = w.state.get("issues")
                existing_rec = issues.get("log_loss") if isinstance(issues, dict) else None
                within_reopen = isinstance(existing_rec, dict) and not needs_new_issue(existing_rec, now)
                w.state["logLoss"] = {
                    "detectedAt": format_utc(now),
                    "lastLossAt": format_utc(now),
                    "notifiedAt": format_utc(now) if within_reopen else None,
                    "counts": batch_counts,
                }
                summary_text = format_loss_summary(batch_counts)
                summary = (
                    f"検知に使うログの一部が再び欠けました（{summary_text}）。"
                    if within_reopen
                    else f"検知に使うログの一部が欠けました（{summary_text}）。"
                )
                w._queued_issue_events.append((
                    "log_loss",
                    summary,
                    "再発を記録（通知抑制）" if within_reopen else "通知のみ",
                    False,
                ))
            else:
                loss["lastLossAt"] = format_utc(now)
                if loss.get("notifiedAt") is None:
                    loss["counts"] = merge_loss_counts(loss["counts"], batch_counts)
        elif has_clean_hb:
            loss = w.state.get("logLoss")
            if isinstance(loss, dict) and loss.get("notifiedAt") is not None:
                last_loss_at = parse_timestamp(loss["lastLossAt"])
                if now - last_loss_at >= LOG_LOSS_RECOVERY_WINDOW:
                    del w.state["logLoss"]
                    w._queued_issue_events.append((
                        "log_loss",
                        "30 分間、欠落のあるハートビートがなく、正常なハートビートが届いています。",
                        "復旧を確認（通知なし）",
                        True,
                    ))

    def run_detectors(self, detectors: tuple[Any, ...]) -> None:
        w = self.watch
        now = w.now()
        dedup_keys = self._active_dedup_keys(now)
        accepted: list[Finding] = []

        for detector in detectors:
            if w.past_deadline():
                w.error("detectors_deadline")
                break
            try:
                raw_findings = detector(w.api, now)
                if raw_findings is None:
                    continue
                for item in raw_findings:
                    finding = validate_finding(item)
                    if finding.key in dedup_keys:
                        continue
                    dedup_keys.add(finding.key)
                    accepted.append(finding)
            except Exception as exc:
                w.error("detector", exc)

        if w.cfg.prod_detect:
            try:
                notify_items, new_pd_state, hb_losses, has_clean_hb = run_prod_detect(
                    w, self._acked_finding_keys()
                )
                for cls in notify_items:
                    finding = validate_finding(
                        Finding(
                            key=cls.key,
                            category=cls.category,
                            occurred_at=cls.occurred_at,
                            description=cls.description,
                            stop_eligible=cls.stop_eligible,
                        )
                    )
                    if finding.key in dedup_keys:
                        continue
                    dedup_keys.add(finding.key)
                    accepted.append(finding)
                self._pending_prod_detect_state = new_pd_state
                existing_loss = w.state.get("logLoss")
                will_recover = (
                    not hb_losses
                    and has_clean_hb
                    and isinstance(existing_loss, dict)
                    and existing_loss.get("notifiedAt") is not None
                    and now - parse_timestamp(existing_loss["lastLossAt"]) >= LOG_LOSS_RECOVERY_WINDOW
                )
                if hb_losses or will_recover:
                    self._pending_log_loss_update = (hb_losses, has_clean_hb)
            except Exception as exc:
                w.error("prod_detect", exc)

        if w.cfg.account_detect is not None and w.cfg.account_detect.services:
            try:
                acct_res = run_account_detect(w)
                for cand in acct_res.findings:
                    try:
                        finding = validate_finding(
                            Finding(
                                key=cand.key,
                                category=cand.category,
                                occurred_at=cand.occurred_at,
                                description=cand.description,
                                stop_eligible=cand.stop_eligible,
                                service_url=cand.service_url,
                            )
                        )
                    except Exception as exc:
                        w.error("account_detect_finding", exc)
                        continue
                    if finding.key in dedup_keys:
                        continue
                    dedup_keys.add(finding.key)
                    accepted.append(finding)
                self._pending_account_result = acct_res
            except Exception as exc:
                w.error("account_detect", exc)
        elif "accountDetect" in w.state:
            self._clear_account_detect_state = True

        if accepted:
            self._queue_new_alert_from_findings(accepted, now=now)

        if w.cfg.test_alert and w.state.get("testAlertHandled") != w.cfg.test_alert:
            synthetic = Finding(
                key=f"test-alert:{w.cfg.test_alert}",
                category=1,
                occurred_at=now,
                description="試験用の入力（ops_test_alert）によるテスト検知",
                stop_eligible=True,
                service_url=None,
            )
            self._queue_new_alert_from_findings(
                [synthetic],
                now=now,
                test_source="test_alert",
                test_alert_value=w.cfg.test_alert,
            )

    def _create_alert_issue(self, alert: dict[str, Any], now: datetime) -> str | None:
        w = self.watch
        issue_key = alert["issueKey"]
        existing_url = _issue_url_for_key(w.state, w.cfg.issue_repo, issue_key)
        if existing_url is not None:
            return existing_url
        if self._issue_create_failed:
            return None
        issues = w.state.get("issues")
        rec = issues.get(issue_key) if isinstance(issues, dict) else None
        if not isinstance(rec, dict):
            return None
        if w.past_deadline():
            w.error("github_deadline")
            self._issue_create_failed = True
            return None
        notify_cfg = w.load_notify()
        token = notify_cfg["github_token"] if notify_cfg else None
        if not token:
            if not w.notify_load_failed:
                w.error("github_token_missing")
            self._issue_create_failed = True
            return None
        ok, _ = ensure_issue_created(
            kind=issue_key,
            rec=rec,
            simulate=w.cfg.simulate,
            api=w.api,
            token=token,
            now=now,
            save_state=w.save_state,
            past_deadline=w.past_deadline,
            on_error=w.error,
            record=w.cfg.record,
            timeout=ALERT_GITHUB_TIMEOUT,
            retry=False,
        )
        if not ok:
            self._issue_create_failed = True
            return None
        return _issue_url_for_key(w.state, w.cfg.issue_repo, issue_key)

    def send_notifications(self) -> None:
        w = self.watch
        now = w.now()
        self._issue_create_failed = False

        # 1. 新しい通知と prodDetect / logLoss / accountDetect の状態は、1 回の書き込みでまとめて保存してから送る。
        has_new_alerts = bool(self._new_alerts_queue)
        has_prod_state = self._pending_prod_detect_state is not None
        has_log_loss_update = self._pending_log_loss_update is not None
        acct_res = self._pending_account_result
        other_state_changed = (
            _strip_mode_for_compare(w.state) != _strip_mode_for_compare(w.saved_state)
            or has_new_alerts
            or has_prod_state
            or has_log_loss_update
            or self._clear_account_detect_state
        )
        should_write_account_state = (
            acct_res is not None
            and acct_res.new_state is not None
            and (acct_res.force_save or other_state_changed)
        )

        account_state_saved = False
        if (
            has_new_alerts
            or has_prod_state
            or has_log_loss_update
            or should_write_account_state
            or self._clear_account_detect_state
        ):
            snapshot = deepcopy(w.state)
            snapshot_issue_events = list(w._queued_issue_events)
            if has_new_alerts:
                alerts = w.state.setdefault("alerts", {})
                for alert_id, record, _, _, test_alert_value in self._new_alerts_queue:
                    alerts[alert_id] = record
                    queue_intrusion_issue_update(
                        w.state,
                        record,
                        now=parse_timestamp(record["detectedAt"]),
                        simulate=w.cfg.simulate,
                        event_summary="検知しました。1 通目の通知を送信します。",
                        record=w.cfg.record,
                    )
                    if test_alert_value is not None:
                        w.state["testAlertHandled"] = test_alert_value
            if has_prod_state:
                w.state["prodDetect"] = self._pending_prod_detect_state
            if has_log_loss_update:
                self._apply_log_loss_update(now)
            if should_write_account_state and acct_res is not None and acct_res.new_state is not None:
                # 検知の対象から外したサービスも、そこで終わりにする。
                prev_failing = failing_account_sources(w.state.get("accountDetect"))
                cur_failing = failing_account_sources(acct_res.new_state)
                for src in cur_failing:
                    if src not in prev_failing:
                        append_history(w.state, "gap_start", now, src=src)
                for src in prev_failing:
                    if src not in cur_failing:
                        append_history(w.state, "gap_end", now, src=src)
                acct_res.new_state["savedAt"] = format_utc(now)
                w.state["accountDetect"] = acct_res.new_state
                if acct_res.gap_suppressed_sources:
                    sup_pairs = [
                        (
                            SOURCE_DISPLAY_NAMES[s],
                            acct_res.new_state["sources"][s]["failing"]["reason"],
                        )
                        for s in acct_res.gap_suppressed_sources
                    ]
                    sup_svcs, sup_reason = _merge_gap_service_reasons(sup_pairs)
                    w._queued_issue_events.append((
                        "account_gap",
                        f"{sup_svcs} での変更を再び検知できていません（{sup_reason}）。",
                        "再発を記録（通知抑制）",
                        False,
                    ))
                if acct_res.gap_recovered:
                    w._queued_issue_events.append((
                        "account_gap",
                        "すべての対象サービスでアカウント変更の検知が復旧しました。",
                        "復旧を確認（通知なし）",
                        True,
                    ))
                if acct_res.guard_recovered:
                    w._queued_issue_events.append((
                        "guard_permission",
                        "外されていた止める仕組みの権限がすべて元に戻り、復旧しました。",
                        "復旧を確認（通知なし）",
                        True,
                    ))
            elif self._clear_account_detect_state:
                for src in failing_account_sources(w.state.pop("accountDetect", None)):
                    append_history(w.state, "gap_end", now, src=src)

            if not w.save_state():
                w.state = snapshot
                w._queued_issue_events = snapshot_issue_events
                self._new_alerts_queue.clear()
                self._pending_prod_detect_state = None
                self._pending_log_loss_update = None
                self._pending_account_result = None
                self._clear_account_detect_state = False
            else:
                account_state_saved = should_write_account_state
                self._pending_prod_detect_state = None
                self._pending_log_loss_update = None
                self._clear_account_detect_state = False
                for alert_id, _, _, _, _ in self._new_alerts_queue:
                    self._send_first_notification(alert_id, now)
                self._new_alerts_queue.clear()
        self._pending_account_result = None

        # 2. 継続中アラートの通知を送る。
        for item in self._pending_alert_sends:
            kind = item["kind"]
            if kind == "first_retry":
                self._send_first_notification(item["alertId"], now)
            elif kind == "issue_link":
                self._send_issue_link(item["alertId"], now)
            elif kind == "second":
                self._send_second_notification(item["alertId"], now)
            elif kind == "stop_requested":
                self._send_stop_requested(item["alertId"], now)
            elif kind == "auto_not_stopped":
                self._send_auto_not_stopped(item["alertId"], item["vmStatus"], now)
            elif kind == "auto_stopped":
                self._send_auto_stopped(item["alertId"], now)
            elif kind == "issue_unreadable":
                self._send_issue_unreadable(item, now)
        self._pending_alert_sends.clear()

        # 3. ログの欠け（logLoss）の通知
        loss = w.state.get("logLoss")
        if isinstance(loss, dict) and loss.get("notifiedAt") is None:
            summary_text = format_loss_summary(loss["counts"])
            if summary_text:
                text = format_log_loss_slack(
                    w.cfg,
                    now=now,
                    loss_summary=summary_text,
                    issue_url=w._issue_url_for("log_loss"),
                )
                if w.send_slack(text, notice="log_loss"):
                    loss["notifiedAt"] = format_utc(now)

        # 4. アカウント変更検知の E 通知（検知できていない・権限が外された・トークン期限）
        if account_state_saved and acct_res is not None:
            ad_state = w.state.get("accountDetect")
            if isinstance(ad_state, dict):
                self._send_account_e_notifications(ad_state, acct_res, now)

    def _send_account_e_notifications(
        self,
        ad_state: dict[str, Any],
        acct_res: AccountDetectRunResult,
        now: datetime,
    ) -> None:
        w = self.watch
        sources = ad_state.get("sources")
        if acct_res.gap_notify_sources and isinstance(sources, dict):
            service_reasons: list[tuple[str, str]] = []
            valid_sources: list[str] = []
            for src in acct_res.gap_notify_sources:
                src_st = sources.get(src)
                if not isinstance(src_st, dict):
                    continue
                failing = src_st.get("failing")
                if not isinstance(failing, dict) or failing.get("notifiedAt") is not None:
                    continue
                service_reasons.append((SOURCE_DISPLAY_NAMES[src], failing["reason"]))
                valid_sources.append(src)
            if service_reasons:
                text = format_account_gap_slack(
                    w.cfg,
                    now=now,
                    service_reasons=service_reasons,
                    issue_url=w._issue_url_for("account_gap"),
                )
                if w.send_slack(text, notice="account_gap"):
                    now_str = format_utc(now)
                    for src in valid_sources:
                        sources[src]["failing"]["notifiedAt"] = now_str
                    svcs_text, reason_text = _merge_gap_service_reasons(service_reasons)
                    w._queued_issue_events.append((
                        "account_gap",
                        f"{svcs_text} での変更を検知できていません（{reason_text}）。",
                        "通知のみ",
                        False,
                    ))

        guard_lost = ad_state.get("guardLost")
        if acct_res.guard_notify_keys and isinstance(guard_lost, dict):
            g_names: list[str] = []
            g_roles: list[str] = []
            valid_keys: list[str] = []
            for u_key in acct_res.guard_notify_keys:
                item = guard_lost.get(u_key)
                if not isinstance(item, dict) or item.get("notifiedAt") is not None:
                    continue
                g_names.append(item["guardName"])
                g_roles.append(item["role"])
                valid_keys.append(u_key)
            if valid_keys:
                text = format_guard_permission_slack(
                    w.cfg,
                    now=now,
                    guard_names=g_names,
                    removed_roles=g_roles,
                    detected_at=now,
                    issue_url=w._issue_url_for("guard_permission"),
                )
                if w.send_slack(text, notice="guard_permission"):
                    now_str = format_utc(now)
                    for u_key in valid_keys:
                        guard_lost[u_key]["notifiedAt"] = now_str
                    ordered_guards = "、".join(_order_guard_names(g_names))
                    unique_roles = "、".join(
                        sorted(set(g_roles), key=lambda r: (r == "カスタムロール", r))
                    )
                    w._queued_issue_events.append((
                        "guard_permission",
                        f"{ordered_guards} の権限が外されました（{unique_roles}）。",
                        "通知のみ",
                        False,
                    ))

        if acct_res.token_expiry_alerts:
            tokens = ad_state.setdefault("tokens", {})
            for tok_kind, exp_dt in acct_res.token_expiry_alerts:
                text = format_account_token_expiry_slack(
                    w.cfg,
                    now=now,
                    token_kind=tok_kind,
                    expires_at=exp_dt,
                )
                if w.send_slack(text, notice="token_expiry"):
                    rec = tokens.setdefault(
                        tok_kind,
                        {"checkedAt": None, "expiryNotified": None, "expiresAt": None},
                    )
                    rec["expiryNotified"] = format_utc(exp_dt)
                    rec["checkedAt"] = format_utc(now)

    def _send_first_notification(self, alert_id: str, now: datetime) -> None:
        w = self.watch
        alerts = w.state.get("alerts")
        if not isinstance(alerts, dict) or alert_id not in alerts:
            return
        alert = alerts[alert_id]
        if alert.get("stage") != "pending_first":
            return

        issue_url = self._create_alert_issue(alert, now)

        details_text = alert.get("pendingDetails", "")
        raw_links = alert.get("pendingServiceLinks") or []
        service_links = [(int(pair[0]), str(pair[1])) for pair in raw_links]

        first_line, blocks = format_intrusion_first_slack(
            w.cfg,
            now=now,
            categories=alert["categories"],
            detected_at=parse_timestamp(alert["detectedAt"]),
            details_text=details_text,
            stop_eligible=alert["stopEligible"],
            will_auto_stop=alert["willAutoStop"],
            is_test_alert=alert.get("testSource") == "test_alert",
            service_links=service_links,
            issue_url=issue_url,
        )
        is_test_alert = alert.get("testSource") == "test_alert"
        if w.send_slack(
            first_line,
            blocks=blocks,
            notice=None if is_test_alert else "intrusion",
            categories=None if is_test_alert else sorted({int(c) for c in alert["categories"]}),
        ):
            now_str = format_utc(now)
            alert["firstNotifiedAt"] = now_str
            if issue_url is not None:
                alert["linkSentAt"] = now_str
                alert["readableSince"] = now_str
                alert["stage"] = "waiting_second" if alert["stopEligible"] else "notified_only"
            else:
                alert["stage"] = "waiting_link"
            alert.pop("pendingDetails", None)
            alert.pop("pendingServiceLinks", None)
            queue_intrusion_issue_update(
                w.state,
                alert,
                now=now,
                simulate=w.cfg.simulate,
                event_summary="1 通目の通知を送信しました。",
                record=w.cfg.record,
            )

    def _send_issue_link(self, alert_id: str, now: datetime) -> None:
        w = self.watch
        alerts = w.state.get("alerts")
        if not isinstance(alerts, dict) or alert_id not in alerts:
            return
        alert = alerts[alert_id]
        if alert.get("stage") != "waiting_link" or alert.get("firstNotifiedAt") is None:
            return

        issue_url = self._create_alert_issue(alert, now)
        if issue_url is None:
            return

        text = format_issue_link_slack(
            w.cfg,
            now=now,
            first_notified_at=parse_timestamp(alert["firstNotifiedAt"]),
            issue_url=issue_url,
            stop_eligible=alert["stopEligible"],
            will_auto_stop=alert["willAutoStop"],
            is_test_alert=alert.get("testSource") == "test_alert",
        )
        if w.send_slack(text):
            now_str = format_utc(now)
            alert["linkSentAt"] = now_str
            alert["readableSince"] = now_str
            alert["stage"] = "waiting_second" if alert["stopEligible"] else "notified_only"
            queue_intrusion_issue_update(
                w.state,
                alert,
                now=now,
                simulate=w.cfg.simulate,
                event_summary="Issue のリンクを知らせました。",
                record=w.cfg.record,
            )

    def _send_second_notification(self, alert_id: str, now: datetime) -> None:
        w = self.watch
        alerts = w.state.get("alerts")
        if not isinstance(alerts, dict) or alert_id not in alerts:
            return
        alert = alerts[alert_id]
        if alert.get("stage") != "waiting_second" or alert.get("linkSentAt") is None:
            return
        issue_url = _issue_url_for_key(w.state, w.cfg.issue_repo, alert["issueKey"])
        if issue_url is None:
            return

        text = format_intrusion_second_slack(
            w.cfg,
            link_sent_at=parse_timestamp(alert["linkSentAt"]),
            issue_url=issue_url,
            will_auto_stop=alert["willAutoStop"],
            is_test_alert=alert.get("testSource") == "test_alert",
        )
        if w.send_slack(text):
            alert["secondNotifiedAt"] = format_utc(now)
            alert["stage"] = "waiting_stop"
            queue_intrusion_issue_update(
                w.state,
                alert,
                now=now,
                simulate=w.cfg.simulate,
                event_summary="返事がないため 2 通目の通知を送信しました。",
                record=w.cfg.record,
            )

    def _send_stop_requested(self, alert_id: str, now: datetime) -> None:
        w = self.watch
        alerts = w.state.get("alerts")
        if not isinstance(alerts, dict) or alert_id not in alerts:
            return
        alert = alerts[alert_id]
        if alert.get("stopRequestNotified") or alert.get("firstNotifiedAt") is None:
            return
        text = format_auto_stop_requested_slack(
            w.cfg,
            now=now,
            first_notified_at=parse_timestamp(alert["firstNotifiedAt"]),
            issue_url=_issue_url_for_key(w.state, w.cfg.issue_repo, alert["issueKey"]),
            is_test_alert=alert.get("testSource") == "test_alert",
            will_auto_stop=alert["willAutoStop"],
        )
        if w.send_slack(text):
            alert["stopRequestNotified"] = True

    def _send_auto_not_stopped(self, alert_id: str, vm_status: str, now: datetime) -> None:
        w = self.watch
        alerts = w.state.get("alerts")
        if not isinstance(alerts, dict) or alert_id not in alerts:
            return
        alert = alerts[alert_id]
        if alert.get("notStoppedNotified") or alert.get("stopRequestedAt") is None:
            return
        text = format_stop_not_completed_slack(
            w.cfg,
            now=now,
            stop_requested_at=parse_timestamp(alert["stopRequestedAt"]),
            vm_status=vm_status,
            issue_url=_issue_url_for_key(w.state, w.cfg.issue_repo, alert["issueKey"]),
            is_test_alert=alert.get("testSource") == "test_alert",
            will_auto_stop=alert["willAutoStop"],
        )
        if w.send_slack(text):
            alert["notStoppedNotified"] = True

    def _send_auto_stopped(self, alert_id: str, now: datetime) -> None:
        w = self.watch
        alerts = w.state.get("alerts")
        if not isinstance(alerts, dict) or alert_id not in alerts:
            return
        alert = alerts[alert_id]
        if alert.get("stoppedNotified"):
            return
        vm_status = alert.get("pendingStoppedStatus", "TERMINATED")
        text = format_vm_stopped_slack(
            w.cfg,
            now=now,
            vm_status=vm_status,
            is_test_alert=alert.get("testSource") == "test_alert",
            will_auto_stop=alert["willAutoStop"],
        )
        if w.send_slack(text):
            alert["stoppedNotified"] = True
            alert.pop("pendingStoppedStatus", None)

    def _send_issue_unreadable(self, item: dict[str, Any], now: datetime) -> None:
        w = self.watch
        alerts = w.state.get("alerts")
        if not isinstance(alerts, dict):
            return
        target_ids = [
            aid
            for aid in item["alertIds"]
            if aid in alerts and not alerts[aid].get("readFailureNotified")
        ]
        if not target_ids:
            return
        text = format_issue_unreadable_slack(
            w.cfg,
            now=now,
            first_notified_at=parse_timestamp(item["firstNotifiedAt"]),
            problem=item["problem"],
            issue_url=_issue_url_for_key(w.state, w.cfg.issue_repo, item["issueKey"]),
            is_test_alert=item["isTestAlert"],
            will_auto_stop=item["willAutoStop"],
        )
        if w.send_slack(text):
            for aid in target_ids:
                alerts[aid]["readFailureNotified"] = True
