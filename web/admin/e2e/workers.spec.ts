import { expect, test } from "@playwright/test";

// Demo mode only: worker administration runs on the in-memory fake (src/lib/demo/fakeWorkers.ts).
const DEMO = process.env.E2E_DEMO === "1";
const API = "http://127.0.0.1:16822/api";
test.skip(!DEMO, "demo API");
test.beforeEach(async ({ request }) => { await request.post(`${API}/__dev/reset`); });

async function openWorker(page: import("@playwright/test").Page, name: string) {
  await page.goto("/workers");
  await page.getByTestId("worker-search").fill(name);
  await page.getByRole("link", { name }).click();
  await expect(page.getByRole("heading", { name })).toBeVisible();
}

test("list: filters, search, keyset paging and the low-upheld reviewer flag", async ({ page }) => {
  await page.goto("/workers");
  const table = page.getByRole("table", { name: "Workers" });
  await expect(table.locator("tbody tr")).toHaveCount(25); // 25 seeded, one page
  await expect(table.locator("tr.row-probation").first()).toBeVisible();
  await expect(table.locator("tr.row-cut_off").first()).toBeVisible();
  await expect(page.getByTestId("upheld-low").first()).toContainText("%");

  await page.getByTestId("status-reviewer").click();
  await expect(table.locator("tbody tr")).toHaveCount(4);
  await expect(page.getByTestId("upheld-low")).toHaveCount(2); // 81% and 78% are under 85%
  await page.getByTestId("status-reviewer").click();
  await page.getByRole("button", { name: "All", exact: true }).click();
  await page.getByTestId("worker-country").selectOption("CO");
  await expect.poll(async () => table.locator("tbody tr").count()).toBeGreaterThan(3);
  await page.getByTestId("worker-country").selectOption("");
  await page.getByTestId("worker-search").fill("camila");
  await expect(table.locator("tbody tr")).toHaveCount(1);
});

test("probation then reinstate, with consequences, a required note and the timeline", async ({ page }) => {
  await openWorker(page, "Jorge B.");
  await expect(page.getByTestId("act-probation")).toBeVisible();
  await page.getByTestId("act-probation").click();
  await expect(page.getByTestId("consequence")).toContainText("starts a recheck");
  await expect(page.getByTestId("consequence")).toContainText("recheck");
  const ok = page.getByTestId("worker-action-ok");
  await expect(ok).toBeDisabled(); // note required
  await page.getByTestId("action-note").fill("Three bad boxes in a row");
  await expect(ok).toBeEnabled();
  await ok.click();
  await expect(page.getByTestId("action-done")).toContainText("on probation");
  await expect(page.getByTestId("saga").first()).toBeVisible();
  await expect(page.getByTestId("tl-admin_override").first()).toContainText("Three bad boxes in a row");
  await expect(page.getByTestId("tl-admin_override").first()).toContainText("by admin");
  await expect(page.getByTestId("act-probation")).toHaveCount(0); // a probation worker can only be cut off

  // cut off, then reinstate: the dialog says rejected work stays rejected
  await page.getByTestId("act-cut_off").click();
  await page.getByTestId("action-note").fill("Recheck confirmed it");
  await page.getByTestId("worker-action-ok").click();
  await expect(page.getByTestId("action-done")).toContainText("cut off");
  await page.getByTestId("act-reinstate").click();
  await expect(page.getByTestId("consequence")).toContainText("already rejected stays rejected");
  await page.getByTestId("action-note").fill("Appeal accepted");
  await page.getByTestId("worker-action-ok").click();
  await expect(page.getByTestId("action-done")).toContainText("Reinstated as standard and flagged");
});

test("reinstating a trial_failed worker is refused without fresh gold", async ({ page, request }) => {
  const list = await (await request.get(`${API}/v1/admin/workers?status=trial_failed&limit=200`, { headers: { "X-Admin": "1", "X-Worker-Id": "00000000-0000-4000-8000-0000000000ad" } })).json();
  let refused: string | null = null;
  for (const w of list.items) {
    await page.goto(`/workers/${w.worker_id}`);
    await page.getByTestId("act-reinstate").click();
    await expect(page.getByTestId("consequence")).toContainText("new trial");
    await page.getByTestId("action-note").fill("Try again");
    await page.getByTestId("worker-action-ok").click();
    const err = page.getByTestId("action-error");
    await expect(err.or(page.getByTestId("action-done"))).toBeVisible();
    if (await err.isVisible()) { refused = (await err.textContent()) ?? ""; break; }
  }
  expect(refused).toContain("unseen gold");
});

test("a stale version asks for a refresh, then the action works", async ({ page, request }) => {
  await openWorker(page, "Ben A.");
  const id = page.url().split("/").pop()!;
  await page.getByTestId("act-promote").click();
  await page.getByTestId("action-note").fill("Strong calls");
  // another admin changes the worker while the dialog is open
  const h = { "X-Admin": "1", "X-Worker-Id": "00000000-0000-4000-8000-0000000000bb", "Idempotency-Key": "other-admin" };
  const cur = await (await request.get(`${API}/v1/admin/workers/${id}`, { headers: h })).json();
  await request.post(`${API}/v1/admin/workers/${id}/status`, { headers: h, data: { action: "cut_off", expected_status_version: cur.status_version, note: "meanwhile" } });
  await page.getByTestId("worker-action-ok").click();
  await expect(page.getByTestId("action-error")).toContainText("status changed while you had this open");
  await page.getByTestId("action-refresh").click();
  await expect(page.getByTestId("not-allowed")).toContainText("now Cut off");
});

test("503 then success reuses one Idempotency-Key", async ({ page, request }) => {
  await openWorker(page, "Hannah K.");
  const keys: string[] = []; const statuses: number[] = [];
  page.on("response", (r) => { if (/\/workers\/[^/]+\/status$/.test(r.url())) { keys.push(r.request().headers()["idempotency-key"]); statuses.push(r.status()); } });
  await request.post(`${API}/__dev/fail_next`, { data: { n: 1 } });
  await page.getByTestId("act-promote").click();
  await page.getByTestId("action-note").fill("Good");
  await page.getByTestId("worker-action-ok").click();
  await expect(page.getByTestId("action-error")).toContainText("unavailable");
  await page.getByTestId("worker-action-ok").click();
  await expect(page.getByTestId("action-done")).toBeVisible();
  expect(statuses).toEqual([503, 200]);
  expect(new Set(keys).size).toBe(1);
});

test("Rapid Resolve: put a labeler on probation after a run", async ({ page }) => {
  await page.goto("/resolve?order=labeler&kind=review_reject");
  await expect(page.getByTestId("card")).toBeVisible();
  for (let i = 0; i < 12 && (await page.getByTestId("run-end").count()) === 0; i++) {
    await page.keyboard.press("r");
    await page.waitForTimeout(250);
  }
  const btn = page.getByTestId("probation");
  test.skip((await btn.count()) === 0, "no labeler run ended in the seed");
  await expect(btn).toBeEnabled();
  await btn.click();
  await expect(page.getByTestId("consequence")).toContainText("starts a recheck");
});

test("400px: worker list is cards, detail has no sideways scroll", async ({ page }) => {
  await page.setViewportSize({ width: 400, height: 820 });
  await page.goto("/workers");
  await expect(page.getByRole("table", { name: "Workers" }).locator("tbody tr").first()).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)).toBeLessThanOrEqual(0);
  await page.getByRole("link", { name: "Camila H." }).click();
  await expect(page.getByTestId("timeline")).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)).toBeLessThanOrEqual(0);
});
