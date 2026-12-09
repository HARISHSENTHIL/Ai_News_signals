"""The two entry points, and the CLI that GitHub Actions calls.

    draft    collect -> dedup -> cluster/rank -> write -> render -> send for review
    publish  publish the day's approved draft

They are separate processes because the approval sits between them. `draft`
sends the card and exits; `publish` runs in a job gated on a GitHub environment
review, so it does not start until the review is granted. Nothing here polls
for a decision - GitHub holds the job until you act on it, for up to 30 days,
which is why a late cron now costs a late post rather than a lost one.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import sys
from datetime import date
from pathlib import Path

from . import dedup, history
from .config import (
    BRAND_NAME,
    DESTINATIONS,
    HISTORY_LOOKBACK,
    LINKEDIN_COMMENTARY_LIMIT,
    LINKEDIN_HASHTAG_LIMIT,
    OUT_DIR,
    STATE_DIR,
    env,
)
from .curate import curate
from .notify import telegram
from .publish.base import Card
from .publish.linkedin import escape_little, hashtag
from .render.card import render_card
from .sources import fetch_hf, fetch_hn, fetch_rss
from .verify import unsupported_terms
from .write import write_post

log = logging.getLogger(__name__)

POSTED_PATH = STATE_DIR / "posted.jsonl"


class PublishFailed(RuntimeError):
    """Every destination rejected the post.

    A distinct type because the CLI has to tell this apart from the one ordinary
    no-op, which is there being no draft for the day. A run that was approved
    and still could not post must exit non-zero, or a broken publish is
    indistinguishable from a quiet one in the Actions tab. That is exactly how
    the 2026-10-28 failure stayed invisible.
    """


# --- history ---------------------------------------------------------------


def load_history(limit: int = HISTORY_LOOKBACK) -> list[dict]:
    """The last N posts, newest last. Fed to the ranker so it will not repeat itself."""
    return history.read_entries(POSTED_PATH)[-limit:]


def already_published(run_date: date) -> bool:
    """Whether a post for this date is currently live.

    Read from the whole file rather than the ranker's window, because the
    lookback is a few days and a gate can be approved weeks later. The *last*
    outcome wins, so retracting a post makes the date publishable again - which
    is the point of being able to retract at all. The workflow's plan step calls
    the same function in history.py, so the two cannot disagree.
    """
    return history.is_live(POSTED_PATH, run_date.isoformat())


def append_history(entry: dict) -> None:
    POSTED_PATH.parent.mkdir(parents=True, exist_ok=True)
    with POSTED_PATH.open("a") as handle:
        handle.write(json.dumps(entry) + "\n")


def run_dir(run_date: date, dry_run: bool = False) -> Path:
    return OUT_DIR / ("dry-run" if dry_run else run_date.isoformat())


# --- draft -----------------------------------------------------------------


def _record_rejected(run_date: date) -> None:
    """Mark the standing draft as turned down before rebuilding it.

    The ranker is shown recent headlines and told not to repeat them, and
    nothing else marks a rejected draft as rejected - so without this a
    regenerate can hand back the same stories it was just asked to replace.
    """
    draft_path = run_dir(run_date) / "draft.json"
    if not draft_path.exists():
        log.info("no standing draft for %s to reject", run_date.isoformat())
        return
    rejected = json.loads(draft_path.read_text())["post"]
    append_history(
        {
            "date": run_date.isoformat(),
            "status": "rejected",
            "headlines": [story["headline"] for story in rejected["stories"]],
        }
    )
    log.info("recorded %d rejected headline(s)", len(rejected["stories"]))


def draft(
    run_date: date | None = None,
    dry_run: bool = False,
    notify: bool = True,
    regen: bool = False,
) -> dict:
    run_date = run_date or date.today()
    out = run_dir(run_date, dry_run)

    if regen and not dry_run:
        _record_rejected(run_date)

    # 1. collect
    items = _collect(run_date)
    log.info("collected %d raw items", len(items))
    if not items:
        raise RuntimeError("every source returned nothing - check network access")

    # 2. cheap dedup, then drop what we have already seen
    items = dedup.dedupe_items(items)
    seen = dedup.prune_seen(dedup.load_seen())
    items = dedup.drop_seen(items, seen)
    if not items:
        raise RuntimeError("nothing new today - every candidate was already seen")

    # 3. the expensive stage: same-event clustering and ranking
    ranked = curate(items, load_history())
    if not ranked:
        raise RuntimeError("the model produced no usable clusters")

    # 4. write, 5. render
    post = write_post(ranked)

    # Prompt rules alone did not stop the model inventing a competitor on
    # 2026-10-23, so every draft is checked against what the sources actually
    # said. This never blocks - it tells the human gate what to look at.
    suspect = unsupported_terms(post, items)

    card_path = render_card(post, out, run_date)

    # 6. the carousel. Both forms are rendered every day so each destination's
    # format is a variable, not a re-render. A carousel failure costs only the
    # carousel: the single card above already exists, and every destination
    # falls back to it when there are no slides.
    deck_record, slide_paths, pdf_path = None, [], None
    try:
        from .deck import build_deck
        from .render.slides import render_slides

        deck = build_deck(post, ranked, items, load_history(), run_date)
        slides = render_slides(deck, out)
        slide_paths, pdf_path = list(slides.jpegs), slides.pdf
        deck_record = dataclasses.asdict(deck)
    except Exception as exc:  # noqa: BLE001 - the card is a complete fallback
        log.error("carousel failed, continuing with the single card: %s: %s", type(exc).__name__, exc)

    draft_record = {
        "date": run_date.isoformat(),
        "post": post.model_dump(),
        # sources/corroboration are ours, not the model's - keeping them in the
        # record is what makes a ranking decision reviewable after the fact.
        "clusters": [
            {
                **r.cluster.model_dump(),
                "sources": list(r.sources),
                "corroboration": r.corroboration,
            }
            for r in ranked[:8]
        ],
        "card_path": str(card_path.relative_to(OUT_DIR.parent)),
        "slides": [str(path.relative_to(OUT_DIR.parent)) for path in slide_paths],
        "pdf_path": str(pdf_path.relative_to(OUT_DIR.parent)) if pdf_path else "",
        "deck": deck_record,
        "candidate_count": len(items),
        "unsupported_terms": suspect,
    }
    (out / "draft.json").write_text(
        json.dumps(draft_record, indent=2, ensure_ascii=False, default=str)
    )
    log.info("draft written to %s", out / "draft.json")

    if dry_run:
        log.info("dry run: not recording seen urls, not sending to telegram")
        return draft_record

    # Only a real run burns the candidates, so a dry run can be repeated freely.
    dedup.record_seen(items, seen)

    if notify:
        _send_draft(
            card_path,
            draft_record["post"],
            run_date.isoformat(),
            len(items),
            suspect,
            approval_url=_approval_url(),
            slides=slide_paths,
            # The Telegram buttons name the run whose publish job they approve.
            workflow_run_id=env("GITHUB_RUN_ID"),
        )
    return draft_record


def _send_draft(*args, **kwargs) -> None:
    """Send the draft for review without letting Telegram lose the day.

    draft.json is already written and the seen-store updated; if this raised,
    the Draft step would fail, the commit step would be skipped and a catch-up
    would pay for the LLM again. The publish job and GitHub's own review
    notification still work, so a failed send is reported and the run goes on.
    """
    try:
        telegram.send_draft(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 - the draft itself is safe on disk
        log.error("could not send the draft to telegram: %s: %s", type(exc).__name__, exc)
        _notify(
            telegram.send_text,
            f"A draft is ready but the preview failed to send ({type(exc).__name__}). "
            f"Approve it on GitHub: {kwargs.get('approval_url') or 'the Actions tab'}",
        )


def _collect(run_date: date) -> list:
    """Every source, each of which returns [] rather than raising."""
    from .sources import fetch_anthropic, fetch_github_repos, fetch_openrouter

    return (
        fetch_rss()
        + fetch_hn()
        + fetch_hf(run_date)
        + fetch_anthropic()
        + fetch_openrouter()
        + fetch_github_repos()
    )


def _approval_url() -> str:
    """Link to the run whose publish job is waiting for review.

    Built from the variables Actions sets, so it comes back empty on a local run
    and the message simply leaves the line out.
    """
    server = env("GITHUB_SERVER_URL")
    repo = env("GITHUB_REPOSITORY")
    run_id = env("GITHUB_RUN_ID")
    if not (server and repo and run_id):
        return ""
    return f"{server}/{repo}/actions/runs/{run_id}"


# --- publish ---------------------------------------------------------------


def _card(record: dict) -> Card:
    """The rendered card, in both forms a destination might want.

    PUBLIC_BASE_URL is deliberately not required: LinkedIn uploads the bytes, so
    a LinkedIn-only setup needs no public host at all. The Instagram publisher
    raises its own error if the URL it needs is missing.
    """
    base = env("PUBLIC_BASE_URL").rstrip("/")
    root = OUT_DIR.parent
    # Drafts written before the carousel existed have none of these keys, and
    # must still publish as the single card they were.
    slides = record.get("slides") or []
    pdf = record.get("pdf_path") or ""
    return Card(
        path=root / record["card_path"],
        url=f"{base}/{record['card_path']}" if base else "",
        alt=record["post"].get("hook", ""),
        slides=tuple(root / s for s in slides),
        slide_urls=tuple(f"{base}/{s}" for s in slides) if base else (),
        pdf=root / pdf if pdf else None,
        title=f"{BRAND_NAME} · {date.fromisoformat(record['date']).strftime('%d %b %Y')}",
    )


def _publishers() -> list:
    """Build a publisher per configured destination, in DESTINATIONS order."""
    from .publish import InstagramPublisher, LinkedInPublisher

    known = {"instagram": InstagramPublisher, "linkedin": LinkedInPublisher}
    unknown = [name for name in DESTINATIONS if name not in known]
    if unknown:
        raise RuntimeError(f"unknown destination(s) in DESTINATIONS: {', '.join(unknown)}")
    if not DESTINATIONS:
        raise RuntimeError("DESTINATIONS is empty - nowhere to publish")
    return [known[name]() for name in DESTINATIONS]


def publish_now(run_date: date | None = None) -> str:
    """Publish the day's draft. Returns a one-line status.

    Reaching this function is the approval: the job it runs in is gated on a
    GitHub environment review, so the process does not start until that review
    has been granted. There is nothing left to ask.
    """
    run_date = run_date or date.today()
    run_id = run_date.isoformat()
    draft_path = run_dir(run_date) / "draft.json"

    if not draft_path.exists():
        return f"no draft for {run_id} - nothing to publish"

    # More than one job can end up waiting on the same card: the catch-up crons
    # cannot see whether the primary run's job parked for review, so they ask
    # again. Approving a second one must not post the card twice, and the only
    # durable record of having posted is the history file.
    if already_published(run_date):
        return f"{run_id} was already published - nothing to do"

    record = json.loads(draft_path.read_text())
    post = record["post"]
    card = _card(record)

    # One failing destination must not cost us the other: a LinkedIn token that
    # lapsed overnight should not stop the Instagram post going out. Everything
    # is attempted, then reported together.
    posted: dict[str, str] = {}
    links: dict[str, str] = {}
    failures: list[str] = []
    for publisher in _publishers():
        try:
            log.info(publisher.preflight())
            result = publisher.publish(card, _caption_for(publisher.name, post))
            posted[result.platform] = result.post_id
            if result.url:
                links[result.platform] = result.url
                log.info("%s: %s", result.platform, result.url)
        except Exception as exc:  # noqa: BLE001 - report every destination's fate
            log.error("%s failed: %s", publisher.name, exc)
            failures.append(f"{publisher.name}: {exc}")

    if not posted:
        telegram.send_text("Nothing published:\n" + "\n".join(failures))
        raise PublishFailed(f"{run_id} failed on every destination\n" + "\n".join(failures))

    summary = ", ".join(f"{platform} {post_id}" for platform, post_id in posted.items())
    status = f"to {summary}"
    if failures:
        status += "\n\nFailed:\n" + "\n".join(failures)

    # History first, Telegram after, and Telegram may fail. The other order let
    # a Telegram timeout after a live post exit non-zero before the history was
    # written or committed - so the post was up, unrecorded, and the next
    # approval posted it again.
    append_history(
        {
            "date": run_id,
            "status": "published",
            "posts": posted,
            "failed": failures,
            "headlines": [s["headline"] for s in post["stories"]],
            "urls": [s["source_url"] for s in post["stories"]],
        }
    )
    # Carries the Retract button, so a bad post is one tap from coming down.
    _notify(telegram.send_published, run_id, status, links)
    return f"{run_id} published to {summary}"


def _notify(send, *args) -> None:
    """Tell Telegram, but never let telegram decide whether a run succeeded.

    Used only after the outcome is already recorded in history: the message is
    a courtesy, the history file is the truth.
    """
    try:
        send(*args)
    except Exception as exc:  # noqa: BLE001 - a notification is never fatal
        log.error("telegram notification failed: %s: %s", type(exc).__name__, exc)


# --- retract ---------------------------------------------------------------


def retract(run_date: date | None = None) -> str:
    """Delete the post published for a date. Returns a one-line status.

    This is what makes unattended posting reasonable to live with. Publishing
    on a timer means a bad draft can go out while nobody is looking, and the
    answer to that is not a longer timer - it is being able to take it down in
    one tap and have the day become postable again.

    Driven off the history file rather than an argument, so the thing being
    deleted is provably the thing that was posted.
    """
    run_date = run_date or date.today()
    run_id = run_date.isoformat()

    if not already_published(run_date):
        return f"nothing live for {run_id} - nothing to retract"

    # Only what is up *now*: after a partial takedown this is the remainder.
    posted = history.live_posts(POSTED_PATH, run_id)

    pulled: dict[str, str] = {}
    failures: list[str] = []
    publishers = {publisher.name: publisher for publisher in _publishers()}
    for platform, post_id in posted.items():
        publisher = publishers.get(platform)
        if publisher is None:
            # Dropped from DESTINATIONS since it was posted. Skipping it quietly
            # would record the day as clear while this post is still up.
            failures.append(f"{platform}: not in DESTINATIONS - delete {post_id} by hand")
            continue
        try:
            log.info(publisher.retract(post_id))
            pulled[platform] = post_id
        except Exception as exc:  # noqa: BLE001 - report every destination's fate
            log.error("%s retract failed: %s", platform, exc)
            failures.append(f"{platform}: {exc}")

    if not pulled:
        telegram.send_text(f"Could not retract {run_id}:\n" + "\n".join(failures))
        raise PublishFailed(f"{run_id} could not be retracted\n" + "\n".join(failures))

    # What came down really is down, so that is recorded even on a partial
    # failure. But a partial takedown must not reopen the day: the last outcome
    # decides liveness, so whatever is still up is restated as published after
    # it. That keeps a replacement from being stacked on a live post, and gives
    # a retry exactly the remainder to work on.
    append_history(
        {
            "date": run_id,
            "status": "retracted",
            "posts": pulled,
            "failed": failures,
        }
    )
    remaining = {p: i for p, i in posted.items() if p not in pulled}
    if remaining:
        append_history({"date": run_id, "status": "published", "posts": remaining})
    summary = ", ".join(f"{name} {post_id}" for name, post_id in pulled.items())
    message = f"Retracted {summary}"
    if failures:
        message += "\n\nStill up:\n" + "\n".join(failures)
    _notify(telegram.send_text, message)
    return f"{run_id} retracted: {summary}"


def _sources(post: dict) -> str:
    links = "\n".join(f"{s['source_name']}: {s['source_url']}" for s in post["stories"])
    return f"\n\nSources:\n{links}"


def _body(post: dict) -> str:
    """Caption body and the source list every destination carries."""
    return f"{post['caption']}{_sources(post)}"


def _fit_linkedin(post: dict, tags: str, limit: int = LINKEDIN_COMMENTARY_LIMIT) -> str:
    """Escaped body plus tags, guaranteed to fit `limit` and to stay valid.

    Cutting the finished commentary at the limit was the old behaviour, and it
    broke two ways: the cut could land between a backslash and the character it
    escapes, or inside a `{hashtag|...}` template, and LinkedIn rejects either.
    It also cut from the end, so the source list - the citations - went first.
    Here the prose caption is what gives way, measured *after* escaping (which
    can double a character), and the sources and tags are kept whole.
    """
    fixed = escape_little(_sources(post)) + (f"\n\n{tags}" if tags else "")
    caption = post["caption"]
    budget = limit - len(fixed)
    if len(escape_little(caption)) > budget:
        log.warning("linkedin caption shortened to fit %d chars", limit)
        ellipsis = "…"
        while caption and len(escape_little(caption)) + len(ellipsis) > budget:
            excess = len(escape_little(caption)) + len(ellipsis) - budget
            caption = caption[: -max(1, excess // 2)]
        caption = caption.rstrip() + ellipsis
    return f"{escape_little(caption)}{fixed}".rstrip()


def _caption_for(platform: str, post: dict) -> str:
    """The same post, in each platform's own conventions.

    Instagram takes plain text and rewards a wall of hashtags. LinkedIn parses
    `commentary` as little text, where `_`, `~`, `(` and `)` are markup and have
    to be escaped even in a URL, and where a dozen hashtags read as spam - so it
    gets the escaped body plus a handful of tags as hashtag templates.
    """
    if platform == "linkedin":
        tags = " ".join(hashtag(tag) for tag in post["hashtags"][:LINKEDIN_HASHTAG_LIMIT])
        return _fit_linkedin(post, tags)
    hashtags = " ".join(f"#{tag.lstrip('#')}" for tag in post["hashtags"])
    return f"{_body(post)}\n\n{hashtags}".rstrip()


# --- cli -------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="newsletter")
    parser.add_argument("command", choices=["draft", "publish", "retract"])
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="draft only: render locally, touch no state and send nothing",
    )
    parser.add_argument(
        "--regen",
        action="store_true",
        help="draft only: record the standing draft as rejected, then rebuild it",
    )
    parser.add_argument("--date", help="override the run date, YYYY-MM-DD")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    # httpx logs every request URL at INFO, and the Telegram bot token is *in*
    # the URL path - so this would print a live credential on every run, into
    # CI logs and any terminal output that gets pasted somewhere. Our own log
    # lines already say what each call did, so nothing useful is lost.
    logging.getLogger("httpx").setLevel(logging.WARNING)

    run_date = date.fromisoformat(args.date) if args.date else date.today()

    try:
        if args.command == "draft":
            record = draft(run_date, dry_run=args.dry_run, regen=args.regen)
            print(f"\nhook:    {record['post']['hook']}")
            print(f"stories: {len(record['post']['stories'])}")
            print(f"card:    {record['card_path']}")
        elif args.command == "publish":
            print(publish_now(run_date))
        else:
            print(retract(run_date))
    except Exception as exc:  # noqa: BLE001 - the CLI is the top of the stack
        log.error("%s: %s", type(exc).__name__, exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
