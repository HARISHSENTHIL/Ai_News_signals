"""Instagram publishing via the Graph API.

Two steps, always: create a media container pointing at a publicly reachable
JPEG, then publish that container. Meta fetches the image itself, which is why
the card has to be committed to a public repo before this runs.

INSTAGRAM_FORMAT picks what goes out (see config.FORMATS):

- "card": one container with the image and caption, then publish it.
- "carousel": one child container per slide (`is_carousel_item`, no caption),
  each waited on until FINISHED; then a parent container with
  `media_type=CAROUSEL`, the children's ids and the caption; then publish the
  parent. Up to SLIDES_MAX slides, JPEG at 1080x1350 (4:5, which Meta allows).
  A carousel counts as one post against the daily publishing cap.

A carousel asked for on a day with fewer than two slide URLs falls back to the
card with a warning, and so does a carousel that fails at any step before
media_publish. A failed media_publish raises: the post may exist by then.
"""

from __future__ import annotations

import logging
import time

import httpx

from .. import config
from ..config import env
from .base import Card, PublishResult

log = logging.getLogger(__name__)

# v26.0 is current as of 2026; override with GRAPH_VERSION if Meta moves on.
DEFAULT_GRAPH_VERSION = "v26.0"
CAPTION_LIMIT = 2200

# "You reached maximum number of posts" - the daily publishing cap.
RATE_LIMIT_CODES = {9, 2207042}
# How long to wait for Meta to finish fetching our image.
CONTAINER_TIMEOUT_S = 90
CONTAINER_POLL_S = 3


class InstagramError(RuntimeError):
    pass


def _format() -> str:
    """INSTAGRAM_FORMAT, validated. Read from config on every call so tests and
    long-lived processes see the current value."""
    value = (config.INSTAGRAM_FORMAT or "").strip().lower()
    if value not in config.FORMATS:
        raise InstagramError(
            f"INSTAGRAM_FORMAT is {config.INSTAGRAM_FORMAT!r}; "
            f"allowed values are {', '.join(config.FORMATS)}"
        )
    return value


class InstagramPublisher:
    name = "instagram"

    def __init__(self) -> None:
        self.user_id = env("IG_USER_ID", required=True)
        self.token = env("IG_ACCESS_TOKEN", required=True)
        self.base = f"https://graph.facebook.com/{env('GRAPH_VERSION', DEFAULT_GRAPH_VERSION)}"
        # Fail on a typo'd format before preflight or any container is created.
        _format()

    # --- http -------------------------------------------------------------

    def _request(self, method: str, path: str, **params) -> dict:
        params["access_token"] = self.token
        with httpx.Client(timeout=60.0) as client:
            response = client.request(method, f"{self.base}/{path}", params=params)
        payload = response.json()
        if "error" in payload:
            error = payload["error"]
            code = error.get("code")
            subcode = error.get("error_subcode")
            message = error.get("message", "unknown error")
            if code in RATE_LIMIT_CODES or subcode in RATE_LIMIT_CODES:
                raise InstagramError(f"daily publishing cap reached: {message}")
            raise InstagramError(f"graph api error {code}/{subcode}: {message}")
        response.raise_for_status()
        return payload

    # --- api --------------------------------------------------------------

    def quota(self) -> tuple[int, int]:
        """(used, total) posts in the current 24-hour window.

        Meta's own docs disagree on the cap (50 vs 100), so we read it live
        rather than hardcoding either number.
        """
        data = self._request(
            "GET",
            f"{self.user_id}/content_publishing_limit",
            fields="config,quota_usage",
        )
        entry = (data.get("data") or [{}])[0]
        used = entry.get("quota_usage", 0)
        total = (entry.get("config") or {}).get("quota_total", 0)
        return used, total

    def preflight(self) -> str:
        used, total = self.quota()
        if total and used >= total:
            raise InstagramError(f"daily publishing cap reached ({used}/{total})")
        return f"instagram ok - {used}/{total or '?'} posts used in the last 24h"

    def _wait_for_container(self, container_id: str) -> None:
        """Block until Meta has fetched the image, or give up with a clear reason."""
        deadline = time.monotonic() + CONTAINER_TIMEOUT_S
        last = "UNKNOWN"
        while time.monotonic() < deadline:
            data = self._request("GET", container_id, fields="status_code,status")
            last = data.get("status_code", "UNKNOWN")
            if last == "FINISHED":
                return
            if last in ("ERROR", "EXPIRED"):
                raise InstagramError(
                    f"container {last}: {data.get('status', 'no detail')} - "
                    f"Meta could not fetch the image URL"
                )
            time.sleep(CONTAINER_POLL_S)
        raise InstagramError(f"container still {last} after {CONTAINER_TIMEOUT_S}s")

    def publish(self, card: Card, caption: str) -> PublishResult:
        fmt = _format()
        if len(caption) > CAPTION_LIMIT:
            log.warning("caption truncated from %d to %d chars", len(caption), CAPTION_LIMIT)
            caption = caption[:CAPTION_LIMIT]

        if fmt == "carousel" and len(card.slide_urls) >= 2:
            try:
                parent_id = self._build_carousel(card.slide_urls, caption)
            except (InstagramError, httpx.HTTPError, KeyError, ValueError) as exc:
                # Nothing is published until media_publish, and an unpublished
                # container simply expires, so falling back here cannot
                # double-post. The usual cause is slide URLs that 404 because the
                # slides were never committed; the card may still be reachable.
                if not card.url:
                    raise InstagramError(
                        f"carousel failed ({exc}) and there is no card URL to fall back to"
                    ) from exc
                log.warning("instagram carousel failed before publishing (%s) - posting the card", exc)
            else:
                # Outside the try on purpose: once media_publish has been called
                # the post may exist, so its failure must raise, never fall back.
                return self._publish_container(parent_id)
        elif fmt == "carousel":
            log.warning(
                "instagram carousel not possible (%d slide URL(s), need 2) - posting the card",
                len(card.slide_urls),
            )

        # Meta fetches the image itself, so only the URL matters here - the
        # local file in card.path is what LinkedIn uses.
        if not card.url:
            raise InstagramError(
                "no public card URL - set PUBLIC_BASE_URL; Meta fetches the JPEG itself"
            )

        log.info("creating container for %s", card.url)
        container = self._request(
            "POST", f"{self.user_id}/media", image_url=card.url, caption=caption
        )
        container_id = container["id"]

        self._wait_for_container(container_id)
        return self._publish_container(container_id)

    def _build_carousel(self, slide_urls: tuple[str, ...], caption: str) -> str:
        """Children, then the CAROUSEL parent. Returns the parent id, unpublished.

        Stops short of media_publish so publish() can tell a failure that left
        nothing on the account (anything in here) from one that may not have.
        """
        urls = slide_urls[: config.SLIDES_MAX]
        if len(slide_urls) > len(urls):
            log.warning("carousel capped at %d of %d slides", len(urls), len(slide_urls))

        # Create every child before waiting on any, so Meta fetches them in
        # parallel. The caption belongs to the parent only.
        children = []
        for url in urls:
            log.info("creating carousel item for %s", url)
            child = self._request(
                "POST", f"{self.user_id}/media", image_url=url, is_carousel_item="true"
            )
            children.append(child["id"])
        for child_id in children:
            self._wait_for_container(child_id)

        parent = self._request(
            "POST",
            f"{self.user_id}/media",
            media_type="CAROUSEL",
            children=",".join(children),
            caption=caption,
        )
        parent_id = parent["id"]
        self._wait_for_container(parent_id)
        return parent_id

    def _publish_container(self, container_id: str) -> PublishResult:
        published = self._request(
            "POST", f"{self.user_id}/media_publish", creation_id=container_id
        )
        post_id = published["id"]
        log.info("published to instagram: %s", post_id)
        return PublishResult(platform=self.name, post_id=post_id)

    def retract(self, post_id: str) -> str:
        """Delete a published post.

        Meta added media deletion on 2025-12-03, for the Facebook Login flavour
        of the API only (graph.facebook.com, which is what this class uses), and
        it needs `instagram_manage_contents` on the token. Meta's reference page
        titles it DELETE /<media-id> while its sample uses POST; DELETE is used
        here. NOT yet exercised against the live API - Instagram is not live.
        On any error this raises, and pipeline.retract keeps the post counted
        as still up rather than reopening the day.
        """
        result = self._request("DELETE", post_id)
        if not result.get("success"):
            raise InstagramError(f"delete of {post_id} not confirmed: {result}")
        return f"{post_id} deleted"
