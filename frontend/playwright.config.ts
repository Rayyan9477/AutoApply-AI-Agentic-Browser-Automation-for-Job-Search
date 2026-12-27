import { defineConfig } from '@playwright/test';

// Two projects:
//  - smoke: one happy path against an already-deployed stack (SMOKE_BASE_URL; skips when unset).
//  - local: the full suite against a local dev stack (E2E_BASE_URL, default http://localhost:5190).
//    It reads verification/reset links from the dev API log (E2E_MAIL_LOG; skips when unset).
export default defineConfig({
  testDir: './e2e',
  timeout: 120_000,
  expect: { timeout: 20_000 },
  retries: 0,
  workers: 1,
  reporter: [['list']],
  use: { trace: 'retain-on-failure' },
  projects: [
    {
      name: 'smoke',
      testMatch: /smoke\.spec\.ts$/,
      use: { baseURL: process.env.SMOKE_BASE_URL },
    },
    {
      name: 'local',
      testMatch: /local\/.*\.spec\.ts$/,
      use: { baseURL: process.env.E2E_BASE_URL ?? 'http://localhost:5190' },
    },
  ],
});
