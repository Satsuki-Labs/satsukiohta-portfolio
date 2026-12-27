"""見覚えのない変更・ログインの通知、返事待ち、自動停止、ops-button リクエスト数監視。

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
    run_account_detect,
)
from issues import (
    JST,
    STOPPED_STATUSES,
    append_history,
    format_jst,
    format_utc,
    marker_comment,
    needs_new_issue,
    parse_timestamp,
    sanitize_vm_status,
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
STOP_VERIFY_LIMIT = timedelta(minutes=4)
BUTTON_STOP_GRACE = timedelta(minutes=30)
ALERT_RETENTION = timedelta(days=7)
WOULD_STOP_RETENTION = timedelta(days=60)
BUTTON_FLOOD_THRESHOLD = 600
MAX_DESCRIPTION_CHARS = 120
MAX_DETAILS_BLOCK_CHARS = 1500

STOPPING_STATUSES = frozenset({"STOPPING", "PENDING_STOP", "SUSPENDING"})
VM_CATEGORIES = frozenset({1, 2, 3, 4})
ACCOUNT_CATEGORIES = frozenset({5, 6, 7, 8, 9})
ALL_CATEGORIES = VM_CATEGORIES | ACCOUNT_CATEGORIES

FINISHED_ALERT_STAGES = frozenset({
    "acked",
    "stopped",
    "vm_changed",
    "would_stop",
    "notified_only",
})
VALID_ALERT_STAGES = (
    frozenset({"pending_first", "waiting_second", "waiting_stop", "stopping"})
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

ACTION_STOP_VM = "ops_stop_vm"
ACTION_OWN_ACTION = "ops_own_action"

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


def validate_button_state(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("button_state")
    acks = data.get("acks")
    if acks is not None:
        if not isinstance(acks, dict):
            raise ValueError("button_state.acks")
        for key, val in acks.items():
            if not isinstance(key, str) or not isinstance(val, str):
                raise ValueError("button_state.acks.item")
            parse_timestamp(val)
    stops = data.get("stops")
    if stops is not None:
        if not isinstance(stops, list):
            raise ValueError("button_state.stops")
        for item in stops:
            if not isinstance(item, dict):
                raise ValueError("button_state.stops.item")
            if not isinstance(item.get("at"), str) or not isinstance(item.get("alertId"), str):
                raise ValueError("button_state.stops.fields")
            if item.get("result") not in ("pending", "accepted", "failed", "simulated"):
                raise ValueError("button_state.stops.result")
            parse_timestamp(item["at"])
    seen = data.get("seen")
    if seen is not None:
        if not isinstance(seen, dict):
            raise ValueError("button_state.seen")
        for key, val in seen.items():
            if not isinstance(key, str) or not isinstance(val, str):
                raise ValueError("button_state.seen.item")
            parse_timestamp(val)
    return {
        "acks": dict(acks) if acks is not None else {},
        "stops": [dict(item) for item in stops] if stops is not None else [],
        "seen": dict(seen) if seen is not None else {},
    }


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
            for ts_key in ("firstNotifiedAt", "secondNotifiedAt", "stopRequestedAt", "ackedAt", "stoppedAt"):
                if rec.get(ts_key) is not None:
                    parse_timestamp(rec[ts_key])
            test_src = rec.get("testSource")
            if test_src is not None and test_src != "test_alert":
                raise ValueError("alerts.testSource")

    if "buttonFailures" in data and data["buttonFailures"] is not None:
        bf = data["buttonFailures"]
        if not isinstance(bf, dict):
            raise ValueError("buttonFailures")
        if type(bf.get("count")) is not int or bf["count"] < 1:
            raise ValueError("buttonFailures.count")
        if bf.get("notifiedAt") is not None:
            parse_timestamp(bf["notifiedAt"])
        if bf.get("reason") not in ("状態を読めない", "応答がない"):
            raise ValueError("buttonFailures.reason")

    if "buttonStop" in data and data["buttonStop"] is not None:
        bs = data["buttonStop"]
        if not isinstance(bs, dict):
            raise ValueError("buttonStop")
        parse_timestamp(bs["at"])
        if not isinstance(bs.get("alertId"), str) or not bs["alertId"]:
            raise ValueError("buttonStop.alertId")
        if bs.get("status") not in ("tracking", "stopped"):
            raise ValueError("buttonStop.status")
        for flag in ("notStoppedNotified", "stoppedNotified"):
            if not isinstance(bs.get(flag), bool):
                raise ValueError(f"buttonStop.{flag}")

    if "wouldStop" in data and data["wouldStop"] is not None:
        ws = data["wouldStop"]
        if not isinstance(ws, list) or not all(isinstance(t, str) for t in ws):
            raise ValueError("wouldStop")
        for t in ws:
            parse_timestamp(t)

    if "buttonFlood" in data and data["buttonFlood"] is not None:
        fl = data["buttonFlood"]
        if not isinstance(fl, dict):
            raise ValueError("buttonFlood")
        parse_timestamp(fl["detectedAt"])
        if fl.get("notifiedAt") is not None:
            parse_timestamp(fl["notifiedAt"])
        if type(fl.get("count")) is not int or fl["count"] < 0:
            raise ValueError("buttonFlood.count")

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


def own_action_button(alert_id: str) -> dict[str, Any]:
    return {
        "type": "button",
        "action_id": ACTION_OWN_ACTION,
        "value": alert_id,
        "text": {"type": "plain_text", "text": "自分の操作"},
        "confirm": {
            "title": {"type": "plain_text", "text": "自分の操作として記録しますか？"},
            "text": {
                "type": "plain_text",
                "text": (
                    "この通知を自分の操作として記録し、自動停止を中止します"
                    "（対象 Issue は次の確認で閉じられ、週次レポートにも記録されます）。"
                    "見覚えがない操作が 1 件でもあれば、キャンセルして内容を確認してください。"
                ),
            },
            "confirm": {"type": "plain_text", "text": "自分の操作として記録"},
            "deny": {"type": "plain_text", "text": "キャンセル"},
        },
    }


def stop_vm_button(alert_id: str) -> dict[str, Any]:
    return {
        "type": "button",
        "action_id": ACTION_STOP_VM,
        "value": alert_id,
        "style": "danger",
        "text": {"type": "plain_text", "text": "VM を停止"},
        "confirm": {
            "title": {"type": "plain_text", "text": "prod の VM を停止しますか？"},
            "text": {
                "type": "plain_text",
                "text": (
                    "prod の VM の停止を要求します。サイトは表示されなくなりますが、ディスクのデータは残ります。"
                    "侵入の疑いで止めた場合は起動せず、原因を確認してください"
                    "（誤って押したか誤検知とわかったときだけ Google Cloud のコンソールから起動できます）。"
                ),
            },
            "confirm": {"type": "plain_text", "text": "VM を停止する"},
            "deny": {"type": "plain_text", "text": "キャンセル"},
            "style": "danger",
        },
    }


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
    alert_id: str,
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
    issue_text = issue_url if issue_url else "未作成（この通知の後に作る）"

    if has_vm:
        stop_at_jst = format_jst(now + timedelta(minutes=10))
        if will_auto_stop:
            auto_sentence = (
                f"まだ VM は停止していません。{stop_at_jst} ごろまでに「自分の操作」が押されなければ、"
                "prod の VM を自動で停止します。"
            )
            auto_memo = f"通知のみ（返事がなければ {stop_at_jst} ごろに自動停止）"
        elif stop_eligible:
            auto_sentence = "自動停止は無効のため、返事がなくても prod の VM は自動では停止しません。"
            auto_memo = "通知のみ（自動停止は無効）"
        else:
            auto_sentence = "自動停止の対象外のため、返事がなくても prod の VM は自動では停止しません。"
            auto_memo = "通知のみ（自動停止の対象外）"

        main_text = f"""<!channel> 🚨 *[ops-watch] prod の VM で見覚えのない変更・ログインを検知しました*

prod の VM で、見覚えのない変更またはログインを検知しました（下の検知内容を確認してください）。{auto_sentence}
急ぎで確認してください。自分の操作なら「自分の操作」、違うか判断できなければ「VM を停止」を押してください。

```
日時: {format_jst(now)}
対象: {cfg.prod} / {cfg.zone} / {cfg.name}
状態: {category_text}（検知: {format_jst(detected_at)}）
行ったこと: {auto_memo}
Issue: {issue_text}
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project {cfg.admin} --freshness=1d
```"""
        buttons = [own_action_button(alert_id), stop_vm_button(alert_id)]
    else:
        links_parts: list[str] = []
        seen_links: set[tuple[int, str]] = set()
        for cat, url in service_links or []:
            if cat in SERVICE_NAMES and is_valid_https_url(url) and (cat, url) not in seen_links:
                seen_links.add((cat, url))
                label = SERVICE_CONSOLE_LINK_LABELS.get(cat, SERVICE_NAMES[cat])
                links_parts.append(f"<{url}|{label}>")
        links_text = "、".join(links_parts) if links_parts else "各サービスの管理画面"

        main_text = f"""<!channel> 🚨 *[ops-watch] アカウントの権限・重要な設定が変更されました*

各サービスのアカウントで、権限や重要な設定の変更を検知しました（下の検知内容を確認してください）。自動停止は行っていません（prod の VM を止めても防げないため）。
急ぎで確認してください。自分の操作なら「自分の操作」を押し、違えば、次の画面で、見覚えのないセッションをログアウトするか、端末を削除してください：{links_text}

```
日時: {format_jst(now)}
対象: {category_text}
状態: 権限・設定の変更を検知（検知: {format_jst(detected_at)}）
行ったこと: 通知のみ（自動停止の対象外）
Issue: {issue_text}
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project {cfg.admin} --freshness=1d
```"""
        buttons = [own_action_button(alert_id)]

    wrapped = apply_alert_test_wrapper(
        main_text,
        simulate=cfg.simulate,
        is_test_alert=is_test_alert,
        will_auto_stop=will_auto_stop,
    )
    blocks: list[dict[str, Any]] = [
        {"type": "section", "text": {"type": "mrkdwn", "text": wrapped}},
        {"type": "section", "text": {"type": "mrkdwn", "text": details_text, "verbatim": True}},
        {"type": "actions", "elements": buttons},
    ]
    return wrapped.split("\n", 1)[0], blocks


def format_intrusion_second_slack(
    cfg: Any,
    *,
    alert_id: str,
    first_notified_at: datetime,
    will_auto_stop: bool,
    is_test_alert: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
    first_jst = format_jst(first_notified_at)
    if will_auto_stop:
        stop_at_jst = format_jst(first_notified_at + timedelta(minutes=10))
        second_sentence = (
            f"{stop_at_jst} ごろまでに「自分の操作」が押されなければ、prod の VM を自動で停止します。"
        )
    else:
        second_sentence = "自動停止は無効のため、返事がなくても prod の VM は自動では停止しません。"

    main_text = f"""<!channel> 🚨 *[ops-watch] 【再通知】見覚えのない変更・ログインへの返事がありません*

{first_jst} の通知から約 5 分経過しましたが、返事がありません。{second_sentence}
急ぎで確認し、「自分の操作」または「VM を停止」を押してください。"""

    wrapped = apply_alert_test_wrapper(
        main_text,
        simulate=cfg.simulate,
        is_test_alert=is_test_alert,
        will_auto_stop=will_auto_stop,
    )
    blocks: list[dict[str, Any]] = [
        {"type": "section", "text": {"type": "mrkdwn", "text": wrapped}},
        {"type": "actions", "elements": [own_action_button(alert_id), stop_vm_button(alert_id)]},
    ]
    return wrapped.split("\n", 1)[0], blocks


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
    issue_text = issue_url if issue_url else "未作成（この通知の後に作る）"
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
    source: str,
    issue_url: str | None = None,
    is_test_alert: bool = False,
    will_auto_stop: bool = True,
) -> str:
    safe_status = sanitize_vm_status(vm_status)
    req_jst = format_jst(stop_requested_at)
    c_url = console_url(cfg)
    if source == "auto":
        retry_sentence = "止まるまで 5 分ごとに停止の要求を続けます。"
        first_action = f"<{c_url}|Google Cloud のコンソール> から手動で prod の VM を停止してください。"
        stop_source = "自動停止"
        retry_memo = "5 分ごとに停止要求を継続中"
    else:
        retry_sentence = "自動での再試行は行っていません。"
        first_action = (
            f"「VM を停止」ボタンをもう一度押すか、<{c_url}|Google Cloud のコンソール> から手動で停止してください。"
        )
        stop_source = "Slack ボタン"
        retry_memo = "自動再試行なし（通知のみ）"

    issue_text = issue_url if issue_url is not None else "未作成（この通知の後に作る）"
    text = f"""<!channel> 🚨 *[ops-watch] 停止を要求しましたが、prod の VM が止まっていません*

{req_jst} に停止を要求してから 4 分以上経過しましたが、prod の VM が停止していません（現在の状態: `{safe_status}`）。{retry_sentence}
急ぎで対応してください。{first_action}その後、Claude のスレッドに「この通知を調べて」と書いてこの通知を貼ってください。

```
日時: {format_jst(now)}
対象: {cfg.prod} / {cfg.zone} / {cfg.name}
状態: 停止要求から 4 分以上経過後も未停止（要求: {req_jst} / VM: {safe_status} / 契機: {stop_source}）
行ったこと: {retry_memo}
Issue: {issue_text}
ログ確認: gcloud logging read 'resource.labels.service_name="ops-watch"' --project {cfg.admin} --freshness=1d
```"""
    return apply_alert_test_wrapper(
        text,
        simulate=cfg.simulate,
        is_test_alert=is_test_alert,
        will_auto_stop=will_auto_stop,
    )


def format_button_unhealthy_slack(
    cfg: Any,
    *,
    now: datetime,
    first_notified_at: datetime,
    reason: str,
    issue_url: str | None = None,
    is_test_alert: bool = False,
    will_auto_stop: bool = False,
) -> str:
    first_jst = format_jst(first_notified_at)
    safe_reason = reason if reason in ("状態を読めない", "応答がない") else "状態を読めない"
    issue_text = issue_url if issue_url else "未作成（この通知の後に作る）"
    if will_auto_stop:
        sentence = "返事を受け取れないため、ボタンが使えるようになるまで prod の VM は自動では停止しません。"
        memo = "通知のみ（ボタンが使えるようになるまで自動では停止しない）"
    else:
        sentence = "自動停止は無効のため、prod の VM は自動では停止しません。"
        memo = "通知のみ（自動停止は無効）"
    text = f"""<!channel> 🚨 *[ops-watch] 返事待ちの通知がありますが、停止ボタンを使えません*

返事待ちの通知（{first_jst}）がありますが、`ops-button` の動作を 2 回続けて確認できませんでした。{sentence}
急ぎで確認してください。自分の操作でなければ、<{console_url(cfg)}|Google Cloud のコンソール> から手動で prod の VM を停止してください。その後、Claude のスレッドに「この通知を調べて」と書いてこの通知を貼ってください。

```
日時: {format_jst(now)}
対象: {cfg.prod} / {cfg.zone} / {cfg.name}（ops-button）
状態: 返事待ちの通知あり、ops-button を 2 回続けて確認できず（{safe_reason}）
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
    source: str,
    is_test_alert: bool = False,
    will_auto_stop: bool = True,
) -> str:
    safe_status = sanitize_vm_status(vm_status)
    c_url = console_url(cfg)
    if source == "button":
        text = (
            "🚨 *[ops-watch] prod の VM の停止を確認しました（ボタン操作）*\n"
            f"{format_jst(now)} 時点で状態は `{safe_status}` です。"
            "侵入の疑いで止めた場合は起動せず、Claude と残りの手順を進めてください"
            f"（誤って押したか誤検知とわかったときだけ <{c_url}|Google Cloud のコンソール> から起動できます）。"
        )
    else:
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


def format_button_flood_slack(
    cfg: Any,
    *,
    now: datetime,
    count: int,
    issue_url: str | None = None,
) -> str:
    issue_text = issue_url if issue_url else "未作成（この通知の後に作る）"
    text = f"""<!channel> ⚠️ *[ops-watch] ops-button へのリクエスト数が急増しています*

`ops-button` へのリクエストが直近 60 分で {count} 回に達しました（普段は 12 回ほど）。自動では何もしていません。
続くと費用が増え、`billing-guard` が prod の課金を止めるおそれがあります。今日中に対応してください。
まず、Claude のスレッドに「この通知を調べて」と書いて、この通知を貼ってください。

```
日時: {format_jst(now)}
対象: {cfg.admin} / ops-button
状態: 直近 60 分のリクエスト数が {count} 回（しきい値: 600 回 / 普段: 12 回ほど）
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
    acked_at: datetime | None = None,
    marker: str | None = None,
    record: bool = False,
) -> str:
    """見覚えのない変更・ログイン用の Issue 本文を生成する。説明や通知 ID は含めない。"""
    lines: list[str] = []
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
    if acked_at is not None:
        lines.append(f"- 返事（「自分の操作」）: {format_jst(acked_at)}")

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
    close: bool = False,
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
        acked_at=parse_timestamp(alert["ackedAt"]) if alert.get("ackedAt") else None,
        marker=rec["marker"] if needs_marker else None,
        record=record,
    )
    rec.setdefault("pending", []).append(body)
    if close:
        rec["closePending"] = True


def _issue_url_for_key(state: dict[str, Any], issue_repo: str, issue_key: str) -> str | None:
    issues = state.get("issues")
    if not isinstance(issues, dict):
        return None
    rec = issues.get(issue_key)
    if not isinstance(rec, dict):
        return None
    num = rec.get("number")
    if isinstance(num, int):
        return f"https://github.com/{issue_repo}/issues/{num}"
    return None


def get_recent_ops_stop_status(
    state: dict[str, Any],
    button_state_ok: bool,
    button_state: dict[str, Any],
    last_start: datetime | None,
    now: datetime,
) -> tuple[bool, datetime | None]:
    """VM の最終起動より後にボタン停止または自動停止要求があったかを返す。

    戻り値: (active_auto_stop, latest_stop_at)
      - active_auto_stop: 現在も自動停止の要求を継続中か（30 分を過ぎてもリセットしない）
      - latest_stop_at: 最終起動より後の最新のボタン停止（simulated 除く）または自動停止要求の時刻
    失敗したボタン停止、止まらないまま追跡を終えたボタン停止、途中でやめた自動停止は、
    要求から 30 分までだけ数える。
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
            elif alert.get("stage") != "stopped" and now - stop_req_at > BUTTON_STOP_GRACE:
                continue
            if latest_stop_at is None or stop_req_at > latest_stop_at:
                latest_stop_at = stop_req_at

    if button_state_ok:
        tracked = state.get("buttonStop")
        ended_at = (
            parse_timestamp(tracked["at"])
            if isinstance(tracked, dict) and tracked.get("endedWithoutStop")
            else None
        )
        for item in button_state.get("stops", []):
            if item.get("result") == "simulated":
                continue
            at = parse_timestamp(item["at"])
            if ended_at is not None and at <= ended_at:
                continue
            if last_start is not None and at <= last_start:
                continue
            if item.get("result") == "failed" and now - at > BUTTON_STOP_GRACE:
                continue
            if latest_stop_at is None or at > latest_stop_at:
                latest_stop_at = at

    return active_auto_stop, latest_stop_at


class AlertCoordinator:
    """Watch から呼び出され、ボタン確認・返事待ち・自動停止・検知・リクエスト数監視を行う。"""

    def __init__(self, watch: Any):
        self.watch = watch
        self.button_state_ok = False
        self.button_state: dict[str, Any] = {"acks": {}, "stops": [], "seen": {}}
        self.button_get_ok = False
        self.button_ok = False
        self.button_fail_reason = "状態を読めない"

        self._pending_alert_sends: list[dict[str, Any]] = []
        self._new_alerts_queue: list[tuple[str, dict[str, Any], str, list[tuple[int, str]], str | None]] = []
        self._pending_prod_detect_state: dict[str, Any] | None = None
        self._pending_log_loss_update: tuple[list[dict[str, Any]], bool] | None = None
        self._pending_account_result: AccountDetectRunResult | None = None
        self._clear_account_detect_state = False

    def check_button_health_and_state(self) -> None:
        w = self.watch
        if not w.cfg.button_url:
            return

        if w.past_deadline():
            w.error("button_state_deadline")
            self.button_fail_reason = "状態を読めない"
        else:
            try:
                raw = w.api.read_button_state()
                if raw is None:
                    raise FileNotFoundError("ops-button-state.json")
                self.button_state = validate_button_state(raw)
                self.button_state_ok = True
            except Exception as exc:
                w.error("read_button_state", exc)
                self.button_state_ok = False
                self.button_fail_reason = "状態を読めない"

        if w.past_deadline():
            w.error("button_health_deadline")
            if self.button_state_ok:
                self.button_fail_reason = "応答がない"
        else:
            try:
                if w.api.check_button_health(w.cfg.button_url):
                    self.button_get_ok = True
                else:
                    w.error("check_button_health")
                    if self.button_state_ok:
                        self.button_fail_reason = "応答がない"
            except Exception as exc:
                w.error("check_button_health", exc)
                if self.button_state_ok:
                    self.button_fail_reason = "応答がない"

        self.button_ok = self.button_state_ok and self.button_get_ok

    def _read_button_state_fresh(self) -> tuple[bool, dict[str, Any]]:
        w = self.watch
        if w.past_deadline():
            w.error("button_state_fresh_deadline")
            return False, {}
        try:
            raw = w.api.read_button_state()
            if raw is None:
                raise FileNotFoundError("ops-button-state.json")
            fresh = validate_button_state(raw)
            self.button_state = fresh
            self.button_state_ok = True
            return True, fresh
        except Exception as exc:
            w.error("read_button_state_fresh", exc)
            return False, {}

    def _mark_alert_acked(self, alert: dict[str, Any], ack_ts: str, now: datetime) -> None:
        if alert["stage"] not in ("stopped", "vm_changed"):
            alert["stage"] = "acked"
        alert["ackedAt"] = ack_ts
        alert.pop("pendingDetails", None)
        alert.pop("pendingServiceLinks", None)
        append_history(
            self.watch.state,
            "ack",
            now,
            cat=sorted({int(c) for c in alert["categories"]}),
        )
        queue_intrusion_issue_update(
            self.watch.state,
            alert,
            now=now,
            simulate=self.watch.cfg.simulate,
            event_summary="「自分の操作」が押されたため、Issue を閉じます。",
            close=True,
            record=self.watch.cfg.record,
        )

    def _attempt_auto_stop(self, alert_id: str, alert: dict[str, Any], *, is_retry: bool) -> None:
        w = self.watch
        now = w.now()

        # 停止の直前に必ず最新の ops-button-state.json を読み直す（実行内キャッシュは使わない）。
        fresh_ok, fresh_state = self._read_button_state_fresh()
        if not fresh_ok:
            return
        if alert_id in fresh_state["acks"]:
            self._mark_alert_acked(alert, fresh_state["acks"][alert_id], now)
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
        if not w.cfg.button_url:
            return

        now = w.now()
        self._prune_old_alerts_and_would_stop(now)

        alerts = w.state.get("alerts")
        if isinstance(alerts, dict):
            for alert_id, alert in list(alerts.items()):
                self._process_single_alert(alert_id, alert, now)

        self._update_button_failures(now)
        self._process_button_stops(now)

    def _process_single_alert(self, alert_id: str, alert: dict[str, Any], now: datetime) -> None:
        w = self.watch
        stage = alert["stage"]

        # 1. 「自分の操作」が押されていれば最優先で反映する。停止した後に押されたときも Issue を閉じる。
        if (
            self.button_state_ok
            and alert_id in self.button_state["acks"]
            and alert.get("ackedAt") is None
        ):
            self._mark_alert_acked(alert, self.button_state["acks"][alert_id], now)
            stage = alert["stage"]

        # 返事を待つ間に自動停止が無効にされたら、この通知では停止しない。
        if not w.cfg.auto_stop and stage in ("pending_first", "waiting_second", "waiting_stop"):
            alert["willAutoStop"] = False

        # 2. 1 通目の再送待ち
        if stage == "pending_first":
            self._pending_alert_sends.append({"kind": "first_retry", "alertId": alert_id})
            return

        # 3. 返事待ち（2 通目 / 自動停止）
        if stage in ("waiting_second", "waiting_stop"):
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

            if stage == "waiting_second":
                if now - first_at >= SECOND_NOTIFY_DELAY:
                    self._pending_alert_sends.append({"kind": "second", "alertId": alert_id})
                return

            # stage == "waiting_stop"
            second_at = parse_timestamp(alert["secondNotifiedAt"])
            if now - first_at < AUTO_STOP_FROM_FIRST or now - second_at < AUTO_STOP_FROM_SECOND:
                return
            if not self.button_ok or vm is None:
                return

            if not alert["willAutoStop"]:
                would_stop = w.state.setdefault("wouldStop", [])
                would_stop.append(format_utc(now))
                alert["stage"] = "would_stop"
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

            if self.button_ok and vm is not None and vm.get("status") not in STOPPING_STATUSES:
                self._attempt_auto_stop(alert_id, alert, is_retry=True)
            return

        # 5. stopped の後、停止確認の Slack 通知だけ未送信なら再送する
        if stage == "stopped" and not alert.get("stoppedNotified"):
            self._pending_alert_sends.append({"kind": "auto_stopped", "alertId": alert_id})

    def _update_button_failures(self, now: datetime) -> None:
        w = self.watch
        alerts = w.state.get("alerts")
        waiting_alerts = [
            alert
            for alert in (alerts.values() if isinstance(alerts, dict) else [])
            if isinstance(alert, dict)
            and alert.get("stopEligible")
            and alert.get("stage") in ("waiting_second", "waiting_stop")
            and alert.get("firstNotifiedAt") is not None
        ]

        if not waiting_alerts or self.button_ok:
            if "buttonFailures" in w.state:
                del w.state["buttonFailures"]
            return

        bf = w.state.get("buttonFailures")
        prev_count = bf["count"] if isinstance(bf, dict) else 0
        prev_notified = bf.get("notifiedAt") if isinstance(bf, dict) else None
        w.state["buttonFailures"] = {
            "count": prev_count + 1,
            "notifiedAt": prev_notified,
            "reason": self.button_fail_reason,
        }
        if prev_count + 1 >= 2 and prev_notified is None:
            earliest = min(
                waiting_alerts,
                key=lambda a: parse_timestamp(a["firstNotifiedAt"]),
            )
            self._pending_alert_sends.append({
                "kind": "button_unhealthy",
                "firstNotifiedAt": earliest["firstNotifiedAt"],
                "issueKey": earliest["issueKey"],
                "reason": self.button_fail_reason,
                "isTestAlert": all(a.get("testSource") == "test_alert" for a in waiting_alerts),
                "willAutoStop": any(a.get("willAutoStop") for a in waiting_alerts),
            })

    def _process_button_stops(self, now: datetime) -> None:
        w = self.watch
        if self.button_state_ok:
            real_stops = [
                item for item in self.button_state.get("stops", [])
                if item.get("result") != "simulated"
            ]
            if real_stops:
                latest = max(real_stops, key=lambda item: parse_timestamp(item["at"]))
                current = w.state.get("buttonStop")
                if current is None or parse_timestamp(latest["at"]) > parse_timestamp(current["at"]):
                    w.state["buttonStop"] = {
                        "at": latest["at"],
                        "alertId": latest["alertId"],
                        "status": "tracking",
                        "notStoppedNotified": False,
                        "stoppedNotified": False,
                    }

        bs = w.state.get("buttonStop")
        if not isinstance(bs, dict):
            return

        if bs["status"] == "stopped":
            if not bs.get("stoppedNotified"):
                self._pending_alert_sends.append({"kind": "button_stopped"})
            return

        # status == "tracking"
        stop_at = parse_timestamp(bs["at"])
        # 止まらないまま 30 分たったら終える。後の別の停止を、ボタンによる停止とみなさないため。
        if now - stop_at > BUTTON_STOP_GRACE and bs.get("notStoppedNotified"):
            bs["status"] = "stopped"
            bs["stoppedNotified"] = True
            bs["endedWithoutStop"] = True
            return

        vm, _ = w.get_vm()
        if vm is not None:
            vm_status = vm.get("status")
            last_start = w._vm_last_start(vm)
            if vm_status in STOPPED_STATUSES:
                bs["status"] = "stopped"
                bs["pendingStoppedStatus"] = sanitize_vm_status(vm_status)
                append_history(w.state, "vm_stop", now, by="button")
                self._pending_alert_sends.append({"kind": "button_stopped"})
                return
            if last_start is not None and last_start > stop_at:
                bs["status"] = "stopped"
                bs["stoppedNotified"] = True
                return

        if now - stop_at >= STOP_VERIFY_LIMIT and not bs.get("notStoppedNotified"):
            vm_status_str = sanitize_vm_status(vm.get("status") if vm else None)
            self._pending_alert_sends.append({
                "kind": "button_not_stopped",
                "vmStatus": vm_status_str,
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
            "secondNotifiedAt": None,
            "stopRequestedAt": None,
            "ackedAt": None,
            "stoppedAt": None,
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
        if not w.cfg.button_url:
            return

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

    def check_button_request_count(self) -> None:
        w = self.watch
        if not w.cfg.button_url:
            return
        if w.past_deadline():
            w.error("button_requests_deadline")
            return

        now = w.now()
        try:
            count = w.api.read_button_request_count(now - timedelta(hours=1), now)
            if type(count) is not int or count < 0:
                raise ValueError("button_request_count")
        except Exception as exc:
            w.error("read_button_requests", exc)
            return

        flood = w.state.get("buttonFlood")
        if count > BUTTON_FLOOD_THRESHOLD:
            if flood is None:
                issues = w.state.get("issues")
                existing_rec = issues.get("button_flood") if isinstance(issues, dict) else None
                within_reopen = isinstance(existing_rec, dict) and not needs_new_issue(existing_rec, now)
                w.state["buttonFlood"] = {
                    "detectedAt": format_utc(now),
                    "notifiedAt": format_utc(now) if within_reopen else None,
                    "count": count,
                }
                summary = (
                    f"ops-button へのリクエスト数が再び 600 回を超えました（直近 60 分: {count} 回）。"
                    if within_reopen
                    else f"ops-button へのリクエスト数が 600 回を超えました（直近 60 分: {count} 回）。"
                )
                w._queued_issue_events.append(("button_flood", summary, "通知のみ" if not within_reopen else "再発を記録（通知抑制）", False))
            elif flood.get("notifiedAt") is None:
                flood["count"] = count
        else:
            if flood is not None:
                del w.state["buttonFlood"]
                w._queued_issue_events.append((
                    "button_flood",
                    f"ops-button へのリクエスト数が 600 回以下に戻りました（直近 60 分: {count} 回）。",
                    "復旧を確認（通知なし）",
                    True,
                ))

    def send_notifications(self) -> None:
        w = self.watch
        if not w.cfg.button_url:
            return

        now = w.now()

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
                    if test_alert_value is not None:
                        w.state["testAlertHandled"] = test_alert_value
            if has_prod_state:
                w.state["prodDetect"] = self._pending_prod_detect_state
            if has_log_loss_update:
                self._apply_log_loss_update(now)
            if should_write_account_state and acct_res is not None and acct_res.new_state is not None:
                prev_ad = w.state.get("accountDetect")
                prev_sources = (
                    prev_ad.get("sources")
                    if isinstance(prev_ad, dict) and isinstance(prev_ad.get("sources"), dict)
                    else {}
                )
                new_sources = (
                    acct_res.new_state.get("sources")
                    if isinstance(acct_res.new_state.get("sources"), dict)
                    else {}
                )
                for src, src_st in new_sources.items():
                    prev_st = prev_sources.get(src)
                    prev_failing = isinstance(prev_st, dict) and isinstance(prev_st.get("failing"), dict)
                    cur_failing = isinstance(src_st, dict) and isinstance(src_st.get("failing"), dict)
                    if not prev_failing and cur_failing:
                        append_history(w.state, "gap_start", now, src=src)
                    elif prev_failing and not cur_failing:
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
                w.state.pop("accountDetect", None)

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

        # 2. 継続中アラート・ボタン停止の通知を送る。
        for item in self._pending_alert_sends:
            kind = item["kind"]
            if kind == "first_retry":
                self._send_first_notification(item["alertId"], now)
            elif kind == "second":
                self._send_second_notification(item["alertId"], now)
            elif kind == "stop_requested":
                self._send_stop_requested(item["alertId"], now)
            elif kind == "auto_not_stopped":
                self._send_auto_not_stopped(item["alertId"], item["vmStatus"], now)
            elif kind == "auto_stopped":
                self._send_auto_stopped(item["alertId"], now)
            elif kind == "button_unhealthy":
                self._send_button_unhealthy(item, now)
            elif kind == "button_not_stopped":
                self._send_button_not_stopped(item["vmStatus"], now)
            elif kind == "button_stopped":
                self._send_button_stopped(now)
        self._pending_alert_sends.clear()

        # 3. リクエスト数急増（buttonFlood）とログの欠け（logLoss）の通知
        flood = w.state.get("buttonFlood")
        if isinstance(flood, dict) and flood.get("notifiedAt") is None:
            text = format_button_flood_slack(
                w.cfg,
                now=now,
                count=flood["count"],
                issue_url=w._issue_url_for("button_flood"),
            )
            if w.send_slack(text, notice="button_flood"):
                flood["notifiedAt"] = format_utc(now)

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

        details_text = alert.get("pendingDetails", "")
        raw_links = alert.get("pendingServiceLinks") or []
        service_links = [(int(pair[0]), str(pair[1])) for pair in raw_links]

        first_line, blocks = format_intrusion_first_slack(
            w.cfg,
            now=now,
            alert_id=alert_id,
            categories=alert["categories"],
            detected_at=parse_timestamp(alert["detectedAt"]),
            details_text=details_text,
            stop_eligible=alert["stopEligible"],
            will_auto_stop=alert["willAutoStop"],
            is_test_alert=alert.get("testSource") == "test_alert",
            service_links=service_links,
            issue_url=_issue_url_for_key(w.state, w.cfg.issue_repo, alert["issueKey"]),
        )
        is_test_alert = alert.get("testSource") == "test_alert"
        if w.send_slack(
            first_line,
            blocks=blocks,
            notice=None if is_test_alert else "intrusion",
            categories=None if is_test_alert else sorted({int(c) for c in alert["categories"]}),
        ):
            alert["firstNotifiedAt"] = format_utc(now)
            alert["stage"] = "waiting_second" if alert["stopEligible"] else "notified_only"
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

    def _send_second_notification(self, alert_id: str, now: datetime) -> None:
        w = self.watch
        alerts = w.state.get("alerts")
        if not isinstance(alerts, dict) or alert_id not in alerts:
            return
        alert = alerts[alert_id]
        if alert.get("stage") != "waiting_second" or alert.get("firstNotifiedAt") is None:
            return

        first_line, blocks = format_intrusion_second_slack(
            w.cfg,
            alert_id=alert_id,
            first_notified_at=parse_timestamp(alert["firstNotifiedAt"]),
            will_auto_stop=alert["willAutoStop"],
            is_test_alert=alert.get("testSource") == "test_alert",
        )
        if w.send_slack(first_line, blocks=blocks):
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
            source="auto",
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
            source="auto",
            is_test_alert=alert.get("testSource") == "test_alert",
            will_auto_stop=alert["willAutoStop"],
        )
        if w.send_slack(text):
            alert["stoppedNotified"] = True
            alert.pop("pendingStoppedStatus", None)

    def _send_button_unhealthy(self, item: dict[str, Any], now: datetime) -> None:
        w = self.watch
        bf = w.state.get("buttonFailures")
        if not isinstance(bf, dict) or bf.get("notifiedAt") is not None:
            return
        text = format_button_unhealthy_slack(
            w.cfg,
            now=now,
            first_notified_at=parse_timestamp(item["firstNotifiedAt"]),
            reason=item["reason"],
            issue_url=_issue_url_for_key(w.state, w.cfg.issue_repo, item["issueKey"]),
            is_test_alert=item["isTestAlert"],
            will_auto_stop=item["willAutoStop"],
        )
        if w.send_slack(text):
            bf["notifiedAt"] = format_utc(now)

    def _send_button_not_stopped(self, vm_status: str, now: datetime) -> None:
        w = self.watch
        bs = w.state.get("buttonStop")
        if not isinstance(bs, dict) or bs.get("notStoppedNotified"):
            return
        alert_id = bs["alertId"]
        if alert_id == "pinned":
            issue_url: str | None = "なし"
            is_test_alert = False
            will_auto_stop = False
        else:
            alerts = w.state.get("alerts")
            alert = alerts.get(alert_id) if isinstance(alerts, dict) else None
            if isinstance(alert, dict):
                issue_url = _issue_url_for_key(w.state, w.cfg.issue_repo, alert["issueKey"])
                is_test_alert = alert.get("testSource") == "test_alert"
                will_auto_stop = bool(alert.get("willAutoStop"))
            else:
                issue_url = "なし"
                is_test_alert = False
                will_auto_stop = False

        text = format_stop_not_completed_slack(
            w.cfg,
            now=now,
            stop_requested_at=parse_timestamp(bs["at"]),
            vm_status=vm_status,
            source="button",
            issue_url=issue_url,
            is_test_alert=is_test_alert,
            will_auto_stop=will_auto_stop,
        )
        if w.send_slack(text):
            bs["notStoppedNotified"] = True

    def _send_button_stopped(self, now: datetime) -> None:
        w = self.watch
        bs = w.state.get("buttonStop")
        if not isinstance(bs, dict) or bs.get("stoppedNotified"):
            return
        vm_status = bs.get("pendingStoppedStatus", "TERMINATED")
        alert_id = bs.get("alertId")
        alerts = w.state.get("alerts")
        alert = alerts.get(alert_id) if isinstance(alerts, dict) and isinstance(alert_id, str) else None
        is_test_alert = isinstance(alert, dict) and alert.get("testSource") == "test_alert"
        will_auto_stop = isinstance(alert, dict) and bool(alert.get("willAutoStop"))
        text = format_vm_stopped_slack(
            w.cfg,
            now=now,
            vm_status=vm_status,
            source="button",
            is_test_alert=is_test_alert,
            will_auto_stop=will_auto_stop,
        )
        if w.send_slack(text):
            bs["stoppedNotified"] = True
            bs.pop("pendingStoppedStatus", None)
