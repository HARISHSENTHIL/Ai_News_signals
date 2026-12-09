"""Taking a post back down.

Retracting is the counterweight to publishing on a timer: it is what makes an
unattended post a 30-second embarrassment instead of a permanent one. Two
things have to hold for that to be true - the right post gets deleted, and the
day becomes postable again afterwards.
"""

from datetime import date

import pytest

from newsletter import pipeline

DAY = date(2026, 10, 30)
LIVE = "urn:li:share:7521847555387895809"


class _Telegram:
    def __init__(self):
        self.texts: list[str] = []

    def send_text(self, text):
        self.texts.append(text)


class _Publisher:
    name = "linkedin"

    def __init__(self, exc=None):
        self._exc = exc
        self.retracted: list[str] = []

    def retract(self, post_id):
        if self._exc:
            raise self._exc
        self.retracted.append(post_id)
        return f"{post_id} deleted"


@pytest.fixture
def history(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "POSTED_PATH", tmp_path / "posted.jsonl")
    monkeypatch.setattr(pipeline, "telegram", _Telegram())
    return monkeypatch


def _publish(history_day=DAY, post_id=LIVE):
    pipeline.append_history(
        {"date": history_day.isoformat(), "status": "published", "posts": {"linkedin": post_id}}
    )


def test_it_deletes_the_id_that_was_actually_posted(history):
    """Driven off the history file, not an argument, so the thing deleted is
    provably the thing that went out."""
    _publish()
    publisher = _Publisher()
    history.setattr(pipeline, "_publishers", lambda: [publisher])

    assert "retracted" in pipeline.retract(DAY)
    assert publisher.retracted == [LIVE]


def test_retracting_makes_the_day_postable_again(history):
    """The reason to record it at all: pulling a bad card has to let you
    regenerate and post a replacement the same day."""
    _publish()
    history.setattr(pipeline, "_publishers", lambda: [_Publisher()])
    assert pipeline.already_published(DAY)

    pipeline.retract(DAY)
    assert not pipeline.already_published(DAY)


def test_nothing_live_is_a_no_op(history):
    """The dispatch takes a typed date, so a typo must not be an error that
    looks like a failed takedown."""
    def explode():
        raise AssertionError("tried to delete something that was never posted")

    history.setattr(pipeline, "_publishers", explode)
    assert "nothing to retract" in pipeline.retract(DAY)


def test_a_failed_takedown_is_never_recorded_as_done(history):
    """The dangerous failure: a post still live but the history saying it is
    gone would let a replacement be posted on top of it."""
    _publish()
    history.setattr(pipeline, "_publishers", lambda: [_Publisher(RuntimeError("401 expired"))])

    with pytest.raises(pipeline.PublishFailed):
        pipeline.retract(DAY)
    assert pipeline.already_published(DAY), "history says retracted while the post is still up"


def test_a_rejected_row_is_not_an_outcome(history):
    """Regenerating writes a `rejected` row for the same date. Counting it as an
    outcome would make the day look unpostable, or look already-retracted."""
    pipeline.append_history({"date": DAY.isoformat(), "status": "rejected", "headlines": []})
    _publish()
    pipeline.append_history({"date": DAY.isoformat(), "status": "rejected", "headlines": []})
    assert pipeline.already_published(DAY)


def test_the_last_outcome_wins(history):
    """Retract then publish again: the day is live, so a stale `retracted` row
    must not make a second post look allowed."""
    _publish()
    pipeline.append_history({"date": DAY.isoformat(), "status": "retracted", "posts": {}})
    _publish(post_id="urn:li:share:999")
    assert pipeline.already_published(DAY)


class _Gone:
    """A publisher whose takedown succeeds, named for the platform it stands in for."""

    def __init__(self, name):
        self.name = name

    def retract(self, post_id):
        return f"{post_id} deleted"


class _Stuck(_Gone):
    def retract(self, post_id):
        raise RuntimeError("cannot delete")


def test_a_partial_takedown_keeps_the_day_live(history):
    """LinkedIn comes down, Instagram does not: the day must stay closed, or a
    replacement could be posted while the Instagram post is still up."""
    pipeline.append_history(
        {"date": DAY.isoformat(), "status": "published",
         "posts": {"linkedin": LIVE, "instagram": "ig-1"}}
    )
    history.setattr(pipeline, "_publishers", lambda: [_Gone("linkedin"), _Stuck("instagram")])

    pipeline.retract(DAY)
    assert pipeline.already_published(DAY)


def test_a_retry_works_on_only_what_is_left(history):
    pipeline.append_history(
        {"date": DAY.isoformat(), "status": "published",
         "posts": {"linkedin": LIVE, "instagram": "ig-1"}}
    )
    history.setattr(pipeline, "_publishers", lambda: [_Gone("linkedin"), _Stuck("instagram")])
    pipeline.retract(DAY)

    linkedin = _Publisher()
    history.setattr(pipeline, "_publishers", lambda: [linkedin, _Gone("instagram")])
    pipeline.retract(DAY)

    assert linkedin.retracted == [], "LinkedIn was already down and was deleted again"
    assert not pipeline.already_published(DAY)


def test_a_platform_dropped_from_destinations_is_not_silently_skipped(history):
    pipeline.append_history(
        {"date": DAY.isoformat(), "status": "published",
         "posts": {"linkedin": LIVE, "instagram": "ig-1"}}
    )
    history.setattr(pipeline, "_publishers", lambda: [_Gone("linkedin")])

    pipeline.retract(DAY)
    assert pipeline.already_published(DAY), "instagram is still up but the day reopened"
    assert any("not in DESTINATIONS" in text for text in pipeline.telegram.texts)
