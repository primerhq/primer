import { useEffect, useState } from "react";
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
  Sheet,
  Skeleton,
  Tabs,
  TabsList,
  Tab,
  TabPanel,
  Textarea,
} from "@/components/ui";
import { ArrowLeft, Plus, Trash2 } from "lucide-react";
import { EntityListPage, useBulkDelete, useEntityPage } from "../shared";
import { ConfirmDialog } from "../shared/ConfirmDialog";
import { MarkdownRenderer } from "@/features/studio/session/MarkdownRenderer";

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

  // Document counts come from the search-status endpoint, one per visible row.
  const counts = useQueries({
    queries: items.map((collection) => ({
      queryKey: ["platform", "collection-count", String(collection.id ?? "")],
      queryFn: ({ signal }: { signal?: AbortSignal }) =>
        apiGet<{ documents_total?: number }>(
          `/collections/${encodeURIComponent(String(collection.id ?? ""))}/search`,
          { signal },
        ),
      staleTime: 60_000,
    })),
  });
  const countById = new Map<string, number | undefined>();
  items.forEach((collection, i) => {
    countById.set(
      String(collection.id ?? ""),
      counts[i]?.data?.documents_total,
    );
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
      renderRow={(row) => (
        <button
          type="button"
          className="flex w-full flex-col gap-0.5 text-left"
          onClick={() =>
            navigate(
              `/platform/collections/${encodeURIComponent(String(row.id ?? ""))}`,
            )
          }
        >
          <span className="flex items-center gap-2">
            <span className="text-[14px] font-medium text-text">
              {row.description || row.id}
            </span>
            {row.system ? <Badge tone="neutral">system</Badge> : null}
            {row.search?.state && row.search.state !== "disabled" ? (
              <Badge tone="info">search</Badge>
            ) : null}
          </span>
          <span className="text-[13px] text-text-muted">
            <span className="tabular-nums">
              {countById.get(String(row.id ?? "")) ?? "?"}
            </span>{" "}
            documents
          </span>
        </button>
      )}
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

function CollectionDetail({ id }: { id: string }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const isNew = id === "new";
  const [tab, setTab] = useState("documents");
  const [serverError, setServerError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [description, setDescription] = useState("");

  const existing = useQuery({
    queryKey: ["platform", "/collections", id],
    queryFn: ({ signal }) =>
      apiGet<Collection>(`/collections/${encodeURIComponent(id)}`, { signal }),
    enabled: !isNew,
  });

  // Keep the settings description in sync with the loaded row.
  useEffect(() => {
    if (existing.data?.description != null) {
      setDescription(existing.data.description);
    }
  }, [existing.data]);

  const isSystem = Boolean(existing.data?.system);

  const saveSettings = async () => {
    setServerError(null);
    setBusy(true);
    try {
      if (isNew) {
        const created = await apiPost<Collection>("/collections", {
          description: description.trim(),
        });
        queryClient.invalidateQueries({
          queryKey: ["platform", "/collections"],
        });
        navigate(
          `/platform/collections/${encodeURIComponent(String(created.id ?? ""))}`,
          { replace: true },
        );
      } else {
        await apiPut(`/collections/${encodeURIComponent(id)}`, {
          description: description.trim(),
        });
        queryClient.invalidateQueries({
          queryKey: ["platform", "/collections"],
        });
        queryClient.invalidateQueries({
          queryKey: ["platform", "/collections", id],
        });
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
        <h1 className="text-[18px] font-semibold text-text">
          {isNew ? "New collection" : existing.data?.description || id}
        </h1>
        {isSystem ? <Badge tone="neutral">system</Badge> : null}
      </div>

      <Tabs value={tab} onValueChange={setTab}>
        <TabsList>
          <Tab value="documents">Documents</Tab>
          <Tab value="search">Search</Tab>
          <Tab value="settings">Settings</Tab>
        </TabsList>

        <TabPanel value="documents">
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

function DocumentsTab({
  collectionId,
  readOnly,
}: {
  collectionId: string;
  readOnly: boolean;
}) {
  const [addOpen, setAddOpen] = useState(false);
  const [previewPath, setPreviewPath] = useState<string | null>(null);
  const [deletePath, setDeletePath] = useState<string | null>(null);
  const [deleteBusy, setDeleteBusy] = useState(false);
  const [deleteError, setDeleteError] = useState<unknown>(null);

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

  const docs = list.data?.pages.flatMap((page) => page.documents ?? []) ?? [];

  const confirmDelete = async () => {
    if (deletePath == null) return;
    setDeleteBusy(true);
    setDeleteError(null);
    try {
      await apiDelete(
        `/collections/${encodeURIComponent(collectionId)}/documents?path=${encodeURIComponent(deletePath)}`,
      );
      setDeletePath(null);
      await list.refetch();
    } catch (err) {
      setDeleteError(err);
    } finally {
      setDeleteBusy(false);
    }
  };

  if (list.isLoading) {
    return (
      <div className="flex flex-col gap-2">
        <Skeleton className="h-10 w-full" />
        <Skeleton className="h-10 w-full" />
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-3">
      {!readOnly ? (
        <div>
          <Button variant="primary" size="sm" onClick={() => setAddOpen(true)}>
            <Plus aria-hidden="true" size={14} />
            Add document
          </Button>
        </div>
      ) : null}
      {docs.length === 0 ? (
        <p className="text-[13px] text-text-muted">
          This collection has no documents.
        </p>
      ) : (
        <ul className="flex flex-col gap-1" aria-label="Documents">
          {docs.map((doc) => (
            <li
              key={String(doc.path ?? "")}
              className="flex items-center gap-2 rounded-md border border-border-subtle bg-bg-1 px-3 py-2"
            >
              <button
                type="button"
                className="flex-1 text-left text-[14px] text-text hover:underline"
                onClick={() => setPreviewPath(String(doc.path ?? ""))}
              >
                {doc.path}
              </button>
              {doc.size != null ? (
                <span className="tabular-nums text-[12px] text-text-muted">
                  {doc.size} B
                </span>
              ) : null}
              {readOnly ? null : (
                <Button
                  variant="ghost"
                  size="icon"
                  aria-label={`Delete document ${doc.path ?? ""}`}
                  onClick={() => setDeletePath(String(doc.path ?? ""))}
                >
                  <Trash2 aria-hidden="true" size={14} />
                </Button>
              )}
            </li>
          ))}
        </ul>
      )}
      {list.hasNextPage ? (
        <div>
          <Button
            variant="secondary"
            size="sm"
            busy={list.isFetchingNextPage}
            onClick={() => list.fetchNextPage()}
          >
            Load more
          </Button>
        </div>
      ) : null}

      <AddDocumentDialog
        open={addOpen}
        onOpenChange={setAddOpen}
        collectionId={collectionId}
        onAdded={() => list.refetch()}
      />
      <DocumentPreview
        collectionId={collectionId}
        path={previewPath}
        onClose={() => setPreviewPath(null)}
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

function DocumentPreview({
  collectionId,
  path,
  onClose,
}: {
  collectionId: string;
  path: string | null;
  onClose: () => void;
}) {
  const doc = useQuery({
    queryKey: [
      "platform",
      "/collections",
      collectionId,
      "document",
      path ?? "",
    ],
    queryFn: ({ signal }) =>
      apiGet<{ document?: { title?: string }; content?: string }>(
        `/collections/${encodeURIComponent(collectionId)}/documents?path=${encodeURIComponent(path ?? "")}`,
        { signal },
      ),
    enabled: path != null,
  });

  return (
    <Sheet
      open={path != null}
      onOpenChange={(open) => !open && onClose()}
      title={path ?? ""}
      width={560}
    >
      {doc.isLoading ? (
        <Skeleton className="h-40 w-full" />
      ) : doc.data?.content != null ? (
        <div data-testid="document-preview">
          <MarkdownRenderer source={doc.data.content} />
        </div>
      ) : (
        <p className="text-[13px] text-text-muted">
          Could not load the document.
        </p>
      )}
    </Sheet>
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
