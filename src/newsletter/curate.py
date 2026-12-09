"""Stage 3 of dedup, plus ranking - one Claude call.

Hashing cannot tell that "Anthropic ships Opus 5.5" and "New Claude model tops
the benchmarks" are the same event. A model can. At ~180 candidates this costs
about two cents and replaces an embedding + graph-clustering pipeline.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import date

from .config import CURATE_EFFORT, CURATE_MAX_TOKENS, CURATE_MODEL, MAX_CANDIDATES
from .llm import ask
from .models import Cluster, Curation, Item, RankedCluster

log = logging.getLogger(__name__)

SYSTEM = """You are the editor of a daily AI newsletter. You are given today's \
candidate stories, each scraped from a feed, and recently published posts.

Your job has two parts:

1. CLUSTER. Group every candidate that reports the same real-world event into one \
cluster, however differently they are worded. A lab's announcement, a news site's \
write-up of it and a Reddit thread about it are ONE cluster. Two different models \
released by the same company on the same day are TWO clusters. Every candidate id \
appears in at most one cluster. Candidates that are not newsworthy may be left out \
of every cluster.

2. RANK. Score each cluster's importance from 1 to 10. Weight by: how many people \
it affects, whether it is a real capability or availability change versus an \
announcement of an intention, and whether a practitioner would change what they do \
tomorrow. Fundraising rounds and benchmark claims rank low unless they are enormous. \
Incremental arXiv preprints rank low. Corporate drama ranks low.

Each candidate carries a `kind`:
- "primary" - the announcement itself, a shipped release, or a paper. Most trustworthy.
- "reported" - journalism about an event.
- "signal" - a forum or community post. It tells you people are paying attention, \
so use it when judging importance and do list it in `member_ids`, but never choose \
it as `primary_url`.

Rules you must not break:
- Every cluster must be about AI. Several feeds carry general technology and \
security news, and a story that would be just as true in a world without AI does \
not belong in this newsletter - give it importance 1. A vulnerability in an AI \
system, model or agent counts; a vulnerability in an unrelated language runtime \
or web framework does not.
- `primary_url` must be copied verbatim from one of that cluster's own candidates, \
and must belong to a "primary" or "reported" candidate. Prefer the original \
announcement over coverage of it.
- `why_it_matters` must be supported by the candidate titles and summaries you were \
given. If you do not know the consequence, describe what happened instead. Never \
invent a number, a date, a price or a benchmark result.
- If a cluster covers a story that already appeared in a recent post, give it \
importance 1 so it drops out.

`previously` links a story to an earlier post. Fill it only when the cluster is a \
NEW development of a story in RECENTLY PUBLISHED - a follow-up, a response, a \
ruling on something we covered, the next step - and copy that headline exactly, \
character for character, without the date. A repeat of the same news is not a \
development: it gets importance 1 and an empty `previously`. Never link to a \
headline from RECENTLY REJECTED, and use "" whenever you are unsure."""


def _posted_indices(history: list[dict]) -> set[int]:
    """Positions of the rows for posts that went out and are still up.

    Only these may be linked from a slide as "previously": a rejected row is a
    draft nobody saw, and a published row followed by a retraction for the same
    date points at a post that has been taken down. Walking backwards means a
    re-publish after a retraction still counts.
    """
    posted: set[int] = set()
    retracted_dates: set[str] = set()
    for index in range(len(history) - 1, -1, -1):
        entry = history[index]
        if entry.get("status") == "retracted":
            retracted_dates.add(entry.get("date", ""))
        elif entry.get("status") == "published" and entry.get("date", "") not in retracted_dates:
            posted.add(index)
    return posted


def _posted_rows(history: list[dict]) -> list[dict]:
    posted = _posted_indices(history)
    return [entry for index, entry in enumerate(history) if index in posted]


def _history_block(history: list[dict]) -> str:
    posted_at = _posted_indices(history)
    posted = [e for i, e in enumerate(history) if i in posted_at]
    # Everything else still counts as "do not repeat" - a rejected draft's
    # stories are exactly what a regenerate must not hand back - but none of it
    # may be linked as `previously`, so it is listed separately.
    other = [e for i, e in enumerate(history) if i not in posted_at]

    def lines(entries: list[dict]) -> list[str]:
        return [f"- {e.get('date', '?')}: {h}" for e in entries for h in e.get("headlines", [])]

    published = lines(posted)[:40]
    rejected = lines(other)[:40]
    block = "RECENTLY PUBLISHED (do not repeat these):\n"
    block += "\n".join(published) if published else "No recent posts."
    if rejected:
        block += "\n\nRECENTLY REJECTED (do not repeat these either):\n" + "\n".join(rejected)
    return block


def _norm(headline: str) -> str:
    return " ".join(headline.split()).casefold()


def previously_links(history: list[dict]) -> dict[str, str]:
    """Normalised posted headline -> the "28 Oct: headline" a slide shows.

    History is oldest first, so a headline posted twice links to the latest.
    """
    links: dict[str, str] = {}
    for entry in _posted_rows(history):
        try:
            day = date.fromisoformat(entry.get("date", ""))
        except ValueError:
            continue
        for headline in entry.get("headlines", []):
            if headline.strip():
                links[_norm(headline)] = f"{day.day} {day:%b}: {headline.strip()}"
    return links


def resolve_previously(value: str, links: dict[str, str]) -> str:
    """The display link for a model-supplied headline, or "" if it is not ours.

    The schema cannot say "copied from the history", so an invented or
    paraphrased headline - or one from a rejected draft - is dropped here
    rather than shown to readers as something we posted. Already-resolved
    values pass through, so this is safe to apply twice.
    """
    if not value.strip():
        return ""
    if value in links.values():
        return value
    return links.get(_norm(value), "")


def _priority(item: Item) -> tuple[float, int]:
    # Weight is the editorial dial; votes break ties within a feed. The cut has to
    # be deliberate now that the feed list can produce more candidates than
    # MAX_CANDIDATES - left unsorted, fetch order would decide which lab
    # announcements the ranker never gets to see.
    return (item.weight, item.points or 0)


def _candidates(items: list[Item]) -> list[Item]:
    """What the model sees, in the order its member_ids index into."""
    return sorted(items, key=_priority, reverse=True)[:MAX_CANDIDATES]


def members_of(cluster: Cluster, items: list[Item]) -> list[Item]:
    """The feed items behind a cluster.

    Normally the list curate() attached. For a cluster built anywhere else, the
    ids are re-resolved against the same candidate ordering - but only trusted
    if the cited url is among them, because ids resolved against a different
    item list would silently attach another story's sources.
    """
    if cluster._members:
        return list(cluster._members)
    pool = _candidates(items)
    members = [pool[i] for i in cluster.member_ids if 0 <= i < len(pool)]
    if not any(m.citation == cluster.primary_url for m in members):
        return []
    return members


# Shorter than this and two different Google News redirects still look alike:
# they all open "https://news.google.com/rss/articles/CBMi" (41 characters).
REPAIR_MIN_PREFIX = 60


def _repair_url(url: str, members: list[Item]) -> str | None:
    """The cluster member the model meant, when it miscopied that member's URL.

    Google News hands out opaque 250-660 character redirects, and the model
    copies them imperfectly - two clusters were dropped for it on 2026-12-07.
    A repair is still code-enforced grounding: the answer must be one of the
    cluster's own members, sharing a long prefix with what the model wrote, and
    the best match must be unique. Anything less stays dropped.
    """
    scored = sorted(
        ((len(os.path.commonprefix([url, key])), key)
         for key in {m.canonical or m.url for m in members}),
        reverse=True,
    )
    if not scored or scored[0][0] < REPAIR_MIN_PREFIX:
        return None
    if len(scored) > 1 and scored[1][0] == scored[0][0]:
        return None
    return scored[0][1]


def curate(items: list[Item], history: list[dict]) -> list[RankedCluster]:
    """Cluster and rank candidates. Returns clusters sorted by blended score."""
    candidates = _candidates(items)
    payload = [item.for_prompt(i) for i, item in enumerate(candidates)]
    links = previously_links(history)

    prompt = (
        f"{_history_block(history)}\n\n"
        f"TODAY'S CANDIDATES ({len(payload)}):\n"
        f"{json.dumps(payload, ensure_ascii=False, indent=1)}"
    )

    result = ask(
        system=SYSTEM,
        prompt=prompt,
        schema=Curation,
        effort=CURATE_EFFORT,
        model=CURATE_MODEL,
        max_tokens=CURATE_MAX_TOKENS,
    )

    by_url = {item.canonical or item.url: item for item in candidates}
    ranked: list[RankedCluster] = []
    unquotable = 0
    domain_only = 0

    for cluster in result.clusters:
        members = [candidates[i] for i in cluster.member_ids if 0 <= i < len(candidates)]

        # The schema cannot enforce "copied verbatim from the candidates", so we do.
        if cluster.primary_url not in by_url:
            repaired = _repair_url(cluster.primary_url, members)
            if repaired is None:
                log.warning("dropping cluster with invented url: %s", cluster.primary_url[:120])
                continue
            log.info("repaired a miscopied url to its member's: %s", repaired[:80])
            cluster.primary_url = repaired
        # The schema can no longer bound this (strict mode rejects numeric
        # bounds), so clamp it here rather than trusting the model.
        cluster.importance = max(1, min(10, cluster.importance))

        primary = by_url[cluster.primary_url]

        # The prompt asks for a quotable primary_url; this makes it true. A signal
        # source may raise a story's rank but never be cited for it, so re-point
        # the citation at a member we can stand behind. A story that only forums
        # carry has no such member, and goes.
        if not primary.quotable:
            swap = next((m for m in members if m.quotable), None)
            if swap is None:
                log.info("dropping signal-only cluster: %s", cluster.headline[:60])
                unquotable += 1
                continue
            primary = swap

        # Prefer whichever member links straight to the article. A Google News
        # item is a redirect that cites only its publisher's domain, so if any
        # other feed carried the same story we would rather send readers there
        # and keep the deep link. Falling back to the domain is what preserves
        # the labs that publish no usable feed of their own - Anthropic's blog
        # reaches us only through Google News - instead of dropping them.
        if not primary.deep_link:
            better = next((m for m in members if m.quotable and m.deep_link), None)
            if better is not None:
                primary = better
            else:
                domain_only += 1

        cluster.primary_url = primary.citation
        cluster._members = members

        linked = resolve_previously(cluster.previously, links)
        if cluster.previously and not linked:
            log.info("dropping previously link not in history: %r", cluster.previously[:60])
        cluster.previously = linked

        # Every distinct source counts, signal included: telling us a story has
        # attention is exactly what a signal source is for. See RankedCluster.
        sources = tuple(dict.fromkeys(member.source for member in members))
        ranked.append(RankedCluster(cluster=cluster, sources=sources))

    ranked.sort(key=lambda r: r.score, reverse=True)
    log.info(
        "curate: %d candidates -> %d clusters (%d signal-only dropped, "
        "%d cited by domain), top corroboration %d",
        len(payload),
        len(ranked),
        unquotable,
        domain_only,
        max((r.corroboration for r in ranked), default=0),
    )
    return ranked
