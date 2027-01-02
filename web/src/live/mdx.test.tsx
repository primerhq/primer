import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { translate } from "../features/studio/viewers/mdx";
import { compile } from "./compile";
import { MODULES } from "./mdx";
import { SCOPE } from "./scope";

// The round trip a whole .mdx file takes: the console translates it, the sealed
// frame compiles the module and draws it. Nothing of the file runs here.
function drawn(source: string) {
  const Block = compile(translate(source), SCOPE, MODULES);
  return render(<Block />);
}

describe("an .mdx file", () => {
  it.each([
    [
      "an exported value in a heading, without the front matter",
      '---\ntitle: Other\n---\nexport const title = "Report";\n\n# {title}\n',
      "<h1>Report</h1>",
    ],
    ["a markdown table", "| n |\n| --- |\n| a |\n", "<td>a</td>"],
    [
      "a part without an import",
      '<Stat label="Passed" value="3" />\n',
      ">Passed</p>",
    ],
    [
      "markdown inside a part",
      '<Card title="T">\n\n- one\n\n</Card>\n',
      "<li>one</li>",
    ],
    [
      "a component of the file's own",
      'import { useState } from "react";\n\nexport function C() { const [n] = useState(7); return <b>{n}</b>; }\n\n<C />\n',
      "<b>7</b>",
    ],
    ["a live fence", "```jsx live\n<b>ran</b>\n```\n", "<b>ran</b>"],
    [
      "any other fence as code",
      "```jsx\n<b>code</b>\n```\n",
      "&lt;b&gt;code&lt;/b&gt;",
    ],
  ])("draws %s", (_, source, html) => {
    const { innerHTML } = drawn(source).container;
    expect(innerHTML).toContain(html);
    expect(innerHTML).not.toContain("Other");
  });

  it.each([
    'import { useState } from "react";\nimport "./chart.jsx";\n',
    'Text.\n\nexport { a } from "./chart.jsx";\n',
  ])("refuses an import it cannot answer, with its line", (source) => {
    const line = source.split("\n").findIndex((l) => l.includes("chart")) + 1;
    expect(() => translate(source)).toThrow(
      expect.objectContaining({
        line,
        reason: 'Code here can import "react" only, not "./chart.jsx".',
      }),
    );
  });

  it("names the line of a live fence that is broken", () => {
    expect(() => drawn("# T\n\n```jsx live\n<b>\n```\n")).toThrow(
      "The live block at line 3: ",
    );
  });

  it("keeps the front matter's lines, so an error names the right one", () => {
    expect(() => translate("---\na: 1\n---\n\n{1 +}")).toThrow(
      expect.objectContaining({ line: 5 }),
    );
  });
});
