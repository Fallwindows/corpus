import type { APIRequestContext, Page } from "@playwright/test";

export const FAKE_API = process.env.FAKE_API_URL || "http://127.0.0.1:16810";
export const W = {
  trial: "11111111-1111-4111-8111-111111111111",
  standard: "22222222-2222-4222-8222-222222222222",
  reviewer: "33333333-3333-4333-8333-333333333333",
  probation: "44444444-4444-4444-8444-444444444444",
  flagged: "55555555-5555-4555-8555-555555555555",
  cut_off: "66666666-6666-4666-8666-666666666666",
  trial_failed: "77777777-7777-4777-8777-777777777777",
};

export async function resetApi(request: APIRequestContext) {
  const r = await request.post(`${FAKE_API}/dev/reset`);
  if (!r.ok()) throw new Error(`fake API reset failed: ${r.status()}`);
}

/** The demo projects (lib/demo/fakeApi.ts): bbox "Pasture counts" and classify@2 "Herd health tags". */
export const PROJECTS = {
  bbox: "00000000-0000-4000-8000-000000000001",
  tags: "00000000-0000-4000-8000-000000000002",
  single: "00000000-0000-4000-8000-000000000003",
};

/**
 * Sign in through the dev sign-in form (the real UI path). By default the project instructions are
 * marked as already seen, so the auto-opening drawer does not cover the task; pass
 * `{ instructions: "fresh" }` to see the first-task behaviour.
 */
export async function signIn(page: Page, workerId: string, lang: "en" | "es" = "en",
  opts: { instructions?: "seen" | "fresh"; project?: string } = {}) {
  await page.goto("/signin");
  await page.evaluate(({ l, w, seen, projects, project }) => {
    localStorage.setItem("corpus.lang", l);
    for (const p of projects) {
      const k = `corpus.instructions.${w}.${p}.v1`;
      if (seen) localStorage.setItem(k, "seen"); else localStorage.removeItem(k);
    }
    if (project) localStorage.setItem("corpus.projectId", project);
  }, { l: lang, w: workerId, seen: opts.instructions !== "fresh", projects: Object.values(PROJECTS), project: opts.project });
  await page.reload();
  await page.getByTestId("worker-input").fill(workerId);
  await page.getByTestId("signin").click();
  await page.waitForURL("**/home");
}

/**
 * Skip the open task: Skip opens the reason chips, one tap on a chip sends it. (On an expired task the
 * same button is "Next" and opens nothing.)
 */
export async function skipTask(page: Page, reason: "cant_see" | "not_sure" | "image_broken" | "other" = "other") {
  await page.getByTestId("skip").click();
  const chip = page.getByTestId(`skip-${reason}`);
  if (await chip.isVisible({ timeout: 800 }).catch(() => false)) await chip.click();
}

/** Drag on the bbox canvas from/to fractions of its size, with the mouse. */
export async function drawBox(page: Page, from: [number, number], to: [number, number]) {
  const c = page.getByTestId("bbox-canvas");
  const b = (await c.boundingBox())!;
  await page.mouse.move(b.x + b.width * from[0], b.y + b.height * from[1]);
  await page.mouse.down();
  await page.mouse.move(b.x + b.width * ((from[0] + to[0]) / 2), b.y + b.height * ((from[1] + to[1]) / 2), { steps: 4 });
  await page.mouse.move(b.x + b.width * to[0], b.y + b.height * to[1], { steps: 4 });
  await page.mouse.up();
}

/** Scroll the onboarding practice photo to the middle of the screen (clear of the sticky bars). */
export async function centerCanvas(page: Page) {
  await page.getByTestId("practice-canvas").evaluate((el) => el.scrollIntoView({ block: "center" }));
  await page.waitForTimeout(100);
}
