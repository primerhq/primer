// Block-memoized, zero-XSS Markdown renderer. No dangerouslySetInnerHTML and
// no innerHTML wiping: every node is a React element, so a completed block's
// DOM is never touched and the user's text selection survives streaming.
//
// The source is split into top-level blocks; each block is wrapped in
// React.memo keyed by its index, with its content passed as primitive props.
// While a turn streams, only the LAST (still-growing) block's props change, so
// completed earlier blocks do not re-render. A list item or a quote is split
// and rendered the same way, down to MAX_DEPTH.
//
// The inline parser respects word boundaries around `_` (my_var_name is never
// mangled into italics), allows only http:/https:/mailto: hrefs (javascript:
// URLs are neutralized), and fenced code blocks get a lightweight keyword /
// string / comment / number tokenizer (no heavy syntax-highlight bundle).

import {
  createContext,
  memo,
  useContext,
  useState,
  type ReactNode,
} from "react";
import { Check, Copy } from "lucide-react";
import { cn } from "@/lib/cn";
import { urlAt, WebLink } from "./links";

// ---- block splitting --------------------------------------------------------

type BlockType =
  | "fenced-code"
  | "heading"
  | "blockquote"
  | "list"
  | "table"
  | "hr"
  | "paragraph";

interface Block {
  type: BlockType;
  text: string;
  lang?: string;
}

const HR_RE = /^\s{0,3}([-*_])(\s*\1){2,}\s*$/;
const FENCE_RE = /^\s{0,3}(`{3,}|~{3,})\s*([\w+-]*)\s*$/;
const HEADING_RE = /^\s{0,3}(#{1,6})\s+(.*)$/;
const QUOTE_RE = /^\s{0,3}>/;
// Captures the number of a numbered item; a bullet has none.
const LIST_RE = /^\s{0,3}(?:[-*+]|(\d+)[.)])\s+/;
// A line's indentation and the markers of the lists that start on it.
const LEAD_RE = /^\s*(?:(?:[-*+]|\d+[.)])\s+)*/;
const TABLE_RE = /^\s*\|?/;

// The pattern that closes the fence a line opens, or null if it opens none.
function fenceCloser(line: string): RegExp | null {
  const marker = FENCE_RE.exec(line)?.[1];
  if (marker == null) return null;
  return new RegExp(`^\\s{0,3}\\${marker[0]}{${marker.length},}\\s*$`);
}

const columns = (space: string): number => space.replace(/\t/g, "    ").length;
const indentOf = (line: string): number =>
  columns(line.slice(0, line.length - line.trimStart().length));

// Removes up to `width` columns of indentation, a tab counting as four.
function dedent(line: string, width: number): string {
  let cut = 0;
  for (let col = 0; col < width && /[ \t]/.test(line[cut] ?? ""); cut += 1) {
    col += columns(line[cut] ?? "");
  }
  return line.slice(cut);
}

// Reads the list that starts at lines[from]: each item's lines without marker
// and indentation, and the first line after the list.
function readList(
  lines: string[],
  from: number,
): { items: string[][]; end: number } {
  const first = lines[from] ?? "";
  const base = indentOf(first);
  const ordered = LIST_RE.exec(first)?.[1] != null;
  const nested = (line: string): boolean => indentOf(line) >= base + 2;
  // The marker of another item of this list, if the line starts one.
  const markerOf = (line: string): string | null => {
    const item = LIST_RE.exec(line);
    if (item == null || nested(line) || HR_RE.test(line)) return null;
    return (item[1] != null) === ordered ? item[0] : null;
  };

  const items: string[][] = [];
  let width = 0;
  let closer: RegExp | null = null;
  let fenceAt = 0;
  let i = from;
  for (; i < lines.length; i += 1) {
    const line = lines[i] ?? "";
    // Inside a fence every line is code, whatever it looks like.
    const marker = closer == null ? markerOf(line) : null;
    if (marker != null) {
      width = columns(marker);
      items.push([]);
    } else if (closer == null && line.trim() === "") {
      // A blank line stays in the list only if the list goes on below it.
      let j = i + 1;
      while (j < lines.length && lines[j]?.trim() === "") j += 1;
      const next = lines[j];
      if (next == null || !(nested(next) || markerOf(next) != null)) break;
      items.at(-1)?.push("");
      i = j - 1;
      continue;
    } else if (closer == null) {
      if (!nested(line)) break;
      // Indented less than the marker is wide: what is below keeps its depth.
      width = Math.min(width, indentOf(line));
    }
    const content =
      marker != null ? line.slice(marker.length) : dedent(line, width);
    items.at(-1)?.push(content);
    if (closer == null) {
      // The fence may belong to a list inside this item.
      const lead = LEAD_RE.exec(content)?.[0] ?? "";
      closer = fenceCloser(content.slice(lead.length));
      fenceAt = columns(lead);
    } else if (closer.test(dedent(content, fenceAt))) closer = null;
  }
  return { items, end: i };
}

// Split the source into top-level blocks. A line-based scan groups consecutive
// lines of the same construct; fenced code consumes until its closing fence.
export function splitBlocks(source: string): Block[] {
  const lines = source.split("\n");
  const blocks: Block[] = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    if (line == null) {
      i += 1;
      continue;
    }

    // Blank line: skip (block separator).
    if (line.trim() === "") {
      i += 1;
      continue;
    }

    // Fenced code block.
    const closeRe = fenceCloser(line);
    if (closeRe != null) {
      const lang = FENCE_RE.exec(line)?.[2] || undefined;
      const body: string[] = [];
      i += 1;
      while (i < lines.length) {
        // Code indented along with its fence starts at the fence's column.
        const cur = dedent(lines[i] ?? "", indentOf(line));
        i += 1;
        if (closeRe.test(cur)) break;
        body.push(cur);
      }
      blocks.push({ type: "fenced-code", text: body.join("\n"), lang });
      continue;
    }

    // Horizontal rule.
    if (HR_RE.test(line)) {
      blocks.push({ type: "hr", text: line });
      i += 1;
      continue;
    }

    // Heading.
    const heading = HEADING_RE.exec(line);
    if (heading != null) {
      blocks.push({ type: "heading", text: (heading[2] as string).trim() });
      i += 1;
      continue;
    }

    // Blockquote: consume consecutive quote lines.
    if (QUOTE_RE.test(line)) {
      const body: string[] = [];
      while (i < lines.length) {
        const cur = lines[i];
        if (cur == null || !QUOTE_RE.test(cur)) break;
        body.push(cur.replace(/^\s{0,3}>\s?/, ""));
        i += 1;
      }
      blocks.push({ type: "blockquote", text: body.join("\n") });
      continue;
    }

    // List: the items, their indented lines and the blank lines between them.
    if (LIST_RE.test(line)) {
      const { end } = readList(lines, i);
      blocks.push({ type: "list", text: lines.slice(i, end).join("\n") });
      i = end;
      continue;
    }

    // Table: a pipe row followed by a delimiter row (only dashes/colons/pipes).
    if (TABLE_RE.test(line) && line.includes("|")) {
      const next = lines[i + 1];
      if (next != null && /^[\s:|-]+$/.test(next) && next.includes("-")) {
        const body: string[] = [line, next];
        i += 2;
        while (i < lines.length) {
          const cur = lines[i];
          if (cur == null || !cur.includes("|")) break;
          body.push(cur);
          i += 1;
        }
        blocks.push({ type: "table", text: body.join("\n") });
        continue;
      }
    }

    // Paragraph: consume consecutive plain lines.
    const body: string[] = [line];
    i += 1;
    while (i < lines.length) {
      const cur = lines[i];
      if (
        cur == null ||
        cur.trim() === "" ||
        FENCE_RE.test(cur) ||
        HR_RE.test(cur) ||
        HEADING_RE.test(cur) ||
        QUOTE_RE.test(cur) ||
        LIST_RE.test(cur)
      ) {
        break;
      }
      body.push(cur);
      i += 1;
    }
    blocks.push({ type: "paragraph", text: body.join("\n") });
  }

  return blocks;
}

// ---- inline parsing ---------------------------------------------------------

const SAFE_URL_RE = /^(https?:|mailto:)/i;
// A link to another document: no scheme, not a "//host" address, and no
// spaces, so prose such as a[i](b, c) stays as written.
const DOCUMENT_URL_RE = /^(?![a-z][a-z0-9+.-]*:|\/\/)\S+$/i;
// An artifact or a stored file on this server.
const OWN_PAGE_RE = /^\/(a|files)\//;
const WORD_CHAR_RE = /[A-Za-z0-9_]/;

// Opens a document by its path from the collection's root. Null where there is
// no collection to open it in, such as a chat answer or a file.
export const DocumentLinkContext = createContext<
  ((path: string) => void) | null
>(null);

function DocumentLink({
  url,
  children,
}: {
  url: string;
  children: ReactNode;
}): ReactNode {
  const open = useContext(DocumentLinkContext);
  const path = url.split("#")[0] ?? "";
  if (open == null || path === "") return children;
  return (
    <button
      type="button"
      onClick={() => open(path)}
      className="cursor-pointer text-left text-accent underline"
    >
      {children}
    </button>
  );
}

// Render inline markdown into React nodes. Handles `code`, **bold**, *italic*,
// _italic_ (word-boundary only), ~~strike~~, [links](safe-url) and
// [links](document/path), and web addresses written out. No HTML is ever
// injected; a javascript: URL degrades to plain text. A link's own label is
// read with bareLinks off: a link cannot hold another.
export function renderInline(text: string, bareLinks = true): ReactNode[] {
  const nodes: ReactNode[] = [];
  let literal = "";
  let key = 0;

  const flush = (): void => {
    if (literal !== "") {
      nodes.push(literal);
      literal = "";
    }
  };

  let i = 0;
  const n = text.length;
  while (i < n) {
    const ch = text[i];

    // Inline code: `...`
    if (ch === "`") {
      const end = text.indexOf("`", i + 1);
      if (end > i + 1) {
        flush();
        nodes.push(
          <code
            key={key++}
            className="rounded bg-bg-2 px-1 py-0.5 font-mono text-[13px]"
          >
            {text.slice(i + 1, end)}
          </code>,
        );
        i = end + 1;
        continue;
      }
    }

    // Bold: **...**
    if (ch === "*" && text[i + 1] === "*") {
      const end = text.indexOf("**", i + 2);
      if (end > i + 2) {
        flush();
        nodes.push(
          <strong key={key++}>
            {renderInline(text.slice(i + 2, end), bareLinks)}
          </strong>,
        );
        i = end + 2;
        continue;
      }
    }

    // Strikethrough: ~~...~~
    if (ch === "~" && text[i + 1] === "~") {
      const end = text.indexOf("~~", i + 2);
      if (end > i + 2) {
        flush();
        nodes.push(
          <del key={key++}>
            {renderInline(text.slice(i + 2, end), bareLinks)}
          </del>,
        );
        i = end + 2;
        continue;
      }
    }

    // Italic: *...*
    if (ch === "*") {
      const end = text.indexOf("*", i + 1);
      if (end > i + 1 && text[end + 1] !== "*") {
        flush();
        nodes.push(
          <em key={key++}>
            {renderInline(text.slice(i + 1, end), bareLinks)}
          </em>,
        );
        i = end + 1;
        continue;
      }
    }

    // Italic: _..._ but ONLY at word boundaries, so my_var_name stays literal.
    if (ch === "_") {
      const prev = i > 0 ? text[i - 1] : undefined;
      const boundaryBefore = prev == null || !WORD_CHAR_RE.test(prev);
      if (boundaryBefore) {
        // Find a closing _ whose following char is not a word char.
        let j = i + 1;
        let closed = -1;
        while (j < n) {
          if (text[j] === "_") {
            const after = j + 1 < n ? text[j + 1] : undefined;
            if (after == null || !WORD_CHAR_RE.test(after)) {
              closed = j;
              break;
            }
          }
          j += 1;
        }
        if (closed > i + 1) {
          flush();
          nodes.push(
            <em key={key++}>
              {renderInline(text.slice(i + 1, closed), bareLinks)}
            </em>,
          );
          i = closed + 1;
          continue;
        }
      }
    }

    // Link: [text](url) - a web or mail address, or another document.
    if (ch === "[") {
      const closeBracket = text.indexOf("]", i + 1);
      if (closeBracket > i && text[closeBracket + 1] === "(") {
        const closeParen = text.indexOf(")", closeBracket + 2);
        if (closeParen > closeBracket + 2) {
          const label = text.slice(i + 1, closeBracket);
          const url = text.slice(closeBracket + 2, closeParen).trim();
          if (SAFE_URL_RE.test(url) || OWN_PAGE_RE.test(url)) {
            flush();
            nodes.push(
              <WebLink key={key++} url={url}>
                {renderInline(label, false)}
              </WebLink>,
            );
            i = closeParen + 1;
            continue;
          }
          // Not after "!": an image is not a link to a document.
          if (text[i - 1] !== "!" && DOCUMENT_URL_RE.test(url)) {
            flush();
            nodes.push(
              <DocumentLink key={key++} url={url}>
                {renderInline(label, false)}
              </DocumentLink>,
            );
            i = closeParen + 1;
            continue;
          }
          // Anything else (javascript:, data:, ...): keep the source as text.
        }
      }
    }

    // A web address written out.
    if (bareLinks && (ch === "h" || ch === "H")) {
      const url = urlAt(text, i);
      if (url != null) {
        flush();
        nodes.push(<WebLink key={key++} url={url} />);
        i += url.length;
        continue;
      }
    }

    literal += ch;
    i += 1;
  }

  flush();
  return nodes;
}

// ---- lightweight code tokenizer ---------------------------------------------

const KEYWORDS = new Set([
  "abstract",
  "and",
  "as",
  "async",
  "await",
  "break",
  "case",
  "catch",
  "class",
  "const",
  "continue",
  "def",
  "del",
  "do",
  "else",
  "elseif",
  "end",
  "enum",
  "except",
  "export",
  "extends",
  "false",
  "finally",
  "for",
  "from",
  "function",
  "if",
  "import",
  "in",
  "is",
  "let",
  "loop",
  "match",
  "mod",
  "module",
  "new",
  "not",
  "or",
  "pass",
  "print",
  "raise",
  "return",
  "select",
  "self",
  "then",
  "true",
  "try",
  "var",
  "while",
  "with",
  "yield",
]);

type TokenKind = "plain" | "string" | "comment" | "number" | "keyword";

const TOKEN_RE =
  /('(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*"|`(?:[^`\\]|\\.)*`)|(\/\/[^\n]*|#[^\n]*)|(\/\*[\s\S]*?\*\/)|(\b\d+(?:\.\d+)?\b)|([A-Za-z_]\w*)/g;

const TOKEN_CLASS: Record<TokenKind, string> = {
  plain: "",
  string: "text-success",
  comment: "text-text-muted italic",
  number: "text-info",
  keyword: "text-accent",
};

function tokenizeCode(code: string): ReactNode[] {
  const nodes: ReactNode[] = [];
  let last = 0;
  let key = 0;
  TOKEN_RE.lastIndex = 0;
  for (;;) {
    const m = TOKEN_RE.exec(code);
    if (m == null) break;
    if (m.index > last) nodes.push(code.slice(last, m.index));
    const [full, str, lineComment, blockComment, num, ident] = m;
    let kind: TokenKind = "plain";
    if (str != null) kind = "string";
    else if (lineComment != null || blockComment != null) kind = "comment";
    else if (num != null) kind = "number";
    else if (ident != null && KEYWORDS.has(ident)) kind = "keyword";
    const cls = TOKEN_CLASS[kind];
    nodes.push(
      <span key={key++} className={cls || undefined}>
        {full}
      </span>,
    );
    last = m.index + full.length;
  }
  if (last < code.length) nodes.push(code.slice(last));
  return nodes;
}

// ---- the code block component (copy button + language label) ----------------

function CodeBlock({ code, lang }: { code: string; lang?: string }): ReactNode {
  const [copied, setCopied] = useState(false);

  const copy = (): void => {
    void navigator.clipboard?.writeText(code).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    });
  };

  return (
    <div className="my-3 overflow-hidden rounded-md border border-border-subtle bg-bg-1">
      <div className="flex items-center justify-between border-b border-border-subtle px-3 py-1.5">
        <span className="font-mono text-xs text-text-muted">
          {lang ?? "code"}
        </span>
        <button
          type="button"
          aria-label="Copy code"
          onClick={copy}
          className="rounded p-1 text-text-muted hover:bg-bg-hover hover:text-text"
        >
          {copied ? (
            <Check aria-hidden="true" size={14} />
          ) : (
            <Copy aria-hidden="true" size={14} />
          )}
        </button>
      </div>
      <pre className="overflow-x-auto p-3 font-mono text-xs leading-relaxed">
        <code>{tokenizeCode(code)}</code>
      </pre>
    </div>
  );
}

// ---- the memoized block -----------------------------------------------------

// Answers and documents are untrusted: nesting past this stays plain text.
const MAX_DEPTH = 10;
// A list item or a quote adds no margin of its own around what it holds.
const FLUSH = "[&>:first-child]:mt-0 [&>:last-child]:mb-0";

// React.memo: when streaming appends to the last block, earlier blocks keep
// identical primitive props and do NOT re-render (their DOM and text selection
// are preserved).
export const MarkdownBlock = memo(function MarkdownBlock({
  type,
  text,
  lang,
  depth = 0,
}: {
  type: BlockType;
  text: string;
  lang?: string;
  depth?: number;
}) {
  switch (type) {
    case "fenced-code":
      return <CodeBlock code={text} lang={lang} />;
    case "heading":
      return (
        <p className="my-2 text-[15px] font-semibold text-text">
          {renderInline(text)}
        </p>
      );
    case "blockquote":
      return (
        <blockquote
          className={cn(
            "my-2 border-l-2 border-border-control pl-3 text-text-secondary",
            FLUSH,
          )}
        >
          <Blocks source={text} depth={depth + 1} />
        </blockquote>
      );
    case "list": {
      const lines = text.split("\n");
      const start = LIST_RE.exec(lines[0] ?? "")?.[1];
      const items = readList(lines, 0)
        .items.map((item, i) => ({ source: item.join("\n"), key: `li-${i}` }))
        .map(({ source, key }) => (
          <li key={key} className={FLUSH}>
            <Blocks source={source} depth={depth + 1} />
          </li>
        ));
      return start == null ? (
        <ul className="my-2 list-disc space-y-1 pl-5">{items}</ul>
      ) : (
        <ol start={Number(start)} className="my-2 list-decimal space-y-1 pl-6">
          {items}
        </ol>
      );
    }
    case "table":
      return <TableBlock text={text} />;
    case "hr":
      return <hr className="my-3 border-border-subtle" />;
    default:
      return <p className="my-2">{renderInline(text)}</p>;
  }
});

function TableBlock({ text }: { text: string }): ReactNode {
  const rows = text.split("\n").filter((r) => r.trim() !== "");
  const parseRow = (row: string): string[] =>
    row
      .replace(/^\s*\|/, "")
      .replace(/\|\s*$/, "")
      .split("|")
      .map((c) => c.trim());
  const header = rows.length > 0 ? parseRow(rows[0] as string) : [];
  const bodyRows = rows.slice(2);
  return (
    <div className="my-3 overflow-x-auto">
      <table className="border-collapse text-[14px]">
        <thead>
          <tr>
            {header
              .map((cell, i) => ({ cell, key: `h-${i}` }))
              .map(({ cell, key }) => (
                <th
                  key={key}
                  className="border-b border-border-control px-3 py-1.5 text-left font-medium"
                >
                  {renderInline(cell)}
                </th>
              ))}
          </tr>
        </thead>
        <tbody>
          {bodyRows.map((row, rIdx) => {
            const cells = parseRow(row);
            return (
              // biome-ignore lint/suspicious/noArrayIndexKey: rows of one stable table
              <tr key={rIdx}>
                {cells
                  .map((cell, cIdx) => ({ cell, key: `c-${cIdx}` }))
                  .map(({ cell, key }) => (
                    <td
                      key={key}
                      className="border-b border-border-subtle px-3 py-1.5"
                    >
                      {renderInline(cell)}
                    </td>
                  ))}
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

// ---- the public renderer ----------------------------------------------------

// The blocks of a source: a whole text, or what a list item or a quote holds.
function Blocks({
  source,
  depth,
}: {
  source: string;
  depth: number;
}): ReactNode {
  if (depth >= MAX_DEPTH) return renderInline(source);
  return splitBlocks(source)
    .map((block, i) => ({ block, key: `blk-${i}` }))
    .map(({ block, key }) => (
      <MarkdownBlock
        key={key}
        type={block.type}
        text={block.text}
        lang={block.lang}
        depth={depth}
      />
    ));
}

export function MarkdownRenderer({
  source,
  className,
}: {
  source: string;
  className?: string;
}) {
  return (
    <div className={cn("prose-measure", className)}>
      <Blocks source={source} depth={0} />
    </div>
  );
}
