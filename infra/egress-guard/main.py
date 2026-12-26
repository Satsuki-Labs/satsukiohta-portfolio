"""Cloud Run functions の HTTP 入口と外部 API の呼び出し。"""

from datetime import datetime, timezone
from functools import cached_property
import json
import os
import time

import functions_framework
import google.auth
from google.auth.transport.requests import AuthorizedSession
from google.api_core import exceptions
from google.cloud import storage
from google.cloud.storage.retry import DEFAULT_RETRY
import requests

from decide import Config, StateConflictError, handle_request, timestamp, utc
from honeypot import run_honeypot
from oracle import OracleClient

_GCS = {"timeout": 10, "retry": DEFAULT_RETRY.with_timeout(20.0)}
_TIMEOUT = 15


class Api:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.instance = (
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

    def request(self, method, url, params=None):
        for attempt in range(3):
            try:
                response = self.session.request(
                    method, url, params=params, timeout=_TIMEOUT, allow_redirects=False
                )
                if not 200 <= response.status_code < 300:
                    raise requests.HTTPError(response=response)
                return response
            except requests.HTTPError as exc:
                status = exc.response.status_code
                if attempt == 2 or not (status == 429 or 500 <= status < 600):
                    raise
            except requests.ConnectionError:
                if attempt == 2:
                    raise
            time.sleep(2**attempt)

    def get_vm(self):
        return self.request(
            "GET", self.instance, {"fields": "id,status,lastStartTimestamp"}
        ).json()

    def stop_vm(self):
        self.request("POST", f"{self.instance}/stop")

    def _time_series(self, params):
        url = f"https://monitoring.googleapis.com/v3/projects/{self.cfg.prod}/timeSeries"
        params = dict(params)
        while True:
            page = self.request("GET", url, params).json()
            if page.get("executionErrors"):
                raise RuntimeError("incomplete time series")
            yield from page.get("timeSeries", [])
            if not page.get("nextPageToken"):
                return
            params["pageToken"] = page["nextPageToken"]

    def sent_bytes(self, instance_id, start, end):
        params = {
            "filter": (
                'metric.type="compute.googleapis.com/instance/network/sent_bytes_count" '
                'AND resource.type="gce_instance" '
                f'AND resource.labels.instance_id="{instance_id}"'
            ),
            "interval.startTime": utc(start),
            "interval.endTime": utc(end),
            "view": "FULL",
        }
        total, latest = 0, None
        for series in self._time_series(params):
            for point in series["points"]:
                total += int(point["value"]["int64Value"])
                at = timestamp(point["interval"]["endTime"])
                if latest is None or at > latest:
                    latest = at
        return total, latest

    def month_bytes(self, start, end):
        params = {
            "filter": (
                'metric.type="compute.googleapis.com/instance/network/sent_bytes_count" '
                'AND resource.type="gce_instance"'
            ),
            "interval.startTime": utc(start),
            "interval.endTime": utc(end),
            "aggregation.alignmentPeriod": "3600s",
            "aggregation.perSeriesAligner": "ALIGN_SUM",
            "aggregation.crossSeriesReducer": "REDUCE_SUM",
            "view": "FULL",
        }
        total = 0
        for series in self._time_series(params):
            for point in series["points"]:
                total += int(point["value"]["int64Value"])
        return total

    def read_config(self, name="egress-notify.json"):
        blob = self.storage.bucket(self.cfg.config_bucket).blob(name)
        return json.loads(blob.download_as_text(encoding="utf-8", **_GCS))

    def read_state(self, name="egress-state.json"):
        blob = self.storage.bucket(self.cfg.state_bucket).blob(name)
        try:
            content = blob.download_as_text(encoding="utf-8", **_GCS)
        except exceptions.NotFound:
            return {}, 0
        return json.loads(content), int(blob.generation)

    def write_state(self, state, generation, name="egress-state.json"):
        blob = self.storage.bucket(self.cfg.state_bucket).blob(name)
        try:
            blob.upload_from_string(
                json.dumps(state), content_type="application/json",
                if_generation_match=generation, **_GCS
            )
        except exceptions.PreconditionFailed as exc:
            raise StateConflictError from exc
        return int(blob.generation)

    def slack(self, url, text):
        response = requests.post(
            url, json={"text": text}, timeout=_TIMEOUT, allow_redirects=False
        )
        if response.status_code != 200 or response.text.strip() != "ok":
            raise RuntimeError("slack")

    def ping(self, url):
        response = requests.get(url, timeout=_TIMEOUT, allow_redirects=False)
        if not 200 <= response.status_code < 300:
            raise RuntimeError("ping")


def _run_honeypot(env, check, deadline):
    return run_honeypot(
        env.get("HONEYPOT_GUARD"),
        check.cfg.admin,
        read_state=lambda: check.api.read_state("honeypot-state.json"),
        write_state=lambda state, gen: check.api.write_state(state, gen, "honeypot-state.json"),
        read_config=lambda: check.api.read_config("honeypot-guard.json"),
        oracle_factory=lambda cfg: OracleClient(
            cfg, deadline=deadline, now=check.now, sleep=check.sleep
        ),
        send=check.send,
        now=check.now,
        sleep=check.sleep,
        log=check.log,
        deadline=deadline,
    )


@functions_framework.http
def check_egress(request):
    try:
        code = handle_request(
            os.environ,
            Api,
            lambda: datetime.now(timezone.utc),
            time.sleep,
            honeypot=_run_honeypot,
        )
    except Exception as exc:
        # 例外の本文には通知先の URL が含まれることがある。
        print(f"ERROR: unexpected {type(exc).__name__}")
        return "error", 500
    return ("ok" if code == 200 else "error"), code
