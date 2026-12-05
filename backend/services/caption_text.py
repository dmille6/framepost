"""Shared rules for turning a post's stored text into caption text.

Three code paths compose captions — the worker's per-platform builder, the Flickr and
Pinterest field passthroughs, and the manual Instagram panel — and they were drifting.
The rules that must agree across all of them live here.
"""
from __future__ import annotations

import hashlib
import re

_WORD_RE = re.compile(r"[0-9a-z@_']+")

# Words that carry no identifying weight. A title and a description that share only
# these aren't saying the same thing.
_STOPWORDS = frozenset(
    {"a", "an", "and", "at", "during", "for", "in", "of", "on", "the", "to", "with"}
)

# Share this much of the title's significant words and the description is a restatement.
# Measured against the real library: overlap clusters at 0.9-1.0 for restatements and
# at or below 0.2 for titles that genuinely add something, so the gap is wide.
_REDUNDANT_AT = 0.7


def title_is_redundant(title: str | None, description: str | None) -> bool:
    """True when the description already says everything the title says.

    The AI tagger writes the description as a *paraphrase* of the title far more often
    than as a verbatim copy — 'performing at "Teaser Fest" at Hotel Peter Paul New
    Orleans / Jan 2026' against 'on stage during "Teaser Fest" at Hotel Peter Paul, New
    Orleans. Jan 2026.' — so the old test (does the description *start with* the title?)
    missed nearly every real duplicate and captions went out saying the same sentence
    twice. Compare significant words instead.
    """
    title_words = {w for w in _WORD_RE.findall((title or "").lower()) if w not in _STOPWORDS}
    if not title_words:
        return False
    description_words = set(_WORD_RE.findall((description or "").lower()))
    return len(title_words & description_words) / len(title_words) >= _REDUNDANT_AT


# --- camera / shot information -------------------------------------------------------

_MAKE_NAMES = {
    "sony": "Sony",
    "canon": "Canon",
    "nikon": "Nikon",
    "fujifilm": "Fujifilm",
    "panasonic": "Panasonic",
    "olympus": "Olympus",
    "leica": "Leica",
    "leica camera ag": "Leica",
}

# Sony records bodies as ILCE-7RM4 rather than "α7R IV". Photographers write the
# marketing name, so translate the pattern and fall back to the raw value.
_SONY_ILCE = re.compile(r"^ILCE-(\d+)([A-Z]*?)(?:M(\d+))?$")
_ROMAN = {1: "I", 2: "II", 3: "III", 4: "IV", 5: "V", 6: "VI", 7: "VII", 8: "VIII", 9: "IX"}


def _pretty_make(make: str | None) -> str:
    cleaned = (make or "").strip()
    return _MAKE_NAMES.get(cleaned.lower(), cleaned)


def _pretty_model(model: str | None) -> str:
    cleaned = (model or "").strip()
    match = _SONY_ILCE.match(cleaned)
    if not match:
        return cleaned
    number, suffix, mark = match.groups()
    name = f"α{number}{suffix}"
    if mark:
        roman = _ROMAN.get(int(mark))
        if not roman:
            return cleaned
        name = f"{name} {roman}"
    return name


def format_camera_name(post) -> str:
    """Camera body as a photographer would write it — "Sony α7R IV", not "SONY ILCE-7RM4".
    Shared by the caption line and the EXIF readout in the editor so the same body isn't
    named two different ways an inch apart on screen."""
    make, model = _pretty_make(post.camera_make), _pretty_model(post.camera_model)
    if not model:
        return make
    # Leica writes the brand into the model ("LEICA Q3 43") — don't say it twice.
    if make and not model.lower().startswith(make.lower()):
        return f"{make} {model}"
    return model


# How the camera line is written. "line" is the original and the only one the other
# platforms ever see; the rest exist so Instagram captions don't all end in the same
# dot-separated strip. Every style carries the same facts in the same order of trust —
# only the punctuation and the line break move.
SHOT_INFO_STYLES = ("line", "stacked", "dash", "shot_on")


def format_shot_info(post, style: str = "line") -> str:
    """Camera/lens/exposure summary. Empty when nothing is known.

    A style that needs both halves (gear and exposure) falls back to the plain line
    when one is missing, so a post with a body but no exposure data never comes out as
    half a sentence."""
    gear: list[str] = []
    body = format_camera_name(post)
    if body:
        gear.append(body)
    lens = (post.lens or "").strip()
    if lens:
        gear.append(lens)
    exposure: list[str] = []
    if post.focal_length:
        exposure.append(f"{post.focal_length:g}mm")
    if post.aperture:
        exposure.append(f"f/{post.aperture:g}")
    shutter = (post.shutter_speed or "").strip()
    if shutter:
        exposure.append(shutter if shutter.endswith("s") else f"{shutter}s")
    if post.iso:
        exposure.append(f"ISO {post.iso}")

    if gear and exposure:
        if style == "stacked":
            return f"{' · '.join(gear)}\n{' · '.join(exposure)}"
        if style == "dash":
            return f"{', '.join(gear)} — {', '.join(exposure)}"
        if style == "shot_on":
            return f"Shot on {', '.join(gear)}. {', '.join(exposure)}."
    return " · ".join(gear + exposure)


# Platforms that should NOT carry the shot-info line, and why:
#   bluesky — hard 300-character budget. The line costs ~65 of it, which measured out
#             to 4-6 hashtags dropped off the end of every post in the queue.
#   flickr  — renders full EXIF in its own panel already, so the line says it twice.
# Everywhere else EXIF is invisible to the viewer, which is the whole point of the flag.
# Excluding by name rather than allow-listing: a platform added later almost certainly
# wants the line, and should have to opt out for a stated reason like these two.
SHOT_INFO_EXCLUDED = frozenset({"bluesky", "flickr"})


def wants_shot_info(platform: str) -> bool:
    return platform not in SHOT_INFO_EXCLUDED


def description_for(platform: str, post) -> str:
    """The description as `platform` should receive it — the single place that decides
    whether the shot-info line is included. Every caller goes through here so the
    policy can't drift between the worker, the field passthroughs and the IG panel."""
    if not wants_shot_info(platform):
        return (post.description or "").strip()
    return description_with_shot_info(post)


def description_with_shot_info(post) -> str:
    """post.description, plus the shot-info line when the post opts in.

    Called at every point where the description is handed to a platform, so the block
    lands in the same place — after the caption text, ahead of the hashtag block —
    whichever destination it's bound for.
    """
    description = (post.description or "").strip()
    if not getattr(post, "include_exif", 0):
        return description
    shot = format_shot_info(post)
    if not shot:
        return description
    return f"{description}\n\n{shot}" if description else shot


# --- caption variety -----------------------------------------------------------------
#
# Every Instagram caption used to leave in one shape: description, camera line,
# signature, mentions, hashtags, each a paragraph, always in that order. Read one and it
# is a caption; scroll a profile and it is a form letter. Nothing here changes what a
# caption SAYS — the same blocks, the same words — only the order the footer blocks
# arrive in and how the camera line is punctuated.

# Order of the blocks between the description (always first: it is the only part shown
# before "more") and the hashtags (always last). The first is the original layout.
FOOTER_ORDERS = (
    ("shot", "signature", "mentions"),
    ("shot", "mentions", "signature"),
    ("mentions", "signature", "shot"),
    ("signature", "mentions", "shot"),
)


def variety_pick(seed: str, salt: str, count: int) -> int:
    """A stable choice in range(count) for this seed.

    Deliberately not random(): the caption is rebuilt on every retry, and the Instagram
    container checkpoint fingerprints it — a caption that reshuffled between attempts
    would look like an edit and throw away an uploaded container. Not hash() either,
    which is salted per process, so the worker and the backend would disagree. Keyed on
    the post id, a post has one layout for life and a different one from its neighbours.
    """
    if count <= 1:
        return 0
    digest = hashlib.sha256(f"{salt}:{seed}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % count


def footer_layout(seed: str) -> tuple[tuple[str, ...], str]:
    """(block order, shot-info style) for the post with this id."""
    return (
        FOOTER_ORDERS[variety_pick(seed, "footer-order", len(FOOTER_ORDERS))],
        SHOT_INFO_STYLES[variety_pick(seed, "shot-style", len(SHOT_INFO_STYLES))],
    )


# --- template wordings ---------------------------------------------------------------

_VARIANT_SEPARATOR = re.compile(r"^[ \t]*-{3,}[ \t]*$", re.MULTILINE)


def split_variants(template: str | None) -> list[str]:
    """A description template may hold several wordings, separated by a line of three
    or more dashes. One wording — the common case, and every template written before
    this existed — comes back as a single-item list."""
    return [part.strip() for part in _VARIANT_SEPARATOR.split(template or "") if part.strip()]
