/** Poll only while visible, scheduling each attempt after the previous one ends. */
export function startVisiblePoll(task: () => Promise<void>, interval: number): () => void {
  let stopped = false;
  let timer: ReturnType<typeof setTimeout>;
  const schedule = () => { if (!stopped) timer = setTimeout(tick, interval); };
  const tick = async () => {
    try {
      if (document.visibilityState === 'visible') await task();
    } finally {
      schedule();
    }
  };
  schedule();
  return () => { stopped = true; clearTimeout(timer); };
}
