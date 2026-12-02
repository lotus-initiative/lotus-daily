"""Formatting and length clamping for Mastodon Wikidata-edit reply messages."""

from __future__ import annotations

__all__ = [
    "MAX_TOOT_LENGTH",
    "format_unified_summary",
]

MAX_TOOT_LENGTH = 500

_FIELD_LABELS = {
    "compound": "compound",
    "taxon": "taxon",
    "reference": "reference",
}


def _format_change_line(field: str, old: str, new: str, *, compact_smiles: bool = False) -> str:
    if field == "smiles":
        if compact_smiles:
            return "• SMILES structure updated (see attached depiction)"
        return f"• SMILES changed: “{old}” → “{new}”"
    label = _FIELD_LABELS[field]
    return f"• {label} label changed: “{old}” → “{new}”"


def _build_body_lines(
    changes: list[tuple[str, str, str]],
    editors: list[str],
    deleted: bool,
    compound_label: str,
    taxon_label: str,
    *,
    compact_smiles: bool,
) -> list[str]:
    lines: list[str] = []
    if deleted:
        lines.append("💀 This occurrence is no longer listed on Wikidata.\n")
        lines.append(f"The claim that {compound_label} was found in {taxon_label} has been removed.\n")
    else:
        lines.append("🛠️ This occurrence was edited on Wikidata:")

    for field, old, new in changes:
        lines.append(_format_change_line(field, old, new, compact_smiles=compact_smiles))

    if editors:
        mentions = ", ".join(
            f"[{editor}](https://www.wikidata.org/wiki/User:{editor})" for editor in sorted(set(editors))
        )
        lines.append(f"\n🧑‍🔧 Edited by: {mentions}")

    return lines


def _build_footer(compound_qid: str) -> str:
    return f"\n✏️ [Improve it on Wikidata](https://www.wikidata.org/wiki/{compound_qid}#P703)\n\n#DailyNPedit"


def _clamp_summary(body_lines: list[str], footer: str) -> str:
    body_text = "\n".join(body_lines)
    full = f"{body_text}\n{footer}"
    if len(full) <= MAX_TOOT_LENGTH:
        return full

    if len(footer) >= MAX_TOOT_LENGTH:
        return footer[: MAX_TOOT_LENGTH - 1].rstrip() + "…"

    budget = MAX_TOOT_LENGTH - len(footer) - 2
    if budget <= 1:
        return footer[:MAX_TOOT_LENGTH]
    truncated = body_text[:budget].rstrip()
    return f"{truncated}…\n{footer}"


def format_unified_summary(
    changes: list[tuple[str, str, str]],
    editors: list[str],
    deleted: bool,
    compound_label: str,
    taxon_label: str,
    compound_qid: str,
) -> str:
    """Format a Mastodon reply summarizing detected Wikidata edits within 500 characters."""
    footer = _build_footer(compound_qid)
    body_lines = _build_body_lines(
        changes,
        editors,
        deleted,
        compound_label,
        taxon_label,
        compact_smiles=False,
    )
    body_text = "\n".join(body_lines)
    summary = f"{body_text}\n{footer}"
    if len(summary) <= MAX_TOOT_LENGTH:
        return summary

    if any(field == "smiles" for field, _, _ in changes):
        body_lines = _build_body_lines(
            changes,
            editors,
            deleted,
            compound_label,
            taxon_label,
            compact_smiles=True,
        )

    return _clamp_summary(body_lines, footer)
