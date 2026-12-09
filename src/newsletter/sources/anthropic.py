"""Anthropic's own announcements, read from its sitemap.

Anthropic publishes no RSS (/rss.xml and /news/rss.xml 404), so until now its
posts reached us only second-hand through Google News, or through a third-party
scraper that can break silently. The sitemap is first-party, keyless and lists
every /news/ and /research/ page with a <lastmod>.

<lastmod> is a modification date, not a publish date: /news/ipo-close was
published 2026-11-20 and carried lastmod 2026-12-06, and a CMS bulk edit
re-saved some 40 old posts on 2026-12-01/02. So lastmod only nominates
candidates; each one is fetched and its real publish date read from the page
(`article:published_time`, falling back to JSON-LD `datePublished`), and pages
published before the window are dropped. Fetches are capped per run.

Parsed with the stdlib only - xml.etree for the sitemap, regex for meta tags.
"""

from __future__ import annotations

import html
import json
import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx

from ..config import ANTHROPIC_MAX_AGE_HOURS, ANTHROPIC_MAX_PAGES, ANTHROPIC_SITEMAP, PRIMARY
from ..models import Item

log = logging.getLogger(__name__)

# anthropic.com sits behind a bot filter that is friendlier to a browser agent.
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
SITEMAP_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
SECTIONS = ("/news/", "/research/")
# /research/team/<name> are index pages for each team, re-saved whenever a post
# is added to them; they are never themselves news.
EXCLUDED_PREFIXES = ("/research/team/",)

META_RE = re.compile(r"<meta\b[^>]*>", re.I)
ATTR_RE = re.compile(r'([a-zA-Z_:.-]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')')
JSONLD_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.I | re.S
)
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
# "<headline> \ Anthropic" is their <title> and sometimes og:title style.
TITLE_SUFFIX_RE = re.compile(r"\s*[\\|–—-]\s*Anthropic\s*$")
# Posts without their own description inherit the site's tagline, which says
# nothing about the post; JSON-LD usually carries the real one.
BOILERPLATE = "anthropic is an ai safety and research company"


def _parse_time(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        stamp = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _candidates(xml_bytes: bytes, cutoff: datetime) -> list[tuple[str, datetime]]:
    """(url, lastmod) for news/research pages modified inside the window, newest first."""
    root = ET.fromstring(xml_bytes)
    found: list[tuple[str, datetime]] = []
    for node in root.iter(f"{SITEMAP_NS}url"):
        loc = (node.findtext(f"{SITEMAP_NS}loc") or "").strip()
        path = urlsplit(loc).path
        if not any(path.startswith(s) and len(path) > len(s) for s in SECTIONS):
            continue
        if path.startswith(EXCLUDED_PREFIXES):
            continue
        lastmod = _parse_time(node.findtext(f"{SITEMAP_NS}lastmod"))
        # No lastmod means we cannot tell new from old without fetching every
        # page on the site, so these are left to the mirror feed and Google News.
        if lastmod is None or lastmod < cutoff:
            continue
        found.append((loc, lastmod))
    found.sort(key=lambda pair: pair[1], reverse=True)
    return found


def _meta(page: str) -> dict[str, str]:
    """Meta tags keyed by property/name, whichever order the attributes come in."""
    out: dict[str, str] = {}
    for tag in META_RE.findall(page):
        attrs = {k.lower(): (a if a else b) for k, a, b in ATTR_RE.findall(tag)}
        key = attrs.get("property") or attrs.get("name")
        if key and "content" in attrs and key not in out:
            out[key] = html.unescape(attrs["content"]).strip()
    return out


def _jsonld(page: str) -> dict:
    """The first JSON-LD object that looks like an article, or {}."""
    for block in JSONLD_RE.findall(page):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        nodes = data if isinstance(data, list) else data.get("@graph", [data])
        for node in nodes:
            if isinstance(node, dict) and ("datePublished" in node or "headline" in node):
                return node
    return {}


def _is_published_recently(published: datetime | None, cutoff: datetime) -> bool:
    if published is None:
        # lastmod already put it in the window; a silent drop is worse than a
        # candidate the ranker can reject on its own.
        return True
    # Anthropic stamps publish dates at midnight UTC (day precision), so a post
    # from late on the window's first day would otherwise look a day too old.
    if (published.hour, published.minute, published.second) == (0, 0, 0):
        published += timedelta(days=1)
    return published >= cutoff


def _clean_title(raw: str) -> str:
    return TITLE_SUFFIX_RE.sub("", re.sub(r"\s+", " ", html.unescape(raw))).strip()


def _page_item(url: str, lastmod: datetime, page: str, cutoff: datetime) -> Item | None:
    meta = _meta(page)
    ld = _jsonld(page)
    published = _parse_time(meta.get("article:published_time")) or _parse_time(
        ld.get("datePublished")
    )
    if not _is_published_recently(published, cutoff):
        return None

    title_match = TITLE_RE.search(page)
    title = _clean_title(
        meta.get("og:title") or (title_match.group(1) if title_match else "") or ld.get("headline", "")
    )
    if not title:
        return None

    summary = meta.get("og:description") or meta.get("description") or ""
    if not summary or summary.lower().startswith(BOILERPLATE):
        summary = html.unescape(str(ld.get("description") or "")).strip() or summary
    if summary.lower().startswith(BOILERPLATE):
        summary = ""

    return Item(
        title=title,
        url=url,
        source="Anthropic",
        weight=1.6,
        summary=summary[:600],
        published=(published or lastmod).isoformat(),
        tier=PRIMARY,
    )


def fetch_anthropic(
    now: datetime | None = None, *, client: httpx.Client | None = None
) -> list[Item]:
    """Anthropic news and research posts published in the last 48h. Never raises."""
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=ANTHROPIC_MAX_AGE_HOURS)
    own = client is None
    if own:
        client = httpx.Client(
            timeout=20.0, follow_redirects=True, headers={"User-Agent": USER_AGENT}
        )
    items: list[Item] = []
    try:
        response = client.get(ANTHROPIC_SITEMAP)
        response.raise_for_status()
        candidates = _candidates(response.content, cutoff)
        for url, lastmod in candidates[:ANTHROPIC_MAX_PAGES]:
            try:
                page = client.get(url)
                page.raise_for_status()
                item = _page_item(url, lastmod, page.text, cutoff)
            except Exception as exc:  # noqa: BLE001 - one page must not lose the rest
                log.warning("Anthropic page failed: %s (%s)", url, exc)
                continue
            if item:
                items.append(item)
    except Exception as exc:  # noqa: BLE001 - one dead source must not fail the run
        log.warning("feed failed: Anthropic (%s)", exc)
        return []
    finally:
        if own:
            client.close()
    log.info("%-18s %2d items", "Anthropic", len(items))
    return items
