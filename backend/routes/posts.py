"""Posts API — upload, list drafts, edit, serve thumbnails."""
from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field, computed_field, field_validator
from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

from database import get_session
from models import AppConfig, EngagementSnapshot, FlickrEngagement, FlickrPhoto, PlatformCredential, Post, PostComment, PostPlatform, Reel, ReelPhoto, User
from routes.auth import current_user
from services import caption_text, delivery, events, find_replace, faces, ig_variant, image, import_pipeline, instagram, performers as performers_svc, preflight as preflight_svc, r2, reddit, storage, tags as tags_svc
from services.platforms import flickr

log = logging.getLogger("framepost.upload")
router = APIRouter()

CHUNK = 1024 * 1024


_UNICODE_PUNCT = {
    "—": "-",   # em-dash
    "–": "-",   # en-dash
    "‘": "'",   # left single quote
    "’": "'",   # right single quote
    "“": '"',   # left double quote
    "”": '"',   # right double quote
    "…": "...", # ellipsis
}


def _ascii_filename(text: str, suffix: str = ".jpg") -> str:
    """Build an ASCII-only filename safe for an HTTP Content-Disposition header.

    Starlette encodes header values as latin-1 and crashes on non-latin-1 codepoints.
    Em-dashes ('—') in our own format strings or unicode in titles would otherwise
    break the response. We replace common smart-punctuation with ASCII equivalents,
    strip anything outside ASCII, and remove filename-hostile chars.
    """
    s = text or ""
    for u, a in _UNICODE_PUNCT.items():
        s = s.replace(u, a)
    s = s.encode("ascii", "ignore").decode("ascii")
    for ch in '"<>|/\\:*?\r\n\t':
        s = s.replace(ch, "")
    s = s.strip()[:80] or "image"
    if not s.lower().endswith(suffix.lower()):
        s += suffix
    return s


class PostOut(BaseModel):
    # Delivery readiness, attached only by endpoints that want it (the draft queue).
    # Left None elsewhere so the per-post checks are not paid for on every serialisation.
    preflight: dict | None = None
    id: str
    title: str | None
    description: str | None
    tags: str | None
    original_filename: str | None
    file_size_bytes: int | None
    width: int | None
    height: int | None
    captured_at: datetime | None
    camera_make: str | None
    camera_model: str | None
    lens: str | None
    focal_length: float | None
    iso: int | None
    shutter_speed: str | None
    aperture: float | None
    sha256: str | None
    privacy: str | None
    safety_level: str | None
    flickr_safety_level: int | None = None
    content_type: str | None
    status: str
    scheduled_at: datetime | None = None
    posted_to_instagram_at: datetime | None = None
    ig_boosted_at: datetime | None = None
    reddit_posted_at: datetime | None = None
    target_platforms: list[str] | None = None
    # True once a human saved a group selection for this post; after that the
    # publish-time router leaves it alone. The editor needs it to know whether to
    # show routing's answer or the photographer's.
    groups_overridden: bool = False
    venue_id: str | None = None
    show: str | None = None
    city: str | None = None
    alt_text: str | None = None
    ig_fit: str | None = None
    ig_crop_offset: float | None = None
    ig_crop_x: float | None = None
    ig_crop_y: float | None = None
    ig_crop_w: float | None = None
    ig_crop_h: float | None = None
    ig_crop_ratio: str | None = None
    ig_focal_x: float | None = None
    ig_focal_y: float | None = None
    carousel_id: str | None = None
    carousel_position: int | None = None
    include_exif: bool = False
    created_at: datetime

    @computed_field
    @property
    def shot_info(self) -> str:
        return caption_text.format_shot_info(self)

    @computed_field
    @property
    def camera_name(self) -> str:
        return caption_text.format_camera_name(self)

    class Config:
        from_attributes = True

    @field_validator("target_platforms", mode="before")
    @classmethod
    def _parse_target_platforms(cls, v):
        # SQLAlchemy stores this as a JSON-encoded string; parse on the way out.
        # Accept None, a real list (test/in-memory), or a JSON-string.
        if v is None or isinstance(v, list):
            return v
        if isinstance(v, str):
            if not v.strip():
                return None
            try:
                parsed = json.loads(v)
                return [str(p) for p in parsed] if isinstance(parsed, list) else None
            except (TypeError, ValueError):
                return None
        return None

    @field_validator("groups_overridden", mode="before")
    @classmethod
    def _coerce_groups_overridden(cls, v):
        # Stored as INTEGER NOT NULL DEFAULT 0, but an un-flushed ORM object still holds
        # None -- the column default is the database's, not Python's. Treat that as
        # "nobody has chosen", which is what an unsaved post means.
        return bool(v) if v is not None else False

    @classmethod
    def from_post(cls, post: Post) -> "PostOut":
        # Kept as a thin alias so the call sites we already changed keep working.
        # The field_validator above does the real work now.
        item = cls.model_validate(post)
        item.status = delivery.status_for(post)
        return item


def _post_with_preflight(db: Session, post: Post) -> PostOut:
    """Edits replace the client's cached post. Keep readiness on that replacement so
    saving metadata cannot turn a disconnected channel into an enabled Schedule button.
    """
    item = PostOut.from_post(post)
    item.preflight = preflight_svc.summarize(preflight_svc.check(db, post))
    return item


class UploadResponse(BaseModel):
    post: PostOut
    duplicate_of: str | None = None


class PostUpdate(BaseModel):
    title: str | None = None
    description: str | None = None
    tags: str | None = None
    privacy: str | None = Field(default=None, pattern="^(private|friends_family|public)$")
    safety_level: str | None = Field(default=None, pattern="^(safe|moderate|restricted)$")
    content_type: str | None = Field(default=None, pattern="^(photo|screenshot|other)$")
    target_platforms: list[str] | None = Field(default=None)
    # Structured context (0014). venue_id is a FK to venues.id; show/city are free text;
    # alt_text is the AI-generated accessibility/SEO description.
    venue_id: str | None = None
    show: str | None = Field(default=None, max_length=200)
    city: str | None = Field(default=None, max_length=200)
    alt_text: str | None = Field(default=None, max_length=2000)
    # IG auto-transform (0015): fit mode + crop-window nudge from the editor slider.
    ig_fit: str | None = Field(default=None, pattern="^(crop|pad|pad_blur)$")
    ig_crop_offset: float | None = Field(default=None, ge=0.0, le=1.0)
    # The crop studio writes these four together plus the ratio they were authored
    # against; a partially-written rect is ignored by rect_for() rather than guessed at.
    ig_crop_x: float | None = Field(default=None, ge=0.0, le=1.0)
    ig_crop_y: float | None = Field(default=None, ge=0.0, le=1.0)
    ig_crop_w: float | None = Field(default=None, gt=0.0, le=1.0)
    ig_crop_h: float | None = Field(default=None, gt=0.0, le=1.0)
    ig_crop_ratio: str | None = Field(default=None, pattern="^(3:4|4:5|1:1)$")
    # Photographer-set crop anchor (0022). Send both, or send both as null to hand the
    # anchor back to face detection.
    ig_focal_x: float | None = Field(default=None, ge=0.0, le=1.0)
    ig_focal_y: float | None = Field(default=None, ge=0.0, le=1.0)
    include_exif: bool | None = None


@router.post(
    "/upload",
    response_model=UploadResponse,
    status_code=status.HTTP_201_CREATED,
)
async def upload(
    file: UploadFile = File(...),
    allow_duplicate: bool = Query(False),
    db: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    storage.ensure_layout()

    # Stream the upload to a temp file under originals/ — never read all bytes into memory.
    tmp_path = storage.ORIGINALS / f"{uuid.uuid4().hex}.tmp"
    tmp_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with tmp_path.open("wb") as out:
            while chunk := await file.read(CHUNK):
                out.write(chunk)
    except Exception as e:
        import_pipeline.move_to_errors(tmp_path, str(e))
        raise

    try:
        result = import_pipeline.import_image(
            tmp_path,
            db=db,
            source="browser_upload",
            actor=user.username,
            allow_duplicate=allow_duplicate,
            original_filename=file.filename,
        )
    except import_pipeline.DuplicateExists as e:
        import_pipeline.move_to_errors(tmp_path, str(e))
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {
                "message": "duplicate of an existing post",
                "duplicate_of": e.existing.id,
                "existing_title": e.existing.title,
                "existing_filename": e.existing.original_filename,
            },
        )
    except image.InvalidImage as e:
        import_pipeline.move_to_errors(tmp_path, str(e))
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    except import_pipeline.StorageFull as e:
        import_pipeline.move_to_errors(tmp_path, str(e))
        raise HTTPException(status.HTTP_507_INSUFFICIENT_STORAGE, str(e))
    except Exception as e:
        import_pipeline.move_to_errors(tmp_path, str(e))
        raise

    return UploadResponse(
        post=PostOut.from_post(result.post),
        duplicate_of=result.duplicate_of,
    )


@router.get("", response_model=list[PostOut])
def list_drafts(
    db: Session = Depends(get_session),
    _user: User = Depends(current_user),
    # The client requests all drafts and filters/sorts locally. An optional limit
    # keeps explicit pagination available without silently truncating a large show.
    limit: int | None = Query(None, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    rows = (
        db.execute(
            select(Post)
            .where(Post.status == "pending", Post.scheduled_at.is_(None))
            .order_by(Post.created_at.desc(), Post.id)
            .limit(limit)
            .offset(offset)
        )
        .scalars()
        .all()
    )
    # One credential read for the page rather than one per post.
    creds = preflight_svc.load_credentials(db)
    out = []
    for r in rows:
        item = PostOut.from_post(r)
        item.preflight = preflight_svc.summarize(preflight_svc.check(db, r, creds=creds))
        out.append(item)
    return out


@router.get("/{post_id}/preflight")
def post_preflight(
    post_id: str,
    db: Session = Depends(get_session),
    _user: User = Depends(current_user),
):
    """What would stop this post being delivered, and where.

    Advisory: it reports, it does not refuse. Publishing validates again on its own,
    because a token can be revoked between this call and delivery.
    """
    post = db.get(Post, post_id)
    if not post:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "post not found")
    return preflight_svc.summarize(preflight_svc.check(db, post))


class FindReplaceIn(BaseModel):
    find: str = Field(..., min_length=1, max_length=500)
    replace: str = Field("", max_length=500)
    field: str = Field("description", pattern="^(description|title|tags)$")
    case_sensitive: bool = False


class FindReplaceApplyIn(FindReplaceIn):
    post_ids: list[str] = Field(..., min_length=1, max_length=1000)


@router.post("/find-replace/preview")
def find_replace_preview(
    body: FindReplaceIn,
    db: Session = Depends(get_session),
    _user: User = Depends(current_user),
):
    """Dry run: which unpublished posts contain `find`, and what they'd become."""
    try:
        return find_replace.scan(
            db, find=body.find, replace=body.replace, field=body.field,
            case_sensitive=body.case_sensitive,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/find-replace/apply")
def find_replace_apply(
    body: FindReplaceApplyIn,
    db: Session = Depends(get_session),
    _user: User = Depends(current_user),
):
    """Apply the replacement to the explicitly named posts."""
    try:
        result = find_replace.apply(
            db, find=body.find, replace=body.replace, post_ids=body.post_ids,
            field=body.field, case_sensitive=body.case_sensitive,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    db.commit()
    return result


@router.get("/recent-shows", response_model=list[str])
def recent_shows(
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_session),
    _user: User = Depends(current_user),
):
    """Distinct non-empty show values across all posts, most-recent first. Feeds the
    type-ahead suggestion datalist in MetadataEditor and BulkEditDialog."""
    rows = db.execute(
        select(Post.show, func.max(Post.created_at).label("recent"))
        .where(Post.show.is_not(None))
        .where(Post.show != "")
        .group_by(Post.show)
        .order_by(func.max(Post.created_at).desc())
        .limit(limit)
    ).all()
    return [r[0] for r in rows]


@router.get("/recent-cities", response_model=list[str])
def recent_cities(
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_session),
    _user: User = Depends(current_user),
):
    """Distinct non-empty city values, most-recent first."""
    rows = db.execute(
        select(Post.city, func.max(Post.created_at).label("recent"))
        .where(Post.city.is_not(None))
        .where(Post.city != "")
        .group_by(Post.city)
        .order_by(func.max(Post.created_at).desc())
        .limit(limit)
    ).all()
    return [r[0] for r in rows]


@router.get("/{post_id}", response_model=PostOut)
def get_post(
    post_id: str,
    db: Session = Depends(get_session),
    _user: User = Depends(current_user),
):
    post = db.get(Post, post_id)
    if not post:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "post not found")
    return _post_with_preflight(db, post)


@router.patch("/{post_id}", response_model=PostOut)
def update_post(
    post_id: str,
    body: PostUpdate,
    db: Session = Depends(get_session),
    _user: User = Depends(current_user),
    autosave: bool = False,
    draft_only: bool = False,
):
    post = db.get(Post, post_id)
    if not post:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "post not found")
    if (autosave or draft_only) and (post.status != "pending" or post.scheduled_at is not None):
        raise HTTPException(status.HTTP_409_CONFLICT, "This post is no longer a draft. Reopen it from the calendar to edit.")
    changed = body.model_dump(exclude_unset=True)
    if not changed:
        return _post_with_preflight(db, post)
    for field, value in changed.items():
        if field == "target_platforms":
            # JSON-encode the list for storage; None stays None (== "use defaults").
            post.target_platforms = json.dumps(value) if value is not None else None
        elif field == "tags":
            # Collapse internal whitespace in each tag — Flickr/IG/Bluesky/Pixelfed hashtags
            # don't support spaces, so 'New Orleans' becomes 'NewOrleans' at the storage boundary.
            post.tags = tags_svc.normalize_tag_csv(value)
        else:
            setattr(post, field, value)
    post.updated_at = datetime.now(timezone.utc)
    events.log_edit(
        db, post_id=post_id, fields=list(changed.keys()),
        autosave=autosave and post.status == "pending" and post.scheduled_at is None,
    )
    db.commit()
    db.refresh(post)
    return _post_with_preflight(db, post)


@router.delete("/{post_id}")
def delete_post(
    post_id: str,
    db: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    """Delete a post + cascade child rows (events / albums / groups / profiles via FK), and
    unlink original/thumbnail/derivative files. Does NOT touch the photo on Flickr if posted —
    only removes the FramePost record. Caller can manually delete from Flickr if needed.
    """
    post = db.get(Post, post_id)
    if not post:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "post not found")

    # Both cover and sequence FKs restrict deletion. Name the dependants before
    # touching disk; the DB commit below remains the final arbiter if one races us.
    reels = db.execute(select(Reel).where(or_(
        Reel.cover_post_id == post_id,
        Reel.id.in_(select(ReelPhoto.reel_id).where(ReelPhoto.post_id == post_id)),
    ))).scalars().all()
    if reels:
        names = ", ".join(f"{r.caption or 'Untitled reel'} ({r.id})" for r in reels)
        raise HTTPException(409, f"Post is used by reel(s): {names}. Remove it from those reels first.")

    paths: list[Path] = []
    for raw in (post.original_path, post.thumbnail_path):
        if raw:
            paths.append(Path(raw))
    paths.append(storage.DERIVATIVES / f"{post_id}.jpg")  # cleanup any in-flight derivative
    paths.append(storage.preview_path(post_id))            # cleanup cached lightbox preview

    # Never unlink before the restrictive FK and commit have succeeded. A failed
    # unlink merely leaves an orphan for cleanup; a failed DB delete must keep sources.
    was_on_flickr = bool(post.flickr_photo_id)
    log.info("deleting post %s (status=%s) by %s", post.id[:8], post.status, user.username)
    try:
        db.delete(post)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Post is now used by a reel. Remove it from the reel before deleting.",
        ) from exc

    deleted_files = []
    for p in paths:
        try:
            if p.exists():
                p.unlink()
                deleted_files.append(p.name)
        except OSError as e:
            log.warning("could not unlink %s: %s", p, e)

    return {
        "ok": True,
        "post_id": post_id,
        "files_unlinked": deleted_files,
        "was_on_flickr": was_on_flickr,
    }


@router.get("/{post_id}/thumbnail")
def get_thumbnail(
    post_id: str,
    db: Session = Depends(get_session),
    _user: User = Depends(current_user),
):
    post = db.get(Post, post_id)
    if not post or not post.thumbnail_path:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "thumbnail not found")
    p = Path(post.thumbnail_path)
    if not p.exists():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "thumbnail file missing")
    return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})


@router.get("/{post_id}/preview")
def get_preview(
    post_id: str,
    db: Session = Depends(get_session),
    _user: User = Depends(current_user),
):
    """Serve a 1600-px preview JPEG. Generated on first request, cached on the photo volume."""
    post = db.get(Post, post_id)
    if not post:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "post not found")
    preview = storage.preview_path(post_id)
    if not preview.exists():
        if not post.original_path:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "original not on disk (purged or never uploaded)")
        src = Path(post.original_path)
        if not src.exists():
            raise HTTPException(status.HTTP_404_NOT_FOUND, "original file missing")
        try:
            image.make_preview(src, preview)
        except Exception as e:
            log.exception("preview generation failed for %s", post_id)
            raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, f"preview generation failed: {e}")
    return FileResponse(
        preview,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=86400"},
    )


class AutoWindow(BaseModel):
    """Normalized 0..1 crop window."""
    x: float
    y: float
    w: float
    h: float


class CropAnchor(BaseModel):
    """What the Instagram auto-crop will anchor on, in 0..1 source coordinates.

    `source` says where the point came from, which is what the UI actually needs to
    label it: the photographer's own focal point, a detected face, or the centre
    fallback when there's nothing to go on.
    """
    anchor_x: float
    anchor_y: float
    source: Literal["focal", "face", "center"]
    focal_x: float | None
    focal_y: float | None
    auto: AutoWindow


@router.get("/{post_id}/crop-anchor", response_model=CropAnchor)
def get_crop_anchor(
    post_id: str,
    ignore_focal: bool = Query(False),
    db: Session = Depends(get_session),
    _user: User = Depends(current_user),
):
    """The point the Instagram auto-crop anchors on, plus the window it would cut.

    A photographer-set focal point wins outright and skips detection — it's both wasted
    work and a worse answer than the one they already gave. Otherwise this runs face
    detection and falls back to the centre.

    Returning the window as well as the point keeps the crop math in one place: the
    editor draws the box the worker will actually cut instead of approximating it, so
    moving the anchor moves the preview.

    Uses the preview (1600-px) if available — fast enough that the user doesn't see a
    spinner on the modal open, and accurate enough for "pick a starting position."
    """
    post = db.get(Post, post_id)
    if not post:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "post not found")

    # ignore_focal is how the crop editor asks "what would this be if I hadn't set a
    # point?" — it owns the unsaved focal point itself, and needs the detection answer
    # to offer "reset to detected face" without a save round-trip first.
    focal = None if ignore_focal else ig_variant.focal_for(post)
    anchor = focal
    source = "focal"

    if anchor is None:
        # Prefer the preview (smaller, fast Haar pass) and only fall back to original if
        # the preview hasn't been generated yet.
        img: Path | None = None
        preview = storage.preview_path(post_id)
        if preview.exists():
            img = preview
        elif post.original_path and Path(post.original_path).exists():
            img = Path(post.original_path)

        detected = None
        if img is not None:
            try:
                detected = faces.detect_face_center(img)
            except Exception:
                log.exception("face detect failed for %s", post_id)
        anchor = detected or (0.5, 0.5)
        source = "face" if detected else "center"

    floor, _ratio_key, _tested = ig_variant.supported_floor(db)
    ratio = (post.width / post.height) if post.width and post.height else None
    target = ig_variant.MAX_ASPECT if (ratio and ratio > ig_variant.MAX_ASPECT) else floor
    ax, ay, aw, ah = ig_variant.auto_window(
        post.width or 0, post.height or 0, target_ratio=target, anchor=anchor
    )
    return CropAnchor(
        anchor_x=anchor[0],
        anchor_y=anchor[1],
        source=source,
        focal_x=focal[0] if focal else None,
        focal_y=focal[1] if focal else None,
        auto=AutoWindow(x=ax, y=ay, w=aw, h=ah),
    )


@router.get("/{post_id}/ig-preview")
def get_ig_crop_preview(
    post_id: str,
    fit: str = Query("crop", regex="^(crop|pad|pad_blur)$"),
    offset: float | None = Query(None, ge=0.0, le=1.0),
    rx: float | None = Query(None, ge=0.0, le=1.0),
    ry: float | None = Query(None, ge=0.0, le=1.0),
    rw: float | None = Query(None, gt=0.0, le=1.0),
    rh: float | None = Query(None, gt=0.0, le=1.0),
    db: Session = Depends(get_session),
    _user: User = Depends(current_user),
):
    """Live preview of the auto-transform the worker will apply at Instagram fanout
    time — drives the crop slider in the metadata editor. offset=None uses the same
    face-anchored auto position the worker would. X-IG-Ratio names the target ratio
    (3:4 vs 4:5 — depends on what the runtime probe has learned about Meta's floor)."""
    post = db.get(Post, post_id)
    if not post:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "post not found")
    try:
        rect = None
        if None not in (rx, ry, rw, rh):
            rect = (rx, ry, rw, rh)
        data, ratio_key = ig_variant.render_preview(
            db, post, fit=fit, offset=offset, rect=rect
        )
    except FileNotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e))
    except Exception as e:
        log.exception("ig-preview render failed for %s", post_id)
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, f"render failed: {e}")
    return Response(
        content=data,
        media_type="image/jpeg",
        headers={
            "X-IG-Ratio": ratio_key,
            "Cache-Control": "private, max-age=60",
        },
    )


class InstagramFormat(BaseModel):
    caption: str
    hashtags: list[str]
    title: str | None
    description: str | None
    alt_text: str | None
    signature: str | None
    posted_to_instagram_at: datetime | None
    ig_boosted_at: datetime | None = None
    sizes: list[str]


def _read_signature(db: Session) -> str | None:
    row = db.execute(select(AppConfig).where(AppConfig.key == "instagram_signature")).scalar_one_or_none()
    return row.value if row and row.value else None


@router.get("/{post_id}/instagram", response_model=InstagramFormat)
def get_instagram_format(
    post_id: str,
    extra_performer_post_ids: str | None = Query(
        None,
        description=(
            "Comma-separated list of additional post IDs. Performers tagged on any of "
            "these posts are merged (deduped by performer ID) into the mention/hashtag "
            "block. Used by the Reels builder so a Reel's caption aggregates performers "
            "across every photo in the sequence, not just the cover."
        ),
    ),
    db: Session = Depends(get_session),
    _user: User = Depends(current_user),
):
    post = db.get(Post, post_id)
    if not post:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "post not found")
    signature = _read_signature(db)

    # Unified context for the cover post: performers + venue (mentions) and show/city
    # (hashtags only). For Reels with extra photos, also union-in performers from those
    # extra photos so the caption credits everyone in the sequence, not just whoever
    # was on the cover.
    ctx = performers_svc.caption_context_for_post(db, post)
    perf_mention = ctx.mention_block
    perf_hashtags = list(ctx.hashtag_tokens)

    if extra_performer_post_ids:
        seen_handles = {h.lstrip("@").lower() for h in perf_mention.split() if h}
        seen_hash_keys = {h.lstrip("#").lower() for h in perf_hashtags}
        for extra_id in (s.strip() for s in extra_performer_post_ids.split(",")):
            if not extra_id or extra_id == post_id:
                continue
            for p in performers_svc.get_post_performers(db, extra_id):
                # Only add if not already present (handle-key or fallback-token-key match).
                handle_key = p.instagram_handle.lower() if p.instagram_handle else None
                token_key = (
                    p.instagram_handle if p.instagram_handle
                    else "".join(ch for ch in p.display_name if ch.isalnum())
                ).lower()
                if handle_key and handle_key not in seen_handles:
                    perf_mention = (perf_mention + " " if perf_mention else "") + f"@{p.instagram_handle}"
                    seen_handles.add(handle_key)
                if token_key and token_key not in seen_hash_keys:
                    perf_hashtags.append(
                        f"#{p.instagram_handle}" if p.instagram_handle
                        else f"#{''.join(ch for ch in p.display_name if ch.isalnum())}"
                    )
                    seen_hash_keys.add(token_key)

    base_caption = instagram.build_caption(
        title=post.title,
        description=caption_text.description_for("instagram", post),
        signature=signature,
    )
    if perf_mention:
        # Caption is title \n\n description \n\n signature; we insert mentions before
        # signature if signature is present, otherwise at the end.
        if signature and signature.strip() and base_caption.endswith(signature.strip()):
            head = base_caption[: -len(signature.strip())].rstrip("\n")
            caption = f"{head}\n\n{perf_mention}\n\n{signature.strip()}" if head else f"{perf_mention}\n\n{signature.strip()}"
        else:
            caption = f"{base_caption}\n\n{perf_mention}" if base_caption else perf_mention
    else:
        caption = base_caption

    # Hashtag block: performer hashtags first (specific, attribution), then post tags.
    hashtags = list(perf_hashtags)
    seen = {h.lower() for h in hashtags}
    for h in instagram.build_hashtags(post.tags):
        if h.lower() not in seen:
            seen.add(h.lower())
            hashtags.append(h)

    return InstagramFormat(
        caption=caption,
        hashtags=hashtags,
        title=post.title,
        description=post.description,
        alt_text=post.alt_text,
        signature=signature,
        posted_to_instagram_at=post.posted_to_instagram_at,
        ig_boosted_at=post.ig_boosted_at,
        sizes=list(instagram.SIZES.keys()),
    )


@router.get("/{post_id}/instagram-image")
def get_instagram_image(
    post_id: str,
    fmt: str = Query("square", regex="^(square|portrait)$"),
    fit: str = Query("pad", regex="^(pad|crop)$"),
    bg: str = Query("black", regex="^(black|white)$"),
    db: Session = Depends(get_session),
    _user: User = Depends(current_user),
):
    """Render IG-sized JPEG bytes. Falls back to the cached preview if the original was purged
    after the retention window — preview is 1600px so still well above IG's 1080px target."""
    post = db.get(Post, post_id)
    if not post:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "post not found")

    src: Path | None = None
    if post.original_path and Path(post.original_path).exists():
        src = Path(post.original_path)
    else:
        preview = storage.preview_path(post_id)
        if preview.exists():
            src = preview
    if src is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "no source image available (original purged and no preview cached)",
        )

    try:
        data = instagram.render_image(src, fmt=fmt, fit=fit, bg=bg)
    except Exception as e:
        log.exception("instagram render failed for %s", post_id)
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, f"render failed: {e}")

    base = (post.title or post.original_filename or post_id).strip()
    filename = _ascii_filename(f"{base} - IG {fmt}", ".jpg")
    return Response(
        content=data,
        media_type="image/jpeg",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, max-age=300",
        },
    )


class IgPostNowResponse(BaseModel):
    queued: bool
    status: str


@router.post("/{post_id}/instagram/post-now", response_model=IgPostNowResponse)
def instagram_post_now(
    post_id: str,
    db: Session = Depends(get_session),
    _user: User = Depends(current_user),
):
    """Queue this post for automated Instagram publish — replaces the old copy-paste
    flow. We don't publish in-request: the portrait path uploads a staging variant and
    waits out CDN propagation, which can blow past proxy timeouts. Instead the row goes
    `pending` with next_retry_at=now and the worker's per-minute retry job fires it,
    reusing the exact scheduler fanout path (variant pipeline included)."""
    post = db.get(Post, post_id)
    if not post:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "post not found")
    cred = db.execute(
        select(PlatformCredential).where(PlatformCredential.platform == "instagram")
    ).scalar_one_or_none()
    if not cred or not cred.access_token:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Instagram isn't connected — Settings → Platforms → Instagram.",
        )
    if post.status not in ("posted", "late", "failed"):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Post hasn't been published yet — Instagram fires automatically as part of "
            "the scheduled fan-out.",
        )
    # Meta ingests from a public URL rather than an upload, so the photo has to be
    # somewhere public. That used to mean Flickr, and this check said so. Since R2
    # staging shipped it means our own bucket, and Flickr is not in the Instagram path
    # at all — the scheduler's copy of this rule was updated then and this one was not,
    # which left the manual recovery refusing to run in the situation it exists for:
    # Flickr unavailable or deliberately skipped for this post.
    #
    # Nothing publishes here. The row is queued and the worker runs the same fanout
    # path, which does its own R2-aware check before uploading.
    if not post.flickr_photo_id and not r2.configured():
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Instagram needs the photo on a public URL — configure R2 staging "
            "(Settings → Platforms) or publish this post to Flickr first.",
        )
    pp = db.get(PostPlatform, (post_id, cred.id))
    if pp and pp.status == "posted":
        raise HTTPException(status.HTTP_409_CONFLICT, "Already posted to Instagram.")
    if not pp:
        pp = PostPlatform(post_id=post_id, platform_id=cred.id)
        db.add(pp)
    pp.status = "pending"
    pp.error_message = None
    # Naive UTC to match the retry job's comparison clock.
    pp.next_retry_at = datetime.now(timezone.utc).replace(tzinfo=None)
    events.log_event(
        db, post_id=post_id, event_type="instagram_queued", actor="user",
        details={"attempt": (pp.retry_count or 0) + 1},
    )
    db.commit()
    return IgPostNowResponse(queued=True, status="pending")


class InstagramMarkBody(BaseModel):
    posted: bool = True


@router.patch("/{post_id}/instagram", response_model=PostOut)
def mark_instagram_posted(
    post_id: str,
    body: InstagramMarkBody,
    db: Session = Depends(get_session),
    _user: User = Depends(current_user),
):
    post = db.get(Post, post_id)
    if not post:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "post not found")
    post.posted_to_instagram_at = datetime.now(timezone.utc) if body.posted else None
    post.updated_at = datetime.now(timezone.utc)
    events.log_event(
        db,
        post_id=post_id,
        event_type="instagram_posted" if body.posted else "instagram_unmarked",
        actor="user",
    )
    db.commit()
    db.refresh(post)
    return PostOut.from_post(post)


class InstagramBoostBody(BaseModel):
    boosted: bool


@router.patch("/{post_id}/instagram/boost", response_model=PostOut)
def mark_instagram_boosted(
    post_id: str,
    body: InstagramBoostBody,
    db: Session = Depends(get_session),
    _user: User = Depends(current_user),
):
    """Flag (or unflag) a post as paid-boosted on Instagram.

    A boost is bought for the Instagram media, and a carousel is one media, so the flag
    is applied to every frame of the carousel. Flagging only the frame the user had open
    would leave the rest in the organic numbers. Re-flagging a post that is already
    flagged keeps the original timestamp.
    """
    post = db.get(Post, post_id)
    if not post:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "post not found")
    targets = [post]
    if post.carousel_id:
        targets = db.execute(
            select(Post).where(Post.carousel_id == post.carousel_id)
        ).scalars().all()
    now = datetime.now(timezone.utc)
    for p in targets:
        if body.boosted == (p.ig_boosted_at is not None):
            continue
        p.ig_boosted_at = now if body.boosted else None
        p.updated_at = now
        events.log_event(
            db,
            post_id=p.id,
            event_type="instagram_boosted" if body.boosted else "instagram_unboosted",
            actor="user",
        )
    db.commit()
    db.refresh(post)
    return PostOut.from_post(post)


# ---- Instagram manual engagement tracking -----------------------------------------
# IG has no public API for personal accounts, so we let the user log activity by hand:
# a likes count (stored as an EngagementSnapshot row) and individual comments (real
# PostComment rows tagged platform="instagram"). This data flows through the same Activity
# views as the auto-synced platforms — by-post aggregation surfaces both, and the comment
# stream merges IG comments alongside Flickr/Bluesky/Pixelfed ones.

class IGLikesUpdate(BaseModel):
    count: int = Field(ge=0, le=10_000_000)


@router.get("/{post_id}/instagram/engagement")
def get_ig_engagement(
    post_id: str,
    db: Session = Depends(get_session),
    _user: User = Depends(current_user),
) -> dict[str, Any]:
    post = db.get(Post, post_id)
    if not post:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "post not found")
    latest_snap = db.execute(
        select(EngagementSnapshot)
        .where(EngagementSnapshot.post_id == post_id, EngagementSnapshot.platform == "instagram")
        .order_by(EngagementSnapshot.sampled_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    comments = db.execute(
        select(PostComment)
        .where(PostComment.post_id == post_id, PostComment.platform == "instagram")
        .order_by(PostComment.posted_at.desc().nulls_last(), PostComment.fetched_at.desc())
    ).scalars().all()
    return {
        "likes_count": int(latest_snap.likes) if latest_snap else 0,
        "comments_count": len(comments),
        "last_updated_at": latest_snap.sampled_at.isoformat() if latest_snap else None,
        "comments": [
            {
                "id": c.id,
                "author_handle": c.author_handle,
                "body": c.body,
                "posted_at": c.posted_at.isoformat() if c.posted_at else None,
                "fetched_at": c.fetched_at.isoformat(),
            }
            for c in comments
        ],
    }


@router.put("/{post_id}/instagram/likes")
def set_ig_likes(
    post_id: str,
    body: IGLikesUpdate,
    db: Session = Depends(get_session),
    _user: User = Depends(current_user),
) -> dict[str, Any]:
    """Record a likes-count snapshot for IG. Each call appends a new row, preserving the
    history series so analytics can show growth over time."""
    post = db.get(Post, post_id)
    if not post:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "post not found")
    db.add(
        EngagementSnapshot(
            post_id=post_id,
            platform="instagram",
            likes=body.count,
            comments_count=db.execute(
                select(func.count(PostComment.id)).where(
                    PostComment.post_id == post_id,
                    PostComment.platform == "instagram",
                )
            ).scalar() or 0,
        )
    )
    db.commit()
    return {"ok": True, "likes_count": body.count}


class IGCommentCreate(BaseModel):
    author_handle: str = Field(min_length=1, max_length=100)
    body: str = Field(min_length=1, max_length=2200)
    posted_at: datetime | None = None


@router.post("/{post_id}/instagram/comments")
def add_ig_comment(
    post_id: str,
    body: IGCommentCreate,
    db: Session = Depends(get_session),
    _user: User = Depends(current_user),
) -> dict[str, Any]:
    """Log a new manually-typed IG comment. Stored as a real PostComment row so it appears
    in the Activity stream and the per-post comments section alongside auto-synced ones."""
    post = db.get(Post, post_id)
    if not post:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "post not found")

    # Normalize the handle: strip leading @, lowercase. Then prepend @ for display.
    handle_raw = body.author_handle.strip().lstrip("@")
    handle = f"@{handle_raw}"

    # Synthesize a stable remote_id so re-adding doesn't clash. Use the timestamp + a short
    # hash of the body so the same comment text from the same user can't be silently deduped
    # if logged twice (probably distinct events).
    import hashlib
    seed = f"{post_id}|{handle_raw}|{body.body}|{datetime.utcnow().timestamp()}"
    remote_id = f"manual-{hashlib.sha1(seed.encode()).hexdigest()[:16]}"

    posted_at = body.posted_at or datetime.now(timezone.utc).replace(tzinfo=None)
    if posted_at.tzinfo is not None:
        posted_at = posted_at.astimezone(timezone.utc).replace(tzinfo=None)

    new_comment = PostComment(
        post_id=post_id,
        platform="instagram",
        remote_id=remote_id,
        author_handle=handle,
        author_display_name=handle_raw,
        author_url=f"https://instagram.com/{handle_raw}",
        body=body.body.strip(),
        posted_at=posted_at,
    )
    db.add(new_comment)
    db.commit()
    db.refresh(new_comment)
    return {
        "ok": True,
        "id": new_comment.id,
        "author_handle": new_comment.author_handle,
        "body": new_comment.body,
        "posted_at": new_comment.posted_at.isoformat() if new_comment.posted_at else None,
    }


@router.delete("/{post_id}/instagram/comments/{comment_id}")
def delete_ig_comment(
    post_id: str,
    comment_id: int,
    db: Session = Depends(get_session),
    _user: User = Depends(current_user),
) -> dict[str, Any]:
    c = db.execute(
        select(PostComment).where(
            PostComment.id == comment_id,
            PostComment.post_id == post_id,
            PostComment.platform == "instagram",
        )
    ).scalar_one_or_none()
    if not c:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "comment not found")
    db.delete(c)
    db.commit()
    return {"ok": True, "removed": comment_id}


class RedditFormat(BaseModel):
    title_clean: str
    title_with_oc: str
    subreddits: list[dict]  # [{name, submit_url, submit_url_with_oc}]
    reddit_posted_at: datetime | None
    image_path: str  # url for the full-image download endpoint


@router.get("/{post_id}/reddit", response_model=RedditFormat)
def get_reddit_format(
    post_id: str,
    db: Session = Depends(get_session),
    _user: User = Depends(current_user),
):
    post = db.get(Post, post_id)
    if not post:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "post not found")

    # Pull saved subreddits from app_config; fall back to a sensible default.
    cfg_row = db.execute(
        select(AppConfig).where(AppConfig.key == "reddit_subreddits")
    ).scalar_one_or_none()
    raw = (cfg_row.value if cfg_row and cfg_row.value else "").split()
    sub_names = [s for s in raw if s]

    title_clean = (post.title or post.original_filename or "").strip()
    # Reddit caps titles at 300 chars.
    if len(title_clean) > 300:
        title_clean = title_clean[:299].rstrip() + "…"
    title_oc = f"[OC] {title_clean}" if title_clean else "[OC]"
    if len(title_oc) > 300:
        title_oc = title_oc[:299].rstrip() + "…"

    from urllib.parse import quote
    subs: list[dict] = []
    for name in sub_names:
        # Reddit's submit URL accepts ?title= for image submissions; the user still has to
        # drag the image into the form (Reddit requires an authenticated upload).
        base = f"https://www.reddit.com/r/{name}/submit"
        subs.append({
            "name": name,
            "submit_url": f"{base}?title={quote(title_clean)}",
            "submit_url_with_oc": f"{base}?title={quote(title_oc)}",
        })

    return RedditFormat(
        title_clean=title_clean,
        title_with_oc=title_oc,
        subreddits=subs,
        reddit_posted_at=post.reddit_posted_at,
        image_path=f"/api/posts/{post_id}/full-image",
    )


class RedditMarkBody(BaseModel):
    posted: bool = True


@router.patch("/{post_id}/reddit", response_model=PostOut)
def mark_reddit_posted(
    post_id: str,
    body: RedditMarkBody,
    db: Session = Depends(get_session),
    _user: User = Depends(current_user),
):
    post = db.get(Post, post_id)
    if not post:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "post not found")
    post.reddit_posted_at = datetime.now(timezone.utc) if body.posted else None
    post.updated_at = datetime.now(timezone.utc)
    events.log_event(
        db,
        post_id=post_id,
        event_type="reddit_posted" if body.posted else "reddit_unmarked",
        actor="user",
    )
    db.commit()
    db.refresh(post)
    return PostOut.from_post(post)


@router.get("/{post_id}/reddit-image")
def get_reddit_image(
    post_id: str,
    db: Session = Depends(get_session),
    _user: User = Depends(current_user),
):
    """Reddit-optimized JPEG: 2048px long edge, sRGB-converted, EXIF preserved, ~2-3 MB.

    Falls back to the cached preview if the original was purged. Returns as a download
    with a sensible filename so the user just drags into Reddit's submit form.
    """
    post = db.get(Post, post_id)
    if not post:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "post not found")

    src: Path | None = None
    if post.original_path and Path(post.original_path).exists():
        src = Path(post.original_path)
    else:
        preview = storage.preview_path(post_id)
        if preview.exists():
            src = preview
    if src is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "no source image (original purged and no preview cached)",
        )

    try:
        data = reddit.render_image(src)
    except Exception as e:
        log.exception("reddit render failed for %s", post_id)
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, f"render failed: {e}")

    base = (post.title or post.original_filename or post_id).strip()
    safe = _ascii_filename(f"{base} - Reddit", ".jpg")
    return Response(
        content=data,
        media_type="image/jpeg",
        headers={
            "Content-Disposition": f'attachment; filename="{safe}"',
            "Cache-Control": "private, max-age=300",
        },
    )


@router.get("/{post_id}/full-image")
def get_full_image(
    post_id: str,
    db: Session = Depends(get_session),
    _user: User = Depends(current_user),
):
    """Serve the full-resolution JPEG of a post for manual upload to other platforms (Reddit
    drag-and-drop, etc.). Falls back to the cached 1600px preview if the original was purged
    after retention. Streams as a download with a sensible filename."""
    post = db.get(Post, post_id)
    if not post:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "post not found")

    src: Path | None = None
    if post.original_path and Path(post.original_path).exists():
        src = Path(post.original_path)
    else:
        preview = storage.preview_path(post_id)
        if preview.exists():
            src = preview
    if src is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "no source image (original purged and no preview cached)",
        )

    base = (post.title or post.original_filename or post_id).strip()
    safe = _ascii_filename(base, ".jpg")
    return FileResponse(
        src,
        media_type="image/jpeg",
        filename=safe,
        headers={"Cache-Control": "private, max-age=300"},
    )


class RepostFlickrResponse(BaseModel):
    post: PostOut
    flickr_deleted: bool
    flickr_delete_error: str | None


@router.post("/{post_id}/repost-flickr", response_model=RepostFlickrResponse)
def repost_to_flickr(
    post_id: str,
    db: Session = Depends(get_session),
    _user: User = Depends(current_user),
):
    """Delete this photo from Flickr and queue it to re-post immediately.

    Useful when a previous upload had a bug we've since fixed (e.g. stripped EXIF). Faves,
    views, and comments on the old Flickr photo are LOST — Flickr ties those to the photo ID
    and the new upload will be a fresh photo.

    We don't touch Bluesky/Pixelfed: those posts already happened and the scheduler's fanout
    will skip already-posted platforms on the next fire (so only Flickr re-fires).
    """
    post = db.get(Post, post_id)
    if not post:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "post not found")
    if not post.original_path or not Path(post.original_path).exists():
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "original file no longer on disk (purged after retention period). Can't re-post.",
        )

    flickr_deleted = False
    flickr_delete_error: str | None = None
    if post.flickr_photo_id:
        try:
            flickr.rest_call(db, "flickr.photos.delete", photo_id=post.flickr_photo_id)
            flickr_deleted = True
        except Exception as e:
            # If Flickr says the photo is already gone (deleted manually), proceed anyway.
            msg = str(e)
            if getattr(e, "code", None) == 1 or "not found" in msg.lower():
                log.info(
                    "post %s: flickr photo %s already gone, continuing repost",
                    post_id[:8], post.flickr_photo_id,
                )
                flickr_deleted = True  # treat as success — end state is the same
            else:
                # An unconfirmed delete must retain the old archive identity. Otherwise
                # a permission/network failure discards our only link to a still-live photo.
                raise HTTPException(409, f"Flickr photo could not be deleted: {msg}") from e

        # The remote delete cannot share SQLite's transaction, but invalidation and
        # requeue can. A failed commit leaves the old id available for a safe retry
        # (Flickr then answers 'not found'); never clear unrelated machine-tag matches.
        db.execute(delete(FlickrPhoto).where(
            FlickrPhoto.flickr_photo_id == post.flickr_photo_id))

    # Wipe engagement rows tied to the old flickr_photo_id; otherwise analytics will conflate
    # old-photo data with the new photo's history.
    db.execute(delete(FlickrEngagement).where(FlickrEngagement.post_id == post_id))

    # Reset Flickr-side state. Keep title/description/tags/album/group selections — those are
    # the user's content, not platform output.
    now = datetime.now(timezone.utc)
    old_flickr_id = post.flickr_photo_id
    post.flickr_photo_id = None
    post.flickr_url = None
    post.posted_at = None
    post.status = "pending"
    post.scheduled_at = now
    post.next_retry_at = None
    post.retry_count = 0
    post.error_message = None
    post.updated_at = now

    events.log_event(
        db,
        post_id=post_id,
        event_type="manual_repost",
        actor="user",
        details={
            "previous_flickr_photo_id": old_flickr_id,
            "flickr_deleted": flickr_deleted,
            "flickr_delete_error": flickr_delete_error,
        },
    )
    db.commit()
    db.refresh(post)

    return RepostFlickrResponse(
        post=PostOut.from_post(post),
        flickr_deleted=flickr_deleted,
        flickr_delete_error=flickr_delete_error,
    )
