"""HTML template -> 1080x1350 JPEG, via headless Chromium.

Instagram accepts JPEG only, so we screenshot straight to JPEG. The explicit
`clip` is deliberate: some Chromium builds add a 1px artefact when you rely on
the viewport alone.
"""

from __future__ import annotations

import logging
from datetime import date
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from ..config import BRAND_HANDLE, BRAND_NAME, LEADS_MIN
from ..models import Post, StoryBlock
from .background import Background, fetch_background

log = logging.getLogger(__name__)

WIDTH, HEIGHT = 1080, 1350
TEMPLATE_DIR = Path(__file__).parent

# How far the layout may shrink before the copy is simply too long.
MIN_SCALE = 0.62


class CardOverflow(RuntimeError):
    """The copy cannot fit the card even after dropping everything optional."""


# Measure the content at its natural height, then step --s down until it fits.
# The copy length changes every run, so the card has to absorb it rather than
# assume a fixed amount of text.
FIT_SCRIPT = """
() => {
  const root = document.documentElement;
  const body = document.body;
  const target = %d;
  root.style.setProperty('--s', '1.00');
  body.style.height = 'auto';          // measure natural height
  let scale = 1.0;
  while (scale > %f && body.scrollHeight > target) {
    scale -= 0.02;
    root.style.setProperty('--s', scale.toFixed(2));
  }
  // Measured, not inferred from the scale: the loop's float steps land just
  // under MIN_SCALE, so "scale <= MIN_SCALE" said nothing about whether the
  // copy actually fit.
  const overflow = body.scrollHeight > target;
  body.style.height = target + 'px';   // restore the fixed canvas
  return {scale: scale, overflow: overflow};
}
""" % (HEIGHT, MIN_SCALE)

_env = Environment(
    loader=FileSystemLoader(TEMPLATE_DIR),
    autoescape=select_autoescape(["html", "j2"]),
)


def build_html(
    post: Post,
    background: Background,
    run_date: date,
    leads: list[StoryBlock] | None = None,
    briefs: list[StoryBlock] | None = None,
) -> str:
    template = _env.get_template("template.html.j2")
    # Split here rather than in the template: a Jinja `selectattr` would hide the
    # one fact worth seeing from a caller, which is that the card renders two
    # different shapes depending on the day.
    return template.render(
        post=post,
        leads=leads if leads is not None else [s for s in post.stories if s.is_lead],
        briefs=briefs if briefs is not None else [s for s in post.stories if not s.is_lead],
        bg=background,
        date_label=run_date.strftime("%d %b %Y").upper(),
        brand=BRAND_NAME,
        handle=BRAND_HANDLE,
    )


def card_shelves(post: Post, drop: int) -> tuple[list[StoryBlock], list[StoryBlock]]:
    """The leads and briefs left on the card after dropping `drop` of the weakest.

    Briefs go first, last one first, since they are the least room for the
    least news; then leads, down to LEADS_MIN. Only the card loses them - the
    caption still lists every story and its source, so nothing is uncited.
    """
    leads = [s for s in post.stories if s.is_lead]
    briefs = [s for s in post.stories if not s.is_lead]
    for _ in range(drop):
        if briefs:
            briefs.pop()
        elif len(leads) > LEADS_MIN:
            leads.pop()
        else:
            raise CardOverflow(
                f"copy does not fit even with {len(leads)} lead(s) and no briefs "
                f"at {MIN_SCALE:.0%} scale - shorten the story detail lines"
            )
    return leads, briefs


def render_card(post: Post, out_dir: Path, run_date: date | None = None) -> Path:
    """Render the card and return the JPEG path. Also writes the HTML for debugging."""
    from playwright.sync_api import sync_playwright

    run_date = run_date or date.today()
    # Must be absolute: page.goto() needs a file:// URI.
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    background = fetch_background(post.image_query, seed=run_date.isoformat())

    html_path = out_dir / "card.html"
    jpeg_path = out_dir / "card.jpg"

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(args=["--font-render-hinting=none"])
        try:
            page = browser.new_page(
                viewport={"width": WIDTH, "height": HEIGHT},
                device_scale_factor=1,
            )
            # The docs always promised that nothing ships below MIN_SCALE; the
            # code used to log a warning and screenshot a card whose bottom was
            # cut off. Now an overflowing card loses its weakest item and is
            # measured again, and only a card that cannot fit at all fails.
            drop = 0
            while True:
                try:
                    leads, briefs = card_shelves(post, drop)
                except CardOverflow as exc:
                    # The carousel is the main format and the card its fallback.
                    # A clipped fallback is better than failing the whole draft
                    # and paying for the LLM again on a catch-up.
                    log.error("%s - shipping the card clipped", exc)
                    break
                html_path.write_text(build_html(post, background, run_date, leads, briefs))
                page.goto(html_path.as_uri())
                # Webfonts must be in before measuring or the fit is computed
                # against fallback metrics and the real text overflows.
                page.wait_for_load_state("networkidle")
                page.evaluate("document.fonts.ready")
                fit = page.evaluate(FIT_SCRIPT)
                if not fit["overflow"]:
                    break
                drop += 1
                log.warning("card overflows at minimum scale - dropping one item from the card")
            if drop:
                log.warning("%d item(s) left off the card; the caption still lists them", drop)
            if fit["scale"] < 1.0:
                log.info("content shrunk to %.0f%% to fit the canvas", fit["scale"] * 100)
            page.screenshot(
                path=str(jpeg_path),
                type="jpeg",
                quality=90,
                clip={"x": 0, "y": 0, "width": WIDTH, "height": HEIGHT},
            )
        finally:
            browser.close()

    size_kb = jpeg_path.stat().st_size // 1024
    log.info("rendered %s (%d KB)", jpeg_path, size_kb)
    return jpeg_path
