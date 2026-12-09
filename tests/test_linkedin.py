"""LinkedIn's `commentary` is little text, not plain text.

Every one of `\\ | { } @ [ ] ( ) < > # * _ ~` is markup there and must be
escaped even when it is not being used as markup. Source URLs routinely contain
`_` and `~`, and a model writing about "GPT-5 (preview)" produces parentheses,
so an unescaped caption is the normal case rather than an edge case.
"""

import pytest

from newsletter.pipeline import _caption_for
from newsletter.publish.linkedin import RESERVED, escape_little, hashtag

POST = {
    "hook": "Agents everywhere",
    "caption": "OpenAI shipped the Decisions API (finally).",
    "stories": [
        {
            "headline": "OpenAI makes its Decisions API broadly available",
            "detail": "Generally available today.",
            "source_name": "OpenAI",
            "source_url": "https://openai.com/index/decisions_api~v2",
        }
    ],
    "hashtags": ["ai", "openai", "llm", "agents", "devtools", "machinelearning", "tech"],
}


@pytest.mark.parametrize("char", sorted(RESERVED))
def test_every_reserved_character_is_escaped(char):
    assert escape_little(f"a{char}b") == f"a\\{char}b"


def test_underscores_and_tildes_in_a_url_are_escaped():
    """The realistic failure: a perfectly ordinary source URL is markup."""
    escaped = escape_little("https://openai.com/index/decisions_api~v2")
    assert escaped == "https://openai.com/index/decisions\\_api\\~v2"


def test_a_literal_backslash_is_escaped_once():
    """A second escaping pass would turn one backslash into four."""
    assert escape_little("a\\b") == "a\\\\b"


def test_plain_text_is_untouched():
    assert escape_little("Anthropic ships Opus 5.5 today.") == "Anthropic ships Opus 5.5 today."


def test_hashtag_uses_the_template_with_an_escaped_hash():
    assert hashtag("ai") == "{hashtag|\\#|ai}"
    assert hashtag("#ai") == "{hashtag|\\#|ai}"


def test_linkedin_caption_escapes_body_but_leaves_hashtag_templates_intact():
    caption = _caption_for("linkedin", POST)
    # The body's parentheses are escaped...
    assert "\\(finally\\)" in caption
    # ...and the hashtag templates survive, unescaped, so they still render.
    assert "{hashtag|\\#|ai}" in caption
    # A template that got escaped would show these instead.
    assert "\\{hashtag" not in caption


def test_linkedin_caption_trims_hashtags_and_instagram_does_not():
    linkedin = _caption_for("linkedin", POST)
    instagram = _caption_for("instagram", POST)
    assert linkedin.count("{hashtag|") == 5
    assert instagram.count("#") == len(POST["hashtags"])


def test_instagram_caption_is_not_escaped():
    """Escaping Instagram's caption would publish visible backslashes."""
    caption = _caption_for("instagram", POST)
    assert "\\" not in caption
    assert "decisions_api~v2" in caption


class _FakeResponse:
    def __init__(self, status=200, payload=None, headers=None, text=""):
        self.status_code = status
        self._payload = payload or {}
        self.headers = headers or {}
        self.text = text

    def json(self):
        return self._payload


class _FakeClient:
    """Records the three calls a LinkedIn publish makes, in order."""

    def __init__(self, calls):
        self.calls = calls

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, json=None, headers=None):
        self.calls.append(("POST", url, json, headers))
        if "initializeUpload" in url:
            return _FakeResponse(
                payload={
                    "value": {
                        "uploadUrl": "https://www.linkedin.com/dms-uploads/abc",
                        "image": "urn:li:image:ABC123",
                    }
                }
            )
        return _FakeResponse(status=201, headers={"x-restli-id": "urn:li:share:999"})

    def put(self, url, content=None, headers=None):
        self.calls.append(("PUT", url, content, headers))
        return _FakeResponse()


@pytest.fixture
def linkedin_env(monkeypatch):
    monkeypatch.setenv("LINKEDIN_ACCESS_TOKEN", "test-token")
    monkeypatch.setenv("LINKEDIN_PERSON_URN", "urn:li:person:XYZ")
    monkeypatch.setenv("LINKEDIN_TOKEN_EXPIRES_AT", "2099-01-01")


def test_publish_sends_the_documented_three_calls(linkedin_env, monkeypatch, tmp_path):
    import newsletter.publish.linkedin as li
    from newsletter.publish.base import Card

    card = tmp_path / "card.jpg"
    card.write_bytes(b"\xff\xd8jpegbytes")

    calls = []
    monkeypatch.setattr(li.httpx, "Client", lambda **kw: _FakeClient(calls))

    result = li.LinkedInPublisher().publish(Card(path=card, alt="Agents everywhere"), "hello")

    assert [c[0] for c in calls] == ["POST", "PUT", "POST"]

    # 1. register the upload, owned by the person
    init_url, init_body = calls[0][1], calls[0][2]
    assert init_url.endswith("/rest/images?action=initializeUpload")
    assert init_body == {"initializeUploadRequest": {"owner": "urn:li:person:XYZ"}}

    # 2. the bytes themselves go to the returned upload URL, not to the API
    assert calls[1][1] == "https://www.linkedin.com/dms-uploads/abc"
    assert calls[1][2] == b"\xff\xd8jpegbytes"

    # 3. the post references the image URN and carries the alt text
    body = calls[2][2]
    assert body["author"] == "urn:li:person:XYZ"
    assert body["content"]["media"]["id"] == "urn:li:image:ABC123"
    assert body["content"]["media"]["altText"] == "Agents everywhere"
    assert body["lifecycleState"] == "PUBLISHED"
    assert body["distribution"]["feedDistribution"] == "MAIN_FEED"

    # Versioned APIs reject a call without these two headers.
    headers = calls[2][3]
    assert headers["LinkedIn-Version"]
    assert headers["X-Restli-Protocol-Version"] == "2.0.0"

    assert result.post_id == "urn:li:share:999"
    assert result.url == "https://www.linkedin.com/feed/update/urn:li:share:999/"


def test_publish_refuses_a_missing_card(linkedin_env, tmp_path):
    from newsletter.publish.base import Card
    from newsletter.publish.linkedin import LinkedInError, LinkedInPublisher

    with pytest.raises(LinkedInError, match="card not found"):
        LinkedInPublisher().publish(Card(path=tmp_path / "nope.jpg"), "hi")


def test_a_malformed_person_urn_is_caught_at_construction(monkeypatch):
    from newsletter.publish.linkedin import LinkedInError, LinkedInPublisher

    monkeypatch.setenv("LINKEDIN_ACCESS_TOKEN", "test-token")
    monkeypatch.setenv("LINKEDIN_PERSON_URN", "XYZ")
    with pytest.raises(LinkedInError, match="urn:li:person"):
        LinkedInPublisher()


def test_expiry_warning_window(linkedin_env, monkeypatch):
    from newsletter.publish.linkedin import LinkedInPublisher

    monkeypatch.setenv("LINKEDIN_TOKEN_EXPIRES_AT", "1999-01-01")
    assert LinkedInPublisher().days_left() < 0
    monkeypatch.setenv("LINKEDIN_TOKEN_EXPIRES_AT", "")
    assert LinkedInPublisher().days_left() is None


# --- staying under the commentary limit -----------------------------------

from newsletter.config import LINKEDIN_COMMENTARY_LIMIT  # noqa: E402
from newsletter.publish.linkedin import safe_cut  # noqa: E402


def _long_post():
    """A caption long enough to need cutting, dense with characters that escape."""
    return {
        **POST,
        "caption": "Today (again): agents_everywhere~ " * 150,
        "stories": [
            {**POST["stories"][0], "source_url": f"https://ex.com/a_{i}~b", "source_name": f"Src{i}"}
            for i in range(6)
        ],
    }


def test_a_long_caption_fits_and_keeps_every_source():
    caption = _caption_for("linkedin", _long_post())
    assert len(caption) <= LINKEDIN_COMMENTARY_LIMIT
    for i in range(6):
        assert f"https://ex.com/a\\_{i}\\~b" in caption, "a citation was cut off"
    from newsletter.config import LINKEDIN_HASHTAG_LIMIT

    assert caption.endswith(hashtag(POST["hashtags"][LINKEDIN_HASHTAG_LIMIT - 1]))
    assert "…" in caption


def test_a_short_caption_is_not_touched():
    assert "…" not in _caption_for("linkedin", POST)


def test_safe_cut_never_strands_an_escape():
    cut = safe_cut("abc\\(def", 4)
    assert cut == "abc"


def test_safe_cut_keeps_an_escaped_backslash_pair():
    assert safe_cut("ab\\\\cd", 4) == "ab\\\\"


def test_safe_cut_drops_an_unclosed_hashtag_template():
    cut = safe_cut("body {hashtag|\\#|ai} {hashtag|\\#|llm}", 30)
    assert cut == "body {hashtag|\\#|ai}"


# --- carousel (PDF document post) -----------------------------------------
#
# The deck goes out as a document post: initializeUpload on /rest/documents,
# PUT the PDF, wait for processing, then the same /rest/posts body with the
# document URN in content.media. These drive the real publisher over
# httpx.MockTransport with a fake clock, so no test ever sleeps.

import httpx  # noqa: E402

DOC_URN = "urn:li:document:D0C123"


class _Clock:
    """Stands in for the `time` module inside linkedin.py."""

    def __init__(self):
        self.now = 0.0
        self.slept: list[float] = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def _deck_card(tmp_path, *, slides=2, pdf=True, title="AI Signals - 29 Oct 2026"):
    from newsletter.publish.base import Card

    card = tmp_path / "card.jpg"
    card.write_bytes(b"\xff\xd8cardbytes")
    paths = []
    for i in range(slides):
        slide = tmp_path / f"{i + 1:02d}.jpg"
        slide.write_bytes(b"\xff\xd8slide")
        paths.append(slide)
    deck = None
    if pdf:
        deck = tmp_path / "deck.pdf"
        deck.write_bytes(b"%PDF-1.4 deck")
    return Card(path=card, alt="alt", slides=tuple(paths), pdf=deck, title=title)


def _wire(monkeypatch, *, statuses=(), get_code=200, post_codes=(), fmt="carousel",
          doc_init_code=200, doc_put_code=201, raise_on=None):
    """Route every httpx.Client the publisher opens through a recording handler.

    `statuses` are the processing states successive GETs report; `post_codes`
    are the HTTP codes successive *document* /rest/posts attempts get (then
    201). Image posts always succeed, so a fallback is visible as one.
    `raise_on` maps (method, url suffix) to a transport error to raise instead.
    """
    import newsletter.config as cfg
    import newsletter.publish.linkedin as li

    monkeypatch.setattr(cfg, "LINKEDIN_FORMAT", fmt)
    clock = _Clock()
    monkeypatch.setattr(li, "time", clock)

    calls: list[httpx.Request] = []
    statuses, post_codes = list(statuses), list(post_codes)

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        url = str(request.url)
        for (method, suffix), exc in (raise_on or {}).items():
            if request.method == method and url.endswith(suffix):
                raise exc
        if "/rest/documents?action=initializeUpload" in url:
            if doc_init_code >= 400:
                return httpx.Response(doc_init_code, json={"message": "init refused"})
            return httpx.Response(200, json={"value": {
                "uploadUrl": "https://www.linkedin.com/dms-uploads/doc", "document": DOC_URN}})
        if "/rest/images?action=initializeUpload" in url:
            return httpx.Response(200, json={"value": {
                "uploadUrl": "https://www.linkedin.com/dms-uploads/img", "image": "urn:li:image:I1"}})
        if request.method == "PUT":
            return httpx.Response(doc_put_code if url.endswith("/doc") else 201)
        if request.method == "GET" and "/rest/documents/" in url:
            if get_code >= 400:
                return httpx.Response(get_code, json={"message": "Not enough permissions"})
            return httpx.Response(200, json={"status": statuses.pop(0) if statuses else "AVAILABLE"})
        if url.endswith("/rest/posts"):
            is_doc = DOC_URN.encode() in request.content
            code = (post_codes.pop(0) if post_codes else 201) if is_doc else 201
            if code >= 400:
                return httpx.Response(code, json={"message": "document not ready"})
            return httpx.Response(201, headers={"x-restli-id": "urn:li:share:777"})
        return httpx.Response(404)

    real_client = httpx.Client
    monkeypatch.setattr(
        li.httpx, "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )
    return calls, clock


def _steps(calls):
    return [(r.method, r.url.path) for r in calls]


def test_carousel_posts_the_deck_as_a_document(linkedin_env, monkeypatch, tmp_path):
    import json

    from newsletter.publish.linkedin import LinkedInPublisher

    calls, _ = _wire(monkeypatch, statuses=["PROCESSING", "AVAILABLE"])
    result = LinkedInPublisher().publish(_deck_card(tmp_path), "hello")

    encoded = "/rest/documents/urn%3Ali%3Adocument%3AD0C123"
    assert _steps(calls) == [
        ("POST", "/rest/documents"),
        ("PUT", "/dms-uploads/doc"),
        ("GET", "/rest/documents/urn:li:document:D0C123"),
        ("GET", "/rest/documents/urn:li:document:D0C123"),
        ("POST", "/rest/posts"),
    ]
    # The URN is percent-encoded on the wire, or LinkedIn reads it as segments.
    assert encoded in calls[2].url.raw_path.decode()

    assert json.loads(calls[0].content) == {"initializeUploadRequest": {"owner": "urn:li:person:XYZ"}}
    assert calls[0].url.params["action"] == "initializeUpload"
    assert calls[1].content == b"%PDF-1.4 deck"
    assert calls[1].headers["Content-Type"] == "application/pdf"

    body = json.loads(calls[-1].content)
    assert body["content"] == {"media": {"title": "AI Signals - 29 Oct 2026", "id": DOC_URN}}
    assert "altText" not in body["content"]["media"]
    assert body["commentary"] == "hello"
    assert body["author"] == "urn:li:person:XYZ"
    assert body["lifecycleState"] == "PUBLISHED"
    assert "carousel" not in body["content"] and "multiImage" not in body["content"]
    assert calls[-1].headers["LinkedIn-Version"]
    assert calls[-1].headers["X-Restli-Protocol-Version"] == "2.0.0"

    assert result.post_id == "urn:li:share:777"
    assert result.url == "https://www.linkedin.com/feed/update/urn:li:share:777/"


def test_carousel_title_defaults_when_the_card_has_none(linkedin_env, monkeypatch, tmp_path):
    import json

    from newsletter.publish.linkedin import LinkedInPublisher

    calls, _ = _wire(monkeypatch)
    LinkedInPublisher().publish(_deck_card(tmp_path, title=""), "hello")
    assert json.loads(calls[-1].content)["content"]["media"]["title"] == "AI Signals"


@pytest.mark.parametrize("code", [401, 403])
def test_forbidden_status_read_waits_blind_and_retries_the_post(
    linkedin_env, monkeypatch, tmp_path, code
):
    """The unconfirmed case: a w_member_social token may not GET documents."""
    import newsletter.publish.linkedin as li

    calls, clock = _wire(monkeypatch, get_code=code, post_codes=[400, 422])
    result = li.LinkedInPublisher().publish(_deck_card(tmp_path), "hello")

    assert _steps(calls) == [
        ("POST", "/rest/documents"),
        ("PUT", "/dms-uploads/doc"),
        ("GET", "/rest/documents/urn:li:document:D0C123"),
        ("POST", "/rest/posts"),
        ("POST", "/rest/posts"),
        ("POST", "/rest/posts"),
    ]
    # A head start, then backoff between the rejected attempts.
    assert clock.slept == [li.DOCUMENT_BLIND_WAIT_S, 2.0, 4.0]
    assert result.post_id == "urn:li:share:777"


def _post_media(calls):
    """content.media.id of every POST /rest/posts, in order."""
    import json

    return [json.loads(r.content)["content"]["media"]["id"]
            for r in calls if r.url.path == "/rest/posts"]


def test_blind_retries_stop_at_the_budget_then_post_the_card(linkedin_env, monkeypatch, tmp_path):
    """A 4xx after the whole budget is a definite refusal: nothing is up, so the card goes."""
    import newsletter.publish.linkedin as li

    calls, clock = _wire(monkeypatch, get_code=403, post_codes=[400] * 50)
    result = li.LinkedInPublisher().publish(_deck_card(tmp_path), "hello")

    media = _post_media(calls)
    assert media[-1] == "urn:li:image:I1" and set(media[:-1]) == {DOC_URN}
    assert 1 < len(media) < 10
    assert clock.now <= li.DOCUMENT_BUDGET_S
    assert result.post_id == "urn:li:share:777"


@pytest.mark.parametrize(
    "wiring, reason",
    [
        ({"doc_init_code": 500}, "init refused"),
        ({"doc_init_code": 403}, "init refused"),
        ({"doc_put_code": 500}, "document upload -> 500"),
        ({"statuses": ["PROCESSING", "PROCESSING_FAILED"]}, "could not process"),
        ({"post_codes": [403]}, "POST /rest/posts -> 403"),
    ],
)
def test_a_carousel_failure_before_any_post_falls_back_to_the_card(
    linkedin_env, monkeypatch, tmp_path, caplog, wiring, reason
):
    import newsletter.publish.linkedin as li

    calls, _ = _wire(monkeypatch, **wiring)
    with caplog.at_level("WARNING"):
        result = li.LinkedInPublisher().publish(_deck_card(tmp_path), "hello")

    # The image went up, and the only post LinkedIn accepted was that one.
    assert ("POST", "/rest/images") in _steps(calls)
    assert _post_media(calls)[-1] == "urn:li:image:I1"
    assert _post_media(calls).count("urn:li:image:I1") == 1
    assert result.post_id == "urn:li:share:777"
    assert "failed before posting" in caplog.text and reason in caplog.text


def test_a_network_error_during_upload_falls_back_to_the_card(linkedin_env, monkeypatch, tmp_path):
    """No post call has been made yet, so even a dropped connection is safe."""
    import newsletter.publish.linkedin as li

    calls, _ = _wire(monkeypatch, raise_on={("PUT", "/doc"): httpx.ConnectError("reset")})
    li.LinkedInPublisher().publish(_deck_card(tmp_path), "hello")
    assert _post_media(calls) == ["urn:li:image:I1"]


@pytest.mark.parametrize("code", [500, 502, 503])
@pytest.mark.parametrize("get_code", [200, 403], ids=["polled", "blind"])
def test_a_5xx_on_the_document_post_does_not_fall_back(
    linkedin_env, monkeypatch, tmp_path, code, get_code
):
    """The post may exist after a 5xx: no retry, no card, or it could double-post."""
    import newsletter.publish.linkedin as li

    calls, _ = _wire(monkeypatch, post_codes=[code], get_code=get_code)
    with pytest.raises(li.LinkedInError, match=str(code)) as raised:
        li.LinkedInPublisher().publish(_deck_card(tmp_path), "hello")
    assert not isinstance(raised.value, li._CarouselNotPosted)
    assert _post_media(calls) == [DOC_URN]
    assert ("POST", "/rest/images") not in _steps(calls)


def test_a_timeout_on_the_document_post_does_not_fall_back(linkedin_env, monkeypatch, tmp_path):
    import newsletter.publish.linkedin as li

    calls, _ = _wire(monkeypatch, raise_on={("POST", "/rest/posts"): httpx.ReadTimeout("no answer")})
    with pytest.raises(httpx.ReadTimeout):
        li.LinkedInPublisher().publish(_deck_card(tmp_path), "hello")
    assert ("POST", "/rest/images") not in _steps(calls)


def test_fallback_without_a_card_file_says_both_things(linkedin_env, monkeypatch, tmp_path):
    import newsletter.publish.linkedin as li

    card = _deck_card(tmp_path)
    card.path.unlink()
    _wire(monkeypatch, doc_init_code=500)
    with pytest.raises(li.LinkedInError, match="carousel failed.*no card to fall back to"):
        li.LinkedInPublisher().publish(card, "hello")


@pytest.mark.parametrize(
    "kwargs, reason",
    [({"pdf": False}, "no deck PDF"), ({"slides": 1}, "needs 2"), ({"slides": 0}, "needs 2")],
)
def test_carousel_without_a_deck_falls_back_to_the_card(
    linkedin_env, monkeypatch, tmp_path, caplog, kwargs, reason
):
    import json

    from newsletter.publish.linkedin import LinkedInPublisher

    calls, _ = _wire(monkeypatch)
    with caplog.at_level("WARNING"):
        LinkedInPublisher().publish(_deck_card(tmp_path, **kwargs), "hello")

    assert _steps(calls) == [("POST", "/rest/images"), ("PUT", "/dms-uploads/img"), ("POST", "/rest/posts")]
    assert json.loads(calls[-1].content)["content"]["media"]["id"] == "urn:li:image:I1"
    assert reason in caplog.text and "posting the card" in caplog.text


def test_a_missing_pdf_file_falls_back_to_the_card(linkedin_env, monkeypatch, tmp_path, caplog):
    from newsletter.publish.linkedin import LinkedInPublisher

    card = _deck_card(tmp_path)
    card.pdf.unlink()
    calls, _ = _wire(monkeypatch)
    with caplog.at_level("WARNING"):
        LinkedInPublisher().publish(card, "hello")
    assert calls[0].url.path == "/rest/images"
    assert "deck PDF not found" in caplog.text


def test_card_format_posts_the_image_even_with_a_deck(linkedin_env, monkeypatch, tmp_path, caplog):
    import json

    from newsletter.publish.linkedin import LinkedInPublisher

    calls, _ = _wire(monkeypatch, fmt="card")
    with caplog.at_level("WARNING"):
        LinkedInPublisher().publish(_deck_card(tmp_path), "hello")
    assert _steps(calls) == [("POST", "/rest/images"), ("PUT", "/dms-uploads/img"), ("POST", "/rest/posts")]
    media = json.loads(calls[-1].content)["content"]["media"]
    assert media == {"id": "urn:li:image:I1", "altText": "alt"}
    # Asking for the card is not a fallback, so nothing to warn about.
    assert "carousel" not in caplog.text


def test_an_unknown_format_fails_at_construction(linkedin_env, monkeypatch):
    import newsletter.config as cfg
    from newsletter.publish.linkedin import LinkedInError, LinkedInPublisher

    monkeypatch.setattr(cfg, "LINKEDIN_FORMAT", "carousell")
    with pytest.raises(LinkedInError, match="card, carousel"):
        LinkedInPublisher()


def test_format_is_case_and_space_tolerant(linkedin_env, monkeypatch, tmp_path):
    from newsletter.publish.linkedin import LinkedInPublisher

    calls, _ = _wire(monkeypatch, fmt=" Carousel ")
    LinkedInPublisher().publish(_deck_card(tmp_path), "hello")
    assert calls[0].url.path == "/rest/documents"
