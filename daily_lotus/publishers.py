"""Unified publishing protocol and shared post/result data models."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from daily_lotus.media import MediaItem

__all__ = [
    "OccurrencePost",
    "PublishRequest",
    "PublishResult",
    "Publisher",
]


@dataclass(frozen=True)
class OccurrencePost:
    """Domain payload representing a natural product occurrence ready for publishing."""

    compound: str
    compound_qid: str
    taxon: str
    taxon_qid: str
    reference: str
    reference_qid: str
    taxon_emoji: str
    kingdom_label: str
    smiles: str = ""
    image_url: str | None = None
    taxon_image_url: str | None = None

    @classmethod
    def from_details(cls, details: Mapping[str, str]) -> OccurrencePost:
        """Construct an :class:`OccurrencePost` from a Wikidata occurrence details mapping."""
        return cls(
            compound=details["compound"],
            compound_qid=details["compound_qid"],
            taxon=details["taxon"],
            taxon_qid=details["taxon_qid"],
            reference=details["reference"],
            reference_qid=details["reference_qid"],
            taxon_emoji=details["taxon_emoji"],
            kingdom_label=details["kingdom_label"],
            smiles=details.get("smiles", ""),
            image_url=details.get("image_url") or None,
            taxon_image_url=details.get("taxon_image_url") or None,
        )

    def molecule_alt_text(self) -> str:
        """Return descriptive alt text for the chemical structure image."""
        return f"Chemical structure of {self.compound} displaying atoms and bonds."

    def taxon_alt_text(self) -> str:
        """Return descriptive alt text for the source taxon photograph."""
        return f"Image of {self.taxon}, the taxon in which the compound is found."


@dataclass(frozen=True)
class PublishRequest:
    """Platform-agnostic publish request containing text and media descriptors."""

    text: str
    media: tuple[MediaItem, ...] = ()
    in_reply_to_id: str | None = None
    idempotency_key: str | None = None


@dataclass(frozen=True)
class PublishResult:
    """Normalized publication confirmation returned by a :class:`Publisher`."""

    platform: str
    post_id: str | None
    url: str | None = None
    visibility: str | None = None


@runtime_checkable
class Publisher(Protocol):
    """Protocol implemented by Mastodon and social cross-posting adapters."""

    name: str

    def is_configured(self) -> bool:
        """Return ``True`` when credentials required by this publisher are configured."""
        ...

    def publish(
        self,
        request: PublishRequest,
        *,
        max_retries: int = 3,
        retry_delay: float = 2.0,
    ) -> PublishResult:
        """Publish ``request`` to the target platform and return confirmation metadata."""
        ...
