import { expect, test, type Route } from '@playwright/test';

const profile = (id: string, active: boolean) => ({
  profile_id: id, name: id === 'p1' ? 'Go Profile' : 'Frontend Profile',
  direction_id: 'development', role_id: id === 'p1' ? 'backend_developer' : 'frontend_developer',
  is_active: active, version: 1,
  preferences: { seniority: [], required_skills: [], excluded_skills: [], delivery_mode: 'manual' },
});

const vacancy = (id: string, title: string) => ({
  vacancy_id: id, title, company: 'Acme', summary: 'A confirmed vacancy.',
  post_link: 'https://t.me/jobs/1', published_at: '2026-11-05T10:00:00+00:00',
  grade: 'Middle', salary: '', location: '', format: '', tags: [], saved: false,
});

test('profile switch clears old cards, keeps saved items, and ignores a late refresh', async ({ page }) => {
  let activeId = 'p1';
  let feedCalls = 0;
  let finishOldRefresh: (() => Promise<void>) | undefined;
  let finishActivation: (() => Promise<void>) | undefined;
  await page.route('https://telegram.org/js/telegram-web-app.js', route => route.abort());
  await page.route('**/api/v1/candidate/**', async (route: Route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    const json = (body: unknown) => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
    if (path.endsWith('/auth/session')) return json({ authenticated: true, csrf_token: 'e2e-csrf' });
    if (path.endsWith('/me')) return json({
      user: { id: 1, first_name: 'Tester', username: '' },
      profiles: [profile('p1', activeId === 'p1'), profile('p2', activeId === 'p2')],
      active_profile_id: activeId, profile_state: 'single', premium_enabled: true, ai_engineering_enabled: false,
    });
    if (path.endsWith('/profiles/p2/activate')) {
      return new Promise<void>(resolve => {
        finishActivation = async () => { activeId = 'p2'; await json(profile('p2', true)); resolve(); };
      });
    }
    if (path.endsWith('/feed/settings')) return json({ older_days: 7, max_older_days: 30 });
    if (path.endsWith('/feed')) {
      feedCalls += 1;
      if (activeId === 'p1' && feedCalls > 1) {
        return new Promise<void>(resolve => {
          finishOldRefresh = async () => { await json({ items: [vacancy('old-late', 'Late Go vacancy')], total: 1 }); resolve(); };
        });
      }
      return json({
        profile_id: activeId, profile_version: 1, state: 'ready',
        items: [activeId === 'p1' ? vacancy('old', 'Go vacancy') : vacancy('new', 'Frontend vacancy')],
        total: 1, offset: 0, limit: 5,
      });
    }
    if (path.endsWith('/saved')) return json({ items: [{ ...vacancy('old', 'Saved Go vacancy'), saved: true }] });
    if (path.endsWith('/premium/templates') || path.endsWith('/premium/runs')) return json({ items: [] });
    return route.fulfill({ status: 404, contentType: 'application/json', body: '{}' });
  });

  await page.goto('/miniapp');
  await expect(page.getByRole('button', { name: 'Go vacancy', exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Обновить вакансии' }).click();
  await expect.poll(() => Boolean(finishOldRefresh)).toBe(true);
  await page.getByRole('navigation', { name: 'Навигация' }).getByRole('button', { name: 'Мои профили' }).click();
  await page.getByRole('button', { name: 'Сделать активным →' }).click();
  await page.getByRole('navigation', { name: 'Навигация' }).getByRole('button', { name: 'Лента вакансий' }).click();
  await expect(page.getByRole('status')).toContainText('Обновляем подбор для профиля «Frontend Profile»');
  await expect(page.getByText('Go vacancy', { exact: true })).toHaveCount(0);
  await page.getByRole('navigation', { name: 'Навигация' }).getByRole('button', { name: /Сохранённые/ }).click();
  await expect(page.getByText('Saved Go vacancy')).toBeVisible();

  await finishActivation?.();
  await page.getByRole('navigation', { name: 'Навигация' }).getByRole('button', { name: 'Лента вакансий' }).click();
  await expect(page.getByRole('button', { name: 'Frontend vacancy', exact: true })).toBeVisible();
  await finishOldRefresh?.();
  await expect(page.getByText('Late Go vacancy')).toHaveCount(0);
});

test('mobile feed filters are reachable by keyboard and return focus when dismissed', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.route('https://telegram.org/**', route => route.abort());
  await page.route('**/api/v1/candidate/**', route => {
    const path = new URL(route.request().url()).pathname;
    const data = path.endsWith('/auth/session') ? { authenticated: true, csrf_token: 'e2e-csrf' }
      : path.endsWith('/me') ? { user: { id: 1 }, profiles: [profile('p1', true)], active_profile_id: 'p1' }
      : path.endsWith('/feed') ? { profile_id: 'p1', profile_version: 1, state: 'ready', total: 1, items: [vacancy('v1', 'Go vacancy')] }
      : path.endsWith('/feed/settings') ? { older_days: 7, max_older_days: 30 } : { items: [] };
    return route.fulfill({ json: data });
  });
  await page.goto('/miniapp');
  await expect(page.getByRole('button', { name: 'Go vacancy', exact: true })).toBeVisible();
  const trigger = page.getByRole('button', { name: 'Фильтры', exact: true });
  await trigger.focus();
  await page.keyboard.press('Enter');
  const filters = page.getByRole('dialog', { name: 'Фильтры выдачи' });
  await expect(filters.getByRole('button', { name: 'Закрыть фильтры' })).toBeFocused();
  await page.keyboard.press('Shift+Tab');
  await expect(filters.getByRole('button', { name: 'Показать вакансии' })).toBeFocused();
  await page.keyboard.press('Escape');
  await expect(filters).toHaveCount(0);
  await expect(trigger).toBeFocused();
});
