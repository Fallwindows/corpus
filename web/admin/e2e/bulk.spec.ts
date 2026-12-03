import { expect, test, type Page } from "@playwright/test";

// Demo mode only: bulk resolve counts with a dry run (POST /decisions/bulk with dry_run: true) on the in-memory fake.
const API = "http://127.0.0.1:16822/api";
const ADMIN = "00000000-0000-4000-8000-0000000000ad";
const H = { "X-Admin": "1", "X-Worker-Id": ADMIN };
test.skip(process.env.E2E_DEMO !== "1", "demo API");
test.beforeEach(async ({ request }) => { await request.post(`${API}/__dev/reset`); });

async function openBulk(p: Page, kind: string, query = "") {
  await p.goto(`/resolve?kind=${kind}${query}`);
  await expect(p.getByTestId("card")).toBeVisible();
  await p.getByTestId("bulk-open").click();
  await p.getByTestId("bulk-kind").selectOption(kind);
}
const queue = async (request: import("@playwright/test").APIRequestContext, kind: string) =>
  (await (await request.get(`${API}/v1/admin/decisions?kind=${kind}&limit=1`, { headers: H })).json()).queue_size as number;

test("the dry run gives the count and the first pictures, and changes nothing", async ({ page, request }) => {
  await openBulk(page, "recheck_fail");
  const sent: { dry: boolean | undefined; key: string | undefined; filter: Record<string, string> }[] = [];
  page.on("request", (r) => {
    if (r.method() === "POST" && r.url().endsWith("/decisions/bulk")) { const b = r.postDataJSON(); sent.push({ dry: b.dry_run, key: r.headers()["idempotency-key"], filter: b.filter }); }
  });
  await page.getByTestId("bulk-preview").click();
  await expect(page.getByTestId("bulk-count")).toContainText("4 cards match");
  await expect(page.locator(".rr-thumbs img")).toHaveCount(4);
  expect(sent).toEqual([{ dry: true, key: undefined, filter: { kind: "recheck_fail" } }]); // a dry run needs no key
  expect(await queue(request, "recheck_fail")).toBe(4);
  await expect(page.getByTestId("bulk-run")).toBeDisabled();
});

test("a class pair is counted exactly by the server, not by the queue", async ({ page, request }) => {
  await openBulk(page, "disagreement");
  await page.getByTestId("bulk-choice").selectOption("both_fine");
  const exact = await (await request.post(`${API}/v1/admin/decisions/bulk`, { headers: H, data: { filter: { kind: "disagreement", class_pair: "calf:cow" }, choice: "both_fine", dry_run: true } })).json();
  const all = await (await request.post(`${API}/v1/admin/decisions/bulk`, { headers: H, data: { filter: { kind: "disagreement" }, choice: "both_fine", dry_run: true } })).json();
  expect(exact.count).toBeGreaterThan(0);
  expect(exact.count).toBeLessThan(all.count);
  await page.getByTestId("bulk-classpair").fill("calf:cow");
  await page.getByTestId("bulk-preview").click();
  await expect(page.getByTestId("bulk-count")).toContainText(`${exact.count} card${exact.count === 1 ? "" : "s"} match`);
  await expect(page.locator(".rr-thumbs img")).toHaveCount(Math.min(6, exact.count));
  await page.getByTestId("bulk-classpair").fill("calf");
  await expect(page.getByTestId("bulk-preview")).toBeDisabled(); // not a pair
});

test("more than 200 matches: told to narrow the filter, and cannot confirm", async ({ page, request }) => {
  await request.post(`${API}/__dev/flood`, { data: { n: 210, kind: "review_reject" } });
  await openBulk(page, "review_reject");
  await page.getByTestId("bulk-preview").click();
  await expect(page.getByTestId("bulk-count")).toContainText("More than 200 match: narrow the filter.");
  await expect(page.locator(".rr-thumbs img")).toHaveCount(6);
  await expect(page.getByTestId("bulk-note")).toHaveCount(0);
  await expect(page.getByTestId("bulk-run")).toHaveCount(0);
});

test("the count typed back must match; a note is required", async ({ page }) => {
  await openBulk(page, "recheck_fail");
  await page.getByTestId("bulk-preview").click();
  await expect(page.getByTestId("bulk-count")).toContainText("4 cards match");
  const run = page.getByTestId("bulk-run");
  await page.getByTestId("bulk-type").fill("4");
  await expect(run).toBeDisabled(); // no note yet
  await page.getByTestId("bulk-note").fill("Reviewer was right all week.");
  await expect(run).toBeEnabled();
  await page.getByTestId("bulk-type").fill("3");
  await expect(run).toBeDisabled();
  await page.getByTestId("bulk-type").fill("40");
  await expect(run).toBeDisabled();
});

test("a group that changed since the count is refused (409); Count again re-runs the dry run", async ({ page, request }) => {
  await openBulk(page, "recheck_fail");
  await page.getByTestId("bulk-preview").click();
  await expect(page.getByTestId("bulk-count")).toContainText("4 cards match");
  await page.getByTestId("bulk-note").fill("Reviewer was right.");
  await page.getByTestId("bulk-type").fill("4");
  // someone resolves one of the four while the dialog is open
  const first = (await (await request.get(`${API}/v1/admin/decisions?kind=recheck_fail&limit=1`, { headers: H })).json()).cards[0];
  const r = await request.post(`${API}/v1/admin/decisions/${first.card_ref}/resolve`, {
    headers: { ...H, "Idempotency-Key": "side-resolve" }, data: { choice: "uphold", reasons: [], note: null, decision_ms: 1500, mode: "rapid", suggestion_shown: null, suggestion_accepted: null },
  });
  expect(r.status()).toBe(200);
  await page.getByTestId("bulk-run").click();
  await expect(page.getByTestId("bulk-msg")).toContainText("The group changed while you were looking (3 now). Nothing was resolved.");
  await expect(page.getByTestId("bulk-run")).toBeDisabled(); // the old count cannot be confirmed
  await expect(page.getByTestId("bulk-recount")).toBeVisible();
  await page.getByTestId("bulk-recount").click();
  await expect(page.getByTestId("bulk-count")).toContainText("3 cards match");
  await expect(page.getByTestId("bulk-recount")).toHaveCount(0);
  await page.getByTestId("bulk-type").fill("3");
  await page.getByTestId("bulk-run").click();
  await expect(page.getByTestId("bulk-msg")).toContainText("Resolved 3 cards");
});

test("a successful bulk resolves exactly the counted group", async ({ page, request }) => {
  await openBulk(page, "gold_fail");
  await page.getByTestId("bulk-choice").selectOption("pass_them");
  await page.getByTestId("bulk-preview").click();
  const n = await queue(request, "gold_fail");
  await expect(page.getByTestId("bulk-count")).toContainText(`${n} cards match`);
  await page.getByTestId("bulk-note").fill("Near misses, all fine.");
  await page.getByTestId("bulk-type").fill(String(n));
  const res = page.waitForResponse((r) => r.url().endsWith("/decisions/bulk") && !r.request().postDataJSON().dry_run);
  await page.getByTestId("bulk-run").click();
  const done = await res;
  expect(done.request().headers()["idempotency-key"]).toBeTruthy();
  expect(done.request().postDataJSON()).toMatchObject({ expected_count: n, note: "Near misses, all fine.", choice: "pass_them" });
  await expect(page.getByTestId("bulk-msg")).toContainText(`Resolved ${n} cards`);
  expect(await queue(request, "gold_fail")).toBe(0);
});
