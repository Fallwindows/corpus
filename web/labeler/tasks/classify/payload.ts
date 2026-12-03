/**
 * classify payloads (corpus/core/tasks/schemas.py):
 *   classify@1  {"cls": "healthy"}                exactly one class
 *   classify@2  {"tags": ["healthy", "calf"]}     1..50 distinct classes; exactly one when the
 *                                                 project is not multi_label (validate_for_project)
 */
export interface ClassifyDraft { tags: string[] }

export function isMulti(schemaVersion: number, multiLabel: boolean): boolean {
  return schemaVersion >= 2 && multiLabel;
}

/** Tap on a tag: toggle it (multi) or make it the only choice (single; tapping it again clears it). */
export function toggleTag(d: ClassifyDraft, id: string, multi: boolean): ClassifyDraft {
  const on = d.tags.includes(id);
  if (multi) return { tags: on ? d.tags.filter((t) => t !== id) : [...d.tags, id] };
  return { tags: on ? [] : [id] };
}

export function toPayload(d: ClassifyDraft, schemaVersion: number, multi: boolean): Record<string, unknown> {
  const tags = [...new Set(d.tags.filter((t) => typeof t === "string" && t))];
  if (schemaVersion < 2) return { cls: tags[0] ?? "" };
  return { tags: multi ? tags.slice(0, 50) : tags.slice(0, 1) };
}

/** A submitted payload (label_under_review) as a draft; null if it is not a classify payload. */
export function fromPayload(p: unknown): ClassifyDraft | null {
  let v = p;
  if (typeof v === "string") { try { v = JSON.parse(v); } catch { return null; } }
  if (!v || typeof v !== "object") return null;
  const o = v as { cls?: unknown; tags?: unknown };
  if (Array.isArray(o.tags)) return { tags: o.tags.filter((t): t is string => typeof t === "string") };
  if (typeof o.cls === "string") return { tags: [o.cls] };
  return null;
}
