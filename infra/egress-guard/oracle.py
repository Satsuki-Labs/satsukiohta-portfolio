"""Oracle Cloud のトークン交換、リクエスト署名、API の呼び出し。"""

import base64
from datetime import datetime, timezone
from email.utils import format_datetime
import hashlib
import json
import time
from urllib.parse import quote, urlencode, urlsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from google.auth import exceptions as google_auth_exceptions
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2 import id_token as google_id_token
import requests

from decide import Timeout, timestamp, utc
from honeypot import HoneypotConfig

CONNECT_TIMEOUT = 5
READ_TIMEOUT = 10
MAX_ATTEMPTS = 3


def public_key_pem_body(private_key) -> str:
    der = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return base64.b64encode(der).decode("ascii")


def sign_request(
    private_key,
    key_id: str,
    method: str,
    url: str,
    body: bytes = b"",
    date: datetime | None = None,
) -> dict[str, str]:
    method_upper = method.upper()
    parsed = urlsplit(url)
    target = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
    dt = (date or datetime.now(timezone.utc)).astimezone(timezone.utc)
    date_header = format_datetime(dt, usegmt=True)
    host = parsed.netloc

    values = {
        "date": date_header,
        "(request-target)": f"{method_upper.lower()} {target}",
        "host": host,
    }
    headers_out = {"date": date_header, "host": host}
    if method_upper in ("POST", "PUT"):
        digest = base64.b64encode(hashlib.sha256(body).digest()).decode("ascii")
        values["content-length"] = str(len(body))
        values["content-type"] = "application/json"
        values["x-content-sha256"] = digest
        headers_out["content-length"] = values["content-length"]
        headers_out["content-type"] = values["content-type"]
        headers_out["x-content-sha256"] = digest
        names = (
            "date",
            "(request-target)",
            "host",
            "content-length",
            "content-type",
            "x-content-sha256",
        )
    else:
        names = ("date", "(request-target)", "host")

    signing_string = "\n".join(f"{name}: {values[name]}" for name in names)
    signature = base64.b64encode(
        private_key.sign(signing_string.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())
    ).decode("ascii")
    headers_out["authorization"] = (
        f'Signature version="1",keyId="{key_id}",algorithm="rsa-sha256",'
        f'headers="{" ".join(names)}",signature="{signature}"'
    )
    return headers_out


class _BoundedRequest(GoogleRequest):
    """fetch_id_token のタイムアウトを短い値と残り時間に収める。"""

    def __init__(self, remaining_fn):
        super().__init__()
        self._remaining = remaining_fn

    def __call__(self, url, method="GET", body=None, headers=None, timeout=None, **kwargs):
        rem = self._remaining()
        if rem <= 0:
            raise Timeout("deadline")
        connect = min(CONNECT_TIMEOUT, rem)
        read = min(READ_TIMEOUT, rem)
        if isinstance(timeout, (int, float)) and timeout > 0:
            connect = min(connect, timeout)
            read = min(read, timeout)
        return super().__call__(
            url, method=method, body=body, headers=headers, timeout=(connect, read), **kwargs
        )


def _unwrap_request_error(exc: Exception) -> Exception:
    current = exc
    for _ in range(4):
        if isinstance(current, (Timeout, requests.RequestException)):
            return current
        next_exc = getattr(current, "__cause__", None)
        if next_exc is None and current.args and isinstance(current.args[0], Exception):
            next_exc = current.args[0]
        if next_exc is None or next_exc is current:
            break
        current = next_exc
    return exc


class OracleClient:
    def __init__(
        self,
        cfg: HoneypotConfig,
        *,
        deadline: datetime | None = None,
        now=None,
        sleep=None,
        session=None,
        fetch_id_token=None,
    ):
        self.cfg = cfg
        self.deadline = deadline
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.sleep = sleep or time.sleep
        self.session = session or requests.Session()
        self._fetch_id_token = fetch_id_token or google_id_token.fetch_id_token
        self.iaas_base = f"https://iaas.{cfg.oracle.region}.oraclecloud.com"
        self.telemetry_base = f"https://telemetry.{cfg.oracle.region}.oraclecloud.com"
        self._private_key = None
        self._key_id = None

    def _remaining(self) -> float:
        if self.deadline is None:
            return float(READ_TIMEOUT)
        return (self.deadline - self.now()).total_seconds()

    def _timeout(self) -> tuple[float, float]:
        rem = self._remaining()
        if rem <= 0:
            raise Timeout("deadline")
        return (min(CONNECT_TIMEOUT, rem), min(READ_TIMEOUT, rem))

    def _request(self, method: str, url: str, *, headers_fn=None, data: bytes | None = None, auth=None):
        for attempt in range(MAX_ATTEMPTS):
            timeout = self._timeout()
            headers = headers_fn() if headers_fn else {}
            try:
                response = self.session.request(
                    method,
                    url,
                    headers=headers,
                    data=data,
                    auth=auth,
                    timeout=timeout,
                    allow_redirects=False,
                )
                if not 200 <= response.status_code < 300:
                    raise requests.HTTPError(response=response)
                return response
            except requests.HTTPError as exc:
                status = exc.response.status_code
                if attempt == MAX_ATTEMPTS - 1 or not (status == 429 or 500 <= status < 600):
                    raise
            except requests.ConnectionError:
                if attempt == MAX_ATTEMPTS - 1:
                    raise
            rem = self._remaining()
            if rem <= 0:
                raise Timeout("deadline")
            self.sleep(min(2**attempt, rem))
            if self._remaining() <= 0:
                raise Timeout("deadline")

    def authenticate(self) -> None:
        if self._remaining() <= 0:
            raise Timeout("deadline")
        request = _BoundedRequest(self._remaining)
        try:
            subject_token = self._fetch_id_token(request, self.cfg.oracle.audience)
        except google_auth_exceptions.GoogleAuthError as exc:
            raise _unwrap_request_error(exc) from exc
        if not isinstance(subject_token, str) or not subject_token:
            raise ValueError("id_token")

        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        form = urlencode(
            {
                "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
                "requested_token_type": "urn:oci:token-type:oci-upst",
                "subject_token": subject_token,
                "subject_token_type": "jwt",
                "public_key": public_key_pem_body(private_key),
            }
        ).encode("ascii")
        url = f"{self.cfg.oracle.domain_url}/oauth2/v1/token"
        response = self._request(
            "POST",
            url,
            headers_fn=lambda: {"content-type": "application/x-www-form-urlencoded"},
            data=form,
            auth=(self.cfg.oracle.client_id, self.cfg.oracle.client_secret),
        )
        data = response.json()
        token = data.get("token") if isinstance(data, dict) else None
        if not isinstance(token, str) or not token:
            raise ValueError("upst")
        self._private_key = private_key
        self._key_id = f"ST${token}"

    def _signed_request(self, method: str, url: str, body: bytes = b""):
        if self._private_key is None or self._key_id is None:
            raise RuntimeError("unauthenticated")
        data = body if method in ("POST", "PUT") else None
        return self._request(
            method,
            url,
            headers_fn=lambda: sign_request(
                self._private_key, self._key_id, method, url, body, self.now()
            ),
            data=data,
        )

    def _gateway_url(self) -> str:
        return f"{self.iaas_base}/20160918/internetGateways/{quote(self.cfg.gateway_id, safe='')}"

    def _parse_enabled(self, response) -> bool:
        data = response.json()
        if not isinstance(data, dict) or type(data.get("isEnabled")) is not bool:
            raise ValueError("isEnabled")
        return data["isEnabled"]

    def get_gateway(self) -> bool:
        return self._parse_enabled(self._signed_request("GET", self._gateway_url()))

    def disable_gateway(self) -> bool:
        body = json.dumps({"isEnabled": False}).encode("utf-8")
        return self._parse_enabled(self._signed_request("PUT", self._gateway_url(), body))

    def metrics(self, metric_name: str, start: datetime, end: datetime) -> list[tuple[datetime, int | float]]:
        query = urlencode({"compartmentId": self.cfg.compartment_id})
        url = f"{self.telemetry_base}/20180401/metrics/actions/summarizeMetricsData?{query}"
        body = json.dumps(
            {
                "namespace": "oci_vcn",
                "query": f'{metric_name}[1m]{{resourceId = "{self.cfg.vnic_id}"}}.sum()',
                "startTime": utc(start),
                "endTime": utc(end),
            }
        ).encode("utf-8")
        items = self._signed_request("POST", url, body).json()
        if not isinstance(items, list):
            raise ValueError("metrics")
        points = []
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("metrics")
            for dp in item.get("aggregatedDatapoints", []):
                points.append((timestamp(dp["timestamp"]), dp["value"]))
        return points
