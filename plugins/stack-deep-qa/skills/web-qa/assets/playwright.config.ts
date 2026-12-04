// Playwright config of a deep-qa spec project. pw_project.py test sets DEEP_QA_BASE_URL, DEEP_QA_POLICY and
// PLAYWRIGHT_JSON_OUTPUT_FILE, and runs this through the guard.
import { defineConfig } from '@playwright/test';
import { readFileSync } from 'node:fs';

const policyFile = process.env.DEEP_QA_POLICY;
if (!policyFile) throw new Error('DEEP_QA_POLICY is not set: run specs through pw_project.py test');
const policy = JSON.parse(readFileSync(policyFile, 'utf8'));

export default defineConfig({
  testDir: 'specs',
  workers: 1,
  retries: 0,
  reporter: [['list'], ['json']],
  use: {
    baseURL: process.env.DEEP_QA_BASE_URL,
    // no trace and no video: they hold typed values and request headers, and nothing outside the project folder may keep them
    trace: 'off',
    video: 'off',
    screenshot: 'only-on-failure',
    serviceWorkers: 'block',
    // Chromium answers every host name that the scope does not list with "not found", redirect hops included
    launchOptions: { args: ['--host-resolver-rules=' + policy.host_resolver_rules] },
  },
});
