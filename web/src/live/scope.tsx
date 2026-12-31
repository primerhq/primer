// What the source of a live block can name without an import: React's hooks,
// and the parts of an answer, drawn as in the console but fed by props and
// children instead of tags. Inside a block a reply is only its text.
import * as React from "react";
import {
  Children,
  isValidElement,
  type ReactElement,
  type ReactNode,
} from "react";
import { Badge } from "@/components/ui/Badge";
import { Chart } from "@/features/studio/session/answer-parts/Chart";
import { DataTable } from "@/features/studio/session/answer-parts/DataTable";
import type {
  PartName,
  Part,
  Value,
} from "@/features/studio/session/answer-parts/read";
import {
  Callout,
  Card,
  Columns,
  Details,
  Progress,
  Stat,
  type StepItem,
  StepList,
  TabGroup,
  ToneWord,
} from "@/features/studio/session/answer-parts/simple";
import {
  firstText,
  type PartProps,
  toneOf,
} from "@/features/studio/session/answer-parts/values";

type Props = { children?: ReactNode; [name: string]: unknown };

function partOf(name: PartName, { children, ...props }: Props): Part {
  const nodes = Children.toArray(children);
  const words = nodes.every(
    (n) => typeof n === "string" || typeof n === "number",
  );
  return {
    name,
    props: new Map(Object.entries(props) as [string, Value][]),
    inner: words ? nodes.join("") : "",
    start: 0,
    end: 0,
    closed: true,
  };
}

function drawn(name: PartName, Draw: (props: PartProps) => ReactNode) {
  // These two hold data, so what they ask to have drawn is the text of a cell.
  const tabular = name === "Table" || name === "Chart";
  return function LivePart(props: Props): ReactNode {
    return (
      <Draw
        part={partOf(name, props)}
        content={(text) => (tabular ? text : props.children)}
        written={
          tabular ? (
            <p className="my-3 text-[13px] text-text-muted">No data</p>
          ) : (
            props.children
          )
        }
      />
    );
  };
}

const Step = drawn("Step", Card);
const Tab = drawn("Tab", Card);

const isA = (node: ReactNode, type: unknown): node is ReactElement<Props> =>
  isValidElement(node) && node.type === type;

function Steps({ children }: Props): ReactNode {
  const items: StepItem[] = Children.toArray(children).map((child) =>
    isA(child, Step)
      ? {
          title: firstText(partOf("Step", child.props), "title", "label"),
          body: child.props.children,
        }
      : { between: child },
  );
  return <StepList items={items} />;
}

function Tabs({ children }: Props): ReactNode {
  const nodes = Children.toArray(children);
  const at = nodes.flatMap((node, i) => (isA(node, Tab) ? [i] : []));
  if (at.length === 0) return <>{children}</>;
  const after = (n: number): ReactNode[] =>
    nodes.slice((at[n] as number) + 1, at[n + 1] ?? nodes.length);
  const some = (list: ReactNode[]): ReactNode => (list.length ? list : null);
  return (
    <TabGroup
      head={some(nodes.slice(0, at[0]))}
      tabs={at.map((i, n) => {
        const tab = nodes[i] as ReactElement<Props>;
        return {
          title: firstText(partOf("Tab", tab.props), "title", "label", "name"),
          body: tab.props.children,
          after: n < at.length - 1 ? some(after(n)) : null,
        };
      })}
      tail={some(after(at.length - 1))}
    />
  );
}

function LiveBadge(props: Props): ReactNode {
  const part = partOf("Badge", props);
  const tone = toneOf(part);
  return (
    <Badge tone={tone}>
      <ToneWord tone={tone} />
      {props.children ?? firstText(part, "text", "label")}
    </Badge>
  );
}

function Reply(props: Props): ReactNode {
  return (
    <>{props.children ?? firstText(partOf("Reply", props), "text", "label")}</>
  );
}

export const SCOPE: Record<string, unknown> = {
  ...Object.fromEntries(
    Object.entries(React).filter(([name]) => /^use([A-Z]|$)/.test(name)),
  ),
  React,
  Fragment: React.Fragment,
  Badge: LiveBadge,
  Callout: drawn("Callout", Callout),
  Card: drawn("Card", Card),
  Chart: drawn("Chart", Chart),
  Columns: drawn("Columns", Columns),
  Details: drawn("Details", Details),
  Progress: drawn("Progress", Progress),
  Reply,
  Stat: drawn("Stat", Stat),
  Step,
  Steps,
  Tab,
  Table: drawn("Table", DataTable),
  Tabs,
};
