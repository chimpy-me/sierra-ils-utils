"""A minimal stand-in for respx, built on httpx2.

respx has no httpx2 support (0.23.1 still declares ``httpx>=0.25.0`` only), so
this module reimplements just the slice of its API that this test suite uses:

    with mockx.mock:
        route = mockx.post(url).mock(return_value=Response(200, json=...))
        route.side_effect = [Response(401), Response(200)]
        assert route.call_count == 2

Matching is exact on (method, absolute URL) -- the same thing respx does for
plain string patterns, which is all these tests pass.
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any, Callable, Iterable, NamedTuple

import httpx2


class Call(NamedTuple):
    """respx exposes recorded calls as ``.request`` / ``.response`` pairs."""

    request: httpx2.Request
    response: Any


class Route:
    """One registered (method, url) expectation."""

    def __init__(self, method: str, url: str) -> None:
        self.method = method.upper()
        self.url = url
        self._return_value: httpx2.Response | None = None
        self._side_effect: list[Any] | Callable[..., Any] | None = None
        self.calls: list[Call] = []

    # -- respx-compatible configuration ------------------------------------

    def mock(
        self,
        return_value: httpx2.Response | None = None,
        side_effect: Any = None,
    ) -> Route:
        if return_value is not None:
            self._return_value = return_value
        if side_effect is not None:
            self.side_effect = side_effect
        return self

    @property
    def side_effect(self) -> Any:
        return self._side_effect

    @side_effect.setter
    def side_effect(self, value: Any) -> None:
        # respx accepts a list/iterable consumed one entry per call, or a
        # callable. Normalise iterables to a list so we can pop from the front.
        if value is not None and not callable(value) and isinstance(value, Iterable):
            self._side_effect = list(value)
        else:
            self._side_effect = value

    @property
    def call_count(self) -> int:
        return len(self.calls)

    @property
    def called(self) -> bool:
        return bool(self.calls)

    # -- resolution --------------------------------------------------------

    def matches(self, request: httpx2.Request) -> bool:
        if request.method != self.method:
            return False
        if str(request.url) == self.url:
            return True
        # respx only makes the query string part of the pattern when the
        # registered URL carries one; a bare URL matches any query. Mirror that,
        # otherwise paginated calls like `items/query?offset=0` miss.
        if "?" not in self.url:
            return str(request.url).split("?", 1)[0] == self.url
        return False

    def _next(self, request: httpx2.Request) -> Any:
        """Pick this call's outcome. May return an awaitable for an async
        side_effect -- respx awaits those, so we have to as well."""
        effect = self._side_effect

        if callable(effect):
            return effect(request)
        if isinstance(effect, list):
            if not effect:
                raise AssertionError(
                    f"side_effect for {self.method} {self.url} is exhausted"
                )
            return effect.pop(0)
        return self._return_value

    def resolve(self, request: httpx2.Request) -> httpx2.Response:
        result = self._next(request)
        if inspect.isawaitable(result):
            result.close()
            raise AssertionError(
                f"async side_effect on a sync request: {self.method} {self.url}"
            )
        return self._finalize(request, result)

    async def aresolve(self, request: httpx2.Request) -> httpx2.Response:
        result = self._next(request)
        if inspect.isawaitable(result):
            result = await result
        return self._finalize(request, result)

    def _finalize(self, request: httpx2.Request, result: Any) -> httpx2.Response:
        if result is None:
            raise AssertionError(f"No response configured for {self.method} {self.url}")

        # respx lets a side_effect entry be an exception instance or class,
        # which it raises instead of returning.
        if isinstance(result, BaseException):
            self.calls.append(Call(request, result))
            raise result
        if isinstance(result, type) and issubclass(result, BaseException):
            exc = result(f"{self.method} {self.url}")
            self.calls.append(Call(request, exc))
            raise exc

        result.request = request
        self.calls.append(Call(request, result))
        return result


class MockRouter:
    """Patches httpx2's real transports so every request resolves locally."""

    def __init__(self) -> None:
        self.routes: list[Route] = []
        self._patched = False
        self._orig_sync: Any = None
        self._orig_async: Any = None

    # -- route registration -------------------------------------------------

    def route(self, method: str, url: str) -> Route:
        # Re-registering the same (method, url) replaces the earlier route, so
        # a test can re-mock the token endpoint the way it does under respx.
        self.routes = [r for r in self.routes if not (r.method == method.upper() and r.url == url)]
        route = Route(method, url)
        self.routes.append(route)
        return route

    def get(self, url: str) -> Route:
        return self.route("GET", url)

    def post(self, url: str) -> Route:
        return self.route("POST", url)

    def put(self, url: str) -> Route:
        return self.route("PUT", url)

    def delete(self, url: str) -> Route:
        return self.route("DELETE", url)

    # -- request handling ---------------------------------------------------

    def _match(self, request: httpx2.Request) -> Route:
        for route in reversed(self.routes):
            if route.matches(request):
                return route
        raise AssertionError(f"Unmocked request: {request.method} {request.url}")

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        return self._match(request).resolve(request)

    async def ahandle(self, request: httpx2.Request) -> httpx2.Response:
        return await self._match(request).aresolve(request)

    # -- patching -----------------------------------------------------------

    @property
    def mock(self) -> MockRouter:
        # respx exposes `respx.mock` as the context manager; mirror that.
        return self

    def __enter__(self) -> MockRouter:
        self.routes = []
        router = self

        def handle_request(_transport: Any, request: httpx2.Request) -> httpx2.Response:
            return router.handle(request)

        async def handle_async_request(_transport: Any, request: httpx2.Request) -> httpx2.Response:
            # A real network call always suspends. Without a yield here the
            # whole mock resolves synchronously, coroutines never interleave,
            # and any test about concurrent behaviour passes vacuously.
            await asyncio.sleep(0)
            return await router.ahandle(request)

        self._orig_sync = httpx2.HTTPTransport.handle_request
        self._orig_async = httpx2.AsyncHTTPTransport.handle_async_request
        httpx2.HTTPTransport.handle_request = handle_request  # type: ignore[method-assign]
        httpx2.AsyncHTTPTransport.handle_async_request = handle_async_request  # type: ignore[method-assign]
        self._patched = True
        return self

    def __exit__(self, *_exc: Any) -> bool:
        if self._patched:
            httpx2.HTTPTransport.handle_request = self._orig_sync  # type: ignore[method-assign]
            httpx2.AsyncHTTPTransport.handle_async_request = self._orig_async  # type: ignore[method-assign]
            self._patched = False
        return False


# Module-level singleton, so tests can call `mockx.post(...)` like `respx.post(...)`.
_router = MockRouter()

mock = _router
get = _router.get
post = _router.post
put = _router.put
delete = _router.delete
