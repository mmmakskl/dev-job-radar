import { defineConfig } from '@playwright/test';
import { fileURLToPath } from 'node:url';
import { resolve } from 'node:path';
import { mkdirSync, mkdtempSync } from 'node:fs';
import globalSetup from './tests/e2e/global-setup';

const repositoryRoot = resolve(fileURLToPath(import.meta.url), '../..');
const fixtureRoot = resolve(repositoryRoot, 'web/.e2e-data');
mkdirSync(fixtureRoot, { recursive: true });
// Inherit the run's directory in Playwright child processes, never a shared path.
const inheritedDataDir = process.env.PLAYWRIGHT_FIXTURE_DATA_DIR;
if (inheritedDataDir && !/^run-[A-Za-z0-9]{6}$/.test(inheritedDataDir.slice(fixtureRoot.length + 1))) {
  throw new Error('Invalid Playwright fixture data directory');
}
if (inheritedDataDir && !inheritedDataDir.startsWith(`${fixtureRoot}/`)) {
  throw new Error('Playwright fixture data must remain inside the workspace');
}
const dataDir = inheritedDataDir || mkdtempSync(`${fixtureRoot}/run-`);
process.env.PLAYWRIGHT_FIXTURE_DATA_DIR = dataDir;
if (!inheritedDataDir) await globalSetup();

export default defineConfig({
  testDir: './tests/e2e',
  use: { baseURL: 'http://127.0.0.1:8093' },
  webServer: {
    command: `cd "${repositoryRoot}" && env -i PATH="${process.env.PATH}" PYTHON_DOTENV_DISABLED=1 DATA_DIR="${dataDir}" ADMIN_PASSWORD=e2e-password ADMIN_SESSION_SECRET=e2e-session-secret-at-least-24-bytes ADMIN_COOKIE_SECURE=false ADMIN_STATIC_DIR="${repositoryRoot}/web/out" PYTHONPATH=src venv/bin/python -m uvicorn tg_vacancy_bot.admin.api:app --host 127.0.0.1 --port 8093`,
    url: 'http://127.0.0.1:8093/healthz',
    reuseExistingServer: false,
  },
});
