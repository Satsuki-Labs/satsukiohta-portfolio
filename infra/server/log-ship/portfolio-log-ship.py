#!/usr/bin/env python3
"""本番 VM（portfolio-web）の調査用ログ、ハートビート、毎日の要約を Cloud Logging に送る。

portfolio-log-ship.timer から毎分 45 秒に portfolio_logship ユーザーで実行する。
標準ライブラリだけで動作し、送信待ちのバッファを持たずに journald と /var/log/dpkg.log の
読み取り位置だけを状態ファイルに保存する。

終了コード:
  0: 正常終了、または送信の失敗・トークンなし（次の実行で送り直す）
  1: 状態ファイル・journal・dpkg.log の読み書きの失敗、引数の不正、想定外のエラー
"""

import argparse
import copy
import fcntl
import fnmatch
import hashlib
import http.client
import ipaddress
import json
import os
import re
import select
import socket
import ssl
import subprocess
import sys
import time
import unicodedata
import urllib.parse
from datetime import datetime, timedelta, timezone

DEFAULT_STATE_DIR = "/var/lib/portfolio-log-ship"
DEFAULT_TOKEN_FILE = "/run/portfolio-log-ship/token.json"
DEFAULT_ENDPOINT = "https://logging.googleapis.com/v2/entries:write"
DEFAULT_DPKG_LOG = "/var/log/dpkg.log"
DEFAULT_MEMINFO = "/proc/meminfo"
DEFAULT_JOURNALCTL = "/usr/bin/journalctl"
BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"
UPTIME_PATH = "/proc/uptime"
SESSIONS_DIR = "/run/systemd/sessions"

STATE_FILE = "state.json"
LOCK_FILE = "lock"
STATE_VERSION = 1

MAX_JOURNAL_LINES = 5000
MAX_EVENTS_PER_RUN = 500
SUDO_LOOKAHEAD_LINES = 50
JOURNAL_READ_DEADLINE_SECONDS = 20.0
MAX_LINE_BYTES = 256 * 1024
HTTP_TIMEOUT_SECONDS = 10.0
MAX_RESPONSE_BYTES = 1024 * 1024
HEARTBEAT_INTERVAL_SECONDS = 300
HEARTBEAT_MAX_LAG_SECONDS = 1800
DAILY_MISSING_MIN_UPTIME_SECONDS = 600
DAILY_MISSING_HOUR_JST = 9
DAILY_MAX_LINES = 60
DAILY_MAX_LINE_CHARS = 300
MAX_FIELD_CHARS = 200

UNPARSED_TRACKED_KINDS = ("login", "file", "package", "deploy")
FILE_META_KEYS = frozenset({"type", "check", "package", "since", "accounts"})
FILE_TYPES = frozenset({"file", "link", "directory", "other"})
FILE_CHECKS = frozenset({"match", "mismatch", "none", "busy", "unknown"})
FILE_ACCOUNTS = frozenset({"added", "unchanged"})
FILE_PACKAGE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9+._-]*")

JST = timezone(timedelta(hours=9), "JST")

PARTIAL_ERRORS_TYPE = "type.googleapis.com/google.logging.v2.WriteLogEntriesPartialErrors"

LOGIND_OPENED_ID = "8d45620c1a4348dbb17410da57c60c66"
LOGIND_CLOSED_ID = "3354939424b4456d9802ca8333ed424a"

SYSTEMD_ALL_UNITS_EVENTS = {
    "d9b373ed55a64feb8242e02dbe79a49c": "failed",
    "be02cf6855d2428ba40df7e9d022f03d": "start_failed",
    "5eb03494b6584870a536b337290809b3": "restart_scheduled",
    "fe6faa94e7774663a0da52717891d8ef": "oom",
}
SYSTEMD_RESIDENT_EVENTS = {
    "39f53479d3a045ac8e11786248231fbf": "started",
    "9d1aaa27d60140bd96365438aad20286": "stopped",
}
SYSTEMD_STARTUP_FINISHED_ID = "b07a249cd024414a82dd00cd181378ff"
# シャットダウンの開始は、systemd 本体ではなく systemd-logind が記録する。
LOGIND_SHUTDOWN_ID = "98268866d1d54a499c4e98921d93bc40"

RESIDENT_SERVICES = (
    "portfolio-api.service",
    "nginx.service",
    "postgresql@*.service",
    "ssh.service",
    "tailscaled.service",
    "systemd-journald.service",
    "unattended-upgrades.service",
    "google-guest-agent.service",
    "google-guest-agent-manager.service",
)

# --- パーサー用正規表現 ---

SSH_ACCEPTED_RE = re.compile(
    r"Accepted (\S+) for (.+) from (\S+) port (\d+) ssh2(?:: (\S+) (SHA256:\S+))?",
    re.DOTALL,
)
SSH_FAILED_RE = re.compile(
    r"Failed (\S+) for (?:invalid user )?(.+) from (\S+) port (\d+) ssh2(?:: (?:(\S+) (SHA256:\S+)(?: .*)?|.*))?",
    re.DOTALL,
)
SSH_INVALID_USER_RE = re.compile(r"Invalid user (.+) from (\S+) port (\d+)", re.DOTALL)
SSH_PAM_SESSION_RE = re.compile(
    r"pam_unix\(sshd:session\): session (opened|closed) for user ([^\s(]+)(?:\(uid=\d+\))?(?: by .*)?",
    re.DOTALL,
)

CONSOLE_FAILED_RE = re.compile(r"FAILED LOGIN \(\d+\) on '([^']*)' FOR '(.+)', .*", re.DOTALL)
CONSOLE_PAM_SESSION_RE = re.compile(
    r"pam_unix\(login:session\): session (opened|closed) for user ([^\s(]+)(?:\(uid=\d+\))?(?: by .*)?",
    re.DOTALL,
)

SUDO_LINE_RE = re.compile(r"\s*(\S+) : (.*)", re.DOTALL)
# PWD や ENV が長く、COMMAND が次の行に回ったときの 1 行目。
SUDO_CUT_RE = re.compile(
    r"(?:(?P<reason>(?!TTY=|PWD=).+?) ; )?(?:TTY=(?P<tty>[^;\r\n]+?) ; )?PWD=.*",
    re.DOTALL,
)
SUDO_CONTINUED_RE = re.compile(r"\s*\S+ : \(command continued\)")
SUDO_REST_RE = re.compile(
    r"(?:(?P<reason>(?!TTY=|PWD=).+?) ; )?"
    r"(?:TTY=(?P<tty>[^;\r\n]+?) ; )?"
    r"PWD=(?P<pwd>.*?) ; "
    r"USER=(?P<target_user>[^;\r\n]+?) ; "
    r"(?:GROUP=[^;\r\n]+? ; )?"
    r"(?:ENV=.*? ; )?"
    r"COMMAND=(?P<command_rest>.*)",
    re.DOTALL,
)

FILE_WATCH_RE = re.compile(
    r"portfolio-file-watch: (追加|変更|削除): ([^\s]+?)(?:（表示を一部変更）)?(?:（読み取れません）)?(?: (\{.*\}))?"
)
FILE_CHANGE_MAP = {"追加": "added", "変更": "modified", "削除": "deleted"}

DEPLOY_PREFIX_RE = re.compile(
    r"(?:\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)? )?\d+-[0-9a-f]{40}: "
)
DEPLOY_SHA256_RE = re.compile(
    r"(?:\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)? )?(\d+-[0-9a-f]{40}): sha256 ([0-9a-f]{64})"
)
DEPLOY_RESULT_RE = re.compile(
    r"(?:\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)? )?(\d+-[0-9a-f]{40}): ([A-Za-z0-9_-]+)"
)

OOM_RE = re.compile(
    r"(Out of memory|Memory cgroup out of memory): Killed process (\d+) \((.+)\) total-vm:\d+kB, anon-rss:(\d+)kB(?:, .*)?",
    re.DOTALL,
)

DROP_PREFIXES = {
    "portfolio-drop4 ": ("input", 4),
    "portfolio-drop6 ": ("input", 6),
    "portfolio-meta4 ": ("metadata", 4),
    "portfolio-meta6 ": ("metadata", 6),
}
DROP_KV_RE = re.compile(r"([A-Z][A-Z0-9_]*)=([^ \t\r\n]*)")

DPKG_ACTION_PREFIX_RE = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} (?:install|upgrade|remove|purge) ")
DPKG_LINE_RE = re.compile(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) (install|upgrade|remove|purge) (\S+) (\S+) (\S+)")

HEALTH_ITEM_RE = re.compile(r"portfolio-health: (\[(?:OK|要確認|NG)\] .+)")
HEALTH_SUMMARY_RE = re.compile(r"portfolio-health: OK: (\d+) / 要確認: (\d+) / NG: (\d+)")
CERT_ITEM_RE = re.compile(r"portfolio-cert-check: (\[(?:OK|要確認|NG)\] .+)")
CERT_SUMMARY_RE = re.compile(r"portfolio-cert-check: OK: (\d+) / 要確認: (\d+) / NG: (\d+)")

URL_REDACT_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://\S*")
IP_CANDIDATE_RE = re.compile(
    r"(?<![A-Za-z0-9:.])"
    r"(?:(?:\d{1,3}\.){3}\d{1,3}(?:/\d{1,2})?"
    r"|(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f:.]*(?:/\d{1,3})?)"
    r"(?!(?:\.\d)|[A-Za-z0-9/])"
)
LONG_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{20,}")
SESSION_NAME_RE = re.compile(r"c?\d+")
CURSOR_PREFIX_RE = re.compile(rb'"__CURSOR"\s*:\s*"([^"\\]+)"')
SEQNUM_ID_PREFIX_RE = re.compile(rb'"__SEQNUM_ID"\s*:\s*"([^"\\]+)"')
SEQNUM_PREFIX_RE = re.compile(rb'"__SEQNUM"\s*:\s*"(\d+)"')


class FatalError(Exception):
    """終了コード 1 で終わるエラー。メッセージには秘密情報やログ本文を含めない。"""


class SendFailure(Exception):
    """送信の失敗。終了コード 0 のまま次の実行で再送する。"""

    def __init__(self, reason, unreachable=False):
        super().__init__(reason)
        self.reason = reason
        # 接続できないか応答がない。同じ実行の中では、続けて送らない。
        self.unreachable = unreachable


class _ReadTimeout(Exception):
    pass


def log(message, stream=None):
    print(f"portfolio-log-ship: {message}", file=stream or sys.stderr, flush=True)


# --- 文字列と時刻の処理 ---


def sanitize_ascii(value, max_len=MAX_FIELD_CHARS):
    """ASCII の印字可能文字だけを残し、ほかは ? にして max_len 文字で切る。"""
    cleaned = "".join(ch if 32 <= ord(ch) <= 126 else "?" for ch in value[:max_len])
    return cleaned


def _redact_long_token(match):
    text = match.group(0)
    if any(ch.isdigit() for ch in text):
        return "[伏せ字]"
    return text


def _is_valid_ip_or_network(text):
    try:
        if "/" in text:
            ipaddress.ip_network(text, strict=False)
        else:
            ipaddress.ip_address(text)
        return True
    except ValueError:
        return False


def _redact_ip(match):
    text = match.group(0)
    if _is_valid_ip_or_network(text):
        return "[伏せ字]"
    if text[-1] in (":", ".") and not text.endswith("::"):
        trimmed = text[:-1]
        if _is_valid_ip_or_network(trimmed):
            return f"[伏せ字]{text[-1]}"
    return text


def sanitize_daily_line(line, max_len=DAILY_MAX_LINE_CHARS):
    """日次ヘルスチェック等の行から制御文字・書字方向制御文字を除き、URL・IP・長い英数字を伏せる。"""
    filtered = "".join(
        ch for ch in line if unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Zl", "Zp")
    )
    redacted = URL_REDACT_RE.sub("[伏せ字]", filtered)
    redacted = IP_CANDIDATE_RE.sub(_redact_ip, redacted)
    redacted = LONG_TOKEN_RE.sub(_redact_long_token, redacted)
    return redacted[:max_len]


def format_rfc3339_utc_from_epoch(epoch_sec):
    sec = int(epoch_sec)
    usec = int(round((epoch_sec - sec) * 1_000_000))
    if usec >= 1_000_000:
        sec += 1
        usec -= 1_000_000
    elif usec < 0:
        sec -= 1
        usec += 1_000_000
    return datetime.fromtimestamp(sec, timezone.utc).replace(microsecond=usec).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def format_rfc3339_utc_from_us(raw_us):
    sec, usec = divmod(raw_us, 1_000_000)
    return datetime.fromtimestamp(sec, timezone.utc).replace(microsecond=usec).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def make_insert_id(seed):
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]


def parse_ip(raw):
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        return None


def parse_int(raw):
    if isinstance(raw, str) and raw.isascii() and raw.isdigit():
        return int(raw)
    return None


def is_resident_service(unit):
    if not isinstance(unit, str):
        return False
    return any(fnmatch.fnmatchcase(unit, pattern) for pattern in RESIDENT_SERVICES)


def is_non_bool_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


# --- 状態ファイル ---


DAILY_MEMORY_KEYS = ("mem_available_min_kb", "mem_available_min_at", "swap_used_max_kb")


def default_daily_bucket():
    return {"completed": None, "in_progress": []}


def default_daily_state(today_jst):
    return {
        "date": today_jst,
        "mem_available_min_kb": None,
        "mem_available_min_at": None,
        "swap_used_max_kb": None,
        "health": default_daily_bucket(),
        "cert_check": default_daily_bucket(),
    }


def is_valid_daily_bucket(bucket):
    if not isinstance(bucket, dict):
        return False
    completed = bucket.get("completed")
    if completed is not None:
        if not isinstance(completed, dict):
            return False
        for key in ("ok", "warn", "ng"):
            if not is_non_bool_int(completed.get(key)) or completed[key] < 0:
                return False
        lines = completed.get("lines")
        if not isinstance(lines, list) or not all(isinstance(x, str) for x in lines):
            return False
    in_progress = bucket.get("in_progress")
    if not isinstance(in_progress, list) or not all(isinstance(x, str) for x in in_progress):
        return False
    return True


def is_valid_state(state):
    if not isinstance(state, dict) or state.get("version") != STATE_VERSION:
        return False
    journal = state.get("journal")
    if not isinstance(journal, dict):
        return False
    if journal.get("cursor") is not None and not isinstance(journal.get("cursor"), str):
        return False
    if journal.get("seqnum_id") is not None and not isinstance(journal.get("seqnum_id"), str):
        return False
    if journal.get("seqnum") is not None and (not is_non_bool_int(journal.get("seqnum")) or journal["seqnum"] < 0):
        return False

    dpkg = state.get("dpkg")
    if not isinstance(dpkg, dict):
        return False
    if not is_non_bool_int(dpkg.get("inode")) or dpkg["inode"] < 0:
        return False
    if not is_non_bool_int(dpkg.get("offset")) or dpkg["offset"] < 0:
        return False

    counts = state.get("counts")
    if not isinstance(counts, dict):
        return False
    for key in ("dropped", "unparsed", "lost", "lost_dpkg_files", "shipped"):
        if not is_non_bool_int(counts.get(key)) or counts[key] < 0:
            return False
    unparsed_by_kind = counts.get("unparsed_by_kind")
    if unparsed_by_kind is not None:
        if not isinstance(unparsed_by_kind, dict):
            return False
        for kind, count in unparsed_by_kind.items():
            if kind not in UNPARSED_TRACKED_KINDS or not is_non_bool_int(count) or count < 0:
                return False

    hb = state.get("last_heartbeat_bucket")
    if hb is not None and not is_non_bool_int(hb):
        return False
    sent_date = state.get("daily_sent_date")
    if sent_date is not None and not isinstance(sent_date, str):
        return False

    daily = state.get("daily")
    if not isinstance(daily, dict):
        return False
    if daily.get("date") is not None and not isinstance(daily.get("date"), str):
        return False
    if daily.get("mem_available_min_kb") is not None and (
        not is_non_bool_int(daily.get("mem_available_min_kb")) or daily["mem_available_min_kb"] < 0
    ):
        return False
    if daily.get("mem_available_min_at") is not None and not isinstance(daily.get("mem_available_min_at"), str):
        return False
    if daily.get("swap_used_max_kb") is not None and (
        not is_non_bool_int(daily.get("swap_used_max_kb")) or daily["swap_used_max_kb"] < 0
    ):
        return False
    if not is_valid_daily_bucket(daily.get("health")) or not is_valid_daily_bucket(daily.get("cert_check")):
        return False

    if not isinstance(state.get("send_failed"), bool):
        return False
    return True


def acquire_lock(state_dir):
    lock_path = os.path.join(state_dir, LOCK_FILE)
    try:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError as e:
        raise FatalError(f"ロックファイルを開けません（{type(e).__name__}）") from e
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as e:
        os.close(fd)
        raise FatalError("別の実行が続いています") from e
    return fd


def save_state(state_dir, state):
    tmp_path = os.path.join(state_dir, STATE_FILE + ".tmp")
    target_path = os.path.join(state_dir, STATE_FILE)
    text = json.dumps(state, sort_keys=True, ensure_ascii=False)
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target_path)
    except OSError as e:
        raise FatalError(f"状態ファイルを書き込めません（{type(e).__name__}）") from e


def load_state_if_exists(state_dir):
    path = os.path.join(state_dir, STATE_FILE)
    if not os.path.lexists(path):
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError, RecursionError) as e:
        raise FatalError(f"状態ファイルを読めません（{type(e).__name__}）") from e
    if not is_valid_state(state):
        raise FatalError("状態ファイルの形式が不正です")
    state["counts"].setdefault("unparsed_by_kind", {})
    return state


# --- システム情報の読み取り ---


def read_meminfo(path):
    values = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and parts[0].endswith(":"):
                    key = parts[0][:-1]
                    if key in ("MemAvailable", "SwapTotal", "SwapFree") and parts[1].isdigit():
                        values[key] = int(parts[1])
    except OSError as e:
        raise FatalError(f"meminfo を読めません（{type(e).__name__}）") from e
    if "MemAvailable" not in values:
        raise FatalError("meminfo に MemAvailable がありません")
    swap_total = values.get("SwapTotal", 0)
    swap_free = values.get("SwapFree", 0)
    swap_used = max(0, swap_total - swap_free)
    return values["MemAvailable"], swap_used


def update_daily_memory(state, mem_available_kb, swap_used_kb, now, today_jst):
    # メモリの極値は、前回の要約から次の要約までを集計する。日付が変わっても消さない。
    if state["daily"]["date"] != today_jst:
        previous = state["daily"]
        state["daily"] = default_daily_state(today_jst)
        for key in DAILY_MEMORY_KEYS:
            state["daily"][key] = previous[key]
    daily = state["daily"]
    if daily["mem_available_min_kb"] is None or mem_available_kb < daily["mem_available_min_kb"]:
        daily["mem_available_min_kb"] = mem_available_kb
        daily["mem_available_min_at"] = format_rfc3339_utc_from_epoch(now)
    if daily["swap_used_max_kb"] is None or swap_used_kb > daily["swap_used_max_kb"]:
        daily["swap_used_max_kb"] = swap_used_kb


def read_boot_id():
    try:
        with open(BOOT_ID_PATH, "r", encoding="utf-8") as f:
            return sanitize_ascii(f.read().strip(), 64)
    except OSError as e:
        raise FatalError(f"boot_id を読めません（{type(e).__name__}）") from e


def read_uptime_seconds():
    try:
        with open(UPTIME_PATH, "r", encoding="utf-8") as f:
            first = f.read().split()[0]
            return max(0, int(float(first)))
    except (OSError, ValueError, IndexError) as e:
        raise FatalError(f"uptime を読めません（{type(e).__name__}）") from e


def read_disk_used_percent():
    try:
        st = os.statvfs("/")
    except OSError as e:
        raise FatalError(f"ディスク使用率を取得できません（{type(e).__name__}）") from e
    used = max(0, st.f_blocks - st.f_bfree)
    denom = used + max(0, st.f_bavail)
    if denom <= 0:
        return 0
    return min(100, (used * 100) // denom)


def count_active_sessions():
    try:
        names = os.listdir(SESSIONS_DIR)
    except OSError:
        return None
    return sum(1 for name in names if SESSION_NAME_RE.fullmatch(name))


# --- トークンと HTTP 送信 ---


def load_token(token_file, now):
    try:
        fd = os.open(token_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    for key in ("access_token", "project_id", "instance_id", "zone"):
        if not isinstance(data.get(key), str) or not data[key]:
            return None
    expires_at = data.get("expires_at")
    if not is_number(expires_at) or expires_at <= now:
        return None
    return data


def discard_rejected_token(token_file, reason):
    """HTTP 401 のときはトークンを消し、次の実行で取得し直させる。"""
    if reason == "http_401":
        try:
            os.unlink(token_file)
        except OSError:
            pass


def parse_endpoint(raw_url):
    parsed = urllib.parse.urlsplit(raw_url)
    if parsed.username is not None or parsed.password is not None or parsed.fragment:
        raise FatalError("endpoint の形式が不正です")
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    if parsed.scheme == "https":
        if not parsed.hostname:
            raise FatalError("endpoint のホスト名が空です")
        return "https", parsed.hostname, parsed.port or 443, path
    if parsed.scheme == "http":
        if parsed.hostname != "::1" or parsed.port is None or not parsed.netloc.startswith("[::1]:"):
            raise FatalError("http の endpoint は [::1]:<ポート> だけ許可されています")
        return "http", "::1", parsed.port, path
    raise FatalError("endpoint のスキームが不正です")


def create_ipv6_socket(host, port, timeout):
    infos = socket.getaddrinfo(host, port, socket.AF_INET6, socket.SOCK_STREAM)
    if not infos:
        raise OSError("no_ipv6_address")
    # アドレスが複数あっても、接続にかける時間の合計を timeout 以内にする。
    deadline = time.monotonic() + timeout
    last_err = None
    for family, socktype, proto, _, sockaddr in infos:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        sock = None
        try:
            sock = socket.socket(family, socktype, proto)
            sock.settimeout(remaining)
            sock.connect(sockaddr)
            sock.settimeout(timeout)
            return sock
        except OSError as e:
            last_err = e
            if sock is not None:
                sock.close()
    raise last_err or OSError("connect_failed")


class IPv6HTTPConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = create_ipv6_socket(self.host, self.port, self.timeout)


class IPv6HTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        raw_sock = create_ipv6_socket(self.host, self.port, self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)
        except BaseException:
            raw_sock.close()
            raise


def parse_partial_drop_count(body_bytes, entry_count):
    """HTTP 400 の応答が、すべてコード 3 の有効な WriteLogEntriesPartialErrors なら件数を返す。"""
    try:
        data = json.loads(body_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    error = data.get("error")
    if not isinstance(error, dict):
        return None
    details = error.get("details")
    if not isinstance(details, list):
        return None
    partial_details = [
        item for item in details if isinstance(item, dict) and item.get("@type") == PARTIAL_ERRORS_TYPE
    ]
    if len(partial_details) != 1:
        return None
    entry_errors = partial_details[0].get("logEntryErrors")
    if not isinstance(entry_errors, dict) or not entry_errors:
        return None
    seen = set()
    for key, value in entry_errors.items():
        if not isinstance(key, str) or not key.isascii() or not key.isdigit():
            return None
        if len(key) > 1 and key.startswith("0"):
            return None
        index = int(key)
        if index < 0 or index >= entry_count or index in seen:
            return None
        seen.add(index)
        if not isinstance(value, dict) or not is_non_bool_int(value.get("code")) or value["code"] != 3:
            return None
    return len(seen)


def post_entries(endpoint_info, token, entries, allow_partial_drop=False):
    """Cloud Logging へエントリを送信する。捨てた件数（0 以上）を返す。失敗時は SendFailure を送出。"""
    if token is None:
        raise SendFailure("no_token")
    scheme, host, port, path = endpoint_info
    body = json.dumps({"partialSuccess": True, "entries": entries}, ensure_ascii=False).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {token['access_token']}",
        "Content-Type": "application/json; charset=utf-8",
        "Connection": "close",
    }
    if scheme == "https":
        context = ssl.create_default_context()
        conn = IPv6HTTPSConnection(host, port, timeout=HTTP_TIMEOUT_SECONDS, context=context)
    else:
        conn = IPv6HTTPConnection(host, port, timeout=HTTP_TIMEOUT_SECONDS)
    try:
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        resp_body = resp.read(MAX_RESPONSE_BYTES + 1)
        status = resp.status
    except TimeoutError as e:
        raise SendFailure("timeout", unreachable=True) from e
    except (http.client.HTTPException, OSError, ssl.SSLError) as e:
        raise SendFailure(type(e).__name__, unreachable=True) from e
    finally:
        conn.close()

    if 200 <= status < 300:
        return 0
    if status == 400 and allow_partial_drop and len(resp_body) <= MAX_RESPONSE_BYTES:
        dropped = parse_partial_drop_count(resp_body, len(entries))
        if dropped is not None:
            return dropped
    raise SendFailure(f"http_{status}")


def build_log_entry(token, log_id, timestamp, insert_id, payload, severity="INFO"):
    return {
        "logName": f"projects/{token['project_id']}/logs/{log_id}",
        "resource": {
            "type": "gce_instance",
            "labels": {
                "project_id": token["project_id"],
                "instance_id": token["instance_id"],
                "zone": token["zone"],
            },
        },
        "timestamp": timestamp,
        "insertId": insert_id,
        "severity": severity,
        "jsonPayload": payload,
    }


# --- イベント判定 ---


def attach_boot_id(entry, payload):
    boot_id = entry.get("_BOOT_ID")
    if isinstance(boot_id, str) and boot_id:
        payload["boot_id"] = sanitize_ascii(boot_id, 64)


def parse_sshd(entry, msg):
    pid = parse_int(entry.get("_PID"))
    m = SSH_ACCEPTED_RE.fullmatch(msg)
    if m:
        payload = {
            "kind": "login",
            "via": "ssh",
            "result": "accepted",
            "method": sanitize_ascii(m.group(1)),
            "user": sanitize_ascii(m.group(2)),
        }
        ip = parse_ip(m.group(3))
        if ip is not None:
            payload["ip"] = ip
        payload["port"] = int(m.group(4))
        if m.group(5) is not None:
            payload["key_type"] = sanitize_ascii(m.group(5))
            payload["fingerprint"] = sanitize_ascii(m.group(6))
        if pid is not None:
            payload["pid"] = pid
        attach_boot_id(entry, payload)
        return payload, False, None

    m = SSH_FAILED_RE.fullmatch(msg)
    if m:
        payload = {
            "kind": "login",
            "via": "ssh",
            "result": "failed",
            "method": sanitize_ascii(m.group(1)),
            "user": sanitize_ascii(m.group(2)),
        }
        ip = parse_ip(m.group(3))
        if ip is not None:
            payload["ip"] = ip
        payload["port"] = int(m.group(4))
        if m.group(5) is not None:
            payload["key_type"] = sanitize_ascii(m.group(5))
            payload["fingerprint"] = sanitize_ascii(m.group(6))
        if pid is not None:
            payload["pid"] = pid
        attach_boot_id(entry, payload)
        return payload, False, None

    m = SSH_INVALID_USER_RE.fullmatch(msg)
    if m:
        payload = {
            "kind": "login",
            "via": "ssh",
            "result": "invalid_user",
            "user": sanitize_ascii(m.group(1)),
        }
        ip = parse_ip(m.group(2))
        if ip is not None:
            payload["ip"] = ip
        payload["port"] = int(m.group(3))
        if pid is not None:
            payload["pid"] = pid
        attach_boot_id(entry, payload)
        return payload, False, None

    m = SSH_PAM_SESSION_RE.fullmatch(msg)
    if m:
        payload = {
            "kind": "login",
            "via": "ssh",
            "result": m.group(1),
            "user": sanitize_ascii(m.group(2)),
        }
        if pid is not None:
            payload["pid"] = pid
        attach_boot_id(entry, payload)
        return payload, False, None

    if msg.startswith(("Accepted ", "pam_unix(sshd:session): session ")):
        return None, True, "login"
    if msg.startswith(("Failed ", "Invalid user ")):
        return None, True, None
    return None, False, None


def parse_console_login(entry, msg):
    pid = parse_int(entry.get("_PID"))
    m = CONSOLE_FAILED_RE.fullmatch(msg)
    if m:
        payload = {
            "kind": "login",
            "via": "console",
            "result": "failed",
            "tty": sanitize_ascii(m.group(1)),
            "user": sanitize_ascii(m.group(2)),
        }
        if pid is not None:
            payload["pid"] = pid
        attach_boot_id(entry, payload)
        return payload, False, None

    m = CONSOLE_PAM_SESSION_RE.fullmatch(msg)
    if m:
        payload = {
            "kind": "login",
            "via": "console",
            "result": m.group(1),
            "user": sanitize_ascii(m.group(2)),
        }
        if pid is not None:
            payload["pid"] = pid
        attach_boot_id(entry, payload)
        return payload, False, None

    if msg.startswith("pam_unix(login:session): session "):
        return None, True, "login"
    if msg.startswith("FAILED LOGIN "):
        return None, True, None
    return None, False, None


def parse_sudo(msg):
    if msg.startswith("pam_unix(sudo:"):
        return None, False
    line_match = SUDO_LINE_RE.fullmatch(msg)
    if not line_match:
        return None, ("COMMAND=" in msg)
    user = line_match.group(1)
    rest = line_match.group(2)
    # 長いログは sudo が複数行に分ける。2 行目以降の中身は送らない（update_split_sudo で 1 行目の判定だけに使う）。
    if rest.startswith("(command continued)"):
        return None, False
    m = SUDO_REST_RE.fullmatch(rest)
    if not m:
        cut = SUDO_CUT_RE.fullmatch(rest)
        if not cut:
            return None, ("COMMAND=" in rest)
        payload = {
            "kind": "sudo",
            "user": sanitize_ascii(user),
            "allowed": cut.group("reason") is None,
            "undetermined": True,
        }
        if cut.group("tty") is not None:
            payload["tty"] = sanitize_ascii(cut.group("tty"))
        return payload, False

    reason = m.group("reason")
    tty = m.group("tty")
    target_user = m.group("target_user")
    command_rest = m.group("command_rest")

    if not command_rest or command_rest[0].isspace():
        command = ""
    else:
        command = command_rest.split(None, 1)[0]

    undetermined = (
        rest.count("COMMAND=") >= 2
        or rest.count("USER=") >= 2
        or (command != "sudoedit" and not command.startswith("/"))
    )

    payload = {
        "kind": "sudo",
        "user": sanitize_ascii(user),
        "allowed": reason is None,
    }
    if tty is not None:
        payload["tty"] = sanitize_ascii(tty)
    if undetermined:
        payload["undetermined"] = True
    else:
        payload["target_user"] = sanitize_ascii(target_user)
        payload["command"] = sanitize_ascii(command)
    return payload, False


def parse_file_watch(msg):
    m = FILE_WATCH_RE.fullmatch(msg)
    if m:
        payload = {
            "kind": "file",
            "change": FILE_CHANGE_MAP[m.group(1)],
            "path": sanitize_ascii(m.group(2)),
        }
        raw_meta = m.group(3)
        if raw_meta is not None:
            if not raw_meta.isascii():
                return None, True, "file"
            try:
                meta = json.loads(raw_meta)
            except (ValueError, RecursionError):
                return None, True, "file"
            if not isinstance(meta, dict) or not set(meta.keys()).issubset(FILE_META_KEYS):
                return None, True, "file"
            item_type = meta.get("type")
            check = meta.get("check")
            if not isinstance(item_type, str) or item_type not in FILE_TYPES:
                return None, True, "file"
            if not isinstance(check, str) or check not in FILE_CHECKS:
                return None, True, "file"
            payload["type"] = item_type
            payload["check"] = check
            if "package" in meta:
                pkg = meta["package"]
                if not isinstance(pkg, str) or len(pkg) > MAX_FIELD_CHARS or not FILE_PACKAGE_RE.fullmatch(pkg):
                    return None, True, "file"
                payload["package"] = pkg
            if "since" in meta:
                since = meta["since"]
                if not is_non_bool_int(since) or since < 0:
                    return None, True, "file"
                try:
                    payload["since"] = datetime.fromtimestamp(since, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                except (OSError, OverflowError, ValueError):
                    return None, True, "file"
            if "accounts" in meta:
                accounts = meta["accounts"]
                if not isinstance(accounts, str) or accounts not in FILE_ACCOUNTS:
                    return None, True, "file"
                payload["accounts"] = accounts
        return payload, False, None
    if msg.startswith(("portfolio-file-watch: 追加:", "portfolio-file-watch: 変更:", "portfolio-file-watch: 削除:")):
        return None, True, "file"
    return None, False, None


def parse_deploy(msg):
    m = DEPLOY_SHA256_RE.fullmatch(msg)
    if m:
        return {"kind": "deploy", "target": sanitize_ascii(m.group(1)), "sha256": m.group(2)}, False, None
    m = DEPLOY_RESULT_RE.fullmatch(msg)
    if m:
        return {"kind": "deploy", "target": sanitize_ascii(m.group(1)), "result": sanitize_ascii(m.group(2))}, False, None
    if DEPLOY_PREFIX_RE.match(msg):
        return None, True, "deploy"
    return None, False, None


def parse_kernel(msg):
    for prefix, (rule, family) in DROP_PREFIXES.items():
        if msg.startswith(prefix):
            rest = msg[len(prefix):]
            if "\n" in rest or "\r" in rest:
                return None, True
            fields = {}
            for tok in rest.split(" "):
                # [ から後ろは、ICMP エラーに入っている元のパケットなどで、このパケットの項目ではない。
                if tok.startswith("["):
                    break
                # OPT (…) や SYN のような、KEY=VALUE でない語は使わない。
                km = DROP_KV_RE.fullmatch(tok)
                if km:
                    fields.setdefault(km.group(1), km.group(2))
            if "SRC" not in fields or "DST" not in fields or "PROTO" not in fields:
                return None, True
            payload = {"kind": "drop", "rule": rule, "family": family}
            if fields.get("IN"):
                payload["in"] = sanitize_ascii(fields["IN"])
            if fields.get("OUT"):
                payload["out"] = sanitize_ascii(fields["OUT"])
            src = parse_ip(fields["SRC"])
            if src is not None:
                payload["src"] = src
            dst = parse_ip(fields["DST"])
            if dst is not None:
                payload["dst"] = dst
            if fields.get("PROTO"):
                payload["proto"] = sanitize_ascii(fields["PROTO"])
            for src_key, dst_key in (("SPT", "spt"), ("DPT", "dpt"), ("UID", "uid")):
                val = parse_int(fields.get(src_key))
                if val is not None:
                    payload[dst_key] = val
            return payload, False

    m = OOM_RE.fullmatch(msg)
    if m:
        scope = "system" if m.group(1) == "Out of memory" else "cgroup"
        return {
            "kind": "oom",
            "scope": scope,
            "pid": int(m.group(2)),
            "process": sanitize_ascii(m.group(3)),
            "anon_rss_kb": int(m.group(4)),
        }, False
    if msg.startswith(("Out of memory: Killed process ", "Memory cgroup out of memory: Killed process ")):
        return None, True
    return None, False


def collect_daily_report_line(entry, msg, daily_state, today_jst, entry_epoch):
    """portfolio-health / portfolio-cert-check の今日の行を状態に集める。"""
    unit = entry.get("_SYSTEMD_UNIT")
    if entry.get("_UID") != "0" or unit not in ("portfolio-health.service", "portfolio-cert-check.service"):
        return False
    entry_jst_date = datetime.fromtimestamp(entry_epoch, JST).strftime("%Y-%m-%d")
    if entry_jst_date != today_jst:
        return True
    if unit == "portfolio-health.service":
        bucket = daily_state["health"]
        item_re, summary_re = HEALTH_ITEM_RE, HEALTH_SUMMARY_RE
    else:
        bucket = daily_state["cert_check"]
        item_re, summary_re = CERT_ITEM_RE, CERT_SUMMARY_RE

    m = item_re.fullmatch(msg)
    if m:
        if len(bucket["in_progress"]) < DAILY_MAX_LINES:
            bucket["in_progress"].append(sanitize_daily_line(m.group(1), DAILY_MAX_LINE_CHARS))
        return True
    m = summary_re.fullmatch(msg)
    if m:
        bucket["completed"] = {
            "ok": int(m.group(1)),
            "warn": int(m.group(2)),
            "ng": int(m.group(3)),
            "lines": bucket["in_progress"][:DAILY_MAX_LINES],
        }
        bucket["in_progress"] = []
        return True
    return True


def parse_journal_entry(entry, daily_state, today_jst, entry_epoch):
    """1 件の journal JSON を解析し、(payload or None, unparsed_bool, unparsed_kind or None) を返す。"""
    unit = entry.get("_SYSTEMD_UNIT")
    target_unit = entry.get("UNIT")
    # 自分自身のログは最初に除く。
    if unit == "portfolio-log-ship.service":
        return None, False, None
    if isinstance(target_unit, str) and target_unit.startswith("portfolio-log-ship."):
        return None, False, None

    uid = entry.get("_UID")
    pid = entry.get("_PID")
    comm = entry.get("_COMM")
    exe = entry.get("_EXE")
    transport = entry.get("_TRANSPORT")
    msg_id = entry.get("MESSAGE_ID")

    # MESSAGE を読まない系統を先に判定する。
    if uid == "0" and unit == "systemd-logind.service" and msg_id in (LOGIND_OPENED_ID, LOGIND_CLOSED_ID):
        payload = {
            "kind": "login",
            "via": "logind",
            "result": "opened" if msg_id == LOGIND_OPENED_ID else "closed",
        }
        if isinstance(entry.get("USER_ID"), str) and entry["USER_ID"]:
            payload["user"] = sanitize_ascii(entry["USER_ID"])
        if isinstance(entry.get("SESSION_ID"), str) and entry["SESSION_ID"]:
            payload["session"] = sanitize_ascii(entry["SESSION_ID"])
        attach_boot_id(entry, payload)
        return payload, False, None

    is_startup = pid == "1" and comm == "systemd" and msg_id == SYSTEMD_STARTUP_FINISHED_ID
    is_shutdown = uid == "0" and unit == "systemd-logind.service" and msg_id == LOGIND_SHUTDOWN_ID
    if is_startup or is_shutdown:
        payload = {"kind": "boot", "event": "started" if is_startup else "shutdown"}
        attach_boot_id(entry, payload)
        return payload, False, None

    if pid == "1" and comm == "systemd" and isinstance(msg_id, str):
        event_name = SYSTEMD_ALL_UNITS_EVENTS.get(msg_id)
        if event_name is None and msg_id in SYSTEMD_RESIDENT_EVENTS and is_resident_service(target_unit):
            event_name = SYSTEMD_RESIDENT_EVENTS[msg_id]
        if event_name is not None:
            payload = {"kind": "service", "event": event_name}
            if isinstance(target_unit, str) and target_unit:
                payload["unit"] = sanitize_ascii(target_unit)
            if isinstance(entry.get("UNIT_RESULT"), str) and entry["UNIT_RESULT"]:
                payload["result"] = sanitize_ascii(entry["UNIT_RESULT"])
            if isinstance(entry.get("EXIT_CODE"), str) and entry["EXIT_CODE"]:
                payload["exit_code"] = sanitize_ascii(entry["EXIT_CODE"])
            raw_exit_status = entry.get("EXIT_STATUS")
            if isinstance(raw_exit_status, str) and raw_exit_status:
                parsed_status = parse_int(raw_exit_status)
                payload["exit_status"] = parsed_status if parsed_status is not None else sanitize_ascii(raw_exit_status)
            restarts = parse_int(entry.get("N_RESTARTS"))
            if restarts is not None:
                payload["restarts"] = restarts
            return payload, False, None
        return None, False, None

    # ここから先は送信元を確認してから MESSAGE を読む。
    is_health_or_cert = uid == "0" and unit in ("portfolio-health.service", "portfolio-cert-check.service")
    is_sshd = (
        uid == "0"
        and comm in ("sshd", "sshd-session")
        and exe in ("/usr/sbin/sshd", "/usr/lib/openssh/sshd-session")
    )
    is_console_login = uid == "0" and comm == "login" and exe == "/usr/bin/login"
    is_sudo = comm == "sudo" and exe == "/usr/bin/sudo"
    is_file_watch = uid == "0" and unit == "portfolio-file-watch.service"
    is_deploy = (
        unit == "portfolio-deploy.service"
        and comm == "portfolio-deplo"
        and exe == "/usr/local/bin/portfolio-deploy"
    )
    is_kernel = transport == "kernel"

    if not (is_health_or_cert or is_sshd or is_console_login or is_sudo or is_file_watch or is_deploy or is_kernel):
        return None, False, None

    msg = entry.get("MESSAGE")
    if not isinstance(msg, str):
        if is_file_watch:
            return None, True, "file"
        if is_deploy:
            return None, True, "deploy"
        return None, True, None

    if is_health_or_cert:
        collect_daily_report_line(entry, msg, daily_state, today_jst, entry_epoch)
        return None, False, None
    if is_sshd:
        return parse_sshd(entry, msg)
    if is_console_login:
        return parse_console_login(entry, msg)
    if is_sudo:
        payload, is_unparsed = parse_sudo(msg)
        return payload, is_unparsed, None
    if is_file_watch:
        return parse_file_watch(msg)
    if is_deploy:
        return parse_deploy(msg)
    if is_kernel:
        payload, is_unparsed = parse_kernel(msg)
        return payload, is_unparsed, None
    return None, False, None


def update_split_sudo(entry, payload, sudo_payloads):
    """複数行に分かれた sudo のログを調べる。1 行目がわからない続きの行なら True を返す。

    作業ディレクトリの名前に偽の USER= と COMMAND= を入れて長くすると、1 行目には偽物だけが残る。
    続きの行に USER= か COMMAND= があれば、1 行目のコマンド名と対象ユーザーを送らない。
    """
    if entry.get("_COMM") != "sudo" or entry.get("_EXE") != "/usr/bin/sudo":
        return False
    pid = entry.get("_PID")
    msg = entry.get("MESSAGE")
    if not isinstance(msg, str) or not SUDO_CONTINUED_RE.match(msg):
        if payload is not None:
            sudo_payloads[pid] = payload
        return False
    if "USER=" not in msg and "COMMAND=" not in msg:
        return False
    first = sudo_payloads.get(pid)
    if first is None:
        return True
    first.pop("command", None)
    first.pop("target_user", None)
    first["undetermined"] = True
    return False


# --- journal と dpkg.log の読み取り ---


def iter_pipe_lines(fd, deadline, max_line_bytes):
    """パイプから 1 行ずつ読む。deadline を超えたら _ReadTimeout、max_line_bytes 超えは too_long=True。"""
    buf = bytearray()
    discarding = False
    too_long_prefix = bytearray()

    while True:
        while not discarding:
            nl = buf.find(b"\n")
            if nl == -1:
                break
            if time.monotonic() >= deadline:
                raise _ReadTimeout
            raw = bytes(buf[:nl])
            del buf[: nl + 1]
            if raw.endswith(b"\r"):
                raw = raw[:-1]
            if len(raw) > max_line_bytes:
                yield None, True, raw[:max_line_bytes]
            else:
                yield raw, False, b""

        if not discarding and len(buf) > max_line_bytes + 1:
            too_long_prefix = bytearray(buf[:max_line_bytes])
            buf.clear()
            discarding = True

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _ReadTimeout
        ready, _, _ = select.select([fd], [], [], remaining)
        if not ready:
            raise _ReadTimeout
        chunk = os.read(fd, 65536)
        if not chunk:
            if discarding:
                yield None, True, bytes(too_long_prefix)
            elif buf:
                raw = bytes(buf).rstrip(b"\r\n")
                if len(raw) > max_line_bytes:
                    yield None, True, raw[:max_line_bytes]
                else:
                    yield raw, False, b""
            return
        if discarding:
            nl = chunk.find(b"\n")
            if nl != -1:
                discarding = False
                buf.extend(chunk[nl + 1 :])
                yield None, True, bytes(too_long_prefix)
                too_long_prefix.clear()
        else:
            buf.extend(chunk)


def stop_process(proc):
    if proc.stdout is not None:
        try:
            proc.stdout.close()
        except OSError:
            pass
    try:
        proc.terminate()
    except OSError:
        pass
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        proc.wait(timeout=2)


def read_journal_tail(journalctl_path):
    """--init 用に、journal の末尾のカーソルと連番を取得する。"""
    try:
        proc = subprocess.Popen(
            [journalctl_path, "-n", "1", "-o", "json", "--no-pager"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError as e:
        raise FatalError(f"journalctl を起動できません（{type(e).__name__}）") from e

    last_cursor = None
    last_seqnum_id = None
    last_seqnum = None
    deadline = time.monotonic() + JOURNAL_READ_DEADLINE_SECONDS
    try:
        for line_bytes, too_long, prefix in iter_pipe_lines(proc.stdout.fileno(), deadline, MAX_LINE_BYTES):
            if too_long:
                cm = CURSOR_PREFIX_RE.search(prefix)
                if cm:
                    last_cursor = cm.group(1).decode("ascii", "ignore")
                continue
            if not line_bytes:
                continue
            try:
                entry = json.loads(line_bytes.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if isinstance(entry, dict):
                if isinstance(entry.get("__CURSOR"), str):
                    last_cursor = entry["__CURSOR"]
                if isinstance(entry.get("__SEQNUM_ID"), str):
                    last_seqnum_id = entry["__SEQNUM_ID"]
                seq = parse_int(entry.get("__SEQNUM"))
                if seq is not None:
                    last_seqnum = seq
    except _ReadTimeout as e:
        stop_process(proc)
        raise FatalError("journalctl の読み取りがタイムアウトしました") from e
    finally:
        if proc.stdout is not None:
            proc.stdout.close()

    rc = proc.wait(timeout=5)
    if rc != 0:
        raise FatalError(f"journalctl が異常終了しました（終了コード {rc}）")
    return {"cursor": last_cursor, "seqnum_id": last_seqnum_id, "seqnum": last_seqnum}


def update_seqnum_tracking(journal_state, seqnum_id, seqnum):
    lost = 0
    if isinstance(seqnum_id, str) and seqnum is not None:
        if journal_state["seqnum_id"] == seqnum_id and journal_state["seqnum"] is not None:
            if seqnum > journal_state["seqnum"] + 1:
                lost = seqnum - journal_state["seqnum"] - 1
        journal_state["seqnum_id"] = seqnum_id
        journal_state["seqnum"] = seqnum
    return lost


def read_journal_batch(args, journal_state, daily_state, today_jst, now):
    cmd = [args.journalctl]
    if journal_state["cursor"] is not None:
        cmd.append(f"--after-cursor={journal_state['cursor']}")
    cmd.extend(["-o", "json", "--all", "--no-pager"])

    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError as e:
        raise FatalError(f"journalctl を起動できません（{type(e).__name__}）") from e

    events = []
    unparsed = 0
    unparsed_by_kind = {}
    lost = 0
    lines_read = 0
    stopped_early = False
    last_read_ts = None
    sudo_payloads = {}
    lookahead = None
    deadline = time.monotonic() + JOURNAL_READ_DEADLINE_SECONDS

    try:
        for line_bytes, too_long, prefix in iter_pipe_lines(proc.stdout.fileno(), deadline, MAX_LINE_BYTES):
            if lookahead is not None:
                # 上限の後ろにある sudo の続きの行だけを見る。位置は進めず、次の実行で読み直す。
                if lookahead == 0:
                    break
                lookahead -= 1
                try:
                    entry = json.loads(line_bytes.decode("utf-8")) if line_bytes else None
                except (UnicodeDecodeError, ValueError):
                    entry = None
                if isinstance(entry, dict):
                    update_split_sudo(entry, None, sudo_payloads)
                continue

            lines_read += 1
            if too_long:
                unparsed += 1
                cm = CURSOR_PREFIX_RE.search(prefix)
                if cm:
                    journal_state["cursor"] = cm.group(1).decode("ascii", "ignore")
                sm_id = SEQNUM_ID_PREFIX_RE.search(prefix)
                sm_num = SEQNUM_PREFIX_RE.search(prefix)
                if sm_id and sm_num:
                    lost += update_seqnum_tracking(
                        journal_state,
                        sm_id.group(1).decode("ascii", "ignore"),
                        int(sm_num.group(1)),
                    )
            else:
                if not line_bytes:
                    continue
                try:
                    entry = json.loads(line_bytes.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    unparsed += 1
                    entry = None
                if not isinstance(entry, dict):
                    if entry is not None:
                        unparsed += 1
                else:
                    cursor = entry.get("__CURSOR")
                    if isinstance(cursor, str) and cursor:
                        journal_state["cursor"] = cursor
                    lost += update_seqnum_tracking(
                        journal_state,
                        entry.get("__SEQNUM_ID"),
                        parse_int(entry.get("__SEQNUM")),
                    )
                    raw_us = entry.get("__REALTIME_TIMESTAMP")
                    if raw_us is None:
                        entry_epoch = now
                        ts_rfc3339 = format_rfc3339_utc_from_epoch(now)
                    else:
                        parsed_us = parse_int(raw_us)
                        if parsed_us is None:
                            unparsed += 1
                            entry = None
                        else:
                            entry_epoch = parsed_us / 1_000_000.0
                            ts_rfc3339 = format_rfc3339_utc_from_us(parsed_us)
                            last_read_ts = entry_epoch

                    if entry is not None:
                        payload, is_unparsed, unparsed_kind = parse_journal_entry(entry, daily_state, today_jst, entry_epoch)
                        if update_split_sudo(entry, payload, sudo_payloads):
                            is_unparsed = True
                        if is_unparsed:
                            unparsed += 1
                            if unparsed_kind is not None:
                                unparsed_by_kind[unparsed_kind] = unparsed_by_kind.get(unparsed_kind, 0) + 1
                        elif payload is not None:
                            if not isinstance(cursor, str) or not cursor:
                                unparsed += 1
                                kind = payload.get("kind")
                                if kind in ("file", "package", "deploy") or (
                                    kind == "login" and payload.get("result") in ("accepted", "opened", "closed")
                                ):
                                    unparsed_by_kind[kind] = unparsed_by_kind.get(kind, 0) + 1
                            else:
                                events.append((ts_rfc3339, make_insert_id(cursor), payload, entry_epoch))

            if len(events) >= MAX_EVENTS_PER_RUN or lines_read >= MAX_JOURNAL_LINES:
                stopped_early = True
                if not sudo_payloads:
                    break
                lookahead = SUDO_LOOKAHEAD_LINES
    except _ReadTimeout:
        stopped_early = True

    if stopped_early:
        stop_process(proc)
    else:
        if proc.stdout is not None:
            proc.stdout.close()
        try:
            rc = proc.wait(timeout=5)
        except subprocess.TimeoutExpired as e:
            stop_process(proc)
            raise FatalError("journalctl の終了待ちがタイムアウトしました") from e
        if rc != 0:
            raise FatalError(f"journalctl が異常終了しました（終了コード {rc}）")

    return events, unparsed, unparsed_by_kind, lost, stopped_early, last_read_ts


def parse_dpkg_line(line):
    m = DPKG_LINE_RE.fullmatch(line)
    if not m:
        if DPKG_ACTION_PREFIX_RE.match(line):
            return None, None, None, True
        return None, None, None, False
    try:
        dt_local = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
        dt_utc = dt_local.astimezone(timezone.utc)
    except (ValueError, OSError):
        return None, None, None, True
    ts_epoch = dt_utc.timestamp()
    ts_rfc3339 = dt_utc.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    payload = {
        "kind": "package",
        "action": m.group(2),
        "package": sanitize_ascii(m.group(3)),
    }
    if m.group(4) != "<none>":
        payload["old"] = sanitize_ascii(m.group(4))
    if m.group(5) != "<none>":
        payload["new"] = sanitize_ascii(m.group(5))
    return ts_rfc3339, ts_epoch, payload, False


def read_dpkg_file(path, inode, start_offset, remaining_budget):
    """dpkg.log（または .1）の start_offset から改行終端の行だけを読む。"""
    events = []
    unparsed = 0
    hit_limit = False
    last_read_ts = None
    offset = start_offset
    reached_eof = False

    try:
        with open(path, "rb") as f:
            f.seek(offset)
            while True:
                if len(events) >= remaining_budget:
                    hit_limit = True
                    break
                line_start = f.tell()
                chunk = f.readline(MAX_LINE_BYTES + 2)
                if not chunk:
                    reached_eof = True
                    break
                if len(chunk) > MAX_LINE_BYTES + 1 or (len(chunk) == MAX_LINE_BYTES + 1 and not chunk.endswith(b"\n")):
                    # 256KB 超えの行。改行まで捨てるが、EOF に改行なしで到達したら書きかけとみなす。
                    ended_with_nl = chunk.endswith(b"\n")
                    while not ended_with_nl:
                        rest = f.readline(65536)
                        if not rest:
                            break
                        if rest.endswith(b"\n"):
                            ended_with_nl = True
                    if not ended_with_nl:
                        reached_eof = True
                        break
                    offset = f.tell()
                    unparsed += 1
                    continue
                if not chunk.endswith(b"\n"):
                    # 書きかけの最終行は次の実行で読む。
                    reached_eof = True
                    break
                line_raw = chunk.rstrip(b"\r\n")
                if len(line_raw) > MAX_LINE_BYTES:
                    offset = f.tell()
                    unparsed += 1
                    continue
                offset = f.tell()
                line_text = line_raw.decode("utf-8", "replace")
                ts_rfc3339, ts_epoch, payload, is_unparsed = parse_dpkg_line(line_text)
                if ts_epoch is not None:
                    last_read_ts = ts_epoch
                if is_unparsed:
                    unparsed += 1
                elif payload is not None:
                    seed = f"dpkg:{inode}:{line_start}:{line_text}"
                    events.append((ts_rfc3339, make_insert_id(seed), payload, ts_epoch))
    except OSError as e:
        raise FatalError(f"dpkg.log を読めません（{type(e).__name__}）") from e

    return events, unparsed, offset, reached_eof, hit_limit, last_read_ts


def read_dpkg_batch(dpkg_path, dpkg_state, remaining_budget):
    try:
        cur_stat = os.stat(dpkg_path)
    except OSError as e:
        raise FatalError(f"dpkg.log を参照できません（{type(e).__name__}）") from e

    events = []
    unparsed = 0
    lost_files = 0
    hit_limit = False
    last_read_ts = None

    saved_inode = dpkg_state["inode"]
    saved_offset = dpkg_state["offset"]

    if cur_stat.st_ino == saved_inode:
        if cur_stat.st_size < saved_offset:
            saved_offset = 0
            dpkg_state["offset"] = 0
        if remaining_budget <= 0:
            if cur_stat.st_size > saved_offset:
                hit_limit = True
            return events, unparsed, lost_files, hit_limit, last_read_ts
        ev, unp, new_offset, _, limited, lts = read_dpkg_file(
            dpkg_path, saved_inode, saved_offset, remaining_budget
        )
        events.extend(ev)
        unparsed += unp
        dpkg_state["offset"] = new_offset
        hit_limit = limited
        if lts is not None:
            last_read_ts = lts
        return events, unparsed, lost_files, hit_limit, last_read_ts

    # inode が変わった（ローテーション）。
    rotated_path = f"{dpkg_path}.1"
    rotated_stat = None
    try:
        rotated_stat = os.stat(rotated_path)
    except OSError:
        rotated_stat = None

    if rotated_stat is not None and rotated_stat.st_ino == saved_inode:
        if remaining_budget <= 0:
            return events, unparsed, lost_files, True, last_read_ts
        ev1, unp1, offset1, eof1, limited1, lts1 = read_dpkg_file(
            rotated_path, saved_inode, saved_offset, remaining_budget
        )
        events.extend(ev1)
        unparsed += unp1
        if lts1 is not None:
            last_read_ts = lts1
        if not eof1 or limited1:
            # まだ .1 に残っているので、次の実行で続きから読む。
            dpkg_state["offset"] = offset1
            return events, unparsed, lost_files, True, last_read_ts
    else:
        lost_files += 1

    # 新しい dpkg.log の先頭から読む。
    dpkg_state["inode"] = cur_stat.st_ino
    dpkg_state["offset"] = 0
    rem = remaining_budget - len(events)
    if rem <= 0:
        if cur_stat.st_size > 0:
            hit_limit = True
        return events, unparsed, lost_files, hit_limit, last_read_ts

    ev2, unp2, offset2, _, limited2, lts2 = read_dpkg_file(dpkg_path, cur_stat.st_ino, 0, rem)
    events.extend(ev2)
    unparsed += unp2
    dpkg_state["offset"] = offset2
    hit_limit = limited2
    if lts2 is not None:
        last_read_ts = lts2
    return events, unparsed, lost_files, hit_limit, last_read_ts


# --- 毎日の要約とハートビートの組み立て ---


def build_daily_payload(state, today_jst, disk_used_percent, missing):
    daily = state["daily"]
    payload = {"date": today_jst}
    if missing:
        payload["missing"] = missing
    if daily["health"]["completed"] is not None:
        payload["health"] = daily["health"]["completed"]
    if daily["cert_check"]["completed"] is not None:
        payload["cert_check"] = daily["cert_check"]["completed"]
    if daily["mem_available_min_kb"] is not None:
        payload["mem_available_min_mib"] = daily["mem_available_min_kb"] // 1024
    if daily["mem_available_min_at"] is not None:
        payload["mem_available_min_at"] = daily["mem_available_min_at"]
    if daily["swap_used_max_kb"] is not None:
        payload["swap_used_max_mib"] = daily["swap_used_max_kb"] // 1024
    payload["disk_used_percent"] = disk_used_percent
    payload["shipped"] = state["counts"]["shipped"]
    return payload


def build_heartbeat_payload(state, boot_id, uptime_seconds, lag_seconds, sessions):
    counts = state["counts"]
    raw_by_kind = counts.get("unparsed_by_kind") or {}
    payload = {
        "boot_id": boot_id,
        "uptime_seconds": uptime_seconds,
        "lag_seconds": lag_seconds,
        "dropped": counts["dropped"],
        "unparsed": counts["unparsed"],
        "unparsed_by_kind": {
            kind: raw_by_kind[kind] for kind in UNPARSED_TRACKED_KINDS if raw_by_kind.get(kind, 0) > 0
        },
        "lost": counts["lost"],
        "lost_dpkg_files": counts["lost_dpkg_files"],
    }
    if sessions is not None:
        payload["sessions"] = sessions
    return payload


# --- メインの実行フロー ---


def initialize(args, now):
    existing = load_state_if_exists(args.state_dir)
    if existing is not None:
        return 0
    journal_tail = read_journal_tail(args.journalctl)
    try:
        dpkg_stat = os.stat(args.dpkg_log)
    except OSError as e:
        raise FatalError(f"dpkg.log を参照できません（{type(e).__name__}）") from e
    today_jst = datetime.fromtimestamp(now, JST).strftime("%Y-%m-%d")
    state = {
        "version": STATE_VERSION,
        "journal": journal_tail,
        "dpkg": {"inode": dpkg_stat.st_ino, "offset": dpkg_stat.st_size},
        "counts": {
            "dropped": 0,
            "unparsed": 0,
            "unparsed_by_kind": {},
            "lost": 0,
            "lost_dpkg_files": 0,
            "shipped": 0,
        },
        "last_heartbeat_bucket": None,
        "daily_sent_date": None,
        "daily": default_daily_state(today_jst),
        "send_failed": False,
    }
    save_state(args.state_dir, state)
    return 0


def ship(args, endpoint_info, now):
    # 1. 状態を読む。
    state = load_state_if_exists(args.state_dir)
    if state is None:
        raise FatalError("状態ファイルがありません。最初に --init を実行してください")

    # 2. 書き込めることを確かめる。
    save_state(args.state_dir, state)

    # 3. /proc/meminfo を読み、前回の要約の後からの最小値・最大値を更新する。
    jst_dt = datetime.fromtimestamp(now, JST)
    today_jst = jst_dt.strftime("%Y-%m-%d")
    mem_available_kb, swap_used_kb = read_meminfo(args.meminfo)
    update_daily_memory(state, mem_available_kb, swap_used_kb, now, today_jst)

    # 4. journal と dpkg.log を読む（送信に失敗したら位置・件数・日次結果を元に戻せるよう作業用コピーを使う）。
    candidate = copy.deepcopy(state)
    j_events, j_unparsed, j_unparsed_by_kind, j_lost, j_hit_limit, j_last_ts = read_journal_batch(
        args, candidate["journal"], candidate["daily"], today_jst, now
    )
    remaining_budget = MAX_EVENTS_PER_RUN - len(j_events)
    d_events, d_unparsed, d_lost_files, d_hit_limit, d_last_ts = read_dpkg_batch(
        args.dpkg_log, candidate["dpkg"], remaining_budget
    )
    all_events = j_events + d_events
    candidate["counts"]["unparsed"] += j_unparsed + d_unparsed
    by_kind = candidate["counts"].setdefault("unparsed_by_kind", {})
    for kind, count in j_unparsed_by_kind.items():
        if count > 0:
            by_kind[kind] = by_kind.get(kind, 0) + count
    if d_unparsed > 0:
        by_kind["package"] = by_kind.get("package", 0) + d_unparsed
    candidate["counts"]["lost"] += j_lost
    candidate["counts"]["lost_dpkg_files"] += d_lost_files

    token = load_token(args.token_file, now)
    attempted_send = False
    any_send_failed = False
    failure_reason = None
    events_failed = False
    unreachable = False

    # 5. イベントを送る。
    if all_events:
        attempted_send = True
        if token is None:
            events_failed = True
            any_send_failed = True
            failure_reason = "no_token"
        else:
            log_entries = [
                build_log_entry(token, "portfolio-events", ts, insert_id, payload)
                for ts, insert_id, payload, _ in all_events
            ]
            try:
                dropped_now = post_entries(endpoint_info, token, log_entries, allow_partial_drop=True)
            except SendFailure as e:
                events_failed = True
                any_send_failed = True
                failure_reason = e.reason
                unreachable = e.unreachable
                discard_rejected_token(args.token_file, e.reason)
            else:
                candidate["counts"]["dropped"] += dropped_now
                candidate["counts"]["shipped"] += len(all_events) - dropped_now
                state = candidate
                save_state(args.state_dir, state)
    else:
        state = candidate
        save_state(args.state_dir, state)

    # lag_seconds の計算。
    if events_failed:
        oldest_unsent_ts = min(ev_epoch for _, _, _, ev_epoch in all_events)
        lag_seconds = max(0, int(now - oldest_unsent_ts))
    elif j_hit_limit or d_hit_limit:
        ref_timestamps = []
        if j_hit_limit and j_last_ts is not None:
            ref_timestamps.append(j_last_ts)
        if d_hit_limit and d_last_ts is not None:
            ref_timestamps.append(d_last_ts)
        if ref_timestamps:
            lag_seconds = max(0, int(now - min(ref_timestamps)))
        else:
            lag_seconds = 0
    else:
        lag_seconds = 0

    boot_id = read_boot_id()
    uptime_seconds = read_uptime_seconds()

    # 6. 毎日の要約を送る。
    if state["daily_sent_date"] != today_jst:
        missing = []
        if state["daily"]["health"]["completed"] is None:
            missing.append("health")
        if state["daily"]["cert_check"]["completed"] is None:
            missing.append("cert_check")
        journal_complete = (not j_hit_limit) and (not events_failed)
        should_send_daily = (not missing) or (
            jst_dt.hour >= DAILY_MISSING_HOUR_JST
            and uptime_seconds >= DAILY_MISSING_MIN_UPTIME_SECONDS
            and journal_complete
        )
        if should_send_daily and not unreachable:
            attempted_send = True
            if token is None:
                any_send_failed = True
                failure_reason = failure_reason or "no_token"
            else:
                disk_pct = read_disk_used_percent()
                daily_payload = build_daily_payload(state, today_jst, disk_pct, missing)
                entry = build_log_entry(
                    token,
                    "portfolio-daily",
                    format_rfc3339_utc_from_epoch(now),
                    make_insert_id(f"daily:{today_jst}"),
                    daily_payload,
                )
                try:
                    post_entries(endpoint_info, token, [entry], allow_partial_drop=False)
                except SendFailure as e:
                    any_send_failed = True
                    failure_reason = failure_reason or e.reason
                    unreachable = e.unreachable
                    discard_rejected_token(args.token_file, e.reason)
                else:
                    state["daily_sent_date"] = today_jst
                    for key in DAILY_MEMORY_KEYS:
                        state["daily"][key] = None
                    state["counts"]["shipped"] = 0
                    save_state(args.state_dir, state)

    # 7. ハートビートを送る。
    bucket = int(now) // HEARTBEAT_INTERVAL_SECONDS
    if state["last_heartbeat_bucket"] != bucket and lag_seconds <= HEARTBEAT_MAX_LAG_SECONDS and not unreachable:
        attempted_send = True
        if token is None:
            any_send_failed = True
            failure_reason = failure_reason or "no_token"
        else:
            sessions = count_active_sessions()
            hb_payload = build_heartbeat_payload(state, boot_id, uptime_seconds, lag_seconds, sessions)
            entry = build_log_entry(
                token,
                "portfolio-heartbeat",
                format_rfc3339_utc_from_epoch(now),
                make_insert_id(f"heartbeat:{boot_id}:{bucket}"),
                hb_payload,
            )
            try:
                post_entries(endpoint_info, token, [entry], allow_partial_drop=False)
            except SendFailure as e:
                any_send_failed = True
                failure_reason = failure_reason or e.reason
                discard_rejected_token(args.token_file, e.reason)
            else:
                state["last_heartbeat_bucket"] = bucket
                state["counts"]["dropped"] = 0
                state["counts"]["unparsed"] = 0
                state["counts"]["unparsed_by_kind"] = {}
                state["counts"]["lost"] = 0
                state["counts"]["lost_dpkg_files"] = 0
                save_state(args.state_dir, state)

    # 送信状態の遷移だけ journal に記録する。
    if any_send_failed:
        if not state["send_failed"]:
            log(f"送信に失敗しました（{failure_reason}）", sys.stderr)
            state["send_failed"] = True
        save_state(args.state_dir, state)
    elif attempted_send:
        if state["send_failed"]:
            log("送信が復旧しました", sys.stderr)
            state["send_failed"] = False
            save_state(args.state_dir, state)

    return 0


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise FatalError(f"引数が正しくありません（{message}）")


def parse_arguments():
    parser = ArgumentParser(description="本番 VM の調査用ログを Cloud Logging に送る")
    parser.add_argument("--state-dir", default=DEFAULT_STATE_DIR, help="状態のディレクトリ")
    parser.add_argument("--token-file", default=DEFAULT_TOKEN_FILE, help="トークンファイルのパス")
    parser.add_argument("--endpoint", default=DEFAULT_ENDPOINT, help="送信先 URL")
    parser.add_argument("--dpkg-log", default=DEFAULT_DPKG_LOG, help="dpkg.log のパス")
    parser.add_argument("--meminfo", default=DEFAULT_MEMINFO, help="/proc/meminfo のパス")
    parser.add_argument("--journalctl", default=DEFAULT_JOURNALCTL, help="journalctl のパス")
    parser.add_argument("--init", action="store_true", help="現在の位置から状態ファイルを作る")
    parser.add_argument("--now", type=float, default=None, help="現在時刻（UNIX 秒、テスト用）")
    return parser.parse_args()


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    os.umask(0o077)
    lock_fd = None
    try:
        args = parse_arguments()
        now = time.time() if args.now is None else args.now
        endpoint_info = parse_endpoint(args.endpoint)
        lock_fd = acquire_lock(args.state_dir)
        if args.init:
            return initialize(args, now)
        return ship(args, endpoint_info, now)
    except FatalError as e:
        log(f"エラー: {e}", sys.stderr)
        return 1
    except Exception as e:
        log(f"想定外のエラーです（{type(e).__name__}）", sys.stderr)
        return 1
    finally:
        if lock_fd is not None:
            try:
                os.close(lock_fd)
            except OSError:
                pass


if __name__ == "__main__":
    sys.exit(main())
