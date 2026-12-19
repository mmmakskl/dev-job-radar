'use client';

import { useLayoutEffect, useRef, type RefObject } from 'react';

const focusableSelector = 'button, a[href], input, select, textarea, summary, [tabindex]';

export function usePanelFocus(
  panelRef: RefObject<HTMLElement | null>,
  open: boolean,
  onDismiss: (() => void) | undefined,
  modal = true,
) {
  const dismiss = useRef(onDismiss);
  useLayoutEffect(() => { dismiss.current = onDismiss; }, [onDismiss]);

  useLayoutEffect(() => {
    const panel = panelRef.current;
    if (!open || !panel) return;

    const opener = document.activeElement;
    const focusable = () => Array.from(panel.querySelectorAll<HTMLElement>(focusableSelector))
      .filter(element => element.tabIndex >= 0 && !element.matches(':disabled') && !element.closest('[inert],[hidden]') && element.getClientRects().length > 0);

    const initial = panel.querySelector<HTMLElement>('[data-initial-focus]') ?? focusable()[0] ?? panel;
    initial.focus({ preventScroll: true });

    function handleKeyDown(event: KeyboardEvent) {
      if (event.defaultPrevented) return;
      if (event.key === 'Escape' && dismiss.current) {
        event.preventDefault();
        dismiss.current();
        return;
      }
      if (!modal || event.key !== 'Tab') return;

      const items = focusable();
      const index = items.findIndex(item => item === document.activeElement);
      const end = event.shiftKey ? 0 : items.length - 1;
      if (index === end || index === -1) {
        event.preventDefault();
        (items[event.shiftKey ? items.length - 1 : 0] ?? panelRef.current)?.focus();
      }
    }

    document.addEventListener('keydown', handleKeyDown);
    return () => {
      document.removeEventListener('keydown', handleKeyDown);
      if (opener instanceof HTMLElement && opener.isConnected &&
          (panel.contains(document.activeElement) || document.activeElement === document.body)) {
        opener.focus({ preventScroll: true });
      }
    };
  }, [panelRef, open, modal]);
}
