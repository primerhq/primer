// A table in an answer. A press on a header sorts by it, then the other way
// round, then not at all.
import { type ReactNode, useState } from "react";
import { ArrowDown, ArrowUp } from "lucide-react";
import { cn } from "@/lib/cn";
import { firstText, numberOf, rowsOf, textOf, type PartProps } from "./values";
import type { Value } from "./read";

export interface Order {
  column: number;
  down: boolean;
}

// Empty cells sink to the end whichever way the column is turned.
export function sorted(rows: Value[][], order: Order | null): Value[][] {
  if (order === null) return rows;
  const out = [...rows];
  return out.sort((a, b) => {
    const x = a[order.column];
    const y = b[order.column];
    const xa = x === null || x === undefined || x === "";
    const yb = y === null || y === undefined || y === "";
    if (xa !== yb) return xa ? 1 : -1;
    const nx = numberOf(x);
    const ny = numberOf(y);
    let compare: number;
    if (nx !== null && ny !== null) compare = nx - ny;
    else
      compare = textOf(x).localeCompare(textOf(y), undefined, {
        numeric: true,
        sensitivity: "base",
      });
    return order.down ? -compare : compare;
  });
}

export function DataTable({ part, content, written }: PartProps): ReactNode {
  const read = rowsOf(part);
  const [order, setOrder] = useState<Order | null>(null);

  if (read === null) return written;
  const { columns, rows } = read;

  // A chart's `label` is its title, and stays it when shown as a table.
  const title = firstText(
    part,
    "title",
    part.name === "Chart" ? "label" : "caption",
  );
  const shown = sorted(rows, order);

  const press = (column: number): void => {
    setOrder((prev) => {
      if (prev?.column !== column) return { column, down: false };
      return prev.down ? null : { column, down: true };
    });
  };

  // Numbers stand under each other, and their header above them.
  const isNumeric = (column: number): boolean => {
    const filled = rows
      .map((row) => row[column])
      .filter((cell) => cell !== null && cell !== "");
    return filled.length > 0 && filled.every((cell) => numberOf(cell) !== null);
  };

  return (
    <div className="my-3 overflow-x-auto">
      <table className="border-collapse text-[14px]">
        {title === "" ? null : (
          <caption className="pb-1 text-left text-[13px] text-text-secondary">
            {title}
          </caption>
        )}
        <thead>
          <tr>
            {columns
              .map((name, i) => ({ name, i, key: `h-${i}` }))
              .map(({ name, i, key }) => {
                const sort =
                  order?.column !== i
                    ? "none"
                    : order.down
                      ? "descending"
                      : "ascending";
                return (
                  <th
                    key={key}
                    scope="col"
                    aria-sort={sort}
                    className={cn(
                      "border-b border-border-control px-3 py-1.5 text-left font-medium",
                      isNumeric(i) && "text-right",
                    )}
                  >
                    <button
                      type="button"
                      onClick={() => press(i)}
                      className="inline-flex cursor-pointer items-center gap-1 text-left font-medium max-sm:min-h-[44px]"
                    >
                      <span>{name}</span>
                      {sort === "ascending" ? (
                        <ArrowUp aria-hidden="true" size={12} />
                      ) : null}
                      {sort === "descending" ? (
                        <ArrowDown aria-hidden="true" size={12} />
                      ) : null}
                    </button>
                  </th>
                );
              })}
          </tr>
        </thead>
        <tbody>
          {shown
            .map((row, r) => ({ row, key: `r-${r}` }))
            .map(({ row, key }) => (
              <tr key={key}>
                {columns
                  .map((_, c) => ({ cell: row[c], key: `c-${c}` }))
                  .map(({ cell, key }) => {
                    if (numberOf(cell) !== null) {
                      return (
                        <td
                          key={key}
                          className="border-b border-border-subtle px-3 py-1.5 align-top text-right tabular-nums"
                        >
                          {textOf(cell)}
                        </td>
                      );
                    }
                    return (
                      <td
                        key={key}
                        className="border-b border-border-subtle px-3 py-1.5 align-top"
                      >
                        <div className="[&>:first-child]:mt-0 [&>:last-child]:mb-0">
                          {content(textOf(cell))}
                        </div>
                      </td>
                    );
                  })}
              </tr>
            ))}
        </tbody>
      </table>
    </div>
  );
}
