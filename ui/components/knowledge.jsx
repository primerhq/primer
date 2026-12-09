/* global React, Icon, Btn, StatusPill, Modal, Banner, CardList, Card, Fab, relativeTime, PR_fetchAllPages, PR_PagedNote */
// ============================================================================
// Collections (v2): a collection is a wiki of text documents arranged as a
// slug-path tree. Grep and read work with no embedder configured; semantic
// search is an opt-in block managed from the search-settings drawer.
//
// The page component name and its window export are PINNED: S8's overlay
// host binds window.CollectionsPage. The flat DocumentsPage is gone with
// the flat document surface.
// ============================================================================

function KN_EmptyState({ ico, head, sub, cta }) {
  return (
    <div className="empty col" style={{ gap: 8, alignItems: "center", padding: 24 }}>
      <Icon name={ico || "book"} />
      <div className="empty-head">{head}</div>
      {sub ? <div className="muted text-sm">{sub}</div> : null}
      {cta || null}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Tree
// ---------------------------------------------------------------------------

function KN_TreeNode({ cid, node, depth, expanded, toggle, selectedPath, onSelect, children }) {
  const isOpen = !!expanded[node.path];
  return (
    <div className="kn-tree-node">
      <div
        className={`kn-tree-row${selectedPath === node.path ? " selected" : ""}`}
        style={{ paddingLeft: 8 + depth * 14 }}
        onClick={() => onSelect(node.path)}
      >
        {node.has_children ? (
          <span
            className="kn-tree-caret"
            onClick={(e) => { e.stopPropagation(); toggle(node.path); }}
          >
            <Icon name={isOpen ? "chevron-down" : "chevron-right"} />
          </span>
        ) : (
          <span className="kn-tree-caret placeholder" />
        )}
        <span className="kn-tree-label">{node.title || node.slug}</span>
      </div>
      {isOpen ? children : null}
    </div>
  );
}

function KN_Tree({ cid, parent, depth, expanded, toggle, selectedPath, onSelect, reloadKey }) {
  const { useResource, apiFetch } = window.primerApi;
  const nodes = useResource(
    `kn:tree:${cid}:${parent}:${reloadKey}`,
    (signal) => apiFetch(
      "GET",
      `/collections/${encodeURIComponent(cid)}/docs?parent=${encodeURIComponent(parent)}&depth=1`,
      null,
      { signal },
    ),
    { pollMs: null },
  );
  const items = nodes.data?.nodes ?? [];
  if (nodes.loading && !nodes.data) {
    return <div className="muted text-sm" style={{ paddingLeft: 8 + depth * 14 }}>Loading…</div>;
  }
  // UI-L9a: a failed tree read used to render an empty column with no way to
  // tell why or to retry; show the refusal's words and the Retry.
  if (nodes.error && !nodes.data) {
    return (
      <div className="muted text-sm" style={{ paddingLeft: 8 + depth * 14 }} data-testid="kn-tree-error">
        {window.primerApi.readRefusal(nodes.error).message}{" "}
        <Btn size="sm" data-testid="kn-tree-retry" onClick={nodes.refetch}>Retry</Btn>
      </div>
    );
  }
  return (
    <>
      {items.map((n) => (
        <KN_TreeNode
          key={n.path}
          cid={cid}
          node={n}
          depth={depth}
          expanded={expanded}
          toggle={toggle}
          selectedPath={selectedPath}
          onSelect={onSelect}
        >
          <KN_Tree
            cid={cid}
            parent={n.path}
            depth={depth + 1}
            expanded={expanded}
            toggle={toggle}
            selectedPath={selectedPath}
            onSelect={onSelect}
            reloadKey={reloadKey}
          />
        </KN_TreeNode>
      ))}
    </>
  );
}

// ---------------------------------------------------------------------------
// Document pane
// ---------------------------------------------------------------------------

// ACL-P3-T7 (access P3, decision 4): the collection's level gates its writes.
// The disabled controls carry one of these as their words - never hidden
// silently.
const KN_RO_NOTE = "Read-only: you can view this collection";
const KN_OWNER_NOTE = "Only an owner can do this";
const KN_SYSTEM_NOTE = "System collection: regenerated from platform state, read-only.";

// level: the view's your_level from GET /collections/{id}/access (undefined
// while that read is in flight); system: the collection's system flag (its row
// is public, so it answers read to everyone who is not an owner); gitReadOnly:
// a git-backed collection whose source is not writable - the server refuses
// every document write door on it (spec 3.2), so the writes stay drawn but
// disabled, as for a read level or a system row.
// ro: the document writes stay drawn but disabled; ownerOnly: the search
// toggle and the collection delete need the owner.
function KN_writeGates(level, system, gitReadOnly) {
  const ro = !!system || level === "read" || !!gitReadOnly;
  return { ro, ownerOnly: !ro && level === "full" };
}
window.KN_writeGates = KN_writeGates;

function KN_DocumentPane({ collection, path, readOnly, ro, pushToast, onChanged, onSelect }) {
  const { useResource, apiFetch } = window.primerApi;
  const cid = collection.id;
  const [draft, setDraft] = React.useState(null);
  const [title, setTitle] = React.useState("");
  const [busy, setBusy] = React.useState(false);
  const [childOpen, setChildOpen] = React.useState(false);
  const [moveOpen, setMoveOpen] = React.useState(false);

  const doc = useResource(
    `kn:doc:${cid}:${path}`,
    (signal) => apiFetch(
      "GET",
      `/collections/${encodeURIComponent(cid)}/docs?path=${encodeURIComponent(path)}`,
      null,
      { signal },
    ),
    { pollMs: null },
  );

  // The last body and title this pane seeded the editor with: a re-read
  // (the save refetch, an agent's write, the tab-wake refetch) re-seeds
  // only when the path changed or the editor still holds exactly what was
  // seeded. A re-read whose value equals the editor's is in sync (the
  // save's own refetch lands this way) and becomes the new seed. An
  // unsaved edit - body or title - is the operator's and the pane keeps
  // it (UI-M3).
  const seeded = React.useRef({ path: null, body: null, title: null });

  React.useEffect(() => {
    if (doc.data) {
      const body = doc.data.body ?? "";
      const newTitle = doc.data.document?.title || "";
      const seedBody = path !== seeded.current.path
        || draft === seeded.current.body
        || draft === body;
      const seedTitle = path !== seeded.current.path
        || title === seeded.current.title
        || title === newTitle;
      if (seedBody) {
        setDraft(body);
        seeded.current.body = body;
      }
      if (seedTitle) {
        setTitle(newTitle);
        seeded.current.title = newTitle;
      }
      seeded.current.path = path;
    }
  }, [doc.data, path]);

  if (doc.error) {
    return (
      <Banner kind="error" title="Could not read document">
        {String(doc.error.detail || doc.error.message || doc.error)}
      </Banner>
    );
  }
  if (!doc.data) return <div className="muted">Loading…</div>;

  const body = doc.data.body ?? "";
  const looksMarkdown = body.startsWith("#") || /(^|\n)(#{1,6} |\* |- |\d+\. |```)/.test(body);

  const save = async () => {
    setBusy(true);
    try {
      await apiFetch(
        "PATCH",
        `/collections/${encodeURIComponent(cid)}/docs?path=${encodeURIComponent(path)}`,
        { body: draft, title: title || null },
      );
      // The cache still holds the pre-save body; bring it to the saved
      // body now so a later wake refetch lands nothing new.
      doc.refetch();
      pushToast && pushToast({
        kind: "success", title: "Document saved", detail: path,
      });
      onChanged && onChanged();
    } catch (err) {
      pushToast && pushToast({
        kind: "error", title: "Save failed",
        detail: err?.detail || err?.message,
      });
    } finally {
      setBusy(false);
    }
  };

  const remove = async () => {
    const kids = (doc.data.children || []).length;
    const msg = kids
      ? `Delete ${path} and its ${kids} descendant document(s)?`
      : `Delete ${path}?`;
    // The themed dialog, not the browser's. Every destructive action in
    // this console routes through ConfirmHost; a native confirm() is a
    // modal the app cannot style, cannot test and, in a headless
    // browser, is dismissed for it, so the delete silently did nothing.
    const ok = await window.confirmDialog({
      title: "Delete document", message: msg,
      confirmLabel: "Delete", danger: true,
    });
    if (!ok) return;
    setBusy(true);
    try {
      await apiFetch(
        "DELETE",
        `/collections/${encodeURIComponent(cid)}/docs?path=${encodeURIComponent(path)}`
        + `&recursive=${kids ? "true" : "false"}`,
      );
      pushToast && pushToast({
        kind: "success", title: "Document deleted", detail: path,
      });
      onSelect(null);
      onChanged && onChanged();
    } catch (err) {
      pushToast && pushToast({
        kind: "error", title: "Delete failed",
        detail: err?.detail || err?.message,
      });
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="col" style={{ gap: 12, minWidth: 0 }}>
      <div className="row" style={{ justifyContent: "space-between", alignItems: "center" }}>
        <div className="col" style={{ gap: 2, minWidth: 0 }}>
          <div className="mono text-sm muted">{path}</div>
          {readOnly ? (
            <div className="row" style={{ gap: 6, alignItems: "center" }}>
              <Icon name="lock" />
              <span className="muted text-sm">{KN_SYSTEM_NOTE}</span>
            </div>
          ) : null}
        </div>
        {/* ACL-P3-T7: the writes stay drawn at a read level - disabled, with
            the reason as their words - instead of vanishing. */}
        <div className="row" style={{ gap: 6 }}>
          <Btn
            icon="plus" kind="ghost" data-testid="kn-doc-new-child" disabled={ro}
            title={ro ? (readOnly ? KN_SYSTEM_NOTE : KN_RO_NOTE) : "Create a child document"}
            onClick={() => setChildOpen(true)}
          >
            New child
          </Btn>
          <Btn
            icon="move" kind="ghost" data-testid="kn-doc-move" disabled={ro}
            title={ro ? (readOnly ? KN_SYSTEM_NOTE : KN_RO_NOTE) : "Move this document"}
            onClick={() => setMoveOpen(true)}
          >
            Move
          </Btn>
          <Btn
            icon="trash" kind="ghost" data-testid="kn-doc-delete" onClick={remove}
            disabled={busy || ro}
            title={ro ? (readOnly ? KN_SYSTEM_NOTE : KN_RO_NOTE) : "Delete this document"}
          >
            Delete
          </Btn>
          <Btn
            icon="check" data-testid="kn-doc-save" onClick={save}
            disabled={busy || ro}
            title={ro ? (readOnly ? KN_SYSTEM_NOTE : KN_RO_NOTE) : "Save this document"}
          >
            Save
          </Btn>
        </div>
      </div>

      {readOnly ? (
        <div className="kn-doc-body">
          {/* renderMarkdown returns React children, not an HTML string: an
              __html of the array stringifies to "[object Object]". */}
          {looksMarkdown && window.renderMarkdown
            ? <div>{window.renderMarkdown(body)}</div>
            : <pre className="mono">{body}</pre>}
        </div>
      ) : (
        <>
          <input
            className="input"
            data-testid="kn-doc-title"
            value={title}
            placeholder="Title (defaults to the slug)"
            onChange={(e) => setTitle(e.target.value)}
            disabled={ro && !readOnly}
            title={ro && !readOnly ? KN_RO_NOTE : undefined}
          />
          <textarea
            className="input mono"
            style={{ minHeight: 320 }}
            data-testid="kn-doc-body"
            value={draft ?? ""}
            onChange={(e) => setDraft(e.target.value)}
            disabled={ro && !readOnly}
          />
        </>
      )}

      {doc.data.children?.length ? (
        <div className="col" style={{ gap: 4 }}>
          <div className="muted text-sm">Children</div>
          {doc.data.children.map((c) => (
            <a key={c.path} className="mono text-sm" onClick={() => onSelect(c.path)}>
              {c.title || c.slug}
            </a>
          ))}
        </div>
      ) : null}

      {childOpen ? (
        <KN_NewDocumentModal
          collection={collection}
          parent={path}
          pushToast={pushToast}
          onClose={() => setChildOpen(false)}
          onCreated={(p) => { setChildOpen(false); onChanged && onChanged(); onSelect(p); }}
        />
      ) : null}
      {moveOpen ? (
        <KN_MoveModal
          collection={collection}
          path={path}
          pushToast={pushToast}
          onClose={() => setMoveOpen(false)}
          onMoved={(p) => { setMoveOpen(false); onChanged && onChanged(); onSelect(p); }}
        />
      ) : null}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Modals: new document, move, import
// ---------------------------------------------------------------------------

function KN_NewDocumentModal({ collection, parent, pushToast, onClose, onCreated }) {
  const { apiFetch } = window.primerApi;
  const [slug, setSlug] = React.useState("");
  const [title, setTitle] = React.useState("");
  const [body, setBody] = React.useState("");
  const [busy, setBusy] = React.useState(false);

  const submit = async () => {
    setBusy(true);
    try {
      const res = await apiFetch(
        "POST",
        `/collections/${encodeURIComponent(collection.id)}/docs`,
        { parent: parent || "", slug, title: title || null, body },
      );
      pushToast && pushToast({
        kind: "success", title: "Document created", detail: res.document.path,
      });
      onCreated(res.document.path);
    } catch (err) {
      pushToast && pushToast({
        kind: "error", title: "Create failed",
        detail: err?.detail || err?.message,
      });
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal title="New document" onClose={onClose}>
      <div className="col" style={{ gap: 10 }}>
        <div className="muted text-sm">
          Under <span className="mono">{parent || "(root)"}</span>
        </div>
        <input
          className="input mono"
          placeholder="slug (lowercase letters, digits, hyphens)"
          value={slug}
          onChange={(e) => setSlug(e.target.value)}
        />
        <input
          className="input"
          placeholder="Title (optional)"
          value={title}
          onChange={(e) => setTitle(e.target.value)}
        />
        <textarea
          className="input mono"
          style={{ minHeight: 200 }}
          placeholder="# Body"
          value={body}
          onChange={(e) => setBody(e.target.value)}
        />
        <div className="row" style={{ justifyContent: "flex-end", gap: 6 }}>
          <Btn kind="ghost" onClick={onClose}>Cancel</Btn>
          <Btn onClick={submit} disabled={busy || !slug}>Create</Btn>
        </div>
      </div>
    </Modal>
  );
}

function KN_MoveModal({ collection, path, pushToast, onClose, onMoved }) {
  const { apiFetch } = window.primerApi;
  const [newParent, setNewParent] = React.useState("");
  const [newSlug, setNewSlug] = React.useState("");
  const [busy, setBusy] = React.useState(false);

  const submit = async () => {
    setBusy(true);
    try {
      const res = await apiFetch(
        "POST",
        `/collections/${encodeURIComponent(collection.id)}/docs/move`,
        { path, new_parent: newParent, new_slug: newSlug || null },
      );
      pushToast && pushToast({
        kind: "success", title: "Document moved", detail: res.document.path,
      });
      onMoved(res.document.path);
    } catch (err) {
      pushToast && pushToast({
        kind: "error", title: "Move failed",
        detail: err?.detail || err?.message,
      });
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal title={`Move ${path}`} onClose={onClose}>
      <div className="col" style={{ gap: 10 }}>
        <input
          className="input mono"
          placeholder="New parent path ('' = root)"
          value={newParent}
          onChange={(e) => setNewParent(e.target.value)}
        />
        <input
          className="input mono"
          placeholder="New slug (optional)"
          value={newSlug}
          onChange={(e) => setNewSlug(e.target.value)}
        />
        <div className="muted text-sm">
          The subtree moves with it and document ids are preserved.
        </div>
        <div className="row" style={{ justifyContent: "flex-end", gap: 6 }}>
          <Btn kind="ghost" onClick={onClose}>Cancel</Btn>
          <Btn onClick={submit} disabled={busy}>Move</Btn>
        </div>
      </div>
    </Modal>
  );
}

function KN_ImportModal({ collection, pushToast, onClose, onDone }) {
  const { apiFetch } = window.primerApi;
  const [parent, setParent] = React.useState("");
  const [conflict, setConflict] = React.useState("fail");
  const [report, setReport] = React.useState(null);
  const [busy, setBusy] = React.useState(false);
  const fileRef = React.useRef(null);

  const submit = async () => {
    const file = fileRef.current?.files?.[0];
    if (!file) return;
    setBusy(true);
    try {
      const form = new FormData();
      form.append("file", file);
      const res = await apiFetch(
        "POST",
        `/collections/${encodeURIComponent(collection.id)}/import`
        + `?parent=${encodeURIComponent(parent)}&conflict=${conflict}`,
        form,
      );
      setReport(res);
      onDone && onDone();
    } catch (err) {
      pushToast && pushToast({
        kind: "error", title: "Import failed",
        detail: err?.detail || err?.message,
      });
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal title="Import a zip archive" onClose={onClose}>
      <div className="col" style={{ gap: 10 }}>
        <input type="file" accept=".zip,application/zip" ref={fileRef} />
        <input
          className="input mono"
          placeholder="Import under (blank = root)"
          value={parent}
          onChange={(e) => setParent(e.target.value)}
        />
        <select className="input" value={conflict} onChange={(e) => setConflict(e.target.value)}>
          <option value="fail">On conflict: fail</option>
          <option value="skip">On conflict: skip</option>
          <option value="overwrite">On conflict: overwrite</option>
        </select>
        {report ? (
          <div className="col" style={{ gap: 4 }}>
            <div className="text-sm">Created {report.created.length}, skipped {report.skipped.length}, overwritten {report.overwritten.length}</div>
            {report.rejected?.length ? (
              <div className="col" style={{ gap: 2 }}>
                <div className="muted text-sm">Rejected</div>
                {report.rejected.map((r) => (
                  <div key={r.file} className="mono text-sm">{r.file}: {r.reason}</div>
                ))}
              </div>
            ) : null}
          </div>
        ) : null}
        <div className="row" style={{ justifyContent: "flex-end", gap: 6 }}>
          <Btn kind="ghost" onClick={onClose}>Close</Btn>
          <Btn onClick={submit} disabled={busy}>Import</Btn>
        </div>
      </div>
    </Modal>
  );
}

// ---------------------------------------------------------------------------
// Grep
// ---------------------------------------------------------------------------

function KN_GrepBox({ collection, onJump }) {
  const { apiFetch } = window.primerApi;
  const [q, setQ] = React.useState("");
  const [pathPrefix, setPathPrefix] = React.useState("");
  const [res, setRes] = React.useState(null);
  const [grepError, setGrepError] = React.useState(null);
  const [busy, setBusy] = React.useState(false);

  const run = async () => {
    if (!q) return;
    setBusy(true);
    setGrepError(null);
    try {
      const out = await apiFetch(
        "GET",
        `/collections/${encodeURIComponent(collection.id)}/grep`
        + `?q=${encodeURIComponent(q)}`
        + (pathPrefix ? `&path_prefix=${encodeURIComponent(pathPrefix)}` : ""),
      );
      setRes(out);
    } catch (err) {
      // A 400 (an invalid regex) clears the previous hits and says why,
      // instead of leaving them up with no error state (UI-L6).
      setRes(null);
      setGrepError(window.primerApi.readRefusal(err).message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="col" style={{ gap: 6 }}>
      <div className="row" style={{ gap: 6 }}>
        <input
          className="input mono"
          placeholder="grep (regex)"
          data-testid="kn-grep-input"
          value={q}
          onChange={(e) => setQ(e.target.value)}
          onKeyDown={(e) => { if (e.key === "Enter") run(); }}
        />
        <input
          className="input mono"
          style={{ maxWidth: 180 }}
          placeholder="path prefix"
          value={pathPrefix}
          onChange={(e) => setPathPrefix(e.target.value)}
        />
        <Btn icon="search" onClick={run} disabled={busy} data-testid="kn-grep-run">Grep</Btn>
      </div>
      {grepError ? (
        <div className="text-sm" data-testid="kn-grep-error"
             style={{ color: "var(--red)" }}>
          {grepError}
        </div>
      ) : null}
      {res ? (
        <div className="col" style={{ gap: 2 }}>
          {res.hits.length === 0 ? <div className="muted text-sm">No matches.</div> : null}
          {res.hits.map((h) => (
            <a
              key={`${h.path}:${h.line}`}
              className="mono text-sm"
              data-testid="kn-grep-hit"
              onClick={() => onJump(h.path, h.line)}
            >
              {h.path}:{h.line}, {h.excerpt}
            </a>
          ))}
          {res.truncated ? (
            <div className="muted text-sm">Results truncated; narrow the pattern.</div>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Search ladder + indexing strip
// ---------------------------------------------------------------------------

// uiv2 Wave 2: presentational only. The mockup shows 5 selectable-
// looking chips (auto/semantic/fulltext/literal/regex), but only two
// are REAL, independently switchable backend paths today: semantic
// search (opt-in, PUT /collections/{id}/search) and grep (regex or a
// literal pattern - the SAME endpoint, just a different query, not two
// distinct modes). No server-side "fulltext" or "auto" concept exists
// (grepped primer/api/routers/collections.py - no such route/param) -
// these chips are not clickable and do not claim to switch anything;
// they show which tier is CURRENTLY active (semantic once ready, else
// the always-available grep tier - "documents stay greppable regardless
// of indexing state"), using the mockup's own vocabulary without
// inventing a mode-switch that doesn't exist server-side. Flagged in
// the PR body.
function KN_SearchLadder({ activeRung }) {
  const rungs = ["auto", "semantic", "fulltext", "literal", "regex"];
  return (
    <div className="row" style={{ gap: 6, flexWrap: "wrap" }} data-testid="kn-search-ladder">
      <span className="muted text-sm" style={{ marginRight: 2 }}>search ladder</span>
      {rungs.map((r) => (
        <span key={r}
          className={"chip" + (r === activeRung ? " active" : "")}
          style={{ pointerEvents: "none" }}
          data-testid={`kn-ladder-${r}`}>
          {r}
        </span>
      ))}
    </div>
  );
}

// uiv2 Wave 2 (a-9/a-10): re-homed from a standalone "Semantic search"
// block below the tree into the top-of-overlay indexing strip the
// mockup specs - same fetch/enable/disable logic KN_SearchSettings
// always had, restyled into the strip layout with the ladder beside it.
// The enablement form (a real, must-not-drop capability per the delta)
// folds into the strip's own disabled-state branch rather than living
// as a separate section.
// Background search indexing: the search-status fetch polls at this cadence
// (ms, or null for no polling) driven by the FETCHED search state - 1 s
// while a backfill runs, silent at every other state, so a screen opened
// mid-run shows live progress without anyone enabling anything.
function KN_searchPollMs(state) {
  return state === "indexing" ? 1000 : null;
}

function KN_IndexingStrip({ collection, status, embedProviders, sspProviders, pushToast, onChanged, ro, ownerOnly }) {
  const { apiFetch, useCapabilities, capabilityHint } = window.primerApi;
  const caps = useCapabilities();
  const cid = collection.id;
  const [embedder, setEmbedder] = React.useState("");
  const [model, setModel] = React.useState("");
  const [ssp, setSsp] = React.useState("");
  const [busy, setBusy] = React.useState(false);

  const enable = async () => {
    setBusy(true);
    try {
      await apiFetch("PUT", `/collections/${encodeURIComponent(cid)}/search`, {
        embedder: { provider_id: embedder, model },
        vector_store_provider_id: ssp,
      });
      pushToast && pushToast({
        kind: "success",
        title: "Search enabled",
        detail: "Indexing runs in the background; the strip follows its progress.",
      });
      onChanged && onChanged();
    } catch (err) {
      pushToast && pushToast({
        kind: "error",
        title: "Could not enable search",
        detail: err?.detail || err?.message,
      });
    } finally {
      setBusy(false);
    }
  };

  const disable = async () => {
    setBusy(true);
    try {
      await apiFetch("DELETE", `/collections/${encodeURIComponent(cid)}/search`);
      onChanged && onChanged();
    } finally {
      setBusy(false);
    }
  };

  // G10-5: the server's own documented recovery for a failed backfill - the partial index stays
  // and re-issuing the same PUT retries. Re-issue it with the collection's CURRENT search config
  // (it is on the same row), not the disabled-state form, which is empty in the error branch.
  const retry = async () => {
    setBusy(true);
    try {
      await apiFetch("PUT", `/collections/${encodeURIComponent(cid)}/search`, {
        embedder: collection.search.embedder,
        vector_store_provider_id: collection.search.vector_store_provider_id,
      });
      pushToast && pushToast({ kind: "success", title: "Indexing re-issued" });
      onChanged && onChanged();
    } catch (err) {
      pushToast && pushToast({
        kind: "error",
        title: "Could not retry indexing",
        detail: err?.detail || err?.message,
      });
    } finally {
      setBusy(false);
    }
  };

  const st = status.data;
  const ready = st?.state === "ready";
  const activeRung = ready ? "semantic" : "regex";
  const embedRows = embedProviders?.data?.items ?? [];
  const sspRows = sspProviders?.data?.items ?? [];
  // An embedded (lance) vector store needs the extra installed on the
  // server; picking one that is missing fails at enable time with a 409
  // naming it, so say so at the point of choice instead.
  const selectedSspRow = sspRows.find((p) => p.id === ssp);
  // ACL-P3-T7: the search toggle is an owner write (access P3, decision 4) -
  // drawn at every level, disabled at read and at full with the reason.
  const selectedSspMissing =
    !!selectedSspRow &&
    selectedSspRow.provider === "lance" &&
    caps.data?.extras?.lance === false;

  return (
    <div className="col" style={{ gap: 8, padding: "10px 14px", borderBottom: "1px solid var(--border)" }}
      data-testid="kn-indexing-strip">
      <div className="row" style={{ gap: 10, alignItems: "center", justifyContent: "space-between", flexWrap: "wrap" }}>
        <div className="row" style={{ gap: 8, alignItems: "center" }}>
          <span className="muted text-sm" style={{ fontSize: 11}}>
            Semantic indexing
          </span>
          {st ? <StatusPill status={ready ? "ok" : st.state === "error" ? "error" : st.state === "indexing" ? "running" : "paused"} /> : null}
          <span className="mono text-sm">
            {st ? st.state : "…"}
            {st && st.state !== "disabled" ? `, ${st.documents_indexed}/${st.documents_total} docs` : ""}
          </span>
        </div>
        <KN_SearchLadder activeRung={activeRung} />
      </div>

      {st?.state === "error" ? (
        <div className="col" style={{ gap: 6 }}>
          <Banner kind="error" title="Indexing failed">
            Re-issuing the same request retries; the partial index stays. {st.error}
          </Banner>
          <Btn size="sm" busy={busy} onClick={retry}>Retry</Btn>
        </div>
      ) : null}

      {st?.state === "disabled" ? (
        <div className="col" style={{ gap: 6 }}>
          <div className="muted text-sm">
            Grep and the document tree work without this. Enable it for
            meaning-based search.
          </div>
          {embedRows.length === 0 || sspRows.length === 0 ? (
            <Banner kind="info" title="Providers required">
              Register an embedding provider and a semantic search provider
              first; enabling without them returns a conflict naming the
              missing id.
            </Banner>
          ) : null}
          <select className="input" value={embedder} onChange={(e) => setEmbedder(e.target.value)}>
            <option value="">Embedding provider…</option>
            {embedRows.map((p) => <option key={p.id} value={p.id}>{p.id}</option>)}
          </select>
          <PR_PagedNote list={embedProviders?.data} noun="embedding providers" testid="kn-embed-note" />
          <input
            className="input mono"
            placeholder="Embedding model"
            value={model}
            onChange={(e) => setModel(e.target.value)}
          />
          <select className="input" value={ssp} onChange={(e) => setSsp(e.target.value)}>
            <option value="">Vector store…</option>
            {sspRows.map((p) => <option key={p.id} value={p.id}>{p.id}</option>)}
          </select>
          <PR_PagedNote list={sspProviders?.data} noun="vector stores" testid="kn-ssp-note" />
          {selectedSspMissing ? (
            <div className="field-help" style={{ color: "var(--amber)" }}
              data-capability-hint="lance">
              {capabilityHint("lance")}
            </div>
          ) : null}
          <Btn
            size="sm"
            data-testid="kn-search-enable"
            onClick={enable}
            disabled={busy || !embedder || !model || !ssp || ro || ownerOnly}
            title={ro ? KN_RO_NOTE : ownerOnly ? KN_OWNER_NOTE : "Enable meaning-based search"}
          >
            Enable search
          </Btn>
        </div>
      ) : (
        <Btn
          kind="ghost"
          size="sm"
          data-testid="kn-search-disable"
          onClick={disable}
          disabled={busy || ro || ownerOnly}
          title={ro ? KN_RO_NOTE : ownerOnly ? KN_OWNER_NOTE : "Disable meaning-based search"}
        >
          Disable search
        </Btn>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Collection detail
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// Git source panel (spec 3.1/3.2)
// ---------------------------------------------------------------------------

// A git-backed collection's source panel: where its documents come from (the
// repository, the branch, the folder), the last sync (commit, when, status,
// a failure's message), and - on a writable source - the local edits waiting
// to be pushed. "Fetch now" runs one sync inline (POST /collections/{id}/sync;
// a sync already running answers 409, surfaced as a toast). Push commits the
// pending documents (POST /collections/{id}/push); a non-fast-forward is a
// conflict that asks for a sync first.
function KN_SourcePanel({ cid, collection, pushToast, onChanged }) {
  const { apiFetch } = window.primerApi;
  // The row the panel shows: seeded from the prop (the list row, or the create
  // response - which already carries the post-sync state), replaced by the freshest
  // row a mount refetch, sync or push answers with (the opened row can be stale:
  // a scheduled sync may have landed after the page opened).
  const [row, setRow] = React.useState(collection);
  const [busy, setBusy] = React.useState(false);
  const [message, setMessage] = React.useState("");

  React.useEffect(() => {
    let alive = true;
    apiFetch("GET", `/collections/${encodeURIComponent(cid)}`, null)
      .then((fresh) => { if (alive) setRow(fresh); })
      .catch(() => {}); // the opened row stays; the doors toast their own errors
    return () => { alive = false; };
  }, [cid]);

  const source = (row && row.source) || (collection && collection.source);
  if (!source) return null;
  const state = source.state || {};
  const writable = !!source.writable;
  const pending = state.pending_changes || 0;

  const toastDetail = (err) => (
    window.primerApi.readRefusal
      ? window.primerApi.readRefusal(err, err && err.message).message
      : ((err && (err.detail || err.message)) || "refused")
  );

  const syncNow = async () => {
    setBusy(true);
    try {
      const res = await apiFetch("POST", `/collections/${encodeURIComponent(cid)}/sync`, null);
      if (res && res.collection) setRow(res.collection);
      const r = (res && res.report) || {};
      pushToast && pushToast({
        kind: "success", title: "Synced",
        detail: `${(r.created || []).length} created, ${(r.updated || []).length} updated, ${(r.deleted || []).length} deleted`,
      });
      onChanged && onChanged();
    } catch (err) {
      pushToast && pushToast({ kind: "error", title: "Sync failed", detail: toastDetail(err) });
    } finally {
      setBusy(false);
    }
  };

  const push = async () => {
    setBusy(true);
    try {
      const res = await apiFetch(
        "POST", `/collections/${encodeURIComponent(cid)}/push`,
        message.trim() !== "" ? { message: message.trim() } : null,
      );
      if (res && res.collection) setRow(res.collection);
      const detail = (res && res.commit ? String(res.commit).slice(0, 12) : null)
        || (res && res.pr && res.pr.html_url ? res.pr.html_url : null)
        || (res && res.manual)
        || "nothing to push";
      pushToast && pushToast({ kind: "success", title: "Pushed", detail });
      // The box served its push; the next round of edits gets a fresh message.
      setMessage("");
      onChanged && onChanged();
    } catch (err) {
      pushToast && pushToast({ kind: "error", title: "Push failed", detail: toastDetail(err) });
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="col" style={{ gap: 6, padding: "12px 16px 0" }} data-testid="kn-source-panel">
      <div className="row" style={{ gap: 8, flexWrap: "wrap", alignItems: "center" }}>
        <span className="mono muted text-sm" title={source.url} data-testid="kn-source-url">
          git: {source.url}
        </span>
        {source.branch ? <span className="muted text-sm">{source.branch}</span> : null}
        {source.subdir ? <span className="muted text-sm">/ {source.subdir}</span> : null}
        <StatusPill
          status={state.status === "error" ? "error" : state.status === "syncing" ? "paused" : "ok"}
        />
        <span className="muted text-sm" data-testid="kn-source-status">{state.status || "idle"}</span>
        {state.last_commit ? (
          <span className="mono muted text-sm" data-testid="kn-source-commit">
            at {String(state.last_commit).slice(0, 8)}
          </span>
        ) : null}
        {state.last_synced_at ? (
          <span className="muted text-sm">
            · {relativeTime((Date.now() - new Date(state.last_synced_at).getTime()) / 1000)}
          </span>
        ) : null}
        <Btn kind="ghost" size="sm" data-testid="kn-source-fetch" busy={busy} onClick={syncNow}>
          Fetch now
        </Btn>
      </div>
      {state.error ? (
        <div className="muted text-sm" data-testid="kn-source-error">{state.error}</div>
      ) : null}
      {writable ? (
        <div className="row" style={{ gap: 8, alignItems: "center", flexWrap: "wrap" }}>
          <span className="muted text-sm" data-testid="kn-source-pending">
            {pending > 0
              ? `${pending} local change${pending === 1 ? "" : "s"} waiting to push`
              : "No pending changes"}
          </span>
          <input
            className="input"
            aria-label="Push commit message"
            data-testid="kn-push-message"
            placeholder="Commit message (optional)"
            value={message}
            onChange={(e) => setMessage(e.target.value)}
          />
          <Btn data-testid="kn-source-push" busy={busy} onClick={push}>
            Push
          </Btn>
        </div>
      ) : null}
    </div>
  );
}

function KN_CollectionDetail({ collection, embedProviders, sspProviders, cerProviders, pushToast, onBack }) {
  const { useResource, apiFetch } = window.primerApi;
  const [expanded, setExpanded] = React.useState({});
  const [selectedPath, setSelectedPath] = React.useState(null);
  const [reloadKey, setReloadKey] = React.useState(0);
  const [importOpen, setImportOpen] = React.useState(false);
  const [rootNewOpen, setRootNewOpen] = React.useState(false);
  const readOnly = !!collection.system;
  const cid = collection.id;

  // ACL-P3-T7: the viewer's level on the collection (GET /collections/{id}/access,
  // the same read nv-shell takes for the open workspace): at read the document
  // writes stay drawn but disabled, at full the search toggle and the delete
  // lose to the owner, at owner everything stays live.
  const access = useResource(
    "collection-access:" + cid,
    (signal) => apiFetch("GET", `/collections/${encodeURIComponent(cid)}/access`, null, { signal }),
    { pollMs: null, deps: [cid] },
  );
  const gates = KN_writeGates(access.data?.your_level, collection.system, collection.source && !collection.source.writable);

  // The Share dialog (the footer's Share button or the palette's
  // entity.share verb).
  const [shareOpen, setShareOpen] = window.SHR_useShareOpen();

  // Lifted from the old KN_SearchSettings (uiv2 Wave 2): the header
  // facts row needs the same search-status fetch the indexing strip
  // does, so it is fetched once here and threaded to both rather than
  // each fetching its own copy.
  // Background search indexing: the enable PUT answers at once with the
  // indexing state, so this fetch polls fast while a run goes and stops at
  // ready or error (KN_searchPollMs near the strip).
  const [searchPollMs, setSearchPollMs] = React.useState(null);
  const status = useResource(
    `kn:search-status:${cid}:${reloadKey}`,
    (signal) => apiFetch("GET", `/collections/${encodeURIComponent(cid)}/search`, null, { signal }),
    { pollMs: searchPollMs },
  );
  const st = status.data;
  React.useEffect(() => {
    const next = KN_searchPollMs(st?.state);
    if (next !== searchPollMs) setSearchPollMs(next);
  }, [st?.state, searchPollMs]);

  const toggle = (path) =>
    setExpanded((cur) => ({ ...cur, [path]: !cur[path] }));
  const bump = () => setReloadKey((k) => k + 1);

  const jump = (path) => {
    setSelectedPath(path);
    const parts = path.split("/");
    const opens = {};
    for (let i = 1; i < parts.length; i += 1) {
      opens[parts.slice(0, i).join("/")] = true;
    }
    setExpanded((cur) => ({ ...cur, ...opens }));
  };

  // G10-6: the console had create/read/update but no collection-level delete (the server has
  // DELETE /collections/{id}; the system delete_collection tool covered agent-driven installs).
  // System collections do not render it (the whole footer is the read-only branch); the server's
  // 403/409/502 answers already carry the operator-facing detail, surfaced on refusal.
  const [busyDel, setBusyDel] = React.useState(false);

  const removeCollection = async () => {
    const ok = await window.confirmDialog({
      title: "Delete collection",
      message: `Delete ${cid} and everything in it (documents, content, vectors)?`,
      confirmLabel: "Delete", danger: true,
    });
    if (!ok) return;
    setBusyDel(true);
    try {
      await apiFetch("DELETE", `/collections/${encodeURIComponent(cid)}`);
      pushToast && pushToast({ kind: "success", title: "Collection deleted", detail: cid });
      onBack && onBack();
    } catch (err) {
      pushToast && pushToast({
        kind: "error", title: "Could not delete collection",
        detail: window.primerApi.readRefusal
          ? window.primerApi.readRefusal(err, err && err.message).message
          : (err && err.message),
      });
    } finally {
      setBusyDel(false);
    }
  };

  // ACL-P6-T3: the marker row of the detail header (the collection's own
  // access). Unconditional hooks: a missing access block draws nothing.
  const con = (typeof NV_useConsole === "function") ? NV_useConsole() : null;
  const meId = (con && con.viewer && (con.viewer.user_id || con.viewer.id)) || null;
  const ownerIds = ((collection && collection.access && collection.access.owners) || []);
  const ownerNames = window.SHR_useUserNames(ownerIds);

  // uiv2 Wave 2 ("Collection — {name}" header row, type/state/doc-count
  // facts inline, Import zip + close): doc count is only shown when the
  // search-status fetch actually serves one (documents_total, once
  // search is configured) - a collection with search disabled has no
  // cheap accurate total-document count available (the tree endpoint is
  // one level at a time), so it is omitted rather than guessed.
  const title = (
    <h1 className="page-title" style={{ font: "inherit", margin: 0, display: "inline" }}>
      Collection: {cid}
      <span className="pc-modal-chip mono text-sm muted" style={{ marginLeft: 10, marginBottom: 0, verticalAlign: "middle" }}>
        {readOnly ? "read-only" : st ? (st.state === "ready" ? "semantic" : st.state) : "…"}
      </span>
      <span data-testid="collection-access-markers" style={{ marginLeft: 10, display: "inline-flex", gap: 6, verticalAlign: "middle" }}>
        <SHR_AccessMarkers access={collection.access} me={meId} names={ownerNames} />
      </span>
      {st && st.state !== "disabled" ? (
        <span className="muted text-sm" style={{ marginLeft: 8 }}>{st.documents_total} documents</span>
      ) : null}
    </h1>
  );

  return (
    <Modal
      title={title}
      width={860}
      onClose={onBack}
      footer={
        <>
          <Btn
            kind="ghost"
            icon="send"
            data-testid="collection-share"
            data-verb="entity.share"
            onClick={() => setShareOpen(true)}
          >
            Share
          </Btn>
          <Btn
            kind="ghost"
            icon="upload"
            data-testid="kn-import-zip"
            disabled={gates.ro}
            title={gates.ro ? KN_RO_NOTE : "Import a zip of documents"}
            onClick={() => setImportOpen(true)}
          >
            Import zip
          </Btn>
          <Btn
            icon="plus"
            data-testid="kn-new-document"
            disabled={gates.ro}
            title={gates.ro ? KN_RO_NOTE : "Create a document at the root"}
            onClick={() => setRootNewOpen(true)}
          >
            New document
          </Btn>
          <Btn
            kind="ghost"
            data-testid="kn-delete-collection"
            busy={busyDel}
            disabled={gates.ro || gates.ownerOnly}
            title={gates.ro ? KN_RO_NOTE : gates.ownerOnly ? KN_OWNER_NOTE : "Delete this collection"}
            onClick={removeCollection}
          >
            Delete
          </Btn>
        </>
      }
    >
      <div className="col" style={{ gap: 0, margin: "-16px" }}>
        {/* Mobile-only (@media max-width: 639px in styles.css) - Modal's
            own mobile variant is a bottom sheet with just a bare ×
            close; this names where "back" actually goes, same as
            before this wave's desktop reconciliation. */}
        <a className="knowledge-mobile-back" onClick={onBack}>
          <Icon name="chevron-left" /> Collections
        </a>
        {collection.source ? (
          <KN_SourcePanel
            cid={cid}
            collection={collection}
            pushToast={pushToast}
            onChanged={bump}
          />
        ) : null}
        <KN_IndexingStrip
          collection={collection}
          status={status}
          embedProviders={embedProviders}
          sspProviders={sspProviders}
          pushToast={pushToast}
          onChanged={bump}
          ro={gates.ro}
          ownerOnly={gates.ownerOnly}
        />
        <div className="row" style={{ gap: 16, alignItems: "flex-start", padding: "14px 16px 16px" }}>
          <div className="col kn-tree" style={{ minWidth: 240, maxWidth: 320, gap: 8 }}>
            {/* uiv2 Wave 2 (a-9, re-homed not deleted): the grep bar now
                lives at the top of the tree column, matching the
                delta's own suggested home - documents stay greppable
                regardless of indexing state, so this control belongs
                beside the tree it jumps within, not floating above the
                whole overlay. */}
            <KN_GrepBox collection={collection} onJump={jump} />
            <KN_Tree
              cid={cid}
              parent=""
              depth={0}
              expanded={expanded}
              toggle={toggle}
              selectedPath={selectedPath}
              onSelect={setSelectedPath}
              reloadKey={reloadKey}
            />
          </div>
          <div className="col" style={{ flex: 1, minWidth: 0 }}>
            {selectedPath ? (
              <KN_DocumentPane
                collection={collection}
                path={selectedPath}
                readOnly={readOnly}
                ro={gates.ro}
                pushToast={pushToast}
                onChanged={bump}
                onSelect={setSelectedPath}
              />
            ) : (
              <KN_EmptyState
                ico="book"
                head="Select a document"
                sub="Pick a node on the left, or grep to jump straight to a line."
              />
            )}
          </div>
        </div>
      </div>

      {importOpen ? (
        <KN_ImportModal
          collection={collection}
          pushToast={pushToast}
          onClose={() => setImportOpen(false)}
          onDone={bump}
        />
      ) : null}
      {rootNewOpen ? (
        <KN_NewDocumentModal
          collection={collection}
          parent=""
          pushToast={pushToast}
          onClose={() => setRootNewOpen(false)}
          onCreated={(p) => { setRootNewOpen(false); bump(); setSelectedPath(p); }}
        />
      ) : null}
      {shareOpen && (
        <SHR_ShareDialog
          plural="collections"
          id={cid}
          title={cid}
          onClose={() => setShareOpen(false)}
        />
      )}
    </Modal>
  );
}

// ---------------------------------------------------------------------------
// New collection
// ---------------------------------------------------------------------------

function KN_NewCollectionModal({ pushToast, onClose, onCreate }) {
  const { apiFetch } = window.primerApi;
  const [id, setId] = React.useState("");
  const [description, setDescription] = React.useState("");
  // "Empty" or "From a git repository" (spec 3.1): the git mode adds the
  // source the first sync runs at create time (its documents mirror the
  // repository tree).
  const [mode, setMode] = React.useState("empty");
  const [url, setUrl] = React.useState("");
  const [branch, setBranch] = React.useState("");
  const [folder, setFolder] = React.useState("");
  const [files, setFiles] = React.useState("**/*.md");
  const [secret, setSecret] = React.useState("");
  const [refresh, setRefresh] = React.useState("");
  const [writable, setWritable] = React.useState(false);
  const [pushMode, setPushMode] = React.useState("direct");
  const [busy, setBusy] = React.useState(false);

  const gitReady = mode !== "git" || url.trim() !== "";

  const submit = async () => {
    setBusy(true);
    try {
      const body = { description };
      if (id) body.id = id;
      if (mode === "git") {
        const src = {
          kind: "git",
          url: url.trim(),
          include: files.split(",").map((s) => s.trim()).filter(Boolean),
          writable,
        };
        if (branch.trim()) src.branch = branch.trim();
        if (folder.trim()) src.subdir = folder.trim();
        if (secret.trim()) src.secret_id = secret.trim();
        const mins = parseInt(refresh, 10);
        if (refresh.trim() !== "" && !Number.isNaN(mins) && mins > 0) src.refresh_minutes = mins;
        if (writable) src.push_mode = pushMode;
        body.source = src;
      }
      const row = await apiFetch("POST", "/collections", body);
      // Say it worked. The four document actions in this file all
      // confirm themselves; creating the COLLECTION they live in said
      // nothing, so the only sign was the view changing underneath you.
      pushToast && pushToast({
        kind: "success", title: "Collection created", detail: row.id,
      });
      // A failing first sync still created the collection (201, status=error):
      // the documents will come from a later sync.
      if (row.source && row.source.state && row.source.state.status === "error") {
        pushToast && pushToast({
          kind: "error", title: "First sync failed",
          detail: (row.source.state && row.source.state.error)
            || "the collection was created without its documents; run a sync from its source panel",
        });
      }
      onCreate(row);
    } catch (err) {
      pushToast && pushToast({
        kind: "error", title: "Create failed",
        detail: err?.detail || err?.message,
      });
    } finally {
      setBusy(false);
    }
  };

  const modeBtn = (m, label, testid) => (
    <Btn
      kind={mode === m ? "primary" : "ghost"}
      data-testid={testid}
      onClick={() => setMode(m)}
    >
      {label}
    </Btn>
  );

  return (
    <Modal title="New collection" onClose={onClose}>
      <div className="col" style={{ gap: 10 }}>
        <div className="row" style={{ gap: 6 }} role="radiogroup" aria-label="Collection kind">
          {modeBtn("empty", "Empty", "kn-create-mode-empty")}
          {modeBtn("git", "From a git repository", "kn-create-mode-git")}
        </div>
        <input
          className="input mono"
          aria-label="Collection id"
          data-testid="kn-create-id"
          placeholder="id (optional)"
          value={id}
          onChange={(e) => setId(e.target.value)}
        />
        <input
          className="input"
          aria-label="Collection description"
          data-testid="kn-create-description"
          placeholder="Description"
          value={description}
          onChange={(e) => setDescription(e.target.value)}
        />
        {mode === "git" ? (
          <div className="col" style={{ gap: 8 }}>
            <input
              className="input mono"
              aria-label="Repository url"
              data-testid="kn-create-url"
              placeholder="Repository url (https://… or a path)"
              value={url}
              onChange={(e) => setUrl(e.target.value)}
            />
            <div className="row" style={{ gap: 8 }}>
              <input
                className="input mono"
                aria-label="Branch"
                data-testid="kn-create-branch"
                placeholder="branch (optional)"
                style={{ flex: 1 }}
                value={branch}
                onChange={(e) => setBranch(e.target.value)}
              />
              <input
                className="input mono"
                aria-label="Folder"
                data-testid="kn-create-folder"
                placeholder="folder (optional)"
                style={{ flex: 1 }}
                value={folder}
                onChange={(e) => setFolder(e.target.value)}
              />
            </div>
            <input
              className="input mono"
              aria-label="File globs"
              data-testid="kn-create-files"
              placeholder="files (comma-separated globs, e.g. **/*.md)"
              value={files}
              onChange={(e) => setFiles(e.target.value)}
            />
            {/* The secrets API is not on this branch yet: a plain secret id field; the picker
                replaces it when the Part 1 surface merges. */}
            <input
              className="input mono"
              aria-label="Secret id"
              data-testid="kn-create-secret"
              placeholder="secret id for the remote (optional)"
              value={secret}
              onChange={(e) => setSecret(e.target.value)}
            />
            <div className="row" style={{ gap: 8, alignItems: "center" }}>
              <label className="muted text-sm" style={{ flex: 1 }}>
                <input
                  type="checkbox"
                  data-testid="kn-create-writable"
                  checked={writable}
                  onChange={(e) => setWritable(e.target.checked)}
                />
                writable (local edits can be pushed back)
              </label>
              <input
                className="input mono"
                aria-label="Refresh minutes"
                data-testid="kn-create-refresh"
                placeholder="refresh minutes (blank = manual only)"
                style={{ width: 180 }}
                value={refresh}
                onChange={(e) => setRefresh(e.target.value)}
              />
            </div>
            {writable ? (
              <div className="row" style={{ gap: 6 }} role="radiogroup" aria-label="Push mode">
                <Btn
                  kind={pushMode === "direct" ? "primary" : "ghost"}
                  data-testid="kn-create-push-direct"
                  onClick={() => setPushMode("direct")}
                >
                  push to the branch
                </Btn>
                <Btn
                  kind={pushMode === "pull_request" ? "primary" : "ghost"}
                  data-testid="kn-create-push-pr"
                  onClick={() => setPushMode("pull_request")}
                >
                  open a pull request
                </Btn>
              </div>
            ) : null}
          </div>
        ) : null}
        <div className="muted text-sm">
          A collection is a wiki of text documents. Semantic search is
          opt-in per collection from its search settings. A git-backed
          collection mirrors its repository: the first sync runs at create,
          and a failing one still creates the collection (you can sync it
          again from its source panel).
        </div>
        <div className="row" style={{ justifyContent: "flex-end", gap: 6 }}>
          <Btn kind="ghost" onClick={onClose}>Cancel</Btn>
          <Btn data-testid="kn-create-submit" onClick={submit} disabled={busy || !description || !gitReady}>Create</Btn>
        </div>
      </div>
    </Modal>
  );
}

// ============================================================================
// Page
// ============================================================================

// 01a08b77: module-scope, NOT React state - see the comment on its read
// site (inside CollectionsPage, below) for why component-local state
// cannot hold this. Keyed by collection id so it survives across
// however many CollectionsPage instances get created/destroyed for
// however many collections get created in one page session; entries
// are deleted once no longer needed (see both call sites below), not
// left to grow unbounded.
const KN_justCreatedCache = {};

// The Platform page hosts KN_NewCollectionModal (ADM-06) and primes this cache
// with the created row before it opens that collection's detail overlay, for
// the same reason CollectionsPage's own onCreate does (see the comment on
// `addressed` below). A row with no id is not stored: never under "undefined".
function KN_rememberJustCreated(row) {
  if (row && row.id) KN_justCreatedCache[row.id] = row;
}

function CollectionsPage({ pushToast, onOpen, onNavigate, selectedId }) {
  const { useResource, useRouter, useViewport, apiFetch, usePagedList, Pager } = window.primerApi;
  const { isMobile } = useViewport();

  // Every provider and every collection, every page of each (PR_fetchAllPages, ui/foundation/api.js).
  const embedProviders = useResource(
    "collections:embedding-providers",
    (signal) => PR_fetchAllPages("/embedding_providers", { signal, apiFetch }),
    { pollMs: null },
  );
  const sspProviders = useResource(
    "collections:ssp",
    (signal) => PR_fetchAllPages("/ssp", { signal, apiFetch }),
    { pollMs: null },
  );
  const cerProviders = useResource(
    "collections:cer-providers",
    (signal) => PR_fetchAllPages("/cross_encoder_providers", { signal, apiFetch }),
    { pollMs: null },
  );

  const [createOpen, setCreateOpen] = React.useState(false);
  const [reloadKey, setReloadKey] = React.useState(0);

  const list = useResource(
    `collections:list:${reloadKey}`,
    (signal) => PR_fetchAllPages("/collections", { signal, apiFetch }),
    { pollMs: null },
  );
  const rows = list.data?.items ?? [];

  // ACL-P6-T3: the marker's viewer + the looked-up owner names (one batched
  // lookup for the page).
  const con = (typeof NV_useConsole === "function") ? NV_useConsole() : null;
  const meId = (con && con.viewer && (con.viewer.user_id || con.viewer.id)) || null;
  const ownerIds = React.useMemo(() => {
    const out = [];
    rows.forEach((c) => {
      ((c.access && c.access.owners) || []).forEach((o) => { if (out.indexOf(o) < 0) out.push(o); });
    });
    return out;
  }, [rows]);
  const ownerNames = window.SHR_useUserNames(ownerIds);

  // A freshly-POSTed row, held only until the list refetch below catches
  // up with it. onCreate bumps reloadKey to pick up the new row for the
  // list view, but useResource keys its cache by reloadKey - a bump mints
  // a BRAND NEW cache entry (data: undefined) rather than refreshing the
  // old one in place, so `rows` collapses to [] for the length of that
  // round trip. Addressing straight into the new row's detail overlay
  // (onCreate does, below) would otherwise show nothing until the GET
  // resolves, racing the Playwright wait in test_u0025 under CI load.
  // The POST response already carries everything KN_CollectionDetail
  // reads directly off `collection` (id, system) - only its OWN separate
  // search-status fetch depends on network, unaffected by this.
  //
  // 01a08b77: this CANNOT be React state local to CollectionsPage (it
  // was, and the flake recurred). nv-overlays.jsx's NV_LegacyOverlay
  // renders CollectionsPage from two STRUCTURALLY DIFFERENT branches
  // depending on whether overlay.id is set (`bypassChrome`: the list
  // view uses the shared wide-sheet chrome, the detail view renders its
  // own complete Modal so two title bars/close buttons don't stack) -
  // proven live (MiniRacer, not inference) that the ROOT element type
  // NV_LegacyOverlay returns differs between the two (NV_OverlayPanel
  // vs a bare div), so React cannot reconcile the old fiber into the
  // new one and remounts CollectionsPage from scratch at EXACTLY the
  // moment onCreate addresses into the just-created row - the local
  // state fallback is destroyed the instant it's needed, on a call it
  // never gets to make. KN_justCreatedCache lives at module scope,
  // outside any component's lifecycle, so it survives that remount.
  const fromList = selectedId ? rows.find((c) => c.id === selectedId) : null;
  const addressed = selectedId ? fromList || KN_justCreatedCache[selectedId] || null : null;
  // Once the list catches up, the cache entry has done its job - drop it
  // (in an effect, not during render) so a long session creating many
  // collections doesn't accumulate them.
  React.useEffect(() => {
    if (fromList && selectedId) delete KN_justCreatedCache[selectedId];
  }, [fromList, selectedId]);

  // Which collection is open is ADDRESSED, not remembered. It used to
  // live in local state and never reach the url, so the address said
  // "collections" whichever one you were inside; navigating back to the
  // list left you in the collection, because nothing about the request
  // differed from where you already were. The id slot decides which
  // renders, the same way it does for every other overlay here.
  const [localSelected, setLocalSelected] = React.useState(null);
  const selected = onNavigate ? addressed : localSelected;
  const select = (row) => {
    if (onNavigate) onNavigate(row ? row.id : null);
    else setLocalSelected(row);
  };
  const setSelected = select;

  if (selected) {
    return (
      <KN_CollectionDetail
        collection={selected}
        embedProviders={embedProviders}
        sspProviders={sspProviders}
        cerProviders={cerProviders}
        pushToast={pushToast}
        onBack={() => {
          delete KN_justCreatedCache[selected.id];
          setSelected(null);
        }}
      />
    );
  }

  const cards = rows.map((c) => ({
    id: c.id,
    title: c.id,
    subtitle: c.description,
    meta: c.system ? "system - read-only" : (c.search ? "search enabled" : "grep only"),
    row: c,
  }));

  return (
    <div className="col" style={{ gap: 12 }}>
      {list.error ? (
        <Banner kind="error" title="Could not load collections">
          {String(list.error.detail || list.error.message || list.error)}
        </Banner>
      ) : null}
      <PR_PagedNote list={list.data} noun="collections" testid="kn-collections-note" />

      {isMobile ? (
        <>
          <CardList
            items={cards}
            renderCard={(item) => (
              <Card
                title={item.title}
                subtitle={item.subtitle}
                meta={item.meta}
                onClick={() => setSelected(item.row)}
              />
            )}
            empty={<KN_EmptyState ico="book" head="No collections yet" />}
          />
          <Fab icon="plus" label="New collection" onClick={() => setCreateOpen(true)} />
        </>
      ) : (
        <>
          <div className="row" style={{ justifyContent: "flex-end" }}>
            <Btn icon="plus" onClick={() => setCreateOpen(true)}>New collection</Btn>
          </div>
          {rows.length === 0 ? (
            <KN_EmptyState
              ico="book"
              head="No collections yet"
              sub="A collection is a wiki of text documents; search is optional."
            />
          ) : (
            <table className="table">
              <thead>
                <tr><th>id</th><th>description</th><th>search</th><th /></tr>
              </thead>
              <tbody>
                {rows.map((c) => (
                  // The whole row opens the collection, as every other
                  // list in this console does. It used to be the small
                  // "Open" button in the last cell alone, so clicking a
                  // collection anywhere else did nothing at all and gave
                  // no hint that it should have.
                  <tr key={c.id} style={{ cursor: "pointer" }}
                    onClick={() => setSelected(c)}>
                    <td className="mono">
                      {c.id}
                      {c.system ? <Icon name="lock" /> : null}
                      <SHR_AccessMarkers access={c.access} me={meId} names={ownerNames} />
                    </td>
                    <td className="muted text-sm">{c.description}</td>
                    <td className="mono muted text-sm">
                      {c.search ? c.search.state : "disabled"}
                    </td>
                    <td>
                      <Btn kind="ghost" onClick={(e) => {
                        e.stopPropagation();
                        setSelected(c);
                      }}>Open</Btn>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </>
      )}

      {createOpen ? (
        <KN_NewCollectionModal
          pushToast={pushToast}
          onClose={() => setCreateOpen(false)}
          onCreate={(row) => {
            setCreateOpen(false);
            KN_justCreatedCache[row.id] = row;
            setReloadKey((k) => k + 1);
            setSelected(row);
          }}
        />
      ) : null}
    </div>
  );
}

window.CollectionsPage = CollectionsPage;
window.KN_NewCollectionModal = KN_NewCollectionModal;
window.KN_rememberJustCreated = KN_rememberJustCreated;
