"""Tumblr integration via API v2 (OAuth 2.0, Neue Post Format).

Auth flow (same shape as Pinterest):
  1. Connect → redirect to https://www.tumblr.com/oauth2/authorize with our consumer key,
     scopes `basic write offline_access`, our callback URL and a random state.
  2. Tumblr redirects back with ?code=...&state=...
  3. POST /v2/oauth2/token exchanges the code for access_token + refresh_token.
  4. GET /v2/user/info names the account and lists its blogs; the primary blog becomes
     the posting target unless one was already chosen.

Tumblr access tokens are short-lived (the docs' example is 42 minutes) and every refresh
ROTATES the refresh token, so the new one must be stored each time or the next refresh
fails.

Posting: POST /v2/blog/{blog}/posts as multipart/form-data — a `json` part holding the
NPF body, then one part per image whose form name is that image's `identifier`. One
image block per frame, so a carousel is a single Tumblr photoset. Tags are a separate
comma-separated field, not hashtags in the text.

What the API cannot do: set a community (mature-content) label. Nothing in Tumblr's
published API mentions one. `post_state` exists for that reason — set it to "draft" and
posts land in the blog's drafts, to be labelled and published by hand.
"""
from __future__ import annotations

import json
import logging
import mimetypes
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
from sqlalchemy.orm import Session

from config import settings
from crypto import decrypt_token, encrypt_token
from models import PlatformCredential
from services import http_client, redact
from services.platforms import credentials

log = logging.getLogger("framepost.tumblr")

PLATFORM = "tumblr"
KEY_VERSION = 1
AUTH_URL = "https://www.tumblr.com/oauth2/authorize"
API_BASE = "https://api.tumblr.com/v2"
SCOPES = "basic write offline_access"
REFRESH_LEEWAY = timedelta(minutes=5)
POST_STATES = ("published", "draft")
# Tumblr documents no per-post image cap for NPF; 30 is the long-standing editor limit.
MAX_IMAGES = 30
ALT_TEXT_MAX = 4096
_KEPT_ON_DISCONNECT = ("user_name", "blog", "blog_url", "post_state")


class TumblrError(Exception):
    def __init__(self, message: str, *, permanent: bool = False):
        # Masked at birth: this text is logged, stored as error_message and shown in
        # Settings, and it can quote a request or a platform's echo of one.
        super().__init__(redact.redact(message))
        self.permanent = permanent


def _require_app_keys() -> tuple[str, str]:
    if not settings.tumblr_consumer_key or not settings.tumblr_consumer_secret:
        raise TumblrError(
            "Tumblr app keys not configured. Set TUMBLR_CONSUMER_KEY and "
            "TUMBLR_CONSUMER_SECRET in .env (register at tumblr.com/oauth/apps).",
            permanent=True,
        )
    return settings.tumblr_consumer_key, settings.tumblr_consumer_secret


def _client() -> httpx.Client:
    return http_client.client(timeout=120.0)


def _extra(row: PlatformCredential) -> dict[str, Any]:
    try:
        return json.loads(row.extra_json or "{}")
    except ValueError:
        return {}


def _error_text(r) -> str:
    """Tumblr's error envelope, flattened: meta.msg plus any errors[].detail."""
    try:
        body = r.json()
        bits = [str((body.get("meta") or {}).get("msg") or "")]
        for e in body.get("errors") or []:
            bits.append(f"{e.get('code', '')} {e.get('title', '')} {e.get('detail', '')}".strip())
        text = " — ".join(b for b in bits if b)
        if text:
            return redact.clip(text, 300)
    except Exception:  # noqa: BLE001 — fall back to the raw body
        pass
    return redact.clip(r.text, 300)


# --- connect -------------------------------------------------------------------------

def begin_connect(db: Session, *, redirect_uri: str) -> tuple[str, str]:
    """Start the OAuth flow. The in-flight state sits beside any live connection."""
    key, _ = _require_app_keys()
    state = uuid.uuid4().hex
    cred = credentials.upsert(db, PLATFORM)
    if not cred.access_token:
        cred.key_version = KEY_VERSION
    credentials.set_pending_oauth(cred, {"redirect_uri": redirect_uri, "state": state})
    db.commit()
    qs = urlencode({
        "response_type": "code",
        "client_id": key,
        "redirect_uri": redirect_uri,
        "scope": SCOPES,
        "state": state,
    })
    return f"{AUTH_URL}?{qs}", state


def _store_tokens(row: PlatformCredential, body: dict[str, Any]) -> str:
    access_token = body["access_token"]
    redact.remember(access_token)
    redact.remember(body.get("refresh_token"))
    row.access_token = encrypt_token(access_token)
    if body.get("refresh_token"):
        row.refresh_token = encrypt_token(body["refresh_token"])
    if body.get("expires_in"):
        row.token_expires = (
            datetime.now(timezone.utc) + timedelta(seconds=int(body["expires_in"]))
        ).replace(tzinfo=None)
    return access_token


def _blogs_from(user: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "name": b.get("name") or "",
            "title": b.get("title") or "",
            "url": b.get("url") or "",
            "primary": bool(b.get("primary")),
            "followers": b.get("followers"),
        }
        for b in user.get("blogs") or []
        if b.get("name")
    ]


def _fetch_user(access_token: str) -> dict[str, Any]:
    with _client() as c:
        r = c.get(f"{API_BASE}/user/info", headers={"Authorization": f"Bearer {access_token}"})
    if r.status_code >= 400:
        raise TumblrError(
            f"Tumblr user info failed (HTTP {r.status_code}): {_error_text(r)}",
            permanent=(r.status_code in (401, 403)),
        )
    return (r.json().get("response") or {}).get("user") or {}


def complete_connect(db: Session, *, code: str, state: str) -> PlatformCredential:
    redact.remember(code)
    row = credentials.get(db, PLATFORM)
    pending = credentials.pending_oauth(row)
    if not pending:
        raise TumblrError("No pending Tumblr connection — start over from Settings.", permanent=True)
    if pending.get("state") != state:
        raise TumblrError("OAuth state mismatch — possible CSRF, please retry.", permanent=True)
    key, secret = _require_app_keys()
    previous = _extra(row)

    with _client() as c:
        r = c.post(
            f"{API_BASE}/oauth2/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": key,
                "client_secret": secret,
                "redirect_uri": pending["redirect_uri"],
            },
        )
    if r.status_code >= 400:
        raise TumblrError(
            f"Token exchange failed (HTTP {r.status_code}): {_error_text(r)}",
            permanent=(r.status_code in (400, 401, 403)),
        )
    body = r.json()
    access_token = body["access_token"]
    redact.remember(access_token)
    redact.remember(body.get("refresh_token"))

    user = _fetch_user(access_token)
    blogs = _blogs_from(user)
    if not blogs:
        raise TumblrError("This Tumblr account has no blog to post to.", permanent=True)
    name = user.get("name") or ""

    # Keep a previously chosen blog if this account still has it; else the primary.
    by_name = {b["name"]: b for b in blogs}
    chosen = by_name.get(previous.get("blog") or "") or next(
        (b for b in blogs if b["primary"]), blogs[0]
    )

    _store_tokens(row, body)
    row.key_version = KEY_VERSION
    credentials.mark_connected(row, account_name=chosen["name"])
    row.last_success_at = datetime.now(timezone.utc)
    state_pref = previous.get("post_state")
    row.extra_json = json.dumps({
        "user_name": name,
        "blog": chosen["name"],
        "blog_url": chosen["url"],
        "post_state": state_pref if state_pref in POST_STATES else "published",
    })
    db.commit()
    db.refresh(row)
    log.info("tumblr connected: user=%s blog=%s", name, chosen["name"])
    return row


def disconnect(db: Session) -> bool:
    return credentials.disconnect(db, PLATFORM, keep_extra=_KEPT_ON_DISCONNECT)


def current_status(db: Session) -> dict[str, Any]:
    row = credentials.get(db, PLATFORM)
    configured = bool(settings.tumblr_consumer_key and settings.tumblr_consumer_secret)
    if not row:
        return {"connected": False, "account": None, "configured": configured}
    extra = _extra(row)
    return {
        "connected": bool(row.access_token),
        "configured": configured,
        "pending": credentials.pending_oauth(row) is not None,
        "account": row.account_name,
        "user_name": extra.get("user_name"),
        "blog": extra.get("blog"),
        "blog_url": extra.get("blog_url"),
        "post_state": extra.get("post_state") or "published",
        "connected_at": row.connected_at.isoformat() if row.connected_at else None,
        "last_success_at": row.last_success_at.isoformat() if row.last_success_at else None,
        "last_error": row.last_error,
        "default_target": bool(row.default_target),
    }


# --- tokens --------------------------------------------------------------------------

def _load_credential(db: Session) -> PlatformCredential:
    row = credentials.get(db, PLATFORM)
    if not row or not row.access_token:
        raise TumblrError("Tumblr is not connected.", permanent=True)
    return row


def _refresh_if_needed(db: Session, row: PlatformCredential) -> str:
    """A valid access token, refreshed in place when expired or about to be."""
    if row.token_expires:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        if (row.token_expires - now) > REFRESH_LEEWAY:
            return decrypt_token(row.access_token)
    if not row.refresh_token:
        raise TumblrError(
            "Tumblr access token has expired and no refresh token is available — "
            "reconnect from Settings.",
            permanent=True,
        )
    key, secret = _require_app_keys()
    with _client() as c:
        r = c.post(
            f"{API_BASE}/oauth2/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": decrypt_token(row.refresh_token),
                "client_id": key,
                "client_secret": secret,
            },
        )
    if r.status_code >= 400:
        raise TumblrError(
            f"Tumblr token refresh failed (HTTP {r.status_code}): {_error_text(r)}",
            permanent=(r.status_code in (400, 401, 403)),
        )
    access_token = _store_tokens(row, r.json())
    row.auth_status, row.auth_error, row.auth_flagged_at = "ok", None, None
    # Committed at once: the old refresh token is dead the moment Tumblr answers, so
    # losing the new one to a later rollback would strand the connection.
    db.commit()
    log.info("tumblr token refreshed (blog=%s)", row.account_name)
    return access_token


# --- blog + preferences --------------------------------------------------------------

def list_blogs(db: Session) -> list[dict[str, Any]]:
    row = _load_credential(db)
    return _blogs_from(_fetch_user(_refresh_if_needed(db, row)))


def set_blog(db: Session, *, blog: str) -> None:
    row = _load_credential(db)
    match = next((b for b in list_blogs(db) if b["name"] == blog), None)
    if not match:
        raise TumblrError(f"'{blog}' is not one of this account's blogs.", permanent=True)
    extra = _extra(row)
    extra["blog"], extra["blog_url"] = match["name"], match["url"]
    row.extra_json = json.dumps(extra)
    row.account_name = match["name"]
    db.commit()
    log.info("tumblr blog set: %s", blog)


def set_post_state(db: Session, *, post_state: str) -> None:
    if post_state not in POST_STATES:
        raise TumblrError(f"post_state must be one of {', '.join(POST_STATES)}.", permanent=True)
    row = _load_credential(db)
    extra = _extra(row)
    extra["post_state"] = post_state
    row.extra_json = json.dumps(extra)
    db.commit()


def _blog(row: PlatformCredential) -> str:
    blog = _extra(row).get("blog") or row.account_name
    if not blog:
        raise TumblrError("No Tumblr blog selected — pick one in Settings → Platforms.", permanent=True)
    return blog


# --- posting -------------------------------------------------------------------------

def clean_tags(tags: list[str]) -> list[str]:
    """Tumblr tags: no leading '#', no commas (the field is comma-separated), de-duped."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in tags:
        t = raw.strip().lstrip("#").replace(",", " ").strip()
        if t and t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out


# An @handle in a FramePost caption is an Instagram handle. On Tumblr the same text
# is either dead or, worse, resolves to whichever Tumblr blog happens to own that name.
_HANDLE = re.compile(r"(?<![\w@.])@([A-Za-z0-9_](?:[A-Za-z0-9_.]*[A-Za-z0-9_])?)")


def instagram_links(text: str) -> list[dict[str, Any]]:
    """NPF link ranges pointing each @handle at its Instagram profile.

    NPF counts ranges in Unicode code points, which is how Python indexes str.
    """
    return [
        {"start": m.start(), "end": m.end(), "type": "link",
         "url": f"https://www.instagram.com/{m.group(1)}/"}
        for m in _HANDLE.finditer(text)
    ]


def text_block(text: str) -> dict[str, Any]:
    block: dict[str, Any] = {"type": "text", "text": text}
    links = instagram_links(text)
    if links:
        block["formatting"] = links
    return block


def instagram_block(url: str, account: str | None = None) -> dict[str, Any]:
    """A closing "Instagram: @account" line, the whole of it linked to `url`. Tumblr
    shows one source link per post and that is the Flickr page, so the Instagram copy
    gets its own line at the end of the caption, directly above the source."""
    text = f"Instagram: @{account}" if account else "Instagram"
    return {
        "type": "text",
        "text": text,
        "formatting": [{"start": 0, "end": len(text), "type": "link", "url": url}],
    }


def build_npf(
    frames: list[tuple[str, str, str | None]],
    text: str,
    *,
    instagram_url: str | None = None,
    instagram_account: str | None = None,
) -> list[dict[str, Any]]:
    """NPF content blocks: one image block per (identifier, mime, alt) frame, then the
    caption as one text block per paragraph, then the Instagram line when there is one."""
    content: list[dict[str, Any]] = []
    for identifier, mime, alt in frames:
        block: dict[str, Any] = {
            "type": "image",
            "media": [{"type": mime, "identifier": identifier}],
        }
        if alt:
            block["alt_text"] = alt[:ALT_TEXT_MAX]
        content.append(block)
    for para in (p.strip() for p in (text or "").split("\n\n")):
        if para:
            content.append(text_block(para[:4096]))
    if instagram_url:
        content.append(instagram_block(instagram_url, instagram_account))
    return content


def post_photos(
    db: Session,
    *,
    frames: list[tuple[Path, str | None]],
    text: str,
    tags: list[str] | None = None,
    source_url: str | None = None,
    instagram_url: str | None = None,
    instagram_account: str | None = None,
) -> dict[str, str]:
    """Create one Tumblr post holding every frame. Returns {remote_id, url}."""
    if not frames:
        raise TumblrError("nothing to post", permanent=True)
    if len(frames) > MAX_IMAGES:
        log.warning("tumblr: %d frames, posting the first %d", len(frames), MAX_IMAGES)
        frames = frames[:MAX_IMAGES]

    row = _load_credential(db)
    blog = _blog(row)
    state = _extra(row).get("post_state") or "published"
    access_token = _refresh_if_needed(db, row)

    npf_frames: list[tuple[str, str, str | None]] = []
    files: list[tuple[str, tuple[Any, Any, str]]] = []
    for i, (src, alt) in enumerate(frames):
        mime = mimetypes.guess_type(src.name)[0] or "image/jpeg"
        identifier = f"image-{i}"
        npf_frames.append((identifier, mime, alt))
        files.append((identifier, (src.name, src.read_bytes(), mime)))

    body: dict[str, Any] = {
        "content": build_npf(npf_frames, text, instagram_url=instagram_url,
                             instagram_account=instagram_account),
        "state": state,
    }
    tag_list = clean_tags(tags or [])
    if tag_list:
        body["tags"] = ",".join(tag_list)
    if source_url:
        body["source_url"] = source_url

    parts = [("json", (None, json.dumps(body), "application/json"))] + files
    with _client() as c:
        r = c.post(
            f"{API_BASE}/blog/{blog}/posts",
            headers={"Authorization": f"Bearer {access_token}"},
            files=parts,
        )
    if r.status_code >= 400:
        raise TumblrError(
            f"tumblr post failed (HTTP {r.status_code}): {_error_text(r)}",
            permanent=(r.status_code in (400, 401, 403, 404, 413, 422)),
        )
    post_id = str(((r.json().get("response") or {}).get("id")) or "")
    if not post_id:
        raise TumblrError(f"tumblr post returned no id: {redact.clip(r.text, 200)}")
    return {"remote_id": post_id, "url": f"https://www.tumblr.com/{blog}/{post_id}"}


def fetch_followers(db: Session) -> int | None:
    """Follower count of the posting blog, from the account's own blog list."""
    row = _load_credential(db)
    blog = _blog(row)
    for b in _blogs_from(_fetch_user(_refresh_if_needed(db, row))):
        if b["name"] == blog and b["followers"] is not None:
            return int(b["followers"])
    return None


# --- engagement ----------------------------------------------------------------------

def fetch_notes(db: Session, post_id: str) -> dict[str, int] | None:
    """{notes, likes, reblogs, replies} for one post; None when Tumblr says it is gone.

    `notes` is Tumblr's own total. The split comes from the notes the post lookup
    returns alongside it (a recent slice, not the full list), so on a busy post the
    parts can add up to less than the total; the remainder is counted as likes, which
    is what most notes are.
    """
    row = _load_credential(db)
    blog = _blog(row)
    access_token = _refresh_if_needed(db, row)
    with _client() as c:
        r = c.get(
            f"{API_BASE}/blog/{blog}/posts",
            headers={"Authorization": f"Bearer {access_token}"},
            params={"id": post_id, "notes_info": "true"},
        )
    if r.status_code == 404:
        return None
    if r.status_code >= 400:
        raise TumblrError(f"tumblr post lookup failed (HTTP {r.status_code}): {_error_text(r)}")
    posts = (r.json().get("response") or {}).get("posts") or []
    if not posts:
        return None
    post = posts[0]
    total = int(post.get("note_count") or 0)
    kinds = [n.get("type") for n in post.get("notes") or []]
    reblogs = kinds.count("reblog")
    replies = kinds.count("reply")
    return {
        "notes": total,
        "reblogs": reblogs,
        "replies": replies,
        "likes": max(total - reblogs - replies, 0),
    }
