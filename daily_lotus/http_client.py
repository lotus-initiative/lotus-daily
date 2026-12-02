"""Shared HTTP session management and deterministic retry helpers."""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, TypeVar, cast

import requests

__all__ = [
    "RETRYABLE_STATUS_CODES",
    "USER_AGENT",
    "compute_backoff_delay",
    "get_http_session",
    "is_retryable_request_error",
    "parse_retry_after",
    "request_json_with_retry",
    "request_with_retry",
]

logger = logging.getLogger(__name__)

USER_AGENT = "DailyLotusBot/0.1 (https://www.earthmetabolome.org/; contact@earthmetabolome.org)"
RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})
_DEFAULT_MAX_DELAY = 60.0

_T = TypeVar("_T")
_SESSION: requests.Session | None = None


def get_http_session() -> requests.Session:
    """Return the shared :class:`requests.Session` configured with the bot ``User-Agent``."""
    global _SESSION
    if _SESSION is None:
        _SESSION = requests.Session()
        _SESSION.headers.update({"User-Agent": USER_AGENT})
    return _SESSION


def parse_retry_after(header_value: str | None, *, max_delay: float = _DEFAULT_MAX_DELAY) -> float | None:
    """Parse an HTTP ``Retry-After`` header (seconds or HTTP-date) clamped to ``max_delay``."""
    if not header_value:
        return None
    raw = header_value.strip()
    if not raw:
        return None

    try:
        seconds = float(raw)
    except ValueError:
        pass
    else:
        if not math.isfinite(seconds):
            return None
        return min(max(0.0, seconds), max_delay)

    try:
        target = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    target_utc = target.replace(tzinfo=timezone.utc) if target.tzinfo is None else target.astimezone(timezone.utc)
    delta = (target_utc - datetime.now(tz=timezone.utc)).total_seconds()
    return min(max(0.0, delta), max_delay)


def compute_backoff_delay(
    attempt: int,
    base_delay: float,
    *,
    retry_after: float | None = None,
    max_delay: float = _DEFAULT_MAX_DELAY,
) -> float:
    """Compute bounded exponential backoff delay, respecting an optional ``Retry-After`` hint."""
    exp_delay = min(max(0.0, base_delay) * float(2**attempt), max_delay)
    if retry_after is not None:
        return min(max(exp_delay, retry_after), max_delay)
    return exp_delay


def is_retryable_request_error(exc: requests.RequestException) -> bool:
    """Return ``True`` for network errors and retryable HTTP status codes."""
    response = getattr(exc, "response", None)
    if response is None:
        return True
    return response.status_code in RETRYABLE_STATUS_CODES


def _sleep_before_retry(
    url: str,
    attempt: int,
    attempts: int,
    retry_delay: float,
    exc: Exception,
    *,
    retry_after: float | None = None,
) -> None:
    logger.warning("HTTP request failed for %s (attempt %d/%d): %s", url, attempt + 1, attempts, exc)
    delay = compute_backoff_delay(attempt, retry_delay, retry_after=retry_after)
    if delay > 0:
        time.sleep(delay)


def _perform_request(
    session: requests.Session,
    method: str,
    url: str,
    *,
    timeout: int,
    retry_on_status: frozenset[int],
    request_kwargs: dict[str, Any],
) -> requests.Response:
    response = session.request(method, url, timeout=timeout, **request_kwargs)
    if response.status_code in retry_on_status:
        raise requests.HTTPError(response=response)
    response.raise_for_status()
    return response


def _parse_json_object(response: requests.Response, url: str) -> dict[str, Any]:
    payload = response.json()
    if not isinstance(payload, dict):
        raise TypeError(url)
    return cast(dict[str, Any], payload)


def _run_with_http_retry(
    url: str,
    action: Callable[[], _T],
    *,
    max_retries: int,
    retry_delay: float,
    retry_value_errors: bool = False,
) -> _T:
    attempts = max(1, max_retries)
    for attempt in range(attempts):
        try:
            return action()
        except requests.RequestException as exc:
            if not is_retryable_request_error(exc) or attempt + 1 >= attempts:
                raise
            exc_response: requests.Response | None = getattr(exc, "response", None)
            retry_after = (
                parse_retry_after(exc_response.headers.get("Retry-After")) if exc_response is not None else None
            )
            _sleep_before_retry(url, attempt, attempts, retry_delay, exc, retry_after=retry_after)
        except (ValueError, TypeError) as exc:
            if not retry_value_errors or attempt + 1 >= attempts:
                raise
            _sleep_before_retry(url, attempt, attempts, retry_delay, exc)

    raise RuntimeError(url)  # pragma: no cover


def request_with_retry(
    method: str,
    url: str,
    *,
    session: requests.Session | None = None,
    max_retries: int = 3,
    retry_delay: float = 2.0,
    timeout: int = 30,
    retry_on_status: frozenset[int] = RETRYABLE_STATUS_CODES,
    **kwargs: Any,
) -> requests.Response:
    """Execute an HTTP request with deterministic retries on transient failures and 429/5xx."""
    active_session = session if session is not None else get_http_session()
    return _run_with_http_retry(
        url,
        lambda: _perform_request(
            active_session,
            method,
            url,
            timeout=timeout,
            retry_on_status=retry_on_status,
            request_kwargs=kwargs,
        ),
        max_retries=max_retries,
        retry_delay=retry_delay,
    )


def request_json_with_retry(
    url: str,
    *,
    params: dict[str, str] | None = None,
    session: requests.Session | None = None,
    max_retries: int = 3,
    retry_delay: float = 2.0,
    timeout: int = 10,
) -> dict[str, Any]:
    """Fetch and validate a JSON object response from ``url`` with deterministic retries."""
    active_session = session if session is not None else get_http_session()

    def fetch_and_parse() -> dict[str, Any]:
        response = _perform_request(
            active_session,
            "GET",
            url,
            timeout=timeout,
            retry_on_status=RETRYABLE_STATUS_CODES,
            request_kwargs={"params": params},
        )
        return _parse_json_object(response, url)

    return _run_with_http_retry(
        url,
        fetch_and_parse,
        max_retries=max_retries,
        retry_delay=retry_delay,
        retry_value_errors=True,
    )
