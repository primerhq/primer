// Draws one part of an answer with the console's own components.
import type { ReactNode } from "react";
import { Chart } from "./Chart";
import { Connect } from "./Connect";
import { DataTable } from "./DataTable";
import { isBlockPart, readPart, type BlockPart } from "./read";
import {
  Callout,
  Card,
  Columns,
  Details,
  Progress,
  Stat,
  Steps,
  TabSet,
} from "./simple";
import { dataOf, firstText, type PartProps } from "./values";

const DRAWN: Record<BlockPart, (props: PartProps) => ReactNode> = {
  Callout,
  Card,
  Chart,
  Columns,
  Connect,
  Details,
  Progress,
  Stat,
  // Outside of what holds them, a step and a tab are a titled block.
  Step: Card,
  Steps,
  Tab: Card,
  Table: DataTable,
  Tabs: TabSet,
};

// Text between tags is indented along with them; markdown reads four spaces as
// more than indentation.
export function dedented(source: string): string {
  const [first = "", ...rest] = source.split("\n");
  const width = Math.min(
    ...rest
      .filter((line) => line.trim() !== "")
      .map((line) => line.length - line.trimStart().length),
  );
  return [first.trimStart(), ...rest.map((line) => line.slice(width))].join(
    "\n",
  );
}

export function PartBlock({
  source,
  content,
}: {
  source: string;
  content: (source: string) => ReactNode;
}): ReactNode {
  const written = <p className="my-2 whitespace-pre-wrap">{source}</p>;
  const part = readPart(source, 0);
  if (part === null || part === "unfinished" || !isBlockPart(part.name)) {
    return written;
  }
  const data = dataOf(part);
  const tabular = part.name === "Table" || part.name === "Chart";
  if (tabular && Array.isArray(data) && data.length === 0) {
    const title = firstText(part, "title", "label", "caption");
    return (
      <p className="my-3 text-[13px] text-text-muted">
        {title ? `${title}: No data` : "No data"}
      </p>
    );
  }
  const Drawn = DRAWN[part.name];
  return (
    <Drawn
      part={part}
      content={(inner) => content(dedented(inner))}
      written={written}
    />
  );
}
