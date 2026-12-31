// Bar, line and pie. Marks are placed in percent, so a chart fits any width and
// its text keeps the size of the text around it.
import { useState } from "react";
import { Button } from "@/components/ui/Button";
import {
  chartOf,
  MAX_SERIES,
  scaleOf,
  slicesOf,
  type ChartData,
  type Scale,
  type Series,
} from "./chart-data";
import { DataTable } from "./DataTable";
import { firstText, type PartProps } from "./values";

const MOST_LABELS = 8;

const colour = (number: number | null): string =>
  number === null ? "var(--text-muted)" : `var(--lane-${number})`;

// Two decimals, or six digits where that says more, so small values are not all
// 0. Grouped from 10,000 on, so a year stays a year.
const DIGITS: Intl.NumberFormatOptions = {
  maximumFractionDigits: 2,
  maximumSignificantDigits: 6,
  roundingPriority: "morePrecision",
};
const grouped = new Intl.NumberFormat("en-US", DIGITS);
const plain = new Intl.NumberFormat("en-US", { ...DIGITS, useGrouping: false });
const full = (value: number): string =>
  (Math.abs(value) < 10_000 ? plain : grouped).format(value);
const short = new Intl.NumberFormat("en-US", {
  notation: "compact",
  maximumFractionDigits: 1,
});
const tickText = (tick: number, { low, high }: Scale): string =>
  Math.max(-low, high) < 10_000 ? full(tick) : short.format(tick);

function Swatch({ number }: { number: number | null }) {
  return (
    <span
      aria-hidden="true"
      className="size-2.5 shrink-0 rounded-[3px]"
      style={{ background: colour(number) }}
    />
  );
}

// The names of the series; under the pointer, also their values at that place.
function Legend({ data, at }: { data: ChartData; at: number | null }) {
  const { labels, series } = data;
  return (
    <div className="mb-2 flex min-h-5 flex-wrap items-center gap-x-4 gap-y-1 text-[12px] text-text-secondary">
      {at === null ? null : <span>{labels[at]}</span>}
      {series
        .map((one, i) => ({ ...one, number: i + 1, key: `s-${i}` }))
        .filter(() => series.length > 1 || at !== null)
        .map(({ name, values, number, key }) => (
          <span key={key} className="inline-flex items-center gap-1.5">
            <Swatch number={number} />
            {name}
            {at === null ? null : (
              <span className="font-medium tabular-nums text-text">
                {values[at] == null ? "none" : full(values[at])}
              </span>
            )}
          </span>
        ))}
    </div>
  );
}

function Bars({ values, scale }: { values: (number | null)[]; scale: Scale }) {
  const span = scale.high - scale.low;
  return (
    <div className="flex h-full justify-center gap-[2px] px-[12%]">
      {values
        .map((value, i) => ({ value: value ?? 0, i, key: `b-${i}` }))
        .map(({ value, i, key }) => (
          <span key={key} className="relative h-full w-full max-w-6">
            <span
              className={`absolute inset-x-0 ${value < 0 ? "rounded-b" : "rounded-t"}`}
              style={{
                top: `${((scale.high - Math.max(value, 0)) / span) * 100}%`,
                height: `${(Math.abs(value) / span) * 100}%`,
                background: colour(i + 1),
              }}
            />
          </span>
        ))}
    </div>
  );
}

// Points in percent of the plot, x in the middle of its band. A gap in the
// values is a gap in the line.
function linePath({ values }: Series, scale: Scale): string {
  const span = scale.high - scale.low;
  return values
    .map((value, i) => {
      if (value === null) return "";
      const x = ((i + 0.5) / values.length) * 100;
      const y = ((scale.high - value) / span) * 100;
      return `${i === 0 || values[i - 1] === null ? "M" : "L"}${x} ${y}`;
    })
    .join("");
}

function Lines({ data, scale }: { data: ChartData; scale: Scale }) {
  return (
    <svg
      aria-hidden="true"
      viewBox="0 0 100 100"
      preserveAspectRatio="none"
      className="pointer-events-none absolute inset-0 size-full overflow-visible"
    >
      {data.series
        .map((one, i) => ({ one, i, key: `l-${i}` }))
        .map(({ one, i, key }) => (
          <path
            key={key}
            d={linePath(one, scale)}
            fill="none"
            stroke={colour(i + 1)}
            strokeWidth={2}
            strokeLinejoin="round"
            strokeLinecap="round"
            vectorEffect="non-scaling-stroke"
          />
        ))}
    </svg>
  );
}

// A point with a gap on both sides is on no line: without a dot it is not seen.
const lone = ({ values }: Series, i: number): boolean =>
  (values[i - 1] ?? null) === null && (values[i + 1] ?? null) === null;

// The values under the pointer, or the last ones, and the lone ones, as dots.
function Dots({ values, scale }: { values: (number | null)[]; scale: Scale }) {
  return values
    .map((value, i) => ({ value, i, key: `d-${i}` }))
    .map(({ value, i, key }) =>
      value === null ? null : (
        <span
          key={key}
          className="absolute left-1/2 size-2 -translate-1/2 rounded-full ring-2 ring-bg"
          style={{
            top: `${((scale.high - value) / (scale.high - scale.low)) * 100}%`,
            background: colour(i + 1),
          }}
        />
      ),
    );
}

function Plot({ data, name }: { data: ChartData; name: string }) {
  const [at, setAt] = useState<number | null>(null);
  const { labels, series } = data;
  const scale = scaleOf(data);
  const every = Math.ceil(labels.length / MOST_LABELS);
  const line = data.kind === "line";
  return (
    <div role="img" aria-label={name}>
      <Legend data={data} at={at} />
      <div className="flex">
        <div className="mr-2 flex h-44 flex-col-reverse justify-between text-right text-[11px] leading-none tabular-nums text-text-muted">
          {scale.ticks.map((tick) => (
            <span key={tick}>{tickText(tick, scale)}</span>
          ))}
        </div>
        <div className="min-w-0 flex-1">
          <div className="py-[5.5px]">
            <div
              className="relative h-[calc(11rem-11px)]"
              onPointerLeave={(event) => {
                // A finger that lifts leaves too, and the value was asked for.
                if (event.pointerType === "mouse") setAt(null);
              }}
            >
              <div className="absolute inset-0 flex flex-col justify-between">
                {scale.ticks.map((tick) => (
                  <span key={tick} className="h-px bg-border-subtle" />
                ))}
              </div>
              {line ? <Lines data={data} scale={scale} /> : null}
              <div className="absolute inset-0 flex">
                {labels
                  .map((_, i) => ({ i, key: `at-${i}` }))
                  .map(({ i, key }) => {
                    const values = series.map((one) => one.values[i] ?? null);
                    const picked = i === (at ?? labels.length - 1);
                    const dots = series.map((one, s) =>
                      picked || lone(one, i) ? (values[s] ?? null) : null,
                    );
                    return (
                      <div
                        key={key}
                        className={`relative h-full min-w-0 flex-1 ${i === at ? "bg-text/5" : ""}`}
                        onPointerEnter={() => setAt(i)}
                        onPointerDown={() => setAt(i)}
                      >
                        {line ? null : <Bars values={values} scale={scale} />}
                        {line ? <Dots values={dots} scale={scale} /> : null}
                      </div>
                    );
                  })}
              </div>
            </div>
          </div>
          <div className="relative mt-1 h-4 text-[11px] text-text-muted">
            {labels
              .map((label, i) => ({ label, i, key: `x-${i}` }))
              .filter(({ i }) => i % every === 0)
              .map(({ label, i, key }) => (
                <span
                  key={key}
                  className="absolute -translate-x-1/2 truncate px-0.5"
                  style={{
                    left: `${((i + 0.5) / labels.length) * 100}%`,
                    maxWidth: `${(every / labels.length) * 100}%`,
                  }}
                >
                  {label}
                </span>
              ))}
          </div>
        </div>
      </div>
    </div>
  );
}

function Pie({ data, name }: { data: ChartData; name: string }) {
  const slices = slicesOf(data);
  const gap = slices.length > 1 ? 0.8 : 0;
  const starts = slices.map((_, i) =>
    slices.slice(0, i).reduce((sum, { share }) => sum + share, 0),
  );
  return (
    <div className="flex flex-wrap items-center gap-x-6 gap-y-3">
      <svg
        role="img"
        aria-label={name}
        viewBox="0 0 100 100"
        className="size-36 shrink-0 -rotate-90"
      >
        {slices
          .map((slice, i) => ({ slice, i, key: `p-${i}` }))
          .map(({ slice, i, key }) => (
            <circle
              key={key}
              cx={50}
              cy={50}
              r={38}
              fill="none"
              stroke={colour(slice.colour)}
              strokeWidth={20}
              pathLength={100}
              strokeDasharray={`${Math.max(slice.share - gap, 0.2)} 100`}
              strokeDashoffset={-(starts[i] ?? 0)}
            />
          ))}
      </svg>
      <ul className="space-y-1 text-[13px] text-text-secondary">
        {slices
          .map((slice, i) => ({ slice, key: `n-${i}` }))
          .map(({ slice, key }) => (
            <li key={key} className="flex items-center gap-2">
              <Swatch number={slice.colour} />
              {slice.name}
              <span className="font-medium tabular-nums text-text">
                {full(slice.value)}
              </span>
              <span className="tabular-nums">{Math.round(slice.share)}%</span>
            </li>
          ))}
      </ul>
    </div>
  );
}

export function Chart(props: PartProps) {
  const { part, written } = props;
  const [asTable, setAsTable] = useState(false);
  const read = chartOf(part);
  if (read === null) return written;
  const pie = read.kind === "pie";
  // A share cannot be less than none: the values are shown as they are.
  if (pie && read.series[0]?.values.some((value) => (value ?? 0) < 0)) {
    return <DataTable {...props} />;
  }
  if (pie && slicesOf(read).length === 0) return written;
  const data = { ...read, series: read.series.slice(0, MAX_SERIES) };
  const title = firstText(part, "title", "label");
  const name = title || `${read.kind} chart`;
  return (
    <figure className="my-3 rounded-md border border-border-subtle p-3">
      <figcaption className="mb-1 flex items-start justify-between gap-3">
        <span className="text-[14px] font-medium text-text">
          {asTable ? "" : title}
        </span>
        <Button size="sm" variant="ghost" onClick={() => setAsTable(!asTable)}>
          {asTable ? "Show chart" : "Show table"}
        </Button>
      </figcaption>
      {asTable ? (
        <DataTable {...props} />
      ) : pie ? (
        <Pie data={data} name={name} />
      ) : (
        <Plot data={data} name={name} />
      )}
      {!asTable && read.series.length > (pie ? 1 : MAX_SERIES) ? (
        <p className="mt-2 text-[12px] text-text-muted">
          The table has more than the chart can show.
        </p>
      ) : null}
    </figure>
  );
}
