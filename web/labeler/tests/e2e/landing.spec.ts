import { expect, test } from "@playwright/test";

// The public landing page is the front page; its account buttons lead to sign-in.
test.describe("landing page", () => {
  test.use({ storageState: { cookies: [], origins: [] } });

  test("/ shows the landing page to signed-out visitors and Sign in leads to /signin", async ({ page }) => {
    await page.goto("/");
    await expect(page).toHaveURL(/\/$/);
    await expect(page.getByRole("heading", { level: 1 })).toContainText("Get paid for");
    await page.locator(".nav-signin").first().click();
    await expect(page).toHaveURL(/\/signin/);
  });
});
