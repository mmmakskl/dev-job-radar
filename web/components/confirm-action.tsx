'use client';

import React, { useId, useRef } from 'react';
import { usePanelFocus } from '../lib/use-panel-focus';

export function ConfirmAction({ title, description, onConfirm, onCancel }: { title:string; description:string; onConfirm:()=>void; onCancel:()=>void }) {
  const dialog = useRef<HTMLDivElement>(null);
  const titleId = useId();
  const descriptionId = useId();
  usePanelFocus(dialog, true, onCancel);
  return <div className="modal" ref={dialog} tabIndex={-1} role="dialog" aria-modal="true" aria-labelledby={titleId} aria-describedby={descriptionId}>
    <div><h2 id={titleId}>{title}</h2><p className="muted" id={descriptionId}>{description}</p>
      <div className="actions"><button className="button danger" onClick={onConfirm}>Подтвердить</button><button className="button secondary" onClick={onCancel} data-initial-focus>Отмена</button></div>
    </div>
  </div>;
}
