"""Which failures are worth retrying, and when replaying is safe.

The old rule caught exactly ReadTimeout and ConnectTimeout, for every method.
That is wrong in both directions:

  * A connection that was never established -- ConnectError, PoolTimeout --
    provably never reached Sierra, so it is safe to retry for any method. It
    got no retry at all.
  * A ReadTimeout means the request WAS sent and the outcome is unknown.
    Replaying it on a POST can create a second record. It was retried blindly.

The policy these tests pin:

  never delivered  (ConnectError, ConnectTimeout, PoolTimeout)
      -> retry, whatever the method
  outcome unknown  (ReadTimeout, WriteTimeout, ReadError, WriteError,
                    RemoteProtocolError) and 5xx
      -> retry only when replaying is safe

Replaying is safe when the method is idempotent (RFC 9110), or when the
caller says so explicitly -- Sierra expresses queries as POST, so
`idempotent=True` is how a read-shaped POST opts back in.
"""

from __future__ import annotations

import httpx2
import pytest
import mockx
from httpx2 import Response

from sierra_ils_utils import SierraRESTClient

BASE_URL = "https://catalog.library.org/iii/sierra-api/v6/"
TOKEN_URL = f"{BASE_URL}token"
ENDPOINT = "some/endpoint"
ENDPOINT_URL = f"{BASE_URL}{ENDPOINT}"


def _token():
    mockx.post(TOKEN_URL).mock(
        return_value=Response(200, json={"access_token": "TOK", "expires_in": 3600})
    )


def _client(**kwargs) -> SierraRESTClient:
    kwargs.setdefault("backoff_factor", 0.0)
    return SierraRESTClient(
        base_url=BASE_URL, client_id="client_id", client_secret="client_secret", **kwargs
    )


# -- never delivered: retry regardless of method ---------------------------


@pytest.mark.parametrize(
    "exc",
    [
        httpx2.ConnectError("no route to host"),
        httpx2.ConnectTimeout("connect timed out"),
        httpx2.PoolTimeout("pool exhausted"),
    ],
    ids=["ConnectError", "ConnectTimeout", "PoolTimeout"],
)
def test_undelivered_failures_are_retried_on_a_read(exc):
    with mockx.mock:
        _token()
        route = mockx.get(ENDPOINT_URL)
        route.side_effect = [exc, Response(200, json={"ok": 1})]

        client = _client()
        assert client.request("GET", ENDPOINT).status_code == 200
        assert route.call_count == 2
        client.close()


@pytest.mark.parametrize(
    "exc",
    [httpx2.ConnectError("no route to host"), httpx2.PoolTimeout("pool exhausted")],
    ids=["ConnectError", "PoolTimeout"],
)
def test_undelivered_failures_are_retried_even_on_a_write(exc):
    """Nothing reached Sierra, so replaying cannot duplicate anything."""
    with mockx.mock:
        _token()
        route = mockx.post(ENDPOINT_URL)
        route.side_effect = [exc, Response(200, json={"id": 1})]

        client = _client()
        assert client.request("POST", ENDPOINT).status_code == 200
        assert route.call_count == 2
        client.close()


# -- outcome unknown: only replay when it is safe --------------------------


def test_read_timeout_is_retried_on_an_idempotent_method():
    with mockx.mock:
        _token()
        route = mockx.get(ENDPOINT_URL)
        route.side_effect = [httpx2.ReadTimeout("timeout"), Response(200, json={"ok": 1})]

        client = _client()
        assert client.request("GET", ENDPOINT).status_code == 200
        assert route.call_count == 2
        client.close()


def test_read_timeout_is_not_replayed_on_a_write():
    """The POST may already have created a record; retrying could duplicate it."""
    with mockx.mock:
        _token()
        route = mockx.post(ENDPOINT_URL)
        route.side_effect = [
            httpx2.ReadTimeout("timeout"),
            Response(200, json={"id": "SECOND CREATE"}),
        ]

        client = _client(max_retries=3)
        with pytest.raises(httpx2.ReadTimeout):
            client.request("POST", ENDPOINT)

        assert route.call_count == 1, (
            f"the write was replayed {route.call_count} times after an ambiguous "
            "timeout"
        )
        client.close()


def test_a_write_can_opt_in_to_replay():
    """Sierra expresses queries as POST; those are reads and may be retried."""
    with mockx.mock:
        _token()
        route = mockx.post(ENDPOINT_URL)
        route.side_effect = [httpx2.ReadTimeout("timeout"), Response(200, json={"ok": 1})]

        client = _client()
        response = client.request("POST", ENDPOINT, idempotent=True)

        assert response.status_code == 200
        assert route.call_count == 2
        client.close()


# -- 5xx follows the same gate ---------------------------------------------


def test_5xx_is_retried_on_an_idempotent_method():
    with mockx.mock:
        _token()
        route = mockx.get(ENDPOINT_URL)
        route.side_effect = [Response(503), Response(200, json={"ok": 1})]

        client = _client()
        assert client.request("GET", ENDPOINT).status_code == 200
        assert route.call_count == 2
        client.close()


def test_5xx_is_not_replayed_on_a_write():
    """A 500 can land after the record was written."""
    with mockx.mock:
        _token()
        route = mockx.post(ENDPOINT_URL)
        route.side_effect = [Response(503), Response(200, json={"id": "SECOND CREATE"})]

        client = _client(max_retries=3)
        response = client.request("POST", ENDPOINT)

        assert response.status_code == 503, "the 503 should be handed back as-is"
        assert route.call_count == 1, (
            f"the write was replayed {route.call_count} times after a 5xx"
        )
        client.close()


def test_5xx_on_a_write_is_retried_when_opted_in():
    with mockx.mock:
        _token()
        route = mockx.post(ENDPOINT_URL)
        route.side_effect = [Response(503), Response(200, json={"ok": 1})]

        client = _client()
        assert client.request("POST", ENDPOINT, idempotent=True).status_code == 200
        assert route.call_count == 2
        client.close()


# -- the 401 refresh is unaffected -----------------------------------------


def test_401_refresh_still_replays_a_write():
    """A 401 is rejected at auth, before Sierra processes anything, so the
    single refresh-and-retry stays safe for any method."""
    with mockx.mock:
        _token()
        route = mockx.post(ENDPOINT_URL)
        route.side_effect = [Response(401), Response(200, json={"id": 1})]

        client = _client()
        assert client.request("POST", ENDPOINT).status_code == 200
        assert route.call_count == 2
        client.close()


# -- async parity -----------------------------------------------------------


@pytest.mark.asyncio
async def test_async_undelivered_failure_is_retried_on_a_write():
    with mockx.mock:
        _token()
        route = mockx.post(ENDPOINT_URL)
        route.side_effect = [httpx2.ConnectError("boom"), Response(200, json={"ok": 1})]

        client = _client()
        assert (await client.async_request("POST", ENDPOINT)).status_code == 200
        assert route.call_count == 2
        await client.aclose()


@pytest.mark.asyncio
async def test_async_read_timeout_is_not_replayed_on_a_write():
    with mockx.mock:
        _token()
        route = mockx.post(ENDPOINT_URL)
        route.side_effect = [httpx2.ReadTimeout("timeout"), Response(200, json={"ok": 1})]

        client = _client()
        with pytest.raises(httpx2.ReadTimeout):
            await client.async_request("POST", ENDPOINT)

        assert route.call_count == 1
        await client.aclose()


@pytest.mark.asyncio
async def test_async_5xx_is_not_replayed_on_a_write():
    with mockx.mock:
        _token()
        route = mockx.post(ENDPOINT_URL)
        route.side_effect = [Response(503), Response(200, json={"ok": 1})]

        client = _client()
        response = await client.async_request("POST", ENDPOINT)

        assert response.status_code == 503
        assert route.call_count == 1
        await client.aclose()
