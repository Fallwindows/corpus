import { expect, test, type Page } from "@playwright/test";

// Demo mode only: the server's `suggestion` on a Rapid Resolve card (gold near miss, reviewer upheld 95%+ over 50+ calls).
const API = "http://127.0.0.1:16822/api";
test.skip(process.env.E2E_DEMO !== "1", "demo API");
test.beforeEach(async ({ request }) => { await request.post(`${API}/__dev/reset`); });

function nextResolve(p: Page) {
  return p.waitForResponse((r) => /\/decisions\/c[0-9a-f]{35}\/resolve$/.test(r.url()) && r.request().method() === "POST", { timeout: 15_000 });
}

test("a gold near miss is pre-highlighted, Enter accepts it, and the request says so", async ({ page }) => {
  await page.goto("/resolve?kind=gold_fail");
  await expect(page.getByTestId("card")).toBeVisible();
  await expect(page.getByTestId("suggestion")).toContainText("Suggested: Pass them");
  await expect(page.getByTestId("suggestion")).toContainText("Near miss");
  await expect(page.getByTestId("choice-pass_them")).toHaveClass(/suggested/);
  const sent = nextResolve(page);
  await page.keyboard.press("Enter");
  const body = (await sent).request().postDataJSON();
  expect(body).toMatchObject({ choice: "pass_them", suggestion_shown: "pass_them", suggestion_accepted: true });
});

test("choosing something else still reports what was shown, and that it was not accepted", async ({ page }) => {
  await page.goto("/resolve?kind=gold_fail");
  await expect(page.getByTestId("suggestion")).toBeVisible();
  const sent = nextResolve(page);
  await page.getByTestId("choice-fail_stands").click();
  const body = (await sent).request().postDataJSON();
  expect(body).toMatchObject({ choice: "fail_stands", suggestion_shown: "pass_them", suggestion_accepted: false });
});

test("no suggestion on an audited card; the next review_reject card from a 97% reviewer has one", async ({ page }) => {
  await page.goto("/resolve?kind=review_reject");
  const card = page.getByTestId("card");
  await expect(card).toHaveAttribute("data-audit", "1"); // audit cards come first
  await expect(page.getByTestId("suggestion")).toHaveCount(0);
  await page.keyboard.press("Enter"); // nothing is highlighted, so Enter does nothing
  await expect(card).toHaveAttribute("data-audit", "1");
  const audited = (await card.getAttribute("data-card-ref"))!;
  const first = nextResolve(page);
  await page.keyboard.press("r"); // uphold
  const b1 = (await first).request().postDataJSON();
  expect(b1).toMatchObject({ suggestion_shown: null, suggestion_accepted: null, audit: true });
  await expect(card).not.toHaveAttribute("data-card-ref", audited);
  await expect(page.getByTestId("suggestion")).toContainText("Suggested: Uphold reviewer");
  await expect(page.getByTestId("suggestion")).toContainText("97%");
  const second = nextResolve(page);
  await page.keyboard.press("Enter");
  expect((await second).request().postDataJSON()).toMatchObject({ choice: "uphold", suggestion_shown: "uphold", suggestion_accepted: true });
});
