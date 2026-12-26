import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MarkdownRenderer, renderInline } from "./MarkdownRenderer";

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
