"""Tests for webhook queueing — dynamic time limits must reflect the real PR
size (bug: Bitbucket webhooks carry no changed files, so every PR got the
10-file default limits and large PRs were SIGKILLed mid-review, leaving the
build status stuck on "in progress")."""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from app.models import PRContext
from app.workers.celery_app import (
    _BASE_SOFT_TIME_LIMIT,
    _BASE_TIME_LIMIT,
    _EXTRA_SECONDS_PER_FILE,
    _MAX_FILE_COUNT_FOR_LIMITS,
)


def _make_pr_context(**kwargs) -> PRContext:
    defaults = dict(
        platform="bitbucket",
        repo_full_name="workspace/repo",
        pr_id=1,
        base_sha="base",
        head_sha="head",
        author="dev",
        title="Test PR",
        language="js",
        diff="",
        changed_files=[],
    )
    defaults.update(kwargs)
    return PRContext(**defaults)


def _run_queue_review(pr_context, adapter):
    from app.main import _queue_review

    mock_redis = MagicMock()
    mock_redis.set = AsyncMock(return_value=True)
    mock_redis.aclose = AsyncMock()

    with patch("app.main.aioredis.from_url", return_value=mock_redis), \
         patch("app.main.process_review.apply_async") as mock_apply:
        mock_apply.return_value.id = "task-123"
        response = asyncio.run(_queue_review(pr_context, "bitbucket", adapter))

    return response, mock_apply


def test_queue_review_fetches_changed_files_and_scales_limits():
    """39-file PR (wizard-ui #3565 case): limits scale with the real file count."""
    adapter = MagicMock()
    adapter.get_changed_files.return_value = [f"src/File{i}.tsx" for i in range(39)]
    ctx = _make_pr_context()

    response, mock_apply = _run_queue_review(ctx, adapter)

    adapter.get_changed_files.assert_called_once()
    kwargs = mock_apply.call_args.kwargs
    assert kwargs["soft_time_limit"] == _BASE_SOFT_TIME_LIMIT + 39 * _EXTRA_SECONDS_PER_FILE
    assert kwargs["time_limit"] == _BASE_TIME_LIMIT + 39 * _EXTRA_SECONDS_PER_FILE
    # Fetched files are passed to the task so the worker skips a second call
    assert len(mock_apply.call_args.kwargs["args"][0]["changed_files"]) == 39
    assert response.status_code == 202


def test_queue_review_falls_back_to_default_on_fetch_failure():
    """Diffstat fetch failure must not break the webhook — conservative default."""
    adapter = MagicMock()
    adapter.get_changed_files.side_effect = RuntimeError("bitbucket down")
    ctx = _make_pr_context()

    response, mock_apply = _run_queue_review(ctx, adapter)

    kwargs = mock_apply.call_args.kwargs
    assert kwargs["soft_time_limit"] == _BASE_SOFT_TIME_LIMIT + 10 * _EXTRA_SECONDS_PER_FILE
    assert response.status_code == 202


def test_queue_review_caps_file_count():
    """Extreme PRs stay under the global time-limit safety net."""
    adapter = MagicMock()
    adapter.get_changed_files.return_value = [f"f{i}" for i in range(500)]
    ctx = _make_pr_context()

    response, mock_apply = _run_queue_review(ctx, adapter)

    kwargs = mock_apply.call_args.kwargs
    assert kwargs["time_limit"] == _BASE_TIME_LIMIT + _MAX_FILE_COUNT_FOR_LIMITS * _EXTRA_SECONDS_PER_FILE
    assert response.status_code == 202


def test_queue_review_uses_existing_changed_files_without_fetch():
    """When the payload already lists files (e.g. GitHub), no extra API call."""
    adapter = MagicMock()
    ctx = _make_pr_context(changed_files=["a.java", "b.java"])

    response, mock_apply = _run_queue_review(ctx, adapter)

    adapter.get_changed_files.assert_not_called()
    kwargs = mock_apply.call_args.kwargs
    assert kwargs["soft_time_limit"] == _BASE_SOFT_TIME_LIMIT + 2 * _EXTRA_SECONDS_PER_FILE
    assert response.status_code == 202


def test_queue_review_dedup_skips_when_lock_held():
    """Second webhook for the same PR while queued is a no-op."""
    from app.main import _queue_review

    adapter = MagicMock()
    ctx = _make_pr_context()

    mock_redis = MagicMock()
    mock_redis.set = AsyncMock(return_value=False)  # lock already held
    mock_redis.aclose = AsyncMock()

    with patch("app.main.aioredis.from_url", return_value=mock_redis), \
         patch("app.main.process_review.apply_async") as mock_apply:
        response = asyncio.run(_queue_review(ctx, "bitbucket", adapter))

    mock_apply.assert_not_called()
    assert response.status_code == 200


def test_queue_review_lock_expires_after_five_minutes():
    adapter = MagicMock()
    ctx = _make_pr_context(changed_files=["a.java"])

    from app.main import _queue_review

    mock_redis = MagicMock()
    mock_redis.set = AsyncMock(return_value=True)
    mock_redis.aclose = AsyncMock()
    with patch("app.main.aioredis.from_url", return_value=mock_redis), \
         patch("app.main.process_review.apply_async") as mock_apply:
        mock_apply.return_value.id = "task-1"
        asyncio.run(_queue_review(ctx, "bitbucket", adapter))

    assert mock_redis.set.call_args.args[0] == "review_lock:workspace/repo:1"
    assert mock_redis.set.call_args.kwargs["ex"] == 300


def test_queue_review_gives_agentic_repos_extra_time():
    """The agent gets its own time on top; the regular budget stays for the diff-review fallback."""
    from app.workers.celery_app import _AGENTIC_EXTRA_SECONDS

    adapter = MagicMock()
    ctx = _make_pr_context(changed_files=["a.java", "b.java"])
    with patch("app.main.central_review_mode", return_value="agentic"):
        _, mock_apply = _run_queue_review(ctx, adapter)
    kwargs = mock_apply.call_args.kwargs
    assert kwargs["soft_time_limit"] == _BASE_SOFT_TIME_LIMIT + 2 * _EXTRA_SECONDS_PER_FILE + _AGENTIC_EXTRA_SECONDS
    assert kwargs["time_limit"] == _BASE_TIME_LIMIT + 2 * _EXTRA_SECONDS_PER_FILE + _AGENTIC_EXTRA_SECONDS


def test_queue_review_hard_limit_leaves_two_minutes_after_soft_and_stamps_enqueue_time():
    """The soft limit is a backstop: the task needs time after it to post and set the status."""
    adapter = MagicMock()
    ctx = _make_pr_context(changed_files=["a.java"])
    for mode in ("diff", "agentic"):
        with patch("app.main.central_review_mode", return_value=mode):
            _, mock_apply = _run_queue_review(ctx, adapter)
        kwargs = mock_apply.call_args.kwargs
        assert kwargs["time_limit"] - kwargs["soft_time_limit"] == 120
        assert isinstance(kwargs["args"][0]["enqueued_at"], float)


def _post_webhook(path, payload, headers, adapter):
    from fastapi.testclient import TestClient
    from structlog.testing import capture_logs

    from app.main import app

    with patch("app.main.get_adapter", return_value=adapter), \
         patch("app.main.metrics.inc_webhook") as mock_inc, \
         capture_logs() as logs:
        response = TestClient(app).post(path, json=payload, headers=headers)
    ignored = [entry for entry in logs if entry["event"] == "webhook_ignored"]
    return response, ignored, mock_inc


def test_webhook_ignored_event_is_logged_with_repo_and_event():
    adapter = MagicMock()
    adapter.validate_webhook.return_value = True
    payload = {"pullrequest": {"destination": {"repository": {"full_name": "ws/repo"}}}}

    response, ignored, mock_inc = _post_webhook(
        "/webhook/bitbucket", payload, {"x-event-key": "repo:push"}, adapter)

    assert response.json() == {"status": "ignored", "reason": "event_not_reviewable"}
    assert ignored == [{
        "event": "webhook_ignored", "log_level": "info", "platform": "bitbucket",
        "reason": "event_not_reviewable", "repo": "ws/repo", "webhook_event": "repo:push",
    }]
    mock_inc.assert_called_once_with("ignored")


def test_webhook_skipped_by_adapter_is_logged_with_action():
    adapter = MagicMock()
    adapter.validate_webhook.return_value = True
    adapter.parse_webhook.return_value = None
    payload = {"action": "closed", "repository": {"full_name": "org/repo"}, "pull_request": {}}

    response, ignored, _ = _post_webhook(
        "/webhook/github", payload, {"x-github-event": "pull_request"}, adapter)

    assert response.json()["reason"] == "skipped_by_adapter"
    assert len(ignored) == 1
    assert ignored[0]["platform"] == "github"
    assert ignored[0]["repo"] == "org/repo"
    assert ignored[0]["webhook_event"] == "pull_request:closed"


def test_webhook_without_repository_is_logged():
    response, ignored, mock_inc = _post_webhook(
        "/webhook/gitlab", {"object_kind": "push"}, {}, MagicMock())

    assert response.json() == {"status": "ignored", "reason": "no_repository"}
    assert ignored[0]["reason"] == "no_repository"
    mock_inc.assert_called_once_with("ignored")


def test_queue_review_logs_already_queued():
    from structlog.testing import capture_logs

    from app.main import _queue_review

    mock_redis = MagicMock()
    mock_redis.set = AsyncMock(return_value=False)
    mock_redis.aclose = AsyncMock()
    with patch("app.main.aioredis.from_url", return_value=mock_redis), capture_logs() as logs:
        asyncio.run(_queue_review(_make_pr_context(), "bitbucket", MagicMock()))

    ignored = [entry for entry in logs if entry["event"] == "webhook_ignored"]
    assert ignored[0]["reason"] == "already_queued"
    assert ignored[0]["repo"] == "workspace/repo"
