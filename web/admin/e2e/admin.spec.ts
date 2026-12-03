import { expect, test } from "@playwright/test";

// Python fake in proxy mode; in demo mode (E2E_DEMO=1) the dev routes live on the app itself under /api.
const FAKE = process.env.E2E_DEMO === "1" ? "http://127.0.0.1:16822/api" : "http://127.0.0.1:16814";

test.beforeEach(async ({ request }) => {
  await request.post(`${FAKE}/__dev/reset`);
});

// The dispute list, the detail page and Rapid Resolve run on the demo API's seeded cards (28 open disputes, 22 cards).
const DEMO = process.env.E2E_DEMO === "1";

test("opens the queue, decides a card from the detail page, and it leaves the queue", async ({ page }) => {
  test.skip(!DEMO, "demo API seed");
  await page.goto("/disputes");
  await expect(page.getByRole("heading", { name: "Dispute queue" })).toBeVisible();

  const table = page.getByRole("table", { name: "Dispute queue" });
  const rows = table.locator("tbody tr");
  await expect(rows).toHaveCount(25); // first page of 28
  await expect(page.getByRole("button", { name: /^All\s*28$/ })).toBeVisible();
  await expect(page.getByRole("button", { name: /Review rejected\s*8/ })).toBeVisible();
  await expect(page.getByTestId("pager")).toContainText("Page 1");

  // oldest first by default
  const firstRef = (await rows.first().getByRole("link").first().textContent())!;
  await rows.first().getByRole("link").first().click();

  await expect(page.getByRole("heading", { name: "Dispute", exact: true })).toBeVisible();
  await expect(page.getByTestId("detail-stage")).toBeVisible();
  await expect(page.getByTestId("agreement")).toContainText("/");
  await expect(page.getByTestId("legend")).toContainText("Label A");
  await page.getByLabel(/Note/).fill("A's boxes are tighter.");
  await page.getByTestId("detail-a_right").click();
  await page.getByTestId("confirm").click();
  // a pair is one card: both disputes are decided together
  await expect(page.getByTestId("resolved")).toContainText("approved + rejected");

  await page.getByRole("link", { name: "Back to the queue" }).first().click();
  await expect(page.getByRole("button", { name: /^All\s*26$/ })).toBeVisible();
  await expect(table.getByRole("link", { name: firstRef })).toHaveCount(0);
});

test("503 then success reuses one Idempotency-Key (detail page)", async ({ page, request }) => {
  test.skip(!DEMO, "demo API seed");
  const keys: string[] = [];
  const statuses: number[] = [];
  page.on("response", (r) => {
    if (/\/decisions\/c[0-9a-f]+\/resolve$/.test(r.url())) {
      keys.push(r.request().headers()["idempotency-key"]);
      statuses.push(r.status());
    }
  });
  await request.post(`${FAKE}/__dev/fail_next`, { data: { n: 2 } });
  await page.goto("/disputes?kind=gold_failed");
  await page.locator("tbody tr").first().getByRole("link").first().click();
  await page.getByTestId("detail-fail_stands").click();
  await page.getByTestId("confirm").click();
  await expect(page.getByTestId("resolved")).toContainText("rejected", { timeout: 15_000 });
  expect(statuses).toEqual([503, 503, 200]);
  expect(new Set(keys).size).toBe(1);
  expect(keys[0].length).toBeGreaterThan(0);
});

test("disputes: kind filter from the overview tile, Resolved tab with paging, J/K between disputes", async ({ page }) => {
  test.skip(!DEMO, "demo API seed");
  await page.goto("/");
  await page.getByTestId("tile-gold_failed").click();
  await expect(page).toHaveURL(/\/disputes\?kind=gold_failed/);
  await expect(page.getByRole("table", { name: "Dispute queue" }).locator("tbody tr")).toHaveCount(4);
  await expect(page.getByRole("button", { name: /Gold failed\s*4/ })).toHaveAttribute("aria-pressed", "true");

  await page.getByTestId("tab-resolved").click();
  const done = page.getByRole("table", { name: "Resolved" });
  await expect(done.locator("tbody tr").first()).toBeVisible();
  await page.getByTestId("tab-open").click();

  await page.locator("tbody tr").first().getByRole("link").first().click();
  await expect(page).toHaveURL(/\/disputes\/d[0-9a-f]+$/);
  await expect(page.getByTestId("next")).toBeEnabled();
  const here = page.url();
  await page.getByTestId("next").click();
  await expect(page).not.toHaveURL(here);
  await page.keyboard.press("j");
  await expect(page).toHaveURL(here);
});

test("overview shows the Rapid Resolve queue size and admin agreement", async ({ page }) => {
  test.skip(!DEMO, "demo API seed");
  await page.goto("/");
  await expect(page.getByTestId("tile-queue")).toContainText("22");
  await expect(page.getByTestId("tile-agreement")).toContainText("93%");
});

test("routing page and Spanish toggle", async ({ page }) => {
  await page.goto("/routing");
  await expect(page.getByRole("row", { name: /^shard-0 active/ })).toBeVisible();
  await expect(page.getByText("shard-3").first()).toBeVisible();
  await page.getByRole("button", { name: "ES", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Enrutamiento y shards" })).toBeVisible();
  await expect(page.locator("html")).toHaveAttribute("lang", "es");
});
