from __future__ import annotations

import logging
import os
import shlex
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from .. import __version__
from ..config import AppConfig, ConfigStore
from ..pipeline.worker import Worker, runtime_path_errors
from ..state import StateStore


LOG = logging.getLogger(__name__)
PACKAGE_ROOT = Path(__file__).resolve().parent.parent


class HealthAccessLogFilter(logging.Filter):
    """Suppress noisy 200 OK /health poll entries from uvicorn.access logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        return not ('"GET /health ' in message and " 200" in message)


def _checked(form, name: str, default: bool = False) -> bool:
    if name not in form:
        return default
    return form.get(name) in {"on", "true", "1", "yes"}


def _form_str(form, name: str, fallback: str) -> str:
    val = form.get(name)
    if val is None or str(val).strip() == "":
        return fallback
    return str(val).strip()


def _form_config(form, current: AppConfig) -> AppConfig:
    is_v2_form = form.get("settings_v2") == "1"
    hook = shlex.split(str(form.get("hook_command", "")))
    on_failure_raw = form.get("on_failure_command")
    on_failure = (
        shlex.split(str(on_failure_raw))
        if on_failure_raw is not None
        else list(current.hooks.on_failure)
    )
    webhook_raw = form.get("failure_webhook_url")
    webhook_url = (
        str(webhook_raw).strip()
        if webhook_raw is not None
        else current.hooks.failure_webhook_url
    )
    quarantine_raw = form.get("quarantine_path")
    quarantine_val = (
        Path(str(quarantine_raw).strip())
        if quarantine_raw is not None and str(quarantine_raw).strip()
        else (None if quarantine_raw is not None else current.paths.quarantine)
    )

    return AppConfig.model_validate(
        {
            "schema_version": 1,
            "paths": {
                "input": _form_str(form, "input_path", str(current.paths.input)),
                "output": _form_str(form, "output_path", str(current.paths.output)),
                "staging": _form_str(form, "staging_path", str(current.paths.staging)),
                "retention": _form_str(form, "retention_path", str(current.paths.retention)),
                "duplicates": _form_str(form, "duplicates_path", str(current.paths.duplicates)),
                "quarantine": quarantine_val,
            },
            "automation": {
                "enabled": _checked(form, "automatic_enabled"),
                "recursive": _checked(form, "recursive"),
                "poll_seconds": _form_str(form, "poll_seconds", str(current.automation.poll_seconds)),
                "stable_cycles": _form_str(form, "stable_cycles", str(current.automation.stable_cycles)),
                "minimum_age_seconds": _form_str(
                    form, "minimum_age_seconds", str(current.automation.minimum_age_seconds)
                ),
                "use_inotify": _checked(
                    form, "use_inotify", default=False if is_v2_form else current.automation.use_inotify
                ),
                "max_workers": _form_str(form, "max_workers", str(current.automation.max_workers)),
                "incomplete_timeout_seconds": _form_str(
                    form,
                    "incomplete_timeout_seconds",
                    str(current.automation.incomplete_timeout_seconds),
                ),
                "min_free_gb": _form_str(form, "min_free_gb", str(current.automation.min_free_gb)),
            },
            "organization": {
                "organize_regular_media": _checked(form, "organize_regular_media"),
                "sort_by_capture_date": _checked(form, "sort_by_capture_date"),
                "date_pattern": _form_str(form, "date_pattern", current.organization.date_pattern),
            },
            "live_photo": {
                "enabled": _checked(form, "live_photo_enabled"),
                "duration_seconds": _form_str(
                    form, "duration_seconds", str(current.live_photo.duration_seconds)
                ),
                "height": _form_str(form, "height", str(current.live_photo.height)),
                "fps": _form_str(form, "fps", str(current.live_photo.fps)),
                "crf": _form_str(form, "crf", str(current.live_photo.crf)),
                "preset": _form_str(form, "preset", current.live_photo.preset),
                "video_threads": _form_str(
                    form, "video_threads", str(current.live_photo.video_threads)
                ),
                "audio_bitrate": _form_str(form, "audio_bitrate", current.live_photo.audio_bitrate),
                "hwaccel": _form_str(form, "hwaccel", current.live_photo.hwaccel),
                "vaapi_device": _form_str(form, "vaapi_device", current.live_photo.vaapi_device),
                "max_parallel_marks": _form_str(
                    form, "max_parallel_marks", str(current.live_photo.max_parallel_marks)
                ),
                "strict_decode_verify": _checked(
                    form,
                    "strict_decode_verify",
                    default=False if is_v2_form else current.live_photo.strict_decode_verify,
                ),
            },
            "originals": {
                "action": _form_str(form, "original_action", current.originals.action),
                "retention_days": _form_str(
                    form, "retention_days", str(current.originals.retention_days)
                ),
            },
            "hooks": {
                "after_publish": hook,
                "on_failure": on_failure,
                "failure_webhook_url": webhook_url,
                "timeout_seconds": _form_str(
                    form, "hook_timeout_seconds", str(current.hooks.timeout_seconds)
                ),
            },
        }
    )


def create_app(
    config_path: Path | None = None,
    state_path: Path | None = None,
    *,
    start_worker: bool = True,
) -> FastAPI:
    config_path = config_path or Path(os.environ.get("CONFIG_PATH", "/config/config.yaml"))
    state_path = state_path or Path(os.environ.get("STATE_PATH", "/config/state.sqlite"))
    config_store = ConfigStore(config_path)
    config_store.ensure()
    state_store = StateStore(state_path)
    worker = Worker(config_store, state_store)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if start_worker:
            worker.start()
        yield
        if start_worker:
            worker.stop()
        state_store.close()

    app = FastAPI(title="Sony Camera Inbox Organizer", version=__version__, lifespan=lifespan)
    app.state.config_store = config_store
    app.state.state_store = state_store
    app.state.worker = worker
    templates = Jinja2Templates(directory=PACKAGE_ROOT / "templates")
    app.mount("/static", StaticFiles(directory=PACKAGE_ROOT / "static"), name="static")

    def template_context(request: Request, **values):
        return {
            "request": request,
            "version": __version__,
            "config": config_store.load(),
            "worker": worker.status(),
            "metrics": state_store.summary_metrics(),
            **values,
        }

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
        return templates.TemplateResponse(
            request=request,
            name="dashboard.html",
            context=template_context(request, jobs=state_store.latest(50)),
        )

    @app.get("/settings", response_class=HTMLResponse)
    async def settings(request: Request):
        config = config_store.load()
        return templates.TemplateResponse(
            request=request,
            name="settings.html",
            context=template_context(
                request,
                form_config=config,
                path_errors=runtime_path_errors(config),
                error=None,
            ),
        )

    @app.post("/settings", response_class=HTMLResponse)
    async def save_settings(request: Request):
        form = await request.form()
        current = config_store.load()
        try:
            config = _form_config(form, current)
            config_store.save(config)
            worker.wake()
        except (ValidationError, ValueError) as error:
            return templates.TemplateResponse(
                request=request,
                name="settings.html",
                status_code=422,
                context=template_context(
                    request,
                    form_config=current,
                    path_errors=runtime_path_errors(current),
                    error=str(error),
                ),
            )
        return RedirectResponse("/settings?saved=1", status_code=303)

    @app.get("/yaml", response_class=HTMLResponse)
    async def yaml_editor(request: Request):
        return templates.TemplateResponse(
            request=request,
            name="yaml.html",
            context=template_context(request, yaml_text=config_store.read_raw(), error=None),
        )

    @app.post("/yaml", response_class=HTMLResponse)
    async def save_yaml(request: Request):
        form = await request.form()
        yaml_text = str(form.get("yaml_text", ""))
        try:
            config_store.save_raw(yaml_text)
            worker.wake()
        except Exception as error:
            return templates.TemplateResponse(
                request=request,
                name="yaml.html",
                status_code=422,
                context=template_context(request, yaml_text=yaml_text, error=str(error)),
            )
        return RedirectResponse("/yaml?saved=1", status_code=303)

    @app.get("/api/status")
    async def api_status():
        config = config_store.load()
        return {
            **worker.status(),
            "version": __version__,
            "automatic_enabled": config.automation.enabled,
            "config_path": str(config_path),
            "path_errors": runtime_path_errors(config),
            "metrics": state_store.summary_metrics(),
        }

    @app.get("/api/metrics")
    async def api_metrics():
        status = worker.status()
        return {
            "version": __version__,
            "hwaccel": status.get("hwaccel"),
            "inotify_active": status.get("inotify_active"),
            "disk_free_gb": status.get("disk_free_gb"),
            "inbox_stuck_count": status.get("inbox_stuck_count"),
            "inbox_waiting_count": status.get("inbox_waiting_count"),
            "jobs": state_store.summary_metrics(),
        }

    @app.get("/api/jobs")
    async def api_jobs(
        status: str = Query(default="all"),
        live_only: bool = Query(default=False),
        limit: int = Query(default=50, ge=1, le=500),
    ):
        return {"jobs": state_store.latest(limit, status=status, live_only=live_only)}

    @app.post("/api/scan", status_code=202)
    async def api_scan():
        worker.request_scan()
        return {"accepted": True}

    @app.post("/api/jobs/retry-failed", status_code=202)
    async def api_retry_failed():
        queued = worker.request_retry_failed()
        return {"accepted": True, "queued": queued}

    @app.post("/api/jobs/{job_id}/retry", status_code=202)
    async def api_retry(job_id: int):
        job = state_store.get(job_id)
        if job is None:
            return JSONResponse({"error": "job not found"}, status_code=404)
        if job["status"] != "failed":
            return JSONResponse({"error": "only failed jobs can be retried"}, status_code=409)
        worker.request_retry_job(job_id)
        return {"accepted": True, "job_id": job_id}

    @app.post("/api/inbox/quarantine/{job_id}")
    async def api_quarantine(job_id: int):
        try:
            target = worker.quarantine_job(job_id)
        except KeyError:
            return JSONResponse({"error": "job not found"}, status_code=404)
        except FileNotFoundError as error:
            return JSONResponse({"error": str(error)}, status_code=404)
        except ValueError as error:
            return JSONResponse({"error": str(error)}, status_code=400)
        return {"quarantined": True, "job_id": job_id, "path": str(target)}

    @app.get("/health")
    async def health():
        status = worker.status()
        healthy = status["state"] != "error"
        degraded = int(status.get("inbox_stuck_count") or 0) > 0 or bool(status.get("disk_low"))
        return JSONResponse(
            {
                "status": "ok" if healthy else "error",
                "degraded": degraded,
                "inbox_stuck_count": status.get("inbox_stuck_count", 0),
                "worker": status,
            },
            status_code=200 if healthy else 503,
        )

    return app
