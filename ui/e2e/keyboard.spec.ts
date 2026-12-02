import AxeBuilder from "@axe-core/playwright";
import { expect, test } from "@playwright/test";

import { mockApi } from "./mock-api";

test("an operator reaches a held decision from the keyboard, and only a button press decides", async ({
  page,
  isMobile,
}) => {
  test.skip(isMobile, "Keyboard shortcuts are for laptops; the phone layout hides their button.");
  const api = await mockApi(page);
  await page.goto("/");
  await expect(page.getByText("Needs approval")).toBeVisible();

  await page.keyboard.press("?");
  const dialog = page.getByRole("dialog", { name: "Keyboard shortcuts" });
  await expect(dialog).toContainText("never approve or reject anything");
  const { violations } = await new AxeBuilder({ page }).analyze();
  expect(violations.filter((v) => v.impact === "serious" || v.impact === "critical")).toEqual([]);
  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);

  await page.keyboard.press("j");
  await expect(
    page.getByRole("link", { name: "Checkout error rate above SLO" }).first(),
  ).toBeFocused();
  await page.keyboard.press("Enter");
  const question = page.getByRole("heading", { name: "Approve the rollback of orders?" });
  await expect(question).toBeVisible();

  await page.keyboard.press("d");
  await expect(question).toBeFocused();
  await expect(question).toBeInViewport();
  await page.keyboard.press("Enter");
  expect(api.decisions).toEqual([]);

  await page.keyboard.press("g");
  await page.keyboard.press("b");
  await expect(page).toHaveURL(/\/benchmarks$/);
});
