"""portfolio-log-ship.py のテスト。Linux で root として実行する。

    sudo /usr/bin/python3 -B infra/server/log-ship/tests/test_log_ship.py

実際の journalctl の代わりに JSON 行を出力する実行ファイルを --journalctl で渡し、
送信先には [::1] のローカル HTTP サーバーを使う。
"""

import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROGRAM = Path(__file__).resolve().parents[1] / "portfolio-log-ship.py"
JST = timezone(timedelta(hours=9), "JST")
BASE_NOW = int(datetime(2026, 12, 27, 7, 30, 0, tzinfo=JST).timestamp())

PARTIAL_ERRORS_TYPE = "type.googleapis.com/google.logging.v2.WriteLogEntriesPartialErrors"
SYSTEMD_FAILED_ID = "d9b373ed55a64feb8242e02dbe79a49c"
SYSTEMD_STARTED_ID = "39f53479d3a045ac8e11786248231fbf"

FAKE_JOURNALCTL = """\
#!{python}
import json
import sys
from pathlib import Path

work = Path({work!r})
exit_code = int((work / "journal.exit").read_text(encoding="utf-8").strip())
if exit_code != 0:
    sys.exit(exit_code)

lines = (work / "journal.jsonl").read_text(encoding="utf-8").splitlines()
args = sys.argv[1:]
if "-n" in args:
    idx = args.index("-n")
    n = int(args[idx + 1])
    for line in lines[-n:] if n > 0 else []:
        print(line)
    sys.exit(0)

after_cursor = None
for arg in args:
    if arg.startswith("--after-cursor="):
        after_cursor = arg.split("=", 1)[1]

start = 0
if after_cursor is not None:
    for i, line in enumerate(lines):
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("__CURSOR") == after_cursor:
            start = i + 1
            break

for line in lines[start:]:
    try:
        print(line, flush=True)
    except BrokenPipeError:
        sys.exit(0)
"""


class IPv6TestServer(http.server.ThreadingHTTPServer):
    address_family = socket.AF_INET6
    allow_reuse_address = True


class MockCloudLogging:
    def __init__(self):
        self.lock = threading.Lock()
        self.requests = []
        self.raw_bodies = []
        self.responder = lambda log_names, body: (200, {})

        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                parsed = json.loads(raw.decode("utf-8"))
                log_names = [e.get("logName", "") for e in parsed.get("entries", [])]
                with parent.lock:
                    parent.raw_bodies.append(raw.decode("utf-8"))
                    parent.requests.append(parsed)
                    action = parent.responder(log_names, parsed)
                if action == "disconnect":
                    self.connection.close()
                    return
                status, resp_body = action
                encoded = json.dumps(resp_body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, format, *args):
                return

        self.server = IPv6TestServer(("::1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def endpoint(self):
        return f"http://[::1]:{self.port}/v2/entries:write"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def clear(self):
        with self.lock:
            self.requests.clear()
            self.raw_bodies.clear()

    def entries_for(self, log_suffix):
        with self.lock:
            result = []
            for req in self.requests:
                for entry in req.get("entries", []):
                    if entry.get("logName", "").endswith(f"/logs/{log_suffix}"):
                        result.append(entry)
            return result


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux でだけ動く")
class LogShipTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.geteuid() != 0:
            raise RuntimeError("root で実行してください")

    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="log-ship-test."))
        self.addCleanup(shutil.rmtree, self.work)
        self.state_dir = self.work / "state"
        self.state_dir.mkdir(mode=0o700)
        self.token_file = self.work / "token.json"
        self.dpkg_log = self.work / "dpkg.log"
        self.meminfo = self.work / "meminfo"
        self.journal_file = self.work / "journal.jsonl"
        self.journal_exit = self.work / "journal.exit"
        self.journalctl = self.work / "fake_journalctl"

        self.dpkg_log.write_text("", encoding="utf-8")
        self.meminfo.write_text(
            "MemTotal:        1048576 kB\nMemAvailable:     524288 kB\nSwapTotal:        524288 kB\nSwapFree:         458752 kB\n",
            encoding="utf-8",
        )
        self.journal_file.write_text("", encoding="utf-8")
        self.journal_exit.write_text("0\n", encoding="utf-8")
        self.journalctl.write_text(
            FAKE_JOURNALCTL.format(python=sys.executable, work=str(self.work)),
            encoding="utf-8",
        )
        self.journalctl.chmod(0o755)
        self.write_token(expires_at=BASE_NOW + 7200)

        self.mock = MockCloudLogging()
        self.addCleanup(self.mock.close)
        self.seq = 0

    def write_token(self, expires_at):
        self.token_file.write_text(
            json.dumps(
                {
                    "access_token": "test-token-value",
                    "expires_at": expires_at,
                    "project_id": "test-project",
                    "instance_id": "1234567890",
                    "zone": "us-west1-b",
                }
            ),
            encoding="utf-8",
        )

    def make_entry(self, ts=BASE_NOW, seqnum=None, seqnum_id="seq-1", **fields):
        self.seq += 1
        if seqnum is None:
            seqnum = self.seq
        entry = {
            "__CURSOR": f"c-{self.seq}",
            "__REALTIME_TIMESTAMP": str(int(ts * 1_000_000)),
            "__SEQNUM_ID": seqnum_id,
            "__SEQNUM": str(seqnum),
        }
        entry.update(fields)
        return entry

    def append_journal(self, *entries):
        with self.journal_file.open("a", encoding="utf-8") as f:
            for entry in entries:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def run_ship(self, *extra_args, now=BASE_NOW, endpoint=None):
        cmd = [
            sys.executable,
            "-I",
            str(PROGRAM),
            "--state-dir",
            str(self.state_dir),
            "--token-file",
            str(self.token_file),
            "--endpoint",
            endpoint or self.mock.endpoint,
            "--dpkg-log",
            str(self.dpkg_log),
            "--meminfo",
            str(self.meminfo),
            "--journalctl",
            str(self.journalctl),
            "--now",
            str(now),
            *extra_args,
        ]
        return subprocess.run(cmd, capture_output=True, encoding="utf-8", check=False)

    def init_state(self, now=BASE_NOW):
        res = self.run_ship("--init", now=now)
        self.assertEqual(res.returncode, 0, res.stderr)

    # --- 守る決まり ---

    def test_sudo_arguments_pwd_and_env_are_never_sent(self):
        """sudo の引数、PWD、ENV が、拒否・改行・偽装・systemd-run を含め送ったどのリクエストにも現れない。"""
        self.init_state()
        self.append_journal(
            self.make_entry(
                _COMM="sudo",
                _EXE="/usr/bin/sudo",
                MESSAGE="   alice : TTY=pts/0 ; PWD=/home/alice/secret_pwd ; USER=root ; ENV=SECRET_ENV=topsecret ; COMMAND=/usr/bin/cat /etc/secret_arg",
            ),
            self.make_entry(
                _COMM="sudo",
                _EXE="/usr/bin/sudo",
                MESSAGE="bob : user NOT in sudoers ; TTY=pts/1 ; PWD=/tmp/denied_pwd ; USER=root ; COMMAND=/usr/bin/id --secret-flag",
            ),
            self.make_entry(
                _COMM="sudo",
                _EXE="/usr/bin/sudo",
                MESSAGE="alice : TTY=pts/0 ; PWD=/tmp/line1\nsecret_line2 ; USER=root ; COMMAND=/usr/bin/ls secret_nl_arg",
            ),
            self.make_entry(
                _COMM="sudo",
                _EXE="/usr/bin/sudo",
                MESSAGE="alice : TTY=pts/0 ; PWD=/tmp/x ; COMMAND=/bin/true ; USER=root ; COMMAND=/usr/bin/evil spoof_arg",
            ),
            self.make_entry(
                _COMM="sudo",
                _EXE="/usr/bin/sudo",
                MESSAGE="alice : TTY=pts/0 ; PWD=/tmp/ed_pwd ; USER=root ; COMMAND=sudoedit /etc/hosts_secret",
            ),
            self.make_entry(
                _PID="1",
                _COMM="systemd",
                MESSAGE_ID=SYSTEMD_FAILED_ID,
                UNIT="run-r1234.service",
                UNIT_RESULT="exit-code",
                EXIT_CODE="exited",
                EXIT_STATUS="1",
                MESSAGE="run-r1234.service: Failed - /usr/bin/secret_run_arg",
            ),
            self.make_entry(
                _PID="1",
                _COMM="systemd",
                MESSAGE_ID=SYSTEMD_STARTED_ID,
                UNIT="run-r1234.service",
                MESSAGE="Started run-r1234.service - /usr/bin/systemd_run_secret",
            ),
        )
        res = self.run_ship()
        self.assertEqual(res.returncode, 0, res.stderr)

        all_raw = "\n".join(self.mock.raw_bodies)
        for forbidden in (
            "secret_pwd",
            "SECRET_ENV",
            "topsecret",
            "secret_arg",
            "denied_pwd",
            "--secret-flag",
            "secret_line2",
            "secret_nl_arg",
            "spoof_arg",
            "/etc/hosts_secret",
            "secret_run_arg",
            "systemd_run_secret",
        ):
            self.assertNotIn(forbidden, all_raw)

        events = [e["jsonPayload"] for e in self.mock.entries_for("portfolio-events")]
        self.assertEqual(len(events), 6)
        self.assertEqual(
            events[0],
            {"kind": "sudo", "user": "alice", "tty": "pts/0", "target_user": "root", "command": "/usr/bin/cat", "allowed": True},
        )
        self.assertEqual(
            events[1],
            {"kind": "sudo", "user": "bob", "tty": "pts/1", "target_user": "root", "command": "/usr/bin/id", "allowed": False},
        )
        self.assertEqual(events[2]["command"], "/usr/bin/ls")
        self.assertEqual(events[3], {"kind": "sudo", "user": "alice", "tty": "pts/0", "allowed": True, "undetermined": True})
        self.assertEqual(events[4]["command"], "sudoedit")
        self.assertEqual(
            events[5],
            {"kind": "service", "unit": "run-r1234.service", "event": "failed", "result": "exit-code", "exit_code": "exited", "exit_status": 1},
        )

    def test_continued_sudo_lines_are_never_sent(self):
        """長い sudo のログが複数行に分かれても、2 行目以降にある引数を送らない。"""
        self.init_state()
        sudo = {"_COMM": "sudo", "_EXE": "/usr/bin/sudo"}
        self.append_journal(
            self.make_entry(**sudo, _PID="1", MESSAGE="  alice : TTY=pts/0 ; PWD=/ ; USER=root ; COMMAND=/bin/true " + "A" * 900),
            self.make_entry(**sudo, _PID="1", MESSAGE="  alice : (command continued) A continued_secret"),
            self.make_entry(**sudo, _PID="2", MESSAGE="  alice : PWD=/ ; USER=root ; COMMAND=/bin/true " + "A" * 900),
            self.make_entry(**sudo, _PID="2", MESSAGE="  alice : (command continued) A ; PWD=/ ; USER=root ; COMMAND=/continued_secret x"),
            self.make_entry(**sudo, _PID="3", MESSAGE="  alice : TTY=pts/0 ; PWD=/" + "p" * 900),
            self.make_entry(**sudo, _PID="3", MESSAGE="  alice : (command continued) p ; USER=root ; COMMAND=/bin/ls continued_secret"),
        )
        res = self.run_ship()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn("continued_secret", "\n".join(self.mock.raw_bodies))
        events = [e["jsonPayload"] for e in self.mock.entries_for("portfolio-events")]
        self.assertEqual([(e.get("command"), e.get("undetermined")) for e in events], [("/bin/true", None), (None, True), (None, True)])
        self.assertEqual(events[2], {"kind": "sudo", "user": "alice", "tty": "pts/0", "allowed": True, "undetermined": True})
        self.assertNotIn("ppp", "\n".join(self.mock.raw_bodies))

    def test_command_hidden_by_long_pwd_is_undetermined(self):
        """長い PWD で本物の COMMAND が次の行に回ったときは、偽のコマンド名を送らず判定できないとする。"""
        self.init_state()
        sudo = {"_COMM": "sudo", "_EXE": "/usr/bin/sudo", "_PID": "50"}
        filler = [
            self.make_entry(_TRANSPORT="kernel", MESSAGE="portfolio-drop4 IN=ens4 SRC=10.0.0.1 DST=10.0.0.2 PROTO=TCP")
            for _ in range(499)
        ]
        # 1 回に送る上限の 500 件目に 1 行目が来て、続きの行との間にほかのログが挟まっても、見てから判定する。
        self.append_journal(
            *filler,
            self.make_entry(**sudo, MESSAGE="  alice : PWD=/tmp/x ; USER=root ; COMMAND=/usr/bin/fake"),
            self.make_entry(**sudo, MESSAGE="  alice : (command continued) /" + "p" * 900),
            filler[0] | {"__CURSOR": "c-between"},
            self.make_entry(**sudo, MESSAGE="  alice : (command continued) p ; USER=root ; COMMAND=/bin/real_secret"),
        )
        res = self.run_ship()
        self.assertEqual(res.returncode, 0, res.stderr)
        raw = "\n".join(self.mock.raw_bodies)
        self.assertNotIn("/usr/bin/fake", raw)
        self.assertNotIn("real_secret", raw)
        events = [e["jsonPayload"] for e in self.mock.entries_for("portfolio-events")]
        self.assertEqual(len(events), 500)
        self.assertEqual(events[-1], {"kind": "sudo", "user": "alice", "allowed": True, "undetermined": True})

    def test_drop_with_ip_options_and_icmp_errors_is_sent(self):
        """IP オプションや、中に別のパケットを含む ICMP エラーの拒否も、外側のパケットの項目で送る。"""
        self.init_state()
        self.append_journal(
            self.make_entry(
                _TRANSPORT="kernel",
                MESSAGE="portfolio-drop4 IN=ens4 OUT= SRC=10.0.0.1 DST=10.0.0.2 LEN=64 PROTO=TCP SPT=1 DPT=22 SYN URGP=0 OPT (94040000) ",
            ),
            self.make_entry(
                _TRANSPORT="kernel",
                MESSAGE="portfolio-drop4 IN=ens4 OUT= SRC=10.0.0.1 DST=10.0.0.2 LEN=56 PROTO=ICMP TYPE=3 CODE=4 [SRC=10.0.0.2 DST=10.0.0.1 PROTO=UDP SPT=53 DPT=99 ] MTU=1400 ",
            ),
        )
        res = self.run_ship()
        self.assertEqual(res.returncode, 0, res.stderr)
        common = {"kind": "drop", "rule": "input", "family": 4, "in": "ens4", "src": "10.0.0.1", "dst": "10.0.0.2"}
        self.assertEqual(
            [e["jsonPayload"] for e in self.mock.entries_for("portfolio-events")],
            [{**common, "proto": "TCP", "spt": 1, "dpt": 22}, {**common, "proto": "ICMP"}],
        )

    def test_rejected_token_is_discarded(self):
        """HTTP 401 が返ったらトークンのファイルを消し、ほかの失敗では消さない。"""
        self.init_state()
        self.mock.responder = lambda log_names, body: (503, {})
        self.assertEqual(self.run_ship().returncode, 0)
        self.assertTrue(self.token_file.exists())
        self.mock.responder = lambda log_names, body: (401, {})
        self.assertEqual(self.run_ship().returncode, 0)
        self.assertFalse(self.token_file.exists())

    def test_daily_memory_covers_since_the_previous_summary(self):
        """要約のメモリの最小値は、前回の要約の後から集計し、日付が変わっても消えない。"""
        # 要約を送る時刻（起動から時間がたった 9 時以降）の代わりに、必要な 2 つの結果をそろえて送らせる。
        def reports(ts):
            for name in ("health", "cert-check"):
                self.append_journal(
                    self.make_entry(
                        ts=ts,
                        _UID="0",
                        _SYSTEMD_UNIT=f"portfolio-{name}.service",
                        MESSAGE=f"portfolio-{name}: OK: 1 / 要確認: 0 / NG: 0",
                    )
                )

        def set_available(kb):
            self.meminfo.write_text(f"MemAvailable: {kb} kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n", encoding="utf-8")

        day = 86400
        self.init_state()
        set_available(300 * 1024)
        reports(BASE_NOW)
        self.run_ship(now=BASE_NOW)
        set_available(100 * 1024)
        self.run_ship(now=BASE_NOW + 12 * 3600)
        set_available(200 * 1024)
        self.run_ship(now=BASE_NOW + 20 * 3600)
        reports(BASE_NOW + day)
        self.write_token(expires_at=BASE_NOW + 3 * day)
        self.run_ship(now=BASE_NOW + day)
        values = [e["jsonPayload"]["mem_available_min_mib"] for e in self.mock.entries_for("portfolio-daily")]
        self.assertEqual(values, [300, 100])

    def test_spoofed_logger_entries_are_ignored(self):
        """logger で書いた偽の sshd・sudo の行は送らず、形式不一致にも数えない。"""
        self.init_state()
        self.append_journal(
            self.make_entry(
                _UID="1000",
                _COMM="logger",
                _EXE="/usr/bin/logger",
                SYSLOG_IDENTIFIER="sshd",
                MESSAGE="Accepted publickey for root from 10.0.0.1 port 2222 ssh2: ED25519 SHA256:fakekey",
            ),
            self.make_entry(
                _UID="0",
                _COMM="logger",
                _EXE="/usr/bin/logger",
                SYSLOG_IDENTIFIER="sudo",
                MESSAGE="root : TTY=pts/0 ; PWD=/root ; USER=root ; COMMAND=/usr/bin/id",
            ),
            self.make_entry(
                _UID="0",
                _COMM="sshd",
                _EXE="/usr/sbin/sshd",
                _PID="101",
                MESSAGE="Accepted publickey for admin from 10.0.0.2 port 2222 ssh2: ED25519 SHA256:realkey",
            ),
        )
        res = self.run_ship()
        self.assertEqual(res.returncode, 0, res.stderr)

        events = [e["jsonPayload"] for e in self.mock.entries_for("portfolio-events")]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["user"], "admin")
        self.assertEqual(events[0]["fingerprint"], "SHA256:realkey")
        hb = self.mock.entries_for("portfolio-heartbeat")[0]["jsonPayload"]
        self.assertEqual(hb["unparsed"], 0)

    def test_adversarial_ssh_usernames_do_not_confuse_source_ip(self):
        """ユーザー名に空白・偽の from <IP> port <n>・制御文字を入れても接続元とユーザーを取り違えない。"""
        self.init_state()
        self.append_journal(
            self.make_entry(
                _UID="0",
                _COMM="sshd-session",
                _EXE="/usr/lib/openssh/sshd-session",
                _PID="201",
                MESSAGE="Invalid user evil name from 10.0.0.1 port 1\x07\n from 10.0.0.2 port 54321",
            ),
            self.make_entry(
                _UID="0",
                _COMM="sshd-session",
                _EXE="/usr/lib/openssh/sshd-session",
                _PID="202",
                MESSAGE="Failed password for invalid user bob from 10.0.0.1 port 1 ssh2 from 10.0.0.2 port 54322 ssh2",
            ),
            self.make_entry(
                _UID="0",
                _COMM="sshd",
                _EXE="/usr/sbin/sshd",
                _PID="203",
                MESSAGE="Accepted publickey for alice from 10.0.0.1 port 1 from 10.0.0.2 port 54323 ssh2: ED25519 SHA256:goodkey",
            ),
        )
        res = self.run_ship()
        self.assertEqual(res.returncode, 0, res.stderr)

        events = [e["jsonPayload"] for e in self.mock.entries_for("portfolio-events")]
        self.assertEqual(len(events), 3)
        self.assertEqual(events[0]["ip"], "10.0.0.2")
        self.assertEqual(events[0]["port"], 54321)
        self.assertEqual(events[0]["user"], "evil name from 10.0.0.1 port 1??")
        self.assertEqual(events[1]["ip"], "10.0.0.2")
        self.assertEqual(events[1]["port"], 54322)
        self.assertEqual(events[1]["user"], "bob from 10.0.0.1 port 1 ssh2")
        self.assertEqual(events[2]["ip"], "10.0.0.2")
        self.assertEqual(events[2]["port"], 54323)
        self.assertEqual(events[2]["user"], "alice from 10.0.0.1 port 1")

    def test_cursor_advances_only_on_success_and_retries_with_same_insert_id(self):
        """送信成功時だけ位置が進み、接続失敗・403・429・503・応答前切断の後に同じ insertId で再送する。"""
        self.init_state()
        self.append_journal(
            self.make_entry(
                _UID="0",
                _COMM="sshd",
                _EXE="/usr/sbin/sshd",
                _PID="301",
                MESSAGE="Invalid user mallory from 10.0.0.2 port 40000",
            )
        )

        # 未使用ポートへの接続失敗
        probe = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        probe.bind(("::1", 0))
        unused_port = probe.getsockname()[1]
        probe.close()
        res = self.run_ship(endpoint=f"http://[::1]:{unused_port}/v2/entries:write")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("送信に失敗しました", res.stderr)

        seen_ids = []
        for mode in ((403, {}), (429, {}), (503, {}), "disconnect"):
            self.mock.clear()
            self.mock.responder = (lambda _ln, _b, m=mode: m)
            res = self.run_ship()
            self.assertEqual(res.returncode, 0, res.stderr)
            # 失敗が継続している間は繰り返しログに出さない。
            self.assertEqual(res.stderr, "")
            sent = self.mock.entries_for("portfolio-events")
            self.assertEqual(len(sent), 1)
            seen_ids.append(sent[0]["insertId"])

        # 成功すると位置が進み、同じ insertId で送られる。
        self.mock.clear()
        self.mock.responder = lambda _ln, _b: (200, {})
        res = self.run_ship()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("送信が復旧しました", res.stderr)
        sent = self.mock.entries_for("portfolio-events")
        self.assertEqual(len(sent), 1)
        seen_ids.append(sent[0]["insertId"])
        self.assertEqual(len(set(seen_ids)), 1)

        # 次の実行では再送されない。
        self.mock.clear()
        res = self.run_ship()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.mock.entries_for("portfolio-events"), [])

    def test_partial_400_drops_only_invalid_entries_and_other_400_does_not_advance(self):
        """すべてコード 3 の部分エラー 400 だけ捨てて位置を進め、それ以外の 400 では進めない。"""
        self.init_state()
        self.append_journal(
            self.make_entry(_UID="0", _COMM="sshd", _EXE="/usr/sbin/sshd", MESSAGE="Invalid user u1 from 10.0.0.2 port 1001"),
            self.make_entry(_UID="0", _COMM="sshd", _EXE="/usr/sbin/sshd", MESSAGE="Invalid user u2 from 10.0.0.2 port 1002"),
        )

        bad_400_bodies = [
            {"error": {"code": 400, "message": "generic bad request"}},
            {
                "error": {
                    "code": 400,
                    "details": [{"@type": PARTIAL_ERRORS_TYPE, "logEntryErrors": {"0": {"code": 7}}}],
                }
            },
            {
                "error": {
                    "code": 400,
                    "details": [{"@type": PARTIAL_ERRORS_TYPE, "logEntryErrors": {"2": {"code": 3}}}],
                }
            },
            {
                "error": {
                    "code": 400,
                    "details": [{"@type": PARTIAL_ERRORS_TYPE, "logEntryErrors": {}}],
                }
            },
        ]
        for body in bad_400_bodies:
            self.mock.clear()
            self.mock.responder = (
                lambda ln, _b, resp=body: (400, resp)
                if any(n.endswith("/logs/portfolio-events") for n in ln)
                else (200, {})
            )
            res = self.run_ship()
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(len(self.mock.entries_for("portfolio-events")), 2)

        # 有効な部分エラー（index 1 がコード 3）なら位置を進め、dropped に 1 件数える。
        self.mock.clear()
        partial_ok = {
            "error": {
                "code": 400,
                "details": [{"@type": PARTIAL_ERRORS_TYPE, "logEntryErrors": {"1": {"code": 3, "message": "invalid"}}}],
            }
        }
        self.mock.responder = (
            lambda ln, _b: (400, partial_ok)
            if any(n.endswith("/logs/portfolio-events") for n in ln)
            else (200, {})
        )
        res = self.run_ship(now=BASE_NOW + 300)
        self.assertEqual(res.returncode, 0, res.stderr)
        hb = self.mock.entries_for("portfolio-heartbeat")[-1]["jsonPayload"]
        self.assertEqual(hb["dropped"], 1)

        # 位置が進んだので次はイベントなし。
        self.mock.clear()
        self.mock.responder = lambda _ln, _b: (200, {})
        res = self.run_ship(now=BASE_NOW + 300)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.mock.entries_for("portfolio-events"), [])

    def test_heartbeat_suppressed_on_30min_lag_journal_error_and_state_write_error(self):
        """未送信が 30 分超・journal 読取失敗・状態保存失敗のときはハートビートを送らない。"""
        self.init_state()
        self.append_journal(
            self.make_entry(
                ts=BASE_NOW - 1860,
                _UID="0",
                _COMM="sshd",
                _EXE="/usr/sbin/sshd",
                MESSAGE="Invalid user olduser from 10.0.0.2 port 1234",
            )
        )
        self.mock.responder = (
            lambda ln, _b: (503, {}) if any(n.endswith("/logs/portfolio-events") for n in ln) else (200, {})
        )
        res = self.run_ship(now=BASE_NOW)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.mock.entries_for("portfolio-heartbeat"), [])

        # journal 読取失敗
        self.mock.clear()
        self.mock.responder = lambda _ln, _b: (200, {})
        self.journal_exit.write_text("1\n", encoding="utf-8")
        res = self.run_ship(now=BASE_NOW + 300)
        self.assertEqual(res.returncode, 1)
        self.assertEqual(self.mock.entries_for("portfolio-heartbeat"), [])
        self.journal_exit.write_text("0\n", encoding="utf-8")

        # 状態保存失敗（state.json.tmp と同名のディレクトリを置く）
        self.mock.clear()
        blocker = self.state_dir / "state.json.tmp"
        blocker.mkdir()
        try:
            res = self.run_ship(now=BASE_NOW + 600)
            self.assertEqual(res.returncode, 1)
            self.assertEqual(self.mock.entries_for("portfolio-heartbeat"), [])
        finally:
            blocker.rmdir()

    def test_dpkg_log_rotation_partial_line_and_same_second_entries(self):
        """dpkg.log の切り替わり（.1 あり・なし）、書きかけ行、同じ秒の同じ操作で欠けも重なりもない。"""
        self.dpkg_log.write_text("2026-12-27 07:00:00 install before:amd64 <none> 1.0-1\n", encoding="utf-8")
        self.init_state()

        with self.dpkg_log.open("a", encoding="utf-8") as f:
            f.write("2026-12-27 07:30:00 install same:amd64 <none> 1.0-1\n")
            f.write("2026-12-27 07:30:00 install same:amd64 <none> 1.0-1\n")
            f.write("2026-12-27 07:30:01 status half-installed same:amd64 1.0-1\n")
            f.write("2026-12-27 07:30:02 upgrade half:amd64 1.0-1")

        res = self.run_ship(now=BASE_NOW)
        self.assertEqual(res.returncode, 0, res.stderr)
        ev1 = self.mock.entries_for("portfolio-events")
        self.assertEqual(len(ev1), 2)
        self.assertNotEqual(ev1[0]["insertId"], ev1[1]["insertId"])
        self.assertEqual(ev1[0]["jsonPayload"], {"kind": "package", "action": "install", "package": "same:amd64", "new": "1.0-1"})

        # 書きかけの行を完成させて .1 へローテーションし、新しい dpkg.log を作る。
        with self.dpkg_log.open("a", encoding="utf-8") as f:
            f.write(" 1.0-2\n")
        rotated = self.work / "dpkg.log.1"
        self.dpkg_log.rename(rotated)
        self.dpkg_log.write_text("2026-12-27 07:31:00 remove oldpkg:amd64 2.0-1 <none>\n", encoding="utf-8")

        self.mock.clear()
        res = self.run_ship(now=BASE_NOW + 300)
        self.assertEqual(res.returncode, 0, res.stderr)
        ev2 = [e["jsonPayload"] for e in self.mock.entries_for("portfolio-events")]
        self.assertEqual(
            ev2,
            [
                {"kind": "package", "action": "upgrade", "package": "half:amd64", "old": "1.0-1", "new": "1.0-2"},
                {"kind": "package", "action": "remove", "package": "oldpkg:amd64", "old": "2.0-1"},
            ],
        )
        hb = self.mock.entries_for("portfolio-heartbeat")[-1]["jsonPayload"]
        self.assertEqual(hb["lost_dpkg_files"], 0)

        # .1 を残さずに新しい inode の dpkg.log へ切り替える。
        rotated.unlink()
        fresh = self.work / "dpkg.log.fresh"
        fresh.write_text("2026-12-27 07:36:00 purge gone:amd64 3.0-1 <none>\n", encoding="utf-8")
        fresh.replace(self.dpkg_log)

        self.mock.clear()
        res = self.run_ship(now=BASE_NOW + 600)
        self.assertEqual(res.returncode, 0, res.stderr)
        ev3 = [e["jsonPayload"] for e in self.mock.entries_for("portfolio-events")]
        self.assertEqual(ev3, [{"kind": "package", "action": "purge", "package": "gone:amd64", "old": "3.0-1"}])
        hb = self.mock.entries_for("portfolio-heartbeat")[-1]["jsonPayload"]
        self.assertEqual(hb["lost_dpkg_files"], 1)

    def test_journal_seqnum_gap_is_reported_in_heartbeat(self):
        """journal の連番が飛んだときだけ欠損件数をハートビートに載せる。"""
        self.append_journal(self.make_entry(seqnum=10, seqnum_id="boot-a", MESSAGE="init"))
        self.init_state()
        self.append_journal(
            self.make_entry(seqnum=15, seqnum_id="boot-a", MESSAGE="after gap"),
            self.make_entry(seqnum=100, seqnum_id="boot-b", MESSAGE="new seqnum id"),
        )
        res = self.run_ship(now=BASE_NOW)
        self.assertEqual(res.returncode, 0, res.stderr)
        hb1 = self.mock.entries_for("portfolio-heartbeat")[-1]["jsonPayload"]
        self.assertEqual(hb1["lost"], 4)

        # ハートビート送信後は 0 に戻る。
        self.mock.clear()
        res = self.run_ship(now=BASE_NOW + 300)
        self.assertEqual(res.returncode, 0, res.stderr)
        hb2 = self.mock.entries_for("portfolio-heartbeat")[-1]["jsonPayload"]
        self.assertEqual(hb2["lost"], 0)

    def test_daily_summary_sent_once_and_redacts_indented_urls_and_long_tokens(self):
        """毎日の要約が 1 日 1 回だけ送られ、字下げ行・URL・長い英数字列が入らない。"""
        self.init_state()
        self.append_journal(
            self.make_entry(
                _UID="0",
                _SYSTEMD_UNIT="portfolio-health.service",
                MESSAGE="portfolio-health: [OK] パッケージ一覧の取得: 最後の成功は約 1 時間前",
            ),
            self.make_entry(
                _UID="0",
                _SYSTEMD_UNIT="portfolio-health.service",
                MESSAGE="portfolio-health: [NG] 更新の失敗: https://example.invalid/secret?a=1 tok_1234567890abcdef12 portfolio-cert-check",
            ),
            self.make_entry(
                _UID="0",
                _SYSTEMD_UNIT="portfolio-health.service",
                MESSAGE="portfolio-health:   2026-12-27 06:00:00 ERROR indented_secret_line",
            ),
            self.make_entry(
                _UID="0",
                _SYSTEMD_UNIT="portfolio-health.service",
                MESSAGE="portfolio-health: OK: 1 / 要確認: 0 / NG: 1",
            ),
            self.make_entry(
                _UID="0",
                _SYSTEMD_UNIT="portfolio-cert-check.service",
                MESSAGE="portfolio-cert-check: [OK] /etc/ssl/portfolio/origin.crt: 残り 100 日",
            ),
            self.make_entry(
                _UID="0",
                _SYSTEMD_UNIT="portfolio-cert-check.service",
                MESSAGE="portfolio-cert-check: OK: 1 / 要確認: 0 / NG: 0",
            ),
        )
        res = self.run_ship(now=BASE_NOW)
        self.assertEqual(res.returncode, 0, res.stderr)

        dailies = self.mock.entries_for("portfolio-daily")
        self.assertEqual(len(dailies), 1)
        payload = dailies[0]["jsonPayload"]
        self.assertEqual(payload["date"], "2026-12-27")
        self.assertNotIn("missing", payload)
        self.assertEqual(payload["health"]["ok"], 1)
        self.assertEqual(payload["health"]["ng"], 1)
        self.assertEqual(len(payload["health"]["lines"]), 2)
        self.assertEqual(payload["cert_check"]["ok"], 1)
        self.assertEqual(payload["mem_available_min_mib"], 512)
        self.assertEqual(payload["swap_used_max_mib"], 64)

        serialized = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("indented_secret_line", serialized)
        self.assertNotIn("https://example.invalid", serialized)
        self.assertNotIn("tok_1234567890abcdef12", serialized)
        self.assertIn("[伏せ字]", serialized)
        self.assertIn("portfolio-cert-check", serialized)

        # 同じ日の 2 回目の実行では要約を再送しない。
        self.mock.clear()
        res = self.run_ship(now=BASE_NOW + 60)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.mock.entries_for("portfolio-daily"), [])

    def test_daily_summary_redacts_ips_before_truncating_and_keeps_times_and_versions(self):
        """毎日の要約では IPv4・IPv6 のアドレスと範囲を切り詰める前に伏せ、時刻・日付・件数・バージョン番号は残す。"""
        self.init_state()
        padding = "あ" * 285
        self.append_journal(
            self.make_entry(
                _UID="0",
                _SYSTEMD_UNIT="portfolio-health.service",
                MESSAGE=(
                    "portfolio-health: [NG] Cloudflare の IP アドレスの一覧: "
                    "2026-12-28 07:20:00 1.2.3 3 件 "
                    "2001:db8:a::/48, 2001:db8:b::1, 10.0.0.1, 10.0.0.0/24 "
                    "2001:db8::1. 2001:db8::2: 2001:db8:d::: tail"
                ),
            ),
            self.make_entry(
                _UID="0",
                _SYSTEMD_UNIT="portfolio-health.service",
                MESSAGE=f"portfolio-health: [NG] 境界: {padding}2001:db8:c::/48",
            ),
            self.make_entry(
                _UID="0",
                _SYSTEMD_UNIT="portfolio-health.service",
                MESSAGE="portfolio-health: OK: 0 / 要確認: 0 / NG: 2",
            ),
            self.make_entry(
                _UID="0",
                _SYSTEMD_UNIT="portfolio-cert-check.service",
                MESSAGE="portfolio-cert-check: OK: 0 / 要確認: 0 / NG: 0",
            ),
        )
        res = self.run_ship(now=BASE_NOW)
        self.assertEqual(res.returncode, 0, res.stderr)
        lines = self.mock.entries_for("portfolio-daily")[0]["jsonPayload"]["health"]["lines"]
        self.assertIn("2026-12-28", lines[0])
        self.assertIn("07:20:00", lines[0])
        self.assertIn("1.2.3", lines[0])
        self.assertIn("3 件", lines[0])
        for ip_text in ("2001:db8", "10.0.0"):
            self.assertNotIn(ip_text, lines[0])
            self.assertNotIn(ip_text, lines[1])
        self.assertIn("[伏せ字]", lines[0])
        self.assertIn("[伏せ字]", lines[1])

    def test_boot_and_shutdown_are_sent(self):
        """起動の完了は systemd、シャットダウンの開始は systemd-logind の記録から送る。"""
        self.init_state()
        self.append_journal(
            self.make_entry(
                _UID="0",
                _COMM="systemd-logind",
                _SYSTEMD_UNIT="systemd-logind.service",
                _BOOT_ID="a" * 32,
                MESSAGE_ID="98268866d1d54a499c4e98921d93bc40",
                MESSAGE="System is rebooting.",
            ),
            self.make_entry(
                _UID="0",
                _PID="1",
                _COMM="systemd",
                _BOOT_ID="b" * 32,
                MESSAGE_ID="b07a249cd024414a82dd00cd181378ff",
                MESSAGE="Startup finished.",
            ),
        )
        res = self.run_ship()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(
            [e["jsonPayload"] for e in self.mock.entries_for("portfolio-events")],
            [
                {"kind": "boot", "event": "shutdown", "boot_id": "a" * 32},
                {"kind": "boot", "event": "started", "boot_id": "b" * 32},
            ],
        )

    def test_self_logs_are_excluded(self):
        """portfolio-log-ship 自身の記録を送らない。"""
        self.init_state()
        self.append_journal(
            self.make_entry(
                _UID="0",
                _SYSTEMD_UNIT="portfolio-log-ship.service",
                _COMM="sshd",
                _EXE="/usr/sbin/sshd",
                MESSAGE="Invalid user ghost from 10.0.0.2 port 22",
            ),
            self.make_entry(
                _PID="1",
                _COMM="systemd",
                MESSAGE_ID=SYSTEMD_FAILED_ID,
                UNIT="portfolio-log-ship.service",
                UNIT_RESULT="exit-code",
            ),
            self.make_entry(
                _PID="1",
                _COMM="systemd",
                MESSAGE_ID=SYSTEMD_FAILED_ID,
                UNIT="portfolio-log-ship.timer",
                UNIT_RESULT="exit-code",
            ),
        )
        res = self.run_ship(now=BASE_NOW)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.mock.entries_for("portfolio-events"), [])

    def test_ten_thousand_lines_caps_at_500_events_per_run_and_continues(self):
        """10,000 行を読ませても 1 回で送るのは 500 件までで、続きを次の回に送る。"""
        self.init_state()
        entries = []
        for i in range(600):
            entries.append(
                self.make_entry(
                    ts=BASE_NOW,
                    _UID="0",
                    _COMM="sshd",
                    _EXE="/usr/sbin/sshd",
                    MESSAGE=f"Invalid user user{i} from 10.0.0.2 port {10000 + i}",
                )
            )
        for i in range(9300):
            entries.append(self.make_entry(ts=BASE_NOW, _COMM="nginx", MESSAGE=f"access {i}"))
        for i in range(600, 700):
            entries.append(
                self.make_entry(
                    ts=BASE_NOW,
                    _UID="0",
                    _COMM="sshd",
                    _EXE="/usr/sbin/sshd",
                    MESSAGE=f"Invalid user user{i} from 10.0.0.2 port {10000 + i}",
                )
            )
        self.assertEqual(len(entries), 10000)
        self.append_journal(*entries)

        sent_users = []
        per_run_counts = []
        for step in range(4):
            self.mock.clear()
            res = self.run_ship(now=BASE_NOW + step)
            self.assertEqual(res.returncode, 0, res.stderr)
            batch = self.mock.entries_for("portfolio-events")
            self.assertLessEqual(len(batch), 500)
            per_run_counts.append(len(batch))
            sent_users.extend(e["jsonPayload"]["user"] for e in batch)

        self.assertEqual(per_run_counts[0], 500)
        self.assertEqual(per_run_counts[1], 100)
        self.assertEqual(per_run_counts[2], 100)
        self.assertEqual(per_run_counts[3], 0)
        self.assertEqual(sent_users, [f"user{i}" for i in range(700)])

    def test_login_events_include_boot_id(self):
        """login のすべての種類（sshd・console・logind）に _BOOT_ID から boot_id を付ける。"""
        self.init_state()
        boot = "c" * 32
        self.append_journal(
            self.make_entry(
                _UID="0",
                _COMM="sshd",
                _EXE="/usr/sbin/sshd",
                _PID="10",
                _BOOT_ID=boot,
                MESSAGE="Accepted publickey for alice from 10.0.0.2 port 50001 ssh2: ED25519 SHA256:key1",
            ),
            self.make_entry(
                _UID="0",
                _COMM="sshd",
                _EXE="/usr/sbin/sshd",
                _PID="11",
                _BOOT_ID=boot,
                MESSAGE="Failed password for bob from 10.0.0.2 port 50002 ssh2",
            ),
            self.make_entry(
                _UID="0",
                _COMM="sshd",
                _EXE="/usr/sbin/sshd",
                _PID="12",
                _BOOT_ID=boot,
                MESSAGE="Invalid user mallory from 10.0.0.2 port 50003",
            ),
            self.make_entry(
                _UID="0",
                _COMM="sshd",
                _EXE="/usr/sbin/sshd",
                _PID="10",
                _BOOT_ID=boot,
                MESSAGE="pam_unix(sshd:session): session opened for user alice(uid=1000) by (uid=0)",
            ),
            self.make_entry(
                _UID="0",
                _COMM="sshd",
                _EXE="/usr/sbin/sshd",
                _PID="10",
                _BOOT_ID=boot,
                MESSAGE="pam_unix(sshd:session): session closed for user alice",
            ),
            self.make_entry(
                _UID="0",
                _COMM="login",
                _EXE="/usr/bin/login",
                _PID="20",
                _BOOT_ID=boot,
                MESSAGE="FAILED LOGIN (1) on '/dev/ttyS0' FOR 'root', Authentication failure",
            ),
            self.make_entry(
                _UID="0",
                _COMM="login",
                _EXE="/usr/bin/login",
                _PID="21",
                _BOOT_ID=boot,
                MESSAGE="pam_unix(login:session): session opened for user root(uid=0) by LOGIN(uid=0)",
            ),
            self.make_entry(
                _UID="0",
                _SYSTEMD_UNIT="systemd-logind.service",
                _BOOT_ID=boot,
                MESSAGE_ID="8d45620c1a4348dbb17410da57c60c66",
                USER_ID="alice",
                SESSION_ID="1",
            ),
            self.make_entry(
                _UID="0",
                _SYSTEMD_UNIT="systemd-logind.service",
                _BOOT_ID=boot,
                MESSAGE_ID="3354939424b4456d9802ca8333ed424a",
                USER_ID="alice",
                SESSION_ID="1",
            ),
        )
        res = self.run_ship()
        self.assertEqual(res.returncode, 0, res.stderr)
        events = [e["jsonPayload"] for e in self.mock.entries_for("portfolio-events")]
        self.assertEqual(len(events), 9)
        for ev in events:
            self.assertEqual(ev["kind"], "login")
            self.assertEqual(ev["boot_id"], boot)

    def test_file_watch_json_fields_legacy_lines_and_invalid_json(self):
        """file イベントの行末 JSON を読み取って since を RFC 3339 に直し、旧形式も読め、不正な JSON は unparsed にする。"""
        self.init_state()
        since_ts = int(datetime(2026, 12, 27, 8, 44, 9, tzinfo=timezone.utc).timestamp())
        fw = {"_UID": "0", "_SYSTEMD_UNIT": "portfolio-file-watch.service"}
        self.append_journal(
            self.make_entry(
                **fw,
                MESSAGE=(
                    f'portfolio-file-watch: 変更: /etc/nginx/nginx.conf '
                    f'{{"type":"file","check":"match","package":"nginx-common","since":{since_ts}}}'
                ),
            ),
            self.make_entry(
                **fw,
                MESSAGE=(
                    f'portfolio-file-watch: 変更: /etc/passwd '
                    f'{{"type":"file","check":"none","since":{since_ts},"accounts":"added"}}'
                ),
            ),
            self.make_entry(
                **fw,
                MESSAGE='portfolio-file-watch: 追加: /etc/cron.d/a?（表示を一部変更） {"type":"file","check":"busy"}',
            ),
            self.make_entry(
                **fw,
                MESSAGE='portfolio-file-watch: 変更: /home/alice/.ssh/authorized_keys（読み取れません） {"type":"other","check":"unknown"}',
            ),
            self.make_entry(
                **fw,
                MESSAGE="portfolio-file-watch: 削除: /etc/cron.d/legacy",
            ),
            # 不正な JSON や許可されていない項目・値は unparsed にする。
            self.make_entry(**fw, MESSAGE="portfolio-file-watch: 変更: /etc/nginx/nginx.conf {broken"),
            self.make_entry(
                **fw,
                MESSAGE='portfolio-file-watch: 変更: /etc/nginx/nginx.conf {"type":"file","check":"match","extra":1}',
            ),
            self.make_entry(
                **fw,
                MESSAGE='portfolio-file-watch: 変更: /etc/nginx/nginx.conf {"type":"file","check":"bogus"}',
            ),
            self.make_entry(
                **fw,
                MESSAGE='portfolio-file-watch: 変更: /etc/nginx/nginx.conf {"type":[],"check":"match"}',
            ),
            self.make_entry(
                **fw,
                MESSAGE='portfolio-file-watch: 変更: /etc/nginx/nginx.conf {"type":"file","check":"match","since":true}',
            ),
            self.make_entry(
                **fw,
                MESSAGE='portfolio-file-watch: 変更: /etc/nginx/nginx.conf {"type":"file","check":"match","accounts":"bad"}',
            ),
            self.make_entry(
                **fw,
                MESSAGE='portfolio-file-watch: 変更: /etc/nginx/nginx.conf {"type":"file","check":"match","package":"nginx:amd64"}',
            ),
        )
        res = self.run_ship()
        self.assertEqual(res.returncode, 0, res.stderr)
        events = [e["jsonPayload"] for e in self.mock.entries_for("portfolio-events")]
        self.assertEqual(
            events,
            [
                {
                    "kind": "file",
                    "change": "modified",
                    "path": "/etc/nginx/nginx.conf",
                    "type": "file",
                    "check": "match",
                    "package": "nginx-common",
                    "since": "2026-12-27T08:44:09Z",
                },
                {
                    "kind": "file",
                    "change": "modified",
                    "path": "/etc/passwd",
                    "type": "file",
                    "check": "none",
                    "since": "2026-12-27T08:44:09Z",
                    "accounts": "added",
                },
                {
                    "kind": "file",
                    "change": "added",
                    "path": "/etc/cron.d/a?",
                    "type": "file",
                    "check": "busy",
                },
                {
                    "kind": "file",
                    "change": "modified",
                    "path": "/home/alice/.ssh/authorized_keys",
                    "type": "other",
                    "check": "unknown",
                },
                {
                    "kind": "file",
                    "change": "deleted",
                    "path": "/etc/cron.d/legacy",
                },
            ],
        )
        hb = self.mock.entries_for("portfolio-heartbeat")[-1]["jsonPayload"]
        self.assertEqual(hb["unparsed"], 7)
        self.assertEqual(hb["unparsed_by_kind"], {"file": 7})

    def test_heartbeat_unparsed_by_kind_and_legacy_state_compatibility(self):
        """unparsed_by_kind は 4 種類だけを集計して送信後に 0 に戻し、旧形式の state.json も基準を作り直さずに読める。"""
        self.init_state()
        state_file = self.state_dir / "state.json"
        legacy = json.loads(state_file.read_text(encoding="utf-8"))
        legacy["counts"].pop("unparsed_by_kind", None)
        state_file.write_text(json.dumps(legacy), encoding="utf-8")

        res = self.run_ship(now=BASE_NOW)
        self.assertEqual(res.returncode, 0, res.stderr)
        hb0 = self.mock.entries_for("portfolio-heartbeat")[-1]["jsonPayload"]
        self.assertEqual(hb0["unparsed_by_kind"], {})

        self.mock.clear()
        self.append_journal(
            # login のうち unparsed_by_kind に数える 3 系統
            self.make_entry(
                _UID="0", _COMM="sshd", _EXE="/usr/sbin/sshd", MESSAGE="Accepted unexpected format"
            ),
            self.make_entry(
                _UID="0", _COMM="sshd", _EXE="/usr/sbin/sshd", MESSAGE="pam_unix(sshd:session): session unexpected"
            ),
            self.make_entry(
                _UID="0", _COMM="login", _EXE="/usr/bin/login", MESSAGE="pam_unix(login:session): session unexpected"
            ),
            # 失敗ログインと非文字列 MESSAGE は unparsed にだけ数え、unparsed_by_kind には数えない
            self.make_entry(
                _UID="0", _COMM="sshd", _EXE="/usr/sbin/sshd", MESSAGE="Failed unexpected format"
            ),
            self.make_entry(
                _UID="0", _COMM="sshd", _EXE="/usr/sbin/sshd", MESSAGE="Invalid user unexpected"
            ),
            self.make_entry(
                _UID="0", _COMM="login", _EXE="/usr/bin/login", MESSAGE="FAILED LOGIN unexpected"
            ),
            self.make_entry(
                _UID="0", _COMM="sshd", _EXE="/usr/sbin/sshd", MESSAGE=[65, 99, 99]
            ),
            # file・deploy・sudo
            self.make_entry(
                _UID="0",
                _SYSTEMD_UNIT="portfolio-file-watch.service",
                MESSAGE="portfolio-file-watch: 追加: /etc/cron.d/x {bad",
            ),
            self.make_entry(
                _SYSTEMD_UNIT="portfolio-deploy.service",
                _COMM="portfolio-deplo",
                _EXE="/usr/local/bin/portfolio-deploy",
                MESSAGE=f"12-{'a' * 40}: unexpected deploy line",
            ),
            self.make_entry(
                _COMM="sudo", _EXE="/usr/bin/sudo", MESSAGE="unparseable COMMAND=/bin/true"
            ),
        )
        with self.dpkg_log.open("a", encoding="utf-8") as f:
            f.write("2026-12-27 07:35:00 install broken_line\n")

        res = self.run_ship(now=BASE_NOW + 300)
        self.assertEqual(res.returncode, 0, res.stderr)
        hb1 = self.mock.entries_for("portfolio-heartbeat")[-1]["jsonPayload"]
        self.assertEqual(hb1["unparsed"], 11)
        self.assertEqual(hb1["unparsed_by_kind"], {"login": 3, "file": 1, "package": 1, "deploy": 1})

        # 次のハートビートでは 0 に戻り、空のオブジェクトになる。
        self.mock.clear()
        res = self.run_ship(now=BASE_NOW + 600)
        self.assertEqual(res.returncode, 0, res.stderr)
        hb2 = self.mock.entries_for("portfolio-heartbeat")[-1]["jsonPayload"]
        self.assertEqual(hb2["unparsed"], 0)
        self.assertEqual(hb2["unparsed_by_kind"], {})


if __name__ == "__main__":
    unittest.main()
