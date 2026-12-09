"""Trust signals and deck assembly - all computed in code, none by the model.

A badge that says "Confirmed" is a claim made in the account's name, so the
rules for it are pinned down here rather than left to whichever wording the
writer happened to choose.
"""

from __future__ import annotations

from datetime import date

from newsletter.config import PRIMARY, REPORTED, SIGNAL
from newsletter.deck import also_reported, badge, build_deck, outlet_count
from newsletter.models import (
    BADGE_CONFIRMED,
    BADGE_REPORTED,
    BADGE_UNCONFIRMED,
    Cluster,
    Fact,
    Item,
    Number,
    Post,
    RankedCluster,
    StoryBlock,
)


def _item(source, tier=REPORTED, title="Lab ships model", url=""):
    url = url or f"https://www.{source.lower().replace(' ', '')}.com/story"
    return Item(title=title, url=url, source=source, canonical=url, tier=tier)


def _story(url, source="TechCrunch", tier="lead", facts=()):
    return StoryBlock(headline="Lab ships model", detail="A model shipped.", source_name=source,
                      source_url=url, category="MODEL", tier=tier, facts=list(facts))


def _ranked(members, url, headline="Lab ships model", why="It is available now.", previously=""):
    c = Cluster(headline=headline, member_ids=[], primary_url=url, importance=8,
                why_it_matters=why, previously=previously)
    c._members = members
    return RankedCluster(cluster=c, sources=tuple(m.source for m in members))


# --- badge ------------------------------------------------------------------


def test_primary_member_confirms_and_names_its_source():
    members = [_item("TechCrunch"), _item("OpenAI", PRIMARY)]
    assert badge(["Lab ships model"], members) == (BADGE_CONFIRMED, "Confirmed · OpenAI")


def test_primary_beats_report_language():
    members = [_item("OpenAI", PRIMARY, title="OpenAI reportedly ships")]
    assert badge(["Lab reportedly ships"], members)[0] == BADGE_CONFIRMED


def test_confirmed_badge_prefers_the_cited_primary():
    a, b = _item("Hugging Face", PRIMARY), _item("Mistral", PRIMARY)
    assert badge([], [a, b], cited_url=b.citation) == (BADGE_CONFIRMED, "Confirmed · Mistral")


def test_reported_badge_plural_and_singular():
    two = [_item("TechCrunch"), _item("The Verge")]
    assert badge(["Lab ships model"], two) == (BADGE_REPORTED, "Reported · 2 outlets")
    assert badge(["Lab ships model"], two[:1]) == (BADGE_REPORTED, "Reported · 1 outlet")


def test_signal_members_do_not_count_toward_reported():
    members = [_item("TechCrunch"), _item("Hacker News", SIGNAL), _item("r/LocalLLaMA", SIGNAL)]
    assert badge(["Lab ships model"], members) == (BADGE_REPORTED, "Reported · 1 outlet")


def test_report_language_makes_it_unconfirmed():
    for text in ["Lab reportedly ships model", "Report: lab ships model",
                 "Model leak shows new features", "According to sources, lab ships",
                 "Lab said to be shipping model", "Lab claims a new record",
                 "Rumour: lab ships", "Lab allegedly ships", "Reports say lab ships"]:
        assert badge([text], [_item("TechCrunch")]) == (BADGE_UNCONFIRMED, "Unconfirmed reports"), text


def test_report_language_in_a_quotable_title_counts_but_signal_titles_do_not():
    hedged = [_item("TechCrunch"), _item("The Verge", title="Lab reportedly ships")]
    assert badge(["Lab ships model"], hedged)[0] == BADGE_UNCONFIRMED
    forum = [_item("TechCrunch"), _item("Hacker News", SIGNAL, title="Rumor: lab ships")]
    assert badge(["Lab ships model"], forum)[0] == BADGE_REPORTED


def test_report_language_matches_whole_words_only():
    for text in ["Reporters test the new model", "Memory leakage fixed in runtime",
                 "Lab reclaims top spot", "Claimant files suit", "Reportedlyx"]:
        assert badge([text], [_item("TechCrunch")])[0] == BADGE_REPORTED, text


def test_no_quotable_members_means_no_badge():
    assert badge(["Lab ships model"], []) is None


# --- outlets and also -------------------------------------------------------


def test_outlets_counts_distinct_quotable_sources_only():
    members = [_item("TechCrunch"), _item("TechCrunch", url="https://techcrunch.com/2"),
               _item("The Verge"), _item("Hacker News", SIGNAL)]
    assert outlet_count(members) == 2


def test_also_excludes_cited_source_and_caps_at_three():
    members = [_item(name) for name in ["TechCrunch", "The Verge", "Ars", "Wired", "ZDNet"]]
    members.append(_item("Hacker News", SIGNAL))
    story = _story(members[0].citation, source="techcrunch")
    assert also_reported(members, story) == ["The Verge", "Ars", "Wired"]


def test_also_excludes_cited_items_feed_name_when_model_names_it_differently():
    cited = _item("Anthropic/news", url="https://www.anthropic.com")
    members = [cited, _item("The Verge")]
    assert also_reported(members, _story(cited.citation, source="Anthropic")) == ["The Verge"]


# --- build_deck -------------------------------------------------------------

HISTORY = [
    {"date": "2026-10-28", "status": "published", "headlines": ["Lab teases model"]},
    {"date": "2026-10-29", "status": "rejected", "headlines": ["Rejected headline"]},
]


def _post(stories, numbers=(), question="What would you build with it?"):
    return Post(hook="Hook", subhook="Sub", stories=stories, caption="c", hashtags=["ai"],
                image_query="server racks", numbers=list(numbers), question=question)


def test_build_deck_assembles_leads_briefs_and_signals():
    lead_members = [_item("OpenAI", PRIMARY, url="https://openai.com/index/x"),
                    _item("TechCrunch"), _item("The Verge"), _item("Hacker News", SIGNAL)]
    brief_members = [_item("The Register")]
    ranked = [
        _ranked(lead_members, "https://openai.com/index/x", previously="28 Oct: Lab teases model"),
        _ranked(brief_members, brief_members[0].citation),
    ]
    post = _post(
        [_story("https://openai.com/index/x", source="OpenAI",
                facts=[Fact(label="What's new", text="A model.")]),
         _story(brief_members[0].citation, source="The Register", tier="brief")],
        numbers=[Number(figure="40+", what="agents", source_name="OpenAI")],
    )
    deck = build_deck(post, ranked, [], HISTORY, date(2026, 12, 7))

    assert deck.run_date == date(2026, 12, 7)
    assert (deck.hook, deck.subhook, deck.image_query) == ("Hook", "Sub", "server racks")
    lead, = deck.leads
    assert lead.badge == (BADGE_CONFIRMED, "Confirmed · OpenAI")
    assert lead.outlets == 3
    assert lead.also == ["TechCrunch", "The Verge"]
    assert lead.facts == [("What's new", "A model.")]
    assert lead.previously == "28 Oct: Lab teases model"
    assert lead.source_domain == "openai.com"
    brief, = deck.briefs
    assert brief.badge == (BADGE_REPORTED, "Reported · 1 outlet")
    assert brief.source_domain == "theregister.com"
    assert deck.numbers == [("40+", "agents", "OpenAI")]
    assert deck.question == "What would you build with it?"
    assert deck.sources == [("OpenAI", "openai.com"), ("The Register", "theregister.com")]


def test_story_with_no_matching_cluster_still_gets_a_slide():
    post = _post([_story("https://example.com/orphan", source="Example")])
    deck = build_deck(post, [], [], HISTORY, date(2026, 12, 7))
    slide, = deck.leads
    assert slide.badge is None and slide.outlets == 0 and slide.also == []
    assert slide.previously == ""
    assert slide.headline == "Lab ships model"
    assert slide.source_domain == "example.com"


def test_lead_without_facts_falls_back_to_detail():
    post = _post([_story("https://example.com/orphan")])
    deck = build_deck(post, [], [], [], date(2026, 12, 7))
    assert deck.leads[0].facts == [("What happened", "A model shipped.")]


def test_previously_is_rechecked_against_history():
    members = [_item("TechCrunch")]
    url = members[0].citation
    for value, expected in [("Lab teases model", "28 Oct: Lab teases model"),
                            ("28 Oct: Lab teases model", "28 Oct: Lab teases model"),
                            ("Rejected headline", ""),
                            ("Something we never posted", "")]:
        deck = build_deck(_post([_story(url)]), [_ranked(members, url, previously=value)],
                          [], HISTORY, date(2026, 12, 7))
        assert deck.leads[0].previously == expected, value


def test_sources_deduplicate_in_story_order():
    a, b = _item("TechCrunch"), _item("The Verge")
    ranked = [_ranked([a], a.citation), _ranked([b], b.citation)]
    post = _post([_story(b.citation, source="The Verge"), _story(a.citation),
                  _story(b.citation, source="The Verge", tier="brief")])
    deck = build_deck(post, ranked, [], [], date(2026, 12, 7))
    assert deck.sources == [("The Verge", "theverge.com"), ("TechCrunch", "techcrunch.com")]


def test_members_are_recovered_from_items_when_not_attached():
    """A cluster that did not come through curate() in this process."""
    items = [_item("TechCrunch"), _item("The Verge")]
    c = Cluster(headline="Lab ships model", member_ids=[0, 1], primary_url=items[0].citation,
                importance=8, why_it_matters="Now.")
    deck = build_deck(_post([_story(items[0].citation)]), [RankedCluster(c)], items, [],
                      date(2026, 12, 7))
    assert deck.leads[0].outlets == 2


def test_members_from_a_mismatched_item_list_are_not_trusted():
    c = Cluster(headline="Lab ships model", member_ids=[0], primary_url="https://cited.example/x",
                importance=8, why_it_matters="Now.")
    deck = build_deck(_post([_story("https://cited.example/x")]), [RankedCluster(c)],
                      [_item("Unrelated")], [], date(2026, 12, 7))
    assert deck.leads[0].outlets == 0 and deck.leads[0].badge is None
