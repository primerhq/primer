import { type ReactNode, useState } from "react";
import { cn } from "@/lib/cn";
import { Tab, TabPanel, Tabs, TabsList } from "@/components/ui/Tabs";
import { childParts, type Part } from "./read";
import {
  firstText,
  numberOf,
  type PartProps,
  toneOf,
  type Tone,
} from "./values";

// What a part holds adds no margin of its own at the edges.
const FLUSH = "[&>:first-child]:mt-0 [&>:last-child]:mb-0";

const EDGE: Record<Tone, string> = {
  neutral: "border-border-control bg-bg-1",
  info: "border-info/40 bg-info-dim",
  success: "border-success/40 bg-success-dim",
  warn: "border-warn/40 bg-warn-dim",
  danger: "border-danger/40 bg-danger-dim",
};

const INK: Record<Tone, string> = {
  neutral: "text-text",
  info: "text-info",
  success: "text-success",
  warn: "text-warn",
  danger: "text-danger",
};

const SAID: Partial<Record<Tone, string>> = {
  success: "Good",
  warn: "Warning",
  danger: "Bad",
};

// Colour is not the only thing that says a tone.
export function ToneWord({ tone }: { tone: Tone }) {
  const word = SAID[tone];
  return word ? <span className="sr-only">{`${word}: `}</span> : null;
}

export function Callout({ part, content }: PartProps) {
  const tone = toneOf(part);
  const title = firstText(part, "title");
  return (
    <div className={cn("my-3 rounded-md border p-3 text-[14px]", EDGE[tone])}>
      <ToneWord tone={tone} />
      {title ? (
        <p className={cn("mb-1 font-medium", INK[tone])}>{title}</p>
      ) : null}
      <div className={FLUSH}>{content(part.inner)}</div>
    </div>
  );
}

export function Card({ part, content }: PartProps) {
  const title = firstText(part, "title", "label");
  return (
    <section className="my-3 rounded-md border border-border-subtle bg-bg-1 p-3">
      {title ? (
        <p className="mb-1 text-[14px] font-semibold text-text">{title}</p>
      ) : null}
      <div className={FLUSH}>{content(part.inner)}</div>
    </section>
  );
}

export function Columns({ part, content }: PartProps) {
  return (
    <div className="my-3 grid items-start gap-3 [grid-template-columns:repeat(auto-fit,minmax(min(100%,11rem),1fr))] [&>*]:my-0">
      {content(part.inner)}
    </div>
  );
}

export function Details({ part, content }: PartProps) {
  const title = firstText(part, "title", "summary", "label");
  return (
    <details
      className="my-3 rounded-md border border-border-subtle bg-bg-1 px-3 py-2"
      open={part.props.get("open") === true || undefined}
    >
      <summary className="cursor-pointer text-[14px] font-medium text-text max-sm:min-h-[44px] max-sm:content-center">
        {title || "Details"}
      </summary>
      <div className={cn("mt-2", FLUSH)}>{content(part.inner)}</div>
    </details>
  );
}

export function Stat({ part, written }: PartProps) {
  const tone = toneOf(part);
  const value = firstText(part, "value") || part.inner.trim();
  if (value === "") return written;
  const label = firstText(part, "label", "title");
  return (
    <div className="my-3 rounded-md border border-border-subtle bg-bg-1 px-3 py-2">
      {label ? (
        <p className="text-[12px] text-text-secondary">{label}</p>
      ) : null}
      <p className={cn("text-[22px] font-semibold tabular-nums", INK[tone])}>
        <ToneWord tone={tone} />
        {value}
      </p>
    </div>
  );
}

export function Progress({ part, written }: PartProps) {
  const value = numberOf(part.props.get("value"));
  const max = numberOf(part.props.get("max")) ?? 100;
  if (value === null || max <= 0) return written;
  const share = Math.min(100, Math.max(0, (value / max) * 100));
  const label = firstText(part, "label", "title");
  return (
    <div className="my-3">
      <div className="mb-1 flex justify-between gap-3 text-[13px] text-text-secondary">
        <span>{label}</span>
        <span className="tabular-nums">{`${Math.round(share)}%`}</span>
      </div>
      <div
        role="progressbar"
        aria-label={label || "Progress"}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={Math.round(share)}
        className="h-2 overflow-hidden rounded-full bg-bg-2"
      >
        <div
          className="h-full rounded-full bg-accent"
          style={{ width: `${share}%` }}
        />
      </div>
    </div>
  );
}

// The text of `source` around its parts: before the first, then after each. It
// stays where it stands.
function around(source: string, parts: Part[]): string[] {
  return [...parts, undefined].map((next, i) => {
    const text = source.slice(parts[i - 1]?.end ?? 0, next?.start);
    return text.trim() === "" ? "" : text;
  });
}

/** One step, or what stands between two of them. */
export type StepItem =
  { title: string; body: ReactNode } | { between: ReactNode };

/** A numbered list of steps; what stands between two splits it in two. */
export function StepList({ items }: { items: StepItem[] }) {
  type Step = Extract<StepItem, { title: string }>;
  const runs: ({ first: number; steps: Step[] } | { between: ReactNode })[] =
    [];
  let count = 0;
  for (const item of items) {
    if ("between" in item) {
      runs.push(item);
      continue;
    }
    const last = runs.at(-1);
    if (last && "steps" in last) last.steps.push(item);
    else runs.push({ first: count, steps: [item] });
    count += 1;
  }
  return (
    <div className="my-3 space-y-3">
      {runs
        .map((run, i) => ({ run, key: `run-${i}` }))
        .map(({ run, key }) =>
          "between" in run ? (
            <div key={key} className={FLUSH}>
              {run.between}
            </div>
          ) : (
            <ol key={key} start={run.first + 1} className="space-y-3">
              {run.steps
                .map((step, i) => ({ step, number: run.first + i + 1 }))
                .map(({ step, number }) => (
                  <li key={number} className="flex gap-3">
                    <span
                      aria-hidden="true"
                      className="flex size-6 shrink-0 items-center justify-center rounded-full bg-bg-2 text-[12px] font-medium tabular-nums text-text-secondary"
                    >
                      {number}
                    </span>
                    <div className="min-w-0 flex-1">
                      {step.title ? (
                        <p className="text-[14px] font-medium text-text">
                          {step.title}
                        </p>
                      ) : null}
                      <div className={FLUSH}>{step.body}</div>
                    </div>
                  </li>
                ))}
            </ol>
          ),
        )}
    </div>
  );
}

export function Steps({ part, content }: PartProps) {
  const steps = childParts(part.inner, "Step");
  if (steps.length === 0) return <>{content(part.inner)}</>;
  const [head, ...after] = around(part.inner, steps);
  const between = (text: string | undefined): StepItem[] =>
    text ? [{ between: content(text) }] : [];
  return (
    <StepList
      items={[
        ...between(head),
        ...steps.flatMap((step, i) => [
          {
            title: firstText(step, "title", "label"),
            body: content(step.inner),
          },
          ...between(after[i]),
        ]),
      ]}
    />
  );
}

export interface TabItem {
  title: string;
  body: ReactNode;
  /** What is read with this tab, below it. */
  after?: ReactNode;
}

/** Tabs, and what is always shown before and after them. */
export function TabGroup({
  head,
  tabs,
  tail,
}: {
  head?: ReactNode;
  tabs: TabItem[];
  tail?: ReactNode;
}) {
  const [shown, setShown] = useState("0");
  const keyed = tabs.map((tab, i) => ({ tab, i, key: `tab-${i}` }));
  return (
    <div className="my-3 space-y-2">
      {head ? <div className={FLUSH}>{head}</div> : null}
      <Tabs value={shown} onValueChange={setShown}>
        <TabsList className="overflow-x-auto">
          {keyed.map(({ tab, i, key }) => (
            <Tab key={key} value={String(i)}>
              {tab.title || `Tab ${i + 1}`}
            </Tab>
          ))}
        </TabsList>
        {keyed.map(({ tab, i, key }) => (
          <TabPanel key={key} value={String(i)}>
            <div className={FLUSH}>{tab.body}</div>
            {tab.after ? (
              <div className={cn("mt-2", FLUSH)}>{tab.after}</div>
            ) : null}
          </TabPanel>
        ))}
      </Tabs>
      {tail ? <div className={FLUSH}>{tail}</div> : null}
    </div>
  );
}

export function TabSet({ part, content }: PartProps) {
  const tabs = childParts(part.inner, "Tab");
  if (tabs.length === 0) return <>{content(part.inner)}</>;
  // Text before the first tab and after the last is always shown; text between
  // two is read with the one it follows.
  const [head, ...after] = around(part.inner, tabs);
  const tail = after.pop();
  return (
    <TabGroup
      head={head ? content(head) : null}
      tabs={tabs.map((tab, i) => ({
        title: firstText(tab, "title", "label", "name"),
        body: content(tab.inner),
        after: after[i] ? content(after[i]) : null,
      }))}
      tail={tail ? content(tail) : null}
    />
  );
}
