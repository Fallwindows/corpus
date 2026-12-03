/**
 * UI stage, phase 1 (docs/plans/ui-stage.md "Labeler and reviewer upgrades"), demo mode:
 * classification (single + multi), zoom/pan, the instructions drawer, the confirm sheet and the three
 * submit end states. Runs against the in-memory demo API (dev/run-e2e-demo.sh).
 */
import { expect, test, type Page } from "@playwright/test";
import { drawBox, FAKE_API, PROJECTS, resetApi, signIn, W, skipTask } from "./helpers";

test.skip(!process.env.DEMO_E2E_USER, "demo mode only (needs the demo projects and their briefs)");

interface Sub { op: string; payload?: Record<string, unknown>; replayed: boolean }
const submissions = async (page: Page): Promise<Sub[]> => (await page.request.get(`${FAKE_API}/dev/submissions`)).json();

/** Example crops for the demo projects (the demo briefs ship without class_examples). */
const EX = {
  cow: { positive: ["/site/photos/op-cattle-group-sm.a39c17c91a.webp", "/site/photos/cattle-overhead-sm.webp"], negative: ["/site/photos/op-rancher-horseback-sm.844fe445da.webp"] },
  calf: { positive: ["/site/photos/op-prairie-herd-sm.cdfc0119a0.webp"], negative: ["/site/photos/op-cattle-group-sm.a39c17c91a.webp"] },
  healthy: { positive: ["/site/photos/op-pasture-walk-sm.5d92e53581.webp"], negative: [] },
  lame: { positive: ["/site/photos/op-vet-stethoscope-sm.367a9407f2.webp"], negative: [] },
};

/** Rewrite the project brief on every claim (e.g. add class examples, make a project single-choice). */
async function patchBrief(page: Page, patch: (lease: Record<string, unknown> & { project: Record<string, unknown> }) => void) {
  await page.route("**/api/v1/tasks/claim", async (route) => {
    const r = await route.fetch();
    if (r.status() !== 200) return route.fulfill({ response: r });
    const j = await r.json();
    patch(j);
    return route.fulfill({ response: r, json: j });
  });
}

test.beforeEach(async ({ request }) => { await resetApi(request); });

test.describe("classification", () => {
  test("multi-tag (classify@2, multi_label): big chips, keys 1–9, needs one tag, submits {tags}", async ({ page }) => {
    await signIn(page, W.standard, "en", { project: PROJECTS.tags });
    await page.getByTestId("start-labeling").click();
    await expect(page.getByTestId("label-task")).toHaveAttribute("data-schema", "classify@2");
    const chips = page.getByTestId("tag-chips").getByRole("checkbox");
    await expect(chips).toHaveText([/Healthy/, /Lame/, /Thin/, /Injured/]);
    // the chips sit in the dock, next to Submit
    await expect(page.getByTestId("dock").getByTestId("tag-lame")).toBeVisible();

    await page.getByTestId("submit").click();
    await expect(page.getByTestId("submit-hint")).toHaveText("Pick at least one tag first.");
    expect(await submissions(page)).toHaveLength(0);

    await page.keyboard.press("2");
    await page.keyboard.press("3");
    await page.getByTestId("tag-injured").click();
    await page.getByTestId("tag-injured").click(); // toggles off again
    await expect(page.getByTestId("tag-lame")).toHaveAttribute("aria-checked", "true");
    await expect(page.getByTestId("tag-thin")).toHaveAttribute("aria-checked", "true");
    await expect(page.getByTestId("tag-count")).toHaveText("2 chosen");
    await page.getByTestId("submit").click();
    await expect(page.getByTestId("submit-result")).toHaveAttribute("data-state", "sent");
    await expect(page.getByTestId("label-task")).toHaveAttribute("data-schema", "classify@2"); // next one loaded
    await expect(page.getByTestId("tag-lame")).toHaveAttribute("aria-checked", "false"); // fresh draft

    const subs = await submissions(page);
    expect(subs).toHaveLength(1);
    expect(subs[0].payload).toEqual({ tags: ["lame", "thin"] });
  });

  test("Spanish labels come from the project brief", async ({ page }) => {
    await signIn(page, W.standard, "es", { project: PROJECTS.tags });
    await page.getByTestId("start-labeling").click();
    await expect(page.getByTestId("tag-chips").getByRole("checkbox")).toHaveText([/Sano/, /Cojo/, /Flaco/, /Herido/]);
  });

  test("single choice (multi_label false): one tag at a time, submits one tag", async ({ page }) => {
    await patchBrief(page, (l) => { l.project.multi_label = false; });
    await signIn(page, W.standard, "en", { project: PROJECTS.tags });
    await page.getByTestId("start-labeling").click();
    const radios = page.getByTestId("tag-chips").getByRole("radio");
    await expect(radios).toHaveCount(4);
    await page.getByTestId("submit").click();
    await expect(page.getByTestId("submit-hint")).toHaveText("Pick one first.");
    await page.getByTestId("tag-lame").click();
    await page.keyboard.press("3");
    await expect(page.getByTestId("tag-lame")).toHaveAttribute("aria-checked", "false");
    await expect(page.getByTestId("tag-thin")).toHaveAttribute("aria-checked", "true");
    await page.getByTestId("submit").click();
    await expect(page.getByTestId("submit-result")).toHaveAttribute("data-state", "sent");
    expect((await submissions(page))[0].payload).toEqual({ tags: ["thin"] });
  });

  test("classify@1 sends {cls}", async ({ page }) => {
    // The demo API has no classify@1 project: present one, and answer the submit here.
    await patchBrief(page, (l) => { l.schema_version = 1; l.project.multi_label = false; });
    const sent: Record<string, unknown>[] = [];
    await page.route("**/api/v1/tasks/*/submit", (route) => {
      sent.push(route.request().postDataJSON());
      return route.fulfill({ status: 200, json: { label_id: crypto.randomUUID(), task_ref: "t", next_state: "approved" } });
    });
    await signIn(page, W.standard, "en", { project: PROJECTS.tags });
    await page.getByTestId("start-labeling").click();
    await expect(page.getByTestId("label-task")).toHaveAttribute("data-schema", "classify@1");
    await page.getByTestId("tag-healthy").click();
    await page.getByTestId("submit").click();
    await expect(page.getByTestId("submit-result")).toHaveAttribute("data-state", "sent");
    expect(sent).toHaveLength(1);
    expect(sent[0]).toMatchObject({ schema_id: "classify", schema_version: 1, payload: { cls: "healthy" } });
  });

  test("reviewer sees the chosen tags read-only", async ({ page }) => {
    await signIn(page, W.reviewer, "en", { project: PROJECTS.tags });
    await page.getByTestId("start-reviewing").click();
    await expect(page.getByTestId("review-task")).toHaveAttribute("data-schema", "classify@2");
    await expect(page.getByTestId("tag-view")).toBeVisible();
    await expect(page.getByTestId("chosen-healthy")).toHaveText(/Healthy/);
    await expect(page.getByTestId("tag-chips")).toHaveCount(0);
    await page.getByTestId("approve").click();
    await expect(page.getByTestId("submit-result")).toHaveAttribute("data-state", "sent");
  });
});

test.describe("box tool zoom and pan", () => {
  const frame = (page: Page) => page.getByTestId("media");
  const zoomOf = async (page: Page) => Number(await frame(page).getAttribute("data-zoom"));

  test("ctrl+wheel zooms, wheel pans, handles keep their size, boxes stay in source pixels, double-click fits", async ({ page }) => {
    await signIn(page, W.standard);
    await page.getByTestId("start-labeling").click();
    await expect(page.getByTestId("bbox-canvas")).toBeVisible();
    await drawBox(page, [0.05, 0.05], [0.2, 0.2]); // away from the centre, where the zoomed box goes
    // on-screen size of the selected box's corner handle (geometry, not clipped by the frame)
    const handle = { boundingBox: () => page.getByTestId("handle").first().evaluate((g) => {
      const r = g.querySelector("circle")!.getBoundingClientRect();
      return { width: r.width, height: r.height };
    }) };
    const h1 = (await handle.boundingBox())!;

    // zoom 2x around the centre with the button, then check the handle size and source-pixel boxes
    await page.getByTestId("zoom-toggle").click();
    await expect.poll(() => zoomOf(page)).toBeCloseTo(2, 1);
    const h2 = (await handle.boundingBox())!;
    expect(Math.abs(h2.width - h1.width)).toBeLessThan(1.5);

    // ctrl+wheel zooms further at the pointer
    const fb = (await frame(page).boundingBox())!;
    await page.mouse.move(fb.x + fb.width / 2, fb.y + fb.height / 2);
    await page.keyboard.down("Control");
    await page.mouse.wheel(0, -200);
    await page.keyboard.up("Control");
    await expect.poll(() => zoomOf(page)).toBeGreaterThan(2.2);
    const h3 = (await handle.boundingBox())!;
    expect(Math.abs(h3.width - h1.width)).toBeLessThan(1.5);

    // a plain wheel pans while zoomed (zoom unchanged, picture moves)
    const before = await page.locator("[class*=stage]").first().getAttribute("style");
    await page.mouse.wheel(0, 120);
    await expect.poll(() => page.locator("[class*=stage]").first().getAttribute("style")).not.toBe(before);

    // double-click (double tap) goes back to fit
    await page.mouse.dblclick(fb.x + fb.width * 0.9, fb.y + fb.height * 0.15);
    await expect.poll(() => zoomOf(page)).toBe(1);
    await expect(page.getByTestId("box")).toHaveCount(1); // taps never make boxes

    // draw a second box at 2x zoom: the frame centre region maps to the middle of the source image
    await page.getByTestId("zoom-toggle").click();
    await expect.poll(() => zoomOf(page)).toBeCloseTo(2, 1);
    await page.mouse.move(fb.x + fb.width * 0.25, fb.y + fb.height * 0.25);
    await page.mouse.down();
    await page.mouse.move(fb.x + fb.width * 0.5, fb.y + fb.height * 0.5, { steps: 4 });
    await page.mouse.move(fb.x + fb.width * 0.75, fb.y + fb.height * 0.75, { steps: 4 });
    await page.mouse.up();
    await expect(page.getByTestId("box")).toHaveCount(2);
    const { W: AW, H: AH } = await page.evaluate((w) => {
      const h = JSON.parse(localStorage.getItem(`corpus.held.${w}.labeler`)!);
      return { W: h.lease.asset.width as number, H: h.lease.asset.height as number };
    }, W.standard);
    await page.getByTestId("submit").click();
    await expect(page.getByTestId("submit-result")).toHaveAttribute("data-state", "sent");
    const boxes = (await submissions(page))[0].payload!.boxes as { x: number; y: number; w: number; h: number }[];
    const zb = boxes[1];
    // 2x around the centre: frame 25%..75% shows source 37.5%..62.5%
    expect(zb.x / AW).toBeCloseTo(0.375, 1);
    expect(zb.w / AW).toBeCloseTo(0.25, 1);
    expect(zb.y / AH).toBeCloseTo(0.375, 1);
    expect(zb.h / AH).toBeCloseTo(0.25, 1);
  });

  test("blurred thumbnail first, then the work image; the original only after zooming in", async ({ page }) => {
    await page.route("**/api/v1/tasks/claim", async (route) => {
      const r = await route.fetch();
      if (r.status() !== 200) return route.fulfill({ response: r });
      const j = await r.json();
      j.asset.thumb_url = "/api/dev/media/chain-thumb.svg";
      j.asset.work_url = "/api/dev/media/chain-work.svg";
      j.asset.media_url = "/api/dev/media/chain-original.svg";
      return route.fulfill({ response: r, json: j });
    });
    await page.route("**/dev/media/chain-work.svg", async (route) => {
      await new Promise((res) => setTimeout(res, 1500));
      await route.continue();
    });
    const asked: string[] = [];
    page.on("request", (r) => { if (r.url().includes("/dev/media/chain-")) asked.push(r.url().split("/").pop()!); });
    await signIn(page, W.standard);
    await page.getByTestId("start-labeling").click();
    await expect(frame(page)).toHaveAttribute("data-src", "thumb");
    await expect(frame(page)).toHaveAttribute("data-status", "loading");
    await expect(frame(page)).toHaveAttribute("data-src", "main", { timeout: 5_000 });
    await page.waitForTimeout(300);
    expect(asked).toContain("chain-thumb.svg");
    expect(asked).toContain("chain-work.svg");
    expect(asked).not.toContain("chain-original.svg");
    await page.getByTestId("zoom-toggle").click();
    await expect(page.getByTestId("media-original")).toHaveCount(1);
    await expect(frame(page)).toHaveAttribute("data-src", "original");
    expect(asked).toContain("chain-original.svg");
  });

  test("double-tap on a box while zoomed also goes back to fit", async ({ page }) => {
    await signIn(page, W.standard);
    await page.getByTestId("start-labeling").click();
    await expect(page.getByTestId("bbox-canvas")).toBeVisible();
    await drawBox(page, [0.3, 0.3], [0.7, 0.7]);
    await page.getByTestId("zoom-toggle").click();
    await expect.poll(() => zoomOf(page)).toBeCloseTo(2, 1);
    const fb = (await frame(page).boundingBox())!;
    await page.mouse.dblclick(fb.x + fb.width * 0.5, fb.y + fb.height * 0.5); // the centre is inside the box
    await expect.poll(() => zoomOf(page)).toBe(1);
    await expect(page.getByTestId("box")).toHaveCount(1);
  });

  test.describe("touch", () => {
    test.use({ viewport: { width: 400, height: 800 }, hasTouch: true, isMobile: true });

    test("two-finger pinch zooms and never leaves a half-drawn box", async ({ page }) => {
      await signIn(page, W.standard);
      await page.getByTestId("start-labeling").click();
      const c = page.getByTestId("bbox-canvas");
      await expect(c).toBeVisible();
      const b = (await frame(page).boundingBox())!;
      const at = (fx: number, fy: number) => ({ clientX: b.x + b.width * fx, clientY: b.y + b.height * fy });
      const f1 = { pointerId: 11, pointerType: "touch", isPrimary: true, bubbles: true, button: 0 };
      const f2 = { pointerId: 12, pointerType: "touch", isPrimary: false, bubbles: true, button: 0 };
      await c.dispatchEvent("pointerdown", { ...f1, ...at(0.4, 0.5) });
      await c.dispatchEvent("pointermove", { ...f1, ...at(0.38, 0.5) });
      await c.dispatchEvent("pointerdown", { ...f2, ...at(0.6, 0.5) });
      for (const s of [1, 2, 3]) {
        await c.dispatchEvent("pointermove", { ...f1, ...at(0.4 - 0.08 * s, 0.5) });
        await c.dispatchEvent("pointermove", { ...f2, ...at(0.6 + 0.08 * s, 0.5) });
      }
      await c.dispatchEvent("pointerup", { ...f2, ...at(0.84, 0.5) });
      await c.dispatchEvent("pointerup", { ...f1, ...at(0.16, 0.5) });
      await expect.poll(() => zoomOf(page)).toBeGreaterThan(2);
      await expect(page.getByTestId("box")).toHaveCount(0);
      // a normal one-finger drag still draws
      await c.dispatchEvent("pointerdown", { ...f1, ...at(0.3, 0.3) });
      await c.dispatchEvent("pointermove", { ...f1, ...at(0.5, 0.5) });
      await c.dispatchEvent("pointerup", { ...f1, ...at(0.6, 0.6) });
      await expect(page.getByTestId("box")).toHaveCount(1);
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(400);
    });

    test("thumb zone: class chips, Skip and Submit sit in the bottom third", async ({ page }) => {
      await signIn(page, W.standard);
      await page.getByTestId("start-labeling").click();
      await expect(page.getByTestId("bbox-canvas")).toBeVisible();
      for (const id of ["submit", "skip", "class-cow", "open-instructions"]) {
        const bb = (await page.getByTestId(id).boundingBox())!;
        expect(bb.y, id).toBeGreaterThan(800 * 2 / 3 - 1);
        expect(bb.height, id).toBeGreaterThanOrEqual(48);
      }
    });
  });
});

test.describe("instructions drawer", () => {
  test("opens by itself on the first task of a project, once; picture cards come first", async ({ page }) => {
    await patchBrief(page, (l) => { l.project.class_examples = EX; });
    await signIn(page, W.standard, "en", { instructions: "fresh" });
    await page.getByTestId("start-labeling").click();
    const drawer = page.getByTestId("instructions");
    await expect(drawer).toBeVisible();
    await expect(drawer.getByRole("heading", { name: "Pasture counts" })).toBeVisible();
    // pictures first: "this is" / "this is not" cards, then the markdown
    const cow = drawer.getByTestId("example-card-cow");
    await expect(cow).toContainText("This is Cow");
    await expect(cow).toContainText("This is not Cow");
    await expect(cow.getByRole("img")).toHaveCount(3);
    const md = drawer.getByTestId("markdown");
    await expect(md).toContainText("Draw one box around each animal you can see.");
    await expect(md.locator("strong").first()).toHaveText("each");
    const cardY = (await cow.boundingBox())!.y, mdY = (await md.boundingBox())!.y;
    expect(cardY).toBeLessThan(mdY);
    await drawer.getByTestId("instructions-done").click();
    await expect(drawer).toBeHidden();

    // not again: reload resumes the task, skip claims the next one
    await page.reload();
    await expect(page.getByTestId("bbox-canvas")).toBeVisible();
    await expect(drawer).toBeHidden();
    await skipTask(page);
    await expect(page.getByTestId("bbox-canvas")).toBeVisible();
    await page.waitForTimeout(300);
    await expect(drawer).toBeHidden();
    // one tap away
    await page.getByTestId("open-instructions").click();
    await expect(drawer).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(drawer).toBeHidden();
  });

  test("a new config version shows them again; raw HTML in instructions is shown as text", async ({ page }) => {
    let version = 1;
    await patchBrief(page, (l) => {
      l.project.config_version = version;
      l.project.instructions_md = "Look **closely**.\n\n<img src=x onerror=\"window.pwnedA=1\"><script>window.pwnedB=2</script>";
    });
    await signIn(page, W.standard, "en", { instructions: "fresh" });
    await page.getByTestId("start-labeling").click();
    const drawer = page.getByTestId("instructions");
    await expect(drawer).toBeVisible();
    await expect(drawer.getByTestId("markdown")).toContainText("<script>window.pwnedB=2</script>");
    expect(await page.evaluate(() => { const w = window as unknown as Record<string, unknown>; return [w.pwnedA ?? null, w.pwnedB ?? null]; })).toEqual([null, null]);
    await expect(drawer.getByTestId("markdown").locator("img, script")).toHaveCount(0);
    await drawer.getByTestId("instructions-done").click();
    version = 2;
    await skipTask(page);   // the task fetched ahead still carries the old brief (config_version 1)
    await expect(page.getByTestId("bbox-canvas")).toBeVisible();
    await skipTask(page);   // the next claim is a fresh one: new config version, so the drawer shows again
    await expect(drawer).toBeVisible();
  });
});

test.describe("submit end states and the confirm sheet", () => {
  test("empty box submit asks in a bottom sheet (not window.confirm)", async ({ page }) => {
    page.on("dialog", () => { throw new Error("native dialog shown"); });
    await signIn(page, W.standard);
    await page.getByTestId("start-labeling").click();
    await expect(page.getByTestId("bbox-canvas")).toBeVisible();
    await page.getByTestId("submit").click();
    const sheet = page.getByTestId("confirm-sheet");
    await expect(sheet).toBeVisible();
    await expect(sheet).toContainText("Send with no boxes?");
    await sheet.getByTestId("confirm-cancel").click();
    await expect(sheet).toBeHidden();
    expect(await submissions(page)).toHaveLength(0);
    await page.getByTestId("submit").click();
    await sheet.getByTestId("confirm-ok").click();
    await expect(page.getByTestId("submit-result")).toHaveAttribute("data-state", "sent");
    expect((await submissions(page))[0].payload).toEqual({ boxes: [] });
  });

  test("offline submit ends in \"Saved on your phone, will send\"", async ({ page, context }) => {
    await signIn(page, W.standard);
    await page.getByTestId("start-labeling").click();
    await expect(page.getByTestId("bbox-canvas")).toBeVisible();
    await drawBox(page, [0.2, 0.2], [0.5, 0.5]);
    await context.setOffline(true);
    await page.getByTestId("submit").click();
    const r = page.getByTestId("submit-result");
    await expect(r).toHaveAttribute("data-state", "saved");
    await expect(r).toContainText("Saved on your phone, will send");
    await context.setOffline(false);
    await expect(page.getByTestId("pending-badge")).toHaveCount(0, { timeout: 15_000 });
  });

  test("a refused answer ends in \"Not accepted: why\" and keeps the work", async ({ page }) => {
    await signIn(page, W.standard);
    await page.getByTestId("start-labeling").click();
    await expect(page.getByTestId("bbox-canvas")).toBeVisible();
    await drawBox(page, [0.2, 0.2], [0.5, 0.5]);
    await page.route("**/api/v1/tasks/*/submit", (route) => route.fulfill({
      status: 422, contentType: "application/json",
      json: { error: { code: "INVALID_PAYLOAD", message: "\"horse\" is not a class of this project" } },
    }));
    await page.getByTestId("submit").click();
    const r = page.getByTestId("submit-result");
    await expect(r).toHaveAttribute("data-state", "rejected");
    await expect(r).toContainText("Not accepted: This answer does not fit this project's rules.");
    await expect(r).toContainText("INVALID_PAYLOAD");
    await expect(page.getByTestId("box")).toHaveCount(1);
  });

  test("a saved answer refused later stays on screen as \"Not accepted\" until dismissed", async ({ page, context }) => {
    await signIn(page, W.standard);
    await page.getByTestId("start-labeling").click();
    await expect(page.getByTestId("bbox-canvas")).toBeVisible();
    await drawBox(page, [0.2, 0.2], [0.5, 0.5]);
    await context.setOffline(true);
    await page.getByTestId("submit").click();
    await expect(page.getByTestId("submit-result")).toHaveAttribute("data-state", "saved");
    await page.route("**/api/v1/tasks/*/submit", (route) => route.fulfill({
      status: 422, contentType: "application/json",
      json: { error: { code: "INVALID_PAYLOAD", message: "payload does not match schema" } },
    }));
    await context.setOffline(false);
    const banner = page.getByTestId("sync-refused");
    await expect(banner).toBeVisible({ timeout: 15_000 });
    await expect(banner).toContainText("Not accepted");
    await expect(banner).toContainText("INVALID_PAYLOAD");
    await page.waitForTimeout(11_000); // longer than any toast
    await expect(banner).toBeVisible();
    await banner.getByRole("button").click();
    await expect(banner).toHaveCount(0);
  });

  test("demo banner shows in demo mode", async ({ page }) => {
    await signIn(page, W.standard);
    await expect(page.getByTestId("demo-banner")).toBeVisible();
  });
});
