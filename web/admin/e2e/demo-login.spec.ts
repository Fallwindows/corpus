import { expect, test } from "@playwright/test";

// Demo-mode only (E2E_DEMO=1): the admin / admin account.
test.describe("demo sign-in", () => {
  test.skip(process.env.E2E_DEMO !== "1", "demo mode only");
  test.use({ storageState: { cookies: [], origins: [] } });

  test("signed-out visitors are sent to sign-in and the API refuses them", async ({ page, request }) => {
    await page.goto("/disputes");
    await expect(page).toHaveURL(/\/signin\?next=%2Fdisputes/);
    const r = await request.get("/api/admin/disputes");
    expect(r.status()).toBe(401);
  });

  test("wrong password shows an error; admin / admin signs in and returns to the page", async ({ page }) => {
    await page.goto("/disputes");
    await page.getByTestId("demo-username").fill("admin");
    await page.getByTestId("demo-password").fill("nope");
    await page.getByTestId("demo-signin").click();
    await expect(page.getByRole("alert")).toBeVisible();
    await page.getByTestId("demo-password").fill("admin");
    await page.getByTestId("demo-signin").click();
    await expect(page).toHaveURL(/\/disputes$/);
    await page.getByTestId("demo-signout").click();
    await expect(page).toHaveURL(/\/signin/);
  });
});
