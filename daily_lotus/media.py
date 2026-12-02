"""Image download, SVG-to-PNG conversion, fallback selection, and media preparation."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from io import BytesIO

import requests

from daily_lotus.http_client import USER_AGENT, request_with_retry
from daily_lotus.validation import MediaFetchError, normalize_alt_text

__all__ = [
    "USER_AGENT",
    "MediaItem",
    "ResolvedMedia",
    "fetch_image",
    "fetch_image_with_fallbacks",
    "resolve_media_items",
]

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MediaItem:
    """Declarative media descriptor with optional fallback URLs."""

    url: str
    alt_text: str | None = None
    fallback_urls: tuple[str, ...] = ()


@dataclass(frozen=True)
class ResolvedMedia:
    """Downloaded and normalized binary media payload ready for upload."""

    data: bytes
    mime_type: str
    alt_text: str | None = None


def _convert_svg_to_png(svg_bytes: bytes, url: str) -> tuple[bytes, str]:
    try:
        from cairosvg import svg2png
    except ImportError as exc:
        raise MediaFetchError(url, "cairosvg unavailable") from exc

    png = BytesIO()
    try:
        svg2png(bytestring=svg_bytes, write_to=png)
    except (OSError, ValueError, RuntimeError) as exc:
        raise MediaFetchError(url, str(exc)) from exc

    png_bytes = png.getvalue()
    if not png_bytes:
        raise MediaFetchError(url, "empty PNG after SVG conversion")
    return png_bytes, "image/png"


def fetch_image(
    url: str,
    *,
    max_retries: int = 3,
    retry_delay: float = 2.0,
    timeout: int = 30,
    session: requests.Session | None = None,
) -> tuple[bytes, str]:
    """Download an image from ``url``, converting SVGs to PNG with retries."""
    response = request_with_retry(
        "GET",
        url,
        session=session,
        max_retries=max_retries,
        retry_delay=retry_delay,
        timeout=timeout,
        allow_redirects=True,
    )
    if not response.content:
        raise MediaFetchError(url, "empty image payload")

    content_type = response.headers.get("Content-Type", "image/jpeg")
    if url.lower().endswith(".svg") or "image/svg+xml" in content_type.lower():
        return _convert_svg_to_png(response.content, url)

    mime_type = content_type.split(";", 1)[0].strip() or "image/jpeg"
    return response.content, mime_type


def fetch_image_with_fallbacks(
    urls: Sequence[str],
    *,
    max_retries: int = 3,
    retry_delay: float = 2.0,
    timeout: int = 30,
    session: requests.Session | None = None,
    fetcher: Callable[..., tuple[bytes, str]] | None = None,
) -> tuple[bytes, str]:
    """Try fetching an image from ``urls`` in order until one succeeds."""
    if not urls:
        raise ValueError(urls)

    active_fetcher = fetcher if fetcher is not None else fetch_image
    last_error: Exception | None = None
    for index, url in enumerate(urls):
        try:
            if fetcher is not None:
                return active_fetcher(url, max_retries=max_retries, retry_delay=retry_delay)
            return fetch_image(
                url,
                max_retries=max_retries,
                retry_delay=retry_delay,
                timeout=timeout,
                session=session,
            )
        except (requests.RequestException, MediaFetchError) as exc:
            last_error = exc
            if index + 1 < len(urls):
                logger.warning("Image source %s failed (%s); trying fallback URL.", url, exc)

    if last_error is not None:
        raise last_error
    raise RuntimeError(urls)  # pragma: no cover


def resolve_media_items(
    items: Sequence[MediaItem],
    *,
    max_alt_text_length: int,
    max_items: int,
    max_retries: int = 3,
    retry_delay: float = 2.0,
    fetcher: Callable[..., tuple[bytes, str]] | None = None,
) -> list[ResolvedMedia]:
    """Download and normalize a bounded list of media items."""
    if len(items) > max_items:
        raise ValueError(len(items))

    resolved: list[ResolvedMedia] = []
    for item in items:
        data, mime_type = fetch_image_with_fallbacks(
            (item.url, *item.fallback_urls),
            max_retries=max_retries,
            retry_delay=retry_delay,
            fetcher=fetcher,
        )
        resolved.append(
            ResolvedMedia(
                data=data,
                mime_type=mime_type,
                alt_text=normalize_alt_text(item.alt_text, max_length=max_alt_text_length),
            ),
        )
    return resolved
