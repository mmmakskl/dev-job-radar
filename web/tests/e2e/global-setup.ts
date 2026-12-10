import { mkdir, writeFile } from 'node:fs/promises';
import { execFileSync } from 'node:child_process';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

export default async function globalSetup(): Promise<void> {
  const fixtureDataDir = process.env.PLAYWRIGHT_FIXTURE_DATA_DIR;
  if (!fixtureDataDir) throw new Error('Missing Playwright fixture data directory');
  const dataDir = resolve(fixtureDataDir, 'admin');
  await mkdir(dataDir, { recursive: true });
  const now = new Date().toISOString();
  await writeFile(
    `${dataDir}/errors.json`,
    JSON.stringify([{
      id: 'e2e-safe-error', fingerprint: 'e2e-safe-error', component: 'llm',
      summary: 'Тестовая безопасная ошибка LLM', details: 'Очищенные технические детали.',
      status: 'new', count: 1, first_seen_at: now, last_seen_at: now,
    }]),
  );
  await writeFile(
    `${dataDir}/settings.json`,
    JSON.stringify({
      schema_version: 3,
      revision: 1,
      updated_at: now,
      telegram: {
        managed_sources: [{
          identifier: 'layout_regression_source_with_long_name_123456789',
          enabled: true,
          added_at: now,
          verification_status: 'verified',
        }],
      },
    }),
  );
  const repositoryRoot = resolve(fileURLToPath(import.meta.url), '../../../..');
  execFileSync(
    `${repositoryRoot}/venv/bin/python`,
    [
      '-c',
      'import os; from tg_vacancy_bot.admin.settings import SettingsStore; from tg_vacancy_bot.admin.api import AdminAuthStore; SettingsStore(os.environ["DATA_DIR"]).load(); AdminAuthStore(os.environ["DATA_DIR"])',
    ],
    {
      cwd: repositoryRoot,
      env: {
        PATH: process.env.PATH,
        NODE_ENV: 'test',
        PYTHON_DOTENV_DISABLED: '1',
        DATA_DIR: fixtureDataDir,
        PYTHONPATH: 'src',
      },
    },
  );
}
