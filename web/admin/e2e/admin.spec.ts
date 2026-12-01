import { expect, test } from "@playwright/test";

// Python fake in proxy mode; in demo mode (E2E_DEMO=1) the dev routes live on the app itself under /api.
const FAKE = process.env.E2E_DEMO === "1" ? "http://127.0.0.1:16822/api" : "http://127.0.0.1:16814";

test.beforeEach(async ({ request }) => {
  await request.post(`${FAKE}/__dev/reset`);
});

test("opens the queue, resolves a dispute, and it leaves the queue", async ({ page }) => {
  await page.goto("/disputes");
  await expect(page.getByRole("heading", { name: "Dispute queue" })).toBeVisible();

  const table = page.getByRole("table", { name: "Dispute queue" });
  const rows = table.locator("tbody tr");
  await expect(rows).toHaveCount(14);
  await expect(page.getByRole("button", { name: /^All\s*14$/ })).toBeVisible();
  await expect(page.getByRole("button", { name: /Review rejected\s*4/ })).toBeVisible();

  // oldest first by default
  const firstRef = (await rows.first().getByRole("link").first().textContent())!;
  await rows.first().getByRole("link").first().click();

  await expect(page.getByRole("heading", { name: "Dispute", exact: true })).toBeVisible();
  await expect(page.getByText("Not available in API v0").first()).toBeVisible();
  await page.getByLabel(/Note/).fill("Labels match the guideline.");
  await page.getByRole("button", { name: "Approve work" }).click();
  await page.getByRole("button", { name: /Confirm Approve work/ }).click();
  await expect(page.getByTestId("resolved")).toContainText("task is now approved");

  await page.getByRole("link", { name: "Back to the queue" }).first().click();
  await expect(rows).toHaveCount(13);
  await expect(table.getByRole("link", { name: firstRef })).toHaveCount(0);
});

test("503 then success reuses one Idempotency-Key", async ({ page, request }) => {
  const keys: string[] = [];
  const statuses: number[] = [];
  page.on("response", (r) => {
    if (r.url().includes("/resolve")) {
      keys.push(r.request().headers()["idempotency-key"]);
      statuses.push(r.status());
    }
  });
  await request.post(`${FAKE}/__dev/fail_next`, { data: { n: 2 } });
  await page.goto("/disputes");
  await page.locator("tbody tr").first().getByRole("link").first().click();
  await page.getByRole("button", { name: "Reject work" }).click();
  await page.getByRole("button", { name: /Confirm Reject work/ }).click();
  await expect(page.getByTestId("resolved")).toContainText("task is now rejected", { timeout: 15_000 });
  expect(statuses).toEqual([503, 503, 200]);
  expect(new Set(keys).size).toBe(1);
  expect(keys[0].length).toBeGreaterThan(0);
});

test("workers page highlights probation/flagged/cut_off and filters", async ({ page }) => {
  await page.goto("/workers");
  await expect(page.getByText("Not available in API v0").first()).toBeVisible();
  const table = page.getByRole("table", { name: "Workers" });
  await expect(table.locator("tr.row-probation")).toHaveCount(1);
  await expect(table.locator("tr.row-flagged")).toHaveCount(1);
  await expect(table.locator("tr.row-cut_off")).toHaveCount(1);
  await page.getByRole("button", { name: /^Cut off\s*1/ }).click();
  await expect(table.locator("tbody tr")).toHaveCount(1);
  // keyboard-sortable header
  await page.getByRole("button", { name: /^All/ }).click();
  const th = page.getByRole("columnheader", { name: /Checks failed/ });
  await th.getByRole("button").focus();
  await page.keyboard.press("Enter");
  await expect(th).toHaveAttribute("aria-sort", "ascending");
  await page.keyboard.press("Enter");
  await expect(th).toHaveAttribute("aria-sort", "descending");
});

test("routing page and Spanish toggle", async ({ page }) => {
  await page.goto("/routing");
  await expect(page.getByRole("row", { name: /^shard-0 active/ })).toBeVisible();
  await expect(page.getByText("shard-3").first()).toBeVisible();
  await page.getByRole("button", { name: "ES", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Enrutamiento y shards" })).toBeVisible();
  await expect(page.locator("html")).toHaveAttribute("lang", "es");
});
