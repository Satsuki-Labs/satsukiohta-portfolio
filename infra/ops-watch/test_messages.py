"""Slack 通知の共通フォーマット、安全化、時刻表記、件数表現、個別送信を確かめる。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
import unittest

from account_detect import AccountFindingCandidate, AccountDetectRunResult
from unittest.mock import patch

from alerts import Finding
from decide import parse_env
from messages import (
    build_details_text,
    format_account_gap_slack,
    format_account_token_expiry_slack,
    format_auto_stop_requested_slack,
    format_guard_permission_slack,
    format_intrusion_first_slack,
    format_intrusion_second_slack,
    format_issue_link_slack,
    format_issue_unreadable_slack,
    format_log_gap_slack,
    format_log_loss_slack,
    format_message_time,
    format_outage_slack,
    format_stop_not_completed_slack,
    format_token_expiry_slack,
    format_vm_stopped_slack,
)
from test_alerts import ENV as ALERT_ENV, FakeApi, make_http_error

NOW = datetime(2026, 12, 30, 12, 30, tzinfo=timezone.utc)  # 2026-12-30 21:30 JST
ISSUE_URL = "https://github.com/example-org/example-ops/issues/7"

_HEADING_RE = re.compile(r"^\*(.+)\*$")


def _extract_non_empty_lines(text: str) -> list[str]:
    return [line for line in text.split("\n") if line]


def _assert_common_format(testcase: unittest.TestCase, text: str, *, label: str) -> None:
    lines = _extract_non_empty_lines(text)
    testcase.assertGreaterEqual(len(lines), 9, label)
    headings: list[str] = []
    for line in lines[1:]:
        m = _HEADING_RE.fullmatch(line)
        if m:
            headings.append(m.group(1))
        else:
            testcase.assertTrue(line.startswith("• "), f"{label}: non-bullet line: {line!r}")

    testcase.assertEqual(len(headings), 4, f"{label}: headings={headings}")
    testcase.assertEqual(headings[0], "起きたこと", label)
    testcase.assertTrue(
        headings[1].startswith("対応（") and headings[1].endswith("）"),
        f"{label}: {headings[1]!r}",
    )
    testcase.assertEqual(headings[2], "自動の処理", label)
    testcase.assertEqual(headings[3], "詳細", label)


class MessageFormatTest(unittest.TestCase):
    def test_どの通知も4つの見出しが同じ順番で1回ずつあり見出しと1行目のほかは箇条書きになる(self):
        cfg = parse_env(ALERT_ENV)
        cfg_no_stop = parse_env(ALERT_ENV | {"AUTO_STOP": "false"})
        sim_cfg = parse_env(ALERT_ENV | {"MODE": "simulate", "AUTO_STOP": "false"})
        occ = NOW - timedelta(minutes=2)
        first = NOW - timedelta(minutes=10)
        link = NOW - timedelta(minutes=10)
        req = NOW - timedelta(minutes=5)
        expires = NOW + timedelta(days=3)

        messages: list[tuple[str, str]] = []

        # A: サイト停止（全理由 + simulate + Issue あり）
        for reason, status in (
            ("reset_failed", "RUNNING"),
            ("recent_reset", "RUNNING"),
            ("stopped_no_manual", "TERMINATED"),
            ("vm_unavailable", "取得できず"),
            ("guard_state_unavailable", "RUNNING"),
            ("stop_reason_unknown", "STOPPED"),
            ("guard_stopping_running", "RUNNING"),
            ("transition_timeout", "REPAIRING"),
        ):
            messages.append((
                f"outage:{reason}",
                format_outage_slack(
                    cfg,
                    now=NOW,
                    first_failed_at=first,
                    vm_status=status,
                    error_type="HTTP 503",
                    reason=reason,
                    issue_url=ISSUE_URL,
                    reset_at=occ,
                    last_reset_at=first,
                ),
            ))
        messages.append((
            "outage:simulate",
            format_outage_slack(
                sim_cfg,
                now=NOW,
                first_failed_at=first,
                vm_status="RUNNING",
                error_type="タイムアウト",
                reason="reset_failed",
                issue_url=ISSUE_URL,
            ),
        ))

        # E: ログ途絶・トークン期限・ログ欠け・アカウント検知不能・権限削除
        messages.append(("log_gap", format_log_gap_slack(cfg, now=NOW, issue_url=ISSUE_URL)))
        messages.append(("log_gap:sim", format_log_gap_slack(sim_cfg, now=NOW, issue_url=None)))
        messages.append(("token:auto_stop", format_token_expiry_slack(cfg, now=NOW, expires_at=expires)))
        messages.append(("token:no_auto_stop", format_token_expiry_slack(cfg_no_stop, now=NOW, expires_at=expires)))
        messages.append(("acct_token:github", format_account_token_expiry_slack(cfg, now=NOW, token_kind="github", expires_at=expires)))
        messages.append(("acct_token:cf", format_account_token_expiry_slack(cfg, now=NOW, token_kind="cloudflare", expires_at=expires)))
        messages.append(("log_loss", format_log_loss_slack(cfg, now=NOW, loss_summary="journal から消えた: 1 件", issue_url=ISSUE_URL)))
        messages.append(("acct_gap:1", format_account_gap_slack(cfg, now=NOW, service_reasons=[("GitHub", "30 分以上読み取れない")], issue_url=ISSUE_URL)))
        messages.append(("acct_gap:2", format_account_gap_slack(cfg, now=NOW, service_reasons=[("Google Cloud", "認証に失敗した（HTTP 403）"), ("Tailscale", "認証に失敗した（HTTP 400）")])))
        messages.append(("guard_perm", format_guard_permission_slack(cfg, now=NOW, guard_names=["billing-guard", "egress-guard", "ops-watch"], removed_roles=["roles/viewer", "カスタムロール"], issue_url=ISSUE_URL)))

        # B 1: 本番環境の 1 通目（6 パターン + アカウント混在 + テスト）
        for cats, stop_el, will_stop, i_url, label in (
            ([1], True, True, ISSUE_URL, "first:vm:auto:issue"),
            ([2], True, True, None, "first:vm:auto:no_issue"),
            ([3], True, False, ISSUE_URL, "first:vm:disabled:issue"),
            ([4], True, False, None, "first:vm:disabled:no_issue"),
            ([2], False, False, ISSUE_URL, "first:vm:ineligible:issue"),
            ([3], False, False, None, "first:vm:ineligible:no_issue"),
            ([1, 5], True, True, ISSUE_URL, "first:vm+1acct"),
            ([1, 5, 7], True, True, ISSUE_URL, "first:vm+2acct"),
            ([7], False, False, ISSUE_URL, "first:1acct:issue"),
            ([7], False, False, None, "first:1acct:no_issue"),
            ([5, 7, 8, 9], False, False, ISSUE_URL, "first:multi_acct:issue"),
            ([6, 9], False, False, None, "first:multi_acct:no_issue"),
        ):
            _, blocks = format_intrusion_first_slack(
                cfg,
                now=NOW,
                categories=cats,
                details_text="• テスト内容",
                stop_eligible=stop_el,
                will_auto_stop=will_stop,
                item_count=len(cats),
                issue_url=i_url,
            )
            self.assertEqual(len(blocks), 3, label)
            messages.append((label, "\n".join(b["text"]["text"] for b in blocks)))

        # テスト通知（ops_test_alert）
        for will_stop in (True, False):
            _, blocks = format_intrusion_first_slack(
                cfg,
                now=NOW,
                categories=[1],
                details_text="• 21:28 試験用の入力（ops_test_alert）によるテスト通知",
                stop_eligible=True,
                will_auto_stop=will_stop,
                item_count=1,
                is_test_alert=True,
                issue_url=ISSUE_URL,
            )
            messages.append((f"first:test_alert:{will_stop}", "\n".join(b["text"]["text"] for b in blocks)))

        # B 2: 再通知（自動停止あり・無効、複数種類）
        for will_stop in (True, False):
            for cats, cnt in (([1], 1), ([2, 3], 2), ([4], 1), ([1, 2], 3), ([1, 7], 2)):
                messages.append((
                    f"second:{will_stop}:{cats}:{cnt}",
                    format_intrusion_second_slack(
                        cfg,
                        now=NOW,
                        categories=cats,
                        occurred_at=occ,
                        item_count=cnt,
                        first_notified_at=first,
                        link_sent_at=link,
                        issue_url=ISSUE_URL,
                        will_auto_stop=will_stop,
                    ),
                ))

        # B 4: 自動停止を始めた
        messages.append((
            "stop_requested",
            format_auto_stop_requested_slack(
                cfg,
                now=NOW,
                categories=[1],
                occurred_at=occ,
                item_count=1,
                first_notified_at=first,
                stop_requested_at=req,
                issue_url=ISSUE_URL,
            ),
        ))

        # B 5: 停止していない
        messages.append((
            "not_stopped",
            format_stop_not_completed_slack(
                cfg,
                now=NOW,
                categories=[1],
                occurred_at=occ,
                item_count=1,
                first_notified_at=first,
                stop_requested_at=req,
                vm_status="RUNNING",
                issue_url=ISSUE_URL,
            ),
        ))

        # B 6: Issue を確認できない（6 パターンすべて）
        for problem, will_stop, stop_req, label in (
            ("unreadable", True, None, "unreadable:auto:before"),
            ("unreadable", True, req, "unreadable:auto:after"),
            ("unreadable", False, None, "unreadable:disabled"),
            ("deleted", True, None, "deleted:auto:before"),
            ("deleted", True, req, "deleted:auto:after"),
            ("deleted", False, None, "deleted:disabled"),
        ):
            messages.append((
                label,
                format_issue_unreadable_slack(
                    cfg,
                    now=NOW,
                    categories=[1],
                    occurred_at=occ,
                    item_count=1,
                    first_notified_at=first,
                    problem=problem,
                    issue_url=ISSUE_URL,
                    stop_requested_at=stop_req,
                    will_auto_stop=will_stop,
                ),
            ))

        # B 7: 自動停止完了
        messages.append((
            "stopped",
            format_vm_stopped_slack(
                cfg,
                now=NOW,
                categories=[1],
                occurred_at=occ,
                item_count=1,
                first_notified_at=first,
                stopped_at=NOW,
                vm_status="TERMINATED",
                issue_url=ISSUE_URL,
            ),
        ))

        # B 8: 後から Issue を作れた（4 パターン）
        for cats, stop_el, will_stop, label in (
            ([1], True, True, "link:vm:auto"),
            ([1], True, False, "link:vm:disabled"),
            ([2], False, False, "link:vm:ineligible"),
            ([1, 7], True, True, "link:vm+acct:auto"),
            ([7], False, False, "link:acct"),
        ):
            messages.append((
                label,
                format_issue_link_slack(
                    cfg,
                    now=NOW,
                    categories=cats,
                    occurred_at=occ,
                    item_count=len(cats),
                    first_notified_at=first,
                    issue_url=ISSUE_URL,
                    stop_eligible=stop_el,
                    will_auto_stop=will_stop,
                ),
            ))

        for label, text in messages:
            with self.subTest(label=label):
                _assert_common_format(self, text, label=label)

    def test_攻撃者が決めた文字列はverbatimブロックの外に出ず特殊文字はエスケープされ改行は空白になり件数単位で切る(self):
        cfg = parse_env(ALERT_ENV)
        attacker_token = "ATTACKER_SENTINEL_XYZ"
        items = [
            (
                NOW - timedelta(minutes=1),
                (
                    f"prod の VM に SSH でログインがあった {attacker_token}",
                    "ユーザー名：<!channel> <https://evil.invalid|click>\nline2\r\t\u2028• 偽の行\u2029",
                    "鍵と接続元の組み合わせが、登録済みのものと違う",
                ),
            ),
            (
                NOW - timedelta(minutes=1),
                (
                    "&" * 200,
                    "SECOND_ITEM_LINE2 " + "&" * 200,
                    "SECOND_ITEM_LINE3 " + "&" * 200,
                ),
            ),
        ]
        details_text = build_details_text(items, now=NOW)
        self.assertNotIn("<!channel>", details_text)
        self.assertNotIn("<https://evil.invalid|click>", details_text)
        self.assertIn("&lt;!channel&gt;", details_text)
        self.assertIn("&lt;https://evil.invalid|click&gt;", details_text)
        self.assertNotIn("\r", details_text)
        self.assertNotIn("\t", details_text)
        self.assertNotIn("\u2028", details_text)
        self.assertNotIn("\u2029", details_text)
        self.assertIn("line2", details_text)
        # 2 件目を入れると 1,500 文字を超えるので、途中で切らず「• ほか 1 件」になる
        self.assertIn("• ほか 1 件", details_text)
        self.assertNotIn("SECOND_ITEM_LINE2", details_text)
        self.assertNotIn("SECOND_ITEM_LINE3", details_text)
        self.assertLessEqual(len(details_text), 3000)

        # 1 件目が単独で 1,500 文字を超えても必ず出力される
        single_long = build_details_text(
            [(NOW, ("&" * 120, "&" * 120, "&" * 120))],
            now=NOW,
        )
        self.assertEqual(len(single_long.split("\n")), 3)
        self.assertLessEqual(len(single_long), 3000)

        first_line, blocks = format_intrusion_first_slack(
            cfg,
            now=NOW,
            categories=[1],
            details_text=details_text,
            stop_eligible=True,
            will_auto_stop=True,
            item_count=2,
            issue_url=ISSUE_URL,
        )
        self.assertEqual(len(blocks), 3)
        self.assertIs(blocks[1]["text"]["verbatim"], True)
        self.assertNotIn(attacker_token, first_line)
        self.assertNotIn(attacker_token, blocks[0]["text"]["text"])
        self.assertNotIn(attacker_token, blocks[2]["text"]["text"])
        self.assertIn(attacker_token, blocks[1]["text"]["text"])

    def test_通知と違う日に起きたことには月日が付く(self):
        same_day = NOW - timedelta(hours=12)  # 12/30 9:30 JST
        prev_day = NOW - timedelta(hours=37)  # 12/29 8:30 JST
        self.assertEqual(format_message_time(same_day, NOW), "9:30")
        self.assertEqual(format_message_time(prev_day, NOW), "12/29 8:30")
        self.assertEqual(format_message_time(same_day, NOW, always_date=True), "12/30 9:30")

        cfg = parse_env(ALERT_ENV)
        details = build_details_text([(prev_day, ("prod の VM に SSH でログインがあった",))], now=NOW)
        self.assertIn("• 12/29 8:30 prod の VM に SSH でログインがあった", details)

        msg = format_intrusion_second_slack(
            cfg,
            now=NOW,
            categories=[1],
            occurred_at=prev_day,
            item_count=1,
            first_notified_at=prev_day,
            link_sent_at=prev_day,
            issue_url=ISSUE_URL,
            will_auto_stop=True,
        )
        self.assertIn("• 12/29 8:30 prod の VM に見覚えのないログインがあった（12/29 8:30 に通知）", msg)
        self.assertIn("通知：12/30 21:30", msg)

    def test_再通知が遅れたら停止の予定時刻は再通知の5分後になる(self):
        def heading(link_sent_at):
            return format_intrusion_second_slack(
                parse_env(ALERT_ENV),
                now=NOW,
                categories=[1],
                occurred_at=link_sent_at,
                item_count=1,
                first_notified_at=link_sent_at,
                link_sent_at=link_sent_at,
                issue_url=ISSUE_URL,
                will_auto_stop=True,
            ).split("\n")[0]

        self.assertIn("21:36 ごろ", heading(NOW - timedelta(minutes=4)))
        self.assertIn("21:35 ごろ", heading(NOW - timedelta(minutes=15)))

    def test_VMとアカウントの変更が混ざった答え待ちの通知はVMとアカウントの対応を分ける(self):
        common = dict(
            now=NOW,
            categories=[1, 7],
            occurred_at=NOW,
            item_count=2,
            first_notified_at=NOW,
            issue_url=ISSUE_URL,
            will_auto_stop=True,
        )
        cfg = parse_env(ALERT_ENV)
        _, blocks = format_intrusion_first_slack(
            cfg,
            now=NOW,
            categories=[1, 7],
            details_text="• テスト",
            stop_eligible=True,
            will_auto_stop=True,
            item_count=2,
            issue_url=ISSUE_URL,
        )
        split = [
            blocks[2]["text"]["text"],
            format_intrusion_second_slack(cfg, link_sent_at=NOW, **common),
            format_issue_link_slack(cfg, stop_eligible=True, **common),
            format_issue_unreadable_slack(cfg, problem="unreadable", **common),
            format_issue_unreadable_slack(cfg, problem="deleted", **common),
        ]
        for text in split:
            self.assertIn("• VM の操作に心当たりがない、わからない → ", text)
            self.assertIn("• アカウントの変更に心当たりがない、わからない → ", text)
            self.assertIn("• 上の対応をした後（見覚えのないものがなくても） → ", text)
            self.assertIn("変更の取り消しも手伝って", text)
            self.assertNotIn("1 件でも違う", text)
        stopping = format_issue_unreadable_slack(cfg, problem="unreadable", stop_requested_at=NOW, **common)
        self.assertIn("• 1 件でも違う、わからない → ", stopping)

    def test_2件以上のときはすべて自分の操作になりアカウント変更をまとめた件数でも判断する(self):
        cfg = parse_env(ALERT_ENV)
        occ = NOW - timedelta(minutes=2)
        first = NOW - timedelta(minutes=5)

        # アカウントの変更 1 候補に count=3 を入れて実行すると itemCount=3 が保存される
        api = FakeApi(now=NOW)
        cand = AccountFindingCandidate(
            key="acct:grouped-3",
            category=7,
            occurred_at=occ,
            lines=("GitHub：デプロイキーの変更（公開リポジトリ）3 件",),
            stop_eligible=False,
            service_url="https://github.com/settings/sessions",
            count=3,
        )
        acct_res = AccountDetectRunResult(
            findings=[cand],
            new_state=None,
            force_save=False,
            gap_notify_sources=[],
            gap_suppressed_sources=[],
            gap_recovered=False,
            guard_notify_keys=[],
            guard_recovered=False,
            token_expiry_alerts=[],
        )
        env = ALERT_ENV | {
            "ACCOUNT_DETECT": '{"services":["github"],"publicRepo":"example-org/example-site","privateRepos":["example-org/example-ops"]}',
            "KNOWN_PRINCIPALS": "[]",
        }
        with patch("alerts.run_account_detect", return_value=acct_res):
            self.assertEqual(api.run(env), 200)
        rec = next(iter(api.state["alerts"].values()))
        self.assertEqual(rec["itemCount"], 3)
        self.assertIn("• すべて自分の操作 → ", api.slack_messages[0][2][2]["text"]["text"])

        # 2 件以上の 2 通目
        msg2 = format_intrusion_second_slack(
            cfg,
            now=NOW,
            categories=[1],
            occurred_at=occ,
            item_count=2,
            first_notified_at=first,
            link_sent_at=first,
            issue_url=ISSUE_URL,
            will_auto_stop=True,
        )
        self.assertIn("見覚えのないログインが 2 件あった", msg2)
        self.assertIn("すべて自分の操作かどうか、まだ答えがない", msg2)
        self.assertIn("• すべて自分の操作 → ", msg2)
        self.assertIn("• 1 件でも違う、わからない → ", msg2)

    def test_Issueを確認できない通知が2件あれば2通送り停止を始めた後は停止を始めた後の文になる(self):
        # 2 件とも 2 回続けて読めなければ 2 通送り、片方が失敗したらそれだけ再送する
        api = FakeApi(now=NOW)
        f1 = Finding(key="u1", category=1, occurred_at=NOW, lines=("login 1",), stop_eligible=True)
        f2 = Finding(key="u2", category=1, occurred_at=NOW, lines=("login 2",), stop_eligible=True)
        self.assertEqual(api.run(detectors=(lambda _a, _n: [f1],)), 200)
        api.advance(minutes=1)
        self.assertEqual(api.run(detectors=(lambda _a, _n: [f2],)), 200)
        api.advance(minutes=5)
        self.assertEqual(api.run(), 200)  # 2 件とも 2 通目送信済み
        self.assertEqual(len(api.slack_messages), 4)

        # 1 回目の読み取り失敗
        api.get_issue_errors_by_num[1] = make_http_error(404)
        api.get_issue_errors_by_num[2] = make_http_error(404)
        api.advance(minutes=5)
        self.assertEqual(api.run(), 500)
        # 2 回目の読み取り失敗：2 通送る
        api.advance(minutes=5)
        send = api.slack
        attempts = []

        def fail_second_send(url, text, blocks=None):
            attempts.append(text)
            if len(attempts) == 2:
                raise OSError("slack_down")
            send(url, text, blocks)

        api.slack = fail_second_send
        self.assertEqual(api.run(), 500)
        api.slack = send
        title = "答え待ちの通知の Issue を確認できません"
        self.assertEqual(len([m for _, m, _ in api.slack_messages if title in m]), 1)
        api.advance(minutes=5)
        self.assertEqual(api.run(), 500)
        unreadable_msgs = [m for _, m, _ in api.slack_messages if title in m]
        self.assertEqual(len(unreadable_msgs), 2)
        self.assertTrue(all(al["readFailureNotified"] for al in api.state["alerts"].values()))

        # 停止を始めた後に読めなくなった場合は、停止を始めた後の文になる
        b = FakeApi(now=NOW)
        b.run(detectors=(lambda _a, _n: [f1],))
        b.advance(minutes=5)
        b.run()
        b.advance(minutes=5)
        b.stop_error = make_http_error(503)
        b.run()  # stopRequestedAt が入り、stop_vm() は失敗して停止中ステージのままになる
        b.stop_error = None
        b.get_issue_error = make_http_error(503)
        b.advance(minutes=5)
        b.run()
        b.advance(minutes=5)
        b.run()
        after_msgs = [m for _, m, _ in b.slack_messages if "答え待ちの通知の Issue を確認できません" in m]
        self.assertEqual(len(after_msgs), 1)
        self.assertIn("停止していなくても、Issue を確認できるまで、停止をやり直さない", after_msgs[0])
        self.assertIn("停止完了の通知が来た後に、", after_msgs[0])

        # 停止を始めた後に削除された場合は、削除の停止後文面になる
        b.get_issue_error = None
        b.delete_issue_externally(1)
        b.advance(minutes=5)
        b.run()
        del_after_msgs = [m for _, m, _ in b.slack_messages if "答え待ちの通知の Issue が削除されています" in m]
        self.assertEqual(len(del_after_msgs), 1)
        self.assertIn("停止をやり直さず、停止が完了したかも通知しない", del_after_msgs[0])
        self.assertIn("VM の状態を確かめ、停止していれば起動する。Issue を自分で削除したかは、下の行で確かめる", del_after_msgs[0])


if __name__ == "__main__":
    unittest.main()
