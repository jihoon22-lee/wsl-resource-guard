import type { ComponentChildren } from 'preact';
import { useEffect } from 'preact/hooks';

export function Badge({
  tone = 'muted',
  children,
}: {
  tone?: 'ok' | 'warn' | 'crit' | 'muted' | 'info' | 'normal' | 'warning' | 'critical' | 'unknown';
  children: ComponentChildren;
}) {
  const mapped =
    tone === 'normal'
      ? 'ok'
      : tone === 'warning'
        ? 'warn'
        : tone === 'critical'
          ? 'crit'
          : tone === 'unknown'
            ? 'muted'
            : tone;
  return <span class={`pill pill-${mapped}`}>{children}</span>;
}

/** Neutral informational loading/status bar — never styled as amber warning (fixes audit bug #4). */
export function StatusNote({ text, tone = 'neutral' }: { text: string; tone?: 'neutral' | 'warn' | 'crit' | 'ok' }) {
  return <div class={`status-note note-${tone}`}>{text}</div>;
}

export function EmptyState({ title, description }: { title: string; description?: string }) {
  return (
    <div class="empty-state">
      <div class="empty-title">{title}</div>
      {description && <div class="empty-desc">{description}</div>}
    </div>
  );
}

export function Modal({
  open,
  title,
  onClose,
  children,
  wide = false,
}: {
  open: boolean;
  title: string;
  onClose: () => void;
  children: ComponentChildren;
  wide?: boolean;
}) {
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, onClose]);

  if (!open) return null;
  return (
    <div
      class="modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-label={title}
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div class={`modal-panel${wide ? ' modal-wide' : ''}`}>
        <div class="modal-head">
          <h3 class="modal-title">{title}</h3>
          <button type="button" class="btn btn-ghost btn-sm" onClick={onClose} aria-label="닫기">
            ✕
          </button>
        </div>
        <div class="modal-body">{children}</div>
      </div>
    </div>
  );
}
