"""portfolio-file-watch.py のテスト。Linux で root として実行する。

    sudo python3 -B infra/server/file-watch/tests/test_file_watch.py

一時ディレクトリを対象のルートにし、送信のコマンドは標準入力をファイルに保存するスクリプトに替える。
"""

import fcntl
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROGRAM = Path(__file__).resolve().parents[1] / "portfolio-file-watch.py"
NOBODY = 65534

SNAP_UNIT = """\
[Unit]
Description=Mount unit for {name}, revision {revision}
After=snapd.mounts-pre.target
Before=snapd.mounts.target

[Mount]
What=/var/lib/snapd/snaps/{name}_{revision}.snap
Where=/snap/{name}/{revision}
Type=squashfs
Options=nodev,ro,x-gdu.hide,x-gvfs-hide
LazyUnmount=yes

[Install]
WantedBy=snapd.mounts.target
WantedBy=multi-user.target
"""


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux でだけ動く")
class FileWatchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.geteuid() != 0:
            raise RuntimeError("root で実行してください")

    def setUp(self):
        old_umask = os.umask(0o022)
        self.addCleanup(os.umask, old_umask)
        self.work = Path(tempfile.mkdtemp(prefix="file-watch-test."))
        self.addCleanup(shutil.rmtree, self.work)
        # 一般ユーザーの子プロセスからも、プログラムと対象のルートに入れるようにする。
        self.work.chmod(0o755)
        self.program = self.work / "portfolio-file-watch.py"
        shutil.copyfile(PROGRAM, self.program)
        self.root = self.work / "root"
        self.state = self.work / "state"
        self.state.mkdir(mode=0o700)
        self.runtime = self.work / "runtime"
        self.runtime.mkdir(mode=0o700)
        self.sent = self.work / "sent"
        self.sent.mkdir()
        self.notify = self.work / "notify.sh"
        self.set_notify("exit 0")

        for directory in (
            "etc/cron.d",
            "etc/credstore",
            "etc/nginx/conf.d",
            "etc/ssh",
            "etc/systemd/system/multi-user.target.wants",
            "etc/systemd/system/snapd.mounts.target.wants",
            "home/alice/.ssh",
            "root",
        ):
            (self.root / directory).mkdir(parents=True)
        self.write("etc/ssh/sshd_config", "PermitRootLogin no\n")
        self.write("etc/passwd", "root:x:0:0::/root:/bin/bash\n")
        self.write("etc/credstore/slack-relay-key", "secret-value-1")
        self.write("home/alice/.ssh/authorized_keys", "ssh-ed25519 AAAA alice\n")

    # --- 準備と実行 ---

    def path(self, name):
        return self.root / name

    def write(self, name, text):
        self.path(name).write_text(text, encoding="utf-8")

    def set_notify(self, after_save):
        """標準入力を 1 通ごとに保存してから、after_save を実行する送信コマンドに替える。"""
        self.notify.write_text(
            f'#!/bin/sh\ncat > "{self.sent}/$(ls "{self.sent}" | wc -l)"\n{after_save}\n', encoding="utf-8"
        )
        self.notify.chmod(0o755)

    def run_program(self, *args, **kwargs):
        return subprocess.run(
            [
                sys.executable,
                "-I",
                self.program,
                "--root",
                self.root,
                "--state-dir",
                self.state,
                "--runtime-dir",
                self.runtime,
                "--notify",
                self.notify,
                *args,
            ],
            capture_output=True,
            encoding="utf-8",
            check=False,
            **kwargs,
        )

    def init(self, **kwargs):
        result = self.run_program("--init", **kwargs)
        self.assertEqual(result.returncode, 0, result.stderr)

    def watch(self, expected=0, **kwargs):
        result = self.run_program(**kwargs)
        self.assertEqual(result.returncode, expected, result.stderr)
        return result.stdout + result.stderr

    def messages(self):
        return [(self.sent / str(i)).read_text(encoding="utf-8") for i in range(len(list(self.sent.iterdir())))]

    def changes(self, message):
        """通知の「変更の一覧」の行を返す。"""
        return message.split("変更の一覧:\n", 1)[1].split("\n注意: ", 1)[0].split("\n")

    def parse_change_logs(self, output):
        """変更ログの各行から (種類, 表示パス, JSON dict) の一覧を返す。"""
        entries = []
        for line in output.splitlines():
            for kind in ("追加", "変更", "削除"):
                prefix = f"portfolio-file-watch: {kind}: "
                if line.startswith(prefix):
                    rest = line[len(prefix) :]
                    shown, raw_json = rest.split(" ", 1)
                    self.assertTrue(raw_json.isascii(), raw_json)
                    self.assertNotIn(" ", raw_json)
                    entries.append((kind, shown, json.loads(raw_json)))
                    break
        return entries

    def setup_dpkg_dirs(self):
        for rel in (
            "var/lib/dpkg/info",
            "var/lib/ucf",
            "var/lib/systemd/deb-systemd-helper-enabled",
        ):
            self.path(rel).mkdir(parents=True, exist_ok=True)
        self.write("var/lib/dpkg/lock", "")
        self.write("var/lib/dpkg/status", "")

    def md5_of(self, text):
        return hashlib.md5(text.encode("utf-8")).hexdigest()

    def pass_five_minutes(self):
        """最後に通知を送った時刻を 5 分前にする。"""
        file = self.state / "state.json"
        state = json.loads(file.read_text(encoding="utf-8"))
        state["last_sent"] -= 300
        file.write_text(json.dumps(state), encoding="utf-8")
        sent = self.runtime / "last-sent"
        os.utime(sent, (sent.stat().st_mtime - 300,) * 2)

    # --- 守る決まり ---

    def test_no_change_sends_nothing(self):
        """変更がなければ、通知もログも出さず、成功の時刻だけを更新する。"""
        self.init()
        self.assertEqual(self.watch(), "")
        self.assertEqual(self.messages(), [])
        self.assertTrue((self.state / "last-success").exists())

    def test_each_kind_of_change_is_sent(self):
        """追加、削除、中身、権限、リンク先の変更を、サブディレクトリの中も含めて通知する。"""
        self.write("etc/cron.d/removed", "x")
        self.write("etc/nginx/conf.d/site.conf", "before")
        self.write("etc/nginx/nginx.conf", "same")
        self.path("etc/systemd/system/a.service").symlink_to("/lib/a.service")
        self.init()

        self.write("etc/cron.d/added", "x")
        self.path("etc/cron.d/removed").unlink()
        self.write("etc/nginx/conf.d/site.conf", "after!")
        self.path("etc/nginx/nginx.conf").chmod(0o4644)
        self.path("etc/systemd/system/a.service").unlink()
        self.path("etc/systemd/system/a.service").symlink_to("/tmp/a.service")
        self.watch()

        (message,) = self.messages()
        self.assertIn("重要なファイルの変更が 5 件見つかりました", message)
        self.assertEqual(
            self.changes(message),
            [
                "- 追加: /etc/cron.d/added",
                "- 削除: /etc/cron.d/removed",
                "- 変更: /etc/nginx/conf.d/site.conf",
                "- 変更: /etc/nginx/nginx.conf",
                "- 変更: /etc/systemd/system/a.service",
            ],
        )

    def test_changes_within_five_minutes_are_grouped(self):
        """最初の変更はすぐに送り、その後 5 分以内の変更は、5 分たった実行で 1 通にまとめる。"""
        self.init()
        self.write("etc/cron.d/first", "x")
        self.watch()
        self.assertEqual(len(self.messages()), 1)

        self.write("etc/cron.d/second", "x")
        self.watch()
        self.write("etc/cron.d/third", "x")
        self.watch()
        self.assertEqual(len(self.messages()), 1)

        self.pass_five_minutes()
        self.watch()
        self.assertEqual(len(self.messages()), 2)
        self.assertEqual(
            self.changes(self.messages()[1]), ["- 追加: /etc/cron.d/second", "- 追加: /etc/cron.d/third"]
        )

    def test_same_change_is_sent_once(self):
        """通知した変更は、5 分たっても繰り返し通知しない。"""
        self.init()
        self.write("etc/cron.d/added", "x")
        self.watch()
        self.pass_five_minutes()
        self.assertEqual(self.watch(), "")
        self.assertEqual(len(self.messages()), 1)

    def test_reverted_change_is_sent(self):
        """まとめている間に元に戻った変更も、通知に入れる。"""
        self.init()
        self.write("etc/cron.d/first", "x")
        self.watch()
        self.write("etc/cron.d/reverted", "x")
        self.watch()
        self.path("etc/cron.d/reverted").unlink()
        self.watch()
        self.pass_five_minutes()
        self.watch()
        self.assertEqual(self.changes(self.messages()[1]), ["- 変更後に元に戻った: /etc/cron.d/reverted"])

    def test_failed_notification_is_retried(self):
        """送信に失敗したら終了コード 3 で終わり、成功の時刻を更新せず、次の実行で同じ変更を送り直す。"""
        self.init()
        self.write("etc/cron.d/added", "x")
        self.set_notify("exit 1")
        self.watch(expected=3)
        self.assertFalse((self.state / "last-success").exists())

        self.set_notify("exit 0")
        self.watch()
        failed, retried = self.messages()
        self.assertEqual(self.changes(failed), ["- 追加: /etc/cron.d/added"])
        self.assertEqual(self.changes(retried), ["- 追加: /etc/cron.d/added"])

    def test_missing_or_broken_baseline_is_an_error(self):
        """基準がないか壊れていれば、エラーで終わり、今の状態を基準にしない。"""
        file = self.state / "state.json"
        self.watch(expected=1)
        self.assertFalse(file.exists())

        for broken in ("", "{", "{}", '{"version": 1, "baseline": []}'):
            with self.subTest(broken=broken):
                file.write_text(broken, encoding="utf-8")
                self.watch(expected=1)
                self.assertEqual(self.run_program("--init").returncode, 1)
                self.assertEqual(file.read_text(encoding="utf-8"), broken)
        # 監視のエラーは通知されるが、変更の通知は送らない。
        self.assertNotIn("変更の一覧", "".join(self.messages()))

    def test_replaced_secret_is_sent(self):
        """credstore のファイルを同じ長さの値に替え、更新日時を元に戻しても通知する。"""
        self.init()
        secret = self.path("etc/credstore/slack-relay-key")
        before = secret.stat()
        self.write("etc/credstore/slack-relay-key", "secret-value-2")
        os.utime(secret, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = secret.stat()
        self.assertEqual((after.st_size, after.st_mtime_ns), (before.st_size, before.st_mtime_ns))
        self.watch()
        self.assertEqual(self.changes(self.messages()[0]), ["- 変更: /etc/credstore/slack-relay-key"])

    def test_huge_file_does_not_stop_the_watch(self):
        """巨大な authorized_keys を置かれても、走査を続けて変更として通知する。"""
        self.init()
        keys = self.path("home/alice/.ssh/authorized_keys")
        os.truncate(keys, 1 << 40)
        self.watch(timeout=10)
        self.assertEqual(self.changes(self.messages()[0]), ["- 変更: /home/alice/.ssh/authorized_keys"])
        self.pass_five_minutes()
        self.assertEqual(self.watch(timeout=10), "")

    def test_unreadable_home_does_not_stop_the_watch(self):
        """authorized_keys を読めなくされても、その変更と、ほかの対象の変更を通知する。"""
        self.init()
        keys = self.path("home/alice/.ssh/authorized_keys")
        with open(keys, "r+b") as f:
            fcntl.fcntl(f, fcntl.F_SETSIG, signal.SIGURG)
            fcntl.fcntl(f, fcntl.F_SETLEASE, fcntl.F_WRLCK)
            self.write("etc/cron.d/added", "x")
            self.watch()
        self.assertEqual(
            self.changes(self.messages()[0]),
            ["- 追加: /etc/cron.d/added", "- 変更: /home/alice/.ssh/authorized_keys"],
        )

    def test_change_is_sent_even_if_the_state_cannot_be_saved(self):
        """状態を保存できなくても通知し、同じ通知を 5 分より短い間隔で繰り返さない。"""
        self.init()
        # 一時ファイルと同じ名前のディレクトリを置いて、保存を失敗させる。
        (self.state / "state.json.tmp").mkdir()
        self.write("etc/cron.d/added", "x")
        self.watch(expected=1)
        self.assertEqual(self.changes(self.messages()[0]), ["- 追加: /etc/cron.d/added"])
        self.watch(expected=1)
        self.assertEqual(len(self.messages()), 1)

    def test_repeated_errors_are_sent_once(self):
        """監視のエラーは、3 回続いたら 1 回だけ通知し、直って再び 3 回続いたら、もう一度通知する。"""
        file = self.state / "state.json"
        broken = self.state / "broken"
        self.init()
        for sent in (1, 2):
            file.rename(broken)
            for _ in range(3):
                self.watch(expected=1)
            self.assertEqual(len(self.messages()), sent - 1)
            for _ in range(3):
                self.watch(expected=1)
            self.assertEqual(len(self.messages()), sent)
            self.assertIn("基準（state.json）がありません", self.messages()[-1])
            broken.rename(file)
            self.watch()
        self.assertEqual(len(self.messages()), 2)

    def test_change_and_error_are_sent_without_the_lock(self):
        """ディスクが読み取り専用のときなど、ロックを取れなくても、変更と監視のエラーを通知する。"""
        self.init()
        (self.state / "lock").unlink()
        (self.state / "lock").mkdir()
        self.write("etc/cron.d/added", "x")
        for _ in range(4):
            self.watch(expected=1)
        change, error = self.messages()
        self.assertEqual(self.changes(change), ["- 追加: /etc/cron.d/added"])
        self.assertIn("ロックを取れません", error)

    def test_leftover_of_an_interrupted_notification_is_removed(self):
        """送信を打ち切ったときに残った、認証キーの入った一時ファイルは、次の実行で消す。"""
        self.init()
        leftover = self.runtime / "portfolio-notify.abc"
        leftover.touch()
        self.watch()
        self.assertFalse(leftover.exists())

    def test_contents_and_hashes_are_not_exposed(self):
        """通知とログに、ファイルの中身とハッシュ値を出さない。"""
        self.init()
        text = "content-marker\n"
        self.write("etc/cron.d/added", text)
        self.write("etc/credstore/slack-relay-key", text)
        output = self.watch() + self.messages()[0]
        self.assertIn("/etc/cron.d/added", output)
        self.assertNotIn("content-marker", output)
        self.assertNotIn(hashlib.sha256(text.encode()).hexdigest(), output)

    def test_secrets_are_not_opened(self):
        """credstore の中身と、.ssh の authorized_keys のほかのファイルは、読む権限がなくても走査できる。"""
        self.write("home/alice/.ssh/id_ed25519", "private")
        secrets = [self.path("home/alice/.ssh/id_ed25519"), self.path("etc/credstore/slack-relay-key")]
        user = {"user": NOBODY, "group": NOBODY, "extra_groups": []}
        for secret in secrets:
            secret.chmod(0o600)
            opened = subprocess.run(
                ["cat", secret], capture_output=True, check=False, env={**os.environ, "LC_ALL": "C"}, **user
            )
            self.assertNotEqual(opened.returncode, 0)
            self.assertIn(b"Permission denied", opened.stderr)
        for directory in (self.state, self.runtime, self.sent):
            os.chown(directory, NOBODY, NOBODY)

        self.init(**user)
        secrets[1].chmod(0o400)
        self.write("home/alice/.ssh/authorized_keys", "ssh-ed25519 BBBB mallory\n")
        self.watch(**user)
        self.assertEqual(
            self.changes(self.messages()[0]),
            ["- 変更: /etc/credstore/slack-relay-key", "- 変更: /home/alice/.ssh/authorized_keys"],
        )

    def test_only_exact_snap_mount_units_are_ignored(self):
        """決まった形の snap のマウントユニットとリンクは通知せず、少しでも違うものは通知する。"""
        self.init()
        system = "etc/systemd/system"

        def add_link(wants, name, target):
            self.path(f"{system}/{wants}/{name}").symlink_to(target)

        good = r"snap-hello\x2dworld-29.mount"
        self.write(f"{system}/{good}", SNAP_UNIT.format(name="hello-world", revision="29"))
        add_link("multi-user.target.wants", good, f"/{system}/{good}")
        add_link("snapd.mounts.target.wants", good, f"/{system}/{good}")
        self.assertEqual(self.watch(), "")

        unit = SNAP_UNIT.format(name="lxd", revision="1")
        # 1 行多い、値が 1 つだけ違う、権限が違う、名前が Where= と合わない。
        self.write(f"{system}/snap-lxd-1.mount", unit + "ExecStart=/tmp/x\n")
        self.write(f"{system}/snap-lxd-2.mount", SNAP_UNIT.format(name="lxd", revision="2").replace("lxd_2", "lxd_3"))
        self.write(f"{system}/snap-lxd-4.mount", SNAP_UNIT.format(name="lxd", revision="4"))
        self.path(f"{system}/snap-lxd-4.mount").chmod(0o666)
        self.write(f"{system}/snap-other-1.mount", unit)
        # 除かれないユニットへのリンクと、リンク先が違うリンク。
        add_link("multi-user.target.wants", "snap-lxd-1.mount", f"/{system}/snap-lxd-1.mount")
        self.path(f"{system}/snapd.mounts.target.wants/{good}").unlink()
        add_link("snapd.mounts.target.wants", good, "/tmp/evil.mount")
        self.watch()
        self.assertEqual(
            self.changes(self.messages()[0]),
            [
                f"- 追加: /{system}/multi-user.target.wants/snap-lxd-1.mount",
                f"- 追加: /{system}/snap-lxd-1.mount",
                f"- 追加: /{system}/snap-lxd-2.mount",
                f"- 追加: /{system}/snap-lxd-4.mount",
                f"- 追加: /{system}/snap-other-1.mount",
                f"- 追加: /{system}/snapd.mounts.target.wants/{good}",
            ],
        )

    def test_file_names_cannot_forge_the_message(self):
        """改行や <!channel> を含むファイル名でも、通知とログの行は増えず、記号は ? になる。"""
        self.init()
        self.write("etc/cron.d/evil\n- 追加: <!channel>", "x")
        output = self.watch()
        (message,) = self.messages()
        line = "追加: /etc/cron.d/evil?-???:???channel?（表示を一部変更）"
        self.assertEqual(self.changes(message), [f"- {line}"])
        self.assertEqual(message.count("<!channel>"), 1)
        first_line = output.splitlines()[0]
        self.assertTrue(first_line.startswith(f"portfolio-file-watch: {line} "), first_line)
        meta = json.loads(first_line.split(" ", 3)[3])
        self.assertEqual(meta["type"], "file")
        self.assertEqual(meta["check"], "none")
        self.assertEqual(len(output.splitlines()), 2)

    def test_long_list_is_shortened_only_in_the_message(self):
        """11 件以上の変更は、通知では 10 件と「ほか n 件」にし、ログには全件を出す。"""
        self.init()
        names = [f"/etc/cron.d/job{i:02}" for i in range(12)]
        for name in names:
            self.write(name[1:], "x")
        output = self.watch()
        (message,) = self.messages()
        self.assertIn("重要なファイルの変更が 12 件見つかりました", message)
        self.assertEqual(self.changes(message), [f"- 追加: {name}" for name in names[:10]] + ["- ほか 2 件"])
        for name in names:
            self.assertIn(f"追加: {name} {{", output)

    def test_linked_ssh_directory_is_not_followed(self):
        """.ssh がリンクのとき、リンクの変更は通知し、リンクの先は読まない。"""
        elsewhere = self.work / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "authorized_keys").write_text("before", encoding="utf-8")
        self.init()
        ssh = self.path("root/.ssh")
        ssh.symlink_to(elsewhere)
        self.watch()
        self.assertEqual(self.changes(self.messages()[0]), ["- 追加: /root/.ssh"])

        (elsewhere / "authorized_keys").write_text("after", encoding="utf-8")
        self.assertEqual(self.watch(), "")

    def test_crash_after_sending_repeats_the_same_change(self):
        """送信に成功した後、状態を保存する前に止まっても、次の実行で同じ種類の変更として通知する。"""
        self.init()
        self.write("etc/cron.d/added", "x")
        self.set_notify("kill -9 $PPID")
        self.watch(expected=-9)
        self.set_notify("exit 0")
        self.watch()
        self.assertEqual([self.changes(m) for m in self.messages()], [["- 追加: /etc/cron.d/added"]] * 2)

    def test_verification_logs_each_check_result(self):
        """dpkg・ucf・deb-systemd-helper との照合結果と、削除・ディレクトリ・credstore の結果を JSON でログに出す。"""
        self.setup_dpkg_dirs()
        self.path("usr/lib/systemd/system").mkdir(parents=True)
        self.write("usr/lib/systemd/system/nginx.service", "[Unit]\n")
        self.write("etc/nginx/conf.d/old.conf", "old\n")
        self.write(
            "var/lib/dpkg/info/nginx-common:amd64.list",
            "/etc/nginx/nginx.conf\n"
            "/etc/nginx/conf.d/old.conf\n"
            "/etc/nginx/conf.d/badperm.conf\n"
            "/usr/lib/systemd/system/nginx.service\n",
        )
        nginx_text = "worker_processes 2;\n"
        site_text = "server {}\n"
        ssh_text = "PermitRootLogin prohibit-password\n"
        self.write(
            "var/lib/dpkg/info/nginx-common:amd64.md5sums",
            f"{self.md5_of(nginx_text)}  etc/nginx/nginx.conf\n"
            f"{self.md5_of(nginx_text)}  etc/nginx/conf.d/badperm.conf\n",
        )
        self.write(
            "var/lib/dpkg/status",
            "Package: nginx-common\n"
            "Status: install ok installed\n"
            "Conffiles:\n"
            f" /etc/nginx/conf.d/site.conf {self.md5_of(site_text)}\n\n",
        )
        self.write("var/lib/ucf/registry", "openssh-server \t /etc/ssh/sshd_config\n")
        self.write("var/lib/ucf/hashfile", f"{self.md5_of(ssh_text)}  /etc/ssh/sshd_config\n")
        self.write(
            "var/lib/systemd/deb-systemd-helper-enabled/nginx.service.dsh-also",
            "/etc/systemd/system/multi-user.target.wants/nginx.service\n",
        )
        self.init()
        since_init = int((self.state / "last-scan").read_text(encoding="utf-8").strip())

        self.write("etc/nginx/nginx.conf", nginx_text)
        self.write("etc/nginx/conf.d/site.conf", site_text)
        self.write("etc/nginx/conf.d/badperm.conf", nginx_text)
        self.path("etc/nginx/conf.d/badperm.conf").chmod(0o666)
        self.write("etc/ssh/sshd_config", ssh_text)
        self.path("etc/nginx/conf.d/old.conf").unlink()
        self.write(
            "var/lib/dpkg/info/nginx-common:amd64.list",
            "/etc/nginx/nginx.conf\n"
            "/etc/nginx/conf.d/badperm.conf\n"
            "/usr/lib/systemd/system/nginx.service\n",
        )
        self.write(
            "var/lib/dpkg/status",
            "Package: nginx-common\n"
            "Status: install ok installed\n"
            "Version: 1.2\n"
            "Conffiles:\n"
            f" /etc/nginx/conf.d/site.conf {self.md5_of(site_text)}\n\n",
        )
        self.path("etc/systemd/system/multi-user.target.wants/nginx.service").symlink_to(
            "/usr/lib/systemd/system/nginx.service"
        )
        self.write("etc/cron.d/unmanaged", "* * * * * root true\n")
        self.write("etc/credstore/slack-relay-key", "secret-value-2")
        self.path("etc/nginx/sub").mkdir(mode=0o755)
        self.path("etc/nginx/world").mkdir()
        self.path("etc/nginx/world").chmod(0o777)

        output = self.watch()
        self.assertNotIn(self.md5_of(nginx_text), output)
        by_path = {path: (kind, meta) for kind, path, meta in self.parse_change_logs(output)}

        self.assertEqual(
            by_path["/etc/nginx/nginx.conf"],
            ("追加", {"type": "file", "check": "match", "package": "nginx-common", "since": since_init}),
        )
        self.assertEqual(
            by_path["/etc/nginx/conf.d/site.conf"],
            ("追加", {"type": "file", "check": "match", "package": "nginx-common", "since": since_init}),
        )
        self.assertEqual(
            by_path["/etc/nginx/conf.d/badperm.conf"],
            ("追加", {"type": "file", "check": "mismatch", "package": "nginx-common", "since": since_init}),
        )
        self.assertEqual(
            by_path["/etc/ssh/sshd_config"],
            ("変更", {"type": "file", "check": "match", "package": "openssh-server", "since": since_init}),
        )
        self.assertEqual(
            by_path["/etc/nginx/conf.d/old.conf"],
            ("削除", {"type": "file", "check": "mismatch", "package": "nginx-common", "since": since_init}),
        )
        self.assertEqual(
            by_path["/etc/systemd/system/multi-user.target.wants/nginx.service"],
            ("追加", {"type": "link", "check": "match", "package": "nginx-common", "since": since_init}),
        )
        self.assertEqual(
            by_path["/etc/cron.d/unmanaged"],
            ("追加", {"type": "file", "check": "none", "since": since_init}),
        )
        self.assertEqual(
            by_path["/etc/credstore/slack-relay-key"],
            ("変更", {"type": "file", "check": "none", "since": since_init}),
        )
        self.assertEqual(
            by_path["/etc/nginx/sub"],
            ("追加", {"type": "directory", "check": "match", "since": since_init}),
        )
        self.assertEqual(
            by_path["/etc/nginx/world"],
            ("追加", {"type": "directory", "check": "mismatch", "since": since_init}),
        )

        # 照合後に owners.json が作り直され、削除済みのパスが消えている。
        owners = json.loads((self.state / "owners.json").read_text(encoding="utf-8"))["owners"]
        self.assertNotIn("/etc/nginx/conf.d/old.conf", owners)
        self.assertEqual(owners["/etc/systemd/system/multi-user.target.wants/nginx.service"], "nginx-common")

    def test_second_change_and_revert_while_pending_are_logged(self):
        """通知を待っている間の 2 回目の変更と、基準と同じ状態に戻った変更も都度ログに書く。"""
        self.init()
        self.write("etc/cron.d/first", "1")
        self.watch()
        self.assertEqual(len(self.messages()), 1)

        self.write("etc/nginx/nginx.conf", "v1\n")
        self.write("etc/ssh/sshd_config", "changed\n")
        out1 = self.parse_change_logs(self.watch())
        self.assertEqual([(k, p) for k, p, _ in out1], [("追加", "/etc/nginx/nginx.conf"), ("変更", "/etc/ssh/sshd_config")])

        self.write("etc/nginx/nginx.conf", "v2\n")
        self.write("etc/ssh/sshd_config", "PermitRootLogin no\n")
        out2 = self.parse_change_logs(self.watch())
        self.assertEqual([(k, p) for k, p, _ in out2], [("変更", "/etc/nginx/nginx.conf"), ("変更", "/etc/ssh/sshd_config")])

        self.path("etc/nginx/nginx.conf").unlink()
        out3 = self.parse_change_logs(self.watch())
        self.assertEqual([(k, p) for k, p, _ in out3], [("削除", "/etc/nginx/nginx.conf")])
        self.assertEqual(len(self.messages()), 1)

        # 変更がなければ再出力しない。
        self.assertEqual(self.watch(), "")

        # 5 分経過後は、Slack には「変更後に元に戻った」として通知する。
        self.pass_five_minutes()
        self.watch()
        self.assertEqual(
            self.changes(self.messages()[1]),
            ["- 変更後に元に戻った: /etc/nginx/nginx.conf", "- 変更後に元に戻った: /etc/ssh/sshd_config"],
        )

    def test_busy_rechecks_after_unlock_preserving_since_accounts_and_kind(self):
        """dpkg のロック中は busy と書き、解除後の走査で同じ種類・since・accounts のまま照合し直す。"""
        self.setup_dpkg_dirs()
        updated_conf = "worker_processes auto;\n"
        self.write("etc/nginx/nginx.conf", "initial\n")
        self.write("var/lib/dpkg/info/nginx-common.list", "/etc/nginx/nginx.conf\n")
        self.write("var/lib/dpkg/info/nginx-common.md5sums", f"{self.md5_of(updated_conf)}  etc/nginx/nginx.conf\n")
        self.init()
        initial_since = int((self.state / "last-scan").read_text(encoding="utf-8").strip())

        lock_path = self.path("var/lib/dpkg/lock")
        with open(lock_path, "r+b") as lock_file:
            fcntl.lockf(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.write("etc/nginx/nginx.conf", updated_conf)
            self.write("etc/ssh/sshd_config", "temporary\n")
            self.write("etc/passwd", "root:x:0:0::/root:/bin/bash\nmallory:x:1001:1001::/home/mallory:/bin/bash\n")

            out1 = self.parse_change_logs(self.watch())
            by_path1 = {path: (kind, meta) for kind, path, meta in out1}
            self.assertEqual(
                by_path1["/etc/nginx/nginx.conf"],
                ("変更", {"type": "file", "check": "busy", "since": initial_since}),
            )
            self.assertEqual(
                by_path1["/etc/ssh/sshd_config"],
                ("変更", {"type": "file", "check": "busy", "since": initial_since}),
            )
            self.assertEqual(
                by_path1["/etc/passwd"],
                ("変更", {"type": "file", "check": "busy", "since": initial_since, "accounts": "added"}),
            )

            # ロックが続いている間に元に戻しても、解除されるまで busy を重複出力しない。
            self.write("etc/ssh/sshd_config", "PermitRootLogin no\n")
            self.assertEqual(self.parse_change_logs(self.watch()), [])

        # last-scan が進んでいても、再照合では最初の since と accounts を引き継ぐ。
        (self.state / "last-scan").write_text(f"{initial_since + 120}\n", encoding="utf-8")
        out3 = self.parse_change_logs(self.watch())
        by_path3 = {path: (kind, meta) for kind, path, meta in out3}
        self.assertEqual(
            by_path3["/etc/nginx/nginx.conf"],
            ("変更", {"type": "file", "check": "match", "package": "nginx-common", "since": initial_since}),
        )
        self.assertEqual(
            by_path3["/etc/ssh/sshd_config"],
            ("変更", {"type": "file", "check": "none", "since": initial_since}),
        )
        self.assertEqual(
            by_path3["/etc/passwd"],
            ("変更", {"type": "file", "check": "none", "since": initial_since, "accounts": "added"}),
        )
        self.assertEqual(self.parse_change_logs(self.watch()), [])

    def test_busy_relogs_when_accounts_escalates_to_added(self):
        """dpkg のロック中に /etc/passwd や /etc/group の accounts が added に変わったら、busy ログをもう一度書く。"""
        self.setup_dpkg_dirs()
        self.write("etc/passwd", "root:x:0:0::/root:/bin/bash\nalice:x:1000:1000::/home/alice:/bin/bash\n")
        self.write("etc/group", "root:x:0:\nsudo:x:27:alice\n")
        self.init()
        initial_since = int((self.state / "last-scan").read_text(encoding="utf-8").strip())

        lock_path = self.path("var/lib/dpkg/lock")
        with open(lock_path, "r+b") as lock_file:
            fcntl.lockf(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # 1 回目：システムユーザー追加のみ -> busy（accounts=unchanged）
            self.write(
                "etc/passwd",
                "root:x:0:0::/root:/bin/bash\n"
                "alice:x:1000:1000::/home/alice:/bin/bash\n"
                "polkitd:x:998:998::/:/usr/sbin/nologin\n",
            )
            out1 = self.parse_change_logs(self.watch())
            self.assertEqual(
                out1,
                [
                    (
                        "変更",
                        "/etc/passwd",
                        {"type": "file", "check": "busy", "since": initial_since, "accounts": "unchanged"},
                    )
                ],
            )

            # 2 回目：ロック継続中に権限のあるユーザー追加 -> accounts=added に昇格したのでもう一度 busy を書く
            self.write(
                "etc/passwd",
                "root:x:0:0::/root:/bin/bash\n"
                "alice:x:1000:1000::/home/alice:/bin/bash\n"
                "polkitd:x:998:998::/:/usr/sbin/nologin\n"
                "mallory:x:1001:1001::/home/mallory:/bin/bash\n",
            )
            out2 = self.parse_change_logs(self.watch())
            self.assertEqual(
                out2,
                [
                    (
                        "変更",
                        "/etc/passwd",
                        {"type": "file", "check": "busy", "since": initial_since, "accounts": "added"},
                    )
                ],
            )

            # 3 回目：すでに added なので、ロック継続中は重複出力しない
            self.assertEqual(self.parse_change_logs(self.watch()), [])

        # ロック解除後：初期 since と added を引き継いで照合結果を出力する
        out4 = self.parse_change_logs(self.watch())
        self.assertEqual(
            out4,
            [
                (
                    "変更",
                    "/etc/passwd",
                    {"type": "file", "check": "none", "since": initial_since, "accounts": "added"},
                )
            ],
        )

    def test_unregistered_symlink_to_packaged_file_is_none(self):
        """パッケージや deb-systemd-helper の記録にないリンクは、リンク先がパッケージのファイルでも none にする。"""
        self.setup_dpkg_dirs()
        self.path("usr/lib/systemd/system").mkdir(parents=True)
        self.write("usr/lib/systemd/system/nginx.service", "[Unit]\n")
        self.write("var/lib/dpkg/info/nginx-common.list", "/usr/lib/systemd/system/nginx.service\n")
        self.init()

        self.path("etc/systemd/system/multi-user.target.wants/evil.service").symlink_to(
            "/usr/lib/systemd/system/nginx.service"
        )
        entries = self.parse_change_logs(self.watch())
        self.assertEqual(len(entries), 1)
        kind, path, meta = entries[0]
        self.assertEqual((kind, path), ("追加", "/etc/systemd/system/multi-user.target.wants/evil.service"))
        self.assertEqual(meta["type"], "link")
        self.assertEqual(meta["check"], "none")
        self.assertNotIn("package", meta)

    def test_verification_failure_does_not_affect_notification_or_exit_code(self):
        """照合や補助ファイルの読み書きに失敗しても、Slack 通知・ログ・終了コードを変えない。"""
        self.setup_dpkg_dirs()
        self.init()
        self.path("var/lib/dpkg/status").unlink()
        self.path("var/lib/dpkg/status").mkdir()
        (self.state / "last-scan.tmp").mkdir()
        (self.state / "accounts.json.tmp").mkdir()
        (self.state / "owners.json").write_text("{", encoding="utf-8")

        self.write("etc/ssh/sshd_config", "PermitRootLogin yes\n")
        output = self.watch(expected=0)
        self.assertEqual(self.changes(self.messages()[0]), ["- 変更: /etc/ssh/sshd_config"])
        entries = self.parse_change_logs(output)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0][2]["type"], "file")
        self.assertEqual(entries[0][2]["check"], "unknown")
        self.assertTrue((self.state / "last-success").exists())

    def test_legacy_state_json_works_without_reinit(self):
        """新しい項目がない旧形式の state.json のまま動作し、基準を作り直さずに検知できる。"""
        self.init()
        for aux in ("last-scan", "owners.json", "accounts.json"):
            p = self.state / aux
            if p.exists():
                p.unlink()
        state_path = self.state / "state.json"
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        legacy = {k: raw[k] for k in ("version", "baseline", "pending", "pending_since", "last_sent")}
        state_path.write_text(json.dumps(legacy), encoding="utf-8")

        self.write("etc/cron.d/legacy_added", "x")
        self.write("etc/passwd", "root:x:0:0::/root:/bin/bash\nsys:x:998:998::/:/usr/sbin/nologin\n")
        output = self.watch(expected=0)
        self.assertEqual(
            self.changes(self.messages()[0]),
            ["- 追加: /etc/cron.d/legacy_added", "- 変更: /etc/passwd"],
        )
        by_path = {path: meta for _, path, meta in self.parse_change_logs(output)}
        self.assertEqual(by_path["/etc/cron.d/legacy_added"], {"type": "file", "check": "none"})
        # 前の一覧がない状態で /etc/passwd が変わったときは added とする。
        self.assertEqual(by_path["/etc/passwd"], {"type": "file", "check": "none", "accounts": "added"})

        after = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(after["version"], 1)
        self.assertTrue((self.state / "last-scan").exists())
        self.assertTrue((self.state / "accounts.json").exists())

    def test_privileged_account_changes_are_detected(self):
        """権限のあるユーザー・グループの追加や変更だけを added にし、通常のシステムユーザー追加は unchanged にする。"""
        self.write("etc/passwd", "root:x:0:0::/root:/bin/bash\nalice:x:1000:1000::/home/alice:/bin/bash\n")
        self.write("etc/group", "root:x:0:\nsudo:x:27:alice\n")
        self.init()

        # 通常のシステムユーザー・グループの追加は unchanged。
        self.write(
            "etc/passwd",
            "root:x:0:0::/root:/bin/bash\n"
            "alice:x:1000:1000::/home/alice:/bin/bash\n"
            "polkitd:x:998:998::/:/usr/sbin/nologin\n",
        )
        self.write("etc/group", "root:x:0:\nsudo:x:27:alice\npolkitd:x:998:\n")
        out1 = self.watch()
        by_path1 = {path: meta for _, path, meta in self.parse_change_logs(out1)}
        self.assertEqual(by_path1["/etc/passwd"]["accounts"], "unchanged")
        self.assertEqual(by_path1["/etc/group"]["accounts"], "unchanged")

        # ログイン可能なユーザーと、sudo と同じ GID のグループの追加は added。
        self.write(
            "etc/passwd",
            "root:x:0:0::/root:/bin/bash\n"
            "alice:x:1000:1000::/home/alice:/bin/bash\n"
            "polkitd:x:998:998::/:/usr/sbin/nologin\n"
            "mallory:x:1001:1001::/home/mallory:/bin/sh\n",
        )
        self.write("etc/group", "root:x:0:\nsudo:x:27:alice\npolkitd:x:998:\nalt:x:27:bob\n")
        out2 = self.watch()
        by_path2 = {path: meta for _, path, meta in self.parse_change_logs(out2)}
        self.assertEqual(by_path2["/etc/passwd"]["accounts"], "added")
        self.assertEqual(by_path2["/etc/group"]["accounts"], "added")

        # 既存ユーザーのホームディレクトリ変更と、sudo メンバー追加は added。
        self.write(
            "etc/passwd",
            "root:x:0:0::/root:/bin/bash\n"
            "alice:x:1000:1000::/root:/bin/bash\n"
            "polkitd:x:998:998::/:/usr/sbin/nologin\n"
            "mallory:x:1001:1001::/home/mallory:/bin/sh\n",
        )
        self.write("etc/group", "root:x:0:\nsudo:x:27:alice,bob\npolkitd:x:998:\nalt:x:27:bob\n")
        out3 = self.watch()
        by_path3 = {path: meta for _, path, meta in self.parse_change_logs(out3)}
        self.assertEqual(by_path3["/etc/passwd"]["accounts"], "added")
        self.assertEqual(by_path3["/etc/group"]["accounts"], "added")

        # UID 0 の nologin ユーザー追加も added。
        self.write(
            "etc/passwd",
            "root:x:0:0::/root:/bin/bash\n"
            "alice:x:1000:1000::/root:/bin/bash\n"
            "polkitd:x:998:998::/:/usr/sbin/nologin\n"
            "mallory:x:1001:1001::/home/mallory:/bin/sh\n"
            "root2:x:0:0::/root:/usr/sbin/nologin\n",
        )
        out4 = self.watch()
        by_path4 = {path: meta for _, path, meta in self.parse_change_logs(out4)}
        self.assertEqual(by_path4["/etc/passwd"]["accounts"], "added")

        # パスワード欄が x 以外の nologin ユーザー追加も added。
        self.write(
            "etc/passwd",
            "root:x:0:0::/root:/bin/bash\n"
            "alice:x:1000:1000::/root:/bin/bash\n"
            "polkitd:x:998:998::/:/usr/sbin/nologin\n"
            "mallory:x:1001:1001::/home/mallory:/bin/sh\n"
            "root2:x:0:0::/root:/usr/sbin/nologin\n"
            "nopass::997:997::/:/usr/sbin/nologin\n",
        )
        out5 = self.watch()
        by_path5 = {path: meta for _, path, meta in self.parse_change_logs(out5)}
        self.assertEqual(by_path5["/etc/passwd"]["accounts"], "added")

        # ユーザー名はログにも通知にも出さない。
        combined = out1 + out2 + out3 + out4 + out5 + "".join(self.messages())
        for secret_user in ("polkitd", "mallory", "root2", "nopass"):
            self.assertNotIn(secret_user, combined)


if __name__ == "__main__":
    unittest.main()
