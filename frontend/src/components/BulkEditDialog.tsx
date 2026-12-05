import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  fetchRecentCities,
  fetchRecentShows,
  getPost,
  getPostPerformers,
  listAlbums,
  listDrafts,
  listConnectedPlatforms,
  listGroups,
  listProfiles,
  setPostAlbums,
  setPostGroups,
  setPostPerformers,
  setPostProfiles,
  updatePost,
  type Performer,
  type PostUpdate,
  type Post,
  type Venue,
} from "../api/client";
import ApplyTemplateDialog from "./ApplyTemplateDialog";
import { dealVariants } from "../lib/templateVariants";
import { formatPerformerForTemplate, formatTemplateDate } from "./MetadataEditor";
import MultiSelectChips from "./MultiSelectChips";
import PerformersField from "./PerformersField";
import VenueField from "./VenueField";
import { useBackdropDismiss, useModalLayer } from "../hooks/useModalDismiss";

type Props = {
  postIds: string[];
  onCancel: () => void;
  onApplied: () => void;
};

type Apply = "off" | "on";  // per-section toggle

export default function BulkEditDialog({ postIds, onCancel, onApplied }: Props) {
  const qc = useQueryClient();
  // Field values
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  // Every wording the applied template offers. While the description box still holds
  // one of them untouched, each draft is dealt its own; typing over it means the
  // photographer wants exactly that text on all of them.
  const [descriptionVariants, setDescriptionVariants] = useState<string[]>([]);
  const [tags, setTags] = useState("");
  const [tagsMode, setTagsMode] = useState<"append" | "replace">("append");
  const [privacy, setPrivacy] = useState("public");
  const [safety, setSafety] = useState("safe");
  const [contentType, setContentType] = useState("photo");
  const [albumIds, setAlbumIds] = useState<Set<string>>(new Set());
  const [groupIds, setGroupIds] = useState<Set<string>>(new Set());
  const [profileIds, setProfileIds] = useState<Set<string>>(new Set());
  const [targetSet, setTargetSet] = useState<Set<string>>(new Set());
  const [bulkPerformers, setBulkPerformers] = useState<Performer[]>([]);
  const [performersMode, setPerformersMode] = useState<"append" | "replace">("append");
  const [bulkVenue, setBulkVenue] = useState<Venue | null>(null);
  const [applyVenue, setApplyVenue] = useState<Apply>("off");
  const [bulkShow, setBulkShow] = useState("");
  const [bulkCity, setBulkCity] = useState("");
  const [templateOpen, setTemplateOpen] = useState(false);

  // One representative draft supplies show / city / capture date for template prefill —
  // a show batch shares those by definition, and fetching all N would be wasteful.
  const { data: samplePost } = useQuery({
    queryKey: ["bulk-sample-post", postIds[0]],
    queryFn: () => getPost(postIds[0]),
    enabled: postIds.length > 0,
  });

  // Per-section apply toggles. Selects + multi-select sections need explicit opt-in
  // because "empty" is ambiguous (vs text fields where empty == don't change).
  const [applyPrivacy, setApplyPrivacy] = useState<Apply>("off");
  const [applySafety, setApplySafety] = useState<Apply>("off");
  const [applyType, setApplyType] = useState<Apply>("off");
  const [applyAlbums, setApplyAlbums] = useState<Apply>("off");
  const [applyGroups, setApplyGroups] = useState<Apply>("off");
  const [applyProfiles, setApplyProfiles] = useState<Apply>("off");
  const [applyTargets, setApplyTargets] = useState<Apply>("off");

  const { data: albums = [] } = useQuery({ queryKey: ["albums"], queryFn: listAlbums });
  const { data: groups = [] } = useQuery({ queryKey: ["groups"], queryFn: listGroups });
  const { data: profiles = [] } = useQuery({ queryKey: ["profiles"], queryFn: listProfiles });
  const { data: connectedPlatforms = [] } = useQuery({
    queryKey: ["connected-platforms"],
    queryFn: listConnectedPlatforms,
  });
  const { data: recentShows = [] } = useQuery({
    queryKey: ["recent-shows"],
    queryFn: fetchRecentShows,
  });
  const { data: recentCities = [] } = useQuery({
    queryKey: ["recent-cities"],
    queryFn: fetchRecentCities,
  });

  // Performers already on the selected drafts — mostly from @-keyword auto-tagging at
  // import. The Performers input below is add-to-all, so without this the user has no
  // way to tell whether anything is already tagged.
  const { data: existingPerformers = [] } = useQuery({
    queryKey: ["bulk-existing-performers", postIds.join(",")],
    queryFn: async () => {
      const lists = await Promise.all(postIds.map((id) => getPostPerformers(id)));
      const counts = new Map<string, { name: string; handle: string | null; n: number }>();
      for (const list of lists) {
        for (const p of list) {
          const prev = counts.get(p.id);
          counts.set(p.id, {
            name: p.display_name,
            handle: p.instagram_handle ?? null,
            n: (prev?.n ?? 0) + 1,
          });
        }
      }
      return [...counts.values()].sort((a, b) => b.n - a.n);
    },
    enabled: postIds.length > 0,
  });

  const [progress, setProgress] = useState<{ done: number; failed: number; total: number } | null>(null);
  const { data: drafts = [] } = useQuery({ queryKey: ["drafts"], queryFn: listDrafts });
  const [failures, setFailures] = useState<{ id: string; label: string; error: string }[]>([]);
  const [skipped, setSkipped] = useState<string[]>([]);
  const [error, setError] = useState<string | null>(null);


  const dealsWordings =
    descriptionVariants.length > 1 && descriptionVariants.includes(description.trim());

  const apply = useMutation({
    mutationFn: async (ids: string[]) => {
      const total = ids.length;
      const failedDrafts: typeof failures = [];
      const skippedDrafts: string[] = [];
      setSkipped([]);
      setProgress({ done: 0, failed: 0, total });
      setError(null);

      // Build the base PATCH body — only fields the user actually filled in.
      const baseBody: PostUpdate = {};
      if (title.trim()) baseBody.title = title.trim();
      if (description.trim()) baseBody.description = description.trim();
      if (applyPrivacy === "on") baseBody.privacy = privacy;
      if (applySafety === "on") baseBody.safety_level = safety;
      if (applyType === "on") baseBody.content_type = contentType;
      if (applyTargets === "on") baseBody.target_platforms = [...targetSet];
      // Venue uses an apply toggle since "no venue selected" is ambiguous from "don't
      // change". Show/city use empty == skip (text fields), same as title/description.
      if (applyVenue === "on") baseBody.venue_id = bulkVenue?.id ?? null;
      if (bulkShow.trim()) baseBody.show = bulkShow.trim();
      if (bulkCity.trim()) baseBody.city = bulkCity.trim();

      const dealtDescriptions = dealsWordings
        ? dealVariants(descriptionVariants, ids.length)
        : null;

      let done = 0;
      let failed = 0;

      // Iterate sequentially so the backend isn't slammed and progress is accurate.
      for (const postId of ids) {
        try {
          const existingPost = await getPost(postId);
          if (existingPost.status !== "pending" || existingPost.scheduled_at != null) {
            throw Object.assign(new Error("Post is no longer a draft"), { status: 409 });
          }
          // Tags handling: append (merge with existing, dedup) vs replace.
          let body: PostUpdate = { ...baseBody };
          if (dealtDescriptions) body.description = dealtDescriptions[ids.indexOf(postId)];
          if (tags.trim()) {
            if (tagsMode === "replace") {
              body.tags = tags.trim();
            } else {
              body.tags = mergeTags(existingPost.tags, tags);
            }
          }

          if (Object.keys(body).length > 0) {
            const saved = await updatePost(postId, body, { draft_only: true });
            // Publish the acknowledged values before the dialog closes. Cancel
            // older snapshots so a slow list/detail refresh cannot restore them.
            await Promise.all([
              qc.cancelQueries({ queryKey: ["drafts"] }),
              qc.cancelQueries({ queryKey: ["post", postId] }),
            ]);
            qc.setQueryData<Post[]>(["drafts"], (old) => old?.map((post) => post.id === postId ? saved : post));
            qc.setQueryData(["post", postId], saved);
          }
          if (applyAlbums === "on") {
            const saved = await setPostAlbums(postId, [...albumIds], { draft_only: true });
            await qc.cancelQueries({ queryKey: ["post-albums", postId] });
            qc.setQueryData(["post-albums", postId], saved);
          }
          if (applyGroups === "on") {
            const saved = await setPostGroups(postId, [...groupIds], false, { draft_only: true });
            await qc.cancelQueries({ queryKey: ["post-groups", postId] });
            qc.setQueryData(["post-groups", postId], saved);
          }
          if (applyProfiles === "on") {
            const saved = await setPostProfiles(postId, [...profileIds], { draft_only: true });
            await qc.cancelQueries({ queryKey: ["post-profiles", postId] });
            qc.setQueryData(["post-profiles", postId], saved);
          }

          // Performers: append (union by performer.id) or replace.
          if (bulkPerformers.length > 0) {
            let finalIds: string[];
            if (performersMode === "replace") {
              finalIds = bulkPerformers.map((p) => p.id);
            } else {
              const existing = await getPostPerformers(postId);
              const seen = new Set(existing.map((p) => p.id));
              const additions = bulkPerformers.filter((p) => !seen.has(p.id));
              finalIds = [...existing.map((p) => p.id), ...additions.map((p) => p.id)];
            }
            const saved = await setPostPerformers(postId, finalIds, { draft_only: true });
            await qc.cancelQueries({ queryKey: ["post-performers", postId] });
            qc.setQueryData(["post-performers", postId], saved);
          }

          done += 1;
        } catch (e) {
          const post = drafts.find((p) => p.id === postId);
          const status = (e as { status?: number })?.status;
          if (status === 409 || status === 404) {
            skippedDrafts.push(post?.title || post?.original_filename || postId);
            setSkipped([...skippedDrafts]);
          } else {
            failed += 1;
            failedDrafts.push({
              id: postId,
              label: post?.title || post?.original_filename || postId,
              error: e instanceof Error ? e.message : "Update failed",
            });
          }
        }
        // Earlier endpoints may have succeeded even when this draft failed later.
        for (const key of ["post", "post-albums", "post-groups", "post-profiles", "post-performers", "merged-tags"]) {
          void qc.invalidateQueries({ queryKey: [key, postId] });
        }
        setProgress({ done: done + failed + skippedDrafts.length, failed, total });
      }

      setFailures(failedDrafts);
      if (failed > 0) {
        setError(`${failed} of ${total} draft${total === 1 ? "" : "s"} failed to update.`);
      }
      return { failedDrafts, skippedDrafts };
    },
    onSuccess: ({ failedDrafts, skippedDrafts }) => {
      void qc.invalidateQueries({ queryKey: ["drafts"] });
      if (failedDrafts.length === 0 && skippedDrafts.length === 0) onApplied();
    },
  });

  // Escape only while this is the top dialog: with the template dialog open over it,
  // one Escape used to close both.
  useModalLayer(() => {
    if (!apply.isPending) onCancel();
  });


  const willChangeAnything =
    !!title.trim() ||
    !!description.trim() ||
    !!tags.trim() ||
    bulkPerformers.length > 0 ||
    applyVenue === "on" ||
    !!bulkShow.trim() ||
    !!bulkCity.trim() ||
    applyPrivacy === "on" ||
    applySafety === "on" ||
    applyType === "on" ||
    applyAlbums === "on" ||
    applyGroups === "on" ||
    applyProfiles === "on" ||
    applyTargets === "on";

  const busy = apply.isPending;

  const backdrop = useBackdropDismiss(busy ? undefined : onCancel);
  return (
    <div
      className="fp-backdrop"
      style={{ display: "grid", placeItems: "center", padding: 24 }}
      {...backdrop}
    >
      <div
        className="fp-card fp-fade"
        onClick={(e) => e.stopPropagation()}
        style={{
          width: "min(680px, 100%)",
          maxHeight: "92vh",
          overflow: "auto",
          padding: 0,
          boxShadow: "var(--shadow-lg)",
          display: "flex",
          flexDirection: "column",
        }}
      >
        {/* Header */}
        <div
          style={{
            padding: "14px 20px",
            borderBottom: "0.5px solid var(--border)",
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            position: "sticky",
            top: 0,
            background: "var(--card)",
            zIndex: 1,
          }}
        >
          <div>
            <div style={{ fontSize: 15, fontWeight: 600, letterSpacing: "-0.01em" }}>
              Bulk edit
            </div>
            <div style={{ fontSize: 12, color: "var(--text-dim)", marginTop: 2 }}>
              Apply to {postIds.length} draft{postIds.length === 1 ? "" : "s"} — empty fields stay untouched on each draft.
            </div>
          </div>
          <button
            onClick={onCancel}
            disabled={busy}
            aria-label="Close"
            style={{
              background: "transparent",
              border: "0.5px solid var(--border-strong)",
              borderRadius: 8,
              width: 32,
              height: 32,
              color: "var(--text-dim)",
              cursor: busy ? "not-allowed" : "pointer",
              display: "grid",
              placeItems: "center",
              fontSize: 16,
            }}
          >
            ×
          </button>
        </div>

        {/* Body */}
        <div style={{ padding: 20, display: "grid", gap: 16, overflow: "auto" }}>
          <BlockField
            label="Title"
            hint="Replaces the title on all selected drafts. Leave blank to keep each draft's existing title."
            action={
              <button
                type="button"
                onClick={() => setTemplateOpen(true)}
                disabled={busy}
                title="Fill title and description from a saved pattern (Settings → Title Templates)"
                style={{
                  display: "inline-flex",
                  alignItems: "center",
                  gap: 5,
                  padding: "3px 10px",
                  borderRadius: 999,
                  border: "0.5px solid rgba(93,202,165,0.35)",
                  background: "var(--teal-tint)",
                  color: "var(--teal)",
                  fontSize: 11,
                  fontWeight: 500,
                  cursor: busy ? "not-allowed" : "pointer",
                  fontFamily: "inherit",
                }}
              >
                ⧉ Use template
              </button>
            }
          >
            <input
              className="fp-input"
              value={title}
              onChange={(e) => setTitle(e.target.value)}
              placeholder="(don't change)"
              disabled={busy}
            />
          </BlockField>

          <Field
            label="Description"
            hint={
              dealsWordings
                ? `Replaces. This template has ${descriptionVariants.length} wordings — each draft gets one, shuffled so neighbours differ. Edit the text to use it as-is on all of them.`
                : "Replaces. Leave blank to keep existing."
            }
          >
            <textarea
              className="fp-textarea"
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              placeholder="(don't change)"
              rows={3}
              disabled={busy}
            />
          </Field>

          <Field
            label="Tags"
            hint={
              tagsMode === "append"
                ? "Comma-separated. Added to each draft's existing tags, deduplicated."
                : "Comma-separated. Replaces each draft's existing tags."
            }
          >
            <input
              className="fp-input"
              value={tags}
              onChange={(e) => setTags(e.target.value)}
              placeholder={
                tagsMode === "append"
                  ? "burlesque, performer-name (added to existing)"
                  : "burlesque, performer-name (replaces existing)"
              }
              disabled={busy}
            />
            <div style={{ display: "flex", gap: 6, marginTop: 6 }}>
              <ModeChip
                active={tagsMode === "append"}
                onClick={() => setTagsMode("append")}
                disabled={busy}
              >
                Append (recommended)
              </ModeChip>
              <ModeChip
                active={tagsMode === "replace"}
                onClick={() => setTagsMode("replace")}
                disabled={busy}
              >
                Replace
              </ModeChip>
            </div>
          </Field>

          {/* BlockField (div), NOT Field (label): a <label> routes clicks to its first
              form control, which becomes the first chip's × button once a performer is
              tagged — so clicking in to add a second performer silently removed the
              first. That's the "can only tag one performer" bug. */}
          <BlockField
            label="Performers"
            hint={
              performersMode === "append"
                ? "Adds these performers to each draft's existing list (deduplicated)."
                : "Replaces each draft's performer list with these."
            }
          >
            {existingPerformers.length > 0 && (
              <div style={{ fontSize: 11, color: "var(--text-fade)", marginBottom: 6 }}>
                Already tagged:{" "}
                {existingPerformers.map((p, i) => (
                  <span key={p.name}>
                    {i > 0 && ", "}
                    <span style={{ color: "var(--teal)" }}>{p.name}</span>
                    {p.n < postIds.length ? ` (${p.n} of ${postIds.length})` : ""}
                  </span>
                ))}
              </div>
            )}
            <PerformersField selected={bulkPerformers} onChange={setBulkPerformers} label="" />
            <div style={{ display: "flex", gap: 6, marginTop: 6 }}>
              <ModeChip
                active={performersMode === "append"}
                onClick={() => setPerformersMode("append")}
                disabled={busy}
              >
                Append (recommended)
              </ModeChip>
              <ModeChip
                active={performersMode === "replace"}
                onClick={() => setPerformersMode("replace")}
                disabled={busy}
              >
                Replace
              </ModeChip>
            </div>
          </BlockField>

          {/* Venue + Show + City — structured context. Venue uses apply-toggle because
              "no venue" is ambiguous; show/city use empty == skip. */}
          <SectionToggle
            label="Venue"
            note="Replaces each draft's venue. Clear by toggling on with no venue picked."
            applied={applyVenue === "on"}
            onToggle={(on) => setApplyVenue(on ? "on" : "off")}
            disabled={busy}
          >
            <VenueField selected={bulkVenue} onChange={setBulkVenue} label="" />
          </SectionToggle>

          <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12 }}>
            <Field label="Show / event" hint="Leave blank to skip. Replaces existing.">
              <input
                className="fp-input"
                value={bulkShow}
                onChange={(e) => setBulkShow(e.target.value)}
                placeholder="(don't change)"
                list="bulk-show-suggestions"
                disabled={busy}
              />
              <datalist id="bulk-show-suggestions">
                {recentShows.map((s) => (
                  <option key={s} value={s} />
                ))}
              </datalist>
            </Field>
            <Field label="City" hint="Leave blank to skip. Replaces existing.">
              <input
                className="fp-input"
                value={bulkCity}
                onChange={(e) => setBulkCity(e.target.value)}
                placeholder="(don't change)"
                list="bulk-city-suggestions"
                disabled={busy}
              />
              <datalist id="bulk-city-suggestions">
                {recentCities.map((c) => (
                  <option key={c} value={c} />
                ))}
              </datalist>
            </Field>
          </div>

          <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr 1fr", gap: 12 }}>
            <ToggleField
              label="Privacy"
              applied={applyPrivacy === "on"}
              onToggle={(on) => setApplyPrivacy(on ? "on" : "off")}
              disabled={busy}
            >
              <select
                className="fp-select"
                value={privacy}
                onChange={(e) => setPrivacy(e.target.value)}
                disabled={busy || applyPrivacy === "off"}
              >
                <option value="private">Private</option>
                <option value="friends_family">Friends &amp; Family</option>
                <option value="public">Public</option>
              </select>
            </ToggleField>
            <ToggleField
              label="Safety"
              applied={applySafety === "on"}
              onToggle={(on) => setApplySafety(on ? "on" : "off")}
              disabled={busy}
            >
              <select
                className="fp-select"
                value={safety}
                onChange={(e) => setSafety(e.target.value)}
                disabled={busy || applySafety === "off"}
              >
                <option value="safe">Safe</option>
                <option value="moderate">Moderate</option>
                <option value="restricted">Restricted</option>
              </select>
            </ToggleField>
            <ToggleField
              label="Type"
              applied={applyType === "on"}
              onToggle={(on) => setApplyType(on ? "on" : "off")}
              disabled={busy}
            >
              <select
                className="fp-select"
                value={contentType}
                onChange={(e) => setContentType(e.target.value)}
                disabled={busy || applyType === "off"}
              >
                <option value="photo">Photo</option>
                <option value="screenshot">Screenshot</option>
                <option value="other">Other</option>
              </select>
            </ToggleField>
          </div>

          <SectionToggle
            label="Albums"
            note="Replaces each draft's album selections."
            applied={applyAlbums === "on"}
            onToggle={(on) => setApplyAlbums(on ? "on" : "off")}
            disabled={busy}
          >
            <MultiSelectChips
              label="Albums"
              options={albums.map((a) => ({ id: a.id, label: a.name }))}
              selected={albumIds}
              onChange={setAlbumIds}
              emptyMessage="No albums synced yet."
            />
          </SectionToggle>

          <SectionToggle
            label="Groups"
            note="Replaces each draft's group selections."
            applied={applyGroups === "on"}
            onToggle={(on) => setApplyGroups(on ? "on" : "off")}
            disabled={busy}
          >
            <MultiSelectChips
              label="Groups"
              options={groups.map((g) => ({
                id: g.id,
                label: g.name,
                sublabel: g.category ?? undefined,
              }))}
              selected={groupIds}
              onChange={setGroupIds}
              emptyMessage="Add groups in Settings → Groups."
            />
          </SectionToggle>

          <SectionToggle
            label="Tag profiles"
            note="Replaces each draft's profile selections."
            applied={applyProfiles === "on"}
            onToggle={(on) => setApplyProfiles(on ? "on" : "off")}
            disabled={busy}
          >
            <MultiSelectChips
              label="Profiles"
              options={profiles.filter((p) => !p.is_default).map((p) => ({ id: p.id, label: p.name }))}
              selected={profileIds}
              onChange={setProfileIds}
              emptyMessage="Add profiles in Settings → Tag Profiles."
            />
          </SectionToggle>

          {connectedPlatforms.length > 0 && (
            <SectionToggle
              label="Publish targets"
              note="Replaces each draft's target-platforms list."
              applied={applyTargets === "on"}
              onToggle={(on) => setApplyTargets(on ? "on" : "off")}
              disabled={busy}
            >
              <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
                {connectedPlatforms.map((p) => {
                  const checked = targetSet.has(p.platform);
                  return (
                    <label
                      key={p.platform}
                      style={{
                        display: "inline-flex",
                        alignItems: "center",
                        gap: 8,
                        padding: "6px 12px",
                        border: `0.5px solid ${checked ? "rgba(93,202,165,0.3)" : "var(--border-strong)"}`,
                        background: checked ? "var(--teal-tint)" : "transparent",
                        color: checked ? "var(--text)" : "var(--text-dim)",
                        borderRadius: 999,
                        fontSize: 12,
                        fontWeight: checked ? 500 : 400,
                        cursor: busy ? "not-allowed" : "pointer",
                        opacity: applyTargets === "off" ? 0.5 : 1,
                      }}
                    >
                      <input
                        type="checkbox"
                        checked={checked}
                        disabled={busy || applyTargets === "off"}
                        onChange={(e) => {
                          const next = new Set(targetSet);
                          if (e.target.checked) next.add(p.platform);
                          else next.delete(p.platform);
                          setTargetSet(next);
                        }}
                        style={{ accentColor: "var(--teal)", margin: 0 }}
                      />
                      {p.label}
                    </label>
                  );
                })}
              </div>
            </SectionToggle>
          )}

          {skipped.length > 0 && <div role="status">Skipped {skipped.length} post(s) that were scheduled, deleted, or are no longer drafts: {skipped.join(", ")}. Open scheduled posts from the calendar to edit.</div>}
          {error && (
            <div
              style={{
                padding: "10px 12px",
                borderRadius: 8,
                background: "var(--danger-tint)",
                color: "var(--danger)",
                fontSize: 12,
                border: "0.5px solid rgba(245,156,156,0.2)",
              }}
            >
              {error}
              <ul style={{ margin: "8px 0 0", paddingLeft: 18 }}>
                {failures.map((failure) => (
                  <li key={failure.id}>{failure.label}: {failure.error}</li>
                ))}
              </ul>
            </div>
          )}
        </div>

        {/* Footer */}
        <div
          style={{
            padding: "14px 20px",
            borderTop: "0.5px solid var(--border)",
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 12,
            position: "sticky",
            bottom: 0,
            background: "var(--card)",
          }}
        >
          <div style={{ fontSize: 12, color: "var(--text-dim)" }}>
            {progress
              ? `${progress.done} of ${progress.total}${progress.failed > 0 ? ` (${progress.failed} failed)` : ""}`
              : willChangeAnything
                ? `Will update ${postIds.length} draft${postIds.length === 1 ? "" : "s"}`
                : "Fill in at least one field"}
          </div>
          <div style={{ display: "flex", gap: 8 }}>
            <button className="fp-btn-ghost" onClick={onCancel} disabled={busy}>
              Cancel
            </button>
            <button
              className="fp-btn"
              onClick={() => apply.mutate(failures.length ? failures.map((f) => f.id) : postIds)}
              disabled={busy || !willChangeAnything}
            >
              {busy && <span className="fp-spinner" />}
              {busy ? "Applying" : failures.length ? "Retry failed" : `Apply to ${postIds.length}`}
            </button>
          </div>
        </div>
      </div>

      {templateOpen && (
        <ApplyTemplateDialog
          initialTitle={title}
          initialDescription={description}
          context={{
            // Performers auto-tagged from @keywords across the selection, plus the
            // batch's shared context — typed values in this dialog win where set.
            performers: existingPerformers.map((p) =>
              formatPerformerForTemplate({ display_name: p.name, instagram_handle: p.handle }),
            ),
            venue: bulkVenue?.display_name ?? null,
            show: bulkShow || samplePost?.show || null,
            city: bulkCity || samplePost?.city || null,
            date: formatTemplateDate(samplePost?.captured_at),
          }}
          draftKey={`bulk:${[...postIds].sort().join(",")}`}
          onCancel={() => setTemplateOpen(false)}
          onApply={({ title: t, description: d, descriptionVariants: all }) => {
            // Fills the bulk fields; the user still reviews before Apply-to-N.
            setTitle(t);
            if (d) {
              setDescription(d);
              setDescriptionVariants(all);
            }
            setTemplateOpen(false);
          }}
        />
      )}
    </div>
  );
}

// Field with a label + optional hint, no apply toggle (text fields use empty == skip).
function Field({
  label,
  hint,
  children,
}: {
  label: string;
  hint?: string;
  children: React.ReactNode;
}) {
  return (
    <label style={{ display: "grid", gap: 6 }}>
      <span style={{ fontSize: 12, color: "var(--text-dim)", fontWeight: 500 }}>{label}</span>
      {children}
      {hint && <span style={{ fontSize: 11, color: "var(--text-fade)" }}>{hint}</span>}
    </label>
  );
}

// Div-based variant of Field for children that contain interactive widgets (chips,
// dropdowns): wrapping those in a <label> makes every stray click activate the first
// nested button/input, with data-eating results.
function BlockField({
  label,
  hint,
  action,
  children,
}: {
  label: string;
  hint?: string;
  action?: React.ReactNode;
  children: React.ReactNode;
}) {
  return (
    <div style={{ display: "grid", gap: 6 }}>
      <span
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 8,
          fontSize: 12,
          color: "var(--text-dim)",
          fontWeight: 500,
        }}
      >
        <span>{label}</span>
        {action}
      </span>
      {children}
      {hint && <span style={{ fontSize: 11, color: "var(--text-fade)" }}>{hint}</span>}
    </div>
  );
}

// Field with explicit apply checkbox — for selects/multi-selects where "blank" is ambiguous.
function ToggleField({
  label,
  applied,
  onToggle,
  disabled,
  children,
}: {
  label: string;
  applied: boolean;
  onToggle: (on: boolean) => void;
  disabled?: boolean;
  children: React.ReactNode;
}) {
  return (
    <div style={{ display: "grid", gap: 6 }}>
      <label
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 8,
          fontSize: 12,
          color: "var(--text-dim)",
          fontWeight: 500,
          cursor: disabled ? "not-allowed" : "pointer",
        }}
      >
        <span>{label}</span>
        <input
          type="checkbox"
          checked={applied}
          onChange={(e) => onToggle(e.target.checked)}
          disabled={disabled}
          style={{ accentColor: "var(--teal)", margin: 0 }}
          title="Apply this field to all selected drafts"
        />
      </label>
      <div style={{ opacity: applied ? 1 : 0.5 }}>{children}</div>
    </div>
  );
}

function SectionToggle({
  label,
  note,
  applied,
  onToggle,
  disabled,
  children,
}: {
  label: string;
  note: string;
  applied: boolean;
  onToggle: (on: boolean) => void;
  disabled?: boolean;
  children: React.ReactNode;
}) {
  return (
    <div style={{ display: "grid", gap: 8 }}>
      <label
        style={{
          display: "flex",
          alignItems: "center",
          gap: 10,
          fontSize: 13,
          color: "var(--text)",
          cursor: disabled ? "not-allowed" : "pointer",
        }}
      >
        <input
          type="checkbox"
          checked={applied}
          onChange={(e) => onToggle(e.target.checked)}
          disabled={disabled}
          style={{ width: 16, height: 16, accentColor: "var(--teal)", margin: 0 }}
        />
        <span style={{ fontWeight: 500 }}>{label}</span>
        <span style={{ fontSize: 11, color: "var(--text-fade)", fontWeight: 400 }}>
          {note}
        </span>
      </label>
      {applied && <div style={{ paddingLeft: 26 }}>{children}</div>}
    </div>
  );
}

function ModeChip({
  active,
  onClick,
  disabled,
  children,
}: {
  active: boolean;
  onClick: () => void;
  disabled?: boolean;
  children: React.ReactNode;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      disabled={disabled}
      style={{
        background: active ? "var(--teal-tint)" : "transparent",
        color: active ? "var(--teal)" : "var(--text-dim)",
        border: `0.5px solid ${active ? "rgba(93,202,165,0.3)" : "var(--border-strong)"}`,
        borderRadius: 999,
        padding: "4px 10px",
        fontSize: 11,
        fontWeight: 500,
        cursor: disabled ? "not-allowed" : "pointer",
      }}
    >
      {children}
    </button>
  );
}

function mergeTags(existing: string | null | undefined, incoming: string): string {
  const parse = (s: string) =>
    s.split(",").map((t) => t.trim()).filter(Boolean);
  const have = parse(existing || "");
  const haveLower = new Set(have.map((t) => t.toLowerCase()));
  const additions = parse(incoming).filter((t) => !haveLower.has(t.toLowerCase()));
  if (additions.length === 0) return have.join(", ");
  return [...have, ...additions].join(", ");
}
