"""The client's `*args` passthroughs are dead: httpx (and httpx 0.28 before
it) makes everything after `method`/`url` keyword-only, so any positional
argument forwarded through them raises deep inside httpx -- after side effects
have already happened.

These tests pin the contract: an unexpected positional is rejected by
sierra-ils-utils itself, at call time, before any network work.
"""

from __future__ import annotations

import inspect

import mockx
import pytest
from httpx2 import Response

from sierra_ils_utils import SierraRESTClient
from sierra_ils_utils.sierra_rest_client import SierraRESTClient as _Cls

BASE_URL = "https://catalog.library.org/iii/sierra-api/v6/"
TOKEN_URL = f"{BASE_URL}token"


def _client() -> SierraRESTClient:
    return SierraRESTClient(
        base_url=BASE_URL,
        client_id="client_id",
        client_secret="client_secret",
    )


def test_init_rejects_an_unexpected_positional_argument():
    """The TypeError should name sierra-ils-utils, not httpx's Client."""
    with pytest.raises(TypeError) as excinfo:
        SierraRESTClient(
            BASE_URL, "client_id", "client_secret", 3, 1.0, 30.0, None, None, "EXTRA"
        )

    # Before the fix this read "Client.__init__() takes 1 positional argument
    # but 2 ...", i.e. raised from inside httpx with a count that made no
    # sense at this call site.
    message = str(excinfo.value)
    assert message.startswith("SierraRESTClient.__init__("), (
        f"error surfaced from httpx rather than the wrapper: {message}"
    )


def test_request_rejects_an_unexpected_positional_before_fetching_a_token():
    """A bad call must not burn a token fetch on its way to failing."""
    with mockx.mock:
        token_route = mockx.post(TOKEN_URL).mock(
            return_value=Response(200, json={"access_token": "TOK", "expires_in": 3600})
        )
        client = _client()

        with pytest.raises(TypeError):
            client.request("GET", "info/token", "EXTRA")

        assert token_route.call_count == 0, (
            "the request failed only after authenticating; the positional "
            "should have been rejected at call time"
        )
        client.close()


@pytest.mark.asyncio
async def test_async_request_rejects_an_unexpected_positional_before_fetching_a_token():
    with mockx.mock:
        token_route = mockx.post(TOKEN_URL).mock(
            return_value=Response(200, json={"access_token": "TOK", "expires_in": 3600})
        )
        client = _client()

        with pytest.raises(TypeError):
            await client.async_request("GET", "info/token", "EXTRA")

        assert token_route.call_count == 0
        await client.aclose()


@pytest.mark.parametrize("name", ["__init__", "request", "async_request"])
def test_no_dead_var_positional_passthrough(name):
    """Guard: nothing may re-introduce a `*args` httpx can never accept."""
    params = inspect.signature(getattr(_Cls, name)).parameters.values()
    var_positional = [p.name for p in params if p.kind is p.VAR_POSITIONAL]
    assert not var_positional, (
        f"SierraRESTClient.{name} still forwards {var_positional} positionally, "
        "but httpx is keyword-only past method/url"
    )


@pytest.mark.parametrize("name", ["request", "async_request"])
def test_retry_knobs_stay_keyword_only(name):
    """Removing `*args` must not silently demote these to positional."""
    params = inspect.signature(getattr(_Cls, name)).parameters
    for knob in ("retries", "backoff_factor"):
        assert params[knob].kind is params[knob].KEYWORD_ONLY, (
            f"{name}({knob}=...) became positional; "
            f"request('GET', url, 5) would now silently set {knob}"
        )
