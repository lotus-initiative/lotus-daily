import pytest

from daily_lotus.validation import (
    InvalidInchiKeyError,
    InvalidQidError,
    InvalidSmilesError,
    choose_indefinite_article,
    is_valid_inchikey,
    is_valid_qid,
    is_valid_smiles,
    normalize_alt_text,
    validate_inchikey,
    validate_qid,
    validate_smiles,
)


def test_qid_validation_accepts_valid_and_rejects_injection() -> None:
    assert is_valid_qid("Q6535827") is True
    assert validate_qid("Q1") == "Q1"

    for bad in ("", "Q0", "Q01", "P703", "q123", "Q1; DROP ALL", "Q1 }", "http://www.wikidata.org/entity/Q1"):
        assert is_valid_qid(bad) is False
        with pytest.raises(InvalidQidError):
            validate_qid(bad)


def test_inchikey_validation_accepts_valid_and_rejects_malformed() -> None:
    valid_key = "BSYNRYMUTXBXSQ-UHFFFAOYSA-N"
    assert is_valid_inchikey(valid_key) is True
    assert validate_inchikey(valid_key) == valid_key

    for bad in (
        "",
        "bsynrymutxbxsq-uhfffaoysa-n",
        "BSYNRYMUTXBXSQ-UHFFFAOYSA",
        "BSYNRYMUTXBXSQ-UHFFFAOYSA-NN",
        "BSYNRYMUTXBX1Q-UHFFFAOYSA-N",
    ):
        assert is_valid_inchikey(bad) is False
        with pytest.raises(InvalidInchiKeyError):
            validate_inchikey(bad)


def test_smiles_validation_accepts_complex_np_and_rejects_malformed() -> None:
    for good in (
        "CC(=O)Oc1ccccc1C(=O)O",
        "C[C@H]1CC[C@@H](C)C(=O)C1",
        "Cn1c(=O)c2c(ncn2C)n(C)c1=O",
        "[Na+].[O-]C(=O)C",
    ):
        assert is_valid_smiles(good) is True
        assert validate_smiles(good) == good

    for bad in (
        "",
        "   ",
        "CC O",
        "C(C",
        "CC)",
        "C[C",
        "C]C",
        "123456",
        "CC{bad}",
        "C" * 2049,
    ):
        assert is_valid_smiles(bad) is False
        with pytest.raises(InvalidSmilesError):
            validate_smiles(bad)


def test_normalize_alt_text_and_indefinite_article() -> None:
    assert normalize_alt_text(None, max_length=10) is None
    assert normalize_alt_text("   \t\n ", max_length=10) is None
    assert normalize_alt_text("  hello world  ", max_length=5) == "hello"
    assert normalize_alt_text("abc", max_length=3) == "abc"

    with pytest.raises(ValueError):
        normalize_alt_text("abc", max_length=0)

    assert choose_indefinite_article("animal") == "an"
    assert choose_indefinite_article("Plant") == "a"
    assert choose_indefinite_article("") == "a"
