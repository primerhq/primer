import { create } from "zustand";
import { Copy, X } from "lucide-react";

export type ToastTone = "info" | "success" | "error";

export interface Toast {
  id: number;
  tone: ToastTone;
  message: string;
  requestId?: string | null;
}

const MAX_VISIBLE = 5;
const AUTO_DISMISS_MS: Record<ToastTone, number | null> = {
  info: 4_000,
  success: 4_000,
  // Errors stay long enough to read and copy a request ID from.
  error: 8_000,
};

let nextId = 1;

interface ToastStoreState {
  toasts: Toast[];
  push: (toast: Omit<Toast, "id">) => number;
  dismiss: (id: number) => void;
}

export const useToastStore = create<ToastStoreState>((set, get) => ({
  toasts: [],
  push: (toast) => {
    const id = nextId++;
    set((s) => ({
      // FIFO: at most MAX_VISIBLE, oldest dropped first.
      toasts: [...s.toasts, { ...toast, id }].slice(-MAX_VISIBLE),
    }));
    const ttl = AUTO_DISMISS_MS[toast.tone];
    if (ttl != null) {
      setTimeout(() => get().dismiss(id), ttl);
    }
    return id;
  },
  dismiss: (id) =>
    set((s) => ({ toasts: s.toasts.filter((t) => t.id !== id) })),
}));

const TONE_CLASS: Record<ToastTone, string> = {
  info: "border-info/40 bg-bg-elev text-text",
  success: "border-success/40 bg-bg-elev text-text",
  error: "border-danger/40 bg-bg-elev text-text",
};

export function ToastHost() {
  const toasts = useToastStore((s) => s.toasts);
  const dismiss = useToastStore((s) => s.dismiss);
  return (
    <div
      aria-live="polite"
      className="fixed bottom-4 right-4 flex w-[min(92vw,360px)] flex-col gap-2"
      style={{ zIndex: "var(--z-toast)" }}
    >
      {toasts.map((t) => (
        <div
          key={t.id}
          role="status"
          className={`flex items-start gap-2 rounded-md border p-3 text-[13px] shadow-[var(--shadow-elev)] ${TONE_CLASS[t.tone]}`}
        >
          <p className="min-w-0 flex-1">{t.message}</p>
          {t.requestId ? (
            <button
              type="button"
              className="shrink-0 rounded-sm px-1.5 py-0.5 text-[12px] text-text-secondary hover:bg-bg-hover hover:text-text"
              onClick={() =>
                void navigator.clipboard.writeText(t.requestId as string)
              }
            >
              <Copy aria-hidden="true" size={12} className="inline" /> Copy
              request ID
            </button>
          ) : null}
          <button
            type="button"
            aria-label="Dismiss"
            className="shrink-0 rounded-sm p-0.5 text-text-muted hover:bg-bg-hover hover:text-text"
            onClick={() => dismiss(t.id)}
          >
            <X aria-hidden="true" size={14} />
          </button>
        </div>
      ))}
    </div>
  );
}
