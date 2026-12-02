"""Mastodon API client, media upload, idempotent status submission, and publisher adapter."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Sequence
from io import BytesIO
from typing import cast
from uuid import uuid4

import requests
from dotenv import load_dotenv
from mastodon import Mastodon
from mastodon.errors import MastodonAPIError, MastodonError, MastodonRatelimitError
from mastodon.return_types import MediaAttachment, Status

from daily_lotus.media import MediaItem, fetch_image, resolve_media_items
from daily_lotus.publishers import PublishRequest, PublishResult
from daily_lotus.validation import ConfigurationError, PublishError

__all__ = [
    "MAX_MASTODON_ALT_TEXT_LENGTH",
    "MAX_MASTODON_MEDIA_COUNT",
    "MastodonConfigurationError",
    "MastodonPublisher",
    "StatusUnconfirmedError",
    "fetch_image",
    "get_client",
    "is_mastodon_configured",
    "post_to_mastodon",
]

load_dotenv()

logger = logging.getLogger(__name__)

MAX_MASTODON_ALT_TEXT_LENGTH = 1500
MAX_MASTODON_MEDIA_COUNT = 4
_STATUS_RETRY_WINDOW_SECONDS = 50 * 60
_TRANSIENT_STATUS_ERRORS = (MastodonError, requests.RequestException, OSError, TimeoutError, ValueError)


class MastodonConfigurationError(ConfigurationError):
    """Raised when required Mastodon credentials are missing or blank."""

    def __init__(self) -> None:
        super().__init__("MASTODON_ACCESS_TOKEN and MASTODON_API_BASE_URL must be configured.")


class StatusUnconfirmedError(PublishError):
    """Mastodon may have published a status without returning its ID."""

    def __init__(self) -> None:
        super().__init__("Mastodon did not confirm whether it published the status.")


def is_mastodon_configured() -> bool:
    """Return ``True`` when both ``MASTODON_ACCESS_TOKEN`` and ``MASTODON_API_BASE_URL`` are set."""
    token = (os.getenv("MASTODON_ACCESS_TOKEN") or "").strip()
    base_url = (os.getenv("MASTODON_API_BASE_URL") or "").strip()
    return bool(token and base_url)


def get_client() -> Mastodon:
    """Create an authenticated :class:`mastodon.Mastodon` client, failing closed if unconfigured."""
    token = (os.getenv("MASTODON_ACCESS_TOKEN") or "").strip()
    base_url = (os.getenv("MASTODON_API_BASE_URL") or "").strip()
    if not token or not base_url:
        raise MastodonConfigurationError()
    return Mastodon(access_token=token, api_base_url=base_url)


def _upload_media_with_retry(
    client: Mastodon,
    image_bytes: bytes,
    mime_type: str,
    alt_text: str | None,
    *,
    max_retries: int,
    retry_delay: float,
) -> MediaAttachment:
    attempts = max(1, max_retries)
    for attempt in range(attempts):
        try:
            return cast(
                MediaAttachment,
                client.media_post(BytesIO(image_bytes), mime_type=mime_type, description=alt_text),
            )
        except (MastodonError, OSError, requests.RequestException) as exc:
            if attempt + 1 >= attempts:
                raise
            logger.warning("Mastodon media upload failed (attempt %d/%d): %s", attempt + 1, attempts, exc)
            if retry_delay > 0:
                time.sleep(retry_delay * (2**attempt))
    raise RuntimeError(mime_type)  # pragma: no cover


def _status_was_rejected(error: Exception) -> bool:
    if isinstance(error, MastodonRatelimitError):
        return True
    if isinstance(error, MastodonAPIError) and len(error.args) > 1:
        code = error.args[1]
        return isinstance(code, int) and 400 <= code < 500 and code != 408
    return False


def _submit_status(
    client: Mastodon,
    message: str,
    media: list[MediaAttachment],
    in_reply_to_id: str | None,
    *,
    idempotency_key: str,
    max_retries: int,
    retry_delay: float,
) -> Status:
    attempts = max(1, max_retries)
    delay = min(max(0.0, retry_delay), 30.0)
    deadline = time.monotonic() + _STATUS_RETRY_WINDOW_SECONDS
    for attempt in range(attempts):
        try:
            status = cast(
                Status,
                client.status_post(
                    message,
                    media_ids=media or None,
                    in_reply_to_id=in_reply_to_id,
                    idempotency_key=idempotency_key,
                ),
            )
        except _TRANSIENT_STATUS_ERRORS as error:
            if _status_was_rejected(error):
                if attempt:
                    raise StatusUnconfirmedError() from error
                raise
            failure: Exception = error
        else:
            if status and status.get("id"):
                return status
            failure = StatusUnconfirmedError()
        if attempt + 1 == attempts or time.monotonic() + delay >= deadline:
            raise StatusUnconfirmedError() from failure
        logger.warning("Mastodon status unconfirmed (attempt %d/%d): %s", attempt + 1, attempts, failure)
        if delay:
            time.sleep(delay)
            delay = min(delay * 2, 30.0)
    raise StatusUnconfirmedError()


def _publish_media_items(
    message: str,
    media_items: Sequence[MediaItem],
    *,
    in_reply_to_id: str | None = None,
    max_retries: int = 3,
    retry_delay: float = 2.0,
    idempotency_key: str | None = None,
) -> Status:
    resolved_media = resolve_media_items(
        media_items,
        max_alt_text_length=MAX_MASTODON_ALT_TEXT_LENGTH,
        max_items=MAX_MASTODON_MEDIA_COUNT,
        max_retries=max_retries,
        retry_delay=retry_delay,
        fetcher=fetch_image,
    )
    client = get_client()
    media_ids = [
        _upload_media_with_retry(
            client,
            item.data,
            item.mime_type,
            item.alt_text,
            max_retries=max_retries,
            retry_delay=retry_delay,
        )
        for item in resolved_media
    ]
    return _submit_status(
        client,
        message,
        media_ids,
        in_reply_to_id,
        idempotency_key=idempotency_key if idempotency_key is not None else uuid4().hex,
        max_retries=max_retries,
        retry_delay=retry_delay,
    )


class MastodonPublisher:
    """Publisher adapter implementing :class:`~daily_lotus.publishers.Publisher` for Mastodon."""

    name: str = "mastodon"

    def is_configured(self) -> bool:
        """Return ``True`` when Mastodon API credentials are configured."""
        return is_mastodon_configured()

    def publish(
        self,
        request: PublishRequest,
        *,
        max_retries: int = 3,
        retry_delay: float = 2.0,
    ) -> PublishResult:
        """Publish ``request`` to Mastodon and return a normalized :class:`PublishResult`."""
        status = _publish_media_items(
            request.text,
            request.media,
            in_reply_to_id=request.in_reply_to_id,
            max_retries=max_retries,
            retry_delay=retry_delay,
            idempotency_key=request.idempotency_key,
        )
        raw_url = status.get("url")
        raw_visibility = status.get("visibility")
        return PublishResult(
            platform=self.name,
            post_id=str(status["id"]),
            url=str(raw_url) if raw_url else None,
            visibility=str(raw_visibility) if raw_visibility else None,
        )


def post_to_mastodon(
    message: str,
    image_url: str | None = None,
    taxon_image_url: str | None = None,
    in_reply_to_id: str | None = None,
    image_alt_text: str | None = None,
    taxon_image_alt_text: str | None = None,
    *,
    image_fallback_urls: Sequence[str] = (),
    max_retries: int = 3,
    retry_delay: float = 2.0,
    idempotency_key: str | None = None,
) -> Status:
    """Fetch images, upload media, and publish a status to Mastodon."""
    media_items: list[MediaItem] = []
    if image_url:
        media_items.append(MediaItem(url=image_url, alt_text=image_alt_text, fallback_urls=tuple(image_fallback_urls)))
    if taxon_image_url:
        media_items.append(MediaItem(url=taxon_image_url, alt_text=taxon_image_alt_text))

    return _publish_media_items(
        message,
        media_items,
        in_reply_to_id=in_reply_to_id,
        max_retries=max_retries,
        retry_delay=retry_delay,
        idempotency_key=idempotency_key,
    )
