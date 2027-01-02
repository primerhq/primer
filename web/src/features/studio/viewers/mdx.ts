// Turns an .mdx file into a module for the sealed frame. It only translates:
// nothing of the file runs here.
import { compileSync } from "@mdx-js/mdx";
import remarkGfm from "remark-gfm";

interface Node {
  type: string;
  lang?: string | null;
  meta?: string | null;
  value?: string;
  children?: Node[];
  position?: { start: { line: number } };
  data?: { estree?: { body: Statement[] } };
}

interface Statement {
  source?: { value: string } | null;
  loc: { start: { line: number; column: number } };
}

interface File {
  fail(reason: string, place: { line: number; column: number }): never;
}

// A `jsx live` fence runs here as it does in an answer.
function runLiveFences(node: Node): void {
  if (
    node.type === "code" &&
    node.lang === "jsx" &&
    node.meta?.trim() === "live"
  ) {
    Object.assign(node, {
      type: "mdxJsxFlowElement",
      name: "LiveFence",
      attributes: [
        { type: "mdxJsxAttribute", name: "source", value: node.value },
        {
          type: "mdxJsxAttribute",
          name: "line",
          value: String(node.position?.start.line),
        },
      ],
      children: [],
    });
  }
  node.children?.forEach(runLiveFences);
}

// The frame refuses them too, but without the line.
function refuseImports(node: Node, file: File): void {
  for (const { source, loc } of node.data?.estree?.body ?? []) {
    if (source && source.value !== "react")
      file.fail(
        `Code here can import "react" only, not "${source.value}".`,
        loc.start,
      );
  }
  for (const child of node.children ?? []) refuseImports(child, file);
}

const FRONT_MATTER = /^---[ \t]*\r?\n(?:[\s\S]*?\r?\n)?---[ \t]*(?=\r?\n|$)/;

/** Throws with a `line` and a `reason` for a file that is not MDX. */
export function translate(source: string): string {
  return String(
    compileSync(
      // Its lines stay, empty, so that an error names the right one.
      source.replace(FRONT_MATTER, (lines) => lines.replace(/[^\n]/g, "")),
      {
        providerImportSource: "primer:mdx",
        remarkPlugins: [
          remarkGfm,
          () => (tree: unknown, file: File) => {
            refuseImports(tree as Node, file);
            runLiveFences(tree as Node);
          },
        ],
      },
    ),
  );
}

export type Read = { module: string } | { problem: string };

export function read(source: string): Read {
  try {
    return { module: translate(source) };
  } catch (error) {
    const { line, reason } = error as { line?: number; reason?: string };
    const what = reason ?? String(error);
    return { problem: line == null ? what : `Line ${line}: ${what}` };
  }
}
