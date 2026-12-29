import { describe, expect, it } from "vitest";
import { render } from "@testing-library/react";
import { renderInline } from "./MarkdownRenderer";
import { linkText } from "./links";
import { ThoughtBlock, UserTurnRow } from "./TurnRows";

function linksOf(nodes: ReturnType<typeof linkText>) {
  const { container } = render(<p>{nodes}</p>);
  return {
    shown: container.textContent,
    links: Array.from(container.querySelectorAll("a"), (a) =>
      a.getAttribute("href"),
    ),
  };
}

const CASES: Array<[string, string[]]> = [
  ["https://x.dev/a/b.ts#L10", ["https://x.dev/a/b.ts#L10"]],
  ["see http://x.dev, then HTTPS://y.dev.", ["http://x.dev", "HTTPS://y.dev"]],
  ["(https://x.dev/a)", ["https://x.dev/a"]],
  ["https://x.dev/a_(b)", ["https://x.dev/a_(b)"]],
  ["(see https://x.dev/a_(b)).", ["https://x.dev/a_(b)"]],
  ["https://x.dev/my_var_name?q=*a*b", ["https://x.dev/my_var_name?q=*a*b"]],
  ["https://x.dev/?to=https://y.dev/a", ["https://x.dev/?to=https://y.dev/a"]],
  ['{"url":"https://x.dev/a"}', ["https://x.dev/a"]],
  ["\u201chttps://x.dev/a\u201d next", ["https://x.dev/a"]],
  [
    "https://x.dev/a\u2026 or https://x.dev/b\u2014see",
    ["https://x.dev/a", "https://x.dev/b"],
  ],
  ["\u89c1https://x.dev/a\u3002\u8c22\u8c22", ["https://x.dev/a"]],
  ["https://x.dev/caf\u00e9", ["https://x.dev/caf\u00e9"]],
  ["https://a.dev;https://b.dev", ["https://a.dev", "https://b.dev"]],
  ["http\u017f://x.dev", []],
  ["https://a.dev,https://b.dev", ["https://a.dev", "https://b.dev"]],
  ["|https://x.dev/a|ok|", ["https://x.dev/a"]],
  ['{\\"url\\":\\"https://x.dev/a\\"}', ["https://x.dev/a"]],
  ["http://[::1]:80/a?b=[1]", ["http://[::1]:80/a?b=[1]"]],
  ["https:// https://... https://{host}/a ftp://x.dev", []],
  ["xhttps://x.dev javascript:alert(1)", []],
];

describe("web addresses in text", () => {
  it.each(CASES)("links the addresses in %s", (text, links) => {
    expect(linksOf(linkText(text))).toEqual({ shown: text, links });
    expect(linksOf(renderInline(text))).toEqual({ shown: text, links });
  });

  it("keeps a markdown link in plain text as two addresses", () => {
    const text = "[https://x.dev/a](https://x.dev/b)";
    expect(linksOf(linkText(text))).toEqual({
      shown: text,
      links: ["https://x.dev/a", "https://x.dev/b"],
    });
  });

  it("opens them in a new tab without telling where from", () => {
    const { container } = render(<p>{linkText("https://x.dev")}</p>);
    const link = container.querySelector("a");
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noreferrer");
  });

  it.each([
    ["**https://x.dev/a**", "https://x.dev/a", ["https://x.dev/a"]],
    ["`https://x.dev`", "https://x.dev", []],
    ["[https://x.dev](https://y.dev)", "https://x.dev", ["https://y.dev"]],
    ["[**https://x.dev**](https://y.dev)", "https://x.dev", ["https://y.dev"]],
    ["[https://x.dev](docs/a)", "https://x.dev", []],
  ])("in markdown, reads %s", (text, shown, links) => {
    expect(linksOf(renderInline(text))).toEqual({ shown, links });
  });

  it("links them in what the user wrote and in what the agent thought", () => {
    const { container } = render(
      <>
        <UserTurnRow
          text="read https://x.dev/a"
          attachments={[]}
          createdAt=""
        />
        <ThoughtBlock text="open https://x.dev/b" streaming />
      </>,
    );
    const links = Array.from(container.querySelectorAll("a"), (a) => a.href);
    expect(links).toEqual(["https://x.dev/a", "https://x.dev/b"]);
  });
});
