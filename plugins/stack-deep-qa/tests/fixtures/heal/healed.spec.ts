import { test, expect } from '../deep-qa-fixture';

test('pay', async ({ page }) => {
  await page.goto('/checkout');
  await page.waitForTimeout(500);
  await page.locator('#pay').click();
  await expect(page.getByText('Paid')).toBeVisible();
});
