"""LinkedIn publishing via the versioned Posts API.

Two things make this unlike the Instagram publisher.

First, LinkedIn never fetches a URL - we hand it the JPEG bytes - so this needs
the card on disk, not a public link. That also means LinkedIn needs no public
repo and, more importantly, no App Review: `w_member_social` arrives by adding
the self-serve "Share on LinkedIn" product in the developer portal, so this
destination can be live the same day while Instagram waits on Meta.

Second, the token cannot be renewed in the background. LinkedIn issues
programmatic refresh tokens only to approved Marketing Developer Platform
partners, which a self-serve app is not, so the 60-day access token has to be
re-minted by hand with scripts/linkedin_auth.py. preflight() warns while there
is still time, so an expiry is never discovered on a morning the post is due.

Two post formats, picked by LINKEDIN_FORMAT (see config.FORMATS):

- "card": the single image. Three calls - register the upload, PUT the JPEG,
  create the post referencing the image URN.
- "carousel": the slide deck as a PDF document post, which the feed renders as a
  swipeable page viewer. Same three calls against /rest/documents, plus a wait in
  between, because LinkedIn processes documents asynchronously. Not
  `content.carousel` (sponsored content only) and not `content.multiImage` (a
  grid, not a deck).

A carousel asked for on a day that has no deck falls back to the card with a
warning; posting something beats posting nothing over a missing PDF.
"""

from __future__ import annotations

import logging
import time
import urllib.parse
from datetime import date, datetime, timezone

import httpx

from .. import config
from ..config import (
    LINKEDIN_API_VERSION,
    LINKEDIN_COMMENTARY_LIMIT,
    LINKEDIN_TOKEN_WARN_DAYS,
    env,
)
from .base import Card, PublishResult

log = logging.getLogger(__name__)

API = "https://api.linkedin.com"

# Reserved by LinkedIn's "little text format". Every one of these must be
# backslash-escaped in `commentary` even when it is not being used as markup,
# or the post is rejected or renders mangled. Note `_` and `~`: those appear in
# ordinary source URLs, which is how this bites you.
RESERVED = set(r"\|{}@[]()<>#*_~")


# LinkedIn's documented ceiling for a document upload. The daily deck is a few
# MB; this only guards against a render gone wrong.
DOCUMENT_MAX_BYTES = 100 * 1024 * 1024
# Total time a document post may spend waiting for LinkedIn to finish processing
# the PDF, polling included. Uploads are never synchronous for documents.
DOCUMENT_BUDGET_S = 60.0
DOCUMENT_POLL_S = 3.0
# Used only when the token may not read document status (see _await_document):
# a fixed pause before the first post attempt, then backoff between attempts.
DOCUMENT_BLIND_WAIT_S = 10.0
# What a post referencing a still-processing document is assumed to be rejected
# with. 401/403/429/5xx are deliberately absent: those are not "not ready yet",
# and a 5xx may mean the post was in fact created, so retrying could double-post.
NOT_READY_CODES = {400, 409, 422}


class LinkedInError(RuntimeError):
    pass


class _CarouselNotPosted(LinkedInError):
    """The deck failed at a point where LinkedIn has certainly NOT created a post.

    Only this exception lets publish() fall back to the single card, because a
    fallback after a post may exist would put two posts up. It is raised from
    exactly two places: anything before the first POST /rest/posts (upload,
    PUT, status, PROCESSING_FAILED - no post call has been made), and a 4xx
    answer to POST /rest/posts, which is LinkedIn saying it refused the post.
    A 5xx, a timeout or a dropped connection on POST /rest/posts stays a plain
    LinkedInError or httpx error: the post may have gone through, so the day
    fails loudly instead and the owner checks the profile.
    """


def _format() -> str:
    """LINKEDIN_FORMAT, validated. Read from config on every call, not imported
    once, so a test (or a long-lived process) sees the current value."""
    value = (config.LINKEDIN_FORMAT or "").strip().lower()
    if value not in config.FORMATS:
        raise LinkedInError(
            f"LINKEDIN_FORMAT is {config.LINKEDIN_FORMAT!r}; "
            f"allowed values are {', '.join(config.FORMATS)}"
        )
    return value


def escape_little(text: str) -> str:
    """Escape every reserved little-text character.

    Appending the backslash before the character it protects means a literal
    backslash in the input is handled by the same pass - there is no second
    round to double up what the first one added.
    """
    out: list[str] = []
    for char in text:
        if char in RESERVED:
            out.append("\\")
        out.append(char)
    return "".join(out)


def safe_cut(text: str, limit: int) -> str:
    """Cut already-escaped little text without leaving broken markup behind.

    A plain slice can strand a backslash whose character was cut off, or open a
    `{hashtag|...` template it never closes; LinkedIn rejects both.
    """
    if len(text) <= limit:
        return text
    cut = text[:limit]
    # An unclosed template: drop it whole.
    if cut.rfind("{") > cut.rfind("}"):
        cut = cut[: cut.rfind("{")]
    # An odd run of trailing backslashes means the last one escapes nothing.
    trailing = len(cut) - len(cut.rstrip("\\"))
    if trailing % 2:
        cut = cut[:-1]
    return cut.rstrip()


def hashtag(tag: str) -> str:
    """A rendering hashtag, which is a template rather than a literal '#tag'.

    The '#' inside the template is itself escaped - that is what the API
    expects, not a nicety.
    """
    return "{hashtag|\\#|" + tag.lstrip("#") + "}"


class LinkedInPublisher:
    name = "linkedin"

    def __init__(self) -> None:
        self.token = env("LINKEDIN_ACCESS_TOKEN", required=True)
        self.person_urn = env("LINKEDIN_PERSON_URN", required=True)
        if not self.person_urn.startswith("urn:li:person:"):
            raise LinkedInError(
                f"LINKEDIN_PERSON_URN must look like urn:li:person:xxxx, "
                f"got {self.person_urn!r} - run scripts/linkedin_auth.py"
            )
        self.expires_at = env("LINKEDIN_TOKEN_EXPIRES_AT")
        # A typo in the variable should stop the run here, before preflight or
        # any upload, rather than halfway through a publish.
        _format()

    @property
    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "LinkedIn-Version": LINKEDIN_API_VERSION,
            "X-Restli-Protocol-Version": "2.0.0",
        }

    # --- http -------------------------------------------------------------

    def _post(self, client: httpx.Client, path: str, body: dict) -> httpx.Response:
        response = client.post(
            f"{API}{path}", json=body, headers={**self._headers, "Content-Type": "application/json"}
        )
        if response.status_code >= 400:
            raise LinkedInError(f"POST {path} -> {response.status_code}: {response.text[:400]}")
        return response

    def retract(self, post_id: str) -> str:
        """Delete a published post. Returns a one-line status.

        The counterweight to posting without being asked each morning: a draft
        that slips through unattended is a 30-second embarrassment rather than a
        permanent one. Verified against the live API before this was written -
        a `w_member_social` token is accepted for DELETE, which the Posts API
        permissions table does not actually say.

        The URN goes in the path, so it has to be percent-encoded; LinkedIn
        reads a bare `urn:li:share:123` as three path segments. Deletes are
        idempotent and a second one answers 204, so retrying is safe.
        """
        encoded = urllib.parse.quote(post_id, safe="")
        with httpx.Client(timeout=30.0) as client:
            response = client.request(
                "DELETE", f"{API}/rest/posts/{encoded}", headers=self._headers
            )
        if response.status_code == 404:
            # Already gone, or deleted by hand in the app. Nothing to undo, and
            # failing here would only block the history entry that records it.
            return f"{post_id} was already gone"
        if response.status_code >= 400:
            raise LinkedInError(
                f"DELETE /rest/posts -> {response.status_code}: {response.text[:400]}"
            )
        return f"{post_id} deleted"

    # --- token ------------------------------------------------------------

    def days_left(self) -> int | None:
        """Days until the access token expires, if we were told when that is."""
        if not self.expires_at:
            return None
        try:
            expiry = date.fromisoformat(self.expires_at[:10])
        except ValueError:
            log.warning("LINKEDIN_TOKEN_EXPIRES_AT is not a date: %r", self.expires_at)
            return None
        return (expiry - datetime.now(timezone.utc).date()).days

    def preflight(self) -> str:
        """Confirm the token still works, and say how long it has left.

        /v2/userinfo is the cheapest authenticated call available to us: a GET
        on /rest/images is forbidden to a write-only `w_member_social` token,
        so it cannot stand in for a health check.
        """
        with httpx.Client(timeout=30.0) as client:
            response = client.get(f"{API}/v2/userinfo", headers=self._headers)
        if response.status_code == 401:
            raise LinkedInError(
                "LinkedIn access token is expired or revoked. LinkedIn does not "
                "grant refresh tokens to self-serve apps, so re-mint it: "
                "python scripts/linkedin_auth.py"
            )
        if response.status_code >= 400:
            raise LinkedInError(f"userinfo -> {response.status_code}: {response.text[:200]}")

        subject = response.json().get("sub", "")
        if subject and f"urn:li:person:{subject}" != self.person_urn:
            raise LinkedInError(
                f"token belongs to urn:li:person:{subject} but LINKEDIN_PERSON_URN "
                f"is {self.person_urn} - they must match"
            )

        remaining = self.days_left()
        if remaining is None:
            return "linkedin ok - token valid, expiry unknown"
        if remaining <= 0:
            raise LinkedInError("LinkedIn token has expired - run scripts/linkedin_auth.py")
        if remaining <= LINKEDIN_TOKEN_WARN_DAYS:
            log.warning("LinkedIn token expires in %d days - re-mint it soon", remaining)
        return f"linkedin ok - token valid, {remaining} days left"

    # --- publish ----------------------------------------------------------

    def _upload_image(self, client: httpx.Client, card: Card) -> str:
        """Register, upload, and return the image URN."""
        registered = self._post(
            client,
            "/rest/images?action=initializeUpload",
            {"initializeUploadRequest": {"owner": self.person_urn}},
        ).json()["value"]
        upload_url, image_urn = registered["uploadUrl"], registered["image"]

        # The upload URL is pre-signed and carries its own auth, but LinkedIn's
        # own examples send the bearer token anyway, so we match them.
        response = client.put(
            upload_url,
            content=card.path.read_bytes(),
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "image/jpeg",
            },
        )
        if response.status_code >= 400:
            raise LinkedInError(
                f"image upload -> {response.status_code}: {response.text[:200]}"
            )
        log.info("uploaded card to linkedin as %s", image_urn)
        return image_urn

    def _upload_document(self, client: httpx.Client, data: bytes) -> str:
        """Register, upload, and return the document URN.

        Kept separate from the post so scripts/check_linkedin_document.py can
        exercise exactly this code against the live API without posting.
        """
        registered = self._post(
            client,
            "/rest/documents?action=initializeUpload",
            {"initializeUploadRequest": {"owner": self.person_urn}},
        ).json()["value"]
        upload_url, document_urn = registered["uploadUrl"], registered["document"]

        response = client.put(
            upload_url,
            content=data,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/pdf",
            },
        )
        if response.status_code >= 400:
            raise LinkedInError(
                f"document upload -> {response.status_code}: {response.text[:200]}"
            )
        log.info("uploaded deck to linkedin as %s", document_urn)
        return document_urn

    def _document_status(self, client: httpx.Client, document_urn: str) -> tuple[int, str]:
        """(HTTP status, processing status) for one GET of the document.

        The processing status is PROCESSING, AVAILABLE, PROCESSING_FAILED or
        WAITING_UPLOAD when the read succeeds, and "" when it does not.
        """
        encoded = urllib.parse.quote(document_urn, safe="")
        response = client.get(f"{API}/rest/documents/{encoded}", headers=self._headers)
        if response.status_code >= 400:
            return response.status_code, ""
        return response.status_code, str(response.json().get("status", ""))

    def _await_document(self, client: httpx.Client, document_urn: str, deadline: float) -> bool:
        """Wait for the PDF to finish processing. True if confirmed AVAILABLE.

        False means "could not tell", not "failed": GET on /rest/images is
        forbidden to a write-only `w_member_social` token and the docs do not
        say whether /rest/documents is any different, so a refused read hands
        over to the blind path in publish() instead of failing the post.
        scripts/check_linkedin_document.py settles which path the live API takes.
        """
        last = ""
        while time.monotonic() < deadline:
            code, last = self._document_status(client, document_urn)
            if code >= 400:
                log.info("document status unreadable (HTTP %d) - waiting blind", code)
                return False
            if last == "AVAILABLE":
                return True
            if last == "PROCESSING_FAILED":
                raise LinkedInError(f"LinkedIn could not process the deck PDF ({document_urn})")
            time.sleep(DOCUMENT_POLL_S)
        log.warning("document still %s after polling - trying the post anyway", last or "unknown")
        return False

    def _create_post(
        self, client: httpx.Client, body: dict, retry_until: float | None = None
    ) -> httpx.Response:
        """POST /rest/posts, optionally retrying a not-ready rejection until a deadline.

        Only the document path passes `retry_until`, and only when it could not
        confirm the document was AVAILABLE. Retries back off 2, 4, 8 s ... and
        stop at the deadline with LinkedIn's own error. Used only for document
        posts: a 4xx raises _CarouselNotPosted, a 5xx a plain LinkedInError.
        """
        delay = 2.0
        while True:
            response = client.post(
                f"{API}/rest/posts",
                json=body,
                headers={**self._headers, "Content-Type": "application/json"},
            )
            if response.status_code < 400:
                return response
            error = f"POST /rest/posts -> {response.status_code}: {response.text[:400]}"
            if response.status_code >= 500:
                # Ambiguous: the post may exist. Never retried, never a fallback.
                raise LinkedInError(error)
            if (
                retry_until is None
                or response.status_code not in NOT_READY_CODES
                or time.monotonic() + delay > retry_until
            ):
                # A 4xx is a definite refusal, so nothing was posted.
                raise _CarouselNotPosted(error)
            log.info("post rejected (%d), document likely still processing - retrying in %.0fs",
                     response.status_code, delay)
            time.sleep(delay)
            delay *= 2

    def _post_body(self, commentary: str, media: dict) -> dict:
        """The /rest/posts body. Image and document posts differ only in `media`."""
        return {
            "author": self.person_urn,
            "commentary": commentary,
            "visibility": "PUBLIC",
            "distribution": {
                "feedDistribution": "MAIN_FEED",
                "targetEntities": [],
                "thirdPartyDistributionChannels": [],
            },
            "content": {"media": media},
            "lifecycleState": "PUBLISHED",
            "isReshareDisabledByAuthor": False,
        }

    def _carousel_blocker(self, card: Card) -> str:
        """Why this card cannot go out as a document post, or "" if it can."""
        if not card.has_carousel:
            return f"the day has {len(card.slides)} slide(s), a deck needs 2"
        if card.pdf is None:
            return "the card carries no deck PDF"
        if not card.pdf.exists():
            return f"deck PDF not found at {card.pdf}"
        if card.pdf.stat().st_size > DOCUMENT_MAX_BYTES:
            return f"deck PDF is {card.pdf.stat().st_size} bytes, over LinkedIn's 100 MB"
        return ""

    def publish(self, card: Card, caption: str) -> PublishResult:
        fmt = _format()
        use_deck = False
        if fmt == "carousel":
            blocker = self._carousel_blocker(card)
            if blocker:
                log.warning("linkedin carousel not possible (%s) - posting the card", blocker)
            else:
                use_deck = True

        if not use_deck and not card.path.exists():
            raise LinkedInError(f"card not found at {card.path} - LinkedIn uploads the file")

        commentary = caption
        if len(commentary) > LINKEDIN_COMMENTARY_LIMIT:
            log.warning(
                "commentary truncated from %d to %d chars",
                len(commentary),
                LINKEDIN_COMMENTARY_LIMIT,
            )
            commentary = safe_cut(commentary, LINKEDIN_COMMENTARY_LIMIT)

        with httpx.Client(timeout=120.0, follow_redirects=True) as client:
            response = None
            if use_deck:
                try:
                    response = self._publish_document(client, card, commentary)
                except _CarouselNotPosted as exc:
                    # Safe by construction: nothing is on the profile yet. A
                    # carousel failure must not cost the day its post.
                    if not card.path.exists():
                        raise LinkedInError(
                            f"carousel failed ({exc}) and no card to fall back to at {card.path}"
                        ) from exc
                    log.warning("linkedin carousel failed before posting (%s) - posting the card", exc)
            if response is None:
                response = self._publish_image(client, card, commentary)

        # The id comes back in a header, not the body.
        post_id = response.headers.get("x-restli-id", "")
        if not post_id:
            raise LinkedInError("post created but LinkedIn returned no x-restli-id")
        log.info("published to linkedin: %s", post_id)
        return PublishResult(
            platform=self.name,
            post_id=post_id,
            url=f"https://www.linkedin.com/feed/update/{post_id}/",
        )

    def _publish_image(self, client: httpx.Client, card: Card, commentary: str) -> httpx.Response:
        """The single-card post: register, PUT the JPEG, create the post."""
        image_urn = self._upload_image(client, card)
        return self._post(
            client,
            "/rest/posts",
            self._post_body(
                commentary,
                {
                    "id": image_urn,
                    # Truncated to the length LinkedIn recommends for
                    # screen readers rather than the 4,086 it allows.
                    "altText": (card.alt or "Daily AI news card")[:300],
                },
            ),
        )

    def _publish_document(self, client: httpx.Client, card: Card, commentary: str) -> httpx.Response:
        """Upload the deck PDF, wait for processing, create the document post.

        Documents take no altText; the title is what the viewer shows on top.
        Every failure before the first POST /rest/posts is _CarouselNotPosted -
        no post call has been made, so the card can safely go instead.
        """
        assert card.pdf is not None  # guaranteed by _carousel_blocker
        try:
            document_urn = self._upload_document(client, card.pdf.read_bytes())
            deadline = time.monotonic() + DOCUMENT_BUDGET_S
            confirmed = self._await_document(client, document_urn, deadline)
        except _CarouselNotPosted:
            raise
        except (LinkedInError, httpx.HTTPError, OSError, KeyError, ValueError) as exc:
            raise _CarouselNotPosted(f"{type(exc).__name__}: {exc}") from exc

        body = self._post_body(commentary, {"title": card.title or "AI Signals", "id": document_urn})
        # From here on only _create_post decides what is safe to fall back from.
        if confirmed:
            return self._create_post(client, body)
        # Status unknown: give processing a head start, then let the post
        # itself be the readiness check, retried until the budget runs out.
        time.sleep(min(DOCUMENT_BLIND_WAIT_S, max(0.0, deadline - time.monotonic())))
        return self._create_post(client, body, retry_until=deadline)
