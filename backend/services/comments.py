"""Comment + engagement sync across Flickr, Bluesky, Pixelfed, Instagram and Pinterest.

For each platform we (a) pull the current comment thread and (b) snapshot the aggregate
engagement counts. Comments are deduped by (platform, remote_id) — re-syncing is idempotent;
existing rows are left untouched (their `seen_at` survives) and only genuinely new comments
get inserted with seen_at=NULL so the unread badge ticks up.

Engagement snapshots get appended each run; the historical series powers analytics.

Per-post failures are isolated — one platform's outage doesn't break the others.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from services import http_client, redact
from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from crypto import decrypt_token
from models import AccountStat, EngagementSnapshot, FlickrEngagement, PlatformCredential, Post, PostComment, PostLike, PostPlatform
from services.platforms import bluesky as bluesky_svc
from services.platforms import flickr
from services import events
from services.platforms import pinterest as pinterest_svc
from services.platforms import tumblr as tumblr_svc

log = logging.getLogger("framepost.comments")

DEFAULT_LOOKBACK_DAYS = 90


# -----------------------------------------------------------------------------
# Generic helpers
# -----------------------------------------------------------------------------

def _upsert_comment(
    db: Session,
    *,
    post_id: str,
    platform: str,
    remote_id: str,
    author_handle: str | None,
    author_display_name: str | None,
    author_url: str | None,
    body: str,
    posted_at: datetime | None,
) -> bool:
    """Insert if new, otherwise leave existing row alone (preserves seen_at).
    Returns True if a fresh row was created."""
    stmt = (
        sqlite_insert(PostComment)
        .values(
            post_id=post_id,
            platform=platform,
            remote_id=remote_id,
            author_handle=author_handle,
            author_display_name=author_display_name,
            author_url=author_url,
            body=body,
            posted_at=posted_at,
        )
        .on_conflict_do_nothing(index_elements=["platform", "remote_id"])
    )
    result = db.execute(stmt)
    return result.rowcount > 0


def _upsert_like(
    db: Session,
    *,
    post_id: str,
    platform: str,
    remote_id: str,
    actor_handle: str | None,
    actor_display_name: str | None,
    actor_url: str | None,
    liked_at: datetime | None,
) -> bool:
    stmt = (
        sqlite_insert(PostLike)
        .values(
            post_id=post_id,
            platform=platform,
            remote_id=remote_id,
            actor_handle=actor_handle,
            actor_display_name=actor_display_name,
            actor_url=actor_url,
            liked_at=liked_at,
        )
        .on_conflict_do_nothing(index_elements=["platform", "remote_id"])
    )
    result = db.execute(stmt)
    return result.rowcount > 0


def _snapshot(
    db: Session,
    *,
    post_id: str,
    platform: str,
    views: int = 0,
    likes: int = 0,
    comments_count: int = 0,
    reposts: int = 0,
    reel_id: str | None = None,
    **extra: int | None,
) -> None:
    """Append one sample. `extra` carries the richer per-platform metrics added in
    0016 (reach/saves/shares/profile_visits/follows); anything a platform doesn't
    report stays NULL so analytics can tell "not reported" from "reported zero"."""
    db.add(
        EngagementSnapshot(
            post_id=post_id,
            platform=platform,
            views=views,
            likes=likes,
            comments_count=comments_count,
            reposts=reposts,
            reel_id=reel_id,
            **{k: v for k, v in extra.items() if v is not None},
        )
    )


# -----------------------------------------------------------------------------
# Flickr — extends existing engagement.py functionality with comment fetching.
# Comments come from flickr.photos.comments.getList; engagement counts continue
# to be written to flickr_engagement (separate table, kept for analytics back-compat).
# -----------------------------------------------------------------------------

_FLICKR_LEVELS = {"safe": 0, "moderate": 1, "restricted": 2}
FLICKR_LEVEL_NAMES = {0: "safe", 1: "moderate", 2: "restricted"}


def note_flickr_safety(db: Session, post: Post, photo_el) -> bool:
    """Record the safety level Flickr holds for this photo, from a getInfo <photo>.

    Flickr re-rates uploads after the fact, and anything above safe is hidden from
    logged-out visitors. Returns True, and leaves a timeline event, when the level is
    news: it moved since the last reading, or the first reading already differs from
    what the upload asked for.
    """
    raw = photo_el.get("safety_level") if photo_el is not None else None
    if raw is None or not str(raw).isdigit():
        return False
    level = int(raw)
    previous = post.flickr_safety_level
    asked = _FLICKR_LEVELS.get(post.safety_level or "safe", 0)
    changed = level != previous if previous is not None else level != asked
    post.flickr_safety_level = level
    post.flickr_safety_checked_at = datetime.now(timezone.utc).replace(tzinfo=None)
    if changed:
        events.log_event(
            db, post_id=post.id, event_type="flickr_rerated", actor="worker",
            details={
                "from": FLICKR_LEVEL_NAMES.get(previous if previous is not None else asked),
                "to": FLICKR_LEVEL_NAMES.get(level, str(level)),
            },
        )
    return changed


def refresh_flickr_safety(db: Session) -> dict[str, int]:
    """Read Flickr's rating for every uploaded photo, not just the recent ones the
    engagement sync visits. One getInfo per photo; meant for a backfill or a manual
    re-check, not a schedule."""
    out = {"checked": 0, "changed": 0, "errors": 0}
    posts = db.execute(select(Post).where(Post.flickr_photo_id.is_not(None))).scalars().all()
    for p in posts:
        try:
            info = flickr.rest_call(db, "flickr.photos.getInfo", photo_id=p.flickr_photo_id)
            out["changed"] += note_flickr_safety(db, p, info.find("photo"))
            out["checked"] += 1
            db.commit()
        except Exception as e:  # noqa: BLE001
            db.rollback()
            log.warning("flickr safety check failed for %s: %s", p.id[:8], e)
            out["errors"] += 1
    return out


# Every per-post loop below commits at the end of each post. The like and comment
# upserts are executed straight away (they are INSERT ... ON CONFLICT statements, not
# pending ORM objects), so the first post with a fave opened a write transaction that
# then stayed open across every remaining HTTP call in the stage. For Flickr that is
# 100+ calls and well past the 30s busy_timeout, which is what killed the heartbeat and
# the disk sampler at 04:00 UTC each night. Committing per post holds the lock for
# milliseconds, and a post that fails rolls back only its own rows.

def _sync_flickr(db: Session, posts: list[Post]) -> dict[str, int]:
    summary = {"sampled": 0, "comments_new": 0, "likes_new": 0, "errors": 0}
    for p in posts:
        if not p.flickr_photo_id:
            continue
        try:
            # Engagement counts (also written to flickr_engagement for analytics back-compat).
            info = flickr.rest_call(db, "flickr.photos.getInfo", photo_id=p.flickr_photo_id)
            photo_el = info.find("photo")
            note_flickr_safety(db, p, photo_el)
            views = int(photo_el.get("views") or 0) if photo_el is not None else 0
            comments_count_el = photo_el.find("comments") if photo_el is not None else None
            comments_count = (
                int(comments_count_el.text or 0)
                if comments_count_el is not None and comments_count_el.text
                else 0
            )
            faves_root = flickr.rest_call(
                db, "flickr.photos.getFavorites", photo_id=p.flickr_photo_id
            )
            faves_photo = faves_root.find("photo")
            faves = int(faves_photo.get("total") or 0) if faves_photo is not None else 0

            db.add(
                FlickrEngagement(
                    post_id=p.id,
                    flickr_photo_id=p.flickr_photo_id,
                    views=views,
                    faves=faves,
                    comments=comments_count,
                )
            )
            _snapshot(
                db, post_id=p.id, platform="flickr",
                views=views, likes=faves, comments_count=comments_count,
            )

            # Per-user fave list — getFavorites returns <person> nodes when faves > 0.
            if faves > 0 and faves_photo is not None:
                for person in faves_photo.iter("person"):
                    nsid = person.get("nsid")
                    if not nsid:
                        continue
                    favedate = person.get("favedate")
                    liked_dt = (
                        datetime.fromtimestamp(int(favedate), tz=timezone.utc).replace(tzinfo=None)
                        if favedate else None
                    )
                    name = person.get("realname") or person.get("username") or nsid
                    if _upsert_like(
                        db,
                        post_id=p.id,
                        platform="flickr",
                        remote_id=f"{p.flickr_photo_id}:{nsid}",
                        actor_handle=person.get("username"),
                        actor_display_name=name,
                        actor_url=f"https://www.flickr.com/people/{nsid}/",
                        liked_at=liked_dt,
                    ):
                        summary["likes_new"] += 1

            # Comment text — only call this if there are comments to fetch (saves an API call).
            if comments_count > 0:
                comments_root = flickr.rest_call(
                    db, "flickr.photos.comments.getList", photo_id=p.flickr_photo_id
                )
                for c in comments_root.iter("comment"):
                    cid = c.get("id")
                    if not cid:
                        continue
                    posted = c.get("datecreate")
                    posted_dt = (
                        datetime.fromtimestamp(int(posted), tz=timezone.utc).replace(tzinfo=None)
                        if posted else None
                    )
                    if _upsert_comment(
                        db,
                        post_id=p.id,
                        platform="flickr",
                        remote_id=cid,
                        author_handle=c.get("authorname"),
                        author_display_name=c.get("realname") or c.get("authorname"),
                        author_url=c.get("permalink"),
                        body=(c.text or "").strip(),
                        posted_at=posted_dt,
                    ):
                        summary["comments_new"] += 1

            summary["sampled"] += 1
            db.commit()  # release the write lock before the next HTTP call
        except Exception as e:
            db.rollback()
            log.warning("flickr comment/engagement sync failed for %s: %s", p.id[:8], e)
            summary["errors"] += 1
    return summary


# -----------------------------------------------------------------------------
# Bluesky — uses the shared atproto session helpers from the bluesky platform module.
# Endpoint: app.bsky.feed.getPostThread returns the post + replies + counts.
# -----------------------------------------------------------------------------

def _sync_bluesky(db: Session, post_platforms: list[tuple[PostPlatform, PlatformCredential]]) -> dict[str, int]:
    summary = {"sampled": 0, "comments_new": 0, "likes_new": 0, "errors": 0}
    if not post_platforms:
        return summary

    try:
        row, session = bluesky_svc._load_session(db)
    except bluesky_svc.BlueskyError as e:
        log.warning("bluesky sync skipped: %s", e)
        summary["errors"] = len(post_platforms)
        return summary

    for pp, cred in post_platforms:
        if not pp.remote_id:
            continue
        try:
            r = bluesky_svc._post_with_retry(
                db, row, session, "GET",
                "/xrpc/app.bsky.feed.getPostThread",
                params={"uri": pp.remote_id, "depth": 4},
            )
            if r.status_code >= 400:
                raise RuntimeError(f"getPostThread HTTP {r.status_code}: {redact.clip(r.text, 200)}")
            body = r.json()
            thread = body.get("thread") or {}
            root_post = thread.get("post") or {}
            like_count = int(root_post.get("likeCount") or 0)
            reply_count = int(root_post.get("replyCount") or 0)
            repost_count = int(root_post.get("repostCount") or 0)

            _snapshot(
                db, post_id=pp.post_id, platform="bluesky",
                views=0, likes=like_count, comments_count=reply_count, reposts=repost_count,
            )

            # Walk the replies tree (atproto returns nested replies).
            for reply in _walk_bluesky_replies(thread.get("replies") or []):
                rpost = reply.get("post") or {}
                cid = rpost.get("uri")
                if not cid:
                    continue
                author = rpost.get("author") or {}
                handle = author.get("handle")
                record = rpost.get("record") or {}
                posted_at_str = record.get("createdAt")
                posted_dt = _parse_iso(posted_at_str)
                if _upsert_comment(
                    db,
                    post_id=pp.post_id,
                    platform="bluesky",
                    remote_id=cid,
                    author_handle=f"@{handle}" if handle else None,
                    author_display_name=author.get("displayName") or handle,
                    author_url=f"https://bsky.app/profile/{handle}" if handle else None,
                    body=(record.get("text") or "").strip(),
                    posted_at=posted_dt,
                ):
                    summary["comments_new"] += 1

            # Per-user like list. Paginate via cursor; cap to keep API usage reasonable.
            if like_count > 0:
                cursor = None
                fetched = 0
                MAX_LIKES = 200
                while fetched < MAX_LIKES:
                    params = {"uri": pp.remote_id, "limit": 100}
                    if cursor:
                        params["cursor"] = cursor
                    lr = bluesky_svc._post_with_retry(
                        db, row, session, "GET",
                        "/xrpc/app.bsky.feed.getLikes",
                        params=params,
                    )
                    if lr.status_code >= 400:
                        log.warning("getLikes HTTP %s for %s: %s",
                                    lr.status_code, pp.post_id[:8], redact.clip(lr.text, 200))
                        break
                    lbody = lr.json()
                    for like in (lbody.get("likes") or []):
                        actor = like.get("actor") or {}
                        actor_handle = actor.get("handle")
                        actor_did = actor.get("did")
                        if not actor_did:
                            continue
                        liked_dt = _parse_iso(like.get("indexedAt"))
                        if _upsert_like(
                            db,
                            post_id=pp.post_id,
                            platform="bluesky",
                            remote_id=f"{pp.remote_id}::{actor_did}",
                            actor_handle=f"@{actor_handle}" if actor_handle else None,
                            actor_display_name=actor.get("displayName") or actor_handle,
                            actor_url=f"https://bsky.app/profile/{actor_handle}" if actor_handle else None,
                            liked_at=liked_dt,
                        ):
                            summary["likes_new"] += 1
                        fetched += 1
                    cursor = lbody.get("cursor")
                    if not cursor:
                        break
            summary["sampled"] += 1
            db.commit()  # release the write lock before the next HTTP call
        except Exception as e:
            db.rollback()
            log.warning("bluesky sync failed for %s: %s", pp.post_id[:8], e)
            summary["errors"] += 1
    return summary


def _walk_bluesky_replies(replies: list[dict]) -> list[dict]:
    """atproto threads are nested; flatten so we can iterate every reply at any depth."""
    out: list[dict] = []
    for r in replies:
        out.append(r)
        if "replies" in r and r["replies"]:
            out.extend(_walk_bluesky_replies(r["replies"]))
    return out


# -----------------------------------------------------------------------------
# Pixelfed — Mastodon-compatible API. /api/v1/statuses/{id} returns counts;
# /api/v1/statuses/{id}/context returns ancestors + descendants (replies).
# -----------------------------------------------------------------------------

def _sync_pixelfed(db: Session, post_platforms: list[tuple[PostPlatform, PlatformCredential]]) -> dict[str, int]:
    summary = {"sampled": 0, "comments_new": 0, "likes_new": 0, "errors": 0}
    for pp, cred in post_platforms:
        if not pp.remote_id or not cred.access_token or not cred.instance_url:
            continue
        try:
            access = decrypt_token(cred.access_token)
            base = cred.instance_url.rstrip("/")
            headers = {"Authorization": f"Bearer {access}"}
            with http_client.client(timeout=30.0) as c:
                # Status object — has favourites_count, reblogs_count, replies_count.
                r1 = c.get(f"{base}/api/v1/statuses/{pp.remote_id}", headers=headers)
                if r1.status_code >= 400:
                    raise RuntimeError(f"status fetch HTTP {r1.status_code}: {redact.clip(r1.text, 200)}")
                status = r1.json()
                fav_count = int(status.get("favourites_count") or 0)
                rep_count = int(status.get("replies_count") or 0)
                _snapshot(
                    db, post_id=pp.post_id, platform="pixelfed",
                    views=0,
                    likes=fav_count,
                    comments_count=rep_count,
                    reposts=int(status.get("reblogs_count") or 0),
                )

                # Replies — only fetch if there are any.
                if rep_count > 0:
                    r2 = c.get(f"{base}/api/v1/statuses/{pp.remote_id}/context", headers=headers)
                    if r2.status_code >= 400:
                        raise RuntimeError(f"context HTTP {r2.status_code}: {redact.clip(r2.text, 200)}")
                    ctx = r2.json()
                    for desc in (ctx.get("descendants") or []):
                        cid = desc.get("id")
                        if not cid:
                            continue
                        account = desc.get("account") or {}
                        posted_dt = _parse_iso(desc.get("created_at"))
                        if _upsert_comment(
                            db,
                            post_id=pp.post_id,
                            platform="pixelfed",
                            remote_id=str(cid),
                            author_handle=f"@{account.get('acct')}" if account.get("acct") else None,
                            author_display_name=account.get("display_name") or account.get("username"),
                            author_url=account.get("url"),
                            body=_strip_html(desc.get("content") or ""),
                            posted_at=posted_dt,
                        ):
                            summary["comments_new"] += 1

                # Per-user fave list. Mastodon uses cursor-style pagination via Link headers,
                # but for our scale (a few faves per post) one page of 80 is plenty.
                if fav_count > 0:
                    r3 = c.get(
                        f"{base}/api/v1/statuses/{pp.remote_id}/favourited_by",
                        headers=headers,
                        params={"limit": 80},
                    )
                    if r3.status_code >= 400:
                        log.warning("favourited_by HTTP %s for %s: %s",
                                    r3.status_code, pp.post_id[:8], redact.clip(r3.text, 200))
                    else:
                        for actor in r3.json():
                            actor_id = actor.get("id")
                            if not actor_id:
                                continue
                            if _upsert_like(
                                db,
                                post_id=pp.post_id,
                                platform="pixelfed",
                                remote_id=f"{pp.remote_id}::{actor_id}",
                                actor_handle=f"@{actor.get('acct')}" if actor.get("acct") else None,
                                actor_display_name=actor.get("display_name") or actor.get("username"),
                                actor_url=actor.get("url"),
                                # Pixelfed's favourited_by doesn't include a per-fave timestamp;
                                # fetched_at serves as our best approximation.
                                liked_at=None,
                            ):
                                summary["likes_new"] += 1
            summary["sampled"] += 1
            db.commit()  # release the write lock before the next HTTP call
        except Exception as e:
            db.rollback()
            log.warning("pixelfed sync failed for %s: %s", pp.post_id[:8], e)
            summary["errors"] += 1
    return summary


# -----------------------------------------------------------------------------
# Instagram (Instagram API with Instagram Login — graph.instagram.com)
# -----------------------------------------------------------------------------

_IG_GRAPH = "https://graph.instagram.com/v23.0"
_IG_COMMENT_FIELDS = "id,text,timestamp,username,replies{id,text,timestamp,username}"


def _sync_instagram(db: Session, post_platforms: list[tuple[PostPlatform, PlatformCredential]]) -> dict[str, int]:
    """Engagement + comments for API-published IG posts.

    Per-user like lists aren't exposed (Meta privacy policy) — we get like_count only,
    so no _upsert_like here. Comments include one level of replies. The token rides in
    an Authorization header and paging uses the `after` cursor rather than Meta's
    paging.next URL — next embeds the access token in the query string, which httpx
    would then echo into the worker logs.

    Manually-marked IG posts (posted_to_instagram_at set, no post_platforms row) have
    no media id to query; the manual tracker remains their path.
    """
    summary = {"sampled": 0, "comments_new": 0, "errors": 0}
    for pp, cred in post_platforms:
        if not pp.remote_id or not cred.access_token:
            continue
        try:
            token = decrypt_token(cred.access_token)
            headers = {"Authorization": f"Bearer {token}"}
            with http_client.client(timeout=30.0) as c:
                r1 = c.get(
                    f"{_IG_GRAPH}/{pp.remote_id}",
                    headers=headers,
                    params={"fields": "like_count,comments_count"},
                )
                if r1.status_code >= 400:
                    if "does not exist" in r1.text:
                        # Post was deleted on Instagram itself — permanent, not an error.
                        # Keep the pp row (it records that we DID publish) but stop
                        # asking Meta about it every day.
                        log.info("instagram media %s gone (deleted on IG) — skipping %s",
                                 pp.remote_id, pp.post_id[:8])
                        continue
                    raise RuntimeError(f"media fetch HTTP {r1.status_code}: {redact.clip(r1.text, 200)}")
                media = r1.json()
                like_count = int(media.get("like_count") or 0)
                comments_count = int(media.get("comments_count") or 0)
                insights = _fetch_ig_media_insights(c, headers, pp.remote_id)
                _snapshot(
                    db, post_id=pp.post_id, platform="instagram",
                    likes=like_count, comments_count=comments_count,
                    views=insights.get("views") or 0,
                    reach=insights.get("reach"),
                    saves=insights.get("saved"),
                    shares=insights.get("shares"),
                    profile_visits=insights.get("profile_visits"),
                    follows=insights.get("follows"),
                )

                after: str | None = None
                for _page in range(5 if comments_count > 0 else 0):
                    params: dict[str, str] = {"fields": _IG_COMMENT_FIELDS, "limit": "50"}
                    if after:
                        params["after"] = after
                    r2 = c.get(
                        f"{_IG_GRAPH}/{pp.remote_id}/comments",
                        headers=headers, params=params,
                    )
                    if r2.status_code >= 400:
                        raise RuntimeError(f"comments HTTP {r2.status_code}: {redact.clip(r2.text, 200)}")
                    body = r2.json()
                    for com in body.get("data") or []:
                        replies = ((com.get("replies") or {}).get("data")) or []
                        for entry in [com, *replies]:
                            cid = entry.get("id")
                            if not cid:
                                continue
                            uname = entry.get("username")
                            if _upsert_comment(
                                db,
                                post_id=pp.post_id,
                                platform="instagram",
                                remote_id=str(cid),
                                author_handle=f"@{uname}" if uname else None,
                                author_display_name=uname,
                                author_url=f"https://www.instagram.com/{uname}/" if uname else None,
                                body=entry.get("text") or "",
                                posted_at=_parse_iso(entry.get("timestamp")),
                            ):
                                summary["comments_new"] += 1
                    paging = body.get("paging") or {}
                    after = (paging.get("cursors") or {}).get("after") if paging.get("next") else None
                    if not after:
                        break
            summary["sampled"] += 1
            db.commit()  # release the write lock before the next HTTP call
        except Exception as e:
            db.rollback()
            log.warning("instagram sync failed for %s: %s", pp.post_id[:8], e)
            summary["errors"] += 1
    return summary


# Per-media insight metrics. Meta rejects the whole request if ANY metric is invalid
# for that media type, so we ask for the safe set and drop to a minimal set on 400.
_IG_MEDIA_METRICS = "reach,saved,shares,total_interactions,views,profile_visits,follows"
_IG_MEDIA_METRICS_MIN = "reach,views"


def _fetch_ig_media_insights(client: httpx.Client, headers: dict, media_id: str) -> dict[str, int]:
    """{metric_name: value} for one media. Empty dict when insights are unavailable —
    insights are best-effort and must never break the counts sync."""
    for metrics in (_IG_MEDIA_METRICS, _IG_MEDIA_METRICS_MIN):
        try:
            r = client.get(
                f"{_IG_GRAPH}/{media_id}/insights", headers=headers, params={"metric": metrics}
            )
        except httpx.HTTPError as e:
            log.warning("instagram insights transport error for %s: %s", media_id, e)
            return {}
        if r.status_code == 200:
            out: dict[str, int] = {}
            for entry in r.json().get("data") or []:
                name = entry.get("name")
                values = entry.get("values") or [{}]
                val = values[0].get("value")
                if name is not None and isinstance(val, int):
                    out[name] = val
            return out
        if r.status_code != 400:
            log.warning("instagram insights HTTP %s for %s: %s",
                        r.status_code, media_id, redact.clip(r.text, 160))
            return {}
    return {}


def sync_instagram_account_stats(db: Session) -> dict[str, Any]:
    """Daily audience-level numbers: follower count + reach / profile views /
    accounts engaged / website clicks. One row per day, updated in place if re-run."""
    cred = db.execute(
        select(PlatformCredential).where(PlatformCredential.platform == "instagram")
    ).scalar_one_or_none()
    if not cred or not cred.access_token:
        return {"skipped": "not connected"}
    try:
        token = decrypt_token(cred.access_token)
        ig_user_id = json.loads(cred.extra_json or "{}").get("ig_user_id")
        if not ig_user_id:
            return {"skipped": "no ig_user_id"}
        headers = {"Authorization": f"Bearer {token}"}
        today = datetime.now(timezone.utc).date()
        row = db.execute(
            select(AccountStat).where(
                AccountStat.platform == "instagram", AccountStat.stat_date == today
            )
        ).scalar_one_or_none()
        if row is None:
            row = AccountStat(platform="instagram", stat_date=today)
            db.add(row)

        with http_client.client(timeout=30.0) as c:
            prof = c.get(
                f"{_IG_GRAPH}/{ig_user_id}", headers=headers,
                params={"fields": "followers_count,follows_count,media_count"},
            )
            if prof.status_code == 200:
                p = prof.json()
                row.followers = p.get("followers_count")
                row.follows = p.get("follows_count")
                row.media_count = p.get("media_count")

            ins = c.get(
                f"{_IG_GRAPH}/{ig_user_id}/insights", headers=headers,
                params={
                    "metric": "reach,profile_views,accounts_engaged,website_clicks",
                    "period": "day",
                    "metric_type": "total_value",
                },
            )
            if ins.status_code == 200:
                for entry in ins.json().get("data") or []:
                    name = entry.get("name")
                    val = (entry.get("total_value") or {}).get("value")
                    if val is None:
                        val = ((entry.get("values") or [{}])[0]).get("value")
                    if name and isinstance(val, int):
                        setattr(row, name, val)
        row.sampled_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.commit()
        return {
            "followers": row.followers, "reach": row.reach,
            "profile_views": row.profile_views, "accounts_engaged": row.accounts_engaged,
        }
    except Exception as e:  # noqa: BLE001 — audience stats are never worth failing a sync
        log.warning("instagram account stats failed: %s", e)
        db.rollback()
        return {"error": redact.clip(str(e), 160)}


def _parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        # Mastodon/atproto both emit ISO8601 with Z or offset.
        s = s.replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    except ValueError:
        return None


def _strip_html(s: str) -> str:
    """Mastodon API returns HTML <p>…</p> for content. Cheap strip — no need for a full parser
    since we already render this as plain text in the UI."""
    import re as _re
    s = _re.sub(r"<br\s*/?>", "\n", s)
    s = _re.sub(r"</p>\s*<p>", "\n\n", s)
    s = _re.sub(r"<[^>]+>", "", s)
    # Decode common HTML entities.
    s = s.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"').replace("&#39;", "'")
    return s.strip()


# -----------------------------------------------------------------------------
# Pinterest (API v5 pin analytics) — counts only; no comment text is pulled.
# -----------------------------------------------------------------------------

def _sync_pinterest(db: Session, post_platforms: list[tuple[PostPlatform, PlatformCredential]]) -> dict[str, int]:
    """One engagement snapshot per posted pin, from GET /v5/pins/{id}/analytics.

    Mapping onto the shared snapshot columns, chosen so every column keeps the meaning
    the other platforms give it:

        IMPRESSION      -> views           (times shown; Pinterest has no unique reach
                                            per pin, so reach stays NULL)
        SAVE            -> saves           (a repin -- the costly, spreading action)
        TOTAL_REACTIONS -> likes
        TOTAL_COMMENTS  -> comments_count
        PROFILE_VISIT   -> profile_visits
        USER_FOLLOW     -> follows

    PIN_CLICK and OUTBOUND_CLICK are fetched but have no column to land in -- there is
    no clicks field, and parking them in reposts or shares would corrupt the quality
    score those feed. They are counted in the returned summary so the log shows them.

    Every pin goes out under the one Pinterest credential, so the token is fetched
    (and refreshed) once, not per pin. A refresh failure fails this stage only;
    sync_all's per-stage commit keeps every other platform's readings.
    """
    summary = {"sampled": 0, "gone": 0, "errors": 0, "outbound_clicks": 0}
    targets = [(pp, cred) for pp, cred in post_platforms if pp.remote_id and cred.access_token]
    if not targets:
        return summary
    token = pinterest_svc.analytics_token(db)
    today = datetime.now(timezone.utc).date()
    for pp, _cred in targets:
        try:
            since = pp.posted_at.date() if pp.posted_at else today
            if (today - since).days > pinterest_svc.ANALYTICS_MAX_DAYS_BACK:
                # Past the endpoint's window the request is clamped and would drop the
                # pin's first days, so its "lifetime" total would shrink. The last
                # full reading stands.
                continue
            totals = pinterest_svc.fetch_pin_analytics(
                token, pp.remote_id, since=since, today=today)
            if totals is None:
                log.info("pinterest pin %s gone (deleted on Pinterest) — skipping %s",
                         pp.remote_id, pp.post_id[:8])
                summary["gone"] += 1
                continue
            _snapshot(
                db, post_id=pp.post_id, platform="pinterest",
                views=totals.get("IMPRESSION", 0),
                likes=totals.get("TOTAL_REACTIONS", 0),
                comments_count=totals.get("TOTAL_COMMENTS", 0),
                saves=totals.get("SAVE"),
                profile_visits=totals.get("PROFILE_VISIT"),
                follows=totals.get("USER_FOLLOW"),
            )
            summary["outbound_clicks"] += totals.get("OUTBOUND_CLICK", 0)
            summary["sampled"] += 1
            db.commit()  # release the write lock before the next HTTP call
        except Exception as e:
            db.rollback()
            log.warning("pinterest sync failed for %s: %s", pp.post_id[:8], e)
            summary["errors"] += 1
    return summary


# -----------------------------------------------------------------------------
# Top-level entry point — called from the daily sync job.
# -----------------------------------------------------------------------------

def sync_all(db: Session, *, lookback_days: int = DEFAULT_LOOKBACK_DAYS) -> dict[str, Any]:
    """Sync comments + engagement for posts in the last `lookback_days` window across all
    connected platforms. Returns a summary dict keyed by platform."""
    cutoff = datetime.utcnow() - timedelta(days=lookback_days)

    # Flickr posts: have flickr_photo_id and were posted recently.
    flickr_posts = db.execute(
        select(Post)
        .where(
            Post.status.in_(["posted", "late"]),
            Post.flickr_photo_id.is_not(None),
            Post.posted_at >= cutoff,
        )
    ).scalars().all()

    # Non-Flickr platforms: walk post_platforms rows for posted-status posts in window.
    bluesky_targets: list[tuple[PostPlatform, PlatformCredential]] = []
    pixelfed_targets: list[tuple[PostPlatform, PlatformCredential]] = []
    instagram_targets: list[tuple[PostPlatform, PlatformCredential]] = []
    pinterest_targets: list[tuple[PostPlatform, PlatformCredential]] = []
    tumblr_targets: list[tuple[PostPlatform, PlatformCredential]] = []
    rows = db.execute(
        select(PostPlatform, PlatformCredential, Post)
        .join(PlatformCredential, PlatformCredential.id == PostPlatform.platform_id)
        .join(Post, Post.id == PostPlatform.post_id)
        .where(
            PostPlatform.status == "posted",
            Post.posted_at >= cutoff,
            # Disconnected channels keep their rows (history), not their tokens.
            PlatformCredential.access_token.is_not(None),
        )
    ).all()
    for pp, cred, _post in rows:
        if cred.platform == "bluesky":
            bluesky_targets.append((pp, cred))
        elif cred.platform == "pixelfed":
            pixelfed_targets.append((pp, cred))
        elif cred.platform == "instagram":
            instagram_targets.append((pp, cred))
        elif cred.platform == "pinterest":
            pinterest_targets.append((pp, cred))
        elif cred.platform == "tumblr":
            tumblr_targets.append((pp, cred))

    # Commit after each platform rather than once at the end. One trailing commit meant a
    # single write transaction stayed open across every HTTP call in the whole sync --
    # minutes of it -- which is what starved the heartbeat and the disk sampler. Shorter
    # spans also mean a platform that throws keeps the readings taken before it, which for
    # engagement snapshots is strictly better than discarding the lot.
    out: dict[str, Any] = {}
    stages: list[tuple[str, Any]] = [
        ("flickr", lambda: _sync_flickr(db, flickr_posts)),
        ("bluesky", lambda: _sync_bluesky(db, bluesky_targets)),
        ("pixelfed", lambda: _sync_pixelfed(db, pixelfed_targets)),
        ("instagram", lambda: _sync_instagram(db, instagram_targets)),
        # Reels carry their own remote_id and never appear in instagram_targets, so
        # they need their own pass or they are sampled by nothing at all.
        ("instagram_reels", lambda: sync_instagram_reels(db, lookback_days=lookback_days)),
        ("instagram_account", lambda: sync_instagram_account_stats(db)),
        ("pinterest", lambda: _sync_pinterest(db, pinterest_targets)),
        ("tumblr", lambda: _sync_tumblr(db, tumblr_targets)),
        ("tumblr_account", lambda: sync_tumblr_account_stats(db)),
    ]
    for name, run in stages:
        try:
            out[name] = run()
            db.commit()
        except Exception as e:
            db.rollback()
            log.exception("comments+engagement sync stage %s failed", name)
            out[name] = {"errors": 1, "failed": redact.clip(str(e), 200)}
    log.info("comments+engagement sync: %s", json.dumps(out))
    return out


def _sync_tumblr(db: Session, post_platforms: list[tuple[PostPlatform, PlatformCredential]]) -> dict[str, int]:
    """Note counts for Tumblr posts. Tumblr has no views or reach in its API; a note is
    a like, reblog or reply, stored as likes / reposts / comments_count."""
    summary = {"sampled": 0, "errors": 0}
    for pp, _cred in post_platforms:
        if not pp.remote_id:
            continue
        try:
            notes = tumblr_svc.fetch_notes(db, pp.remote_id)
            if notes is None:
                log.info("tumblr post %s gone (deleted on Tumblr) — skipping %s",
                         pp.remote_id, pp.post_id[:8])
                continue
            _snapshot(
                db, post_id=pp.post_id, platform="tumblr",
                views=0,
                likes=notes["likes"],
                comments_count=notes["replies"],
                reposts=notes["reblogs"],
            )
            summary["sampled"] += 1
            db.commit()  # release the write lock before the next HTTP call
        except Exception as e:  # noqa: BLE001
            db.rollback()
            log.warning("tumblr sync failed for %s: %s", pp.post_id[:8], e)
            summary["errors"] += 1
    return summary


def sync_tumblr_account_stats(db: Session) -> dict[str, Any]:
    """Daily follower count for the Tumblr blog. One row per day, updated in place.
    Followers is the only audience number Tumblr's API gives."""
    cred = db.execute(
        select(PlatformCredential).where(PlatformCredential.platform == "tumblr")
    ).scalar_one_or_none()
    if not cred or not cred.access_token:
        return {"skipped": "not connected"}
    try:
        followers = tumblr_svc.fetch_followers(db)
        if followers is None:
            return {"skipped": "no follower count"}
        today = datetime.now(timezone.utc).date()
        row = db.execute(
            select(AccountStat).where(
                AccountStat.platform == "tumblr", AccountStat.stat_date == today
            )
        ).scalar_one_or_none()
        if row is None:
            row = AccountStat(platform="tumblr", stat_date=today)
            db.add(row)
        row.followers = followers
        row.sampled_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.commit()
        return {"followers": followers}
    except Exception as e:  # noqa: BLE001 — audience stats are never worth failing a sync
        log.warning("tumblr account stats failed: %s", e)
        db.rollback()
        return {"error": redact.clip(str(e), 160)}


def sync_instagram_reels(db: Session, *, lookback_days: int = DEFAULT_LOOKBACK_DAYS) -> dict[str, int]:
    """Engagement for published reels.

    Reels do not go through post_platforms -- they carry their own `remote_id` -- so
    _sync_instagram never sees them and the first reel published through the API sat
    for hours accumulating nothing. That matters more now reels are the default for a
    group of photographs: engagement not sampled on the day is gone, not merely late.

    Snapshots are written against the reel's cover post with `reel_id` set, so a cover
    that also has its own Instagram post keeps two distinguishable series instead of one
    averaged mess.
    """
    from models import Reel  # local: keeps the module's import list about posts

    cred = db.execute(
        select(PlatformCredential).where(PlatformCredential.platform == "instagram")
    ).scalar_one_or_none()
    summary = {"sampled": 0, "errors": 0}
    if not cred or not cred.access_token:
        return summary

    cutoff = datetime.utcnow() - timedelta(days=lookback_days)
    reels = db.execute(
        select(Reel).where(
            Reel.remote_id.is_not(None),
            Reel.posted_at.is_not(None),
            Reel.posted_at >= cutoff,
        )
    ).scalars().all()

    token = decrypt_token(cred.access_token)
    headers = {"Authorization": f"Bearer {token}"}
    for reel in reels:
        try:
            with http_client.client(timeout=30.0) as c:
                r = c.get(
                    f"{_IG_GRAPH}/{reel.remote_id}",
                    headers=headers,
                    params={"fields": "like_count,comments_count"},
                )
                if r.status_code >= 400:
                    if "does not exist" in r.text:
                        # Deleted on Instagram. Keep the row -- it records that we did
                        # publish -- but stop asking about it every day.
                        log.info("instagram reel %s gone — skipping", reel.remote_id)
                        continue
                    raise RuntimeError(f"reel fetch HTTP {r.status_code}: {redact.clip(r.text, 200)}")
                media = r.json()
                insights = _fetch_ig_media_insights(c, headers, reel.remote_id)
            _snapshot(
                db, post_id=reel.cover_post_id, platform="instagram",
                reel_id=reel.id,
                likes=int(media.get("like_count") or 0),
                comments_count=int(media.get("comments_count") or 0),
                views=insights.get("views") or 0,
                reach=insights.get("reach"),
                saves=insights.get("saved"),
                shares=insights.get("shares"),
                profile_visits=insights.get("profile_visits"),
                follows=insights.get("follows"),
            )
            summary["sampled"] += 1
            db.commit()  # release the write lock before the next HTTP call
        except Exception as e:  # noqa: BLE001 — one bad reel must not stop the rest
            db.rollback()
            log.warning("reel engagement sync failed for %s: %s", reel.id[:8], e)
            summary["errors"] += 1

    db.commit()
    return summary
