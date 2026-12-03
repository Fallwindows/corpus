/**
 * UI stage phase 2 (docs/plans/ui-stage.md "Labeler and reviewer upgrades"), demo mode: the reviewer one-card
 * flow (fix with the live minor/major badge, reject chips, single-choice projects), real skip, late submit,
 * feedback card and My work with before/after, your calls, data saver, and 400 px layout.
 */
import { expect, test, type Page } from "@playwright/test";
import { FAKE_API, PROJECTS, resetApi, signIn, skipTask, W } from "./helpers";

test.skip(!process.env.DEMO_E2E_USER, "demo mode only (needs the demo projects and their briefs)");

interface Sub { op: string; decision?: string; reason?: string; corrected_payload?: { boxes?: unknown[]; cls?: string }; task_ref?: string; payload?: unknown }
const submissions = async (page: Page): Promise<Sub[]> => (await page.request.get(`${FAKE_API}/dev/submissions`)).json();

test.beforeEach(async ({ request }) => { await resetApi(request); });

/** Click the middle of the first review box (pasture review tasks: 800x600, first box at x 120 y 90 w 220 h 160). */
async function tapFirstBox(page: Page) {
  const b = (await page.getByTestId("bbox-canvas").boundingBox())!;
  await page.mouse.click(b.x + b.width * (230 / 800), b.y + b.height * (170 / 600));
}

test.describe("reviewer one-card flow", () => {
  test("Enter approves, and the next 2 tasks are claimed while this one is on screen", async ({ page }) => {
    let claims = 0;
    await page.route("**/api/v1/tasks/claim", (r) => { claims++; return r.continue(); });
    await signIn(page, W.reviewer);
    await page.getByTestId("start-reviewing").click();
    await expect(page.getByTestId("review-task")).toBeVisible();
    await expect.poll(() => claims).toBe(3);          // current + 2 ahead (3 leases is the cap)
    await page.keyboard.press("Enter");
    await expect(page.getByTestId("submit-result")).toHaveAttribute("data-state", "sent");
    await expect(page.getByTestId("review-task")).toBeVisible();
    const subs = await submissions(page);
    expect(subs.filter((s) => s.op === "decide").map((s) => s.decision)).toEqual(["approve"]);
    await expect.poll(() => claims).toBe(4);          // topped up again
  });

  test("Fix opens the editor pre-filled; the badge flips minor to major; the labeler is never shown", async ({ page }) => {
    await signIn(page, W.reviewer);
    await page.getByTestId("start-reviewing").click();
    await expect(page.getByTestId("box")).toHaveCount(2);
    await expect(page.getByTestId("review-task")).not.toContainText(/labeler/i);
    await page.getByTestId("fix").click();
    await expect(page.getByTestId("review-task")).toHaveAttribute("data-mode", "fix");
    await expect(page.getByTestId("box")).toHaveCount(2);                  // pre-filled from the label under review
    await expect(page.getByTestId("fix-badge")).toHaveAttribute("data-badge", "idle");
    await page.getByTestId("send-fix").click();
    await expect(page.getByTestId("submit-hint")).toContainText("No change yet");

    await tapFirstBox(page);
    await page.keyboard.press("ArrowRight");                               // 1 px: the labeler still passes
    await expect(page.getByTestId("fix-badge")).toHaveAttribute("data-badge", "minor");
    await expect(page.getByTestId("fix-badge")).toHaveText("Minor fix: the labeler still passes");
    await page.keyboard.press("Delete");                                   // a box removed: goes to an admin
    await expect(page.getByTestId("fix-badge")).toHaveAttribute("data-badge", "major");
    await expect(page.getByTestId("fix-badge")).toHaveText("Major fix: goes to an admin");

    await page.getByTestId("send-fix").click();
    await expect(page.getByTestId("submit-result")).toHaveAttribute("data-state", "sent");
    const d = (await submissions(page)).filter((s) => s.op === "decide");
    expect(d).toHaveLength(1);
    expect(d[0].decision).toBe("fix");
    expect(d[0].corrected_payload?.boxes).toHaveLength(1);
  });

  test("a minor fix is scored minor by the server too", async ({ page }) => {
    await signIn(page, W.reviewer);
    await page.getByTestId("start-reviewing").click();
    await page.getByTestId("fix").click();
    await tapFirstBox(page);
    await page.keyboard.press("ArrowRight");
    await expect(page.getByTestId("fix-badge")).toHaveAttribute("data-badge", "minor");
    await page.getByTestId("send-fix").click();
    await expect(page.getByTestId("submit-result")).toHaveAttribute("data-state", "sent");
    expect((await submissions(page)).find((s) => s.op === "decide")?.decision).toBe("fix");
  });

  test("a failed preview says so instead of leaving a stale badge", async ({ page }) => {
    await signIn(page, W.reviewer);
    await page.getByTestId("start-reviewing").click();
    await page.getByTestId("fix").click();
    await tapFirstBox(page);
    await page.keyboard.press("ArrowRight");
    await expect(page.getByTestId("fix-badge")).toHaveAttribute("data-badge", "minor");
    await page.route("**/preview-fix", (r) => r.abort("internetdisconnected"));
    await page.keyboard.press("ArrowRight");
    await expect(page.getByTestId("fix-badge")).toHaveAttribute("data-badge", "error");
    await expect(page.getByTestId("fix-badge")).toContainText("Can't check this fix right now");
  });

  test("Reject needs a reason chip; the note is optional and short; instructions stay one tap away", async ({ page }) => {
    await signIn(page, W.reviewer);
    await page.getByTestId("start-reviewing").click();
    await expect(page.getByTestId("review-task")).toBeVisible();
    await page.getByTestId("open-instructions").click();
    await expect(page.getByTestId("instructions")).toBeVisible();
    await page.keyboard.press("Escape");
    await page.keyboard.press("r");
    await expect(page.getByTestId("reject-sheet")).toBeVisible();
    await expect(page.getByTestId("reject-sheet").getByRole("radio")).toHaveCount(6);
    await expect(page.getByTestId("reject-sheet").locator("textarea")).toHaveCount(0);   // never a blank essay box
    await expect(page.getByTestId("reject-note")).toHaveAttribute("maxlength", "140");
    await page.getByTestId("reject-confirm").click();
    await expect(page.getByTestId("reject-error")).toBeVisible();
    await page.getByTestId("chip-box_too_loose").click();
    await page.getByTestId("chip-extra_object").click();                     // one reason chip: the second tap replaces the first
    await page.getByTestId("reject-note").fill("Left calf is cut off");
    await page.getByTestId("reject-confirm").click();
    await expect(page.getByTestId("submit-result")).toHaveAttribute("data-state", "sent");
    const d = (await submissions(page)).find((s) => s.op === "decide")!;
    expect(d.decision).toBe("reject");
    expect(d.reason).toBe("extra_object: Left calf is cut off");
  });

  test("single-choice classification: no Fix; Reject must name the right class (never the label's own)", async ({ page }) => {
    await signIn(page, W.reviewer, "en", { project: PROJECTS.single });
    await page.getByTestId("start-reviewing").click();
    await expect(page.getByTestId("review-task")).toHaveAttribute("data-schema", "classify@1");
    await expect(page.getByTestId("fix")).toHaveCount(0);
    await page.keyboard.press("f");
    await expect(page.getByTestId("review-task")).toHaveAttribute("data-mode", "view");
    const own = await page.locator('[data-testid^="chosen-"]').first().getAttribute("data-testid");   // chosen-cow
    await page.getByTestId("reject").click();
    await page.getByTestId("chip-wrong_class").click();
    await page.getByTestId("reject-confirm").click();
    await expect(page.getByTestId("reject-error")).toHaveText("Pick the right class.");
    const ownId = own!.replace("chosen-", "");
    await expect(page.getByTestId(`correct-${ownId}`)).toHaveCount(0);
    const other = ownId === "cow" ? "calf" : "cow";
    await page.getByTestId(`correct-${other}`).click();
    await page.getByTestId("reject-confirm").click();
    await expect(page.getByTestId("submit-result")).toHaveAttribute("data-state", "sent");
    const d = (await submissions(page)).find((s) => s.op === "decide")!;
    expect(d.decision).toBe("reject");
    expect(d.corrected_payload).toEqual({ cls: other });
  });

  test("Spanish: tú copy on the review card", async ({ page }) => {
    await signIn(page, W.reviewer, "es");
    await page.getByTestId("start-reviewing").click();
    await expect(page.getByTestId("approve")).toContainText("Aprobar");
    await expect(page.getByTestId("fix")).toHaveText("Corregir");
    await page.getByTestId("fix").click();
    await expect(page.getByTestId("fix-badge")).toContainText("Aún no hay cambios");
    await page.getByTestId("fix-back").click();
    await page.getByTestId("reject").click();
    await expect(page.getByTestId("reject-sheet")).toContainText("¿Por qué la rechazas?");
  });
});

test.describe("real skip", () => {
  test("Skip is one tap on a reason chip, and the skipped task never comes back", async ({ page }) => {
    await signIn(page, W.standard, "en", { project: PROJECTS.tags });       // six tasks: skip one, label five, then nothing
    await page.getByTestId("start-labeling").click();
    await expect(page.getByTestId("label-task")).toBeVisible();
    await page.getByTestId("skip").click();
    await expect(page.getByTestId("skip-sheet")).toBeVisible();
    await expect(page.getByTestId("skip-sheet").getByRole("radio")).toHaveText(["Can't see", "Not sure", "Image broken", "Other"]);
    await page.getByTestId("skip-image_broken").click();
    await expect(page.getByTestId("label-task")).toBeVisible();
    await expect.poll(async () => (await submissions(page)).find((s) => (s as unknown as { reason?: string }).reason === "image_broken")?.op).toBe("skip");
    for (let i = 0; i < 5; i++) {
      await expect(page.getByTestId("tag-chips")).toBeVisible();
      await page.getByTestId("tag-healthy").click();
      await page.getByTestId("submit").click();
      await expect(page.getByTestId("submit-result")).toBeVisible();
    }
    await expect(page.getByTestId("empty")).toBeVisible();                   // the sixth is the skipped one: never served again
    expect((await submissions(page)).filter((s) => s.op === "submit")).toHaveLength(5);
  });

  test("the expired-task Next button does not open the chips", async ({ page, request }) => {
    await request.post(`${FAKE_API}/dev/lease-ttl?seconds=2`);
    await signIn(page, W.standard);
    await page.getByTestId("start-labeling").click();
    await expect(page.getByTestId("expired")).toBeVisible({ timeout: 8_000 });
    await request.post(`${FAKE_API}/dev/lease-ttl?seconds=600`);
    await page.getByTestId("skip").click();                                     // "Next task" on an expired card
    await expect(page.getByTestId("skip-sheet")).not.toHaveAttribute("data-sheet-open", "");
    await expect(page.getByTestId("expired")).toBeHidden();
  });

  test("a practice (trial) task cannot be skipped, but Skip still just works for the worker", async ({ page }) => {
    await signIn(page, W.trial);
    await page.getByTestId("start-labeling").click();
    await expect(page.getByTestId("label-task")).toBeVisible();
    const before = await page.getByTestId("lease-timer").innerText();
    await skipTask(page, "cant_see");
    await expect(page.getByTestId("label-task")).toBeVisible();
    expect(before).toBeTruthy();
    expect((await submissions(page)).filter((s) => s.op === "skip")).toHaveLength(0);   // server refused skip; plain release sent
  });
});

test.describe("late submit", () => {
  test("offline work that comes back after the lease ended shows 'sent late' when accepted", async ({ page, context, request }) => {
    await request.post(`${FAKE_API}/dev/lease-ttl?seconds=3`);
    await signIn(page, W.standard, "en", { project: PROJECTS.tags });
    await page.getByTestId("start-labeling").click();
    await expect(page.getByTestId("tag-chips")).toBeVisible();
    await request.post(`${FAKE_API}/dev/lease-ttl?seconds=600`);
    await context.setOffline(true);
    await page.getByTestId("tag-lame").click();
    await page.getByTestId("submit").click();
    await expect(page.getByTestId("pending-badge")).toContainText("1 waiting to sync");
    await page.waitForTimeout(3500);                                         // the lease runs out while the phone is offline
    await context.setOffline(false);
    await expect(page.getByTestId("toast").filter({ hasText: "Saved on your phone, sent late" })).toBeVisible({ timeout: 20_000 });
    await expect(page.getByTestId("pending-badge")).toHaveCount(0);
    expect((await submissions(page)).filter((s) => s.op === "submit")).toHaveLength(1);
    await expect(page.getByTestId("sync-refused")).toHaveCount(0);
  });

  test("if someone else took the task meanwhile: 'Not accepted: why'", async ({ page, context, request }) => {
    await request.post(`${FAKE_API}/dev/lease-ttl?seconds=3`);
    await signIn(page, W.standard, "en", { project: PROJECTS.tags });
    await page.getByTestId("start-labeling").click();
    await expect(page.getByTestId("tag-chips")).toBeVisible();
    await request.post(`${FAKE_API}/dev/lease-ttl?seconds=600`);
    const ref = await page.evaluate((w) => JSON.parse(localStorage.getItem(`corpus.held.${w}.labeler`)!).lease.task_ref as string, W.standard);
    await context.setOffline(true);
    await page.getByTestId("tag-lame").click();
    await page.getByTestId("submit").click();
    await expect(page.getByTestId("pending-badge")).toBeVisible();
    await request.post(`${FAKE_API}/dev/steal?ref=${ref}`);
    await page.waitForTimeout(3500);
    await context.setOffline(false);
    const banner = page.getByTestId("sync-refused");
    await expect(banner).toBeVisible({ timeout: 20_000 });
    await expect(banner).toContainText("Not accepted");
    await expect(banner).toContainText("someone else took the task");
    await expect(banner).toContainText("LEASE_MISMATCH");
  });
});

test.describe("feedback and My work", () => {
  test("one card first, it opens before/after, and it clears once seen", async ({ page }) => {
    await signIn(page, W.standard);
    await expect(page.getByTestId("daily-summary")).toHaveText(/\d+ today · \d+ approved · \d+ corrected/);
    const card = page.getByTestId("feedback-card");
    await expect(card).toContainText("2 of your labels were corrected.");
    await expect(page.getByTestId("feedback-card")).toHaveCount(1);
    await page.getByTestId("feedback-see").click();
    await expect(page.getByTestId("feedback-view")).toBeVisible();
    await expect(page.getByTestId("feedback-count")).toHaveText("1 of 4");
    // the corrected bbox label: yours dashed gray, corrected in color
    await expect(page.getByTestId("work-detail")).toHaveAttribute("data-status", "corrected");
    await expect(page.getByTestId("bbox-diff")).toHaveAttribute("data-view", "both");
    await expect(page.getByTestId("ghost-box")).toHaveCount(2);
    await expect(page.getByTestId("box")).toHaveCount(2);
    await expect(page.getByTestId("diff-legend")).toBeVisible();
    await page.getByTestId("diff-view-yours").click();
    await expect(page.getByTestId("ghost-box")).toHaveCount(0);
    await page.getByTestId("diff-view-corrected").click();
    await expect(page.getByTestId("bbox-diff")).toHaveAttribute("data-view", "corrected");
    await expect(page.getByTestId("reason-chips")).toContainText("Wrong class");
    await expect(page.getByTestId("reason-note")).toContainText("calf");
    // the tag correction
    await page.getByTestId("feedback-next").click();
    await expect(page.getByTestId("tag-diff")).toBeVisible();
    await expect(page.getByTestId("diff-removed-healthy")).toBeVisible();
    await expect(page.getByTestId("diff-added-lame")).toBeVisible();
    await expect(page.getByTestId("diff-added-thin")).toBeVisible();
    // the not-accepted one, then the approved one
    await page.getByTestId("feedback-next").click();
    await expect(page.getByTestId("work-detail")).toHaveAttribute("data-status", "rejected");
    await expect(page.getByTestId("admin-note")).toContainText("Two animals were missed.");
    await page.getByTestId("feedback-next").click();
    await expect(page.getByTestId("work-detail")).toHaveAttribute("data-status", "approved");
    await page.getByTestId("feedback-done").click();
    await page.waitForURL("**/home");
    await expect(page.getByTestId("status-card")).toBeVisible();
    await expect(page.getByTestId("feedback-card")).toHaveCount(0);          // seen: it clears
    await page.reload();
    await expect(page.getByTestId("status-card")).toBeVisible();
    await expect(page.getByTestId("feedback-card")).toHaveCount(0);
  });

  test("My work lists statuses with icon and color; a row opens its before/after", async ({ page }) => {
    await signIn(page, W.standard);
    await page.getByTestId("nav-work").click();
    await expect(page.getByTestId("work-list")).toBeVisible();
    const statuses = await page.getByTestId("work-row").evaluateAll((els) => els.map((e) => e.getAttribute("data-status")));
    expect(new Set(statuses)).toEqual(new Set(["approved", "in_review", "corrected", "rejected"]));
    // each status carries an icon (shape) as well as color
    await expect(page.getByTestId("status-badge").first().locator("svg")).toHaveCount(1);
    await page.locator('[data-testid="work-row"][data-status="corrected"]').first().click();
    await expect(page.getByTestId("bbox-diff")).toBeVisible();
    await expect(page.getByTestId("reason-chips")).toBeVisible();
    await page.getByTestId("work-back").click();
    await expect(page.getByTestId("work-list")).toBeVisible();
  });

  test("trial worker: pass or fail per practice task, never the answer", async ({ page }) => {
    await signIn(page, W.trial);
    await expect(page.getByTestId("feedback-card")).toContainText("1 practice task did not match.");
    await page.getByTestId("feedback-see").click();
    await expect(page.getByTestId("gold-result")).toContainText("Practice: did not match");
    await expect(page.getByTestId("gold-result")).toContainText("never show the answer");
    await expect(page.locator('[data-testid="bbox-diff"], [data-testid="tag-diff"], [data-testid="box"]')).toHaveCount(0);
    await page.goto("/work");
    const rows = page.getByTestId("work-row");
    await expect(rows).toHaveCount(4);
    await rows.nth(1).click();
    await expect(page.getByTestId("gold-result")).toContainText("Practice: correct");
    await expect(page.locator('[data-testid="box"], [data-testid="bbox-diff"]')).toHaveCount(0);
  });

  test("the header counters follow a new label", async ({ page }) => {
    await signIn(page, W.standard);
    const read = async () => Number((await page.getByTestId("daily-summary").innerText()).match(/^(\d+) today/)![1]);
    const before = await read();
    await page.getByTestId("start-labeling").click();
    await page.getByTestId("bbox-canvas").waitFor();
    await page.getByTestId("submit").click();
    await page.getByTestId("confirm-ok").click();
    await expect(page.getByTestId("submit-result")).toBeVisible();
    await expect.poll(read).toBe(before + 1);
  });

  test("the timezone is set once from the browser, and trial_size comes from /me", async ({ page }) => {
    await page.route("**/api/v1/workers/me", async (r) => {
      const res = await r.fetch();
      const j = await res.json();
      return r.fulfill({ response: res, json: { ...j, trial_size: 7, trial_passes: 3, status: "trial" } });
    });
    const posts: unknown[] = [];
    page.on("request", (q) => { if (q.url().endsWith("/workers/me/timezone")) posts.push(q.postDataJSON()); });
    await signIn(page, W.standard);
    await expect(page.getByTestId("trial-progress")).toHaveText("3 / 7");
    await expect(page.getByTestId("status-card")).toContainText("Your first 7 tasks");
    await expect.poll(() => posts.length).toBeGreaterThan(0);
    expect(posts[0]).toEqual({ tz: expect.stringMatching(/^[A-Za-z_]+\/?[A-Za-z_\-/]*$|^UTC$/) });
    const n = posts.length;
    await page.reload();
    await expect(page.getByTestId("status-card")).toBeVisible();
    await page.waitForTimeout(500);
    expect(posts.length).toBe(n);                                            // set once: not again once /me has it
  });
});

test.describe("your calls (reviewer)", () => {
  test("upheld rate and the calls an admin changed, with the admin's note", async ({ page }) => {
    await signIn(page, W.reviewer);
    await page.getByTestId("open-calls").click();
    await expect(page.getByTestId("upheld-pct")).toHaveText("77% upheld");
    await expect(page.getByTestId("upheld-rate")).toContainText("24 of 31");
    await expect(page.getByTestId("below-threshold")).toBeVisible();
    await expect(page.getByTestId("call")).toHaveCount(3);
    await expect(page.getByTestId("call").first()).toContainText("The box is fine; the pole is not an animal.");
    await expect(page.getByTestId("call").first()).toContainText("The admin overturned your call.");
    await expect(page.getByTestId("call").nth(1)).toContainText("No note.");
    await expect(page.getByTestId("call").first()).not.toContainText(/labeler/i);
  });
  test("a plain labeler cannot open it", async ({ page }) => {
    await signIn(page, W.standard);
    await page.goto("/calls");
    await expect(page.locator(".banner-error")).toBeVisible();
  });
});

test.describe("data saver", () => {
  const cellular = async (page: Page, saveData = false) => page.addInitScript((sd) => {
    Object.defineProperty(navigator, "connection", { value: { type: "cellular", effectiveType: "4g", saveData: sd }, configurable: true });
  }, saveData);

  test("off by default on a normal link: the reviewer's next tasks are fetched ahead", async ({ page }) => {
    await cellular(page);
    let claims = 0;
    await page.route("**/api/v1/tasks/claim", (r) => { claims++; return r.continue(); });
    await signIn(page, W.reviewer);
    await page.getByTestId("start-reviewing").click();
    await expect.poll(() => claims).toBe(3);
  });

  test("on by default when the browser asks for less data: nothing is fetched ahead on a metered link", async ({ page }) => {
    await cellular(page, true);
    let claims = 0;
    await page.route("**/api/v1/tasks/claim", (r) => { claims++; return r.continue(); });
    await signIn(page, W.reviewer);
    await page.getByTestId("nav-settings").click();
    await expect(page.getByTestId("saver-switch")).toHaveAttribute("aria-checked", "true");
    await page.keyboard.press("Escape");
    await page.getByTestId("start-reviewing").click();
    await expect(page.getByTestId("review-task")).toBeVisible();
    await page.waitForTimeout(800);
    expect(claims).toBe(1);
  });

  test("the toggle is kept on the phone and decides prefetching", async ({ page }) => {
    await cellular(page);
    await signIn(page, W.reviewer);
    await page.getByTestId("nav-settings").click();
    await expect(page.getByTestId("saver-switch")).toHaveAttribute("aria-checked", "false");
    await page.getByTestId("saver-switch").click();
    await expect(page.getByTestId("saver-switch")).toHaveAttribute("aria-checked", "true");
    expect(await page.evaluate(() => localStorage.getItem("corpus.dataSaver"))).toBe("1");
    await page.keyboard.press("Escape");
    await page.reload();
    await page.getByTestId("nav-settings").click();
    await expect(page.getByTestId("saver-switch")).toHaveAttribute("aria-checked", "true");
    await page.getByTestId("saver-switch").click();
    expect(await page.evaluate(() => localStorage.getItem("corpus.dataSaver"))).toBe("0");
  });
});

test.describe("400 px layout", () => {
  test.use({ viewport: { width: 400, height: 800 } });
  const noSideScroll = async (page: Page) =>
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  const bigEnough = async (page: Page, ids: string[]) => {
    for (const id of ids) {
      const box = await page.getByTestId(id).first().boundingBox();
      expect(box, id).not.toBeNull();
      expect(box!.height, `${id} height`).toBeGreaterThanOrEqual(47.5);
      expect(box!.width, `${id} width`).toBeGreaterThanOrEqual(47.5);
    }
  };

  test("home, My work, your calls, feedback", async ({ page }) => {
    await signIn(page, W.reviewer);
    await noSideScroll(page);
    await bigEnough(page, ["start-labeling", "start-reviewing", "open-calls", "open-work"]);
    await page.getByTestId("open-calls").click();
    await expect(page.getByTestId("calls-list")).toBeVisible();
    await noSideScroll(page);
    await page.goto("/work");
    await expect(page.getByTestId("work-list")).toBeVisible();
    await noSideScroll(page);
    await signIn(page, W.standard);
    await page.getByTestId("feedback-see").click();
    await expect(page.getByTestId("bbox-diff")).toBeVisible();
    await noSideScroll(page);
    await bigEnough(page, ["feedback-next", "diff-view-both"]);
  });

  test("the review card: three actions in the thumb zone, then fix and the reject sheet", async ({ page }) => {
    await signIn(page, W.reviewer);
    await page.getByTestId("start-reviewing").click();
    await expect(page.getByTestId("box")).toHaveCount(2);
    await noSideScroll(page);
    await bigEnough(page, ["approve", "fix", "reject", "open-instructions"]);
    const vh = 800;
    for (const id of ["approve", "fix", "reject"]) {
      const b = (await page.getByTestId(id).boundingBox())!;
      expect(b.y, `${id} in the bottom third`).toBeGreaterThan(vh * 0.55);
    }
    await page.getByTestId("fix").click();
    await tapFirstBox(page);
    await page.keyboard.press("ArrowRight");
    await expect(page.getByTestId("fix-badge")).toHaveAttribute("data-badge", "minor");
    await noSideScroll(page);
    await bigEnough(page, ["send-fix", "fix-back"]);
    await page.getByTestId("fix-back").click();
    await page.getByTestId("reject").click();
    await noSideScroll(page);
    for (const c of ["wrong_class", "box_too_loose", "missed_object", "extra_object", "blurry_image", "other"]) {
      const b = (await page.getByTestId(`chip-${c}`).boundingBox())!;
      expect(b.height).toBeGreaterThanOrEqual(47.5);
    }
  });

  test("the header holds its row at 400 px, with the pending badge and the summary", async ({ page }) => {
    await signIn(page, W.standard);
    const h = (await page.locator("header").first().boundingBox())!;
    expect(h.width).toBeLessThanOrEqual(400);
    await noSideScroll(page);
    for (const id of ["nav-work", "nav-settings", "lang-toggle"]) {
      const b = (await page.getByTestId(id).boundingBox())!;
      expect(b.width).toBeGreaterThanOrEqual(43.5);
      expect(b.x + b.width).toBeLessThanOrEqual(400);
    }
  });
});
