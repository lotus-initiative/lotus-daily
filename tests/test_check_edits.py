import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import requests
from mastodon.errors import MastodonNetworkError

from daily_lotus import check_edits, log, mastodon_client, wikidata_query
from daily_lotus.log import PostRecord


def test_extract_smiles_prefers_p2017_over_p233() -> None:
    both = {
        "claims": {
            "P2017": [{"mainsnak": {"datavalue": {"value": "C[C@H](O)CC"}}}],
            "P233": [{"mainsnak": {"datavalue": {"value": "CC(O)CC"}}}],
        },
    }
    canonical_only = {
        "claims": {
            "P233": [{"mainsnak": {"datavalue": {"value": "CCO"}}}],
        },
    }
    empty: dict[str, Any] = {"claims": {}}

    assert wikidata_query.extract_smiles(both) == "C[C@H](O)CC"
    assert wikidata_query.extract_smiles(canonical_only) == "CCO"
    assert wikidata_query.extract_smiles(empty) is None


def test_get_revisions_passes_rvstart_and_prepends_parentid(monkeypatch) -> None:
    captured_params: dict[str, str] = {}

    def fake_request(url: str, *, params: dict[str, str] | None = None, **kwargs: Any) -> dict[str, Any]:
        assert params is not None
        captured_params.update(params)
        return {
            "query": {
                "pages": [
                    {
                        "revisions": [
                            {"revid": 200, "parentid": 199, "user": "Curator", "timestamp": "2025-05-01T10:00:00Z"},
                        ],
                    },
                ],
            },
        }

    monkeypatch.setattr(wikidata_query, "_request_json_with_retry", fake_request)

    revs = wikidata_query.get_revisions("Q1", datetime(2025, 5, 1, 8, 0, 0, tzinfo=UTC))
    assert captured_params["rvstart"] == "2025-05-01T08:00:00Z"
    assert [r["revid"] for r in revs] == [199, 200]


def test_get_smiles_change_editor_handles_p233_p2017_and_upgrade(monkeypatch) -> None:
    revisions = [
        {"revid": 10},
        {"revid": 11, "user": "ChemCurator"},
    ]
    entity_by_rev = {
        10: {"claims": {"P233": [{"mainsnak": {"datavalue": {"value": "CC(O)CC"}}}]}},
        11: {
            "claims": {
                "P233": [{"mainsnak": {"datavalue": {"value": "CC(O)CC"}}}],
                "P2017": [{"mainsnak": {"datavalue": {"value": "C[C@H](O)CC"}}}],
            },
        },
    }

    monkeypatch.setattr(wikidata_query, "get_revisions", lambda qid, since: revisions)
    monkeypatch.setattr(wikidata_query, "get_entity_data", lambda qid, revid: entity_by_rev[revid])

    editor = wikidata_query.get_smiles_change_editor("Q1", "CC(O)CC", datetime(2025, 5, 1, tzinfo=UTC))
    assert editor == "ChemCurator"


def test_process_entry_detects_signed_smiles_change_and_attaches_depiction(monkeypatch) -> None:
    posted_calls: list[dict[str, Any]] = []

    monkeypatch.setattr(check_edits, "occurrence_still_exists", lambda c, t: True)
    monkeypatch.setattr(
        check_edits,
        "fetch_current_labels",
        lambda c, t, r: {"compound_label": "Verbenone", "taxon_label": "Artemisia", "reference_label": "Paper"},
    )
    monkeypatch.setattr(check_edits, "fetch_current_smiles", lambda c: "C[C@H]1CC1")
    monkeypatch.setattr(check_edits, "get_smiles_change_editor", lambda qid, old, since: "LotusCurator")
    monkeypatch.setattr(
        check_edits,
        "post_to_mastodon",
        lambda msg, **kwargs: posted_calls.append({"msg": msg, **kwargs}) or {"id": "999"},
    )

    entry: PostRecord = {
        "compound_qid": "Q1",
        "taxon_qid": "Q2",
        "reference_qid": "Q3",
        "compound_label": "Verbenone",
        "compound_label_last_checked": "Verbenone",
        "taxon_label": "Artemisia",
        "taxon_label_last_checked": "Artemisia",
        "reference_label": "Paper",
        "reference_label_last_checked": "Paper",
        "toot_id": "111",
        "timestamp": "2025-05-01T00:00:00+00:00",
        "last_reply_timestamp": "2025-05-01T00:00:00+00:00",
        "p703_exists_last_checked": True,
        "smiles": "CC1CC1",
        "smiles_last_checked": "CC1CC1",
    }

    changed = check_edits.process_entry(entry, dry_run=False)
    assert changed is True
    assert entry["smiles_last_checked"] == "C[C@H]1CC1"
    assert len(posted_calls) == 1
    assert "• SMILES changed: “CC1CC1” → “C[C@H]1CC1”" in posted_calls[0]["msg"]
    assert "LotusCurator" in posted_calls[0]["msg"]
    assert posted_calls[0]["in_reply_to_id"] == "111"
    assert "C%5BC%40H%5D1CC1" in posted_calls[0]["image_url"]
    assert "Verbenone" in posted_calls[0]["image_alt_text"]


def test_legacy_entry_baselines_smiles_without_posting(monkeypatch, tmp_path: Path) -> None:
    log_path = tmp_path / "posted_log_extended.json"
    legacy_entry: dict[str, Any] = {
        "compound_qid": "Q1",
        "taxon_qid": "Q2",
        "reference_qid": "Q3",
        "compound_label": "Verbenone",
        "compound_label_last_checked": "Verbenone",
        "taxon_label": "Artemisia",
        "taxon_label_last_checked": "Artemisia",
        "reference_label": "Paper",
        "reference_label_last_checked": "Paper",
        "toot_id": "111",
        "timestamp": "2025-05-01T00:00:00+00:00",
        "last_reply_timestamp": "2025-05-01T00:00:00+00:00",
        "p703_exists_last_checked": True,
    }
    log_path.write_text(json.dumps([legacy_entry]), encoding="utf-8")

    monkeypatch.setattr(check_edits, "LOG_FILE", log_path)
    monkeypatch.setattr(check_edits, "occurrence_still_exists", lambda c, t: True)
    monkeypatch.setattr(
        check_edits,
        "fetch_current_labels",
        lambda c, t, r: {"compound_label": "Verbenone", "taxon_label": "Artemisia", "reference_label": "Paper"},
    )
    monkeypatch.setattr(check_edits, "fetch_current_smiles", lambda c: "CC1=CC(=O)C2CC1C2(C)C")

    post_calls: list[str] = []
    monkeypatch.setattr(check_edits, "post_to_mastodon", lambda msg, **kwargs: post_calls.append(msg))

    check_edits.check_edits(dry_run=False)
    assert post_calls == []
    saved = json.loads(log_path.read_text(encoding="utf-8"))
    assert saved[0]["smiles_last_checked"] == "CC1=CC(=O)C2CC1C2(C)C"


def test_edit_scan_keeps_daily_post_recorded_during_scan(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    log.record_post_extended("Q1", "Q2", "Q3", "Legacy compound", "Legacy taxon", "Legacy reference", "111")
    monkeypatch.setattr(check_edits, "occurrence_still_exists", lambda compound, taxon: True)
    monkeypatch.setattr(
        check_edits,
        "fetch_current_labels",
        lambda compound, taxon, reference: {
            "compound_label": "Legacy compound",
            "taxon_label": "Legacy taxon",
            "reference_label": "Legacy reference",
        },
    )

    def fetch_structure_while_daily_post_is_recorded(compound: str) -> str:
        log.record_post_extended("Q4", "Q5", "Q6", "Daily compound", "Daily taxon", "Daily reference", "222")
        return "CCO"

    monkeypatch.setattr(check_edits, "fetch_current_smiles", fetch_structure_while_daily_post_is_recorded)
    check_edits.check_edits()

    saved = {entry["toot_id"]: entry for entry in log.load_extended_log()}
    assert saved["111"]["smiles_last_checked"] == "CCO"
    assert saved["222"]["compound_qid"] == "Q4"
    assert log.was_posted("Q4", "Q5")


def test_edit_scan_retries_unconfirmed_reply_after_saving_another_entry(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    log.record_post_extended("Q1", "Q2", "Q3", "Old name", "Taxon", "Paper", "111", smiles="CC")
    log.record_post_extended("Q4", "Q5", "Q6", "Legacy compound", "Taxon", "Paper", "222")
    original_checkpoint = log.load_extended_log()[0]["last_reply_timestamp"]
    monkeypatch.setattr(check_edits, "occurrence_still_exists", lambda compound, taxon: True)
    monkeypatch.setattr(
        check_edits,
        "fetch_current_labels",
        lambda compound, taxon, reference: {
            "compound_label": "New name" if compound == "Q1" else "Legacy compound",
            "taxon_label": "Taxon",
            "reference_label": "Paper",
        },
    )
    monkeypatch.setattr(check_edits, "get_label_change_editor", lambda *args: "Curator")
    monkeypatch.setattr(check_edits, "fetch_current_smiles", lambda compound: "CC")
    monkeypatch.setattr(mastodon_client.time, "sleep", lambda seconds: None)
    accepted: dict[str, str] = {}
    can_confirm = False

    class FakeMastodon:
        def status_post(
            self,
            message: str,
            *,
            in_reply_to_id: str,
            idempotency_key: str | None = None,
            **kwargs: object,
        ) -> dict[str, str]:
            assert in_reply_to_id == "111"
            status_id = accepted.setdefault(idempotency_key or str(len(accepted)), str(len(accepted) + 1))
            if not can_confirm:
                raise MastodonNetworkError
            return {"id": status_id}

    monkeypatch.setattr(mastodon_client, "get_client", FakeMastodon)
    check_edits.check_edits()

    failed, legacy = log.load_extended_log()
    assert failed["compound_label_last_checked"] == "Old name"
    assert failed["last_reply_timestamp"] == original_checkpoint
    assert legacy["smiles_last_checked"] == "CC"

    can_confirm = True
    check_edits.check_edits()

    confirmed, _ = log.load_extended_log()
    assert confirmed["compound_label_last_checked"] == "New name"
    assert confirmed["last_reply_timestamp"] != original_checkpoint
    assert len(accepted) == 1


def test_format_unified_summary_compacts_huge_smiles_under_500_chars() -> None:
    long_old = "C" * 300
    long_new = "N" * 300
    summary = check_edits.format_unified_summary(
        changes=[("smiles", long_old, long_new)],
        editors=["Curator"],
        deleted=False,
        compound_label="Big Molecule",
        taxon_label="Plantae",
        compound_qid="Q123",
    )
    assert len(summary) <= 500
    assert "SMILES structure updated" in summary


def test_check_edits_isolates_per_entry_failures(monkeypatch, tmp_path: Path) -> None:
    log_path = tmp_path / "posted_log_extended.json"
    entries = [
        {
            "compound_qid": "Q1",
            "taxon_qid": "Q2",
            "reference_qid": "Q3",
            "compound_label": "Bad",
            "taxon_label": "Taxon",
            "reference_label": "Ref",
            "toot_id": "1",
            "timestamp": "2025-05-01T00:00:00+00:00",
        },
        {
            "compound_qid": "Q4",
            "taxon_qid": "Q5",
            "reference_qid": "Q6",
            "compound_label": "Good",
            "taxon_label": "Taxon",
            "reference_label": "Ref",
            "toot_id": "2",
            "timestamp": "2025-05-01T00:00:00+00:00",
        },
    ]
    log_path.write_text(json.dumps(entries), encoding="utf-8")
    monkeypatch.setattr(check_edits, "LOG_FILE", log_path)

    seen: list[str] = []

    def fake_process(entry: PostRecord, *, dry_run: bool) -> bool:
        seen.append(entry["compound_qid"])
        if entry["compound_qid"] == "Q1":
            raise requests.ConnectionError("boom")
        return False

    monkeypatch.setattr(check_edits, "process_entry", fake_process)
    check_edits.check_edits(dry_run=True)
    assert seen == ["Q1", "Q4"]


def test_format_unified_summary_clamps_huge_labels_and_ignores_malformed_smiles(monkeypatch) -> None:
    huge = check_edits.format_unified_summary(
        changes=[
            ("compound", "A" * 300, "B" * 300),
            ("taxon", "C" * 200, "D" * 200),
        ],
        editors=[f"Curator{i}" for i in range(25)],
        deleted=False,
        compound_label="A" * 300,
        taxon_label="C" * 200,
        compound_qid="Q123",
    )
    assert len(huge) <= 500
    assert "#DailyNPedit" in huge
    assert "Edited by: Curator0" in huge

    entry: PostRecord = {
        "compound_qid": "Q1",
        "taxon_qid": "Q2",
        "reference_qid": "Q3",
        "compound_label": "Verbenone",
        "compound_label_last_checked": "Verbenone",
        "taxon_label": "Artemisia",
        "taxon_label_last_checked": "Artemisia",
        "reference_label": "Paper",
        "reference_label_last_checked": "Paper",
        "toot_id": "111",
        "timestamp": "2025-05-01T00:00:00+00:00",
        "last_reply_timestamp": "2025-05-01T00:00:00+00:00",
        "p703_exists_last_checked": True,
        "smiles": "CC",
        "smiles_last_checked": "CC",
    }
    monkeypatch.setattr(check_edits, "fetch_current_smiles", lambda qid: "INVALID SMILES (((")
    change, editor = check_edits.get_smiles_change(entry, datetime(2025, 5, 1, tzinfo=UTC))
    assert (change, editor) == (None, None)
    assert entry["smiles_last_checked"] == "CC"


def test_editor_link_targets_the_full_username() -> None:
    summary = check_edits.format_unified_summary(
        changes=[("compound", "Old", "New")],
        editors=["Jane Q. Curator"],
        deleted=False,
        compound_label="Old",
        taxon_label="Taxon",
        compound_qid="Q1",
    )
    assert "[Jane Q. Curator](https://www.wikidata.org/wiki/User:Jane_Q._Curator)" in summary


def _patch_wikidata_state(monkeypatch, *, exists: bool, compound_label: str) -> list[str]:
    monkeypatch.setattr(check_edits, "occurrence_still_exists", lambda c, t: exists)
    monkeypatch.setattr(
        check_edits,
        "fetch_current_labels",
        lambda c, t, r: {"compound_label": compound_label, "taxon_label": "Taxon", "reference_label": "Paper"},
    )
    monkeypatch.setattr(check_edits, "fetch_current_smiles", lambda c: "CCO")
    posts: list[str] = []
    monkeypatch.setattr(check_edits, "post_to_mastodon", lambda msg, **kwargs: posts.append(msg))
    return posts


def test_reply_only_reports_changes_with_an_identified_editor(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    log.record_post_extended("Q1", "Q2", "Q3", "Old name", "Taxon", "Paper", "111", smiles="CC")
    posts = _patch_wikidata_state(monkeypatch, exists=False, compound_label="New name")
    monkeypatch.setattr(check_edits, "find_p703_removal_editor", lambda *args: None)
    monkeypatch.setattr(check_edits, "get_smiles_change_editor", lambda *args: None)
    monkeypatch.setattr(check_edits, "get_label_change_editor", lambda *args: "Curator")

    check_edits.check_edits()

    assert len(posts) == 1
    assert "New name" in posts[0]
    assert "SMILES" not in posts[0]
    saved = log.load_extended_log()[0]
    assert saved["smiles_last_checked"] == "CC"
    assert saved["p703_exists_last_checked"] is True


def test_restored_occurrence_is_monitored_for_removal_again(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    log.record_post_extended("Q1", "Q2", "Q3", "Name", "Taxon", "Paper", "111", smiles="CCO")
    monkeypatch.setattr(check_edits, "find_p703_removal_editor", lambda *args: "Curator")

    posts: list[str] = []
    for exists in (False, True, False):
        posts = _patch_wikidata_state(monkeypatch, exists=exists, compound_label="Name")
        check_edits.check_edits()
    assert len(posts) == 1
    assert "no longer listed" in posts[0]
