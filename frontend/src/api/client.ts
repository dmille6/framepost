// Thin fetch wrapper. Reads the CSRF cookie and echoes it on state-changing calls.

const BASE = ""; // same-origin: nginx proxies /api and /health.

const UNSAFE = new Set(["POST", "PUT", "PATCH", "DELETE"]);

function readCookie(name: string): string | null {
  const match = document.cookie.match(new RegExp(`(?:^|; )${name}=([^;]*)`));
  return match ? decodeURIComponent(match[1]) : null;
}

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
    public payload: unknown = null,
  ) {
    super(message);
  }
}

export async function apiFetch<T>(path: string, init: RequestInit = {}): Promise<T> {
  const method = (init.method ?? "GET").toUpperCase();
  const headers = new Headers(init.headers);
  // Don't force JSON content-type on FormData uploads — let the browser set the boundary.
  if (
    init.body &&
    !headers.has("Content-Type") &&
    !(init.body instanceof FormData)
  ) {
    headers.set("Content-Type", "application/json");
  }
  if (UNSAFE.has(method)) {
    const csrf = readCookie("framepost_csrf");
    if (csrf) headers.set("X-CSRF-Token", csrf);
  }
  const res = await fetch(`${BASE}${path}`, {
    credentials: "same-origin",
    ...init,
    method,
    headers,
  });
  if (!res.ok) {
    let payload: unknown = null;
    let message = res.statusText;
    try {
      payload = await res.json();
      const detail = (payload as { detail?: unknown })?.detail;
      if (typeof detail === "string") message = detail;
      else if (detail && typeof detail === "object" && "message" in detail) {
        message = String((detail as { message: unknown }).message);
      }
    } catch { /* not JSON */ }
    // Session died (expired cookie, backend restart). Broadcast so AuthProvider can
    // flip the app to the login screen instead of every widget failing cryptically.
    // /api/auth/* is excluded — a 401 from login/me is normal flow, not session death.
    if (res.status === 401 && !path.startsWith("/api/auth/")) {
      window.dispatchEvent(new Event("framepost:unauthorized"));
    }
    throw new ApiError(res.status, message, payload);
  }
  return res.status === 204 ? (undefined as T) : ((await res.json()) as T);
}

export type HealthPayload = {
  status: "ok" | "degraded" | "down";
  worker_alive: boolean;
  db_writable: boolean;
  photo_volume_writable: boolean;
  photo_volume_free_gb: number;
  flickr_last_success: string | null;
  last_backup: string | null;
  backup_warnings: string[];
  platform_warnings: { platform: string; severity: string; message: string }[];
  version: string;
};

export const fetchHealth = () => apiFetch<HealthPayload>("/health");

export type Me = { id: number; username: string };

export const fetchMe = () => apiFetch<Me>("/api/auth/me");

export const login = (username: string, password: string) =>
  apiFetch<Me>("/api/auth/login", {
    method: "POST",
    body: JSON.stringify({ username, password }),
  });

export const logout = () => apiFetch<{ ok: true }>("/api/auth/logout", { method: "POST" });

export type PreflightFinding = {
  level: "blocker" | "warning";
  code: string;
  message: string;
  destination: string | null;
};

export type Preflight = {
  ready: boolean;        // nothing wrong at all
  deliverable: boolean;  // will publish, possibly worse than it should
  blockers: PreflightFinding[];
  warnings: PreflightFinding[];
};

export type Post = {
  // Attached by the drafts list. Absent elsewhere, so treat undefined as "unknown"
  // rather than "ready".
  preflight?: Preflight | null;
  id: string;
  title: string | null;
  description: string | null;
  tags: string | null;
  original_filename: string | null;
  file_size_bytes: number | null;
  width: number | null;
  height: number | null;
  captured_at: string | null;
  camera_make: string | null;
  camera_model: string | null;
  lens: string | null;
  focal_length: number | null;
  iso: number | null;
  shutter_speed: string | null;
  aperture: number | null;
  sha256: string | null;
  privacy: string | null;
  safety_level: string | null;
  content_type: string | null;
  status: string;
  scheduled_at: string | null;
  posted_to_instagram_at: string | null;
  reddit_posted_at: string | null;
  target_platforms: string[] | null;
  groups_overridden?: boolean;
  // Structured context (migration 0014). venue_id references venues.id; show/city are
  // free text typeahead'd from past values; alt_text is AI-generated.
  venue_id: string | null;
  show: string | null;
  city: string | null;
  alt_text: string | null;
  // IG auto-transform (0015): fit mode + crop-window nudge. null = crop / face-auto.
  ig_fit: "crop" | "pad" | "pad_blur" | null;
  ig_crop_offset: number | null;
  ig_crop_x: number | null;
  ig_crop_y: number | null;
  ig_crop_w: number | null;
  ig_crop_h: number | null;
  ig_crop_ratio: string | null;
  // Photographer-set crop anchor (0022); null = fall back to face detection.
  ig_focal_x: number | null;
  ig_focal_y: number | null;
  // Carousel membership (0023); position 0 is the cover. Null on ordinary posts.
  carousel_id: string | null;
  carousel_position: number | null;
  // Opt in to appending the camera/lens/exposure line to the description (0020).
  // shot_info is read-only: the server formats the exact line include_exif appends.
  include_exif: boolean;
  shot_info: string | null;
  // Server-formatted camera body ("Sony α7R IV" rather than the raw "SONY ILCE-7RM4").
  camera_name: string;
  created_at: string;
};

export type UploadResponse = { post: Post; duplicate_of: string | null };

export type DuplicateDetail = {
  message: string;
  duplicate_of: string;
  existing_title: string | null;
  existing_filename: string | null;
};

export const listDrafts = () => apiFetch<Post[]>("/api/posts");

export const getPost = (id: string) => apiFetch<Post>(`/api/posts/${id}`);

export function uploadFile(file: File, allowDuplicate = false) {
  const fd = new FormData();
  fd.append("file", file);
  const path = `/api/posts/upload${allowDuplicate ? "?allow_duplicate=true" : ""}`;
  return apiFetch<UploadResponse>(path, { method: "POST", body: fd });
}

export type UploadStage = "uploading" | "processing" | "done";

/** Upload with byte-level progress + stage tracking. Returns the same UploadResponse but
 *  `onProgress` is called throughout: while bytes stream out (`uploading` 0→1) and once the
 *  upload completes (`processing` while waiting on server-side pipeline). */
export function uploadFileWithProgress(
  file: File,
  options: {
    allowDuplicate?: boolean;
    onProgress: (stage: UploadStage, fraction: number) => void;
  },
): Promise<UploadResponse> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    const path = `/api/posts/upload${options.allowDuplicate ? "?allow_duplicate=true" : ""}`;
    xhr.open("POST", path, true);
    xhr.responseType = "text";

    const csrf = readCookie("framepost_csrf");
    if (csrf) xhr.setRequestHeader("X-CSRF-Token", csrf);

    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) {
        options.onProgress("uploading", e.loaded / e.total);
      }
    };
    xhr.upload.onload = () => {
      // All bytes sent; server is now processing. We don't get further progress events
      // from the server-side pipeline, so just flip the stage.
      options.onProgress("processing", 1);
    };
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        try {
          const parsed = xhr.responseText ? JSON.parse(xhr.responseText) : {};
          options.onProgress("done", 1);
          resolve(parsed);
        } catch (e) {
          reject(new ApiError(xhr.status, "couldn't parse response", null));
        }
        return;
      }
      let payload: unknown = null;
      let message = xhr.statusText;
      try {
        payload = JSON.parse(xhr.responseText);
        const detail = (payload as { detail?: unknown })?.detail;
        if (typeof detail === "string") message = detail;
        else if (detail && typeof detail === "object" && "message" in detail) {
          message = String((detail as { message: unknown }).message);
        }
      } catch { /* not JSON */ }
      reject(new ApiError(xhr.status, message, payload));
    };
    xhr.onerror = () => reject(new ApiError(0, "network error", null));
    xhr.onabort = () => reject(new ApiError(0, "upload aborted", null));

    const fd = new FormData();
    fd.append("file", file);
    xhr.send(fd);
  });
}

export type PostUpdate = Partial<{
  title: string | null;
  description: string | null;
  tags: string | null;
  privacy: string;
  safety_level: string;
  content_type: string;
  target_platforms: string[] | null;
  venue_id: string | null;
  show: string | null;
  city: string | null;
  alt_text: string | null;
  ig_fit: "crop" | "pad" | "pad_blur" | null;
  ig_crop_offset: number | null;
  ig_crop_x: number | null;
  ig_crop_y: number | null;
  ig_crop_w: number | null;
  ig_crop_h: number | null;
  ig_crop_ratio: string | null;
  ig_focal_x: number | null;
  ig_focal_y: number | null;
  include_exif: boolean;
}>;

export type DraftWriteOptions = { autosave?: boolean; draft_only?: boolean };
function draftWriteQuery(options?: DraftWriteOptions): string {
  const params = new URLSearchParams();
  if (options?.autosave) params.set("autosave", "true");
  if (options?.draft_only) params.set("draft_only", "true");
  return params.size ? `?${params}` : "";
}

export const updatePost = (id: string, body: PostUpdate, options?: DraftWriteOptions) =>
  apiFetch<Post>(`/api/posts/${id}${draftWriteQuery(options)}`, { method: "PATCH", body: JSON.stringify(body) });

/** Live preview URL for the Instagram auto-transform (crop slider in the editor).
 *  Plain <img src> — auth rides on the session cookie. */
export function igPreviewUrl(id: string, fit: string, offset: number | null): string {
  const params = new URLSearchParams({ fit });
  if (offset !== null) params.set("offset", offset.toFixed(3));
  return `/api/posts/${id}/ig-preview?${params}`;
}

export const deletePost = (id: string) =>
  apiFetch<{ ok: true; post_id: string; was_on_flickr: boolean }>(
    `/api/posts/${id}`,
    { method: "DELETE" },
  );

export const thumbnailUrl = (id: string) => `/api/posts/${id}/thumbnail`;
export const previewUrl = (id: string) => `/api/posts/${id}/preview`;

export type InstagramFormat = {
  caption: string;
  hashtags: string[];
  title: string | null;
  description: string | null;
  alt_text: string | null;
  signature: string | null;
  posted_to_instagram_at: string | null;
  ig_boosted_at: string | null;
  sizes: string[];
};

/** What the Instagram auto-crop will anchor on, and the window it would cut.
 *  `source` is what the UI labels: the photographer's own point, a detected face, or
 *  the centre fallback when there was nothing to go on. */
export type CropAnchor = {
  anchor_x: number;
  anchor_y: number;
  source: "focal" | "face" | "center";
  focal_x: number | null;
  focal_y: number | null;
  auto: { x: number; y: number; w: number; h: number };
};

/** ignoreFocal asks what auto would do with no focal point stored — the crop editor
 *  holds the unsaved point itself and needs the detection answer underneath it. */
/** A carousel: several posts that publish as one Instagram post. */
export type CarouselFrame = {
  post_id: string;
  position: number;
  title: string | null;
  original_filename: string | null;
  width: number | null;
  height: number | null;
};

export type CarouselResult = {
  carousel_id: string | null;
  frames: CarouselFrame[];
  /** Non-empty means nothing was changed. */
  errors: string[];
};

export const createCarousel = (
  postIds: string[],
  leadId: string,
  opts: { dryRun?: boolean } = {},
) =>
  apiFetch<CarouselResult>("/api/carousels", {
    method: "POST",
    body: JSON.stringify({ post_ids: postIds, lead_id: leadId, dry_run: !!opts.dryRun }),
  });

export const fetchCarousel = (carouselId: string) =>
  apiFetch<CarouselResult>(`/api/carousels/${carouselId}`);

export const reorderCarousel = (carouselId: string, orderedIds: string[]) =>
  apiFetch<CarouselResult>(`/api/carousels/${carouselId}`, {
    method: "PATCH",
    body: JSON.stringify({ ordered_ids: orderedIds }),
  });

export const ungroupCarousel = (carouselId: string) =>
  apiFetch<{ ok: true; freed: number }>(`/api/carousels/${carouselId}`, {
    method: "DELETE",
  });

export const fetchCropAnchor = (postId: string, ignoreFocal = false) =>
  apiFetch<CropAnchor>(
    `/api/posts/${postId}/crop-anchor${ignoreFocal ? "?ignore_focal=true" : ""}`,
  );

export const fetchInstagramFormat = (
  postId: string,
  opts: { extraPerformerPostIds?: string[] } = {},
) => {
  const extras = (opts.extraPerformerPostIds ?? []).filter((id) => id && id !== postId);
  const qs = extras.length
    ? `?extra_performer_post_ids=${encodeURIComponent(extras.join(","))}`
    : "";
  return apiFetch<InstagramFormat>(`/api/posts/${postId}/instagram${qs}`);
};

export const instagramImageUrl = (
  postId: string,
  fmt: "square" | "portrait",
  fit: "pad" | "crop",
  bg: "black" | "white",
) => `/api/posts/${postId}/instagram-image?fmt=${fmt}&fit=${fit}&bg=${bg}`;

/** Queue automated IG publish (replaces the copy-paste flow). Worker fires within a minute. */
export const igPostNow = (postId: string) =>
  apiFetch<{ queued: boolean; status: string }>(`/api/posts/${postId}/instagram/post-now`, {
    method: "POST",
  });

/** Flag a post as paid-boosted on Instagram; the server applies it to the whole carousel. */
export const markInstagramBoosted = (postId: string, boosted: boolean) =>
  apiFetch<Post>(`/api/posts/${postId}/instagram/boost`, {
    method: "PATCH",
    body: JSON.stringify({ boosted }),
  });

export const markInstagramPosted = (postId: string, posted: boolean) =>
  apiFetch<Post>(`/api/posts/${postId}/instagram`, {
    method: "PATCH",
    body: JSON.stringify({ posted }),
  });

// ---- Instagram manual engagement tracking ----
export type IGComment = {
  id: number;
  author_handle: string | null;
  body: string;
  posted_at: string | null;
  fetched_at: string;
};

export type IGEngagement = {
  likes_count: number;
  comments_count: number;
  last_updated_at: string | null;
  comments: IGComment[];
};

export const fetchIGEngagement = (postId: string) =>
  apiFetch<IGEngagement>(`/api/posts/${postId}/instagram/engagement`);

export const setIGLikes = (postId: string, count: number) =>
  apiFetch<{ ok: true; likes_count: number }>(
    `/api/posts/${postId}/instagram/likes`,
    { method: "PUT", body: JSON.stringify({ count }) },
  );

export const addIGComment = (postId: string, author_handle: string, body: string) =>
  apiFetch<IGComment & { ok: true }>(
    `/api/posts/${postId}/instagram/comments`,
    {
      method: "POST",
      body: JSON.stringify({ author_handle, body }),
    },
  );

export const deleteIGComment = (postId: string, commentId: number) =>
  apiFetch<{ ok: true; removed: number }>(
    `/api/posts/${postId}/instagram/comments/${commentId}`,
    { method: "DELETE" },
  );

export type RepostFlickrResponse = {
  post: Post;
  flickr_deleted: boolean;
  flickr_delete_error: string | null;
};

export const repostToFlickr = (postId: string) =>
  apiFetch<RepostFlickrResponse>(`/api/posts/${postId}/repost-flickr`, {
    method: "POST",
  });

// ---- Reddit copy-paste assist ----
export type RedditSubredditShortcut = {
  name: string;
  submit_url: string;
  submit_url_with_oc: string;
};

export type RedditFormat = {
  title_clean: string;
  title_with_oc: string;
  subreddits: RedditSubredditShortcut[];
  reddit_posted_at: string | null;
  image_path: string;
};

export const fetchRedditFormat = (postId: string) =>
  apiFetch<RedditFormat>(`/api/posts/${postId}/reddit`);

export const markRedditPosted = (postId: string, posted: boolean) =>
  apiFetch<Post>(`/api/posts/${postId}/reddit`, {
    method: "PATCH",
    body: JSON.stringify({ posted }),
  });

export const fullImageUrl = (postId: string) => `/api/posts/${postId}/full-image`;
export const redditImageUrl = (postId: string) => `/api/posts/${postId}/reddit-image`;

export type ScheduledItem = {
  id: string;
  title: string | null;
  description: string | null;
  original_filename: string | null;
  width: number | null;
  height: number | null;
  scheduled_at: string | null;
  status: string;
  posted_at: string | null;
  error_message: string | null;
  carousel_id: string | null;
  carousel_position: number | null;
  // Labelling for the Shoots view. The grouping key comes from original_filename above;
  // these two only name the group. See lib/shoots.ts for why `show` is not the key.
  captured_at: string | null;
  show: string | null;
};

export const listScheduled = (fromIso?: string, toIso?: string) => {
  const qs = new URLSearchParams();
  if (fromIso) qs.set("from", fromIso);
  if (toIso) qs.set("to", toIso);
  const path = `/api/schedule${qs.size ? `?${qs.toString()}` : ""}`;
  return apiFetch<ScheduledItem[]>(path);
};

export const schedulePost = (postId: string, scheduledAtIso: string) =>
  apiFetch<Post>("/api/schedule", {
    method: "POST",
    body: JSON.stringify({ post_id: postId, scheduled_at: scheduledAtIso }),
  });

export const unschedulePost = (postId: string) =>
  apiFetch<{ ok: true }>(`/api/schedule/${postId}`, { method: "DELETE" });

export const postNow = (postId: string) =>
  apiFetch<{ ok: true; scheduled_at: string }>(`/api/schedule/${postId}/post-now`, {
    method: "POST",
  });

export type PopularHours = {
  hours: number[];
  learned: boolean;      // false = these are defaults, not measured
  configured: boolean;   // set by hand in Settings; overrides the learned ranking
  sample_posts: number;  // Instagram posts old enough to have a 7-day reading
  platform: string;
  window: string;
  min_posts: number;     // how many are needed before ranking means anything
};

export const fetchPopularHours = () =>
  apiFetch<PopularHours>("/api/schedule/popular-hours");

export type SmartFillSlot = {
  post_id: string;
  title: string | null;
  original_filename: string | null;
  scheduled_at: string | null;
  skipped_reason: string | null;
};

export type SmartFillResponse = {
  slots: SmartFillSlot[];
  scheduled: number;
  skipped: number;
  confirmed: boolean;
  carousel_synced: number;
};

export type ConfirmSlot = {
  post_id: string;
  scheduled_at: string;
};

export type SmartFillRequest = {
  post_ids: string[];
  time_of_day: string;     // HH:MM
  cadence_days: number;
  start_date: string;      // YYYY-MM-DD
  skip_weekends: boolean;
  confirm: boolean;
  mode?: "sequential" | "random_scatter";
  // Required when confirm is true: the exact pairs from the preview. The server
  // regenerates a different schedule on every call, so confirming without echoing
  // what was shown saves dates the operator never saw.
  slots?: ConfirmSlot[];
};

export const smartFill = (body: SmartFillRequest) =>
  apiFetch<SmartFillResponse>("/api/schedule/smart-fill", {
    method: "POST",
    body: JSON.stringify(body),
  });

export type WatchConfig = {
  enabled: boolean;
  path: string;
  status: string;
  last_imported_at: string | null;
  last_error: string | null;
  error_count: number;
};

export const fetchWatchConfig = () => apiFetch<WatchConfig>("/api/config/watch");

export const updateWatchConfig = (body: Partial<{ enabled: boolean; path: string }>) =>
  apiFetch<WatchConfig>("/api/config/watch", {
    method: "PUT",
    body: JSON.stringify(body),
  });

export type FlickrStatus = {
  connected: boolean;
  account_name: string | null;
  connected_at: string | null;
  key_version: number | null;
};

export const fetchFlickrStatus = () => apiFetch<FlickrStatus>("/api/platforms/flickr/status");

export const disconnectFlickr = () =>
  apiFetch<{ ok: true }>("/api/platforms/flickr/disconnect", { method: "POST" });

// Connect is a top-level browser navigation, not a fetch — OAuth needs to redirect
// the user's window to flickr.com.
export const flickrConnectUrl = "/api/platforms/flickr/connect";

export type HistoryPost = {
  id: string;
  title: string | null;
  description: string | null;
  tags: string | null;
  original_filename: string | null;
  width: number | null;
  height: number | null;
  captured_at: string | null;
  camera_make: string | null;
  camera_model: string | null;
  camera_name: string;
  lens: string | null;
  iso: number | null;
  shutter_speed: string | null;
  aperture: number | null;
  status: string;
  scheduled_at: string | null;
  posted_at: string | null;
  flickr_photo_id: string | null;
  flickr_url: string | null;
  // Flickr's own rating: 0 safe, 1 moderate, 2 restricted. Above 0 is hidden logged-out.
  flickr_safety_level?: number | null;
  error_message: string | null;
  retry_count: number;
  posted_to_instagram_at: string | null;
  reddit_posted_at: string | null;
  // Published frames are only reachable through their carousel, so the row has to name it.
  carousel_id: string | null;
  carousel_position: number | null;
};

export type TimelineEvent = {
  id: number;
  event_type: string;
  actor: string;
  details: Record<string, unknown> | null;
  created_at: string;
};

/** Every frame of a carousel in full, in slide order, whatever their status. */
export const fetchCarouselPosts = (carouselId: string) =>
  apiFetch<Post[]>(`/api/carousels/${carouselId}/posts`);

export const listHistory = (q?: string, statuses?: string[]) => {
  const qs = new URLSearchParams();
  if (q) qs.set("q", q);
  for (const s of statuses ?? []) qs.append("status", s);
  const path = `/api/published${qs.size ? `?${qs.toString()}` : ""}`;
  return apiFetch<HistoryPost[]>(path);
};

export const fetchPostEvents = (id: string) =>
  apiFetch<TimelineEvent[]>(`/api/published/${id}/events`);

export type PostPlatformStatus = {
  platform: string;
  account_name: string | null;
  instance_url: string | null;
  status: string;
  remote_id: string | null;
  remote_url: string | null;
  posted_at: string | null;
  error_message: string | null;
  retry_count: number;
};

export const fetchPostPlatforms = (id: string) =>
  apiFetch<PostPlatformStatus[]>(`/api/published/${id}/platforms`);

// ---- Bluesky ----
export type BlueskyStatus = {
  connected: boolean;
  handle: string | null;
  instance_url?: string;
  connected_at?: string | null;
  last_success_at?: string | null;
  last_error?: string | null;
  default_target?: boolean;
};

export const fetchBlueskyStatus = () =>
  apiFetch<BlueskyStatus>("/api/platforms/bluesky/status");

export const connectBluesky = (handle: string, app_password: string) =>
  apiFetch<{ ok: true; handle: string; connected_at: string | null }>(
    "/api/platforms/bluesky/connect",
    { method: "POST", body: JSON.stringify({ handle, app_password }) },
  );

export const disconnectBluesky = () =>
  apiFetch<{ ok: true; removed: boolean }>("/api/platforms/bluesky/disconnect", { method: "POST" });

export const testBluesky = () =>
  apiFetch<{ ok: true; handle: string; display_name: string | null; followers: number }>(
    "/api/platforms/bluesky/test",
    { method: "POST", body: JSON.stringify({}) },
  );

// ---- Pixelfed ----
export type PixelfedStatus = {
  connected: boolean;
  pending?: boolean;
  account: string | null;
  instance_url: string | null;
  profile_url?: string | null;
  connected_at?: string | null;
  last_success_at?: string | null;
  last_error?: string | null;
  default_target?: boolean;
};

export const fetchPixelfedStatus = () =>
  apiFetch<PixelfedStatus>("/api/platforms/pixelfed/status");

export const pixelfedConnectUrl = (instance: string) =>
  `/api/platforms/pixelfed/connect?instance=${encodeURIComponent(instance)}`;

export const disconnectPixelfed = () =>
  apiFetch<{ ok: true; removed: boolean }>("/api/platforms/pixelfed/disconnect", { method: "POST" });

// ---- Tumblr ----
export type TumblrStatus = {
  connected: boolean;
  configured?: boolean;
  pending?: boolean;
  account: string | null;
  user_name?: string | null;
  blog?: string | null;
  blog_url?: string | null;
  post_state?: "published" | "draft";
  callback_url?: string;
  last_success_at?: string | null;
  last_error?: string | null;
  default_target?: boolean;
};

export type TumblrBlog = { name: string; title: string; url: string; primary: boolean };

export const fetchTumblrStatus = () =>
  apiFetch<TumblrStatus>("/api/platforms/tumblr/status");

export const tumblrConnectUrl = () => `/api/platforms/tumblr/connect`;

export const disconnectTumblr = () =>
  apiFetch<{ ok: true; removed: boolean }>("/api/platforms/tumblr/disconnect", { method: "POST" });

export const fetchTumblrBlogs = () =>
  apiFetch<{ blogs: TumblrBlog[] }>("/api/platforms/tumblr/blogs");

export const updateTumblrSettings = (body: { blog?: string; post_state?: "published" | "draft" }) =>
  apiFetch<TumblrStatus>("/api/platforms/tumblr/settings", {
    method: "PUT",
    body: JSON.stringify(body),
  });

// ---- Pinterest ----
export type PinterestStatus = {
  connected: boolean;
  pending?: boolean;
  account: string | null;
  profile_url?: string | null;
  default_board_id?: string | null;
  default_board_name?: string | null;
  connected_at?: string | null;
  last_success_at?: string | null;
  last_error?: string | null;
  default_target?: boolean;
  token_expires?: string | null;
};

export type PinterestBoard = {
  id: string;
  name: string;
  privacy?: string | null;
  pin_count?: number | null;
};

export const fetchPinterestStatus = () =>
  apiFetch<PinterestStatus>("/api/platforms/pinterest/status");

export const pinterestConnectUrl = () => `/api/platforms/pinterest/connect`;

export const disconnectPinterest = () =>
  apiFetch<{ ok: true; removed: boolean }>("/api/platforms/pinterest/disconnect", { method: "POST" });

export const fetchPinterestBoards = () =>
  apiFetch<{ boards: PinterestBoard[] }>("/api/platforms/pinterest/boards");

export const setPinterestDefaultBoard = (board_id: string, board_name: string) =>
  apiFetch<{ ok: true }>(
    "/api/platforms/pinterest/default-board",
    { method: "PUT", body: JSON.stringify({ board_id, board_name }) },
  );

// ---- shared default-target toggle ----
// ---- Instagram (API publishing via Instagram Login token) ----
export type InstagramStatus = {
  connected: boolean;
  account: string | null;
  account_type?: string | null;
  profile_url?: string | null;
  connected_at?: string | null;
  token_expires?: string | null;
  last_success_at?: string | null;
  last_error?: string | null;
  default_target?: boolean;
};

export const fetchInstagramStatus = () =>
  apiFetch<InstagramStatus>("/api/platforms/instagram/status");

export const connectInstagram = (access_token: string) =>
  apiFetch<{ ok: true; account: string; connected_at: string | null }>(
    "/api/platforms/instagram/connect",
    { method: "POST", body: JSON.stringify({ access_token }) },
  );

export const disconnectInstagram = () =>
  apiFetch<{ ok: true; removed: boolean }>("/api/platforms/instagram/disconnect", { method: "POST" });

export const testInstagram = () =>
  apiFetch<{
    ok: true;
    account: string | null;
    quota_usage: number | null;
    quota_total: number | null;
    token_expires: string | null;
  }>("/api/platforms/instagram/test", { method: "POST", body: JSON.stringify({}) });

export const setPlatformDefaultTarget = (platform: string, default_target: boolean) =>
  apiFetch<{ ok: true; default_target: boolean }>(
    `/api/platforms/${platform}/default-target`,
    { method: "PATCH", body: JSON.stringify({ default_target }) },
  );

// ---- Activity feed (cross-platform comments + likes) ----
export type CommentActivityItem = {
  kind: "comment" | "like" | "engagement";
  id: number;
  post_id: string;
  post_title: string | null;
  platform: string;
  author_handle: string | null;
  author_display_name: string | null;
  author_url: string | null;
  body: string;
  posted_at: string | null;
  fetched_at: string;
  seen_at: string | null;
};

export const fetchCommentActivity = (only_unread = false, limit = 100, offset = 0) => {
  const qs = new URLSearchParams({ limit: String(limit), offset: String(offset) });
  if (only_unread) qs.set("only_unread", "true");
  return apiFetch<CommentActivityItem[]>(`/api/activity?${qs.toString()}`);
};

export type PlatformBreakdown = {
  likes: number;
  comments: number;
  unread: number;
};

export type PostActivitySummary = {
  post_id: string;
  post_title: string | null;
  flickr_url: string | null;
  posted_at: string | null;
  newest_activity_at: string | null;
  total_likes: number;
  total_comments: number;
  unread: number;
  platforms: Record<string, PlatformBreakdown>;
};

export const fetchActivityByPost = (limit = 100) =>
  apiFetch<PostActivitySummary[]>(`/api/activity/by-post?limit=${limit}`);

export const fetchActivityUnreadCount = () =>
  apiFetch<{ unread: number }>("/api/activity/unread-count");

export const markAllActivitySeen = () =>
  apiFetch<{ marked: number }>("/api/activity/mark-all-seen", { method: "POST" });

export const syncActivityNow = () =>
  apiFetch<Record<string, { sampled: number; comments_new: number; errors: number }>>(
    "/api/activity/sync-now",
    { method: "POST" },
  );

export type PostComment = {
  id: number;
  platform: string;
  author_handle: string | null;
  author_display_name: string | null;
  author_url: string | null;
  body: string;
  posted_at: string | null;
  fetched_at: string;
  seen_at: string | null;
};

export const fetchPostComments = (postId: string) =>
  apiFetch<PostComment[]>(`/api/published/${postId}/comments`);


// ---- Title templates ----
export type TemplateField = {
  key: string;
  label: string;
  placeholder?: string | null;
};

export type TitleTemplate = {
  id: string;
  name: string;
  title_template: string;
  description_template: string | null;
  fields: TemplateField[];
  sort_order: number;
};

export type TitleTemplateInput = {
  name: string;
  title_template: string;
  description_template: string | null;
  fields: TemplateField[];
  sort_order: number;
};

export const listTitleTemplates = () =>
  apiFetch<TitleTemplate[]>("/api/title-templates");

export const createTitleTemplate = (body: TitleTemplateInput) =>
  apiFetch<TitleTemplate>("/api/title-templates", {
    method: "POST",
    body: JSON.stringify(body),
  });

export const updateTitleTemplate = (id: string, body: TitleTemplateInput) =>
  apiFetch<TitleTemplate>(`/api/title-templates/${id}`, {
    method: "PUT",
    body: JSON.stringify(body),
  });

export const deleteTitleTemplate = (id: string) =>
  apiFetch<{ ok: true }>(`/api/title-templates/${id}`, { method: "DELETE" });


// ---- unified connected-platforms list (for per-post targeting UI) ----
export type ConnectedPlatform = {
  platform: string;
  label: string;
  account_name: string | null;
  instance_url?: string;
  default_target: boolean;
};

export const listConnectedPlatforms = () =>
  apiFetch<ConnectedPlatform[]>("/api/platforms");

export type Album = {
  id: string;
  flickr_album_id: string | null;
  name: string;
  description: string | null;
  photo_count: number;
  last_synced_at: string | null;
};

export const listAlbums = () => apiFetch<Album[]>("/api/albums");
export const triggerAlbumSync = () =>
  apiFetch<{ synced: number }>("/api/albums/sync", { method: "POST" });
export const getPostAlbums = (postId: string) =>
  apiFetch<string[]>(`/api/albums/post/${postId}`);
export const setPostAlbums = (postId: string, albumIds: string[], options?: DraftWriteOptions) =>
  apiFetch<string[]>(`/api/albums/post/${postId}${draftWriteQuery(options)}`, {
    method: "PUT",
    body: JSON.stringify({ album_ids: albumIds }),
  });

export type Group = {
  id: string;
  flickr_group_id: string | null;
  name: string;
  category: string | null;
  daily_limit: number | null;
  limit_period: string;
  match_tags: string | null;
  content_notes: string | null;
  no_watermark: boolean;
  default_enabled: boolean;
  /** Read-only, from the daily flickr.groups.getInfo sync. null = never synced or
   *  Flickr omitted it -- unknown, not zero. */
  member_count: number | null;
  pool_count: number | null;
  stats_synced_at: string | null;
};

export type GroupInput = Omit<Group, "id" | "member_count" | "pool_count" | "stats_synced_at">;

export const listGroups = () => apiFetch<Group[]>("/api/groups");

export type RoutedGroup = {
  id: string;
  name: string;
  category: string | null;
  /** Tags on the post that satisfied this group's rule; empty for an unconditional group. */
  matched: string[];
};

/** Groups a post carrying `tags` would be submitted to. Server-side so the preview
 *  cannot drift from services/group_routing.py, which decides it for real at publish. */
export const previewGroupRouting = (tags: string) =>
  apiFetch<RoutedGroup[]>("/api/groups/route-preview", {
    method: "POST",
    body: JSON.stringify({ tags }),
  });
export const createGroup = (body: GroupInput) =>
  apiFetch<Group>("/api/groups", { method: "POST", body: JSON.stringify(body) });
export const updateGroup = (id: string, body: GroupInput) =>
  apiFetch<Group>(`/api/groups/${id}`, { method: "PUT", body: JSON.stringify(body) });
export const deleteGroup = (id: string) =>
  apiFetch<{ ok: true }>(`/api/groups/${id}`, { method: "DELETE" });
export const getPostGroups = (postId: string) =>
  apiFetch<string[]>(`/api/groups/post/${postId}`);
/** `useRouting` hands the post back to automatic routing; the id list is then ignored.
 *  Without it an empty list means "no groups", which is a different thing. */
export const setPostGroups = (postId: string, groupIds: string[], useRouting = false, options?: DraftWriteOptions) =>
  apiFetch<string[]>(`/api/groups/post/${postId}${draftWriteQuery(options)}`, {
    method: "PUT",
    body: JSON.stringify({ group_ids: groupIds, use_routing: useRouting }),
  });

export type AppConfigMap = Record<string, string | null>;

export const fetchAppConfig = () => apiFetch<AppConfigMap>("/api/config");

export const patchAppConfig = (changes: Record<string, string | number>) =>
  apiFetch<AppConfigMap>("/api/config", {
    method: "PATCH",
    body: JSON.stringify(changes),
  });

export type DiskUsage = {
  photo_root: string;
  total_bytes: number;
  used_bytes: number;
  free_bytes: number;
  used_percent: number;
  warning_percent: number;
  hardstop_gb: number;
};

export const fetchDiskUsage = () => apiFetch<DiskUsage>("/api/system/disk");

export type DiskSamplePoint = {
  sampled_at: string;
  total_bytes: number;
  used_bytes: number;
  free_bytes: number;
};

export const fetchDiskHistory = (hours: number) =>
  apiFetch<DiskSamplePoint[]>(`/api/system/disk-history?hours=${hours}`);

export type ActivityRow = {
  id: number;
  post_id: string;
  post_title: string | null;
  post_filename: string | null;
  event_type: string;
  actor: string;
  details: Record<string, unknown> | null;
  created_at: string;
};

export const fetchActivity = (params?: { limit?: number; offset?: number; event_type?: string; actor?: string }) => {
  const qs = new URLSearchParams();
  if (params?.limit) qs.set("limit", String(params.limit));
  if (params?.offset) qs.set("offset", String(params.offset));
  if (params?.event_type) qs.set("event_type", params.event_type);
  if (params?.actor) qs.set("actor", params.actor);
  const path = `/api/system/activity${qs.size ? `?${qs.toString()}` : ""}`;
  return apiFetch<ActivityRow[]>(path);
};

export type DayPoint = { day: string; imported: number; posted: number; failed: number };
export type MetricsResponse = {
  window_days: number;
  daily: DayPoint[];
  totals: { imported: number; posted: number; failed: number };
  counts_now: Record<string, number>;
  retry_rate: number;
  success_rate: number;
  avg_upload_seconds: number | null;
};

export const fetchMetrics = (days: number) =>
  apiFetch<MetricsResponse>(`/api/system/metrics?days=${days}`);

export type AnalyticsOverview = {
  posts_with_engagement: number;
  total_views: number;
  total_faves: number;
  total_comments: number;
  last_sync: string | null;
};
export type TimeSlot = {
  dow: number;
  hour: number;
  posts: number;
  avg_views: number;
  avg_faves: number;
  avg_comments: number;
};
export type GroupStat = {
  group_id: string;
  name: string;
  category: string | null;
  submissions: number;
  accepted: number;
  failed: number;
  avg_views: number;
  avg_faves: number;
  avg_comments: number;
};
export type TagStat = {
  tag: string;
  posts: number;
  avg_views: number;
  avg_faves: number;
  avg_comments: number;
};
export type TopPost = {
  post_id: string;
  title: string | null;
  flickr_url: string | null;
  posted_at: string | null;
  views: number;
  faves: number;
  comments: number;
};

export const fetchAnalyticsOverview = () =>
  apiFetch<AnalyticsOverview>("/api/analytics/overview");
export const fetchBestTimes = () => apiFetch<TimeSlot[]>("/api/analytics/best-times");

// ---- Cross-platform analytics (reads engagement_snapshots, all platforms) ----

export type PlatformSummary = {
  platform: string;
  connected: boolean;
  posts: number;
  median_quality: number | null;
  median_likes: number | null;
  median_comments: number | null;
  median_reach: number | null;
  median_views: number | null;
  median_reposts?: number | null;
  saves_per_1k: number | null;
  shares_per_1k: number | null;
  comments_per_1k: number | null;
  visits_per_1k: number | null;
  follows_per_1k: number | null;
  low_sample: boolean;
};

export type LeaderboardRow = {
  key: string;
  label: string;
  posts: number;
  median_quality: number | null;
  saves_per_1k: number | null;
  comments_per_1k: number | null;
  visits_per_1k: number | null;
  lift: number | null;
  low_sample: boolean;
  last_posted: string | null;
};

export type AccountPoint = {
  date: string;
  followers: number | null;
  reach: number | null;
  profile_views: number | null;
  accounts_engaged: number | null;
  website_clicks: number | null;
};

export type TopPostV2 = {
  post_id: string;
  title: string | null;
  platform: string;
  posted_at: string | null;
  quality: number;
  likes: number;
  comments: number;
  views: number | null;
  reach: number | null;
  reposts?: number | null;
  saves: number | null;
  shares: number | null;
  profile_visits: number | null;
  follows: number | null;
  saves_per_1k: number | null;
  comments_per_1k: number | null;
  flickr_url: string | null;
};

const win = (w: string | null) => (w ? `&window=${w}` : "");

export const fetchPlatformSummaries = (window: string | null) =>
  apiFetch<PlatformSummary[]>(`/api/analytics/platforms?_=1${win(window)}`);

export const fetchLeaderboard = (
  dimension: string,
  platform: string | null,
  window: string | null,
) =>
  apiFetch<LeaderboardRow[]>(
    `/api/analytics/leaderboard?dimension=${dimension}${platform ? `&platform=${platform}` : ""}${win(window)}`,
  );

export const fetchAccountTrend = (platform = "instagram", days = 90) =>
  apiFetch<AccountPoint[]>(`/api/analytics/account-trend?platform=${platform}&days=${days}`);

export const fetchTopPostsV2 = (platform: string | null, window: string | null) =>
  apiFetch<TopPostV2[]>(
    `/api/analytics/top-posts-v2?limit=12${platform ? `&platform=${platform}` : ""}${win(window)}`,
  );
export const fetchGroupStats = () => apiFetch<GroupStat[]>("/api/analytics/groups");
export const fetchTagStats = (minPosts = 2, limit = 40) =>
  apiFetch<TagStat[]>(`/api/analytics/tags?min_posts=${minPosts}&limit=${limit}`);
export const fetchTopPosts = (sort: "views" | "faves" | "comments" = "faves", limit = 10) =>
  apiFetch<TopPost[]>(`/api/analytics/top-posts?sort=${sort}&limit=${limit}`);
export const triggerEngagementSync = () =>
  apiFetch<{ sampled: number; errors: number }>("/api/analytics/sync", { method: "POST" });

export type BackupFile = {
  name: string;
  size_bytes: number;
  created_at: string;
};

export const listBackups = () => apiFetch<BackupFile[]>("/api/system/backups");

export const runBackup = () =>
  apiFetch<BackupFile>("/api/system/backups", { method: "POST" });

export const changePassword = (current_password: string, new_password: string) =>
  apiFetch<{ ok: true }>("/api/auth/change-password", {
    method: "POST",
    body: JSON.stringify({ current_password, new_password }),
  });

export type TagProfile = {
  id: string;
  name: string;
  tags: string;
  is_default: boolean;
  sort_order: number;
};

export type TagProfileInput = {
  name: string;
  tags: string;
  sort_order?: number;
};

export const listProfiles = () => apiFetch<TagProfile[]>("/api/profiles");
export const createProfile = (body: TagProfileInput) =>
  apiFetch<TagProfile>("/api/profiles", { method: "POST", body: JSON.stringify(body) });
export const updateProfile = (id: string, body: TagProfileInput) =>
  apiFetch<TagProfile>(`/api/profiles/${id}`, { method: "PUT", body: JSON.stringify(body) });
export const deleteProfile = (id: string) =>
  apiFetch<{ ok: true }>(`/api/profiles/${id}`, { method: "DELETE" });

export const getPostProfiles = (postId: string) =>
  apiFetch<string[]>(`/api/profiles/post/${postId}`);
export const setPostProfiles = (postId: string, profileIds: string[], options?: DraftWriteOptions) =>
  apiFetch<string[]>(`/api/profiles/post/${postId}${draftWriteQuery(options)}`, {
    method: "PUT",
    body: JSON.stringify({ profile_ids: profileIds }),
  });

export type MergedTags = { user_tags: string[]; profile_tags: string[]; merged: string[] };
export const getMergedTags = (postId: string) =>
  apiFetch<MergedTags>(`/api/profiles/post/${postId}/merged`);

export type AIProvider = "anthropic" | "openai" | "both";

export type AIStatus = {
  enabled: boolean;
  provider: AIProvider;
  auto_apply: boolean;
  suggest_description: boolean;
  send_full_resolution: boolean;
  max_suggestions: number;
  tone: "concise" | "descriptive";
  providers: Record<string, { configured: boolean }>;
};

export type AISettingsUpdate = Partial<{
  enabled: boolean;
  provider: AIProvider;
  auto_apply: boolean;
  suggest_description: boolean;
  send_full_resolution: boolean;
  max_suggestions: number;
  tone: "concise" | "descriptive";
}>;

export type AITestResult = {
  ok: boolean;
  model: string | null;
  echo: string | null;
  error: string | null;
};

export type AISuggestion = {
  tags: string[];
  description: string | null;
  alt_text: string | null;
  provider: string;
  full_resolution: boolean;
  sources?: string[][] | null;
};

export const fetchAIStatus = () => apiFetch<AIStatus>("/api/ai/status");
export const updateAISettings = (body: AISettingsUpdate) =>
  apiFetch<AIStatus>("/api/ai/settings", { method: "PUT", body: JSON.stringify(body) });
export const testAIProvider = (provider: string) =>
  apiFetch<AITestResult>(`/api/ai/test/${provider}`, { method: "POST" });
export type SuggestHints = {
  hint_title?: string | null;
  hint_tags?: string | null;
  hint_description?: string | null;
  hint_venue?: string | null;
  hint_show?: string | null;
  hint_city?: string | null;
  hint_performers?: string[] | null;
};

export const aiSuggestForPost = (postId: string, hints?: SuggestHints) =>
  apiFetch<AISuggestion>(`/api/ai/suggest/${postId}`, {
    method: "POST",
    body: JSON.stringify(hints ?? {}),
  });

export type TrendingTag = {
  tag: string;
  score: number;
  seeds: string[];
};

export type TrendingResponse = {
  tags: TrendingTag[];
  seeds: string[];
  last_refresh: string | null;
};

export const fetchTrending = () => apiFetch<TrendingResponse>("/api/tags/trending");
export const setTrendingSeeds = (seeds: string[]) =>
  apiFetch<TrendingResponse>("/api/tags/trending/seeds", {
    method: "PUT",
    body: JSON.stringify({ seeds }),
  });
export const refreshTrending = () =>
  apiFetch<{ refreshed: number; seeds: string[]; errors: string[] }>(
    "/api/tags/trending/refresh",
    { method: "POST" },
  );

export type TagUsage = { tag: string; count: number };

export const fetchUsedTags = () => apiFetch<TagUsage[]>("/api/tags/used");

// --- Venues ----------------------------------------------------------------

export type Venue = {
  id: string;
  display_name: string;
  instagram_handle: string | null;
  bluesky_handle: string | null;
  usage_count: number;
  created_at: string;
  updated_at: string;
};

export const listVenues = (q?: string) => {
  const qs = q ? `?q=${encodeURIComponent(q)}` : "";
  return apiFetch<Venue[]>(`/api/venues${qs}`);
};

export const createVenue = (display_name: string, instagram_handle?: string | null) =>
  apiFetch<Venue>("/api/venues", {
    method: "POST",
    body: JSON.stringify({ display_name, instagram_handle: instagram_handle || null }),
  });

export const updateVenue = (
  id: string,
  patch: { display_name?: string; instagram_handle?: string | null; bluesky_handle?: string | null },
) =>
  apiFetch<Venue>(`/api/venues/${id}`, {
    method: "PATCH",
    body: JSON.stringify(patch),
  });

export const deleteVenue = (id: string) =>
  apiFetch<{ ok: boolean }>(`/api/venues/${id}`, { method: "DELETE" });

// Distinct values for typeahead.
export const fetchRecentShows = () => apiFetch<string[]>("/api/posts/recent-shows");
export const fetchRecentCities = () => apiFetch<string[]>("/api/posts/recent-cities");

// --- Performers ------------------------------------------------------------

export type Performer = {
  id: string;
  display_name: string;
  instagram_handle: string | null;
  bluesky_handle: string | null;
  /** "ok" | "needs_check" — set when Instagram refuses the handle on a collab invite. */
  handle_status: string;
  handle_error: string | null;
  usage_count: number;
  created_at: string;
  updated_at: string;
};

export const listPerformers = (q?: string) => {
  const qs = q ? `?q=${encodeURIComponent(q)}` : "";
  return apiFetch<Performer[]>(`/api/performers${qs}`);
};

export const createPerformer = (display_name: string, instagram_handle?: string | null) =>
  apiFetch<Performer>("/api/performers", {
    method: "POST",
    body: JSON.stringify({ display_name, instagram_handle: instagram_handle || null }),
  });

export const updatePerformer = (
  id: string,
  patch: { display_name?: string; instagram_handle?: string | null; bluesky_handle?: string | null },
) =>
  apiFetch<Performer>(`/api/performers/${id}`, {
    method: "PATCH",
    body: JSON.stringify(patch),
  });

export const clearHandleFlag = (id: string) =>
  apiFetch<Performer>(`/api/performers/${id}/clear-handle-flag`, { method: "POST" });

export const deletePerformer = (id: string) =>
  apiFetch<{ ok: boolean }>(`/api/performers/${id}`, { method: "DELETE" });

export const getPostPerformers = (post_id: string) =>
  apiFetch<Performer[]>(`/api/performers/by-post/${post_id}`);

export const setPostPerformers = (post_id: string, performer_ids: string[], options?: DraftWriteOptions) =>
  apiFetch<Performer[]>(`/api/performers/by-post/${post_id}${draftWriteQuery(options)}`, {
    method: "PUT",
    body: JSON.stringify({ performer_ids }),
  });

// --- Reels ----------------------------------------------------------------

export type ReelCrop = { x: number; y: number; width: number; height: number };

export type ReelPhoto = {
  post_id: string;
  position: number;
  crop_start: ReelCrop;
  crop_end: ReelCrop | null;
};

export type Reel = {
  id: string;
  cover_post_id: string;
  total_duration_seconds: number;
  caption: string | null;
  status: "pending" | "ready" | "failed";
  error_message: string | null;
  mp4_available: boolean;
  scheduled_at: string | null;
  posted_at: string | null;
  remote_url: string | null;
  publish_error: string | null;
  /** null = an ordinary reel; otherwise it goes out as an Instagram Trial Reel. */
  trial_graduation: TrialGraduation | null;
  photos: ReelPhoto[];
  created_at: string;
  updated_at: string;
};

/** Meta's graduation_strategy for a Trial Reel. SS_PERFORMANCE: Instagram shares it
 *  with followers if it performs. MANUAL: you share it yourself in the Instagram app. */
export type TrialGraduation = "SS_PERFORMANCE" | "MANUAL";

export type ReelCreate = {
  cover_post_id: string;
  total_duration_seconds: number;
  caption?: string | null;
  photos: ReelPhoto[];
  /** Omit to take the Settings default; null for an ordinary reel. */
  trial_graduation?: TrialGraduation | null;
  /** Frames are unposted drafts: the server keeps their Instagram targeting in step
   *  with the reel (off for an ordinary reel, on for a Trial Reel). */
  frames_from_drafts?: boolean;
};

export const createReel = (body: ReelCreate) =>
  apiFetch<Reel>("/api/reels", { method: "POST", body: JSON.stringify(body) });

export const listReels = () => apiFetch<Reel[]>("/api/reels");

export const getReel = (id: string) => apiFetch<Reel>(`/api/reels/${id}`);

export const regenerateReel = (id: string) =>
  apiFetch<Reel>(`/api/reels/${id}/regenerate`, { method: "POST" });

export const updateReel = (id: string, patch: Partial<ReelCreate>) =>
  apiFetch<Reel>(`/api/reels/${id}`, { method: "PATCH", body: JSON.stringify(patch) });

export const deleteReel = (id: string) =>
  apiFetch<{ ok: boolean }>(`/api/reels/${id}`, { method: "DELETE" });

/** Queue a rendered reel for automatic publishing. `null` takes it back out.
 *  Refused server-side unless the reel has finished rendering. */
export const scheduleReel = (id: string, scheduledAt: string | null) =>
  apiFetch<Reel>(`/api/reels/${id}/schedule`, {
    method: "POST",
    body: JSON.stringify({ scheduled_at: scheduledAt }),
  });

export const reelDownloadUrl = (id: string) => `/api/reels/${id}/mp4`;

// --- Collaborator lift -----------------------------------------------------

export type CollabLiftRow = {
  performer_id: string | null;
  display_name: string;
  handle: string;
  posts: number;
  median_quality: number;
  median_reach: number | null;
  /** Ratio vs the solo-post median; null when there aren't enough solo posts. */
  lift: number | null;
  handle_status: string;
  provisional: boolean;
};

export type CollabLift = {
  window: string;
  basis: string;
  solo_posts: number;
  solo_median_quality: number | null;
  collab_posts: number;
  collab_median_quality: number | null;
  min_sample: number;
  performers: CollabLiftRow[];
};

export type FlickrVisibility = {
  window: string;
  counts: Record<string, number>;
  groups: { level: string; posts: number; median_views: number | null; median_faves: number | null; low_sample: boolean }[];
};

export const fetchFlickrVisibility = (window: string | null) =>
  apiFetch<FlickrVisibility>(
    `/api/analytics/flickr-visibility${window && window !== "lifetime" ? `?window=${window}` : ""}`,
  );

export const fetchCollabLift = (window: string = "7d") =>
  apiFetch<CollabLift>(`/api/analytics/collab-lift?window=${encodeURIComponent(window)}`);

// --- Find & replace --------------------------------------------------------

export type FindReplaceMatch = {
  post_id: string;
  title: string | null;
  status: string;
  scheduled_at: string | null;
  occurrences: number;
  before: string;
  after: string;
};

export type FindReplacePreview = {
  field: string;
  find: string;
  replace: string;
  case_sensitive: boolean;
  post_count: number;
  occurrence_count: number;
  /** Published posts that match but are deliberately left alone — they're already live. */
  published_skipped: number;
  matches: FindReplaceMatch[];
};

export type FindReplaceBody = {
  find: string;
  replace: string;
  field: string;
  case_sensitive: boolean;
};

export const findReplacePreview = (body: FindReplaceBody) =>
  apiFetch<FindReplacePreview>("/api/posts/find-replace/preview", {
    method: "POST",
    body: JSON.stringify(body),
  });

export const findReplaceApply = (body: FindReplaceBody & { post_ids: string[] }) =>
  apiFetch<{ changed: number; occurrence_count: number; skipped: string[] }>(
    "/api/posts/find-replace/apply",
    { method: "POST", body: JSON.stringify(body) },
  );

// --- distribution: is the work reaching anyone -------------------------------------
// The rest of Analytics divides by posts. These divide by audience, which is the only
// way to tell "nobody saw it" apart from "they saw it and didn't care".

export type RatePoint = {
  post_id: string;
  title: string | null;
  posted_at: string;
  reach: number;
  followers: number;
  reach_rate: number;
  likes: number;
  like_rate: number | null;
};

export type Distribution = {
  rates: {
    platform: string;
    window: string | null;
    posts: number;
    low_sample: boolean;
    median_reach_rate: number | null;
    median_like_rate: number | null;
    best: RatePoint[];
    worst: RatePoint[];
  };
  decay: {
    platform: string;
    posts: number;
    low_sample: boolean;
    pct_by_24h: number | null;
    pct_by_48h: number | null;
    n_24h: number;
    n_48h: number;
  };
  conversion: {
    platform: string;
    days: number;
    low_sample: boolean;
    median_profile_views: number | null;
    median_new_followers: number | null;
    conversion_pct: number | null;
  };
  cadence: {
    platform: string;
    window: string | null;
    single_post_days: number;
    multi_post_posts: number;
    low_sample: boolean;
    median_reach_rate_single: number | null;
    median_reach_rate_multi: number | null;
  };
  /** Posts flagged as paid-boosted, left out of every number above. */
  boosted_excluded: number;
};

export const fetchDistribution = (platform = "instagram", window = "7d") =>
  apiFetch<Distribution>(
    `/api/analytics/distribution?platform=${encodeURIComponent(platform)}&window=${encodeURIComponent(window)}`,
  );
