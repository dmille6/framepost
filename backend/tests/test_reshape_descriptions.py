"""The one-off that re-words queued descriptions stamped from a single template sentence.

It rewrites text that is already scheduled to publish, so what matters is what it
refuses to do: lose a fact, or touch a caption that isn't the template sentence.
"""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

from services import caption_text

_BACKEND = Path(__file__).resolve().parents[1]


def _load(name: str, relative: str):
    spec = spec_from_file_location(name, _BACKEND / relative)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


reshape = _load("reshape_descriptions", "tools/reshape_descriptions.py")
WORDINGS = caption_text.split_variants(
    _load("performance_wordings", "alembic/versions/0042_performance_wordings.py").WORDINGS)

SENTENCE = 'Miss Nyxon - @missnyxon on stage during "Teaser 2026 - Sensualite" at House Of Blues, New Orleans. Jan 2026.'
TITLE = 'Miss Nyxon - @missnyxon performing at "Teaser 2026 - Sensualite" at House Of Blues New Orleans / Jan 2026'


def test_the_template_sentence_comes_apart_into_its_five_fields():
    fields = reshape.parse(SENTENCE)
    assert {k: fields[k] for k in ("performer", "event", "venue", "city", "date")} == {
        "performer": "Miss Nyxon - @missnyxon", "event": "Teaser 2026 - Sensualite",
        "venue": "House Of Blues", "city": "New Orleans", "date": "Jan 2026",
    }
    # The verb varies across the queue; the facts around it don't.
    for verb in ("performing at", "during", "at", "on stage at", "performing during", "in"):
        assert reshape.parse(SENTENCE.replace("on stage during", verb))["venue"] == "House Of Blues"
    # A venue that itself contains a comma-free handle, and two credited performers.
    both = reshape.parse('Miss Angie Z @missangiez and Aria Delanoche @ariadelanoche on stage during '
                         '"Teaser Fest" at The Republic - @republicnola, New Orleans. Sep 2026.')
    assert both["performer"] == "Miss Angie Z @missangiez and Aria Delanoche @ariadelanoche"
    assert both["venue"] == "The Republic - @republicnola"


def test_hand_written_captions_are_not_the_template_sentence():
    for text in (
        "Valentina Jadore performing in High Society Burlesque - June 2026\nAllways Lounge, New Orleans, La",
        "New Orleans Teaser Festival 2026 applications for 2027 are open.\nComrad Crow @xocomradecrow",
        "Venardos Circus - @venardoscircus on stage in Huntsville, Alabama. Nov 2024.",
        "Juju - @jujuplayswithfire during Teaser Fest 2026",
        "Photo from “Freakshow New Orleans” The Republic NOLA / Aug 2026 @freakshownola @republicnola",
        "", None,
    ):
        assert reshape.parse(text) is None, text


def test_every_wording_keeps_every_fact_and_the_posts_own_quote_marks():
    fields = reshape.parse(SENTENCE)
    for wording in WORDINGS:
        text = reshape.render(wording, fields)
        for fact in ("Miss Nyxon - @missnyxon", '"Teaser 2026 - Sensualite"', "House Of Blues",
                     "New Orleans", "Jan 2026"):
            assert fact in text, (wording, fact)
        assert "{" not in text

    curly = reshape.parse(SENTENCE.replace('"Teaser 2026 - Sensualite"', "“Teaser 2026 - Sensualite”"))
    for wording in WORDINGS:
        text = reshape.render(wording, curly)
        assert "“Teaser 2026 - Sensualite”" in text and '"' not in text


def test_the_plan_spreads_wordings_and_leaves_everything_else_alone():
    names = ["Banbury Cross", "Queen Lolita", "Medianoche", "Cara Cheriee", "Portia Favro",
             "Eddie Lockwood", "Rosa Lee Bloom", "Raquel Reed", "Reina la Rouge",
             "Aria Delanoche", "Mercy Masala", "Simone Delmar"]
    rows = [{"id": f"p{i}", "title": TITLE.replace("Miss Nyxon - @missnyxon", name),
             "description": SENTENCE.replace("Miss Nyxon - @missnyxon", name)}
            for i, name in enumerate(names)]
    rows.insert(3, {"id": "hand", "title": "Mamie Dame",
                    "description": "Mamie Dame at Worship Burlesque - 2022\nHotel St Vincent, New Orleans, La"})

    changes, skipped = reshape.plan(rows, WORDINGS)
    assert [s["id"] for s in skipped] == ["hand"]
    new = {c["id"]: c["new"] for c in changes}
    final = [new.get(r["id"], r["description"]) for r in rows if r["id"] != "hand"]

    # Twelve posts, six wordings: each used exactly twice, never twice running.
    shapes = [text.replace(name, "X") for text, name in zip(final, names)]
    assert len(set(shapes)) == len(WORDINGS)
    assert all(shapes.count(shape) == 2 for shape in set(shapes))
    assert all(a != b for a, b in zip(shapes, shapes[1:]))
    # The title was dropped from these captions before and still is.
    for row in rows:
        if row["id"] != "hand":
            assert caption_text.title_is_redundant(row["title"], new.get(row["id"], row["description"]))
    # A dry run and the apply that follows it must agree.
    assert reshape.plan(rows, WORDINGS)[0] == changes


def test_a_wording_that_would_lose_a_fact_is_refused():
    rows = [{"id": "a", "title": TITLE, "description": SENTENCE}]
    changes, skipped = reshape.plan(rows, ['{performer} at {venue}. {date}.', '{performer}, {nonsense}'])
    assert changes == []
    assert skipped[0]["why"] in ("lost the event", "wording uses a field the sentence doesn't have")
