import { describe, expect, it } from "vitest";
import { isFinished, isTodoPath, parseTodo } from "./todo-format";
import type { TodoItem } from "./todo-format";

const item = (over: Partial<TodoItem>): TodoItem => ({
  kind: "item",
  line: 1,
  state: "open",
  id: "T-1",
  detail: null,
  text: "Do it",
  high: false,
  due: null,
  from: null,
  see: [],
  ...over,
});

describe("parseTodo: items", () => {
  it.each<[string, Partial<TodoItem>]>([
    ["- [ ] T-1 Do it", {}],
    [
      "- [~] T-1 (sess-42 2026-12-23) Do it",
      { state: "in_progress", detail: "sess-42 2026-12-23" },
    ],
    [
      "- [!] T-1 (waits for T-2) Do it",
      { state: "blocked", detail: "waits for T-2" },
    ],
    [
      "- [x] T-1 (2026-12-21, run (all green)) Do it",
      { state: "done", detail: "2026-12-21, run (all green)" },
    ],
    ["- [X] T-1 Do it", { state: "done" }],
    [
      "- [-] T-1 (2026-12-21, closed) Do it",
      { state: "dropped", detail: "2026-12-21, closed" },
    ],
    ["- [ ] T-1 (not details) Do it", { text: "(not details) Do it" }],
    [
      "- [ ] T-1 Do it | high | due 2027-01-15 | from example-user | see a.md | see b.md",
      {
        high: true,
        due: "2027-01-15",
        from: "example-user",
        see: ["a.md", "b.md"],
      },
    ],
    ["- [ ] T-1 Do a | b | high", { text: "Do a | b", high: true }],
    ["- [ ] T-1 Do it | due soon", { text: "Do it | due soon" }],
    ["- [ ] T-1 Do it | due 2027-13-01", { text: "Do it | due 2027-13-01" }],
    ["- [x] B2-1 Do it", { state: "done", id: "B2-1" }],
    [
      "- [x] (2026-12-21) Do it",
      { state: "done", id: null, detail: "2026-12-21" },
    ],
    ["- [ ] Do it", { id: null }],
    ["- [ ] T-1", { id: null, text: "T-1" }],
    ["* [ ] T-1 Do it", {}],
    ["  - [ ] T-1 Do it", {}],
    ["1. [ ] Do it", { id: null }],
  ])("reads %j", (line, over) => {
    expect(parseTodo(line).rows).toEqual([item(over)]);
  });
});

describe("parseTodo: other lines", () => {
  it.each([
    "- [] T-1 No mark",
    "- [?] T-1 Unknown mark",
    "- [ ]",
    "- T-1 No box",
    "- [ x] T-1 A wide box",
    "-[ ] T-1 No space",
    "[ ] T-1 No list sign",
    "* T-1 A star, no box",
  ])("keeps %j as a stray", (line) => {
    expect(parseTodo(line).rows).toEqual([
      { kind: "stray", line: 1, text: line },
    ]);
  });

  it("leaves out the title, the rules and the next number", () => {
    const list = parseTodo(
      [
        "# Todos",
        "",
        "The shared todo list of this workspace.",
        "- Marks: `[ ]` open, `[~]` in progress, `[!]` blocked.",
        "- At the end, each after ` | `: `high`.",
        "- To add an item, replace the last line.",
        "- [abc](notes.md) is a link.",
        "",
        "- [ ] T-1 Do it",
        "<!-- next id: T-2 -->",
      ].join("\r\n"),
    );
    expect(list.title).toBe("Todos");
    expect(list.rows).toEqual([item({ line: 9 })]);
  });

  it("reads an empty file as an empty list", () => {
    expect(parseTodo("")).toEqual({ title: null, rows: [] });
  });
});

describe("the list helpers", () => {
  it("knows a .todo file and a finished state", () => {
    expect(isTodoPath("todos/sess-1.todo")).toBe(true);
    expect(isTodoPath("todos.md")).toBe(false);
    expect(isFinished("done") && isFinished("dropped")).toBe(true);
    expect(isFinished("blocked")).toBe(false);
  });
});
