// The wiki viewer: reads a document from the `system` collection and renders
// it as formatted Markdown (the shared, zero-XSS MarkdownRenderer). Mermaid
// fences render through a diagram component that dynamically imports mermaid
// ONLY when such a fence is present (securityLevel strict, theme synced to
// the app's dark/light choice, a source-code fallback on a syntax error).
// Headings (h2/h3) are extracted into a mini table of contents on wide
// views; clicking an entry scrolls to it.
import { useEffect, useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { apiGet, readRefusal } from "@/api/client";
import { Banner, Skeleton } from "@/components/ui";
import {
  DocumentLinkContext,
  MarkdownBlock,
  splitBlocks,
} from "../session/MarkdownRenderer";
import { urlForTab } from "../tabs/TabGroupsHost";

interface WikiDocResponse {
  document: { title?: string | null; path: string } | null;
  content: string;
}

// The wiki lives in the `system` collection (the boot-time build writes the
// hand-written wiki pages there behind the version stamp).
const WIKI_COLLECTION = "system";

export interface WikiViewerProps {
  wid: string;
  path: string;
}

export function WikiViewer({ wid, path }: WikiViewerProps) {
  const docQuery = useQuery({
    queryKey: ["wiki-doc", wid, WIKI_COLLECTION, path],
    queryFn: ({ signal }) =>
      apiGet<WikiDocResponse>(
        `/collections/${WIKI_COLLECTION}/documents?path=${encodeURIComponent(path)}`,
        { signal },
      ),
  });

  const content = docQuery.data?.content ?? "";
  const blocks = useMemo(() => splitBlocks(content), [content]);
  const hasMermaid = useMemo(
    () => blocks.some((b) => b.type === "fenced-code" && b.lang === "mermaid"),
    [blocks],
  );
  const toc = useMemo(() => extractToc(content), [content]);
  const bodyRef = useRef<HTMLDivElement>(null);

  // A link to another page goes to that page's address, which opens its tab.
  const navigate = useNavigate();
  const openPage = (ref: string): void => {
    navigate(
      urlForTab(
        { id: "", kind: "wiki", workspaceId: wid, ref, title: ref },
        wid,
      ),
    );
  };

  if (docQuery.isPending) {
    return (
      <div className="flex flex-col gap-3 p-6" data-testid="wiki-loading">
        <Skeleton className="h-8 w-1/3" />
        <Skeleton className="h-4 w-full" />
        <Skeleton className="h-4 w-full" />
        <Skeleton className="h-4 w-2/3" />
        <Skeleton className="h-24 w-full" />
        <Skeleton className="h-4 w-5/6" />
      </div>
    );
  }
  if (docQuery.error != null) {
    return (
      <div className="p-4">
        <Banner
          tone="danger"
          title="Could not read the wiki page"
          onRetry={() => void docQuery.refetch()}
        >
          {readRefusal(docQuery.error).message}
        </Banner>
      </div>
    );
  }

  const scrollToHeading = (text: string): void => {
    const host = bodyRef.current;
    if (host == null) return;
    for (const el of host.querySelectorAll("p, h1, h2, h3, h4")) {
      if (el.closest("li, blockquote") != null) continue;
      if (el.textContent?.trim() === text.trim()) {
        el.scrollIntoView({ behavior: "smooth", block: "start" });
        return;
      }
    }
  };

  return (
    <div className="flex h-full min-h-0">
      {/* Keyed by page, so a followed link starts at the top. */}
      <div
        key={path}
        ref={bodyRef}
        className="min-w-0 flex-1 overflow-auto p-6"
        data-testid="wiki-body"
      >
        <h1 className="mb-4 text-[20px] font-semibold text-text">
          {docQuery.data?.document?.title ?? path}
        </h1>
        <DocumentLinkContext.Provider value={openPage}>
          <div className="prose-measure">
            {blocks.map((block, i) => {
              const key = `wb-${i}`;
              if (
                block.type === "fenced-code" &&
                block.lang === "mermaid" &&
                hasMermaid
              ) {
                return <MermaidBlock key={key} code={block.text} />;
              }
              return (
                <MarkdownBlock
                  key={key}
                  type={block.type}
                  text={block.text}
                  lang={block.lang}
                />
              );
            })}
          </div>
        </DocumentLinkContext.Provider>
      </div>
      {toc.length > 0 ? (
        <nav
          aria-label="Table of contents"
          className="hidden w-[220px] shrink-0 overflow-auto border-l border-border-subtle p-4 lg:block"
          data-testid="wiki-toc"
        >
          <p className="mb-2 text-[12px] font-medium tracking-wide text-text-muted uppercase">
            On this page
          </p>
          <ul className="flex flex-col gap-1">
            {toc.map((entry) => (
              <li key={`${entry.level}-${entry.text}`}>
                <button
                  type="button"
                  onClick={() => scrollToHeading(entry.text)}
                  className={
                    entry.level === 3
                      ? "block w-full truncate pl-4 text-left text-[12px] text-text-muted hover:text-text"
                      : "block w-full truncate text-left text-[13px] text-text-secondary hover:text-text"
                  }
                >
                  {entry.text}
                </button>
              </li>
            ))}
          </ul>
        </nav>
      ) : null}
    </div>
  );
}

// ---- the TOC extraction -------------------------------------------------------

interface TocEntry {
  level: 2 | 3;
  text: string;
}

function extractToc(source: string): TocEntry[] {
  const out: TocEntry[] = [];
  let inFence = false;
  for (const line of source.split("\n")) {
    if (/^\s{0,3}(`{3,}|~{3,})/.test(line)) {
      inFence = !inFence;
      continue;
    }
    if (inFence) continue;
    const m = /^\s{0,3}(#{2,3})\s+(.+?)\s*#*\s*$/.exec(line);
    if (m != null && m[1] != null && m[2] != null) {
      out.push({ level: m[1].length === 2 ? 2 : 3, text: m[2] });
    }
  }
  return out;
}

// ---- the mermaid diagram (lazy, strict, theme-synced) -------------------------

let mermaidIdCounter = 0;

function currentThemeIsDark(): boolean {
  const attr = document.documentElement.getAttribute("data-theme");
  if (attr === "dark") return true;
  if (attr === "light") return false;
  return (
    typeof window.matchMedia === "function" &&
    window.matchMedia("(prefers-color-scheme: dark)").matches
  );
}

// A mermaid fence. Mermaid itself is imported ONLY here (a dynamic import
// inside the effect), so a wiki without diagrams never pays for it. The
// rendered SVG is parsed with DOMParser (which never executes scripts) and
// its nodes inserted - with securityLevel "strict" mermaid sanitizes the
// diagram itself (labels, URLs, no foreignObject scripts).
function MermaidBlock({ code }: { code: string }): React.ReactNode {
  const hostRef = useRef<HTMLDivElement>(null);
  const [error, setError] = useState<string | null>(null);
  const [rendered, setRendered] = useState(false);

  useEffect(() => {
    let cancelled = false;
    setError(null);
    setRendered(false);
    void (async () => {
      try {
        const mermaid = (await import("mermaid")).default;
        mermaid.initialize({
          securityLevel: "strict",
          startOnLoad: false,
          theme: currentThemeIsDark() ? "dark" : "default",
        });
        mermaidIdCounter += 1;
        const id = `mermaid-svg-${mermaidIdCounter}`;
        const result = await mermaid.render(id, code);
        if (cancelled) return;
        const host = hostRef.current;
        if (host == null) return;
        const parsed = new DOMParser().parseFromString(
          result.svg,
          "image/svg+xml",
        );
        const svgRoot = parsed.documentElement;
        if (svgRoot.tagName.toLowerCase() !== "svg") {
          throw new Error("mermaid produced no SVG");
        }
        host.replaceChildren(document.importNode(svgRoot, true));
        setRendered(true);
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : String(err));
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [code]);

  if (error != null) {
    // A syntax error falls back to the diagram's source, never a blank hole.
    return (
      <div className="my-3 overflow-hidden rounded-md border border-border-subtle bg-bg-1">
        <p className="border-b border-border-subtle px-3 py-1.5 text-[12px] text-danger">
          Diagram could not be rendered: {error}
        </p>
        <pre className="overflow-x-auto p-3 font-mono text-xs">
          <code>{code}</code>
        </pre>
      </div>
    );
  }

  return (
    <div
      ref={hostRef}
      className="my-3 flex justify-center overflow-x-auto rounded-md border border-border-subtle bg-bg-1 p-3"
      data-testid="mermaid-block"
      data-rendered={rendered ? "true" : "false"}
    >
      {!rendered ? (
        <Skeleton className="h-24 w-2/3" aria-label="Rendering diagram" />
      ) : null}
    </div>
  );
}
