"""Tumblr: the NPF multipart body, tags as a field, rotating refresh tokens, connect,
and note counts in the engagement sync.

No network: tumblr._client is replaced with a recorder that answers by path.
"""
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from crypto import decrypt_token, encrypt_token
from models import EngagementSnapshot, PlatformCredential, Post, PostPlatform
from services import comments as comments_svc
from services import publish_errors, scheduler
from services.platforms import credentials, tumblr


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    from cryptography.fernet import Fernet
    from config import settings
    monkeypatch.setattr(settings, "token_encryption_key", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "tumblr_consumer_key", "ck")
    monkeypatch.setattr(settings, "tumblr_consumer_secret", "cs")


class _Resp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = json.dumps(self._payload)

    def json(self):
        return self._payload


class _Recorder:
    """httpx stand-in. `routes` maps a URL suffix to a response or a callable(kw)."""

    def __init__(self, routes):
        self.routes = routes
        self.calls: list[tuple[str, str, dict]] = []

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def _answer(self, method, url, kw):
        self.calls.append((method, url, kw))
        for suffix, resp in self.routes.items():
            if url.endswith(suffix):
                return resp(kw) if callable(resp) else resp
        raise AssertionError(f"unexpected {method} {url}")

    def get(self, url, **kw):
        return self._answer("GET", url, kw)

    def post(self, url, **kw):
        return self._answer("POST", url, kw)


def _cred(db, *, expires_in=timedelta(hours=1), refresh="r1", extra=None) -> PlatformCredential:
    c = PlatformCredential(
        id=uuid.uuid4().hex, platform="tumblr", account_name="stageblog",
        access_token=encrypt_token("a1"),
        refresh_token=encrypt_token(refresh) if refresh else None,
        token_expires=(datetime.now(timezone.utc) + expires_in).replace(tzinfo=None),
        extra_json=json.dumps(extra or {"blog": "stageblog", "post_state": "published"}),
    )
    db.add(c)
    db.commit()
    return c


def _jpeg(tmp_path, name="a.jpg"):
    p = tmp_path / name
    p.write_bytes(b"\xff\xd8jpegbytes")
    return p


# --- caption → body + tags -----------------------------------------------------------

def test_trailing_hashtag_paragraph_becomes_tags():
    body, tags = scheduler._split_hashtag_block("Title\n\nA line.\n\n#burlesque #neworleans")
    assert body == "Title\n\nA line."
    assert tags == ["burlesque", "neworleans"]


def test_caption_without_a_hashtag_paragraph_is_untouched():
    assert scheduler._split_hashtag_block("Title\n\nShot at #venue tonight") == (
        "Title\n\nShot at #venue tonight", [])
    assert scheduler._split_hashtag_block("#only #tags") == ("", ["only", "tags"])


def test_tags_are_cleaned_and_deduped():
    assert tumblr.clean_tags(["#Burlesque", "burlesque", "new, orleans", " "]) == [
        "Burlesque", "new  orleans"]


def test_npf_has_one_image_block_per_frame_then_text_paragraphs():
    content = tumblr.build_npf(
        [("image-0", "image/jpeg", "alt one"), ("image-1", "image/png", None)],
        "First para.\n\nSecond para.",
    )
    assert [b["type"] for b in content] == ["image", "image", "text", "text"]
    assert content[0]["media"] == [{"type": "image/jpeg", "identifier": "image-0"}]
    assert content[0]["alt_text"] == "alt one"
    assert "alt_text" not in content[1]
    assert content[3]["text"] == "Second para."


# --- posting -------------------------------------------------------------------------

def test_post_sends_json_part_plus_one_file_part_per_frame(db, monkeypatch, tmp_path):
    _cred(db)
    rec = _Recorder({"/blog/stageblog/posts": _Resp(201, {"response": {"id": "777"}})})
    monkeypatch.setattr(tumblr, "_client", rec)

    out = tumblr.post_photos(
        db, frames=[(_jpeg(tmp_path), "alt a"), (_jpeg(tmp_path, "b.jpg"), None)],
        text="Caption", tags=["#burlesque", "stage"], source_url="https://flic.kr/p/x",
    )

    assert out == {"remote_id": "777", "url": "https://www.tumblr.com/stageblog/777"}
    (_, _, kw), = rec.calls
    assert kw["headers"]["Authorization"] == "Bearer a1"
    parts = kw["files"]
    assert [name for name, _ in parts] == ["json", "image-0", "image-1"]
    body = json.loads(parts[0][1][1])
    assert body["state"] == "published"
    assert body["tags"] == "burlesque,stage"
    assert body["source_url"] == "https://flic.kr/p/x"
    assert [b["type"] for b in body["content"]] == ["image", "image", "text"]
    assert parts[1][1][1] == b"\xff\xd8jpegbytes"


def test_draft_preference_is_sent_as_state(db, monkeypatch, tmp_path):
    _cred(db, extra={"blog": "stageblog", "post_state": "draft"})
    rec = _Recorder({"/posts": _Resp(201, {"response": {"id": "1"}})})
    monkeypatch.setattr(tumblr, "_client", rec)
    tumblr.post_photos(db, frames=[(_jpeg(tmp_path), None)], text="")
    assert json.loads(rec.calls[0][2]["files"][0][1][1])["state"] == "draft"


def test_rejected_post_raises_with_tumblrs_reason(db, monkeypatch, tmp_path):
    _cred(db)
    rec = _Recorder({"/posts": _Resp(400, {
        "meta": {"status": 400, "msg": "Bad Request"},
        "errors": [{"code": 8004, "title": "Bad Request", "detail": "cannot upload more media"}],
    })})
    monkeypatch.setattr(tumblr, "_client", rec)
    with pytest.raises(tumblr.TumblrError) as e:
        tumblr.post_photos(db, frames=[(_jpeg(tmp_path), None)], text="x")
    assert e.value.permanent and "cannot upload" in str(e.value)
    assert publish_errors.classify("tumblr", e.value).category == publish_errors.FailureCategory.BAD_CONTENT


# --- tokens --------------------------------------------------------------------------

def test_expired_token_is_refreshed_and_the_rotated_refresh_token_is_kept(db, monkeypatch, tmp_path):
    cred = _cred(db, expires_in=timedelta(minutes=-1))
    rec = _Recorder({
        "/oauth2/token": _Resp(200, {"access_token": "a2", "refresh_token": "r2", "expires_in": 2520}),
        "/posts": _Resp(201, {"response": {"id": "9"}}),
    })
    monkeypatch.setattr(tumblr, "_client", rec)

    tumblr.post_photos(db, frames=[(_jpeg(tmp_path), None)], text="x")

    token_call, post_call = rec.calls
    assert token_call[2]["data"]["grant_type"] == "refresh_token"
    assert token_call[2]["data"]["refresh_token"] == "r1"
    assert post_call[2]["headers"]["Authorization"] == "Bearer a2"
    db.refresh(cred)
    assert decrypt_token(cred.refresh_token) == "r2"
    assert cred.token_expires > datetime.now(timezone.utc).replace(tzinfo=None)


def test_refused_refresh_reads_as_reconnect(db, monkeypatch, tmp_path):
    _cred(db, expires_in=timedelta(minutes=-1))
    rec = _Recorder({"/oauth2/token": _Resp(401, {"meta": {"msg": "Unauthorized"}})})
    monkeypatch.setattr(tumblr, "_client", rec)
    with pytest.raises(tumblr.TumblrError) as e:
        tumblr.post_photos(db, frames=[(_jpeg(tmp_path), None)], text="x")
    assert publish_errors.classify("tumblr", e.value).category == publish_errors.FailureCategory.REAUTH


# --- connect -------------------------------------------------------------------------

_USER = {"response": {"user": {"name": "darrell", "blogs": [
    {"name": "side", "url": "https://side.tumblr.com/", "title": "Side", "primary": False},
    {"name": "stageblog", "url": "https://stageblog.tumblr.com/", "title": "Stage", "primary": True},
]}}}


def test_connect_stores_tokens_and_defaults_to_the_primary_blog(db, monkeypatch):
    url, state = tumblr.begin_connect(db, redirect_uri="http://10.0.0.82/api/platforms/tumblr/callback")
    assert "scope=basic+write+offline_access" in url and "client_id=ck" in url
    rec = _Recorder({
        "/oauth2/token": _Resp(200, {"access_token": "a1", "refresh_token": "r1", "expires_in": 2520}),
        "/user/info": _Resp(200, _USER),
    })
    monkeypatch.setattr(tumblr, "_client", rec)

    row = tumblr.complete_connect(db, code="c", state=state)

    assert rec.calls[0][2]["data"]["redirect_uri"].endswith("/api/platforms/tumblr/callback")
    assert row.account_name == "stageblog" and credentials.is_connected(row)
    status = tumblr.current_status(db)
    assert status["blog"] == "stageblog" and status["post_state"] == "published"
    assert status["pending"] is False


def test_connect_rejects_a_state_it_did_not_issue(db):
    tumblr.begin_connect(db, redirect_uri="http://x/cb")
    with pytest.raises(tumblr.TumblrError):
        tumblr.complete_connect(db, code="c", state="forged")


def test_reconnect_keeps_the_chosen_blog_and_the_row(db, monkeypatch):
    cred = _cred(db, extra={"blog": "side", "post_state": "draft"})
    _, state = tumblr.begin_connect(db, redirect_uri="http://x/cb")
    monkeypatch.setattr(tumblr, "_client", _Recorder({
        "/oauth2/token": _Resp(200, {"access_token": "a9", "refresh_token": "r9", "expires_in": 60}),
        "/user/info": _Resp(200, _USER),
    }))
    row = tumblr.complete_connect(db, code="c", state=state)
    assert row.id == cred.id
    assert tumblr.current_status(db)["blog"] == "side"
    assert tumblr.current_status(db)["post_state"] == "draft"


# --- engagement ----------------------------------------------------------------------

def test_sync_records_notes_split_into_likes_reblogs_replies(db, monkeypatch):
    cred = _cred(db)
    posted = (datetime.now(timezone.utc) - timedelta(days=2)).replace(tzinfo=None)
    post = Post(id=uuid.uuid4().hex, status="posted", posted_at=posted)
    db.add(post)
    db.add(PostPlatform(post_id=post.id, platform_id=cred.id, status="posted",
                        remote_id="777", posted_at=posted))
    db.commit()
    rec = _Recorder({"/blog/stageblog/posts": _Resp(200, {"response": {"posts": [{
        "note_count": 10,
        "notes": [{"type": "like"}, {"type": "reblog"}, {"type": "reblog"}, {"type": "reply"}],
    }]}})})
    monkeypatch.setattr(tumblr, "_client", rec)

    out = comments_svc.sync_all(db)

    assert out["tumblr"] == {"sampled": 1, "errors": 0}
    assert rec.calls[0][2]["params"] == {"id": "777", "notes_info": "true"}
    (s,) = db.query(EngagementSnapshot).filter_by(platform="tumblr").all()
    assert (s.likes, s.reposts, s.comments_count) == (7, 2, 1)


# --- handles and source link ---------------------------------------------------------

def test_handles_become_instagram_links_with_code_point_ranges():
    text = 'α @dallas.m_x at @joytheater, New Orleans. "@nutcracker".'
    links = tumblr.instagram_links(text)
    assert [text[l["start"]:l["end"]] for l in links] == ["@dallas.m_x", "@joytheater", "@nutcracker"]
    assert links[0]["url"] == "https://www.instagram.com/dallas.m_x/"
    assert all(l["type"] == "link" for l in links)


def test_email_addresses_and_bare_ats_are_not_handles():
    assert tumblr.instagram_links("write to me@example.com or @ the bar") == []


def test_text_block_only_carries_formatting_when_there_is_a_handle():
    assert "formatting" not in tumblr.text_block("Sony α7R IV · 58mm")
    assert tumblr.build_npf([], "@sig")[0]["formatting"][0]["url"].endswith("/sig/")


def test_owner_only_flickr_links_are_rewritten_to_the_public_form(db, monkeypatch):
    from services.platforms import flickr
    db.add(PlatformCredential(id=uuid.uuid4().hex, platform="flickr",
                              access_token=encrypt_token("t"), extra_json=None))
    db.commit()
    import xml.etree.ElementTree as ET
    calls = []

    def fake_rest(db_, method, **kw):
        calls.append(method)
        return ET.fromstring('<rsp stat="ok"><user id="123@N02"/></rsp>')

    monkeypatch.setattr(flickr, "rest_call", fake_rest)
    me = "https://www.flickr.com/photos/me/555/"
    assert flickr.public_url(db, me) == "https://www.flickr.com/photos/123@N02/555/"
    assert flickr.public_url(db, me) == "https://www.flickr.com/photos/123@N02/555/"
    assert calls == ["flickr.test.login"], "the nsid is asked for once, then cached"
    assert flickr.public_url(db, None) is None
    assert flickr.photo_url("9", flickr.account_nsid(db)) == "https://www.flickr.com/photos/123@N02/9/"


def test_a_flickr_that_cannot_be_asked_leaves_the_link_alone(db, monkeypatch):
    from services.platforms import flickr
    monkeypatch.setattr(flickr, "rest_call", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    assert flickr.public_url(db, "https://www.flickr.com/photos/me/5/") == "https://www.flickr.com/photos/me/5/"


# --- analytics -----------------------------------------------------------------------

def test_tumblr_is_a_carousel_platform_so_members_are_not_posted_one_by_one():
    from services import carousel
    assert "tumblr" in carousel.CAROUSEL_PLATFORMS


def test_follower_count_is_recorded_once_per_day(db, monkeypatch):
    from models import AccountStat
    _cred(db)
    user = {"response": {"user": {"name": "d", "blogs": [
        {"name": "stageblog", "url": "u", "primary": True, "followers": 12}]}}}
    monkeypatch.setattr(tumblr, "_client", _Recorder({"/user/info": _Resp(200, user)}))
    assert comments_svc.sync_tumblr_account_stats(db) == {"followers": 12}
    user["response"]["user"]["blogs"][0]["followers"] = 15
    comments_svc.sync_tumblr_account_stats(db)
    (row,) = db.query(AccountStat).filter_by(platform="tumblr").all()
    assert row.followers == 15


def test_tumblr_samples_score_reblogs_and_report_a_median(db):
    from services import analytics_core as ac
    cred = _cred(db)
    posted = (datetime.now(timezone.utc) - timedelta(days=2)).replace(tzinfo=None)
    post = Post(id=uuid.uuid4().hex, status="posted", posted_at=posted)
    db.add(post)
    db.add(PostPlatform(post_id=post.id, platform_id=cred.id, status="posted",
                        remote_id="1", posted_at=posted))
    db.add(EngagementSnapshot(post_id=post.id, platform="tumblr", sampled_at=datetime.now(timezone.utc).replace(tzinfo=None),
                              views=0, likes=4, comments_count=1, reposts=2))
    db.commit()
    (s,) = ac.collect_samples(db, platform="tumblr")
    assert s.quality == 4 + 2 * 3 + 1 * 3
    assert ac.summarize([s])["median_reposts"] == 2


def test_short_lived_token_does_not_raise_a_health_warning(db):
    """Tumblr's access token lasts under an hour and renews on use, so an expired or
    nearly expired one is normal and must not show the "System degraded" banner."""
    from services import health

    _cred(db, expires_in=timedelta(minutes=-30))
    assert [w for w in health._platform_warnings(db) if w["platform"] == "tumblr"] == []


def test_token_with_no_refresh_token_still_warns(db):
    from services import health

    _cred(db, expires_in=timedelta(minutes=-30), refresh=None)
    warnings = [w for w in health._platform_warnings(db) if w["platform"] == "tumblr"]
    assert warnings and warnings[0]["severity"] == "error"


def test_instagram_line_closes_the_caption_and_links_whole():
    content = tumblr.build_npf(
        [("image-0", "image/jpeg", None)], "First paragraph.\n\nSecond.",
        instagram_url="https://www.instagram.com/p/ABC/", instagram_account="stagephoto",
    )
    last = content[-1]
    assert [b["type"] for b in content] == ["image", "text", "text", "text"]
    assert last["text"] == "Instagram: @stagephoto"
    assert last["formatting"] == [{"start": 0, "end": len(last["text"]), "type": "link",
                                   "url": "https://www.instagram.com/p/ABC/"}]


def test_no_instagram_line_without_a_link():
    content = tumblr.build_npf([("image-0", "image/jpeg", None)], "Only this.")
    assert [b["type"] for b in content] == ["image", "text"]
