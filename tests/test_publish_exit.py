"""The publish command's exit code.

There is exactly one legitimate no-op left - there being no draft for the day -
and it has to stay a success, because the catch-up run hits it. Everything else
that reaches publish has already been approved by a human, so a run that posts
nothing must exit non-zero: on 2026-10-28 a publish where every destination
failed still went green, which is indistinguishable from a quiet run and is how
a real failure stayed invisible for a day.
"""

import json
from datetime import date

import pytest

from newsletter import pipeline

RUN_DATE = date(2026, 10, 28)
RUN_ID = RUN_DATE.isoformat()

DRAFT = {
    "date": RUN_ID,
    "post": {
        "hook": "Agents everywhere",
        "subhook": "A quiet day otherwise",
        "caption": "OpenAI shipped the Decisions API.",
        "hashtags": ["ai"],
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
    },
    "card_path": "out/2026-10-28/card.jpg",
}


class _Telegram:
    """Stands in for the module; records what the operator would have been told."""

    def __init__(self):
        self.texts: list[str] = []

    def send_text(self, text):
        self.texts.append(text)

    def send_published(self, run_date, summary, urls=None):
        self.texts.append(f"Published {run_date} {summary}")


class _Publisher:
    name = "linkedin"

    def __init__(self, exc=None):
        self._exc = exc

    def preflight(self):
        return "linkedin ok"

    def publish(self, card, caption):
        if self._exc:
            raise self._exc
        from newsletter.publish.base import PublishResult

        return PublishResult(platform="linkedin", post_id="urn:li:share:1", url="")


@pytest.fixture
def wired(tmp_path, monkeypatch):
    """Point the pipeline at a throwaway draft and stub everything external."""
    out = tmp_path / RUN_ID
    out.mkdir(parents=True)
    (out / "draft.json").write_text(json.dumps(DRAFT))
    monkeypatch.setattr(pipeline, "run_dir", lambda d, dry_run=False: out)
    monkeypatch.setattr(pipeline, "append_history", lambda entry: None)
    # Not just tidiness: publish_now reads this file to refuse a repeat post,
    # and the repo's real one has RUN_ID in it, so without this every test here
    # would exercise the already-published branch instead of the one it names.
    monkeypatch.setattr(pipeline, "POSTED_PATH", tmp_path / "posted.jsonl")
    monkeypatch.setattr(pipeline, "_card", lambda record: object())
    return monkeypatch


def _run_cli() -> int:
    return pipeline.main(["publish", "--date", RUN_ID])


def test_total_failure_exits_non_zero(wired):
    """The regression: every destination failed and the job still went green."""
    telegram = _Telegram()
    wired.setattr(pipeline, "telegram", telegram)
    wired.setattr(pipeline, "_publishers", lambda: [_Publisher(RuntimeError("401 expired"))])

    assert _run_cli() == 1
    # The operator is told why, not just that something went wrong.
    assert any("401 expired" in t for t in telegram.texts)


def test_total_failure_raises_a_distinct_error(wired):
    wired.setattr(pipeline, "telegram", _Telegram())
    wired.setattr(pipeline, "_publishers", lambda: [_Publisher(RuntimeError("boom"))])

    with pytest.raises(pipeline.PublishFailed):
        pipeline.publish_now(RUN_DATE)


def test_a_successful_publish_exits_zero(wired):
    wired.setattr(pipeline, "telegram", _Telegram())
    wired.setattr(pipeline, "_publishers", lambda: [_Publisher()])

    assert _run_cli() == 0


def test_no_draft_is_a_success(tmp_path, monkeypatch):
    """The catch-up run lands here on a day the draft never happened."""
    monkeypatch.setattr(pipeline, "run_dir", lambda d, dry_run=False: tmp_path / "empty")
    monkeypatch.setattr(pipeline, "telegram", _Telegram())
    monkeypatch.setattr(pipeline, "_publishers", lambda: [_Publisher()])

    assert _run_cli() == 0


def test_publishing_never_consults_telegram_for_a_decision(wired):
    """The gate is GitHub's. Anything that polls here is a reintroduced bug.

    The old code read the decision from Telegram, and advanced a stored offset
    past presses it declined to match - destroying them. Telegram is send-only
    now, so a `poll_decision` attribute reappearing on the stub would raise.
    """
    telegram = _Telegram()
    wired.setattr(pipeline, "telegram", telegram)
    wired.setattr(pipeline, "_publishers", lambda: [_Publisher()])

    assert _run_cli() == 0
    assert not hasattr(telegram, "poll_decision")


def test_a_date_is_never_published_twice(tmp_path, monkeypatch):
    """The catch-up crons can park several jobs on one card; approving two of
    them must not post twice. Only the history file survives between runs, so
    that is what the second one has to consult."""
    monkeypatch.setattr(pipeline, "POSTED_PATH", tmp_path / "posted.jsonl")
    monkeypatch.setattr(pipeline, "OUT_DIR", tmp_path / "out")
    day = date(2026, 10, 30)
    draft_dir = tmp_path / "out" / day.isoformat()
    draft_dir.mkdir(parents=True)
    (draft_dir / "draft.json").write_text(json.dumps({"post": {"stories": []}}))

    pipeline.append_history({"date": day.isoformat(), "status": "published", "posts": {}})

    def explode() -> list:
        raise AssertionError("a second approval tried to publish again")

    monkeypatch.setattr(pipeline, "_publishers", explode)
    assert "already published" in pipeline.publish_now(day)


def test_a_rejected_entry_does_not_count_as_published(tmp_path, monkeypatch):
    """Guards the status check: regenerating writes a history row for the same
    date, and reading only the date would make the card unpublishable."""
    monkeypatch.setattr(pipeline, "POSTED_PATH", tmp_path / "posted.jsonl")
    day = date(2026, 10, 30)
    pipeline.append_history({"date": day.isoformat(), "status": "rejected", "headlines": []})
    assert not pipeline.already_published(day)


class _BrokenTelegram(_Telegram):
    def send_published(self, run_date, summary, urls=None):
        raise RuntimeError("telegram 502")


def test_a_telegram_failure_after_posting_still_records_and_exits_zero(wired):
    """The post is live; a flaky notification must not leave it unrecorded, or
    the next approval posts it again."""
    recorded = []
    wired.setattr(pipeline, "append_history", recorded.append)
    wired.setattr(pipeline, "telegram", _BrokenTelegram())
    wired.setattr(pipeline, "_publishers", lambda: [_Publisher()])

    assert _run_cli() == 0
    assert [entry["status"] for entry in recorded] == ["published"]


def test_a_failed_draft_preview_does_not_raise(monkeypatch):
    """draft.json is already on disk when the preview is sent; raising here
    would skip the commit and make a catch-up pay for the LLM again."""
    sent = []

    class _Flaky:
        def send_draft(self, *args, **kwargs):
            raise TimeoutError("album upload timed out")

        def send_text(self, text):
            sent.append(text)

    monkeypatch.setattr(pipeline, "telegram", _Flaky())
    pipeline._send_draft("card.jpg", {}, "2026-12-07", 1, approval_url="https://x/run/1")
    assert sent and "https://x/run/1" in sent[0]
