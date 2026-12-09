"""Newly listed models, via OpenRouter's public model list.

OpenRouter adds a model the hour it becomes callable, with its price and
context window attached, so the list doubles as a release log for hosted
models - including closed ones that never touch Hugging Face. The endpoint is
keyless (the API key in config is for the LLM calls, not for this).

PRIMARY: a model that is listed and priced is a fact, not an account of one.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import httpx

from ..config import (
    OPENROUTER_MAX_AGE_HOURS,
    OPENROUTER_MODELS_API,
    OPENROUTER_MODELS_MAX,
    PRIMARY,
)
from ..models import Item

log = logging.getLogger(__name__)

USER_AGENT = "ai-newsletter/0.1 (+https://github.com/)"
FREE_SUFFIX = ":free"


def _skip(model_id: str) -> bool:
    # "~vendor/x-latest" ids are moving aliases that re-point at an existing
    # model, so their `created` says nothing about a release. "stealth/" models
    # are anonymous previews: nobody can be named as having shipped them.
    return model_id.startswith("~") or model_id.startswith("stealth/")


def _price_per_million(raw) -> float | None:
    """OpenRouter prices are USD-per-token strings; "-1" means variable (routers)."""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value * 1_000_000 if value >= 0 else None


def _summary(model: dict) -> str:
    parts = [(model.get("description") or "").strip()[:300]]
    facts = []
    context = model.get("context_length")
    if isinstance(context, int) and context > 0:
        facts.append(f"Context {context:,} tokens")
    price = _price_per_million((model.get("pricing") or {}).get("prompt"))
    if price == 0:
        # "$0.00/M" reads like a rounding artefact; say what it means.
        facts.append("free to use")
    elif price is not None:
        facts.append(f"${price:.2f}/M input tokens")
    if facts:
        parts.append("; ".join(facts) + ".")
    if model.get("is_open_weight"):
        parts.append("Open weights.")
    if model.get("hugging_face_id"):
        parts.append(f"https://huggingface.co/{model['hugging_face_id']}")
    return " ".join(p for p in parts if p)


def _select(models: list[dict], now: datetime) -> list[Item]:
    cutoff = (now - timedelta(hours=OPENROUTER_MAX_AGE_HOURS)).timestamp()
    ids = {m.get("id") for m in models}
    fresh: list[dict] = []
    for model in models:
        model_id = model.get("id") or ""
        created = model.get("created")
        if not model_id or not isinstance(created, (int, float)) or _skip(model_id):
            continue
        if created < cutoff:
            continue
        # A free tier listed next to its paid base is the same release twice.
        if model_id.endswith(FREE_SUFFIX) and model_id[: -len(FREE_SUFFIX)] in ids:
            continue
        fresh.append(model)

    fresh.sort(key=lambda m: m["created"], reverse=True)
    items: list[Item] = []
    for model in fresh[:OPENROUTER_MODELS_MAX]:
        name = (model.get("name") or model["id"]).strip()
        items.append(
            Item(
                title=f"{name} now available on OpenRouter",
                url=f"https://openrouter.ai/{model['id']}",
                source="OpenRouter",
                weight=1.2,
                summary=_summary(model),
                published=datetime.fromtimestamp(model["created"], timezone.utc).isoformat(),
                tier=PRIMARY,
            )
        )
    return items


def fetch_openrouter(
    now: datetime | None = None, *, client: httpx.Client | None = None
) -> list[Item]:
    """Models added to OpenRouter in the last 48h, newest first. Never raises."""
    now = now or datetime.now(timezone.utc)
    try:
        if client is None:
            with httpx.Client(timeout=20.0, headers={"User-Agent": USER_AGENT}) as own:
                response = own.get(OPENROUTER_MODELS_API)
        else:
            response = client.get(OPENROUTER_MODELS_API)
        response.raise_for_status()
        items = _select(response.json().get("data") or [], now)
    except Exception as exc:  # noqa: BLE001 - one dead source must not fail the run
        log.warning("feed failed: OpenRouter (%s)", exc)
        return []
    log.info("%-18s %2d items", "OpenRouter", len(items))
    return items
