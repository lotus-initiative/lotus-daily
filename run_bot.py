"""CLI entry point for running the Daily LOTUS bot."""

from __future__ import annotations

import argparse
import secrets
import sys
from pathlib import Path

from daily_lotus import bot as _bot
from daily_lotus.bot import BotDeps
from daily_lotus.counter import format_counter_summary, get_occurrence_stats
from daily_lotus.linkedin import post_occurrence_to_linkedin
from daily_lotus.logging_config import add_logging_args, configure_logging_from_args
from daily_lotus.mastodon_client import StatusUnconfirmedError, post_to_mastodon
from daily_lotus.themes import Theme, list_themes
from daily_lotus.wikidata_query import get_candidate_qids, get_molecule_details

__all__ = [
    "CANDIDATES_CACHE_FILE",
    "StatusUnconfirmedError",
    "build_arg_parser",
    "get_candidate_qids",
    "get_molecule_details",
    "load_candidates",
    "main",
    "post_occurrence_to_linkedin",
    "post_to_mastodon",
    "run",
]

CANDIDATES_CACHE_FILE = Path("candidates.json")


def _build_deps() -> BotDeps:
    return BotDeps(
        get_candidate_qids=get_candidate_qids,
        get_molecule_details=get_molecule_details,
        post_to_mastodon=post_to_mastodon,
        post_occurrence_to_linkedin=post_occurrence_to_linkedin,
        shuffle=lambda items: secrets.SystemRandom().shuffle(items),
        candidates_cache_file=CANDIDATES_CACHE_FILE,
    )


def load_candidates(
    *,
    use_cache: bool,
    max_retries: int,
    retry_delay: float,
    theme: Theme | None = None,
    cache_path: Path = CANDIDATES_CACHE_FILE,
) -> list[str]:
    """Load candidate QIDs from cache or Wikidata."""
    return _bot.load_candidates(
        use_cache=use_cache,
        max_retries=max_retries,
        retry_delay=retry_delay,
        theme=theme,
        cache_path=cache_path,
        get_candidates_fn=get_candidate_qids,
    )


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
) -> bool:
    """Select an unposted natural product occurrence and publish (or preview) it."""
    return _bot.run(
        dry_run=dry_run,
        use_cache=use_cache,
        max_retries=max_retries,
        retry_delay=retry_delay,
        max_candidate_attempts=max_candidate_attempts,
        include_counter=include_counter,
        theme=theme,
        auto_theme=auto_theme,
        strict_theme=strict_theme,
        no_linkedin=no_linkedin,
        deps=_build_deps(),
    )


def _write_themes() -> None:
    weekdays = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    for item in list_themes():
        schedule = weekdays[item.weekday] if item.weekday is not None else "on-demand"
        sys.stdout.write(f"{item.slug:<12} [{schedule:<9}] {item.hashtag:<16} - {item.description}\n")


def build_arg_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser for ``run_bot.py``."""
    parser = argparse.ArgumentParser(description="Run the Daily LOTUS bot.")
    parser.add_argument("--dry-run", action="store_true", help="Run the bot without posting to Mastodon or LinkedIn.")
    parser.add_argument(
        "--use-cache",
        action="store_true",
        help="Load candidate QIDs from candidates.json instead of querying Wikidata.",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=3,
        help="Max attempts per SPARQL, media or status operation.",
    )
    parser.add_argument("--retry-delay", type=float, default=5.0, help="Base delay in seconds between retries.")
    parser.add_argument(
        "--max-candidate-attempts",
        type=int,
        default=20,
        help="Max failed candidate attempts before giving up.",
    )
    parser.add_argument("--counter", action="store_true", help="Print occurrence counter summary and exit.")
    parser.add_argument("--no-counter", action="store_true", help="Omit occurrence counter from posted message.")
    parser.add_argument("--no-linkedin", action="store_true", help="Publish only to Mastodon.")
    parser.add_argument("--theme", type=str, default=None, help="Post an occurrence matching a specific theme slug.")
    parser.add_argument("--auto-theme", action="store_true", help="Automatically select theme by UTC weekday.")
    parser.add_argument(
        "--strict-theme",
        action="store_true",
        help="Fail instead of falling back to an unthemed post if thematic candidates yield no result.",
    )
    parser.add_argument("--list-themes", action="store_true", help="List available themes and exit.")
    add_logging_args(parser, "daily_lotus.log")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point returning process exit code."""
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    configure_logging_from_args(args, "daily_lotus.log")

    if args.list_themes:
        _write_themes()
        return 0

    if args.counter:
        sys.stdout.write(f"{format_counter_summary(get_occurrence_stats())}\n")
        return 0

    ok = run(
        dry_run=args.dry_run,
        use_cache=args.use_cache,
        max_retries=args.max_retries,
        retry_delay=args.retry_delay,
        max_candidate_attempts=args.max_candidate_attempts,
        include_counter=not args.no_counter,
        theme=args.theme,
        auto_theme=args.auto_theme,
        strict_theme=args.strict_theme,
        no_linkedin=args.no_linkedin,
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
