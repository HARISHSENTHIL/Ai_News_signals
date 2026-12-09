"""The keyless JSON/HTML sources and the FEEDS list they sit beside.

No network: each fetcher takes an httpx client, and an httpx MockTransport
stands in for OpenRouter, GitHub and anthropic.com with canned payloads.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from newsletter.config import FEEDS, PRIMARY, REPORTED, SIGNAL
from newsletter.sources import fetch_anthropic, fetch_github_repos, fetch_openrouter

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _failing(request: httpx.Request) -> httpx.Response:
    return httpx.Response(503, text="down")


def _exploding(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("no route", request=request)


# --- OpenRouter --------------------------------------------------------------


def _model(model_id, hours_ago, **extra):
    base = {
        "id": model_id,
        "name": extra.pop("name", model_id.split("/")[-1].title()),
        "created": int((NOW - timedelta(hours=hours_ago)).timestamp()),
        "description": "A model.",
        "context_length": 262144,
        "pricing": {"prompt": "0.0000003", "completion": "0.0000012"},
        "is_open_weight": False,
        "hugging_face_id": None,
    }
    base.update(extra)
    return base


def _openrouter(models):
    return _client(lambda request: httpx.Response(200, json={"data": models}))


def test_openrouter_keeps_only_recent_real_models():
    models = [
        _model("qwen/qwen4-35b", 5, name="Qwen: Qwen4 35B"),
        _model("old/model", 49),
        _model("~google/gemini-latest", 1),
        _model("stealth/tinsel-alpha", 1),
    ]
    items = fetch_openrouter(NOW, client=_openrouter(models))
    assert [i.title for i in items] == ["Qwen: Qwen4 35B now available on OpenRouter"]
    item = items[0]
    assert item.url == "https://openrouter.ai/qwen/qwen4-35b"
    assert item.source == "OpenRouter"
    assert item.tier == PRIMARY
    assert item.weight == 1.2
    assert item.published.startswith("2026-12-07T07:00:00")


def test_openrouter_drops_free_variant_only_when_base_present():
    models = [
        _model("z-ai/glm-5.4", 3),
        _model("z-ai/glm-5.4:free", 3),
        _model("recursive/flint:free", 3),
    ]
    ids = [i.url.rsplit("openrouter.ai/", 1)[1] for i in fetch_openrouter(NOW, client=_openrouter(models))]
    assert sorted(ids) == ["recursive/flint:free", "z-ai/glm-5.4"]


def test_openrouter_summary_formats_price_context_and_weights():
    model = _model(
        "amazon/ergo",
        2,
        description="x" * 400,
        context_length=1048576,
        pricing={"prompt": "0.00000125"},
        is_open_weight=True,
        hugging_face_id="Amazon-FMR/Ergo",
    )
    summary = fetch_openrouter(NOW, client=_openrouter([model]))[0].summary
    assert summary.startswith("x" * 300 + " ")
    assert "x" * 301 not in summary
    assert "Context 1,048,576 tokens; $1.25/M input tokens." in summary
    assert "Open weights." in summary
    assert summary.endswith("https://huggingface.co/Amazon-FMR/Ergo")


def test_openrouter_variable_price_is_omitted_not_negative():
    model = _model("openrouter/auto", 1, pricing={"prompt": "-1"})
    summary = fetch_openrouter(NOW, client=_openrouter([model]))[0].summary
    assert "$" not in summary
    assert "Open weights" not in summary


def test_openrouter_zero_price_reads_as_free():
    model = _model("recursive/flint:free", 1, pricing={"prompt": "0"})
    summary = fetch_openrouter(NOW, client=_openrouter([model]))[0].summary
    assert "Context 262,144 tokens; free to use." in summary


def test_openrouter_caps_at_five_newest():
    models = [_model(f"lab/m{h}", h) for h in range(1, 9)]
    items = fetch_openrouter(NOW, client=_openrouter(models))
    assert [i.url.rsplit("/", 1)[1] for i in items] == ["m1", "m2", "m3", "m4", "m5"]


@pytest.mark.parametrize("handler", [_failing, _exploding])
def test_openrouter_failure_returns_empty(handler):
    assert fetch_openrouter(NOW, client=_client(handler)) == []


def test_openrouter_garbage_payload_returns_empty():
    client = _client(lambda request: httpx.Response(200, text="<html>not json</html>"))
    assert fetch_openrouter(NOW, client=client) == []


# --- GitHub repos ------------------------------------------------------------


def _repo(owner, name, stars, description="Weights and code."):
    return {
        "name": name,
        "full_name": f"{owner}/{name}",
        "owner": {"login": owner},
        "html_url": f"https://github.com/{owner}/{name}",
        "description": description,
        "stargazers_count": stars,
        "created_at": "2026-12-06T03:13:06Z",
    }


@pytest.fixture
def github():
    seen: list[httpx.Request] = []
    repos = [
        _repo("deepseek-ai", "DeepSeek-V5", 900),
        _repo("facebookresearch", "tiny-lab", 40),
        _repo("QwenLM", "Qwen4-Coder", 120, description=None),
    ]

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"total_count": len(repos), "items": repos})

    return seen, _client(handler)


def test_github_filters_by_stars_and_formats(github, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    seen, client = github
    items = fetch_github_repos(NOW, client=client)
    assert [i.title for i in items] == [
        "deepseek-ai open-sources DeepSeek-V5: Weights and code.",
        "QwenLM open-sources Qwen4-Coder",
    ]
    first = items[0]
    assert first.url == "https://github.com/deepseek-ai/DeepSeek-V5"
    assert first.source == "GitHub/deepseek-ai"
    assert first.tier == PRIMARY and first.weight == 1.2
    assert first.points == 900
    assert first.summary == "Weights and code. (900 stars since 2026-12-06)"
    assert first.published == "2026-12-06T03:13:06Z"


def test_github_query_is_one_call_over_every_org(github, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    seen, client = github
    fetch_github_repos(NOW, client=client)
    assert len(seen) == 1
    params = parse_qs(urlsplit(str(seen[0].url)).query)
    query = params["q"][0]
    assert query.startswith("created:>2026-12-05 ")
    assert "org:deepseek-ai" in query and "org:sarvamai" in query
    assert "+" not in query  # a literal plus would be searched as text
    assert params["sort"] == ["stars"] and params["order"] == ["desc"]


def test_github_token_sent_only_when_set(github, monkeypatch):
    seen, client = github
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    fetch_github_repos(NOW, client=client)
    assert "authorization" not in seen[-1].headers

    monkeypatch.setenv("GITHUB_TOKEN", "ghs_test")
    fetch_github_repos(NOW, client=client)
    assert seen[-1].headers["authorization"] == "Bearer ghs_test"


def test_github_caps_at_five():
    repos = [_repo("openai", f"r{n}", 100 + n) for n in range(9)]
    client = _client(lambda request: httpx.Response(200, json={"items": repos}))
    items = fetch_github_repos(NOW, client=client)
    assert [i.points for i in items] == [108, 107, 106, 105, 104]


@pytest.mark.parametrize("handler", [_failing, _exploding])
def test_github_failure_returns_empty(handler):
    assert fetch_github_repos(NOW, client=_client(handler)) == []


def test_github_rate_limited_returns_empty():
    client = _client(lambda r: httpx.Response(403, json={"message": "API rate limit exceeded"}))
    assert fetch_github_repos(NOW, client=client) == []


# --- Anthropic ---------------------------------------------------------------

SITEMAP = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
<url><loc>https://www.anthropic.com/</loc><lastmod>2026-12-07T08:00:00.000Z</lastmod></url>
<url><loc>https://www.anthropic.com/careers/jobs</loc></url>
<url><loc>https://www.anthropic.com/news</loc><lastmod>2026-12-07T08:00:00.000Z</lastmod></url>
<url><loc>https://www.anthropic.com/news/new-model</loc><lastmod>2026-12-07T09:00:00.000Z</lastmod></url>
<url><loc>https://www.anthropic.com/news/ipo-close</loc><lastmod>2026-12-06T13:34:20.585Z</lastmod></url>
<url><loc>https://www.anthropic.com/research/loss-curves</loc><lastmod>2026-12-05T19:46:51.669Z</lastmod></url>
<url><loc>https://www.anthropic.com/research/team/alignment</loc><lastmod>2026-12-07T01:00:00.000Z</lastmod></url>
<url><loc>https://www.anthropic.com/news/stale</loc><lastmod>2026-12-01T19:43:34.236Z</lastmod></url>
<url><loc>https://www.anthropic.com/news/undated</loc></url>
</urlset>
"""


def _page(title, description, published, ld_description=None, ld_published=None):
    meta = [
        f'<meta property="og:title" content="{title}"/>',
        f'<meta content="{description}" property="og:description"/>',
    ]
    if published:
        meta.append(f'<meta property="article:published_time" content="{published}"/>')
    ld = {"@type": "NewsArticle", "headline": title}
    if ld_description:
        ld["description"] = ld_description
    if ld_published:
        ld["datePublished"] = ld_published
    return (
        f"<html><head><title>{title} \\ Anthropic</title>{''.join(meta)}"
        f'<script type="application/ld+json">{json.dumps(ld)}</script></head></html>'
    )


PAGES = {
    "/news/new-model": _page(
        "Introducing Claude Example \\ Anthropic", "A new model &amp; more.", "2026-12-07T00:00:00.000Z"
    ),
    # Published long before its lastmod: a CMS re-save, not news.
    "/news/ipo-close": _page("IPO closes", "Closing.", "2026-11-20T00:00:00.000Z"),
    # Day-precision stamp on the window's first day: kept.
    "/research/loss-curves": _page(
        "Measuring loss",
        "Anthropic is an AI safety and research company that's working to build reliable AI.",
        None,
        ld_description="Jared Kaplan shares a loss curve.",
        ld_published="2026-12-05T00:00:00.000Z",
    ),
}


@pytest.fixture
def anthropic_site():
    fetched: list[str] = []

    def handler(request):
        path = request.url.path
        fetched.append(path)
        if path == "/sitemap.xml":
            return httpx.Response(200, text=SITEMAP)
        if path in PAGES:
            return httpx.Response(200, text=PAGES[path])
        return httpx.Response(404)

    return fetched, _client(handler)


def test_anthropic_filters_sitemap_and_publish_dates(anthropic_site):
    fetched, client = anthropic_site
    items = fetch_anthropic(NOW, client=client)
    # Only news/research pages with a recent lastmod were fetched; team index
    # pages, section roots, stale and undated entries never cost a request.
    assert fetched == ["/sitemap.xml", "/news/new-model", "/news/ipo-close", "/research/loss-curves"]
    assert [i.url for i in items] == [
        "https://www.anthropic.com/news/new-model",
        "https://www.anthropic.com/research/loss-curves",
    ]


def test_anthropic_parses_og_tags(anthropic_site):
    _, client = anthropic_site
    first, second = fetch_anthropic(NOW, client=client)
    assert first.title == "Introducing Claude Example"
    assert first.summary == "A new model & more."
    assert first.source == "Anthropic"
    assert first.tier == PRIMARY and first.weight == 1.6
    assert first.published.startswith("2026-12-07")
    # The site tagline is replaced by the JSON-LD description; the publish date
    # falls back to JSON-LD when the meta tag is absent.
    assert second.summary == "Jared Kaplan shares a loss curve."
    assert second.published.startswith("2026-12-05")


def test_anthropic_caps_page_fetches(monkeypatch, anthropic_site):
    from newsletter.sources import anthropic

    monkeypatch.setattr(anthropic, "ANTHROPIC_MAX_PAGES", 1)
    fetched, client = anthropic_site
    fetch_anthropic(NOW, client=client)
    assert fetched == ["/sitemap.xml", "/news/new-model"]


def test_anthropic_one_bad_page_keeps_the_rest():
    def handler(request):
        if request.url.path == "/sitemap.xml":
            return httpx.Response(200, text=SITEMAP)
        if request.url.path == "/news/new-model":
            return httpx.Response(500)
        return httpx.Response(200, text=PAGES.get(request.url.path, ""))

    items = fetch_anthropic(NOW, client=_client(handler))
    assert [i.url.rsplit("/", 1)[1] for i in items] == ["loss-curves"]


@pytest.mark.parametrize("handler", [_failing, _exploding])
def test_anthropic_failure_returns_empty(handler):
    assert fetch_anthropic(NOW, client=_client(handler)) == []


def test_anthropic_malformed_sitemap_returns_empty():
    client = _client(lambda request: httpx.Response(200, text="<html>blocked</html"))
    assert fetch_anthropic(NOW, client=client) == []


# --- FEEDS sanity ------------------------------------------------------------

NEW_FEEDS = {
    "Claude blog", "Anthropic", "Apple ML Research", "Microsoft Source", "Gemini",
    "Amazon Science", "About Amazon", "Google Cloud AI", "IBM Research", "Together AI",
    "Databricks", "Salesforce AI Research", "PyTorch", "Cursor", "SGLang", "Unsloth",
    "ComfyUI", "The Batch", "The Rundown AI", "SemiAnalysis", "ChinaTalk", "CNBC Tech",
    "Analytics India Magazine", "ET Tech AI", "India AI/news", "xAI/news",
}


def test_feeds_have_unique_urls_and_valid_tiers():
    urls = [f.url for f in FEEDS]
    assert len(urls) == len(set(urls))
    assert {f.tier for f in FEEDS} <= {PRIMARY, REPORTED, SIGNAL}
    for feed in FEEDS:
        assert feed.cap > 0 and feed.weight > 0
        assert urlsplit(feed.url).scheme == "https"


def test_every_new_feed_is_present_once():
    names = [f.source for f in FEEDS]
    for name in NEW_FEEDS:
        assert names.count(name) == 1, name


def test_google_news_urls_parse():
    google = [f for f in FEEDS if "news.google.com" in f.url]
    assert len(google) >= 7
    for feed in google:
        parts = urlsplit(feed.url)
        assert parts.path == "/rss/search"
        query = parse_qs(parts.query)
        assert "when:2d" in query["q"][0], feed.source
        assert " " not in feed.url and '"' not in feed.url, feed.source
        assert set(query) >= {"hl", "gl", "ceid"}, feed.source
