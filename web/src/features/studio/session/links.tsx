// Web addresses written out in text, as links.
import type { ReactNode } from "react";

// The host starts with a letter, a digit or an IPv6 bracket: "https://..." is
// no address. Spaces, quotes, pipes, backslashes, dashes wider than a hyphen
// and East Asian punctuation end one, and so does a comma before the next.
const URL_RE =
  /https?:\/\/(?=[\p{L}\p{N}]|\[[\da-f:])(?:(?!,https?:\/\/)[^\s<>"`|\\\u2013\u2014\u2018-\u201f\u2026\u3000-\u303f\uff00-\uffef])+/iuy;
// The sentence's punctuation, or the markdown around it, not the address's.
const TRAILING = new Set(".,:;!?'*_~");
const CLOSERS: Record<string, string> = { ")": "(", "]": "[", "}": "{" };

// The web address that starts at text[at], or null if none does.
export function urlAt(text: string, at: number): string | null {
  // Part of a longer word, such as another scheme.
  if (/[A-Za-z0-9_]/.test(text[at - 1] ?? "")) return null;
  URL_RE.lastIndex = at;
  const url = URL_RE.exec(text)?.[0];
  if (url == null) return null;
  // A closing bracket that nothing in the address opened is the text's.
  const open: Record<string, number> = { "(": 0, "[": 0, "{": 0 };
  let end = 0;
  for (; end < url.length; end += 1) {
    const char = url[end] ?? "";
    const opener = CLOSERS[char];
    if (char in open) open[char] = (open[char] ?? 0) + 1;
    if (opener == null) continue;
    if (open[opener] === 0) break;
    open[opener] = (open[opener] ?? 0) - 1;
  }
  while (TRAILING.has(url[end - 1] ?? "")) end -= 1;
  return url.slice(0, end);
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
