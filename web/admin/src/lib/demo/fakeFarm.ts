// Seeded demo cards for Rapid Resolve: synthetic farm pictures (generated SVG data URLs, no files) with
// labels drawn from the animals in them. Deterministic: the same seed gives the same cards on every reset.
import type { CardType, ChoiceId } from "../rapid/decisions";
import type { DisputeKind } from "../api";
import { DECISIONS } from "../rapid/decisions";
import type { Box, CardLabel, DecisionCardData, LabelerCard, MatchDetail, ProjectClass, ReviewerCard } from "../rapid/types";

export const IMG_W = 1200;
export const IMG_H = 800;

export interface Animal { x: number; y: number; w: number; h: number; kind: "cow" | "calf" }

/** mulberry32: tiny deterministic PRNG */
export function rng(seed: number): () => number {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const SKY = ["#cfe8f7", "#d9ecf5", "#e6e2d3", "#c9dff0"];
const GRASS = ["#7fae5c", "#8bb862", "#6f9c52", "#93b86a"];

/** A tiny pasture scene as an SVG data URL. Animals are simple white-and-brown shapes. */
export function farmImage(seed: number, animals: Animal[]): string {
  const r = rng(seed * 7919 + 13);
  const sky = SKY[seed % SKY.length];
  const grass = GRASS[seed % GRASS.length];
  const horizon = 250 + Math.floor(r() * 80);
  let body = `<rect width="${IMG_W}" height="${IMG_H}" fill="${sky}"/>`;
  body += `<ellipse cx="${200 + r() * 800}" cy="${70 + r() * 40}" rx="90" ry="28" fill="#fff" opacity=".7"/>`;
  body += `<path d="M0 ${horizon - 40} Q300 ${horizon - 90} 600 ${horizon - 30} T1200 ${horizon - 50} V${horizon} H0Z" fill="#5f8a4a" opacity=".55"/>`;
  body += `<rect y="${horizon}" width="${IMG_W}" height="${IMG_H - horizon}" fill="${grass}"/>`;
  for (let i = 0; i < 26; i++) {
    const gx = r() * IMG_W;
    const gy = horizon + 20 + r() * (IMG_H - horizon - 30);
    body += `<path d="M${gx.toFixed(0)} ${gy.toFixed(0)} l4 -14 l4 14" stroke="#4d7a3b" stroke-width="2" fill="none" opacity=".5"/>`;
  }
  for (let i = 0; i < 9; i++) {
    const fx = 40 + i * 140;
    body += `<rect x="${fx}" y="${horizon - 38}" width="9" height="46" fill="#8a6a45"/>`;
  }
  body += `<rect x="30" y="${horizon - 26}" width="1140" height="6" fill="#9a7a52"/><rect x="30" y="${horizon - 8}" width="1140" height="6" fill="#9a7a52"/>`;
  for (const a of animals) {
    const cx = a.x + a.w / 2;
    const cy = a.y + a.h / 2;
    const tone = a.kind === "calf" ? "#b9825b" : "#f7f5f0";
    body += `<g>`;
    body += `<rect x="${(a.x + a.w * 0.2).toFixed(0)}" y="${(a.y + a.h * 0.62).toFixed(0)}" width="${(a.w * 0.08).toFixed(0)}" height="${(a.h * 0.38).toFixed(0)}" fill="#3a2f27"/>`;
    body += `<rect x="${(a.x + a.w * 0.62).toFixed(0)}" y="${(a.y + a.h * 0.62).toFixed(0)}" width="${(a.w * 0.08).toFixed(0)}" height="${(a.h * 0.38).toFixed(0)}" fill="#3a2f27"/>`;
    body += `<ellipse cx="${cx.toFixed(0)}" cy="${(cy + a.h * 0.02).toFixed(0)}" rx="${(a.w * 0.36).toFixed(0)}" ry="${(a.h * 0.28).toFixed(0)}" fill="${tone}" stroke="#2b2b2b" stroke-width="1.5"/>`;
    body += `<ellipse cx="${(a.x + a.w * 0.86).toFixed(0)}" cy="${(a.y + a.h * 0.3).toFixed(0)}" rx="${(a.w * 0.13).toFixed(0)}" ry="${(a.h * 0.17).toFixed(0)}" fill="${tone}" stroke="#2b2b2b" stroke-width="1.5"/>`;
    if (a.kind === "cow") body += `<ellipse cx="${(cx - a.w * 0.08).toFixed(0)}" cy="${(cy - a.h * 0.04).toFixed(0)}" rx="${(a.w * 0.12).toFixed(0)}" ry="${(a.h * 0.1).toFixed(0)}" fill="#2f2f2f"/>`;
    body += `</g>`;
  }
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${IMG_W} ${IMG_H}" width="${IMG_W}" height="${IMG_H}">${body}</svg>`;
  return `data:image/svg+xml;utf8,${encodeURIComponent(svg)}`;
}

function iou(p: Box, q: Box): number {
  const ix = Math.max(0, Math.min(p.x + p.w, q.x + q.w) - Math.max(p.x, q.x));
  const iy = Math.max(0, Math.min(p.y + p.h, q.y + q.h) - Math.max(p.y, q.y));
  const inter = ix * iy;
  const uni = p.w * p.h + q.w * q.h - inter;
  return uni > 0 ? inter / uni : 0;
}

/** Same idea as the comparer's explain(): pair boxes by overlap, then say what agrees and what does not. */
export function explain(a: Box[], b: Box[], thr: number): MatchDetail {
  const usedB = new Set<number>();
  const matched: MatchDetail["matched"] = [];
  const mismatches: MatchDetail["class_mismatches"] = [];
  const unA: number[] = [];
  a.forEach((p, i) => {
    let best = -1;
    let bi = -1;
    b.forEach((q, j) => {
      if (usedB.has(j)) return;
      const v = iou(p, q);
      if (v > best) { best = v; bi = j; }
    });
    if (bi >= 0 && best >= 0.3) {
      usedB.add(bi);
      const score = Math.round(best * 10000) / 10000;
      if (a[i].cls !== b[bi].cls) mismatches.push({ a: i, b: bi, a_cls: a[i].cls, b_cls: b[bi].cls, score });
      else matched.push({ a: i, b: bi, score, ok: score >= thr });
    } else unA.push(i);
  });
  const unB = b.map((_, j) => j).filter((j) => !usedB.has(j));
  const good = matched.filter((m) => m.ok).length;
  const total = Math.max(a.length, b.length) || 1;
  const score = Math.round((good / total) * 10000) / 10000;
  return {
    comparer: "bbox_iou", version: 2, kind: "boxes", score, agreed: good === total && total > 0, threshold: thr,
    threshold_name: "iou_min", matched, class_mismatches: mismatches, unmatched_a: unA, unmatched_b: unB, tags: null,
  };
}

export const CARD_KIND: Record<CardType, DisputeKind> = {
  disagreement: "consensus_disagreement", review_reject: "review_rejected", major_fix: "review_rejected",
  recheck_fail: "recheck_failed", gold_fail: "gold_failed",
};

export const FARM_CLASSES: ProjectClass[] = [
  { id: "cow", label_en: "Cow", label_es: "Vaca", color: "#1f6feb" },
  { id: "calf", label_en: "Calf", label_es: "Becerro", color: "#e4572e" },
];
export const TAG_CLASSES: ProjectClass[] = [
  { id: "healthy", label_en: "Healthy", label_es: "Sano", color: "#2e9e5b" },
  { id: "lame", label_en: "Lame", label_es: "Cojo", color: "#d1495b" },
  { id: "thin", label_en: "Thin", label_es: "Flaco", color: "#edae49" },
  { id: "injured", label_en: "Injured", label_es: "Herido", color: "#8e44ad" },
];

const FARM_INSTRUCTIONS =
  "Draw one box around **each** animal you can see.\n\n" +
  "A **calf** is under a year old and about half the size of the **cow** next to it. When a calf stands alone, look at its head and legs.\n\n" +
  "Skip animals that are cut off by the edge of the picture.";
const TAG_INSTRUCTIONS =
  "Tag **every** condition you can see on the animal. Pick at least one tag.\n\n" +
  "**Thin** and **healthy** do not go together: a thin animal shows ribs or hip bones.";

export const NAMES = ["Diego C.", "Marta P.", "Ana M.", "Luis R.", "Pedro G.", "Rosa T.", "Sofia L.", "Rosa V."];
export const REVIEWERS = [
  { id: "00000000-0000-4000-8000-0000000000b1", name: "Reviewer Kim" },
  { id: "00000000-0000-4000-8000-0000000000b2", name: "Reviewer Sol" },
  { id: "00000000-0000-4000-8000-0000000000b3", name: "Reviewer Ines" },
];

export interface CardSpec {
  type: CardType;
  /** labeler index (into the seeded workers); B's labeler for a pair is `labelerB` */
  labeler: number;
  labelerB?: number;
  ageMin: number;
  scenario?: "class" | "missing" | "loose" | "both";
  upheld?: { rate: number; calls: number };
  /** the card was already resolved by another admin; this one is a blind second look */
  audit?: boolean;
  /** gold fail: the labeler's score against the gold answer */
  goldScore?: number;
  /** a classify@2 (tags) card instead of boxes */
  tags?: boolean;
  reviewer?: number;
  /** already resolved (history for the Resolved tab) */
  done?: { choice: ChoiceId; mode: "rapid" | "detail" | "bulk"; minsAgo: number; note?: string };
}

export const CARD_SPECS: CardSpec[] = [
  { type: "disagreement", labeler: 2, labelerB: 3, ageMin: 60 * 52, scenario: "class" },
  { type: "review_reject", labeler: 4, ageMin: 60 * 30, upheld: { rate: 0.97, calls: 120 } },
  { type: "recheck_fail", labeler: 7, ageMin: 60 * 27, upheld: { rate: 0.93, calls: 80 } },
  { type: "gold_fail", labeler: 1, ageMin: 60 * 20, goldScore: 0.87 },
  { type: "major_fix", labeler: 5, ageMin: 60 * 9 + 14, upheld: { rate: 0.9, calls: 60 }, reviewer: 1 },
  { type: "disagreement", labeler: 3, labelerB: 2, ageMin: 60 * 6, scenario: "missing" },
  { type: "recheck_fail", labeler: 4, ageMin: 60 * 4 + 40, upheld: { rate: 0.88, calls: 40 } },
  { type: "review_reject", labeler: 4, ageMin: 190, upheld: { rate: 0.9, calls: 70 } },
  { type: "gold_fail", labeler: 0, ageMin: 95, goldScore: 0.55 },
  { type: "disagreement", labeler: 6, labelerB: 2, ageMin: 44, scenario: "loose" },
  { type: "major_fix", labeler: 5, ageMin: 21, upheld: { rate: 0.9, calls: 60 }, reviewer: 1 },
  { type: "recheck_fail", labeler: 7, ageMin: 8, upheld: { rate: 0.93, calls: 80 } },
  { type: "disagreement", labeler: 2, labelerB: 3, ageMin: 3, scenario: "class" },
  { type: "gold_fail", labeler: 1, ageMin: 1, goldScore: 0.88 },
  { type: "review_reject", labeler: 5, ageMin: 80, upheld: { rate: 0.96, calls: 90 }, tags: true },
  { type: "review_reject", labeler: 4, ageMin: 70, upheld: { rate: 0.84, calls: 55 } },
  { type: "disagreement", labeler: 6, labelerB: 3, ageMin: 60 * 15, scenario: "missing" },
  { type: "major_fix", labeler: 2, ageMin: 60 * 5, upheld: { rate: 0.91, calls: 33 }, reviewer: 2 },
  { type: "gold_fail", labeler: 3, ageMin: 60 * 3, goldScore: 0.62 },
  { type: "review_reject", labeler: 5, ageMin: 120, upheld: { rate: 0.8, calls: 50 } },
  { type: "disagreement", labeler: 2, labelerB: 6, ageMin: 150, scenario: "both" },
  { type: "recheck_fail", labeler: 4, ageMin: 60 * 12, upheld: { rate: 0.88, calls: 40 }, reviewer: 2 },
  // already resolved by another admin; offered to this one as a blind second look
  { type: "review_reject", labeler: 3, ageMin: 60 * 2, upheld: { rate: 0.97, calls: 120 }, audit: true }, // would be suggested, but audits never show one
];

/** History for the Resolved tab: cards another admin already decided. */
export const DONE_SPECS: CardSpec[] = [
  { type: "review_reject", labeler: 4, ageMin: 60 * 40, upheld: { rate: 0.9, calls: 60 }, done: { choice: "uphold", mode: "rapid", minsAgo: 60 * 30 } },
  { type: "disagreement", labeler: 2, labelerB: 3, ageMin: 60 * 41, scenario: "class", done: { choice: "a_right", mode: "rapid", minsAgo: 60 * 29 } },
  { type: "gold_fail", labeler: 1, ageMin: 60 * 42, goldScore: 0.88, done: { choice: "pass_them", mode: "rapid", minsAgo: 60 * 28 } },
  { type: "major_fix", labeler: 5, ageMin: 60 * 43, upheld: { rate: 0.9, calls: 60 }, reviewer: 1, done: { choice: "use_correction", mode: "detail", minsAgo: 60 * 27, note: "Correction is right." } },
  { type: "recheck_fail", labeler: 7, ageMin: 60 * 44, upheld: { rate: 0.93, calls: 80 }, done: { choice: "uphold", mode: "rapid", minsAgo: 60 * 26 } },
  { type: "review_reject", labeler: 5, ageMin: 60 * 45, upheld: { rate: 0.8, calls: 50 }, done: { choice: "overturn", mode: "bulk", minsAgo: 60 * 25, note: "Reviewer was too strict this week." } },
  { type: "gold_fail", labeler: 0, ageMin: 60 * 46, goldScore: 0.5, done: { choice: "gold_wrong", mode: "detail", minsAgo: 60 * 24, note: "Gold box misses the calf." } },
];

const REASONS: Record<string, string> = {
  review_reject: "wrong_class, missed_animal: the animal on the left is a calf",
  major_fix: "box_too_loose, missed_animal",
  recheck_fail: "extra_box: second look found a box with nothing in it",
};

function jitter(r: () => number, b: Box, amt: number): Box {
  const d = () => (r() - 0.5) * 2 * amt;
  return { ...b, x: Math.max(0, b.x + d()), y: Math.max(0, b.y + d()), w: Math.max(20, b.w + d()), h: Math.max(20, b.h + d()) };
}
const round = (b: Box): Box => ({ ...b, x: Math.round(b.x), y: Math.round(b.y), w: Math.round(b.w), h: Math.round(b.h) });

function scatter(r: () => number, n: number): Animal[] {
  const out: Animal[] = [];
  for (let i = 0; i < n; i++) {
    const calf = r() < 0.35;
    const w = calf ? 110 + r() * 30 : 200 + r() * 40;
    const h = calf ? 80 + r() * 20 : 130 + r() * 25;
    out.push({ kind: calf ? "calf" : "cow", w, h, x: 60 + ((i * 230 + r() * 120) % (IMG_W - 320)), y: 300 + ((i * 97 + r() * 150) % (IMG_H - 460)) });
  }
  return out;
}
const toBox = (a: Animal): Box => ({ x: a.x, y: a.y, w: a.w, h: a.h, cls: a.kind });

export function reviewerCard(spec: CardSpec): ReviewerCard {
  const rv = REVIEWERS[spec.reviewer ?? 0];
  const calls = spec.upheld?.calls ?? 0;
  const rate = spec.upheld?.rate ?? null;
  const upheld = Math.round((rate ?? 0) * calls);
  return {
    worker_id: rv.id, display_name: rv.name, calls, upheld, overturned: calls - upheld, upheld_rate: rate,
    last100_calls: Math.min(calls, 100), last100_upheld_rate: rate, below_threshold: rate !== null && calls >= 20 && rate < 0.85,
  };
}

/** The labeler card is filled in at serving time from the live worker state; this is the placeholder. */
export const PLACEHOLDER_WORKER = (id: string, name: string): LabelerCard => ({
  worker_id: id, display_name: name, status: "standard", flagged: false, agreement_rate: null,
  checks_passed: 0, checks_failed: 0, open_disputes: 0, fails_this_week: 0,
});

/** Build the card for a spec. `workerIds` are the labeler ids (A's, then B's); dispute refs come from the caller. */
export function buildCard(
  spec: CardSpec, n: number, cardRef: string, createdAt: string, workerIds: string[], disputeRefs: string[], taskRefs: string[],
): DecisionCardData {
  const r = rng(n * 31 + 5);
  const animals = scatter(r, 3 + (n % 3));
  const truth = animals.map(toBox);
  const thr = 0.9;
  let a: Box[] = truth.map((b) => round(jitter(r, b, 4)));
  let b: Box[] | null = null;
  let detail: MatchDetail | null = null;
  let between: [CardLabel["slot"], CardLabel["slot"]] | null = null;
  let score: number | null = null;
  const classPairs: string[] = [];
  const t = spec.type;

  if (t === "disagreement") {
    b = truth.map((x) => round(jitter(r, x, 5)));
    const sc = spec.scenario ?? "class";
    if (sc === "class" || sc === "both") b[0] = { ...b[0], cls: a[0].cls === "cow" ? "calf" : "cow" };
    if (sc === "missing" || sc === "both") b = b.slice(0, -1);
    if (sc === "loose" || sc === "both") {
      const k = Math.min(1, b.length - 1);
      b[k] = { ...b[k], x: b[k].x - 30, y: b[k].y - 24, w: b[k].w + 70, h: b[k].h + 52 };
    }
    detail = explain(a, b, thr);
    between = ["A", "B"];
  } else if (t === "major_fix") {
    // the reviewer's correction fixes a class and adds the box the labeler missed
    b = truth.map((x) => round(jitter(r, x, 3)));
    a = a.slice(0, -1);
    a[0] = { ...a[0], cls: a[0].cls === "cow" ? "calf" : "cow" };
    detail = explain(a, b, thr);
    between = ["original", "correction"];
  } else if (t === "gold_fail") {
    // gold answer = the truth; the worker's label misses it by a little (near miss) or a lot
    const near = (spec.goldScore ?? 0) >= 0.85;
    const gold = truth.map(round);
    const ans = near
      ? gold.map((g, i) => round(i === 0 ? { ...g, x: g.x + 22, y: g.y + 16, w: g.w - 12 } : jitter(r, g, 2)))
      : gold.slice(0, -1).map((g) => round(jitter(r, g, 40)));
    a = ans; b = gold; // `a` = the worker's answer here; the comparison below is gold (side A) vs answer
    detail = { ...explain(gold, ans, thr), score: spec.goldScore ?? 0.5 };
    between = ["gold", "answer"];
  } else if (t === "recheck_fail") {
    a = a.map((x, i) => (i === 0 ? { ...x, cls: x.cls === "cow" ? "calf" : "cow" } : x));
  } else if (!spec.tags) {
    a = [...a, round({ x: 80 + r() * 200, y: 520, w: 120, h: 90, cls: "cow" })]; // an extra box the reviewer objected to
  }
  if (detail) {
    score = detail.score;
    for (const m of detail.class_mismatches) {
      const p = [m.a_cls, m.b_cls].sort().join(":");
      if (!classPairs.includes(p)) classPairs.push(p);
    }
  }

  const wk = (i: number, name: string) => PLACEHOLDER_WORKER(workerIds[i], name);
  const sch = spec.tags ? { schema_id: "classify", schema_version: 2 } : { schema_id: "bbox", schema_version: 1 };
  const lab = (slot: CardLabel["slot"], boxes: Box[] | null, extra: Partial<CardLabel>): CardLabel => ({
    slot, payload: spec.tags ? { tags: slot === "original" ? ["healthy", "thin"] : [] } : { boxes: boxes ?? [] }, ...sch, ...extra,
  });
  const labels: CardLabel[] = [];
  const review = t === "review_reject" || t === "major_fix" || t === "recheck_fail";
  const rc = reviewerCard(spec);
  if (t === "disagreement") {
    labels.push(lab("A", a, { dispute_ref: disputeRefs[0], task_ref: taskRefs[0], worker: wk(0, NAMES[spec.labeler]), created_at: createdAt }));
    labels.push(lab("B", b, { dispute_ref: disputeRefs[1], task_ref: taskRefs[1], worker: wk(1, NAMES[spec.labelerB ?? 0]), created_at: createdAt }));
  } else if (t === "gold_fail") {
    labels.push(lab("answer", a, { dispute_ref: disputeRefs[0], task_ref: taskRefs[0], worker: wk(0, NAMES[spec.labeler]), created_at: createdAt }));
    labels.push(lab("gold", b, {}));
  } else {
    labels.push(lab("original", a, { dispute_ref: disputeRefs[0], task_ref: taskRefs[0], worker: wk(0, NAMES[spec.labeler]), created_at: createdAt }));
    if (t === "major_fix") labels.push(lab("correction", b, { reviewer: rc, created_at: createdAt }));
  }

  let suggestion: DecisionCardData["suggestion"] = null;
  const upheld = spec.upheld;
  if (t === "gold_fail" && score !== null && score >= thr * 0.95 && score < thr) {
    suggestion = { choice: "pass_them", reason: `Near miss: ${score.toFixed(2)} against ${thr.toFixed(2)}` };
  } else if (t === "review_reject" && upheld && upheld.rate >= 0.95 && upheld.calls >= 50) {
    suggestion = { choice: "uphold", reason: `Reviewer upheld ${Math.round(upheld.rate * 100)}% of the time (${upheld.calls} calls)` };
  }
  const classes = spec.tags ? TAG_CLASSES : FARM_CLASSES;
  return {
    card_ref: cardRef,
    card_type: t,
    state: spec.audit ? "resolved" : "open",
    project: {
      project_id: spec.tags ? "00000000-0000-4000-8000-000000000002" : "00000000-0000-4000-8000-000000000001",
      name: spec.tags ? "Herd health tags" : "Pasture counts", ...sch, classes,
      instructions_md: spec.tags ? TAG_INSTRUCTIONS : FARM_INSTRUCTIONS, multi_label: !!spec.tags,
      comparer: spec.tags ? "tags_jaccard" : "bbox_iou",
    },
    created_at: createdAt,
    dispute_refs: disputeRefs,
    asset: {
      asset_id: `00000000-0000-4000-8000-${(0xa55e7 + n).toString(16).padStart(12, "0")}`, media_type: "image",
      width: IMG_W, height: IMG_H, image_url: farmImage(n, animals), image_expires_at: null,
    },
    labels,
    comparison: detail && between ? { between, detail } : null,
    score,
    review: review ? {
      review_id: `00000000-0000-4000-8000-${(0x190 + n).toString(16).padStart(12, "0")}`, reviewer: rc,
      decision: t === "major_fix" ? "fix" : "reject", outcome: t === "major_fix" ? "reject" : null, reason: REASONS[t],
      correction_id: t === "major_fix" ? `00000000-0000-4000-8000-${(0x1f4 + n).toString(16).padStart(12, "0")}` : null,
      is_recheck: t === "recheck_fail", created_at: createdAt,
    } : null,
    suggestion: spec.audit ? null : suggestion,
    choices: DECISIONS[t].map((c) => ({ id: c.id, key: c.key, label: LABELS[c.id], requires_note: c.noteRequired })),
    class_pairs: classPairs,
    audit: !!spec.audit,
    resolution: null,
  };
}

const LABELS: Record<string, string> = {
  a_right: "A is right", b_right: "B is right", both_fine: "Both fine", both_wrong: "Both wrong", uphold: "Uphold reviewer",
  overturn: "Overturn", use_correction: "Use correction", keep_original: "Keep original", fail_stands: "Fail stands",
  pass_them: "Pass them", gold_wrong: "Gold answer is wrong",
};
