import { expect, type Browser, type BrowserContext, type Page } from '@playwright/test';
import { logOffset, waitForLink } from './mailLog';
import { retryOnRateLimit } from './rate';

export interface Account {
  email: string;
  password: string;
  name: string;
}

let counter = 0;

/** A unique throwaway account. The masked log recipient is `q***@e2e<id>.example.com`. */
export function newAccount(tag = 'u'): Account {
  counter += 1;
  const id = `${Date.now().toString(36)}${process.pid.toString(36)}${counter}${Math.random().toString(36).slice(2, 6)}`;
  return {
    email: `q${tag}${id}@e2e${id}.example.com`,
    password: `E2e-${id}-Pw!9`,
    name: `E2E ${tag}`,
  };
}

/** Fill the register form (terms, 18+, Turnstile test key) and submit. Does not assert the result. */
export async function submitRegistration(page: Page, acct: Account): Promise<void> {
  await page.goto('/register');
  await page.getByLabel('Full name').fill(acct.name);
  await page.getByLabel('Email').fill(acct.email);
  await page.getByLabel('Password').fill(acct.password);
  await page.getByLabel(/I agree to the/).check();
  await page.getByLabel('I confirm I am 18 or older').check();
  // Disabled until the Turnstile test widget hands back a token; click auto-waits for enabled.
  await page.getByRole('button', { name: 'Create account' }).click();
}

/** Register and return the byte offset recorded before the verification mail was sent. */
export async function register(page: Page, acct: Account): Promise<number> {
  let offset = 0;
  await retryOnRateLimit(
    page,
    async () => {
      offset = logOffset();
      await submitRegistration(page, acct);
    },
    () => expect(page.getByRole('heading', { name: 'Check your email' })).toBeVisible({ timeout: 10_000 }),
  );
  return offset;
}

/** Submit the sign-in form. Does not assert the result. */
export async function submitSignIn(page: Page, email: string, password: string): Promise<void> {
  await page.goto('/login');
  await page.getByLabel('Email').fill(email);
  await page.getByLabel('Password').fill(password);
  await page.getByRole('button', { name: 'Sign in' }).click();
}

/** Sign in and assert the app (not the login form) is showing. */
export async function signIn(page: Page, acct: Account, password = acct.password): Promise<void> {
  await retryOnRateLimit(
    page,
    () => submitSignIn(page, acct.email, password),
    () => expect(page).toHaveURL(/\/(onboarding|dashboard)/, { timeout: 10_000 }),
  );
}

/** Open the emailed verification link (fragment token) and assert the success state. */
export async function verifyFromLog(page: Page, acct: Account, offset: number): Promise<string> {
  const link = await waitForLink('verify', acct.email, offset);
  await retryOnRateLimit(
    page,
    async () => {
      await page.goto(link);
    },
    () => expect(page.getByRole('heading', { name: 'Email verified' })).toBeVisible({ timeout: 10_000 }),
  );
  return link;
}

/** Register, verify and sign in. Lands on whatever the app routes a fresh user to. */
export async function registerVerifyLogin(page: Page, acct: Account): Promise<void> {
  const offset = await register(page, acct);
  await verifyFromLog(page, acct, offset);
  await signIn(page, acct);
}

/** A fresh context + page for a brand-new signed-in user (one session: refresh tokens rotate). */
export async function openSession(browser: Browser, acct: Account = newAccount()): Promise<{ context: BrowserContext; page: Page; account: Account }> {
  const context = await browser.newContext();
  const page = await context.newPage();
  await registerVerifyLogin(page, acct);
  return { context, page, account: acct };
}

/** Open the account menu in the sidebar and sign out. */
export async function signOut(page: Page): Promise<void> {
  await page.locator('button[aria-haspopup="menu"]').first().click();
  await page.getByRole('menuitem', { name: 'Sign out' }).click();
}
