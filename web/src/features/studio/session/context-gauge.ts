// How full a session's context window is, as positions on a 0-100 line.

export interface Segment {
  from: number;
  to: number;
  /** Added since the last summary. */
  dashed: boolean;
  /** Beyond the first point where primer acts. */
  over: boolean;
}

export interface Gauge {
  percent: number;
  used: number;
  segments: Segment[];
  seam: number | null;
  soft: number | null;
  hard: number | null;
  window: string;
  text: string;
}

export type ContextView =
  { kind: "gauge"; gauge: Gauge } | { kind: "tokens"; label: string } | null;

export function shortTokens(tokens: number): string {
  if (tokens >= 1_000_000) return `${Number((tokens / 1_000_000).toFixed(1))}M`;
  if (tokens >= 1000) return `${Math.round(tokens / 1000)}K`;
  return `${tokens}`;
}

export function contextView({
  used,
  window,
  soft,
  hard,
  compactedTo,
}: {
  used: number;
  window: number | null;
  soft: number | null;
  hard: number | null;
  compactedTo: number;
}): ContextView {
  if (!window) {
    return used > 0
      ? { kind: "tokens", label: `${shortTokens(used)} used` }
      : null;
  }
  const at = (tokens: number): number => Math.min(100, (tokens / window) * 100);
  const end = at(used);
  const seam = compactedTo > 0 ? at(compactedTo) : null;
  const first = soft ?? hard;
  const mark = first == null ? null : at(first);
  const stretch = (from: number, to: number, dashed: boolean): Segment[] => {
    if (to <= from) return [];
    if (mark == null || to <= mark) return [{ from, to, dashed, over: false }];
    if (from >= mark) return [{ from, to, dashed, over: true }];
    return [
      { from, to: mark, dashed, over: false },
      { from: mark, to, dashed, over: true },
    ];
  };
  const solidEnd = seam == null ? end : Math.min(seam, end);
  const percent = Math.round(end);
  const points = [
    soft == null ? null : `tidy up from ${shortTokens(soft)}`,
    hard == null ? null : `summary from ${shortTokens(hard)}`,
  ].filter(Boolean);
  const marks = points.join(", ");
  const counted = `${percent}%, ${shortTokens(used)} of ${shortTokens(window)} tokens.`;
  return {
    kind: "gauge",
    gauge: {
      percent,
      used,
      segments: [
        ...stretch(0, solidEnd, false),
        ...stretch(solidEnd, end, true),
      ],
      seam,
      soft: soft == null ? null : at(soft),
      hard: hard == null ? null : at(hard),
      window: shortTokens(window),
      text: marks
        ? `${counted} ${marks.charAt(0).toUpperCase()}${marks.slice(1)}.`
        : counted,
    },
  };
}
