"""Public facade for Wikidata SPARQL queries and revision-history lookups."""

from __future__ import annotations

import secrets
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any, cast

from SPARQLWrapper import SPARQLWrapper

from daily_lotus import sparql as _sparql
from daily_lotus import wikidata_revisions as _revisions
from daily_lotus.http_client import USER_AGENT, request_json_with_retry
from daily_lotus.sparql import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_RETRY_DELAY,
    DEFAULT_SPARQL_TIMEOUT,
    QLEVER_ENDPOINT,
    SPARQL_PREFIXES,
    WD_ENDPOINT,
    WD_SCHOLARLY_ENDPOINT,
    SparqlQueryError,
    build_current_labels_query,
    build_current_smiles_query,
    build_depict_fallback_urls,
    build_depict_url,
    build_molecule_details_query,
    build_occurrence_exists_query,
    build_unthemed_candidate_query,
    extract_bindings,
    parse_candidate_qids,
    parse_molecule_details_row,
)
from daily_lotus.themes import Theme, build_theme_candidate_query, build_theme_details_clause
from daily_lotus.validation import is_valid_smiles
from daily_lotus.wikidata_revisions import (
    extract_label,
    extract_smiles,
)

__all__ = [
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_RETRY_DELAY",
    "DEFAULT_SPARQL_TIMEOUT",
    "QLEVER_ENDPOINT",
    "SPARQL_PREFIXES",
    "USER_AGENT",
    "WD_ENDPOINT",
    "WD_SCHOLARLY_ENDPOINT",
    "SparqlQueryError",
    "build_depict_fallback_urls",
    "build_depict_url",
    "compare_revisions_for_change",
    "execute_sparql",
    "extract_label",
    "extract_smiles",
    "fetch_current_labels",
    "fetch_current_smiles",
    "find_p703_removal_editor",
    "get_candidate_qids",
    "get_claim_ids_from_revision",
    "get_entity_data",
    "get_label_change_editor",
    "get_label_from_revision",
    "get_molecule_details",
    "get_reference_label_change_editor",
    "get_revision_pairs",
    "get_revisions",
    "get_smiles_change_editor",
    "occurrence_still_exists",
]


def execute_sparql(
    endpoint_queries: Sequence[tuple[str, str]],
    *,
    timeout: int | None = None,
    max_retries: int = DEFAULT_MAX_RETRIES,
    retry_delay: float = DEFAULT_RETRY_DELAY,
) -> dict[str, Any]:
    """Execute a SPARQL query across ordered endpoints with retries and fallback."""
    return _sparql.execute_sparql(
        endpoint_queries,
        timeout=timeout,
        max_retries=max_retries,
        retry_delay=retry_delay,
        wrapper_cls=SPARQLWrapper,
    )


def get_candidate_qids(
    *,
    theme: Theme | None = None,
    max_retries: int = DEFAULT_MAX_RETRIES,
    retry_delay: float = DEFAULT_RETRY_DELAY,
) -> list[str]:
    """Fetch candidate compound QIDs that have a SMILES and a taxon with an image."""
    if theme is not None:
        endpoint_queries = [
            (QLEVER_ENDPOINT, build_theme_candidate_query(theme, use_scholarly_service=False)),
            (WD_ENDPOINT, build_theme_candidate_query(theme, use_scholarly_service=True)),
        ]
    else:
        query = build_unthemed_candidate_query()
        endpoint_queries = [(QLEVER_ENDPOINT, query), (WD_ENDPOINT, query)]

    raw = execute_sparql(endpoint_queries, max_retries=max_retries, retry_delay=retry_delay)
    return parse_candidate_qids(raw)


def get_molecule_details(
    qid: str,
    *,
    theme: Theme | None = None,
    max_retries: int = DEFAULT_MAX_RETRIES,
    retry_delay: float = DEFAULT_RETRY_DELAY,
) -> dict[str, str] | None:
    """Fetch occurrence, taxon, reference, and valid structure details for a compound."""
    qlever_clause = build_theme_details_clause(theme, use_scholarly_service=False) if theme is not None else ""
    wdqs_clause = build_theme_details_clause(theme, use_scholarly_service=True) if theme is not None else ""
    qlever_query = build_molecule_details_query(qid, use_scholarly_service=False, theme_clause=qlever_clause)
    wdqs_query = build_molecule_details_query(qid, use_scholarly_service=True, theme_clause=wdqs_clause)

    raw = execute_sparql(
        [(QLEVER_ENDPOINT, qlever_query), (WD_ENDPOINT, wdqs_query)],
        max_retries=max_retries,
        retry_delay=retry_delay,
    )
    valid_rows = [parsed for row in extract_bindings(raw) if (parsed := parse_molecule_details_row(row)) is not None]
    if not valid_rows:
        return None
    return secrets.choice(valid_rows)


def _request_json_with_retry(
    url: str,
    *,
    params: dict[str, str] | None = None,
    max_retries: int = DEFAULT_MAX_RETRIES,
    retry_delay: float = DEFAULT_RETRY_DELAY,
    timeout: int = 10,
) -> dict[str, Any]:
    return request_json_with_retry(
        url,
        params=params,
        max_retries=max_retries,
        retry_delay=retry_delay,
        timeout=timeout,
    )


def get_revisions(qid: str, since: datetime) -> list[dict[str, Any]]:
    """Fetch Wikidata revisions for ``qid`` since ``since``."""
    return _revisions.get_revisions(qid, since, request_json=_request_json_with_retry)


def get_entity_data(qid: str, revid: int) -> dict[str, Any]:
    """Fetch Wikidata entity JSON for ``qid`` at ``revid``."""
    return _revisions.get_entity_data(qid, revid, request_json=_request_json_with_retry)


def get_label_from_revision(qid: str, revid: int) -> str | None:
    """Fetch the English label of ``qid`` at ``revid``."""
    return _revisions.get_label_from_revision(qid, revid, entity_fetcher=get_entity_data)


def get_claim_ids_from_revision(qid: str, revid: int, prop: str) -> set[str]:
    """Fetch target QIDs for claim property ``prop`` on ``qid`` at ``revid``."""
    return _revisions.get_claim_ids_from_revision(qid, revid, prop, entity_fetcher=get_entity_data)


def get_revision_pairs(qid: str, since: datetime) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Return consecutive revision pairs for ``qid`` since ``since``."""
    return _revisions.get_revision_pairs(qid, since, revisions_fetcher=get_revisions)


def compare_revisions_for_change(
    qid: str,
    revisions: Sequence[dict[str, Any]],
    extractor: Callable[[dict[str, Any]], str | None],
    old_val: str,
) -> str | None:
    """Scan adjacent revisions for a value change and return the responsible editor."""
    return _revisions.compare_revisions_for_change(
        qid,
        revisions,
        extractor,
        old_val,
        entity_fetcher=get_entity_data,
    )


def find_p703_removal_editor(qid: str, taxon_qid: str, since: datetime) -> str | None:
    """Find the editor who removed ``P703`` link ``taxon_qid`` from ``qid``."""
    return _revisions.find_p703_removal_editor(
        qid,
        taxon_qid,
        since,
        revisions_fetcher=get_revisions,
        entity_fetcher=get_entity_data,
    )


def get_label_change_editor(qid: str, old_label: str, since: datetime) -> str | None:
    """Find the editor who changed the English label of ``qid`` from ``old_label``."""
    return _revisions.get_label_change_editor(
        qid,
        old_label,
        since,
        revisions_fetcher=get_revisions,
        entity_fetcher=get_entity_data,
    )


def get_smiles_change_editor(qid: str, old_smiles: str, since: datetime) -> str | None:
    """Find the Wikidata editor who changed a compound's SMILES (``P2017`` or ``P233``)."""
    return _revisions.get_smiles_change_editor(
        qid,
        old_smiles,
        since,
        revisions_fetcher=get_revisions,
        entity_fetcher=get_entity_data,
    )


def get_reference_label_change_editor(qid: str, old_label: str, since: datetime) -> str | None:
    """Find the editor who changed a reference's English label from ``old_label``."""
    return _revisions.get_reference_label_change_editor(
        qid,
        old_label,
        since,
        revisions_fetcher=get_revisions,
        entity_fetcher=get_entity_data,
    )


def fetch_current_smiles(compound_qid: str) -> str:
    """Fetch the current preferred valid SMILES (``P2017`` else ``P233``) from Wikidata."""
    query = build_current_smiles_query(compound_qid)
    raw = execute_sparql([(WD_ENDPOINT, query)])
    bindings = extract_bindings(raw)
    if not bindings:
        return ""
    candidate = str(bindings[0].get("smiles", {}).get("value", ""))
    return candidate if is_valid_smiles(candidate) else ""


def occurrence_still_exists(compound_qid: str, taxon_qid: str) -> bool:
    """Return ``True`` when the ``P703`` link between compound and taxon still exists."""
    query = build_occurrence_exists_query(compound_qid, taxon_qid)
    result = execute_sparql([(WD_ENDPOINT, query)])
    return cast(bool, result.get("boolean", False))


def fetch_current_labels(compound_qid: str, taxon_qid: str, reference_qid: str) -> dict[str, str]:
    """Fetch current English labels for compound, taxon, and reference QIDs."""
    query = build_current_labels_query(compound_qid, taxon_qid, reference_qid)
    raw = execute_sparql([(WD_ENDPOINT, query)])
    bindings = extract_bindings(raw)
    if not bindings:
        return {"compound_label": "", "taxon_label": "", "reference_label": ""}
    row = bindings[0]
    return {
        "compound_label": str(row.get("compoundLabel", {}).get("value", "")),
        "taxon_label": str(row.get("taxonLabel", {}).get("value", "")),
        "reference_label": str(row.get("referenceLabel", {}).get("value", "")),
    }
