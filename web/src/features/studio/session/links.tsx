// Web addresses written out in text, as links.
import type { ReactNode } from "react";

// Quotes, backticks, angle brackets and spaces end an address.
const URL_RE = /https?:\/\/[^\s<>"`]+/iy;
// The sentence's punctuation, or the markdown around it, not the address's.
const TRAILING = new Set(".,:;!?'*_~");
const CLOSERS: Record<string, string> = { ")": "(", "]": "[", "}": "{" };

const count = (text: string, char: string): number =>
  text.split(char).length - 1;

// The web address that starts at text[at], or null if none does.
export function urlAt(text: string, at: number): string | null {
  // Part of a longer word, such as another scheme.
  if (/[A-Za-z0-9_]/.test(text[at - 1] ?? "")) return null;
  URL_RE.lastIndex = at;
  const url = URL_RE.exec(text)?.[0];
  if (url == null) return null;
  // How many closing brackets of each kind have no opening one.
  const extra = Object.fromEntries(
    Object.entries(CLOSERS).map(([close, open]) => [
      close,
      count(url, close) - count(url, open),
    ]),
  );
  let end = url.length;
  for (; end > 0; end -= 1) {
    const last = url[end - 1] ?? "";
    if (TRAILING.has(last)) continue;
    if ((extra[last] ?? 0) <= 0) break;
    extra[last] = (extra[last] ?? 0) - 1;
  }
  const kept = url.slice(0, end);
  return /^https?:\/\/[^/?#]/i.test(kept) ? kept : null;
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
