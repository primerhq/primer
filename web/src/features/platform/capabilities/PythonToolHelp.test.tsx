import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { PythonToolHelp } from "./PythonToolHelp";

describe("PythonToolHelp", () => {
  it("names every call the code has", () => {
    render(<PythonToolHelp />);
    const table = screen.getByRole("table");
    const text = table.textContent ?? "";
    for (const call of [
      "ctx.agents.invoke",
      "ctx.collections.search",
      "ctx.collections.read",
      "ctx.collections.write",
      "ctx.collections.list",
      "ctx.files.read",
      "ctx.files.write",
      "ctx.files.list",
      "ctx.tools.call",
    ]) {
      expect(text).toContain(call);
    }
  });
});
