import { expect, test } from "@playwright/test";

// Demo mode only: the project routes are served by the in-memory fake (src/lib/demo/fakeApi.ts).
const DEMO = process.env.E2E_DEMO === "1";
const API = "http://127.0.0.1:16822/api";
// 1x1 PNG
const PNG = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==", "base64");

test.skip(!DEMO, "demo API");
test.beforeEach(async ({ request }) => { await request.post(`${API}/__dev/reset`); });

test("creates a classification project with classes, instructions and an example image", async ({ page }) => {
  await page.goto("/projects");
  await expect(page.getByRole("heading", { name: "Projects", exact: true })).toBeVisible();
  await expect(page.getByTestId("vendor-group")).toHaveCount(1);
  await page.getByTestId("new-project").click();

  await page.getByTestId("pj-name").fill("Water troughs");
  await page.getByTestId("pj-vendor").fill("Field Partners");
  await page.getByTestId("pj-type").selectOption("classification");
  await page.getByTestId("pj-multi").selectOption("single");
  await expect(page.getByTestId("pj-comparer")).toContainText("classify_exact");

  // saving with no classes is refused client-side
  await page.getByTestId("pj-save").click();
  await expect(page.getByText("A classification project needs at least two classes.")).toBeVisible();

  await page.getByTestId("class-add").click();
  await page.getByTestId("class-en-0").fill("Full");
  await page.getByTestId("class-es-0").fill("Lleno");
  await expect(page.getByTestId("class-id-0")).toHaveValue("full");
  await page.getByTestId("class-add").click();
  await page.getByTestId("class-en-1").fill("Empty");
  await page.getByTestId("class-es-1").fill("Vacío");
  await page.getByRole("button", { name: /Move up: Empty/ }).click();
  await expect(page.getByTestId("class-en-0")).toHaveValue("Empty");

  await page.getByTestId("pj-instructions").fill("# Troughs\n\nPick **Full** when water reaches the line.");
  await expect(page.getByRole("heading", { name: "Troughs", level: 3 })).toBeVisible(); // live preview
  await expect(page.locator(".preview strong")).toHaveText("Full");

  await page.getByTestId("pj-save").click();
  await expect(page).toHaveURL(/\/projects\/[0-9a-f-]+\?created=1/);
  await expect(page.getByTestId("created-note")).toContainText("Draft");
  await expect(page.getByTestId("pj-type")).toBeDisabled(); // immutable after create
  await expect(page.getByTestId("pj-comparer")).toContainText("classify_exact");
  await expect(page.getByTestId("status-note")).toContainText("hands out no work");

  // example image through the presigned class-examples route
  await page.getByTestId("ex-file-empty-positive").setInputFiles({ name: "empty.png", mimeType: "image/png", buffer: PNG });
  await expect(page.getByTestId("ex-item-empty-positive")).toHaveCount(1);
  await expect(page.getByTestId("ex-item-empty-positive").locator("img")).toBeVisible();
  await page.getByTestId("ex-file-empty-positive").setInputFiles({ name: "bad.gif", mimeType: "image/gif", buffer: PNG });
  await expect(page.getByTestId("ex-err-empty")).toContainText("Only JPEG, PNG or WebP");

  // the new project shows in the list under its vendor
  await page.goto("/projects");
  await expect(page.getByRole("heading", { name: /Field Partners/ })).toBeVisible();
  await expect(page.getByRole("link", { name: "Water troughs" })).toBeVisible();
});

test("a class in use cannot be removed (CLASS_IN_USE), and can be put back", async ({ page }) => {
  await page.goto("/projects");
  await page.getByRole("link", { name: "Herd health tags" }).click();
  await expect(page.getByTestId("class-list")).toBeVisible();
  await expect(page.getByTestId("class-id-0")).toHaveValue("healthy");
  await expect(page.getByTestId("class-id-0")).toHaveAttribute("readonly", "");
  await page.getByTestId("class-remove-0").click(); // "healthy" is named by labels in the demo
  await page.getByTestId("pj-save").click();
  await expect(page.getByTestId("project-banner")).toContainText("Class “healthy” cannot be removed");
  await page.getByTestId("restore-class").click();
  await expect(page.getByTestId("class-id-0")).toHaveValue("healthy");

  // a class nothing uses can go; trial size is locked on an active project
  await expect(page.getByTestId("pj-trial")).toBeDisabled();
  await page.getByTestId("class-remove-3").click(); // "injured"
  await page.getByTestId("pj-save").click();
  await expect(page.getByTestId("project-banner")).toContainText("Saved. Config version is now 2.");
  await expect(page.getByTestId("class-list").locator("li")).toHaveCount(3);

  // archiving asks for confirmation and spells out the consequence
  await page.getByTestId("pj-status-archived").click();
  await page.getByTestId("pj-save").click();
  await expect(page.getByTestId("status-confirm")).toContainText("Review and recheck tasks are still served");
  await page.getByTestId("status-confirm-ok").click();
  await expect(page.getByTestId("project-banner")).toContainText("Saved");
  await expect(page.getByTestId("pj-status-draft")).toHaveCount(0); // never back to draft
});

test("gold upload: per-file validation errors, then presigned PUTs", async ({ page }) => {
  await page.goto("/projects");
  await page.getByRole("link", { name: "Herd health tags" }).click();
  await page.getByTestId("gold-files").setInputFiles([
    { name: "a.png", mimeType: "image/png", buffer: PNG },
    { name: "b.png", mimeType: "image/png", buffer: PNG },
    { name: "notes.txt", mimeType: "text/plain", buffer: Buffer.from("x") },
  ]);
  await expect(page.getByTestId("gold-item")).toHaveCount(3);
  await expect(page.getByTestId("gold-item").nth(2)).toContainText("Only JPEG, PNG or WebP");
  await page.getByTestId("gold-item").first().getByLabel("Healthy").check();
  await page.getByTestId("gold-upload").click(); // second file has no answer yet
  await expect(page.getByTestId("gold-item").first().getByTestId("gold-state")).toHaveText("Uploaded");
  await expect(page.getByTestId("gold-item").nth(1).getByTestId("gold-error")).toContainText("Pick the class");
  await expect(page.getByTestId("gold-summary")).toContainText("1 uploaded, 2 failed");
});

test("400px: project list shows cards, nothing scrolls sideways", async ({ page }) => {
  await page.setViewportSize({ width: 400, height: 800 });
  await page.goto("/projects");
  await expect(page.getByTestId("project-row").first()).toBeVisible();
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  expect(overflow).toBeLessThanOrEqual(0);
  await expect(page.getByTestId("project-row").first().locator("td").first()).toHaveCSS("display", "flex");
  await page.getByRole("link", { name: "Pasture counts" }).click();
  await expect(page.getByTestId("class-list")).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)).toBeLessThanOrEqual(0);
});
