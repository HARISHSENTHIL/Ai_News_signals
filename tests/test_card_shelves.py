"""What the card gives up when the copy will not fit.

The fitter used to warn and ship a card with its bottom cut off. Now it drops
the weakest item and measures again - briefs first, then leads down to
LEADS_MIN - and fails only if even that is too long.
"""

import pytest

from newsletter.config import LEADS_MIN
from newsletter.models import Post, StoryBlock
from newsletter.render.card import CardOverflow, card_shelves


def _story(i, tier):
    return StoryBlock(
        headline=f"h{i}", detail="d", source_name="s", source_url=f"https://x/{i}",
        category="NEWS", tier=tier,
    )


POST = Post(
    hook="h", subhook="s", caption="c", hashtags=[], image_query="q",
    stories=[_story(i, "lead") for i in range(5)] + [_story(i, "brief") for i in range(5, 8)],
)


def test_nothing_is_dropped_when_it_fits():
    leads, briefs = card_shelves(POST, 0)
    assert len(leads) == 5 and len(briefs) == 3


def test_briefs_go_first_weakest_first():
    leads, briefs = card_shelves(POST, 2)
    assert len(leads) == 5
    assert [b.headline for b in briefs] == ["h5"]


def test_then_leads_down_to_the_minimum():
    leads, briefs = card_shelves(POST, 3 + (5 - LEADS_MIN))
    assert briefs == [] and len(leads) == LEADS_MIN


def test_past_the_minimum_it_refuses():
    with pytest.raises(CardOverflow):
        card_shelves(POST, 3 + (5 - LEADS_MIN) + 1)


def test_the_post_itself_is_untouched():
    """The caption still lists every story, so only the card's view shrinks."""
    card_shelves(POST, 4)
    assert len(POST.stories) == 8
