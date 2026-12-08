"""Flickr's own rating of an upload, as opposed to the one the upload asked for.

Flickr re-rates photos after the fact, and anything above safe is hidden from
logged-out visitors, so the rating is recorded on every engagement read and split out
in analytics.
"""
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

from models import EngagementSnapshot, Post, PostEvent
from services import analytics_core as ac
from services import comments as comments_svc


def _post(db, *, asked="safe", level=None, days_ago=3) -> Post:
    posted = (datetime.now(timezone.utc) - timedelta(days=days_ago)).replace(tzinfo=None)
    p = Post(id=uuid.uuid4().hex, status="posted", posted_at=posted, safety_level=asked,
             flickr_photo_id=uuid.uuid4().hex[:10], flickr_safety_level=level)
    db.add(p)
    db.commit()
    return p


def _photo(level) -> ET.Element:
    attr = "" if level is None else f' safety_level="{level}"'
    return ET.fromstring(f'<photo id="1" views="5"{attr}/>')


def _events(db, post):
    return db.query(PostEvent).filter_by(post_id=post.id, event_type="flickr_rerated").all()


def test_first_reading_that_matches_the_upload_is_recorded_quietly(db):
    p = _post(db)
    assert comments_svc.note_flickr_safety(db, p, _photo(0)) is False
    assert p.flickr_safety_level == 0 and p.flickr_safety_checked_at is not None
    assert _events(db, p) == []


def test_first_reading_above_what_was_asked_for_is_an_event(db):
    p = _post(db, asked="safe")
    assert comments_svc.note_flickr_safety(db, p, _photo(1)) is True
    db.commit()
    (e,) = _events(db, p)
    assert p.flickr_safety_level == 1
    assert '"from": "safe"' in str(e.details).replace("'", '"') or e.details["from"] == "safe"


def test_a_photo_uploaded_as_moderate_and_read_as_moderate_is_not_news(db):
    p = _post(db, asked="moderate")
    assert comments_svc.note_flickr_safety(db, p, _photo(1)) is False
    assert _events(db, p) == []


def test_only_a_change_since_the_last_reading_is_reported_again(db):
    p = _post(db, level=1)
    assert comments_svc.note_flickr_safety(db, p, _photo(1)) is False
    assert comments_svc.note_flickr_safety(db, p, _photo(0)) is True
    assert p.flickr_safety_level == 0


def test_a_response_without_a_rating_changes_nothing(db):
    p = _post(db, level=1)
    assert comments_svc.note_flickr_safety(db, p, _photo(None)) is False
    assert comments_svc.note_flickr_safety(db, p, None) is False
    assert p.flickr_safety_level == 1


def test_visibility_counts_every_upload_and_compares_groups(db):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for level, views in ((0, 80), (0, 60), (1, 30), (None, 10)):
        p = _post(db, level=level)
        db.add(EngagementSnapshot(post_id=p.id, platform="flickr", sampled_at=now,
                                  views=views, likes=1, comments_count=0, reposts=0))
    db.commit()
    out = ac.flickr_visibility(db)
    assert out["counts"] == {"safe": 2, "moderate": 1, "unknown": 1}
    by = {g["level"]: g for g in out["groups"]}
    assert by["safe"]["posts"] == 2 and by["safe"]["median_views"] == 70
    assert by["moderate"]["median_views"] == 30 and by["moderate"]["low_sample"] is True
    assert "unknown" not in by
