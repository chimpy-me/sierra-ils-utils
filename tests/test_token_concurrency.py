"""The client holds a threading.Lock and an asyncio.Lock whose only job is to
stop concurrent callers from each fetching their own token on a cold start.

That behaviour is load-bearing -- `v6_create_list_query` fans out concurrent
record fetches over a freshly built client -- and it is exactly the kind of
thing that regresses silently, because a stampede still returns correct
responses. It just authenticates N times.

These tests fail if the locking is removed or the double-check inside it is
dropped.
"""

from __future__ import annotations

import asyncio
import threading
import time

import respx
import pytest
from httpx import Response

from sierra_ils_utils import SierraRESTClient

BASE_URL = "https://catalog.library.org/iii/sierra-api/v6/"
TOKEN_URL = f"{BASE_URL}token"
ENDPOINT = "info/token"
ENDPOINT_URL = f"{BASE_URL}{ENDPOINT}"

CONCURRENCY = 20


TOKEN_LATENCY = 0.05

_TOKEN_BODY = {"access_token": "TOK", "expires_in": 3600}


def _routes_sync(latency: float = TOKEN_LATENCY):
    """Token endpoint answers slowly, so racing threads genuinely overlap.

    With an instant mock the first caller finishes before any other starts and
    a stampede can never be observed -- the test would pass with the locks
    deleted.
    """

    def issue_token(_request):
        time.sleep(latency)
        return Response(200, json=_TOKEN_BODY)

    token = respx.post(TOKEN_URL)
    token.side_effect = issue_token
    respx.get(ENDPOINT_URL).mock(return_value=Response(200, json={"ok": 1}))
    return token


def _routes_async(latency: float = TOKEN_LATENCY):
    """The async equivalent -- and the suspension point is the whole point.

    respx resolves a plain mock without ever awaiting, so coroutines never
    interleave and a stampede cannot happen: written against an instant mock
    these tests pass with both locks deleted. An async side_effect (respx does
    await one) restores the yield a real network call would give.
    """

    async def issue_token(_request):
        await asyncio.sleep(latency)
        return Response(200, json=_TOKEN_BODY)

    token = respx.post(TOKEN_URL)
    token.side_effect = issue_token
    respx.get(ENDPOINT_URL).mock(return_value=Response(200, json={"ok": 1}))
    return token


def _client() -> SierraRESTClient:
    return SierraRESTClient(
        base_url=BASE_URL, client_id="client_id", client_secret="client_secret"
    )


@pytest.mark.asyncio
async def test_concurrent_cold_start_fetches_one_token_async():
    with respx.mock:
        token_route = _routes_async()
        client = _client()

        responses = await asyncio.gather(
            *[client.async_request("GET", ENDPOINT) for _ in range(CONCURRENCY)]
        )

        assert all(r.status_code == 200 for r in responses)
        assert token_route.call_count == 1, (
            f"{CONCURRENCY} concurrent cold-start requests triggered "
            f"{token_route.call_count} token fetches; the async lock is not holding"
        )
        await client.aclose()


def test_concurrent_cold_start_fetches_one_token_sync():
    with respx.mock:
        token_route = _routes_sync()
        client = _client()

        results: list[int] = []
        errors: list[BaseException] = []
        barrier = threading.Barrier(CONCURRENCY)

        def worker() -> None:
            try:
                # Line every thread up so they race the cold start together.
                barrier.wait(timeout=10)
                results.append(client.request("GET", ENDPOINT).status_code)
            except BaseException as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(CONCURRENCY)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        assert not errors, f"worker threads raised: {errors[:3]}"
        assert results == [200] * CONCURRENCY
        assert token_route.call_count == 1, (
            f"{CONCURRENCY} concurrent cold-start requests triggered "
            f"{token_route.call_count} token fetches; the thread lock is not holding"
        )
        client.close()


@pytest.mark.asyncio
async def test_concurrent_expired_token_refreshes_once_async():
    """The same guard has to hold when an in-flight token goes stale."""
    with respx.mock:
        token_route = _routes_async()
        client = _client()

        await client.async_request("GET", ENDPOINT)
        assert token_route.call_count == 1

        # Expire it, then stampede the refresh.
        client.token_expiry = 0

        await asyncio.gather(
            *[client.async_request("GET", ENDPOINT) for _ in range(CONCURRENCY)]
        )

        assert token_route.call_count == 2, (
            f"expired-token refresh fetched {token_route.call_count - 1} times "
            "under concurrency; expected exactly one refresh"
        )
        await client.aclose()
