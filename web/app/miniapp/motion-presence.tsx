'use client';

import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react';

/** Keep only the visual exit mounted. The closed subtree is immediately inert. */
export default function MotionPresence({ children, retain = true }: {
  children: ReactNode;
  retain?: boolean;
}) {
  const open = Boolean(children);
  const [previouslyOpen, setPreviouslyOpen] = useState(open);
  const [exiting, setExiting] = useState(false);
  const last = useRef(children);

  if (open !== previouslyOpen) {
    setPreviouslyOpen(open);
    setExiting(!open && retain);
  }

  useLayoutEffect(() => {
    if (open || !exiting || !retain) last.current = children;
  }, [children, open, exiting, retain]);

  useEffect(() => {
    if (!exiting || !retain) return;
    // Fallback when a WebView does not report transitionend.
    const timeout = window.setTimeout(() => setExiting(false), 180);
    return () => window.clearTimeout(timeout);
  }, [exiting, retain]);

  if (!open && (!exiting || !retain)) return null;
  return <div
    className="ma-motion-presence"
    data-closing={!open || undefined}
    inert={!open}
    aria-hidden={!open || undefined}
    onTransitionEnd={event => {
      if (!open && event.propertyName === 'opacity' && event.target instanceof HTMLElement
          && event.target.parentElement === event.currentTarget) setExiting(false);
    }}
  >{open ? children : last.current}</div>;
}
