#!/usr/bin/env python3
"""Cloudflare が公開している IPv6 の範囲の一覧を取得し、本番 VM（portfolio-web）の設定と照合する。

fetch: 一覧を取得して検証し、1 行に 1 件で標準出力に出す（update-cloudflare-ipset.sh から実行）。
  終了コード: 0 は成功、3 は取得の失敗、4 は検証に通らない。
check: 一覧、ipset、保存ファイル、Nginx の設定を照合し、結果を <list|fetch><TAB><ok|warn|ng><TAB><説明>
  の 2 行（list、fetch の順）で標準出力に出す（portfolio-health.sh から root で実行）。
  照合できたら、結果が何でも終了コードは 0。

どちらも、ipset、保存ファイル、Nginx の設定は書き換えない。API の応答の中身は、エラーの文に出さない。
"""

import argparse
import ipaddress
import json
import os
import subprocess
import sys
import tempfile
import time

API_URL = "https://api.cloudflare.com/client/v4/ips"
SET_NAME = "cloudflare-v6"
SAVED_FILE = "/etc/portfolio/firewall/ipsets"
NGINX_CONF = "/etc/nginx/portfolio/cloudflare-realip.conf"
STAMP_FILE = "/var/lib/portfolio-health/cloudflare-ips-last-success"
RUNBOOK = "手順は infra/server/firewall/README.md の 7"

MAX_RESPONSE_BYTES = 1024 * 1024

# 本番環境の VM は IPv6 でしか外に出られないため、-6 を付ける。
CURL_OPTIONS = (
    "-q", "-6", "-fsS", "--proto", "=https",
    "--connect-timeout", "5", "--max-time", "15",
    "--retry", "2", "--retry-max-time", "40",
    "--max-filesize", str(MAX_RESPONSE_BYTES),
)
CURL_EXIT_TOO_LARGE = 63
TOO_LARGE = "応答が 1 MiB を超えている"
CURL_TIMEOUT = 90
IPSET_TIMEOUT = 10

MAX_RANGES = 50
MIN_PREFIX_LENGTH = 24
GLOBAL_UNICAST = ipaddress.IPv6Network("2000::/3")

FETCH_LIMIT_SECONDS = 36 * 3600
SHOWN_RANGES = 5

EXIT_FETCH_FAILED = 3
EXIT_INVALID = 4


class FetchError(Exception):
    """一覧を取得できなかった。"""


class InvalidListError(Exception):
    """取得した応答が検証に通らなかった。"""


class LocalReadError(Exception):
    """VM の中の設定から範囲を読めなかった。"""


def parse_network(text):
    """IPv6 の範囲を返す。範囲でなければ ValueError。"""
    network = ipaddress.IPv6Network(text, strict=True)
    # スコープ ID（%eth0 など）には任意の文字を書けるので、出力に混ざらないように拒否する。
    if network.network_address.scope_id is not None:
        raise ValueError("scope id")
    return network


def normalize(networks):
    """重複を除いて並べる。"""
    return sorted(set(networks), key=lambda n: (int(n.network_address), n.prefixlen))


def download(curl):
    """応答の本文を返す。"""
    with tempfile.TemporaryDirectory(prefix="portfolio-cloudflare-ips.") as work:
        body = os.path.join(work, "body")
        # 標準出力で受けると、途中で切れた応答の後ろに、再試行の応答が続くおそれがある。
        try:
            result = subprocess.run(
                [curl, *CURL_OPTIONS, "-o", body, API_URL],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                timeout=CURL_TIMEOUT,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise FetchError("curl が時間内に終わらない") from None
        except OSError as error:
            raise FetchError(f"curl を実行できない: {error.strerror}") from None
        if result.returncode == CURL_EXIT_TOO_LARGE:
            raise InvalidListError(TOO_LARGE)
        if result.returncode != 0:
            raise FetchError(f"curl exit={result.returncode}")
        try:
            with open(body, "rb") as file:
                return file.read(MAX_RESPONSE_BYTES + 1)
        except FileNotFoundError:
            # 本文が空のとき、curl はファイルを作らないことがある。
            return b""
        except OSError as error:
            raise FetchError(f"応答のファイルを読めない: {error.strerror}") from None


def validate(body):
    """応答を検証し、正規化した範囲の一覧を返す。"""
    # curl は、サイズが事前にわからない応答を、上限を超えても止めないことがあるので、ここでも確かめる。
    if len(body) > MAX_RESPONSE_BYTES:
        raise InvalidListError(TOO_LARGE)
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        raise InvalidListError("JSON として解析できない") from None
    if not isinstance(data, dict) or data.get("success") is not True:
        raise InvalidListError("success が true ではない")
    result = data.get("result")
    if not isinstance(result, dict):
        raise InvalidListError("result がない")
    cidrs = result.get("ipv6_cidrs")
    if not isinstance(cidrs, list) or not cidrs:
        raise InvalidListError("ipv6_cidrs が空か、配列ではない")
    if len(cidrs) > MAX_RANGES:
        raise InvalidListError(f"ipv6_cidrs が上限の {MAX_RANGES} 件を超えている")

    networks = []
    for cidr in cidrs:
        if not isinstance(cidr, str) or "/" not in cidr:
            raise InvalidListError("ipv6_cidrs に、IPv6 の範囲ではない値がある")
        try:
            network = parse_network(cidr)
        except ValueError:
            raise InvalidListError("ipv6_cidrs に、IPv6 の範囲ではない値がある") from None
        if not network.subnet_of(GLOBAL_UNICAST):
            raise InvalidListError(f"ipv6_cidrs に、{GLOBAL_UNICAST} の外の範囲がある")
        if network.prefixlen < MIN_PREFIX_LENGTH:
            raise InvalidListError(f"ipv6_cidrs に、プレフィックス長が {MIN_PREFIX_LENGTH} より短い範囲がある")
        networks.append(network)
    return normalize(networks)


def fetch(curl):
    return validate(download(curl))


def parse_ipset_save(text):
    """ipset の save 形式から範囲を読む。"""
    created = False
    networks = []
    for line in text.splitlines():
        words = line.split()
        if not words:
            continue
        if words[:2] == ["create", SET_NAME] and not created:
            created = True
        elif created and len(words) == 3 and words[:2] == ["add", SET_NAME]:
            networks.append(parse_network(words[2]))
        else:
            raise ValueError("unexpected line")
    if not created:
        raise ValueError("no create line")
    return networks


def parse_nginx_conf(text):
    """Nginx の設定の set_real_ip_from から範囲を読む。"""
    *directives, rest = " ".join(line.split("#", 1)[0] for line in text.splitlines()).split(";")
    if rest.strip():
        raise ValueError("missing semicolon")
    networks = []
    for directive in directives:
        words = directive.split()
        if words and words[0] == "set_real_ip_from":
            if len(words) != 2:
                raise ValueError("unexpected arguments")
            networks.append(parse_network(words[1]))
    return networks


def read_ipset(command):
    try:
        result = subprocess.run(
            [command, "list", SET_NAME, "-output", "save"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            timeout=IPSET_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise LocalReadError("ipset が時間内に終わらない") from None
    except OSError as error:
        raise LocalReadError(f"ipset を実行できない: {error.strerror}") from None
    if result.returncode != 0:
        raise LocalReadError(f"ipset を読めない（exit={result.returncode}）")
    return result.stdout


def read_file(path, label):
    try:
        with open(path, "rb") as file:
            return file.read()
    except OSError as error:
        raise LocalReadError(f"{label}を読めない: {error.strerror}") from None


def parse_local(raw, parser, label):
    try:
        networks = normalize(parser(raw.decode("utf-8")))
    except ValueError:
        raise LocalReadError(f"{label}の形式が違う") from None
    if not networks:
        raise LocalReadError(f"{label}に範囲が 1 件もない")
    return networks


def describe_ranges(networks):
    shown = ", ".join(str(network) for network in networks[:SHOWN_RANGES])
    rest = len(networks) - SHOWN_RANGES
    return f"{len(networks)} 件（{shown}{f' ほか {rest} 件' if rest > 0 else ''}）"


def compare_published(published, ipset):
    parts = []
    only_published = [n for n in published if n not in ipset]
    only_ipset = [n for n in ipset if n not in published]
    if only_published:
        parts.append(f"公開されている一覧にだけある範囲 {describe_ranges(only_published)}")
    if only_ipset:
        parts.append(f"ipset にだけある範囲 {describe_ranges(only_ipset)}")
    return parts


def compare_local(ipset, other, label):
    if ipset == other:
        return []
    only_ipset = len(set(ipset) - set(other))
    only_other = len(set(other) - set(ipset))
    return [f"{label}が ipset と違う（ipset にだけ {only_ipset} 件、{label}にだけ {only_other} 件）"]


def record_success(stamp, now):
    directory = os.path.dirname(stamp)
    os.makedirs(directory, exist_ok=True)
    # 日次ヘルスチェックは umask 077 で動くので、権限を明示する。
    os.chmod(directory, 0o755)
    with open(stamp, "ab"):
        pass
    os.utime(stamp, (now, now))


def judge_fetch_failure(stamp, now):
    """最後に成功した時刻から、取得の失敗を warn と ng のどちらにするかを決める。"""
    try:
        last_success = os.stat(stamp).st_mtime
    except FileNotFoundError:
        return "ng", "取得に成功した記録がない"
    except OSError as error:
        return "ng", f"最後に成功した時刻を読めない: {error.strerror}"
    age = now - last_success
    if age < 0:
        return "ng", "最後に成功した時刻が未来になっている"
    hours = int(age // 3600)
    if age >= FETCH_LIMIT_SECONDS:
        return "ng", f"最後の成功は約 {hours} 時間前（36 時間以上前）"
    return "warn", f"最後の成功は約 {hours} 時間前（36 時間未満）"


def check(args):
    local_problems = []
    differences = []

    def read_local(reader, parser, label):
        try:
            return parse_local(reader(), parser, label)
        except LocalReadError as error:
            local_problems.append(str(error))
            return None

    ipset = read_local(lambda: read_ipset(args.ipset), parse_ipset_save, "ipset")
    saved = read_local(lambda: read_file(args.saved_file, "保存ファイル"), parse_ipset_save, "保存ファイル")
    nginx = read_local(lambda: read_file(args.nginx_conf, "Nginx の設定"), parse_nginx_conf, "Nginx の設定")

    published = None
    try:
        published = fetch(args.curl)
    except FetchError as error:
        now = time.time() if args.now is None else args.now
        fetch_level, reason = judge_fetch_failure(args.stamp, now)
        fetch_description = f"公開されている一覧を取得できない（{error}）。{reason}"
    except InvalidListError as error:
        fetch_level = "ng"
        fetch_description = f"公開されている一覧が検証に通らない: {error}"
    else:
        try:
            record_success(args.stamp, time.time() if args.now is None else args.now)
        except OSError as error:
            fetch_level = "ng"
            fetch_description = f"取得に成功した時刻を記録できない: {error.strerror}"
        else:
            fetch_level = "ok"
            fetch_description = f"公開されている一覧を取得し、検証に通った（{len(published)} 件）"

    if ipset is not None:
        if published is not None:
            differences += compare_published(published, ipset)
        if saved is not None:
            differences += compare_local(ipset, saved, "保存ファイル")
        if nginx is not None:
            differences += compare_local(ipset, nginx, "Nginx の設定")
    if differences:
        differences.append(RUNBOOK)

    if local_problems or differences:
        list_level = "ng"
        list_description = "。".join(local_problems + differences)
    elif published is None:
        list_level = "warn"
        list_description = "公開されている一覧と比べていない（ipset、保存ファイル、Nginx の設定は同じ）"
    else:
        list_level = "ok"
        list_description = f"公開されている一覧、ipset、保存ファイル、Nginx の設定がすべて同じ（{len(ipset)} 件）"

    return [("list", list_level, list_description), ("fetch", fetch_level, fetch_description)]


def parse_args():
    parser = argparse.ArgumentParser(description="Cloudflare の IPv6 の範囲の一覧の取得と照合")
    commands = parser.add_subparsers(dest="command", required=True)
    fetch_parser = commands.add_parser("fetch", help="一覧を取得して検証し、出力する")
    check_parser = commands.add_parser("check", help="一覧と VM の設定を照合する")
    # 次の引数は、テストで差し替えるためのもの。
    for subparser in (fetch_parser, check_parser):
        subparser.add_argument("--curl", default="curl")
    check_parser.add_argument("--ipset", default="ipset")
    check_parser.add_argument("--saved-file", default=SAVED_FILE)
    check_parser.add_argument("--nginx-conf", default=NGINX_CONF)
    check_parser.add_argument("--stamp", default=STAMP_FILE)
    check_parser.add_argument("--now", type=float, help="今の時刻（UNIX 時間）")
    return parser.parse_args()


def main():
    # systemd から動かすとロケールが決まっていないので、文字コードを固定する。
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    args = parse_args()

    if args.command == "check":
        for kind, level, description in check(args):
            print(f"{kind}\t{level}\t{description}")
        return 0

    try:
        networks = fetch(args.curl)
    except FetchError as error:
        print(f"Error: Cloudflare の IPv6 の一覧を取得できない: {error}", file=sys.stderr)
        return EXIT_FETCH_FAILED
    except InvalidListError as error:
        print(f"Error: Cloudflare の IPv6 の一覧が検証に通らない: {error}", file=sys.stderr)
        return EXIT_INVALID
    for network in networks:
        print(network)
    return 0


if __name__ == "__main__":
    sys.exit(main())
