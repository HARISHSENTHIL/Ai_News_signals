"""The carousel renderer: which slides exist, what each one leaves off, and
that a real render produces N full-size JPEGs plus an N-page PDF with nothing
clipped.

The pure tests need no browser. The render tests skip cleanly when Chromium is
not installed.
"""

from __future__ import annotations

import json
import logging
import re
import struct
from datetime import date
from pathlib import Path

import pytest

from newsletter.config import SLIDES_MAX
from newsletter.models import Deck, SlideStory
from newsletter.render import slides as slides_mod
from newsletter.render.background import Background
from newsletter.render.slides import (
    build_slide_html,
    category_color,
    lead_facts,
    plan_slides,
    render_slides,
    short_date,
)

REPO = Path(__file__).resolve().parent.parent
DRAFT = REPO / "out" / "2026-10-29" / "draft.json"
RUN_DATE = date(2026, 10, 29)


def _story(i: int = 0, **kw) -> SlideStory:
    base = dict(
        category="MODEL",
        headline=f"Headline {i}",
        detail=f"Detail line {i}.",
        source_name="Reuters",
        source_domain="reuters.com",
        facts=[("What's new", f"Fact {i}a."), ("Why", f"Fact {i}b.")],
        badge=("confirmed", "Confirmed · Reuters"),
        outlets=3,
        also=["The Verge", "TechCrunch"],
        previously="28 Oct: an earlier story.",
    )
    base.update(kw)
    return SlideStory(**base)


def _deck(leads=3, briefs=2, numbers=3, **kw) -> Deck:
    base = dict(
        run_date=RUN_DATE,
        hook="Hook",
        subhook="Subhook",
        leads=[_story(i) for i in range(leads)],
        briefs=[_story(100 + i, facts=[]) for i in range(briefs)],
        numbers=[(str(n), f"thing {n}", "Src") for n in range(numbers)],
        question="A question?",
        sources=[("Reuters", "reuters.com")],
        image_query="server racks",
    )
    base.update(kw)
    return Deck(**base)


def _kinds(deck: Deck) -> list[str]:
    return [s["kind"] for s in plan_slides(deck)]


def _lead_html(story: SlideStory, deck: Deck | None = None) -> str:
    deck = deck or _deck(leads=0)
    deck.leads = [story]
    plan = plan_slides(deck)
    lead = next(s for s in plan if s["kind"] == "lead")
    return build_slide_html(deck, lead, 2, len(plan), Background())


# --- plan_slides -------------------------------------------------------------


def test_full_deck_order():
    assert _kinds(_deck(leads=3)) == ["cover", "lead", "lead", "lead", "briefs", "numbers", "close"]


def test_no_briefs_means_no_briefs_slide():
    assert "briefs" not in _kinds(_deck(briefs=0))


def test_one_number_means_no_numbers_slide():
    assert "numbers" not in _kinds(_deck(numbers=1))
    assert "numbers" in _kinds(_deck(numbers=2))


def test_five_leads_with_everything_stays_within_cap():
    kinds = _kinds(_deck(leads=5, briefs=4, numbers=3))
    assert len(kinds) <= SLIDES_MAX
    assert kinds[0] == "cover" and kinds[-1] == "close"
    assert kinds.count("lead") == 5


def test_over_cap_drops_numbers_then_briefs():
    # cover + 7 leads + briefs + numbers + close = 11 -> numbers go.
    kinds = _kinds(_deck(leads=7))
    assert len(kinds) == SLIDES_MAX
    assert "numbers" not in kinds and "briefs" in kinds
    # cover + 8 leads + close = 10 already -> briefs go too.
    kinds = _kinds(_deck(leads=8))
    assert len(kinds) == SLIDES_MAX
    assert "numbers" not in kinds and "briefs" not in kinds


def test_lead_numbering_and_facts_capped_at_three():
    deck = _deck(leads=2)
    deck.leads[0] = _story(0, facts=[("a", "1"), ("b", "2"), ("c", "3"), ("d", "4")])
    leads = [s for s in plan_slides(deck) if s["kind"] == "lead"]
    assert [(s["n"], s["of"]) for s in leads] == [(1, 2), (2, 2)]
    assert len(leads[0]["facts"]) == 3


def test_fallback_fact_when_lead_has_none():
    assert lead_facts(_story(facts=[], detail="It shipped.")) == [("What happened", "It shipped.")]
    html = _lead_html(_story(facts=[], detail="It shipped."))
    assert "What happened" in html and "It shipped." in html


# --- build_slide_html: absent data hides its element -------------------------


def test_lead_with_everything_shows_everything():
    html = _lead_html(_story())
    for marker in ('class="badge confirmed"', 'class="meter"', "Also reported by",
                   'class="prev"', 'class="domain"', "Covered by 3 outlets"):
        assert marker in html


@pytest.mark.parametrize(
    "change, marker",
    [
        ({"badge": None}, 'class="badge'),
        ({"outlets": 0}, 'class="meter"'),
        ({"also": []}, "Also reported by"),
        ({"previously": ""}, 'class="prev"'),
        ({"source_domain": ""}, 'class="domain"'),
    ],
)
def test_absent_lead_element_is_left_off(change, marker):
    assert marker not in _lead_html(_story(**change))


def test_meter_fills_at_most_five_dots_and_pluralises():
    html = _lead_html(_story(outlets=8))
    meter = re.search(r'<span class="dots">(.*?)</span>', html).group(1)
    assert meter.count('class="on"') == 5 and meter.count("<i") == 5
    assert "Covered by 8 outlets" in html
    assert "Covered by 1 outlet<" in _lead_html(_story(outlets=1))


def test_no_question_box_when_question_empty():
    deck = _deck(question="")
    plan = plan_slides(deck)
    close = build_slide_html(deck, plan[-1], len(plan), len(plan), Background())
    assert 'class="q"' not in close
    deck.question = "Will it ship?"
    assert 'class="q"' in build_slide_html(deck, plan[-1], len(plan), len(plan), Background())


def test_headline_html_is_escaped():
    html = _lead_html(_story(headline='<script>alert("x")</script> & co'))
    assert "<script>alert" not in html
    assert "&lt;script&gt;" in html and "&amp; co" in html


def test_cover_and_close_use_photo_only_when_present():
    deck = _deck()
    plan = plan_slides(deck)
    bg = Background(data_uri="data:image/jpeg;base64,AAAA", credit="Photo by Ann")
    cover = build_slide_html(deck, plan[0], 1, len(plan), bg)
    lead = build_slide_html(deck, plan[1], 2, len(plan), bg)
    close = build_slide_html(deck, plan[-1], len(plan), len(plan), bg)
    assert "base64,AAAA" in cover and "base64,AAAA" in close
    assert "base64,AAAA" not in lead and 'class="wash"' in lead
    assert "Photo by Ann" in close and "Photo by Ann" not in cover
    # The gradient fallback renders without a photo or a credit line.
    close_fallback = build_slide_html(deck, plan[-1], len(plan), len(plan), Background())
    assert "url(" not in close_fallback and 'class="credit"' not in close_fallback


def test_category_colours_and_unknown_falls_back_to_news():
    assert category_color("SECURITY") == "#fca5a5"
    assert category_color("WHATEVER") == category_color("NEWS")


def test_closing_date_never_wraps_and_top_bar_style():
    deck = _deck()
    plan = plan_slides(deck)
    close = build_slide_html(deck, plan[-1], len(plan), len(plan), Background())
    assert short_date(RUN_DATE) == "29 Oct"
    assert "29 Oct." in close
    assert "29 OCT 2026" in close


# --- real render -------------------------------------------------------------


def _chromium_available() -> bool:
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            p.chromium.launch().close()
        return True
    except Exception:  # noqa: BLE001 - any failure means "no browser here"
        return False


needs_chromium = pytest.mark.skipif(not _chromium_available(), reason="Chromium not installed")


@pytest.fixture
def offline_background(monkeypatch):
    """No network for the photo: the gradient fallback must render fine."""
    calls = []

    def fake(query, seed=""):
        calls.append((query, seed))
        return Background()

    monkeypatch.setattr(slides_mod, "fetch_background", fake)
    return calls


def _jpeg_size(path: Path) -> tuple[int, int]:
    """(width, height) from the SOF0/SOF2 marker - no PIL needed."""
    data = path.read_bytes()
    assert data[:2] == b"\xff\xd8", "not a JPEG"
    i = 2
    while i < len(data):
        assert data[i] == 0xFF
        marker = data[i + 1]
        length = struct.unpack(">H", data[i + 2:i + 4])[0]
        if marker in (0xC0, 0xC2):
            height, width = struct.unpack(">HH", data[i + 5:i + 9])
            return width, height
        i += 2 + length
    raise AssertionError("no SOF marker")


def _pdf_pages(path: Path) -> int:
    return len(re.findall(rb"/Type\s*/Page(?!s)", path.read_bytes()))


def _draft_deck() -> Deck:
    post = json.loads(DRAFT.read_text())["post"]

    def story(s, i):
        return SlideStory(
            category=s["category"],
            headline=s["headline"],
            detail=s["detail"],
            source_name=s["source_name"],
            source_domain=s["source_url"].split("/")[2].removeprefix("www."),
            facts=[("What happened", s["detail"]), ("Source", s["source_name"])],
            badge=[("confirmed", "Confirmed"), ("reported", "Reported · 1 outlet"),
                   ("unconfirmed", "Unconfirmed reports")][i % 3],
            outlets=i % 6,
            also=["The Verge", "TechCrunch"] if i % 2 else [],
            previously="28 Oct: an earlier post." if i == 2 else "",
        )

    stories = post["stories"]
    return Deck(
        run_date=RUN_DATE,
        hook=post["hook"],
        subhook=post["subhook"],
        leads=[story(s, i) for i, s in enumerate(stories) if s["tier"] == "lead"],
        briefs=[story(s, i) for i, s in enumerate(stories) if s["tier"] == "brief"],
        numbers=[("40+", "AI coding agents in Android Studio", "The Decoder"),
                 ("40", "languages in Nemotron 3.5 Transcribe", "Hugging Face")],
        question="Should AI labs be allowed to train on a rival model's outputs?",
        sources=list(dict.fromkeys((s["source_name"], "") for s in stories)),
        image_query=post["image_query"],
    )


@needs_chromium
def test_render_sample_deck(tmp_path, offline_background):
    deck = _draft_deck()
    expected = len(plan_slides(deck))
    result = render_slides(deck, tmp_path)

    assert len(offline_background) == 1, "background must be fetched once per render"
    assert offline_background[0][1] == "2026-10-29"
    assert len(result.jpegs) == expected
    for i, jpeg in enumerate(result.jpegs, 1):
        assert jpeg == tmp_path / "slides" / f"{i:02d}.jpg"
        assert _jpeg_size(jpeg) == (1080, 1350)
    assert result.pdf == tmp_path / "carousel.pdf"
    assert _pdf_pages(result.pdf) == expected
    assert result.pdf.stat().st_size < 10 * 1024 * 1024
    assert not list((tmp_path / "slides").glob("*.html")), "debug HTML is opt-in"


@needs_chromium
def test_overlong_lead_shrinks_and_drops_instead_of_clipping(tmp_path, offline_background, caplog):
    long = ("This fact runs on and on with clause after clause of detail that no "
            "editor would ever let through, ") * 5
    deck = _deck(leads=0, briefs=0, numbers=0)
    deck.leads = [_story(0, headline="A very long headline that takes several lines " * 2,
                         facts=[("One", long), ("Two", long), ("Three", long)])]
    with caplog.at_level(logging.INFO, logger="newsletter.render.slides"):
        result = render_slides(deck, tmp_path)

    assert len(result.jpegs) == 3 and _pdf_pages(result.pdf) == 3
    messages = " ".join(r.getMessage() for r in caplog.records)
    assert "dropped fact" in messages
    assert "shrunk to" in messages or "dropped" in messages


@needs_chromium
def test_slide_that_cannot_fit_raises(tmp_path, offline_background):
    endless = "word " * 3000
    deck = _deck(leads=0, briefs=0, numbers=0)
    deck.leads = [_story(0, facts=[("Only", endless)])]
    with pytest.raises(slides_mod.SlideOverflow, match="nothing left to drop"):
        render_slides(deck, tmp_path)
