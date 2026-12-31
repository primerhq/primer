// A fenced block of code: its language, a copy button and a light tokenizer
// (keywords, strings, comments, numbers; no syntax-highlight bundle).
import { type ReactNode, useState } from "react";
import { Check, Copy } from "lucide-react";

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

export function CodeBlock({
  code,
  lang,
}: {
  code: string;
  lang?: string;
}): ReactNode {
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
