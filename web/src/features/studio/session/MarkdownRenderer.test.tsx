import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MarkdownRenderer, renderInline } from "./MarkdownRenderer";

// The rendered elements as one string: name(what it holds).
function shape(el: Element): string {
  const pre = Array.from(el.children).find((c) => c.tagName === "PRE");
  if (pre != null) return `code(${pre.textContent})`;
  const start = el.getAttribute("start");
  const name = el.tagName.toLowerCase() + (start == null ? "" : `@${start}`);
  const inner = Array.from(el.childNodes, (node) =>
    node instanceof Element ? shape(node) : node.textContent,
  ).join("");
  return `${name}(${inner})`;
}

describe("MarkdownRenderer blocks", () => {
  it("renders headings, lists and tables", () => {
    const source =
      "# Title\n\n- one\n- two\n\n| a | b |\n| --- | --- |\n| 1 | 2 |";
    render(<MarkdownRenderer source={source} />);
    expect(screen.getByText("Title")).toBeInTheDocument();
    expect(screen.getByText("one")).toBeInTheDocument();
    expect(screen.getByText("two")).toBeInTheDocument();
    expect(screen.getByText("1")).toBeInTheDocument();
  });

  it.each([
    ["numbers from 3", "3. one\n4. two", "ol@3(li(p(one))li(p(two)))"],
    [
      "bullets inside numbers",
      "1. one\n   - a\n2. two",
      "ol@1(li(p(one)ul(li(p(a))))li(p(two)))",
    ],
    [
      "three levels, two spaces each, under a number",
      "1. one\n  - a\n    - b",
      "ol@1(li(p(one)ul(li(p(a)ul(li(p(b)))))))",
    ],
    ["a tab-indented item", "- one\n\t- a", "ul(li(p(one)ul(li(p(a)))))"],
    [
      "numbers with blank lines as one list",
      "1. one\n\n2. two",
      "ol@1(li(p(one))li(p(two)))",
    ],
    [
      "code in an item, blank and item-like lines included",
      "- run:\n\n  ```\n  a\n\n- b\n  ```\n- done",
      "ul(li(p(run:)code(a\n\n- b))li(p(done)))",
    ],
    [
      "code that starts a nested item",
      "1. a\n   - ```\n     x\n     ```\n2. b",
      "ol@1(li(p(a)ul(li(code(x))))li(p(b)))",
    ],
    [
      "code without the indentation of its fence",
      "- run:\n\n    ```\n    a\n      b\n    ```",
      "ul(li(p(run:)code(a\n  b)))",
    ],
    [
      "a second paragraph in an item",
      "- one\n\n  two\n- three",
      "ul(li(p(one)p(two))li(p(three)))",
    ],
    [
      "bullets then numbers as two lists",
      "- a\n1. b",
      "ul(li(p(a)))ol@1(li(p(b)))",
    ],
    ["text after a list outside it", "- a\n\nb", "ul(li(p(a)))p(b)"],
    [
      "a list and bold text in a quote",
      "> - a\n> - **b**",
      "blockquote(ul(li(p(a))li(p(strong(b)))))",
    ],
    ["two paragraphs in a quote", "> a\n>\n> b", "blockquote(p(a)p(b))"],
  ])("renders %s", (_title, source, expected) => {
    const { container } = render(<MarkdownRenderer source={source} />);
    const root = container.firstElementChild as Element;
    expect(Array.from(root.children, shape).join("")).toBe(expected);
  });

  it.each([
    ["blockquote", ">"],
    ["ol", "1. "],
  ])("stops nesting %s at a fixed depth", (tag, marker) => {
    const { container } = render(
      <MarkdownRenderer source={marker.repeat(5000)} />,
    );
    expect(container.querySelectorAll(tag)).toHaveLength(10);
  });

  it("renders a fenced code block with a Copy button that copies the code", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    render(<MarkdownRenderer source={"```ts\nconst x = 1;\n```"} />);
    const copy = screen.getByLabelText("Copy code");
    expect(copy).toBeInTheDocument();
    await userEvent.click(copy);
    expect(writeText).toHaveBeenCalledWith("const x = 1;");
  });
});

describe("inline parsing", () => {
  it("does NOT turn foo_bar_baz into italics (word boundaries around _)", () => {
    const { container } = render(<p>{renderInline("foo_bar_baz")}</p>);
    expect(container.querySelector("em")).toBeNull();
    expect(container.textContent).toBe("foo_bar_baz");
  });

  it("still italicizes a standalone _word_", () => {
    const { container } = render(<p>{renderInline("say _hello_ now")}</p>);
    const em = container.querySelector("em");
    expect(em).not.toBeNull();
    expect(em?.textContent).toBe("hello");
  });

  it("links to artifacts and stored files of this server", () => {
    render(
      <MarkdownRenderer source="[Sales](/a/weekly-sales) [Report](/files/f1/r.pdf) [Notes](/notes/a)" />,
    );
    expect(screen.getByRole("link", { name: "Sales" })).toHaveAttribute(
      "href",
      "/a/weekly-sales",
    );
    expect(screen.getByRole("link", { name: "Report" })).toHaveAttribute(
      "href",
      "/files/f1/r.pdf",
    );
    expect(screen.queryByRole("link", { name: "Notes" })).toBeNull();
  });

  it("neutralizes javascript: links but keeps http/https/mailto", () => {
    const { container } = render(
      <p>
        {renderInline(
          "[bad](javascript:alert(1)) [good](https://x.dev) [mail](mailto:a@b.c)",
        )}
      </p>,
    );
    // The javascript: link degrades to plain text (no anchor for it).
    expect(container.textContent).toContain("bad");
    const links = Array.from(container.querySelectorAll("a"));
    expect(links.some((a) => a.getAttribute("href") === "https://x.dev")).toBe(
      true,
    );
    expect(links.some((a) => a.getAttribute("href") === "mailto:a@b.c")).toBe(
      true,
    );
    expect(
      links.every(
        (a) => !(a.getAttribute("href") ?? "").startsWith("javascript:"),
      ),
    ).toBe(true);
  });

  it.each([
    ["see [the tools](reference/tools#list)", "see the tools"],
    ["[above](#above)", "above"],
    ["[host](//x.dev/a)", "[host](//x.dev/a)"],
    ["a[i](b, c)", "a[i](b, c)"],
    ["![shot](img.png)", "![shot](img.png)"],
  ])("shows %s outside a collection as %s, with no link", (source, shown) => {
    const { container } = render(<p>{renderInline(source)}</p>);
    expect(container.textContent).toBe(shown);
    expect(container.querySelector("a, button")).toBeNull();
  });

  it("renders bold, inline code and strikethrough", () => {
    const { container } = render(
      <p>{renderInline("**bold** `code` ~~gone~~")}</p>,
    );
    expect(container.querySelector("strong")?.textContent).toBe("bold");
    expect(container.querySelector("code")?.textContent).toBe("code");
    expect(container.querySelector("del")?.textContent).toBe("gone");
  });
});
