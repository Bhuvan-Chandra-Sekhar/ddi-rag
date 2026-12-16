import { expect, openApp, openChecker, test } from './helpers.js';

// Count how often the hologram canvas is repainted, in a real browser.
const paintsPerSecond = (page) => page.evaluate(async () => {
  const ctx = document.querySelector('.dust-field').getContext('2d');
  const original = ctx.clearRect.bind(ctx);
  let paints = 0;
  ctx.clearRect = (...args) => { paints += 1; original(...args); };
  const start = performance.now();
  await new Promise((resolve) => setTimeout(resolve, 2000));
  ctx.clearRect = original;
  return paints / ((performance.now() - start) / 1000);
});

test.describe('dust hologram background', () => {
  test('is not on the home page', async ({ page }) => {
    await openApp(page);
    await expect(page.locator('.dust-field')).toHaveCount(0);
  });

  test('runs at 24 frames a second or more, without sideways scroll', async ({ page }) => {
    await openChecker(page);
    await expect(page.locator('.dust-field')).toHaveAttribute('aria-hidden', 'true');
    expect(await paintsPerSecond(page)).toBeGreaterThanOrEqual(24);
    expect(await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)).toBeLessThanOrEqual(0);
  });

  test('holds still when the visitor asks for reduced motion', async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'reduce' });
    await openChecker(page);
    expect(await paintsPerSecond(page)).toBe(0);
  });
});
