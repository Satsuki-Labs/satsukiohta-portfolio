#!/usr/bin/env python3
"""GCE メタデータサーバーからログ送信用のトークンとインスタンス情報を取得する。

portfolio-log-ship.service の ExecStartPre=+ で root として実行する。
前のトークンの残り時間が 10 分以上あれば取得しない。
失敗した場合は理由の種類だけを標準エラーに出し、古いファイルを消して終了コード 0 で終わる。
トークンの値や応答の本文はどこにも出力しない。
"""

import argparse
import http.client
import json
import os
import sys
import time
import urllib.parse

DEFAULT_OUTPUT = "/run/portfolio-log-ship/token.json"
DEFAULT_METADATA_URL = "http://169.254.169.254/computeMetadata/v1"
REQUEST_TIMEOUT_SECONDS = 3
REFRESH_MARGIN_SECONDS = 600
MAX_RESPONSE_BYTES = 64 * 1024


class TokenFetchError(Exception):
    """出力してよい理由の種類だけを持つエラー。"""

    def __init__(self, kind):
        super().__init__(kind)
        self.kind = kind


def log_error(kind):
    print(f"portfolio-log-token: トークンの取得に失敗しました（{kind}）", file=sys.stderr, flush=True)


def parse_metadata_url(raw_url):
    parsed = urllib.parse.urlsplit(raw_url)
    if parsed.scheme != "http" or parsed.username is not None or parsed.password is not None or parsed.fragment:
        raise TokenFetchError("invalid_metadata_url")
    host = parsed.hostname
    if host not in ("169.254.169.254", "127.0.0.1", "::1"):
        raise TokenFetchError("invalid_metadata_url")
    port = parsed.port or 80
    base_path = parsed.path.rstrip("/")
    return host, port, base_path


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def has_fresh_token(path, now):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    for key in ("access_token", "project_id", "instance_id", "zone"):
        if not isinstance(data.get(key), str) or not data[key]:
            return False
    expires_at = data.get("expires_at")
    if not is_number(expires_at):
        return False
    return (expires_at - now) >= REFRESH_MARGIN_SECONDS


def fetch_metadata(host, port, base_path, rel_path):
    conn = http.client.HTTPConnection(host, port, timeout=REQUEST_TIMEOUT_SECONDS)
    try:
        conn.request(
            "GET",
            f"{base_path}/{rel_path.lstrip('/')}",
            headers={"Metadata-Flavor": "Google", "Connection": "close"},
        )
        resp = conn.getresponse()
        body = resp.read(MAX_RESPONSE_BYTES + 1)
        if resp.status != 200:
            raise TokenFetchError(f"http_{resp.status}")
        if len(body) > MAX_RESPONSE_BYTES:
            raise TokenFetchError("response_too_large")
        return body
    except TokenFetchError:
        raise
    except TimeoutError as e:
        raise TokenFetchError("timeout") from e
    except (http.client.HTTPException, OSError) as e:
        raise TokenFetchError(type(e).__name__) from e
    finally:
        conn.close()


def fetch_all(host, port, base_path, now):
    token_raw = fetch_metadata(host, port, base_path, "instance/service-accounts/default/token")
    try:
        token_data = json.loads(token_raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise TokenFetchError("invalid_token_json") from e
    if not isinstance(token_data, dict):
        raise TokenFetchError("invalid_token_json")
    access_token = token_data.get("access_token")
    expires_in = token_data.get("expires_in")
    if not isinstance(access_token, str) or not access_token:
        raise TokenFetchError("missing_access_token")
    if not is_number(expires_in) or expires_in <= 0:
        raise TokenFetchError("invalid_expires_in")

    project_id = fetch_metadata(host, port, base_path, "project/project-id").decode("utf-8", "strict").strip()
    instance_id = fetch_metadata(host, port, base_path, "instance/id").decode("utf-8", "strict").strip()
    zone_raw = fetch_metadata(host, port, base_path, "instance/zone").decode("utf-8", "strict").strip()
    zone = zone_raw.rsplit("/", 1)[-1].strip() if zone_raw else ""

    if not project_id or not instance_id or not zone:
        raise TokenFetchError("empty_metadata_field")

    return {
        "access_token": access_token,
        "expires_at": int(now) + int(expires_in),
        "project_id": project_id,
        "instance_id": instance_id,
        "zone": zone,
    }


def write_token_file(output_path, payload):
    abs_output = os.path.abspath(output_path)
    parent_dir = os.path.dirname(abs_output)
    parent_stat = os.stat(parent_dir)
    tmp_path = f"{abs_output}.tmp"

    try:
        os.unlink(tmp_path)
    except FileNotFoundError:
        pass

    fd = os.open(
        tmp_path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o400,
    )
    try:
        os.fchown(fd, parent_stat.st_uid, parent_stat.st_gid)
        os.fchmod(fd, 0o400)
        encoded = json.dumps(payload, sort_keys=True).encode("utf-8")
        view = memoryview(encoded)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    os.close(fd)
    os.replace(tmp_path, abs_output)


def remove_file_quietly(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def parse_arguments():
    parser = argparse.ArgumentParser(description="メタデータサーバーからログ送信用のトークンを取得する")
    parser.add_argument("--output", default=DEFAULT_OUTPUT, help="出力先ファイル")
    parser.add_argument("--metadata-url", default=DEFAULT_METADATA_URL, help="メタデータサーバーのベース URL")
    parser.add_argument("--now", type=float, default=None, help="現在時刻（UNIX 秒、テスト用）")
    return parser.parse_args()


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    os.umask(0o077)
    args = parse_arguments()
    now = time.time() if args.now is None else args.now

    if has_fresh_token(args.output, now):
        return 0

    try:
        host, port, base_path = parse_metadata_url(args.metadata_url)
        payload = fetch_all(host, port, base_path, now)
        write_token_file(args.output, payload)
    except TokenFetchError as e:
        log_error(e.kind)
        remove_file_quietly(args.output)
        return 0
    except UnicodeDecodeError:
        log_error("invalid_encoding")
        remove_file_quietly(args.output)
        return 0
    except Exception as e:
        log_error(type(e).__name__)
        remove_file_quietly(args.output)
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
