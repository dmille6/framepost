"""Cross-platform analytics helpers.

Everything reads `engagement_snapshots` — the append-only per-(post, platform) series
— so Flickr, Bluesky, Pixelfed, and Instagram are all first-class. The legacy
`flickr_engagement` table is left alone for back-compat but is no longer a source.

Three ideas drive the shape of this module:

1. WINDOWS, NOT LIFETIME. Posts scatter across 12 months, so a post from January has
   had six more months to accumulate than one from July. Ranking on lifetime totals
   just ranks by age. `window_value` picks the snapshot nearest `posted_at + window`
   (within a tolerance) so posts are compared at the same age.

2. RATES, NOT JUST COUNTS. "500 views" means little; "saves per 1k reached" says
   whether the photo made someone act. Rates are only computed where the platform
   actually reports the denominator.

3. MEDIANS + MINIMUM SAMPLES. One viral frame would otherwise crown a performer
   forever. Rankings use medians and carry their sample size so the UI can mute or
   flag thin evidence.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Any, Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from models import (
    AccountStat, EngagementSnapshot, Performer, PlatformCredential, Post,
    PostCollaborator, PostPlatform,
)

PLATFORMS = ("flickr", "bluesky", "pixelfed", "instagram", "pinterest", "tumblr")

# Below this many posts a ranking is presented as provisional rather than a finding.
MIN_SAMPLE = 5

# How far from the ideal window boundary a snapshot may sit and still count. The sync
# runs daily, so a "48h" reading is realistically 36-60h old — label it honestly
# rather than pretending to precision we don't have.
WINDOW_TOLERANCE = timedelta(hours=18)

WINDOWS = {"24h": timedelta(hours=24), "48h": timedelta(hours=48), "7d": timedelta(days=7)}


@dataclass
class Sample:
    """One post's engagement on one platform, at a chosen age."""
    post: Post
    platform: str
    posted_at: datetime
    likes: int
    comments: int
    views: int
    reposts: int
    reach: int | None
    saves: int | None
    shares: int | None
    profile_visits: int | None
    follows: int | None
    # How old the reading actually is. Snapshots are taken daily, so a "24h" figure is
    # sourced from whatever reading sits nearest that mark -- reporting the real age
    # stops the label implying a precision the sampling cannot deliver. Last because a
    # defaulted dataclass field cannot precede undefaulted ones.
    age_hours: float | None = None

    @property
    def quality(self) -> float:
        """Per-platform weighting of the actions that actually signal reach-worthiness.

        Deliberately NOT one universal score: a Flickr fave and an Instagram save mean
        very different things. Saves/shares/follows outrank likes because they are
        costly actions; views and reach are context, not score.
        """
        if self.platform == "instagram":
            return (
                (self.saves or 0) * 5
                + (self.shares or 0) * 4
                + (self.follows or 0) * 6
                + (self.profile_visits or 0) * 2
                + self.comments * 3
                + self.likes
            )
        if self.platform == "flickr":
            return self.likes + self.comments * 3
        return self.likes + self.reposts * 3 + self.comments * 3

    def rate(self, metric: str) -> float | None:
        """Per-1000-reached rate for an action, or None when reach isn't reported."""
        if not self.reach:
            return None
        val = getattr(self, metric, None)
        if val is None:
            return None
        return round(val / self.reach * 1000, 1)


def _platform_posted_at(db: Session, post: Post, platform: str) -> datetime | None:
    """When THIS platform actually got the post. Post.posted_at is the Flickr fire
    time; a retried Bluesky post can be hours later, which would skew time-of-day
    analysis if we used the Flickr timestamp for everything."""
    if platform == "flickr":
        return post.posted_at
    row = db.execute(
        select(PostPlatform.posted_at)
        .join(PlatformCredential, PlatformCredential.id == PostPlatform.platform_id)
        .where(PostPlatform.post_id == post.id, PlatformCredential.platform == platform)
    ).scalars().first()
    return row or post.posted_at


def collect_samples(
    db: Session,
    *,
    platform: str | None = None,
    window: str | None = None,
    include_boosted: bool = False,
) -> list[Sample]:
    """One Sample per (post, platform).

    Instagram readings of paid-boosted posts (Post.ig_boosted_at) are left out unless
    include_boosted is set. Every consumer here -- leaderboards, time-of-day, reach
    rates, the learned posting hours -- is asking what the photograph and the schedule
    earned on their own; a boosted post answers what the ad budget earned, and a few of
    them are enough to crown a performer or an hour. Only the Instagram series is
    dropped: the same post's Bluesky or Flickr readings were never boosted.

    window=None uses the latest snapshot (lifetime). A named window picks the snapshot
    closest to posted_at + window, skipping posts that have not yet lived through the
    window and posts without a reading near it — so a 48h ranking never silently mixes
    in lifetime numbers or numbers from a post published this morning.

    Readings are daily, so "nearest" can be several hours off the mark. Sample.age_hours
    carries how far, and summarize() reports the median, because a 24h figure drawn from
    a 19h reading should say so rather than round itself into a claim.
    """
    # Reel snapshots hang off the reel's COVER post with reel_id set. Without this
    # filter a cover photo that also has its own Instagram post would have both series
    # collapsed into one, and the "latest snapshot" for it could be either -- which is
    # the kind of wrong that never announces itself. Reel analytics reads them by
    # reel_id instead; see services/comments.sync_instagram_reels.
    q = (
        select(EngagementSnapshot, Post)
        .join(Post, Post.id == EngagementSnapshot.post_id)
        .where(EngagementSnapshot.reel_id.is_(None))
    )
    if platform:
        q = q.where(EngagementSnapshot.platform == platform)
    rows = db.execute(q.order_by(EngagementSnapshot.sampled_at)).all()

    by_key: dict[tuple[str, str], list[EngagementSnapshot]] = {}
    posts: dict[str, Post] = {}
    for snap, post in rows:
        by_key.setdefault((snap.post_id, snap.platform), []).append(snap)
        posts[post.id] = post

    delta = WINDOWS.get(window or "", None)
    out: list[Sample] = []
    for (post_id, plat), snaps in by_key.items():
        post = posts[post_id]
        if plat == "instagram" and post.ig_boosted_at is not None and not include_boosted:
            continue
        posted = _platform_posted_at(db, post, plat)
        if not posted:
            continue
        sample = _sample_at(post, plat, posted, snaps, delta)
        if sample is not None:
            out.append(sample)
    return out


def _sample_at(post: Post, platform: str, posted: datetime,
               snaps: list[EngagementSnapshot], delta: timedelta | None) -> Sample | None:
    """The reading that stands for this media at `delta` after posting (latest when
    None), or None when there is no honest one. Snapshots oldest first."""
    age = None
    if delta is None:
        chosen = snaps[-1]
    else:
        target = posted + delta
        # A post younger than the window has not lived through it. The tolerance
        # alone let one in: a 6-hour-old post with a 6-hour reading sits within 18
        # hours of the 24-hour mark, and was counted as a 24-hour figure. The
        # docstring claimed this was excluded; nothing did it.
        if target > _utcnow():
            return None
        candidates = [s for s in snaps if abs(s.sampled_at - target) <= WINDOW_TOLERANCE]
        if not candidates:
            return None
        chosen = min(candidates, key=lambda s: abs(s.sampled_at - target))
        age = round((chosen.sampled_at - posted).total_seconds() / 3600, 1)
    return Sample(
        post=post, platform=platform, posted_at=posted, age_hours=age,
        likes=chosen.likes or 0, comments=chosen.comments_count or 0,
        views=chosen.views or 0, reposts=chosen.reposts or 0,
        reach=chosen.reach, saves=chosen.saves, shares=chosen.shares,
        profile_visits=chosen.profile_visits, follows=chosen.follows,
    )


def collect_reel_samples(db: Session, *, trial: bool, window: str | None = None) -> list[Sample]:
    """One Sample per published reel — trial reels OR ordinary ones, never both.

    `trial` is required and has no default on purpose. A Trial Reel is shown to
    non-followers first and only reaches followers if it graduates, so its reach is a
    different quantity from an ordinary reel's; a median over both would be a number
    about neither. Whether a trial later graduated is not exposed by Meta's API (no
    media field for it), so a trial reel stays in the trial group for good.

    Sample.post is the reel's cover (reel snapshots hang off it), posted_at the reel's.
    """
    from models import Reel  # local: the rest of the module is about posts

    q = (
        select(EngagementSnapshot, Reel, Post)
        .join(Reel, Reel.id == EngagementSnapshot.reel_id)
        .join(Post, Post.id == Reel.cover_post_id)
        .where(Reel.posted_at.is_not(None))
        .where(Reel.trial_graduation.is_not(None) if trial
               else Reel.trial_graduation.is_(None))
        .order_by(EngagementSnapshot.sampled_at)
    )
    by_reel: dict[str, tuple[Reel, Post, list[EngagementSnapshot]]] = {}
    for snap, reel, post in db.execute(q).all():
        by_reel.setdefault(reel.id, (reel, post, []))[2].append(snap)

    delta = WINDOWS.get(window or "", None)
    out: list[Sample] = []
    for reel, post, snaps in by_reel.values():
        sample = _sample_at(post, snaps[0].platform, reel.posted_at, snaps, delta)
        if sample is not None:
            out.append(sample)
    return out


def boosted_count(db: Session) -> int:
    """Posts flagged as boosted, so a panel can say what it left out. Carousel frames
    count individually, matching how collect_samples sees them."""
    return len(db.execute(
        select(Post.id).where(Post.ig_boosted_at.is_not(None))
    ).scalars().all())


def _utcnow() -> datetime:
    """Naive UTC, matching how timestamps are stored throughout."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _median(values: Iterable[float | None]) -> float | None:
    vals = [v for v in values if v is not None]
    return round(median(vals), 1) if vals else None


def summarize(samples: list[Sample]) -> dict[str, Any]:
    """Median-centred summary of a group of samples, plus its sample size."""
    return {
        "posts": len(samples),
        "median_age_hours": _median(s.age_hours for s in samples),
        "median_quality": _median(s.quality for s in samples),
        "median_likes": _median(s.likes for s in samples),
        "median_comments": _median(s.comments for s in samples),
        "median_reach": _median(s.reach for s in samples),
        "median_views": _median(s.views for s in samples),
        "median_reposts": _median(s.reposts for s in samples),
        "saves_per_1k": _median(s.rate("saves") for s in samples),
        "shares_per_1k": _median(s.rate("shares") for s in samples),
        "comments_per_1k": _median(s.rate("comments") for s in samples),
        "visits_per_1k": _median(s.rate("profile_visits") for s in samples),
        "follows_per_1k": _median(s.rate("follows") for s in samples),
        "low_sample": len(samples) < MIN_SAMPLE,
    }


def flickr_visibility(db: Session, *, window: str | None = None) -> dict[str, Any]:
    """Flickr uploads split by the rating Flickr gave them.

    `counts` covers every uploaded photo. `groups` compares views and faves at the
    chosen age, because a photo rated above safe is hidden from logged-out visitors and
    pooling the two would blur what either group does.
    """
    names = {0: "safe", 1: "moderate", 2: "restricted", None: "unknown"}
    counts: dict[str, int] = {}
    for level in db.execute(
        select(Post.flickr_safety_level).where(Post.flickr_photo_id.is_not(None))
    ).scalars():
        key = names.get(level, "unknown")
        counts[key] = counts.get(key, 0) + 1
    samples = collect_samples(db, platform="flickr", window=window)
    groups = []
    for level in (0, 1, 2):
        subset = [s for s in samples if s.post.flickr_safety_level == level]
        if not subset:
            continue
        groups.append({
            "level": names[level],
            "posts": len(subset),
            "median_views": _median(s.views for s in subset),
            "median_faves": _median(s.likes for s in subset),
            "low_sample": len(subset) < MIN_SAMPLE,
        })
    return {"window": window or "lifetime", "counts": counts, "groups": groups}


def followers_near(db: Session, platform: str, when: datetime) -> int | None:
    """Follower count sampled closest to `when` — never today's number for an old
    post, which would understate how well early posts did against a smaller audience."""
    rows = db.execute(
        select(AccountStat).where(
            AccountStat.platform == platform, AccountStat.followers.is_not(None)
        )
    ).scalars().all()
    if not rows:
        return None
    target = when.date()
    return min(rows, key=lambda r: abs((r.stat_date - target).days)).followers


# --- collaborator lift -------------------------------------------------------------
#
# Instagram does not tell us whether a collaboration invite was accepted: the
# `collaborators` edge exists only on the Facebook-Login API surface, and this install
# uses Instagram Login (see services/platforms/instagram.py). So acceptance is not a
# recorded fact anywhere in this codebase.
#
# What we can measure is the consequence. An accepted collab publishes the photo to the
# performer's followers too, which shows up as materially higher reach and saves; a
# declined or ignored invite leaves the post performing exactly like a solo post.
# Median lift over several posts is therefore a usable proxy for "does this performer
# actually accept" — and it is the thing you actually care about either way, since an
# accepted collab that reaches nobody is worth no more than a declined one.
#
# It is a proxy, not a measurement. Callers must present it as such.

@dataclass
class CollabLift:
    performer_id: str | None
    display_name: str
    handle: str
    posts: int
    median_quality: float
    median_reach: float | None
    lift: float | None          # ratio vs solo-post baseline; None when baseline is thin
    handle_status: str
    provisional: bool           # too few posts to lean on


def collab_lift(db: Session, *, window: str | None = "7d") -> dict[str, Any]:
    """Rank tagged performers by how much better your posts do when they are credited.

    Compares each performer's collab posts against the median SOLO post at the same
    age, so a performer who only appears in your strongest shots doesn't automatically
    look like a distribution win.
    """
    samples = {s.post.id: s for s in collect_samples(db, platform="instagram", window=window)}

    sent = list(db.execute(
        select(PostCollaborator).where(PostCollaborator.status == "sent")
    ).scalars())
    collab_post_ids = {c.post_id for c in sent}

    solo = [s for s in samples.values() if s.post.id not in collab_post_ids]
    baseline = median([s.quality for s in solo]) if len(solo) >= MIN_SAMPLE else None

    names = {
        p.id: p for p in db.execute(select(Performer)).scalars()
    }

    grouped: dict[str, list[Any]] = {}
    meta: dict[str, PostCollaborator] = {}
    for c in sent:
        smp = samples.get(c.post_id)
        if not smp:
            continue  # no engagement reading yet at this age
        key = c.performer_id or f"handle:{c.handle.lower()}"
        grouped.setdefault(key, []).append(smp)
        meta.setdefault(key, c)

    rows: list[CollabLift] = []
    for key, smps in grouped.items():
        c = meta[key]
        perf = names.get(c.performer_id) if c.performer_id else None
        reaches = [s.reach for s in smps if s.reach]
        med_q = median([s.quality for s in smps])
        rows.append(CollabLift(
            performer_id=c.performer_id,
            display_name=(perf.display_name if perf else c.handle),
            handle=c.handle,
            posts=len(smps),
            median_quality=round(med_q, 1),
            median_reach=round(median(reaches), 1) if reaches else None,
            lift=round(med_q / baseline, 2) if baseline else None,
            handle_status=(perf.handle_status if perf else "ok"),
            provisional=len(smps) < MIN_SAMPLE,
        ))

    rows.sort(key=lambda r: (r.lift if r.lift is not None else -1, r.posts), reverse=True)

    collab_smps = [s for pid, s in samples.items() if pid in collab_post_ids]
    return {
        "window": window,
        "basis": (
            "Instagram does not report whether a collaboration invite was accepted, so "
            "this ranks performers by how your posts actually performed when they were "
            "credited — an accepted collab shows up as extra reach, a declined one "
            "looks like a normal post."
        ),
        "solo_posts": len(solo),
        "solo_median_quality": round(baseline, 1) if baseline else None,
        "collab_posts": len(collab_smps),
        "collab_median_quality": (
            round(median([s.quality for s in collab_smps]), 1) if collab_smps else None
        ),
        "min_sample": MIN_SAMPLE,
        "performers": [r.__dict__ for r in rows],
    }
