import { useEffect, useMemo, useState } from "react";
import {
  useInfiniteQuery,
  useQueries,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useLocation, useNavigate } from "react-router-dom";
import { apiDelete, apiGet, apiPost, apiPut, readRefusal } from "@/api/client";
import {
  Badge,
  Button,
  Dialog,
  FormField,
  Input,
  Skeleton,
  Tabs,
  TabsList,
  Tab,
  TabPanel,
  Textarea,
} from "@/components/ui";
import {
  ArrowLeft,
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  FileText,
  Folder,
  FolderOpen,
  Pencil,
  Plus,
  Trash2,
  X,
} from "lucide-react";
import { cn } from "@/lib/cn";
import {
  EntityListPage,
  ShowMore,
  useBulkDelete,
  useEditRow,
  useEntityPage,
} from "../shared";
import { ConfirmDialog } from "../shared/ConfirmDialog";
import {
  DocumentLinkContext,
  MarkdownRenderer,
} from "@/features/studio/session/MarkdownRenderer";

interface Collection {
  id?: string | null;
  description?: string;
  system?: boolean;
  search?: { state?: string } | null;
}

interface DocumentRow {
  path?: string;
  document_id?: string;
  size?: number;
}

interface SearchHit {
  document_id?: string;
  chunk_id?: string;
  score?: number;
  text?: string;
  path?: string;
}

// ---- list -----------------------------------------------------------------

function CollectionList() {
  const navigate = useNavigate();
  const [search, setSearch] = useState("");
  const [offset, setOffset] = useState(0);
  const page = useEntityPage<Collection>({
    path: "/collections",
    search,
    offset,
  });
  const items = page.data?.items ?? [];
  const bulkDelete = useBulkDelete("/collections");

  // Document counts and search state come from the search-status endpoint,
  // one per visible row.
  const counts = useQueries({
    queries: items.map((collection) => ({
      queryKey: ["platform", "collection-count", String(collection.id ?? "")],
      queryFn: ({ signal }: { signal?: AbortSignal }) =>
        apiGet<{ documents_total?: number; state?: string }>(
          `/collections/${encodeURIComponent(String(collection.id ?? ""))}/search`,
          { signal },
        ),
      staleTime: 60_000,
    })),
  });
  const countById = new Map<string, number | undefined>();
  const searchStateById = new Map<string, string | undefined>();
  items.forEach((collection, i) => {
    const id = String(collection.id ?? "");
    countById.set(id, counts[i]?.data?.documents_total);
    searchStateById.set(id, counts[i]?.data?.state);
  });

  return (
    <EntityListPage<Collection>
      title="Collections"
      noun="collections"
      singular="collection"
      total={page.data?.total ?? null}
      items={items}
      getId={(row) => String(row.id ?? "")}
      loading={page.isLoading}
      error={page.error}
      onRetry={() => page.refetch()}
      onSearch={(q) => {
        setSearch(q);
        setOffset(0);
      }}
      onNew={() => navigate("/platform/collections/new")}
      columns={[
        {
          key: "collection",
          header: "Collection",
          render: (row) => (
            <span className="flex flex-col gap-0.5">
              <span className="flex items-center gap-2">
                <span className="text-[14px] font-medium text-text">
                  {row.id}
                </span>
                {row.system ? <Badge tone="neutral">system</Badge> : null}
                {row.search?.state && row.search.state !== "disabled" ? (
                  <Badge tone="info">search</Badge>
                ) : null}
              </span>
              {row.description ? (
                <span className="line-clamp-1 text-[13px] text-text-secondary">
                  {row.description}
                </span>
              ) : null}
            </span>
          ),
        },
        {
          key: "documents",
          header: "Documents",
          render: (row) => (
            <span className="tabular-nums text-[13px] text-text-secondary">
              {countById.get(String(row.id ?? "")) ?? "?"} documents
            </span>
          ),
        },
        {
          key: "search",
          header: "Search",
          hideOnMobile: true,
          render: (row) => {
            const state =
              searchStateById.get(String(row.id ?? "")) ?? row.search?.state;
            return state && state !== "disabled" ? (
              <Badge tone="success">enabled</Badge>
            ) : (
              <Badge tone="neutral">disabled</Badge>
            );
          },
        },
      ]}
      onRowClick={(row) =>
        navigate(
          `/platform/collections/${encodeURIComponent(String(row.id ?? ""))}`,
        )
      }
      isSelectable={(row) => !row.system}
      onDeleteSelected={bulkDelete}
      offset={offset}
      limit={50}
      onPageChange={setOffset}
      emptyHeading="No collections yet"
      emptyGuidance="A collection stores documents the agents can search."
    />
  );
}

// ---- detail -------------------------------------------------------------

// The body the settings form sends for what it shows.
function toBody(description: string) {
  return { description: description.trim() };
}

// Written by the platform while a form is open (a sync, the indexer), not by a
// person, so a change in one of these is no reason to refuse a save.
const PLATFORM_WRITTEN = [
  "next_fire_at",
  "source.state",
  "search.state",
  "search.error",
];

function CollectionDetail({ id }: { id: string }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const isNew = id === "new";
  const [tab, setTab] = useState("documents");
  const [serverError, setServerError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [description, setDescription] = useState("");

  const existing = useEditRow<Collection>(
    "/collections",
    isNew ? null : id,
    (row) => toBody(row.description ?? ""),
    PLATFORM_WRITTEN,
  );

  // Keep the settings description in sync with the loaded row.
  useEffect(() => {
    if (existing.row) setDescription(existing.row.description ?? "");
  }, [existing.row]);

  const isSystem = Boolean(existing.row?.system);

  const saveSettings = async () => {
    setServerError(null);
    setBusy(true);
    try {
      if (isNew) {
        const created = await apiPost<Collection>(
          "/collections",
          toBody(description),
        );
        queryClient.invalidateQueries({
          queryKey: ["platform", "/collections"],
        });
        navigate(
          `/platform/collections/${encodeURIComponent(String(created.id ?? ""))}`,
          { replace: true },
        );
      } else {
        await existing.save(toBody(description));
      }
    } catch (err) {
      setServerError(readRefusal(err).message);
    } finally {
      setBusy(false);
    }
  };

  const remove = async () => {
    setBusy(true);
    try {
      await apiDelete(`/collections/${encodeURIComponent(id)}`);
      queryClient.invalidateQueries({ queryKey: ["platform", "/collections"] });
      navigate("/platform/collections", { replace: true });
    } catch (err) {
      setServerError(readRefusal(err).message);
    } finally {
      setBusy(false);
    }
  };

  if (!isNew && existing.isLoading) {
    return (
      <div className="flex flex-col gap-3">
        <Skeleton className="h-8 w-64" />
        <Skeleton className="h-40 w-full" />
      </div>
    );
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-4">
      <div className="flex items-center gap-3">
        <Button
          variant="ghost"
          size="sm"
          onClick={() => navigate("/platform/collections")}
        >
          <ArrowLeft aria-hidden="true" size={15} />
          Collections
        </Button>
        <div className="flex min-w-0 flex-col">
          <h1 className="text-[18px] font-semibold text-text">
            {isNew ? "New collection" : id}
          </h1>
          {!isNew && existing.row?.description ? (
            <span className="line-clamp-1 text-[13px] text-text-secondary">
              {existing.row.description}
            </span>
          ) : null}
        </div>
        {isSystem ? <Badge tone="neutral">system</Badge> : null}
      </div>

      <Tabs value={tab} onValueChange={setTab} className="min-h-0 flex-1">
        <TabsList>
          <Tab value="documents">Documents</Tab>
          <Tab value="search">Search</Tab>
          <Tab value="settings">Settings</Tab>
        </TabsList>

        <TabPanel value="documents" className="flex min-h-0 flex-1 flex-col">
          {isNew ? (
            <p className="text-[13px] text-text-muted">
              Create the collection to add documents.
            </p>
          ) : (
            <DocumentsTab collectionId={id} readOnly={isSystem} />
          )}
        </TabPanel>

        <TabPanel value="search">
          {isNew ? (
            <p className="text-[13px] text-text-muted">
              Create the collection to search it.
            </p>
          ) : (
            <SearchTab collectionId={id} />
          )}
        </TabPanel>

        <TabPanel value="settings">
          <div className="flex max-w-[60ch] flex-col gap-4">
            <FormField label="Description" required>
              <Input
                value={description}
                onChange={(e) => setDescription(e.target.value)}
                disabled={isSystem && !isNew}
              />
            </FormField>
            {serverError ? (
              <p role="alert" className="text-[13px] text-danger">
                {serverError}
              </p>
            ) : null}
            <div className="flex gap-2">
              <Button
                variant="primary"
                busy={busy}
                disabled={isSystem && !isNew}
                onClick={saveSettings}
              >
                {isNew ? "Create collection" : "Save changes"}
              </Button>
              {isNew || isSystem ? null : (
                <Button variant="danger" busy={busy} onClick={remove}>
                  Delete collection
                </Button>
              )}
            </div>
          </div>
        </TabPanel>
      </Tabs>
    </div>
  );
}

// Keep the settings description in sync with the loaded row.

// A node in the document tree: a folder (with children) or a file (with a
// path and byte size).
interface DocTreeNode {
  key: string;
  name: string;
  kind: "folder" | "file";
  path?: string;
  size?: number;
  children?: DocTreeNode[];
}

// Turn flat slash-separated document paths into a sorted folder/file tree:
// folders first (alphabetically), then files (alphabetically), recursively.
export function buildDocTree(docs: DocumentRow[]): DocTreeNode[] {
  const root: DocTreeNode = { key: "", name: "", kind: "folder", children: [] };
  for (const doc of docs) {
    const path = doc.path;
    if (!path) continue;
    const segments = path.split("/").filter((s) => s.length > 0);
    if (segments.length === 0) continue;
    let node = root;
    for (let i = 0; i < segments.length - 1; i++) {
      const name = segments[i];
      if (name == null) continue;
      if (node.children == null) node.children = [];
      const children = node.children;
      let folder = children.find((c) => c.kind === "folder" && c.name === name);
      if (folder == null) {
        folder = {
          key: `folder:${segments.slice(0, i + 1).join("/")}`,
          name,
          kind: "folder",
          children: [],
        };
        children.push(folder);
      }
      node = folder;
    }
    const fileName = segments[segments.length - 1];
    if (fileName == null) continue;
    if (node.children == null) node.children = [];
    node.children.push({
      key: `file:${path}`,
      name: fileName,
      kind: "file",
      path,
      size: doc.size,
    });
  }
  const sortTree = (node: DocTreeNode) => {
    if (node.children == null) return;
    node.children.sort((a, b) => {
      if (a.kind !== b.kind) return a.kind === "folder" ? -1 : 1;
      return a.name.localeCompare(b.name);
    });
    for (const child of node.children) sortTree(child);
  };
  sortTree(root);
  return root.children ?? [];
}

// A human-readable byte size: "10 B", "1.2 KB", "3.4 MB".
function formatBytes(size?: number): string {
  if (size == null) return "";
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
  if (size < 1024 * 1024 * 1024)
    return `${(size / (1024 * 1024)).toFixed(1)} MB`;
  return `${(size / (1024 * 1024 * 1024)).toFixed(1)} GB`;
}

// Code files render as monospace text; everything else renders as Markdown.
const CODE_EXTENSIONS = ["json", "yaml", "yml", "toml", "py", "ts", "js"];

function isCodeFile(path: string): boolean {
  const base = path.split("/").pop() ?? path;
  const dot = base.lastIndexOf(".");
  const ext = dot >= 0 ? base.slice(dot + 1).toLowerCase() : "";
  return CODE_EXTENSIONS.includes(ext);
}

// One level of the explorer tree. Folders toggle open/closed; files select on
// click and offer a delete button (when writable). Rendered recursively.
function ExplorerTree({
  nodes,
  depth,
  selectedPath,
  filtering,
  collapsed,
  onToggleFolder,
  onSelect,
  onRequestDelete,
  readOnly,
}: {
  nodes: DocTreeNode[];
  depth: number;
  selectedPath: string | null;
  filtering: boolean;
  collapsed: Set<string>;
  onToggleFolder: (key: string) => void;
  onSelect: (path: string) => void;
  onRequestDelete: (path: string) => void;
  readOnly: boolean;
}) {
  const indent = { paddingLeft: `${8 + depth * 16}px` };
  return (
    <ul className="flex flex-col">
      {nodes.map((node) => {
        if (node.kind === "folder") {
          const open = filtering || !collapsed.has(node.key);
          const fileCount = (node.children ?? []).filter(
            (c) => c.kind === "file",
          ).length;
          return (
            <li key={node.key}>
              <button
                type="button"
                aria-expanded={open}
                style={indent}
                className="flex w-full items-center gap-1.5 rounded-md px-2 py-1 text-left text-[13px] text-text hover:bg-bg-hover"
                onClick={() => onToggleFolder(node.key)}
              >
                {open ? (
                  <ChevronDown
                    aria-hidden="true"
                    size={14}
                    className="shrink-0 text-text-muted"
                  />
                ) : (
                  <ChevronRight
                    aria-hidden="true"
                    size={14}
                    className="shrink-0 text-text-muted"
                  />
                )}
                {open ? (
                  <FolderOpen
                    aria-hidden="true"
                    size={14}
                    className="shrink-0 text-text-muted"
                  />
                ) : (
                  <Folder
                    aria-hidden="true"
                    size={14}
                    className="shrink-0 text-text-muted"
                  />
                )}
                <span className="truncate">{node.name}</span>
                <span className="ml-auto shrink-0 rounded-full bg-bg-2 px-1.5 text-[12px] tabular-nums text-text-muted">
                  {fileCount}
                </span>
              </button>
              {open && node.children != null ? (
                <ExplorerTree
                  nodes={node.children}
                  depth={depth + 1}
                  selectedPath={selectedPath}
                  filtering={filtering}
                  collapsed={collapsed}
                  onToggleFolder={onToggleFolder}
                  onSelect={onSelect}
                  onRequestDelete={onRequestDelete}
                  readOnly={readOnly}
                />
              ) : null}
            </li>
          );
        }
        const path = node.path ?? "";
        const isSelected = selectedPath === path;
        return (
          <li key={node.key} className="flex items-center gap-1" style={indent}>
            <button
              type="button"
              title={path}
              className={cn(
                "flex min-w-0 flex-1 items-center gap-1.5 rounded-md px-2 py-1 text-left text-[13px]",
                isSelected
                  ? "bg-accent-dim font-medium text-accent"
                  : "text-text hover:bg-bg-hover",
              )}
              onClick={() => onSelect(path)}
            >
              <FileText
                aria-hidden="true"
                size={14}
                className="shrink-0 text-text-muted"
              />
              <span className="truncate">{node.name}</span>
              {node.size != null ? (
                <span className="ml-auto shrink-0 tabular-nums text-[12px] text-text-muted">
                  {formatBytes(node.size)}
                </span>
              ) : null}
            </button>
            {readOnly ? null : (
              <button
                type="button"
                aria-label={`Delete document ${path}`}
                className="shrink-0 rounded-md p-1 text-text-muted hover:bg-bg-hover hover:text-danger"
                onClick={(e) => {
                  e.stopPropagation();
                  onRequestDelete(path);
                }}
              >
                <Trash2 aria-hidden="true" size={14} />
              </button>
            )}
          </li>
        );
      })}
    </ul>
  );
}

function DocumentsTab({
  collectionId,
  readOnly,
}: {
  collectionId: string;
  readOnly: boolean;
}) {
  const [addOpen, setAddOpen] = useState(false);
  const [selectedPath, setSelectedPath] = useState<string | null>(null);
  const [deletePath, setDeletePath] = useState<string | null>(null);
  const [deleteBusy, setDeleteBusy] = useState(false);
  const [deleteError, setDeleteError] = useState<unknown>(null);
  const [filter, setFilter] = useState("");
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set());

  // The documents endpoint is cursor-paginated (after_path), so use the
  // infinite-query "load more" pattern rather than offset paging.
  const list = useInfiniteQuery({
    queryKey: ["platform", "/collections", collectionId, "documents"],
    queryFn: ({ signal, pageParam }) =>
      apiGet<{ documents?: DocumentRow[]; next_after_path?: string | null }>(
        `/collections/${encodeURIComponent(collectionId)}/documents?limit=50${
          pageParam ? `&after_path=${encodeURIComponent(pageParam)}` : ""
        }`,
        { signal },
      ),
    initialPageParam: null as string | null,
    getNextPageParam: (lastPage) => lastPage.next_after_path ?? undefined,
  });

  const docs = useMemo(
    () => list.data?.pages.flatMap((page) => page.documents ?? []) ?? [],
    [list.data],
  );

  // Auto-select the first document once loaded and nothing is selected.
  useEffect(() => {
    if (selectedPath != null || list.isLoading || docs.length === 0) return;
    const first = docs[0]?.path;
    if (first != null) setSelectedPath(first);
  }, [selectedPath, list.isLoading, docs]);

  const needle = filter.trim().toLowerCase();
  const tree = useMemo(
    () =>
      buildDocTree(
        needle
          ? docs.filter((doc) =>
              (doc.path ?? "").toLowerCase().includes(needle),
            )
          : docs,
      ),
    [docs, needle],
  );

  const toggleFolder = (key: string) => {
    setCollapsed((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  const confirmDelete = async () => {
    if (deletePath == null) return;
    setDeleteBusy(true);
    setDeleteError(null);
    try {
      await apiDelete(
        `/collections/${encodeURIComponent(collectionId)}/documents?path=${encodeURIComponent(deletePath)}`,
      );
      if (selectedPath === deletePath) setSelectedPath(null);
      setDeletePath(null);
      await list.refetch();
    } catch (err) {
      setDeleteError(err);
    } finally {
      setDeleteBusy(false);
    }
  };

  return (
    // Side by side, the tree and the document each scroll in a box that keeps
    // its height; on a phone the tree does, and the page scrolls the document.
    <div
      data-fills-page
      className="grid grid-cols-1 overflow-hidden rounded-xl border border-border-subtle bg-bg-1/75 shadow-[inset_0_1px_0_oklch(1_0_0/0.06),var(--shadow-sm)] md:min-h-60 md:flex-1 md:grid-cols-[290px_1fr] md:grid-rows-[minmax(0,1fr)]"
    >
      {/* Left: the file explorer tree. */}
      <div className="flex flex-col border-b border-border-subtle bg-bg-1 max-md:max-h-[40dvh] md:border-b-0 md:border-r">
        <div className="flex items-center gap-2 border-b border-border-subtle px-3 py-2.5">
          <div className="relative min-w-0 flex-1">
            <Input
              type="search"
              aria-label="Filter files"
              placeholder="Filter files..."
              value={filter}
              onChange={(e) => setFilter(e.target.value)}
              className="h-8 pr-8 text-[13px]"
            />
            {filter ? (
              <button
                type="button"
                aria-label="Clear filter"
                className="absolute right-1.5 top-1/2 -translate-y-1/2 rounded p-0.5 text-text-muted hover:bg-bg-hover hover:text-text"
                onClick={() => setFilter("")}
              >
                <X aria-hidden="true" size={13} />
              </button>
            ) : null}
          </div>
          {readOnly ? null : (
            <Button
              variant="primary"
              size="sm"
              onClick={() => setAddOpen(true)}
            >
              <Plus aria-hidden="true" size={14} />
              Add document
            </Button>
          )}
        </div>
        <section
          className="flex-1 overflow-y-auto p-2 md:overscroll-contain"
          aria-label="Documents"
        >
          {list.isLoading ? (
            <div className="flex flex-col gap-2 p-1">
              <Skeleton className="h-7 w-full" />
              <Skeleton className="h-7 w-full" />
              <Skeleton className="h-7 w-full" />
            </div>
          ) : docs.length === 0 ? (
            <p className="px-2 py-1 text-[13px] text-text-muted">
              This collection has no documents.
            </p>
          ) : tree.length === 0 ? (
            <p className="px-2 py-1 text-[13px] text-text-muted">
              No files match "{filter.trim()}".
            </p>
          ) : (
            <ExplorerTree
              nodes={tree}
              depth={0}
              selectedPath={selectedPath}
              filtering={needle !== ""}
              collapsed={collapsed}
              onToggleFolder={toggleFolder}
              onSelect={setSelectedPath}
              onRequestDelete={setDeletePath}
              readOnly={readOnly}
            />
          )}
          {list.hasNextPage ? (
            <ShowMore
              busy={list.isFetching}
              // A filter that leaves few rows would fetch the whole collection.
              byItself={!list.isError && needle === ""}
              onShow={list.fetchNextPage}
            />
          ) : null}
        </section>
      </div>

      {/* Right: the inline reader / editor. */}
      <div className="flex min-w-0 flex-col bg-bg">
        {selectedPath == null ? (
          <div className="flex flex-1 items-center justify-center p-6">
            <p className="text-[13px] text-text-muted">
              Select a file from the explorer to view its contents.
            </p>
          </div>
        ) : (
          <DocumentLinkContext.Provider value={setSelectedPath}>
            <DocumentReader
              key={selectedPath}
              collectionId={collectionId}
              path={selectedPath}
              size={docs.find((d) => d.path === selectedPath)?.size}
              readOnly={readOnly}
              onRequestDelete={setDeletePath}
              onContentSaved={() => void list.refetch()}
            />
          </DocumentLinkContext.Provider>
        )}
      </div>

      <AddDocumentDialog
        open={addOpen}
        onOpenChange={setAddOpen}
        collectionId={collectionId}
        onAdded={() => list.refetch()}
      />
      <ConfirmDialog
        open={deletePath != null}
        onOpenChange={(open) => {
          if (!open) setDeletePath(null);
        }}
        title="Delete document?"
        description={deletePath ?? ""}
        confirmLabel="Delete"
        busy={deleteBusy}
        error={deleteError}
        onConfirm={confirmDelete}
      />
    </div>
  );
}

function AddDocumentDialog({
  open,
  onOpenChange,
  collectionId,
  onAdded,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  collectionId: string;
  onAdded: () => void;
}) {
  const [path, setPath] = useState("");
  const [title, setTitle] = useState("");
  const [content, setContent] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const submit = async () => {
    setError(null);
    setBusy(true);
    try {
      await apiPut(
        `/collections/${encodeURIComponent(collectionId)}/documents?path=${encodeURIComponent(path.trim())}`,
        { content, ...(title.trim() ? { title: title.trim() } : {}) },
      );
      setPath("");
      setTitle("");
      setContent("");
      onAdded();
      onOpenChange(false);
    } catch (err) {
      setError(readRefusal(err).message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange} title="Add document">
      <div className="flex flex-col gap-4">
        <FormField
          label="Path"
          required
          help="Where the document lives in the collection."
        >
          <Input
            value={path}
            onChange={(e) => setPath(e.target.value)}
            placeholder="notes/readme.md"
          />
        </FormField>
        <FormField label="Title">
          <Input value={title} onChange={(e) => setTitle(e.target.value)} />
        </FormField>
        <FormField label="Content" required>
          <Textarea
            rows={8}
            value={content}
            onChange={(e) => setContent(e.target.value)}
          />
        </FormField>
        {error ? (
          <p role="alert" className="text-[13px] text-danger">
            {error}
          </p>
        ) : null}
        <div className="flex justify-end gap-2">
          <Button
            variant="ghost"
            onClick={() => onOpenChange(false)}
            aria-disabled={busy ? true : undefined}
          >
            Cancel
          </Button>
          <Button
            variant="primary"
            busy={busy}
            disabled={!path.trim()}
            onClick={submit}
          >
            Add document
          </Button>
        </div>
      </div>
    </Dialog>
  );
}

// The right-hand pane: reads the selected document inline, offers copy-path,
// and (when writable) an inline edit mode and a delete action.
function DocumentReader({
  collectionId,
  path,
  size,
  readOnly,
  onRequestDelete,
  onContentSaved,
}: {
  collectionId: string;
  path: string;
  size?: number;
  readOnly: boolean;
  onRequestDelete: (path: string) => void;
  onContentSaved: () => void;
}) {
  const content = useQuery({
    queryKey: ["platform", "/collections", collectionId, "document", path],
    queryFn: ({ signal }) =>
      apiGet<{ document?: { title?: string }; content?: string }>(
        `/collections/${encodeURIComponent(collectionId)}/documents?path=${encodeURIComponent(path)}`,
        { signal },
      ),
  });

  const [editing, setEditing] = useState(false);
  const [editContent, setEditContent] = useState("");
  const [editError, setEditError] = useState<string | null>(null);
  const [saveBusy, setSaveBusy] = useState(false);
  const [copied, setCopied] = useState(false);

  // The reader is keyed by path in the parent, so a new selection remounts it
  // with fresh editor/copy state; no effect needed here.
  const startEdit = () => {
    setEditContent(content.data?.content ?? "");
    setEditError(null);
    setEditing(true);
  };

  const cancelEdit = () => {
    setEditing(false);
    setEditError(null);
  };

  const saveEdit = async () => {
    setSaveBusy(true);
    setEditError(null);
    try {
      await apiPut(
        `/collections/${encodeURIComponent(collectionId)}/documents?path=${encodeURIComponent(path)}`,
        { content: editContent },
      );
      setEditing(false);
      await content.refetch();
      onContentSaved();
    } catch (err) {
      setEditError(readRefusal(err).message);
    } finally {
      setSaveBusy(false);
    }
  };

  const copyPath = async () => {
    await navigator.clipboard.writeText(path);
    setCopied(true);
    window.setTimeout(() => setCopied(false), 1500);
  };

  return (
    <>
      <div className="flex items-center justify-between gap-3 border-b border-border-subtle bg-bg-1/50 px-5 py-3">
        <div className="flex min-w-0 items-center gap-2">
          <span
            className="truncate font-mono text-[13px] text-text"
            title={path}
          >
            {path}
          </span>
          {content.data?.document?.title ? (
            <Badge tone="neutral">{content.data.document.title}</Badge>
          ) : null}
          {size != null ? (
            <span className="shrink-0 tabular-nums text-[12px] text-text-muted">
              {formatBytes(size)}
            </span>
          ) : null}
        </div>
        <div className="flex shrink-0 items-center gap-1">
          <Button
            variant="ghost"
            size="icon"
            aria-label="Copy path"
            onClick={() => void copyPath()}
          >
            {copied ? (
              <Check aria-hidden="true" size={15} className="text-success" />
            ) : (
              <Copy aria-hidden="true" size={15} />
            )}
          </Button>
          {readOnly ? null : (
            <>
              {editing ? null : (
                <Button
                  variant="ghost"
                  size="icon"
                  aria-label="Edit file"
                  onClick={startEdit}
                >
                  <Pencil aria-hidden="true" size={15} />
                </Button>
              )}
              <Button
                variant="ghost"
                size="icon"
                aria-label="Delete file"
                onClick={() => onRequestDelete(path)}
              >
                <Trash2 aria-hidden="true" size={15} />
              </Button>
            </>
          )}
        </div>
      </div>
      <div className="flex-1 overflow-y-auto px-6 py-5 md:overscroll-contain">
        {content.isLoading ? (
          <Skeleton className="h-40 w-full" />
        ) : editing ? (
          <div className="flex h-full flex-col gap-3">
            <Textarea
              value={editContent}
              onChange={(e) => setEditContent(e.target.value)}
              aria-label="Document content"
              className="min-h-[320px] flex-1 font-mono text-[13px]"
            />
            {editError ? (
              <p role="alert" className="text-[13px] text-danger">
                {editError}
              </p>
            ) : null}
            <div className="flex gap-2">
              <Button
                variant="primary"
                size="sm"
                busy={saveBusy}
                onClick={() => void saveEdit()}
              >
                Save
              </Button>
              <Button variant="ghost" size="sm" onClick={cancelEdit}>
                Cancel
              </Button>
            </div>
          </div>
        ) : content.data?.content != null ? (
          isCodeFile(path) ? (
            <pre className="whitespace-pre-wrap break-words font-mono text-[13px] text-text-secondary">
              {content.data.content}
            </pre>
          ) : (
            <div data-testid="document-preview">
              <MarkdownRenderer source={content.data.content} />
            </div>
          )
        ) : (
          <p className="text-[13px] text-text-muted">
            Could not load the document.
          </p>
        )}
      </div>
    </>
  );
}

function SearchTab({ collectionId }: { collectionId: string }) {
  const [query, setQuery] = useState("");
  const [submitted, setSubmitted] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [hits, setHits] = useState<SearchHit[] | null>(null);

  const run = async () => {
    setError(null);
    setBusy(true);
    try {
      const answer = await apiPost<{ hits?: SearchHit[] }>(
        `/collections/${encodeURIComponent(collectionId)}/search`,
        { query: query.trim(), top_k: 10 },
      );
      setHits(answer.hits ?? []);
      setSubmitted(query.trim());
    } catch (err) {
      setError(readRefusal(err).message);
      setHits(null);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="flex max-w-[70ch] flex-col gap-3">
      <div className="flex gap-2">
        <Input
          type="search"
          aria-label="Search query"
          placeholder="Search this collection..."
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && query.trim()) run();
          }}
        />
        <Button
          variant="primary"
          busy={busy}
          disabled={!query.trim()}
          onClick={run}
        >
          Search
        </Button>
      </div>
      {error ? (
        <p role="alert" className="text-[13px] text-danger">
          {error}
        </p>
      ) : null}
      {hits ? (
        hits.length === 0 ? (
          <p className="text-[13px] text-text-muted">
            No matches for "{submitted}".
          </p>
        ) : (
          <ul className="flex flex-col gap-1" aria-label="Search results">
            {hits.map((hit, i) => (
              <li
                // biome-ignore lint/suspicious/noArrayIndexKey: search hits are a stable ranked list
                key={`hit-${i}`}
                className="rounded-md border border-border-subtle bg-bg-1 px-3 py-2"
              >
                <div className="flex items-center gap-2">
                  <span className="text-[14px] text-text">
                    {hit.path || hit.document_id}
                  </span>
                  {hit.score != null ? (
                    <Badge tone="neutral">
                      <span className="tabular-nums">
                        {hit.score.toFixed(3)}
                      </span>
                    </Badge>
                  ) : null}
                </div>
                {hit.text ? (
                  <p className="text-[13px] text-text-secondary">{hit.text}</p>
                ) : null}
              </li>
            ))}
          </ul>
        )
      ) : null}
    </div>
  );
}

export function CollectionsPage() {
  const location = useLocation();
  const id =
    location.pathname
      .replace(/^\/platform\/collections\/?/, "")
      .split("/")[0] ?? "";
  if (id) return <CollectionDetail id={id} />;
  return <CollectionList />;
}
