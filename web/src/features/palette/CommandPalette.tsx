import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent,
} from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { useQuery, useQueries } from "@tanstack/react-query";
import { apiGet, apiPost } from "@/api/client";
import { queryKeys } from "@/api/query-client";
import { Dialog, Kbd } from "@/components/ui";
import { cn } from "@/lib/cn";
import { useDialogStore, usePaletteStore } from "@/lib/ui-stores";
import { usePreferences } from "@/stores/preferences";
import { useAuth } from "@/features/auth/useAuth";
import {
  artifactHref,
  artifactsKey,
} from "@/features/platform/artifacts/use-artifacts";
import { BROWSER_PARAM } from "@/features/studio/browser/use-browser";
import { showSubscriptions } from "@/features/studio/subscriptions";
import type {
  ArtifactListing,
  CatalogRow,
  PageResp,
  WorkspaceSession,
  WikiDocList,
} from "@/api/types";

interface PaletteItem {
  key: string;
  group: string;
  label: string;
  hint?: string;
  run: () => void;
}

const catalogTypes = [
  { key: "agents", path: "/agents", slug: "agents", label: "Agent" },
  { key: "graphs", path: "/graphs", slug: "graphs", label: "Graph" },
  { key: "toolsets", path: "/toolsets", slug: "toolsets", label: "Toolset" },
  {
    key: "providers",
    path: "/llm_providers",
    slug: "providers",
    label: "Provider",
  },
  {
    key: "profiles",
    path: "/model_profiles",
    slug: "profiles",
    label: "LLM Profile",
  },
  {
    key: "templates",
    path: "/workspace_templates",
    slug: "templates",
    label: "Workspace Template",
  },
  {
    key: "collections",
    path: "/collections",
    slug: "collections",
    label: "Collection",
  },
  { key: "triggers", path: "/triggers", slug: "triggers", label: "Trigger" },
  { key: "channels", path: "/channels", slug: "channels", label: "Channel" },
  {
    key: "approvals",
    path: "/tool_approval_policies",
    slug: "approvals",
    label: "Approval Policy",
  },
  { key: "secrets", path: "/secrets", slug: "secrets", label: "Secret" },
] as const;

// A session path and the session's id in it, for the browser action.
const SESSION_SID = /^\/studio\/w\/[^/]+\/s\/([^/]+)/;

// The ONE search surface: actions, sessions, files, the platform catalog
// and the wiki, each from its own cached read. No fetch-all-pages walks;
// every catalog query is one small page, warm across opens (60s stale).
export function CommandPalette() {
  const open = usePaletteStore((s) => s.open);
  const setOpen = usePaletteStore((s) => s.setOpen);
  const navigate = useNavigate();
  const { pathname } = useLocation();
  const openSid = SESSION_SID.exec(pathname)?.[1];
  const { isAdmin } = useAuth();
  const activeWorkspaceId = usePreferences((s) => s.activeWorkspaceId);

  const [query, setQuery] = useState("");
  const [debounced, setDebounced] = useState("");
  const [activeIndex, setActiveIndex] = useState(0);
  const listRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);

  // 150ms debounce: typing does not storm the network.
  useEffect(() => {
    const timer = setTimeout(() => setDebounced(query), 150);
    return () => clearTimeout(timer);
  }, [query]);

  // A fresh open starts clean and focused.
  useEffect(() => {
    if (open) {
      setQuery("");
      setDebounced("");
      setActiveIndex(0);
      requestAnimationFrame(() => inputRef.current?.focus());
    }
  }, [open]);

  const needle = debounced.trim().toLowerCase();
  const matches = useCallback(
    (text: string): boolean => !needle || text.toLowerCase().includes(needle),
    [needle],
  );

  // --- Sessions: one small page, newest first, client-filtered. ---
  const sessions = useQuery({
    queryKey: [...queryKeys.allSessions, "palette"],
    queryFn: ({ signal }) =>
      apiPost<{ items: WorkspaceSession[] }>(
        "/sessions/find",
        {
          predicate: null,
          page: { kind: "offset", offset: 0, length: 10 },
          order_by: [{ field: "created_at", direction: "desc" }],
        },
        { signal },
      ),
    staleTime: 60_000,
    enabled: open,
  });

  // --- Files: the active workspace's root listing, client-filtered. ---
  const files = useQuery({
    queryKey: queryKeys.filesTree(activeWorkspaceId ?? "", "."),
    queryFn: ({ signal }) =>
      apiGet<{ items: Array<{ path: string; kind: string }> }>(
        `/workspaces/${encodeURIComponent(activeWorkspaceId ?? "")}/files?path=.&limit=100`,
        { signal },
      ),
    staleTime: 60_000,
    enabled: open && Boolean(activeWorkspaceId),
  });

  const catalogQueries = useQueries({
    queries: catalogTypes.map((type) => ({
      queryKey: [type.key, "palette"],
      queryFn: ({ signal }) =>
        apiGet<PageResp<CatalogRow>>(`${type.path}?limit=25`, { signal }),
      staleTime: 60_000,
      enabled: open,
    })),
  });

  // --- Artifacts: the newest ones, client-filtered. ---
  const artifacts = useQuery({
    queryKey: [...artifactsKey, "palette"],
    queryFn: ({ signal }) =>
      apiGet<ArtifactListing>("/artifacts?limit=25", { signal }),
    staleTime: 60_000,
    enabled: open,
  });

  // --- Wiki: the paths of its pages, only while a query is typed. ---
  const wiki = useQuery({
    queryKey: [...queryKeys.collections, "system-docs", "palette"],
    queryFn: ({ signal }) =>
      apiGet<WikiDocList>("/collections/system/documents?limit=1000", {
        signal,
      }),
    staleTime: 60_000,
    enabled: open && needle.length > 0,
  });

  const items = useMemo<PaletteItem[]>(() => {
    const out: PaletteItem[] = [];
    const prefs = usePreferences.getState();

    // Actions (contextual commands).
    const actions: PaletteItem[] = [
      {
        key: "action-new-session",
        group: "Actions",
        label: "New session",
        run: () => useDialogStore.getState().setSessionDialogOpen(true),
      },
      {
        key: "action-new-workspace",
        group: "Actions",
        label: "New workspace",
        run: () => useDialogStore.getState().setWorkspaceDialogOpen(true),
      },
      {
        key: "action-focus",
        group: "Actions",
        label: "Toggle focus mode",
        run: () => prefs.toggleFocusMode(),
      },
      {
        key: "action-terminal",
        group: "Actions",
        label: "Toggle terminal",
        run: () => prefs.setTerminalOpen(!prefs.terminalOpen),
      },
      {
        key: "action-subscriptions",
        group: "Actions",
        label: "Show subscriptions",
        run: () => {
          showSubscriptions();
          if (!pathname.startsWith("/studio")) navigate("/studio");
        },
      },
      ...(openSid
        ? [
            {
              key: "action-browser",
              group: "Actions",
              label: "Open browser",
              run: () => navigate(`${pathname}?${BROWSER_PARAM}=${openSid}`),
            },
          ]
        : []),
      {
        key: "action-studio",
        group: "Actions",
        label: "Switch to Studio",
        run: () => navigate("/studio"),
      },
      {
        key: "action-platform",
        group: "Actions",
        label: "Switch to Platform",
        run: () => navigate("/platform"),
      },
      {
        key: "action-stored-files",
        group: "Actions",
        label: "Show stored files",
        run: () => navigate("/platform/files"),
      },
      {
        key: "action-artifacts",
        group: "Actions",
        label: "Open artifacts",
        run: () => navigate("/platform/artifacts"),
      },
    ];
    if (isAdmin) {
      actions.push({
        key: "action-system",
        group: "Actions",
        label: "Switch to System",
        run: () => navigate("/system"),
      });
    }
    for (const choice of ["light", "dark", "system"] as const) {
      actions.push({
        key: `action-theme-${choice}`,
        group: "Actions",
        label: `Theme: ${choice === "light" ? "Light" : choice === "dark" ? "Dark" : "System"}`,
        run: () => prefs.setThemeChoice(choice),
      });
    }
    out.push(...actions.filter((a) => matches(a.label)));

    // Sessions.
    for (const s of sessions.data?.items ?? []) {
      const label = s.name ?? s.id ?? "session";
      if (!matches(label)) continue;
      out.push({
        key: `session-${s.id}`,
        group: "Sessions",
        label,
        hint: s.workspace_id,
        run: () =>
          navigate(
            `/studio/w/${encodeURIComponent(s.workspace_id)}/s/${encodeURIComponent(s.id ?? "")}`,
          ),
      });
    }

    // Files (active workspace only).
    for (const f of files.data?.items ?? []) {
      if (!matches(f.path)) continue;
      out.push({
        key: `file-${f.path}`,
        group: "Files",
        label: f.path,
        hint: activeWorkspaceId ?? undefined,
        run: () =>
          navigate(
            `/studio/w/${encodeURIComponent(activeWorkspaceId ?? "")}/files/${f.path.replace(/^\/+/, "")}`,
          ),
      });
    }

    for (const page of artifacts.data?.items ?? []) {
      if (!matches(page.title) && !matches(page.slug)) continue;
      out.push({
        key: `artifact-${page.id}`,
        group: "Artifacts",
        label: page.title,
        hint: `/a/${page.slug}`,
        run: () => navigate(artifactHref(page.id)),
      });
    }

    // Platform catalog.
    catalogTypes.forEach((type, i) => {
      for (const row of catalogQueries[i]?.data?.items ?? []) {
        const label =
          row.name?.trim() || row.id || row.description || type.label;
        if (!matches(label) && !matches(row.description ?? "")) continue;
        out.push({
          key: `${type.key}-${row.id ?? label}`,
          group: "Platform",
          label,
          hint: type.label,
          run: () => navigate(`/platform/${type.slug}`),
        });
      }
    });

    // Wiki (only while typing).
    if (needle) {
      for (const { path } of wiki.data?.documents ?? []) {
        if (!matches(path)) continue;
        out.push({
          key: `wiki-${path}`,
          group: "Wiki",
          label: path,
          hint: "Documentation",
          run: () =>
            navigate(
              activeWorkspaceId
                ? `/studio/w/${encodeURIComponent(activeWorkspaceId)}/wiki/${path}`
                : "/studio",
            ),
        });
      }
    }

    return out;
  }, [
    needle,
    matches,
    sessions.data,
    files.data,
    artifacts.data,
    activeWorkspaceId,
    isAdmin,
    navigate,
    pathname,
    openSid,
    catalogQueries,
    wiki.data,
  ]);

  // Keep the active row in range as the list changes.
  useEffect(() => {
    setActiveIndex((i) =>
      items.length === 0 ? 0 : Math.min(i, items.length - 1),
    );
  }, [items.length]);

  // Scroll the active option into view.
  useEffect(() => {
    const el = listRef.current?.querySelector<HTMLElement>(
      `[data-palette-index="${activeIndex}"]`,
    );
    el?.scrollIntoView({ block: "nearest" });
  }, [activeIndex]);

  const runItem = (item: PaletteItem): void => {
    setOpen(false);
    item.run();
  };

  const onKeyDown = (e: KeyboardEvent): void => {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      setActiveIndex((i) => (items.length === 0 ? 0 : (i + 1) % items.length));
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setActiveIndex((i) =>
        items.length === 0 ? 0 : (i - 1 + items.length) % items.length,
      );
    } else if (e.key === "Enter") {
      e.preventDefault();
      const item = items[activeIndex];
      if (item) runItem(item);
    }
  };

  // Group boundaries for the rendered list.
  let lastGroup = "";

  return (
    <Dialog
      open={open}
      onOpenChange={setOpen}
      title="Command palette"
      className="top-[18vh] translate-y-0 w-[min(92vw,560px)]"
    >
      <div className="flex flex-col">
        <input
          ref={inputRef}
          type="text"
          value={query}
          onChange={(e) => {
            setQuery(e.target.value);
            setActiveIndex(0);
          }}
          placeholder="Search sessions, files, platform..."
          aria-label="Search"
          role="combobox"
          aria-expanded="true"
          aria-controls="palette-listbox"
          aria-activedescendant={
            items[activeIndex] ? `palette-option-${activeIndex}` : undefined
          }
          onKeyDown={onKeyDown}
          className="h-10 w-full rounded-md border border-border-control bg-bg-2 px-3 text-[14px] text-text outline-none placeholder:text-text-muted focus:border-accent"
        />
        <div
          id="palette-listbox"
          role="listbox"
          aria-label="Results"
          ref={listRef}
          className="mt-2 max-h-[50vh] overflow-y-auto"
        >
          {items.length === 0 ? (
            <p className="px-3 py-6 text-center text-[13px] text-text-muted">
              {needle ? "No matches." : "Type to search."}
            </p>
          ) : (
            items.map((item, index) => {
              const header = item.group !== lastGroup ? item.group : null;
              lastGroup = item.group;
              return (
                <div key={item.key}>
                  {header ? (
                    <p className="px-3 pb-1 pt-2 text-[12px] font-semibold uppercase tracking-wide text-text-muted">
                      {header}
                    </p>
                  ) : null}
                  <button
                    type="button"
                    id={`palette-option-${index}`}
                    role="option"
                    aria-selected={index === activeIndex}
                    tabIndex={-1}
                    data-palette-index={index}
                    onClick={() => runItem(item)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" || e.key === " ") {
                        e.preventDefault();
                        runItem(item);
                      }
                    }}
                    className={cn(
                      "flex w-full cursor-pointer items-center gap-2 rounded-md px-3 py-2 text-left text-[13px] text-text",
                      index === activeIndex && "bg-bg-hover",
                    )}
                  >
                    <span className="min-w-0 flex-1 truncate">
                      {item.label}
                    </span>
                    {item.hint ? (
                      <span className="shrink-0 text-[12px] text-text-muted">
                        {item.hint}
                      </span>
                    ) : null}
                  </button>
                </div>
              );
            })
          )}
        </div>
        <p className="mt-2 border-t border-border-subtle pt-2 text-[12px] text-text-muted">
          <Kbd>Up</Kbd> <Kbd>Down</Kbd> Navigate{" "}
          <span aria-hidden="true">·</span> <Kbd>Enter</Kbd> Open{" "}
          <span aria-hidden="true">·</span> <Kbd>Esc</Kbd> Close
        </p>
      </div>
    </Dialog>
  );
}
