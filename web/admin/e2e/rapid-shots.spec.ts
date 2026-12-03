import { expect, test } from "@playwright/test";

// Run with: SHOTS=1 E2E_DEMO=1 npx playwright test e2e/rapid-shots.spec.ts
// Writes 400px and desktop screenshots of Rapid Resolve (every card type) and the dispute detail page.
const OUT = "../../docs/screenshots/ui-stage/admin";
const FAKE = "http://127.0.0.1:16822/api";
const TYPES = ["disagreement", "review_reject", "major_fix", "recheck_fail", "gold_fail"] as const;

test.skip(!process.env.SHOTS, "screenshots only on demand");
test.beforeEach(async ({ request }) => { await request.post(`${FAKE}/__dev/reset`); });

for (const [label, w, h] of [["desktop", 1440, 900], ["tablet", 820, 1100], ["400", 400, 820]] as const) {
  test(`rapid resolve at ${label}`, async ({ page }) => {
    await page.setViewportSize({ width: w, height: h });
    for (const type of TYPES) {
      await page.goto(`/resolve?kind=${type}`);
      await expect(page.getByTestId("card")).toHaveAttribute("data-card-type", type);
      await page.waitForFunction(() => { const i = document.querySelector<HTMLImageElement>("[data-testid=card-image]"); return !!i && i.complete && i.naturalWidth > 0; });
      await page.waitForTimeout(250);
      const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
      expect(overflow, `${type} scrolls sideways at ${w}px`).toBeLessThanOrEqual(0);
      await page.screenshot({ path: `${OUT}/resolve-${type}-${label}.png` });
    }
    // expanded context strip / tab
    await page.goto("/resolve?kind=gold_fail");
    await expect(page.getByTestId("card")).toBeVisible();
    if (w >= 600) await page.keyboard.press("i");
    else await page.getByRole("tab", { name: "Context" }).click();
    await page.waitForTimeout(200);
    await page.screenshot({ path: `${OUT}/resolve-context-${label}.png` });
    // shortcut sheet + the note prompt
    if (w >= 600) {
      await page.goto("/resolve?kind=disagreement");
      await expect(page.getByTestId("card")).toBeVisible();
      await page.keyboard.press("4");
      await page.screenshot({ path: `${OUT}/resolve-note-${label}.png` });
      await page.keyboard.press("Escape");
      await page.keyboard.press("?");
      await page.screenshot({ path: `${OUT}/resolve-keys-${label}.png` });
    }
  });
}

for (const [label, w, h] of [["desktop", 1440, 900], ["400", 400, 820]] as const) {
  test(`detail, list and overview at ${label}`, async ({ page, request }) => {
    await page.setViewportSize({ width: w, height: h });
    const open = (await (await request.get(`${FAKE}/v1/admin/disputes?limit=100`, { headers: { "X-Admin": "1", "X-Worker-Id": "00000000-0000-4000-8000-0000000000ad" } })).json()) as { dispute_ref: string; kind: string; card_ref: string }[];
    const pair = open.find((d) => d.kind === "consensus_disagreement")!;
    const fix = open.find((d) => d.kind === "review_rejected" && d.card_ref !== pair.card_ref)!;
    const shots: [string, string][] = [
      ["detail-disagreement", `/disputes/${pair.dispute_ref}`],
      ["detail-review", `/disputes/${fix.dispute_ref}`],
      ["disputes-open", "/disputes"],
      ["disputes-resolved", "/disputes?tab=resolved"],
      ["overview", "/"],
    ];
    for (const [name, url] of shots) {
      await page.goto(url);
      await page.waitForLoadState("networkidle");
      await page.waitForTimeout(400);
      const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
      expect(overflow, `${name} scrolls sideways at ${w}px`).toBeLessThanOrEqual(0);
      await page.screenshot({ path: `${OUT}/${name}-${label}.png`, fullPage: true });
    }
  });
}
