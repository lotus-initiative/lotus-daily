from __future__ import annotations

from typing import Any

import pytest
from rdflib import Graph

from daily_lotus import counter, sparql, themes, wikidata_query

_SAMPLE_PAYLOAD: dict[str, Any] = {
    "results": {
        "bindings": [
            {
                "compound": {"value": "http://www.wikidata.org/entity/Q60235"},
                "compoundLabel": {"value": "caffeine"},
                "taxon": {"value": "http://www.wikidata.org/entity/Q101815"},
                "taxonLabel": {"value": "Camellia sinensis"},
                "reference": {"value": "http://www.wikidata.org/entity/Q104247570"},
                "referenceLabel": {"value": "Example paper"},
                "smiles": {"value": "Cn1c(=O)c2c(ncn2C)n(C)c1=O"},
                "taxon_image": {"value": "http://commons.wikimedia.org/wiki/Special:FilePath/Csinensis.jpg"},
                "kingdom": {"value": "http://www.wikidata.org/entity/Q756"},
                "kingdomLabel": {"value": "plant"},
            },
        ],
    },
}


class _FakeQueryResult:
    def __init__(self, result: dict[str, Any]) -> None:
        self._result = result

    def convert(self) -> dict[str, Any]:
        return self._result


def _install_wdqs_fallback_wrapper(monkeypatch: Any) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []

    class FakeSPARQLWrapper:
        def __init__(self, endpoint: str) -> None:
            self.endpoint = endpoint
            self.query_text = ""

        def addCustomHttpHeader(self, name: str, value: str) -> None:
            pass

        def setTimeout(self, timeout: int) -> None:
            pass

        def setQuery(self, query: str) -> None:
            self.query_text = query

        def setReturnFormat(self, fmt: str) -> None:
            pass

        def query(self) -> _FakeQueryResult:
            calls.append((self.endpoint, self.query_text))
            if self.endpoint == wikidata_query.QLEVER_ENDPOINT:
                raise TimeoutError
            return _FakeQueryResult(_SAMPLE_PAYLOAD)

    monkeypatch.setattr(wikidata_query, "SPARQLWrapper", FakeSPARQLWrapper)
    return calls


def test_uses_wdqs_v2_endpoints_in_queries(monkeypatch: Any) -> None:
    monkeypatch.delenv("SPARQL_ENDPOINT", raising=False)
    assert wikidata_query.WD_ENDPOINT == "https://query-next.wikidata.org/sparql"
    assert wikidata_query.WD_SCHOLARLY_ENDPOINT == "https://query-scholarly-next.wikidata.org/sparql"

    calls = _install_wdqs_fallback_wrapper(monkeypatch)
    freshest = themes.get_theme("freshest")
    details = wikidata_query.get_molecule_details("Q60235", max_retries=1, retry_delay=0.0)
    labels = wikidata_query.fetch_current_labels("Q60235", "Q101815", "Q104247570")
    candidates = wikidata_query.get_candidate_qids(theme=freshest, max_retries=1, retry_delay=0.0)
    themed_details = wikidata_query.get_molecule_details(
        "Q60235",
        theme=freshest,
        max_retries=1,
        retry_delay=0.0,
    )

    assert details is not None
    assert labels["reference_label"] == "Example paper"
    assert candidates == ["Q60235"]
    assert themed_details is not None

    qlever_queries = [query for endpoint, query in calls if endpoint == wikidata_query.QLEVER_ENDPOINT]
    wd_calls = [(endpoint, query) for endpoint, query in calls if endpoint != wikidata_query.QLEVER_ENDPOINT]

    assert len(qlever_queries) == 3
    for query in qlever_queries:
        assert "SERVICE <" not in query
        assert "https://query.wikidata.org/sparql" not in query
        assert "https://query-scholarly.wikidata.org/sparql" not in query

    assert len(wd_calls) == 4
    for endpoint, query in wd_calls:
        assert endpoint == "https://query-next.wikidata.org/sparql"
        assert "https://query-scholarly-next.wikidata.org/sparql" in query
        assert "https://query-scholarly.wikidata.org/sparql" not in query
        assert "https://query.wikidata.org/sparql" not in query


_WIKIDATA_TURTLE = f"""
{sparql.SPARQL_PREFIXES}
PREFIX owl: <http://www.w3.org/2002/07/owl#>
PREFIX wikibase: <http://wikiba.se/ontology#>

wd:Q756 rdfs:label "plant"@en .
wd:Q900 rdfs:label "Paper"@en .
"""


def _taxon(qid: str) -> str:
    return f"""
    wd:{qid} rdfs:label "Taxon {qid}"@en ; wdt:P171 wd:Q756 ; wdt:P18 <http://example.org/{qid}.jpg> .
    """


def _occurrence(compound: str, taxon: str, rank: str = "Normal") -> str:
    statement = f"<http://example.org/{compound}-{taxon}>"
    truthy = "" if rank == "Deprecated" else f"wd:{compound} wdt:P703 wd:{taxon} . {statement} a wikibase:BestRank ."
    return f"""
    wd:{compound} p:P703 {statement} .
    {statement} ps:P703 wd:{taxon} ; wikibase:rank wikibase:{rank}Rank ;
        prov:wasDerivedFrom [ pr:P248 wd:Q900 ] .
    {truthy}
    """


def _install_graph(monkeypatch: Any, turtle: str) -> None:
    graph = Graph().parse(data=_WIKIDATA_TURTLE + turtle, format="turtle")

    def query_graph(endpoint_queries: Any, **kwargs: Any) -> dict[str, Any]:
        result = graph.query(endpoint_queries[0][1])
        if result.type == "ASK":
            return {"boolean": result.askAnswer}
        rows = [{str(key): {"value": str(value)} for key, value in row.items()} for row in result.bindings]
        return {"results": {"bindings": rows}}

    monkeypatch.setattr(wikidata_query, "execute_sparql", query_graph)
    monkeypatch.setattr(counter, "execute_sparql", query_graph)


def test_details_exclude_deprecated_occurrences(monkeypatch: Any) -> None:
    compound = 'wd:Q1 rdfs:label "Compound"@en ; wdt:P233 "CCO" .'
    _install_graph(monkeypatch, compound + _taxon("Q2") + _occurrence("Q1", "Q2", rank="Deprecated"))
    assert wikidata_query.get_molecule_details("Q1") is None


def test_details_can_select_every_taxon_of_a_widespread_compound(monkeypatch: Any) -> None:
    taxa = [f"Q{number}" for number in range(100, 130)]
    turtle = 'wd:Q1 rdfs:label "Compound"@en ; wdt:P233 "CCO" .'
    turtle += "".join(_taxon(taxon) + _occurrence("Q1", taxon) for taxon in taxa)
    _install_graph(monkeypatch, turtle)

    offered: list[dict[str, str]] = []
    monkeypatch.setattr(wikidata_query.secrets, "choice", lambda rows: offered.extend(rows) or rows[0])
    wikidata_query.get_molecule_details("Q1")
    assert {row["taxon_qid"] for row in offered} == set(taxa)


def test_total_counts_each_compound_taxon_pair_once(monkeypatch: Any) -> None:
    glucose = 'wd:Q1 wdt:P233 "C(C1C(C(C(C(O1)O)O)O)O)O", "OCC1OC(O)C(O)C(O)C1O" .'
    _install_graph(monkeypatch, glucose + _occurrence("Q1", "Q2") + _occurrence("Q1", "Q3"))
    assert counter.fetch_total_occurrences() == 2


@pytest.mark.parametrize(
    ("turtle", "exists"),
    [
        (_occurrence("Q1", "Q2"), True),
        (_occurrence("Q1", "Q2", rank="Deprecated"), True),
        ("wd:Q1 owl:sameAs wd:Q10 ." + _occurrence("Q10", "Q2"), True),
        ("wd:Q2 owl:sameAs wd:Q20 ." + _occurrence("Q1", "Q20"), True),
        (_occurrence("Q1", "Q3"), False),
    ],
    ids=["listed", "deprecated", "compound-merged", "taxon-merged", "removed"],
)
def test_occurrence_exists_until_its_statement_is_removed(monkeypatch: Any, turtle: str, exists: bool) -> None:
    _install_graph(monkeypatch, turtle)
    assert wikidata_query.occurrence_still_exists("Q1", "Q2") is exists
