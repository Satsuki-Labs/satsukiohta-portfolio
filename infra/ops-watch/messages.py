"""ops-watch の Slack 通知文面生成と検知内容のサニタイズ。

標準ライブラリのみを使い、issues・account_detect・prod_detect だけを参照する。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
import unicodedata

from account_detect import GUARD_NAMES
from issues import (
    JST,
    STOPPED_STATUSES,
    TRANSITION_STATUSES,
    sanitize_vm_status,
)

MAX_DESCRIPTION_CHARS = 120
MAX_DETAILS_BLOCK_CHARS = 1500
LOG_GAP_WINDOW_MINUTES = 30

VM_CATEGORIES = frozenset({1, 2, 3, 4})
ACCOUNT_CATEGORIES = frozenset({5, 6, 7, 8, 9})
ALL_CATEGORIES = VM_CATEGORIES | ACCOUNT_CATEGORIES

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

GUARD_EFFECT_LINES = {
    "billing-guard": "`billing-guard`：費用が上限に達しても、prod の課金を止められないおそれ",
    "egress-guard": "`egress-guard`：送信量の上限を超えても、prod の VM を停止できないおそれ",
    "ops-watch": "`ops-watch`：サイトの障害からの復旧、見覚えのない操作の通知、答えがないときの VM の自動停止ができないおそれ",
}

SERVICE_STEPS = {
    5: (
        "<https://myaccount.google.com/device-activity|Google アカウントの「お使いのデバイス」> で、見覚えのないデバイスからログアウトする",
        "確かめた後（見覚えのないものがなくても）",
    ),
    6: (
        "<https://cloud.oracle.com/|Oracle の Domains → ユーザー> で、パスワードをリセットする",
        "パスワードをリセットした後",
    ),
    7: (
        "<https://github.com/settings/sessions|GitHub のセッション一覧> で、見覚えのないセッションをログアウトする（See more → Revoke session）",
        "確かめた後（見覚えのないものがなくても）",
    ),
    8: (
        "<https://dash.cloudflare.com/|Cloudflare の My Profile → Sessions> で、見覚えのないセッションをログアウトする（Revoke）",
        "確かめた後（見覚えのないものがなくても）",
    ),
    9: (
        "<https://console.tailscale.com/admin/machines|Tailscale の端末一覧> で、見覚えのない端末を削除する（Remove）",
        "確かめた後（見覚えのないものがなくても）",
    ),
}

_ALLOWED_ERROR_TYPES = frozenset({"タイムアウト", "接続の失敗", "レスポンス形式が不正"})


def is_http_error_type(value: str) -> bool:
    return (
        len(value) == 8
        and value.startswith("HTTP ")
        and value[5] in "12345"
        and value[6].isdigit()
        and value[7].isdigit()
    )


def sanitize_site_error_type(value: Any) -> str:
    if isinstance(value, str):
        if value in _ALLOWED_ERROR_TYPES or is_http_error_type(value):
            return value
    return "接続の失敗"


def console_url(cfg: Any) -> str:
    return (
        "https://console.cloud.google.com/compute/instancesDetail/"
        f"zones/{cfg.zone}/instances/{cfg.name}?project={cfg.prod}"
    )


def format_alert_categories(categories: list[int]) -> str:
    unique = sorted(c for c in set(categories) if c in CATEGORY_LABELS)
    return "、".join(CATEGORY_LABELS[c] for c in unique)


def format_message_time(dt: datetime, now: datetime, *, always_date: bool = False) -> str:
    """通知と同じ日なら H:MM、違う日または always_date なら M/D H:MM（日本時間）。"""
    local = dt.astimezone(JST)
    if always_date or local.date() != now.astimezone(JST).date():
        return f"{local.month}/{local.day} {local.hour}:{local.minute:02d}"
    return f"{local.hour}:{local.minute:02d}"


def _format_today(now: datetime) -> str:
    local = now.astimezone(JST)
    return f"{local.month}/{local.day}"


def _format_vm_state_text(vm_status: str) -> str:
    safe_status = sanitize_vm_status(vm_status)
    if safe_status == "RUNNING":
        return "動いている（RUNNING）"
    if safe_status in STOPPED_STATUSES:
        return f"停止している（{safe_status}）"
    if safe_status in TRANSITION_STATUSES:
        return f"起動・停止・修復の途中（{safe_status}）"
    return "取得できなかった"


def _format_bullets(items: list[str]) -> str:
    if not items:
        return "• なし"
    return "\n".join(f"• {line}" for line in items)


def _format_header_and_test_line(
    cfg: Any,
    *,
    icon: str,
    heading: str,
    mention: bool,
    is_test_alert: bool,
    will_auto_stop: bool,
) -> tuple[str, str | None]:
    prefix = "<!channel> " if mention else ""
    if cfg.simulate or is_test_alert:
        first_line = f"{prefix}🧪 *[ops-watch / テスト] {heading}*"
    else:
        first_line = f"{prefix}{icon} *[ops-watch] {heading}*"

    if cfg.simulate:
        test_line = "テスト設定（simulate）の通知。VM の自動停止・強制再起動はしない"
    elif is_test_alert and will_auto_stop:
        test_line = "試験用の入力（ops_test_alert）によるテスト通知。自動停止が有効なため、実際に VM を停止する"
    elif is_test_alert:
        test_line = "試験用の入力（ops_test_alert）によるテスト通知。自動停止は無効"
    else:
        test_line = None
    return first_line, test_line


def _format_tail_sections(
    *,
    now: datetime,
    action_note: str,
    actions: list[str],
    auto_actions: list[str],
    issue_url: str | None = None,
) -> str:
    details = [f"通知：{format_message_time(now, now, always_date=True)}"]
    if issue_url:
        details.append(f"Issue：<{issue_url}|この問題の Issue>")
    return (
        f"*対応（{action_note}）*\n"
        f"{_format_bullets(actions)}\n\n"
        "*自動の処理*\n"
        f"{_format_bullets(auto_actions)}\n\n"
        "*詳細*\n"
        f"{_format_bullets(details)}"
    )


def _build_message(
    cfg: Any,
    *,
    now: datetime,
    icon: str,
    heading: str,
    happened: list[str],
    action_note: str,
    actions: list[str],
    auto_actions: list[str],
    issue_url: str | None = None,
    mention: bool = True,
    is_test_alert: bool = False,
    will_auto_stop: bool = False,
) -> str:
    first_line, test_line = _format_header_and_test_line(
        cfg,
        icon=icon,
        heading=heading,
        mention=mention,
        is_test_alert=is_test_alert,
        will_auto_stop=will_auto_stop,
    )
    happened_lines = ([test_line] if test_line is not None else []) + happened
    tail = _format_tail_sections(
        now=now,
        action_note=action_note,
        actions=actions,
        auto_actions=auto_actions,
        issue_url=issue_url,
    )
    return f"{first_line}\n\n*起きたこと*\n{_format_bullets(happened_lines)}\n\n{tail}"


def _build_message_with_detection(
    cfg: Any,
    *,
    now: datetime,
    icon: str,
    heading: str,
    details_text: str,
    action_note: str,
    actions: list[str],
    auto_actions: list[str],
    is_test_alert: bool = False,
    will_auto_stop: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
    """1 行目と「起きたこと」見出し・検知内容（verbatim）・残りの 3 ブロックを返す。"""
    first_line, test_line = _format_header_and_test_line(
        cfg,
        icon=icon,
        heading=heading,
        mention=True,
        is_test_alert=is_test_alert,
        will_auto_stop=will_auto_stop,
    )
    happened_header = "*起きたこと*" if test_line is None else f"*起きたこと*\n• {test_line}"
    block1 = f"{first_line}\n\n{happened_header}"
    block2 = details_text if details_text else "• なし"
    block3 = _format_tail_sections(
        now=now,
        action_note=action_note,
        actions=actions,
        auto_actions=auto_actions,
        issue_url=None,
    )
    blocks: list[dict[str, Any]] = [
        {"type": "section", "text": {"type": "mrkdwn", "text": block1}},
        {"type": "section", "text": {"type": "mrkdwn", "text": block2, "verbatim": True}},
        {"type": "section", "text": {"type": "mrkdwn", "text": block3}},
    ]
    return first_line, blocks


def sanitize_description(text: Any) -> str:
    raw = text if isinstance(text, str) else ""
    cleaned_chars = [
        " "
        if (ord(ch) < 0x20 or ord(ch) == 0x7F or unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"))
        else ch
        for ch in raw
    ]
    truncated = "".join(cleaned_chars)[:MAX_DESCRIPTION_CHARS]
    return (
        truncated.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def build_details_text(
    items: list[tuple[datetime, tuple[str, ...]]],
    *,
    now: datetime,
) -> str:
    """検知の内容（1 件 1〜3 行）を安全化して箇条書きにする。先頭の 1 件は必ず出す。"""
    blocks: list[str] = []
    total_len = 0
    total_items = len(items)

    for idx, (occurred_at, raw_lines) in enumerate(items):
        time_str = format_message_time(occurred_at, now)
        bullet_lines: list[str] = []
        for line_idx, raw_line in enumerate(raw_lines):
            content = f"{time_str} {raw_line}" if line_idx == 0 else raw_line
            bullet_lines.append(f"• {sanitize_description(content)}")
        item_text = "\n".join(bullet_lines)

        remaining_after = total_items - (idx + 1)
        footer = f"\n• ほか {remaining_after} 件" if remaining_after > 0 else ""
        sep_len = 1 if blocks else 0
        projected = total_len + sep_len + len(item_text) + len(footer)
        if blocks and projected > MAX_DETAILS_BLOCK_CHARS:
            remaining = total_items - idx
            blocks.append(f"• ほか {remaining} 件")
            break
        blocks.append(item_text)
        total_len += sep_len + len(item_text)

    return "\n".join(blocks) if blocks else "• なし"


def _category_words(categories: list[int], item_count: int) -> dict[str, Any]:
    vm_cats = {c for c in categories if c in VM_CATEGORIES}
    acct_cats = sorted({c for c in categories if c in ACCOUNT_CATEGORIES})
    has_vm = bool(vm_cats)
    has_acct = bool(acct_cats)

    vm_groups: set[str] = set()
    if 1 in vm_cats:
        vm_groups.add("login")
    if 2 in vm_cats or 3 in vm_cats:
        vm_groups.add("change")
    if 4 in vm_cats:
        vm_groups.add("deploy")

    event = ""
    if has_vm:
        if vm_groups == {"login"}:
            event = "見覚えのないログイン"
        elif vm_groups == {"change"}:
            event = "見覚えのない変更"
        elif vm_groups == {"deploy"}:
            event = "承認の記録がないデプロイ"
        elif "login" in vm_groups:
            event = "見覚えのない変更・ログイン"
        else:
            event = "見覚えのない変更"

    if item_count >= 2:
        words = {
            "mine": "すべて自分の操作",
            "not_mine": "1 件でも違う、わからない",
            "mine_question": "すべて自分の操作かどうか",
            "mine_answer": "すべて自分の操作だという答え",
            "mine_only": "すべて自分の操作のときだけ",
        }
    elif has_vm and not has_acct and vm_groups == {"login"}:
        words = {
            "mine": "自分がログインした",
            "not_mine": "ログインしていない、わからない",
            "mine_question": "自分のログインかどうか",
            "mine_answer": "自分のログインだという答え",
            "mine_only": "自分のログインのときだけ",
        }
    elif has_vm and not has_acct and vm_groups == {"change"}:
        words = {
            "mine": "自分が変更した",
            "not_mine": "変更していない、わからない",
            "mine_question": "自分の変更かどうか",
            "mine_answer": "自分の変更だという答え",
            "mine_only": "自分の変更のときだけ",
        }
    elif has_vm and not has_acct and vm_groups == {"deploy"}:
        words = {
            "mine": "自分がデプロイした",
            "not_mine": "デプロイしていない、わからない",
            "mine_question": "自分のデプロイかどうか",
            "mine_answer": "自分のデプロイだという答え",
            "mine_only": "自分のデプロイのときだけ",
        }
    elif not has_vm:
        words = {
            "mine": "自分が変更した",
            "not_mine": "変更していない、わからない",
            "mine_question": "",
            "mine_answer": "",
            "mine_only": "自分の変更のときだけ",
        }
    else:
        words = {
            "mine": "すべて自分の操作",
            "not_mine": "1 件でも違う、わからない",
            "mine_question": "すべて自分の操作かどうか",
            "mine_answer": "すべて自分の操作だという答え",
            "mine_only": "すべて自分の操作のときだけ",
        }

    # 答えを待つ間の通知では、VM の停止とアカウントの対応を別の行に分ける
    words["vm_not_mine"] = (
        "VM の操作に心当たりがない、わからない" if has_vm and has_acct else words["not_mine"]
    )

    return {
        **words,
        "event": event,
        "has_vm": has_vm,
        "has_acct": has_acct,
        "vm_groups": vm_groups,
        "acct_cats": acct_cats,
    }


def _format_event_line(
    categories: list[int],
    *,
    occurred_at: datetime,
    item_count: int,
    first_notified_at: datetime,
    now: datetime,
) -> str:
    words = _category_words(categories, item_count)
    occ = format_message_time(occurred_at, now)
    first_time = format_message_time(first_notified_at, now)
    vm_groups = words["vm_groups"]

    if words["has_vm"] and words["has_acct"]:
        return f"{occ} から、prod の VM で{words['event']}と、アカウントの変更が、合わせて {item_count} 件あった（{first_time} に通知）"
    if not words["has_vm"]:
        if item_count >= 2:
            return f"{occ} から、アカウントの権限・重要な設定の変更が {item_count} 件あった（{first_time} に通知）"
        return f"{occ} アカウントの権限・重要な設定が変更された（{first_time} に通知）"
    if vm_groups == {"login"}:
        if item_count >= 2:
            return f"{occ} から、prod の VM に見覚えのないログインが {item_count} 件あった（{first_time} に通知）"
        return f"{occ} prod の VM に見覚えのないログインがあった（{first_time} に通知）"
    if vm_groups == {"change"}:
        if item_count >= 2:
            return f"{occ} から、prod の VM で見覚えのない変更が {item_count} 件あった（{first_time} に通知）"
        return f"{occ} prod の VM で見覚えのない変更があった（{first_time} に通知）"
    if vm_groups == {"deploy"}:
        if item_count >= 2:
            return f"{occ} から、prod の VM に承認の記録がないデプロイが {item_count} 件あった（{first_time} に通知）"
        return f"{occ} prod の VM に承認の記録がないデプロイがあった（{first_time} に通知）"
    return f"{occ} から、prod の VM で{words['event']}が {item_count} 件あった（{first_time} に通知）"


def _outage_auto_action_line(
    reason: str,
    *,
    simulate: bool,
    now: datetime,
    reset_at: datetime | None = None,
    last_reset_at: datetime | None = None,
) -> str:
    if reason == "reset_failed":
        if simulate:
            return "テスト設定のため、VM の強制再起動はしなかった"
        reset_time = format_message_time(reset_at, now) if reset_at is not None else "不明"
        return f"{reset_time} に VM を 1 回強制再起動したが、復旧しなかった"
    if reason == "recent_reset":
        last_time = format_message_time(last_reset_at, now) if last_reset_at is not None else "不明"
        return f"VM の強制再起動はしなかった（{last_time} に強制再起動済みで、直近 24 時間以内のため）"
    if reason == "stopped_no_manual":
        return "VM の強制再起動はしなかった（VM が停止中で、監査ログに停止操作の記録がないため）"
    if reason == "vm_unavailable":
        return "VM の強制再起動はしなかった（VM の状態を取得できなかったため）"
    if reason == "guard_state_unavailable":
        return "VM の強制再起動はしなかった（egress-guard か billing-guard の状態を確認できなかったため）"
    if reason == "stop_reason_unknown":
        return "VM の強制再起動はしなかった（VM が停止中で、監査ログか billing-guard の状態を読めず、止まった理由を確認できないため）"
    if reason == "guard_stopping_running":
        return "VM の強制再起動はしなかった（egress-guard の自動停止の途中、または billing-guard の停止記録があるまま RUNNING のため）"
    if reason == "transition_timeout":
        return "VM の強制再起動はしなかった（起動・停止・修復の途中のまま最初の失敗から 30 分以上経過したため）"
    raise ValueError(f"unknown reason: {reason}")


def format_outage_slack(
    cfg: Any,
    *,
    now: datetime,
    first_failed_at: datetime,
    vm_status: str,
    error_type: str,
    reason: str,
    issue_url: str | None = None,
    reset_at: datetime | None = None,
    last_reset_at: datetime | None = None,
) -> str:
    safe_error = sanitize_site_error_type(error_type)
    first_time = format_message_time(first_failed_at, now)
    if safe_error in ("タイムアウト", "接続の失敗"):
        status_line = f"{first_time} からサイトに接続できない（{safe_error}）"
    else:
        status_line = f"{first_time} からサイトが正常に応答しない（{safe_error}）"

    vm_text = _format_vm_state_text(vm_status)
    vm_state_line = (
        "VM の状態を取得できなかった"
        if vm_text == "取得できなかった"
        else f"VM は{vm_text}"
    )
    auto_line = _outage_auto_action_line(
        reason,
        simulate=cfg.simulate,
        now=now,
        reset_at=reset_at,
        last_reset_at=last_reset_at,
    )
    return _build_message(
        cfg,
        now=now,
        icon="🚨",
        heading="サイトが停止し、自動復旧できませんでした",
        happened=[status_line, vm_state_line],
        action_note="急ぎ",
        actions=["Claude のスレッドに「この通知を調べて」と書き、この通知を貼る"],
        auto_actions=[auto_line, "これ以上の自動復旧はしない"],
        issue_url=issue_url,
    )


def format_log_gap_slack(
    cfg: Any,
    *,
    now: datetime,
    issue_url: str | None = None,
    window_minutes: int = LOG_GAP_WINDOW_MINUTES,
) -> str:
    log_since = format_message_time(now - timedelta(minutes=window_minutes), now)
    today = _format_today(now)
    return _build_message(
        cfg,
        now=now,
        icon="⚠️",
        heading="prod の VM から調査用のログが届かなくなりました",
        happened=[
            f"{log_since} 以降、prod の VM は動いているのにログが届いていない",
            "届いていない間のログは、後から取得できない",
        ],
        action_note=f"{today} 中",
        actions=["Claude のスレッドに「この通知を調べて」と書き、この通知を貼る"],
        auto_actions=[],
        issue_url=issue_url,
    )


def _format_token_expiry_message(
    cfg: Any,
    *,
    now: datetime,
    expires_at: datetime,
    token_title: str,
    token_usage: str,
    token_impact: str,
) -> str:
    expires_text = format_message_time(expires_at, now)
    return _build_message(
        cfg,
        now=now,
        icon="⚠️",
        heading=f"{token_title}の期限まで 7 日を切りました",
        happened=[
            f"{token_usage}が、{expires_text} に切れる",
            token_impact,
        ],
        action_note=f"{expires_text} まで",
        actions=["Claude のスレッドに「トークンの更新を手伝って」と書き、この通知を貼る"],
        auto_actions=[],
        issue_url=None,
    )


def format_token_expiry_slack(
    cfg: Any,
    *,
    now: datetime,
    expires_at: datetime,
) -> str:
    if cfg.auto_stop:
        impact = "切れると Issue を作れず、VM の自動停止も働かなくなる（Slack の通知は続く）"
    else:
        impact = "切れると Issue を作れなくなる（Slack の通知は続く）"
    return _format_token_expiry_message(
        cfg,
        now=now,
        expires_at=expires_at,
        token_title="GitHub トークン",
        token_usage="`ops-watch` が Issue の作成に使うトークン",
        token_impact=impact,
    )


def format_account_token_expiry_slack(
    cfg: Any,
    *,
    now: datetime,
    token_kind: str,
    expires_at: datetime,
) -> str:
    if token_kind == "github":
        token_title = "GitHub の設定を読むトークン"
        token_usage = "`ops-watch` が GitHub の設定を読むトークン"
        token_impact = "切れると GitHub の設定の変更を通知できなくなる"
    elif token_kind == "cloudflare":
        token_title = "Cloudflare の API トークン"
        token_usage = "`ops-watch` が Cloudflare の監査ログを読む API トークン"
        token_impact = "切れると Cloudflare の設定の変更を通知できなくなる"
    else:
        raise ValueError(f"unknown token_kind: {token_kind}")

    return _format_token_expiry_message(
        cfg,
        now=now,
        expires_at=expires_at,
        token_title=token_title,
        token_usage=token_usage,
        token_impact=token_impact,
    )


def format_intrusion_first_slack(
    cfg: Any,
    *,
    now: datetime,
    categories: list[int],
    details_text: str,
    stop_eligible: bool,
    will_auto_stop: bool,
    item_count: int = 1,
    is_test_alert: bool = False,
    issue_url: str | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    words = _category_words(categories, item_count)
    acct_cats: list[int] = words["acct_cats"]
    c_url = console_url(cfg)

    if words["has_vm"]:
        if issue_url:
            if will_auto_stop:
                stop_at = format_message_time(now + timedelta(minutes=10), now)
                heading_prefix = ""
                action_note = f"急ぎ。{stop_at} ごろに VM を自動停止"
                mine_action = f"<{issue_url}|この通知の Issue> を閉じる（自動停止も取り消される）"
                not_mine_action = f"<{c_url}|Google Cloud のコンソール> で VM を停止する。Issue は閉じない"
                auto_lines = [
                    "VM はまだ停止していない",
                    f"{stop_at} ごろまでに Issue が閉じられなければ、VM を停止する",
                ]
            elif stop_eligible:
                heading_prefix = "【自動停止なし】"
                action_note = "急ぎ。VM は自動では停止しない"
                mine_action = f"<{issue_url}|この通知の Issue> を閉じる"
                not_mine_action = f"<{c_url}|Google Cloud のコンソール> で VM を停止する。Issue は閉じない"
                auto_lines = ["VM は停止していない（自動停止が無効）"]
            else:
                heading_prefix = "【自動停止なし】"
                action_note = "急ぎ。VM は自動では停止しない"
                mine_action = f"<{issue_url}|この通知の Issue> を閉じる"
                not_mine_action = f"<{c_url}|Google Cloud のコンソール> で VM を停止する。Issue は閉じない"
                auto_lines = ["VM は停止していない（自動停止の対象外）"]
        else:
            mine_action = "今は何もしなくてよい"
            not_mine_action = f"<{c_url}|Google Cloud のコンソール> で VM を停止する"
            if will_auto_stop:
                heading_prefix = "【自動停止は保留中】"
                action_note = "急ぎ。Issue のリンクを通知するまで、VM は自動では停止しない"
                mine_action = "Issue のリンクの通知を待ち、届いたら 10 分以内に閉じる（閉じないと VM が自動停止する）"
                auto_lines = [
                    "VM はまだ停止していない",
                    "Issue を作れなかった。作成できたら、リンクを通知する",
                    "自動停止までの 10 分は、リンクを通知した時刻から数える",
                ]
            elif stop_eligible:
                heading_prefix = "【自動停止なし】"
                action_note = "急ぎ。VM は自動では停止しない"
                auto_lines = [
                    "VM は停止していない（自動停止が無効）",
                    f"Issue を作れなかった。作成できたら、リンクを通知する（{words['mine_only']}、その Issue を閉じる）",
                ]
            else:
                heading_prefix = "【自動停止なし】"
                action_note = "急ぎ。VM は自動では停止しない"
                auto_lines = [
                    "VM は停止していない（自動停止の対象外）",
                    f"Issue を作れなかった。作成できたら、リンクを通知する（{words['mine_only']}、その Issue を閉じる）",
                ]

        actions = [
            f"{words['mine']} → {mine_action}",
            f"{words['vm_not_mine']} → {not_mine_action}",
        ]
        close_clause = "。Issue は閉じない" if issue_url else ""
        if len(acct_cats) == 1:
            actions.append(
                f"アカウントの変更に心当たりがない、わからない → {SERVICE_STEPS[acct_cats[0]][0]}{close_clause}"
            )
        elif len(acct_cats) >= 2:
            actions.append(f"アカウントの変更に心当たりがない、わからない → 次の画面をすべて確かめる{close_clause}")
            for cat in acct_cats:
                actions.append(SERVICE_STEPS[cat][0])
        if acct_cats:
            actions.append(
                "上の対応をした後（見覚えのないものがなくても） → Claude のスレッドに「この通知を調べて。変更の取り消しも手伝って」と書き、この通知を貼る"
            )
        else:
            actions.append("VM を停止した後 → Claude のスレッドに「この通知を調べて」と書き、この通知を貼る")
        suffix = "（アカウントの変更もあり）" if acct_cats else ""
        heading = f"{heading_prefix}prod の VM で{words['event']}を検知しました{suffix}"
    else:
        heading = "アカウントの権限・重要な設定が変更されました"
        action_note = "急ぎ。自動では元に戻らない"
        if issue_url:
            mine_action = f"<{issue_url}|この通知の Issue> を閉じる"
            close_clause = "。Issue は閉じない"
            auto_lines = []
        else:
            mine_action = "今は何もしなくてよい"
            close_clause = ""
            auto_lines = [
                f"Issue を作れなかった。作成できたら、リンクを通知する（{words['mine_only']}、その Issue を閉じる）"
            ]

        if len(acct_cats) == 1:
            step, after_action = SERVICE_STEPS[acct_cats[0]]
            actions = [
                f"{words['mine']} → {mine_action}",
                f"{words['not_mine']} → {step}{close_clause}",
                f"{after_action} → Claude のスレッドに「この通知を調べて。変更の取り消しも手伝って」と書き、この通知を貼る",
            ]
        else:
            actions = [
                f"{words['mine']} → {mine_action}",
                f"{words['not_mine']} → 次の画面をすべて確かめる{close_clause}",
                *(SERVICE_STEPS[cat][0] for cat in acct_cats),
                "上の対応をした後（見覚えのないものがなくても） → Claude のスレッドに「この通知を調べて。変更の取り消しも手伝って」と書き、この通知を貼る",
            ]

    return _build_message_with_detection(
        cfg,
        now=now,
        icon="🚨",
        heading=heading,
        details_text=details_text,
        action_note=action_note,
        actions=actions,
        auto_actions=auto_lines,
        is_test_alert=is_test_alert,
        will_auto_stop=will_auto_stop,
    )


def _follow_up_actions(
    words: dict[str, Any],
    *,
    mine_action: str,
    stop_action: str,
    first_time: str,
    split_account: bool = True,
    issue_deleted: bool = False,
) -> list[str]:
    """答えを待つ間の、2 通目からの通知の対応。アカウントの変更も混ざっていれば行を分ける。"""
    split = split_account and words["has_acct"]
    not_mine = words["vm_not_mine"] if split else words["not_mine"]
    actions = [f"{words['mine']} → {mine_action}", f"{not_mine} → {stop_action}"]
    if split:
        close_clause = "" if issue_deleted else "。Issue は閉じない"
        actions.append(
            f"アカウントの変更に心当たりがない、わからない → {first_time} の通知の対応を進める{close_clause}"
        )
    if issue_deleted:
        actions.append(f"Issue を削除した覚えがない → {SERVICE_STEPS[7][0]}")
    after = "上の対応をした後（見覚えのないものがなくても）" if split or issue_deleted else "VM を停止した後"
    request = "この通知を調べて。変更の取り消しも手伝って" if split else "この通知を調べて"
    actions.append(f"{after} → Claude のスレッドに「{request}」と書き、この通知と {first_time} の通知を貼る")
    return actions


def format_intrusion_second_slack(
    cfg: Any,
    *,
    now: datetime,
    categories: list[int],
    occurred_at: datetime,
    item_count: int,
    first_notified_at: datetime,
    link_sent_at: datetime,
    issue_url: str,
    will_auto_stop: bool,
    is_test_alert: bool = False,
) -> str:
    words = _category_words(categories, item_count)
    event_line = _format_event_line(
        categories,
        occurred_at=occurred_at,
        item_count=item_count,
        first_notified_at=first_notified_at,
        now=now,
    )
    first_time = format_message_time(first_notified_at, now)
    c_url = console_url(cfg)

    if will_auto_stop:
        # 再通知の送信が遅れたときは、停止も次の定期実行（約 5 分後）まで遅れる
        stop_at = format_message_time(
            max(link_sent_at + timedelta(minutes=10), now + timedelta(minutes=5)), now
        )
        heading = f"【再通知】{stop_at} ごろに prod の VM を自動停止します"
        action_note = f"急ぎ。{stop_at} ごろに VM を自動停止"
        mine_action = f"<{issue_url}|この通知の Issue> を閉じる（自動停止も取り消される）"
        auto_lines = [
            "VM はまだ停止していない",
            f"{stop_at} ごろまでに Issue が閉じられなければ、VM を停止する",
        ]
    else:
        heading = f"【再通知】【自動停止なし】prod の VM で{words['event']}がありました"
        action_note = "急ぎ。VM は自動では停止しない"
        mine_action = f"<{issue_url}|この通知の Issue> を閉じる"
        auto_lines = ["VM は停止していない（自動停止が無効）"]

    actions = _follow_up_actions(
        words,
        mine_action=mine_action,
        stop_action=f"<{c_url}|Google Cloud のコンソール> で VM を停止する。Issue は閉じない",
        first_time=first_time,
    )

    return _build_message(
        cfg,
        now=now,
        icon="🚨",
        heading=heading,
        happened=[
            event_line,
            f"{words['mine_question']}、まだ答えがない（Issue が開いたまま）",
        ],
        action_note=action_note,
        actions=actions,
        auto_actions=auto_lines,
        is_test_alert=is_test_alert,
        will_auto_stop=will_auto_stop,
    )


def format_auto_stop_requested_slack(
    cfg: Any,
    *,
    now: datetime,
    categories: list[int],
    occurred_at: datetime,
    item_count: int,
    first_notified_at: datetime,
    stop_requested_at: datetime,
    issue_url: str | None = None,
    is_test_alert: bool = False,
    will_auto_stop: bool = True,
) -> str:
    words = _category_words(categories, item_count)
    event_line = _format_event_line(
        categories,
        occurred_at=occurred_at,
        item_count=item_count,
        first_notified_at=first_notified_at,
        now=now,
    )
    req_time = format_message_time(stop_requested_at, now)
    first_time = format_message_time(first_notified_at, now)
    c_url = console_url(cfg)
    issue_link = f"<{issue_url}|この通知の Issue>" if issue_url else "この通知の Issue"

    return _build_message(
        cfg,
        now=now,
        icon="🚨",
        heading="prod の VM を自動停止しています（完了は確認中）",
        happened=[
            event_line,
            f"{words['mine_answer']}（Issue を閉じる）が、{req_time} までになかった",
        ],
        action_note="急ぎ",
        actions=[
            f"{words['mine']} → 停止完了の通知が来た後に、{issue_link} を閉じ、<{c_url}|Google Cloud のコンソール> で VM を起動する",
            f"{words['not_mine']} → VM を起動しない。Issue は閉じない。Claude のスレッドに「この通知を調べて」と書き、この通知と {first_time} の通知を貼る",
        ],
        auto_actions=[
            f"{req_time} に VM の停止を始めた",
            "停止が完了したかを、約 5 分以内に通知する",
        ],
        is_test_alert=is_test_alert,
        will_auto_stop=will_auto_stop,
    )


def format_stop_not_completed_slack(
    cfg: Any,
    *,
    now: datetime,
    categories: list[int],
    occurred_at: datetime,
    item_count: int,
    first_notified_at: datetime,
    stop_requested_at: datetime,
    vm_status: str,
    issue_url: str | None = None,
    is_test_alert: bool = False,
    will_auto_stop: bool = True,
) -> str:
    words = _category_words(categories, item_count)
    event_line = _format_event_line(
        categories,
        occurred_at=occurred_at,
        item_count=item_count,
        first_notified_at=first_notified_at,
        now=now,
    )
    req_time = format_message_time(stop_requested_at, now)
    first_time = format_message_time(first_notified_at, now)
    c_url = console_url(cfg)
    vm_text = _format_vm_state_text(vm_status)
    issue_link = f"<{issue_url}|この通知の Issue>" if issue_url else "この通知の Issue"

    return _build_message(
        cfg,
        now=now,
        icon="🚨",
        heading="停止を始めたのに、prod の VM が停止していません",
        happened=[
            event_line,
            f"{req_time} に VM の停止を始めたが、4 分以上たっても停止していない",
            f"VM の状態：{vm_text}",
        ],
        action_note="急ぎ",
        actions=[
            f"{words['mine']} → {issue_link} を閉じる（停止のやり直しも止まる）",
            f"{words['not_mine']} → <{c_url}|Google Cloud のコンソール> で VM を停止する。Issue は閉じない",
            f"VM を停止した後 → Claude のスレッドに「この通知を調べて」と書き、この通知と {first_time} の通知を貼る",
        ],
        auto_actions=["停止するまで、5 分ごとに停止をやり直す"],
        is_test_alert=is_test_alert,
        will_auto_stop=will_auto_stop,
    )


def format_issue_unreadable_slack(
    cfg: Any,
    *,
    now: datetime,
    categories: list[int],
    occurred_at: datetime,
    item_count: int,
    first_notified_at: datetime,
    problem: str,
    issue_url: str | None = None,
    stop_requested_at: datetime | None = None,
    is_test_alert: bool = False,
    will_auto_stop: bool = False,
) -> str:
    words = _category_words(categories, item_count)
    event_line = _format_event_line(
        categories,
        occurred_at=occurred_at,
        item_count=item_count,
        first_notified_at=first_notified_at,
        now=now,
    )
    first_time = format_message_time(first_notified_at, now)
    c_url = console_url(cfg)
    issue_link = f"<{issue_url}|この通知の Issue>" if issue_url else "この通知の Issue"
    is_deleted = problem == "deleted"
    is_stopping = stop_requested_at is not None

    if is_deleted:
        heading = "答え待ちの通知の Issue が削除されています"
        problem_line = "この通知の Issue が削除されていた"
    else:
        heading = "答え待ちの通知の Issue を確認できません"
        problem_line = "この通知の Issue を、2 回続けて読めなかった"

    if not is_deleted and will_auto_stop and not is_stopping:
        action_note = "急ぎ。Issue を確認できるまで、VM は自動では停止しない"
        mine_action = f"{issue_link} を閉じる（画面が表示されなければ、後でもう一度試す）"
        not_mine_action = f"<{c_url}|Google Cloud のコンソール> で VM を停止する。Issue は閉じない"
        auto_lines = [
            "VM はまだ停止していない",
            "Issue を確認できるようになってから約 5 分たっても閉じられていなければ、VM を停止する",
        ]
    elif not is_deleted and will_auto_stop and is_stopping:
        req_time = format_message_time(stop_requested_at, now)
        action_note = "急ぎ"
        mine_action = f"停止完了の通知が来た後に、{issue_link} を閉じ、<{c_url}|Google Cloud のコンソール> で VM を起動する"
        not_mine_action = f"<{c_url}|Google Cloud のコンソール> で VM の状態を確かめ、動いていれば停止する。Issue は閉じない"
        auto_lines = [
            f"{req_time} に VM の停止を始めた",
            "停止していなくても、Issue を確認できるまで、停止をやり直さない",
        ]
    elif not is_deleted:
        action_note = "急ぎ。VM は自動では停止しない"
        mine_action = f"{issue_link} を閉じる（画面が表示されなければ、後でもう一度試す）"
        not_mine_action = f"<{c_url}|Google Cloud のコンソール> で VM を停止する。Issue は閉じない"
        auto_lines = ["VM は停止していない（自動停止が無効）"]
    elif will_auto_stop and not is_stopping:
        action_note = "急ぎ。VM は自動では停止しない"
        mine_action = "VM の対応はしなくてよい。Issue を自分で削除したかは、下の行で確かめる"
        not_mine_action = f"<{c_url}|Google Cloud のコンソール> で VM を停止する"
        auto_lines = [
            "VM は停止していない",
            "Issue が削除されたため、VM は自動では停止しない",
        ]
    elif will_auto_stop and is_stopping:
        req_time = format_message_time(stop_requested_at, now)
        action_note = "急ぎ"
        mine_action = f"<{c_url}|Google Cloud のコンソール> で VM の状態を確かめ、停止していれば起動する。Issue を自分で削除したかは、下の行で確かめる"
        not_mine_action = f"<{c_url}|Google Cloud のコンソール> で VM の状態を確かめ、動いていれば停止する"
        auto_lines = [
            f"{req_time} に VM の停止を始めた",
            "停止をやり直さず、停止が完了したかも通知しない",
        ]
    else:
        action_note = "急ぎ。VM は自動では停止しない"
        mine_action = "VM の対応はしなくてよい。Issue を自分で削除したかは、下の行で確かめる"
        not_mine_action = f"<{c_url}|Google Cloud のコンソール> で VM を停止する"
        auto_lines = ["VM は停止していない（自動停止が無効）"]

    actions = _follow_up_actions(
        words,
        mine_action=mine_action,
        stop_action=not_mine_action,
        first_time=first_time,
        split_account=not is_stopping,
        issue_deleted=is_deleted,
    )

    return _build_message(
        cfg,
        now=now,
        icon="🚨",
        heading=heading,
        happened=[event_line, problem_line],
        action_note=action_note,
        actions=actions,
        auto_actions=auto_lines,
        is_test_alert=is_test_alert,
        will_auto_stop=will_auto_stop,
    )


def format_vm_stopped_slack(
    cfg: Any,
    *,
    now: datetime,
    categories: list[int],
    occurred_at: datetime,
    item_count: int,
    first_notified_at: datetime,
    stopped_at: datetime,
    vm_status: str,
    issue_url: str | None = None,
    is_test_alert: bool = False,
    will_auto_stop: bool = True,
) -> str:
    words = _category_words(categories, item_count)
    event_line = _format_event_line(
        categories,
        occurred_at=occurred_at,
        item_count=item_count,
        first_notified_at=first_notified_at,
        now=now,
    )
    stopped_time = format_message_time(stopped_at, now)
    first_time = format_message_time(first_notified_at, now)
    safe_status = sanitize_vm_status(vm_status)
    c_url = console_url(cfg)
    issue_link = f"<{issue_url}|この通知の Issue>" if issue_url else "この通知の Issue"

    return _build_message(
        cfg,
        now=now,
        icon="🚨",
        heading="prod の VM の自動停止が完了しました",
        happened=[
            event_line,
            f"{stopped_time} 時点で、VM の停止を確認した（{safe_status}）",
            "サイトは停止中",
        ],
        action_note="急ぎ",
        actions=[
            f"{words['mine']} → {issue_link} を閉じ、<{c_url}|Google Cloud のコンソール> で VM を起動する",
            f"{words['not_mine']} → VM を起動しない。Issue は閉じない。Claude のスレッドに「この通知を調べて」と書き、この通知と {first_time} の通知を貼る",
        ],
        auto_actions=["自動では起動しない"],
        mention=False,
        is_test_alert=is_test_alert,
        will_auto_stop=will_auto_stop,
    )


def format_issue_link_slack(
    cfg: Any,
    *,
    now: datetime,
    categories: list[int],
    occurred_at: datetime,
    item_count: int,
    first_notified_at: datetime,
    issue_url: str,
    stop_eligible: bool,
    will_auto_stop: bool,
    is_test_alert: bool = False,
) -> str:
    words = _category_words(categories, item_count)
    event_line = _format_event_line(
        categories,
        occurred_at=occurred_at,
        item_count=item_count,
        first_notified_at=first_notified_at,
        now=now,
    )
    first_time = format_message_time(first_notified_at, now)
    c_url = console_url(cfg)

    if words["has_vm"]:
        if will_auto_stop:
            stop_at = format_message_time(now + timedelta(minutes=10), now)
            heading = f"{stop_at} ごろに prod の VM を自動停止します（Issue を作成しました）"
            action_note = f"急ぎ。{stop_at} ごろに VM を自動停止"
            mine_action = f"<{issue_url}|この通知の Issue> を閉じる（自動停止も取り消される）"
            auto_lines = [
                "VM はまだ停止していない",
                "自動停止までの時間は、この通知から数える",
                f"{stop_at} ごろまでに Issue が閉じられなければ、VM を停止する",
            ]
        elif stop_eligible:
            heading = f"【自動停止なし】{first_time} の通知の Issue を作成しました"
            action_note = "急ぎ。VM は自動では停止しない"
            mine_action = f"<{issue_url}|この通知の Issue> を閉じる"
            auto_lines = ["VM は停止していない（自動停止が無効）"]
        else:
            heading = f"【自動停止なし】{first_time} の通知の Issue を作成しました"
            action_note = "急ぎ。VM は自動では停止しない"
            mine_action = f"<{issue_url}|この通知の Issue> を閉じる"
            auto_lines = ["VM は停止していない（自動停止の対象外）"]

        actions = _follow_up_actions(
            words,
            mine_action=mine_action,
            stop_action=f"<{c_url}|Google Cloud のコンソール> で VM を停止する。Issue は閉じない",
            first_time=first_time,
        )
    else:
        heading = f"{first_time} の通知の Issue を作成しました"
        action_note = "急ぎ。自動では元に戻らない"
        actions = [
            f"{words['mine']} → <{issue_url}|この通知の Issue> を閉じる",
            f"{words['not_mine']} → {first_time} の通知の対応を進める。Issue は閉じない",
        ]
        auto_lines = []

    return _build_message(
        cfg,
        now=now,
        icon="🚨",
        heading=heading,
        happened=[event_line, f"{first_time} の通知のときに作れなかった Issue を、今作成した"],
        action_note=action_note,
        actions=actions,
        auto_actions=auto_lines,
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
    today = _format_today(now)
    return _build_message(
        cfg,
        now=now,
        icon="⚠️",
        heading="prod の VM から届くログの一部が欠けました",
        happened=[
            f"prod の VM のログの一部が欠けた（{loss_summary}）",
            "欠けた間のログイン・ファイルの変更・デプロイを、通知できていないおそれがある",
        ],
        action_note=f"{today} 中",
        actions=["Claude のスレッドに「この通知を調べて」と書き、この通知を貼る"],
        auto_actions=[],
        issue_url=issue_url,
    )


def _group_gap_reasons(service_reasons: list[tuple[str, str]]) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {}
    for svc_name, reason in service_reasons:
        reasons = grouped.setdefault(svc_name, [])
        if reason not in reasons:
            reasons.append(reason)
    return grouped


def _merge_gap_service_reasons(service_reasons: list[tuple[str, str]]) -> tuple[str, str]:
    """サービス表示名ごとに理由をまとめ、(services_text, gap_reason_text) を返す。"""
    grouped = _group_gap_reasons(service_reasons)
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
    grouped = _group_gap_reasons(service_reasons)
    services_text = "、".join(grouped.keys())
    reason_lines = [
        f"{svc}：{'・'.join(reasons)}" for svc, reasons in grouped.items()
    ]
    today = _format_today(now)
    return _build_message(
        cfg,
        now=now,
        icon="⚠️",
        heading=f"{services_text} での権限・設定の変更を検知できていません",
        happened=[
            *reason_lines,
            "確認できない間の変更は、通知されない",
        ],
        action_note=f"トークンや権限を変えていないなら急ぎ。自分で変えたなら {today} 中",
        actions=[
            "トークンや権限を変えた覚えがない、わからない → 乗っ取りのおそれがある。急ぎで Claude のスレッドに「この通知を調べて」と書き、この通知を貼る",
            f"トークンや権限を自分で変えた → {today} 中に Claude のスレッドに「この通知を調べて」と書き、この通知を貼る",
        ],
        auto_actions=[],
        issue_url=issue_url,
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
    issue_url: str | None = None,
) -> str:
    ordered_guards = _order_guard_names(guard_names)
    guards_text = "、".join(ordered_guards)
    unique_roles = sorted(set(removed_roles), key=lambda r: (r == "カスタムロール", r))
    roles_text = "、".join(unique_roles)
    return _build_message(
        cfg,
        now=now,
        icon="⚠️",
        heading=f"{guards_text} の権限が外されました",
        happened=[
            f"外された権限：{roles_text}",
            *(GUARD_EFFECT_LINES[name] for name in ordered_guards),
        ],
        action_note="急ぎ",
        actions=[
            "自分が外した → 作業の後に、外した権限を元に戻す",
            f"外していない、わからない → {SERVICE_STEPS[5][0]}",
            "確かめた後（見覚えのないものがなくても） → Claude のスレッドに「この通知を調べて。権限も元に戻したい」と書き、この通知を貼る",
        ],
        auto_actions=[],
        issue_url=issue_url,
    )
