import random
import time
from collections.abc import Callable

import httpx

# 429 covers Shopify's rate limit and NetSuite's concurrency limit
# (NetSuite returns 429 with error code CONCURRENCY_LIMIT_EXCEEDED when the
# account's concurrent request slots are all in use).
RETRY_STATUSES = {408, 429, 502, 503, 504}
MAX_ATTEMPTS = 6
BASE_DELAY = 1.0
MAX_DELAY = 60.0


class ApiError(Exception):
    def __init__(self, method: str, url: str, status: int, body: str):
        self.status = status
        super().__init__(f"{method} {url} failed with HTTP {status}: {body[:500]}")


def backoff_delay(attempt: int) -> float:
    """Exponential backoff with jitter: half fixed, half random, capped."""
    delay = min(MAX_DELAY, BASE_DELAY * 2 ** (attempt - 1))
    return delay / 2 + random.uniform(0, delay / 2)


def retry_after_seconds(response: httpx.Response) -> float | None:
    # Shopify sometimes sends fractional seconds ("2.0"). HTTP-date values are
    # not handled; we fall back to normal backoff for those.
    value = response.headers.get("Retry-After")
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


def request_with_retry(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    sleep: Callable[[float], None] = time.sleep,
    max_attempts: int = MAX_ATTEMPTS,
    **kwargs,
) -> httpx.Response:
    """Send a request, retrying throttling, gateway errors and network failures.

    Each attempt goes through client.request again, so any httpx.Auth on the
    client (the NetSuite OAuth signer) produces a fresh nonce and timestamp.
    """
    for attempt in range(1, max_attempts + 1):
        last = attempt == max_attempts
        try:
            response = client.request(method, url, **kwargs)
        except httpx.TransportError:
            if last:
                raise
            sleep(backoff_delay(attempt))
            continue

        if response.is_success:
            return response
        if response.status_code not in RETRY_STATUSES or last:
            raise ApiError(method, str(response.request.url), response.status_code, response.text)

        wait = retry_after_seconds(response)
        sleep(backoff_delay(attempt) if wait is None else wait)

    raise AssertionError("unreachable")
