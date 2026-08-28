from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import Any

import httpx2

# Module-level logger
logger = logging.getLogger(__name__)


# Methods RFC 9110 defines as idempotent: replaying one cannot change the
# server's state beyond what the first attempt already did.
_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})

# The connection was never established, so Sierra never saw the request.
# Replaying it cannot duplicate anything, whatever the method.
_UNDELIVERED = (
    httpx2.ConnectError,
    httpx2.ConnectTimeout,
    httpx2.PoolTimeout,
)

# The request went out but we never learned what happened to it. Sierra may
# have processed it. Only replay when replaying is safe.
_OUTCOME_UNKNOWN = (
    httpx2.ReadTimeout,
    httpx2.WriteTimeout,
    httpx2.ReadError,
    httpx2.WriteError,
    httpx2.RemoteProtocolError,
)


def _replay_is_safe(method: str, idempotent: bool | None) -> bool:
    """Whether a request may be sent a second time.

    Sierra expresses Create List queries as POST, so method alone is not the
    whole story -- an explicit `idempotent` lets a read-shaped write opt in.
    """
    if idempotent is not None:
        return idempotent
    return method.upper() in _IDEMPOTENT_METHODS


def _validate_retry_knobs(retries: int, backoff_factor: float) -> None:
    """`retries` counts total attempts, so anything under 1 would run the
    attempt loop zero times and fall off the end returning None."""
    if retries < 1:
        raise ValueError(f"retries must be at least 1, got {retries!r}")
    if backoff_factor < 0:
        raise ValueError(f"backoff_factor must not be negative, got {backoff_factor!r}")

class SierraRESTClient:
    """
    AKA: SierraAPI
    
    A client for interacting with the Sierra REST API, supporting both
    synchronous and asynchronous operations.

    This class provides methods for making authenticated HTTP requests to the 
    Sierra REST API:
    
        - request(self, method, url, **kwargs)
            Makes a synchronous (blocking) HTTP request to the API
        
        - async_request(self, method, url, **kwargs)
            Makes an asynchronous (non-blocking) HTTP request to the API
    
    These methods handle token-based authentication using client credentials
    and automatically obtains and refreshes tokens as needed.
    
    Example Uses:
    
        ```
        client = SierraRESTClient(
            base_url='https://catalog.library.org/iii/sierra-api/v6/', 
            client_id='CLIENT_ID_HERE',
            client_secret='CLIENT_SECRET_HERE'
        )
        
        # Synchronous request example
        response = client.request('GET', 'info/token')
        
        # Asynchronous request example
        response = await client.async_request('GET', 'info/token')
        ```
    """
    def __init__(
        self,
        base_url: str,
        client_id: str,
        client_secret: str,
        max_retries: int = 3,
        backoff_factor: float = 1.0,
        timeout: float = 30.0,
        sync_client: httpx2.Client | None = None,
        async_client: httpx2.AsyncClient | None = None,
        **kwargs: Any,
    ) -> None:
        self.client_id: str = client_id
        self.client_secret: str = client_secret
        self.access_token: str | None = None
        self.token_expiry: float = 0
        self._async_lock: asyncio.Lock = asyncio.Lock()
        self._thread_lock: threading.Lock = threading.Lock()
        if max_retries < 1:
            raise ValueError(f"max_retries must be at least 1, got {max_retries!r}")
        if backoff_factor < 0:
            raise ValueError(
                f"backoff_factor must not be negative, got {backoff_factor!r}"
            )
        self.max_retries: int = max_retries
        self.backoff_factor: float = backoff_factor

        # Initialize clients with base_url
        # (one for synchronous/blocking requests)
        self._sync_client: httpx2.Client = sync_client or httpx2.Client(
            base_url=base_url,
            timeout=timeout,
            **kwargs,
        )
        # (and one for asynchronous/non-blocking requests)
        self._async_client: httpx2.AsyncClient = async_client or httpx2.AsyncClient(
            base_url=base_url,
            timeout=httpx2.Timeout(timeout),
            **kwargs,
        )

        logger.debug("SierraRESTClient initialized...")
        logger.debug(
            "base_url=%s, sierra_api_key=%s, max_retries=%d, backoff_factor=%.2f, timeout=%.2f",
            base_url, client_id, max_retries, backoff_factor, timeout
        )
        

    def _get_new_token_sync(self, force: bool = False) -> None:
        with self._thread_lock:
            if not force and self.access_token and time.time() < self.token_expiry:
                logger.debug("Sync token still valid; skipping refresh.")
                return
            logger.info("Fetching a new sync token from %s/token", self._sync_client.base_url)
            response = self._sync_client.post(
                "token",
                data={"grant_type": "client_credentials"},
                auth=(self.client_id, self.client_secret),
            )
            response.raise_for_status()
            token_data = response.json()
            self.access_token = token_data.get("access_token")
            self.token_expiry = time.time() + token_data.get("expires_in", 3600)
            logger.info("Sync token fetched. Expires at %f", self.token_expiry)

    async def _get_new_token_async(self, force: bool = False) -> None:
        async with self._async_lock:
            if not force and self.access_token and time.time() < self.token_expiry:
                logger.debug("Async token still valid; skipping refresh.")
                return
            logger.info("Fetching a new async token from %s/token", self._async_client.base_url)
            response = await self._async_client.post(
                "token",
                data={"grant_type": "client_credentials"},
                auth=(self.client_id, self.client_secret),
            )
            response.raise_for_status()
            token_data = response.json()
            self.access_token = token_data.get("access_token")
            self.token_expiry = time.time() + token_data.get("expires_in", 3600)
            logger.info("Async token fetched. Expires at %f", self.token_expiry)


    def _ensure_valid_token_sync(self) -> None:
        logger.debug("_ensure_valid_token_sync()")
        if not self.access_token or time.time() >= self.token_expiry:
            self._get_new_token_sync()

    async def _ensure_valid_token_async(self) -> None:
        logger.debug("_ensure_valid_token_async()")
        if not self.access_token or time.time() >= self.token_expiry:
            await self._get_new_token_async()

    
    def request(
        self,
        method: str,
        url: str,
        *,
        retries: int | None = None,
        backoff_factor: float | None = None,
        idempotent: bool | None = None,
        **kwargs: Any,
    ) -> httpx2.Response:
        """
        Make a synchronous (blocking) request with retry and backoff logic,
        including handling of transient 5xx errors.
        """
        retries = self.max_retries if retries is None else retries
        backoff_factor = (
            self.backoff_factor if backoff_factor is None else backoff_factor
        )
        _validate_retry_knobs(retries, backoff_factor)
        replay_safe = _replay_is_safe(method, idempotent)

        for attempt in range(retries):
            try:
                self._ensure_valid_token_sync()

                # Add the Authorization header explicitly for clarity:
                kwargs.setdefault("headers", {})
                kwargs["headers"]["Authorization"] = f"Bearer {self.access_token}"

                logger.debug(
                    "Sync request attempt %d/%d: %s %s [token=%s]",
                    attempt + 1,
                    retries,
                    method,
                    url,
                    self.access_token[:8] + "..." if self.access_token else None
                )

                response = self._sync_client.request(method, url, **kwargs)

                # Check for 401 => force refresh token and retry once
                if response.status_code == 401:
                    logger.warning("Got 401 on sync request. Refreshing token and retrying.")
                    self._get_new_token_sync(force=True)
                    kwargs["headers"]["Authorization"] = f"Bearer {self.access_token}"
                    response = self._sync_client.request(method, url, **kwargs)
                    if response.status_code == 401:
                        logger.error("Still 401 after token refresh. Returning response.")
                        return response

                # Check if it's a 5xx transient error
                if 500 <= response.status_code < 600:
                    if not replay_safe:
                        logger.warning(
                            "Sync request got %d on a non-replayable %s; returning "
                            "it rather than risking a duplicate.",
                            response.status_code, method
                        )
                        return response
                    if attempt < retries - 1:
                        backoff_time = backoff_factor * (2 ** attempt)
                        logger.warning(
                            "Sync request got %d on attempt %d. Retrying in %.2f seconds...",
                            response.status_code, attempt + 1, backoff_time
                        )
                        time.sleep(backoff_time)
                        continue
                    else:
                        logger.error(
                            "Sync request got %d on final attempt; returning response.",
                            response.status_code
                        )
                        return response

                # For any other code (including 2xx, 3xx, or other 4xx) return
                return response

            except _OUTCOME_UNKNOWN as exc:
                # The request reached the wire; Sierra may have acted on it.
                if not replay_safe:
                    logger.error(
                        "%s on a non-replayable %s %s; not retrying, because the "
                        "request may already have been processed.",
                        type(exc).__name__, method, url
                    )
                    raise
                logger.warning(
                    "%s on sync attempt %d/%d: %s",
                    type(exc).__name__, attempt + 1, retries, str(exc)
                )
                if attempt < retries - 1:
                    backoff_time = backoff_factor * (2 ** attempt)
                    logger.debug("Retrying in %.2f seconds...", backoff_time)
                    time.sleep(backoff_time)
                else:
                    logger.error("Maximum sync retries reached. Raising exception.")
                    raise

            except _UNDELIVERED as exc:
                # Never got a connection, so nothing can have been duplicated.
                logger.warning(
                    "%s on sync attempt %d/%d: %s",
                    type(exc).__name__, attempt + 1, retries, str(exc)
                )
                if attempt < retries - 1:
                    backoff_time = backoff_factor * (2 ** attempt)
                    logger.debug("Retrying in %.2f seconds...", backoff_time)
                    time.sleep(backoff_time)
                else:
                    logger.error("Maximum sync retries reached. Raising exception.")
                    raise

    async def async_request(
        self,
        method: str,
        url: str,
        *,
        retries: int | None = None,
        backoff_factor: float | None = None,
        idempotent: bool | None = None,
        **kwargs: Any,
    ) -> httpx2.Response:
        """
        Make an asynchronous request with retry and backoff logic,
        including handling of transient 5xx errors.
        """
        retries = self.max_retries if retries is None else retries
        backoff_factor = (
            self.backoff_factor if backoff_factor is None else backoff_factor
        )
        _validate_retry_knobs(retries, backoff_factor)
        replay_safe = _replay_is_safe(method, idempotent)

        for attempt in range(retries):
            try:
                await self._ensure_valid_token_async()

                # Add the Authorization header explicitly for clarity
                kwargs.setdefault("headers", {})
                kwargs["headers"]["Authorization"] = f"Bearer {self.access_token}"

                logger.debug(
                    "Async request attempt %d/%d: %s %s [token=%s]",
                    attempt + 1,
                    retries,
                    method,
                    url,
                    self.access_token[:8] + "..." if self.access_token else None
                )
                response = await self._async_client.request(method, url, **kwargs)

                # -- Handle 401 (Unauthorized) => force refresh token --
                if response.status_code == 401:
                    logger.warning("Got 401 on async request. Refreshing token and retrying.")
                    await self._get_new_token_async(force=True)
                    kwargs["headers"]["Authorization"] = f"Bearer {self.access_token}"
                    response = await self._async_client.request(method, url, **kwargs)
                    if response.status_code == 401:
                        logger.error("Still 401 after async token refresh. Returning response.")
                        return response

                # -- Handle 5xx (transient server errors) --
                if 500 <= response.status_code < 600:
                    if not replay_safe:
                        logger.warning(
                            "Async request got %d on a non-replayable %s; returning "
                            "it rather than risking a duplicate.",
                            response.status_code, method
                        )
                        return response
                    if attempt < retries - 1:
                        backoff_time = backoff_factor * (2 ** attempt)
                        logger.warning(
                            "Async request got %d on attempt %d. Retrying in %.2f seconds...",
                            response.status_code, attempt + 1, backoff_time
                        )
                        await asyncio.sleep(backoff_time)
                        continue
                    else:
                        logger.error(
                            "Async request got %d on final attempt; returning response.",
                            response.status_code
                        )
                        return response

                # If it's not a 401 that we can fix or a 5xx we want to retry,
                # return the response immediately.
                return response

            except _OUTCOME_UNKNOWN as exc:
                # The request reached the wire; Sierra may have acted on it.
                if not replay_safe:
                    logger.error(
                        "%s on a non-replayable %s %s; not retrying, because the "
                        "request may already have been processed.",
                        type(exc).__name__, method, url
                    )
                    raise
                logger.warning(
                    "%s on async attempt %d/%d: %s",
                    type(exc).__name__, attempt + 1, retries, str(exc)
                )
                if attempt < retries - 1:
                    backoff_time = backoff_factor * (2 ** attempt)
                    logger.debug("Retrying async request in %.2f seconds...", backoff_time)
                    await asyncio.sleep(backoff_time)
                else:
                    logger.error("Maximum async retries reached. Raising exception.")
                    raise

            except _UNDELIVERED as exc:
                # Never got a connection, so nothing can have been duplicated.
                logger.warning(
                    "%s on async attempt %d/%d: %s",
                    type(exc).__name__, attempt + 1, retries, str(exc)
                )
                if attempt < retries - 1:
                    backoff_time = backoff_factor * (2 ** attempt)
                    logger.debug("Retrying async request in %.2f seconds...", backoff_time)
                    await asyncio.sleep(backoff_time)
                else:
                    logger.error("Maximum async retries reached. Raising exception.")
                    raise

            except asyncio.CancelledError:
                logger.warning("Async request cancelled.")
                raise

    def close(self) -> None:
        """Close the synchronous HTTP client."""
        logger.debug("Closing sync client.")
        self._sync_client.close()

    async def aclose(self) -> None:
        """Close the asynchronous HTTP client."""
        logger.debug("Closing async client.")
        await self._async_client.aclose()

    # Context manager support (sync)
    def __enter__(self) -> SierraRESTClient:
        return self

    def __exit__(self, _exc_type: Any, _exc_val: Any, _exc_tb: Any) -> bool:
        self.close()
        return False

    # Context manager support (async)
    async def __aenter__(self) -> SierraRESTClient:
        return self

    async def __aexit__(self, _exc_type: Any, _exc_val: Any, _exc_tb: Any) -> bool:
        await self.aclose()
        return False
