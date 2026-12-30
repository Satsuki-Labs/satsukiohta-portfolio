"""Cloud Run functions の HTTP エントリポイントと外部 API の呼び出し。"""

from __future__ import annotations

from datetime import datetime, timezone
from functools import cached_property
import json
import os
import re
import time
from typing import Any
from urllib.parse import quote

import functions_framework
from google.api_core import exceptions
import google.auth
from google.auth.transport.requests import AuthorizedSession
from google.cloud import storage
from google.cloud.storage.retry import DEFAULT_RETRY
import requests
from urllib3.exceptions import NewConnectionError, SSLError

from account_detect import (
    CALL_TIMEOUT_SECONDS,
    GITHUB_MAX_PAGES,
    LOG_MAX_PAGES as ACCOUNT_LOG_MAX_PAGES,
    LOG_PAGE_SIZE as ACCOUNT_LOG_PAGE_SIZE,
    AccountDetectDeadlineError,
    AccountLogPageLimitError,
    AccountLogPartialError,
    TailscaleTokenExchangeError,
    strip_cloudflare_entry,
)
from decide import Config, StateConflictError, handle_request, parse_notify
from issues import IssueDeletedError, format_utc, parse_timestamp, validate_issue_status
from prod_detect import (
    LOG_MAX_PAGES,
    LOG_PAGE_SIZE,
    PROD_DETECT_MAX_ATTEMPTS,
    PROD_DETECT_TIMEOUT_SECONDS,
    LogPageLimitError,
    ProdDetectDeadlineError,
)

_GCS = {"timeout": 10, "retry": DEFAULT_RETRY.with_timeout(20.0)}
_TIMEOUT = 15
_ALERT_GITHUB_TIMEOUT = 10
_SITE_MAX_BYTES = 1024
_USER_AGENT = "portfolio-ops-watch"
_GITHUB_API_VERSION = "2026-03-10"
_CONFIG_CACHE_TTL_SECONDS = 3600
_MAX_LOG_PAGES = 10
_MAX_ISSUE_PAGES = 10
_CLOSED_ISSUE_MAX_PAGES = 3
_ISSUES_PER_PAGE = 100
_WEEKLY_CALL_TIMEOUT_SECONDS = 10.0
_TAILSCALE_TOKEN_MARGIN_SECONDS = 300.0
_LINK_NEXT_RE = re.compile(r'<([^>]+)>\s*;\s*rel="next"')

# 検知処理の登録先。今後の実装でここに検知関数を追加する。
DETECTORS: tuple = ()

# モジュール変数で ops-notify.json を 1 時間キャッシュする。
_CONFIG_CACHE: dict[tuple[str, str], tuple[float, dict[str, str | None]]] = {}

# モジュール変数で Tailscale の短期間トークンを期限の 5 分前までキャッシュする。
_TAILSCALE_TOKEN_CACHE: dict[tuple[str, str], tuple[float, str]] = {}


def _split_timeout(total_seconds: float) -> tuple[float, float]:
    """接続と読み取りの合計が total_seconds に収まるタプルを返す。"""
    total = max(0.01, float(total_seconds))
    connect = min(3.0, total / 2.0)
    read = max(0.005, total - connect)
    return (max(0.005, connect), read)


def _make_timeout_auth_request(session: requests.Session, timeout: tuple[float, float]):
    """ID トークン取得の HTTP 呼び出しに明示的なタイムアウトを適用する。"""
    from google.auth.transport.requests import Request as GoogleAuthRequest

    class _TimeoutAuthRequest(GoogleAuthRequest):
        def __call__(self, url, method="GET", body=None, headers=None, timeout=None, **kwargs):
            return super().__call__(
                url,
                method=method,
                body=body,
                headers=headers,
                timeout=fixed_timeout,
                **kwargs,
            )

    fixed_timeout = timeout
    return _TimeoutAuthRequest(session=session)


class Api:
    def __init__(self, cfg: Config, *, clock=time.monotonic, sleeper=time.sleep, now=None):
        self.cfg = cfg
        self._clock = clock
        self._sleep = sleeper
        self._now = now if now is not None else (lambda: datetime.now(timezone.utc))
        self.instance_url = (
            f"https://compute.googleapis.com/compute/v1/projects/{cfg.prod}"
            f"/zones/{cfg.zone}/instances/{cfg.name}"
        )

    def _check_deadline(self, deadline: datetime | None) -> None:
        if deadline is not None and self._now() >= deadline:
            raise ProdDetectDeadlineError("prod_detect_deadline")

    @cached_property
    def session(self):
        credentials, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
        return AuthorizedSession(credentials, max_refresh_attempts=0)

    @cached_property
    def storage(self):
        return storage.Client()

    @cached_property
    def github_session(self) -> requests.Session:
        return requests.Session()

    @cached_property
    def cloudflare_session(self) -> requests.Session:
        return requests.Session()

    @cached_property
    def tailscale_session(self) -> requests.Session:
        return requests.Session()

    def _account_call_timeout(self, deadline: datetime | None) -> tuple[float, float]:
        if deadline is None:
            return _split_timeout(CALL_TIMEOUT_SECONDS)
        remaining = (deadline - self._now()).total_seconds()
        if remaining <= 0:
            raise AccountDetectDeadlineError("account_detect_deadline")
        return _split_timeout(min(CALL_TIMEOUT_SECONDS, remaining))

    def _weekly_timeout_seconds(self, deadline: datetime | None) -> float:
        if deadline is None:
            return _WEEKLY_CALL_TIMEOUT_SECONDS
        remaining = (deadline - self._now()).total_seconds()
        if remaining <= 0:
            raise TimeoutError("weekly_deadline")
        return max(0.01, min(_WEEKLY_CALL_TIMEOUT_SECONDS, remaining))

    def _weekly_call_timeout(self, deadline: datetime | None) -> tuple[float, float]:
        return _split_timeout(self._weekly_timeout_seconds(deadline))

    @cached_property
    def weekly_session(self) -> requests.Session:
        return requests.Session()

    def _gcp_request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        retry: bool = True,
        max_attempts: int | None = None,
        timeout: int | float = _TIMEOUT,
        deadline: datetime | None = None,
    ):
        attempts = max_attempts if max_attempts is not None else (3 if retry else 1)
        retry_errors: tuple[type[BaseException], ...] = (
            (requests.ConnectionError, requests.Timeout)
            if max_attempts is not None
            else (requests.ConnectionError,)
        )
        for attempt in range(attempts):
            self._check_deadline(deadline)
            try:
                response = self.session.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    timeout=timeout,
                    allow_redirects=False,
                )
                if not 200 <= response.status_code < 300:
                    raise requests.HTTPError(response=response)
                return response
            except requests.HTTPError as exc:
                status = exc.response.status_code
                if attempt == attempts - 1 or not (status == 429 or 500 <= status < 600):
                    raise
            except retry_errors:
                if attempt == attempts - 1:
                    raise
            self._check_deadline(deadline)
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

    def stop_vm(self) -> None:
        self._gcp_request("POST", f"{self.instance_url}/stop", retry=False)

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

    def list_prod_logs(
        self,
        filter_expr: str,
        *,
        page_size: int = LOG_PAGE_SIZE,
        max_pages: int = LOG_MAX_PAGES,
        deadline: datetime | None = None,
    ) -> list[dict[str, Any]]:
        url = "https://logging.googleapis.com/v2/entries:list"
        entries: list[dict[str, Any]] = []
        page_token: str | None = None
        for _ in range(max_pages):
            self._check_deadline(deadline)
            body: dict[str, Any] = {
                "resourceNames": [f"projects/{self.cfg.prod}"],
                "filter": filter_expr,
                "orderBy": "timestamp asc",
                "pageSize": page_size,
            }
            if page_token is not None:
                body["pageToken"] = page_token
            page = self._gcp_request(
                "POST",
                url,
                json_body=body,
                max_attempts=PROD_DETECT_MAX_ATTEMPTS,
                timeout=PROD_DETECT_TIMEOUT_SECONDS,
                deadline=deadline,
            ).json()
            if not isinstance(page, dict):
                raise ValueError("log_entries_response")
            page_entries = page.get("entries", [])
            if not isinstance(page_entries, list):
                raise ValueError("log_entries_list")
            entries.extend(page_entries)
            page_token = page.get("nextPageToken")
            if not page_token:
                return entries
        raise LogPageLimitError("log_page_limit")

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

    def read_config(self, name: str = "ops-notify.json") -> dict[str, str | None]:
        cache_key = (self.cfg.config_bucket, name)
        now_mono = self._clock()
        cached = _CONFIG_CACHE.get(cache_key)
        if cached is not None and now_mono - cached[0] < _CONFIG_CACHE_TTL_SECONDS:
            return dict(cached[1])
        blob = self.storage.bucket(self.cfg.config_bucket).blob(name)
        # 不正な設定をキャッシュすると、直した後も 1 時間使えないため、先に形式を確かめる。
        data = parse_notify(json.loads(blob.download_as_text(encoding="utf-8", **_GCS)))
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

    def _github_headers(self, token: str | None) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": _GITHUB_API_VERSION,
            "User-Agent": _USER_AGENT,
        }
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def _github_request(
        self,
        method: str,
        url: str,
        token: str | None,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        retry: bool = True,
        max_attempts: int | None = None,
        timeout: int | float = _TIMEOUT,
        deadline: datetime | None = None,
    ):
        attempts = max_attempts if max_attempts is not None else (3 if retry else 1)
        retry_errors: tuple[type[BaseException], ...] = (
            (requests.ConnectionError, requests.Timeout)
            if max_attempts is not None
            else (requests.ConnectionError,)
        )
        headers = self._github_headers(token)
        for attempt in range(attempts):
            self._check_deadline(deadline)
            try:
                response = requests.request(
                    method,
                    url,
                    headers=headers,
                    params=params,
                    json=json_body,
                    timeout=timeout,
                    allow_redirects=False,
                )
                if not 200 <= response.status_code < 300:
                    raise requests.HTTPError(response=response)
                return response
            except requests.HTTPError as exc:
                status = exc.response.status_code
                if attempt == attempts - 1 or not (status == 429 or 500 <= status < 600):
                    raise
            except retry_errors:
                if attempt == attempts - 1:
                    raise
            self._check_deadline(deadline)
            self._sleep(2**attempt)

    def _github_release_get(
        self,
        path: str,
        token: str | None,
        *,
        params: dict[str, Any] | None = None,
        deadline: datetime | None = None,
    ) -> Any:
        url = f"https://api.github.com{path}"
        try:
            return self._github_request(
                "GET",
                url,
                token,
                params=params,
                max_attempts=PROD_DETECT_MAX_ATTEMPTS,
                timeout=PROD_DETECT_TIMEOUT_SECONDS,
                deadline=deadline,
            ).json()
        except requests.HTTPError as exc:
            status = exc.response.status_code
            if token is not None and status in (401, 403, 404):
                self._check_deadline(deadline)
                return self._github_request(
                    "GET",
                    url,
                    None,
                    params=params,
                    max_attempts=PROD_DETECT_MAX_ATTEMPTS,
                    timeout=PROD_DETECT_TIMEOUT_SECONDS,
                    deadline=deadline,
                ).json()
            raise

    def list_release_workflow_runs(
        self,
        repo: str,
        head_sha: str,
        token: str | None,
        *,
        deadline: datetime | None = None,
    ) -> Any:
        return self._github_release_get(
            f"/repos/{repo}/actions/workflows/release.yml/runs",
            token,
            params={"head_sha": head_sha, "per_page": 20},
            deadline=deadline,
        )

    def list_workflow_run_artifacts(
        self,
        repo: str,
        run_id: int,
        token: str | None,
        *,
        deadline: datetime | None = None,
    ) -> Any:
        return self._github_release_get(
            f"/repos/{repo}/actions/runs/{run_id}/artifacts",
            token,
            params={"per_page": 100},
            deadline=deadline,
        )

    def list_workflow_run_approvals(
        self,
        repo: str,
        run_id: int,
        token: str | None,
        *,
        deadline: datetime | None = None,
    ) -> Any:
        return self._github_release_get(
            f"/repos/{repo}/actions/runs/{run_id}/approvals",
            token,
            deadline=deadline,
        )

    def list_workflow_run_jobs(
        self,
        repo: str,
        run_id: int,
        token: str | None,
        *,
        deadline: datetime | None = None,
    ) -> Any:
        return self._github_release_get(
            f"/repos/{repo}/actions/runs/{run_id}/jobs",
            token,
            params={"filter": "all", "per_page": 100},
            deadline=deadline,
        )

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

    def get_issue(self, token: str, number: int) -> dict[str, Any]:
        """Issue 1 件の状態をリトライなしで取得する。削除済み（410）は IssueDeletedError。"""
        url = f"https://api.github.com/repos/{self.cfg.issue_repo}/issues/{number}"
        try:
            response = self._github_request(
                "GET",
                url,
                token,
                retry=False,
                timeout=_ALERT_GITHUB_TIMEOUT,
            )
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 410:
                raise IssueDeletedError(f"issue_deleted:{number}") from exc
            raise
        return validate_issue_status(response.json(), expected_number=number)

    def list_closed_issues(
        self,
        token: str,
        since: datetime,
    ) -> tuple[list[dict[str, Any]], bool]:
        """閉じた Issue 一覧を最大 3 ページまでリトライなしで取得する。

        戻り値: (PR を除いた Issue 一覧, 3 ページ目も 100 件で読み残しの可能性があるか)
        """
        url = f"https://api.github.com/repos/{self.cfg.issue_repo}/issues"
        since_str = format_utc(since.replace(microsecond=0))
        collected: list[dict[str, Any]] = []
        truncated = False
        for page in range(1, _CLOSED_ISSUE_MAX_PAGES + 1):
            params = {
                "state": "closed",
                "since": since_str,
                "sort": "updated",
                "direction": "desc",
                "per_page": _ISSUES_PER_PAGE,
                "page": page,
            }
            items = self._github_request(
                "GET",
                url,
                token,
                params=params,
                retry=False,
                timeout=_ALERT_GITHUB_TIMEOUT,
            ).json()
            if not isinstance(items, list):
                raise ValueError("closed_issues_response")
            for item in items:
                if not isinstance(item, dict):
                    raise ValueError("closed_issues_item")
                if "pull_request" in item:
                    continue
                collected.append(validate_issue_status(item))
            if len(items) < _ISSUES_PER_PAGE:
                return collected, False
            if page == _CLOSED_ISSUE_MAX_PAGES:
                truncated = True
        return collected, truncated

    def find_issue(
        self,
        token: str,
        marker_tag: str,
        *,
        timeout: int | float = _TIMEOUT,
        retry: bool = True,
    ) -> int | None:
        """本文に目印がある Issue の番号を、新しいものから順に探す。"""
        url = f"https://api.github.com/repos/{self.cfg.issue_repo}/issues"
        for page in range(1, _MAX_ISSUE_PAGES + 1):
            params = {
                "state": "all",
                "sort": "created",
                "direction": "desc",
                "per_page": _ISSUES_PER_PAGE,
                "page": page,
            }
            items = self._github_request(
                "GET",
                url,
                token,
                params=params,
                retry=retry,
                timeout=timeout,
            ).json()
            for item in items:
                if "pull_request" not in item and marker_tag in (item.get("body") or ""):
                    return item["number"]
            if len(items) < _ISSUES_PER_PAGE:
                break
        return None

    def create_issue(
        self,
        token: str,
        title: str,
        body: str,
        *,
        timeout: int | float = _TIMEOUT,
    ) -> dict[str, Any]:
        url = f"https://api.github.com/repos/{self.cfg.issue_repo}/issues"
        response = self._github_request(
            "POST",
            url,
            token,
            json_body={"title": title, "body": body},
            retry=False,
            timeout=timeout,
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

    def close_issue(self, token: str, number: int) -> None:
        url = f"https://api.github.com/repos/{self.cfg.issue_repo}/issues/{number}"
        self._github_request(
            "PATCH",
            url,
            token,
            json_body={"state": "closed", "state_reason": "completed"},
            retry=True,
        )

    def slack(self, url: str, text: str, blocks: list[dict[str, Any]] | None = None) -> None:
        payload: dict[str, Any] = {"text": text}
        if blocks is not None:
            payload["blocks"] = blocks
        response = requests.post(
            url, json=payload, timeout=_TIMEOUT, allow_redirects=False
        )
        if response.status_code != 200 or response.text.strip() != "ok":
            raise RuntimeError("slack")

    def ping(self, url: str) -> None:
        response = requests.get(url, timeout=_TIMEOUT, allow_redirects=False)
        if not 200 <= response.status_code < 300:
            raise RuntimeError("ping")

    def list_account_audit_logs(
        self,
        resource_name: str,
        start: datetime,
        end: datetime,
        *,
        max_pages: int = ACCOUNT_LOG_MAX_PAGES,
        deadline: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """プロジェクトまたは請求先アカウントの管理アクティビティ監査ログを取得する。"""
        url = "https://logging.googleapis.com/v2/entries:list"
        filter_expr = (
            f'logName="{resource_name}/logs/cloudaudit.googleapis.com%2Factivity" '
            f'AND timestamp >= "{format_utc(start)}" '
            f'AND timestamp < "{format_utc(end)}"'
        )
        entries: list[dict[str, Any]] = []
        page_token: str | None = None
        for _ in range(max_pages):
            try:
                timeout = self._account_call_timeout(deadline)
                body: dict[str, Any] = {
                    "resourceNames": [resource_name],
                    "filter": filter_expr,
                    "orderBy": "timestamp asc",
                    "pageSize": ACCOUNT_LOG_PAGE_SIZE,
                }
                if page_token is not None:
                    body["pageToken"] = page_token
                response = self.session.request(
                    "POST",
                    url,
                    json=body,
                    timeout=timeout,
                    allow_redirects=False,
                )
                if not 200 <= response.status_code < 300:
                    raise requests.HTTPError(response=response)
                page = response.json()
                if not isinstance(page, dict):
                    raise ValueError("log_entries_response")
                page_entries = page.get("entries", [])
                if not isinstance(page_entries, list):
                    raise ValueError("log_entries_list")
            except Exception as exc:
                if entries:
                    raise AccountLogPartialError(entries, exc) from exc
                raise
            entries.extend(page_entries)
            page_token = page.get("nextPageToken")
            if not page_token:
                return entries
        raise AccountLogPageLimitError("log_page_limit", entries=entries)

    def github_settings_get(
        self,
        path: str,
        token: str,
        *,
        params: dict[str, Any] | None = None,
        paginate: bool = False,
        list_key: str | None = None,
        max_pages: int = GITHUB_MAX_PAGES,
        deadline: datetime | None = None,
    ) -> tuple[Any, str | None]:
        """GitHub 設定 API を取得し、(JSON データ, トークン期限ヘッダー) を返す。"""
        headers = self._github_headers(token)
        url: str | None = f"https://api.github.com{path}"
        query: dict[str, Any] | None = dict(params) if params is not None else {}
        if paginate:
            query["per_page"] = 100
        elif not query:
            query = None

        collected: list[Any] = []
        exp_header: str | None = None
        pages = max_pages if paginate else 1

        for page_idx in range(pages):
            timeout = self._account_call_timeout(deadline)
            response = self.github_session.get(
                url,
                headers=headers,
                params=query if page_idx == 0 else None,
                timeout=timeout,
                allow_redirects=False,
            )
            if not 200 <= response.status_code < 300:
                raise requests.HTTPError(response=response)
            hdr = response.headers.get("GitHub-Authentication-Token-Expiration")
            if isinstance(hdr, str) and hdr.strip():
                exp_header = hdr.strip()
            data = response.json()
            if not paginate:
                return data, exp_header
            if list_key is None:
                if not isinstance(data, list):
                    raise ValueError("github_list_response")
                collected.extend(data)
            else:
                if not isinstance(data, dict) or not isinstance(data.get(list_key), list):
                    raise ValueError("github_dict_response")
                collected.extend(data[list_key])

            link_header = response.headers.get("Link") or ""
            match = _LINK_NEXT_RE.search(link_header)
            if match is None:
                if list_key is None:
                    return collected, exp_header
                return {list_key: collected}, exp_header
            next_url = match.group(1)
            if not next_url.startswith("https://api.github.com/"):
                raise ValueError("github_next_link")
            url = next_url

        raise AccountLogPageLimitError("github_page_limit")

    def list_cloudflare_audit_logs(
        self,
        account_id: str,
        token: str,
        start: datetime,
        end: datetime,
        *,
        max_pages: int = ACCOUNT_LOG_MAX_PAGES,
        deadline: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Cloudflare Audit Logs v2 を取得し、request / response 本文を即座に破棄して返す。"""
        url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/logs/audit"
        headers = {
            "Authorization": f"Bearer {token}",
            "User-Agent": _USER_AGENT,
        }
        entries: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(max_pages):
            try:
                timeout = self._account_call_timeout(deadline)
                params: dict[str, Any] = {
                    "since": format_utc(start),
                    "before": format_utc(end),
                    "limit": ACCOUNT_LOG_PAGE_SIZE,
                    "direction": "asc",
                    "action_type.not": "view",
                }
                if cursor:
                    params["cursor"] = cursor
                response = self.cloudflare_session.get(
                    url,
                    headers=headers,
                    params=params,
                    timeout=timeout,
                    allow_redirects=False,
                )
                if not 200 <= response.status_code < 300:
                    raise requests.HTTPError(response=response)
                page = response.json()
                if not isinstance(page, dict) or page.get("success") is not True:
                    raise ValueError("cloudflare_audit_response")
                result_list = page.get("result")
                if not isinstance(result_list, list):
                    raise ValueError("cloudflare_audit_result")
            except Exception as exc:
                if entries:
                    raise AccountLogPartialError(entries, exc) from exc
                raise
            for item in result_list:
                if isinstance(item, dict):
                    entries.append(strip_cloudflare_entry(item))
            res_info = page.get("result_info")
            next_cursor = res_info.get("cursor") if isinstance(res_info, dict) else None
            if not isinstance(next_cursor, str) or not next_cursor:
                return entries
            cursor = next_cursor
        raise AccountLogPageLimitError("log_page_limit", entries=entries)

    def verify_cloudflare_token(
        self,
        token: str,
        *,
        deadline: datetime | None = None,
    ) -> str | None:
        """Cloudflare API トークンの有効期限（expires_on）を確認する。"""
        url = "https://api.cloudflare.com/client/v4/user/tokens/verify"
        headers = {
            "Authorization": f"Bearer {token}",
            "User-Agent": _USER_AGENT,
        }
        timeout = self._account_call_timeout(deadline)
        response = self.cloudflare_session.get(
            url,
            headers=headers,
            timeout=timeout,
            allow_redirects=False,
        )
        if not 200 <= response.status_code < 300:
            raise requests.HTTPError(response=response)
        data = response.json()
        if not isinstance(data, dict) or data.get("success") is not True:
            raise ValueError("cloudflare_verify_response")
        result = data.get("result")
        if not isinstance(result, dict):
            raise ValueError("cloudflare_verify_result")
        exp = result.get("expires_on")
        return exp if isinstance(exp, str) and exp.strip() else None

    def _get_tailscale_access_token(
        self,
        client_id: str,
        audience: str,
        *,
        deadline: datetime | None = None,
    ) -> str:
        cache_key = (client_id, audience)
        now_mono = self._clock()
        cached = _TAILSCALE_TOKEN_CACHE.get(cache_key)
        if cached is not None and now_mono < cached[0]:
            return cached[1]

        from google.oauth2 import id_token as google_id_token

        id_timeout = self._account_call_timeout(deadline)
        auth_req = _make_timeout_auth_request(self.tailscale_session, id_timeout)
        jwt_token = google_id_token.fetch_id_token(auth_req, audience)
        if not isinstance(jwt_token, str) or not jwt_token:
            raise ValueError("id_token")

        ex_timeout = self._account_call_timeout(deadline)
        response = self.tailscale_session.post(
            "https://api.tailscale.com/api/v2/oauth/token-exchange",
            data={"client_id": client_id, "jwt": jwt_token},
            headers={"User-Agent": _USER_AGENT},
            timeout=ex_timeout,
            allow_redirects=False,
        )
        if not 200 <= response.status_code < 300:
            if response.status_code in (400, 401, 403):
                raise TailscaleTokenExchangeError(response.status_code)
            raise requests.HTTPError(response=response)

        data = response.json()
        if not isinstance(data, dict):
            raise ValueError("tailscale_token_response")
        access_token = data.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise ValueError("tailscale_access_token")
        expires_in = data.get("expires_in")
        if (
            isinstance(expires_in, (int, float))
            and not isinstance(expires_in, bool)
            and float(expires_in) > _TAILSCALE_TOKEN_MARGIN_SECONDS
        ):
            _TAILSCALE_TOKEN_CACHE[cache_key] = (
                self._clock() + float(expires_in) - _TAILSCALE_TOKEN_MARGIN_SECONDS,
                access_token,
            )
        return access_token

    def list_tailscale_config_logs(
        self,
        client_id: str,
        audience: str,
        start: datetime,
        end: datetime,
        *,
        deadline: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Tailscale の設定監査ログを取得する。"""
        access_token = self._get_tailscale_access_token(
            client_id, audience, deadline=deadline
        )
        timeout = self._account_call_timeout(deadline)
        response = self.tailscale_session.get(
            "https://api.tailscale.com/api/v2/tailnet/-/logging/configuration",
            params={"start": format_utc(start), "end": format_utc(end)},
            headers={
                "Authorization": f"Bearer {access_token}",
                "User-Agent": _USER_AGENT,
            },
            timeout=timeout,
            allow_redirects=False,
        )
        if response.status_code == 401:
            _TAILSCALE_TOKEN_CACHE.pop((client_id, audience), None)
            raise requests.HTTPError(response=response)
        if not 200 <= response.status_code < 300:
            raise requests.HTTPError(response=response)
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("logs"), list):
            raise ValueError("tailscale_logs_response")
        return data["logs"]

    # ---- 週次レポート向け（リトライなし・締め切り付き） ----

    def get_vm_weekly(self, *, deadline: datetime | None = None) -> dict[str, Any]:
        """VM の ID と状態をリトライなしで取得する。"""
        timeout = self._weekly_call_timeout(deadline)
        return self._gcp_request(
            "GET",
            self.instance_url,
            params={"fields": "id,status,lastStartTimestamp"},
            retry=False,
            timeout=timeout,
            deadline=deadline,
        ).json()

    def list_log_page_weekly(
        self,
        resource_name: str,
        filter_expr: str,
        *,
        page_size: int = 1000,
        page_token: str | None = None,
        order_by: str = "timestamp asc",
        deadline: datetime | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Cloud Logging の 1 ページを取得し、(entries, nextPageToken) を返す。"""
        url = "https://logging.googleapis.com/v2/entries:list"
        body: dict[str, Any] = {
            "resourceNames": [resource_name],
            "filter": filter_expr,
            "orderBy": order_by,
            "pageSize": page_size,
        }
        if page_token is not None:
            body["pageToken"] = page_token
        timeout = self._weekly_call_timeout(deadline)
        response = self.session.request(
            "POST",
            url,
            json=body,
            timeout=timeout,
            allow_redirects=False,
        )
        if not 200 <= response.status_code < 300:
            raise requests.HTTPError(response=response)
        page = response.json()
        if not isinstance(page, dict):
            raise ValueError("log_entries_response")
        entries = page.get("entries", [])
        if not isinstance(entries, list):
            raise ValueError("log_entries_list")
        next_token = page.get("nextPageToken")
        if next_token is not None and not isinstance(next_token, str):
            raise ValueError("log_next_page_token")
        return entries, (next_token or None)

    def read_weekly_state(
        self,
        name: str = "ops-weekly.json",
        *,
        deadline: datetime | None = None,
    ) -> tuple[dict[str, Any] | None, int]:
        """ops-weekly.json をリトライなしで読む。JSON が壊れていれば中身は None。"""
        timeout = self._weekly_timeout_seconds(deadline)
        blob = self.storage.bucket(self.cfg.state_bucket).blob(name)
        try:
            content = blob.download_as_bytes(timeout=timeout, retry=None)
        except exceptions.NotFound:
            return {}, 0
        try:
            data = json.loads(content)
        except ValueError:
            # 壊れた中身は読み取りの失敗と区別し、呼び出し側で初期化できるように None を返す。
            data = None
        return data, int(blob.generation)

    def write_weekly_state(
        self,
        state: dict[str, Any],
        generation: int,
        name: str = "ops-weekly.json",
        *,
        deadline: datetime | None = None,
    ) -> int:
        """ops-weekly.json を世代一致条件付き・リトライなしで書く。"""
        timeout = self._weekly_timeout_seconds(deadline)
        blob = self.storage.bucket(self.cfg.state_bucket).blob(name)
        try:
            blob.upload_from_string(
                json.dumps(state, ensure_ascii=False),
                content_type="application/json",
                if_generation_match=generation,
                timeout=timeout,
                retry=None,
            )
        except exceptions.PreconditionFailed as exc:
            raise StateConflictError from exc
        return int(blob.generation)

    def read_month_state_weekly(
        self,
        *,
        deadline: datetime | None = None,
    ) -> dict[str, Any] | None:
        """month-state.json をリトライなしで読む。"""
        timeout = self._weekly_timeout_seconds(deadline)
        blob = self.storage.bucket(self.cfg.state_bucket).blob("month-state.json")
        try:
            content = blob.download_as_text(encoding="utf-8", timeout=timeout, retry=None)
        except exceptions.NotFound:
            return None
        return json.loads(content)

    def list_healthchecks(
        self,
        api_key: str,
        *,
        deadline: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Healthchecks.io のチェック一覧を取得する。"""
        timeout = self._weekly_call_timeout(deadline)
        response = self.weekly_session.get(
            "https://healthchecks.io/api/v3/checks/",
            headers={"X-Api-Key": api_key, "User-Agent": _USER_AGENT},
            timeout=timeout,
            allow_redirects=False,
        )
        if not 200 <= response.status_code < 300:
            raise requests.HTTPError(response=response)
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("checks"), list):
            raise ValueError("healthchecks_response")
        return data["checks"]

    def list_healthcheck_flips(
        self,
        api_key: str,
        unique_key: str,
        start: datetime,
        end: datetime,
        *,
        deadline: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Healthchecks.io のチェック 1 件の停止・復旧履歴を取得する。"""
        timeout = self._weekly_call_timeout(deadline)
        encoded = quote(unique_key, safe="")
        response = self.weekly_session.get(
            f"https://healthchecks.io/api/v3/checks/{encoded}/flips/",
            params={"start": int(start.timestamp()), "end": int(end.timestamp())},
            headers={"X-Api-Key": api_key, "User-Agent": _USER_AGENT},
            timeout=timeout,
            allow_redirects=False,
        )
        if not 200 <= response.status_code < 300:
            raise requests.HTTPError(response=response)
        # 公式ドキュメントの例は配列、公開されているソースは {"flips": [...]} なので、両方を受け付ける。
        data = response.json()
        flips = data.get("flips") if isinstance(data, dict) else data
        if not isinstance(flips, list):
            raise ValueError("healthcheck_flips_response")
        return flips

    def list_closed_pulls_page(
        self,
        repo: str,
        *,
        page: int = 1,
        per_page: int = 100,
        token: str | None = None,
        deadline: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """公開リポジトリの閉じた PR 一覧を 1 ページ取得する。"""
        timeout = self._weekly_call_timeout(deadline)
        url = f"https://api.github.com/repos/{repo}/pulls"
        response = self.weekly_session.get(
            url,
            headers=self._github_headers(token),
            params={
                "state": "closed",
                "sort": "updated",
                "direction": "desc",
                "per_page": per_page,
                "page": page,
            },
            timeout=timeout,
            allow_redirects=False,
        )
        if not 200 <= response.status_code < 300:
            raise requests.HTTPError(response=response)
        data = response.json()
        if not isinstance(data, list):
            raise ValueError("pulls_response")
        return data

    def list_open_issues_page(
        self,
        token: str,
        *,
        page: int = 1,
        per_page: int = 100,
        deadline: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """監視用リポジトリの開いている Issue 一覧を 1 ページ取得する。"""
        timeout = self._weekly_call_timeout(deadline)
        url = f"https://api.github.com/repos/{self.cfg.issue_repo}/issues"
        response = self.weekly_session.get(
            url,
            headers=self._github_headers(token),
            params={
                "state": "open",
                "sort": "created",
                "direction": "asc",
                "per_page": per_page,
                "page": page,
            },
            timeout=timeout,
            allow_redirects=False,
        )
        if not 200 <= response.status_code < 300:
            raise requests.HTTPError(response=response)
        data = response.json()
        if not isinstance(data, list):
            raise ValueError("issues_response")
        return data

    def get_issue_weekly(
        self,
        token: str,
        number: int,
        *,
        deadline: datetime | None = None,
    ) -> dict[str, Any]:
        """Issue 1 件の状態をリトライなしで取得する。"""
        timeout = self._weekly_call_timeout(deadline)
        url = f"https://api.github.com/repos/{self.cfg.issue_repo}/issues/{number}"
        response = self.weekly_session.get(
            url,
            headers=self._github_headers(token),
            timeout=timeout,
            allow_redirects=False,
        )
        if not 200 <= response.status_code < 300:
            raise requests.HTTPError(response=response)
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError("issue_response")
        return data

    def create_comment_weekly(
        self,
        token: str,
        number: int,
        body: str,
        *,
        deadline: datetime | None = None,
    ) -> None:
        """Issue にコメントをリトライなしで投稿する。"""
        timeout = self._weekly_call_timeout(deadline)
        url = f"https://api.github.com/repos/{self.cfg.issue_repo}/issues/{number}/comments"
        response = self.weekly_session.post(
            url,
            headers=self._github_headers(token),
            json={"body": body},
            timeout=timeout,
            allow_redirects=False,
        )
        if not 200 <= response.status_code < 300:
            raise requests.HTTPError(response=response)

    def close_issue_weekly(
        self,
        token: str,
        number: int,
        *,
        deadline: datetime | None = None,
    ) -> None:
        """Issue をリトライなしで閉じる。"""
        timeout = self._weekly_call_timeout(deadline)
        url = f"https://api.github.com/repos/{self.cfg.issue_repo}/issues/{number}"
        response = self.weekly_session.patch(
            url,
            headers=self._github_headers(token),
            json={"state": "closed", "state_reason": "completed"},
            timeout=timeout,
            allow_redirects=False,
        )
        if not 200 <= response.status_code < 300:
            raise requests.HTTPError(response=response)

    def slack_weekly(
        self,
        url: str,
        text: str,
        blocks: list[dict[str, Any]] | None = None,
        *,
        deadline: datetime | None = None,
    ) -> str:
        """Slack に送信し、'ok'・'failed'（未送信が確実）・'unknown'（結果不明）を返す。"""
        payload: dict[str, Any] = {"text": text}
        if blocks is not None:
            payload["blocks"] = blocks
        try:
            timeout = self._weekly_call_timeout(deadline)
        except TimeoutError:
            return "failed"
        try:
            response = self.weekly_session.post(
                url,
                json=payload,
                timeout=timeout,
                allow_redirects=False,
            )
        except requests.ConnectTimeout:
            return "failed"
        except requests.ConnectionError as exc:
            # 接続を確立できなかったときだけ未送信と判断する。送信後の切断も ConnectionError になるため。
            reason = getattr(exc.args[0] if exc.args else None, "reason", None)
            return "failed" if isinstance(reason, (NewConnectionError, SSLError)) else "unknown"
        except Exception:
            return "unknown"
        if response.status_code != 200 or response.text.strip() != "ok":
            return "failed"
        return "ok"


@functions_framework.http
def watch(request):
    try:
        code = handle_request(
            os.environ,
            Api,
            lambda: datetime.now(timezone.utc),
            detectors=DETECTORS,
        )
    except Exception as exc:
        # 例外の本文には URL やトークンが含まれることがあるため、クラス名だけを出す。
        print(f"ERROR: unexpected {type(exc).__name__}")
        return "error", 500
    return ("ok" if code == 200 else "error"), code
