import type { BrowserContext, Page } from '@playwright/test';
import { openSession } from '../support/auth';
import { expect, skipUnlessLocalStack, test } from '../support/fixtures';

skipUnlessLocalStack();

const ROUTES = ['/dashboard', '/jobs', '/applications', '/resumes', '/settings', '/analytics'];
const VIEWPORTS = [
  { name: 'mobile', width: 390, height: 844 },
  { name: 'desktop', width: 1280, height: 800 },
];

/** Horizontal overflow of the document AND of the app's own scroll container around <main>. */
async function overflow(page: Page): Promise<{ doc: number; scroller: number }> {
  return page.evaluate(() => {
    const root = document.documentElement;
    const scroller = document.querySelector('main')?.parentElement;
    return {
      doc: root.scrollWidth - root.clientWidth,
      scroller: scroller ? scroller.scrollWidth - scroller.clientWidth : 0,
    };
  });
}

// One signed-in session shared by the file (refresh tokens rotate, so contexts must not be cloned).
test.describe.serial('responsive layout and keyboard access', () => {
  let context: BrowserContext;
  let page: Page;

  test.beforeAll(async ({ browser }) => {
    ({ context, page } = await openSession(browser));
  });

  test.afterAll(async () => {
    await context.close();
  });

  for (const vp of VIEWPORTS) {
    for (const route of ROUTES) {
      test(`${route} at ${vp.width}x${vp.height}: one h1, no horizontal overflow`, async () => {
        await page.setViewportSize({ width: vp.width, height: vp.height });
        await page.goto(route);
        await expect(page.locator('main h1').first()).toBeVisible();
        await expect(page.locator('h1')).toHaveCount(1);
        await expect(page).toHaveURL(new RegExp(`${route}$`));
        // Let async content (tables, cards, charts) settle before measuring.
        await page.waitForLoadState('networkidle');
        const o = await overflow(page);
        expect(o.doc, 'document overflow (px)').toBeLessThanOrEqual(0);
        expect(o.scroller, 'content scroller overflow (px)').toBeLessThanOrEqual(0);
      });
    }
  }

  test('at 390px the menu button opens the drawer, Escape closes it and focus returns to the button', async () => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto('/dashboard');
    const menu = page.getByRole('button', { name: 'Open navigation' });
    await expect(menu).toHaveAttribute('aria-expanded', 'false');
    await menu.click();
    await expect(menu).toHaveAttribute('aria-expanded', 'true');
    const drawer = page.getByRole('dialog', { name: 'Navigation' });
    await expect(drawer).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(drawer).toBeHidden();
    await expect(menu).toHaveAttribute('aria-expanded', 'false');
    await expect(menu).toBeFocused();
  });

  test('the skip link is the first Tab stop and moves focus to the main content', async () => {
    for (const vp of VIEWPORTS) {
      await page.setViewportSize({ width: vp.width, height: vp.height });
      await page.goto('/dashboard');
      await expect(page.locator('main h1').first()).toBeVisible();
      await page.keyboard.press('Tab');
      const skip = page.getByRole('link', { name: 'Skip to main content' });
      await expect(skip).toBeFocused();
      await page.keyboard.press('Enter');
      await expect(page.locator('main#main')).toBeFocused();
    }
  });
});
