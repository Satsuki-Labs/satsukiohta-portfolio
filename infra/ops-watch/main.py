"""Cloud Run functions の HTTP エントリポイントと外部 API の呼び出し。"""

from __future__ import annotations

from datetime import datetime, timezone
from functools import cached_property
import json
import os
import re
import time
from typing import Any
from urllib.parse import urlsplit

import functions_framework
from google.api_core import exceptions
import google.auth
from google.auth.transport.requests import AuthorizedSession
from google.cloud import storage
from google.cloud.storage.retry import DEFAULT_RETRY
import requests

from decide import Config, StateConflictError, handle_request
from issues import format_utc, parse_timestamp

_GCS = {"timeout": 10, "retry": DEFAULT_RETRY.with_timeout(20.0)}
_TIMEOUT = 15
_SITE_MAX_BYTES = 1024
_USER_AGENT = "portfolio-ops-watch"
_GITHUB_API_VERSION = "2026-03-10"
_CONFIG_CACHE_TTL_SECONDS = 3600
_MAX_LOG_PAGES = 10
_MAX_ISSUE_PAGES = 10

# モジュール変数で ops-notify.json を 1 時間キャッシュする。
_CONFIG_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}

_LINK_NEXT_RE = re.compile(r'<([^>]+)>;\s*rel="next"')


def _clear_config_cache() -> None:
    _CONFIG_CACHE.clear()


class Api:
    def __init__(self, cfg: Config, *, clock=time.monotonic, sleeper=time.sleep):
        self.cfg = cfg
        self._clock = clock
        self._sleep = sleeper
        self.instance_url = (
            f"https://compute.googleapis.com/compute/v1/projects/{cfg.prod}"
            f"/zones/{cfg.zone}/instances/{cfg.name}"
        )

    @cached_property
    def session(self):
        credentials, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
        return AuthorizedSession(credentials, max_refresh_attempts=0)

    @cached_property
    def storage(self):
        return storage.Client()

    def _gcp_request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        retry: bool = True,
    ):
        max_attempts = 3 if retry else 1
        for attempt in range(max_attempts):
            try:
                response = self.session.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    timeout=_TIMEOUT,
                    allow_redirects=False,
                )
                if not 200 <= response.status_code < 300:
                    raise requests.HTTPError(response=response)
                return response
            except requests.HTTPError as exc:
                status = exc.response.status_code
                if attempt == max_attempts - 1 or not (status == 429 or 500 <= status < 600):
                    raise
            except requests.ConnectionError:
                if attempt == max_attempts - 1:
                    raise
            self._sleep(2**attempt)

    def check_site(self, url: str) -> tuple[bool, str | None]:
        deadline = self._clock() + _TIMEOUT
        try:
            with requests.get(
                url,
                headers={"User-Agent": _USER_AGENT},
                timeout=_TIMEOUT,
                allow_redirects=False,
                stream=True,
            ) as response:
                if response.status_code != 200:
                    return False, f"HTTP {response.status_code}"
                chunks = bytearray()
                for chunk in response.iter_content(chunk_size=256):
                    if self._clock() > deadline:
                        return False, "タイムアウト"
                    if not chunk:
                        continue
                    chunks.extend(chunk)
                    if len(chunks) > _SITE_MAX_BYTES:
                        return False, "レスポンス形式が不正"
                if self._clock() > deadline:
                    return False, "タイムアウト"
                try:
                    data = json.loads(chunks.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    return False, "レスポンス形式が不正"
                if not isinstance(data, dict) or data.get("status") != "ok":
                    return False, "レスポンス形式が不正"
                return True, None
        except requests.Timeout:
            return False, "タイムアウト"
        except requests.RequestException:
            return False, "接続の失敗"

    def get_vm(self) -> dict[str, Any]:
        return self._gcp_request(
            "GET",
            self.instance_url,
            params={"fields": "id,status,lastStartTimestamp"},
            retry=True,
        ).json()

    def reset_vm(self) -> None:
        self._gcp_request("POST", f"{self.instance_url}/reset", retry=False)

    def _list_log_entries(
        self,
        filter_expr: str,
        *,
        page_size: int = 1000,
        max_pages: int = _MAX_LOG_PAGES,
    ) -> list[dict[str, Any]]:
        url = "https://logging.googleapis.com/v2/entries:list"
        entries: list[dict[str, Any]] = []
        page_token: str | None = None
        for _ in range(max_pages):
            body: dict[str, Any] = {
                "resourceNames": [f"projects/{self.cfg.prod}"],
                "filter": filter_expr,
                "orderBy": "timestamp desc",
                "pageSize": page_size,
            }
            if page_token is not None:
                body["pageToken"] = page_token
            page = self._gcp_request("POST", url, json_body=body, retry=True).json()
            entries.extend(page.get("entries", []))
            page_token = page.get("nextPageToken")
            if not page_token:
                return entries
        raise RuntimeError("log_page_limit")

    def _audit_base_filter(self, instance_id: str, start: datetime) -> str:
        return (
            f'timestamp >= "{format_utc(start)}" '
            'AND resource.type="gce_instance" '
            f'AND resource.labels.instance_id="{instance_id}" '
            'AND (log_id("cloudaudit.googleapis.com/activity") '
            'OR log_id("cloudaudit.googleapis.com/system_event"))'
        )

    def list_stop_audit_logs(self, instance_id: str, start: datetime) -> list[dict[str, Any]]:
        filter_expr = (
            f'{self._audit_base_filter(instance_id, start)} '
            r'AND protoPayload.methodName=~"compute\.instances\.(stop|suspend)$"'
        )
        return self._list_log_entries(filter_expr)

    def list_recent_audit_logs(self, instance_id: str, start: datetime) -> list[dict[str, Any]]:
        return self._list_log_entries(self._audit_base_filter(instance_id, start))

    def has_heartbeat_log(self, filter_expr: str, start: datetime) -> bool:
        full_filter = f'timestamp >= "{format_utc(start)}" AND ({filter_expr})'
        url = "https://logging.googleapis.com/v2/entries:list"
        body = {
            "resourceNames": [f"projects/{self.cfg.prod}"],
            "filter": full_filter,
            "orderBy": "timestamp desc",
            "pageSize": 1,
        }
        page = self._gcp_request("POST", url, json_body=body, retry=True).json()
        return bool(page.get("entries"))

    def _time_series(self, params: dict[str, Any]):
        url = f"https://monitoring.googleapis.com/v3/projects/{self.cfg.prod}/timeSeries"
        query = dict(params)
        while True:
            page = self._gcp_request("GET", url, params=query, retry=True).json()
            if page.get("executionErrors"):
                raise RuntimeError("incomplete_time_series")
            yield from page.get("timeSeries", [])
            if not page.get("nextPageToken"):
                return
            query["pageToken"] = page["nextPageToken"]

    def _latest_metric_value(
        self,
        metric_type: str,
        instance_id: str,
        start: datetime,
        end: datetime,
    ) -> float | int | None:
        params = {
            "filter": (
                f'metric.type="{metric_type}" '
                'AND resource.type="gce_instance" '
                f'AND resource.labels.instance_id="{instance_id}"'
            ),
            "interval.startTime": format_utc(start),
            "interval.endTime": format_utc(end),
            "view": "FULL",
        }
        latest_at: datetime | None = None
        latest_val: float | int | None = None
        for series in self._time_series(params):
            for point in series.get("points", []):
                at = parse_timestamp(point["interval"]["endTime"])
                val_obj = point.get("value", {})
                if "int64Value" in val_obj:
                    val: float | int = int(val_obj["int64Value"])
                elif "doubleValue" in val_obj:
                    val = float(val_obj["doubleValue"])
                else:
                    continue
                if latest_at is None or at > latest_at:
                    latest_at = at
                    latest_val = val
        return latest_val

    def read_memory_metrics(
        self,
        instance_id: str,
        start: datetime,
        end: datetime,
    ) -> tuple[float | int | None, float | int | None]:
        used = self._latest_metric_value(
            "compute.googleapis.com/instance/memory/balloon/ram_used",
            instance_id,
            start,
            end,
        )
        size = self._latest_metric_value(
            "compute.googleapis.com/instance/memory/balloon/ram_size",
            instance_id,
            start,
            end,
        )
        return used, size

    def read_sent_bytes(self, instance_id: str, start: datetime, end: datetime) -> int:
        params = {
            "filter": (
                'metric.type="compute.googleapis.com/instance/network/sent_bytes_count" '
                'AND resource.type="gce_instance" '
                f'AND resource.labels.instance_id="{instance_id}"'
            ),
            "interval.startTime": format_utc(start),
            "interval.endTime": format_utc(end),
            "view": "FULL",
        }
        total = 0
        for series in self._time_series(params):
            for point in series.get("points", []):
                val_obj = point.get("value", {})
                if "int64Value" in val_obj:
                    total += int(val_obj["int64Value"])
                elif "doubleValue" in val_obj:
                    total += int(val_obj["doubleValue"])
        return total

    def read_config(self, name: str = "ops-notify.json") -> dict[str, Any]:
        cache_key = (self.cfg.config_bucket, name)
        now_mono = self._clock()
        cached = _CONFIG_CACHE.get(cache_key)
        if cached is not None and now_mono - cached[0] < _CONFIG_CACHE_TTL_SECONDS:
            return dict(cached[1])
        blob = self.storage.bucket(self.cfg.config_bucket).blob(name)
        data = json.loads(blob.download_as_text(encoding="utf-8", **_GCS))
        if isinstance(data, dict):
            _CONFIG_CACHE[cache_key] = (now_mono, dict(data))
        return data

    def read_state(self, name: str = "ops-state.json") -> tuple[dict[str, Any], int]:
        blob = self.storage.bucket(self.cfg.state_bucket).blob(name)
        try:
            content = blob.download_as_text(encoding="utf-8", **_GCS)
        except exceptions.NotFound:
            return {}, 0
        return json.loads(content), int(blob.generation)

    def read_egress_state(self) -> dict[str, Any] | None:
        return self._read_other_state("egress-state.json")

    def read_month_state(self) -> dict[str, Any] | None:
        return self._read_other_state("month-state.json")

    def _read_other_state(self, name: str) -> dict[str, Any] | None:
        blob = self.storage.bucket(self.cfg.state_bucket).blob(name)
        try:
            content = blob.download_as_text(encoding="utf-8", **_GCS)
        except exceptions.NotFound:
            return None
        return json.loads(content)

    def write_state(
        self,
        state: dict[str, Any],
        generation: int,
        name: str = "ops-state.json",
    ) -> int:
        blob = self.storage.bucket(self.cfg.state_bucket).blob(name)
        try:
            blob.upload_from_string(
                json.dumps(state, ensure_ascii=False),
                content_type="application/json",
                if_generation_match=generation,
                **_GCS,
            )
        except exceptions.PreconditionFailed as exc:
            raise StateConflictError from exc
        return int(blob.generation)

    def _github_headers(self, token: str) -> dict[str, str]:
        return {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": _GITHUB_API_VERSION,
            "Authorization": f"Bearer {token}",
            "User-Agent": _USER_AGENT,
        }

    def _github_request(
        self,
        method: str,
        url: str,
        token: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        retry: bool = True,
    ):
        max_attempts = 3 if retry else 1
        headers = self._github_headers(token)
        for attempt in range(max_attempts):
            try:
                response = requests.request(
                    method,
                    url,
                    headers=headers,
                    params=params,
                    json=json_body,
                    timeout=_TIMEOUT,
                    allow_redirects=False,
                )
                if not 200 <= response.status_code < 300:
                    raise requests.HTTPError(response=response)
                return response
            except requests.HTTPError as exc:
                status = exc.response.status_code
                if attempt == max_attempts - 1 or not (status == 429 or 500 <= status < 600):
                    raise
            except requests.ConnectionError:
                if attempt == max_attempts - 1:
                    raise
            self._sleep(2**attempt)

    def check_github_token(self, token: str) -> str | None:
        url = f"https://api.github.com/repos/{self.cfg.issue_repo}/issues"
        response = self._github_request(
            "GET",
            url,
            token,
            params={"state": "open", "per_page": 1},
            retry=True,
        )
        return response.headers.get("GitHub-Authentication-Token-Expiration")

    def list_issues(self, token: str) -> list[dict[str, Any]]:
        url: str | None = f"https://api.github.com/repos/{self.cfg.issue_repo}/issues"
        params: dict[str, Any] | None = {"state": "all", "per_page": 100}
        result: list[dict[str, Any]] = []
        for _ in range(_MAX_ISSUE_PAGES):
            if url is None:
                break
            response = self._github_request("GET", url, token, params=params, retry=True)
            params = None
            for item in response.json():
                if isinstance(item, dict) and "pull_request" not in item:
                    result.append({
                        "number": item["number"],
                        "body": item.get("body") or "",
                    })
            link = response.headers.get("Link") or ""
            match = _LINK_NEXT_RE.search(link)
            next_url = match.group(1) if match else None
            if next_url is not None:
                parsed = urlsplit(next_url)
                expected_prefix = f"/repos/{self.cfg.issue_repo}/"
                if (
                    parsed.scheme != "https"
                    or parsed.hostname != "api.github.com"
                    or not parsed.path.startswith(expected_prefix)
                ):
                    raise RuntimeError("github_invalid_next_url")
            url = next_url
        return result

    def create_issue(self, token: str, title: str, body: str) -> dict[str, Any]:
        url = f"https://api.github.com/repos/{self.cfg.issue_repo}/issues"
        response = self._github_request(
            "POST",
            url,
            token,
            json_body={"title": title, "body": body},
            retry=False,
        )
        data = response.json()
        return {"number": data["number"]}

    def create_comment(self, token: str, number: int, body: str) -> None:
        url = f"https://api.github.com/repos/{self.cfg.issue_repo}/issues/{number}/comments"
        self._github_request(
            "POST",
            url,
            token,
            json_body={"body": body},
            retry=False,
        )

    def slack(self, url: str, text: str) -> None:
        response = requests.post(
            url, json={"text": text}, timeout=_TIMEOUT, allow_redirects=False
        )
        if response.status_code != 200 or response.text.strip() != "ok":
            raise RuntimeError("slack")

    def ping(self, url: str) -> None:
        response = requests.get(url, timeout=_TIMEOUT, allow_redirects=False)
        if not 200 <= response.status_code < 300:
            raise RuntimeError("ping")


@functions_framework.http
def watch(request):
    try:
        code = handle_request(
            os.environ,
            Api,
            lambda: datetime.now(timezone.utc),
        )
    except Exception as exc:
        # 例外の本文には URL やトークンが含まれることがあるため、クラス名だけを出す。
        print(f"ERROR: unexpected {type(exc).__name__}")
        return "error", 500
    return ("ok" if code == 200 else "error"), code
