from pathlib import Path
from typing import Any

import pytest
import requests

import run_bot
from daily_lotus import bot, linkedin, log, mastodon_client
from daily_lotus.linkedin import LinkedInConfigurationError, LinkedInPublisher, LinkedInPublishError
from daily_lotus.mastodon_client import MastodonConfigurationError, MastodonPublisher
from daily_lotus.media import MediaItem
from daily_lotus.publishers import OccurrencePost, Publisher, PublishRequest


def test_publishers_conform_to_protocol_and_fail_closed(monkeypatch) -> None:
    mastodon_pub = MastodonPublisher()
    linkedin_pub = LinkedInPublisher()
    assert isinstance(mastodon_pub, Publisher)
    assert isinstance(linkedin_pub, Publisher)

    monkeypatch.delenv("MASTODON_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("MASTODON_API_BASE_URL", raising=False)
    assert mastodon_pub.is_configured() is False
    with pytest.raises(MastodonConfigurationError):
        mastodon_client.get_client()

    monkeypatch.setenv("MASTODON_ACCESS_TOKEN", "   ")
    monkeypatch.setenv("MASTODON_API_BASE_URL", "https://mastodon.social")
    assert mastodon_pub.is_configured() is False
    with pytest.raises(MastodonConfigurationError):
        mastodon_client.get_client()

    monkeypatch.delenv("LINKEDIN_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("LINKEDIN_AUTHOR_URN", raising=False)
    assert linkedin_pub.is_configured() is False
    with pytest.raises(LinkedInConfigurationError):
        linkedin.post_to_linkedin("hello")

    monkeypatch.setenv("LINKEDIN_ACCESS_TOKEN", "tok")
    monkeypatch.setenv("LINKEDIN_AUTHOR_URN", "urn:li:invalid:123")
    assert linkedin.is_linkedin_configured() is False
    with pytest.raises(LinkedInConfigurationError):
        linkedin.post_to_linkedin("hello")


def test_linkedin_post_is_never_retried_and_upload_validates_inputs(monkeypatch) -> None:
    monkeypatch.setenv("LINKEDIN_ACCESS_TOKEN", "tok")
    monkeypatch.setenv("LINKEDIN_AUTHOR_URN", "urn:li:organization:42")

    post_attempts = 0

    def failing_post(self: requests.Session, method: str, url: str, **kwargs: Any) -> Any:
        nonlocal post_attempts
        post_attempts += 1
        raise requests.ReadTimeout

    monkeypatch.setattr(requests.Session, "request", failing_post)
    with pytest.raises(requests.ReadTimeout):
        linkedin.post_to_linkedin("idempotent text", [])
    assert post_attempts == 1

    with pytest.raises(ValueError):
        linkedin.upload_image(b"", "image/png", "urn:li:organization:42", "tok", "202611")
    with pytest.raises(ValueError):
        linkedin.upload_image(b"SVG", "image/svg+xml", "urn:li:organization:42", "tok", "202611")
    with pytest.raises(ValueError):
        linkedin.post_to_linkedin("too many", [(b"1", "image/png", "a")] * 21)

    class FakeResp:
        def __init__(self, payload: Any, *, is_redirect: bool = False) -> None:
            self.status_code = 200
            self.is_redirect = is_redirect
            self._payload = payload

        def raise_for_status(self) -> None:
            pass

        def json(self) -> Any:
            return self._payload

    monkeypatch.setattr(requests.Session, "request", lambda *a, **kw: FakeResp({"bad": "shape"}))
    with pytest.raises(LinkedInPublishError):
        linkedin.upload_image(b"PNG", "image/png", "urn:li:organization:42", "tok", "202611")

    monkeypatch.setattr(
        requests.Session,
        "request",
        lambda *a, **kw: FakeResp({"value": {"uploadUrl": "https://evil.example.org/up", "image": "urn:li:image:1"}}),
    )
    with pytest.raises(ValueError):
        linkedin.upload_image(b"PNG", "image/png", "urn:li:organization:42", "tok", "202611")

    def redirect_on_put(self: requests.Session, method: str, url: str, **kwargs: Any) -> FakeResp:
        if method == "POST":
            return FakeResp({"value": {"uploadUrl": "https://upload.linkedin.com/abc", "image": "urn:li:image:1"}})
        return FakeResp({}, is_redirect=True)

    monkeypatch.setattr(requests.Session, "request", redirect_on_put)
    with pytest.raises(requests.HTTPError):
        linkedin.upload_image(b"PNG", "image/png", "urn:li:organization:42", "tok", "202611", max_retries=1)


def test_crosspost_idempotency_guard_skips_already_recorded_linkedin_post(monkeypatch, tmp_path: Path) -> None:
    extended_path = tmp_path / "posted_log_extended.json"
    monkeypatch.setattr(log, "EXTENDED_LOG_FILE", str(extended_path))
    log.record_post_extended("Q1", "Q2", "Q3", "Compound", "Taxon", "Ref", "101", smiles="CC")
    log.record_linkedin_post("101", "urn:li:share:999")
    assert log.has_linkedin_post("101") is True

    calls: list[str] = []
    post = OccurrencePost(
        compound="Compound",
        compound_qid="Q1",
        taxon="Taxon",
        taxon_qid="Q2",
        reference="Ref",
        reference_qid="Q3",
        taxon_emoji="🌿",
        kingdom_label="plant",
    )
    bot.crosspost_to_linkedin(
        post,
        toot_id="101",
        status={"id": "101", "visibility": "public", "url": "https://mastodon.social/@bot/101"},
        image_alt_text="mol",
        taxon_image_alt_text="taxon",
        image_fallback_urls=(),
        post_linkedin_fn=lambda text, **kw: calls.append(text) or {"post_id": "urn:li:share:new"},
    )
    assert calls == []


def test_mastodon_media_limits_and_empty_candidates_run(monkeypatch, tmp_path: Path) -> None:
    uploaded_descriptions: list[str | None] = []

    class FakeClient:
        def media_post(self, file_obj: Any, *, mime_type: str, description: str | None) -> str:
            uploaded_descriptions.append(description)
            return "m1"

        def status_post(self, message: str, **kwargs: Any) -> dict[str, Any]:
            return {"id": "555", "url": "https://mastodon.social/@bot/555", "visibility": "public"}

    monkeypatch.setattr(mastodon_client, "get_client", FakeClient)
    monkeypatch.setattr(mastodon_client, "fetch_image", lambda url, **kw: (b"IMG", "image/png"))

    res = MastodonPublisher().publish(
        PublishRequest(
            text="hello",
            media=(MediaItem(url="https://example.org/mol.png", alt_text="A" * 2000),),
        ),
        max_retries=1,
        retry_delay=0.0,
    )
    assert res.post_id == "555"
    assert uploaded_descriptions == ["A" * 1500]

    with pytest.raises(ValueError):
        MastodonPublisher().publish(
            PublishRequest(
                text="too many",
                media=tuple(MediaItem(url=f"https://example.org/{i}.png") for i in range(5)),
            ),
        )

    monkeypatch.setattr(log, "LOG_FILE", str(tmp_path / "posted_log.json"))
    monkeypatch.setattr(log, "EXTENDED_LOG_FILE", str(tmp_path / "posted_log_extended.json"))
    monkeypatch.setattr(run_bot, "get_candidate_qids", lambda **kw: [])
    assert run_bot.run(dry_run=True, include_counter=False, retry_delay=0.0) is False
