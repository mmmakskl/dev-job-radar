import { afterEach, expect, it, vi } from 'vitest';
import { startVisiblePoll } from './visible-poll';

afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); });

it('does not overlap requests and pauses while the page is hidden', async () => {
  vi.useFakeTimers();
  let finish!: () => void;
  const task = vi.fn(() => new Promise<void>(resolve => { finish = resolve; }));
  const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
  const stop = startVisiblePoll(task, 1000);
  await vi.advanceTimersByTimeAsync(1000);
  expect(task).toHaveBeenCalledTimes(1);
  await vi.advanceTimersByTimeAsync(5000);
  expect(task).toHaveBeenCalledTimes(1);
  finish();
  await vi.advanceTimersByTimeAsync(0);
  visibility.mockReturnValue('hidden');
  await vi.advanceTimersByTimeAsync(2000);
  expect(task).toHaveBeenCalledTimes(1);
  visibility.mockReturnValue('visible');
  await vi.advanceTimersByTimeAsync(1000);
  expect(task).toHaveBeenCalledTimes(2);
  stop();
  finish();
  await vi.advanceTimersByTimeAsync(5000);
  expect(task).toHaveBeenCalledTimes(2);
});
