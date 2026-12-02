"""Core daily natural-product selection, composition, and multi-platform publishing orchestration."""

from __future__ import annotations

import json
import logging
import secrets
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests
from mastodon.errors import MastodonError

from daily_lotus.counter import format_counter_line, get_occurrence_stats
from daily_lotus.formatter import MessageTooLongError, compose_message
from daily_lotus.linkedin import (
    LinkedInConfigurationError,
    LinkedInPublishError,
    compose_linkedin_message,
    is_linkedin_configured,
    post_occurrence_to_linkedin,
)
from daily_lotus.log import has_linkedin_post, record_linkedin_post, record_post_extended, was_posted
from daily_lotus.mastodon_client import MastodonConfigurationError, StatusUnconfirmedError, post_to_mastodon
from daily_lotus.publishers import OccurrencePost
from daily_lotus.sparql import SparqlQueryError, build_depict_fallback_urls
from daily_lotus.themes import Theme, UnknownThemeError, get_theme, get_theme_for_date
from daily_lotus.validation import MediaFetchError, is_valid_smiles
from daily_lotus.wikidata_query import get_candidate_qids, get_molecule_details

__all__ = [
    "CANDIDATES_CACHE_FILE",
    "BotDeps",
    "compose_candidate_message",
    "crosspost_to_linkedin",
    "load_candidates",
    "log_dry_run_preview",
    "publish_candidate",
    "resolve_active_theme",
    "resolve_counter_text",
    "run",
    "run_pass",
    "try_candidate",
]

logger = logging.getLogger("daily_lotus.run_bot")

CANDIDATES_CACHE_FILE = Path("candidates.json")

_LINKEDIN_CROSSPOST_ERRORS = (
    LinkedInPublishError,
    LinkedInConfigurationError,
    MediaFetchError,
    requests.RequestException,
    OSError,
    ValueError,
    KeyError,
)
_MASTODON_PUBLISH_ERRORS = (
    MastodonError,
    MastodonConfigurationError,
    MediaFetchError,
    requests.RequestException,
    OSError,
    ValueError,
    KeyError,
)


def _default_shuffle(items: list[str]) -> None:
    secrets.SystemRandom().shuffle(items)


@dataclass(frozen=True)
class BotDeps:
    """Injectable external dependencies for :func:`run`."""

    get_candidate_qids: Callable[..., list[str]] = get_candidate_qids
    get_molecule_details: Callable[..., dict[str, str] | None] = get_molecule_details
    post_to_mastodon: Callable[..., Mapping[str, Any]] = post_to_mastodon
    post_occurrence_to_linkedin: Callable[..., Mapping[str, str | None]] = post_occurrence_to_linkedin
    shuffle: Callable[[list[str]], None] = _default_shuffle
    candidates_cache_file: Path = CANDIDATES_CACHE_FILE


def load_candidates(
    *,
    use_cache: bool,
    max_retries: int,
    retry_delay: float,
    theme: Theme | None = None,
    cache_path: Path = CANDIDATES_CACHE_FILE,
    get_candidates_fn: Callable[..., list[str]] = get_candidate_qids,
) -> list[str]:
    """Load candidate QIDs from cache or Wikidata, falling back to live SPARQL on cache errors."""
    if use_cache and theme is None:
        logger.info("📦 Loading candidate compound QIDs from cache (%s)...", cache_path)
        try:
            data = json.loads(cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("⚠️ Failed to load cache (%s): %s. Falling back to live query.", cache_path, exc)
        else:
            if isinstance(data, list) and data:
                return [str(item) for item in data]
            logger.warning("⚠️ Candidate cache %s is empty or invalid. Falling back to live query.", cache_path)

    if theme is not None:
        logger.info("🎨 Fetching candidate compound QIDs for theme '%s'...", theme.slug)
    else:
        logger.info("📡 Fetching candidate compound QIDs from Wikidata...")
    return get_candidates_fn(theme=theme, max_retries=max_retries, retry_delay=retry_delay)


def compose_candidate_message(
    post: OccurrencePost,
    *,
    counter_text: str | None = None,
    theme: Theme | None = None,
) -> str | None:
    """Compose a Mastodon status message for ``post``, returning ``None`` if it exceeds length limits."""
    try:
        return compose_message(
            compound=post.compound,
            compound_qid=post.compound_qid,
            taxon=post.taxon,
            taxon_qid=post.taxon_qid,
            reference=post.reference,
            reference_qid=post.reference_qid,
            taxon_emoji=post.taxon_emoji,
            kingdom_label=post.kingdom_label,
            counter_text=counter_text,
            header=theme.header if theme else None,
            theme_hashtag=theme.hashtag if theme else None,
        )
    except MessageTooLongError as exc:
        logger.warning("%s", exc)
        logger.info("⏭️ Skipping this compound-taxon pair due to length constraints.")
        return None


def _linkedin_commentary(post: OccurrencePost, mastodon_url: str | None = None) -> str:
    return compose_linkedin_message(
        post.compound,
        post.compound_qid,
        post.taxon,
        post.taxon_qid,
        post.reference,
        post.reference_qid,
        post.taxon_emoji,
        post.kingdom_label,
        mastodon_url=mastodon_url,
    )


def log_dry_run_preview(
    message: str,
    post: OccurrencePost,
    image_alt_text: str,
    taxon_image_alt_text: str,
    *,
    crosspost: bool,
) -> None:
    """Log the full composed post and media metadata without publishing."""
    logger.info("🧪 Dry run mode — no post will be published.")
    logger.info("------ Message ------\n%s", message)
    logger.info("🖼 Molecule image URL: %s", post.image_url)
    logger.info("🖼 Taxon image URL: %s", post.taxon_image_url)
    logger.info("🖼 Molecule Alt-Text: %s", image_alt_text)
    logger.info("🖼 Taxon Alt-Text: %s", taxon_image_alt_text)
    if crosspost:
        logger.info(
            "LinkedIn preview (Mastodon link added upon publication):\n%s",
            _linkedin_commentary(post),
        )


def _depict_fallbacks_for(post: OccurrencePost) -> tuple[str, ...]:
    if post.smiles and is_valid_smiles(post.smiles):
        return build_depict_fallback_urls(post.smiles)[1:]
    return ()


def crosspost_to_linkedin(
    post: OccurrencePost,
    *,
    toot_id: str,
    status: Mapping[str, Any],
    image_alt_text: str,
    taxon_image_alt_text: str,
    image_fallback_urls: Sequence[str],
    post_linkedin_fn: Callable[..., Mapping[str, str | None]] = post_occurrence_to_linkedin,
) -> None:
    """Publish a confirmed public Mastodon post to LinkedIn once, isolating cross-post errors."""
    if has_linkedin_post(toot_id):
        logger.info("Skipping LinkedIn cross-post because Mastodon post %s is already recorded.", toot_id)
        return

    mastodon_url = status.get("url")
    if status.get("visibility") != "public" or not mastodon_url:
        logger.warning("Skipping LinkedIn because Mastodon post %s has no public URL.", toot_id)
        return

    try:
        linkedin_status = post_linkedin_fn(
            _linkedin_commentary(post, str(mastodon_url)),
            image_url=post.image_url,
            taxon_image_url=post.taxon_image_url,
            image_alt_text=image_alt_text,
            taxon_image_alt_text=taxon_image_alt_text,
            image_fallback_urls=image_fallback_urls,
        )
        linkedin_id = linkedin_status.get("post_id")
        if linkedin_id is None:
            logger.warning("LinkedIn did not return a post ID for Mastodon post %s.", toot_id)
            return
        record_linkedin_post(toot_id, linkedin_id)
        logger.info("Posted and logged LinkedIn post %s.", linkedin_id)
    except _LINKEDIN_CROSSPOST_ERRORS:
        logger.exception("LinkedIn cross-post or history update failed for Mastodon post %s.", toot_id)


def publish_candidate(
    post: OccurrencePost,
    message: str,
    *,
    dry_run: bool,
    max_retries: int,
    retry_delay: float,
    crosspost: bool,
    deps: BotDeps,
) -> None:
    """Publish (or preview) a composed candidate post and record history."""
    image_alt_text = post.molecule_alt_text()
    taxon_image_alt_text = post.taxon_alt_text()

    if dry_run:
        log_dry_run_preview(message, post, image_alt_text, taxon_image_alt_text, crosspost=crosspost)
        return

    fallback_urls = _depict_fallbacks_for(post)
    logger.info("🟢 Posting:\n%s", message)
    status = deps.post_to_mastodon(
        message,
        image_url=post.image_url,
        taxon_image_url=post.taxon_image_url,
        image_alt_text=image_alt_text,
        taxon_image_alt_text=taxon_image_alt_text,
        image_fallback_urls=fallback_urls,
        max_retries=max_retries,
        retry_delay=retry_delay,
    )
    toot_id = str(status["id"])

    try:
        record_post_extended(
            compound_qid=post.compound_qid,
            taxon_qid=post.taxon_qid,
            reference_qid=post.reference_qid,
            compound_label=post.compound,
            taxon_label=post.taxon,
            reference_label=post.reference,
            toot_id=toot_id,
            smiles=post.smiles or None,
        )
    except OSError:
        logger.exception("⚠️ Posted toot %s, but failed to write extended log.", toot_id)
        return

    logger.info("✅ Posted and logged.")
    if crosspost:
        crosspost_to_linkedin(
            post,
            toot_id=toot_id,
            status=status,
            image_alt_text=image_alt_text,
            taxon_image_alt_text=taxon_image_alt_text,
            image_fallback_urls=fallback_urls,
            post_linkedin_fn=deps.post_occurrence_to_linkedin,
        )


def try_candidate(
    qid: str,
    *,
    dry_run: bool,
    max_retries: int,
    retry_delay: float,
    crosspost: bool,
    deps: BotDeps,
    counter_text: str | None = None,
    theme: Theme | None = None,
) -> str:
    """Attempt to fetch, compose, and publish a single candidate compound."""
    logger.info("🔍 Trying compound %s...", qid)
    try:
        details = deps.get_molecule_details(qid, theme=theme, max_retries=max_retries, retry_delay=retry_delay)
    except (SparqlQueryError, ValueError, KeyError, OSError) as exc:
        logger.warning("⚠️ Failed to fetch details for %s: %s", qid, exc)
        return "failed"

    if not details:
        return "skipped"

    post = OccurrencePost.from_details(details)
    if was_posted(post.compound_qid, post.taxon_qid):
        logger.info("⏩ Already posted %s + %s, skipping.", post.compound_qid, post.taxon_qid)
        return "skipped"

    message = compose_candidate_message(post, counter_text=counter_text, theme=theme)
    if message is None:
        return "skipped"

    try:
        publish_candidate(
            post,
            message,
            dry_run=dry_run,
            max_retries=max_retries,
            retry_delay=retry_delay,
            crosspost=crosspost,
            deps=deps,
        )
    except StatusUnconfirmedError:
        raise
    except _MASTODON_PUBLISH_ERRORS as exc:
        logger.warning("⚠️ Failed to post candidate %s: %s", qid, exc)
        return "failed"
    return "posted"


def resolve_counter_text(*, include_counter: bool) -> str | None:
    """Compute the optional occurrence counter line for daily posts."""
    if not include_counter:
        return None
    try:
        stats = get_occurrence_stats()
        return format_counter_line(stats, for_next_post=True)
    except (SparqlQueryError, OSError, ValueError, KeyError, TypeError) as exc:
        logger.warning("⚠️ Unable to compute occurrence counter: %s", exc)
        return None


def resolve_active_theme(theme: str | Theme | None, *, auto_theme: bool) -> Theme | None:
    """Resolve an explicit theme or UTC-weekday scheduled theme."""
    if isinstance(theme, Theme):
        return theme
    if isinstance(theme, str):
        return get_theme(theme)
    if auto_theme:
        return get_theme_for_date()
    return None


def run_pass(
    *,
    dry_run: bool,
    use_cache: bool,
    max_retries: int,
    retry_delay: float,
    max_candidate_attempts: int,
    crosspost: bool,
    counter_text: str | None,
    theme: Theme | None,
    deps: BotDeps,
) -> bool | None:
    """Execute one candidate selection and posting pass for ``theme`` (or unthemed)."""
    try:
        qids = load_candidates(
            use_cache=use_cache,
            max_retries=max_retries,
            retry_delay=retry_delay,
            theme=theme,
            cache_path=deps.candidates_cache_file,
            get_candidates_fn=deps.get_candidate_qids,
        )
    except (SparqlQueryError, OSError):
        logger.exception("❌ Failed to retrieve candidate compound QIDs.")
        return False

    deps.shuffle(qids)

    failed_attempts = 0
    for qid in qids:
        try:
            outcome = try_candidate(
                qid,
                dry_run=dry_run,
                max_retries=max_retries,
                retry_delay=retry_delay,
                crosspost=crosspost,
                deps=deps,
                counter_text=counter_text,
                theme=theme,
            )
        except StatusUnconfirmedError:
            logger.exception("Mastodon may have published %s. Check the account before rerunning.", qid)
            return None
        if outcome == "posted":
            return True
        if outcome == "failed":
            failed_attempts += 1
            if failed_attempts >= max_candidate_attempts:
                break
            if retry_delay > 0:
                time.sleep(min(retry_delay, 5.0))

    logger.error("❌ No new unique compound-taxon pair could be posted (failed attempts: %d).", failed_attempts)
    return False


def run(
    dry_run: bool = False,
    use_cache: bool = False,
    *,
    max_retries: int = 3,
    retry_delay: float = 5.0,
    max_candidate_attempts: int = 20,
    include_counter: bool = True,
    theme: str | Theme | None = None,
    auto_theme: bool = False,
    strict_theme: bool = False,
    no_linkedin: bool = False,
    deps: BotDeps | None = None,
) -> bool:
    """Select an unposted natural product occurrence and publish (or preview) it."""
    active_deps = deps if deps is not None else BotDeps()
    try:
        active_theme = resolve_active_theme(theme, auto_theme=auto_theme)
    except UnknownThemeError:
        logger.exception("❌ Invalid theme requested.")
        return False

    counter_text = resolve_counter_text(include_counter=include_counter)
    crosspost = not no_linkedin and is_linkedin_configured()

    ok = run_pass(
        dry_run=dry_run,
        use_cache=use_cache,
        max_retries=max_retries,
        retry_delay=retry_delay,
        max_candidate_attempts=max_candidate_attempts,
        crosspost=crosspost,
        counter_text=counter_text,
        theme=active_theme,
        deps=active_deps,
    )
    if ok is None:
        return False
    if ok or active_theme is None or strict_theme:
        return ok

    logger.warning(
        "⚠️ Thematic run for '%s' yielded no postable candidate; falling back to unthemed occurrence.",
        active_theme.slug,
    )
    fallback = run_pass(
        dry_run=dry_run,
        use_cache=use_cache,
        max_retries=max_retries,
        retry_delay=retry_delay,
        max_candidate_attempts=max_candidate_attempts,
        crosspost=crosspost,
        counter_text=counter_text,
        theme=None,
        deps=active_deps,
    )
    return fallback is True
