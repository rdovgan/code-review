import json
import logging
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import asdict

import redis.asyncio as aioredis
import structlog
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse

from app.adapters.factory import get_adapter
from app.config.project_config import central_review_mode
from app.config.settings import get_settings
from app.metrics import Metrics
from app.workers.celery_app import (process_review, review_lock_key, REVIEW_LOCK_TTL_SECONDS,
                                    _AGENTIC_EXTRA_SECONDS, _BASE_SOFT_TIME_LIMIT, _BASE_TIME_LIMIT,
                                    _EXTRA_SECONDS_PER_FILE, _MAX_FILE_COUNT_FOR_LIMITS)

structlog.configure(
    processors=[
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.stdlib.add_log_level,
        structlog.processors.JSONRenderer(),
    ]
)
logger = structlog.get_logger()

# httpx logs every request URL at INFO. Some URLs are secrets (the Mattermost webhook URL is
# its own credential), so request lines stay out of the logs.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

settings = get_settings()
metrics = Metrics(settings.REDIS_URL, ai_daily_token_budget=settings.AI_DAILY_TOKEN_BUDGET)


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        r = aioredis.from_url(settings.REDIS_URL)
        await r.ping()
        await r.aclose()
        logger.info("redis_connected")  # REDIS_URL carries the password — never log it
    except Exception as exc:
        logger.warning("redis_unavailable", error=str(exc))
    yield


app = FastAPI(title="Code Review Bot", lifespan=lifespan)


@app.middleware("http")
async def log_requests(request: Request, call_next):
    request_id = request.headers.get("x-request-id", str(uuid.uuid4()))
    start = time.time()
    response: Response = await call_next(request)
    duration_ms = round((time.time() - start) * 1000)
    logger.info(
        "http_request",
        method=request.method,
        path=request.url.path,
        status=response.status_code,
        duration_ms=duration_ms,
        request_id=request_id,
    )
    response.headers["x-request-id"] = request_id
    return response


@app.get("/metrics", response_class=PlainTextResponse)
async def prometheus_metrics():
    return PlainTextResponse(metrics.prometheus_text(), media_type="text/plain; version=0.0.4")


@app.get("/health")
async def health():
    redis_status = "error"
    try:
        r = aioredis.from_url(settings.REDIS_URL)
        await r.ping()
        await r.aclose()
        redis_status = "ok"
    except Exception:
        pass
    return {"status": "ok", "redis": redis_status}


def _extract_repo_info(payload: dict, platform: str) -> tuple[str, str]:
    """Return (workspace, repo_slug) from a webhook payload."""
    if platform == "bitbucket":
        full_name = (
            payload.get("pullrequest", {})
            .get("destination", {})
            .get("repository", {})
            .get("full_name", "")
        )
    elif platform == "github":
        full_name = payload.get("repository", {}).get("full_name", "")
    elif platform == "gitlab":
        full_name = payload.get("project", {}).get("path_with_namespace", "")
    else:
        return ("", "")
    parts = full_name.split("/", 1)
    return (parts[0], parts[1]) if len(parts) == 2 else ("", "")


def _ignored(platform: str, reason: str, repo: str = "", event: str = "") -> JSONResponse:
    """Log and count a webhook that is accepted but not reviewed."""
    logger.info("webhook_ignored", platform=platform, reason=reason, repo=repo, webhook_event=event)
    metrics.inc_webhook("ignored")
    return JSONResponse(status_code=200, content={"status": "ignored", "reason": reason})


async def _queue_review(pr_context, platform: str, adapter) -> JSONResponse:
    """Deduplicate and queue a review task with dynamic time limits."""
    dedup_key = review_lock_key(pr_context.repo_full_name, pr_context.pr_id)
    try:
        r = aioredis.from_url(settings.REDIS_URL)
        # Collapses webhook bursts; the worker releases it as soon as the review ends
        acquired = await r.set(dedup_key, "1", nx=True, ex=REVIEW_LOCK_TTL_SECONDS)
        await r.aclose()
    except Exception as exc:
        logger.warning("redis_lock_failed", error=str(exc))
        metrics.inc_webhook("error")
        return JSONResponse(status_code=503, content={"error": "redis_unavailable"})
    if not acquired:
        logger.info("webhook_ignored", platform=platform, reason="already_queued",
                    repo=pr_context.repo_full_name, pr=pr_context.pr_id)
        metrics.inc_webhook("already_queued")
        return JSONResponse(status_code=200, content={"status": "already_queued"})

    if not pr_context.changed_files:
        # Webhook payloads don't include changed files — fetch them so the
        # time limits reflect the real PR size instead of the conservative
        # default. Best-effort: a failure here must not break the webhook.
        try:
            pr_context.changed_files = adapter.get_changed_files(pr_context)
        except Exception as exc:
            logger.warning("changed_files_fetch_failed", repo=pr_context.repo_full_name,
                           pr=pr_context.pr_id, error=str(exc))
            pr_context.changed_files = []

    # enqueued_at: the worker logs the queue wait (input for the worker concurrency)
    task_payload = {"platform": platform, "diff": "", **asdict(pr_context), "enqueued_at": time.time()}
    # Scale time limits by number of changed files (capped, falls back to 10)
    file_count = min(len(pr_context.changed_files) or 10, _MAX_FILE_COUNT_FOR_LIMITS)
    soft_limit = _BASE_SOFT_TIME_LIMIT + file_count * _EXTRA_SECONDS_PER_FILE
    hard_limit = _BASE_TIME_LIMIT + file_count * _EXTRA_SECONDS_PER_FILE
    if central_review_mode(pr_context.repo_full_name) == "agentic":
        # Time for the agent on top; the regular budget stays for the diff-review fallback
        soft_limit += _AGENTIC_EXTRA_SECONDS
        hard_limit += _AGENTIC_EXTRA_SECONDS
    task = process_review.apply_async(
        args=[task_payload],
        soft_time_limit=soft_limit,
        time_limit=hard_limit,
    )
    metrics.inc_webhook("queued")
    return JSONResponse(status_code=202, content={"status": "queued", "task_id": task.id})


@app.post("/webhook/bitbucket")
async def webhook_bitbucket(request: Request):
    body = await request.body()

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return JSONResponse(status_code=400, content={"error": "Invalid JSON"})

    workspace, repo_slug = _extract_repo_info(payload, "bitbucket")
    if not workspace or not repo_slug:
        return _ignored("bitbucket", "no_repository")

    try:
        adapter = get_adapter("bitbucket", workspace, repo_slug, settings)
    except ValueError as exc:
        logger.warning("no_credentials", workspace=workspace, repo=repo_slug, error=str(exc))
        return JSONResponse(status_code=400, content={"error": str(exc)})

    if not adapter.validate_webhook(body, dict(request.headers)):
        metrics.inc_webhook("auth_failed")
        return JSONResponse(status_code=401, content={"error": "Invalid signature"})

    event_key = request.headers.get("x-event-key", "")
    repo = f"{workspace}/{repo_slug}"
    if event_key and event_key not in ("pullrequest:created", "pullrequest:updated", "pullrequest:comment_created"):
        return _ignored("bitbucket", "event_not_reviewable", repo, event_key)

    pr_context = adapter.parse_webhook(payload)
    if pr_context is None:
        return _ignored("bitbucket", "skipped_by_adapter", repo, event_key)

    return await _queue_review(pr_context, "bitbucket", adapter)


@app.post("/webhook/github")
async def webhook_github(request: Request):
    body = await request.body()

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return JSONResponse(status_code=400, content={"error": "Invalid JSON"})

    workspace, repo_slug = _extract_repo_info(payload, "github")
    if not workspace or not repo_slug:
        return _ignored("github", "no_repository")

    try:
        adapter = get_adapter("github", workspace, repo_slug, settings)
    except ValueError as exc:
        logger.warning("no_credentials", workspace=workspace, repo=repo_slug, error=str(exc))
        return JSONResponse(status_code=400, content={"error": str(exc)})

    if not adapter.validate_webhook(body, dict(request.headers)):
        metrics.inc_webhook("auth_failed")
        return JSONResponse(status_code=401, content={"error": "Invalid signature"})

    event_type = request.headers.get("x-github-event", "")
    repo = f"{workspace}/{repo_slug}"
    if event_type and event_type not in ("pull_request", "issue_comment"):
        return _ignored("github", "event_not_reviewable", repo, event_type)

    pr_context = adapter.parse_webhook(payload)
    if pr_context is None:
        return _ignored("github", "skipped_by_adapter", repo, f"{event_type}:{payload.get('action', '')}")

    return await _queue_review(pr_context, "github", adapter)


@app.post("/webhook/gitlab")
async def webhook_gitlab(request: Request):
    body = await request.body()

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return JSONResponse(status_code=400, content={"error": "Invalid JSON"})

    workspace, repo_slug = _extract_repo_info(payload, "gitlab")
    if not workspace or not repo_slug:
        return _ignored("gitlab", "no_repository")

    try:
        adapter = get_adapter("gitlab", workspace, repo_slug, settings)
    except ValueError as exc:
        logger.warning("no_credentials", workspace=workspace, repo=repo_slug, error=str(exc))
        return JSONResponse(status_code=400, content={"error": str(exc)})

    if not adapter.validate_webhook(body, dict(request.headers)):
        metrics.inc_webhook("auth_failed")
        return JSONResponse(status_code=401, content={"error": "Invalid signature"})

    object_kind = payload.get("object_kind", "")
    repo = f"{workspace}/{repo_slug}"
    if object_kind and object_kind != "merge_request":
        return _ignored("gitlab", "event_not_reviewable", repo, object_kind)

    pr_context = adapter.parse_webhook(payload)
    if pr_context is None:
        action = payload.get("object_attributes", {}).get("action", "")
        return _ignored("gitlab", "skipped_by_adapter", repo, f"{object_kind}:{action}")

    return await _queue_review(pr_context, "gitlab", adapter)
