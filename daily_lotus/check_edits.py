"""Monitor posted occurrences for Wikidata edits and post signed Mastodon thread replies."""

from __future__ import annotations

import argparse
import json
import logging
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import cast

import requests
from mastodon.errors import MastodonError

from daily_lotus.edit_formatter import MAX_TOOT_LENGTH, format_unified_summary
from daily_lotus.log import PostRecord, load_extended_log, merge_extended_log
from daily_lotus.logging_config import add_logging_args, configure_logging_from_args
from daily_lotus.mastodon_client import post_to_mastodon
from daily_lotus.sparql import build_depict_fallback_urls
from daily_lotus.validation import DailyLotusError, is_valid_smiles
from daily_lotus.wikidata_query import (
    build_depict_url,
    fetch_current_labels,
    fetch_current_smiles,
    find_p703_removal_editor,
    get_label_change_editor,
    get_reference_label_change_editor,
    get_smiles_change_editor,
    occurrence_still_exists,
)

__all__ = [
    "DEBUG_LOG_FILE",
    "LOG_FILE",
    "MAX_TOOT_LENGTH",
    "build_arg_parser",
    "check_edits",
    "format_unified_summary",
    "get_label_changes",
    "get_smiles_change",
    "initialize_last_checked_labels",
    "main",
    "process_entry",
    "was_occurrence_deleted",
]

logger = logging.getLogger("daily_lotus.check_edits")

LOG_FILE = Path("posted_log_extended.json")
DEBUG_LOG_FILE = Path("posted_log_extended.dryrun.json")

_ENTRY_CHECK_ERRORS = (
    DailyLotusError,
    MastodonError,
    requests.RequestException,
    OSError,
    ValueError,
    KeyError,
)


def initialize_last_checked_labels(entry: PostRecord) -> None:
    """Ensure ``entry`` has baseline ``*_last_checked`` fields initialized."""
    if "compound_label_last_checked" not in entry:
        entry["compound_label_last_checked"] = entry.get("compound_label", "")
    if "taxon_label_last_checked" not in entry:
        entry["taxon_label_last_checked"] = entry.get("taxon_label", "")
    if "reference_label_last_checked" not in entry:
        entry["reference_label_last_checked"] = entry.get("reference_label", "")
    if "p703_exists_last_checked" not in entry:
        entry["p703_exists_last_checked"] = True


def was_occurrence_deleted(entry: PostRecord, since: datetime) -> str | None:
    """Check whether the ``P703`` statement was removed and attribute the editor if so."""
    occurrence_exists = occurrence_still_exists(entry["compound_qid"], entry["taxon_qid"])

    if not occurrence_exists:
        if entry.get("p703_exists_last_checked", True):
            logger.info("❌ Occurrence was deleted from Wikidata!")
            editor = find_p703_removal_editor(entry["compound_qid"], entry["taxon_qid"], since)
            if editor:
                logger.info("👤 P703 deleted by: %s", editor)
            entry["p703_exists_last_checked"] = False
            return editor
    elif entry.get("p703_exists_last_checked", False) is False:
        logger.info("✔️ P703 added back to the occurrence.")
        entry["p703_exists_last_checked"] = True
    return None


def _set_last_checked_label(entry: PostRecord, field: str, value: str) -> None:
    if field == "compound":
        entry["compound_label_last_checked"] = value
    elif field == "taxon":
        entry["taxon_label_last_checked"] = value
    elif field == "reference":
        entry["reference_label_last_checked"] = value


def get_label_changes(entry: PostRecord, since: datetime) -> tuple[list[tuple[str, str, str]], list[str]]:
    """Detect English label updates for compound, taxon, and reference entities."""
    changes: list[tuple[str, str, str]] = []
    editors: list[str] = []
    result = fetch_current_labels(entry["compound_qid"], entry["taxon_qid"], entry["reference_qid"])

    fields = [
        (
            "compound",
            entry["compound_qid"],
            entry.get("compound_label_last_checked"),
            result["compound_label"],
            get_label_change_editor,
        ),
        (
            "taxon",
            entry["taxon_qid"],
            entry.get("taxon_label_last_checked"),
            result["taxon_label"],
            get_label_change_editor,
        ),
        (
            "reference",
            entry["reference_qid"],
            entry.get("reference_label_last_checked"),
            result["reference_label"],
            get_reference_label_change_editor,
        ),
    ]
    for field, qid, raw_last_checked, raw_new_label, editor_fn in fields:
        new_label = raw_new_label if raw_new_label is not None else ""
        last_checked_label = raw_last_checked if raw_last_checked is not None else ""
        if new_label == last_checked_label:
            continue

        editor = editor_fn(qid, last_checked_label, since)
        if not new_label and last_checked_label and not editor:
            logger.info("⏭️ Ignoring transient empty %s label for %s.", field, qid)
            continue

        if not last_checked_label and new_label and not editor:
            logger.info("🩺 Healing empty %s label baseline for %s without posting.", field, qid)
            _set_last_checked_label(entry, field, new_label)
            continue

        changes.append((field, last_checked_label, new_label))
        if editor:
            editors.append(editor)
        _set_last_checked_label(entry, field, new_label)

    return changes, editors


def get_smiles_change(
    entry: PostRecord,
    since: datetime,
) -> tuple[tuple[str, str, str] | None, str | None, bool]:
    """Check whether the compound's valid SMILES changed since the last check."""
    raw_new_smiles = fetch_current_smiles(entry["compound_qid"])
    if raw_new_smiles and not is_valid_smiles(raw_new_smiles):
        logger.warning("⚠️ Ignoring malformed SMILES returned for %s.", entry["compound_qid"])
        new_smiles = ""
    else:
        new_smiles = raw_new_smiles

    last_checked_smiles = entry.get("smiles_last_checked")

    if last_checked_smiles is None:
        stored_smiles = entry.get("smiles")
        if stored_smiles:
            last_checked_smiles = stored_smiles
            entry["smiles_last_checked"] = stored_smiles
        else:
            if new_smiles:
                entry["smiles_last_checked"] = new_smiles
                return None, None, True
            return None, None, False

    if new_smiles and new_smiles != last_checked_smiles:
        editor = get_smiles_change_editor(entry["compound_qid"], last_checked_smiles, since)
        entry["smiles_last_checked"] = new_smiles
        return ("smiles", last_checked_smiles, new_smiles), editor, False

    return None, None, False


def _parse_since_timestamp(entry: PostRecord) -> datetime:
    since_str = cast(str, entry.get("last_reply_timestamp", entry["timestamp"]))
    parsed = datetime.fromisoformat(since_str)
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _post_edit_reply(
    entry: PostRecord,
    reply: str,
    new_smiles: str | None,
    *,
    dry_run: bool,
) -> None:
    if dry_run:
        logger.info("💤 Dry run: not posting to Mastodon.")
        return

    valid_smiles = new_smiles if new_smiles and is_valid_smiles(new_smiles) else None
    image_url = build_depict_url(valid_smiles) if valid_smiles else None
    fallback_urls = build_depict_fallback_urls(valid_smiles)[1:] if valid_smiles else ()
    image_alt_text = (
        f"Updated chemical structure of {entry['compound_label']} displaying atoms and bonds." if image_url else None
    )
    event = json.dumps([entry["toot_id"], _parse_since_timestamp(entry).isoformat(), reply, valid_smiles])
    idempotency_key = sha256(event.encode()).hexdigest()
    if fallback_urls:
        post_to_mastodon(
            reply,
            image_url=image_url,
            image_alt_text=image_alt_text,
            image_fallback_urls=fallback_urls,
            in_reply_to_id=entry["toot_id"],
            idempotency_key=idempotency_key,
        )
    else:
        post_to_mastodon(
            reply,
            image_url=image_url,
            image_alt_text=image_alt_text,
            in_reply_to_id=entry["toot_id"],
            idempotency_key=idempotency_key,
        )
    entry["last_reply_timestamp"] = datetime.now(tz=timezone.utc).isoformat()


def process_entry(entry: PostRecord, dry_run: bool) -> bool:
    """Inspect a single posted occurrence for Wikidata edits and reply if editors are found."""
    logger.info("\n🔎 Checking %s + %s + %s", entry["compound_qid"], entry["taxon_qid"], entry["reference_qid"])

    if not entry.get("toot_id"):
        logger.warning("⚠️ No toot_id available, skipping.")
        return False

    initialize_last_checked_labels(entry)
    since = _parse_since_timestamp(entry)

    editors: list[str] = []
    changes: list[tuple[str, str, str]] = []

    deleted_by = was_occurrence_deleted(entry, since)
    deleted = deleted_by is not None
    if deleted_by is not None:
        editors.append(deleted_by)

    label_snapshot = (
        entry.get("compound_label_last_checked"),
        entry.get("taxon_label_last_checked"),
        entry.get("reference_label_last_checked"),
    )
    label_changes, label_editors = get_label_changes(entry, since)
    changes.extend(label_changes)
    editors.extend(label_editors)
    labels_healed = label_snapshot != (
        entry.get("compound_label_last_checked"),
        entry.get("taxon_label_last_checked"),
        entry.get("reference_label_last_checked"),
    )

    smiles_change, smiles_editor, smiles_baseline_initialized = get_smiles_change(entry, since)
    new_smiles = smiles_change[2] if smiles_change else None
    if smiles_change:
        changes.append(smiles_change)
    if smiles_editor:
        editors.append(smiles_editor)

    if not deleted and not changes:
        if smiles_baseline_initialized or labels_healed:
            logger.info("📌 Initialized or healed baseline without posting.")
            return True
        logger.info("✅ No changes found.")
        return False

    if changes:
        logger.info("✏️ Detected edits: %s", changes)
    if editors:
        logger.info("👤 Edited by: %s", ", ".join(editors))

    reply = format_unified_summary(
        changes,
        editors,
        deleted,
        compound_label=entry["compound_label"],
        taxon_label=entry["taxon_label"],
        compound_qid=entry["compound_qid"],
    )
    logger.info("📣 Replying with:\n%s", reply)

    if not editors:
        logger.warning("⚠️ No editors found, not posting to Mastodon.")
        return False

    _post_edit_reply(entry, reply, new_smiles, dry_run=dry_run)
    return True


def check_edits(dry_run: bool = False) -> None:
    """Check all entries in ``LOG_FILE`` for Wikidata edits and post signed updates."""
    logger.info("🕒 It is: %s", datetime.now(tz=timezone.utc).isoformat())
    logger.info("🔍 Checking for edits to previously posted occurrences...")
    original = load_extended_log(LOG_FILE)
    edited = original.copy()

    for index, entry in enumerate(original):
        working_copy = entry.copy()
        try:
            if process_entry(working_copy, dry_run=dry_run):
                edited[index] = working_copy
        except _ENTRY_CHECK_ERRORS:
            logger.exception("❌ Failed checking edits for %s", entry.get("compound_qid", "unknown"))

    if edited != original:
        if dry_run:
            logger.info("📝 Dry run mode: would update log with:\n%s", json.dumps(edited, indent=2))
        else:
            merge_extended_log(original, edited, LOG_FILE)
            logger.info("📝 Updated log with new reply timestamps.")


def build_arg_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser for ``daily_lotus.check_edits``."""
    parser = argparse.ArgumentParser(description="Check for Wikidata edits and reply on Mastodon.")
    parser.add_argument("--dry-run", action="store_true", help="Print reply messages without posting to Mastodon.")
    add_logging_args(parser, "check_edits.log")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for checking Wikidata edits."""
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    configure_logging_from_args(args, "check_edits.log")
    check_edits(dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
