"""The carousel's extra copy, and the code that holds it to the sources.

Facts, figures and a closing question all reach a slide, and a slide is read as
a statement of fact. The model is asked to ground each one in the material it
was given; these tests pin down what code does when it does not - and that the
material it is given now includes each story's own coverage.
"""

from __future__ import annotations

from newsletter import curate as curate_mod
from newsletter import write as write_mod
from newsletter.config import PRIMARY, REPORTED, SIGNAL
from newsletter.models import Cluster, Curation, Fact, Item, Number, Post, RankedCluster, StoryBlock
from newsletter.verify import unsupported_terms

URL_A = "https://developer.android.com/news/agents"
URL_B = "https://techcrunch.com/2026/12/07/funding"


def _item(title, url, source, tier=REPORTED, summary="", weight=1.0):
    return Item(title=title, url=url, source=source, canonical=url, tier=tier,
                summary=summary, weight=weight)


ANDROID = [
    _item("Android Studio adds AI agents", URL_A, "Android Developers", PRIMARY,
          summary="More than 40+ coding agents now work inside Android Studio, "
                  "available to 1,200 enterprise teams today."),
    _item("Google puts agents in Android Studio", "https://theverge.com/a", "The Verge",
          summary="The Verge coverage of the agents launch. " + "x" * 600),
    _item("Agents in Android Studio, hands on", "https://arstechnica.com/a", "Ars Technica",
          summary="Ars tried it."),
    _item("Android Studio agents explained", "https://zdnet.com/a", "ZDNet",
          summary="ZDNet explains."),
    _item("Another write-up", "https://wired.com/a", "Wired", summary="Wired too."),
    _item("Show HN: I hate this", "https://news.ycombinator.com/item?id=1", "Hacker News",
          SIGNAL, summary="FORUM-ONLY-SECRET"),
]
FUNDING = [
    _item("Startup raises $300M", URL_B, "TechCrunch", summary="A $300M Series C round."),
]


def _cluster(headline, url, members):
    c = Cluster(headline=headline, member_ids=[], primary_url=url, importance=8,
                why_it_matters="Developers get agents in the IDE.")
    c._members = members
    return c


def _ranked():
    return [
        RankedCluster(_cluster("Android Studio gets agents", URL_A, ANDROID), ("a",)),
        RankedCluster(_cluster("Startup raises money", URL_B, FUNDING), ("b",)),
    ]


def _story(url=URL_A, source="Android Developers", category="TOOLS", tier="lead", facts=()):
    return StoryBlock(headline="Android Studio gets agents", detail="Agents land in the IDE.",
                      source_name=source, source_url=url, category=category, tier=tier,
                      facts=list(facts))


def _post(stories, numbers=(), question=""):
    return Post(hook="Agents in the IDE", subhook="And a big round", stories=stories,
                caption="c", hashtags=["ai"], image_query="laptop code",
                numbers=list(numbers), question=question)


def _write(monkeypatch, post: Post) -> tuple[Post, dict]:
    seen: dict = {}

    def fake_ask(**kwargs):
        seen.update(kwargs)
        return post

    monkeypatch.setattr(write_mod, "ask", fake_ask)
    return write_mod.write_post(_ranked()), seen


def _two_stories(**lead):
    return [
        _story(**lead),
        _story(url=URL_B, source="TechCrunch", category="FUNDING", tier="lead"),
        _story(url=URL_B, source="TechCrunch", category="FUNDING", tier="lead"),
    ]


# --- the prompt -------------------------------------------------------------


def test_prompt_carries_each_storys_member_material(monkeypatch):
    _, seen = _write(monkeypatch, _post(_two_stories()))
    prompt = seen["prompt"]
    assert "More than 40+ coding agents now work inside Android Studio" in prompt
    assert "Ars tried it." in prompt
    assert "A $300M Series C round." in prompt


def test_material_skips_signal_caps_members_and_summary_length(monkeypatch):
    _, seen = _write(monkeypatch, _post(_two_stories()))
    prompt = seen["prompt"]
    assert "FORUM-ONLY-SECRET" not in prompt          # signal tier never becomes material
    assert "Wired too." not in prompt                 # fifth quotable member is past the cap
    assert "x" * 300 not in prompt                    # 300-char summary cap
    assert "x" * 200 in prompt


def test_material_puts_the_cited_item_first():
    material = write_mod._material(_ranked()[0].cluster)
    assert material[0]["source"] == "Android Developers"
    assert len(material) == write_mod.MATERIAL_MEMBERS


def test_system_prompt_states_the_label_vocabulary():
    assert "Claimed performance" in write_mod.SYSTEM
    assert "What was exposed" in write_mod.SYSTEM


# --- facts ------------------------------------------------------------------


def test_unknown_label_is_repaired_to_detail_and_known_label_canonicalised(monkeypatch):
    facts = [Fact(label="what it does", text="Runs coding agents inside the IDE."),
             Fact(label="Hot take", text="Available to enterprise teams.")]
    post, _ = _write(monkeypatch, _post(_two_stories(facts=facts)))
    assert [f.label for f in post.stories[0].facts] == ["What it does", "Detail"]


def test_label_from_another_category_is_not_accepted(monkeypatch):
    facts = [Fact(label="Price", text="Free during preview.")]  # a MODEL label on TOOLS
    post, _ = _write(monkeypatch, _post(_two_stories(facts=facts)))
    assert post.stories[0].facts[0].label == "Detail"


def test_oversized_and_empty_facts_are_dropped_and_capped_at_three(monkeypatch):
    facts = [Fact(label="What it does", text="y" * 111),
             Fact(label="Who it's for", text="   "),
             Fact(label="What it does", text="One."),
             Fact(label="Who it's for", text="Two."),
             Fact(label="How to get it", text="Three."),
             Fact(label="Also announced", text="Four.")]
    post, _ = _write(monkeypatch, _post(_two_stories(facts=facts)))
    assert [f.text for f in post.stories[0].facts] == ["One.", "Two.", "Three."]


def test_fact_at_exactly_the_limit_is_kept(monkeypatch):
    facts = [Fact(label="What it does", text="z" * write_mod.FACT_MAX_CHARS)]
    post, _ = _write(monkeypatch, _post(_two_stories(facts=facts)))
    assert len(post.stories[0].facts) == 1


# --- numbers ----------------------------------------------------------------


def test_number_kept_when_digits_in_sources_and_source_in_post(monkeypatch):
    numbers = [Number(figure="40+", what="coding agents in Android Studio",
                      source_name="android developers"),
               Number(figure="1200", what="enterprise teams", source_name="Android Developers")]
    post, _ = _write(monkeypatch, _post(_two_stories(), numbers=numbers))
    # Credit normalised to the story's spelling; "1200" matches the source's "1,200".
    assert [(n.figure, n.source_name) for n in post.numbers] == [
        ("40+", "Android Developers"), ("1200", "Android Developers")]


def test_number_dropped_when_digits_absent_from_sources(monkeypatch):
    numbers = [Number(figure="45+", what="agents", source_name="Android Developers"),
               Number(figure="4", what="agents", source_name="Android Developers"),
               Number(figure="Dozens", what="agents", source_name="Android Developers")]
    post, _ = _write(monkeypatch, _post(_two_stories(), numbers=numbers))
    # "4" must not be found inside "40"; a figure with no digits is not a number.
    assert post.numbers == []


def test_number_from_signal_only_text_is_dropped(monkeypatch):
    ranked = _ranked()
    ranked[0].cluster._members = ANDROID + [
        _item("777 upvotes", "https://reddit.com/x", "r/LocalLLaMA", SIGNAL, summary="777")]
    monkeypatch.setattr(write_mod, "ask", lambda **_: _post(
        _two_stories(), numbers=[Number(figure="777", what="x", source_name="TechCrunch")]))
    assert write_mod.write_post(ranked).numbers == []


def test_number_dropped_when_source_not_in_post(monkeypatch):
    numbers = [Number(figure="$300M", what="Series C", source_name="Bloomberg")]
    post, _ = _write(monkeypatch, _post(_two_stories(), numbers=numbers))
    assert post.numbers == []


def test_numbers_capped_at_three(monkeypatch):
    numbers = [Number(figure="$300M", what=f"round {i}", source_name="TechCrunch")
               for i in range(5)]
    post, _ = _write(monkeypatch, _post(_two_stories(), numbers=numbers))
    assert len(post.numbers) == 3


# --- question ---------------------------------------------------------------


def test_valid_question_is_kept(monkeypatch):
    post, _ = _write(monkeypatch, _post(_two_stories(),
                                        question="Would you let an agent edit your app?"))
    assert post.question == "Would you let an agent edit your app?"


def test_question_without_question_mark_is_stripped(monkeypatch):
    post, _ = _write(monkeypatch, _post(_two_stories(), question="Agents are the future."))
    assert post.question == ""


def test_overlong_question_is_stripped(monkeypatch):
    post, _ = _write(monkeypatch, _post(_two_stories(), question="Why " + "a" * 90 + "?"))
    assert post.question == ""


# --- verify sees the new copy -----------------------------------------------


def test_unsupported_terms_scans_facts_numbers_and_question():
    story = _story(facts=[Fact(label="What it does", text="Works with Zorblax tooling.")])
    post = _post([story],
                 numbers=[Number(figure="40+", what="agents beat Quintor", source_name="x")],
                 question="Is Vexamo next?")
    flagged = unsupported_terms(post, ANDROID)
    assert {"Zorblax", "Quintor", "Vexamo"} <= set(flagged)


def test_fact_labels_are_not_scanned():
    story = _story(facts=[Fact(label="Claimed performance", text="Agents work inside Android Studio.")])
    assert unsupported_terms(_post([story]), ANDROID) == []


# --- curate: previously links -----------------------------------------------

HISTORY = [
    {"date": "2026-10-28", "status": "published",
     "headlines": ["DeepMind's Genie 4 world model adds audio"]},
    {"date": "2026-10-29", "status": "rejected",
     "headlines": ["Rejected draft headline about Gemini"]},
    {"date": "2026-10-30", "status": "published",
     "headlines": ["Retracted story about Llama"]},
    {"date": "2026-10-30", "status": "retracted", "posts": {"linkedin": "x"}},
]


def _curate(monkeypatch, previously: str, history=HISTORY):
    items = [_item("Genie 4 opens to developers", "https://deepmind.google/genie", "Google DeepMind", PRIMARY)]
    seen: dict = {}

    def fake_ask(**kwargs):
        seen.update(kwargs)
        return Curation(clusters=[Cluster(
            headline="Genie 4 opens to developers", member_ids=[0],
            primary_url="https://deepmind.google/genie", importance=7,
            why_it_matters="Developers can build on it.", previously=previously)])

    monkeypatch.setattr(curate_mod, "ask", fake_ask)
    return curate_mod.curate(items, history), seen


def test_previously_exact_match_is_mapped_to_dated_link(monkeypatch):
    ranked, _ = _curate(monkeypatch, "  deepmind's genie 4 WORLD model adds audio ")
    assert ranked[0].cluster.previously == "28 Oct: DeepMind's Genie 4 world model adds audio"


def test_invented_previously_is_dropped(monkeypatch):
    ranked, _ = _curate(monkeypatch, "DeepMind's Genie 4 adds sound")
    assert ranked[0].cluster.previously == ""


def test_rejected_rows_cannot_be_linked_but_are_still_shown(monkeypatch):
    ranked, seen = _curate(monkeypatch, "Rejected draft headline about Gemini")
    assert ranked[0].cluster.previously == ""
    published, rejected = seen["prompt"].split("RECENTLY REJECTED")
    assert "Rejected draft headline about Gemini" in rejected
    assert "Rejected draft headline about Gemini" not in published


def test_a_retracted_post_cannot_be_linked(monkeypatch):
    ranked, _ = _curate(monkeypatch, "Retracted story about Llama")
    assert ranked[0].cluster.previously == ""


def test_republished_after_retraction_can_be_linked(monkeypatch):
    history = HISTORY + [{"date": "2026-10-30", "status": "published",
                          "headlines": ["Retracted story about Llama"]}]
    ranked, _ = _curate(monkeypatch, "Retracted story about Llama", history)
    assert ranked[0].cluster.previously == "30 Oct: Retracted story about Llama"


def test_curate_attaches_member_items(monkeypatch):
    ranked, _ = _curate(monkeypatch, "")
    assert [m.source for m in ranked[0].cluster._members] == ["Google DeepMind"]
    assert "_members" not in ranked[0].cluster.model_dump()


# --- repairing a miscopied primary_url ---------------------------------------

from newsletter.curate import _repair_url  # noqa: E402
from newsletter.models import Item  # noqa: E402

GN = "https://news.google.com/rss/articles/CBMiwwFBVV95cUxNeTVScVJwTnhqc1VRTmF5b01lSzB3eXhoQXpX"


def _url_item(url):
    return Item(title="t", url=url, source="s", canonical=url)


def test_a_miscopied_long_url_is_repaired_to_its_member():
    members = [_url_item(GN + "Z2dOMzhhOG03TFc2T1NC?oc=5"), _url_item("https://techcrunch.com/a")]
    assert _repair_url(GN + "Z2dOMzhhOG03TFc2TlNC?oc=5", members) == members[0].url


def test_two_google_news_links_sharing_only_the_common_prefix_are_not_confused():
    members = [_url_item("https://news.google.com/rss/articles/CBMiAAAA" + "x" * 80)]
    assert _repair_url("https://news.google.com/rss/articles/CBMiBBBB" + "y" * 80, members) is None


def test_an_ambiguous_repair_is_refused():
    members = [_url_item(GN + "AAAA"), _url_item(GN + "BBBB")]
    assert _repair_url(GN + "CCCC", members) is None


def test_a_url_from_outside_the_cluster_is_never_chosen():
    assert _repair_url(GN + "X", []) is None
