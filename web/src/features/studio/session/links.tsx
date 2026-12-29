// Web addresses written out in text, as links.
import type { ReactNode } from "react";

// Where an address starts: the host begins with a letter, a digit or an IPv6
// bracket, so "https://..." is none.
const START_RE = /[Hh][Tt][Tt][Pp][Ss]?:\/\/(?=[\p{L}\p{N}]|\[[\dA-Fa-f:])/uy;
// Spaces, quotes, pipes, backslashes, dashes wider than a hyphen and East
// Asian punctuation end one, and so does a comma or semicolon before the next.
const END_RE =
  /[\s<>"`|\\\u2013\u2014\u2018-\u201f\u2026\u3000-\u303f\uff00-\uffef]/;
// The sentence's punctuation, or the markdown around it, not the address's.
const TRAILING = new Set(".,:;!?'*_~");
const CLOSERS: Record<string, string> = { ")": "(", "]": "[", "}": "{" };

// The web address that starts at text[at], or null if none does.
export function urlAt(text: string, at: number): string | null {
  // Part of a longer word, such as another scheme.
  if (/[A-Za-z0-9_]/.test(text[at - 1] ?? "")) return null;
  START_RE.lastIndex = at;
  const start = START_RE.exec(text)?.[0];
  if (start == null) return null;
  // A closing bracket that nothing in the address opened is the text's.
  const open: Record<string, number> = { "(": 0, "[": 0, "{": 0 };
  let end = at + start.length;
  for (; end < text.length; end += 1) {
    const char = text[end] ?? "";
    if (END_RE.test(char)) break;
    if (char === "," || char === ";") {
      START_RE.lastIndex = end + 1;
      if (START_RE.test(text)) break;
    }
    if (char in open) open[char] = (open[char] ?? 0) + 1;
    const opener = CLOSERS[char];
    if (opener == null) continue;
    if (open[opener] === 0) break;
    open[opener] = (open[opener] ?? 0) - 1;
  }
  while (TRAILING.has(text[end - 1] ?? "")) end -= 1;
  return text.slice(at, end);
}

export function WebLink({
  url,
  children,
}: {
  url: string;
  children?: ReactNode;
}): ReactNode {
  return (
    <a
      href={url}
      target="_blank"
      rel="noreferrer"
      className="break-words text-accent underline"
    >
      {children ?? url}
    </a>
  );
}

// Plain text as written, with its web addresses as links.
export function linkText(text: string): ReactNode[] {
  const nodes: ReactNode[] = [];
  let from = 0;
  for (const { index } of text.matchAll(/https?:\/\//gi)) {
    const url = index < from ? null : urlAt(text, index);
    if (url == null) continue;
    nodes.push(text.slice(from, index), <WebLink key={index} url={url} />);
    from = index + url.length;
  }
  nodes.push(text.slice(from));
  return nodes;
}
