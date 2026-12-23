// Human-readable date formatting for list rows and tooltips. Raw ISO strings
// (2026-12-12T18:53:39.084704Z) never reach the screen: rows show a short
// relative age ("5m ago", "6d ago") and the exact instant lives in a tooltip.

// A short relative age for a timestamp: "just now", "5m ago", "3h ago",
// "6d ago", and a readable date ("Dec 12, 2026") once the age passes a month.
// Returns "-" for a missing or unparseable value so a row never renders blank.
export function formatRelativeDate(iso?: string | null): string {
  if (!iso) return "-";
  const then = Date.parse(iso);
  if (Number.isNaN(then)) return "-";
  const seconds = Math.max(0, Math.round((Date.now() - then) / 1000));
  if (seconds < 60) return "just now";
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.round(hours / 24);
  if (days < 30) return `${days}d ago`;
  return new Intl.DateTimeFormat(undefined, {
    month: "short",
    day: "numeric",
    year: "numeric",
  }).format(then);
}

// When something happened, for a sentence: the time of day if it was today,
// else the full date and time.
export function formatClock(iso: string): string {
  const then = new Date(iso);
  return then.toDateString() === new Date().toDateString()
    ? then.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })
    : formatFullDate(iso);
}

// The full, locale-readable instant ("Dec 12, 2026, 6:53 PM") for a tooltip or
// title attribute. Returns "" for a missing or unparseable value.
export function formatFullDate(iso?: string | null): string {
  if (!iso) return "";
  const then = Date.parse(iso);
  if (Number.isNaN(then)) return "";
  return new Intl.DateTimeFormat(undefined, {
    month: "short",
    day: "numeric",
    year: "numeric",
    hour: "numeric",
    minute: "2-digit",
  }).format(then);
}
