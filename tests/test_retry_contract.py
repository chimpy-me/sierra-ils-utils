"""The retry knobs are resolved with `x or default`, which cannot tell "not
supplied" from a caller-supplied zero.

Two consequences, both silent:
  * `max_retries=0` makes the attempt loop run zero times, so `request()`
    falls off the end and returns None -- while its annotation promises a
    Response.
  * a per-call `retries=0` is falsy, so it is replaced by max_retries; asking
    for no retries gets you three.

A non-positive attempt count has no sane meaning, so it should be rejected
loudly rather than reinterpreted or allowed to return None.
"""

from __future__ import annotations

import mockx
import pytest
from httpx2 import Response

from sierra_ils_utils import SierraRESTClient

BASE_URL = "https://catalog.library.org/iii/sierra-api/v6/"
TOKEN_URL = f"{BASE_URL}token"
ENDPOINT = "info/token"
ENDPOINT_URL = f"{BASE_URL}{ENDPOINT}"


def _mock_happy_path():
    mockx.post(TOKEN_URL).mock(
        return_value=Response(200, json={"access_token": "TOK", "expires_in": 3600})
    )
    return mockx.get(ENDPOINT_URL).mock(return_value=Response(200, json={"ok": 1}))


def _client(**kwargs) -> SierraRESTClient:
    return SierraRESTClient(
        base_url=BASE_URL, client_id="client_id", client_secret="client_secret", **kwargs
    )


# -- (1) never return None -------------------------------------------------


def test_max_retries_below_one_is_rejected_at_construction():
    with pytest.raises(ValueError, match="max_retries"):
        _client(max_retries=0)


def test_request_never_returns_none():
    """Whatever the knobs say, a returning call returns a Response."""
    with mockx.mock:
        _mock_happy_path()
        client = _client(max_retries=1)
        response = client.request("GET", ENDPOINT)
        assert isinstance(response, Response), f"got {response!r}"
        assert response.status_code == 200
        client.close()


@pytest.mark.asyncio
async def test_async_request_never_returns_none():
    with mockx.mock:
        _mock_happy_path()
        client = _client(max_retries=1)
        response = await client.async_request("GET", ENDPOINT)
        assert isinstance(response, Response), f"got {response!r}"
        client.close()


# -- (2) zero must not be swallowed ----------------------------------------


def test_per_call_retries_of_zero_is_rejected_not_silently_replaced():
    """Today `retries=0` is falsy and quietly becomes max_retries."""
    with mockx.mock:
        _mock_happy_path()
        client = _client()
        with pytest.raises(ValueError, match="retries"):
            client.request("GET", ENDPOINT, retries=0)
        client.close()


def test_per_call_retries_of_one_makes_exactly_one_attempt():
    """A 5xx with retries=1 must not be retried up to max_retries."""
    with mockx.mock:
        mockx.post(TOKEN_URL).mock(
            return_value=Response(200, json={"access_token": "TOK", "expires_in": 3600})
        )
        route = mockx.get(ENDPOINT_URL).mock(return_value=Response(503))

        client = _client(max_retries=5, backoff_factor=0.0)
        response = client.request("GET", ENDPOINT, retries=1)

        assert response.status_code == 503
        assert route.call_count == 1, (
            f"retries=1 made {route.call_count} attempts; max_retries leaked in"
        )
        client.close()


def test_per_call_backoff_factor_of_zero_is_honoured_not_replaced(monkeypatch):
    """`backoff_factor=0` means 'do not sleep', not 'use the default'.

    Only the per-call knob is affected: a constructor-level 0.0 survives
    `None or 0.0`, but a per-call 0.0 is falsy and gets replaced.
    """
    slept: list[float] = []
    monkeypatch.setattr(
        "sierra_ils_utils.sierra_rest_client.time.sleep", lambda s: slept.append(s)
    )

    with mockx.mock:
        mockx.post(TOKEN_URL).mock(
            return_value=Response(200, json={"access_token": "TOK", "expires_in": 3600})
        )
        mockx.get(ENDPOINT_URL).mock(return_value=Response(503))

        client = _client(max_retries=3, backoff_factor=10.0)
        client.request("GET", ENDPOINT, backoff_factor=0.0)

        assert slept and all(s == 0.0 for s in slept), (
            f"per-call backoff_factor=0.0 was replaced by the default; slept {slept}"
        )
        client.close()


@pytest.mark.asyncio
async def test_async_per_call_retries_of_zero_is_rejected():
    with mockx.mock:
        _mock_happy_path()
        client = _client()
        with pytest.raises(ValueError, match="retries"):
            await client.async_request("GET", ENDPOINT, retries=0)
        await client.aclose()
