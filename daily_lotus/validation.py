"""Domain validation helpers and shared exception hierarchy for daily_lotus."""

from __future__ import annotations

import re

__all__ = [
    "ConfigurationError",
    "DailyLotusError",
    "InvalidInchiKeyError",
    "InvalidQidError",
    "InvalidSmilesError",
    "MediaFetchError",
    "PublishError",
    "choose_indefinite_article",
    "is_valid_inchikey",
    "is_valid_qid",
    "is_valid_smiles",
    "normalize_alt_text",
    "validate_inchikey",
    "validate_qid",
    "validate_smiles",
]

_QID_RE = re.compile(r"^Q[1-9]\d*$")
_INCHIKEY_RE = re.compile(r"^[A-Z]{14}-[A-Z]{10}-[A-Z]$")
_SMILES_CHARS_RE = re.compile(r"^[A-Za-z0-9@+\-=#$:/\\.%()\[\]*]+$")
_SMILES_ATOM_RE = re.compile(r"[A-Za-z]")
_MAX_SMILES_LENGTH = 2048


class DailyLotusError(RuntimeError):
    """Base domain error for daily_lotus operations."""


class ConfigurationError(DailyLotusError):
    """Raised when required configuration or credentials are missing or invalid."""


class MediaFetchError(DailyLotusError):
    """Raised when downloading or converting media assets fails."""

    def __init__(self, url: str, reason: str) -> None:
        super().__init__(f"Media fetch failed for {url}: {reason}")


class PublishError(DailyLotusError):
    """Raised when publishing content to a target platform fails."""


class InvalidQidError(ValueError):
    """Raised when a Wikidata QID is malformed."""

    def __init__(self, qid: str) -> None:
        super().__init__(f"Invalid Wikidata QID: {qid!r}")


class InvalidInchiKeyError(ValueError):
    """Raised when an InChIKey is malformed."""

    def __init__(self, inchikey: str) -> None:
        super().__init__(f"Invalid InChIKey: {inchikey!r}")


class InvalidSmilesError(ValueError):
    """Raised when a SMILES string is malformed."""

    def __init__(self, smiles: str) -> None:
        super().__init__(f"Invalid SMILES string: {smiles!r}")


def is_valid_qid(value: str) -> bool:
    """Return ``True`` when ``value`` is a well-formed Wikidata item QID."""
    return bool(isinstance(value, str) and _QID_RE.fullmatch(value))


def validate_qid(qid: str) -> str:
    """Validate and return a Wikidata QID, raising ``InvalidQidError`` if malformed."""
    if not is_valid_qid(qid):
        raise InvalidQidError(qid)
    return qid


def is_valid_inchikey(value: str) -> bool:
    """Return ``True`` when ``value`` matches standard 27-character InChIKey syntax."""
    return bool(isinstance(value, str) and _INCHIKEY_RE.fullmatch(value))


def validate_inchikey(inchikey: str) -> str:
    """Validate and return an InChIKey, raising ``InvalidInchiKeyError`` if malformed."""
    if not is_valid_inchikey(inchikey):
        raise InvalidInchiKeyError(inchikey)
    return inchikey


def _has_balanced_delimiters(text: str) -> bool:
    paren_depth = 0
    bracket_depth = 0
    for ch in text:
        if ch == "(":
            paren_depth += 1
        elif ch == ")":
            paren_depth -= 1
            if paren_depth < 0:
                return False
        elif ch == "[":
            bracket_depth += 1
        elif ch == "]":
            bracket_depth -= 1
            if bracket_depth < 0:
                return False
    return paren_depth == 0 and bracket_depth == 0


def is_valid_smiles(value: str) -> bool:
    """Return ``True`` when ``value`` is a plausible, syntactically balanced SMILES string."""
    if not isinstance(value, str) or not value or len(value) > _MAX_SMILES_LENGTH:
        return False
    if not _SMILES_CHARS_RE.fullmatch(value) or not _SMILES_ATOM_RE.search(value):
        return False
    return _has_balanced_delimiters(value)


def validate_smiles(smiles: str) -> str:
    """Validate and return a SMILES string, raising ``InvalidSmilesError`` if malformed."""
    if not is_valid_smiles(smiles):
        raise InvalidSmilesError(smiles)
    return smiles


def normalize_alt_text(text: str | None, *, max_length: int) -> str | None:
    """Strip outer whitespace and clamp alt text to ``max_length``, or return ``None`` if empty."""
    if max_length <= 0:
        raise ValueError(max_length)
    if text is None:
        return None
    cleaned = text.strip()
    if not cleaned:
        return None
    return cleaned[:max_length]


def choose_indefinite_article(word: str) -> str:
    """Return ``'an'`` when ``word`` begins with an English vowel, else ``'a'``."""
    return "an" if word and word[0].lower() in "aeiou" else "a"
