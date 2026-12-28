"""portfolio-cloudflare-ips.py のテスト。Linux で実行する。

    /usr/bin/python3 -B infra/server/firewall/tests/test_cloudflare_ips.py

curl と ipset は、決めた出力を返すスクリプトに替える。範囲は、文書用の 2001:db8::/32 の中か、
検証に通らないことを確かめるために組み立てた値だけを使い、Cloudflare の実際の範囲は書かない。
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROGRAM = Path(__file__).resolve().parents[1] / "portfolio-cloudflare-ips.py"
NOW = 1_800_000_000
HOUR = 3600

A = "2001:db8:a::/48"
B = "2001:db8:b::/48"
C = "2001:db8:c::/48"

# 本物の curl と同じように、-o で渡されたファイルに応答を書く。--max-filesize を超える応答なら 63 で終わる。
FAKE_CURL = """\
#!/bin/sh
while [ "$#" -gt 1 ]; do
  if [ "$1" = -o ]; then out="$2"; fi
  if [ "$1" = --max-filesize ]; then limit="$2"; fi
  shift
done
if [ -n "$limit" ] && [ "$(wc -c < "{work}/response")" -gt "$limit" ]; then exit 63; fi
cat "{work}/response" > "$out"
exit "$(cat "{work}/curl-exit")"
"""
FAKE_IPSET = """\
#!/bin/sh
[ "$*" = "list cloudflare-v6 -output save" ] || exit 2
cat "{work}/ipset-output"
"""


def ipset_save(ranges):
    lines = ["create cloudflare-v6 hash:net family inet6 hashsize 1024 maxelem 65536 bucketsize 12 initval 0x0"]
    lines += [f"add cloudflare-v6 {item}" for item in ranges]
    return "\n".join(lines) + "\n"


def nginx_conf(ranges):
    lines = ["# 生成されたファイル", ""]
    lines += [f"set_real_ip_from {item};" for item in ranges]
    lines += ["", "real_ip_header CF-Connecting-IP;"]
    return "\n".join(lines) + "\n"


def response(ranges):
    return json.dumps({"success": True, "result": {"ipv6_cidrs": ranges}})


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux でだけ動く")
class CloudflareIpsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="cloudflare-ips-test.")
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)
        self.stamp = self.work / "state" / "last-success"
        self.write_command("curl", FAKE_CURL)
        self.write_command("ipset", FAKE_IPSET)
        self.set_published([A, B])
        self.set_ipset([A, B])
        self.set_saved([A, B])
        self.set_nginx([A, B])

    def write_command(self, name, text):
        path = self.work / name
        path.write_text(text.replace("{work}", str(self.work)), encoding="utf-8")
        path.chmod(0o755)

    def set_response(self, text):
        (self.work / "response").write_text(text, encoding="utf-8")
        (self.work / "curl-exit").write_text("0", encoding="utf-8")

    def set_published(self, ranges):
        self.set_response(response(ranges))

    def set_fetch_failure(self):
        (self.work / "curl-exit").write_text("28", encoding="utf-8")

    def set_ipset(self, ranges):
        (self.work / "ipset-output").write_text(ipset_save(ranges), encoding="utf-8")

    def set_saved(self, ranges):
        (self.work / "ipsets").write_text(ipset_save(ranges), encoding="utf-8")

    def set_nginx(self, ranges):
        (self.work / "realip.conf").write_text(nginx_conf(ranges), encoding="utf-8")

    def check(self, now=NOW):
        result = subprocess.run(
            [
                "/usr/bin/python3", "-I", str(PROGRAM), "check",
                "--curl", str(self.work / "curl"),
                "--ipset", str(self.work / "ipset"),
                "--saved-file", str(self.work / "ipsets"),
                "--nginx-conf", str(self.work / "realip.conf"),
                "--stamp", str(self.stamp),
                "--now", str(now),
            ],
            capture_output=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertTrue(result.stdout.endswith("\n"))
        self.assertEqual(len(lines), 2, result.stdout)
        rows = {}
        for expected_kind, line in zip(("list", "fetch"), lines):
            self.assertRegex(line, r"\A(list|fetch)\t(ok|warn|ng)\t[^\t\n]+\Z")
            kind, level, description = line.split("\t")
            self.assertEqual(kind, expected_kind)
            rows[kind] = (level, description)
        return rows

    def test_same_ranges_in_different_notation_are_ok(self):
        """4 つが同じなら list と fetch がどちらも ok。順番と書き方だけが違う同じ範囲も、同じとみなす。"""
        self.set_published(["2001:0DB8:000B:0:0:0:0:0/48", "2001:db8:a:0::/48"])
        self.set_nginx(["2001:DB8:B::/48", A])
        rows = self.check()
        self.assertEqual(rows["list"][0], "ok")
        self.assertEqual(rows["fetch"][0], "ok")

    def test_ranges_missing_from_either_side_are_ng(self):
        """公開されている一覧にだけある範囲と、ipset にだけある範囲を、それぞれ list の ng で知らせる。"""
        extra = [f"2001:db8:{number:x}::/48" for number in range(1, 8)]
        self.set_published([A, *extra])
        rows = self.check()
        level, description = rows["list"]
        self.assertEqual(level, "ng")
        self.assertEqual(rows["fetch"][0], "ok")
        shown = ", ".join(extra[:5])
        self.assertIn(f"公開されている一覧にだけある範囲 7 件（{shown} ほか 2 件）", description)
        self.assertIn(f"ipset にだけある範囲 1 件（{B}）", description)
        self.assertTrue(description.endswith("手順は infra/server/firewall/README.md の 7"), description)

    def test_difference_in_saved_file_or_nginx_is_ng(self):
        """保存ファイルだけ、Nginx の設定だけが違うときも list が ng。"""
        for name, setter in (("保存ファイル", self.set_saved), ("Nginx の設定", self.set_nginx)):
            with self.subTest(name):
                setter([A, C])
                rows = self.check()
                level, description = rows["list"]
                self.assertEqual(level, "ng")
                self.assertEqual(rows["fetch"][0], "ok")
                self.assertIn(f"{name}が ipset と違う", description)
                self.assertNotIn("公開されている一覧にだけ", description)
                setter([A, B])

    def test_fetch_failure_becomes_ng_after_36_hours(self):
        """取得の失敗は fetch が 36 時間未満なら warn、36 時間以上なら ng。list は比べていないので warn。"""
        rows = self.check()
        self.assertEqual((rows["list"][0], rows["fetch"][0]), ("ok", "ok"))
        self.set_fetch_failure()
        rows = self.check(NOW + 24 * HOUR)
        self.assertEqual((rows["list"][0], rows["fetch"][0]), ("warn", "warn"))
        rows = self.check(NOW + 36 * HOUR - 1)
        self.assertEqual((rows["list"][0], rows["fetch"][0]), ("warn", "warn"))
        rows = self.check(NOW + 36 * HOUR)
        self.assertEqual((rows["list"][0], rows["fetch"][0]), ("warn", "ng"))
        self.set_published([A, B])
        rows = self.check(NOW + 48 * HOUR)
        self.assertEqual((rows["list"][0], rows["fetch"][0]), ("ok", "ok"))
        self.set_fetch_failure()
        rows = self.check(NOW + 72 * HOUR)
        self.assertEqual((rows["list"][0], rows["fetch"][0]), ("warn", "warn"))

    def test_local_differences_are_ng_even_without_published_list(self):
        """取得か検証に失敗しても、違いと取得の失敗が重なったときは両方の行に出る。"""
        self.check()
        self.set_saved([A])
        self.set_nginx([A, B, C])
        for name, setter, expected_fetch in (
            ("取得", self.set_fetch_failure, "warn"),
            ("検証", lambda: self.set_response("{}"), "ng"),
        ):
            with self.subTest(name):
                setter()
                rows = self.check(NOW + HOUR)
                level, description = rows["list"]
                self.assertEqual(level, "ng")
                self.assertIn("保存ファイルが ipset と違う", description)
                self.assertIn("Nginx の設定が ipset と違う", description)
                self.assertEqual(rows["fetch"][0], expected_fetch)
                self.assertIn("公開されている一覧", rows["fetch"][1])

    def test_invalid_response_is_ng_and_keeps_last_success(self):
        """検証に通らない応答は fetch が ng。list は比べていないので warn。応答の値は出さず最後の成功時刻も変えない。"""
        self.check()
        cases = {
            "0 件": response([]),
            "51 件": response([f"2001:db8:{number:x}::/48" for number in range(51)]),
            "2000::/3 の外": response([A, "fd00:1234::/32"]),
            "広すぎる": response([A, "2001::/16"]),
            "JSON ではない": "<html>not json</html>",
            "1 MiB を超える": response([A, B]) + " " * 1024 * 1024,
        }
        for name, text in cases.items():
            with self.subTest(name):
                self.set_response(text)
                rows = self.check(NOW + HOUR)
                self.assertEqual(rows["list"][0], "warn")
                level, description = rows["fetch"]
                self.assertEqual(level, "ng")
                self.assertIn("検証に通らない", description)
                for value in ("fd00", "2001:", "not"):
                    self.assertNotIn(value, description)
                self.assertEqual(os.stat(self.stamp).st_mtime, NOW)


if __name__ == "__main__":
    unittest.main()
