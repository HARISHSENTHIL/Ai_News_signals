"""Deck -> swipeable carousel: 1080x1350 JPEG slides plus one PDF.

LinkedIn shows a PDF document post as a swipeable carousel, so the PDF is the
thing that gets published; the JPEGs are the same pixels, kept for previews
and for platforms that want images.

Slide order: cover, one slide per lead, "Also today" (only with briefs), "By
the numbers" (only with two or more numbers), closing. Never more than
SLIDES_MAX - the numbers slide goes first, then the briefs slide.

Every optional part of a story has an "absent" value and the template leaves
the element off rather than drawing an empty box. Nothing ships clipped: each
slide is measured in the real DOM after the webfonts load, shrunk stepwise
down to MIN_SCALE, and only then loses its weakest item (last fact, last
brief, last cover row...). A slide that cannot fit at all raises SlideOverflow.
"""

from __future__ import annotations

import logging
import tempfile
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape

from ..config import BRAND_HANDLE, BRAND_NAME, SLIDES_MAX
from ..models import Deck, SlideStory
from .background import Background, fetch_background

log = logging.getLogger(__name__)

WIDTH, HEIGHT = 1080, 1350
TEMPLATE_DIR = Path(__file__).parent

# How far a slide may shrink before it starts dropping items instead.
MIN_SCALE = 0.72
JPEG_QUALITY = 88
FACTS_MAX = 3
NUMBERS_MAX = 3
NUMBERS_MIN = 2  # one number is not a "by the numbers" slide
PDF_MAX_BYTES = 10 * 1024 * 1024

# Night-theme category colours. Unknown categories get the NEWS grey.
CATEGORY_COLORS = {
    "MODEL": "#7dd3fc",
    "SECURITY": "#fca5a5",
    "TOOLS": "#86efac",
    "NEWS": "#cbd5e1",
    "BUSINESS": "#c4b5fd",
    "RESEARCH": "#fde68a",
    "FUNDING": "#f9a8d4",
    "POLICY": "#fdba74",
}
BRAND_COLOR = CATEGORY_COLORS["MODEL"]

# Per slide kind: the list that loses its last item when the slide will not
# fit at MIN_SCALE, and how short that list may get.
TRIMMABLE = {
    "cover": ("toc", 0),
    "lead": ("facts", 1),
    "briefs": ("briefs", 1),
    "numbers": ("numbers", NUMBERS_MIN),
    "close": ("sources", 0),
}


class SlideOverflow(RuntimeError):
    """A slide cannot fit 1080x1350 even at MIN_SCALE with everything optional dropped."""


@dataclass(frozen=True)
class Slides:
    jpegs: tuple[Path, ...]  # out_dir/slides/01.jpg, 02.jpg, ...
    pdf: Path  # out_dir/carousel.pdf, one 1080x1350 page per slide, same order


# Measure the slide at its natural height (auto margins replaced by a minimum
# gap via .measuring), then step --s down until it fits. Measured from the
# real DOM every step, never inferred from the scale value.
FIT_SCRIPT = """
() => {
  const root = document.documentElement;
  const page = document.querySelector('.page');
  const H = %d, W = %d, FLOOR = %d;
  const measure = () => {
    page.classList.add('measuring');
    const h = Math.ceil(Math.max(page.scrollHeight, page.getBoundingClientRect().height));
    const w = page.scrollWidth;
    page.classList.remove('measuring');
    return {h: h, w: w, ok: h <= H && w <= W};
  };
  let pct = 100, m;
  while (true) {
    root.style.setProperty('--s', (pct / 100).toFixed(2));
    m = measure();
    if (m.ok || pct - 2 < FLOOR) break;
    pct -= 2;
  }
  return {scale: pct / 100, overflow: !m.ok, height: m.h, width: m.w};
}
""" % (HEIGHT, WIDTH, round(MIN_SCALE * 100))

_env = Environment(
    loader=FileSystemLoader(TEMPLATE_DIR),
    autoescape=select_autoescape(["html", "j2"]),
)


# --- pure helpers ------------------------------------------------------------


def category_color(category: str) -> str:
    return CATEGORY_COLORS.get((category or "").upper(), CATEGORY_COLORS["NEWS"])


def date_label(run_date: date) -> str:
    """'29 OCT 2026' for the top bar."""
    return f"{run_date.day} {run_date.strftime('%b').upper()} {run_date.year}"


def short_date(run_date: date) -> str:
    """'29 Oct' with a non-breaking space, so the closing title never wraps between them."""
    return f"{run_date.day} {run_date.strftime('%b')}"


def lead_facts(story: SlideStory) -> list[tuple[str, str]]:
    """At most FACTS_MAX facts; a lead with none falls back to its detail line."""
    facts = [tuple(f) for f in story.facts if f and f[1]][:FACTS_MAX]
    if not facts:
        facts = [("What happened", story.detail)]
    return facts


def also_line(outlets: list[str]) -> str:
    """'A, B and C', or 'A, B and 3 more' when the list is long."""
    names = [o for o in outlets if o]
    if not names:
        return ""
    if len(names) == 1:
        return names[0]
    if len(names) <= 3:
        return ", ".join(names[:-1]) + " and " + names[-1]
    return f"{', '.join(names[:2])} and {len(names) - 2} more"


def cover_more_line(hidden_leads: int, briefs: int) -> str:
    parts = []
    if hidden_leads:
        parts.append(f"+ {hidden_leads} more top {'story' if hidden_leads == 1 else 'stories'}")
    if briefs:
        prefix = "and " if parts else "+ "
        parts.append(f"{prefix}{briefs} more in “Also today”")
    if not parts:
        return "Swipe →"
    return " ".join(parts) + " · swipe →"


def plan_slides(deck: Deck) -> list[dict[str, Any]]:
    """Which slides exist, in order. Pure.

    Each slide is a dict with "kind" plus the content it will show, so the
    fitter can trim a slide's own list without touching the Deck.
    """
    leads = list(deck.leads)
    has_briefs = bool(deck.briefs)
    has_numbers = len(deck.numbers) >= NUMBERS_MIN

    # Over the cap: drop the numbers slide first, then the briefs slide, and
    # only then (never in practice) the weakest leads.
    def count() -> int:
        return 2 + len(leads) + has_briefs + has_numbers

    if count() > SLIDES_MAX and has_numbers:
        has_numbers = False
        log.warning("carousel over %d slides - leaving off 'By the numbers'", SLIDES_MAX)
    if count() > SLIDES_MAX and has_briefs:
        has_briefs = False
        log.warning("carousel over %d slides - leaving off 'Also today'", SLIDES_MAX)
    if count() > SLIDES_MAX:
        keep = SLIDES_MAX - 2
        log.warning("carousel over %d slides - keeping %d of %d leads", SLIDES_MAX, keep, len(leads))
        leads = leads[:keep]

    of = len(leads)
    slides: list[dict[str, Any]] = [
        {
            "kind": "cover",
            "toc": list(leads),
            "of": of,
            "briefs": len(deck.briefs) if has_briefs else 0,
        }
    ]
    for n, story in enumerate(leads, 1):
        slides.append(
            {"kind": "lead", "story": story, "n": n, "of": of, "facts": lead_facts(story)}
        )
    if has_briefs:
        slides.append({"kind": "briefs", "briefs": list(deck.briefs)})
    if has_numbers:
        slides.append({"kind": "numbers", "numbers": [tuple(x) for x in deck.numbers[:NUMBERS_MAX]]})
    slides.append({"kind": "close", "sources": [tuple(x) for x in deck.sources]})
    return slides


def build_slide_html(
    deck: Deck,
    slide: dict[str, Any],
    index: int,
    total: int,
    background: Background,
) -> str:
    """One slide's HTML. `index` is 1-based. Pure - testable without Chromium."""
    kind = slide["kind"]
    cat = category_color(slide["story"].category) if kind == "lead" else BRAND_COLOR
    hook = deck.hook or ""
    context: dict[str, Any] = {
        "deck": deck,
        "slide": slide,
        "index": index,
        "total": total,
        "cat": cat,
        "color": category_color,
        "brand": BRAND_NAME,
        "handle": BRAND_HANDLE,
        "date_label": date_label(deck.run_date),
        "short_date": short_date(deck.run_date),
        "photo": background.data_uri if kind in ("cover", "close") else "",
        "palette": background.palette,
        "credit": background.credit if kind == "close" else "",
        "hook_px": 98 if len(hook) <= 50 else 84,
        "also": "",
        "more": "",
    }
    if kind == "lead":
        context["also"] = also_line(slide["story"].also)
    elif kind == "cover":
        context["more"] = cover_more_line(slide["of"] - len(slide["toc"]), slide["briefs"])
    return _env.get_template("slides.html.j2").render(**context)


def _describe(slide: dict[str, Any]) -> str:
    if slide["kind"] == "lead":
        return f"lead {slide['n']} ({slide['story'].headline[:50]!r})"
    return slide["kind"]


# --- rendering ---------------------------------------------------------------


def _fit_and_shoot(page, deck, slide, index, total, background, html_path, jpeg_path) -> None:
    """Render one slide, shrinking then trimming until it fits, then screenshot it.

    Mutates `slide` (its trimmable list) so the caller sees what survived.
    """
    field, minimum = TRIMMABLE[slide["kind"]]
    dropped = 0
    while True:
        html_path.write_text(build_slide_html(deck, slide, index, total, background))
        page.goto(html_path.as_uri())
        # Webfonts must be in before measuring, or the fit is computed against
        # fallback metrics and the real text overflows.
        page.wait_for_load_state("networkidle")
        page.evaluate("document.fonts.ready")
        fit = page.evaluate(FIT_SCRIPT)
        if not fit["overflow"]:
            break
        items = slide[field]
        if len(items) <= minimum:
            raise SlideOverflow(
                f"slide {index} ({_describe(slide)}) is {fit['height']}x{fit['width']}px at "
                f"{MIN_SCALE:.0%} scale with nothing left to drop - shorten its copy"
            )
        gone = items.pop()
        dropped += 1
        label = gone[0] if isinstance(gone, tuple) else getattr(gone, "headline", gone)
        log.warning(
            "slide %d (%s) overflows at %.0f%% - dropped %s %r",
            index, _describe(slide), MIN_SCALE * 100, field.rstrip("s") if field != "toc" else "cover row",
            str(label)[:60],
        )
    if fit["scale"] < 1.0:
        log.info("slide %d (%s) shrunk to %.0f%% to fit", index, _describe(slide), fit["scale"] * 100)
    page.screenshot(
        path=str(jpeg_path),
        type="jpeg",
        quality=JPEG_QUALITY,
        clip={"x": 0, "y": 0, "width": WIDTH, "height": HEIGHT},
    )


def _pdf_html(jpegs: list[Path]) -> str:
    pages = []
    for i, path in enumerate(jpegs):
        last = i == len(jpegs) - 1
        style = "" if last else ' style="break-after: page"'
        pages.append(f'<div class="p"{style}><img src="{path.as_uri()}" alt=""></div>')
    return (
        "<!doctype html><html><head><meta charset='utf-8'><style>"
        f"@page {{ size: {WIDTH}px {HEIGHT}px; margin: 0; }}"
        "* { margin: 0; padding: 0; }"
        # Chromium rounds the PDF page height up by ~0.5pt (1013.04 vs 1012.5);
        # paint that sliver in the slide's base colour so it never shows white.
        "html, body { background: #070b16; }"
        f".p {{ width: {WIDTH}px; height: {HEIGHT}px; overflow: hidden; }}"
        f"img {{ display: block; width: {WIDTH}px; height: {HEIGHT}px; }}"
        "</style></head><body>" + "".join(pages) + "</body></html>"
    )


def render_slides(deck: Deck, out_dir: Path, keep_html: bool = False) -> Slides:
    """Render every slide to out_dir/slides/NN.jpg and the lot to out_dir/carousel.pdf.

    `keep_html` also leaves each slide's HTML in out_dir/slides for debugging
    (off by default: the cover and closing HTML embed the photo, and out/ is
    committed).
    """
    from playwright.sync_api import sync_playwright

    out_dir = Path(out_dir).resolve()  # page.goto() needs an absolute file:// URI
    slides_dir = out_dir / "slides"
    slides_dir.mkdir(parents=True, exist_ok=True)
    # A previous run may have had more slides; stale files would ship in the PDF.
    for stale in list(slides_dir.glob("*.jpg")) + list(slides_dir.glob("*.html")):
        stale.unlink()

    plan = plan_slides(deck)
    total = len(plan)
    # Fetched once: the cover and closing slide share the photo.
    background = fetch_background(deck.image_query, seed=deck.run_date.isoformat())

    jpegs = [slides_dir / f"{i:02d}.jpg" for i in range(1, total + 1)]
    pdf_path = out_dir / "carousel.pdf"

    # The cover goes last so its "+ N more in Also today" counts the briefs
    # that actually survived the briefs slide's own fit.
    order = [i for i, s in enumerate(plan) if s["kind"] != "cover"] + [
        i for i, s in enumerate(plan) if s["kind"] == "cover"
    ]

    with tempfile.TemporaryDirectory(prefix="slides-") as tmp:
        work = slides_dir if keep_html else Path(tmp)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(args=["--font-render-hinting=none"])
            try:
                page = browser.new_page(
                    viewport={"width": WIDTH, "height": HEIGHT},
                    device_scale_factor=1,
                )
                for i in order:
                    slide = plan[i]
                    if slide["kind"] == "cover":
                        briefs_slide = next((s for s in plan if s["kind"] == "briefs"), None)
                        slide["briefs"] = len(briefs_slide["briefs"]) if briefs_slide else 0
                    _fit_and_shoot(
                        page, deck, slide, i + 1, total, background,
                        work / f"{i + 1:02d}.html", jpegs[i],
                    )

                pdf_html = Path(tmp) / "carousel.html"
                pdf_html.write_text(_pdf_html(jpegs))
                page.goto(pdf_html.as_uri())
                page.wait_for_load_state("load")
                page.pdf(
                    path=str(pdf_path),
                    width=f"{WIDTH}px",
                    height=f"{HEIGHT}px",
                    print_background=True,
                    prefer_css_page_size=True,
                    margin={"top": "0", "right": "0", "bottom": "0", "left": "0"},
                )
            finally:
                browser.close()

    size = pdf_path.stat().st_size
    if size > PDF_MAX_BYTES:
        raise RuntimeError(
            f"carousel PDF is {size / 1_048_576:.1f} MB, over the "
            f"{PDF_MAX_BYTES // 1_048_576} MB limit - lower JPEG_QUALITY"
        )
    log.info(
        "rendered %d slides to %s and %s (%d KB)",
        total, slides_dir, pdf_path.name, size // 1024,
    )
    return Slides(jpegs=tuple(jpegs), pdf=pdf_path)
