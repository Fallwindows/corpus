/**
 * Project classes as the editors see them. Classes come from the lease (`lease.project.classes`,
 * decisions.md #42/#46). A lease without classes (held leases saved before the field existed, the
 * Python dev fake, projects that accept any class) falls back to a built-in farm list.
 */
import type { ClassExamples, ProjectBrief, ProjectClass } from "./api";
import { classNames, type Lang } from "./i18n";

/** High-contrast palette for classes without a color (fallback list, or a malformed color). */
export const PALETTE = ["#ffb000", "#00c2ff", "#ff5d8f", "#7cff6b", "#c58cff", "#ff7a2f", "#2fffd0", "#fff35c", "#ffffff"];

export const FALLBACK_CLASSES: ProjectClass[] = Object.keys(classNames.en).map((id, i) => ({
  id, label_en: classNames.en[id], label_es: classNames.es[id], color: PALETTE[i % PALETTE.length],
}));

const COLOR_RE = /^#(?:[0-9a-f]{3}|[0-9a-f]{6})$/i;

/** The lease's project brief, tolerating leases without one. */
export function briefOf(lease: { project?: Partial<ProjectBrief> | null } | null | undefined): ProjectBrief {
  const p = lease?.project ?? {};
  return {
    name: typeof p.name === "string" ? p.name : "",
    classes: Array.isArray(p.classes) ? p.classes : [],
    instructions_md: typeof p.instructions_md === "string" ? p.instructions_md : "",
    multi_label: !!p.multi_label,
    config_version: typeof p.config_version === "number" ? p.config_version : 1,
    class_examples: p.class_examples && typeof p.class_examples === "object" ? p.class_examples : {},
    fix_allowed: p.fix_allowed !== false,
  };
}

/** Classes to offer: the project's (with safe colors), or the fallback list when it has none. */
export function classesOf(project: ProjectBrief): ProjectClass[] {
  const cs = project.classes.filter((c) => c && typeof c.id === "string" && c.id);
  if (!cs.length) return FALLBACK_CLASSES;
  return cs.map((c, i) => ({
    id: c.id,
    label_en: c.label_en || c.id,
    label_es: c.label_es || c.label_en || c.id,
    color: COLOR_RE.test(c.color ?? "") ? c.color : PALETTE[i % PALETTE.length],
  }));
}

export interface ClassSet {
  list: ProjectClass[];
  label: (id: string) => string;
  color: (id: string) => string;
  /** First positive example image URL for a class, if the project has one. */
  example: (id: string) => string | null;
  examples: (id: string) => ClassExamples;
}

export function classSet(project: ProjectBrief, lang: Lang): ClassSet {
  const list = classesOf(project);
  const byId = new Map(list.map((c) => [c.id, c]));
  const ex = (id: string): ClassExamples => {
    const e = project.class_examples?.[id];
    const urls = (v: unknown) => (Array.isArray(v) ? v.filter((u): u is string => typeof u === "string" && !!u) : []);
    return { positive: urls(e?.positive), negative: urls(e?.negative) };
  };
  return {
    list,
    label: (id) => {
      const c = byId.get(id);
      if (c) return lang === "es" ? c.label_es : c.label_en;
      return classNames[lang][id] ?? id;
    },
    color: (id) => byId.get(id)?.color ?? PALETTE[Math.abs(hash(id)) % PALETTE.length],
    example: (id) => ex(id).positive[0] ?? null,
    examples: ex,
  };
}

function hash(s: string) {
  let h = 0;
  for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) | 0;
  return h;
}

/** Readable text color (black/white) on a class color, for tags drawn on the image. */
export function inkOn(hex: string): string {
  const h = hex.replace("#", "");
  const f = h.length === 3 ? h.split("").map((c) => c + c).join("") : h;
  const n = parseInt(f, 16);
  if (Number.isNaN(n)) return "#111";
  const [r, g, b] = [(n >> 16) & 255, (n >> 8) & 255, n & 255];
  return 0.299 * r + 0.587 * g + 0.114 * b > 150 ? "#111" : "#fff";
}
