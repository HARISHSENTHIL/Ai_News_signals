"""Claude call 2: turn the top clusters into card copy and a caption.

The model sees only the clusters built in curate.py - titles, sources and URLs
that actually exist. Every story block must carry the source URL it came from,
so no claim can exist without an item behind it.
"""

from __future__ import annotations

import json
import logging
import re

from .config import (
    BRIEFS_MAX,
    LEADS_MAX,
    LEADS_MIN,
    PRIMARY,
    WRITE_EFFORT,
    WRITE_MODEL,
)
from .curate import members_of
from .llm import ask
from .models import BRIEF, CATEGORIES, LEAD, Cluster, Item, Number, Post, RankedCluster, StoryBlock
from .verify import corpus

log = logging.getLogger(__name__)

# The labels a lead's facts may carry, per category. Closed for the same reason
# CATEGORIES is: the label column on a slide is a fixed width, and a free-text
# label is also a place for the model to editorialise ("Huge win"). Stated in
# the prompt, repaired in code - unknown labels become GENERIC_LABEL.
FACT_LABELS: dict[str, tuple[str, ...]] = {
    "MODEL": ("What's new", "Who can use it", "Claimed performance", "Limits", "Price"),
    "TOOLS": ("What it does", "Who it's for", "How to get it", "Also announced"),
    "SECURITY": ("What happened", "What was exposed", "Who's affected", "Status", "What to do"),
    "POLICY": ("The rule", "Who it hits", "When", "Status"),
    "FUNDING": ("Who", "How much", "For what", "Investors"),
    "BUSINESS": ("The deal", "Why it matters", "What changes"),
    "RESEARCH": ("The finding", "Why it matters", "Caveat"),
    "NEWS": ("What happened", "The claim", "Why it matters", "Status"),
}
GENERIC_LABEL = "Detail"

# Slide limits. Over-long text is dropped rather than truncated: a cut-off fact
# can read as a different claim, while a missing one just leaves a shorter slide.
FACT_MAX_CHARS = 110
FACTS_MAX = 3
NUMBERS_MAX = 3
NUMBER_FIGURE_MAX_CHARS = 12
NUMBER_WHAT_MAX_CHARS = 90
QUESTION_MAX_CHARS = 90

# How much of each story's own coverage the writer sees. Four members at 300
# characters is enough for two or three facts; more mostly repeats the same
# wire copy and costs tokens on every one of up to nine stories.
MATERIAL_MEMBERS = 4
MATERIAL_SUMMARY_CHARS = 300


def _label_lines() -> str:
    return "\n".join(f"- {cat}: {' / '.join(labels)}" for cat, labels in FACT_LABELS.items())


SYSTEM = """You write a daily AI-news post for LinkedIn. The audience is \
developers and technically literate people who want to know what changed today \
without hype.

Voice: plain, specific, confident. No "game-changer", no "the future is here", \
no "buckle up", no emoji in the card copy. You may use at most two emoji in the \
caption. Never open the caption with a rhetorical question.

The card is 1080x1350 and holds a hook, a subhook and the story headlines, so the \
copy must be short enough to read at thumbnail size. Respect every character limit \
in the schema - text that overflows breaks the layout.

Grounding rules you must not break:
- Use only the information in the clusters provided. Never add a number, date, \
price, model name, benchmark result or quote that is not there.
- Every story's `source_url` must be copied verbatim from that cluster's \
`primary_url`, and `source_name` must match that source.
- If a cluster is thin, say less about it. Do not pad.

The caption lists every story - leads and briefs alike - with its source named in \
plain text, then closes with one short line. Hashtags go in the separate field, \
not the caption.

Two things to decide per story:

`tier` - how much room the story earns on the card.
- "lead" for a story a reader would want to know about today: a real launch, a \
funding round, a policy change, a security finding, a result that moves something.
- "brief" for a story that is genuine but minor: a routine version bump, an \
incremental addition, a story that only matters to people already following it.
- Judge each story on its own merit, not against a quota. Some days are heavy and \
some are thin; say so with the split rather than promoting filler or demoting \
real news to hit a number.

`category` - the card's left column. Exactly one of: MODEL, TOOLS, RESEARCH, \
FUNDING, POLICY, SECURITY, BUSINESS, NEWS. Use NEWS only when nothing else fits.

The post is also a carousel with one slide per lead, so each story carries more:

`facts` - 1 to 3 short labelled facts, written only from that story's own \
`material` (and its headline and why_it_matters). Each text is under 110 \
characters. The label must be one of the labels for the story's category:
""" + _label_lines() + """
Give every story facts, briefs included - a brief can be promoted to a lead. Skip \
any label the material does not answer. One supported fact beats three padded \
ones; a fact you cannot point to in the material must be left out.

`numbers` - 0 to 3 figures for a "By the numbers" slide: a count, an amount, a \
percentage that appears in the material, copied as written ("40+", "$2B"). \
`source_name` is the source_name of the story it came from. Never compute, round \
or convert a figure. If fewer than two strong figures exist, return an empty list.

`question` - one question for the closing slide about the top story, asking the \
reader's opinion. It makes no factual claim of its own, is under 90 characters \
and ends with "?". Use "" if no honest question fits."""


def _material(cluster: Cluster) -> list[dict]:
    """The story's own coverage, for facts the headline alone cannot carry.

    Signal-tier members are left out for the reason verify.py excludes them
    from its corpus: a forum title has had no editorial check, so nothing in it
    may become a fact on a slide. The cited item goes first, then primary
    sources, then by feed weight - the order we would trust them in.
    """
    members = [m for m in members_of(cluster, []) if m.quotable]
    members.sort(
        key=lambda m: (m.citation != cluster.primary_url, m.tier != PRIMARY, -m.weight)
    )
    out: list[dict] = []
    seen_titles: set[str] = set()
    for member in members:
        key = member.title.strip().casefold()
        if key in seen_titles:
            continue
        seen_titles.add(key)
        entry = {"source": member.source, "title": member.title}
        if member.summary:
            entry["summary"] = member.summary[:MATERIAL_SUMMARY_CHARS]
        out.append(entry)
        if len(out) == MATERIAL_MEMBERS:
            break
    return out


def _repair_facts(story: StoryBlock) -> None:
    """Hold facts to the vocabulary and the slide's room.

    Runs after the category repair, so labels are judged against the category
    the story will actually be shown under.
    """
    vocabulary = {label.casefold(): label for label in FACT_LABELS.get(story.category, ())}
    kept = []
    for fact in story.facts:
        text = " ".join(fact.text.split())
        if not text or len(text) > FACT_MAX_CHARS:
            log.info("dropping fact on %r: %d chars", story.headline[:40], len(text))
            continue
        label = vocabulary.get(fact.label.strip().casefold())
        if label is None:
            log.info("unknown fact label %r on %r - using %s", fact.label, story.headline[:40], GENERIC_LABEL)
            label = GENERIC_LABEL
        fact.label, fact.text = label, text
        kept.append(fact)
    story.facts = kept[:FACTS_MAX]


# Digit runs, with thousands separators and decimals kept together so "1,200"
# and "1200" compare equal and "4" is not found inside "40".
_DIGITS_RE = re.compile(r"\d+(?:[.,]\d+)*")


def _digit_runs(text: str) -> set[str]:
    return {run.replace(",", "") for run in _DIGITS_RE.findall(text)}


def _check_numbers(numbers: list[Number], stories: list[StoryBlock], items: list[Item]) -> list[Number]:
    """Keep only figures the sources actually printed, credited to a story we ran.

    A number is the claim a model is most likely to get subtly wrong - rounded,
    converted, or lifted from the wrong story - and the slide shows it in type
    three inches high. So every digit run in the figure must appear verbatim in
    the quotable source text, and the credit must be one of the post's sources.
    """
    corpus_digits = _digit_runs(corpus(items))
    names = {s.source_name.strip().casefold(): s.source_name for s in stories}
    kept: list[Number] = []
    for number in numbers:
        figure, what = number.figure.strip(), " ".join(number.what.split())
        runs = _digit_runs(figure)
        if not runs or not runs <= corpus_digits:
            log.info("dropping number %r: digits not in the sources", figure)
            continue
        name = names.get(number.source_name.strip().casefold())
        if name is None:
            log.info("dropping number %r: source %r is not in the post", figure, number.source_name)
            continue
        if not what or len(figure) > NUMBER_FIGURE_MAX_CHARS or len(what) > NUMBER_WHAT_MAX_CHARS:
            log.info("dropping number %r: does not fit the slide", figure)
            continue
        number.figure, number.what, number.source_name = figure, what, name
        kept.append(number)
    return kept[:NUMBERS_MAX]


def _check_question(question: str) -> str:
    question = " ".join(question.split())
    if question and (not question.endswith("?") or len(question) > QUESTION_MAX_CHARS):
        log.info("dropping closing question: %r", question[:60])
        return ""
    return question


def _shelve(stories: list[StoryBlock]) -> list[StoryBlock]:
    """Force the model's split into the shelf sizes the card can render.

    No JSON schema can say "3 to 5 leads and at most 4 briefs", so the model is
    asked in the prompt and corrected here. Stories arrive in the running order
    curate ranked them in, so promoting the first brief takes the strongest one
    available and demoting the last lead gives up the weakest - which is what
    makes a repair cheaper than a re-ask.
    """
    leads = [s for s in stories if s.is_lead]
    briefs = [s for s in stories if not s.is_lead]

    while len(leads) < LEADS_MIN and briefs:
        promoted = briefs.pop(0)
        promoted.tier = LEAD
        leads.append(promoted)
    while len(leads) > LEADS_MAX:
        demoted = leads.pop()
        demoted.tier = BRIEF
        briefs.insert(0, demoted)

    if len(briefs) > BRIEFS_MAX:
        log.info("dropping %d brief(s) past the card's room", len(briefs) - BRIEFS_MAX)
        briefs = briefs[:BRIEFS_MAX]

    log.info("shelved %d lead(s) and %d brief(s)", len(leads), len(briefs))
    return leads + briefs


def write_post(ranked: list[RankedCluster], limit: int = 0) -> Post:
    # Enough for a full card on a heavy day. Anything past this was ranked below
    # nine other stories and is not going to earn a line.
    limit = limit or LEADS_MAX + BRIEFS_MAX
    chosen = [r.cluster for r in ranked[:limit]]
    if not chosen:
        raise RuntimeError("No clusters to write about - the collection stage came up empty.")

    # Corroboration is deliberately withheld: it decided the running order, and a
    # count handed to the writer is just another number it could put in the
    # caption and get wrong.
    payload = [
        {
            "headline": cluster.headline,
            "why_it_matters": cluster.why_it_matters,
            "primary_url": cluster.primary_url,
            "importance": cluster.importance,
            "material": _material(cluster),
        }
        for cluster in chosen
    ]

    prompt = (
        f"Write today's post from these {len(payload)} stories, most important first.\n"
        f"Produce exactly {len(payload)} story blocks, in this order, each with a "
        f"`tier` and a `category`.\n"
        f"Aim for {LEADS_MIN}-{LEADS_MAX} leads and at most {BRIEFS_MAX} briefs; "
        f"anything beyond that is dropped, so put the weakest stories last.\n\n"
        f"{json.dumps(payload, ensure_ascii=False, indent=1)}"
    )

    post = ask(
        system=SYSTEM,
        prompt=prompt,
        schema=Post,
        effort=WRITE_EFFORT,
        model=WRITE_MODEL,
    )

    # The schema cannot enforce "copied verbatim", so check it here.
    allowed = {cluster.primary_url for cluster in chosen}
    for story in post.stories:
        if story.source_url not in allowed:
            raise RuntimeError(
                f"Model cited a url that was not in its input: {story.source_url}"
            )

    # Same reason the tier split is repaired rather than trusted: the vocabulary
    # lives in a field description, which is guidance, not a constraint.
    for story in post.stories:
        upper = story.category.strip().upper()
        if upper not in CATEGORIES:
            log.info("unknown category %r on %r - using NEWS", story.category, story.headline[:40])
            upper = "NEWS"
        story.category = upper
        _repair_facts(story)

    post.stories = _shelve(post.stories)

    # Checked against the stories that survived shelving, so a figure cannot
    # be credited to a brief that was dropped for lack of room.
    material = [m for cluster in chosen for m in members_of(cluster, []) if m.quotable]
    post.numbers = _check_numbers(post.numbers, post.stories, material)
    post.question = _check_question(post.question)

    log.info(
        "write: %d story blocks, %d facts, %d numbers, caption %d chars",
        len(post.stories),
        sum(len(story.facts) for story in post.stories),
        len(post.numbers),
        len(post.caption),
    )
    return post
