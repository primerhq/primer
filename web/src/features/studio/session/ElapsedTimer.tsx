// A tiny, isolated elapsed/countdown clock. Its 1s setInterval lives HERE and
// only while `active` is true, so no parent (SessionView / TranscriptList)
// ever re-renders for a ticking clock. Rendered with tabular-nums so digits do
// not jitter.
import { useEffect, useState } from "react";
import { cn } from "@/lib/cn";

function formatElapsed(ms: number): string {
  const totalSeconds = Math.max(0, Math.floor(ms / 1000));
  if (totalSeconds < 60) return `${totalSeconds}s`;
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  if (minutes < 60) return `${minutes}m ${seconds}s`;
  const hours = Math.floor(minutes / 60);
  return `${hours}h ${minutes % 60}m`;
}

export interface ElapsedTimerProps {
  startedAt: string | number;
  active: boolean;
  className?: string;
}

// Counts UP from startedAt while active. When inactive it renders the elapsed
// time frozen at the last tick and clears its timer (no leak, no re-render).
export function ElapsedTimer({
  startedAt,
  active,
  className,
}: ElapsedTimerProps) {
  const startMs =
    typeof startedAt === "number" ? startedAt : Date.parse(startedAt);
  const [now, setNow] = useState<number>(() => Date.now());

  useEffect(() => {
    if (!active) return undefined;
    const id = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(id);
  }, [active]);

  const elapsed = Number.isFinite(startMs) ? now - startMs : 0;
  return (
    <span className={cn("tabular font-mono text-xs", className)}>
      {formatElapsed(elapsed)}
    </span>
  );
}

// A countdown to a deadline (for wait bars). Ticks only while active and the
// deadline is in the future; renders null once the deadline passes.
export function CountdownTimer({
  deadline,
  active,
  className,
}: {
  deadline: string;
  active: boolean;
  className?: string;
}) {
  const targetMs = Date.parse(deadline);
  const [now, setNow] = useState<number>(() => Date.now());

  useEffect(() => {
    if (!active || !Number.isFinite(targetMs)) return undefined;
    const id = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(id);
  }, [active, targetMs]);

  if (!Number.isFinite(targetMs)) return null;
  const remaining = targetMs - now;
  if (remaining <= 0) return null;
  const totalSeconds = Math.floor(remaining / 1000);
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  const pad = (x: number): string => (x < 10 ? `0${x}` : String(x));
  const label =
    hours > 0
      ? `${hours}:${pad(minutes)}:${pad(seconds)}`
      : `${pad(minutes)}:${pad(seconds)}`;
  return (
    <span className={cn("tabular font-mono text-xs", className)}>{label}</span>
  );
}
