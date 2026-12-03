import { describe, expect, it } from "vitest";
import { ApiError } from "./api";
import {
  allowedStatuses, buildGoldAnswer, checkImageFile, contrastRatio, emptyForm, formFromProject, groupByVendor, hasErrors,
  mapProjectError, nextColor, PALETTE, removedClasses, schemaFor, slugifyClassId, statusConsequence, toCreateBody, toPatchBody,
  validateForm, type FormClass, type ProjectConfig,
} from "./projects";

const cls = (id: string, over: Partial<FormClass> = {}): FormClass => ({ id, label_en: id.toUpperCase(), label_es: id, color: "#1f6feb", saved: false, ...over });
const project = (over: Partial<ProjectConfig> = {}): ProjectConfig => ({
  project_id: "p1", name: "Pasture", schema_id: "bbox", schema_version: 1, double_label_rate: 0.1, spot_check_rate: 0.1, trial_size: 100,
  comparer: "bbox_iou", comparer_params: {}, lease_seconds: 600, classes: [{ id: "cow", label_en: "Cow", label_es: "Vaca", color: "#1f6feb" }],
  instructions_md: "x", multi_label: false, status: "draft", config_version: 3, updated_at: null, class_examples: {}, vendor: "V", ...over,
});

describe("schema choice", () => {
  it("maps task type + single/multi to the schema and its comparer", () => {
    expect(schemaFor("boxes", false)).toEqual({ schema_id: "bbox", schema_version: 1, comparer: "bbox_iou" });
    expect(schemaFor("classification", false)).toMatchObject({ schema_version: 1, comparer: "classify_exact" });
    expect(schemaFor("classification", true)).toMatchObject({ schema_version: 2, comparer: "tags_jaccard" });
  });
});

describe("palette", () => {
  it("every swatch keeps 3:1 against white", () => {
    for (const c of PALETTE) expect(contrastRatio(c, "#ffffff")).toBeGreaterThanOrEqual(3);
  });
  it("picks the first unused color", () => {
    expect(nextColor([])).toBe(PALETTE[0]);
    expect(nextColor([PALETTE[0].toUpperCase()])).toBe(PALETTE[1]);
  });
});

describe("class ids", () => {
  it("slugifies labels", () => {
    expect(slugifyClassId("Calf (young)")).toBe("calf_young");
    expect(slugifyClassId("Vaca lechera ñ")).toBe("vaca_lechera_n");
  });
});

describe("validateForm", () => {
  const ok = () => ({ ...emptyForm(), name: "A", classes: [cls("a"), cls("b")] });
  it("accepts a good form", () => expect(hasErrors(validateForm(ok(), "create"))).toBe(false));
  it("needs a name, rates 0-100, lease 30-86400, trial >= 1", () => {
    const e = validateForm({ ...ok(), name: " ", reviewPct: "101", doublePct: "x", leaseSeconds: "10", trialSize: "0" }, "create");
    expect(e).toMatchObject({ name: "pj.err.name", review: "pj.err.rate", double: "pj.err.rate", lease: "pj.err.lease", trial: "pj.err.trial" });
  });
  it("flags duplicate ids, missing labels and bad colors per row", () => {
    const f = { ...ok(), classes: [cls("a"), cls("a"), cls("c", { label_es: "" }), cls("d", { color: "red" })] };
    const e = validateForm(f, "create");
    expect(e.classRows).toEqual({ 1: "pj.err.classDup", 2: "pj.err.classLabel", 3: "pj.err.classColor" });
  });
  it("classification needs two classes; boxes need none", () => {
    expect(validateForm({ ...ok(), taskType: "classification", classes: [cls("a")] }, "create").classes).toBe("pj.err.classesMin");
    expect(validateForm({ ...ok(), classes: [] }, "create").classes).toBeUndefined();
  });
  it("refuses going back to draft on edit", () => {
    expect(validateForm({ ...ok(), status: "draft" }, "edit", project({ status: "active" })).name).toBe("pj.err.backToDraft");
  });
});

describe("request mapping", () => {
  it("create sends fractions, the schema's comparer and draft by default", () => {
    const b = toCreateBody({ ...emptyForm(), name: " Fence ", vendor: "", taskType: "classification", multi: true, reviewPct: "12.5", classes: [cls("a"), cls("b")] });
    expect(b).toMatchObject({ name: "Fence", schema_id: "classify", schema_version: 2, comparer: "tags_jaccard", spot_check_rate: 0.125, status: "draft", trial_size: 100 });
    expect(b).not.toHaveProperty("vendor");
    expect(b).not.toHaveProperty("multi_label");
  });
  it("patch is empty when nothing changed and carries expected_config_version otherwise", () => {
    const p = project();
    expect(toPatchBody(formFromProject(p), p)).toEqual({});
    const f = { ...formFromProject(p), name: "New", reviewPct: "20" };
    expect(toPatchBody(f, p)).toEqual({ name: "New", spot_check_rate: 0.2, expected_config_version: 3 });
  });
  it("patch never sends trial_size for a project that left draft", () => {
    const p = project({ status: "active" });
    expect(toPatchBody({ ...formFromProject(p), trialSize: "5" }, p)).toEqual({});
    const d = project();
    expect(toPatchBody({ ...formFromProject(d), trialSize: "5" }, d)).toMatchObject({ trial_size: 5 });
  });
  it("patch sends the whole class list when one is added, renamed or reordered", () => {
    const p = project();
    const f = formFromProject(p);
    f.classes.push(cls("calf"));
    expect((toPatchBody(f, p).classes as unknown[]).length).toBe(2);
  });
  it("lists removed classes", () => {
    const p = project();
    expect(removedClasses({ ...formFromProject(p), classes: [] }, p)).toEqual(["cow"]);
  });
});

describe("status rules", () => {
  it("a project never goes back to draft", () => {
    expect(allowedStatuses(null)).toEqual(["draft", "active"]);
    expect(allowedStatuses("draft")).toEqual(["draft", "active"]);
    expect(allowedStatuses("active")).toEqual(["active", "archived"]);
    expect(allowedStatuses("archived")).toEqual(["active", "archived"]);
  });
  it("spells out consequences", () => {
    expect(statusConsequence(null, "draft")).toBe("pj.status.draftNote");
    expect(statusConsequence("draft", "active")).toBe("pj.status.activateNote");
    expect(statusConsequence("active", "archived")).toBe("pj.status.archiveNote");
  });
});

describe("server errors", () => {
  it("names the class in CLASS_IN_USE", () => {
    const m = mapProjectError(new ApiError(409, "CLASS_IN_USE", "class 'cow' is used by labels of this project"));
    expect(m).toMatchObject({ key: "pj.err.classInUse", kind: "classInUse", vars: { cls: "cow" } });
  });
  it("recognises a stale edit, a 422 and a 503", () => {
    expect(mapProjectError(new ApiError(409, "INVALID_STATE", "project config_version is 4, not 3 (edited meanwhile)")).kind).toBe("stale");
    expect(mapProjectError(new ApiError(422, "INVALID_PAYLOAD", "bad")).kind).toBe("field");
    expect(mapProjectError(new ApiError(503, "UNAVAILABLE", "x")).key).toBe("pj.err.unavailable");
  });
});

describe("grouping and files", () => {
  it("groups by vendor then name, no vendor last", () => {
    const g = groupByVendor([{ vendor: null, name: "z" }, { vendor: "B", name: "b2" }, { vendor: "B", name: "b1" }, { vendor: "A", name: "a" }]);
    expect(g.map((x) => x.vendor)).toEqual(["A", "B", null]);
    expect(g[1].rows.map((r) => r.name)).toEqual(["b1", "b2"]);
  });
  it("checks image files", () => {
    expect(checkImageFile({ name: "a.png", type: "image/png", size: 10 })).toBeNull();
    expect(checkImageFile({ name: "a.gif", type: "image/gif", size: 10 })).toBe("pj.file.type");
    expect(checkImageFile({ name: "a.png", type: "image/png", size: 0 })).toBe("pj.file.empty");
    expect(checkImageFile({ name: "a.png", type: "image/png", size: 21 * 1024 * 1024 })).toBe("pj.file.big");
  });
});

describe("gold answers", () => {
  const classes = [{ id: "cow", label_en: "Cow", label_es: "Vaca", color: "#1f6feb" }];
  it("classification: one class for classify@1, tags for classify@2", () => {
    expect(buildGoldAnswer("classify", 1, classes, { picked: ["cow"], json: "" })).toEqual({ ok: true, answer: { cls: "cow" } });
    expect(buildGoldAnswer("classify", 1, classes, { picked: [], json: "" })).toMatchObject({ ok: false, key: "pj.gold.needClass" });
    expect(buildGoldAnswer("classify", 2, classes, { picked: ["cow", "cow"], json: "" })).toEqual({ ok: true, answer: { tags: ["cow"] } });
  });
  it("boxes: parses JSON, checks numbers and class ids", () => {
    const good = '[{"x":1,"y":2,"w":3,"h":4,"cls":"cow"}]';
    expect(buildGoldAnswer("bbox", 1, classes, { picked: [], json: good })).toMatchObject({ ok: true });
    expect(buildGoldAnswer("bbox", 1, classes, { picked: [], json: "[]" })).toEqual({ ok: true, answer: { boxes: [] } });
    expect(buildGoldAnswer("bbox", 1, classes, { picked: [], json: "{" })).toMatchObject({ key: "pj.gold.badJson" });
    expect(buildGoldAnswer("bbox", 1, classes, { picked: [], json: '[{"x":1,"y":2,"w":0,"h":4,"cls":"cow"}]' })).toMatchObject({ key: "pj.gold.badBox" });
    expect(buildGoldAnswer("bbox", 1, classes, { picked: [], json: '[{"x":1,"y":2,"w":3,"h":4,"cls":"pig"}]' })).toMatchObject({ key: "pj.gold.unknownClass", vars: { cls: "pig" } });
  });
});
