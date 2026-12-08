"""Classify platform failures into what the operator should actually DO about them.

A boolean `permanent` flag answers "retry or not" and nothing else. It cannot say
*this channel is dead until you re-authorise*, which is the one failure that never
resolves on its own — and which retried silently, nightly, for two weeks when Flickr's
OAuth scope changed and the staging sweep lost delete permission.

Five categories, each mapping to a different response:

    RETRY          transient (5xx, rate limit, network). Back off and try again.
    BAD_CONTENT    the post itself is wrong. Retrying re-submits the same bad thing.
    REFRESH_TOKEN  the token is stale but the grant is intact. Refresh, then retry.
    REAUTH         the grant is gone or insufficient. Only the user can fix it, by
                   reconnecting the account. Retrying is pure waste.
    UNKNOWN        unrecognised. Treated as retryable so a novel transient failure
                   isn't misfiled as fatal, but surfaced so the mapping can be taught.

REAUTH is the category that earns this module. It's the one that stops the retry loop
and puts a reconnect prompt in front of the user instead.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

from services.redact import redact


class FailureCategory(str, Enum):
    RETRY = "retry"
    BAD_CONTENT = "bad_content"
    REFRESH_TOKEN = "refresh_token"
    REAUTH = "reauth"
    UNKNOWN = "unknown"


# Categories where trying the identical request again cannot possibly help.
_TERMINAL = {FailureCategory.BAD_CONTENT, FailureCategory.REAUTH}


@dataclass(frozen=True)
class PublishFailure:
    """The classified form of a platform exception."""
    platform: str
    category: FailureCategory
    user_message: str          # written for the photographer, not the log
    detail: str                # the raw platform text, kept for the activity log
    code: str | None = None

    @property
    def retryable(self) -> bool:
        return self.category not in _TERMINAL

    @property
    def requires_reauth(self) -> bool:
        return self.category is FailureCategory.REAUTH


# --- per-platform rules -------------------------------------------------------------
#
# Matched against the lowercased exception text. Ordered: first hit wins, so put the
# specific patterns above the general ones.

_RULES: dict[str, list[tuple[str, FailureCategory, str]]] = {
    "flickr": [
        # Flickr error 98/99 are the login/permission family. 99 is what the staging
        # sweep hits when the stored token predates the delete scope.
        (r"insufficient permissions|requires delete privileges|error 99",
         FailureCategory.REAUTH,
         "Flickr needs reconnecting — the saved permission doesn't allow this action."),
        (r"login failed|invalid auth token|oauth_problem|token_rejected|error 98",
         FailureCategory.REAUTH,
         "Flickr needs reconnecting — the saved login is no longer valid."),
        (r"filesize|file size|too large|invalid file|photo not found",
         FailureCategory.BAD_CONTENT,
         "Flickr rejected this photo."),
        (r"rate limit|too many requests|\b429\b",
         FailureCategory.RETRY,
         "Flickr is rate-limiting; it will retry shortly."),
    ],
    "instagram": [
        # A publish was sent and its outcome is unknown (timeout, reset, 5xx). Retryable,
        # but the retry does not publish blind: it asks Meta about the checkpointed
        # container first (instagram._publish_resumable). FIRST in this list:
        # the embedded Meta text (a 5xx body) can contain anything, and only a 5xx or a
        # transport failure is ever reported this way, so no other rule applies.
        (r"publish outcome (still )?unconfirmed",
         FailureCategory.RETRY,
         "Instagram may already have published this; FramePost will confirm before "
         "trying again."),
        # Our own pre-flight probe (services/media_probe) found the image/video URL not
        # serving, so no container was created. Transient by construction — the URL is
        # re-staged next attempt. Above the REAUTH rules: the probe reasons it quotes
        # ("HTTP 403" from a stale presign) say nothing about the Instagram token.
        (r"(image|video) url unreachable",
         FailureCategory.RETRY,
         "The photo's public URL wasn't reachable, so nothing was sent to Instagram; "
         "it will retry."),
        # 190 = invalid/expired token; 10 & 200 = permission not granted.
        (r"error validating access token|session has been invalidated|code.?:?\s*190"
         r"|oauthexception|access token.*expired",
         FailureCategory.REAUTH,
         "Instagram needs reconnecting — the access token is no longer valid."),
        (r"missing ig_user_id|reconnect instagram|permission|not authorized"
         r"|code.?:?\s*(10|200)\b",
         FailureCategory.REAUTH,
         "Instagram needs reconnecting — a required permission is missing."),
        # Meta's fetcher racing CDN propagation of a just-uploaded Flickr derivative.
        # Verified 2026-09-09: the identical URL that failed here returned 200 to Meta
        # minutes later, so this is transient despite Meta setting is_transient=false
        # and despite the 400. Must stay ABOVE the BAD_CONTENT rule — first match wins.
        (r"media download has failed|media could not be fetched|couldn't fetch"
         r"|only photo or video can be accepted|2207052",
         FailureCategory.RETRY,
         "Instagram couldn't fetch the image yet; it will retry shortly."),
        # The other half of the same story, on the publish call rather than the fetch.
        # Meta answers the container status check with FINISHED and then rejects
        # media_publish because the media is not actually replicated yet. Observed
        # 2026-09-19: container, FINISHED and the 400 all landed inside 400ms, and the
        # message itself asks for a wait. A container that genuinely failed comes back
        # ERROR or EXPIRED from the status poll instead, so this text is always the
        # race. Must stay ABOVE the BAD_CONTENT rule — first match wins.
        (r"not ready for publishing|media is not ready",
         FailureCategory.RETRY,
         "Instagram wasn't ready to publish yet; it will retry shortly."),
        (r"aspect ratio|caption.*too long|unsupported format"
         r"|invalid image|2207",
         FailureCategory.BAD_CONTENT,
         "Instagram rejected this post's image or caption."),
        (r"rate limit|too many|application request limit|\b(4|17|32|613)\b.*limit",
         FailureCategory.RETRY,
         "Instagram is rate-limiting; it will retry shortly."),
    ],
    "bluesky": [
        (r"invalid.*(identifier|password)|authentication required|expiredtoken"
         r"|invalidtoken|account is deactivated",
         FailureCategory.REAUTH,
         "Bluesky needs reconnecting — the app password was rejected."),
        (r"blob too large|unsupported|invalid record|text too long",
         FailureCategory.BAD_CONTENT,
         "Bluesky rejected this post."),
        (r"rate ?limit|upstream|\b429\b|\b50[0234]\b",
         FailureCategory.RETRY,
         "Bluesky is unavailable or rate-limiting; it will retry shortly."),
    ],
    "pixelfed": [
        (r"unauthorized|invalid.?token|revoked|\b401\b",
         FailureCategory.REAUTH,
         "Pixelfed needs reconnecting — the saved token was rejected."),
        (r"unprocessable|validation|too large|unsupported|\b422\b",
         FailureCategory.BAD_CONTENT,
         "Pixelfed rejected this post."),
        (r"rate ?limit|\b429\b|\b50[0234]\b",
         FailureCategory.RETRY,
         "Pixelfed is unavailable or rate-limiting; it will retry shortly."),
    ],
    "tumblr": [
        (r"unauthorized|invalid.?(access.?)?token|expired|not connected|reconnect|\b401\b",
         FailureCategory.REAUTH,
         "Tumblr needs reconnecting — the saved token was rejected."),
        (r"8004|cannot upload|too large|bad request|unsupported|\b400\b|\b413\b|\b422\b",
         FailureCategory.BAD_CONTENT,
         "Tumblr rejected this post."),
        (r"limit exceeded|rate ?limit|\b429\b|\b50[0234]\b",
         FailureCategory.RETRY,
         "Tumblr is unavailable or rate-limiting; it will retry shortly."),
    ],
    "pinterest": [
        (r"unauthorized|invalid.?(access.?)?token|expired|\b401\b",
         FailureCategory.REAUTH,
         "Pinterest needs reconnecting — the saved token was rejected."),
        (r"trial|not approved|scope|\b403\b",
         FailureCategory.REAUTH,
         "Pinterest needs reconnecting — the app lacks the required access."),
        (r"invalid.*(board|image|url)|too large|validation",
         FailureCategory.BAD_CONTENT,
         "Pinterest rejected this pin."),
        (r"rate ?limit|\b429\b|\b50[0234]\b",
         FailureCategory.RETRY,
         "Pinterest is rate-limiting; it will retry shortly."),
    ],
}

# Applied to every platform after its own rules miss. Generic transport symptoms.
_FALLBACK: list[tuple[str, FailureCategory, str]] = [
    (r"\b(timeout|timed out|connection|temporarily|unavailable|\b50[0234]\b)\b",
     FailureCategory.RETRY,
     "The platform was unreachable; it will retry shortly."),
]


def classify(platform: str, err: BaseException) -> PublishFailure:
    """Map a platform exception onto a category and a message worth showing a human."""
    # `detail` is stored and shown; an exception that isn't one of the platform errors
    # (an httpx error that escaped an adapter) can still quote a URL with a token in it.
    # The rules below never match on a secret, so masking first changes no category.
    text = redact(str(err)) or err.__class__.__name__
    low = text.lower()
    code = getattr(err, "code", None)

    # Flickr's structured code survives wording changes and upload/REST formatting
    # differences. The old text-only match missed exceptions carrying code=98/99.
    if platform == "flickr" and str(code) in {"98", "99"}:
        return PublishFailure(
            platform=platform, category=FailureCategory.REAUTH,
            user_message="Flickr needs reconnecting — the saved login or permission was refused.",
            detail=text[:1000], code=str(code),
        )

    for pattern, category, message in _RULES.get(platform, []) + _FALLBACK:
        if re.search(pattern, low):
            return PublishFailure(
                platform=platform, category=category, user_message=message,
                detail=text[:1000], code=str(code) if code is not None else None,
            )

    # Fall back to the adapter's own judgement where it has one. A `permanent` flag
    # still tells us not to retry, we just can't say anything more specific than that.
    if getattr(err, "permanent", False):
        return PublishFailure(
            platform=platform, category=FailureCategory.BAD_CONTENT,
            user_message=f"{platform.title()} rejected this post.",
            detail=text[:1000], code=str(code) if code is not None else None,
        )

    return PublishFailure(
        platform=platform, category=FailureCategory.UNKNOWN,
        user_message=f"{platform.title()} failed for an unrecognised reason; it will retry.",
        detail=text[:1000], code=str(code) if code is not None else None,
    )
