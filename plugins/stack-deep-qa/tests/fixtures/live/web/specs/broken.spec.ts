import { test, expect } from '../deep-qa-fixture';

test('the shop shows a text that is not on the page', async ({ page }) => {
  await page.goto('/');
  await expect(page.getByText('This text is not on the page')).toBeVisible({ timeout: 3000 });
});
