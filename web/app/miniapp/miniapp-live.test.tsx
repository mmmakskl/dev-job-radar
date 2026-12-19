import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import MiniappPage from './page';

const liveProfile = {
  profile_id: 'p1', name: 'Live Profile', direction_id: 'development',
  role_id: 'backend_developer', is_active: true, version: 1,
  preferences: { seniority: ['middle'], required_skills: ['go'], excluded_skills: [], delivery_mode: 'immediate' },
};
const liveVacancy = {
  vacancy_id: 'live-1', title: 'Live vacancy', company: 'Acme',
  summary: 'A real vacancy from the candidate registry.',
  post_link: 'https://t.me/jobs/1', published_at: '2026-11-05T10:00:00+00:00',
  grade: 'Middle', salary: '250 000 ₽', location: 'Россия', format: 'Удалённо',
  tags: ['Go'], saved: false,
};

const response = (value: unknown, status = 200) => Promise.resolve({
  ok: status >= 200 && status < 300, status, json: async () => value,
} as Response);

beforeEach(() => {
  Object.defineProperty(window, 'Telegram', {
    configurable: true,
    value: { WebApp: { initData: 'signed-init-data', ready: vi.fn(), expand: vi.fn() } },
  });
  Object.defineProperty(window, 'localStorage', {
    configurable: true,
    value: { getItem: vi.fn(), setItem: vi.fn() },
  });
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); delete (window as Window & { Telegram?: unknown }).Telegram; });

it('clears the old feed immediately on profile activation while saved vacancies remain', async () => {
  const other = { ...liveProfile, profile_id: 'p2', name: 'Other Profile', is_active: false };
  let resolveActivation!: (value: Response) => void;
  const activation = new Promise<Response>(resolve => { resolveActivation = resolve; });
  vi.stubGlobal('fetch', vi.fn((input: string, init?: RequestInit) => {
    if (input.endsWith('/me')) return response({ user: { id: 1, first_name: 'Tester' }, profiles: [liveProfile, other], active_profile_id: 'p1', profile_state: 'single' });
    if (input.endsWith('/profiles/p2/activate') && init?.method === 'POST') return activation;
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) return response({ items: [liveVacancy], total: 1 });
    if (input.endsWith('/saved')) return response({ items: [{ ...liveVacancy, saved: true }] });
    if (input.endsWith('/premium/templates') || input.endsWith('/premium/runs')) return response({ items: [] });
    return response({}, 404);
  }));
  render(<MiniappPage/>);
  await screen.findByText('Live vacancy');
  fireEvent.click(within(screen.getByRole('navigation', { name: 'Навигация' })).getByRole('button', { name: 'Мои профили' }));
  fireEvent.click(screen.getByRole('button', { name: 'Сделать активным →' }));
  fireEvent.click(within(screen.getByRole('navigation', { name: 'Навигация' })).getByRole('button', { name: 'Лента вакансий' }));
  expect(screen.queryByText('Live vacancy')).not.toBeInTheDocument();
  expect(screen.getByRole('status')).toHaveTextContent(/обновля/i);
  fireEvent.click(screen.getByRole('button', { name: 'Обновить вакансии' }));
  await act(async () => {});
  expect(screen.queryByText('Live vacancy')).not.toBeInTheDocument();
  fireEvent.click(within(screen.getByRole('navigation', { name: 'Навигация' })).getByRole('button', { name: /Сохранённые/ }));
  expect(screen.getByText('Live vacancy')).toBeInTheDocument();
  resolveActivation(await response(other));
});

it.each(['profile', 'version'])('recovers when the active %s changes externally', async change => {
  const nextProfile = change === 'profile'
    ? { ...liveProfile, profile_id: 'p2', name: 'Other Profile' }
    : { ...liveProfile, version: 2, name: 'Updated Profile' };
  let changed = false;
  let resolveIdentity!: (value: Response) => void;
  const identity = new Promise<Response>(resolve => { resolveIdentity = resolve; });
  vi.stubGlobal('fetch', vi.fn((input: string) => {
    if (input.endsWith('/me')) return changed ? identity : response({ user: { id: 1, first_name: 'Tester' }, profiles: [liveProfile], active_profile_id: 'p1' });
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) return response(changed
      ? { profile_id: nextProfile.profile_id, profile_version: nextProfile.version, state: 'ready', items: [{ ...liveVacancy, title: 'New vacancy' }], total: 1, offset: 0, limit: 5 }
      : { profile_id: 'p1', profile_version: 1, state: 'ready', items: [liveVacancy], total: 1, offset: 0, limit: 5 });
    if (input.endsWith('/saved') || input.endsWith('/premium/templates') || input.endsWith('/premium/runs')) return response({ items: [] });
    return response({}, 404);
  }));
  render(<MiniappPage/>);
  await screen.findByText('Live vacancy');
  changed = true;
  fireEvent.click(screen.getByRole('button', { name: 'Обновить вакансии' }));
  await waitFor(() => expect(screen.queryByText('Live vacancy')).not.toBeInTheDocument());
  expect(screen.queryByText('New vacancy')).not.toBeInTheDocument();
  expect(screen.getByRole('status')).toHaveTextContent(/обновля/i);
  await act(async () => { resolveIdentity(await response({ user: { id: 1, first_name: 'Tester' }, profiles: [nextProfile], active_profile_id: nextProfile.profile_id })); });
  expect(await screen.findByText('New vacancy')).toBeInTheDocument();
  expect(screen.getByText(nextProfile.name)).toBeInTheDocument();
});

it('discovers an externally activated profile when refreshing an empty feed', async () => {
  let active = false;
  vi.stubGlobal('fetch', vi.fn((input: string) => {
    if (input.endsWith('/me')) return response({ user: { id: 1, first_name: 'Tester' }, profiles: [{ ...liveProfile, is_active: active }], active_profile_id: active ? 'p1' : null });
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) return response({ profile_id: 'p1', profile_version: 1, state: 'ready', items: [liveVacancy], total: 1, offset: 0, limit: 5 });
    if (input.endsWith('/saved') || input.endsWith('/premium/templates') || input.endsWith('/premium/runs')) return response({ items: [] });
    return response({}, 404);
  }));
  render(<MiniappPage/>);
  await screen.findByText('не выбран');
  active = true;
  fireEvent.click(screen.getByRole('button', { name: 'Обновить вакансии' }));
  expect(await screen.findByText('Live vacancy')).toBeInTheDocument();
});

it.each(['focus', 'visibilitychange'])('refreshes profile and clears old cards on %s', async event => {
  const next = { ...liveProfile, profile_id: 'p2', name: 'Other Profile' };
  let changed = false;
  let resolveIdentity!: (value: Response) => void;
  const pending = new Promise<Response>(resolve => { resolveIdentity = resolve; });
  vi.stubGlobal('fetch', vi.fn((input: string) => {
    if (input.endsWith('/me')) return changed ? pending : response({ user: { id: 1, first_name: 'Tester' }, profiles: [liveProfile], active_profile_id: 'p1' });
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) return response(changed
      ? { profile_id: 'p2', profile_version: 1, state: 'ready', items: [{ ...liveVacancy, title: 'New vacancy' }], total: 1, offset: 0, limit: 5 }
      : { profile_id: 'p1', profile_version: 1, state: 'ready', items: [liveVacancy], total: 1, offset: 0, limit: 5 });
    if (input.endsWith('/saved') || input.endsWith('/premium/templates') || input.endsWith('/premium/runs')) return response({ items: [] });
    return response({}, 404);
  }));
  render(<MiniappPage/>);
  await screen.findByText('Live vacancy');
  changed = true;
  if (event === 'focus') fireEvent.focus(window); else fireEvent(document, new Event('visibilitychange'));
  expect(screen.queryByText('Live vacancy')).not.toBeInTheDocument();
  expect(screen.getByRole('status')).toHaveTextContent(/обновля/i);
  await act(async () => { resolveIdentity(await response({ user: { id: 1, first_name: 'Tester' }, profiles: [next], active_profile_id: 'p2' })); });
  expect(await screen.findByText('New vacancy')).toBeInTheDocument();
});

it.each(['failure', 'timeout'])('allows safe retry after profile sync %s', async failure => {
  let state: 'initial' | 'failed' | 'recovered' = 'initial';
  let resolveLate!: (value: Response) => void;
  let rejectIdentity!: (reason: Error) => void;
  const pending = new Promise<Response>((resolve, reject) => { resolveLate = resolve; rejectIdentity = reject; });
  const next = { ...liveProfile, profile_id: 'p2', name: 'Other Profile' };
  const addListener = vi.spyOn(window, 'addEventListener');
  vi.stubGlobal('fetch', vi.fn((input: string) => {
    if (input.endsWith('/me')) {
      if (state === 'failed') return pending;
      const profile = state === 'initial' ? liveProfile : next;
      return response({ user: { id: 1, first_name: 'Tester' }, profiles: [profile], active_profile_id: profile.profile_id });
    }
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) return response(state === 'initial'
      ? { profile_id: 'p1', profile_version: 1, state: 'ready', items: [liveVacancy], total: 1, offset: 0, limit: 5 }
      : { profile_id: 'p2', profile_version: 1, state: 'ready', items: [{ ...liveVacancy, title: 'New vacancy' }], total: 1, offset: 0, limit: 5 });
    if (input.endsWith('/saved') || input.endsWith('/premium/templates') || input.endsWith('/premium/runs')) return response({ items: [] });
    return response({}, 404);
  }));
  render(<MiniappPage/>);
  await screen.findByText('Live vacancy');
  await waitFor(() => expect(addListener).toHaveBeenCalledWith('focus', expect.any(Function)));
  state = 'failed';
  if (failure === 'timeout') vi.useFakeTimers();
  fireEvent.focus(window);
  expect(screen.queryByText('Live vacancy')).not.toBeInTheDocument();
  expect(screen.getByRole('status')).toHaveTextContent(/обновля/i);
  if (failure === 'timeout') await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
  else await act(async () => { rejectIdentity(new Error('offline')); });
  if (failure === 'timeout') vi.useRealTimers();
  expect(screen.queryByText('Live vacancy')).not.toBeInTheDocument();
  expect(screen.getByRole('alert')).toHaveTextContent(/не удалось обновить профиль/i);
  expect(screen.queryByRole('status')).not.toBeInTheDocument();
  state = 'recovered';
  fireEvent.click(screen.getByRole('button', { name: 'Обновить вакансии' }));
  expect(await screen.findByText('New vacancy')).toBeInTheDocument();
  if (failure === 'timeout') {
    await act(async () => { resolveLate(await response({ user: { id: 1, first_name: 'Tester' }, profiles: [liveProfile], active_profile_id: 'p1' })); });
    expect(screen.getByText('New vacancy')).toBeInTheDocument();
  }
});

it.each(['mismatched profile', 'feed error', 'feed timeout'])('offers retry after %s during feed synchronization', async scenario => {
  const next = { ...liveProfile, profile_id: 'p2', name: 'Other Profile' };
  let changed = false;
  let recovered = false;
  const pending = new Promise<Response>(() => {});
  vi.stubGlobal('fetch', vi.fn((input: string) => {
    if (input.endsWith('/me')) {
      if (changed && !recovered && scenario === 'mismatched profile') return pending;
      const profile = changed ? next : liveProfile;
      return response({ user: { id: 1, first_name: 'Tester' }, profiles: [profile], active_profile_id: profile.profile_id });
    }
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) {
      if (changed && !recovered && scenario === 'feed error') return Promise.reject(new Error('offline'));
      if (changed && !recovered && scenario === 'feed timeout') return pending;
      return response(changed
        ? { profile_id: 'p2', profile_version: 1, state: 'ready', items: [{ ...liveVacancy, title: 'New vacancy' }], total: 1, offset: 0, limit: 5 }
        : { profile_id: 'p1', profile_version: 1, state: 'ready', items: [liveVacancy], total: 1, offset: 0, limit: 5 });
    }
    if (input.endsWith('/saved') || input.endsWith('/premium/templates') || input.endsWith('/premium/runs')) return response({ items: [] });
    return response({}, 404);
  }));
  render(<MiniappPage/>);
  await screen.findByText('Live vacancy');
  await act(async () => {});
  changed = true;
  vi.useFakeTimers();
  if (scenario === 'mismatched profile') fireEvent.click(screen.getByRole('button', { name: 'Обновить вакансии' }));
  else fireEvent.focus(window);
  await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
  vi.useRealTimers();
  expect(screen.queryByText('Live vacancy')).not.toBeInTheDocument();
  expect(screen.getByRole('alert')).toHaveTextContent(/не удалось обновить/i);
  expect(screen.queryByRole('status')).not.toBeInTheDocument();
  recovered = true;
  fireEvent.click(screen.getByRole('button', { name: 'Обновить вакансии' }));
  expect(await screen.findByText('New vacancy')).toBeInTheDocument();
});

it.each(['refresh', 'filters', 'page'])('stops a stalled %s feed request and allows retry', async action => {
  let stalled = false;
  vi.stubGlobal('fetch', vi.fn((input: string) => {
    if (input.endsWith('/me')) return response({ user: { id: 1, first_name: 'Tester' }, profiles: [liveProfile], active_profile_id: 'p1' });
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) return stalled ? new Promise<Response>(() => {}) : response({ profile_id: 'p1', profile_version: 1, state: 'ready', items: [liveVacancy], total: 2, offset: 0, limit: 5, next_cursor: 'more' });
    if (input.endsWith('/saved') || input.endsWith('/premium/templates') || input.endsWith('/premium/runs')) return response({ items: [] });
    return response({}, 404);
  }));
  render(<MiniappPage/>);
  await screen.findByText('Live vacancy');
  stalled = true;
  vi.useFakeTimers();
  if (action === 'refresh') fireEvent.click(screen.getByRole('button', { name: 'Обновить вакансии' }));
  if (action === 'filters') { fireEvent.click(screen.getByRole('button', { name: 'Фильтры' })); fireEvent.click(screen.getByRole('button', { name: 'Показать вакансии' })); }
  if (action === 'page') fireEvent.click(screen.getByRole('button', { name: 'Показать ещё' }));
  await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
  vi.useRealTimers();
  expect(screen.queryByText('Live vacancy')).not.toBeInTheDocument();
  expect(screen.getByRole('alert')).toHaveTextContent(/не удалось обновить вакансии/i);
  stalled = false;
  fireEvent.click(screen.getByRole('button', { name: 'Обновить вакансии' }));
  expect(await screen.findByText('Live vacancy')).toBeInTheDocument();
});

it.each(['bucket', 'filters'])('uses the latest %s selected during profile synchronization', async selection => {
  let syncing = false;
  let resolveIdentity!: (value: Response) => void;
  const pending = new Promise<Response>(resolve => { resolveIdentity = resolve; });
  const feedUrls: string[] = [];
  vi.stubGlobal('fetch', vi.fn((input: string) => {
    if (input.endsWith('/me')) return syncing ? pending : response({ user: { id: 1, first_name: 'Tester' }, profiles: [liveProfile], active_profile_id: 'p1' });
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) { feedUrls.push(input); return response({ profile_id: 'p1', profile_version: 1, state: 'ready', items: [liveVacancy], total: 1, offset: 0, limit: 5 }); }
    if (input.endsWith('/saved') || input.endsWith('/premium/templates') || input.endsWith('/premium/runs')) return response({ items: [] });
    return response({}, 404);
  }));
  render(<MiniappPage/>);
  await screen.findByText('Live vacancy');
  await act(async () => {});
  syncing = true;
  fireEvent.focus(window);
  if (selection === 'bucket') fireEvent.click(screen.getByRole('tab', { name: 'Новые · 24 ч' }));
  else {
    fireEvent.click(screen.getByRole('button', { name: 'Фильтры' }));
    fireEvent.click(screen.getByRole('button', { name: 'Формат работы' }));
    fireEvent.click(screen.getByRole('checkbox', { name: 'Удалённо' }));
    fireEvent.click(screen.getByRole('button', { name: 'Показать вакансии' }));
  }
  await act(async () => { resolveIdentity(await response({ user: { id: 1, first_name: 'Tester' }, profiles: [liveProfile], active_profile_id: 'p1' })); });
  await screen.findByText('Live vacancy');
  const params = new URL(feedUrls.at(-1)!, 'http://localhost').searchParams;
  if (selection === 'bucket') {
    expect(screen.getByRole('tab', { name: 'Новые · 24 ч' })).toHaveAttribute('aria-selected', 'true');
    expect(params.get('bucket')).toBe('new');
  } else expect(params.getAll('formats')).toEqual(['remote']);
});

it.each(['activate', 'save'])('preserves feed choices made while profile %s is pending', async operation => {
  const other = { ...liveProfile, profile_id: 'p2', name: 'Other Profile', is_active: false };
  let changed = false;
  let resolveMutation!: (value: Response) => void;
  const mutation = new Promise<Response>(resolve => { resolveMutation = resolve; });
  const urls: string[] = [];
  vi.stubGlobal('fetch', vi.fn((input: string, init?: RequestInit) => {
    if (input.endsWith('/me')) return response({ user: { id: 1, first_name: 'Tester' }, profiles: [liveProfile, other], active_profile_id: changed && operation === 'activate' ? 'p2' : 'p1' });
    if ((input.endsWith('/profiles/p2/activate') && init?.method === 'POST') || (input.endsWith('/profiles/p1') && init?.method === 'PUT')) return mutation;
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) { urls.push(input); return response({ profile_id: changed && operation === 'activate' ? 'p2' : 'p1', profile_version: 1, state: 'ready', items: [liveVacancy], total: 1, offset: 0, limit: 5 }); }
    if (input.endsWith('/saved') || input.endsWith('/premium/templates') || input.endsWith('/premium/runs')) return response({ items: [] });
    return response({}, 404);
  }));
  render(<MiniappPage/>);
  await screen.findByText('Live vacancy');
  const navigation = screen.getByRole('navigation', { name: 'Навигация' });
  fireEvent.click(within(navigation).getByRole('button', { name: 'Мои профили' }));
  if (operation === 'activate') fireEvent.click(screen.getByRole('button', { name: 'Сделать активным →' }));
  else { fireEvent.click(screen.getAllByRole('button', { name: /Изменить/ })[0]); fireEvent.click(screen.getByRole('button', { name: /Сохранить профиль/ })); }
  fireEvent.click(within(navigation).getByRole('button', { name: 'Лента вакансий' }));
  fireEvent.click(screen.getByRole('tab', { name: 'Новые · 24 ч' }));
  fireEvent.click(screen.getByRole('button', { name: 'Фильтры' }));
  const filters = within(screen.getByRole('region', { name: 'Фильтры выдачи' }));
  fireEvent.click(filters.getByRole('button', { name: 'Формат работы' }));
  fireEvent.click(filters.getByRole('checkbox', { name: 'Удалённо' }));
  fireEvent.click(screen.getByRole('button', { name: 'Показать вакансии' }));
  changed = true;
  await act(async () => { resolveMutation(await response(operation === 'activate' ? other : liveProfile)); });
  await screen.findByText('Live vacancy');
  expect(screen.getByRole('tab', { name: 'Новые · 24 ч' })).toHaveAttribute('aria-selected', 'true');
  const params = new URL(urls.at(-1)!, 'http://localhost').searchParams;
  expect(params.get('bucket')).toBe('new');
  expect(params.getAll('formats')).toEqual(['remote']);
});

it('ignores a late old-profile page after switching profiles', async () => {
  const other = { ...liveProfile, profile_id: 'p2', name: 'Other Profile', is_active: false };
  let activeId = 'p1';
  let resolvePage!: (value: Response) => void;
  const oldPage = new Promise<Response>(resolve => { resolvePage = resolve; });
  vi.stubGlobal('fetch', vi.fn((input: string, init?: RequestInit) => {
    if (input.endsWith('/me')) return response({ user: { id: 1, first_name: 'Tester' }, profiles: [liveProfile, other], active_profile_id: activeId, profile_state: 'single' });
    if (input.endsWith('/profiles/p2/activate') && init?.method === 'POST') { activeId = 'p2'; return response(other); }
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) {
      const params = new URL(input, 'http://localhost').searchParams;
      if (params.has('cursor')) return oldPage;
      return response(activeId === 'p1'
        ? { items: [liveVacancy], total: 2, next_cursor: 'page-next' }
        : { profile_id: 'p2', profile_version: 1, state: 'ready', items: [{ ...liveVacancy, vacancy_id: 'other-1', title: 'Other vacancy' }], total: 1, offset: 0, limit: 5 });
    }
    if (input.endsWith('/saved') || input.endsWith('/premium/templates') || input.endsWith('/premium/runs')) return response({ items: [] });
    return response({}, 404);
  }));
  render(<MiniappPage/>);
  await screen.findByText('Live vacancy');
  fireEvent.click(screen.getByRole('button', { name: 'Показать ещё' }));
  fireEvent.click(within(screen.getByRole('navigation', { name: 'Навигация' })).getByRole('button', { name: 'Мои профили' }));
  fireEvent.click(screen.getByRole('button', { name: 'Сделать активным →' }));
  fireEvent.click(within(screen.getByRole('navigation', { name: 'Навигация' })).getByRole('button', { name: 'Лента вакансий' }));
  expect(await screen.findByText('Other vacancy')).toBeInTheDocument();
  await act(async () => { resolvePage(await response({ items: [{ ...liveVacancy, vacancy_id: 'late-1', title: 'Late old vacancy' }], total: 2 })); });
  expect(screen.queryByText('Late old vacancy')).not.toBeInTheDocument();
});

it('ignores old refresh and filter responses after profile activation', async () => {
  const other = { ...liveProfile, profile_id: 'p2', name: 'Other Profile', is_active: false };
  let activeId = 'p1';
  let feedCalls = 0;
  const pending: Array<(value: Response) => void> = [];
  vi.stubGlobal('fetch', vi.fn((input: string, init?: RequestInit) => {
    if (input.endsWith('/me')) return response({ user: { id: 1, first_name: 'Tester' }, profiles: [liveProfile, other], active_profile_id: activeId, profile_state: 'single' });
    if (input.endsWith('/profiles/p2/activate') && init?.method === 'POST') { activeId = 'p2'; return response(other); }
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) {
      feedCalls += 1;
      if (activeId === 'p1' && feedCalls > 1) return new Promise<Response>(resolve => { pending.push(resolve); });
      return response(activeId === 'p1' ? { items: [liveVacancy], total: 1 }
        : { profile_id: 'p2', profile_version: 1, state: 'ready', items: [{ ...liveVacancy, vacancy_id: 'other-1', title: 'Other vacancy' }], total: 1, offset: 0, limit: 5 });
    }
    if (input.endsWith('/saved') || input.endsWith('/premium/templates') || input.endsWith('/premium/runs')) return response({ items: [] });
    return response({}, 404);
  }));
  render(<MiniappPage/>);
  await screen.findByText('Live vacancy');
  fireEvent.click(screen.getByRole('button', { name: 'Обновить вакансии' }));
  fireEvent.click(screen.getByRole('button', { name: 'Фильтры' }));
  fireEvent.click(screen.getByRole('button', { name: 'Показать вакансии' }));
  expect(pending).toHaveLength(2);
  fireEvent.click(within(screen.getByRole('navigation', { name: 'Навигация' })).getByRole('button', { name: 'Мои профили' }));
  fireEvent.click(screen.getByRole('button', { name: 'Сделать активным →' }));
  fireEvent.click(within(screen.getByRole('navigation', { name: 'Навигация' })).getByRole('button', { name: 'Лента вакансий' }));
  expect(await screen.findByText('Other vacancy')).toBeInTheDocument();
  await act(async () => {
    for (const resolve of pending) resolve(await response({ items: [{ ...liveVacancy, title: 'Late old vacancy' }], total: 1 }));
  });
  expect(screen.queryByText('Late old vacancy')).not.toBeInTheDocument();
});

it('clears feed cards while an active profile edit is being saved', async () => {
  let resolveEdit!: (value: Response) => void;
  const edit = new Promise<Response>(resolve => { resolveEdit = resolve; });
  vi.stubGlobal('fetch', vi.fn((input: string, init?: RequestInit) => {
    if (input.endsWith('/me')) return response({ user: { id: 1, first_name: 'Tester' }, profiles: [liveProfile], active_profile_id: 'p1', profile_state: 'single' });
    if (input.endsWith('/profiles/p1') && init?.method === 'PUT') return edit;
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) return response({ items: [liveVacancy], total: 1 });
    if (input.endsWith('/saved') || input.endsWith('/premium/templates') || input.endsWith('/premium/runs')) return response({ items: [] });
    return response({}, 404);
  }));
  render(<MiniappPage/>);
  await screen.findByText('Live vacancy');
  fireEvent.click(within(screen.getByRole('navigation', { name: 'Навигация' })).getByRole('button', { name: 'Мои профили' }));
  fireEvent.click(screen.getByRole('button', { name: /Изменить/ }));
  fireEvent.click(screen.getByRole('button', { name: /Сохранить профиль/ }));
  fireEvent.click(within(screen.getByRole('navigation', { name: 'Навигация' })).getByRole('button', { name: 'Лента вакансий' }));
  expect(screen.queryByText('Live vacancy')).not.toBeInTheDocument();
  expect(screen.getByRole('status')).toHaveTextContent(/обновля/i);
  resolveEdit(await response({ ...liveProfile, version: 2 }));
});

it('shows confirmed partial matches while updating and isolates another profile', async () => {
  let feedCalls = 0;
  vi.stubGlobal('fetch', vi.fn((input: string) => {
    if (input.endsWith('/me')) return response({ user: { id: 1, first_name: 'Tester' }, profiles: [liveProfile], active_profile_id: 'p1', profile_state: 'single' });
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) {
      feedCalls += 1;
      return response(feedCalls === 1
        ? { profile_id: 'p1', profile_version: 1, state: 'updating', items: [liveVacancy], total: 1, offset: 0, limit: 5 }
        : { profile_id: 'p2', profile_version: 1, state: 'ready', items: [liveVacancy], total: 1, offset: 0, limit: 5 });
    }
    if (input.endsWith('/saved') || input.endsWith('/premium/templates') || input.endsWith('/premium/runs')) return response({ items: [] });
    return response({}, 404);
  }));
  render(<MiniappPage/>);
  await screen.findByText('Live vacancy');
  expect(screen.getByText('Live vacancy')).toBeInTheDocument();
  expect(screen.queryByRole('status')).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Обновить вакансии' }));
  await waitFor(() => expect(feedCalls).toBe(2));
  expect(screen.queryByText('Live vacancy')).not.toBeInTheDocument();
  expect(screen.getByRole('status')).toHaveTextContent(/обновля/i);
});

it('surfaces a feed preparation error instead of polling indefinitely', async () => {
  let feedCalls = 0;
  vi.stubGlobal('fetch', vi.fn((input: string) => {
    if (input.endsWith('/me')) return response({ user: { id: 1, first_name: 'Tester' }, profiles: [liveProfile], active_profile_id: 'p1', profile_state: 'single' });
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) {
      feedCalls += 1;
      return response({ profile_id: 'p1', profile_version: 1, state: 'error', items: [], total: 0, offset: 0, limit: 5, error_reason: 'database_unavailable' });
    }
    if (input.endsWith('/saved') || input.endsWith('/premium/templates') || input.endsWith('/premium/runs')) return response({ items: [] });
    return response({}, 404);
  }));
  render(<MiniappPage/>);
  expect(await screen.findByRole('alert')).toHaveTextContent(/не удалось прочитать реестр/i);
  expect(feedCalls).toBe(1);
});

it('does not display feed cards when active profile state is ambiguous', async () => {
  vi.stubGlobal('fetch', vi.fn((input: string) => {
    if (input.endsWith('/me')) return response({ user: { id: 1, first_name: 'Tester' }, profiles: [liveProfile], active_profile_id: 'p1', profile_state: 'ambiguous' });
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) return response({ items: [liveVacancy], total: 1 });
    if (input.endsWith('/saved') || input.endsWith('/premium/templates') || input.endsWith('/premium/runs')) return response({ items: [] });
    return response({}, 404);
  }));
  render(<MiniappPage/>);
  await screen.findByText('Выбери активный профиль.');
  expect(screen.queryByText('Live vacancy')).not.toBeInTheDocument();
  expect(screen.getByText('Выбери активный профиль.')).toBeInTheDocument();
});

it('shows role-specific AI and MLOps skill examples without selecting them', async () => {
  vi.stubGlobal('fetch', vi.fn((input: string) => {
    if (input.endsWith('/me')) return response({ user: { id: 1, first_name: 'Tester' }, profiles: [liveProfile], active_profile_id: 'p1', premium_enabled: true, ai_engineering_enabled: true });
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) return response({ items: [], total: 0 });
    if (input.endsWith('/saved') || input.endsWith('/premium/templates') || input.endsWith('/premium/runs')) return response({ items: [] });
    return response({}, 404);
  }));
  render(<MiniappPage/>);
  await screen.findByText('Live Profile');
  fireEvent.click(within(screen.getByRole('navigation', { name: 'Навигация' })).getByRole('button', { name: /профили/i }));
  fireEvent.click(screen.getByRole('button', { name: 'Новый профиль' }));
  fireEvent.change(screen.getByRole('combobox', { name: 'Направление' }), { target: { value: 'ai_engineering' } });
  fireEvent.change(screen.getByRole('combobox', { name: 'Роль' }), { target: { value: 'applied_ai_engineer' } });
  const skills = screen.getByPlaceholderText('RAG, agents, embeddings');
  expect(skills).toHaveValue('');
  fireEvent.change(screen.getByRole('combobox', { name: 'Направление' }), { target: { value: 'data_ai' } });
  fireEvent.change(screen.getByRole('combobox', { name: 'Роль' }), { target: { value: 'mlops_engineer' } });
  expect(screen.getByPlaceholderText('MLflow, Kubernetes, Docker')).toHaveValue('');
});

it('hides new AI roles while the bridge flag is disabled', async () => {
  vi.stubGlobal('fetch', vi.fn((input: string) => {
    if (input.endsWith('/me')) return response({ user: { id: 1, first_name: 'Tester' }, profiles: [liveProfile], active_profile_id: 'p1', premium_enabled: true, ai_engineering_enabled: false });
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) return response({ items: [], total: 0 });
    if (input.endsWith('/saved') || input.endsWith('/premium/templates') || input.endsWith('/premium/runs')) return response({ items: [] });
    return response({}, 404);
  }));
  render(<MiniappPage/>);
  await screen.findByText('Live Profile');
  fireEvent.click(within(screen.getByRole('navigation', { name: 'Навигация' })).getByRole('button', { name: /профили/i }));
  fireEvent.click(screen.getByRole('button', { name: 'Новый профиль' }));
  const direction = screen.getByRole('combobox', { name: 'Направление' });
  expect(within(direction).queryByRole('option', { name: 'AI Engineering' })).not.toBeInTheDocument();
  fireEvent.change(direction, { target: { value: 'data_ai' } });
  const role = screen.getByRole('combobox', { name: 'Роль' });
  expect(within(role).queryByRole('option', { name: 'Applied AI Engineer' })).not.toBeInTheDocument();
  expect(within(role).queryByRole('option', { name: 'MLOps Engineer' })).not.toBeInTheDocument();
  expect(within(role).getByRole('option', { name: 'AI-инженер' })).toBeInTheDocument();
});

it('keeps a migrated AI profile visible and editable when bridge mode is restored', async () => {
  const profile = { ...liveProfile, name: 'Applied AI profile', direction_id: 'ai_engineering', role_id: 'applied_ai_engineer' };
  vi.stubGlobal('fetch', vi.fn((input: string) => {
    if (input.endsWith('/me')) return response({ user: { id: 1, first_name: 'Tester' }, profiles: [profile], active_profile_id: 'p1', premium_enabled: true, ai_engineering_enabled: false });
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) return response({ items: [], total: 0 });
    if (input.endsWith('/saved') || input.endsWith('/premium/templates') || input.endsWith('/premium/runs')) return response({ items: [] });
    return response({}, 404);
  }));
  render(<MiniappPage/>);
  await screen.findByText('Applied AI profile');
  fireEvent.click(within(screen.getByRole('navigation', { name: 'Навигация' })).getByRole('button', { name: /профили/i }));
  expect(screen.getByText('AI Engineering · Applied AI Engineer')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: /Изменить/ }));
  expect(screen.getByRole('combobox', { name: 'Направление' })).toHaveValue('ai_engineering');
  expect(screen.getByRole('combobox', { name: 'Роль' })).toHaveValue('applied_ai_engineer');
});

it('shows one-time-code sign in outside Telegram without sample vacancies', async () => {
  delete (window as Window & { Telegram?: unknown }).Telegram;
  const fetchMock = vi.fn(() => response({ authenticated: false }));
  vi.stubGlobal('fetch', fetchMock);

  render(<MiniappPage/>);

  expect(await screen.findByRole('heading', { name: 'Вход через Telegram' })).toBeInTheDocument();
  expect(screen.getByLabelText('Код из Telegram')).toBeInTheDocument();
  expect(screen.queryByText('Go Backend Developer')).not.toBeInTheDocument();
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

it('opens browser profile with a code, sends CSRF for edits, and logs out', async () => {
  delete (window as Window & { Telegram?: unknown }).Telegram;
  let loggedIn = false;
  let csrfUsed = false;
  vi.stubGlobal('fetch', vi.fn((input: string, init?: RequestInit) => {
    if (input.endsWith('/auth/session')) return response({ authenticated: loggedIn, csrf_token: loggedIn ? 'csrf-value' : undefined });
    if (input.endsWith('/auth/code')) { loggedIn = true; return response({ ok: true, csrf_token: 'csrf-value' }); }
    if (input.endsWith('/auth/logout')) { loggedIn = false; return response({ ok: true }); }
    if (input.endsWith('/me')) return response({ user: { id: 1, first_name: 'Tester' }, profiles: [liveProfile], active_profile_id: 'p1', premium_enabled: true });
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) return response({ items: [], total: 0 });
    if (input.endsWith('/saved')) return response({ items: [] });
    if (input.endsWith('/premium/templates') || input.endsWith('/premium/runs')) return response({ items: [] });
    if (input.endsWith('/profiles') && init?.method === 'POST') {
      csrfUsed = (init.headers as Record<string, string>)['X-Candidate-CSRF'] === 'csrf-value';
      return response({ ...liveProfile, profile_id: 'p2' }, 201);
    }
    return response({}, 404);
  }));

  render(<MiniappPage/>);
  fireEvent.change(await screen.findByLabelText('Код из Telegram'), { target: { value: '1234567890' } });
  fireEvent.click(screen.getByRole('button', { name: /Войти на сайт/ }));
  await screen.findByText('Live Profile');
  fireEvent.click(within(screen.getByRole('navigation', { name: 'Навигация' })).getByRole('button', { name: /профили/i }));
  fireEvent.click(screen.getByRole('button', { name: 'Новый профиль' }));
  fireEvent.change(screen.getByPlaceholderText('Например, Go Backend'), { target: { value: 'Browser Role' } });
  fireEvent.change(screen.getByRole('combobox', { name: 'Вид разработки' }), { target: { value: 'backend_developer' } });
  fireEvent.click(screen.getByRole('button', { name: /Сохранить профиль/ }));
  await waitFor(() => expect(csrfUsed).toBe(true));
  fireEvent.click(screen.getByRole('button', { name: 'Выйти' }));
  expect(await screen.findByLabelText('Код из Telegram')).toBeInTheDocument();
});

it('shows the real profile and registry vacancy when launched by Telegram', async () => {
  vi.stubGlobal('fetch', vi.fn((input: string) => {
    if (input.endsWith('/me')) return response({ user: { id: 1, first_name: 'Tester' }, profiles: [liveProfile], active_profile_id: 'p1', premium_enabled: true });
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) return response({ items: [liveVacancy], total: 1 });
    if (input.endsWith('/saved')) return response({ items: [] });
    if (input.endsWith('/premium/templates')) return response({ items: [] });
    if (input.endsWith('/premium/runs')) return response({ items: [] });
    return response({}, 404);
  }));

  render(<MiniappPage/>);

  await waitFor(() => expect(screen.getByText('Live vacancy')).toBeInTheDocument());
  expect(screen.getByText('Live Profile')).toBeInTheDocument();
  expect(screen.queryByText('Go Backend Developer')).not.toBeInTheDocument();
});

it('saves a live vacancy through the candidate API and shows it in the archive', async () => {
  let saved = false;
  vi.stubGlobal('fetch', vi.fn((input: string, init?: RequestInit) => {
    if (input.endsWith('/me')) return response({ user: { id: 1, first_name: 'Tester' }, profiles: [liveProfile], active_profile_id: 'p1', premium_enabled: true });
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) return response({ items: [liveVacancy], total: 1 });
    if (input.endsWith('/saved/live-1') && init?.method === 'PUT') { saved = true; return response({ saved: true }); }
    if (input.endsWith('/saved')) return response({ items: saved ? [{ ...liveVacancy, saved: true }] : [] });
    if (input.endsWith('/premium/templates')) return response({ items: [] });
    if (input.endsWith('/premium/runs')) return response({ items: [] });
    return response({}, 404);
  }));
  render(<MiniappPage/>);
  await screen.findByText('Live vacancy');

  fireEvent.click(screen.getByRole('button', { name: 'Сохранить вакансию' }));
  await waitFor(() => expect(saved).toBe(true));
  fireEvent.click(within(screen.getByRole('navigation', { name: 'Навигация' })).getByRole('button', { name: /Сохранённые/ }));
  await waitFor(() => expect(screen.getByText('Live vacancy')).toBeInTheDocument());
});

it('shows live Premium search status and starts a run from the active profile template', async () => {
  let started = false;
  const startedAt = '2026-11-12T10:15:00+00:00';
  vi.stubGlobal('fetch', vi.fn((input: string, init?: RequestInit) => {
    if (input.endsWith('/me')) return response({ user: { id: 1, first_name: 'Tester' }, profiles: [liveProfile], active_profile_id: 'p1', premium_enabled: true });
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) return response({ items: [liveVacancy], total: 1 });
    if (input.endsWith('/saved')) return response({ items: [] });
    if (input.endsWith('/premium/templates')) return response({ items: [{ id: 'role:backend_developer', label: 'По роли', query: 'Go backend вакансии' }] });
    if (input.endsWith('/premium/runs') && init?.method === 'POST') { started = true; return response({ id: 'run-1', status: 'queued', created_at: startedAt, query: 'Go backend вакансии', confirmed_count: 0, metrics: { scanned: 12, found: 2, pending: 1, accepted: 0, rejected: 0, errors: 0 }, source_states: { premium: { status: 'queued' } } }, 202); }
    if (input.endsWith('/premium/runs')) return response({ items: [] });
    if (input.endsWith('/premium/runs/run-1')) return response({ id: 'run-1', status: 'queued' });
    if (input.endsWith('/premium/runs/run-1/results')) return response({ items: [], total: 0 });
    return response({}, 404);
  }));
  render(<MiniappPage/>);
  await screen.findByText('Live vacancy');
  fireEvent.click(within(screen.getByRole('navigation', { name: 'Навигация' })).getByRole('button', { name: /Premium поиск/ }));
  expect(await screen.findByText('Go backend вакансии')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Запустить поиск' }));
  await waitFor(() => expect(started).toBe(true));
  expect(await screen.findByRole('heading', { name: 'Go backend вакансии' })).toBeInTheDocument();
  expect(screen.getByText('Просмотрено')).toBeInTheDocument();
  expect(screen.getByText('12')).toBeInTheDocument();
  expect(screen.getByRole('heading', { name: 'Последние запуски' })).toBeInTheDocument();
  expect(screen.getAllByText('В очереди')).toHaveLength(3);
});

it('creates a profile in the shared bot store before showing it in the Mini App', async () => {
  let created = false;
  vi.stubGlobal('fetch', vi.fn((input: string, init?: RequestInit) => {
    if (input.endsWith('/me')) return response({
      user: { id: 1, first_name: 'Tester' },
      profiles: created ? [liveProfile, { ...liveProfile, profile_id: 'p2', name: 'Frontend Role', is_active: false }] : [liveProfile],
      active_profile_id: 'p1', premium_enabled: true,
    });
    if (input.endsWith('/profiles') && init?.method === 'POST') { created = true; return response({ ...liveProfile, profile_id: 'p2', name: 'Frontend Role', is_active: false }, 201); }
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) return response({ items: [liveVacancy], total: 1 });
    if (input.endsWith('/saved')) return response({ items: [] });
    if (input.endsWith('/premium/templates')) return response({ items: [] });
    if (input.endsWith('/premium/runs')) return response({ items: [] });
    return response({}, 404);
  }));
  render(<MiniappPage/>);
  await screen.findByText('Live vacancy');
  fireEvent.click(within(screen.getByRole('navigation', { name: 'Навигация' })).getByRole('button', { name: 'Мои профили' }));
  fireEvent.click(screen.getByRole('button', { name: 'Новый профиль' }));
  fireEvent.change(screen.getByRole('textbox', { name: 'Название профиля' }), { target: { value: 'Frontend Role' } });
  fireEvent.change(screen.getByRole('combobox', { name: 'Вид разработки' }), { target: { value: 'frontend_developer' } });
  fireEvent.click(screen.getByRole('button', { name: /Сохранить профиль/ }));
  await waitFor(() => expect(created).toBe(true));
  await screen.findByText('Live vacancy');
  fireEvent.click(within(screen.getByRole('navigation', { name: 'Навигация' })).getByRole('button', { name: 'Мои профили' }));
  expect(await screen.findByText('Frontend Role')).toBeInTheDocument();
});

it('starts first-time users in profile setup and opens the feed after saving', async () => {
  let created = false;
  vi.stubGlobal('fetch', vi.fn((input: string, init?: RequestInit) => {
    if (input.endsWith('/me')) return response({
      user: { id: 1, first_name: 'Tester' }, profiles: created ? [liveProfile] : [],
      active_profile_id: created ? 'p1' : null, premium_enabled: true,
    });
    if (input.endsWith('/profiles') && init?.method === 'POST') { created = true; return response(liveProfile, 201); }
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) return response({ items: created ? [liveVacancy] : [], total: created ? 1 : 0 });
    if (input.endsWith('/saved') || input.endsWith('/premium/templates') || input.endsWith('/premium/runs')) return response({ items: [] });
    return response({}, 404);
  }));
  render(<MiniappPage/>);
  expect(await screen.findByRole('dialog', { name: 'Что вам подходит?' })).toBeInTheDocument();
  fireEvent.change(screen.getByRole('textbox', { name: 'Название профиля' }), { target: { value: 'Go Backend' } });
  fireEvent.change(screen.getByRole('combobox', { name: 'Вид разработки' }), { target: { value: 'backend_developer' } });
  fireEvent.click(screen.getByRole('button', { name: /Открыть вакансии/ }));
  expect(await screen.findByText('Live vacancy')).toBeInTheDocument();
  expect(screen.queryByRole('dialog', { name: 'Что вам подходит?' })).not.toBeInTheDocument();
});

it('sends selected backend stacks and multiple grades when saving a profile', async () => {
  let submitted: Record<string, unknown> | null = null;
  vi.stubGlobal('fetch', vi.fn((input: string, init?: RequestInit) => {
    if (input.endsWith('/me')) return response({ user: { id: 1, first_name: 'Tester' }, profiles: [liveProfile], active_profile_id: 'p1', premium_enabled: true });
    if (input.endsWith('/profiles') && init?.method === 'POST') {
      submitted = JSON.parse(String(init.body));
      return response(liveProfile, 201);
    }
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) return response({ items: [liveVacancy], total: 1 });
    if (input.endsWith('/saved')) return response({ items: [] });
    if (input.endsWith('/premium/templates')) return response({ items: [] });
    if (input.endsWith('/premium/runs')) return response({ items: [] });
    return response({}, 404);
  }));
  render(<MiniappPage/>);
  await screen.findByText('Live vacancy');
  fireEvent.click(within(screen.getByRole('navigation', { name: 'Навигация' })).getByRole('button', { name: 'Мои профили' }));
  fireEvent.click(screen.getByRole('button', { name: 'Новый профиль' }));
  fireEvent.change(screen.getByRole('textbox', { name: 'Название профиля' }), { target: { value: 'Backend Role' } });
  fireEvent.change(screen.getByRole('combobox', { name: 'Вид разработки' }), { target: { value: 'backend_developer' } });
  fireEvent.click(screen.getByRole('button', { name: 'Язык разработки' }));
  fireEvent.click(screen.getByRole('checkbox', { name: 'Go' }));
  fireEvent.click(screen.getByRole('checkbox', { name: 'C++' }));
  fireEvent.click(screen.getByRole('button', { name: 'Грейды' }));
  fireEvent.click(screen.getByRole('checkbox', { name: 'Middle' }));
  fireEvent.click(screen.getByRole('checkbox', { name: 'Senior' }));
  fireEvent.click(screen.getByRole('button', { name: /Сохранить профиль/ }));

  await waitFor(() => expect(submitted).toMatchObject({
    stacks: ['go', 'cpp'], seniority: ['middle', 'senior'],
  }));
});

it('edits profile filters and loads the complete vacancy text', async () => {
  let submitted: Record<string, unknown> | undefined;
  vi.stubGlobal('fetch', vi.fn((input: string, init?: RequestInit) => {
    if (input.endsWith('/me')) return response({ user: { id: 1, first_name: 'Tester' }, profiles: [liveProfile], active_profile_id: 'p1', premium_enabled: true });
    if (input.endsWith('/profiles/p1') && init?.method === 'PUT') { submitted = JSON.parse(String(init.body)); return response(liveProfile); }
    if (input.endsWith('/vacancies/live-1/text')) return response({ text: 'Полный текст\nВторая строка' });
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) return response({ items: [liveVacancy], total: 1 });
    if (input.endsWith('/saved') || input.endsWith('/premium/templates') || input.endsWith('/premium/runs')) return response({ items: [] });
    return response({}, 404);
  }));
  render(<MiniappPage/>);
  await screen.findByText('Live vacancy');
  fireEvent.click(within(screen.getByRole('navigation', { name: 'Навигация' })).getByRole('button', { name: 'Мои профили' }));
  fireEvent.click(screen.getByRole('button', { name: /Изменить/ }));
  fireEvent.click(screen.getByRole('button', { name: 'Формат работы' }));
  fireEvent.click(screen.getByRole('checkbox', { name: 'Удалённо' }));
  fireEvent.click(screen.getByRole('button', { name: 'Регион' }));
  fireEvent.click(screen.getByRole('checkbox', { name: 'Европа' }));
  fireEvent.click(screen.getByRole('button', { name: 'Язык вакансии' }));
  fireEvent.click(screen.getByRole('checkbox', { name: 'Английский' }));
  fireEvent.click(screen.getByRole('button', { name: /Сохранить профиль/ }));
  await waitFor(() => expect(submitted).toMatchObject({ formats: ['remote'], geography: ['europe'], vacancy_languages: ['en'] }));
  fireEvent.click(await screen.findByRole('button', { name: 'Live vacancy' }));
  expect(await screen.findByText(/Вторая строка/)).toBeInTheDocument();
});

it('filters the feed without changing the profile', async () => {
  const calls: string[] = [];
  vi.stubGlobal('fetch', vi.fn((input: string, init?: RequestInit) => {
    calls.push(`${init?.method ?? 'GET'} ${input}`);
    if (input.endsWith('/me')) return response({ user: { id: 1, first_name: 'Tester' }, profiles: [liveProfile], active_profile_id: 'p1', premium_enabled: true });
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) return response({ items: [liveVacancy], total: 1 });
    if (input.endsWith('/saved') || input.endsWith('/premium/templates') || input.endsWith('/premium/runs')) return response({ items: [] });
    return response({}, 404);
  }));
  render(<MiniappPage/>);
  await screen.findByText('Live vacancy');
  expect(screen.queryByText('Фильтры профиля')).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Фильтры' }));
  fireEvent.click(screen.getByRole('button', { name: 'Формат работы' }));
  fireEvent.click(screen.getByRole('checkbox', { name: 'Удалённо' }));
  fireEvent.click(screen.getByRole('button', { name: 'Показать вакансии' }));
  await waitFor(() => expect(calls.some(call => call.includes('formats=remote'))).toBe(true));
  expect(calls.some(call => call.startsWith('PUT ') && call.includes('/profiles/'))).toBe(false);
});

it('keeps missing vacancy facts out of both the list and the details', async () => {
  const partial = { ...liveVacancy, company: 'Не указана', grade: '—', format: 'Не указано', location: 'Не указано', salary: '-' };
  vi.stubGlobal('fetch', vi.fn((input: string) => {
    if (input.endsWith('/me')) return response({ user: { id: 1 }, profiles: [liveProfile], active_profile_id: 'p1' });
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) return response({ profile_id: 'p1', profile_version: 1, state: 'ready', items: [partial], total: 1 });
    if (input.endsWith('/text')) return response({ text: '' });
    if (input.endsWith('/saved') || input.endsWith('/premium/templates') || input.endsWith('/premium/runs')) return response({ items: [] });
    return response({}, 404);
  }));

  render(<MiniappPage/>);
  fireEvent.click(await screen.findByRole('button', { name: partial.title }));
  const details = within(screen.getByRole('dialog', { name: 'Подробности вакансии' }));
  expect(details.queryAllByText(/не указан/i)).toHaveLength(0);
  expect(await details.findByText('Оригинальный текст недоступен.')).toBeInTheDocument();
  expect(details.getByText('Go')).toBeInTheDocument();
});

it('ignores late Premium results after switching runs', async () => {
  const runs = ['old', 'new'].map(id => ({ id, query: `Run ${id}`, status: 'completed', confirmed_count: 1 }));
  let resolveOld!: (value: Response) => void;
  const delayedOld = new Promise<Response>(resolve => { resolveOld = resolve; });
  vi.stubGlobal('fetch', vi.fn((input: string) => {
    if (input.endsWith('/me')) return response({ user: { id: 1 }, profiles: [liveProfile], active_profile_id: 'p1', premium_enabled: true });
    if (input.endsWith('/feed/settings')) return response({ older_days: 7, max_older_days: 30 });
    if (input.includes('/feed')) return response({ items: [liveVacancy], total: 1 });
    if (input.endsWith('/premium/runs/old/results')) return delayedOld;
    if (input.endsWith('/premium/runs/new/results')) return response({ items: [{ ...liveVacancy, id: 'new-result', title: 'New result' }] });
    if (input.endsWith('/premium/runs')) return response({ items: runs });
    if (input.endsWith('/saved') || input.endsWith('/premium/templates')) return response({ items: [] });
    return response({}, 404);
  }));
  render(<MiniappPage/>);
  await screen.findByText('Live vacancy');
  fireEvent.click(within(screen.getByRole('navigation', { name: 'Навигация' })).getByRole('button', { name: /Premium поиск/ }));
  fireEvent.click(await screen.findByRole('button', { name: /Run new/ }));
  expect(await screen.findByText('New result')).toBeInTheDocument();
  await act(async () => { resolveOld(await response({ items: [{ ...liveVacancy, id: 'old-result', title: 'Old result' }] })); });
  expect(screen.queryByText('Old result')).not.toBeInTheDocument();
  expect(screen.getByText('New result')).toBeInTheDocument();
});
