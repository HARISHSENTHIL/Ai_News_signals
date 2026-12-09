"""New repositories under the AI labs' own GitHub orgs.

Code and weights releases frequently land as a fresh repo before (or instead
of) a blog post - DeepSeek and Qwen in particular ship that way. One search
call covers every org: repeated `org:` qualifiers are OR'ed by GitHub.

Keyless works, but unauthenticated search is 10 requests/minute per IP and
GitHub Actions runners share IPs, so a neighbour's job can spend our quota.
Actions hands every job a free GITHUB_TOKEN; when it is set we send it, which
lifts search to 30/minute scoped to us. No token is ever required.

PRIMARY: a repo published by the lab's own org is the release itself.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone

import httpx

from ..config import (
    GITHUB_LOOKBACK_DAYS,
    GITHUB_MIN_STARS,
    GITHUB_ORGS,
    GITHUB_REPOS_MAX,
    GITHUB_SEARCH_API,
    PRIMARY,
)
from ..models import Item

log = logging.getLogger(__name__)

USER_AGENT = "ai-newsletter/0.1 (+https://github.com/)"


def _query(now: datetime) -> str:
    since = (now - timedelta(days=GITHUB_LOOKBACK_DAYS)).date().isoformat()
    # Spaces, not "+": httpx encodes params, and a literal "+" would arrive as
    # %2B and be searched for as text.
    return " ".join([f"created:>{since}", *(f"org:{org}" for org in GITHUB_ORGS)])


def _headers() -> dict[str, str]:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _to_item(repo: dict) -> Item:
    owner = (repo.get("owner") or {}).get("login") or repo["full_name"].split("/")[0]
    name = repo.get("name") or repo["full_name"].split("/")[-1]
    description = (repo.get("description") or "").strip()
    stars = repo.get("stargazers_count") or 0
    created = repo.get("created_at") or ""
    title = f"{owner} open-sources {name}" + (f": {description}" if description else "")
    return Item(
        title=title,
        url=repo["html_url"],
        source=f"GitHub/{owner}",
        weight=1.2,
        summary=f"{description} ({stars} stars since {created[:10]})".strip(),
        published=created,
        points=stars,
        tier=PRIMARY,
    )


def fetch_github_repos(
    now: datetime | None = None, *, client: httpx.Client | None = None
) -> list[Item]:
    """Lab-org repos created in the last two days with real traction. Never raises."""
    now = now or datetime.now(timezone.utc)
    params = {"q": _query(now), "sort": "stars", "order": "desc", "per_page": 20}
    try:
        if client is None:
            with httpx.Client(timeout=20.0) as own:
                response = own.get(GITHUB_SEARCH_API, params=params, headers=_headers())
        else:
            response = client.get(GITHUB_SEARCH_API, params=params, headers=_headers())
        response.raise_for_status()
        repos = response.json().get("items") or []
        items = [
            _to_item(r)
            for r in repos
            if (r.get("stargazers_count") or 0) >= GITHUB_MIN_STARS and r.get("html_url")
        ]
    except Exception as exc:  # noqa: BLE001 - one dead source must not fail the run
        log.warning("feed failed: GitHub repos (%s)", exc)
        return []
    items.sort(key=lambda i: i.points or 0, reverse=True)
    items = items[:GITHUB_REPOS_MAX]
    log.info("%-18s %2d items", "GitHub repos", len(items))
    return items
