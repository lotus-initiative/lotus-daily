"""SPARQL client execution, query builders, and defensive response parsers."""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.parse
from collections.abc import Mapping, Sequence
from typing import Any, cast

from SPARQLWrapper import JSON, SPARQLWrapper
from SPARQLWrapper.SPARQLExceptions import SPARQLWrapperException

from daily_lotus.http_client import RETRYABLE_STATUS_CODES, USER_AGENT, compute_backoff_delay, parse_retry_after
from daily_lotus.validation import DailyLotusError, is_valid_qid, is_valid_smiles, validate_qid, validate_smiles

__all__ = [
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_RETRY_DELAY",
    "DEFAULT_SPARQL_TIMEOUT",
    "DEPICT_TOOLKITS",
    "QLEVER_ENDPOINT",
    "SPARQL_PREFIXES",
    "WD_ENDPOINT",
    "WD_SCHOLARLY_ENDPOINT",
    "SparqlQueryError",
    "build_current_labels_query",
    "build_current_smiles_query",
    "build_depict_fallback_urls",
    "build_depict_url",
    "build_molecule_details_query",
    "build_occurrence_exists_query",
    "build_unthemed_candidate_query",
    "execute_sparql",
    "extract_bindings",
    "parse_candidate_qids",
    "parse_molecule_details_row",
]

logger = logging.getLogger(__name__)

QLEVER_ENDPOINT = "https://qlever.dev/api/wikidata"
WD_ENDPOINT = "https://query-next.wikidata.org/sparql"
WD_SCHOLARLY_ENDPOINT = "https://query-scholarly-next.wikidata.org/sparql"
DEFAULT_SPARQL_TIMEOUT = 45
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_DELAY = 2.0
DEPICT_TOOLKITS: tuple[str, ...] = ("cdk", "rdkit", "openbabel")

SPARQL_PREFIXES = """
PREFIX wd: <http://www.wikidata.org/entity/>
PREFIX wdt: <http://www.wikidata.org/prop/direct/>
PREFIX p: <http://www.wikidata.org/prop/>
PREFIX ps: <http://www.wikidata.org/prop/statement/>
PREFIX prov: <http://www.w3.org/ns/prov#>
PREFIX pr: <http://www.wikidata.org/prop/reference/>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>
PREFIX owl: <http://www.w3.org/2002/07/owl#>
PREFIX wikibase: <http://wikiba.se/ontology#>
""".strip()

_TRANSIENT_SPARQL_ERRORS = (
    urllib.error.HTTPError,
    urllib.error.URLError,
    TimeoutError,
    OSError,
    SPARQLWrapperException,
    ValueError,
    TypeError,
    json.JSONDecodeError,
)

_KINGDOM_EMOJIS: dict[str, str] = {
    "Q756": "🌿",
    "Q764": "🍄",
    "Q729": "🐛",
    "Q10876": "🦠",
}


class SparqlQueryError(DailyLotusError):
    """Raised when all SPARQL endpoints and retries fail."""

    def __init__(self) -> None:
        super().__init__("All SPARQL endpoints failed after retries.")


def _resolve_timeout(timeout: int | None) -> int:
    if timeout is not None:
        return timeout
    raw = os.getenv("SPARQL_TIMEOUT")
    if not raw:
        return DEFAULT_SPARQL_TIMEOUT
    try:
        parsed = int(raw)
    except ValueError:
        return DEFAULT_SPARQL_TIMEOUT
    return parsed if parsed > 0 else DEFAULT_SPARQL_TIMEOUT


def _order_endpoint_queries(endpoint_queries: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
    ordered = list(endpoint_queries)
    override = os.getenv("SPARQL_ENDPOINT", "").strip()
    if not override or not ordered:
        return ordered

    for index, (endpoint, query) in enumerate(ordered):
        if endpoint == override:
            return [(endpoint, query), *ordered[:index], *ordered[index + 1 :]]

    host = (urllib.parse.urlparse(override).hostname or "").lower()
    is_wikidata = host == "wikidata.org" or host.endswith(".wikidata.org")
    default_query = ordered[-1][1] if is_wikidata else ordered[0][1]
    return [(override, default_query), *ordered]


def _execute_wrapper_query(wrapper_cls: Any, endpoint: str, query: str, timeout: int) -> dict[str, Any]:
    sparql = wrapper_cls(endpoint)
    sparql.addCustomHttpHeader("User-Agent", USER_AGENT)
    sparql.setTimeout(timeout)
    sparql.setQuery(query)
    sparql.setReturnFormat(JSON)
    result = sparql.query().convert()
    if not isinstance(result, dict):
        raise TypeError(endpoint)
    return cast(dict[str, Any], result)


def _extract_http_retry_after(exc: Exception) -> tuple[bool, float | None]:
    if not isinstance(exc, urllib.error.HTTPError):
        return True, None
    if exc.code not in RETRYABLE_STATUS_CODES:
        return False, None
    header = exc.headers.get("Retry-After") if exc.headers is not None else None
    return True, parse_retry_after(header)


def _query_single_endpoint(
    endpoint: str,
    query: str,
    *,
    timeout: int,
    max_retries: int,
    retry_delay: float,
    wrapper_cls: Any = SPARQLWrapper,
) -> tuple[dict[str, Any] | None, Exception | None]:
    attempts = max(1, max_retries)
    last_exc: Exception | None = None
    for attempt in range(attempts):
        try:
            return _execute_wrapper_query(wrapper_cls, endpoint, query, timeout), None
        except _TRANSIENT_SPARQL_ERRORS as exc:
            last_exc = exc
            retryable, retry_after = _extract_http_retry_after(exc)
            logger.warning(
                "SPARQL query failed on %s (attempt %d/%d): %s",
                endpoint,
                attempt + 1,
                attempts,
                exc,
            )
            if not retryable or attempt + 1 >= attempts:
                break
            delay = compute_backoff_delay(attempt, retry_delay, retry_after=retry_after)
            if delay > 0:
                time.sleep(delay)
    return None, last_exc


def execute_sparql(
    endpoint_queries: Sequence[tuple[str, str]],
    *,
    timeout: int | None = None,
    max_retries: int = DEFAULT_MAX_RETRIES,
    retry_delay: float = DEFAULT_RETRY_DELAY,
    wrapper_cls: Any = SPARQLWrapper,
) -> dict[str, Any]:
    """Execute a SPARQL query across ordered endpoints with retries and fallback."""
    resolved_timeout = _resolve_timeout(timeout)
    last_exc: Exception | None = None
    for endpoint, query in _order_endpoint_queries(endpoint_queries):
        result, exc = _query_single_endpoint(
            endpoint,
            query,
            timeout=resolved_timeout,
            max_retries=max_retries,
            retry_delay=retry_delay,
            wrapper_cls=wrapper_cls,
        )
        if result is not None:
            return result
        if exc is not None:
            last_exc = exc
    raise SparqlQueryError() from last_exc


def build_depict_url(smiles: str, *, toolkit: str = "cdk") -> str:
    """Build the 2D depiction URL for a validated SMILES string."""
    validated_smiles = validate_smiles(smiles)
    safe_toolkit = urllib.parse.quote(toolkit)
    return (
        f"https://dev.api.naturalproducts.net/latest/depict/2D?"
        f"smiles={urllib.parse.quote(validated_smiles)}&width=300&height=200"
        f"&toolkit={safe_toolkit}&rotate=0&CIP=false&unicolor=false"
    )


def build_depict_fallback_urls(smiles: str) -> tuple[str, ...]:
    """Build ordered 2D depiction URLs across cheminformatics toolkits for fallback."""
    return tuple(build_depict_url(smiles, toolkit=toolkit) for toolkit in DEPICT_TOOLKITS)


def build_unthemed_candidate_query() -> str:
    """Build the default SPARQL query selecting candidate compound QIDs."""
    return f"""
        {SPARQL_PREFIXES}
        SELECT DISTINCT ?compound WHERE {{
          ?compound wdt:P703 ?taxon ;
                    wdt:P233 [] .
          ?taxon wdt:P18 ?image .
        }}
        LIMIT 500000
        """


def build_molecule_details_query(
    qid: str,
    *,
    use_scholarly_service: bool,
    theme_clause: str = "",
) -> str:
    """Build the SPARQL query fetching occurrence, taxon, reference, and SMILES details."""
    safe_qid = validate_qid(qid)
    if use_scholarly_service:
        ref_block = f"""SERVICE <{WD_SCHOLARLY_ENDPOINT}> {{
        ?reference rdfs:label ?referenceLabel . FILTER (lang(?referenceLabel) = "en")
      }}"""
    else:
        ref_block = '?reference rdfs:label ?referenceLabel . FILTER (lang(?referenceLabel) = "en")'

    return f"""
    {SPARQL_PREFIXES}
    SELECT DISTINCT ?compoundLabel ?compound ?taxon ?taxonLabel ?reference ?referenceLabel ?smiles ?taxon_image ?kingdom ?kingdomLabel WHERE {{
      VALUES ?compound {{wd:{safe_qid}}}
      OPTIONAL {{ ?compound wdt:P233 ?smiles_c . }}
      OPTIONAL {{ ?compound wdt:P2017 ?smiles_i . }}
      BIND(COALESCE(?smiles_i, ?smiles_c) AS ?smiles)
      FILTER(BOUND(?smiles))
      ?compound p:P703 ?statement .
      ?statement a wikibase:BestRank ;
                 ps:P703 ?taxon ;
                 prov:wasDerivedFrom ?refnode .
      ?refnode pr:P248 ?reference .
      ?taxon wdt:P18 ?taxon_image .
      ?taxon wdt:P171* ?kingdom .
      FILTER(
        ?kingdom IN (
          wd:Q729,   # Animalia
          wd:Q756,   # Plantae
          wd:Q764,   # Fungi
          wd:Q10876  # Bacteria (domain, not kingdom)
        )
      )
      ?kingdom rdfs:label ?kingdomLabel . FILTER (lang(?kingdomLabel) = "en")
      ?compound rdfs:label ?compoundLabel . FILTER (lang(?compoundLabel) = "en")
      ?taxon rdfs:label ?taxonLabel . FILTER (lang(?taxonLabel) = "en")
      {ref_block}
      {theme_clause}
    }}
    """


def build_current_smiles_query(compound_qid: str) -> str:
    """Build the SPARQL query fetching a compound's current SMILES."""
    safe_qid = validate_qid(compound_qid)
    return f"""
    {SPARQL_PREFIXES}
    SELECT ?smiles WHERE {{
      OPTIONAL {{ wd:{safe_qid} wdt:P2017 ?smiles_i . }}
      OPTIONAL {{ wd:{safe_qid} wdt:P233 ?smiles_c . }}
      BIND(COALESCE(?smiles_i, ?smiles_c) AS ?smiles)
    }}
    LIMIT 1
    """


def build_occurrence_exists_query(compound_qid: str, taxon_qid: str) -> str:
    """Build the SPARQL ASK query checking whether a ``P703`` statement still exists.

    Statements of any rank count, and redirects left by merged items are followed,
    because neither a rank change nor a merge removes the statement.
    """
    safe_compound = validate_qid(compound_qid)
    safe_taxon = validate_qid(taxon_qid)
    return f"""
    {SPARQL_PREFIXES}
    ASK {{
      wd:{safe_compound} owl:sameAs* ?compound .
      wd:{safe_taxon} owl:sameAs* ?taxon .
      ?compound p:P703/ps:P703 ?taxon .
    }}
    """


def build_current_labels_query(compound_qid: str, taxon_qid: str, reference_qid: str) -> str:
    """Build the SPARQL query fetching current English labels for occurrence entities."""
    safe_compound = validate_qid(compound_qid)
    safe_taxon = validate_qid(taxon_qid)
    safe_reference = validate_qid(reference_qid)
    return f"""
    {SPARQL_PREFIXES}
    SELECT ?compoundLabel ?taxonLabel ?referenceLabel WHERE {{
      OPTIONAL {{ wd:{safe_compound} rdfs:label ?compoundLabel . FILTER(LANG(?compoundLabel) = "en") }}
      OPTIONAL {{ wd:{safe_taxon} rdfs:label ?taxonLabel . FILTER(LANG(?taxonLabel) = "en") }}
      SERVICE <{WD_SCHOLARLY_ENDPOINT}> {{
        OPTIONAL {{ wd:{safe_reference} rdfs:label ?referenceLabel . FILTER(LANG(?referenceLabel) = "en") }}
      }}
    }}
    """


def extract_bindings(raw: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Safely extract dictionary binding rows from a SPARQL JSON payload."""
    results = raw.get("results")
    if not isinstance(results, Mapping):
        return []
    bindings = results.get("bindings")
    if not isinstance(bindings, list):
        return []
    return [row for row in bindings if isinstance(row, dict)]


def _binding_value(row: Mapping[str, Any], field: str) -> str:
    entry = row.get(field)
    if not isinstance(entry, Mapping):
        return ""
    value = entry.get("value")
    return str(value) if value is not None else ""


def _binding_qid(row: Mapping[str, Any], field: str) -> str:
    value = _binding_value(row, field)
    if not value:
        return "unknown"
    qid = value.rsplit("/", 1)[-1]
    return qid if is_valid_qid(qid) else "unknown"


def parse_candidate_qids(raw: Mapping[str, Any]) -> list[str]:
    """Parse valid Wikidata compound QIDs from a SPARQL candidate query response."""
    qids: list[str] = []
    for row in extract_bindings(raw):
        qid = _binding_qid(row, "compound")
        if is_valid_qid(qid):
            qids.append(qid)
    return qids


def parse_molecule_details_row(row: Mapping[str, Any]) -> dict[str, str] | None:
    """Validate and normalize a single SPARQL binding row into an occurrence dictionary."""
    compound = _binding_value(row, "compoundLabel")
    compound_qid = _binding_qid(row, "compound")
    taxon = _binding_value(row, "taxonLabel")
    taxon_qid = _binding_qid(row, "taxon")
    smiles = _binding_value(row, "smiles")

    if not compound or not taxon or not is_valid_qid(compound_qid) or not is_valid_qid(taxon_qid):
        return None
    if not is_valid_smiles(smiles):
        return None

    kingdom_qid = _binding_qid(row, "kingdom")
    return {
        "compound": compound,
        "compound_qid": compound_qid,
        "taxon": taxon,
        "taxon_qid": taxon_qid,
        "reference": _binding_value(row, "referenceLabel") or "an unknown reference",
        "reference_qid": _binding_qid(row, "reference"),
        "smiles": smiles,
        "image_url": build_depict_url(smiles),
        "taxon_image_url": _binding_value(row, "taxon_image"),
        "taxon_emoji": _KINGDOM_EMOJIS.get(kingdom_qid, "🧬"),
        "kingdom_label": _binding_value(row, "kingdomLabel"),
    }
