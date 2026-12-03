import { readFileSync } from "node:fs";
import path from "node:path";
import { beforeEach, describe, expect, it } from "vitest";
import { handleDemoApi } from "./demo/fakeApi";
import { FAIL_EXPORT_PROJECT, PROGRESS_SEED, buildProgress, labelsPerDay, resetProgress } from "./demo/fakeProgress";
import { barPct, columnBars, dayLabel, niceMax, orderVendors, rateText, stateRows, totalLabels, withClassesText, type ProgressReport, type VendorProgress } from "./progress";

const ex = JSON.parse(readFileSync(path.resolve(__dirname, "../../../../docs/contracts/progress-export-examples.json"), "utf8"));
const ADMIN = "00000000-0000-4000-8000-0000000000ad";
async function get(p: string) {
  const res = await handleDemoApi(new Request(`http://demo/api${p}`, { headers: { "X-Admin": "1", "X-Worker-Id": ADMIN } }), p.split("?")[0]);
  return { status: res.status, json: await res.json() };
}
const keys = (o: object) => Object.keys(o).sort();

describe("progress view model", () => {
  it("formats rates with one decimal and an em dash for null", () => {
    expect(rateText(0.9774)).toBe("97.7%");
    expect(rateText(1)).toBe("100.0%");
    expect(rateText(0)).toBe("0.0%");
    expect(rateText(null)).toBe("—");
    expect(rateText(undefined)).toBe("—");
  });
  it("puts vendors A-Z and the no-vendor group last", () => {
    const v = (vendor: string | null) => ({ vendor }) as VendorProgress;
    expect(orderVendors([v(null), v("Zed"), v("Alpha")]).map((x) => x.vendor)).toEqual(["Alpha", "Zed", null]);
  });
  it("lists task states in the contract's order and drops zeros unless asked for all", () => {
    expect(stateRows({ approved: 5, queued: 2, rejected: 0 }).map((r) => r.state)).toEqual(["queued", "approved"]);
    expect(stateRows({}, true)).toHaveLength(10);
    expect(stateRows({}, false)).toEqual([]);
  });
  it("picks a nice axis top", () => {
    expect([0, 1, 7, 12, 52, 99, 101, 430].map(niceMax)).toEqual([1, 1, 10, 20, 100, 100, 200, 500]);
  });
  it("scales column bars to the axis, keeps zeros at zero height and fits the box", () => {
    const days = [{ day: "2026-12-01", labels: 0 }, { day: "2026-12-02", labels: 50 }, { day: "2026-12-03", labels: 100 }];
    const { bars, top } = columnBars(days, 300, 100);
    expect(top).toBe(100);
    expect(bars.map((b) => b.h)).toEqual([0, 50, 100]);
    expect(bars.every((b) => b.y + b.h === 100 && b.x >= 0 && b.x + b.w <= 300)).toBe(true);
    expect(columnBars([], 300, 100)).toEqual({ bars: [], top: 1 });
    expect(columnBars([{ day: "2026-12-01", labels: 0 }], 300, 100).bars[0].h).toBe(0); // an all-zero chart does not divide by zero
  });
  it("keeps a small non-zero bar visible and a zero bar empty", () => {
    expect(barPct(0, 100)).toBe(0);
    expect(barPct(1, 1000)).toBe(2);
    expect(barPct(50, 100)).toBe(50);
    expect(barPct(5, 0)).toBe(0);
  });
  it("sums labels and spells out the classes people confuse", () => {
    expect(totalLabels([{ day: "a", labels: 3 }, { day: "b", labels: 4 }])).toBe(7);
    expect(withClassesText({ bull: 3, cow: 11 })).toBe("cow 11, bull 3");
    expect(withClassesText({})).toBe("");
  });
  it("labels a UTC day without shifting it by the viewer's time zone", () => {
    expect(dayLabel("2026-12-01", "en")).toBe("Dec 1");
    expect(dayLabel("nope", "en")).toBe("nope");
  });
});

describe("demo progress API (same shapes as the contract examples)", () => {
  beforeEach(() => resetProgress());

  it("serves the report keys of the contract at every level", async () => {
    const { status, json } = await get("/v1/admin/progress");
    expect(status).toBe(200);
    expect(keys(json)).toEqual(keys(ex.progress_report));
    const exVendor = ex.progress_report.vendors[0];
    const v = json.vendors.find((x: VendorProgress) => x.vendor !== null);
    expect(keys(v)).toEqual(keys(exVendor));
    expect(keys(v.projects[0])).toEqual(keys(exVendor.projects[0]));
    expect(keys(v.projects[0].tasks)).toEqual(keys(exVendor.projects[0].tasks));
    expect(keys(v.projects[0].labels_per_day[0])).toEqual(keys(exVendor.projects[0].labels_per_day[0]));
    const withDis = json.vendors.flatMap((x: VendorProgress) => x.projects).find((p: { top_disagreements: unknown[] }) => p.top_disagreements.length);
    expect(keys(withDis.top_disagreements[0])).toEqual(keys(exVendor.projects[0].top_disagreements[0]));
  });

  it("has two vendors plus a no-vendor group, three or more projects, and a null rate", async () => {
    const r: ProgressReport = (await get("/v1/admin/progress")).json;
    expect(r.vendors.filter((v) => v.vendor !== null).length).toBeGreaterThanOrEqual(2);
    expect(r.vendors.some((v) => v.vendor === null)).toBe(true);
    expect(r.vendors.flatMap((v) => v.projects).length).toBeGreaterThanOrEqual(3);
    expect(r.vendors.find((v) => v.vendor === null)!.approval_rate).toBeNull();
    for (const v of r.vendors) {
      expect(v.tasks_total).toBe(Object.values(v.tasks).reduce((a, n) => a + n, 0));
      expect(v.projects.reduce((a, p) => a + p.assets, 0)).toBe(v.assets);
    }
  });

  it("zero-fills labels_per_day for `days`, oldest first, in UTC, and sums vendor days from projects", async () => {
    for (const days of [7, 14, 30]) {
      const r: ProgressReport = (await get(`/v1/admin/progress?days=${days}`)).json;
      expect(r.window_days).toBe(days);
      const v = r.vendors[0];
      expect(v.labels_per_day).toHaveLength(days);
      const ds = v.labels_per_day.map((d) => d.day);
      expect([...ds].sort()).toEqual(ds);
      expect(ds[ds.length - 1]).toBe(new Date().toISOString().slice(0, 10));
      expect(v.labels_per_day.some((d) => d.labels === 0)).toBe(true);
      expect(v.labels_per_day[3].labels).toBe(v.projects.reduce((a, p) => a + p.labels_per_day[3].labels, 0));
    }
    expect(labelsPerDay(10, 3, Date.UTC(2026, 11, 5, 12)).map((d) => d.day)).toEqual(["2026-12-03", "2026-12-04", "2026-12-05"]);
    expect(labelsPerDay(10, 1, Date.UTC(2026, 11, 5, 12))[0].labels).toBe(0); // a Saturday
  });

  it("says cached: true on a second call within 30 s, and not for another window", async () => {
    expect((await get("/v1/admin/progress?days=14")).json.cached).toBe(false);
    expect((await get("/v1/admin/progress?days=14")).json.cached).toBe(true);
    expect((await get("/v1/admin/progress?days=7")).json.cached).toBe(false);
    const t0 = Date.now();
    expect(buildProgress(14, null, t0 + 31_000).cached).toBe(false);
  });

  it("narrows to one project and refuses a bad window", async () => {
    const r: ProgressReport = (await get(`/v1/admin/progress?project_id=${FAIL_EXPORT_PROJECT}`)).json;
    expect(r.vendors).toHaveLength(1);
    expect(r.vendors[0].projects.map((p) => p.project_id)).toEqual([FAIL_EXPORT_PROJECT]);
    expect((await get("/v1/admin/progress?days=0")).status).toBe(422);
    expect((await get("/v1/admin/progress?days=91")).status).toBe(422);
    expect((await get("/v1/admin/progress?project_id=nope")).status).toBe(422);
  });

  it("computes approval as approved over decided and leaves it null when nothing is decided", () => {
    const p = PROGRESS_SEED[0];
    const r = buildProgress(14, p.project_id, 0).vendors[0].projects[0];
    expect(r.approval_rate).toBe(Math.round((412 / 421) * 10000) / 10000);
    expect(buildProgress(14, FAIL_EXPORT_PROJECT, 0).vendors[0].projects[0].approval_rate).toBeNull();
  });
});
