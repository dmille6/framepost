from datetime import datetime

from sqlalchemy import (
    Boolean,
    Date,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    event,
    func,
)

from database import Base
from services.redact import redact


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True, autoincrement=True)
    username = Column(String, nullable=False, unique=True)
    password_hash = Column(Text, nullable=False)
    created_at = Column(DateTime, nullable=False, server_default=func.current_timestamp())
    last_login_at = Column(DateTime)


class Post(Base):
    __tablename__ = "posts"
    id = Column(String, primary_key=True)
    title = Column(Text)
    description = Column(Text)
    tags = Column(Text)
    scheduled_at = Column(DateTime)
    posted_at = Column(DateTime)
    status = Column(String, nullable=False, server_default="pending")
    original_filename = Column(Text)
    original_path = Column(Text)
    thumbnail_path = Column(Text)
    file_size_bytes = Column(Integer)
    width = Column(Integer)
    height = Column(Integer)
    sha256 = Column(String, index=True)
    captured_at = Column(DateTime)
    camera_make = Column(Text)
    camera_model = Column(Text)
    lens = Column(Text)
    focal_length = Column(Float)
    iso = Column(Integer)
    shutter_speed = Column(String)
    aperture = Column(Float)
    gps_lat = Column(Float)
    gps_lng = Column(Float)
    exif_raw = Column(Text)
    iptc_raw = Column(Text)
    privacy = Column(String, server_default="private")
    safety_level = Column(String, server_default="safe")
    content_type = Column(String, server_default="photo")
    flickr_photo_id = Column(String, index=True)
    # The photographer saved a group selection for this post (even an empty
    # one); the publish-time seeder must not overwrite that decision.
    groups_overridden = Column(Integer, nullable=False, server_default="0")
    flickr_url = Column(Text)
    retry_count = Column(Integer, nullable=False, server_default="0")
    next_retry_at = Column(DateTime)
    # (0040) Owned delivery lease. Fire/retry jobs must win the conditional UPDATE;
    # commits and outbound requests renew it, and crashed owners expire after 10m.
    publish_claimed_at = Column(DateTime)
    publish_claim_token = Column(String)
    error_message = Column(Text)
    posted_to_instagram_at = Column(DateTime)
    # (0041) Paid-boosted on Instagram. Set => organic analytics leave this post's
    # Instagram readings out (see analytics_core.collect_samples). Other platforms'
    # readings are unaffected; a Meta boost does not touch Bluesky or Flickr.
    ig_boosted_at = Column(DateTime)
    # What Flickr currently rates the photo (0 safe, 1 moderate, 2 restricted), as
    # opposed to safety_level, which is what the upload asked for. See migration 0043.
    flickr_safety_level = Column(Integer)
    flickr_safety_checked_at = Column(DateTime)
    reddit_posted_at = Column(DateTime)
    target_platforms = Column(Text)  # JSON list, null = use defaults
    # Structured context fields (0014). venue_id is a lightweight entity (like performer);
    # show + city are free text with frontend typeahead from past values. alt_text is
    # AI-generated using this context and sent to platforms that accept it.
    venue_id = Column(String, ForeignKey("venues.id", ondelete="SET NULL"))
    show = Column(Text)
    city = Column(Text)
    alt_text = Column(Text)
    # Opt in to appending the camera/lens/exposure line to the description (0020).
    include_exif = Column(Integer, nullable=False, server_default="0")
    # Instagram auto-transform (0015): how to fit out-of-range aspect ratios.
    # ig_fit: crop | pad | pad_blur, null = crop. ig_crop_offset: 0..1 window position
    # along the cropped axis, null = face-anchored auto.
    ig_fit = Column(String)
    # Normalized crop window in 0..1 source coordinates, with the target ratio it was
    # authored against — the runtime probe can move the floor between 4:5 and 3:4, and a
    # bare rect would silently change meaning if it did. Takes precedence over
    # ig_crop_offset, which remains as the legacy single-axis fallback.
    ig_crop_x = Column(Float)
    ig_crop_y = Column(Float)
    ig_crop_w = Column(Float)
    ig_crop_h = Column(Float)
    ig_crop_ratio = Column(String)
    ig_crop_offset = Column(Float)
    # Photographer-set anchor in 0..1 source coordinates (0022). Replaces the detected
    # face when auto positions the window — "what this photograph is about" is not
    # always "where the face is", and on a fire fan or a back-turned drop it isn't.
    # Null = detect a face, fall back to centre.
    ig_focal_x = Column(Float)
    ig_focal_y = Column(Float)
    # Carousel membership (0023). Shared id across members; position 0 is the lead, which
    # owns the Instagram post for the whole group. Null on ordinary posts. Members keep
    # publishing to Flickr individually — only the carousel platforms collapse.
    carousel_id = Column(String, index=True)
    carousel_position = Column(Integer)
    created_at = Column(DateTime, nullable=False, server_default=func.current_timestamp())
    updated_at = Column(DateTime, nullable=False, server_default=func.current_timestamp())


class PostEvent(Base):
    __tablename__ = "post_events"
    id = Column(Integer, primary_key=True, autoincrement=True)
    post_id = Column(String, ForeignKey("posts.id", ondelete="CASCADE"), nullable=False, index=True)
    event_type = Column(String, nullable=False)
    actor = Column(String, nullable=False)
    details = Column(Text)
    created_at = Column(DateTime, nullable=False, server_default=func.current_timestamp(), index=True)


class PostComment(Base):
    __tablename__ = "post_comments"
    id = Column(Integer, primary_key=True, autoincrement=True)
    post_id = Column(String, ForeignKey("posts.id", ondelete="CASCADE"), nullable=False, index=True)
    platform = Column(String, nullable=False)
    remote_id = Column(Text, nullable=False)
    author_handle = Column(Text)
    author_display_name = Column(Text)
    author_url = Column(Text)
    body = Column(Text, nullable=False, server_default="")
    posted_at = Column(DateTime)
    fetched_at = Column(DateTime, nullable=False, server_default=func.current_timestamp())
    seen_at = Column(DateTime)


class PostLike(Base):
    __tablename__ = "post_likes"
    id = Column(Integer, primary_key=True, autoincrement=True)
    post_id = Column(String, ForeignKey("posts.id", ondelete="CASCADE"), nullable=False, index=True)
    platform = Column(String, nullable=False)
    remote_id = Column(Text, nullable=False)
    actor_handle = Column(Text)
    actor_display_name = Column(Text)
    actor_url = Column(Text)
    liked_at = Column(DateTime)
    fetched_at = Column(DateTime, nullable=False, server_default=func.current_timestamp())
    seen_at = Column(DateTime)


class EngagementSnapshot(Base):
    __tablename__ = "engagement_snapshots"
    id = Column(Integer, primary_key=True, autoincrement=True)
    post_id = Column(String, ForeignKey("posts.id", ondelete="CASCADE"), nullable=False, index=True)
    platform = Column(String, nullable=False)
    sampled_at = Column(DateTime, nullable=False, server_default=func.current_timestamp(), index=True)
    views = Column(Integer, nullable=False, server_default="0")
    likes = Column(Integer, nullable=False, server_default="0")
    comments_count = Column(Integer, nullable=False, server_default="0")
    reposts = Column(Integer, nullable=False, server_default="0")
    # Richer metrics (0016). NULL = this platform doesn't report it; 0 = it reported zero.
    # Instagram fills all of these; Flickr/Bluesky/Pixelfed leave them NULL.
    reach = Column(Integer)
    saves = Column(Integer)
    shares = Column(Integer)
    profile_visits = Column(Integer)
    follows = Column(Integer)
    # Set when these numbers came from a reel rather than the post's own media.
    # post_id still points at the reel's cover, so a cover photo can carry two
    # series -- its own post and any reel it appears in -- without them merging.
    reel_id = Column(String, ForeignKey("reels.id", ondelete="CASCADE"), index=True)


class AccountStat(Base):
    """One row per platform per day — audience-level numbers that aren't per-post."""
    __tablename__ = "account_stats"
    id = Column(Integer, primary_key=True, autoincrement=True)
    platform = Column(String, nullable=False)
    stat_date = Column(Date, nullable=False)
    followers = Column(Integer)
    follows = Column(Integer)
    media_count = Column(Integer)
    reach = Column(Integer)
    profile_views = Column(Integer)
    accounts_engaged = Column(Integer)
    website_clicks = Column(Integer)
    sampled_at = Column(DateTime, nullable=False, server_default=func.current_timestamp())


class TitleTemplate(Base):
    __tablename__ = "title_templates"
    id = Column(String, primary_key=True)
    name = Column(Text, nullable=False)
    title_template = Column(Text, nullable=False)
    description_template = Column(Text)
    fields_json = Column(Text, nullable=False, server_default="[]")
    sort_order = Column(Integer, nullable=False, server_default="0")
    created_at = Column(DateTime, nullable=False, server_default=func.current_timestamp())


class TagProfile(Base):
    __tablename__ = "tag_profiles"
    id = Column(String, primary_key=True)
    name = Column(Text, nullable=False)
    tags = Column(Text, nullable=False, server_default="")
    is_default = Column(Integer, nullable=False, server_default="0")
    sort_order = Column(Integer, nullable=False, server_default="0")
    created_at = Column(DateTime, nullable=False, server_default=func.current_timestamp())


class PostProfile(Base):
    __tablename__ = "post_profiles"
    post_id = Column(String, ForeignKey("posts.id", ondelete="CASCADE"), primary_key=True)
    profile_id = Column(String, ForeignKey("tag_profiles.id", ondelete="CASCADE"), primary_key=True)


class Album(Base):
    __tablename__ = "albums"
    id = Column(String, primary_key=True)
    flickr_album_id = Column(String)
    name = Column(Text, nullable=False)
    description = Column(Text)
    photo_count = Column(Integer, nullable=False, server_default="0")
    last_synced_at = Column(DateTime)


class PostAlbum(Base):
    __tablename__ = "post_albums"
    post_id = Column(String, ForeignKey("posts.id", ondelete="CASCADE"), primary_key=True)
    album_id = Column(String, ForeignKey("albums.id", ondelete="CASCADE"), primary_key=True)


class Group(Base):
    __tablename__ = "groups"
    id = Column(String, primary_key=True)
    flickr_group_id = Column(String)
    name = Column(Text, nullable=False)
    category = Column(String)
    # Count of submissions allowed per limit_period. Named "daily" since 0001;
    # the period is configurable, so read it as "submissions per window".
    daily_limit = Column(Integer)
    limit_period = Column(String, nullable=False, server_default="day")
    # CSV of tags gating this group. Null = no condition, the group takes any post.
    match_tags = Column(Text)
    content_notes = Column(Text)
    no_watermark = Column(Integer, nullable=False, server_default="0")
    default_enabled = Column(Integer, nullable=False, server_default="0")
    # Audience size, read from the same flickr.groups.getInfo call the throttle sync
    # already makes (0035). Views on this account track how widely a photo fans out to
    # groups, so which groups are big is the routing signal worth having. NULL = never
    # synced, or Flickr left the field out -- not "zero members".
    member_count = Column(Integer)
    pool_count = Column(Integer)
    stats_synced_at = Column(DateTime)
    created_at = Column(DateTime, nullable=False, server_default=func.current_timestamp())


class PostGroup(Base):
    __tablename__ = "post_groups"
    id = Column(String, primary_key=True)
    post_id = Column(String, ForeignKey("posts.id", ondelete="CASCADE"), nullable=False, index=True)
    group_id = Column(String, ForeignKey("groups.id", ondelete="CASCADE"), nullable=False, index=True)
    status = Column(String, nullable=False, server_default="pending")
    submitted_at = Column(DateTime)
    retry_count = Column(Integer, nullable=False, server_default="0")
    next_retry_at = Column(DateTime, index=True)
    error_message = Column(Text)


class FlickrPhoto(Base):
    __tablename__ = "flickr_photos"
    flickr_photo_id = Column(String, primary_key=True)
    title = Column(Text, index=True)
    machine_tags = Column(Text)
    date_taken = Column(DateTime, index=True)
    date_uploaded = Column(DateTime)
    url = Column(Text)
    width = Column(Integer)
    height = Column(Integer)
    album_ids = Column(Text)
    last_synced_at = Column(DateTime)


class PlatformCredential(Base):
    __tablename__ = "platform_credentials"
    id = Column(String, primary_key=True)
    platform = Column(String, nullable=False)
    access_token = Column(Text)
    refresh_token = Column(Text)
    token_expires = Column(DateTime)
    account_name = Column(Text)
    instance_url = Column(Text)
    extra_json = Column(Text)
    default_target = Column(Integer, nullable=False, server_default="1")
    last_success_at = Column(DateTime)
    last_error = Column(Text)
    # "ok" | "reauth_required". A REAUTH-class failure (revoked token, missing scope)
    # parks the channel here instead of retrying forever — only the user reconnecting
    # can fix it. Cleared on the next successful publish.
    auth_status = Column(String, nullable=False, server_default="ok")
    auth_error = Column(Text)
    auth_flagged_at = Column(DateTime)
    key_version = Column(Integer, nullable=False, server_default="1")
    connected_at = Column(DateTime, nullable=False, server_default=func.current_timestamp())


class PostPlatform(Base):
    __tablename__ = "post_platforms"
    post_id = Column(String, ForeignKey("posts.id", ondelete="CASCADE"), primary_key=True)
    # RESTRICT, not CASCADE (0033). These rows are the record of what was published —
    # remote ids, permalinks, pending retries — and a credential is only ever the key
    # used to publish them. CASCADE meant every reconnect (delete + reinsert) wiped the
    # platform's history; now a delete that would orphan history is refused outright.
    platform_id = Column(
        String, ForeignKey("platform_credentials.id", ondelete="RESTRICT"), primary_key=True
    )
    status = Column(String, nullable=False, server_default="pending")
    remote_id = Column(Text)
    remote_url = Column(Text)
    posted_at = Column(DateTime)
    error_message = Column(Text)
    retry_count = Column(Integer, nullable=False, server_default="0")
    next_retry_at = Column(DateTime)
    # (0040) Owned delivery lease. Fire/retry jobs must win the conditional UPDATE;
    # commits and outbound requests renew it, and crashed owners expire after 10m.
    publish_claimed_at = Column(DateTime)
    publish_claim_token = Column(String)
    # Hidden Flickr staging photo for the IG variant, "photo_id|ratio_key". Set before
    # the publish attempt (survives rollback) so retries reuse the upload and the daily
    # orphan sweep can tell live from abandoned. Cleared after successful publish.
    staging_remote_id = Column(Text)
    # Instagram carousel children already built with Meta, comma separated, in frame
    # order. Meta throttles image fetches to roughly one per few minutes and reports the
    # throttle as an un-fetchable URL, so a ten-frame carousel cannot be assembled in a
    # single pass. Containers live 24h, so each attempt resumes from the last one's
    # children instead of starting over. Cleared once the parent publishes.
    carousel_children = Column(Text)
    # The Instagram container awaiting (or mid-) publish, as instagram.ContainerCheckpoint
    # JSON: id, created_at, publish_sent_at, collaborators (0034). For a carousel this is
    # the PARENT. Committed before media_publish is sent, so a crash or an ambiguous
    # publish is resolved next attempt by asking Meta about this container instead of
    # creating — and publishing — a second one. Cleared in the commit that records the
    # post as published.
    ig_container = Column(Text)


class AppConfig(Base):
    __tablename__ = "app_config"
    key = Column(String, primary_key=True)
    value = Column(Text)


class DiskSample(Base):
    __tablename__ = "disk_samples"
    id = Column(Integer, primary_key=True, autoincrement=True)
    sampled_at = Column(
        DateTime, nullable=False, server_default=func.current_timestamp(), index=True
    )
    total_bytes = Column(Integer, nullable=False)
    used_bytes = Column(Integer, nullable=False)
    free_bytes = Column(Integer, nullable=False)


class TrendingTag(Base):
    __tablename__ = "trending_tags"
    id = Column(Integer, primary_key=True, autoincrement=True)
    source = Column(String, nullable=False)
    seed_tag = Column(String, nullable=False, index=True)
    tag = Column(String, nullable=False, index=True)
    score = Column(Float, nullable=False, server_default="1.0")
    last_synced_at = Column(
        DateTime, nullable=False, server_default=func.current_timestamp()
    )


class Venue(Base):
    __tablename__ = "venues"
    id = Column(String, primary_key=True)
    display_name = Column(Text, nullable=False, unique=True)
    instagram_handle = Column(Text)  # stored without leading @
    # Bluesky handles are domain-shaped and unrelated to the Instagram one, so
    # they can only be recorded, never derived. Null = not on Bluesky / unknown.
    bluesky_handle = Column(Text)  # stored without leading @
    created_at = Column(DateTime, nullable=False, server_default=func.current_timestamp())
    updated_at = Column(DateTime, nullable=False, server_default=func.current_timestamp())


class Performer(Base):
    __tablename__ = "performers"
    id = Column(String, primary_key=True)
    display_name = Column(Text, nullable=False, unique=True)
    instagram_handle = Column(Text)  # stored without leading @
    # Bluesky handles are domain-shaped and unrelated to the Instagram one, so
    # they can only be recorded, never derived. Null = not on Bluesky / unknown.
    bluesky_handle = Column(Text)  # stored without leading @
    # "ok" | "needs_check". Meta refusing this handle on a collab invite means it is
    # private, renamed, or gone — flag it rather than letting it quietly cost every
    # future collaboration on this performer's photos.
    handle_status = Column(String, nullable=False, server_default="ok")
    handle_checked_at = Column(DateTime)
    handle_error = Column(Text)
    created_at = Column(DateTime, nullable=False, server_default=func.current_timestamp())
    updated_at = Column(DateTime, nullable=False, server_default=func.current_timestamp())


class PostCollaborator(Base):
    """Which handles were sent as IG collaborators on a post, and whether Meta took them.

    No "accepted" column on purpose: collaborator state is exposed only on the
    Facebook-Login API surface, and this install uses Instagram Login. Acceptance is
    inferred from engagement lift (analytics_core.collab_lift), not recorded as fact.
    """
    __tablename__ = "post_collaborators"
    post_id = Column(String, ForeignKey("posts.id", ondelete="CASCADE"), primary_key=True)
    handle = Column(Text, primary_key=True)
    performer_id = Column(String, ForeignKey("performers.id", ondelete="SET NULL"))
    status = Column(String, nullable=False, server_default="sent")  # sent | rejected
    created_at = Column(DateTime, nullable=False, server_default=func.current_timestamp())


class PostPerformer(Base):
    __tablename__ = "post_performers"
    post_id = Column(String, ForeignKey("posts.id", ondelete="CASCADE"), primary_key=True)
    performer_id = Column(String, ForeignKey("performers.id", ondelete="CASCADE"), primary_key=True)
    position = Column(Integer, nullable=False, server_default="0")


class Reel(Base):
    __tablename__ = "reels"
    id = Column(String, primary_key=True)
    cover_post_id = Column(String, ForeignKey("posts.id", ondelete="RESTRICT"), nullable=False)
    total_duration_seconds = Column(Float, nullable=False, server_default="60.0")
    caption = Column(Text)
    mp4_path = Column(Text)
    status = Column(String, nullable=False, server_default="pending")
    error_message = Column(Text)
    # Publishing lifecycle. A reel with scheduled_at set and posted_at NULL is what the
    # worker looks for; staged_key is the R2 object to delete once Meta has ingested it.
    scheduled_at = Column(DateTime, index=True)
    posted_at = Column(DateTime)
    remote_id = Column(Text)
    remote_url = Column(Text)
    publish_error = Column(Text)
    publish_attempts = Column(Integer, nullable=False, server_default="0")
    staged_key = Column(Text)
    # Same checkpoint as post_platforms.ig_container (0034). A reel sits in IN_PROGRESS
    # for minutes while Meta transcodes — the widest crash window of any publish.
    ig_container = Column(Text)
    # Trial Reel (0036): NULL = an ordinary reel; otherwise Meta's graduation_strategy,
    # "SS_PERFORMANCE" (Instagram shows it to followers if it does well) or "MANUAL" (the
    # photographer graduates it in the app). One column rather than a flag plus a
    # strategy so "trial with no strategy" cannot exist. Frozen once posted: it says what
    # kind of media went out, which is what keeps trial numbers out of normal-reel ones.
    trial_graduation = Column(String)
    # (0038) Set by the worker's conditional UPDATE when it takes the reel for a publish
    # attempt, cleared when the attempt ends. While set (and fresh), the trial kind
    # can't be changed — see reel_publish.claim and routes/reels.update_reel.
    publish_claimed_at = Column(DateTime)
    # (0039) Who holds the claim: a random token per attempt. Release and every write the
    # attempt makes require it, so a claim taken over as stale can't be cleared, or
    # written through, by the worker that lost it. publish_claimed_at is then "last
    # renewed at" — the attempt renews it while it waits on Meta.
    publish_claim_token = Column(String)
    created_at = Column(DateTime, nullable=False, server_default=func.current_timestamp(), index=True)
    updated_at = Column(DateTime, nullable=False, server_default=func.current_timestamp())


class ReelPhoto(Base):
    __tablename__ = "reel_photos"
    reel_id = Column(String, ForeignKey("reels.id", ondelete="CASCADE"), primary_key=True)
    position = Column(Integer, primary_key=True)
    post_id = Column(String, ForeignKey("posts.id", ondelete="RESTRICT"), nullable=False, index=True)
    crop_start_json = Column(Text)
    crop_end_json = Column(Text)
    # (0037) This frame was a draft aimed at Instagram when the reel was built from it,
    # so its Instagram targeting follows the reel: off for an ordinary reel (the reel
    # carries the photo there), on for a Trial Reel (followers still get the photo as a
    # feed post; the trial is extra reach). False for reels built from published
    # history, whose frames are never retargeted.
    ig_follows_reel = Column(Boolean, nullable=False, server_default="0")


class FlickrEngagement(Base):
    __tablename__ = "flickr_engagement"
    id = Column(Integer, primary_key=True, autoincrement=True)
    post_id = Column(
        String, ForeignKey("posts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    flickr_photo_id = Column(String, nullable=False)
    sampled_at = Column(
        DateTime, nullable=False, server_default=func.current_timestamp(), index=True
    )
    views = Column(Integer, nullable=False, server_default="0")
    faves = Column(Integer, nullable=False, server_default="0")
    comments = Column(Integer, nullable=False, server_default="0")


# -----------------------------------------------------------------------------
# Error text is masked on the way into the database
# -----------------------------------------------------------------------------
# These columns hold text that came from somewhere else — an exception, a platform's
# response body — and are shown back in the UI. The error builders already mask secrets
# (services/redact.py); this is the backstop for the paths that don't go through one
# (`str(e)` of an httpx error, a new caller next year). It fires on every ORM assignment,
# constructor kwargs included. Core update() statements bypass it; today those only
# ever write NULL here.
_MASKED_COLUMNS = (
    Post.error_message, PostGroup.error_message, PostPlatform.error_message,
    PostEvent.details, PlatformCredential.last_error, PlatformCredential.auth_error,
    Reel.error_message, Reel.publish_error,
)


def _mask_on_set(target, value, oldvalue, initiator):
    return redact(value) if isinstance(value, str) else value


for _column in _MASKED_COLUMNS:
    event.listen(_column, "set", _mask_on_set, retval=True)
