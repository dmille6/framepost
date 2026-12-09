"""Worker entrypoint. APScheduler with MemoryJobStore — DB is the source of truth.

Phase 3 wires real Flickr upload via services/platforms/flickr.py. Failures are captured
through the retry policy in services/retry.py.
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import signal
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from apscheduler.jobstores.memory import MemoryJobStore
from apscheduler.schedulers.blocking import BlockingScheduler
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.sqlite import insert

from config import settings
from database import SessionLocal
from models import Album, AppConfig, DiskSample, PlatformCredential, Post, PostAlbum, PostEvent, PostGroup, PostPlatform, Group, Venue
from services import carousel as carousel_svc, alt_text as alt_text_svc, caption_text, publish_errors, channel_health, feed_claim, backup, cleanup, comments as comments_sync, duplicate, engagement, events, flickr_sync, group_routing, group_throttle, ig_variant, image, media_probe, r2, retry, storage, tags, trending, watcher
from services import performers as performers_svc
from services import redact
from services import tumblr_tags
from services.platforms import bluesky, flickr, instagram, pinterest, pixelfed, tumblr

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
# httpx logs each request URL at INFO; the Instagram token refresh still carries the
# token in its URL. Mask secrets in every record before any handler sees it.
redact.install_logging()
log = logging.getLogger("framepost.worker")

LATE_THRESHOLD = timedelta(minutes=5)
MISSED_THRESHOLD = timedelta(hours=24)
DEFAULT_DERIVATIVE_LONG_EDGE = 2048


def _set_config(key: str, value: str) -> None:
    db = SessionLocal()
    try:
        row = db.execute(select(AppConfig).where(AppConfig.key == key)).scalar_one_or_none()
        if row:
            row.value = value
        else:
            db.add(AppConfig(key=key, value=value))
        db.commit()
    finally:
        db.close()


def heartbeat() -> None:
    _set_config("worker_last_heartbeat", datetime.now(timezone.utc).isoformat())


DISK_SAMPLE_RETENTION_DAYS = 30


def sample_disk_usage() -> None:
    """Append a row to disk_samples and prune anything older than 30 days."""
    try:
        usage = shutil.disk_usage(settings.photo_root)
    except OSError:
        log.exception("disk usage sample failed")
        return
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    db = SessionLocal()
    try:
        db.add(
            DiskSample(
                sampled_at=now,
                total_bytes=usage.total,
                used_bytes=usage.used,
                free_bytes=usage.free,
            )
        )
        cutoff = now - timedelta(days=DISK_SAMPLE_RETENTION_DAYS)
        db.execute(delete(DiskSample).where(DiskSample.sampled_at < cutoff))
        db.commit()
    except Exception:
        log.exception("disk sample write failed")
        db.rollback()
    finally:
        db.close()


def _derivative_long_edge(db) -> int:
    row = db.execute(
        select(AppConfig).where(AppConfig.key == "flickr_max_long_edge")
    ).scalar_one_or_none()
    if row and row.value:
        try:
            return int(row.value)
        except ValueError:
            pass
    return DEFAULT_DERIVATIVE_LONG_EDGE


def _flickr_tags_for_post(db, post: Post) -> str:
    """Add searchable place names only to Flickr's tag field, never social hashtags.

    Keep existing/profile tags first, then venue and city. The 75-tag budget includes
    the duplicate-detection machine tag, which must survive trimming; newly appended
    place tags are therefore the first to fall off the end when space runs out.
    """
    machine_tags = [f"framepost:sha256={post.sha256}"] if post.sha256 else []
    ordinary = tags.parse_csv(tags.merged_tags_for_post(db, post))
    venue = db.get(Venue, post.venue_id) if post.venue_id else None
    places = [value.strip() for value in (venue.display_name if venue else None, post.city)
              if value and value.strip()]
    merged = tags.merge_unique(ordinary, places)
    return flickr.format_tags(merged[:75 - len(machine_tags)], machine_tags=machine_tags)


def _flickr_post(db, post: Post, fired_at: datetime) -> None:
    """Build derivative, upload, stamp machine tag, transition status. Failures bubble up."""
    src = Path(post.original_path) if post.original_path else None
    if not src or not src.exists():
        raise flickr.FlickrError("original file missing on disk", permanent=True)

    # Layer-2 pre-publish check: if this hash is already on Flickr (machine-tag match),
    # don't double-post. Permanent failure — the user can manually dismiss or delete.
    if post.sha256:
        existing = duplicate.find_in_flickr_cache(db, post.sha256)
        if existing:
            raise flickr.FlickrError(
                f"already on Flickr as photo {existing.flickr_photo_id}",
                permanent=True,
            )

    # Soft match (title + date + dims): just a warning event; proceed.
    soft = duplicate.find_soft_match(
        db,
        title=post.title,
        captured_at=post.captured_at,
        width=post.width,
        height=post.height,
    )
    if soft:
        events.log_event(
            db,
            post_id=post.id,
            event_type="flickr_failed",
            actor="worker",
            details={
                "action": "soft_duplicate_warning",
                "matching_flickr_photo_id": soft.flickr_photo_id,
                "matching_title": soft.title,
            },
        )

    derivative = storage.DERIVATIVES / f"{post.id}.jpg"
    image.make_derivative(src, derivative, _derivative_long_edge(db))
    try:
        events.log_event(
            db,
            post_id=post.id,
            event_type="flickr_uploading",
            actor="worker",
            details={"attempt": post.retry_count + 1, "derivative_bytes": derivative.stat().st_size},
        )
        db.commit()

        flickr_tags = _flickr_tags_for_post(db, post)
        # Resolved before the upload: cached after the first time, and a network call
        # must not sit between a successful upload and recording its id.
        flickr_nsid = flickr.account_nsid(db)
        photo_id = flickr.upload_photo(
            db=db,
            image_path=derivative,
            title=post.title,
            description=caption_text.description_for("flickr", post),
            tags=flickr_tags,
            privacy=post.privacy or "private",
            safety_level=post.safety_level or "safe",
            content_type=post.content_type or "photo",
        )
        post.flickr_photo_id = photo_id
        post.flickr_url = flickr.photo_url(photo_id, flickr_nsid)
        post.posted_at = fired_at
        post.error_message = None
        post.next_retry_at = None
        late = post.scheduled_at < (fired_at - LATE_THRESHOLD)
        post.status = "late" if late else "posted"
        post.updated_at = fired_at
        # The photo is on Flickr. Record that before anything else can fail: a rollback
        # here would lose the id, and the retry would upload a second copy into the
        # archive.
        feed_claim.commit_delivery(db, update(Post).where(
            Post.id == post.id, Post.flickr_photo_id.is_(None),
        ).values(flickr_photo_id=photo_id, flickr_url=post.flickr_url,
                 posted_at=fired_at, status=post.status, error_message=None,
                 next_retry_at=None, updated_at=fired_at))

        # Everything below is bookkeeping, and none of it may fail the post. Two reasons.
        # The photo is already public, so raising would re-upload it. And the caller
        # skips the non-Flickr fanout when this function raises, so a failure here would
        # leave the post marked posted with Instagram never fired and nothing to retry
        # (fire_due_posts only picks up 'pending').
        try:
            channel_health.clear(db, "flickr")
            _flickr_post_bookkeeping(db, post, photo_id, fired_at, late)
        except Exception:
            log.exception(
                "post %s: flickr upload succeeded as %s but bookkeeping failed",
                post.id[:8], photo_id,
            )
            db.rollback()
    finally:
        derivative.unlink(missing_ok=True)


def _flickr_post_bookkeeping(
    db, post: Post, photo_id: str, fired_at: datetime, late: bool
) -> None:
    """Timeline, group assignment and album membership for a photo already on Flickr.

    Split out so the publish can be committed before any of it runs. Callers treat a
    failure here as non-fatal.
    """
    events.log_event(
        db,
        post_id=post.id,
        event_type="flickr_uploaded",
        actor="worker",
        details={"flickr_photo_id": photo_id, "url": post.flickr_url},
    )

    # Assign groups now: the photo exists on Flickr and its tags are final, so
    # tag rules evaluate against what was actually published. Delivery is paced
    # separately by submit_due_groups.
    assigned = group_routing.ensure_assignments(db, post)
    if assigned:
        events.log_event(
            db,
            post_id=post.id,
            event_type="groups_assigned",
            actor="worker",
            details={"groups": [g.name for g in assigned]},
        )

    # Add to selected albums. Failures are non-fatal — log and continue.
    rows = db.execute(
        select(Album).join(PostAlbum, PostAlbum.album_id == Album.id).where(PostAlbum.post_id == post.id)
    ).scalars().all()
    for album in rows:
        if not album.flickr_album_id:
            continue
        try:
            flickr.rest_call(
                db,
                "flickr.photosets.addPhoto",
                photoset_id=album.flickr_album_id,
                photo_id=photo_id,
            )
            events.log_event(
                db,
                post_id=post.id,
                event_type="edited",
                actor="worker",
                details={"action": "added_to_album", "album": album.name, "flickr_album_id": album.flickr_album_id},
            )
        except Exception as ae:  # noqa: BLE001
            log.warning("post %s: failed to add to album %s: %s", post.id[:8], album.name, ae)
            events.log_event(
                db,
                post_id=post.id,
                event_type="flickr_failed",
                actor="worker",
                details={"action": "add_to_album", "album": album.name, "error": str(ae)},
            )
    if late:
        events.log_event(
            db,
            post_id=post.id,
            event_type="marked_late",
            actor="worker",
            details={
                "scheduled_at": post.scheduled_at.isoformat(),
                "fired_at": fired_at.isoformat(),
            },
        )
    _set_config("flickr_last_success", fired_at.isoformat())
    log.info("post %s posted to flickr as %s", post.id[:8], photo_id)


def _record_failure(db, post: Post, err: Exception, fired_at: datetime) -> None:
    if post.flickr_photo_id:
        # The upload succeeded and was committed; only something after it failed.
        # Scheduling a retry would put a second copy of the photo in the archive.
        # repost-flickr clears flickr_photo_id before re-queueing, so a genuine
        # re-upload attempt never reaches this branch.
        #
        # A backstop: _flickr_post already swallows post-publish failures. It stays
        # because the invariant -- an uploaded photo is never re-uploaded by a retry --
        # should not depend on that one try/except staying where it is.
        log.warning("post %s: flickr photo %s is live; not recording a failure for: %s",
                    post.id[:8], post.flickr_photo_id, err)
        return
    msg = str(err)
    failure = publish_errors.classify("flickr", err)
    permanent = not failure.retryable
    post.retry_count = (post.retry_count or 0) + 1
    post.error_message = msg

    events.log_event(
        db,
        post_id=post.id,
        event_type="flickr_failed",
        actor="worker",
        details={"attempt": post.retry_count, "permanent": permanent, "error": msg,
                 "category": failure.category.value, "user_message": failure.user_message},
    )

    # A retry with no scheduled time is not a retry. Treat "nothing left to schedule"
    # as exhaustion rather than leaving the row pending and unreachable.
    nxt = None if permanent else retry.next_retry_at(db, post.retry_count)
    if permanent or post.retry_count >= retry.max_attempts(db) or nxt is None:
        post.status = "failed"
        post.next_retry_at = None
        post.updated_at = fired_at
        log.error("post %s permanently failed after %d attempts: %s",
                  post.id[:8], post.retry_count, msg)
    else:
        post.next_retry_at = nxt
        post.updated_at = fired_at
        log.warning("post %s failed (attempt %d/%s), retry at %s: %s",
                    post.id[:8], post.retry_count, retry.max_attempts(db),
                    post.next_retry_at, msg)

    if failure.requires_reauth:
        # Flickr predates the common platform-row recorder, but its failures need the
        # same terminal policy and health/preflight reconnect signal.
        channel_health.flag_reauth(db, "flickr", failure.user_message)


def publish_due_reels() -> None:
    """Send any reel whose scheduled time has arrived.

    Thin on purpose -- the work is in services/reel_publish, which owns the staging,
    the collaborator list and the retry accounting. This exists so the worker has
    something to call and so a failure here cannot take the pass down with it.
    """
    db = SessionLocal()
    try:
        from services import reel_publish

        n = reel_publish.run_due(db)
        if n:
            log.info("published %d reel(s)", n)
    except Exception:  # noqa: BLE001 — one bad pass must not stop the scheduler
        log.exception("publish_due_reels failed")
    finally:
        db.close()


def fire_due_posts() -> None:
    """Phase 3 implementation. Real Flickr upload + retry policy.

    A post is due when:
      - status='pending'
      - scheduled_at IS NOT NULL and <= now
      - next_retry_at is null or <= now (so failed-but-retrying posts wait their turn)
    """
    db = SessionLocal()
    try:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        cutoff_missed = now - MISSED_THRESHOLD
        due = db.execute(
            select(Post).where(
                Post.status == "pending",
                Post.scheduled_at.is_not(None),
                Post.scheduled_at <= now,
                (Post.next_retry_at.is_(None)) | (Post.next_retry_at <= now),
            )
        ).scalars().all()
        if not due:
            return

        # Carousel frames before their cover. Every frame of a carousel shares one
        # scheduled_at, so they all come due in the same pass — and the cover's Instagram
        # publish hands Meta a Flickr URL per frame, which only exists once that frame has
        # uploaded. Firing the cover first would fail the whole carousel on a condition
        # that resolves itself seconds later. Stable, so everything else keeps its order.
        due.sort(key=lambda p: (p.carousel_position or 0) == 0)

        for post in due:
            claim = feed_claim.post_claim(db, post.id)
            if claim is None:
                continue
            try:
                with claim:
                    sched = post.scheduled_at
                    if sched < cutoff_missed and not post.flickr_photo_id:
                        post.status = "missed"
                        post.updated_at = now
                        events.log_event(
                            db,
                            post_id=post.id,
                            event_type="marked_missed",
                            actor="worker",
                            details={"scheduled_at": sched.isoformat(), "fired_at": now.isoformat()},
                        )
                        log.info("post %s missed (scheduled %s)", post.id[:8], sched)
                        db.commit()
                        continue

                    targets = _parse_target_platforms(post)

                    if (targets is None or "flickr" in targets) and not post.flickr_photo_id:
                        try:
                            _flickr_post(db, post, fired_at=now)
                            db.commit()
                        except feed_claim.ClaimLost:
                            raise
                        except Exception as e:
                            db.rollback()
                            # Fresh transaction for the failure record so the prior partial state isn't
                            # written. Reload post to get current state.
                            refreshed = db.get(Post, post.id)
                            if not refreshed:
                                log.exception("post %s vanished mid-fire", post.id[:8])
                                continue
                            # `refreshed` is the same identity-mapped instance as `post` --
                            # rollback expires attributes but does not detach -- so the fanout
                            # below already sees the recorded failure. The reload exists for the
                            # existence check above, not to swap objects.
                            _record_failure(db, refreshed, e, fired_at=now)
                            db.commit()
                            # Deliberately not `continue`. The other destinations do not need
                            # Flickr: Instagram ingests from R2, and Bluesky and Pixelfed upload
                            # the local file. Skipping them here meant a Flickr outage delayed
                            # every other platform, and a PERMANENT Flickr failure lost them
                            # outright -- _record_failure marks the post failed, and
                            # fire_due_posts only ever revisits pending ones, so the fanout
                            # never ran again. A photo rejected as a Flickr duplicate was dead
                            # for Instagram too, for a reason that had nothing to do with it.
                            log.warning(
                                "post %s: flickr failed (%s) — continuing to the other "
                                "destinations", post.id[:8], type(e).__name__,
                            )
                    elif targets is not None and "flickr" not in targets:
                        # User opted out of Flickr for this post. Transition state directly so the post
                        # leaves the queue and fanout can proceed to non-Flickr platforms.
                        late = post.scheduled_at < (now - LATE_THRESHOLD)
                        post.status = "late" if late else "posted"
                        post.posted_at = now
                        post.error_message = None
                        post.next_retry_at = None
                        post.updated_at = now
                        events.log_event(
                            db,
                            post_id=post.id,
                            event_type="flickr_skipped",
                            actor="worker",
                            details={"reason": "not in target_platforms"},
                        )
                        db.commit()
                        log.info("post %s skipping flickr per target_platforms=%s", post.id[:8], targets)

                    # Fanout to non-Flickr platforms. Failures here are isolated per-platform.
                    try:
                        fanout_to_platforms(db, post, fired_at=now, targets=targets)
                        db.commit()
                    except feed_claim.ClaimLost:
                        raise
                    except Exception:
                        log.exception("post %s: platform fanout failed", post.id[:8])
                        db.rollback()

                    # Only now is it known whether anything was delivered.
                    try:
                        _reconcile_post_status(db, post, fired_at=now)
                    except feed_claim.ClaimLost:
                        raise
                    except Exception:
                        log.exception("post %s: status reconcile failed", post.id[:8])
                        db.rollback()
            except feed_claim.ClaimLost:
                db.rollback()
                log.warning("post attempt lost its claim; leaving the new owner alone")
    except Exception:
        log.exception("fire_due_posts failed")
        db.rollback()
    finally:
        db.close()


# Instagram limits posts to 5 hashtags (Dec 2025) and says targeted ones outperform
# many generic ones. Everything else keeps the historical 30.
# How long to wait before resuming a part-built Instagram carousel. The 1-minute first
# step of the shared backoff curve is too eager here: it re-offers a URL seconds after a
# fetch failed, which mostly buys a second failure.
#
# The 360 was originally chosen to sit out a supposed Meta fetch cooldown. That theory
# was wrong — the failures were Flickr refusing to serve Meta's fetcher, proven by R2
# serving the identical bytes successfully in the same minute. The value is kept as
# deliberately conservative spacing, NOT because a six-minute cooldown is known to
# exist. Nothing measures it; treat it as a tunable knob rather than a derived constant.
CAROUSEL_RESUME_SECONDS = 360

# Flickr codes that are refusals in shape but successes in fact, so the submission
# must not be recorded as failed:
#   3  "Photo already in pool"  -- the photo is in the group, which is the entire goal.
#      Appears whenever a photo was added by hand before FramePost knew about that
#      group: unavoidable right after a roster expansion.
#   6  "added to the Pending Queue for this Pool" -- a moderated pool accepted the
#      submission and is holding it for a moderator. Nothing is left for us to do, and
#      retrying would resubmit to that queue.
# Recording either as failed leaves the roster permanently dirty with rows describing
# a success, and burns the retry budget a real refusal needs.
FLICKR_SUBMISSION_ALREADY_DONE = {3, 6}

# "Photo limit reached" -- the group's quota is spent. Not a failure and not permanent,
# though flickr.py classes every 1-9 code as permanent: the submission is fine, the
# timing is wrong. Treating it as a failure is what lost submissions to the two
# tightest-throttled groups even after per-group pacing was added.
FLICKR_GROUP_THROTTLED = 5

HASHTAG_CAP = {"instagram": 5}
DEFAULT_HASHTAG_CAP = 30

# Tags that describe the shoot rather than the picture. Harmless in a 30-tag block,
# actively wasteful in a 5-tag one: Lightroom keywords arrive alphabetised, so "2022",
# "a7r4" and "a7riv" would take three of the five slots before any subject tag. Nobody
# searches Instagram for a camera body, and #sony/#sonyalpha reach photographers rather
# than the performers, venues and bookers this account exists to reach. Only applied
# where a cap is in force — the longer blocks keep them for archival continuity.
_CAMERA_BODY = re.compile(r"^(a\d[a-z0-9]*|ilce[-\w]*|eos[a-z0-9]*|z\d[a-z0-9]*)$")
_NOT_DISCOVERY = {
    "sony", "sonyalpha", "canon", "nikon", "leica", "laowa", "sigma", "tamron",
    "photography", "photographer", "photo", "photooftheday",
    "darrellmiller", "darrellmillerphotography",
    "exported", "postframe",               # export-pipeline markers, not subjects
    # Fragments of a venue or company name that are meaningless alone and, worse,
    # land on the same post as the full form: #allways rode along with
    # #allwayslounge on 48 posts and #venardos with #venardoscircus on 27, each
    # pair spending two of five slots to name one place. _spread_stems permits two
    # per stem by design, so it lets these through; the full form is strictly
    # better, and "#allways" on its own reaches people misspelling "always".
    "allways", "venardos",
}

# Misspellings that reach nobody. A hashtag has no spellcheck and no near-match
# fallback: #louisana simply is not #louisiana, and it took a slot on 40 posts —
# never once alongside the correct spelling, so the slot bought nothing at all.
# Corrected on the way into the caption rather than in stored tags, so the
# photographer's own keywords are left as they typed them.
_TAG_ALIASES = {
    "louisana": "louisiana",
}

# Dates again, in words. Lightroom writes a month keyword alongside the year, so the
# No Ring Circus set was spending a slot on "#jan".
_MONTHS = frozenset({
    "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "sept", "oct",
    "nov", "dec", "january", "february", "march", "april", "june", "july", "august",
    "september", "october", "november", "december",
})

# A second tier, not an exclusion. These describe the picture honestly, but each is a
# bare medium noun sitting on tens of millions of unrelated posts, so a five-slot block
# spends them badly. The Freakshow set was the tell: #dance and #fire took two slots
# ahead of #sideshow, #fireperformer and #fireeating purely because Lightroom hands
# keywords over alphabetised. Subject words that ARE the niche — burlesque, circus,
# drag, sideshow, cabaret, acrobatics — deliberately stay out of this set.
#
# Demoted rather than dropped: a post tagged only in generics still fills its five.
_GENERIC = {
    "performance", "performances", "performer", "performers",
    "stage", "theater", "theatre", "theatrical",
    "dance", "dancer", "dancers",
    "show", "shows", "showtime",
    "costume", "costumes",
    "spotlight", "lighting", "audience", "entertainment",
    "concert", "music", "band", "singer",
    "fire", "smoke", "night", "nightlife", "nightclub",
    "model", "portrait", "portraits",
    "art", "artist", "event", "events", "party",
}


def _worth_a_slot(tag: str) -> bool:
    """Is this tag worth one of a handful of hashtag slots?"""
    key = tag.lstrip("#").lower()
    if key.isdigit() or key in _MONTHS:    # bare dates — no search intent
        return False
    return key not in _NOT_DISCOVERY and not _CAMERA_BODY.match(key)


# The disciplines this account actually shoots. Ranking by specificity alone wasn't
# enough: proper nouns are maximally specific and often have no audience at all, so the
# High Society run came out as #angiez #allways #allwayslounge #highsociety #neworleans
# — performer, venue, venue, show, city, and not one word describing what the picture
# shows. Nobody searches #allways. One slot is therefore held for a subject tag.
#
# An incomplete list degrades gracefully: the reserve only fires when NOTHING here made
# the cut, so an unrecognised niche just leaves the previous behaviour in place. Adding
# a discipline here is the only maintenance this needs.
_SUBJECT = frozenset({
    "burlesque", "burlyq", "burlesqueperformer", "burlesquedancer", "burlesqueshow",
    "burlesquefest", "burlesquefestival", "burlesquelife", "burlesqueshowgirl",
    "burlesqueart", "nolaburlesque", "neworleansburlesque", "showgirl", "showgirls",
    "boylesque", "neoburlesque", "classicburlesque", "striptease", "pinup",
    "circus", "circusarts", "circusperformer", "circusperformance", "circussideshow",
    "circuslife", "sideshow", "sideshowperformer", "freakshow", "contortion",
    "contortionist", "juggling", "juggler", "stiltwalker",
    "aerial", "aerialarts", "aerialsilks", "aerialist", "aerialperformer",
    "aerialhoop", "aerialacrobatics", "lyra", "trapeze", "silks",
    "drag", "dragperformer", "dragartist", "dragshow", "dragqueen", "dragking",
    "noladrag", "neworleansdrag",
    "fireperformer", "firedancer", "firespinning", "firebreathing", "firebreather",
    "fireeating", "firepoi", "firefan", "fireplay",
    "cabaret", "cabaretperformer", "cabaretdancer", "vaudeville", "varietyshow",
    "varietyarts",
    "acrobatics", "acrobat", "tumbling", "hooping", "hulahoop", "bellydance", "gogo",
    "livemusic", "livemusicphotography", "concertphotography", "jazz", "brassband",
    "secondline",
})


# Six characters, at most two per stem. The Worship Burlesque set spent all five slots
# on #burlesque #burlesquedancer #burlesquefest #burlesquelife #burlesqueperformer —
# every rule above satisfied, all five specific, and four of them buying an audience the
# first one already reached, while the venue, the city and the performer went untagged.
#
# A prefix is a blunt instrument and it knows it: it groups burlesque* and circus* and
# neworleans*, but not #hob with #hobnola, and not #drag with #dragshow. It catches the
# clusters that actually recur in this library and leaves the rest alone.
_STEM_LEN = 6
_MAX_PER_STEM = 2

# Where the scene uses a different word for the same thing, a prefix can't help: #burlyq
# and #burlylife ARE #burlesque, and the Worship set spent four of five slots proving it.
# Keyed by prefix, so burlyq/burlylife/burlygirl all fold in. Add a family here when one
# turns up; nothing breaks if it's missing, the tags just stop counting as related.
_STEM_ALIASES = {
    "burly": "burles",     # #burlyq (110 posts), #burlylife (34)
    "hob": "houseo",       # #hob (18) and #hobnola (17) are #houseofblues (18)
}


def _stem(key: str) -> str:
    for prefix, canonical in _STEM_ALIASES.items():
        if key.startswith(prefix):
            return canonical
    return key[:_STEM_LEN]


def _spread_stems(ordered: list[str], limit: int = _MAX_PER_STEM) -> list[str]:
    """Push near-duplicates to the back rather than dropping them, so a post tagged
    entirely in one family still fills its five."""
    kept: list[str] = []
    overflow: list[str] = []
    counts: dict[str, int] = {}
    for tag in ordered:
        stem = _stem(tag.lstrip("#").lower())
        if counts.get(stem, 0) < limit:
            counts[stem] = counts.get(stem, 0) + 1
            kept.append(tag)
        else:
            overflow.append(tag)
    return kept + overflow


def _reserve_subject_slot(ordered: list[str], cap: int) -> list[str]:
    """Guarantee one of the slots describes what the picture shows.

    #allwayslounge reaches people who already know the venue; #burlesque reaches the
    ones who don't, and discovery is the whole point of a five-tag block. Costs the
    weakest of the five — the last, by the ranking above — and only when the post had a
    subject tag to promote in the first place."""
    head = ordered[:cap]
    if any(tag.lstrip("#").lower() in _SUBJECT for tag in head):
        return ordered
    for i, tag in enumerate(ordered[cap:], start=cap):
        if tag.lstrip("#").lower() in _SUBJECT:
            return head[:cap - 1] + [tag] + ordered[cap - 1:i] + ordered[i + 1:]
    return ordered


def _slot_rank(tag: str) -> int:
    """0 = specific enough to earn a slot outright, 1 = generic filler. Used as a stable
    sort key, so tags keep their given order within a tier and hand-ordering still works."""
    return 1 if tag.lstrip("#").lower() in _GENERIC else 0


def _build_caption_for(platform: str, post: Post, db) -> str:
    """Compose the caption text passed to non-Flickr platforms. Bluesky has a 300-char cap so we
    keep it tight; Pixelfed/Mastodon allow longer text so we include the full description."""
    title = (post.title or "").strip()
    description = (post.description or "").strip()
    # Users often open the description with the title line (Lightroom IPTC does this
    # too), and the AI tagger habitually rewrites the title as the description's first
    # sentence — stacking both produced captions that say the same thing twice.
    if title and caption_text.title_is_redundant(title, description):
        title = ""
    # Opt-in camera/lens/exposure line, where the platform wants it. Appended to the
    # description so it lands after the caption text and ahead of the hashtag block.
    description = caption_text.description_for(platform, post)
    tag_str = (post.tags or "").strip()
    # Pull the IG signature row — convenient since the user already configured it for IG.
    sig_row = db.execute(
        select(AppConfig).where(AppConfig.key == "instagram_signature")
    ).scalar_one_or_none()
    signature = (sig_row.value if sig_row and sig_row.value else "").strip()

    # Unified caption context: performers + venue (mentions + hashtags) plus show/city
    # (hashtags only). Mentions get priority on tight budgets (Bluesky) because they're
    # attribution — losing a tag is annoying but losing a credited performer is rude.
    # Deduped against description/title/tags so manually-typed @handles/#hashtags don't
    # echo. See services/performers.caption_context_for_post.
    ctx = performers_svc.caption_context_for_post(db, post)
    perf_mention = ctx.mention_block
    perf_hashtags = ctx.hashtag_tokens

    if platform == "bluesky":
        # 300-graphemes hard cap. Skip signature (would eat budget). Build:
        # title + blank + description + blank + mentions + blank + hashtags
        # Hashtags = bluesky_default_hashtags + post-specific tags + performer hashtags,
        # fit greedily until 300.
        parts: list[str] = []
        if title:
            parts.append(title)
        if description:
            parts.append(description)
        body = "\n\n".join(parts)

        # Mentions go in as a whole block (cheap, attribution-critical). Bail out if
        # even adding the mentions overflows — performers come before tags in priority.
        BUDGET = 300
        if perf_mention:
            candidate = (body + "\n\n" + perf_mention) if body else perf_mention
            if len(candidate) <= BUDGET:
                body = candidate

        # Read default hashtags from app_config (set in Settings → Platforms → Bluesky).
        defaults_row = db.execute(
            select(AppConfig).where(AppConfig.key == "bluesky_default_hashtags")
        ).scalar_one_or_none()
        default_tokens = (defaults_row.value or "").split() if defaults_row and defaults_row.value else []

        ordered_tags: list[str] = []
        seen: set[str] = set()
        # Defaults first so they're guaranteed to fit if anything does.
        for tok in default_tokens:
            cleaned = "".join(ch for ch in tok.lower() if ch.isalnum() or ch == "_")
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                ordered_tags.append(f"#{cleaned}")
        # Performer hashtags before generic post tags — they're more specific. Preserve
        # the helper's case (handle stays lower, display-name fallback stays CamelCase).
        for raw_tag in perf_hashtags:
            key = raw_tag.lstrip("#").lower()
            if key and key not in seen:
                seen.add(key)
                ordered_tags.append(raw_tag)
        # Then post-specific tags.
        for raw in tag_str.split():
            cleaned = "".join(ch for ch in raw.lower() if ch.isalnum() or ch == "_")
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                ordered_tags.append(f"#{cleaned}")

        # Fit as many tags as the 300-char budget allows. Stop greedily once the next tag
        # would push us over.
        if ordered_tags:
            current = body
            sep = "\n\n" if current else ""
            for i, tag in enumerate(ordered_tags):
                joiner = sep if i == 0 else " "
                candidate = current + joiner + tag
                if len(candidate) > BUDGET:
                    break
                current = candidate
            body = current

        return body[:300]

    # Pixelfed (and future Mastodon): long text OK. Caption + mentions + signature + hashtags.
    parts = []
    if title:
        parts.append(title)
    if platform in VARIED_CAPTION_PLATFORMS and _caption_variety_enabled(db):
        # Same blocks, same words; the footer order and the camera line's punctuation
        # are picked per post so a profile doesn't read as one caption stamped out
        # daily. Stable per post id — see caption_text.variety_pick for why.
        order, shot_style = caption_text.footer_layout(post.id)
        text = (post.description or "").strip()
        if text:
            parts.append(text)
        blocks = {
            "shot": (
                caption_text.format_shot_info(post, shot_style)
                if getattr(post, "include_exif", 0) and caption_text.wants_shot_info(platform)
                else ""
            ),
            "signature": signature,
            "mentions": perf_mention,
        }
        parts.extend(blocks[name] for name in order if blocks[name])
    else:
        if description:
            parts.append(description)
        if signature:
            parts.append(signature)
        if perf_mention:
            parts.append(perf_mention)
    body = "\n\n".join(parts)
    # Hashtag block at the bottom, IG-style (works on Pixelfed too). We de-dupe so
    # #roxielarouge doesn't appear twice if the user also typed it as a manual tag.
    #
    # Instagram capped posts at 5 hashtags in Dec 2025 and now treats them as topic
    # labels rather than a reach lever ("using fewer (up to 5) more targeted hashtags
    # ... can improve your content's performance" — Instagram, Dec 2025). Pixelfed and
    # Mastodon made no such change, so they keep the old ceiling.
    #
    # Order flips when a cap this tight applies: the post's own tags go first and
    # performer hashtags fill what's left. At 30 slots the order was irrelevant; at 5 a
    # three-collaborator post would spend every slot on handles, and performers are
    # already credited by the @mention and the collaborator invite. The curated subject
    # tags are the ones doing discovery work, so they win the slots.
    cap = HASHTAG_CAP.get(platform, DEFAULT_HASHTAG_CAP)
    hashtags: list[str] = []
    seen: set[str] = set()

    def _add(token: str) -> None:
        key = token.lstrip("#").lower()
        if key and key not in seen and len(hashtags) < cap:
            seen.add(key)
            hashtags.append(token)

    tight = cap < DEFAULT_HASHTAG_CAP
    post_tags = [
        f"#{_TAG_ALIASES.get(c, c)}" for c in (
            "".join(ch for ch in raw.lower() if ch.isalnum() or ch == "_")
            for raw in (tag_str.split() if tag_str else [])
        ) if c
    ]
    ordered = (post_tags + perf_hashtags) if tight else (perf_hashtags + post_tags)
    if tight:
        ordered = [tok for tok in ordered if _worth_a_slot(tok)]
        # Stable, so specific tags rise to the front while everything keeps its relative
        # order. Performer handles are never generic, so a bare #dance now correctly
        # falls behind a credited performer.
        ordered.sort(key=_slot_rank)
        # Before the reserve, so a promoted subject tag can't be spread away again.
        ordered = _spread_stems(ordered)
        ordered = _reserve_subject_slot(ordered, cap)
    for token in ordered:
        _add(token)
    if hashtags:
        body = f"{body}\n\n{' '.join(hashtags)}".strip()
    return body


def _tumblr_tags_for(db, post: Post, caption_tags: list[str]) -> list[str]:
    """The post's tags rewritten for Tumblr (services/tumblr_tags): spaced phrases, the
    20 that matter first, led by the performers and the show from the structured fields."""
    venue = db.get(Venue, post.venue_id) if post.venue_id else None
    studio = db.execute(
        select(AppConfig).where(AppConfig.key == "studio_name")
    ).scalar_one_or_none()
    return tumblr_tags.build(
        caption_tags,
        performers=[p.display_name for p in performers_svc.get_post_performers(db, post.id)],
        show=post.show,
        venue=venue.display_name if venue else None,
        city=post.city,
        brand=studio.value if studio else None,
    )


def _instagram_link_for(db, post: Post) -> str | None:
    """The link for the Instagram line on a Tumblr post: this photo's own Instagram
    post when it is already up, otherwise the profile. None when Instagram is not
    connected."""
    cred = db.execute(
        select(PlatformCredential).where(PlatformCredential.platform == "instagram")
    ).scalar_one_or_none()
    if not cred or not cred.access_token or not cred.account_name:
        return None
    pp = db.execute(
        select(PostPlatform).where(
            PostPlatform.post_id == post.id,
            PostPlatform.platform_id == cred.id,
            PostPlatform.status == "posted",
        )
    ).scalar_one_or_none()
    return (pp.remote_url if pp else None) or f"https://www.instagram.com/{cred.account_name}/"


def _split_hashtag_block(text: str) -> tuple[str, list[str]]:
    """(caption without its trailing hashtag paragraph, those hashtags without '#').

    _build_caption_for ends a caption with one paragraph of nothing but hashtags. For a
    platform with a real tags field that paragraph belongs in the field. A caption with
    no such paragraph comes back unchanged with no tags.
    """
    head, sep, tail = text.rpartition("\n\n")
    tokens = tail.split()
    if tokens and all(t.startswith("#") and len(t) > 1 for t in tokens):
        return (head.strip() if sep else ""), [t.lstrip("#") for t in tokens]
    return text, []


# Where the footer layout varies per post. Instagram only: it is the one profile people
# scroll as a grid of captions, and Pixelfed's exact layout is pinned by its tests.
VARIED_CAPTION_PLATFORMS = frozenset({"instagram"})


def _caption_variety_enabled(db) -> bool:
    """Settings → Platforms → Instagram → 'Vary the caption layout'. Defaults ON."""
    row = db.execute(
        select(AppConfig).where(AppConfig.key == "caption_variety")
    ).scalar_one_or_none()
    return (row.value if row and row.value else "true").lower() == "true"


def _collabs_enabled(db) -> bool:
    """Settings → Platforms → Instagram → 'Invite tagged performers as collaborators'.
    Defaults ON: it's the highest-leverage reach mechanism available and degrades safely
    (a refused handle is dropped, never a lost post)."""
    row = db.execute(
        select(AppConfig).where(AppConfig.key == "instagram_collabs")
    ).scalar_one_or_none()
    return (row.value if row and row.value else "true").lower() == "true"


def _source_for(post: Post) -> Path:
    """The local file to upload for this post.

    Falls back to the cached 1600px preview when the original has been purged — still
    well above the quality bar for Bluesky and Pixelfed.
    """
    src = Path(post.original_path) if post.original_path else None
    if src and src.exists():
        return src
    preview = storage.preview_path(post.id)
    if preview.exists():
        return preview
    raise RuntimeError(f"no source image for {post.id[:8]} (original purged, no preview cached)")


def _carousel_frames(db, post: Post) -> list[tuple[Path, str | None]]:
    """Local file + alt text per frame, in carousel order — for the platforms that
    upload bytes rather than fetching a URL the way Meta does."""
    return [
        (_source_for(m), (m.alt_text or "").strip() or None)
        for m in carousel_svc.members(db, post.carousel_id)
    ]


def _mark_carousel_member(db, post: Post, cred: PlatformCredential) -> PostPlatform:
    """Park a member's platform row so it reads as handled, not pending."""
    pp = db.get(PostPlatform, (post.id, cred.id))
    if not pp:
        pp = PostPlatform(post_id=post.id, platform_id=cred.id)
        db.add(pp)
    pp.status = carousel_svc.MEMBER_STATUS
    pp.error_message = None
    pp.next_retry_at = None
    return pp


def _ig_collaborators(db, post: Post) -> list[str]:
    """Performers tagged on the post, as Instagram handles.

    An accepted collab puts the photo on the performer's profile and in their followers'
    feeds — the cheapest reach available to a photographer who shoots people with their
    own audiences. Opt out per install via app_config.
    """
    if not _collabs_enabled(db):
        return []
    return [
        p.instagram_handle
        for p in performers_svc.get_post_performers(db, post.id)
        if p.instagram_handle
    ][:instagram.MAX_COLLABORATORS]


def _ig_checkpoint(db, post: Post, cred: PlatformCredential):
    """The post's checkpointed Instagram container, and the function that persists it.

    Every save commits on the spot: the checkpoint must survive the rollback the caller
    does when this attempt fails, and — the reason it exists — it must be on disk before
    media_publish is sent, so a crash mid-publish is answered next time by asking Meta,
    not by publishing again. See instagram._publish_resumable.
    """
    pp = db.get(PostPlatform, (post.id, cred.id))
    checkpoint = instagram.ContainerCheckpoint.from_json(pp.ig_container if pp else None)

    def save(cp) -> None:
        row = db.get(PostPlatform, (post.id, cred.id))
        if row is None:
            row = PostPlatform(post_id=post.id, platform_id=cred.id)
            db.add(row)
        row.ig_container = cp.to_json() if cp else None
        db.commit()

    return checkpoint, save


def _note_recovered(db, post: Post, result: dict) -> None:
    """A retry found the post already live and did not publish it again. Say so on the
    post's timeline: it is the only trace that the earlier attempt's error was a lie."""
    if not result.get("recovered"):
        return
    events.log_event(
        db, post_id=post.id, event_type="instagram_publish_recovered", actor="worker",
        details={"remote_id": result.get("remote_id"), "url": result.get("url"),
                 "note": "an earlier attempt had already published; not published again"},
    )


def _ig_media_identity(frame: Post, wanted: str) -> str:
    """What the image Meta will ingest is made from — the photo and every framing choice
    applied to it. Part of the container fingerprint (instagram.content_fingerprint), so
    a crop edited after a failed attempt isn't published from the old container. Not the
    staged object's key: a re-stage of identical content must not look like an edit."""
    return json.dumps([
        frame.id, frame.sha256, wanted, frame.ig_fit, frame.ig_crop_x, frame.ig_crop_y,
        frame.ig_crop_w, frame.ig_crop_h, frame.ig_crop_ratio, frame.ig_crop_offset,
        frame.ig_focal_x, frame.ig_focal_y,
    ])


def _ig_wanted_ratio(db, frame: Post) -> str:
    floor, ratio_key, _tested = ig_variant.supported_floor(db)
    ratio = (frame.width / frame.height) if frame.width and frame.height else None
    return ig_variant.target_ratio_key(frame, ratio, floor, ratio_key)


def _ig_deferred_url(db, cred: PlatformCredential, frame: Post, *, wanted: str,
                     member: bool = False, force_restage: bool = False):
    """Everything needed to hand Meta a URL for this frame, deferred until a container
    is actually about to be created.

    Returned as a callable (instagram.MediaURL). A resumed container — FINISHED or
    PUBLISHED on Meta's side — never calls it, so recovering a post that is already live
    cannot be blocked by anything here: the original having been purged from disk, R2
    or Flickr being down, a staging upload failing, or the probe. Only a fresh container
    pays for source validation, staging, URL lookup and the probe, in that order.

    When the URL doesn't serve, try once to route around it before spending a Meta call
    on a certain 2207052:

      * re-stage (a new object and a fresh presign, or a new Flickr staging photo),
        which covers an expired signature, a missing object and a CDN hiccup;
      * with R2 in use and no reshaping needed, the Flickr rendition — the path this
        install used before R2, and the one that still works when R2 is the host
        having the bad day;
      * with no R2 and no reshaping, another Flickr rendition size.

    (The reverse of the second — falling back to R2 when a Flickr URL fails — never
    arises: with R2 configured every frame is staged there first.)

    Nothing fetchable → a RETRY-class error that names the unreachable hosts, and no
    container is created.
    """
    def resolve() -> str:
        url = _ig_image_url(db, cred, frame, wanted=wanted, member=member,
                            force_restage=force_restage)
        fallbacks: list[tuple[str, object]] = []
        if r2.configured() or wanted != ig_variant.NATIVE_RATIO_KEY:
            fallbacks.append(("re-staged copy", lambda: ig_variant.ensure_staged(
                db, frame, db.get(PostPlatform, (frame.id, cred.id)), platform_id=cred.id,
                ratio_key=wanted, fit=frame.ig_fit or "crop", offset=frame.ig_crop_offset,
                force=True,
            )[1]))
        if wanted == ig_variant.NATIVE_RATIO_KEY and frame.flickr_photo_id:
            if r2.configured():
                fallbacks.append(("Flickr rendition", lambda: flickr.get_display_image_url(
                    db, frame.flickr_photo_id)))
            else:
                fallbacks.append(("another Flickr size", lambda: flickr.get_display_image_url(
                    db, frame.flickr_photo_id, preference=("Large", "Medium 800"))))
        try:
            return media_probe.first_fetchable(url, fallbacks, kinds=media_probe.IMAGE)
        except media_probe.MediaUnreachable as e:
            raise instagram.InstagramError(
                f"image URL unreachable for {frame.id[:8]} — nothing was sent to "
                f"Instagram: {e}",
                permanent=False,
            ) from e

    return resolve


def _ig_image_url(db, cred: PlatformCredential, frame: Post, *, wanted: str,
                  member: bool = False, force_restage: bool = False) -> str:
    """The public URL Meta should fetch for one frame.

    Meta ingests from a URL rather than an upload, so the bytes have to be somewhere
    public. With R2 configured that is our own bucket and every frame is staged there,
    including ones needing no reshaping — Meta proved unable to fetch from Flickr at all
    on 2026-09-11 while reading the identical bytes from R2, so Flickr is no longer in
    the Instagram path. Without R2 we fall back to the Flickr rendition as before.
    """
    if wanted == ig_variant.NATIVE_RATIO_KEY and not r2.configured():
        if not frame.flickr_photo_id:
            raise instagram.InstagramError(
                f"frame {frame.id[:8]} isn't on Flickr yet — Meta fetches the image from a "
                f"public URL, so it can't be sent until it is.",
            )
        return flickr.get_display_image_url(db, frame.flickr_photo_id)
    pp = db.get(PostPlatform, (frame.id, cred.id))
    if not pp and member:
        pp = _mark_carousel_member(db, frame, cred)
    _staging_id, url = ig_variant.ensure_staged(
        db, frame, pp, platform_id=cred.id,
        ratio_key=wanted,
        fit=frame.ig_fit or "crop", offset=frame.ig_crop_offset, force=force_restage,
    )
    db.commit()
    return url


def _post_instagram_carousel(
    db, cred: PlatformCredential, post: Post, *, caption: str
) -> tuple[str, str | None]:
    """Publish the lead's whole carousel. Returns (remote_id, remote_url).

    Staging ids are committed before the publish attempt, same invariant as the single
    path: a retry after a transient failure reuses the uploads instead of re-staging ten
    photos, and the daily orphan sweep can tell in-flight variants from abandoned ones.
    """
    published_at = datetime.now(timezone.utc).replace(tzinfo=None)
    frames = carousel_svc.members(db, post.carousel_id)
    if len(frames) < carousel_svc.MIN_MEMBERS:
        raise instagram.InstagramError(
            f"carousel {post.carousel_id[:8]} has {len(frames)} frame(s) — it was probably "
            f"ungrouped or deleted underneath the schedule.",
            permanent=True,
        )

    def _build(force: bool) -> list[instagram.CarouselImage]:
        # Deferred: a frame is staged and probed only when its child container is about
        # to be built, so a resumed parent (or resumed children) touch none of it.
        return [
            instagram.CarouselImage(
                url=_ig_deferred_url(db, cred, f, wanted=_ig_wanted_ratio(db, f),
                                     member=f.id != post.id, force_restage=force),
                alt=(f.alt_text or "").strip() or None,
            )
            for f in frames
        ]

    pp = db.get(PostPlatform, (post.id, cred.id))

    def _children() -> list[str]:
        return [c for c in ((pp.carousel_children if pp else "") or "").split(",") if c]

    def _remember(ids: list[str]) -> None:
        """Make the children built so far durable immediately.

        Committed mid-flight on purpose: the caller rolls back the failed attempt, and
        a child that survives the rollback is a frame the next attempt doesn't have to
        spend another fetch on.
        """
        if pp is None:
            return
        pp.carousel_children = ",".join(ids) or None
        db.commit()

    images = _build(False)
    collabs = _ig_collaborators(db, post)
    resume = _children()
    if len(resume) > len(images):
        # Frames were removed from the group since the last attempt; the carried-over
        # children no longer describe this carousel.
        resume = []
        _remember([])
    checkpoint, save_checkpoint = _ig_checkpoint(db, post, cred)
    try:
        result = instagram.post_carousel(
            db=db, images=images, caption=caption, collaborators=collabs,
            resume=resume, on_child=_remember,
            checkpoint=checkpoint, on_checkpoint=save_checkpoint,
            media_identity=json.dumps(
                [_ig_media_identity(f, _ig_wanted_ratio(db, f)) for f in frames]),
        )
    except instagram.InstagramError as e:
        # Same 3:4 probe as the single path. A carousel costs one wasted upload per
        # frame exactly once per install, which is the price of finding out.
        _floor, ratio_key, _tested = ig_variant.supported_floor(db)
        if ratio_key == "3:4" and ig_variant.is_aspect_error(e):
            log.info("carousel %s: Meta rejected 3:4 — recording 4:5 floor and re-staging",
                     post.carousel_id[:8])
            ig_variant.record_floor(db, "4:5")
            # Re-staging gives every frame a new URL, so children built against the old
            # ones are worthless. Start the carousel over.
            _remember([])
            result = instagram.post_carousel(
                db=db, images=_build(True), caption=caption, collaborators=collabs,
                on_child=_remember, on_checkpoint=save_checkpoint,
            )
        else:
            if len(_children()) > len(resume):
                # Got further than last time. The finished children are durable, so this
                # attempt earned its keep and shouldn't spend a try — and the next one
                # wants more spacing than the 1-minute first step of the backoff curve.
                e.made_progress = True
                e.retry_after_seconds = CAROUSEL_RESUME_SECONDS
            raise

    _note_recovered(db, post, result)
    if pp is not None:
        pp.carousel_children = None
    # Every frame staged its own object. The single-photo path cleans up after itself;
    # without this the carousel path leaked one file per frame on every publish — and
    # worse, the rows kept claiming those refs, so the orphan sweep read them as live
    # and would never have reaped them either.
    for frame in frames:
        ig_variant.cleanup_staged(db, db.get(PostPlatform, (frame.id, cred.id)))
    # The same field the single-photo path sets. Without it the column means "posted
    # to Instagram, unless it was a carousel" -- a trap for every later query, and one
    # that silently excluded all three carousels from a reach analysis written against
    # it. The Instagram assist tab reads this too, so a published carousel was still
    # offering to help post it.
    post.posted_to_instagram_at = published_at

    sent = result.get("frames_sent")
    live = result.get("frames_published")
    if live is not None and sent is not None and live != sent:
        # Meta published fewer frames than it was given, without an error. Recorded
        # against the lead so it shows in the post's timeline -- a log line on a box
        # nobody reads is how the 2026-09-14 carousel lost a frame unnoticed for a day.
        log.error("carousel %s: %d of %d frames live", post.carousel_id[:8], live, sent)
        events.log_event(
            db, post_id=post.id, event_type="instagram_frames_dropped", actor="scheduler",
            details={"sent": sent, "published": live,
                     "remote_id": result["remote_id"], "url": result["url"]},
        )
        db.commit()
    log.info("carousel %s published as %s (%d frames sent, %s live)",
             post.carousel_id[:8], result["remote_id"], len(frames),
             live if live is not None else "?")
    return result["remote_id"], result["url"]


def _record_published(
    db, post: Post, cred: PlatformCredential, remote_id, remote_url, fired_at: datetime
) -> None:
    """Commit "this is live" the moment the platform says so, before anything else.

    By the time a publish call returns, the post is public. Every line after it is
    bookkeeping -- collaborator outcomes, staged-image cleanup, timeline events -- and
    all of it is recoverable if lost. The publish is not.

    The old order did that bookkeeping first and committed once at the end, so a crash
    in between (a restart, a deploy, a hung network call to delete the staged image)
    left the post live on the platform with no local record of it. The retry then read
    its own empty table, saw nothing, and published a second copy.

    This does not make publishing exactly-once -- no API here can promise that, and a
    crash between the platform's reply and this commit still loses the record. It
    shrinks the window from "several operations including a network round-trip" to one
    insert.
    """
    pp = db.get(PostPlatform, (post.id, cred.id))
    if not pp:
        pp = PostPlatform(post_id=post.id, platform_id=cred.id)
        db.add(pp)
    pp.status = "posted"
    pp.remote_id = remote_id
    pp.remote_url = remote_url
    pp.posted_at = fired_at
    pp.error_message = None
    pp.next_retry_at = None
    # In the same commit as "posted": clearing the Instagram container checkpoint any
    # earlier would open a window with neither a record nor a checkpoint to recover from.
    # Kept when there is no remote_id — a publish recovered without its media id — because
    # such a row is not protected from a retry (see _record_platform_failure), and the
    # checkpoint is then what stops that retry publishing a second copy.
    if remote_id:
        pp.ig_container = None
    values = dict(status="posted", remote_id=remote_id, remote_url=remote_url,
                  posted_at=fired_at, error_message=None, next_retry_at=None)
    if remote_id:
        values["ig_container"] = None
    proof = insert(PostPlatform).values(post_id=post.id, platform_id=cred.id, **values)
    proof = proof.on_conflict_do_update(
        index_elements=["post_id", "platform_id"], set_=values,
        where=PostPlatform.remote_id.is_(None),
    )
    feed_claim.commit_delivery(db, proof)


def _post_to_platform(db, cred: PlatformCredential, post: Post, fired_at: datetime) -> None:
    """Attempt one platform fanout; persist outcome to post_platforms + activity timeline."""
    text = _build_caption_for(cred.platform, post, db)
    # Prefer AI-generated alt_text (richer + accessibility-tuned); fall back to title +
    # description for posts that pre-date the alt_text field (migration 0014) or where
    # AI generation hasn't been run.
    alt = (post.alt_text or "").strip() or (
        (post.title or "") + ("\n\n" + post.description if post.description else "")
    )

    # Set by the Instagram branch; read by the bookkeeping that now runs after the
    # publish has been recorded.
    collab_sent: list[str] = []
    collab_refused: list[str] = []

    if cred.platform == "bluesky":
        if carousel_svc.is_lead(post):
            result = bluesky.post_thread(
                db=db, frames=_carousel_frames(db, post), text=text
            )
        else:
            result = bluesky.post_photo(db=db, src=_source_for(post), text=text, alt_text=alt)
        remote_id, remote_url = result["at_uri"], result["url"]
    elif cred.platform == "pixelfed":
        if carousel_svc.is_lead(post):
            result = pixelfed.post_thread(
                db=db, frames=_carousel_frames(db, post), text=text
            )
        else:
            result = pixelfed.post_photo(db=db, src=_source_for(post), text=text, alt_text=alt)
        remote_id, remote_url = result["remote_id"], result["url"]
    elif cred.platform == "tumblr":
        # Tumblr tags are their own field, so the hashtag block comes off the caption
        # and goes there instead of sitting in the text as a row of #words.
        body, caption_tags = _split_hashtag_block(text)
        tumblr_tags = _tumblr_tags_for(db, post, caption_tags)
        frames = (
            _carousel_frames(db, post) if carousel_svc.is_lead(post)
            else [(_source_for(post), alt)]
        )
        ig_url = _instagram_link_for(db, post)
        result = tumblr.post_photos(
            db=db, frames=frames, text=body, tags=tumblr_tags,
            source_url=flickr.public_url(db, post.flickr_url),
            instagram_url=ig_url,
        )
        remote_id, remote_url = result["remote_id"], result["url"]
    elif cred.platform == "pinterest":
        # Pinterest has structured title/description/link rather than a blob, so we don't
        # use _build_caption_for's output — we pass the fields directly. Link defaults to the
        # photo's Flickr URL (drives the killer perpetual referral traffic) when present.
        #
        # Pinterest has no @-mention culture, so we skip the mentions block entirely. But
        # the hashtag tokens (performers + venue + show + city) belong in description —
        # we prepend them to the tags string so pinterest.post_pin's existing hashtag
        # builder dedupes against post.tags naturally.
        if not post.flickr_url:
            # The link is the reason to pin at all — it sends Pinterest traffic to the
            # photo's permanent page for years. Pinning without it is still worth doing,
            # but it cannot be added later, so say so rather than lose it quietly.
            log.warning(
                "post %s: pinning without a Flickr link (flickr has not landed)",
                post.id[:8],
            )
        pin_ctx = performers_svc.caption_context_for_post(db, post)
        merged_tags = " ".join(
            [t.lstrip("#") for t in pin_ctx.hashtag_tokens] + ((post.tags or "").split())
        )
        result = pinterest.post_pin(
            db=db,
            # Resolved per platform, not up front: Instagram needs no local file on a
            # resumed container, and must not fail on a purged original. _source_for
            # also catches an original_path pointing at a file that is no longer there.
            src=_source_for(post),
            title=post.title,
            description=caption_text.description_for("pinterest", post),
            tags=merged_tags or None,
            link=flickr.public_url(db, post.flickr_url),
            alt_text=alt,
        )
        remote_id, remote_url = result["remote_id"], result["url"]
    elif cred.platform == "instagram" and carousel_svc.is_lead(post):
        remote_id, remote_url = _post_instagram_carousel(db, cred, post, caption=text)
    elif cred.platform == "instagram":
        # Meta ingests from a public URL rather than an upload, so we hand it the photo's
        # Flickr rendition — the canonical public copy, already up by the time fanout runs.
        # Out-of-range aspect ratios get a crop/pad variant staged as a hidden Flickr
        # photo instead (see services/ig_variant.py), honoring the per-post ig_fit /
        # ig_crop_offset choices from the editor.
        if not post.flickr_photo_id and not r2.configured():
            raise instagram.InstagramError(
                "Instagram needs the photo on Flickr first — Meta fetches the image from a "
                "public URL and FramePost uses the Flickr rendition. Flickr was skipped for "
                "this post.",
                permanent=True,
            )
        floor, ratio_key, floor_tested = ig_variant.supported_floor(db)
        ratio = (post.width / post.height) if post.width and post.height else None

        # With R2 configured every photo is staged in our own bucket, reshaped or not:
        # Meta could not fetch from Flickr at all on 2026-09-11 while reading the same
        # bytes from R2 without complaint. The staging itself happens inside the deferred
        # URL (_ig_deferred_url) — only if a new container is actually needed.
        wanted = ig_variant.target_ratio_key(post, ratio, floor, ratio_key)

        # Co-author the post with the performers already tagged on it (from Lightroom
        # @keywords). An accepted collab puts the photo on the performer's profile and
        # in their followers' feeds — the cheapest reach available to a photographer who
        # shoots people with their own audiences. Opt out per install via app_config.
        collab_handles: list[str] = []
        if _collabs_enabled(db):
            collab_handles = [
                p.instagram_handle
                for p in performers_svc.get_post_performers(db, post.id)
                if p.instagram_handle
            ][:instagram.MAX_COLLABORATORS]

        checkpoint, save_checkpoint = _ig_checkpoint(db, post, cred)
        try:
            result = instagram.post_photo(
                db=db, image_url=_ig_deferred_url(db, cred, post, wanted=wanted),
                caption=text, alt_text=alt, collaborators=collab_handles,
                checkpoint=checkpoint, on_checkpoint=save_checkpoint,
                media_identity=_ig_media_identity(post, wanted),
            )
        except instagram.InstagramError as e:
            # The 3:4 probe: we optimistically assume Meta's 2025 grid change reached the
            # API. The first aspect rejection settles it — record 4:5, regenerate, retry
            # once. Costs one wasted upload exactly once per install.
            if ratio_key == "3:4" and ig_variant.is_aspect_error(e) and ratio is not None \
                    and ratio < instagram.MIN_ASPECT - ig_variant.EPS:
                log.info("post %s: Meta rejected 3:4 — recording 4:5 floor and retrying",
                         post.id[:8])
                ig_variant.record_floor(db, "4:5")
                result = instagram.post_photo(
                    db=db, image_url=_ig_deferred_url(db, cred, post, wanted="4:5",
                                                      force_restage=True),
                    caption=text, alt_text=alt, collaborators=collab_handles,
                    on_checkpoint=save_checkpoint,
                )
            else:
                raise
        else:
            # Only a photo actually cropped to 3:4 proves Meta takes 3:4. (This used to
            # key off "something was staged", which with R2 is every photo — including
            # landscapes that say nothing about the portrait floor.)
            if wanted == "3:4" and not floor_tested:
                ig_variant.record_floor(db, "3:4")

        _note_recovered(db, post, result)
        remote_id, remote_url = result["remote_id"], result["url"]
        collab_sent = result.get("collaborators") or []
        collab_refused = result.get("collaborators_rejected") or []
    else:
        raise RuntimeError(f"unsupported platform: {cred.platform}")

    # The post is public from here. Make that durable before anything that could fail.
    _record_published(db, post, cred, remote_id, remote_url, fired_at)

    if cred.platform == "instagram":
        if collab_sent or collab_refused:
            events.log_event(
                db, post_id=post.id, event_type="instagram_collab", actor="worker",
                details={"invited": collab_sent, "rejected": collab_refused},
            )
            performers_svc.record_collab_outcome(
                db, post_id=post.id, sent=collab_sent, rejected=collab_refused,
            )
            if collab_refused:
                log.warning(
                    "post %s: IG collab handles refused (private/invalid): %s",
                    post.id[:8], collab_refused,
                )
        # Feeds the manual engagement tracker + the assist tab's "already posted" state.
        post.posted_to_instagram_at = fired_at
        # Staging variant served its purpose — pull it off Flickr (sweep catches
        # stragglers). A network call, and the likeliest thing here to hang or throw,
        # which is exactly why it now runs after the publish has been recorded. Keyed off
        # the row rather than this attempt: staging is deferred, so a resumed container
        # may be publishing an object an EARLIER attempt staged. A no-op when none is.
        ig_variant.cleanup_staged(db, db.get(PostPlatform, (post.id, cred.id)))

    cred.last_success_at = fired_at
    # A channel that just published is demonstrably authorised again.
    cred.auth_status, cred.auth_error, cred.auth_flagged_at = "ok", None, None
    cred.last_error = None

    events.log_event(
        db,
        post_id=post.id,
        event_type=f"{cred.platform}_uploaded",
        actor="worker",
        details={"remote_id": remote_id, "url": remote_url, "account": cred.account_name},
    )
    log.info("post %s posted to %s as %s", post.id[:8], cred.platform, remote_id)


def _parse_target_platforms(post: Post) -> list[str] | None:
    """Read post.target_platforms as a list of platform names. None = use defaults."""
    if not post.target_platforms:
        return None
    try:
        import json
        parsed = json.loads(post.target_platforms)
        if isinstance(parsed, list):
            return [str(x) for x in parsed]
    except (TypeError, ValueError):
        log.warning("post %s: malformed target_platforms %r — falling back to defaults",
                    post.id[:8], post.target_platforms)
    return None


def _reconcile_post_status(db, post: Post, *, fired_at: datetime) -> None:
    """Reconcile a delivery without concealing a missing Flickr archive.

    There is no persisted 'partial' status in FramePost. Keep the existing failed
    vocabulary for an exhausted archive upload; per-platform rows show the successful
    destinations. Pending Flickr retries likewise stay pending so the worker finds them.
    """
    targets = _parse_target_platforms(post)
    if (targets is None or "flickr" in targets) and not post.flickr_photo_id:
        return
    if post.status != "failed":
        return
    delivered = db.execute(
        select(PostPlatform.post_id)
        .where(PostPlatform.post_id == post.id, PostPlatform.status == "posted")
        .limit(1)
    ).first()
    if not delivered:
        return

    late = post.scheduled_at is not None and post.scheduled_at < (fired_at - LATE_THRESHOLD)
    post.status = "late" if late else "posted"
    post.posted_at = post.posted_at or fired_at
    post.updated_at = fired_at
    events.log_event(
        db,
        post_id=post.id,
        event_type="status_reconciled",
        actor="worker",
        details={
            "from": "failed",
            "to": post.status,
            "reason": "flickr failed but another destination published",
        },
    )
    db.commit()
    log.info("post %s: flickr failed but it published elsewhere — status now %s",
             post.id[:8], post.status)


def fanout_to_platforms(
    db,
    post: Post,
    *,
    fired_at: datetime,
    targets: list[str] | None = None,
) -> None:
    """Fire non-Flickr platforms. If targets is None, use every connected default_target=1
    platform. If targets is a list, post only to platforms in that list (and skip Flickr,
    which is handled in the main fire path).

    Per-platform failures are isolated — they record into post_platforms with status='failed'
    but don't raise upward. Flickr is not a precondition: it may have succeeded, been
    skipped, or failed. Each destination stands on its own, so one platform being down
    neither delays nor cancels the rest.

    The one thing Flickr contributes here is Pinterest's `link`, which points at the
    Flickr page. When Flickr has not landed the pin is still created, without the link,
    and that is logged — a degraded pin beats no pin, and a pin cannot be given its link
    afterwards.
    """
    if targets is None:
        creds = db.execute(
            select(PlatformCredential).where(
                PlatformCredential.platform.in_(
                    ("bluesky", "pixelfed", "pinterest", "instagram", "tumblr")),
                PlatformCredential.default_target == 1,
            )
        ).scalars().all()
    else:
        wanted = {p for p in targets if p != "flickr"}
        if not wanted:
            return
        creds = db.execute(
            select(PlatformCredential).where(
                PlatformCredential.platform.in_(wanted),
            )
        ).scalars().all()
    targets_creds = creds  # rename for clarity below
    if not targets_creds:
        return

    # A repost may recover failed destinations, but successes are still live.
    # Never send a destination that already has a posted row.
    already_posted_ids = {
        row.platform_id for row in db.execute(
            select(PostPlatform).where(
                PostPlatform.post_id == post.id,
                PostPlatform.status == "posted",
            )
        ).scalars().all()
    }

    # Persist every first-attempt destination before dispatch. If a claim or its
    # release fails, later destinations already exist for retry/stranded recovery.
    eligible = [(c.id, c.platform) for c in targets_creds
                if c.access_token and c.id not in already_posted_ids]
    for cred_id, platform in eligible:
        if platform in carousel_svc.CAROUSEL_PLATFORMS and carousel_svc.is_member(post):
            continue
        db.execute(insert(PostPlatform).values(
            post_id=post.id, platform_id=cred_id, next_retry_at=fired_at,
        ).on_conflict_do_nothing(index_elements=["post_id", "platform_id"]))
    db.commit()
    post_id = post.id
    for cred_id, platform in eligible:
        try:
            cred = db.get(PlatformCredential, cred_id)
            if platform in carousel_svc.CAROUSEL_PLATFORMS and carousel_svc.is_member(post):
                _mark_carousel_member(db, post, cred)
                db.commit()
                continue
            _attempt_platform(db, cred, post, fired_at, retry_failed=True)
        except feed_claim.ClaimLost:
            raise
        except Exception:
            db.rollback()
            log.exception("post %s: %s attempt failed; continuing fanout", post_id[:8], platform)
            # Failed rows are explicitly eligible in fanout, too. If claiming one
            # failed before sending, leave it retryable. Pending ambiguous attempts
            # retain their checkpoint/claim and are handled by the stranded sweep.
            try:
                db.execute(update(PostPlatform).where(
                    PostPlatform.post_id == post_id, PostPlatform.platform_id == cred_id,
                    PostPlatform.status == "failed", PostPlatform.remote_id.is_(None),
                    feed_claim.available(PostPlatform, feed_claim.now_utc()),
                ).values(status="pending", next_retry_at=fired_at))
                db.commit()
            except feed_claim.ClaimLost:
                raise
            except Exception:
                db.rollback()
                log.exception("post %s: could not queue %s recovery", post_id[:8], platform)


def _attempt_platform(db, cred, post, fired_at, *, retry_failed=False):
    previous = db.get(PostPlatform, (post.id, cred.id))
    if (previous and previous.publish_claim_token and previous.next_retry_at is None
            and previous.publish_claimed_at
            and previous.publish_claimed_at < feed_claim.now_utc() - feed_claim.STALE_AFTER
            and cred.platform != "instagram"):
        # These adapters cannot ask whether an interrupted send succeeded. Preserve
        # the sweep's manual-review rule even when Flickr's retry re-enters fanout.
        _flag_needs_review(db, post, cred, previous)
        db.commit()
        return
    claim = feed_claim.platform_claim(db, post.id, cred.id,
                                      recoverable=cred.platform == "instagram",
                                      retry_failed=retry_failed)
    if claim is None:
        return
    try:
        with claim:
            # A crash must go through the stranded-row recovery policy, not an old
            # retry timer. IG resumes its checkpoint; other ambiguous sends need review.
            pp = db.get(PostPlatform, (post.id, cred.id))
            pp.status = "pending"
            pp.next_retry_at = None
            db.commit()
            try:
                _post_to_platform(db, cred, post, fired_at)
                db.commit()
            except feed_claim.ClaimLost:
                raise
            except Exception as e:  # noqa: BLE001
                db.rollback()
                _record_platform_failure(db, post, cred, e)
    except feed_claim.ClaimLost:
        db.rollback()
        log.warning("platform attempt lost its claim; leaving the new owner alone")


def _record_platform_failure(
    db, post: Post, cred: PlatformCredential, err: Exception
) -> None:
    """Persist a fanout failure to post_platforms + activity timeline. Decides whether the
    failure is retryable (transient + retries left) or permanent (4xx-class or attempts
    exhausted). Caller has already rolled back the failed transaction."""
    failure = publish_errors.classify(cred.platform, err)
    permanent = not failure.retryable
    log.warning("post %s: %s fanout failed [%s]: %s",
                post.id[:8], cred.platform, failure.category.value, err)
    try:
        refreshed_cred = db.get(PlatformCredential, cred.id)
        pp = db.get(PostPlatform, (post.id, cred.id))
        if pp is not None and pp.status == "posted" and pp.remote_id:
            # The platform published and _record_published committed it; what failed was
            # the bookkeeping afterwards. Marking this failed would schedule a retry, and
            # the retry would publish a second copy of a post that is already live --
            # which is the exact failure the early commit exists to prevent.
            log.warning(
                "post %s: %s published as %s but post-publish bookkeeping failed: %s",
                post.id[:8], cred.platform, pp.remote_id, err,
            )
            events.log_event(
                db, post_id=post.id, event_type=f"{cred.platform}_bookkeeping_failed",
                actor="worker",
                details={"remote_id": pp.remote_id, "error": redact.clip(str(err), 400)},
            )
            db.commit()
            return
        if not pp:
            pp = PostPlatform(post_id=post.id, platform_id=cred.id)
            db.add(pp)
        # An attempt that got further than the one before it doesn't spend a try. Only
        # a platform that can make durable partial progress sets this (today: Instagram
        # carousels, whose finished child containers survive the rollback), so the
        # attempt budget still bounds anything that is merely failing over and over.
        if not getattr(err, "made_progress", False):
            pp.retry_count = (pp.retry_count or 0) + 1
        pp.error_message = redact.clip(str(err), 1000)
        max_attempts = retry.max_attempts(db)
        # Same invariant as the Flickr path: a retry we can't schedule is exhaustion.
        after = getattr(err, "retry_after_seconds", None)
        if permanent:
            nxt = None
        elif after:
            # The platform named its own cooldown; the shared backoff curve knows
            # nothing about per-platform rate limits.
            nxt = (datetime.now(timezone.utc) + timedelta(seconds=int(after))).replace(tzinfo=None)
        else:
            nxt = retry.next_retry_at(db, max(1, pp.retry_count))
        exhausted = permanent or pp.retry_count >= max_attempts or nxt is None
        pp.status = "failed" if exhausted else "pending"
        pp.error_message = f"{failure.user_message} ({redact.clip(str(err), 400)})"[:1000]
        pp.next_retry_at = None if exhausted else nxt
        if refreshed_cred:
            refreshed_cred.last_error = redact.clip(str(err), 500)
            if failure.requires_reauth:
                # No number of retries fixes a revoked grant or a missing scope. Park
                # the channel so the health banner can ask for a reconnect instead of
                # this failing quietly every night.
                refreshed_cred.auth_status = "reauth_required"
                refreshed_cred.auth_error = failure.user_message
                refreshed_cred.auth_flagged_at = datetime.now(timezone.utc).replace(tzinfo=None)
                log.error("%s needs reconnecting: %s", cred.platform, failure.user_message)
        events.log_event(
            db,
            post_id=post.id,
            event_type=f"{cred.platform}_failed",
            actor="worker",
            details={
                "attempt": pp.retry_count,
                "max_attempts": max_attempts,
                "permanent": permanent,
                "category": failure.category.value,
                "user_message": failure.user_message,
                "error": redact.clip(str(err), 500),
            },
        )
        db.commit()
    except Exception:
        log.exception("post %s: failed to record %s failure", post.id[:8], cred.platform)
        db.rollback()


def retry_due_platform_posts() -> None:
    """Pick up post_platforms rows whose retry timer has elapsed and try them again.

    Mirrors the Flickr retry logic: each tick scans for status='pending' rows on already-fired
    posts where next_retry_at <= now. Backoff schedule is the same retry.next_retry_at curve
    used for Flickr, so users see consistent behavior.

    'failed' counts as already-fired. It means Flickr gave up, which says nothing about
    whether Instagram deserves another attempt -- and excluding it stranded those rows
    permanently: the post could never leave 'failed' precisely because the retry that
    would have rescued it was filtered out by being 'failed'.
    """
    db = SessionLocal()
    try:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        rows = db.execute(
            select(PostPlatform, Post, PlatformCredential)
            .join(Post, Post.id == PostPlatform.post_id)
            .join(PlatformCredential, PlatformCredential.id == PostPlatform.platform_id)
            .where(
                PostPlatform.status == "pending",
                PostPlatform.next_retry_at.is_not(None),
                PostPlatform.next_retry_at <= now,
                Post.status.in_(("posted", "late", "failed")),
            )
        ).all()
        if not rows:
            return

        for pp, post, cred in rows:
            if not cred.access_token:
                continue
            _attempt_platform(db, cred, post, now)
            _reconcile_post_status(db, post, fired_at=now)
    except Exception:
        log.exception("retry_due_platform_posts failed")
        db.rollback()
    finally:
        db.close()


# How long a fired post's platform row may sit 'pending' with no retry time before the
# sweep decides the attempt that owned it died. Far longer than any live attempt (a reel
# transcode polls for eight minutes; a photo publish is seconds), so the sweep never
# races a publish still in flight.
STRANDED_AFTER = timedelta(minutes=30)


def requeue_stranded(db, *, now: datetime | None = None) -> int:
    """Give a retry time to platform rows a crash left 'pending' with none.

    retry_due_platform_posts only picks up rows with next_retry_at set, and the failure
    recorder is what sets it — so an attempt killed mid-publish (deploy, OOM, restart)
    after it created the row (staging, the container checkpoint) but before it recorded
    anything leaves the row pending forever, invisible to every retry.

    Deliberately narrow:
      * the post has fired (posted/late/failed — fanout has run), and not recently;
      * the row is pending, has no retry time, and carries no sign of a publish
        (no remote_id, no posted_at). A carousel member is never pending, and is
        skipped regardless;
      * only INSTAGRAM rows are requeued. The retry path asks Meta about the
        checkpointed container before doing anything, and a row with no checkpoint
        means no container was ever created — nothing can have gone live. Bluesky,
        Pixelfed and Pinterest have no such question to ask: the crash may have come
        after the post went live, and a retry would post it twice. Those rows are left
        alone and flagged once ({platform}_needs_review) for the photographer to
        decide — check the profile, then retry or dismiss.
    """
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    rows = db.execute(
        select(PostPlatform, Post, PlatformCredential)
        .join(Post, Post.id == PostPlatform.post_id)
        .join(PlatformCredential, PlatformCredential.id == PostPlatform.platform_id)
        .where(
            PostPlatform.status == "pending",
            PostPlatform.next_retry_at.is_(None),
            feed_claim.available(PostPlatform, now),
            feed_claim.available(Post, now),
            PostPlatform.remote_id.is_(None),
            PostPlatform.posted_at.is_(None),
            Post.status.in_(("posted", "late", "failed")),
            Post.updated_at <= now - STRANDED_AFTER,
        )
    ).all()
    requeued = 0
    for pp, post, cred in rows:
        if carousel_svc.is_member(post):
            continue
        if cred.platform != "instagram":
            _flag_needs_review(db, post, cred, pp)
            continue
        # Recheck at UPDATE time: an attempt can win its claim after the SELECT.
        won = db.execute(update(PostPlatform).where(
            PostPlatform.post_id == post.id, PostPlatform.platform_id == cred.id,
            PostPlatform.status == "pending", PostPlatform.next_retry_at.is_(None),
            feed_claim.available(PostPlatform, now),
        ).values(next_retry_at=now).execution_options(synchronize_session=False)).rowcount
        if not won:
            continue
        db.expire(pp)
        events.log_event(
            db, post_id=post.id, event_type=f"{cred.platform}_requeued", actor="worker",
            details={"reason": "left pending with no retry time — the attempt that owned "
                               "it did not finish",
                     "container_checkpoint": bool(pp.ig_container)},
        )
        log.warning("post %s: %s row stranded pending with no retry time — requeued%s",
                    post.id[:8], cred.platform,
                    " (will check its checkpointed container first)" if pp.ig_container else "")
        requeued += 1
    db.commit()
    return requeued


def _flag_needs_review(db, post: Post, cred: PlatformCredential, pp: PostPlatform) -> None:
    """Say once, on the post's timeline, that this row needs a human. Idempotent by the
    event itself, so the 15-minute sweep doesn't restate it every pass."""
    event_type = f"{cred.platform}_needs_review"
    already = db.execute(
        select(PostEvent.id).where(PostEvent.post_id == post.id,
                                   PostEvent.event_type == event_type).limit(1)
    ).first()
    if already:
        return
    pp.error_message = (
        f"{cred.platform.title()}: an attempt was interrupted and may or may not have "
        "published. Check the profile, then retry or dismiss — it won't be retried "
        "automatically, to avoid posting twice."
    )
    events.log_event(
        db, post_id=post.id, event_type=event_type, actor="worker",
        details={"reason": "left pending with no retry time after an interrupted "
                           "attempt; outcome unknown, not retried automatically"},
    )
    log.warning("post %s: %s row stranded pending — outcome unknown, flagged for review "
                "rather than retried", post.id[:8], cred.platform)


def requeue_stranded_platform_rows() -> None:
    db = SessionLocal()
    try:
        requeue_stranded(db)
    except Exception:  # noqa: BLE001
        log.exception("stranded-row sweep failed")
        db.rollback()
    finally:
        db.close()


def submit_due_groups() -> None:
    """Process pending group submissions for posts that have already landed on Flickr.

    A submission is due when:
      - status='pending'
      - parent post is in posted/late
      - next_retry_at is null or <= now
    """
    db = SessionLocal()
    try:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        max_attempts = retry.max_attempts(db)

        rows = db.execute(
            select(PostGroup, Post, Group)
            .join(Post, Post.id == PostGroup.post_id)
            .join(Group, Group.id == PostGroup.group_id)
            .where(
                PostGroup.status == "pending",
                Post.status.in_(("posted", "late")),
                Post.flickr_photo_id.is_not(None),
                (PostGroup.next_retry_at.is_(None)) | (PostGroup.next_retry_at <= now),
            )
            # Oldest post first: when a group's throttle is the binding constraint the
            # backlog should drain in the order it was shot, not by row id.
            .order_by(Post.posted_at.asc(), PostGroup.id.asc())
        ).all()

        # One quota read per group, then spent down locally across this pass.
        quota: dict[str, int | None] = {}

        for pg, post, group in rows:
            if not group.flickr_group_id:
                pg.status = "failed"
                pg.error_message = "no flickr_group_id configured"
                events.log_event(
                    db,
                    post_id=post.id,
                    event_type="group_rejected",
                    actor="worker",
                    details={"group": group.name, "reason": "no flickr_group_id"},
                )
                continue

            if group.id not in quota:
                quota[group.id] = group_throttle.remaining(db, group, now)
            allowance = quota[group.id]
            if allowance is not None and allowance <= 0:
                # Not a failure -- the group's published throttle is spent for this
                # window. Defer to when the oldest submission ages out and leave
                # retry_count alone, so waiting never consumes the error budget.
                pg.next_retry_at = group_throttle.next_slot_at(db, group, now)
                log.debug(
                    "group %s throttled; post %s deferred to %s",
                    group.name, post.id[:8], pg.next_retry_at,
                )
                continue

            try:
                flickr.rest_call(
                    db,
                    "flickr.groups.pools.add",
                    group_id=group.flickr_group_id,
                    photo_id=post.flickr_photo_id,
                )
                pg.status = "submitted"
                pg.submitted_at = now
                pg.error_message = None
                pg.next_retry_at = None
                events.log_event(
                    db,
                    post_id=post.id,
                    event_type="group_submitted",
                    actor="worker",
                    details={"group": group.name, "flickr_group_id": group.flickr_group_id},
                )
                if allowance is not None:
                    quota[group.id] = allowance - 1
                log.info("post %s submitted to group %s", post.id[:8], group.name)
            except Exception as e:  # noqa: BLE001
                msg = str(e)
                if getattr(e, "code", None) in FLICKR_SUBMISSION_ALREADY_DONE:
                    pg.status = "submitted"
                    pg.submitted_at = now
                    pg.error_message = None
                    pg.next_retry_at = None
                    events.log_event(
                        db,
                        post_id=post.id,
                        event_type="group_submitted",
                        actor="worker",
                        details={"group": group.name, "already_present": True,
                                 "flickr_code": getattr(e, "code", None)},
                    )
                    log.info("post %s already handled by group %s (%s)",
                             post.id[:8], group.name, msg)
                    continue

                if getattr(e, "code", None) == FLICKR_GROUP_THROTTLED:
                    # Flickr says the quota is spent while our own window thought there
                    # was room -- remaining() counts successes, so refusals leave it
                    # looking open. Believe Flickr, wait out a slot, and spend no part
                    # of the retry budget: waiting is not failing.
                    pg.next_retry_at = group_throttle.throttled_until(group, now)
                    pg.error_message = None
                    events.log_event(
                        db,
                        post_id=post.id,
                        event_type="group_throttled",
                        actor="worker",
                        details={"group": group.name,
                                 "retry_at": pg.next_retry_at.isoformat()},
                    )
                    log.info("post %s: %s quota spent, deferring to %s",
                             post.id[:8], group.name, pg.next_retry_at)
                    continue

                permanent = isinstance(e, flickr.FlickrError) and e.permanent
                pg.retry_count = (pg.retry_count or 0) + 1
                pg.error_message = msg
                events.log_event(
                    db,
                    post_id=post.id,
                    event_type="group_rejected" if permanent else "flickr_failed",
                    actor="worker",
                    details={
                        "action": "submit_to_group",
                        "group": group.name,
                        "attempt": pg.retry_count,
                        "permanent": permanent,
                        "error": msg,
                    },
                )
                if permanent or pg.retry_count >= max_attempts:
                    pg.status = "failed"
                    pg.next_retry_at = None
                else:
                    pg.next_retry_at = retry.next_retry_at(db, pg.retry_count)
        db.commit()
    except Exception:
        log.exception("submit_due_groups failed")
        db.rollback()
    finally:
        db.close()


def daily_flickr_sync() -> None:
    """Refresh albums + recent-photos cache + engagement snapshots."""
    db = SessionLocal()
    try:
        try:
            flickr_sync.sync_albums(db)
        except Exception:
            log.exception("daily album sync failed")

        try:
            for name, before, after in group_throttle.sync_throttles(
                db, rest_call=flickr.rest_call
            ):
                log.info("group throttle %s: %s -> %s", name, before, after)
        except Exception:
            log.exception("group throttle sync failed")
        try:
            flickr_sync.sync_recent_photos(db)
        except Exception:
            log.exception("daily photo sync failed")
        # Unified comments + engagement sync across Flickr, Bluesky, Pixelfed. Replaces the
        # old Flickr-only engagement.sync() call — that path still works since
        # comments.sync_all() also writes to flickr_engagement for analytics back-compat.
        try:
            comments_sync.sync_all(db)
        except Exception:
            log.exception("comments+engagement sync failed")
    finally:
        db.close()


def weekly_trending_refresh() -> None:
    """Refresh trending tags from Flickr for the configured seed tags. Mondays 02:00 UTC."""
    db = SessionLocal()
    try:
        try:
            trending.refresh(db)
        except Exception:
            log.exception("weekly trending refresh failed")
    finally:
        db.close()


def daily_instagram_token_refresh() -> None:
    """Keep the Instagram long-lived token alive even through quiet stretches — lazy
    refresh inside post_photo only fires when something is actually being posted."""
    db = SessionLocal()
    try:
        instagram.refresh_stale_token(db)
    except Exception:
        log.exception("daily instagram token refresh failed")
    finally:
        db.close()


def pre_post_connection_check() -> None:
    """Verify the connections the next ~90 minutes of posts will use, an hour ahead.

    Warn-only by construction: see services/connection_check. Its own session and its
    own try, so a check that throws can neither touch a publish nor stop the worker.
    """
    db = SessionLocal()
    try:
        from services import connection_check

        out = connection_check.run(db)
        if out:
            log.info("pre-post connection check: %s", out)
    except Exception:  # noqa: BLE001
        log.exception("pre-post connection check failed")
        db.rollback()
    finally:
        db.close()


def daily_cleanup() -> None:
    """Daily cron job — runs at app_config.cleanup_time (default 03:00 UTC):
       1. SQLite hot backup to /mnt/photo-data/backup/.
       2. Rotate backups (7 daily / 4 weekly / 3 monthly).
       3. Purge originals for posts past retention.
       4. WAL checkpoint.
       Mirror last_backup into app_config so /health + Settings → System reflect it.
    """
    db = SessionLocal()
    try:
        try:
            b = backup.run_backup()
            _set_config("last_backup", b.created_at.isoformat())
            log.info("daily backup: %s (%d bytes)", b.name, b.size_bytes)
        except Exception:
            log.exception("daily backup failed")

        try:
            deleted = backup.rotate_backups()
            if deleted:
                log.info("daily backup rotation: deleted %s", deleted)
        except Exception:
            log.exception("backup rotation failed")

        try:
            n = cleanup.purge_expired_originals(db)
            log.info("daily cleanup: purged %d original(s)", n)
        except Exception:
            log.exception("original purge failed")
            db.rollback()

        try:
            n = cleanup.purge_expired_reels(db)
            log.info("daily cleanup: purged %d reel mp4(s)", n)
        except Exception:
            log.exception("reel purge failed")
            db.rollback()

        try:
            ig_variant.purge_orphans(db)
        except Exception:
            log.exception("ig_variant orphan sweep failed")
            db.rollback()

        try:
            cleanup.scan_orphans(db)
        except Exception:
            log.exception("disk/DB orphan scan failed")
            db.rollback()

        try:
            backup.wal_checkpoint()
        except Exception:
            log.exception("WAL checkpoint failed")
    finally:
        db.close()


def fill_missing_alt_text_job() -> None:
    """15-min sweep: AI alt text for any post missing it (new imports + back catalog)."""
    db = SessionLocal()
    try:
        alt_text_svc.fill_missing_alt_text(db)
    except Exception:
        log.exception("alt-text sweep failed")
        db.rollback()
    finally:
        db.close()


def _read_cron_time(key: str, default: str) -> tuple[int, int]:
    db = SessionLocal()
    try:
        row = db.execute(select(AppConfig).where(AppConfig.key == key)).scalar_one_or_none()
        raw = (row.value if row else default) or default
        h, m = raw.split(":")
        return int(h), int(m)
    finally:
        db.close()


def main() -> int:
    cleanup_h, cleanup_m = _read_cron_time("cleanup_time", "03:00")
    flickr_h, flickr_m = _read_cron_time("flickr_sync_time", "04:00")

    scheduler = BlockingScheduler(
        jobstores={"default": MemoryJobStore()},
        timezone="UTC",
    )

    scheduler.add_job(heartbeat, "interval", minutes=1, id="heartbeat",
                      next_run_time=datetime.now(timezone.utc))
    scheduler.add_job(sample_disk_usage, "interval", minutes=5, id="sample_disk_usage",
                      next_run_time=datetime.now(timezone.utc))
    scheduler.add_job(fire_due_posts, "interval", minutes=1, id="fire_due_posts")
    scheduler.add_job(submit_due_groups, "interval", minutes=1, id="submit_due_groups")
    scheduler.add_job(retry_due_platform_posts, "interval", minutes=1, id="retry_platform_posts")
    scheduler.add_job(requeue_stranded_platform_rows, "interval", minutes=15,
                      id="requeue_stranded_platform_rows")
    # Every 5 minutes, not every 1: a reel publish can occupy the worker for minutes
    # while Meta transcodes, and there is no value in queueing up passes behind it.
    scheduler.add_job(publish_due_reels, "interval", minutes=5, id="publish_due_reels")
    scheduler.add_job(daily_flickr_sync, "cron", hour=flickr_h, minute=flickr_m, id="daily_flickr_sync")
    scheduler.add_job(daily_instagram_token_refresh, "cron", hour=5, minute=30,
                      id="instagram_token_refresh")
    # Every 15 minutes against a 90-minute lookahead: each upcoming post is covered by
    # several passes, and a pass costs at most one call per platform (none when the
    # connection was proven in the last hour).
    scheduler.add_job(pre_post_connection_check, "interval", minutes=15,
                      id="pre_post_connection_check")
    scheduler.add_job(daily_cleanup, "cron", hour=cleanup_h, minute=cleanup_m, id="daily_cleanup")
    scheduler.add_job(fill_missing_alt_text_job, "interval", minutes=15, id="fill_missing_alt_text")
    scheduler.add_job(weekly_trending_refresh, "cron", day_of_week="mon", hour=2, minute=0,
                      id="weekly_trending_refresh")
    scheduler.add_job(
        watcher.reconcile,
        "interval",
        seconds=30,
        id="reconcile_watch_folder",
        next_run_time=datetime.now(timezone.utc),
    )

    def _shutdown(signum, _frame):
        log.info("Worker shutting down (signal %s)", signum)
        watcher.stop()
        scheduler.shutdown(wait=False)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    log.info("Worker starting — heartbeat 1m; cleanup %02d:%02d UTC; flickr sync %02d:%02d UTC",
             cleanup_h, cleanup_m, flickr_h, flickr_m)
    scheduler.start()
    return 0


if __name__ == "__main__":
    sys.exit(main())
