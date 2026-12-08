import { test as base, expect } from '@playwright/test';
import { newAccount, type Account } from './auth';
import { MAIL_LOG } from './mailLog';

export const test = base.extend<{ account: Account }>({
  // eslint-disable-next-line no-empty-pattern
  account: async ({}, use) => {
    await use(newAccount());
  },
});

/** Call at the top of a local spec: skips the whole file (hooks included) without a mail log. */
export function skipUnlessLocalStack(): void {
  test.skip(!MAIL_LOG, 'E2E_MAIL_LOG is not set; skipping the local-stack suite');
}

export { expect };
