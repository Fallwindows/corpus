// Project setup: types, form model, validation and request mapping (pure, unit-tested in projects.test.ts).
// Shapes follow corpus/contracts/interfaces.py (ProjectConfig / ProjectCreate / ProjectPatch) and decisions.md #42, #51.
import { ApiError } from "./api";

export type ProjectStatus = "draft" | "active" | "archived";
export type TaskType = "boxes" | "classification";

export interface ProjectClass { id: string; label_en: string; label_es: string; color: string }
export interface ClassExamples { positive: string[]; negative: string[] }
export interface ProjectConfig {
  project_id: string;
  name: string;
  schema_id: string;
  schema_version: number;
  double_label_rate: number;
  spot_check_rate: number;
  trial_size: number;
  comparer: string;
  comparer_params: Record<string, number>;
  lease_seconds: number;
  classes: ProjectClass[];
  instructions_md: string;
  multi_label: boolean;
  status: ProjectStatus;
  config_version: number;
  updated_at: string | null;
  class_examples: Record<string, ClassExamples>;
  vendor: string | null;
}

export interface UploadTicket {
  key: string; upload_url: string; method: "PUT"; headers: Record<string, string>; expires_at: string;
}
export interface ClassExampleTicket extends UploadTicket {
  class_id: string; kind: "positive" | "negative"; config_version: number;
}

/** Task type + single/multi choose the schema; the server fixes the comparer from the schema. */
export function schemaFor(type: TaskType, multi: boolean): { schema_id: string; schema_version: number; comparer: string } {
  if (type === "boxes") return { schema_id: "bbox", schema_version: 1, comparer: "bbox_iou" };
  return multi
    ? { schema_id: "classify", schema_version: 2, comparer: "tags_jaccard" }
    : { schema_id: "classify", schema_version: 1, comparer: "classify_exact" };
}

export function taskTypeOf(p: Pick<ProjectConfig, "schema_id">): TaskType | "other" {
  return p.schema_id === "bbox" ? "boxes" : p.schema_id === "classify" ? "classification" : "other";
}

// ---- palette -------------------------------------------------------------------------------------------------
/** Ten hues that each keep at least 3:1 against white (WCAG 1.4.11) and stay apart for common colour blindness. */
export const PALETTE = [
  "#1f6feb", "#c2410c", "#15803d", "#a21caf", "#b45309", "#0e7490", "#be123c", "#4d7c0f", "#6d28d9", "#475569",
] as const;

export function relLuminance(hex: string): number {
  const c = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255)
    .map((v) => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
  return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
}
export function contrastRatio(a: string, b: string): number {
  const [hi, lo] = [relLuminance(a), relLuminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}
/** The first palette colour no class uses yet (cycles when all are taken). */
export function nextColor(used: string[]): string {
  const u = new Set(used.map((c) => c.toLowerCase()));
  return PALETTE.find((c) => !u.has(c)) ?? PALETTE[used.length % PALETTE.length];
}

// ---- form model ----------------------------------------------------------------------------------------------
export interface FormClass extends ProjectClass { /** true when the class exists on the server (its id is then fixed) */ saved: boolean }

export interface ProjectForm {
  name: string;
  vendor: string;
  taskType: TaskType;
  multi: boolean;
  classes: FormClass[];
  instructions_md: string;
  /** percent, 0-100 (the API takes 0..1) */
  reviewPct: string;
  doublePct: string;
  leaseSeconds: string;
  trialSize: string;
  status: ProjectStatus;
}

export function emptyForm(): ProjectForm {
  return {
    name: "", vendor: "", taskType: "boxes", multi: false, classes: [], instructions_md: "",
    reviewPct: "10", doublePct: "10", leaseSeconds: "600", trialSize: "100", status: "draft",
  };
}

const pct = (r: number) => String(Math.round(r * 1000) / 10);

export function formFromProject(p: ProjectConfig): ProjectForm {
  return {
    name: p.name, vendor: p.vendor ?? "", taskType: taskTypeOf(p) === "classification" ? "classification" : "boxes",
    multi: p.multi_label, classes: p.classes.map((c) => ({ ...c, saved: true })), instructions_md: p.instructions_md,
    reviewPct: pct(p.spot_check_rate), doublePct: pct(p.double_label_rate), leaseSeconds: String(p.lease_seconds),
    trialSize: String(p.trial_size), status: p.status,
  };
}

/** "Calf (young)" -> "calf_young": a readable id the admin can still edit before the first save. */
export function slugifyClassId(label: string): string {
  return label.normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 60);
}

export const HEX_RE = /^#[0-9a-fA-F]{6}$/;

export type FormErrors = Partial<Record<"name" | "vendor" | "classes" | "review" | "double" | "lease" | "trial" | "instructions", string>> & {
  /** per class index -> i18n key */
  classRows: Record<number, string>;
};

const num = (s: string) => (s.trim() === "" ? NaN : Number(s));

export function validateForm(f: ProjectForm, mode: "create" | "edit", current?: ProjectConfig): FormErrors {
  const e: FormErrors = { classRows: {} };
  if (!f.name.trim()) e.name = "pj.err.name";
  else if (f.name.length > 200) e.name = "pj.err.nameLong";
  if (f.vendor.length > 200) e.vendor = "pj.err.vendorLong";
  const ids = new Set<string>();
  f.classes.forEach((c, i) => {
    if (!c.id.trim()) e.classRows[i] = "pj.err.classId";
    else if (c.id.length > 200) e.classRows[i] = "pj.err.classIdLong";
    else if (ids.has(c.id)) e.classRows[i] = "pj.err.classDup";
    else if (!c.label_en.trim() || !c.label_es.trim()) e.classRows[i] = "pj.err.classLabel";
    else if (!HEX_RE.test(c.color)) e.classRows[i] = "pj.err.classColor";
    ids.add(c.id);
  });
  if (f.taskType === "classification" && f.classes.length < 2) e.classes = "pj.err.classesMin";
  const r = num(f.reviewPct), d = num(f.doublePct);
  if (!(r >= 0 && r <= 100)) e.review = "pj.err.rate";
  if (!(d >= 0 && d <= 100)) e.double = "pj.err.rate";
  const lease = num(f.leaseSeconds);
  if (!Number.isInteger(lease) || lease < 30 || lease > 86_400) e.lease = "pj.err.lease";
  const trial = num(f.trialSize);
  if (!Number.isInteger(trial) || trial < 1 || trial > 100_000) e.trial = "pj.err.trial";
  if (f.instructions_md.length > 100_000) e.instructions = "pj.err.instructionsLong";
  if (mode === "edit" && current && current.status !== "draft" && f.status === "draft") e.name = e.name ?? "pj.err.backToDraft";
  return e;
}

export const hasErrors = (e: FormErrors) =>
  Object.keys(e.classRows).length > 0 || Object.entries(e).some(([k, v]) => k !== "classRows" && !!v);

const classOut = (c: FormClass): ProjectClass => ({ id: c.id, label_en: c.label_en.trim(), label_es: c.label_es.trim(), color: c.color.toLowerCase() });

export function toCreateBody(f: ProjectForm): Record<string, unknown> {
  const s = schemaFor(f.taskType, f.multi);
  return {
    name: f.name.trim(),
    schema_id: s.schema_id, schema_version: s.schema_version, comparer: s.comparer,
    ...(f.vendor.trim() ? { vendor: f.vendor.trim() } : {}),
    classes: f.classes.map(classOut),
    instructions_md: f.instructions_md,
    spot_check_rate: num(f.reviewPct) / 100,
    double_label_rate: num(f.doublePct) / 100,
    lease_seconds: Number(f.leaseSeconds),
    trial_size: Number(f.trialSize),
    status: f.status === "active" ? "active" : "draft",
  };
}

/** Only the fields that changed, plus expected_config_version; {} when nothing changed (no request needed). */
export function toPatchBody(f: ProjectForm, cur: ProjectConfig): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  if (f.name.trim() !== cur.name) out.name = f.name.trim();
  if ((f.vendor.trim() || null) !== (cur.vendor ?? null)) out.vendor = f.vendor.trim() || null;
  if (f.instructions_md !== cur.instructions_md) out.instructions_md = f.instructions_md;
  const classes = f.classes.map(classOut);
  if (JSON.stringify(classes) !== JSON.stringify(cur.classes.map((c) => ({ ...c, color: c.color.toLowerCase() })))) out.classes = classes;
  const review = num(f.reviewPct) / 100, dbl = num(f.doublePct) / 100;
  if (Math.abs(review - cur.spot_check_rate) > 1e-9) out.spot_check_rate = review;
  if (Math.abs(dbl - cur.double_label_rate) > 1e-9) out.double_label_rate = dbl;
  if (Number(f.leaseSeconds) !== cur.lease_seconds) out.lease_seconds = Number(f.leaseSeconds);
  if (cur.status === "draft" && Number(f.trialSize) !== cur.trial_size) out.trial_size = Number(f.trialSize);
  if (f.status !== cur.status) out.status = f.status;
  if (Object.keys(out).length) out.expected_config_version = cur.config_version;
  return out;
}

/** Which i18n key spells out what a status means / what changing to it does. */
export function statusConsequence(from: ProjectStatus | null, to: ProjectStatus): "pj.status.draftNote" | "pj.status.activeNote" | "pj.status.archivedNote" | "pj.status.activateNote" | "pj.status.archiveNote" {
  if (from === null || from === to) return to === "draft" ? "pj.status.draftNote" : to === "active" ? "pj.status.activeNote" : "pj.status.archivedNote";
  return to === "active" ? "pj.status.activateNote" : "pj.status.archiveNote";
}

/** Statuses an edit may move to: a project never goes back to draft. */
export function allowedStatuses(cur: ProjectStatus | null): ProjectStatus[] {
  return cur === null || cur === "draft" ? ["draft", "active"] : ["active", "archived"];
}

export interface MappedError { key: string; vars?: Record<string, string>; kind: "classInUse" | "stale" | "field" | "other" }

/** Server error -> what to tell the admin. CLASS_IN_USE names the class (the server's message quotes it). */
export function mapProjectError(e: ApiError): MappedError {
  if (e.code === "CLASS_IN_USE") {
    const m = /class '([^']+)'/.exec(e.message);
    return { key: "pj.err.classInUse", vars: { cls: m?.[1] ?? "?" }, kind: "classInUse" };
  }
  if (e.status === 409 && e.code === "INVALID_STATE") {
    if (/config_version|edited meanwhile/i.test(e.message)) return { key: "pj.err.stale", kind: "stale" };
    if (/draft/i.test(e.message)) return { key: "pj.err.stateDraft", kind: "other" };
    if (/3 (positive|negative)|already has 3/i.test(e.message)) return { key: "pj.err.example3", kind: "other" };
    return { key: "pj.err.state", vars: { msg: e.message }, kind: "other" };
  }
  if (e.status === 422) return { key: "pj.err.invalid", vars: { msg: e.message }, kind: "field" };
  if (e.status === 409 && e.code === "IDEMPOTENCY_CONFLICT") return { key: "pj.err.idem", kind: "other" };
  if (e.status === 503) return { key: "pj.err.unavailable", kind: "other" };
  return { key: "pj.err.other", vars: { msg: e.message }, kind: "other" };
}

/** Class ids that were in the saved project but are gone from the form (the server may refuse these). */
export function removedClasses(f: ProjectForm, cur: ProjectConfig): string[] {
  const kept = new Set(f.classes.map((c) => c.id));
  return cur.classes.filter((c) => !kept.has(c.id)).map((c) => c.id);
}

/** Group projects by vendor (A-Z, "No vendor" last), then by name. */
export function groupByVendor<T extends { vendor: string | null; name: string }>(rows: T[]): { vendor: string | null; rows: T[] }[] {
  const m = new Map<string | null, T[]>();
  for (const r of rows) { const k = r.vendor?.trim() || null; m.set(k, [...(m.get(k) ?? []), r]); }
  return [...m.entries()]
    .sort(([a], [b]) => (a === null ? 1 : b === null ? -1 : a.localeCompare(b)))
    .map(([vendor, rs]) => ({ vendor, rows: rs.sort((x, y) => x.name.localeCompare(y.name)) }));
}

// ---- file checks (class examples, gold) ---------------------------------------------------------------------
export const IMAGE_TYPES = ["image/jpeg", "image/png", "image/webp"] as const;
export const MAX_IMAGE_BYTES = 20 * 1024 * 1024;
export const MAX_EXAMPLES = 3;

export function checkImageFile(f: { name: string; type: string; size: number }): string | null {
  if (!(IMAGE_TYPES as readonly string[]).includes(f.type)) return "pj.file.type";
  if (f.size === 0) return "pj.file.empty";
  if (f.size > MAX_IMAGE_BYTES) return "pj.file.big";
  return null;
}

/** Parse + check a gold answer typed or picked for one file. Returns the payload or an i18n key. */
export function buildGoldAnswer(
  schemaId: string, schemaVersion: number, classes: ProjectClass[], input: { picked: string[]; json: string },
): { ok: true; answer: Record<string, unknown> } | { ok: false; key: string; vars?: Record<string, string> } {
  const allowed = new Set(classes.map((c) => c.id));
  if (schemaId === "classify") {
    if (input.picked.length === 0) return { ok: false, key: "pj.gold.needClass" };
    if (schemaVersion === 1) return input.picked.length === 1 ? { ok: true, answer: { cls: input.picked[0] } } : { ok: false, key: "pj.gold.oneClass" };
    return { ok: true, answer: { tags: [...new Set(input.picked)] } };
  }
  if (schemaId === "bbox") {
    let v: unknown;
    try { v = JSON.parse(input.json); } catch { return { ok: false, key: "pj.gold.badJson" }; }
    const boxes = Array.isArray(v) ? v : (v && typeof v === "object" ? (v as { boxes?: unknown }).boxes : undefined);
    if (!Array.isArray(boxes)) return { ok: false, key: "pj.gold.badBoxes" };
    for (const b of boxes) {
      const o = b as Record<string, unknown>;
      const ok = o && typeof o === "object" && ["x", "y", "w", "h"].every((k) => typeof o[k] === "number" && Number.isFinite(o[k] as number))
        && (o.x as number) >= 0 && (o.y as number) >= 0 && (o.w as number) > 0 && (o.h as number) > 0 && typeof o.cls === "string";
      if (!ok) return { ok: false, key: "pj.gold.badBox" };
      if (allowed.size && !allowed.has(o.cls as string)) return { ok: false, key: "pj.gold.unknownClass", vars: { cls: String(o.cls) } };
    }
    return { ok: true, answer: { boxes } };
  }
  return { ok: false, key: "pj.gold.unsupported" };
}

export async function sha256Hex(buf: ArrayBuffer): Promise<string> {
  const d = await crypto.subtle.digest("SHA-256", buf);
  return [...new Uint8Array(d)].map((b) => b.toString(16).padStart(2, "0")).join("");
}
