"""The notification half of the approval gate.

The decision itself is a GitHub environment review. Actions cannot receive a
webhook, so the old design polled getUpdates from a second scheduled job inside
a fixed wall-clock window - and a window is something a late cron can miss
entirely. On 2026-10-29 GitHub delivered 2 of the 15 scheduled checks and both
ran hours after the window had closed, so the press was never read. Worse, the
offset bookkeeping that made polling work advanced past presses it declined to
match, which destroyed them outright.

So this module still only ever sends; nothing here reads an update back. The
buttons on the control message are delivered by Telegram as a webhook to a
small Cloudflare Worker (worker/), which presses GitHub's own Approve / Reject
on the run named in the button. GitHub holds the publish job - for up to 30
days - until that happens, or until you use the link instead, so a tap that
never arrives costs nothing but the tap.
"""

from __future__ import annotations

import json
import logging
from contextlib import ExitStack
from pathlib import Path
from typing import Sequence

import httpx

from ..config import VETO_MINUTES, env

log = logging.getLogger(__name__)

# Telegram caps photo captions at 1024 characters, well under the 4096 for a
# plain message - so the card goes out with a short caption and the real one
# follows as text you can copy.
PHOTO_CAPTION_LIMIT = 1024
MESSAGE_LIMIT = 4096
# sendMediaGroup takes 2 to 10 items.
ALBUM_LIMIT = 10


class TelegramError(RuntimeError):
    pass


def _api(method: str) -> str:
    token = env("TELEGRAM_BOT_TOKEN", required=True)
    return f"https://api.telegram.org/bot{token}/{method}"


def _call(method: str, *, data=None, files=None, params=None) -> dict:
    with httpx.Client(timeout=60.0) as client:
        response = client.post(_api(method), data=data, files=files, params=params)
    payload = response.json()
    if not payload.get("ok"):
        raise TelegramError(f"{method} failed: {payload.get('description', response.text)}")
    return payload["result"]


def _keyboard(*buttons: tuple[str, str]) -> str:
    """One row of inline buttons as (label, callback_data) pairs.

    The callback_data format is a contract with worker/src/index.js: a two-letter
    action, a colon, and a run id or YYYY-MM-DD date. Telegram caps it at 64 bytes.
    """
    row = [{"text": label, "callback_data": data} for label, data in buttons]
    return json.dumps({"inline_keyboard": [row]}, ensure_ascii=False)


def _send_message(text: str, reply_markup: str | None = None) -> None:
    data = {
        "chat_id": env("TELEGRAM_CHAT_ID", required=True),
        "text": text[:MESSAGE_LIMIT],
        "disable_web_page_preview": "true",
    }
    if reply_markup:
        data["reply_markup"] = reply_markup
    _call("sendMessage", data=data)


def send_text(text: str) -> None:
    _send_message(text)


def _send_card(chat_id: str, card_path: Path, caption: str) -> None:
    with card_path.open("rb") as handle:
        _call(
            "sendPhoto",
            data={"chat_id": chat_id, "caption": caption[:PHOTO_CAPTION_LIMIT]},
            files={"photo": (card_path.name, handle, "image/jpeg")},
        )


def _send_album(chat_id: str, slides: Sequence[Path], caption: str) -> None:
    slides = slides[:ALBUM_LIMIT]
    media = [
        {"type": "photo", "media": f"attach://s{i}"} for i in range(1, len(slides) + 1)
    ]
    # An album has no caption of its own; the first item's shows under it.
    media[0]["caption"] = caption[:PHOTO_CAPTION_LIMIT]
    with ExitStack() as stack:
        files = {
            f"s{i}": (path.name, stack.enter_context(path.open("rb")), "image/jpeg")
            for i, path in enumerate(slides, 1)
        }
        _call(
            "sendMediaGroup",
            data={"chat_id": chat_id, "media": json.dumps(media, ensure_ascii=False)},
            files=files,
        )


def send_draft(
    card_path: Path,
    post: dict,
    run_id: str,
    candidate_count: int,
    unsupported: list[str] | None = None,
    approval_url: str = "",
    slides: Sequence[Path | str] = (),
    workflow_run_id: str = "",
) -> None:
    """Send the card (or the slide album), then the caption, then the controls.

    `run_id` is the draft's date; `workflow_run_id` is the GitHub Actions run
    whose publish job is waiting, and it is what the buttons act on. Without it
    (a local run) there is nothing for a button to press, so none are sent.
    """
    chat_id = env("TELEGRAM_CHAT_ID", required=True)

    summary = "\n".join(
        f"{i}. {story['headline']}  [{story['source_name']}]"
        for i, story in enumerate(post["stories"], 1)
    )
    brief = (
        f"Draft for {run_id}\n"
        f"{post['hook']} - {post['subhook']}\n\n"
        f"{summary}\n\n"
        f"from {candidate_count} candidates"
    )
    if unsupported:
        # Named explicitly so reviewing is a 5-second check, not a re-read.
        brief += "\n\nCHECK - not found in any source:\n" + ", ".join(unsupported)

    slide_paths = [Path(s) for s in slides]
    if len(slide_paths) >= 2:
        try:
            _send_album(chat_id, slide_paths, brief)
        except (TelegramError, OSError, httpx.HTTPError) as exc:
            # An album Telegram refuses (a slide over its size limit, say) or a
            # slow upload that times out must not cost the day: the single card
            # still makes the draft reviewable. httpx timeouts are not OSError.
            log.warning("album not sent, falling back to the card: %s", exc)
            _send_card(chat_id, card_path, brief)
    else:
        _send_card(chat_id, card_path, brief)

    # The real caption, as copyable text, with the links spelled out.
    links = "\n".join(f"- {s['source_name']}: {s['source_url']}" for s in post["stories"])
    hashtags = " ".join(f"#{tag.lstrip('#')}" for tag in post["hashtags"])
    send_text(f"CAPTION\n\n{post['caption']}\n\n{links}\n\n{hashtags}")

    _send_controls(approval_url, workflow_run_id)
    log.info("draft sent to telegram")


def _send_controls(approval_url: str, workflow_run_id: str) -> None:
    """Sent last so it is the message waiting at the bottom of the chat.

    The wording has to match which way round the publish job is configured,
    because the two are opposites. Under a reviewer nothing happens until you
    act; under a wait timer everything happens unless you act, and being told
    the wrong one is how a post you meant to stop goes out. The buttons follow
    the same rule: a wait timer gets no Publish button, because waiting is
    already how it publishes.
    """
    rid = workflow_run_id
    if VETO_MINUTES > 0:
        if not (approval_url or rid):
            return
        text = f"POSTS AUTOMATICALLY IN {VETO_MINUTES} MIN\nDo nothing and it goes out."
        if rid:
            text += " To stop it, tap Stop it"
            text += f", or open this run and press Cancel:\n{approval_url}" if approval_url else "."
            markup = _keyboard(("✖ Stop it", f"sk:{rid}"), ("🔁 Regenerate", f"rg:{rid}"))
        else:
            text += f" To stop it, open this run and press Cancel:\n{approval_url}"
            markup = None
        _send_message(text, markup)
        return

    if rid:
        text = "APPROVE TO PUBLISH\nTap Publish to post it."
        if approval_url:
            text += f" GitHub's Approve button also still works:\n{approval_url}"
        markup = _keyboard(
            ("✅ Publish", f"ap:{rid}"),
            ("🔁 Regenerate", f"rg:{rid}"),
            ("✖ Skip", f"sk:{rid}"),
        )
        _send_message(text, markup)
    elif approval_url:
        _send_message(f"APPROVE TO PUBLISH\n{approval_url}")


def send_published(run_date: str, summary: str, urls: dict[str, str] | None = None) -> None:
    """Confirm a publish, with the one button that undoes it.

    The Retract button only asks; the Worker swaps in a confirm step before it
    dispatches retract.yml, because a takedown cannot be taken back.
    """
    text = f"Published ✓ {summary}"
    lines = [f"{platform}: {url}" for platform, url in (urls or {}).items() if url]
    if lines:
        text += "\n\n" + "\n".join(lines)
    _send_message(text, _keyboard(("🗑 Retract", f"rt:{run_date}")))
