"""Instagram posts either the slide deck as a carousel or the single card.

A carousel is three kinds of call against the Graph API: one child container
per slide (`is_carousel_item`, no caption), one CAROUSEL parent naming the
children and carrying the caption, and a publish of the parent. Every container
is waited on until FINISHED before it is used. These drive the real publisher
over httpx.MockTransport with a fake clock, so nothing touches Meta or sleeps.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

import newsletter.config as cfg
import newsletter.publish.instagram as ig
from newsletter.publish.base import Card

BASE = "https://cdn.example/out/2026-10-29"


class _Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def faults():
    """What the fake Graph API should get wrong: {"status": {id: code},
    "parent": error, "publish": error}, where an error is a Graph error dict."""
    return {"status": {}}


@pytest.fixture
def wired(monkeypatch, faults):
    monkeypatch.setenv("IG_USER_ID", "IGU")
    monkeypatch.setenv("IG_ACCESS_TOKEN", "ig-token")
    monkeypatch.setattr(cfg, "INSTAGRAM_FORMAT", "carousel")
    monkeypatch.setattr(ig, "time", _Clock())

    calls: list[httpx.Request] = []
    counter = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        path = request.url.path
        if request.method == "POST" and path.endswith("/IGU/media"):
            if request.url.params.get("media_type") == "CAROUSEL" and "parent" in faults:
                return httpx.Response(400, json={"error": faults["parent"]})
            counter["n"] += 1
            return httpx.Response(200, json={"id": f"C{counter['n']}"})
        if request.method == "POST" and path.endswith("/IGU/media_publish"):
            if "publish" in faults:
                return httpx.Response(500, json={"error": faults["publish"]})
            return httpx.Response(200, json={"id": "MEDIA42"})
        if request.method == "GET":
            container = path.rsplit("/", 1)[-1]
            code = faults["status"].get(container, "FINISHED")
            return httpx.Response(200, json={"status_code": code, "status": "Error: 404"})
        return httpx.Response(404, json={"error": {"code": 0, "message": "unrouted"}})

    real_client = httpx.Client
    monkeypatch.setattr(
        ig.httpx, "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )
    return calls


def _card(slides: int) -> Card:
    return Card(
        path=Path("unused.jpg"),
        url=f"{BASE}/card.jpg",
        slide_urls=tuple(f"{BASE}/slides/{i + 1:02d}.jpg" for i in range(slides)),
    )


def _creates(calls):
    return [r for r in calls if r.method == "POST" and r.url.path.endswith("/media")]


def test_carousel_sends_children_then_parent_then_publish(wired):
    result = ig.InstagramPublisher().publish(_card(3), "the caption")

    creates = _creates(wired)
    children, parent = creates[:3], creates[3]
    for i, child in enumerate(children):
        params = child.url.params
        assert params["image_url"] == f"{BASE}/slides/{i + 1:02d}.jpg"
        assert params["is_carousel_item"] == "true"
        assert "caption" not in params, "the caption belongs to the parent only"

    assert parent.url.params["media_type"] == "CAROUSEL"
    assert parent.url.params["children"] == "C1,C2,C3"
    assert parent.url.params["caption"] == "the caption"
    assert "image_url" not in parent.url.params

    publish = wired[-1]
    assert publish.url.path.endswith("/IGU/media_publish")
    assert publish.url.params["creation_id"] == "C4"

    # Every child and the parent are confirmed FINISHED, and the parent only
    # after all children exist.
    polled = [r.url.path.rsplit("/", 1)[-1] for r in wired if r.method == "GET"]
    assert polled == ["C1", "C2", "C3", "C4"]
    parent_at = wired.index(parent)
    child_polls_at = [i for i, r in enumerate(wired) if r.method == "GET" and r.url.path[-2:] != "C4"]
    assert max(child_polls_at) < parent_at

    assert all(r.url.params["access_token"] == "ig-token" for r in wired)
    assert result.post_id == "MEDIA42" and result.platform == "instagram"


def test_carousel_is_capped_at_slides_max(wired, monkeypatch, caplog):
    monkeypatch.setattr(cfg, "SLIDES_MAX", 4)
    with caplog.at_level("WARNING"):
        ig.InstagramPublisher().publish(_card(7), "c")

    creates = _creates(wired)
    children = [r for r in creates if r.url.params.get("is_carousel_item") == "true"]
    assert len(children) == 4
    assert [r.url.params["image_url"] for r in children] == [
        f"{BASE}/slides/{i:02d}.jpg" for i in range(1, 5)
    ]
    assert creates[-1].url.params["children"] == "C1,C2,C3,C4"
    assert "capped at 4 of 7" in caplog.text


def test_default_cap_is_config_slides_max(wired):
    ig.InstagramPublisher().publish(_card(cfg.SLIDES_MAX + 3), "c")
    children = [r for r in _creates(wired) if r.url.params.get("is_carousel_item") == "true"]
    assert len(children) == cfg.SLIDES_MAX


@pytest.mark.parametrize("slides", [0, 1])
def test_too_few_slides_falls_back_to_the_card(wired, caplog, slides):
    with caplog.at_level("WARNING"):
        result = ig.InstagramPublisher().publish(_card(slides), "the caption")

    creates = _creates(wired)
    assert len(creates) == 1
    assert creates[0].url.params["image_url"] == f"{BASE}/card.jpg"
    assert creates[0].url.params["caption"] == "the caption"
    assert "is_carousel_item" not in creates[0].url.params
    assert wired[-1].url.params["creation_id"] == "C1"
    assert "posting the card" in caplog.text
    assert result.post_id == "MEDIA42"


def test_card_format_posts_the_single_image(wired, monkeypatch, caplog):
    monkeypatch.setattr(cfg, "INSTAGRAM_FORMAT", "card")
    with caplog.at_level("WARNING"):
        ig.InstagramPublisher().publish(_card(5), "the caption")
    creates = _creates(wired)
    assert len(creates) == 1 and creates[0].url.params["image_url"] == f"{BASE}/card.jpg"
    assert "carousel" not in caplog.text


def test_fallback_still_needs_a_public_card_url(wired):
    card = Card(path=Path("x.jpg"), url="", slide_urls=(f"{BASE}/1.jpg",))
    with pytest.raises(ig.InstagramError, match="no public card URL"):
        ig.InstagramPublisher().publish(card, "c")
    assert wired == []


def test_a_carousel_needs_no_card_url(wired):
    card = Card(path=Path("x.jpg"), url="",
                slide_urls=(f"{BASE}/1.jpg", f"{BASE}/2.jpg"))
    assert ig.InstagramPublisher().publish(card, "c").post_id == "MEDIA42"


def _publishes(calls):
    return [r for r in calls if r.url.path.endswith("/media_publish")]


@pytest.mark.parametrize("bad", ["ERROR", "EXPIRED"])
def test_a_failed_child_falls_back_to_the_card(wired, faults, caplog, bad):
    """Typically slide URLs that 404 because the slides were never committed."""
    faults["status"]["C2"] = bad
    with caplog.at_level("WARNING"):
        result = ig.InstagramPublisher().publish(_card(3), "the caption")

    # No CAROUSEL parent was made, and the only publish is of the card's container.
    assert not any(r.url.params.get("media_type") == "CAROUSEL" for r in wired)
    card_create = [r for r in _creates(wired) if r.url.params["image_url"] == f"{BASE}/card.jpg"]
    assert len(card_create) == 1 and card_create[0].url.params["caption"] == "the caption"
    assert [r.url.params["creation_id"] for r in _publishes(wired)] == ["C4"]
    assert "failed before publishing" in caplog.text and bad in caplog.text
    assert result.post_id == "MEDIA42"


def test_a_failed_parent_falls_back_to_the_card(wired, faults):
    faults["parent"] = {"code": 100, "message": "Invalid parameter"}
    ig.InstagramPublisher().publish(_card(3), "the caption")
    publishes = _publishes(wired)
    assert len(publishes) == 1
    assert publishes[0].url.params["creation_id"] == "C4"  # C1-C3 children, C4 the card
    assert _creates(wired)[-1].url.params["image_url"] == f"{BASE}/card.jpg"


def test_a_child_that_never_finishes_falls_back_to_the_card(wired, faults):
    faults["status"]["C1"] = "IN_PROGRESS"
    ig.InstagramPublisher().publish(_card(2), "c")
    assert [r.url.params["creation_id"] for r in _publishes(wired)] == ["C3"]


def test_a_failed_carousel_without_a_card_url_raises(wired, faults):
    faults["status"]["C1"] = "ERROR"
    card = Card(path=Path("x.jpg"), url="", slide_urls=(f"{BASE}/1.jpg", f"{BASE}/2.jpg"))
    with pytest.raises(ig.InstagramError, match="no card URL to fall back to"):
        ig.InstagramPublisher().publish(card, "c")
    assert _publishes(wired) == []


def test_a_failed_media_publish_does_not_fall_back(wired, faults):
    """Once media_publish is called the post may exist; a card too could double-post."""
    faults["publish"] = {"code": 1, "message": "An unknown error occurred"}
    with pytest.raises(ig.InstagramError, match="unknown error"):
        ig.InstagramPublisher().publish(_card(3), "c")
    publishes = _publishes(wired)
    assert len(publishes) == 1 and publishes[0].url.params["creation_id"] == "C4"
    assert not any(r.url.params.get("image_url") == f"{BASE}/card.jpg" for r in _creates(wired))


def test_an_unknown_format_fails_at_construction(monkeypatch):
    monkeypatch.setenv("IG_USER_ID", "IGU")
    monkeypatch.setenv("IG_ACCESS_TOKEN", "ig-token")
    monkeypatch.setattr(cfg, "INSTAGRAM_FORMAT", "reel")
    with pytest.raises(ig.InstagramError, match="card, carousel"):
        ig.InstagramPublisher()
