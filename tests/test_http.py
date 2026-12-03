import json
from pathlib import Path

import httpx
import pytest

from netsuite_shopify_sync.http import ApiError, request_with_retry

FIXTURES = Path(__file__).parent / "fixtures"


def scripted(responses):
    """Transport that returns the given responses in order and records requests."""
    seen = []

    def handler(request):
        seen.append(request)
        item = responses[len(seen) - 1]
        if isinstance(item, Exception):
            raise item
        return item

    return httpx.Client(transport=httpx.MockTransport(handler)), seen


def test_429_honors_fractional_retry_after():
    client, seen = scripted(
        [
            httpx.Response(429, headers={"Retry-After": "2.5"}),
            httpx.Response(200, json={"ok": True}),
        ]
    )
    sleeps = []
    response = request_with_retry(client, "GET", "https://x.test/a", sleep=sleeps.append)
    assert response.json() == {"ok": True}
    assert sleeps == [2.5]
    assert len(seen) == 2


def test_netsuite_concurrency_429_is_retried():
    body = json.loads((FIXTURES / "netsuite_429.json").read_text())
    client, seen = scripted([httpx.Response(429, json=body), httpx.Response(204)])
    sleeps = []
    request_with_retry(client, "POST", "https://x.test/a", sleep=sleeps.append)
    assert len(seen) == 2
    assert len(sleeps) == 1
    assert 0.5 <= sleeps[0] <= 1.0  # first backoff step, with jitter


def test_503_then_success_uses_growing_backoff():
    client, _ = scripted([httpx.Response(503), httpx.Response(503), httpx.Response(200, json={})])
    sleeps = []
    request_with_retry(client, "GET", "https://x.test/a", sleep=sleeps.append)
    assert len(sleeps) == 2
    assert 0.5 <= sleeps[0] <= 1.0
    assert 1.0 <= sleeps[1] <= 2.0


def test_connection_error_is_retried():
    client, _ = scripted([httpx.ConnectError("boom"), httpx.Response(200, json={})])
    sleeps = []
    request_with_retry(client, "GET", "https://x.test/a", sleep=sleeps.append)
    assert len(sleeps) == 1


def test_400_is_not_retried_and_error_carries_body():
    client, seen = scripted([httpx.Response(400, text="Invalid field value for entity")])
    sleeps = []
    with pytest.raises(ApiError) as exc:
        request_with_retry(client, "POST", "https://x.test/a", sleep=sleeps.append)
    assert exc.value.status == 400
    assert "HTTP 400" in str(exc.value)
    assert "Invalid field value for entity" in str(exc.value)
    assert sleeps == []
    assert len(seen) == 1


def test_gives_up_after_max_attempts():
    client, seen = scripted([httpx.Response(503)] * 6)
    sleeps = []
    with pytest.raises(ApiError) as exc:
        request_with_retry(client, "GET", "https://x.test/a", sleep=sleeps.append)
    assert exc.value.status == 503
    assert len(seen) == 6
    assert len(sleeps) == 5
