"""Cloud Run functions の HTTP エントリポイントと外部 API の呼び出し。"""

from __future__ import annotations

from datetime import datetime, timezone
from functools import cached_property
import json
import os
import time
from typing import Any
from urllib.parse import quote

import functions_framework
import google.auth
from google.auth.transport.requests import AuthorizedSession
import requests

from button import (
    MAX_BODY_BYTES,
    MIN_ERROR_RESPONSE_SECONDS,
    Config,
    StateConflictError,
    handle_request,
    is_content_length_ok,
    is_valid_response_url,
    parse_signing_secret,
)

_GCS_TIMEOUT = 3
_VM_GET_TIMEOUT = 3
_VM_STOP_TIMEOUT = 5
_REPLY_TIMEOUT = 3
_CONFIG_OK_CACHE_TTL_SECONDS = 3600
_CONFIG_FAIL_CACHE_TTL_SECONDS = 30
_CONFIG_OBJECT = "ops-button.json"
_STATE_OBJECT = "ops-button-state.json"

# (config_bucket, object_name) -> (cached_at_mono, ok, data_or_none)
_CONFIG_CACHE: dict[tuple[str, str], tuple[float, bool, dict[str, Any] | None]] = {}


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

    def read_config(self, name: str = _CONFIG_OBJECT) -> dict[str, Any]:
        cache_key = (self.cfg.config_bucket, name)
        now_mono = self._clock()
        cached = _CONFIG_CACHE.get(cache_key)
        if cached is not None:
            cached_at, ok, data = cached
            ttl = _CONFIG_OK_CACHE_TTL_SECONDS if ok else _CONFIG_FAIL_CACHE_TTL_SECONDS
            if now_mono - cached_at < ttl:
                if ok and data is not None:
                    return dict(data)
                raise RuntimeError("config_cached_error")

        url = (
            f"https://storage.googleapis.com/storage/v1/b/{self.cfg.config_bucket}"
            f"/o/{quote(name, safe='')}"
        )
        try:
            response = self.session.get(
                url,
                params={"alt": "media"},
                timeout=_GCS_TIMEOUT,
                allow_redirects=False,
            )
            if response.status_code != 200:
                raise requests.HTTPError(response=response)
            data = response.json()
            parse_signing_secret(data)
        except Exception:
            _CONFIG_CACHE[cache_key] = (now_mono, False, None)
            raise

        _CONFIG_CACHE[cache_key] = (now_mono, True, dict(data))
        return dict(data)

    def read_state(self, name: str = _STATE_OBJECT) -> tuple[dict[str, Any], int]:
        url = (
            f"https://storage.googleapis.com/storage/v1/b/{self.cfg.state_bucket}"
            f"/o/{quote(name, safe='')}"
        )
        response = self.session.get(
            url,
            params={"alt": "media"},
            timeout=_GCS_TIMEOUT,
            allow_redirects=False,
        )
        if response.status_code == 404:
            return {}, 0
        if response.status_code != 200:
            raise requests.HTTPError(response=response)
        generation_header = response.headers.get("x-goog-generation")
        if generation_header is None:
            raise ValueError("missing_generation")
        return response.json(), int(generation_header)

    def write_state(
        self,
        state: dict[str, Any],
        generation: int,
        name: str = _STATE_OBJECT,
    ) -> int:
        url = f"https://storage.googleapis.com/upload/storage/v1/b/{self.cfg.state_bucket}/o"
        response = self.session.post(
            url,
            params={
                "uploadType": "media",
                "name": name,
                "ifGenerationMatch": str(generation),
            },
            data=json.dumps(state, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"},
            timeout=_GCS_TIMEOUT,
            allow_redirects=False,
        )
        if response.status_code == 412:
            raise StateConflictError
        if not 200 <= response.status_code < 300:
            raise requests.HTTPError(response=response)
        return int(response.json()["generation"])

    def get_vm(self) -> dict[str, Any]:
        response = self.session.get(
            self.instance_url,
            params={"fields": "status"},
            timeout=_VM_GET_TIMEOUT,
            allow_redirects=False,
        )
        if not 200 <= response.status_code < 300:
            raise requests.HTTPError(response=response)
        return response.json()

    def stop_vm(self) -> None:
        url = f"{self.instance_url}/stop"
        response = self.session.post(
            url,
            timeout=_VM_STOP_TIMEOUT,
            allow_redirects=False,
        )
        if not 200 <= response.status_code < 300:
            raise requests.HTTPError(response=response)

    def send_reply(self, url: str, payload: dict[str, Any]) -> None:
        if not is_valid_response_url(url):
            raise ValueError("invalid_response_url")
        response = requests.post(
            url,
            json=payload,
            timeout=_REPLY_TIMEOUT,
            allow_redirects=False,
        )
        if not 200 <= response.status_code < 300:
            raise requests.HTTPError(response=response)


def _read_bounded_body(request) -> tuple[bytes, bool]:
    # Content-Length が上限を超えていれば、本文を読み込まずに打ち切る。
    content_length = request.headers.get("Content-Length")
    if content_length is not None and not is_content_length_ok(content_length):
        return b"", True
    chunk = request.stream.read(MAX_BODY_BYTES + 1)
    if len(chunk) > MAX_BODY_BYTES:
        return b"", True
    return chunk, False


@functions_framework.http
def button(request):
    try:
        headers = {k: v for k, v in request.headers.items()}
        raw_body, body_too_large = (
            _read_bounded_body(request)
            if (request.method or "").upper() == "POST"
            else (b"", False)
        )
        return handle_request(
            os.environ,
            request.method,
            headers,
            raw_body,
            Api,
            lambda: datetime.now(timezone.utc),
            time.monotonic,
            time.sleep,
            print,
            body_too_large=body_too_large,
        )
    except Exception as exc:
        print(f"ERROR: unexpected {type(exc).__name__}")
        time.sleep(MIN_ERROR_RESPONSE_SECONDS)
        return "error", 500
