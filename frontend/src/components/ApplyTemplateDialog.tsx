import { useEffect, useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { listTitleTemplates } from "../api/client";
import { useBackdropDismiss, useModalLayer } from "../hooks/useModalDismiss";
import { splitVariants, uniqueTexts } from "../lib/templateVariants";

type Props = {
  initialTitle?: string | null;
  initialDescription?: string | null;
  /** What the post/batch already knows — prefills fields (see contextValueFor). */
  context?: TemplateContext;
  /** Identifies what is being titled (a post id, or one bulk selection). Whatever is
   *  typed here is remembered under this key until it is applied, so closing the dialog
   *  — on purpose or not — and reopening it returns to the same half-filled form. */
  draftKey?: string;
  onCancel: () => void;
  /** `descriptionVariants` is every wording the template offers, filled in — more than
   *  one only when the template has alternates. A caller titling several photos at once
   *  deals them out so the batch doesn't share a single sentence. */
  onApply: (next: {
    title: string;
    description: string | null;
    descriptionVariants: string[];
  }) => void;
};

const LS_KEY = "framepost.title_template_values.v1";

type StoredValues = Record<string, Record<string, string>>;
//                              templateId          fieldKey -> value

function loadStored(): StoredValues {
  try {
    return JSON.parse(localStorage.getItem(LS_KEY) || "{}");
  } catch {
    return {};
  }
}

// Typed-but-not-applied values, per draftKey. In memory only: this protects one sitting
// from a stray close, it is not a second copy of the "last used" values above. Before
// it existed, closing the dialog threw away every field, and Apply was the only save.
type Unapplied = { templateId: string | null; values: Record<string, Record<string, string>> };
const unapplied = new Map<string, Unapplied>();

/** Test hook: forget every unapplied value. */
export function clearUnappliedTemplateValues() {
  unapplied.clear();
}

function saveStored(s: StoredValues) {
  try {
    localStorage.setItem(LS_KEY, JSON.stringify(s));
  } catch {
    /* localStorage full or disabled — ignore */
  }
}

/** What the post (or the selected batch) already knows — used to prefill template
 *  fields so the dialog never asks for something FramePost can already answer. */
export type TemplateContext = {
  performers?: string[];   // formatted for display, e.g. "Bebe Bardeaux - @bebe.bardeaux"
  venue?: string | null;
  show?: string | null;
  city?: string | null;
  date?: string | null;    // already formatted, e.g. "Jan 2026"
};

/** Map a template field key onto the context. Keys follow the seeded templates:
 *  performer/subject, event, venue, location, city, date. Anything unknown (e.g.
 *  Landscape's free-text "context") stays blank. */
function contextValueFor(key: string, ctx: TemplateContext | undefined): string {
  if (!ctx) return "";
  const performers = (ctx.performers ?? []).filter(Boolean);
  switch (key) {
    case "performer":
    case "subject":
      return performers.join(" & ");
    case "event":
    case "show":
      return ctx.show || "";
    case "venue":
      return ctx.venue || "";
    case "location":
      return ctx.venue || ctx.city || "";
    case "city":
      return ctx.city || "";
    case "date":
      return ctx.date || "";
    default:
      return "";
  }
}

function renderTemplate(template: string, values: Record<string, string>): string {
  const filled = template.replace(/\{([a-z][a-z0-9_]*)\}/g, (_, key) => values[key] ?? "");
  // A blank optional field leaves debris: doubled spaces, a dangling " / " or " — ",
  // an empty quoted phrase, trailing punctuation. Tidy so the result reads written.
  return filled
    .replace(/""/g, "")
    // Spaces only: a wording may break onto a second line on purpose.
    .replace(/[ \t]{2,}/g, " ")
    .replace(/[ \t]+([,.;:!?])/g, "$1")
    .replace(/[ \t]*\n\s*/g, "\n")
    .replace(/([-–—/|·])\s*([-–—/|·])/g, "$1")
    .replace(/^[\s,.;:\-–—/|·]+/, "")
    .replace(/[\s,;:\-–—/|·]+$/, "")
    .trim();
}

/** A field is optional when the template author marks it so — either an explicit flag
 *  or "(optional)" in the label, the convention the seeded templates already use. */
function isOptional(f: { key: string; label: string; optional?: boolean }): boolean {
  return f.optional === true || /\(\s*optional\s*\)/i.test(f.label || "");
}

export default function ApplyTemplateDialog({
  initialTitle,
  initialDescription,
  context,
  draftKey,
  onCancel,
  onApply,
}: Props) {
  const { data: templates = [], isLoading } = useQuery({
    queryKey: ["title-templates"],
    queryFn: listTitleTemplates,
  });

  const remembered = draftKey ? unapplied.get(draftKey) : undefined;
  const [selectedId, setSelectedId] = useState<string | null>(remembered?.templateId ?? null);
  const [values, setValues] = useState<Record<string, string>>({});
  const [includeDescription, setIncludeDescription] = useState(true);
  // Which of the template's wordings is showing. Re-rolled whenever a template is
  // picked, so the first wording isn't the one every post ends up with.
  const [variantRoll, setVariantRoll] = useState(0);

  const selected = useMemo(
    () => templates.find((t) => t.id === selectedId) ?? null,
    [templates, selectedId],
  );

  // Auto-pick the first template when the list loads — or when the one remembered from
  // last time has since been deleted.
  useEffect(() => {
    if (templates.length > 0 && !templates.some((t) => t.id === selectedId)) {
      setSelectedId(templates[0].id);
    }
  }, [templates, selectedId]);

  function remember(templateId: string | null, typed?: { key: string; value: string }) {
    if (!draftKey) return;
    const entry = unapplied.get(draftKey) ?? { templateId, values: {} };
    entry.templateId = templateId;
    if (typed && templateId) {
      entry.values[templateId] = { ...entry.values[templateId], [typed.key]: typed.value };
    }
    unapplied.set(draftKey, entry);
  }

  // When the selected template changes, prefill values from localStorage (if we've used this
  // template before) so repeat-shoot photos are nearly one-click.
  useEffect(() => {
    if (!selected) {
      setValues({});
      return;
    }
    setVariantRoll(Math.floor(Math.random() * 1000));
    const stored = loadStored()[selected.id] ?? {};
    const typed = (draftKey ? unapplied.get(draftKey)?.values[selected.id] : undefined) ?? {};
    const initial: Record<string, string> = {};
    for (const f of selected.fields) {
      // Precedence: what was typed here and not yet applied (even if cleared to blank)
      // > what this post actually is > what we typed last time > blank. Without the
      // second, a repeat-shoot memory silently credits the wrong performer.
      initial[f.key] =
        f.key in typed ? typed[f.key] : contextValueFor(f.key, context) || stored[f.key] || "";
    }
    setValues(initial);
  }, [selected?.id, selected?.fields.length, JSON.stringify(context ?? {})]);

  // Esc closes this dialog, and only this one: it used to close the post editor it was
  // opened from in the same keystroke.
  useModalLayer(onCancel);
  const backdrop = useBackdropDismiss(onCancel);

  const titlePreview = selected ? renderTemplate(selected.title_template, values) : "";
  const wordings = selected ? splitVariants(selected.description_template) : [];
  const wordingIndex = wordings.length ? variantRoll % wordings.length : 0;
  const descPreview = wordings.length ? renderTemplate(wordings[wordingIndex], values) : "";

  // Optional fields must not block Apply — the Landscape template ships one labelled
  // "(optional)", which left the button permanently greyed out.
  const missingRequired = selected
    ? selected.fields.filter((f) => !isOptional(f) && !(values[f.key] || "").trim())
    : [];
  const allFilled = !!selected && missingRequired.length === 0;

  function handleApply() {
    if (!selected) return;
    // Persist values for next time on this template.
    const stored = loadStored();
    stored[selected.id] = { ...values };
    saveStored(stored);
    if (draftKey) unapplied.delete(draftKey);

    onApply({
      title: titlePreview,
      description: includeDescription && descPreview ? descPreview : null,
      descriptionVariants: includeDescription
        ? uniqueTexts(wordings.map((w) => renderTemplate(w, values)))
        : [],
    });
  }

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
          width: "min(560px, 100%)",
          maxHeight: "92vh",
          overflow: "auto",
          padding: 0,
          boxShadow: "var(--shadow-lg)",
          display: "flex",
          flexDirection: "column",
        }}
      >
        <div
          style={{
            padding: "14px 20px",
            borderBottom: "0.5px solid var(--border)",
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
          }}
        >
          <div>
            <div style={{ fontSize: 15, fontWeight: 600, letterSpacing: "-0.01em" }}>
              Apply title template
            </div>
            <div style={{ fontSize: 12, color: "var(--text-dim)", marginTop: 2 }}>
              Fills title{wordings.length ? " + description" : ""} for this post. Existing values are replaced.
            </div>
          </div>
          <button
            onClick={onCancel}
            aria-label="Close"
            style={{
              background: "transparent",
              border: "0.5px solid var(--border-strong)",
              borderRadius: 8,
              width: 32,
              height: 32,
              color: "var(--text-dim)",
              cursor: "pointer",
              fontSize: 16,
            }}
          >
            ×
          </button>
        </div>

        <div style={{ padding: 20, display: "grid", gap: 14 }}>
          {isLoading ? (
            <div style={{ color: "var(--text-dim)", fontSize: 13 }}>Loading templates…</div>
          ) : templates.length === 0 ? (
            <div
              style={{
                fontSize: 13,
                color: "var(--text-dim)",
                padding: 16,
                border: "0.5px dashed var(--border-strong)",
                borderRadius: 8,
                textAlign: "center",
              }}
            >
              No templates yet. Add one in <strong>Settings → Title Templates</strong>.
            </div>
          ) : (
            <>
              {/* Template picker */}
              <div style={{ display: "grid", gap: 6 }}>
                <span style={{ fontSize: 12, color: "var(--text-dim)", fontWeight: 500 }}>
                  Template
                </span>
                <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
                  {templates.map((t) => {
                    const active = t.id === selectedId;
                    return (
                      <button
                        key={t.id}
                        onClick={() => {
                          setSelectedId(t.id);
                          remember(t.id);
                        }}
                        style={{
                          background: active ? "var(--teal-tint)" : "transparent",
                          color: active ? "var(--text)" : "var(--text-dim)",
                          border: `0.5px solid ${active ? "rgba(93,202,165,0.3)" : "var(--border-strong)"}`,
                          borderRadius: 999,
                          padding: "6px 12px",
                          fontSize: 12,
                          fontWeight: active ? 500 : 400,
                          cursor: "pointer",
                        }}
                      >
                        {t.name}
                      </button>
                    );
                  })}
                </div>
              </div>

              {/* Fields */}
              {selected?.fields.map((f) => (
                <label key={f.key} style={{ display: "grid", gap: 4 }}>
                  <span style={{ fontSize: 12, color: "var(--text-dim)", fontWeight: 500 }}>
                    {f.label}
                  </span>
                  <input
                    className="fp-input"
                    value={values[f.key] ?? ""}
                    placeholder={f.placeholder ?? ""}
                    onChange={(e) => {
                      const value = e.target.value;
                      setValues((v) => ({ ...v, [f.key]: value }));
                      remember(selected.id, { key: f.key, value });
                    }}
                  />
                </label>
              ))}

              {wordings.length > 0 && (
                <label
                  style={{
                    display: "inline-flex",
                    alignItems: "center",
                    gap: 8,
                    fontSize: 12,
                    color: "var(--text-dim)",
                    cursor: "pointer",
                  }}
                >
                  <input
                    type="checkbox"
                    checked={includeDescription}
                    onChange={(e) => setIncludeDescription(e.target.checked)}
                    style={{ accentColor: "var(--teal)", margin: 0 }}
                  />
                  Also fill description
                </label>
              )}

              {/* Preview */}
              {selected && (
                <div
                  style={{
                    background: "var(--bg)",
                    border: "0.5px solid var(--border)",
                    borderRadius: 8,
                    padding: 12,
                    display: "grid",
                    gap: 8,
                  }}
                >
                  <div style={{ fontSize: 11, color: "var(--text-fade)", fontWeight: 500 }}>
                    PREVIEW
                  </div>
                  <div style={{ fontSize: 13, fontWeight: 500 }}>
                    {titlePreview || <span style={{ color: "var(--text-fade)" }}>(empty)</span>}
                  </div>
                  {includeDescription && descPreview && (
                    // pre-line: a wording may put the venue or the date on its own line.
                    <div style={{ fontSize: 12, color: "var(--text-dim)", whiteSpace: "pre-line" }}>
                      {descPreview}
                    </div>
                  )}
                  {includeDescription && wordings.length > 1 && (
                    <div
                      style={{
                        display: "flex",
                        alignItems: "center",
                        gap: 8,
                        fontSize: 11,
                        color: "var(--text-fade)",
                      }}
                    >
                      <span>
                        Wording {wordingIndex + 1} of {wordings.length}
                      </span>
                      <button
                        type="button"
                        className="fp-btn-ghost"
                        onClick={() => setVariantRoll((n) => n + 1)}
                        style={{ padding: "2px 8px", fontSize: 11 }}
                        title="Show the template's next wording"
                      >
                        Try another
                      </button>
                    </div>
                  )}
                </div>
              )}

              {(initialTitle || initialDescription) && (
                <div
                  style={{
                    fontSize: 11,
                    color: "var(--amber)",
                    background: "var(--amber-tint)",
                    border: "0.5px solid rgba(240,201,122,0.2)",
                    borderRadius: 8,
                    padding: "8px 12px",
                  }}
                >
                  Heads up: this will replace the post's existing
                  {initialTitle ? " title" : ""}
                  {initialTitle && initialDescription && includeDescription ? " and" : ""}
                  {initialDescription && includeDescription ? " description" : ""}.
                </div>
              )}
            </>
          )}
        </div>

        <div
          style={{
            padding: "14px 20px",
            borderTop: "0.5px solid var(--border)",
            display: "flex",
            alignItems: "center",
            justifyContent: "flex-end",
            gap: 8,
          }}
        >
          {selected && missingRequired.length > 0 && (
            // Never leave a disabled button unexplained.
            <span style={{ marginRight: "auto", fontSize: 11.5, color: "var(--text-fade)" }}>
              Fill in {missingRequired.map((f) => f.label).join(", ")} to apply
            </span>
          )}
          <button className="fp-btn-ghost" onClick={onCancel}>
            Cancel
          </button>
          <button
            className="fp-btn"
            onClick={handleApply}
            disabled={!selected || !allFilled}
          >
            Apply
          </button>
        </div>
      </div>
    </div>
  );
}
