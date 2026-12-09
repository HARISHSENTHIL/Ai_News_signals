"""Turn a written Post into the Deck the carousel renderer draws.

The split of responsibilities is the point of this module. The model wrote the
copy (headlines, facts, numbers, the question); everything that tells a reader
how far to trust a story - the badge, the outlet count, who else carried it,
the link to an earlier post - is computed here from the feed items, which the
model never sees as counts and could not be held to if it did. A model asked
"is this confirmed?" will say yes to a confident press write-up; a check for a
primary-tier member cannot be talked into it.
"""

from __future__ import annotations

import logging
import re
from datetime import date
from urllib.parse import urlparse

from .config import PRIMARY
from .curate import members_of, previously_links, resolve_previously
from .models import (
    BADGE_CONFIRMED,
    BADGE_REPORTED,
    BADGE_UNCONFIRMED,
    Deck,
    Item,
    Post,
    RankedCluster,
    SlideStory,
    StoryBlock,
)

log = logging.getLogger(__name__)

ALSO_MAX = 3
FALLBACK_LABEL = "What happened"

# The sources' own hedges. If the headline, the curator's summary or any
# quotable title uses one, the story is a report of a claim, and saying
# "Reported · 4 outlets" would make four outlets repeating a rumour look like
# corroboration. Word boundaries matter: "Reporters" and "leakage" are not hedges.
# The trailing (?!\w) rather than \b is so "report:" can end in punctuation.
REPORT_LANGUAGE = re.compile(
    r"\b(?:reportedly|reports?\s+says?|report:|according\s+to|allegedly|alleged|"
    r"rumou?rs?|rumou?red|leaks?|leaked|said\s+to|claims?|claimed)(?!\w)",
    re.IGNORECASE,
)


def _domain(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    return host.removeprefix("www.")


def _quotable_sources(members: list[Item]) -> list[str]:
    """Distinct quotable outlet names, primary sources first, in member order."""
    ordered = sorted(members, key=lambda m: m.tier != PRIMARY)
    return list(dict.fromkeys(m.source for m in ordered if m.quotable))


def outlet_count(members: list[Item]) -> int:
    """Independent desks behind a story. Signal-tier members do not count: a
    forum thread shows attention, not that anyone checked the story."""
    return len(_quotable_sources(members))


def badge(
    cluster_text: list[str], members: list[Item], cited_url: str = ""
) -> tuple[str, str] | None:
    """How far a reader can trust the story, from the evidence alone.

    Primary beats hedging: if the company's own announcement is a member, the
    event happened, whatever the press called it on the way in. The cited item
    names the badge when it is itself primary, so badge and credit agree.
    """
    primaries = sorted(
        (m for m in members if m.tier == PRIMARY), key=lambda m: m.citation != cited_url
    )
    primary = primaries[0] if primaries else None
    if primary is not None:
        return (BADGE_CONFIRMED, f"Confirmed · {primary.source}")

    titles = [m.title for m in members if m.quotable]
    if any(REPORT_LANGUAGE.search(text) for text in cluster_text + titles if text):
        return (BADGE_UNCONFIRMED, "Unconfirmed reports")

    outlets = outlet_count(members)
    if outlets == 0:
        # Nothing quotable to count; a "0 outlets" badge would read as a verdict.
        return None
    return (BADGE_REPORTED, f"Reported · {outlets} outlet" + ("s" if outlets != 1 else ""))


def also_reported(members: list[Item], story: StoryBlock) -> list[str]:
    """Other outlets that carried it, minus the one the slide already credits.

    Both the model's source_name and the cited item's own feed name are
    excluded, since the two can differ ("Anthropic" vs "Anthropic/news").
    """
    cited = {story.source_name.strip().casefold()}
    cited.update(m.source.casefold() for m in members if m.citation == story.source_url)
    others = [name for name in _quotable_sources(members) if name.casefold() not in cited]
    return others[:ALSO_MAX]


def _slide(
    story: StoryBlock,
    ranked: RankedCluster | None,
    items: list[Item],
    links: dict[str, str],
) -> SlideStory:
    slide = SlideStory(
        category=story.category,
        headline=story.headline,
        detail=story.detail,
        source_name=story.source_name,
        source_domain=_domain(story.source_url),
        facts=[(fact.label, fact.text) for fact in story.facts],
    )
    if story.is_lead and not slide.facts:
        slide.facts = [(FALLBACK_LABEL, story.detail)]

    if ranked is None:
        # write.py guarantees a match today, but a deck missing its trust
        # signals is better than no deck - the renderer hides absent parts.
        log.warning("no cluster for story %r - slide has no badge", story.headline[:50])
        return slide

    cluster = ranked.cluster
    members = members_of(cluster, items)
    slide.badge = badge([cluster.headline, cluster.why_it_matters], members, story.source_url)
    slide.outlets = outlet_count(members)
    slide.also = also_reported(members, story)
    # Re-checked against history even though curate.py already did: the deck
    # is what readers see, so it must never link a headline we did not post.
    slide.previously = resolve_previously(cluster.previously, links)
    return slide


def build_deck(
    post: Post,
    ranked: list[RankedCluster],
    items: list[Item],
    history: list[dict],
    run_date: date,
) -> Deck:
    """Assemble the carousel's content. Pure: no model calls, no I/O."""
    by_url = {r.cluster.primary_url: r for r in ranked}
    links = previously_links(history)

    leads: list[SlideStory] = []
    briefs: list[SlideStory] = []
    for story in post.stories:
        slide = _slide(story, by_url.get(story.source_url), items, links)
        (leads if story.is_lead else briefs).append(slide)

    sources = list(
        dict.fromkeys(
            (story.source_name, _domain(story.source_url)) for story in post.stories
        )
    )

    return Deck(
        run_date=run_date,
        hook=post.hook,
        subhook=post.subhook,
        leads=leads,
        briefs=briefs,
        numbers=[(n.figure, n.what, n.source_name) for n in post.numbers],
        question=post.question,
        sources=sources,
        image_query=post.image_query,
    )
