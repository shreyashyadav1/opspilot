import AxeBuilder from "@axe-core/playwright";
import { expect, test } from "@playwright/test";

import { mockApi } from "./mock-api";

// On a phone the decision panel follows the diagnosis and its evidence, below the first screen.
test.describe("a held decision on a phone", () => {
  test.use({ viewport: { width: 390, height: 844 } });

  test("is one tap away, and approving stays a deliberate press", async ({ page }) => {
    const api = await mockApi(page);
    await page.goto("/investigations/inv-0007");

    const heading = page.getByRole("heading", { name: "Approve the rollback of orders?" });
    const approve = page.getByRole("button", { name: "Approve rollback" });
    // Chrome puts a space before the visually hidden colon.
    const bar = page.getByRole("link", {
      name: /^Waiting for your decision ?: Approve the rollback of orders\?$/,
    });

    await expect(heading).toBeAttached();
    await expect(approve).not.toBeInViewport();
    // The bar says what is waiting, whole and inside the viewport, clear of its bottom edge.
    await expect(bar).toBeInViewport({ ratio: 1 });
    const box = await bar.boundingBox();
    expect(box!.y + box!.height).toBeLessThanOrEqual(844 - 12);
    // It only navigates, it holds still when motion is reduced (as this config asks), and it
    // comes after the trail in the focus order, as it is drawn: at the bottom.
    await expect(bar.getByRole("button")).toHaveCount(0);
    await expect(bar).toHaveCSS("transition-duration", "0s");
    const afterTrail = await bar.evaluate((link) => {
      const trail = document.getElementById("timeline-title")!;
      return Boolean(trail.compareDocumentPosition(link) & Node.DOCUMENT_POSITION_FOLLOWING);
    });
    expect(afterTrail).toBe(true);
    const { violations } = await new AxeBuilder({ page }).analyze();
    expect(violations.filter((v) => v.impact === "serious" || v.impact === "critical")).toEqual([]);

    // Tap it where it is drawn. (A locator click would first scroll the bar "into view", and
    // for a sticky element that means its place at the end of the page.)
    await page.mouse.click(box!.x + box!.width / 2, box!.y + box!.height / 2);
    await expect(heading).toBeFocused();
    await expect(heading).toBeInViewport({ ratio: 1 });
    await expect(approve).toBeInViewport({ ratio: 1 });
    // With the panel on screen, the bar steps aside instead of covering it.
    await expect(bar).toBeHidden();
    expect(api.decisions).toEqual([]);

    // From the keyboard it lands in the same place.
    await page.evaluate(() => window.scrollTo(0, 0));
    await expect(bar).toBeInViewport({ ratio: 1 });
    await bar.focus();
    await page.keyboard.press("Enter");
    await expect(heading).toBeFocused();
    await expect(approve).toBeInViewport({ ratio: 1 });
    expect(api.decisions).toEqual([]);

    await approve.click();
    await expect(page.getByRole("status")).toContainText("orders rolled back from 1.8.4 to 1.8.3.");
    expect(api.decisions).toEqual([{ decision: "approve", reviewer: "operator", comment: null }]);
    await expect(page.getByRole("link", { name: /^Waiting for/ })).toHaveCount(0);
  });
});

test.describe("a held decision on a desktop", () => {
  test.use({ viewport: { width: 1280, height: 800 } });
  test.skip(({ isMobile }) => isMobile, "The two-column layout is for desktop browsers.");

  test("sits beside the diagnosis, with no bar", async ({ page }) => {
    await mockApi(page);
    await page.goto("/investigations/inv-0007");

    await expect(page.getByRole("button", { name: "Approve rollback" })).toBeInViewport();
    const diagnosis = await page.getByRole("region", { name: "Diagnosis" }).boundingBox();
    const decision = await page
      .getByRole("region", { name: "Approve the rollback of orders?" })
      .boundingBox();
    expect(decision!.x).toBeGreaterThan(diagnosis!.x + diagnosis!.width);
    await expect(page.getByRole("link", { name: /^Waiting for/ })).toBeHidden();
  });
});
