"""Tests for immediate Script Studio GitHub Actions dispatch."""
from unittest.mock import Mock

import requests

from services import github_actions


def test_dispatch_posts_workflow_dispatch(monkeypatch):
    monkeypatch.setenv("AFRIGEN_GITHUB_TOKEN", "test-token")
    response = Mock(status_code=204)
    post = Mock(return_value=response)
    monkeypatch.setattr(github_actions.requests, "post", post)

    assert github_actions.dispatch_script_studio_queue() is True
    args, kwargs = post.call_args
    assert args[0].endswith("/afrigen-video-queue.yml/dispatches")
    assert kwargs["json"] == {"ref": "main"}
    assert kwargs["headers"]["Authorization"] == "Bearer test-token"
    assert kwargs["timeout"] == 10


def test_dispatch_without_token_keeps_queue_for_scheduled_fallback(monkeypatch):
    monkeypatch.delenv("AFRIGEN_GITHUB_TOKEN", raising=False)
    post = Mock()
    monkeypatch.setattr(github_actions.requests, "post", post)

    assert github_actions.dispatch_script_studio_queue() is False
    post.assert_not_called()


def test_dispatch_failure_is_non_fatal(monkeypatch):
    monkeypatch.setenv("AFRIGEN_GITHUB_TOKEN", "test-token")
    monkeypatch.setattr(
        github_actions.requests,
        "post",
        Mock(return_value=Mock(status_code=503)),
    )

    assert github_actions.dispatch_script_studio_queue() is False


def test_dispatch_network_error_is_non_fatal(monkeypatch):
    monkeypatch.setenv("AFRIGEN_GITHUB_TOKEN", "test-token")
    monkeypatch.setattr(
        github_actions.requests,
        "post",
        Mock(side_effect=requests.Timeout("timed out")),
    )

    assert github_actions.dispatch_script_studio_queue() is False
