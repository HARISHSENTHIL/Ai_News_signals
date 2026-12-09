"""What goes out to Telegram, and what no longer comes back in.

The card used to carry an inline keyboard whose press was read back by polling
getUpdates, and that cost two days of posts: a press is only visible to a job
that happens to run after it, and the cursor used to read them advanced past
presses it declined to match, deleting them permanently.

Buttons are back, but nothing here reads them. A tap goes to a Cloudflare Worker
as a webhook, and the Worker presses GitHub's own Approve / Reject on the run
named in the button. So these tests pin: the buttons carry exactly the
callback_data the Worker parses, they only appear when there is a real run to
act on, the wording matches the way the publish job is gated, and the polling
helpers stay deleted.
"""

import json

import httpx
import pytest

from newsletter.notify import telegram

POST = {
    "hook": "Agents everywhere",
    "subhook": "A quiet day otherwise",
    "caption": "OpenAI shipped the Decisions API.",
    "hashtags": ["ai", "llm"],
    "stories": [
        {
            "headline": "OpenAI makes its Decisions API broadly available",
            "detail": "Generally available today.",
            "source_name": "OpenAI",
            "source_url": "https://openai.com/index/decisions-api",
            "category": "MODEL",
            "tier": "lead",
        }
    ],
}

RUN_ID = "2026-10-29"
WORKFLOW_RUN = "12345"
APPROVAL = f"https://github.com/HARISHSENTHIL/Ai_News_signals/actions/runs/{WORKFLOW_RUN}"


@pytest.fixture
def sent(tmp_path, monkeypatch):
    """Capture every Telegram call instead of making it."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "4242")
    monkeypatch.setattr(telegram, "VETO_MINUTES", 0)
    calls: list[tuple[str, dict, dict]] = []

    def _call(method, *, data=None, files=None, params=None):
        calls.append((method, data or {}, files or {}))
        return {}

    monkeypatch.setattr(telegram, "_call", _call)

    card = tmp_path / "card.jpg"
    card.write_bytes(b"not-really-a-jpeg")
    return calls, card


def _slides(tmp_path, n):
    paths = []
    for i in range(n):
        p = tmp_path / f"slide{i}.jpg"
        p.write_bytes(b"jpeg")
        paths.append(p)
    return paths


def _buttons(data: dict) -> list[tuple[str, str]]:
    markup = json.loads(data["reply_markup"])
    return [(b["text"], b["callback_data"]) for row in markup["inline_keyboard"] for b in row]


# --- the card -----------------------------------------------------------------


def test_the_card_itself_carries_no_buttons(sent):
    """Buttons live only on the control message, which the Worker can edit."""
    calls, card = sent
    telegram.send_draft(card, POST, RUN_ID, 158, None, APPROVAL, workflow_run_id=WORKFLOW_RUN)

    photo = next(data for method, data, _ in calls if method == "sendPhoto")
    assert "reply_markup" not in photo


def test_a_single_card_goes_as_a_photo(sent, tmp_path):
    """One slide is not an album - sendMediaGroup refuses fewer than two."""
    calls, card = sent
    telegram.send_draft(card, POST, RUN_ID, 158, slides=_slides(tmp_path, 1))

    assert [m for m, _, _ in calls] == ["sendPhoto", "sendMessage"]


def test_slides_go_as_an_album_with_the_brief_on_the_first(sent, tmp_path):
    calls, card = sent
    slides = _slides(tmp_path, 3)
    telegram.send_draft(card, POST, RUN_ID, 158, ["ABC"], slides=slides)

    method, data, files = calls[0]
    assert method == "sendMediaGroup"
    media = json.loads(data["media"])
    assert [m["media"] for m in media] == ["attach://s1", "attach://s2", "attach://s3"]
    assert all(m["type"] == "photo" for m in media)
    assert set(files) == {"s1", "s2", "s3"}
    assert "Draft for 2026-10-29" in media[0]["caption"]
    assert "ABC" in media[0]["caption"]
    assert all("caption" not in m for m in media[1:])
    assert not any(m == "sendPhoto" for m, _, _ in calls)


def test_an_album_is_capped_at_ten_and_its_caption_at_1024(sent, tmp_path):
    calls, card = sent
    post = {**POST, "hook": "x" * 2000}
    telegram.send_draft(card, post, RUN_ID, 158, slides=_slides(tmp_path, 12))

    media = json.loads(calls[0][1]["media"])
    assert len(media) == 10
    assert len(calls[0][2]) == 10
    assert len(media[0]["caption"]) == telegram.PHOTO_CAPTION_LIMIT


def test_a_refused_album_falls_back_to_the_card(sent, tmp_path, monkeypatch):
    calls, card = sent
    record = telegram._call

    def _call(method, **kw):
        if method == "sendMediaGroup":
            raise telegram.TelegramError("sendMediaGroup failed: too big")
        return record(method, **kw)

    monkeypatch.setattr(telegram, "_call", _call)
    telegram.send_draft(card, POST, RUN_ID, 158, slides=_slides(tmp_path, 2))
    assert [m for m, _, _ in calls][0] == "sendPhoto"


def test_a_timed_out_album_falls_back_to_the_card(sent, tmp_path, monkeypatch):
    """A slow multi-image upload raises httpx.WriteTimeout, which is not an
    OSError - it must still fall back rather than fail the whole draft."""
    calls, card = sent
    record = telegram._call

    def _call(method, **kw):
        if method == "sendMediaGroup":
            raise httpx.WriteTimeout("write timed out")
        return record(method, **kw)

    monkeypatch.setattr(telegram, "_call", _call)
    telegram.send_draft(card, POST, RUN_ID, 158, None, APPROVAL,
                        slides=_slides(tmp_path, 3), workflow_run_id=WORKFLOW_RUN)
    methods = [m for m, _, _ in calls]
    assert methods[0] == "sendPhoto"
    # The caption and the control message still go out after the fallback.
    assert methods == ["sendPhoto", "sendMessage", "sendMessage"]
    assert "reply_markup" in calls[-1][1]


def test_unsupported_terms_are_called_out_on_the_card(sent):
    """The hallucination check annotates the brief; it never blocks."""
    calls, card = sent
    telegram.send_draft(card, POST, RUN_ID, 158, ["ABC"], approval_url=APPROVAL)

    caption = next(data for method, data, _ in calls if method == "sendPhoto")["caption"]
    assert "CHECK - not found in any source" in caption
    assert "ABC" in caption


# --- the control message ------------------------------------------------------


def test_reviewer_mode_sends_publish_regenerate_skip_last(sent):
    calls, card = sent
    telegram.send_draft(card, POST, RUN_ID, 158, None, APPROVAL, workflow_run_id=WORKFLOW_RUN)

    method, data, _ = calls[-1]
    assert method == "sendMessage"
    assert _buttons(data) == [
        ("✅ Publish", "ap:12345"),
        ("🔁 Regenerate", "rg:12345"),
        ("✖ Skip", "sk:12345"),
    ]
    assert "Tap Publish to post it" in data["text"]
    assert f"GitHub's Approve button also still works:\n{APPROVAL}" in data["text"]
    assert "AUTOMATICALLY" not in data["text"]
    # Nothing but the control message carries buttons.
    assert sum("reply_markup" in d for _, d, _ in calls) == 1


def test_wait_timer_mode_offers_stop_and_regenerate_but_no_publish(sent, monkeypatch):
    """Under a wait timer doing nothing publishes, so a Publish button would be
    meaningless and an "approve" wording would describe the opposite system."""
    monkeypatch.setattr(telegram, "VETO_MINUTES", 60)
    calls, card = sent
    telegram.send_draft(card, POST, RUN_ID, 158, None, APPROVAL, workflow_run_id=WORKFLOW_RUN)

    method, data, _ = calls[-1]
    assert method == "sendMessage"
    assert _buttons(data) == [("✖ Stop it", "sk:12345"), ("🔁 Regenerate", "rg:12345")]
    assert "POSTS AUTOMATICALLY IN 60 MIN" in data["text"]
    assert "Cancel" in data["text"]
    assert "APPROVE" not in data["text"]


def test_callback_data_fits_telegrams_64_bytes(sent):
    calls, card = sent
    telegram.send_draft(card, POST, RUN_ID, 158, None, APPROVAL, workflow_run_id="9" * 20)
    for _, cb in _buttons(calls[-1][1]):
        assert len(cb.encode()) <= 64


def test_without_a_workflow_run_there_are_no_buttons(sent):
    """A local run has no GitHub run for a button to act on."""
    calls, card = sent
    telegram.send_draft(card, POST, RUN_ID, 158, None, approval_url=APPROVAL)

    assert not any("reply_markup" in data for _, data, _ in calls)
    assert not any("callback_data" in str(data) for _, data, _ in calls)
    assert calls[0][0] == "sendPhoto"
    assert APPROVAL in calls[-1][1]["text"]
    assert calls[-1][1]["text"].startswith("APPROVE TO PUBLISH")


def test_a_local_run_omits_the_link(sent):
    """Off CI there is no run to approve, so the line is left out entirely."""
    calls, card = sent
    telegram.send_draft(card, POST, RUN_ID, 158, None)

    assert not any("APPROVE" in data.get("text", "") for _, data, _ in calls)
    # The card and the caption still go out.
    assert [method for method, _, _ in calls] == ["sendPhoto", "sendMessage"]


def test_the_wait_timer_message_says_it_will_post_by_itself(sent, monkeypatch):
    """Without a run id the wait-timer text is unchanged from before buttons."""
    monkeypatch.setattr(telegram, "VETO_MINUTES", 60)
    calls, card = sent
    telegram.send_draft(card, POST, RUN_ID, 158, None, approval_url=APPROVAL)

    method, data, _ = calls[-1]
    assert method == "sendMessage"
    assert "POSTS AUTOMATICALLY IN 60 MIN" in data["text"]
    assert "Cancel" in data["text"]
    assert "APPROVE" not in data["text"]
    assert "reply_markup" not in data


def test_the_reviewer_message_says_nothing_happens_until_you_act(sent):
    calls, card = sent
    telegram.send_draft(card, POST, RUN_ID, 158, None, approval_url=APPROVAL)

    text = calls[-1][1]["text"]
    assert text.startswith("APPROVE TO PUBLISH")
    assert "AUTOMATICALLY" not in text


# --- after publishing ---------------------------------------------------------


def test_send_published_offers_a_retract_for_that_day(sent):
    calls, _ = sent
    telegram.send_published(
        RUN_ID,
        "linkedin urn:li:share:1",
        {"linkedin": "https://www.linkedin.com/feed/update/urn:li:share:1", "instagram": ""},
    )

    method, data, _ = calls[-1]
    assert method == "sendMessage"
    assert data["text"].startswith("Published ✓ linkedin urn:li:share:1")
    assert "linkedin: https://www.linkedin.com/feed/update/urn:li:share:1" in data["text"]
    assert "instagram" not in data["text"]
    assert _buttons(data) == [("🗑 Retract", "rt:2026-10-29")]


def test_send_published_without_urls(sent):
    calls, _ = sent
    telegram.send_published(RUN_ID, "linkedin 1")
    assert calls[-1][1]["text"] == "Published ✓ linkedin 1"


# --- invariants ---------------------------------------------------------------


def test_polling_helpers_are_gone(sent):
    """Guards the deletion: anything reading decisions back is the old bug."""
    for name in ("poll_decision", "acknowledge", "_load_offset", "_save_offset", "OFFSET_PATH"):
        assert not hasattr(telegram, name), f"{name} is back"


def test_the_bot_token_is_never_logged(sent, caplog, tmp_path, monkeypatch):
    calls, card = sent
    record = telegram._call

    def _call(method, **kw):
        if method == "sendMediaGroup":
            raise telegram.TelegramError("sendMediaGroup failed")
        return record(method, **kw)

    monkeypatch.setattr(telegram, "_call", _call)
    with caplog.at_level("DEBUG"):
        telegram.send_draft(card, POST, RUN_ID, 158, slides=_slides(tmp_path, 2),
                            workflow_run_id=WORKFLOW_RUN)
    assert "test-token" not in caplog.text
