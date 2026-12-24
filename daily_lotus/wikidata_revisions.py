"""Wikidata revision history inspection and edit-attribution helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from itertools import pairwise
from typing import Any, cast

from daily_lotus.http_client import request_json_with_retry
from daily_lotus.validation import is_valid_smiles, validate_qid

__all__ = [
    "compare_revisions_for_change",
    "extract_claim_ids",
    "extract_label",
    "extract_smiles",
    "find_p703_removal_editor",
    "get_claim_ids_from_revision",
    "get_entity_data",
    "get_label_change_editor",
    "get_label_from_revision",
    "get_reference_label_change_editor",
    "get_revision_pairs",
    "get_revisions",
    "get_smiles_change_editor",
]

JsonFetcher = Callable[..., dict[str, Any]]
RevisionsFetcher = Callable[[str, datetime], list[dict[str, Any]]]
EntityFetcher = Callable[[str, int], dict[str, Any]]


def get_revisions(
    qid: str,
    since: datetime,
    *,
    request_json: JsonFetcher = request_json_with_retry,
) -> list[dict[str, Any]]:
    """Fetch Wikidata revisions for ``qid`` since ``since``, prepending parent revision if available."""
    safe_qid = validate_qid(qid)
    since_utc = since.replace(tzinfo=UTC) if since.tzinfo is None else since.astimezone(UTC)
    url = "https://www.wikidata.org/w/api.php"
    params = {
        "action": "query",
        "prop": "revisions",
        "titles": safe_qid,
        "rvprop": "ids|timestamp|user",
        "rvstart": since_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "rvlimit": "50",
        "rvdir": "newer",
        "formatversion": "2",
        "format": "json",
    }
    revs: list[dict[str, Any]] = []
    while True:
        data = request_json(url, params=params, timeout=10)
        pages = data.get("query", {}).get("pages", [])
        if not isinstance(pages, list) or not pages or not isinstance(pages[0], dict):
            break
        raw_revs = pages[0].get("revisions", [])
        if not isinstance(raw_revs, list):
            break
        revs.extend(raw_revs)
        if "continue" not in data:
            break
        params["rvcontinue"] = data["continue"]["rvcontinue"]
    if revs:
        parentid = revs[0].get("parentid")
        if isinstance(parentid, int) and parentid > 0:
            return [{"revid": parentid}, *revs]
    return revs


def get_entity_data(
    qid: str,
    revid: int,
    *,
    request_json: JsonFetcher = request_json_with_retry,
) -> dict[str, Any]:
    """Fetch Wikidata entity JSON for ``qid`` at a specific revision ID."""
    safe_qid = validate_qid(qid)
    url = f"https://www.wikidata.org/wiki/Special:EntityData/{safe_qid}.json?revision={revid}"
    data = request_json(url, timeout=10)
    entities = data.get("entities")
    if not isinstance(entities, Mapping) or safe_qid not in entities or not isinstance(entities[safe_qid], dict):
        return {}
    return cast(dict[str, Any], entities[safe_qid])


def extract_label(data: Mapping[str, Any]) -> str | None:
    """Extract the English label from a Wikidata entity payload."""
    labels = data.get("labels")
    if not isinstance(labels, Mapping):
        return None
    en = labels.get("en")
    if not isinstance(en, Mapping):
        return None
    val = en.get("value")
    return val if isinstance(val, str) else None


def extract_claim_ids(data: Mapping[str, Any], prop: str) -> set[str]:
    """Extract target entity QIDs from item-valued claims for property ``prop``."""
    claims = data.get("claims", {})
    if not isinstance(claims, Mapping):
        return set()
    prop_claims = claims.get(prop, [])
    if not isinstance(prop_claims, list):
        return set()

    ids: set[str] = set()
    for claim in prop_claims:
        if not isinstance(claim, Mapping):
            continue
        val = claim.get("mainsnak", {}).get("datavalue", {}).get("value", {})
        if isinstance(val, Mapping) and isinstance(val.get("id"), str):
            ids.add(val["id"])
    return ids


def _extract_first_string_claim(data: Mapping[str, Any], prop: str) -> str | None:
    claims = data.get("claims", {})
    if not isinstance(claims, Mapping):
        return None
    prop_claims = claims.get(prop, [])
    if not isinstance(prop_claims, list):
        return None
    for claim in prop_claims:
        if not isinstance(claim, Mapping):
            continue
        val = claim.get("mainsnak", {}).get("datavalue", {}).get("value")
        if isinstance(val, str):
            return val
    return None


def extract_smiles(data: Mapping[str, Any]) -> str | None:
    """Extract preferred valid SMILES (``P2017`` isomeric, else ``P233`` canonical) from entity JSON."""
    for prop in ("P2017", "P233"):
        candidate = _extract_first_string_claim(data, prop)
        if candidate is not None and is_valid_smiles(candidate):
            return candidate
    return None


def get_label_from_revision(
    qid: str,
    revid: int,
    *,
    entity_fetcher: EntityFetcher = get_entity_data,
) -> str | None:
    """Fetch the English label of ``qid`` at ``revid``."""
    return extract_label(entity_fetcher(qid, revid))


def get_claim_ids_from_revision(
    qid: str,
    revid: int,
    prop: str,
    *,
    entity_fetcher: EntityFetcher = get_entity_data,
) -> set[str]:
    """Fetch target QIDs for claim property ``prop`` on ``qid`` at ``revid``."""
    return extract_claim_ids(entity_fetcher(qid, revid), prop)


def get_revision_pairs(
    qid: str,
    since: datetime,
    *,
    revisions_fetcher: RevisionsFetcher = get_revisions,
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Return consecutive revision pairs for ``qid`` since ``since``."""
    return list(pairwise(revisions_fetcher(qid, since)))


def compare_revisions_for_change(
    qid: str,
    revisions: Sequence[dict[str, Any]],
    extractor: Callable[[dict[str, Any]], str | None],
    old_val: str,
    *,
    entity_fetcher: EntityFetcher = get_entity_data,
) -> str | None:
    """Return the editor of the latest revision that changed the value away from ``old_val``."""
    if len(revisions) < 2:
        return None

    editor: str | None = None
    prev_val = extractor(entity_fetcher(qid, revisions[0]["revid"]))
    for rev in revisions[1:]:
        new_val = extractor(entity_fetcher(qid, rev["revid"]))
        if prev_val == old_val and new_val and new_val != prev_val:
            editor = rev.get("user")
        prev_val = new_val
    return editor


def find_p703_removal_editor(
    qid: str,
    taxon_qid: str,
    since: datetime,
    *,
    revisions_fetcher: RevisionsFetcher = get_revisions,
    entity_fetcher: EntityFetcher = get_entity_data,
) -> str | None:
    """Find the editor who last removed ``P703`` link ``taxon_qid`` from ``qid`` since ``since``."""
    validate_qid(qid)
    validate_qid(taxon_qid)
    revisions = revisions_fetcher(qid, since)
    if len(revisions) < 2:
        return None

    editor: str | None = None
    prev_ids = extract_claim_ids(entity_fetcher(qid, revisions[0]["revid"]), "P703")
    for rev in revisions[1:]:
        new_ids = extract_claim_ids(entity_fetcher(qid, rev["revid"]), "P703")
        if taxon_qid in prev_ids and taxon_qid not in new_ids:
            editor = rev.get("user")
        prev_ids = new_ids
    return editor


def get_label_change_editor(
    qid: str,
    old_label: str,
    since: datetime,
    *,
    revisions_fetcher: RevisionsFetcher = get_revisions,
    entity_fetcher: EntityFetcher = get_entity_data,
) -> str | None:
    """Find the editor who changed the English label of ``qid`` from ``old_label``."""
    return compare_revisions_for_change(
        qid,
        revisions_fetcher(qid, since),
        extract_label,
        old_label,
        entity_fetcher=entity_fetcher,
    )


def get_smiles_change_editor(
    qid: str,
    old_smiles: str,
    since: datetime,
    *,
    revisions_fetcher: RevisionsFetcher = get_revisions,
    entity_fetcher: EntityFetcher = get_entity_data,
) -> str | None:
    """Find the Wikidata editor who changed a compound's SMILES (``P2017`` or ``P233``)."""
    return compare_revisions_for_change(
        qid,
        revisions_fetcher(qid, since),
        extract_smiles,
        old_smiles,
        entity_fetcher=entity_fetcher,
    )


def get_reference_label_change_editor(
    qid: str,
    old_label: str,
    since: datetime,
    *,
    revisions_fetcher: RevisionsFetcher = get_revisions,
    entity_fetcher: EntityFetcher = get_entity_data,
) -> str | None:
    """Find the editor who changed a reference's English label from ``old_label``."""
    return get_label_change_editor(
        qid,
        old_label,
        since,
        revisions_fetcher=revisions_fetcher,
        entity_fetcher=entity_fetcher,
    )
