"""LinkedIn Community Management API client and publisher adapter."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping, Sequence
from urllib.parse import urlsplit

import requests
from dotenv import load_dotenv

from daily_lotus.http_client import get_http_session, request_with_retry
from daily_lotus.media import MediaItem, fetch_image, resolve_media_items
from daily_lotus.publishers import PublishRequest, PublishResult
from daily_lotus.validation import (
    ConfigurationError,
    PublishError,
    choose_indefinite_article,
    normalize_alt_text,
)

__all__ = [
    "DEFAULT_LINKEDIN_API_VERSION",
    "LINKEDIN_API_BASE",
    "MAX_ALT_TEXT_LENGTH",
    "MAX_COMMENTARY_LENGTH",
    "MAX_LINKEDIN_MEDIA_COUNT",
    "LinkedInConfigurationError",
    "LinkedInPublishError",
    "LinkedInPublisher",
    "compose_linkedin_message",
    "escape_little_text",
    "is_linkedin_configured",
    "post_occurrence_to_linkedin",
    "post_to_linkedin",
    "upload_image",
]

load_dotenv()

LINKEDIN_API_BASE = "https://api.linkedin.com/rest"
DEFAULT_LINKEDIN_API_VERSION = "202611"
MAX_COMMENTARY_LENGTH = 3000
MAX_ALT_TEXT_LENGTH = 400
MAX_LINKEDIN_MEDIA_COUNT = 20

_ALLOWED_IMAGE_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/gif"})
_AUTHOR_URN_RE = re.compile(r"^urn:li:(?:organization|person):[A-Za-z0-9_-]+$")
_RESERVED_CHARS = set(r"\|{}@[]()<>*_~#")
_PROTECTED_TOKEN_RE = re.compile(r"(https?://[^\s<>\"'\[\]]+|(?<!\w)#[A-Za-z][A-Za-z0-9]*)")


class LinkedInConfigurationError(ConfigurationError):
    """Raised when LinkedIn access token or author URN is missing or invalid."""

    def __init__(self, reason: str = "LINKEDIN_ACCESS_TOKEN and valid LINKEDIN_AUTHOR_URN are required.") -> None:
        super().__init__(reason)


class LinkedInPublishError(PublishError):
    """Raised when LinkedIn returns a malformed or invalid API response."""

    def __init__(self, reason: str = "Malformed LinkedIn API response payload.") -> None:
        super().__init__(f"LinkedIn publish error: {reason}")


def _is_valid_author_urn(author_urn: str) -> bool:
    return bool(_AUTHOR_URN_RE.fullmatch(author_urn))


def is_linkedin_configured() -> bool:
    """Return ``True`` when both ``LINKEDIN_ACCESS_TOKEN`` and valid ``LINKEDIN_AUTHOR_URN`` are set."""
    token = (os.getenv("LINKEDIN_ACCESS_TOKEN") or "").strip()
    author_urn = (os.getenv("LINKEDIN_AUTHOR_URN") or "").strip()
    return bool(token and _is_valid_author_urn(author_urn))


def _resolve_credentials(
    token: str | None,
    author_urn: str | None,
    version: str | None,
) -> tuple[str, str, str]:
    resolved_token = (token if token is not None else os.getenv("LINKEDIN_ACCESS_TOKEN", "")).strip()
    resolved_author_urn = (author_urn if author_urn is not None else os.getenv("LINKEDIN_AUTHOR_URN", "")).strip()
    resolved_version = (
        version if version is not None else os.getenv("LINKEDIN_API_VERSION") or DEFAULT_LINKEDIN_API_VERSION
    ).strip() or DEFAULT_LINKEDIN_API_VERSION
    if not resolved_token or not _is_valid_author_urn(resolved_author_urn):
        raise LinkedInConfigurationError()
    return resolved_token, resolved_author_urn, resolved_version


def _escape_plain_segment(segment: str) -> str:
    return "".join(f"\\{ch}" if ch in _RESERVED_CHARS else ch for ch in segment)


def escape_little_text(text: str) -> str:
    """Escape LinkedIn Little Text Format reserved characters while keeping URLs and hashtags intact."""
    parts = _PROTECTED_TOKEN_RE.split(text)
    escaped: list[str] = []
    for index, part in enumerate(parts):
        if not part:
            continue
        if index % 2 == 1:
            escaped.append(part)
        else:
            escaped.append(_escape_plain_segment(part))
    return "".join(escaped)


def _truncate_commentary(text: str, max_length: int = MAX_COMMENTARY_LENGTH) -> str:
    if len(text) <= max_length:
        return text
    truncated = text[: max_length - 1].rstrip()
    while truncated.endswith("\\"):
        truncated = truncated[:-1]
    return f"{truncated}…"


def compose_linkedin_message(
    compound: str,
    compound_qid: str,
    taxon: str,
    taxon_qid: str,
    reference: str,
    reference_qid: str,
    taxon_emoji: str,
    kingdom_label: str,
    *,
    mastodon_url: str | None = None,
) -> str:
    """Compose a LinkedIn post commentary string within the 3,000-character limit."""
    article = choose_indefinite_article(kingdom_label)
    safe_compound = escape_little_text(compound)
    safe_taxon = escape_little_text(taxon)
    safe_kingdom = escape_little_text(kingdom_label)
    safe_reference = escape_little_text(reference)

    lines = [
        "📣 Natural Product Occurrence of the Day",
        "",
        f"🧪 {safe_compound} — https://www.wikidata.org/wiki/{compound_qid}",
        f"is a molecule found in {article} {taxon_emoji} {safe_kingdom}, {safe_taxon} — https://www.wikidata.org/wiki/{taxon_qid}",
        f"📚 According to: {safe_reference} — https://www.wikidata.org/wiki/{reference_qid}",
        "",
        (
            "✏️ This occurrence is curated in the frame of the LOTUS Initiative on Wikidata: "
            f"https://www.wikidata.org/wiki/{compound_qid}#P703 — if you spot an error, feel free to improve it!"
        ),
    ]
    tags = "\n\n#DailyNP #OpenScience #LOTUS #Wikidata #LinkedOpenData"
    origin = f"\n🐘 Read more & follow curation updates on Mastodon: {mastodon_url}" if mastodon_url else ""
    return _truncate_commentary("\n".join(lines), MAX_COMMENTARY_LENGTH - len(origin) - len(tags)) + origin + tags


def _headers(token: str, version: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Linkedin-Version": version,
        "X-Restli-Protocol-Version": "2.0.0",
        "Content-Type": "application/json",
    }


def upload_image(
    image_bytes: bytes,
    mime_type: str,
    author_urn: str,
    token: str,
    version: str,
    *,
    max_retries: int = 3,
    retry_delay: float = 2.0,
) -> str:
    """Initialize and upload an image binary to LinkedIn's Images API."""
    if not image_bytes:
        raise ValueError(mime_type)
    if mime_type not in _ALLOWED_IMAGE_MIME_TYPES:
        raise ValueError(mime_type)

    init_resp = request_with_retry(
        "POST",
        f"{LINKEDIN_API_BASE}/images?action=initializeUpload",
        headers=_headers(token, version),
        json={"initializeUploadRequest": {"owner": author_urn}},
        timeout=30,
        max_retries=max_retries,
        retry_delay=retry_delay,
    )
    payload = init_resp.json()
    data = payload.get("value") if isinstance(payload, Mapping) else None
    if not isinstance(data, Mapping) or "uploadUrl" not in data or "image" not in data:
        raise LinkedInPublishError()

    upload_url = str(data["uploadUrl"])
    image_urn = str(data["image"])
    destination = urlsplit(upload_url)
    if destination.scheme != "https" or not (destination.hostname or "").endswith(".linkedin.com"):
        raise ValueError(upload_url)

    put_resp = request_with_retry(
        "PUT",
        upload_url,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": mime_type,
        },
        data=image_bytes,
        allow_redirects=False,
        timeout=60,
        max_retries=max_retries,
        retry_delay=retry_delay,
    )
    if put_resp.is_redirect:
        raise requests.HTTPError(response=put_resp)
    return image_urn


def post_to_linkedin(
    text: str,
    image_items: Sequence[tuple[bytes, str, str]] | None = None,
    *,
    token: str | None = None,
    author_urn: str | None = None,
    version: str | None = None,
    max_retries: int = 3,
    retry_delay: float = 2.0,
) -> dict[str, str | None]:
    """Publish a text, single-image, or multi-image post to LinkedIn without retrying POST /posts."""
    resolved_token, resolved_author_urn, resolved_version = _resolve_credentials(token, author_urn, version)
    items = list(image_items or [])
    if len(items) > MAX_LINKEDIN_MEDIA_COUNT:
        raise ValueError(len(items))

    uploaded_images: list[dict[str, str]] = []
    for img_bytes, mime_type, alt_text in items:
        urn = upload_image(
            img_bytes,
            mime_type,
            resolved_author_urn,
            resolved_token,
            resolved_version,
            max_retries=max_retries,
            retry_delay=retry_delay,
        )
        safe_alt = normalize_alt_text(alt_text, max_length=MAX_ALT_TEXT_LENGTH) or ""
        uploaded_images.append({"id": urn, "altText": safe_alt})

    payload: dict[str, object] = {
        "author": resolved_author_urn,
        "commentary": _truncate_commentary(text),
        "visibility": "PUBLIC",
        "distribution": {
            "feedDistribution": "MAIN_FEED",
            "targetEntities": [],
            "thirdPartyDistributionChannels": [],
        },
        "lifecycleState": "PUBLISHED",
        "isReshareDisabledByAuthor": False,
    }

    if len(uploaded_images) == 1:
        payload["content"] = {"media": uploaded_images[0]}
    elif len(uploaded_images) > 1:
        payload["content"] = {"multiImage": {"images": uploaded_images}}

    resp = get_http_session().request(
        "POST",
        f"{LINKEDIN_API_BASE}/posts",
        headers=_headers(resolved_token, resolved_version),
        data=json.dumps(payload).encode(),
        timeout=30,
    )
    resp.raise_for_status()
    return {"post_id": resp.headers.get("x-restli-id")}


class LinkedInPublisher:
    """Publisher adapter implementing :class:`~daily_lotus.publishers.Publisher` for LinkedIn."""

    name: str = "linkedin"

    def is_configured(self) -> bool:
        """Return ``True`` when LinkedIn credentials are configured."""
        return is_linkedin_configured()

    def publish(
        self,
        request: PublishRequest,
        *,
        max_retries: int = 3,
        retry_delay: float = 2.0,
    ) -> PublishResult:
        """Fetch media, upload images, and publish ``request`` to LinkedIn."""
        resolved = resolve_media_items(
            request.media,
            max_alt_text_length=MAX_ALT_TEXT_LENGTH,
            max_items=MAX_LINKEDIN_MEDIA_COUNT,
            max_retries=max_retries,
            retry_delay=retry_delay,
            fetcher=fetch_image,
        )
        image_items = [(item.data, item.mime_type, item.alt_text or "") for item in resolved]
        res = post_to_linkedin(
            request.text,
            image_items=image_items,
            max_retries=max_retries,
            retry_delay=retry_delay,
        )
        return PublishResult(platform=self.name, post_id=res.get("post_id"), visibility="PUBLIC")


def post_occurrence_to_linkedin(
    text: str,
    *,
    image_url: str | None = None,
    taxon_image_url: str | None = None,
    image_alt_text: str = "",
    taxon_image_alt_text: str = "",
    image_fallback_urls: Sequence[str] = (),
    max_retries: int = 3,
    retry_delay: float = 2.0,
) -> dict[str, str | None]:
    """Fetch molecule/taxon images and publish a daily occurrence post to LinkedIn."""
    media_items: list[MediaItem] = []
    if image_url:
        media_items.append(MediaItem(url=image_url, alt_text=image_alt_text, fallback_urls=tuple(image_fallback_urls)))
    if taxon_image_url:
        media_items.append(MediaItem(url=taxon_image_url, alt_text=taxon_image_alt_text))

    resolved = resolve_media_items(
        media_items,
        max_alt_text_length=MAX_ALT_TEXT_LENGTH,
        max_items=MAX_LINKEDIN_MEDIA_COUNT,
        max_retries=max_retries,
        retry_delay=retry_delay,
        fetcher=fetch_image,
    )
    image_items = [(item.data, item.mime_type, item.alt_text or "") for item in resolved]
    if max_retries == 3 and retry_delay == 2.0:
        return post_to_linkedin(text, image_items=image_items)
    return post_to_linkedin(text, image_items=image_items, max_retries=max_retries, retry_delay=retry_delay)
