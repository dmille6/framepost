"""Tumblr tags: spaced phrases, the useful 20 first, gear and dates dropped."""
from services import tumblr_tags as tt

IG_TAGS = ("2022 a7r4 a7riv betsy burlesque burlesquedancer burlesquefest burlesquelife "
           "burlesqueperformer burlesqueshow burlesqueshowgirl burlylife burlyq cabaret "
           "cabaretdancer dancer darrellmillerphotography livemusic louisiana neworleans "
           "nola nolaburlesque oej oneeyedjacks performers show showgirl showgirls smoke").split()


def _build(tags=IG_TAGS, **kw):
    kw.setdefault("performers", ["Betsey Propane"])
    kw.setdefault("show", "Smoke Show")
    kw.setdefault("venue", "One Eyed Jacks")
    kw.setdefault("city", "New Orleans")
    kw.setdefault("brand", "Darrell Miller Photography")
    return tt.build(tags, **kw)


def test_squashed_tags_become_phrases():
    assert tt.convert("stagelighting") == "stage lighting"
    assert tt.convert("#NolaBurlesque") == "new orleans burlesque"
    assert tt.convert("houseofblues") == "house of blues"
    assert tt.convert("showgirl") == "showgirl"            # already one word


def test_an_unknown_word_is_left_whole_not_chopped():
    assert tt.convert("pinkydeville") == "pinkydeville"
    assert tt.convert("theater") == "theater"


def test_gear_dates_and_export_leftovers_are_dropped():
    for junk in ("2026", "a7r4", "a7riv", "sony", "sonyalpha", "shootalpha", "sony70200",
                 "jan", "october", "exported", "postframe"):
        assert tt.convert(junk) is None, junk


def test_instagram_handles_are_dropped_from_tags():
    assert tt.convert("bebe.bardeaux") is None
    assert tt.convert("raven_rose_burlesque_") is None


def test_never_more_than_twenty_and_no_duplicates():
    out = _build()
    assert len(out) == tt.MAX_TAGS
    assert len({t.replace(" ", "") for t in out}) == len(out)


def test_performer_and_scene_lead_and_the_brand_closes():
    out = _build()
    assert out[0] == "betsey propane"
    assert out.index("burlesque") < out.index("new orleans burlesque") < out.index("smoke show")
    assert "burlesque photography" in out
    assert out[-2:] == ["darrell miller photography", tt.COMMUNITY_TAG]
    assert "darrellmillerphotography" not in out           # the squashed copy is gone


def test_venue_from_the_field_and_from_the_tags_counts_once():
    out = _build(tags=["burlesque", "oneeyedjacks", "joytheater"], venue="Joy Theater")
    assert out.count("joy theater") == 1


def test_a_post_with_no_burlesque_gets_the_stage_tag_not_the_burlesque_ones():
    out = _build(tags=["circus", "aerialist", "2025"], performers=[], show=None,
                 venue=None, city=None)
    assert out[:3] == ["circus", "aerialist", "stage photography"]
    assert "new orleans burlesque" not in out and "burlesque photography" not in out


def test_a_handle_used_as_a_performer_name_loses_its_at_sign():
    assert _build(performers=["@sailemfromhell"])[0] == "sailemfromhell"


def test_nothing_at_all_still_gives_valid_tags():
    assert tt.build([]) == ["stage photography", tt.COMMUNITY_TAG]
