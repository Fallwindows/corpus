import { createHash } from "crypto";
import { expect, test, type BrowserContext, type Page } from "@playwright/test";

// Python fake in proxy mode is not used here: Rapid Resolve runs on the demo API (E2E_DEMO=1), the same code Vercel serves.
const FAKE = "http://127.0.0.1:16822/api";
const ADMIN = "00000000-0000-4000-8000-0000000000ad";
const H = { "X-Admin": "1", "X-Worker-Id": ADMIN };

test.skip(process.env.E2E_DEMO !== "1", "Rapid Resolve specs run against the demo API (E2E_DEMO=1)");
test.beforeEach(async ({ request }) => { await request.post(`${FAKE}/__dev/reset`); });

const KEY: Record<string, string> = { disagreement: "3", review_reject: "R", major_fix: "C", recheck_fail: "A", gold_fail: "R" };

const cardRef = (p: Page) => p.getByTestId("card").getAttribute("data-card-ref");
const cardType = (p: Page) => p.getByTestId("card").getAttribute("data-card-type");

async function next(p: Page, from: string) {
  await expect(p.getByTestId("card")).not.toHaveAttribute("data-card-ref", from, { timeout: 5000 });
}

interface Sent { key: string; body: { choice: string; reasons: string[]; note: string | null; decision_ms: number; mode: string; suggestion_shown: string | null }; status: number; ref: string }
function recordResolves(p: Page, sent: Sent[]) {
  p.on("response", async (r) => {
    const m = /\/decisions\/(c[0-9a-f]{35})\/resolve$/.exec(r.url());
    if (!m) return;
    sent.push({ key: r.request().headers()["idempotency-key"], body: r.request().postDataJSON(), status: r.status(), ref: m[1] });
  });
}

test("keyboard-only run of 20 mixed cards with one undo and one collision with a second browser", async ({ page, browser, request }) => {
  test.setTimeout(120_000);
  const sent: Sent[] = [];
  recordResolves(page, sent);

  // --- collision: a second browser (same admin, same queue) takes the same card first ---------------------
  const ctx2: BrowserContext = await browser.newContext({ storageState: await page.context().storageState() });
  const p2 = await ctx2.newPage();
  await page.goto("/resolve?kind=disagreement");
  await p2.goto("/resolve?kind=disagreement");
  const shared = await cardRef(page);
  expect(await cardRef(p2)).toBe(shared);
  const second = p2.waitForResponse((r) => r.url().includes("/resolve") && r.request().method() === "POST", { timeout: 15_000 });
  await p2.keyboard.press("1");
  expect((await second).status()).toBe(200); // sent when its 5 s window closed
  await page.keyboard.press("2"); // this browser still shows the card the other one already settled
  await expect(page.getByTestId("undo-toast")).toBeVisible();
  await expect(page.getByTestId("toast-info")).toContainText("Already resolved by another admin", { timeout: 9000 });
  await expect(page.getByTestId("toast-error")).toHaveCount(0);
  expect(sent.find((s) => s.ref === shared)?.status).toBe(409);
  await ctx2.close();

  // --- the 20-card run, keyboard only --------------------------------------------------------------------
  sent.length = 0;
  await page.goto("/resolve");
  await expect(page.getByTestId("card")).toBeVisible();
  let usedUndo = false, usedNote = false, usedReason = false, usedEnter = false;
  const decided: string[] = [];
  for (let i = 0; i < 20; i++) {
    const ref = (await cardRef(page))!;
    const type = (await cardType(page))!;
    const audit = (await page.getByTestId("card").getAttribute("data-audit")) === "1";
    if (i === 4 && !usedUndo) {
      // choose, change my mind inside the window: nothing may be sent for it
      await page.keyboard.press(KEY[type]);
      await next(page, ref);
      await page.keyboard.press("z");
      await expect(page.getByTestId("card")).toHaveAttribute("data-card-ref", ref);
      await expect(page.getByTestId("stat-done")).toHaveText(String(i));
      usedUndo = true;
    }
    if (type === "gold_fail" && !usedNote && !(await page.getByTestId("suggestion").count())) {
      await page.keyboard.press("g"); // gold answer is wrong: needs a note, so the card must stay put
      await expect(page.getByTestId("note-input")).toBeFocused();
      await page.keyboard.press("Enter");
      await expect(page.getByTestId("card")).toHaveAttribute("data-card-ref", ref);
      await page.keyboard.type("Gold box misses the calf on the left.");
      await page.keyboard.press("Enter");
      usedNote = true;
    } else if (await page.getByTestId("suggestion").count()) {
      await page.keyboard.press("Enter"); // accept the highlighted suggestion
      usedEnter = true;
    } else {
      if (!usedReason && !audit) { await page.keyboard.press("Shift+Digit1"); usedReason = true; }
      await page.keyboard.press(KEY[type]);
    }
    decided.push(ref);
    if (i < 19) await next(page, ref);
  }
  await expect(page.getByTestId("stat-done")).toHaveText("20");
  await expect(page.getByTestId("nudge")).toBeVisible(); // 10 quick decisions in a row: nudge, never a block
  expect(usedNote && usedReason && usedEnter && usedUndo).toBe(true);

  // every decision is sent once its window closes; the undone one only after it was chosen again
  await expect.poll(() => sent.filter((s) => s.status === 200).length, { timeout: 15_000 }).toBe(20);
  expect(new Set(sent.map((s) => s.ref)).size).toBe(20);
  expect(new Set(sent.map((s) => s.key)).size).toBe(20);
  expect(sent.every((s) => s.body.mode === "rapid" && Number.isInteger(s.body.decision_ms))).toBe(true);
  expect(sent.some((s) => s.body.choice === "gold_wrong" && (s.body.note ?? "").includes("calf"))).toBe(true);
  expect(sent.some((s) => s.body.reasons.includes("near_miss"))).toBe(true);
  expect(sent.some((s) => s.body.suggestion_shown !== null)).toBe(true);

  // the fake agrees: nothing left behind for those cards
  const left = await (await request.get(`${FAKE}/v1/admin/decisions?limit=50`, { headers: H })).json();
  expect(left.cards.filter((c: { audit: boolean }) => !c.audit).length).toBe(21 - 19);
});

test("next card appears in under 150 ms with prefetch", async ({ page }) => {
  await page.goto("/resolve");
  await expect(page.getByTestId("card")).toBeVisible();
  await page.waitForTimeout(800); // let the next three cards and their images arrive
  const times: number[] = [];
  for (let i = 0; i < 6; i++) {
    const type = (await cardType(page))!;
    if ((await page.getByTestId("card").getAttribute("data-audit")) === "1") { /* audit cards are fine too */ }
    await page.evaluate(() => {
      const w = window as unknown as { __m: Promise<number> };
      w.__m = new Promise<number>((resolve) => {
        let t0 = 0;
        window.addEventListener("keydown", () => { t0 = performance.now(); }, { capture: true, once: true });
        const ref = document.querySelector<HTMLElement>("[data-testid=card]")!.dataset.cardRef;
        const obs = new MutationObserver(() => {
          const c = document.querySelector<HTMLElement>("[data-testid=card]");
          if (!c || c.dataset.cardRef === ref) return;
          obs.disconnect();
          const img = c.querySelector("img");
          const done = () => requestAnimationFrame(() => requestAnimationFrame(() => resolve(performance.now() - t0)));
          if (img && img.complete && img.naturalWidth > 0) done();
          else img?.addEventListener("load", done, { once: true });
        });
        obs.observe(document.body, { subtree: true, attributes: true, childList: true });
      });
    });
    await page.keyboard.press(KEY[type]);
    times.push(await page.evaluate(() => (window as unknown as { __m: Promise<number> }).__m));
    await page.waitForTimeout(150);
  }
  console.log("next-card times (ms):", times.map((x) => Math.round(x)).join(", "));
  for (const ms of times) expect(ms).toBeLessThan(150);
});

test("503 then success reuses one Idempotency-Key; 403 is a gentle note", async ({ page, request }) => {
  test.setTimeout(60_000);
  const sent: Sent[] = [];
  recordResolves(page, sent);
  await request.post(`${FAKE}/__dev/fail_next`, { data: { n: 2 } });
  await page.goto("/resolve?kind=review_reject");
  await expect(page.getByTestId("card")).toBeVisible();
  await page.keyboard.press("r");
  await expect.poll(() => sent.length, { timeout: 20_000 }).toBe(3);
  expect(sent.map((s) => s.status)).toEqual([503, 503, 200]);
  expect(new Set(sent.map((s) => s.key)).size).toBe(1);

  // own work: the server answers 403; the card has already moved on and a plain note says why
  await page.route(/\/decisions\/c[0-9a-f]{35}\/resolve$/, (r) =>
    r.fulfill({ status: 403, contentType: "application/json", body: JSON.stringify({ error: { code: "WORKER_NOT_ALLOWED", message: "own work" } }) }));
  await expect(page.getByTestId("card")).toBeVisible();
  await page.keyboard.press("r");
  await expect(page.getByTestId("toast-info")).toContainText("your own work", { timeout: 9000 });
  await expect(page.getByTestId("toast-error")).toHaveCount(0);
});

test("skip goes to the back, shortcut sheet, context strip and Spanish", async ({ page }) => {
  await page.goto("/resolve?kind=review_reject");
  const a = (await cardRef(page))!;
  await page.keyboard.press("s");
  await expect(page.getByTestId("card")).not.toHaveAttribute("data-card-ref", a);
  await page.keyboard.press("?");
  await expect(page.getByTestId("shortcut-sheet")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByTestId("shortcut-sheet")).toHaveCount(0);
  await page.keyboard.press("i");
  await expect(page.getByTestId("labeler-card").first()).toBeVisible();
  await page.getByRole("button", { name: "ES", exact: true }).click();
  await expect(page.getByTestId("choice-uphold")).toContainText("Mantener al revisor");
  await page.keyboard.press("n");
  await page.keyboard.type("nota");
  await page.keyboard.press("Enter");
  await expect(page.getByTestId("note-panel")).toHaveCount(0);
});

test("two-sided cards: Space flips A only / B only, O cycles, F fits", async ({ page }) => {
  await page.goto("/resolve?kind=disagreement");
  await expect(page.getByTestId("legend")).toContainText("solid");
  await expect(page.getByTestId("legend")).toContainText("dashed");
  const dashed = page.locator(".rr-box.b.bad");
  const solid = page.locator(".rr-box.a.bad");
  await expect(dashed.first()).toBeVisible();
  await page.keyboard.down(" ");
  await expect(solid).toHaveCount(0);
  await expect(page.getByTestId("showing")).toBeVisible();
  await page.keyboard.up(" ");
  await expect(solid.first()).toBeVisible();
  await page.keyboard.press("o");
  await expect(dashed).toHaveCount(0);
  await page.keyboard.press("o");
  await expect(solid).toHaveCount(0);
  await page.keyboard.press("o");
  const before = await page.getByTestId("minimap").count();
  await page.keyboard.press("f");
  await expect(page.getByTestId("minimap")).toHaveCount(0); // whole image in view: no minimap needed
  expect(before).toBe(1);
});

test("bulk resolve: count and thumbnails first, note and typed count required", async ({ page }) => {
  await page.goto("/resolve?kind=recheck_fail");
  await expect(page.getByTestId("card")).toBeVisible();
  await page.getByTestId("bulk-open").click();
  await page.getByTestId("bulk-kind").selectOption("recheck_fail");
  await page.getByTestId("bulk-preview").click();
  await expect(page.getByTestId("bulk-count")).toContainText("4 cards match");
  await expect(page.locator(".rr-thumbs img")).toHaveCount(4);
  await expect(page.getByTestId("bulk-run")).toBeDisabled();
  await page.getByTestId("bulk-note").fill("Reviewer was right all week.");
  await page.getByTestId("bulk-type").fill("3");
  await expect(page.getByTestId("bulk-run")).toBeDisabled();
  await page.getByTestId("bulk-type").fill("4");
  await expect(page.getByTestId("bulk-run")).toBeEnabled();
  await page.getByTestId("bulk-run").click();
  await expect(page.getByTestId("bulk-msg")).toContainText("Resolved 4 cards");
  // the queue behind the dialog is reloaded: the resolved cards are gone, not waiting to 409
  await page.keyboard.press("Escape");
  await expect(page.getByTestId("queue-empty")).toBeVisible();
  await expect(page.getByTestId("stat-left")).toHaveText("0");
});

test("two admins: a card the other admin holds is dropped from my queue, not decided into a 409", async ({ page, browser }) => {
  await page.goto("/resolve?kind=gold_fail");
  await expect(page.getByTestId("card")).toBeVisible();
  const mine = (await cardRef(page))!;
  await page.waitForTimeout(400); // my hold on the first card is in
  // the second admin is the demo account admin2: the session cookie decides who the browser acts as
  const state = await page.context().storageState();
  const sig = createHash("sha256").update(`${process.env.DEMO_SESSION_SECRET || "corpus-demo-not-a-secret"}:admin2`).digest("base64url");
  for (const c of state.cookies) if (c.name === "corpus_admin_session") c.value = `admin2.${sig}`;
  const ctx2 = await browser.newContext({ storageState: state });
  const p2 = await ctx2.newPage();
  await p2.goto("/resolve?kind=gold_fail");
  await expect(p2.getByTestId("card")).toBeVisible();
  const theirs = (await cardRef(p2))!;
  expect(theirs).not.toBe(mine); // the server hides the card I hold from them
  await p2.waitForTimeout(400);  // and their hold on theirs is in

  await page.keyboard.press("r"); // I decide mine; my queue already has theirs next
  await expect(page.getByTestId("toast-info").filter({ hasText: "Another admin has this card open" })).toBeVisible();
  expect(await cardRef(page)).not.toBe(theirs);
  expect(await cardRef(page)).not.toBe(mine);
  await ctx2.close();
});

test("labeler order ends a run with the probation action (opens the confirm dialog, then puts the labeler on probation)", async ({ page }) => {
  test.setTimeout(60_000);
  await page.goto("/resolve?order=labeler&kind=review_reject");
  for (let i = 0; i < 6; i++) {
    if (await page.getByTestId("run-end").count()) break;
    const ref = (await cardRef(page))!;
    await page.keyboard.press("r");
    await page.waitForTimeout(150);
    if (!(await page.getByTestId("run-end").count())) await next(page, ref);
  }
  await expect(page.getByTestId("run-end")).toBeVisible();
  await page.getByTestId("probation").click();
  await expect(page.getByTestId("consequence")).toContainText("starts a recheck");
  await page.getByTestId("action-note").fill("Run of rejected boxes");
  await page.getByTestId("worker-action-ok").click();
  await expect(page.getByTestId("probation-done")).toBeVisible();
});

test.describe("tablet", () => {
  test.use({ viewport: { width: 820, height: 1100 }, hasTouch: true });

  async function swipe(page: Page, dx: number) {
    const cdp = await page.context().newCDPSession(page);
    const y = 500;
    const x0 = dx > 0 ? 200 : 620;
    const pt = (x: number) => [{ x, y }];
    await cdp.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: pt(x0) });
    for (let i = 1; i <= 6; i++) await cdp.send("Input.dispatchTouchEvent", { type: "touchMove", touchPoints: pt(x0 + (dx * i) / 6) });
    await cdp.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
  }

  test("swipe right = first choice, swipe left = last (a note-needing choice opens the note, never sends)", async ({ page }) => {
    test.setTimeout(60_000);
    const sent: Sent[] = [];
    recordResolves(page, sent);
    await page.goto("/resolve?kind=gold_fail");
    await expect(page.getByTestId("card")).toBeVisible();
    const a = (await cardRef(page))!;
    await expect(page.locator(".rr-choice")).toHaveCount(3);
    const box = await page.locator(".rr-choice").first().boundingBox();
    expect(box!.height).toBeGreaterThanOrEqual(48);

    await swipe(page, -420); // last choice = "gold answer is wrong": needs a note
    await expect(page.getByTestId("note-panel")).toBeVisible();
    await expect(page.getByTestId("card")).toHaveAttribute("data-card-ref", a);
    await page.getByRole("button", { name: "Cancel" }).click();

    await swipe(page, 420); // first choice = "fail stands"
    await next(page, a);
    await expect(page.getByTestId("undo-toast")).toBeVisible();
    await expect.poll(() => sent.length, { timeout: 12_000 }).toBe(1);
    expect(sent[0].body.choice).toBe("fail_stands");
    expect(sent[0].ref).toBe(a);
  });
});
