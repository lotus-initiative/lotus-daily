import io
import json
import urllib.error
from datetime import UTC, datetime
from email.message import Message
from typing import Any

import pytest

from daily_lotus import sparql, wikidata_query, wikidata_revisions
from daily_lotus.validation import InvalidQidError


def _http_error(code: int, *, retry_after: str | None = None) -> urllib.error.HTTPError:
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError(
        url="https://example.org/sparql",
        code=code,
        msg="err",
        hdrs=headers,
        fp=io.BytesIO(b""),
    )


def _make_wrapper_cls(handler: Any) -> type[Any]:
    class FakeResult:
        def __init__(self, payload: Any) -> None:
            self._payload = payload

        def convert(self) -> Any:
            return self._payload

    class FakeWrapper:
        def __init__(self, endpoint: str) -> None:
            self.endpoint = endpoint

        def addCustomHttpHeader(self, name: str, value: str) -> None:
            pass

        def setTimeout(self, timeout: int) -> None:
            pass

        def setQuery(self, query: str) -> None:
            pass

        def setReturnFormat(self, fmt: str) -> None:
            pass

        def query(self) -> FakeResult:
            return FakeResult(handler(self.endpoint))

    return FakeWrapper


def test_execute_sparql_http_400_fast_fallback(monkeypatch) -> None:
    calls: list[str] = []

    def handler(endpoint: str) -> Any:
        calls.append(endpoint)
        if endpoint == sparql.QLEVER_ENDPOINT:
            raise _http_error(400)
        return {"results": {"bindings": []}}

    monkeypatch.setattr(wikidata_query, "SPARQLWrapper", _make_wrapper_cls(handler))
    res = wikidata_query.execute_sparql(
        [(sparql.QLEVER_ENDPOINT, "SELECT 1"), (sparql.WD_ENDPOINT, "SELECT 2")],
        max_retries=3,
        retry_delay=0.0,
    )
    assert res == {"results": {"bindings": []}}
    assert calls == [sparql.QLEVER_ENDPOINT, sparql.WD_ENDPOINT]


def test_execute_sparql_retries_429_and_malformed_json(monkeypatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(sparql.time, "sleep", sleeps.append)
    attempts = 0

    def handler(endpoint: str) -> Any:
        nonlocal attempts
        attempts += 1
        if endpoint == sparql.QLEVER_ENDPOINT:
            if attempts == 1:
                raise _http_error(429, retry_after="3")
            return ["malformed-list-json"]
        if attempts == 4:
            raise json.JSONDecodeError("bad", "x", 0)
        return {"results": {"bindings": [{"ok": {"value": "1"}}]}}

    monkeypatch.setattr(wikidata_query, "SPARQLWrapper", _make_wrapper_cls(handler))
    res = wikidata_query.execute_sparql(
        [(sparql.QLEVER_ENDPOINT, "Q1"), (sparql.WD_ENDPOINT, "Q2")],
        max_retries=2,
        retry_delay=0.5,
    )
    assert res["results"]["bindings"][0]["ok"]["value"] == "1"
    assert sleeps[0] == 3.0


def test_extract_bindings_and_get_molecule_details_filter_malformed_rows(monkeypatch) -> None:
    assert sparql.extract_bindings({}) == []
    assert sparql.extract_bindings({"results": None}) == []
    assert sparql.extract_bindings({"results": {"bindings": "bad"}}) == []
    assert sparql.extract_bindings({"results": {"bindings": ["bad", {"ok": 1}]}}) == [{"ok": 1}]

    assert sparql.parse_candidate_qids({"results": {"bindings": [{"compound": {"value": "bad/not_a_qid"}}]}}) == []

    bad_row = {
        "compound": {"value": "http://www.wikidata.org/entity/Q10"},
        "compoundLabel": {"value": "Bad"},
        "taxon": {"value": "http://www.wikidata.org/entity/Q20"},
        "taxonLabel": {"value": "Taxon"},
        "smiles": {"value": "C(C"},
    }
    good_row = {
        "compound": {"value": "http://www.wikidata.org/entity/Q10"},
        "compoundLabel": {"value": "Caffeine"},
        "taxon": {"value": "http://www.wikidata.org/entity/Q20"},
        "taxonLabel": {"value": "Camellia sinensis"},
        "reference": {"value": "http://www.wikidata.org/entity/Q30"},
        "referenceLabel": {"value": "Paper"},
        "smiles": {"value": "Cn1c(=O)c2c(ncn2C)n(C)c1=O"},
        "taxon_image": {"value": "https://example.org/t.jpg"},
        "kingdom": {"value": "http://www.wikidata.org/entity/Q756"},
        "kingdomLabel": {"value": "plant"},
    }

    monkeypatch.setattr(wikidata_query, "execute_sparql", lambda *args, **kwargs: {"results": {"bindings": [bad_row]}})
    assert wikidata_query.get_molecule_details("Q10", max_retries=1, retry_delay=0.0) is None

    monkeypatch.setattr(
        wikidata_query,
        "execute_sparql",
        lambda *args, **kwargs: {"results": {"bindings": [bad_row, good_row]}},
    )
    details = wikidata_query.get_molecule_details("Q10", max_retries=1, retry_delay=0.0)
    assert details is not None
    assert details["compound"] == "Caffeine"
    assert "toolkit=cdk" in details["image_url"]


def test_wikidata_helpers_reject_invalid_qids() -> None:
    with pytest.raises(InvalidQidError):
        wikidata_query.get_molecule_details("Q1; DROP ALL")
    with pytest.raises(InvalidQidError):
        wikidata_query.fetch_current_smiles("not-a-qid")
    with pytest.raises(InvalidQidError):
        wikidata_query.occurrence_still_exists("Q1", "P703")
    with pytest.raises(InvalidQidError):
        wikidata_query.fetch_current_labels("Q1", "Q2", "bad")
    with pytest.raises(InvalidQidError):
        wikidata_query.get_revisions("Q0", datetime(2025, 1, 1, tzinfo=UTC))


def test_revision_comparison_caches_consecutive_entity_fetches() -> None:
    fetched_revids: list[int] = []
    entities: dict[int, dict[str, Any]] = {
        1: {
            "labels": {"en": {"value": "Old"}},
            "claims": {"P703": [{"mainsnak": {"datavalue": {"value": {"id": "Q2"}}}}]},
        },
        2: {
            "labels": {"en": {"value": "Old"}},
            "claims": {"P703": [{"mainsnak": {"datavalue": {"value": {"id": "Q2"}}}}]},
        },
        3: {"labels": {"en": {"value": "New"}}, "claims": {"P703": []}},
    }

    def fake_fetch(qid: str, revid: int) -> dict[str, Any]:
        fetched_revids.append(revid)
        return entities[revid]

    revs = [{"revid": 1}, {"revid": 2, "user": "Bob"}, {"revid": 3, "user": "Alice"}]
    editor = wikidata_revisions.compare_revisions_for_change(
        "Q1",
        revs,
        wikidata_revisions.extract_label,
        "Old",
        entity_fetcher=fake_fetch,
    )
    assert editor == "Alice"
    assert fetched_revids == [1, 2, 3]

    fetched_revids.clear()
    removal_editor = wikidata_revisions.find_p703_removal_editor(
        "Q1",
        "Q2",
        datetime(2025, 1, 1, tzinfo=UTC),
        revisions_fetcher=lambda qid, since: revs,
        entity_fetcher=fake_fetch,
    )
    assert removal_editor == "Alice"
    assert fetched_revids == [1, 2, 3]


def test_edit_is_attributed_to_the_latest_departure_from_the_old_state() -> None:
    present = {
        "labels": {"en": {"value": "Old"}},
        "claims": {"P703": [{"mainsnak": {"datavalue": {"value": {"id": "Q2"}}}}]},
    }
    entities: dict[int, dict[str, Any]] = {
        1: present,
        2: {"labels": {"en": {"value": "Vandalised"}}, "claims": {}},
        3: present,
        4: {"labels": {"en": {"value": "New"}}, "claims": {}},
    }
    revs = [
        {"revid": 1},
        {"revid": 2, "user": "Vandal"},
        {"revid": 3, "user": "Patroller"},
        {"revid": 4, "user": "Curator"},
    ]
    since = datetime(2025, 1, 1, tzinfo=UTC)
    fetchers = {"revisions_fetcher": lambda qid, since: revs, "entity_fetcher": lambda qid, revid: entities[revid]}

    assert wikidata_revisions.get_label_change_editor("Q1", "Old", since, **fetchers) == "Curator"
    assert wikidata_revisions.find_p703_removal_editor("Q1", "Q2", since, **fetchers) == "Curator"


def test_get_revisions_follows_continuation() -> None:
    def request_json(url: str, *, params: dict[str, str], **kwargs: Any) -> dict[str, Any]:
        if "rvcontinue" not in params:
            first = [{"revid": 2, "parentid": 1, "user": "A"}]
            return {"continue": {"rvcontinue": "next"}, "query": {"pages": [{"revisions": first}]}}
        return {"query": {"pages": [{"revisions": [{"revid": 3, "parentid": 2, "user": "B"}]}]}}

    revs = wikidata_revisions.get_revisions("Q1", datetime(2025, 1, 1, tzinfo=UTC), request_json=request_json)
    assert [rev["revid"] for rev in revs] == [1, 2, 3]


def _string_claim(value: Any) -> dict[str, Any]:
    return {"mainsnak": {"datavalue": {"value": value}}}


@pytest.mark.parametrize(
    ("claims", "expected"),
    [
        ({"P2017": [_string_claim("C[C@H](N)C(=O)O")], "P233": [_string_claim("CC(N)C(=O)O")]}, "C[C@H](N)C(=O)O"),
        ({"P2017": [{"mainsnak": {"snaktype": "somevalue"}}], "P233": [_string_claim("CCO")]}, "CCO"),
        ({"P2017": "broken", "P233": None}, None),
        ([], None),
    ],
)
def test_extract_smiles_prefers_isomeric_and_ignores_malformed_claims(claims: Any, expected: str | None) -> None:
    assert wikidata_revisions.extract_smiles({"claims": claims}) == expected


@pytest.mark.parametrize("data", [{}, {"labels": []}, {"labels": {"en": "x"}}, {"labels": {"en": {"value": 1}}}])
def test_extract_label_returns_none_for_malformed_payloads(data: dict[str, Any]) -> None:
    assert wikidata_revisions.extract_label(data) is None


@pytest.mark.parametrize(
    ("bindings", "expected"),
    [([{"smiles": {"value": "CCO"}}], "CCO"), ([{"smiles": {"value": "not a smiles"}}], ""), ([{}], ""), ([], "")],
)
def test_fetch_current_smiles_returns_empty_string_without_valid_smiles(
    monkeypatch,
    bindings: list[dict[str, Any]],
    expected: str,
) -> None:
    payload = {"results": {"bindings": bindings}}
    monkeypatch.setattr(wikidata_query, "SPARQLWrapper", _make_wrapper_cls(lambda endpoint: payload))

    assert wikidata_query.fetch_current_smiles("Q1") == expected


def test_fetch_current_labels_defaults_missing_labels_to_empty(monkeypatch) -> None:
    payload = {"results": {"bindings": [{"compoundLabel": {"value": "ethanol"}}]}}
    monkeypatch.setattr(wikidata_query, "SPARQLWrapper", _make_wrapper_cls(lambda endpoint: payload))

    assert wikidata_query.fetch_current_labels("Q1", "Q2", "Q3") == {
        "compound_label": "ethanol",
        "taxon_label": "",
        "reference_label": "",
    }
