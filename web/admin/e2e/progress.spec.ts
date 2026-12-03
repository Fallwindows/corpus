import { expect, test, type Page } from "@playwright/test";

// Demo mode only: the Progress page and exports run on the in-memory fake (src/lib/demo/fakeProgress.ts, fakeExports.ts).
const API = "http://127.0.0.1:16822/api";
const ADMIN = "00000000-0000-4000-8000-0000000000ad";
const H = { "X-Admin": "1", "X-Worker-Id": ADMIN };
const PASTURE = "00000000-0000-4000-8000-000000000001";
const ARCHIVE = "00000000-0000-4000-8000-000000000004"; // its exports always fail
test.skip(process.env.E2E_DEMO !== "1", "demo API");
test.beforeEach(async ({ request }) => { await request.post(`${API}/__dev/reset`); });

const card = (p: Page, id: string) => p.locator(`[data-testid="project-card"][data-project="${id}"]`);
async function open(p: Page) {
  await p.goto("/progress");
  await expect(p.getByTestId("vendor-section").first()).toBeVisible();
}

test("shows each vendor first, then its projects, with totals and honest empty rates", async ({ page }) => {
  await open(page);
  const vendors = page.getByTestId("vendor-section");
  await expect(vendors).toHaveCount(3);
  await expect(vendors.nth(0).getByRole("heading", { level: 2 })).toHaveText("Demo vendor");
  await expect(vendors.nth(1).getByRole("heading", { level: 2 })).toHaveText("Hillside team");
  await expect(vendors.nth(2).getByRole("heading", { level: 2 })).toHaveText("No vendor"); // no vendor goes last
  await expect(vendors.nth(0).getByTestId("project-card")).toHaveCount(2);
  await expect(page.getByTestId("project-card")).toHaveCount(4);

  const pasture = card(page, PASTURE);
  await expect(pasture.getByRole("heading", { level: 3 })).toContainText("Pasture counts");
  await expect(pasture.getByTestId(`project-${PASTURE}-approval`)).toContainText("97.9%");
  await expect(pasture.getByTestId(`project-${PASTURE}-agreement`)).toContainText("86.0%");
  await expect(pasture.getByTestId(`project-${PASTURE}-agreement`)).toContainText("96 pairs compared");
  // the disagreements, with the classes they are mixed up with
  await expect(pasture.getByTestId(`project-${PASTURE}-dis`)).toContainText("mixed up with cow 13");

  // nothing decided yet: an em dash AND the words (never only a dash)
  const archive = card(page, ARCHIVE);
  await expect(archive.getByTestId(`project-${ARCHIVE}-approval`)).toContainText("—");
  await expect(archive.getByTestId(`project-${ARCHIVE}-approval`)).toContainText("No decided tasks yet");
  await expect(archive.getByTestId(`project-${ARCHIVE}-agreement`)).toContainText("No pairs compared yet");
  await expect(vendors.nth(2).getByTestId("vendor-2-approval")).toContainText("No decided tasks yet");
});

test("every chart has a summary and a table with the same numbers", async ({ page }) => {
  await open(page);
  const pasture = card(page, PASTURE);
  const states = pasture.getByTestId(`project-${PASTURE}-states`);
  await expect(states.getByRole("img")).toHaveAttribute("aria-label", /Tasks by state: .*Approved 412/);
  await expect(states.getByRole("table")).toHaveCount(0);
  await states.getByTestId(`project-${PASTURE}-states-toggle`).click();
  const table = states.getByRole("table", { name: "Tasks by state" });
  await expect(table.locator("tbody tr")).toHaveCount(10); // all ten states, zeros included
  await expect(table.locator("tbody tr", { hasText: "Approved" })).toContainText("412");
  await states.getByTestId(`project-${PASTURE}-states-toggle`).click();
  await expect(states.getByRole("table")).toHaveCount(0);

  const days = pasture.getByTestId(`project-${PASTURE}-days`);
  await expect(days.getByRole("img")).toHaveAttribute("aria-label", /Labels per day over 14 days: \d+ in total/);
  await days.getByTestId(`project-${PASTURE}-days-toggle`).click();
  await expect(days.getByRole("table").locator("tbody tr")).toHaveCount(14);

  const dis = pasture.getByTestId(`project-${PASTURE}-dis`);
  await dis.getByTestId(`project-${PASTURE}-dis-toggle`).click();
  await expect(dis.getByRole("table").locator("tbody tr")).toHaveCount(2);
  await expect(dis.getByRole("table")).toContainText("calf");
});

test("the days selector (7 / 14 / 30) re-reads the report; Refresh shows the cached time", async ({ page }) => {
  await open(page);
  const pasture = card(page, PASTURE);
  const rows = async () => {
    const days = pasture.getByTestId(`project-${PASTURE}-days`);
    if (!(await days.getByRole("table").count())) await days.getByTestId(`project-${PASTURE}-days-toggle`).click();
    return days.getByRole("table").locator("tbody tr");
  };
  await expect(await rows()).toHaveCount(14);
  const req = page.waitForRequest((r) => r.url().includes("/v1/admin/progress?days=30"));
  await page.getByTestId("days").selectOption("30");
  await req;
  await expect(await rows()).toHaveCount(30);
  await page.getByTestId("days").selectOption("7");
  await expect(await rows()).toHaveCount(7);
  await expect(page.getByTestId("cached")).toHaveCount(0); // first reads of a window are fresh
  await page.getByTestId("refresh").click(); // the second read inside 30 s comes from the server's cache
  await expect(page.getByTestId("cached")).toContainText("Updated");
});

test("an error offers Retry, and the page recovers", async ({ page, request }) => {
  await request.post(`${API}/__dev/fail_next`, { data: { n: 1 } });
  await page.goto("/progress");
  const alert = page.locator(".callout.err");
  await expect(alert).toContainText("503");
  await alert.getByRole("button", { name: "Retry" }).click();
  await expect(page.getByTestId("vendor-section").first()).toBeVisible();
  await expect(page.locator(".callout.err")).toHaveCount(0);
});

test("export: start, running with a progress bar, done with a download link, and a new link on request", async ({ page }) => {
  test.setTimeout(45_000);
  const keys: string[] = [];
  page.on("request", (r) => { if (r.method() === "POST" && r.url().endsWith("/v1/admin/exports")) keys.push(r.headers()["idempotency-key"]); });
  await open(page);
  const panel = card(page, PASTURE).getByTestId(`export-${PASTURE}`);
  await expect(panel).toContainText("no worker ids"); // the helper text
  await expect(panel.getByTestId("export-recent")).toContainText("rows"); // the seeded finished export is listed
  await panel.getByTestId("export-start").click();
  await expect(panel.getByTestId("export-status")).toContainText("Waiting to start");
  await expect(panel.getByTestId("export-start")).toBeDisabled();
  await expect(panel.getByTestId("export-status")).toContainText("Running", { timeout: 8000 });
  await expect(panel.getByTestId("export-bar")).toHaveAttribute("aria-valuenow", /\d+/);
  await expect(panel.getByTestId("export-numbers")).toContainText("buckets");
  await expect(panel.getByTestId("export-link")).toBeVisible({ timeout: 15_000 });
  await expect(panel.getByTestId("export-status")).toContainText("Done");
  const link = panel.getByTestId("export-link");
  await expect(link).toHaveAttribute("href", /^data:application\/x-ndjson/);
  await expect(link).toHaveAttribute("download", "corpus-export-00000000-v1.jsonl");
  await expect(panel.getByTestId("export-file")).toContainText("corpus-export-00000000-v1.jsonl: 60 rows");
  await expect(panel.getByTestId("export-done")).toContainText("15 minutes");
  await panel.getByTestId("export-newlink").click();
  await expect(link).toBeVisible();
  // the file itself: JSON lines, export_version 1, no worker ids
  const href = (await link.getAttribute("href"))!;
  const text = decodeURIComponent(href.slice(href.indexOf(",") + 1));
  expect(text.trimEnd().split("\n").every((l) => JSON.parse(l).export_version === 1)).toBe(true);
  expect(text).not.toMatch(/worker/i);
  expect(keys).toHaveLength(1);
  // "Start a new export" makes a new key
  await panel.getByTestId("export-again").click();
  await expect(panel.getByTestId("export-status")).toContainText("Waiting to start");
  expect(keys).toHaveLength(2);
  expect(keys[1]).not.toBe(keys[0]);
});

test("a failed start is retried with the same Idempotency-Key", async ({ page }) => {
  const keys: string[] = [];
  let first = true;
  await page.route("**/api/v1/admin/exports", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    keys.push(route.request().headers()["idempotency-key"]);
    if (first) { first = false; return route.fulfill({ status: 503, headers: { "retry-after": "1", "content-type": "application/json" }, body: JSON.stringify({ error: { code: "UNAVAILABLE", message: "down" } }) }); }
    return route.continue();
  });
  await open(page);
  const panel = card(page, PASTURE).getByTestId(`export-${PASTURE}`);
  await panel.getByTestId("export-start").click();
  await expect(panel.getByTestId("export-error")).toContainText("nothing starts twice");
  await panel.getByTestId("export-start").click(); // "Try again"
  await expect(panel.getByTestId("export-status")).toContainText("Waiting to start");
  expect(keys).toHaveLength(2);
  expect(keys[1]).toBe(keys[0]);
});

test("another export already running: the message is shown and the panel attaches to it (409)", async ({ page, request }) => {
  await open(page);
  const panel = card(page, PASTURE).getByTestId(`export-${PASTURE}`);
  await expect(panel.getByTestId("export-recent-row").first()).toBeVisible(); // the panel has loaded: it sees no active job
  const made = await request.post(`${API}/v1/admin/exports`, { headers: { ...H, "Idempotency-Key": "other-admin-click" }, data: { project_id: PASTURE } });
  expect(made.status()).toBe(200);
  await panel.getByTestId("export-start").click();
  await expect(panel.getByTestId("export-notice")).toContainText("already running");
  await expect(panel.getByTestId("export-status")).toBeVisible();
  await expect(panel.getByTestId("export-start")).toBeDisabled();
});

test("a page reload attaches to the export that is still running", async ({ page, request }) => {
  await request.post(`${API}/v1/admin/exports`, { headers: { ...H, "Idempotency-Key": "reload" }, data: { project_id: PASTURE } });
  await open(page);
  const panel = card(page, PASTURE).getByTestId(`export-${PASTURE}`);
  await expect(panel.getByTestId("export-job")).toBeVisible();
  await expect(panel.getByTestId("export-link")).toBeVisible({ timeout: 15_000 });
});

test("a failed export shows the error and a button to start a new one", async ({ page }) => {
  test.setTimeout(30_000);
  await open(page);
  const panel = card(page, ARCHIVE).getByTestId(`export-${ARCHIVE}`);
  await panel.getByTestId("export-start").click();
  await expect(panel.getByTestId("export-failed")).toContainText("interrupted: the export process stopped", { timeout: 12_000 });
  await expect(panel.getByTestId("export-status")).toContainText("Failed"); // text, not colour
  await expect(panel.getByTestId("export-link")).toHaveCount(0);
  await panel.getByRole("button", { name: "Start a new export" }).click();
  await expect(panel.getByTestId("export-status")).toContainText("Waiting to start");
});

test("Spanish copy", async ({ page }) => {
  await open(page);
  await page.getByRole("button", { name: "ES", exact: true }).click();
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Progreso");
  await expect(page.getByTestId("vendor-section").nth(2).getByRole("heading", { level: 2 })).toHaveText("Sin proveedor");
  await expect(card(page, ARCHIVE).getByTestId(`project-${ARCHIVE}-approval`)).toContainText("Aún no hay tareas decididas");
  await expect(card(page, PASTURE).getByTestId(`export-${PASTURE}`)).toContainText("no incluye IDs de trabajadores");
  await expect(page.getByRole("link", { name: "Progreso" })).toBeVisible(); // in the navigation
});

test("at 400 px wide nothing scrolls sideways, even with every table open", async ({ page }) => {
  await page.setViewportSize({ width: 400, height: 800 });
  await open(page);
  for (const t of await page.locator('[data-testid$="-toggle"]').all()) await t.click();
  await expect(page.getByRole("table").first()).toBeVisible();
  const over = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  expect(over).toBeLessThanOrEqual(0);
  // tables became cards: header row hidden, labels printed beside values
  const th = page.getByRole("table").first().locator("thead");
  await expect(th).not.toBeInViewport();
  await expect(page.getByTestId("export-start").first()).toBeVisible();
});
