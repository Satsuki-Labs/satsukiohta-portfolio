"""portfolio-import-status.py のテスト。Linux で root として実物の PostgreSQL に対して実行する。

    sudo /usr/bin/python3 -B infra/server/updates/tests/test_import_status.py

2001 年の日付と --now を使い、postgres ロールでテスト行を追加して、終了時に追加した行だけを削除する。
"""

from datetime import date, datetime, timedelta, timezone
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

PROGRAM = Path(__file__).resolve().parents[1] / "portfolio-import-status.py"
JST = timezone(timedelta(hours=9), "JST")
TODAY = date(2001, 2, 15)
NOW_DT = datetime(2001, 2, 15, 7, 20, 0, tzinfo=JST)
NOW = NOW_DT.timestamp()
BEFORE_CHANGE = datetime(2001, 2, 14, 9, 59, 59, tzinfo=JST).timestamp()
AFTER_CHANGE = datetime(2001, 2, 14, 10, 0, 0, tzinfo=JST).timestamp()
VERSION = "a" * 40

ALL_OFF_ENV = {
    "UPTIMEROBOT_MONITOR_ID": "none",
    "RESOURCE_USAGE_START_DATE": "none",
    "KERNEL_LOG_START_DATE": "none",
    "NGINX_LOG_START_DATE": "none",
    "CLOUDFLARE_HTTP_REQUESTS_START_DATE": "none",
    "CLOUDFLARE_FIREWALL_EVENTS_START_DATE": "none",
    "HONEYPOT_START_DATE": "none",
}


def jst_iso(d, hour=7, minute=0, second=0):
    return datetime(d.year, d.month, d.day, hour, minute, second, tzinfo=JST).isoformat()


def run_admin_sql(sql):
    result = subprocess.run(
        ["runuser", "-u", "postgres", "--", "psql", "-X", "-w", "-v", "ON_ERROR_STOP=1", "-d", "portfolio"],
        input=sql,
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"テスト用 SQL に失敗しました: {result.stderr}")


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux でだけ動く")
class ImportStatusTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.geteuid() != 0:
            raise RuntimeError("root で実行してください")

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="import-status-test.")
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)
        self.env_file = self.work / "daily.env"
        self.clean_rows()
        self.addCleanup(self.clean_rows)

    def clean_rows(self):
        run_admin_sql(
            "DELETE FROM daily_job_runs WHERE target_date >= DATE '2001-01-01' AND target_date <= DATE '2001-12-31';"
        )

    def write_env(self, overrides=None, mtime=BEFORE_CHANGE, raw=None):
        if raw is not None:
            self.env_file.write_text(raw, encoding="utf-8")
        else:
            values = dict(ALL_OFF_ENV)
            if overrides:
                values.update(overrides)
            text = "\n".join(f"{k}={v}" for k, v in values.items()) + "\n"
            self.env_file.write_text(text, encoding="utf-8")
        os.utime(self.env_file, (mtime, mtime))

    def insert_run(self, task, target_date, started_at, end_event=None, ended_at=None, reason=None):
        if end_event is None:
            sql = (
                "INSERT INTO daily_job_runs (task, target_date, event, occurred_at, job_version) "
                f"VALUES ('{task}', DATE '{target_date.isoformat()}', 'started', TIMESTAMPTZ '{started_at}', '{VERSION}');"
            )
        else:
            reason_sql = f"'{reason}'" if reason is not None else "NULL"
            sql = f"""
            WITH s AS (
              INSERT INTO daily_job_runs (task, target_date, event, occurred_at, job_version)
              VALUES ('{task}', DATE '{target_date.isoformat()}', 'started', TIMESTAMPTZ '{started_at}', '{VERSION}')
              RETURNING daily_job_run_id
            )
            INSERT INTO daily_job_runs (task, target_date, event, occurred_at, started_run_id, failure_reason)
            SELECT '{task}', DATE '{target_date.isoformat()}', '{end_event}', TIMESTAMPTZ '{ended_at}', daily_job_run_id, {reason_sql}
            FROM s;
            """
        run_admin_sql(sql)

    def run_check(self, psql="psql", now=NOW, env_file=None):
        cmd = [
            "/usr/bin/python3", "-I", str(PROGRAM),
            "--env-file", str(env_file or self.env_file),
            "--psql", psql,
            "--now", str(now),
        ]
        result = subprocess.run(cmd, capture_output=True, encoding="utf-8", check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r"\A(ok|warn|ng)\t[^\t\n]+\n\Z")
        level, description = result.stdout.rstrip("\n").split("\t")
        self.assertLessEqual(len(description), 250)
        return level, description

    def test_unreadable_or_invalid_env_is_ng(self):
        """daily.env がない、または形式が違うときは ng。"""
        missing = self.work / "missing.env"
        level, desc = self.run_check(env_file=missing)
        self.assertEqual((level, desc), ("ng", "設定（daily.env）を読めない"))

        cases = [
            "broken_line\n",
            "\n".join(f"{k}={v}" for k, v in (ALL_OFF_ENV | {"KERNEL_LOG_START_DATE": "2001-02-30"}).items()),
            "\n".join(f"{k}={v}" for k, v in (ALL_OFF_ENV | {"UPTIMEROBOT_MONITOR_ID": "123"}).items()),
            "\n".join(f"{k}={v}" for k, v in (ALL_OFF_ENV | {"UPTIMEROBOT_MONITOR_ID": "123", "UPTIMEROBOT_START_DATE": "none"}).items()),
            "\n".join(f"{k}={v}" for k, v in (ALL_OFF_ENV | {"UPTIMEROBOT_MONITOR_ID": "0", "UPTIMEROBOT_START_DATE": "2001-02-10"}).items()),
        ]
        for idx, raw in enumerate(cases):
            with self.subTest(idx):
                self.write_env(raw=raw + "\n")
                self.assertEqual(self.run_check(), ("ng", "設定（daily.env）を読めない"))

    def test_all_disabled_is_ok(self):
        """すべての処理が無効なら ok。UPTIMEROBOT_START_DATE がなくても調べる対象外。"""
        self.write_env()
        self.assertEqual(self.run_check(), ("ok", "すべての取り込みを設定で止めている"))

    def test_db_error_is_ng_without_error_body(self):
        """DB に接続できないときは ng になり、エラー本文を出さない。"""
        self.write_env({"KERNEL_LOG_START_DATE": "2001-02-13"})
        fake_psql = self.work / "fake_psql"
        fake_psql.write_text("#!/bin/sh\necho secret_db_error >&2\nexit 2\n", encoding="utf-8")
        fake_psql.chmod(0o755)
        level, desc = self.run_check(psql=str(fake_psql))
        self.assertEqual((level, desc), ("ng", "DB から実行履歴を読み取れない"))
        self.assertNotIn("secret_db_error", desc)

    def test_no_target_day_yet_is_ok(self):
        """開始日が D-1 以降しかないときは ok。"""
        self.write_env({"KERNEL_LOG_START_DATE": "2001-02-14"})
        self.assertEqual(self.run_check(), ("ok", "対象の日はまだない"))

    def test_no_started_record_on_d2_is_ng(self):
        """開始日が D-2 以前の処理のどれにも D-2 で D 0:00 より前の行がなければ ng。"""
        self.write_env({"KERNEL_LOG_START_DATE": "2001-02-13"})
        level, desc = self.run_check()
        self.assertEqual(level, "ng")
        self.assertIn("前日に、日次ジョブが取り込みを始めた記録がない", desc)

    def test_all_succeeded_is_ok(self):
        """対象日をすべて前日に取り込めば ok。"""
        d2 = TODAY - timedelta(days=2)
        d3 = TODAY - timedelta(days=3)
        self.write_env({"KERNEL_LOG_START_DATE": d3.isoformat()})
        same_ts = jst_iso(TODAY - timedelta(days=1), 7, 0, 0)
        self.insert_run("kernel_log", d3, same_ts, "succeeded", same_ts)
        self.insert_run("kernel_log", d2, same_ts, "succeeded", same_ts)
        self.assertEqual(self.run_check(), ("ok", "前日の実行で、対象の日をすべて取り込んだ"))

    def test_same_timestamp_prefers_end_event(self):
        """started と終了の行が同じ時刻なら、終了の行の理由を出す。"""
        d2 = TODAY - timedelta(days=2)
        self.write_env({"KERNEL_LOG_START_DATE": d2.isoformat()})
        same_ts = jst_iso(TODAY - timedelta(days=1), 7)
        self.insert_run("kernel_log", d2, same_ts, "failed", same_ts, "log_error")
        level, desc = self.run_check()
        self.assertEqual(level, "warn")
        self.assertIn(f"kernel_log {d2.isoformat()} log_error", desc)

    def test_failed_yesterday_even_if_succeeded_this_morning_is_warn(self):
        """今朝の実行で取り込めた日も、前日に失敗していれば warn。"""
        d2 = TODAY - timedelta(days=2)
        self.write_env({"KERNEL_LOG_START_DATE": d2.isoformat()})
        self.insert_run("kernel_log", d2, jst_iso(TODAY - timedelta(days=1), 7), "failed", jst_iso(TODAY - timedelta(days=1), 10), "log_error")
        self.insert_run("kernel_log", d2, jst_iso(TODAY, 7, 0), "succeeded", jst_iso(TODAY, 7, 5))
        level, desc = self.run_check()
        self.assertEqual(level, "warn")
        self.assertTrue(desc.startswith("1 件"), desc)
        self.assertIn(f"kernel_log {d2.isoformat()} log_error", desc)

    def test_interrupted_and_duplicate_keys_use_last_line(self):
        """started だけは interrupted。daily.env に同じ名前が複数あれば最後の行を使う。"""
        d2 = TODAY - timedelta(days=2)
        raw = "\n".join(f"{k}={v}" for k, v in ALL_OFF_ENV.items()) + f"\nKERNEL_LOG_START_DATE={d2.isoformat()}\n"
        self.write_env(raw=raw)
        self.insert_run("kernel_log", d2, jst_iso(TODAY - timedelta(days=1), 7))
        level, desc = self.run_check()
        self.assertEqual(level, "warn")
        self.assertTrue(desc.startswith("1 件"), desc)
        self.assertIn(f"kernel_log {d2.isoformat()} interrupted", desc)

    def test_manual_deadline_boundaries_and_ng_before_warn(self):
        """期限の境目（27 日と 28 日、30 日と 31 日）と、ng が warn より先に並ぶことを確かめる。"""
        d2 = TODAY - timedelta(days=2)
        d9 = TODAY - timedelta(days=9)
        d27 = TODAY - timedelta(days=27)
        d28 = TODAY - timedelta(days=28)
        d30 = TODAY - timedelta(days=30)
        d31 = TODAY - timedelta(days=31)

        # 28 日前と 31 日前だけの欠損は期限切れなので何も出さない。
        self.write_env({
            "NGINX_LOG_START_DATE": d28.isoformat(),
            "KERNEL_LOG_START_DATE": d31.isoformat(),
        })
        for task, start in (("nginx_access_log", d27), ("kernel_log", d30)):
            cur = start
            while cur <= d2:
                self.insert_run(task, cur, jst_iso(TODAY - timedelta(days=1), 7), "succeeded", jst_iso(TODAY - timedelta(days=1), 7, 1))
                cur += timedelta(days=1)
        self.assertEqual(self.run_check(), ("ok", "前日の実行で、対象の日をすべて取り込んだ"))

        # 27 日前（nginx）と 30 日前（kernel）を欠損にすると ng（残り 0 日）。
        self.clean_rows()
        for task, start in (("nginx_access_log", d27), ("kernel_log", d30)):
            cur = start + timedelta(days=1)
            while cur <= d2:
                if task == "kernel_log" and cur == d2:
                    self.insert_run(task, cur, jst_iso(TODAY - timedelta(days=1), 7), "failed", jst_iso(TODAY - timedelta(days=1), 10), "log_error")
                else:
                    self.insert_run(task, cur, jst_iso(TODAY - timedelta(days=1), 7), "succeeded", jst_iso(TODAY - timedelta(days=1), 7, 1))
                cur += timedelta(days=1)
        level, desc = self.run_check()
        self.assertEqual(level, "ng")
        self.assertIn("手動での取り込みが必要な日が 2 件（最も早い期限まで残り 0 日。", desc)
        self.assertIn(f"kernel_log {d30.isoformat()}", desc)
        self.assertIn(f"nginx_access_log {d27.isoformat()}", desc)
        self.assertIn("1 件を前日の実行で取り込めなかった", desc)
        self.assertLess(desc.index("手動での取り込みが必要な日"), desc.index("1 件を前日の実行で取り込めなかった"))

        # 30 日前（kernel）を解消し、d9 を欠損のままにすると、残り日数は 30 - 9 = 21 日。
        self.clean_rows()
        self.write_env({"KERNEL_LOG_START_DATE": d9.isoformat()})
        cur = d9 + timedelta(days=1)
        while cur <= d2:
            self.insert_run("kernel_log", cur, jst_iso(TODAY - timedelta(days=1), 7), "succeeded", jst_iso(TODAY - timedelta(days=1), 7, 1))
            cur += timedelta(days=1)
        level, desc = self.run_check()
        self.assertEqual(level, "ng")
        self.assertIn("残り 21 日", desc)

    def test_config_changed_after_yesterday_10am(self):
        """設定変更直後は、動いた記録なしと no_record を数えず、failed/interrupted は数える。"""
        d2 = TODAY - timedelta(days=2)
        d3 = TODAY - timedelta(days=3)
        self.write_env({"KERNEL_LOG_START_DATE": d3.isoformat()}, mtime=AFTER_CHANGE)
        # 行が何もない -> no_record のみなので warn（件数で始めない）
        self.assertEqual(self.run_check(), ("warn", "設定が変わった後の結果がまだそろっていない"))

        # failed の行があれば no_record を混ぜずに失敗を数える
        self.insert_run("kernel_log", d2, jst_iso(TODAY - timedelta(days=1), 7), "failed", jst_iso(TODAY - timedelta(days=1), 10), "log_error")
        level, desc = self.run_check()
        self.assertEqual(level, "warn")
        self.assertTrue(desc.startswith("1 件"), desc)
        self.assertIn(f"kernel_log {d2.isoformat()} log_error", desc)
        self.assertNotIn("no_record", desc)

        # interrupted も数える
        self.clean_rows()
        self.insert_run("kernel_log", d2, jst_iso(TODAY - timedelta(days=1), 7))
        level, desc = self.run_check()
        self.assertEqual(level, "warn")
        self.assertTrue(desc.startswith("1 件"), desc)
        self.assertIn(f"kernel_log {d2.isoformat()} interrupted", desc)


if __name__ == "__main__":
    unittest.main()
