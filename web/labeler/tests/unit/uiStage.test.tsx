import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { briefOf, classesOf, classSet, FALLBACK_CLASSES, inkOn } from "@/lib/classes";
import { Markdown, parseBlocks } from "@/lib/markdown";
import { clampView, FIT, MAX_Z, needsOriginal, panBy, pinch, wheelFactor, zoomAt } from "@/lib/zoom";
import { fromPayload, isMulti, toggleTag, toPayload } from "@/tasks/classify/payload";
import { findTaskUI } from "@/tasks/registry";
import type { AssetView, ProjectBrief } from "@/lib/api";

const brief = (p: Partial<ProjectBrief> = {}): ProjectBrief => briefOf({ project: p });

describe("zoom math", () => {
  it("zoomAt keeps the point under the cursor fixed and clamps to the frame", () => {
    const v = zoomAt(FIT, 2, { x: 100, y: 50 }, 400, 300);
    expect(v.z).toBe(2);
    // stage point under (100,50) before: (100,50); after: (100 - tx)/z
    expect((100 - v.tx) / v.z).toBeCloseTo(100);
    expect((50 - v.ty) / v.z).toBeCloseTo(50);
    expect(zoomAt(FIT, 0.5, { x: 10, y: 10 }, 400, 300)).toEqual(FIT);
    expect(zoomAt(FIT, 100, { x: 0, y: 0 }, 400, 300).z).toBe(MAX_Z);
  });
  it("never shows empty edges", () => {
    expect(clampView({ z: 2, tx: 50, ty: -9999 }, 400, 300)).toEqual({ z: 2, tx: 0, ty: -300 });
    expect(panBy(FIT, 30, 30, 400, 300)).toEqual(FIT);
  });
  it("pinch scales by finger distance and follows the midpoint", () => {
    const v = pinch(FIT, { x: 150, y: 150 }, { x: 250, y: 150 }, { x: 100, y: 150 }, { x: 300, y: 150 }, 400, 300);
    expect(v.z).toBeCloseTo(2);
    expect((200 - v.tx) / v.z).toBeCloseTo(200); // midpoint stays on the same stage point
  });
  it("wheel and original-image rules", () => {
    expect(wheelFactor(-100, 0)).toBeGreaterThan(1);
    expect(wheelFactor(100, 0)).toBeLessThan(1);
    expect(needsOriginal(400, 2, 1280)).toBe(false);
    expect(needsOriginal(800, 2, 1280)).toBe(true);
    expect(needsOriginal(5000, 3, null)).toBe(false);
  });
});

describe("classes from the lease", () => {
  it("uses the project's classes, labels per language, falls back when there are none", () => {
    const p = brief({ classes: [{ id: "cow", label_en: "Cow", label_es: "Vaca", color: "#1f6feb" }, { id: "x", label_en: "", label_es: "", color: "red" }] });
    const cs = classSet(p, "es");
    expect(cs.list.map((c) => c.id)).toEqual(["cow", "x"]);
    expect(cs.label("cow")).toBe("Vaca");
    expect(cs.label("x")).toBe("x");
    expect(cs.color("cow")).toBe("#1f6feb");
    expect(cs.color("x")).toMatch(/^#/); // bad color replaced
    expect(classesOf(brief())).toBe(FALLBACK_CLASSES);
    expect(briefOf(null).classes).toEqual([]);
    expect(briefOf({ project: undefined }).config_version).toBe(1);
  });
  it("examples and ink", () => {
    const p = brief({ classes: [{ id: "a", label_en: "A", label_es: "A", color: "#000000" }], class_examples: { a: { positive: ["u1"], negative: [] } } });
    expect(classSet(p, "en").example("a")).toBe("u1");
    expect(classSet(p, "en").example("b")).toBeNull();
    expect(inkOn("#000000")).toBe("#fff");
    expect(inkOn("#ffffff")).toBe("#111");
  });
});

describe("classify payloads", () => {
  it("toggles, single vs multi", () => {
    expect(toggleTag({ tags: ["a"] }, "b", true)).toEqual({ tags: ["a", "b"] });
    expect(toggleTag({ tags: ["a", "b"] }, "a", true)).toEqual({ tags: ["b"] });
    expect(toggleTag({ tags: ["a"] }, "b", false)).toEqual({ tags: ["b"] });
    expect(toggleTag({ tags: ["a"] }, "a", false)).toEqual({ tags: [] });
    expect(isMulti(2, true)).toBe(true);
    expect(isMulti(2, false)).toBe(false);
    expect(isMulti(1, true)).toBe(false);
  });
  it("v1 {cls}, v2 {tags}; round-trips label_under_review (fix mode)", () => {
    expect(toPayload({ tags: ["a"] }, 1, false)).toEqual({ cls: "a" });
    expect(toPayload({ tags: ["a", "b", "a"] }, 2, true)).toEqual({ tags: ["a", "b"] });
    expect(toPayload({ tags: ["a", "b"] }, 2, false)).toEqual({ tags: ["a"] });
    expect(fromPayload({ cls: "a" })).toEqual({ tags: ["a"] });
    expect(fromPayload('{"tags":["x"]}')).toEqual({ tags: ["x"] });
    expect(fromPayload({ boxes: [] })).toBeNull();
  });
  it("registry: classify@1/@2 and bbox@1 with fromPayload for fix mode", () => {
    const asset = { asset_id: "a", media_type: "image", thumb_url: null, media_url: null, width: 100, height: 50, duration_ms: null } as AssetView;
    const project = brief({ classes: [{ id: "calf", label_en: "Calf", label_es: "Becerro", color: "#e4572e" }], multi_label: true });
    const c2 = findTaskUI("classify", 2)!;
    const ctx = { asset, project, schemaVersion: 2 };
    expect(c2.blockKey!(c2.emptyDraft(ctx), ctx)).toBe("pickAtLeastOne");
    expect(c2.toPayload(c2.fromPayload({ tags: ["calf"] }, ctx), ctx)).toEqual({ tags: ["calf"] });
    expect(findTaskUI("classify", 1)).not.toBeNull();
    const bb = findTaskUI("bbox", 1)!;
    const bctx = { ...ctx, schemaVersion: 1 };
    expect((bb.emptyDraft(bctx) as { cls: string }).cls).toBe("calf");
    const d = bb.fromPayload({ boxes: [{ x: 1, y: 2, w: 3, h: 4, cls: "calf" }] }, bctx);
    expect(bb.toPayload(d, bctx)).toEqual({ boxes: [{ x: 1, y: 2, w: 3, h: 4, cls: "calf" }] });
  });
});

describe("markdown", () => {
  it("parses blocks", () => {
    expect(parseBlocks("# T\n\npara one\nstill one\n\n- a\n- b\n1. c")).toEqual([
      { t: "h", level: 1, text: "T" }, { t: "p", text: "para one still one" },
      { t: "ul", items: ["a", "b"] }, { t: "ol", items: ["c"] },
    ]);
  });
  it("never emits raw HTML or unsafe links", () => {
    const html = renderToStaticMarkup(<Markdown source={'Hi **there** <script>alert(1)</script>\n\n<img src=x onerror="alert(1)">\n\n[ok](https://e.com) [bad](javascript:alert(1))'} />);
    expect(html).not.toMatch(/<script|<img|javascript:/);
    expect(html).toContain("&lt;script&gt;");
    expect(html).toContain("<strong>there</strong>");
    expect(html).toContain('href="https://e.com"');
    expect(html).toContain("bad");
  });
});
