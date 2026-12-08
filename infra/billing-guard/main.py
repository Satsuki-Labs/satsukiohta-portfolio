"""Cloud Run functions（第2世代）の入口と Google Cloud API 呼び出し。"""

from __future__ import annotations

from datetime import datetime, timezone
import os
from typing import Any

from cloudevents.http import CloudEvent
import functions_framework
from google.api_core import exceptions
from google.cloud import billing_v1
from google.cloud import storage

from decide import StateConflictError, handle_event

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
        return blob.download_as_text(encoding="utf-8")
    except exceptions.NotFound:
        return None


def _read_state(bucket_name: str, object_name: str) -> tuple[str | None, int]:
    blob = _get_storage_client().bucket(bucket_name).blob(object_name)
    try:
        blob.reload()
        generation = int(blob.generation or 0)
        text = blob.download_as_text(
            encoding="utf-8", if_generation_match=generation
        )
        return text, generation
    except exceptions.NotFound:
        return None, 0


def _write_state(
    bucket_name: str,
    object_name: str,
    content: str,
    if_generation_match: int,
) -> None:
    blob = _get_storage_client().bucket(bucket_name).blob(object_name)
    try:
        blob.upload_from_string(
            content,
            content_type="application/json",
            if_generation_match=if_generation_match,
        )
    except exceptions.PreconditionFailed as exc:
        raise StateConflictError("sent.json generation mismatch") from exc


def _is_billing_enabled(project_id: str) -> bool:
    info = _get_billing_client().get_project_billing_info(
        name=f"projects/{project_id}"
    )
    return bool(info.billing_enabled)


def _disable_billing(project_id: str) -> None:
    project_billing_info = billing_v1.ProjectBillingInfo(
        billing_account_name=""
    )
    _get_billing_client().update_project_billing_info(
        name=f"projects/{project_id}",
        project_billing_info=project_billing_info,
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
        is_billing_enabled=_is_billing_enabled,
        disable_billing=_disable_billing,
    )
    if result.failed_projects:
        raise RuntimeError(
            "Failed to disable billing for projects: "
            + ", ".join(result.failed_projects)
        )
