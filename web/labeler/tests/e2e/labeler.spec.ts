import { expect, test, type Page, type Request } from "@playwright/test";
import { drawBox, FAKE_API, resetApi, signIn, W, skipTask } from "./helpers";

interface Sub { op: string; worker_id: string; key: string; task_ref: string; replayed: boolean; payload?: { boxes: Record<string, unknown>[] } }

async function submissions(page: Page): Promise<Sub[]> {
  return (await page.request.get(`${FAKE_API}/dev/submissions`)).json();
}

/** Records every submit/decide attempt that left the page (incl. ones that failed offline). */
function recordMutations(page: Page) {
  const seen: { url: string; key: string | null; body: string | null; failed?: string }[] = [];
  const byReq = new Map<Request, number>();
  page.on("request", (r) => {
    if (r.method() === "POST" && /\/api\/v1\/(tasks|reviews)\/t[0-9a-f]+\/(submit|decide|release)$/.test(r.url())) {
      byReq.set(r, seen.push({ url: r.url(), key: r.headers()["idempotency-key"] ?? null, body: r.postData() }) - 1);
    }
  });
  page.on("requestfailed", (r) => {
    const i = byReq.get(r);
    if (i !== undefined) seen[i].failed = r.failure()?.errorText ?? "failed";
  });
  return seen;
}

test.beforeEach(async ({ request }) => { await resetApi(request); });

test("sign in, claim, draw a box, submit", async ({ page }) => {
  const sent = recordMutations(page);
  await signIn(page, W.standard);
  await expect(page.getByTestId("status-card")).toContainText("Labeler");
  await page.getByTestId("start-labeling").click();
  await expect(page.getByTestId("bbox-canvas")).toBeVisible();
  await expect(page.getByTestId("lease-timer")).toBeVisible();

  // Class chips come from the lease (demo project: Cow, Calf), not a hard-coded list.
  if (process.env.DEMO_E2E_USER) {
    await expect(page.getByTestId("class-chips").getByRole("radio")).toHaveText([/Cow/, /Calf/]);
    await expect(page.getByTestId("class-horse")).toHaveCount(0);
  }
  await page.getByTestId("class-calf").click();
  await drawBox(page, [0.2, 0.3], [0.6, 0.8]);
  await expect(page.getByTestId("box")).toHaveCount(1);
  await page.getByTestId("submit").click();
  await expect(page.getByTestId("submit-result")).toHaveAttribute("data-state", "sent");
  await expect(page.getByTestId("submit-result")).toContainText("Sent");
  await expect(page.getByTestId("bbox-canvas")).toBeVisible(); // next task claimed

  const subs = await submissions(page);
  expect(subs).toHaveLength(1);
  expect(subs[0].worker_id).toBe(W.standard);
  expect(subs[0].key).toBe(sent[0].key);
  const [b] = subs[0].payload!.boxes;
  expect(Object.keys(b).sort()).toEqual(["cls", "h", "w", "x", "y"]);
  expect(b.cls).toBe("calf");
  expect(b.w as number).toBeGreaterThan(100); // source-pixel coordinates, not CSS pixels
});

test("offline submit is queued in IndexedDB and resent with the SAME Idempotency-Key when back online", async ({ page, context }) => {
  const sent = recordMutations(page);
  await signIn(page, W.standard);
  await page.getByTestId("start-labeling").click();
  await expect(page.getByTestId("bbox-canvas")).toBeVisible();
  await drawBox(page, [0.1, 0.1], [0.5, 0.5]);

  await context.setOffline(true);
  await page.getByTestId("submit").click();
  await expect(page.getByTestId("pending-badge")).toContainText("1 waiting to sync");
  await expect(page.getByTestId("offline-badge")).toBeVisible();
  expect(sent).toHaveLength(1);
  expect(sent[0].failed).toBeTruthy();
  expect(await submissions(page)).toHaveLength(0);

  // The entry is durable: it is in IndexedDB with the key that was sent.
  const stored = await page.evaluate(() => new Promise<{ key: string }[]>((resolve, reject) => {
    const open = indexedDB.open("corpus-labeler");
    open.onsuccess = () => {
      const req = open.result.transaction("outbox").objectStore("outbox").getAll();
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    };
    open.onerror = () => reject(open.error);
  }));
  expect(stored.map((e) => e.key)).toEqual([sent[0].key]);

  await context.setOffline(false);
  await expect(page.getByTestId("pending-badge")).toHaveCount(0, { timeout: 15_000 });

  const delivered = sent.filter((x) => !x.failed);
  expect(delivered.length).toBeGreaterThanOrEqual(1);
  // every attempt carried the same key and byte-identical body
  expect(new Set(sent.map((x) => x.key))).toEqual(new Set([sent[0].key]));
  expect(new Set(sent.map((x) => x.body))).toEqual(new Set([sent[0].body]));
  const subs = await submissions(page);
  expect(subs.filter((s) => !s.replayed)).toHaveLength(1);
  expect(subs[0].key).toBe(sent[0].key);
});

test("503 + Retry-After is retried inline with the same key", async ({ page }) => {
  const sent = recordMutations(page);
  await signIn(page, W.standard);
  await page.getByTestId("start-labeling").click();
  await drawBox(page, [0.3, 0.3], [0.7, 0.7]);
  await page.request.post(`${FAKE_API}/dev/fail-next?op=submit&n=1`);
  await page.getByTestId("submit").click();
  await expect(page.getByTestId("submit-result")).toHaveAttribute("data-state", "sent", { timeout: 15_000 });
  expect(sent).toHaveLength(2);
  expect(sent[0].key).toBe(sent[1].key);
  expect(await submissions(page)).toHaveLength(1);
});

test("409 lease lost shows a message and claims the next task", async ({ page }) => {
  await signIn(page, W.standard);
  await page.getByTestId("start-labeling").click();
  await expect(page.getByTestId("bbox-canvas")).toBeVisible();
  // Corrupt the locally held lease token, then reload: the app resumes the task with a stale token.
  await page.evaluate((w) => {
    const k = `corpus.held.${w}.labeler`;
    const h = JSON.parse(localStorage.getItem(k)!);
    h.lease.lease_token += 1000;
    localStorage.setItem(k, JSON.stringify(h));
  }, W.standard);
  await page.reload();
  await drawBox(page, [0.3, 0.3], [0.7, 0.7]);
  await page.getByTestId("submit").click();
  await expect(page.getByTestId("submit-result")).toHaveAttribute("data-state", "rejected");
  await expect(page.getByTestId("submit-result")).toContainText("no longer yours");
  await expect(page.getByTestId("bbox-canvas")).toBeVisible();
});

test("trial worker sees progress; reviewer approves and rejects with a reason", async ({ page }) => {
  await signIn(page, W.trial);
  await expect(page.getByTestId("trial-progress")).toHaveText("37 / 100");

  await signIn(page, W.reviewer);
  await page.getByTestId("start-reviewing").click();
  await expect(page.getByTestId("review-task")).toBeVisible();
  await expect(page.getByTestId("box")).toHaveCount(2);
  await page.getByTestId("reject").click();
  await page.getByTestId("reject-confirm").click();
  await expect(page.getByTestId("reject-error")).toHaveText("Pick a reason.");
  await page.getByTestId("chip-wrong_class").click();
  await page.getByTestId("reject-note").fill("Box 2 is a cow, not a calf");
  await page.getByTestId("reject-confirm").click();
  await expect(page.getByTestId("submit-result")).toHaveAttribute("data-state", "sent");
  await expect(page.getByTestId("review-task")).toBeVisible();
  await page.getByTestId("approve").click();
  await expect.poll(async () => (await submissions(page)).length).toBe(2);
  const subs = await submissions(page);
  expect(subs.map((s) => s.op)).toEqual(["decide", "decide"]);
  expect(subs.map((s) => (s as unknown as { decision: string }).decision)).toEqual(["reject", "approve"]);
  expect((subs[0] as unknown as { reason: string }).reason).toBe("wrong_class: Box 2 is a cow, not a calf");
  expect(new Set(subs.map((s) => s.key)).size).toBe(2); // one key per action
});

test("Spanish toggle and keyboard shortcuts", async ({ page }) => {
  await signIn(page, W.standard);
  await page.getByTestId("lang-toggle").click();
  await expect(page.getByTestId("start-labeling")).toHaveText("Empezar a etiquetar");
  await page.getByTestId("start-labeling").click();
  await drawBox(page, [0.2, 0.2], [0.5, 0.5]);
  await page.keyboard.press("2"); // class 2 of the project = calf (Becerro), applied to the selected box
  await expect(page.getByText("Cuadro 1 · Becerro")).toBeVisible();
  await page.keyboard.press("Delete");
  await expect(page.getByTestId("box")).toHaveCount(0);
  await page.keyboard.press("Control+z");
  await expect(page.getByTestId("box")).toHaveCount(1);
});

test.describe("phone (360 px, touch)", () => {
  test.use({ viewport: { width: 360, height: 740 }, hasTouch: true, isMobile: true });

  test("draw a box with touch pointer events; taps don't create boxes; no horizontal scroll", async ({ page }) => {
    await signIn(page, W.standard);
    await page.getByTestId("start-labeling").click();
    const c = page.getByTestId("bbox-canvas");
    await expect(c).toBeVisible();
    const b = (await c.boundingBox())!;
    expect(b.width).toBeLessThanOrEqual(360);
    const at = (fx: number, fy: number) => ({ clientX: b.x + b.width * fx, clientY: b.y + b.height * fy });
    const touch = { pointerId: 7, pointerType: "touch", isPrimary: true, bubbles: true, button: 0 };
    await c.dispatchEvent("pointerdown", { ...touch, ...at(0.2, 0.2) });
    await c.dispatchEvent("pointermove", { ...touch, ...at(0.4, 0.4) });
    await c.dispatchEvent("pointermove", { ...touch, ...at(0.6, 0.7) });
    await c.dispatchEvent("pointerup", { ...touch, ...at(0.6, 0.7) });
    await expect(page.getByTestId("box")).toHaveCount(1);
    await c.dispatchEvent("pointerdown", { ...touch, ...at(0.9, 0.9) });
    await c.dispatchEvent("pointerup", { ...touch, ...at(0.9, 0.9) });
    await expect(page.getByTestId("box")).toHaveCount(1);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(360);
    await page.getByRole("button", { name: /Delete box 1/ }).click();
    await expect(page.getByTestId("box")).toHaveCount(0);
  });
});

test("installable PWA: manifest + service worker that leaves /api alone", async ({ page }) => {
  const m = await (await page.request.get("/manifest.webmanifest")).json();
  expect(m.display).toBe("standalone");
  expect(m.icons.map((i: { sizes: string }) => i.sizes)).toEqual(expect.arrayContaining(["192x192", "512x512"]));
  for (const i of m.icons) expect((await page.request.get(i.src)).ok()).toBe(true);
  await signIn(page, W.standard);
  const scope = await page.evaluate(async () => (await navigator.serviceWorker.ready).scope);
  expect(scope).toBe(new URL("/", page.url()).href);
});

test("lease expiry: countdown warns, then the task is disabled and offers the next one", async ({ page }) => {
  await page.request.post(`${FAKE_API}/dev/lease-ttl?seconds=3`);
  await signIn(page, W.standard);
  await page.getByTestId("start-labeling").click();
  await expect(page.getByTestId("lease-warning")).toBeVisible();
  await expect(page.getByTestId("expired")).toBeVisible({ timeout: 8_000 });
  await expect(page.getByTestId("submit")).toHaveCount(0);
  await page.request.post(`${FAKE_API}/dev/lease-ttl?seconds=600`);
  await page.getByTestId("expired").getByRole("button").click();
  await expect(page.getByTestId("submit")).toBeVisible();
  expect(await submissions(page)).toHaveLength(0);
});

test("a media load failure blocks labeling until a retry succeeds", async ({ page }) => {
  await signIn(page, W.standard);
  await page.route("**/dev/media/**", (r) => r.abort("internetdisconnected"));
  await page.getByTestId("start-labeling").click();
  await expect(page.getByTestId("media-error")).toBeVisible();
  await expect(page.getByTestId("submit")).toBeDisabled();
  await expect(page.getByTestId("bbox-canvas")).toHaveCount(0);
  await page.unroute("**/dev/media/**");
  await page.getByTestId("media-error").getByRole("button").click();
  await expect(page.getByTestId("media")).toHaveAttribute("data-status", "ok");
  await expect(page.getByTestId("submit")).toBeEnabled();
  await expect(page.getByTestId("bbox-canvas")).toBeVisible();
});

test("video tasks show a protected player and a note; only skipping is offered", async ({ page }) => {
  await signIn(page, W.standard);
  await page.getByTestId("start-labeling").click();
  const v = page.getByTestId("video");
  // Skip forward until the playable video task comes up (released tasks go to the back of the queue).
  await expect(async () => {
    if (!(await v.count())) {
      await skipTask(page);
    }
    await expect(v).toBeVisible({ timeout: 1_500 });
  }).toPass({ timeout: 30_000 });
  await expect(v).toBeVisible();
  await expect(v).toHaveAttribute("controlslist", /nodownload/);
  await expect(page.getByTestId("video-note")).toBeVisible();
  await expect(page.getByTestId("submit")).toHaveCount(0);
  await expect(page.getByTestId("media")).toHaveAttribute("data-status", "ok");
});

test("app shell reopens offline after the first visit (service worker)", async ({ page, context }) => {
  await signIn(page, W.standard);
  await page.evaluate(async () => { await navigator.serviceWorker.ready; });
  await expect.poll(() => page.evaluate(async () => {
    const c = await caches.open("corpus-shell-v3");
    return (await c.keys()).filter((r) => r.url.includes("/_next/static/")).length;
  })).toBeGreaterThan(3);
  await context.setOffline(true);
  await page.reload();
  await expect(page.getByRole("link", { name: /Corpus/ })).toBeVisible();
  await expect(page.getByText("No connection. Check your signal and try again.")).toBeVisible();
  await context.setOffline(false);
});

test.describe("phone (375 px) offline badges", () => {
  test.use({ viewport: { width: 375, height: 812 }, hasTouch: true, isMobile: true });
  for (const lang of ["en", "es"] as const) {
    test(`pending + offline badges fit the top bar (${lang})`, async ({ page, context }) => {
      await signIn(page, W.standard, lang);
      await page.getByTestId("start-labeling").click();
      await expect(page.getByTestId("media")).toHaveAttribute("data-status", /ok|placeholder/);
      await drawBox(page, [0.2, 0.2], [0.6, 0.6]);
      await expect(page.getByTestId("box")).toHaveCount(1);
      await context.setOffline(true);
      await page.getByTestId("submit").click();
      await expect(page.getByTestId("pending-badge")).toBeVisible();
      await expect(page.getByTestId("offline-badge")).toBeVisible();
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(375);
      const lt = (await page.getByTestId("lang-toggle").boundingBox())!;
      const pb = (await page.getByTestId("pending-badge").boundingBox())!;
      expect(pb.x + pb.width).toBeLessThanOrEqual(lt.x);
      expect(lt.x + lt.width).toBeLessThanOrEqual(375);
      await page.screenshot({ path: `docs/screenshots/offline-pending-${lang}-375.png` });
      await context.setOffline(false);
      await expect(page.getByTestId("pending-badge")).toHaveCount(0, { timeout: 15_000 });
    });
  }
});

test("cut-off worker cannot claim", async ({ page }) => {
  await signIn(page, W.cut_off);
  await expect(page.getByTestId("start-labeling")).toHaveCount(0);
  await page.goto("/label");
  await expect(page.getByTestId("error")).toContainText("does not allow");
});
