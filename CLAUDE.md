# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with this repository.

## Project Overview

**sierra-ils-utils** is a Python library that wraps httpx2 to provide convenient methods for interacting with the Sierra ILS (Integrated Library System) REST API v6. The library handles OAuth2 client credentials authentication automatically and includes configurable retry/backoff logic.

## Key Components

- **SierraRESTClient** (`sierra_rest_client.py`): Core HTTP client with sync (`request()`) and async (`async_request()`) methods. Handles token management, 401 refresh, and 5xx retries.
- **SierraDateTime/SierraDate** (`sierra_datetime.py`): Datetime wrappers ensuring Sierra API-compatible formatting (UTC, no microseconds, 'Z' suffix).
- **get_max_record_id** (`utils.py`): Utility to find maximum valid record ID using exponential/binary search.
- **v6_create_list_query** (`utils.py`): Async utility to execute Create List-style JSON queries and fetch full record data with concurrent requests.

## Development Commands

```bash
# Install dependencies (including dev/test)
uv sync --all-extras

# Run tests
uv run pytest

# Run tests with verbose output
uv run pytest -v

# Build the package
uv build
```

## Architecture Notes

- The client maintains separate sync and async httpx2 clients internally
- Token management is thread-safe (sync) and async-lock protected (async)
- Custom httpx2 clients can be injected for caching
- Retries are gated on whether a request could have been *processed*, not just
  on the exception type. `ConnectError`/`ConnectTimeout`/`PoolTimeout` never
  reached Sierra, so they retry on any method. `ReadTimeout`/`WriteTimeout`/
  `ReadError`/`WriteError`/`RemoteProtocolError` and 5xx responses leave the
  outcome unknown, so they retry only when replaying is safe: an idempotent
  method (RFC 9110), or an explicit `idempotent=True`. Sierra expresses Create
  List queries as POST, so `v6_create_list_query` passes that flag -- any other
  read-shaped POST must too, or it silently loses its retries
- `SierraAPI` is an alias for `SierraRESTClient`
- Supports both sync and async context managers (`with` / `async with`)

## Testing

Tests use `pytest` with `tests/mockx.py` for HTTP mocking. Run with `uv run pytest`.

`mockx` is a local stand-in for `respx`, which has no httpx2 support (0.23.1
still declares `httpx>=0.25.0` only) and mocks at the httpx transport layer. It
covers the slice of respx's API this suite uses and keeps the same call shape,
so tests read as they did before.

One trap worth knowing: a mock that resolves without ever suspending makes any
concurrency assertion vacuous -- the first caller always finishes before the
second starts, so the token-stampede tests pass even with both locks deleted.
`mockx`'s async handler yields and awaits an async `side_effect` for exactly
this reason. Verify such a test by deleting the lock and watching it go red.

## TODO / Planned Improvements

### Code Quality

- [x] Remove duplicate max ID code (`sierra_get_max_id.py` removed)
- [x] Add context manager support (`__enter__`/`__exit__`, `__aenter__`/`__aexit__`)
- [x] Add type hints to `SierraRESTClient`
- [x] Fix token refresh placement in async_request (now inside retry loop)
- [x] Fix 401 token refresh to force new token regardless of expiry
- [x] Add `py.typed` marker for better IDE support
- [x] Export `__version__` from package

### Testing

- [x] Add tests for timeout/retry behavior
- [x] Add tests for `get_max_record_id()`
- [x] Add tests for custom client injection
- [x] Add tests for context manager
- [x] Add tests for sync 5xx retry
- [x] Add tests for async 401 refresh
- [x] Add tests for token expiry/refresh mid-session
- [x] Add tests for infinite loop protection (401)

### Features

- [x] Add `v6_create_list_query()` for Create List-style queries with concurrent record fetching
- [ ] Add async version of `get_max_record_id()`
- [ ] Add convenience methods (`get()`, `post()`, etc.)
- [ ] Consider rate limiting support
- [ ] Add MARC record utilities using pymarc (optional `[marc]` extra)
