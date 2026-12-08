import type { Page } from '@playwright/test';

/**
 * The API throttles each auth route to 5 requests per fixed 60 s window per client IP, and other
 * QA runs share the IP. A 429 is therefore expected now and then: wait for the next window.
 */
export async function untilNextRateWindow(): Promise<void> {
  const ms = 60_000 - (Date.now() % 60_000) + 1_500;
  await new Promise((r) => setTimeout(r, ms));
}

/** True when the page is showing one of the app's rate-limit messages. */
export async function showsRateLimit(page: Page): Promise<boolean> {
  return page.getByText(/Too many (attempts|requests)/).first().isVisible();
}

/**
 * Run `run()` then `done()`. If `done()` fails while a rate-limit message is on screen, wait for
 * the next rate window and try the whole thing again (up to `tries` times).
 */
export async function retryOnRateLimit(page: Page, run: () => Promise<void>, done: () => Promise<void>, tries = 4): Promise<void> {
  for (let attempt = 1; ; attempt += 1) {
    await run();
    try {
      await done();
      return;
    } catch (err) {
      if (attempt >= tries || !(await showsRateLimit(page))) throw err;
      await untilNextRateWindow();
    }
  }
}
