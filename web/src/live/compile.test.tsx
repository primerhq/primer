import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import * as React from "react";
import { describe, expect, it } from "vitest";
import { compile } from "./compile";
import { SCOPE } from "./scope";

const built = (source: string) => compile(source, SCOPE, { react: React });

function drawn(source: string) {
  const Block = built(source);
  return render(<Block />);
}

describe("the source of a live block", () => {
  it.each([
    ["one element", "<b>one</b>;", "one"],
    ["a fragment", "<><b>two</b></>", "two"],
    [
      "a function App",
      "function App() { const [n] = useState(3); return <b>{n}</b>; }",
      "3",
    ],
    ["a default export", "export default () => <b>four</b>;", "four"],
    [
      "memo from react",
      "import React, { memo } from 'react';\nexport default memo(() => <b>five</b>);",
      "five",
    ],
    [
      "types",
      "const App = () => { const [n] = useState<number>(6); return <b>{n}</b>; };",
      "6",
    ],
    [
      "its own Card",
      "const Card = () => <i>mine</i>;\nexport default () => <Card />;",
      "mine",
    ],
  ])("takes %s", (_, source, text) => {
    expect(drawn(source).container.textContent).toBe(text);
  });

  it.each([
    [
      "another import",
      "import dayjs from 'dayjs';\nexport default () => <b />;",
      'can import "react" only, not "dayjs"',
    ],
    [
      "an import nothing uses",
      "import 'left-pad';\nexport default () => <b />;",
      '"left-pad"',
    ],
    ["a syntax error", "<b>", "Unexpected token"],
    ["no component", "const x = 1;", "export default"],
  ])("refuses %s", (_, source, message) => {
    expect(() => built(source)).toThrow(message);
  });

  it("has the parts of an answer without an import", async () => {
    drawn(`<>
      <Card title="Box">body</Card>
      <Stat label="Passed" value={412} tone="good" />
      <Steps><Step title="Cut">a</Step> then <Step title="Ship">b</Step></Steps>
      <Tabs>pick<Tab title="Mac">brew</Tab><Tab title="Linux">apt</Tab></Tabs>
      <Table data={[{ name: "row", n: 2 }]} />
      <Chart type="bar" data={[]} />
      <Badge tone="bad">red</Badge> <Reply>yes</Reply>
    </>`);
    expect(screen.getByText("Box")).toBeInTheDocument();
    expect(screen.getByText("412")).toBeInTheDocument();
    expect(screen.getAllByRole("listitem")).toHaveLength(2);
    expect(screen.getByRole("cell", { name: "row" })).toBeInTheDocument();
    expect(screen.getByText("No data")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "yes" })).toBeNull();
    await userEvent.click(screen.getByRole("tab", { name: "Linux" }));
    expect(screen.getByRole("tabpanel")).toHaveTextContent("apt");
  });
});
