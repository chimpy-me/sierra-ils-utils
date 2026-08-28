"""Sierra expresses Create List queries as POST, but they are reads.

The retry policy gates replay on method, so `{endpoint}/query` has to opt in
explicitly -- otherwise tightening the policy silently strips harvest
resilience from the library's own helper, which is exactly what happened when
the policy first landed: the whole suite stayed green while a 5xx mid-harvest
went from "retried" to "raised".
"""

from __future__ import annotations

import httpx2
import pytest
import mockx
from httpx2 import Response

from sierra_ils_utils import SierraRESTClient
from sierra_ils_utils.utils import v6_create_list_query

BASE_URL = "https://catalog.library.org/iii/sierra-api/"
TOKEN_URL = f"{BASE_URL}token"
QUERY_URL = f"{BASE_URL}items/query"
RECORD_URL = f"{BASE_URL}items/1"


def _client() -> SierraRESTClient:
    return SierraRESTClient(
        base_url=BASE_URL,
        client_id="client_id",
        client_secret="client_secret",
        backoff_factor=0.0,
    )


def _token_and_record():
    mockx.post(TOKEN_URL).mock(
        return_value=Response(200, json={"access_token": "TOK", "expires_in": 3600})
    )
    mockx.get(RECORD_URL).mock(return_value=Response(200, json={"id": 1}))


@pytest.mark.asyncio
async def test_query_post_retries_a_5xx():
    with mockx.mock:
        _token_and_record()
        query_route = mockx.post(QUERY_URL)
        query_route.side_effect = [
            Response(503),
            Response(200, json={"total": 1, "entries": [{"link": RECORD_URL}]}),
            Response(200, json={"total": 0, "entries": []}),
        ]

        records = await v6_create_list_query(_client(), "items", {"queries": []})

        assert records == [{"id": 1}]
        assert query_route.call_count >= 2, (
            "the 503 was not retried; the query POST is a read and must opt in "
            "to replay"
        )


@pytest.mark.asyncio
async def test_query_post_retries_a_read_timeout():
    with mockx.mock:
        _token_and_record()
        query_route = mockx.post(QUERY_URL)
        query_route.side_effect = [
            httpx2.ReadTimeout("timeout"),
            Response(200, json={"total": 1, "entries": [{"link": RECORD_URL}]}),
            Response(200, json={"total": 0, "entries": []}),
        ]

        records = await v6_create_list_query(_client(), "items", {"queries": []})

        assert records == [{"id": 1}]
        assert query_route.call_count >= 2
