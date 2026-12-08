"""Cloud Run functions（第2世代）の入口と Google Cloud API 呼び出し。"""

from __future__ import annotations

from datetime import datetime, timezone
import os
from typing import Any

from cloudevents.http import CloudEvent
import functions_framework
from google.api_core import exceptions
from google.api_core import retry as api_retry
from google.cloud import billing_v1
from google.cloud import storage
from google.cloud.storage.retry import DEFAULT_RETRY as GCS_DEFAULT_RETRY

from decide import BillingState, StateConflictError, handle_event

# 関数の時間切れ（300 秒）の前に、失敗しても請求を外すところまで進めるよう、待ち時間を短く絞る。
_GCS_TIMEOUT_SECONDS = 10
_GCS_RETRY = GCS_DEFAULT_RETRY.with_timeout(20.0)
_BILLING_TIMEOUT_SECONDS = 15.0
_BILLING_RETRY = api_retry.Retry(timeout=30.0)

_billing_client: billing_v1.CloudBillingClient | None = None
_storage_client: storage.Client | None = None


def _get_billing_client() -> billing_v1.CloudBillingClient:
    global _billing_client
    if _billing_client is None:
        _billing_client = billing_v1.CloudBillingClient()
    return _billing_client


def _get_storage_client() -> storage.Client:
    global _storage_client
    if _storage_client is None:
        _storage_client = storage.Client()
    return _storage_client


def _read_config(bucket_name: str, object_name: str) -> str | None:
    blob = _get_storage_client().bucket(bucket_name).blob(object_name)
    try:
        return blob.download_as_text(
            encoding="utf-8", timeout=_GCS_TIMEOUT_SECONDS, retry=_GCS_RETRY
        )
    except exceptions.NotFound:
        return None


def _read_state(bucket_name: str, object_name: str) -> tuple[str | None, int]:
    blob = _get_storage_client().bucket(bucket_name).blob(object_name)
    try:
        blob.reload(timeout=_GCS_TIMEOUT_SECONDS, retry=_GCS_RETRY)
        generation = int(blob.generation or 0)
        text = blob.download_as_text(
            encoding="utf-8",
            if_generation_match=generation,
            timeout=_GCS_TIMEOUT_SECONDS,
            retry=_GCS_RETRY,
        )
        return text, generation
    except exceptions.NotFound:
        return None, 0


def _write_state(
    bucket_name: str,
    object_name: str,
    content: str,
    if_generation_match: int,
) -> int:
    blob = _get_storage_client().bucket(bucket_name).blob(object_name)
    try:
        blob.upload_from_string(
            content,
            content_type="application/json",
            if_generation_match=if_generation_match,
            timeout=_GCS_TIMEOUT_SECONDS,
            retry=_GCS_RETRY,
        )
    except exceptions.PreconditionFailed as exc:
        raise StateConflictError("month-state.json generation mismatch") from exc
    return int(blob.generation or 0)


def _check_billing_state(project_id: str) -> BillingState:
    try:
        info = _get_billing_client().get_project_billing_info(
            name=f"projects/{project_id}",
            timeout=_BILLING_TIMEOUT_SECONDS,
            retry=_BILLING_RETRY,
        )
    except Exception as exc:
        print(
            f"ERROR: project={project_id} check_billing_failed="
            f"{type(exc).__name__}"
        )
        return BillingState.UNKNOWN
    return (
        BillingState.ENABLED if info.billing_enabled else BillingState.DISABLED
    )


def _disable_billing(project_id: str) -> None:
    project_billing_info = billing_v1.ProjectBillingInfo(
        billing_account_name=""
    )
    _get_billing_client().update_project_billing_info(
        name=f"projects/{project_id}",
        project_billing_info=project_billing_info,
        timeout=_BILLING_TIMEOUT_SECONDS,
        retry=_BILLING_RETRY,
    )


@functions_framework.cloud_event
def stop_billing(cloud_event: CloudEvent) -> None:
    data: Any = cloud_event.data
    message = data.get("message") if isinstance(data, dict) else None
    result = handle_event(
        env=os.environ,
        message=message,
        now_utc=datetime.now(timezone.utc),
        read_config=_read_config,
        read_state=_read_state,
        write_state=_write_state,
        check_billing_state=_check_billing_state,
        disable_billing=_disable_billing,
    )
    if result.failed_projects:
        raise RuntimeError(
            "Failed to disable billing for projects: "
            + ", ".join(result.failed_projects)
        )
