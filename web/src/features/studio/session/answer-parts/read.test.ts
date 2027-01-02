import { describe, expect, it } from "vitest";
import { childParts, readPart } from "./read";

const propsOf = (source: string): Record<string, unknown> => {
  const part = readPart(source, 0);
  if (part === null || part === "unfinished") throw new Error(String(part));
  return Object.fromEntries(part.props);
};

describe("readPart", () => {
  it.each<[string, string, Record<string, unknown>]>([
    [
      "text",
      "<Card title=\"A > B\" note='x' />",
      { title: "A > B", note: "x" },
    ],
    [
      "numbers, or their text where they would print otherwise",
      "<Stat value={-150} max={1.50} />",
      { value: -150, max: "1.50" },
    ],
    ["a name alone", "<Details open />", { open: true }],
    ["words", "<Card a={false} b={null} />", { a: false, b: null }],
    [
      "lists and objects, keys with and without quotes",
      `<Chart data={[{"day": "Mon", runs: 1,}, {day: 'T\\'e',},]} />`,
      { data: [{ day: "Mon", runs: 1 }, { day: "T'e" }] },
    ],
    ["a template without values", "<Card title={`a\nb`} />", { title: "a\nb" }],
    [
      "code as it was written",
      // biome-ignore lint/suspicious/noTemplateCurlyInString: an answer's text
      '<Card a={run()} b={() => { go("}") }} c={`${x}`} />',
      // biome-ignore lint/suspicious/noTemplateCurlyInString: the same text
      { a: "{run()}", b: '{() => { go("}") }}', c: "{`${x}`}" },
    ],
    [
      "properties on their own lines",
      '<Stat\n  label="Passed"\n  value="4"\n/>',
      { label: "Passed", value: "4" },
    ],
    ["a connect tag", '<Connect toolset="kb" />', { toolset: "kb" }],
  ])("reads %s", (_name, source, expected) => {
    expect(propsOf(source)).toEqual(expected);
  });

  it("keeps __proto__ a plain name", () => {
    const { data } = propsOf('<Table data={{"__proto__": {"a": 1}}} />');
    expect(Object.keys(data as object)).toEqual(["__proto__"]);
    expect((data as { a?: number }).a).toBeUndefined();
  });

  it.each<[string, string, string, boolean]>([
    ["its text", "<Card>a</Card> b", "a", true],
    [
      "one of the same name inside",
      "<Card><Card>a</Card>b</Card>",
      "<Card>a</Card>b",
      true,
    ],
    [
      "one that closes itself inside",
      "<Card><Card/>b</Card>",
      "<Card/>b",
      true,
    ],
    [
      "a closing tag in a code span",
      "<Card>`</Card>` b</Card>",
      "`</Card>` b",
      true,
    ],
    [
      "a closing tag in a fence",
      "<Card>\n```\n</Card>\n```\nb</Card>",
      "\n```\n</Card>\n```\nb",
      true,
    ],
    ["no closing tag", "<Card>a\nb", "a\nb", false],
  ])("finds the end of a part with %s", (_name, source, inner, closed) => {
    expect(readPart(source, 0)).toMatchObject({ inner, closed });
  });

  it.each([
    ["an unknown name", "<Widget />", null],
    ["HTML", "<div>", null],
    ["a longer name", "<Cards />", null],
    ["a property without a value", "<Card title= >", null],
    ["a tag in the middle", "<Card title", "unfinished"],
    ["a value in the middle", '<Chart data={[{"a": 1', "unfinished"],
    ["a name alone", "<Card", "unfinished"],
  ])("answers for %s", (_name, source, expected) => {
    expect(readPart(source, 0)).toBe(expected);
  });

  it("gives up on lists nested without end", () => {
    const deep = `<Table data={${"[".repeat(5000)}${"]".repeat(5000)}} />`;
    expect(propsOf(deep).data).toBe(deep.slice(12, -3));
  });
});

it("childParts takes the direct ones of a name, and none from code", () => {
  const source =
    '<Tab title="a"><Tab title="in a" /></Tab>\n`<Tab title="code" />`\n<Card><Tab title="in a card" /></Card><Tab title="b" />';
  expect(
    childParts(source, "Tab").map((tab) => tab.props.get("title")),
  ).toEqual(["a", "b"]);
});
