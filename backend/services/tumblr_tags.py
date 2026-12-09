"""Tags the way Tumblr uses them.

FramePost's tags are written for Instagram: one squashed word each ("nolaburlesque",
"stagelighting"), thirty to a post, camera and year included. Tumblr is different in
three ways that matter for being found:

* tags are phrases with spaces ("new orleans burlesque"), and those are the ones people
  follow and browse;
* only the first 20 tags on a post are indexed for search, so order decides which count;
* nobody browses "2026" or "a7r4".

`build` turns a post's Instagram-style tags plus its structured fields (performers, show,
venue, city) into at most 20 Tumblr tags, most useful first.
"""
from __future__ import annotations

import re

MAX_TAGS = 20
MAX_PERFORMERS = 3

# Words the squashed tags are made of. A tag is split only when every character is
# covered by these, so an unknown word (a performer's handle, a venue nickname) is left
# exactly as it was rather than chopped into nonsense.
_WORDS = frozenset("""
    acrobat acrobatics act aerial aerialist alabama allways and art artist artistic arts
    audience background bar bayou belly black blue blues blur boa breathing burlesque
    burlyq burning cabaret center christmas circus civic club colorful concert
    contemporary contortionist corset costume crowd culture dance dancer dancers dark
    design devils diva dramatic dress drag duo eating entertainer entertainment events
    fabric fans feather female fest festival fire freakshow french glamour gown green
    hall halloween hell high hoop hotel house huntsville indoor joy las life light
    lighting lights live lounge louisiana low magazine makeup microphone motion music
    musician neon new night nightclub nightlife nola nutcracker of orleans peepshow
    performance performer performers performing photography pink poi portrait pose
    production purple quarter red republic ring sequined show showgirl showgirls
    sideshow silhouette silk silks singer smoke society spotlight st stage street
    swallowing sword tattoos teaser tent theater theatre theatrical tiger variety
    vaudeville vegas venue vincent vintage vivacious white woman worship
""".split())

# Spellings fixed before anything else, and squashed forms whose right reading is not a
# plain split.
_REWRITE = {
    "louisana": "louisiana",
    "neworleans": "new orleans",
    "nolaburlesque": "new orleans burlesque",
    "bellydance": "belly dance",
    "blackandwhite": "black and white",
    "frenchquarter": "french quarter",
    "fq": "french quarter",
    "burlylife": "burlesque life",
}

# Gear, dates and export leftovers: true of the photo, useless for discovery.
_GEAR = re.compile(r"^(sony.*|.*alpha.*|a7\w*|a1|a9\w*|fe\d+.*|\d+mm|laowa.*|gmaster|gm)$")
_DATE = re.compile(
    r"^(\d{4}|jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec|january|february|"
    r"march|april|june|july|august|september|october|november|december)$"
)
_JUNK = frozenset({"exported", "postframe", "framepost"})

# When a post carries these they lead, in this order: the scene first, then the act.
_LEAD = (
    "burlesque", "drag", "circus", "cabaret", "sideshow", "vaudeville", "showgirl",
    "aerialist", "fire performer", "burlesque dancer", "burlesque performer",
    "drag performer", "circus performer", "performance art", "live performance",
)

# The photography community's own tag on Tumblr; every post earns it.
COMMUNITY_TAG = "photographers on tumblr"


def split_words(tag: str) -> str:
    """"stagelighting" -> "stage lighting". Returns the tag unchanged when it is not
    made entirely of known words. Fewest words wins, so "showgirl" stays one word."""
    n = len(tag)
    best: list[list[str] | None] = [None] * (n + 1)
    best[0] = []
    for i in range(n):
        if best[i] is None:
            continue
        for j in range(i + 1, n + 1):
            if tag[i:j] in _WORDS:
                cand = best[i] + [tag[i:j]]
                if best[j] is None or len(cand) < len(best[j]):
                    best[j] = cand
    return " ".join(best[n]) if best[n] else tag


def convert(tag: str) -> str | None:
    """One Instagram-style tag as a Tumblr tag, or None when it should be dropped."""
    t = tag.strip().lstrip("#").lower().replace(",", " ").replace("/", " ")
    t = re.sub(r"\s+", " ", t).strip()
    if not t or t in _JUNK or _DATE.match(t) or _GEAR.match(t):
        return None
    if t in _REWRITE:
        return _REWRITE[t]
    if "." in t or "_" in t:
        return None          # an Instagram handle; the performer's name stands in for it
    if " " in t:
        return t
    return split_words(t)


def _name(raw: str | None) -> str | None:
    """A performer, show or venue name as a tag: no '@', no commas, lower case."""
    if not raw:
        return None
    t = re.sub(r"\s+", " ", raw.replace(",", " ").replace("#", " ")).strip().lstrip("@").lower()
    return t or None


def build(
    tags: list[str],
    *,
    performers: list[str] | None = None,
    show: str | None = None,
    venue: str | None = None,
    city: str | None = None,
    brand: str | None = None,
) -> list[str]:
    """At most MAX_TAGS Tumblr tags, most useful first:

    performers, then the scene ("burlesque", "new orleans burlesque", "burlesque
    photography"), then show / venue / city, then whatever else the post was tagged
    with, and the photographer's own tag and the community tag in the last two places.
    """
    converted = [c for c in (convert(t) for t in tags) if c]
    have = set(converted)
    city_tag = _name(city)
    in_new_orleans = city_tag == "new orleans" or bool(
        have & {"new orleans", "nola", "new orleans burlesque"})

    ordered: list[str] = []
    ordered += [n for n in (_name(p) for p in (performers or [])[:MAX_PERFORMERS]) if n]
    ordered += [t for t in _LEAD if t in have]
    if "burlesque" in have:
        if in_new_orleans:
            ordered.append("new orleans burlesque")
        ordered.append("burlesque photography")
    else:
        ordered.append("stage photography")
    ordered += [n for n in (_name(show), _name(venue), city_tag) if n]
    ordered += [t for t in ("nola",) if t in have]
    ordered += converted

    # Compared with the spaces out, so "joytheater" from the tags and "joy theater"
    # from the venue field, or the squashed brand tag and the spaced one, count once.
    def key(t: str) -> str:
        return t.replace(" ", "")

    tail = [t for t in (_name(brand), COMMUNITY_TAG) if t]
    out: list[str] = []
    seen: set[str] = {key(t) for t in tail}
    for t in ordered:
        if key(t) not in seen and len(out) < MAX_TAGS - len(tail):
            seen.add(key(t))
            out.append(t)
    return out + tail
