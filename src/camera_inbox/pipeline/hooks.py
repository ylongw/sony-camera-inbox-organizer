from __future__ import annotations

import json
import logging
import os
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

from ..config import AppConfig
from ..state import utc_now


LOG = logging.getLogger(__name__)


def run_after_publish_hook(
    config: AppConfig,
    job_kind: str,
    source: Path,
    destination: Path,
    outputs: list[str],
) -> str | None:
    if not config.hooks.after_publish:
        return None
    environment = os.environ.copy()
    environment.update(
        {
            "CAMERA_INBOX_SOURCE": str(source),
            "CAMERA_INBOX_JOB_KIND": job_kind,
            "CAMERA_INBOX_OUTPUT_DIRECTORY": str(destination),
            "CAMERA_INBOX_OUTPUTS_JSON": json.dumps(outputs),
        }
    )
    try:
        result = subprocess.run(
            config.hooks.after_publish,
            capture_output=True,
            text=True,
            timeout=config.hooks.timeout_seconds,
            check=False,
            env=environment,
        )
    except Exception as error:
        LOG.exception("after-publish hook failed to start")
        return f"Published successfully; hook failed: {error}"
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
        return f"Published successfully; hook failed: {detail}"
    return None


def notify_failure(
    config: AppConfig,
    *,
    source: Path,
    size_bytes: int,
    failure_kind: str,
    error: str,
    job_id: int | None = None,
) -> None:
    """Trigger optional on_failure command hook and/or JSON webhook alert."""
    payload = {
        "event": "camera_inbox.job_failed",
        "timestamp": utc_now(),
        "job_id": job_id,
        "filename": source.name,
        "source_path": str(source),
        "size_bytes": size_bytes,
        "failure_kind": failure_kind,
        "error": error,
    }

    if config.hooks.on_failure:
        environment = os.environ.copy()
        environment.update(
            {
                "CAMERA_INBOX_SOURCE": str(source),
                "CAMERA_INBOX_FAILURE_KIND": failure_kind,
                "CAMERA_INBOX_ERROR": error,
                "CAMERA_INBOX_EVENT_JSON": json.dumps(payload, ensure_ascii=False),
            }
        )
        try:
            result = subprocess.run(
                config.hooks.on_failure,
                capture_output=True,
                text=True,
                timeout=min(config.hooks.timeout_seconds, 30),
                check=False,
                env=environment,
            )
            if result.returncode != 0:
                LOG.warning(
                    "on_failure hook exited %d: %s",
                    result.returncode,
                    (result.stderr or result.stdout).strip(),
                )
        except Exception as hook_error:
            LOG.warning("on_failure hook failed to execute: %s", hook_error)

    webhook_url = config.hooks.failure_webhook_url.strip()
    if webhook_url:
        try:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            request = urllib.request.Request(
                webhook_url,
                data=data,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=10) as response:
                if response.status >= 400:
                    LOG.warning("failure webhook returned HTTP %d", response.status)
        except (urllib.error.URLError, OSError, ValueError) as web_error:
            LOG.warning("failure webhook delivery failed: %s", web_error)
