/* global React, Icon, StatusPill, Btn, Modal, Banner, MobileTabs, relativeTime, fmtDate, PR_fetchAllPages, PR_usePagedResource, PR_PagedNote */

// A workspace's Settings overlay (WorkspaceDetail, overlay=workspaces:<tab>:<wid>) and its tabs, wired to the real API: every fetch goes through
// window.primerApi.{apiFetch, useResource, useMutation}. Cache keys: "workspace-detail:${wid}", "workspace-files:${wid}:${path}",
// "workspace-sessions:${wid}", "workspace-log:${wid}:${limit}", "workspace-channels:${wid}".
//
// The Workspaces list page and its create dialog are gone (platform revamp 08, Task 14; design 14.1): the studio rail lists the workspaces, the console's
// new-workspace dialog (NV_CreateWorkspaceOverlay) makes them, and rename, which only the list's cards offered, is on the Config tab here.
//
// Babel-standalone shares the global scope across <script> tags so every
// top-level binding in this file is prefixed with WS_ to avoid name clashes
// with channels.jsx (ProviderBadge, Toggle) and others.

const WS_TERMINAL = new Set(["ended", "completed", "failed", "cancelled"]);

function _wsAgeSec(iso) {
  if (!iso) return null;
  if (iso instanceof Date) return (Date.now() - iso.getTime()) / 1000;
  return (Date.now() - new Date(iso).getTime()) / 1000;
}

function _wsToastErr(pushToast, fallbackTitle) {
  return (err) => {
    if (typeof pushToast !== "function") return;
    pushToast({
      kind: "error",
      title: err?.title || fallbackTitle,
      detail: err?.detail || err?.message,
      requestId: err?.requestId,
    });
  };
}

// Rename a workspace (PATCH /v1/workspaces/{id} {name}), from its Settings > Config tab (WS_ConfigTab). A save refreshes the row and the rail's workspace list,
// so the new name shows where the workspace is picked; Save is busy (never disabled) while the request is out, and a refusal is said in words.
function WS_RenameWorkspaceModal({ workspace, onClose, onRenamed, pushToast }) {
  const { useMutation, apiFetch } = window.primerApi;
  const [name, setName] = React.useState(workspace.name || "");

  const rename = useMutation(
    (body) => apiFetch("PATCH", "/workspaces/" + encodeURIComponent(workspace.id), body),
    {
      invalidates: ["nv-workspaces", "workspace-detail:" + workspace.id],
      onSuccess: () => {
        if (typeof pushToast === "function") {
          pushToast({ kind: "success", title: "Workspace renamed", detail: workspace.id });
        }
        onRenamed();
      },
      onError: (err) => {
        if (typeof pushToast !== "function") return;
        pushToast({ kind: "error", title: "Rename failed", detail: window.primerApi.readRefusal(err).message, requestId: err?.requestId });
      },
    }
  );
  const save = () => { if (!rename.loading) rename.mutate({ name }); };

  return (
    <Modal
      title="Rename workspace"
      onClose={onClose}
      footer={
        <>
          <Btn kind="ghost" data-testid="ws-rename-cancel" onClick={onClose} blocked={rename.loading}>Cancel</Btn>
          <Btn kind="primary" icon="check" data-testid="ws-rename-save" busy={rename.loading} onClick={save}>
            {rename.loading ? "Saving…" : "Save"}
          </Btn>
        </>
      }
    >
      <div className="field">
        <label className="field-label">
          Name <span className="hint">for <span className="mono">{workspace.id}</span> · clear to remove the label</span>
        </label>
        <input
          className="input"
          aria-label="Workspace name"
          style={{ width: "100%" }}
          value={name}
          onChange={(e) => setName(e.target.value)}
          placeholder="e.g. Investing research"
          data-testid="ws-rename-name"
          autoFocus
          onKeyDown={(e) => { if (e.key === "Enter") save(); }}
        />
      </div>
    </Modal>
  );
}

// Edit a workspace's purpose and retention (PATCH /v1/workspaces/{id} {purpose, retention}), from its Settings > Config tab (WS_ConfigTab). Workspaces
// as pets (design 3.2): "kept" is a reusable component Primer curates, "throwaway" is one-off work (the default); nothing is cleaned up by the marker,
// it is a label for search and judgement. A save refreshes the row and the rail's workspace list, same as the rename modal.
function WS_WorkspaceDetailsModal({ workspace, onClose, onSaved, pushToast }) {
  const { useMutation, apiFetch } = window.primerApi;
  const [purpose, setPurpose] = React.useState(workspace.purpose || "");
  const [kept, setKept] = React.useState(workspace.retention === "kept");

  const update = useMutation(
    (body) => apiFetch("PATCH", "/workspaces/" + encodeURIComponent(workspace.id), body),
    {
      invalidates: ["nv-workspaces", "workspace-detail:" + workspace.id],
      onSuccess: () => {
        if (typeof pushToast === "function") {
          pushToast({ kind: "success", title: "Workspace updated", detail: workspace.id });
        }
        onSaved();
      },
      onError: (err) => {
        if (typeof pushToast !== "function") return;
        pushToast({ kind: "error", title: "Update failed", detail: window.primerApi.readRefusal(err).message, requestId: err?.requestId });
      },
    }
  );
  const save = () => { if (!update.loading) update.mutate({ purpose, retention: kept ? "kept" : "throwaway" }); };

  return (
    <Modal
      title="Edit workspace details"
      onClose={onClose}
      footer={
        <>
          <Btn kind="ghost" data-testid="ws-details-cancel" onClick={onClose} blocked={update.loading}>Cancel</Btn>
          <Btn kind="primary" icon="check" data-testid="ws-details-save" busy={update.loading} onClick={save}>
            {update.loading ? "Saving…" : "Save"}
          </Btn>
        </>
      }
    >
      <FormField label="Purpose" hint="what this workspace is for, in one or two sentences · clear to remove it">
        <textarea
          className="input"
          rows={3}
          style={{ width: "100%" }}
          value={purpose}
          onChange={(e) => setPurpose(e.target.value)}
          placeholder="e.g. Investing research"
          data-testid="ws-details-purpose"
          autoFocus
        />
      </FormField>
      <div className="field mt-3">
        <label style={{ display: "flex", gap: 8, alignItems: "center" }}>
          <input type="checkbox" data-testid="ws-details-kept" checked={kept} onChange={(e) => setKept(e.target.checked)} />
          <span>Kept: a reusable component to curate and reuse. Unchecked is throwaway, one-off work.</span>
        </label>
      </div>
    </Modal>
  );
}

// ============================================================================
// Detail
// ============================================================================

const WS_TABS = ["files", "sessions", "events", "log", "channels", "config", "destroy"];

function WorkspaceDetail({ workspaceId, onOpenSession, onNavigate, pushToast }) {
  const { useResource, useRouter, useViewport, apiFetch } = window.primerApi;
  const { params, query, navigate } = useRouter();
  const { isMobile } = useViewport();
  const wid = workspaceId || params.id;

  const tab = WS_TABS.includes(query.tab) ? query.tab : "files";
  // Through navigate, not by writing the hash.
  //
  // Assigning window.location.hash bypasses the router shim, and the
  // address it wrote -- "#/workspaces/<wid>?tab=<t>" -- is the pre-S8
  // grammar, which the shell's url parser does not understand. It
  // therefore read no workspace at all, fell back to the default one and
  // rewrote the address to match, so clicking any tab in a workspace's
  // settings threw you out of that workspace entirely. navigate hands the
  // same path to the shim, which puts the tab in the section slot and
  // hands it back as query.tab, which is what this component reads.
  const setTab = (t) => {
    navigate("/workspaces/" + encodeURIComponent(wid) + "?tab=" + t);
  };

  const [diagOpen, setDiagOpen] = React.useState(false);
  // The share seam (plan 06): the Settings overlay subscribes, so the palette's
  // entity.share verb finds it when it is open.
  const [shareOpen, setShareOpen] = window.SHR_useShareOpen();

  const ws = useResource(
    `workspace-detail:${wid}`,
    (signal) => apiFetch("GET", `/workspaces/${encodeURIComponent(wid)}`, null, { signal }),
    { deps: [wid] }
  );

  // ACL-P6-T3: the marker row of the detail header (the workspace's own
  // access). Unconditional hooks: a missing access block draws nothing.
  const con = (typeof NV_useConsole === "function") ? NV_useConsole() : null;
  const meId = (con && con.viewer && (con.viewer.user_id || con.viewer.id)) || null;
  const ownerIds = React.useMemo(
    () => ((ws.data && ws.data.access && ws.data.access.owners) || []),
    [ws.data]
  );
  const ownerNames = window.SHR_useUserNames(ownerIds);

  // Only used to flag the Sessions tab badge: same key, reader and poll
  // cadence as the tab body itself (every page, 5 s per page read) so the
  // count stays in sync with the rows.
  const sessionsForBadge = PR_usePagedResource(
    `workspace-sessions:${wid}`,
    (signal) => PR_fetchAllPages(`/workspaces/${encodeURIComponent(wid)}/sessions`, { signal, apiFetch, idKey: "session_id" }),
    { pollMs: 5000, deps: [wid] }
  );
  const sessionCount = sessionsForBadge.data?.items?.length ?? null;

  // The default workspace (prime) can never be deleted: WorkspaceRegistry.destroy answers 403 reserved_workspace (pivot P2 Task 13). The row
  // carries the response-only is_default, so until it has been read the console cannot tell prime from any other workspace and offers no
  // Destroy; once read, prime's settings have no Destroy tab, and a link that names the tab shows why instead of a button that can only fail.
  const rowKnown = ws.data != null;
  const isDefault = rowKnown && ws.data.is_default === true;
  const offersDestroy = rowKnown && !isDefault;

  const tabs = [
    { id: "files", label: "Files", icon: "doc" },
    { id: "sessions", label: "Sessions", icon: "zap", count: sessionCount },
    { id: "events", label: "Events", icon: "zap" },
    { id: "log", label: "Log", icon: "git-commit" },
    { id: "channels", label: "Channels", icon: "bell" },
    { id: "config", label: "Config", icon: "settings" },
    ...(offersDestroy ? [{ id: "destroy", label: "Destroy", icon: "trash", danger: true }] : []),
  ];

  const wsRow = ws.data || {};
  const showFailureBanner = wsRow.phase === "failed";
  const failureDetail = (() => {
    const reason = wsRow.failure_reason || "Workspace probe failed";
    if (wsRow.last_probe_at) {
      return `${reason} (last checked: ${wsRow.last_probe_at})`;
    }
    return reason;
  })();

  // Lifted tab-panel JSX — shared by the desktop tab strip and the mobile
  // MobileTabs renderer below. Keeping panels in named locals avoids
  // duplicating the wid/onOpen wiring across both views.
  const filesPanel = <WS_FilesTab wid={wid} pushToast={pushToast} />;
  const sessionsPanel = <WS_SessionsTab wid={wid} onOpen={onOpenSession} />;
  const eventsPanel = <window.WorkspaceTap wid={wid} />;
  const logPanel = <WS_LogTab wid={wid} />;
  const channelsPanel = <WS_ChannelsTab wid={wid} ws={ws} pushToast={pushToast} />;
  const configPanel = <WS_ConfigTab wid={wid} ws={ws} pushToast={pushToast} />;
  const destroyPanel = isDefault ? (
    <div style={{ padding: 14 }} data-testid="ws-destroy-reserved">
      <Banner kind="info" title="This is the default workspace" detail={`${wsRow.name || wid} cannot be deleted.`} />
    </div>
  ) : offersDestroy ? (
    <WS_DestroyTab wid={wid} pushToast={pushToast} sessionsForBadge={sessionsForBadge} />
  ) : null;

  // Mobile tab id "logs" maps onto the desktop "log" tab content so the
  // mobile/desktop label stays singular in routes while the spec-required
  // detail tab id remains "logs".
  const mobileTabs = [
    { id: "files", label: "Files", content: filesPanel },
    { id: "sessions", label: "Sessions", content: sessionsPanel },
    { id: "events", label: "Events", content: eventsPanel },
    { id: "logs", label: "Logs", content: logPanel },
    { id: "config", label: "Config", content: configPanel },
  ];
  const mobileActive = query.tab === "logs" ? "logs"
    : (mobileTabs.find((t) => t.id === tab) ? tab : "files");

  return (
    <div className="col" style={{ gap: 14 }}>
      {showFailureBanner && (
        <Banner
          kind="error"
          title="Workspace failed"
          detail={failureDetail}
        />
      )}
      <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
        {ws.data && ws.data.access && (
          <div data-testid="workspace-access-markers" style={{ marginRight: "auto" }}>
            <SHR_AccessMarkers access={ws.data.access} me={meId} names={ownerNames} />
          </div>
        )}
        <Btn
          size="sm"
          kind="ghost"
          icon="send"
          data-testid="ws-share"
          data-verb="entity.share"
          onClick={() => setShareOpen(true)}
        >Share</Btn>
        <Btn
          size="sm"
          kind="ghost"
          icon="zap"
          onClick={() => setDiagOpen(true)}
        >Run diagnostic</Btn>
      </div>
      {isMobile ? (
        <MobileTabs
          tabs={mobileTabs}
          active={mobileActive}
          onSelect={(id) => setTab(id === "logs" ? "log" : id)}
        />
      ) : (
      <div className="panel">
        <div style={{ display: "flex", alignItems: "center", borderBottom: "1px solid var(--border)", padding: "0 12px" }}>
          {tabs.map((t) => (
            <button
              key={t.id}
              type="button"
              // Stable handle for the e2e facade: the visible label is
              // copy and the icon carries no name, so a tab is otherwise
              // only reachable by text that is free to change.
              data-testid={"workspace-tab:" + t.id}
              onClick={() => setTab(t.id)}
              style={{
                background: "none",
                border: "none",
                padding: "10px 14px",
                cursor: "pointer",
                color: tab === t.id ? "var(--text)" : "var(--text-3)",
                fontSize: 13,
                fontWeight: tab === t.id ? 600 : 400,
                borderBottom: tab === t.id ? "2px solid var(--accent)" : "2px solid transparent",
                marginBottom: -1,
                display: "inline-flex",
                alignItems: "center",
                gap: 6,
              }}
            >
              <Icon name={t.icon} size={13} style={{ color: t.danger ? "var(--red)" : undefined }} />
              {t.label}
              {t.count != null && t.count > 0 && (
                <span className="count" style={{ marginLeft: 4 }}>{t.count}</span>
              )}
            </button>
          ))}
        </div>
        <div className="panel-body" style={{ padding: 0 }}>
          {tab === "files" && filesPanel}
          {tab === "sessions" && sessionsPanel}
          {tab === "events" && eventsPanel}
          {tab === "log" && logPanel}
          {tab === "channels" && channelsPanel}
          {tab === "config" && configPanel}
          {tab === "destroy" && destroyPanel}
        </div>
      </div>
      )}
      {diagOpen && (
        <WS_DiagnosticModal workspaceId={wid} onClose={() => setDiagOpen(false)} />
      )}
      {shareOpen && (
        <SHR_ShareDialog
          plural="workspaces"
          id={wid}
          title={(ws.data && ws.data.name) || wid}
          note={
            ws.data && ws.data.env_uses_secret
              ? "Anyone who can run commands in this workspace can use the secrets in its environment, and redaction of their output is best-effort (an encoded or split value is not recognised)."
              : null
          }
          onClose={() => setShareOpen(false)}
        />
      )}
    </div>
  );
}

// ============================================================================
// Files tab
// ============================================================================

function WS_FilesTab({ wid, pushToast }) {
  const { useResource, useMutation, apiFetch } = window.primerApi;
  const [openDirs, setOpenDirs] = React.useState(() => new Set([""]));
  const [selected, setSelected] = React.useState(null);
  const [editing, setEditing] = React.useState(false);
  const [draft, setDraft] = React.useState("");
  // Tree-wide delete confirm: { path, isDir } | null. A directory delete
  // is recursive (removes its contents), so the modal warns accordingly.
  const [pendingDelete, setPendingDelete] = React.useState(null);
  // Create modal: "file" | "dir" | null, plus its draft fields.
  const [createMode, setCreateMode] = React.useState(null);
  const [createPath, setCreatePath] = React.useState("");
  const [createContent, setCreateContent] = React.useState("");
  // "raw" | "rendered". Only meaningful for files where the renderer
  // can do something useful (today: .md). For everything else the
  // toggle isn't shown and this stays at "raw".
  const [viewMode, setViewMode] = React.useState("raw");
  // A save 412'd (the file moved on disk since the read, e.g. an agent's
  // write): keep the draft and offer the console editor's choice - Reload
  // takes the disk version, Overwrite re-PUTs without the etag.
  const [saveConflict, setSaveConflict] = React.useState(false);
  // Reset to "rendered" whenever a fresh markdown file is selected —
  // that's the natural default for .md (the operator can flip to raw
  // if they want the source). For non-md files force "raw" so the
  // toggle state doesn't leak between selections.
  React.useEffect(() => {
    if (selected && selected.toLowerCase().endsWith(".md")) {
      setViewMode("rendered");
    } else {
      setViewMode("raw");
    }
  }, [selected]);

  const toggleDir = (path) => {
    setOpenDirs((prev) => {
      const next = new Set(prev);
      if (next.has(path)) next.delete(path); else next.add(path);
      return next;
    });
  };

  const tree = useResource(
    `workspace-files:${wid}:`,
    // API requires a non-empty path; "." is the documented root sentinel
    // (matches primer/api/routers/workspaces.py:375 default).
    (signal) => apiFetch("GET", `/workspaces/${encodeURIComponent(wid)}/files?path=.`, null, { signal }),
    { pollMs: 10000, deps: [wid] }
  );

  const fileContent = useResource(
    `workspace-file-content:${wid}:${selected || ""}`,
    (signal) => apiFetch(
      "GET",
      `/workspaces/${encodeURIComponent(wid)}/files/read?path=${encodeURIComponent(selected)}&encoding=text`,
      null,
      { signal }
    ),
    { deps: [wid, selected || ""], pauseWhile: () => !selected }
  );

  // Sync draft to fetched content when not editing.
  React.useEffect(() => {
    if (!editing && fileContent.data && typeof fileContent.data.content === "string") {
      setDraft(fileContent.data.content);
    }
  }, [fileContent.data, editing]);

  const saveFile = useMutation(
    ({ content, encoding, force }) => apiFetch(
      "PUT",
      `/workspaces/${encodeURIComponent(wid)}/files?path=${encodeURIComponent(selected)}`
      // The read's etag makes a write that lost a race to the disk 412
      // instead of replacing the disk's bytes. A forced overwrite (the
      // operator's explicit choice after a 412) goes out without it.
      + (force || !fileContent.data?.etag ? "" : `&etag=${encodeURIComponent(fileContent.data.etag)}`),
      { content, encoding }
    ),
    {
      invalidates: [
        `workspace-file-content:${wid}:${selected || ""}`,
        `workspace-files:${wid}`,
      ],
      onSuccess: () => {
        setEditing(false);
        setSaveConflict(false);
        if (typeof pushToast === "function") {
          pushToast({ kind: "success", title: "File saved", detail: selected });
        }
      },
      onError: (err) => {
        if (err && err.status === 412) {
          // The file changed on disk while the operator edited: keep the
          // draft and let them choose between Reload and Overwrite.
          setSaveConflict(true);
          return;
        }
        _wsToastErr(pushToast, "Save failed")(err);
      },
    }
  );

  // Delete any tree entry (file or directory). Directory deletes pass
  // recursive=true so a populated folder is removed with its contents.
  const deleteEntry = useMutation(
    ({ path, recursive }) => apiFetch(
      "DELETE",
      `/workspaces/${encodeURIComponent(wid)}/files?path=${encodeURIComponent(path)}` +
        (recursive ? "&recursive=true" : "")
    ),
    {
      invalidates: [`workspace-files:${wid}`],
      onSuccess: () => {
        const removed = pendingDelete;
        setPendingDelete(null);
        // Clear the editor if the deleted path was open (a file, or a
        // directory that contained the open file).
        if (selected && removed && (selected === removed.path || selected.startsWith(removed.path + "/"))) {
          setSelected(null);
          setEditing(false);
        }
        if (typeof pushToast === "function") {
          pushToast({
            kind: "warning",
            title: removed?.isDir ? "Folder deleted" : "File deleted",
            detail: removed?.path,
          });
        }
      },
      onError: _wsToastErr(pushToast, "Delete failed"),
    }
  );

  const createFileMut = useMutation(
    ({ path, content }) => apiFetch(
      "PUT",
      `/workspaces/${encodeURIComponent(wid)}/files?path=${encodeURIComponent(path)}`,
      { content, encoding: "text" }
    ),
    {
      invalidates: [`workspace-files:${wid}`],
      onSuccess: () => {
        const created = createPath;
        _wsExpandParents(setOpenDirs, created);
        setCreateMode(null);
        setSelected(created);
        setEditing(false);
        if (typeof pushToast === "function") {
          pushToast({ kind: "success", title: "File created", detail: created });
        }
      },
      onError: _wsToastErr(pushToast, "Create failed"),
    }
  );

  const makeDirMut = useMutation(
    ({ path }) => apiFetch(
      "POST",
      `/workspaces/${encodeURIComponent(wid)}/files/dir?path=${encodeURIComponent(path)}`
    ),
    {
      invalidates: [`workspace-files:${wid}`],
      onSuccess: () => {
        const created = createPath;
        _wsExpandParents(setOpenDirs, created);
        setOpenDirs((prev) => new Set(prev).add(created));
        setCreateMode(null);
        if (typeof pushToast === "function") {
          pushToast({ kind: "success", title: "Folder created", detail: created });
        }
      },
      onError: _wsToastErr(pushToast, "Create failed"),
    }
  );

  const selectFile = (path) => {
    setSelected(path);
    setEditing(false);
    setSaveConflict(false);
  };

  const requestDelete = (path, isDir) => setPendingDelete({ path, isDir });

  const openCreate = (mode) => {
    setCreateMode(mode);
    setCreatePath("");
    setCreateContent("");
  };

  const onSubmitCreate = async () => {
    const path = createPath.trim().replace(/^\/+/, "");
    if (!path) return;
    if (createMode === "dir") {
      makeDirMut.mutate({ path });
      return;
    }
    // A PUT to an existing path replaces the file: read it first, and when
    // a file is there, ask before the overwrite goes out. A 404 read means
    // the path is free and the create goes out directly.
    let exists = true;
    try {
      await apiFetch(
        "GET",
        `/workspaces/${encodeURIComponent(wid)}/files/read?path=${encodeURIComponent(path)}&encoding=text`
      );
    } catch (err) {
      // A 404 read means the path is free; any other refusal (a binary
      // that is not UTF-8, a refused read) still means a file sits at
      // that path: confirm too.
      exists = !(err && err.status === 404);
    }
    if (exists) {
      const ok = await window.confirmDialog({
        title: "File exists",
        message: `${path} already exists. Overwrite it?`,
        confirmLabel: "Overwrite",
        danger: true,
      });
      if (!ok) return;
    }
    createFileMut.mutate({ path, content: createContent });
  };

  const onSave = (force) => {
    if (!selected) return;
    saveFile.mutate({ content: draft, encoding: "text", force: !!force });
  };

  // Reload after a 412: discard the draft and take whatever is on disk now.
  const onReload = () => {
    setSaveConflict(false);
    setEditing(false);
    setDraft(fileContent.data?.content || "");
    fileContent.refetch();
  };

  return (
    <div style={{
      display: "grid",
      gridTemplateColumns: "300px 1fr",
      // Bound the grid to the viewport so the tree pane + the editor
      // pane both scroll internally (`overflow: auto` below) instead
      // of pushing the page-level scrollbar. Without this, opening
      // a long markdown file expanded the grid to fit the rendered
      // content and the whole page scrolled. Matches the pattern
      // chats.jsx uses for its chat-detail pane. The 220px offset
      // covers the global topbar + the workspace page-header + the
      // tab strip; minHeight keeps a reasonable floor on tiny viewports.
      height: "calc(100vh - 220px)",
      minHeight: 480,
      fontSize: 13,
    }}>
      {/* Tree */}
      <div style={{ borderRight: "1px solid var(--border)", overflow: "auto", padding: "10px 0", minHeight: 0 }}>
        <div style={{ display: "flex", alignItems: "center", padding: "0 12px 8px", gap: 6 }}>
          <span className="mono muted text-sm">/ root</span>
          <div style={{ marginLeft: "auto", display: "flex", gap: 4 }}>
            <button className="icon-btn" style={{ width: 22, height: 22 }} title="New file" data-testid="ws-new-file" onClick={() => openCreate("file")}><Icon name="doc" size={11} /></button>
            <button className="icon-btn" style={{ width: 22, height: 22 }} title="New folder" data-testid="ws-new-folder" onClick={() => openCreate("dir")}><Icon name="box" size={11} /></button>
            <button className="icon-btn" style={{ width: 22, height: 22 }} title="Refresh" onClick={tree.refetch}><Icon name="refresh" size={10} /></button>
          </div>
        </div>
        {tree.error ? (
          <div className="muted text-sm" style={{ padding: "8px 12px" }}>
            {tree.error.title || "Couldn't list files"}
          </div>
        ) : (
          <WS_DirNode
            wid={wid}
            path=""
            depth={0}
            openDirs={openDirs}
            toggleDir={toggleDir}
            selected={selected}
            selectFile={selectFile}
            onDelete={requestDelete}
            rootEntries={tree.data?.items ?? []}
          />
        )}
      </div>

      {/* Editor pane */}
      <div style={{ display: "flex", flexDirection: "column", overflow: "hidden", minWidth: 0, minHeight: 0 }}>
        <div style={{ display: "flex", alignItems: "center", padding: "8px 12px", borderBottom: "1px solid var(--border)", gap: 8 }}>
          <Icon name="doc" size={12} className="muted" />
          <span className="mono" style={{ fontSize: 12 }}>{selected || <span className="muted">no file selected</span>}</span>
          {fileContent.data?.size_bytes != null && (
            <span className="muted mono text-sm">· {fileContent.data.size_bytes} bytes</span>
          )}
          <div style={{ marginLeft: "auto", display: "flex", gap: 6 }}>
            {selected && (
              <>
                {editing ? (
                  <>
                    <Btn size="sm" kind="ghost" onClick={() => { setEditing(false); setDraft(fileContent.data?.content || ""); setSaveConflict(false); }}>Discard</Btn>
                    <Btn size="sm" kind="primary" icon="check" data-testid="ws-file-edit-save" disabled={saveFile.loading} onClick={() => onSave(false)}>Save</Btn>
                  </>
                ) : (
                  <>
                    {selected && selected.toLowerCase().endsWith(".md") && (
                      <Btn
                        size="sm"
                        kind="ghost"
                        onClick={() => setViewMode((m) => (m === "rendered" ? "raw" : "rendered"))}
                        title={viewMode === "rendered" ? "Show raw markdown source" : "Render the markdown"}
                        data-testid="ws-file-md-toggle"
                      >
                        {viewMode === "rendered" ? "Raw" : "Rendered"}
                      </Btn>
                    )}
                    <a
                      href={`/v1/workspaces/${encodeURIComponent(wid)}/files/download?path=${encodeURIComponent(selected)}`}
                      download
                      style={{ textDecoration: "none" }}
                    >
                      <Btn size="sm" kind="ghost" icon="external">Download</Btn>
                    </a>
                    <Btn size="sm" kind="ghost" icon="copy" data-testid="ws-file-edit-edit" onClick={() => setEditing(true)}>Edit</Btn>
                    <Btn
                      size="sm"
                      kind="danger"
                      icon="trash"
                      disabled={deleteEntry.loading}
                      onClick={() => requestDelete(selected, false)}
                    >
                      Delete
                    </Btn>
                  </>
                )}
              </>
            )}
          </div>
        </div>
        {pendingDelete && (
          <Modal
            title={`Delete ${pendingDelete.path}?`}
            danger
            onClose={() => setPendingDelete(null)}
            footer={
              <>
                <Btn kind="ghost" onClick={() => setPendingDelete(null)}>Cancel</Btn>
                <Btn
                  kind="danger"
                  icon="trash"
                  busy={deleteEntry.loading}
                  onClick={() => deleteEntry.mutate({ path: pendingDelete.path, recursive: pendingDelete.isDir })}
                >
                  {pendingDelete.isDir ? "Delete folder" : "Delete file"}
                </Btn>
              </>
            }
          >
            <p>
              {pendingDelete.isDir
                ? "This removes the folder and everything inside it from the workspace. The operation cannot be undone from the console."
                : "This removes the file from the workspace. The operation cannot be undone from the console."}
            </p>
          </Modal>
        )}
        {createMode && (
          <Modal
            title={createMode === "dir" ? "New folder" : "New file"}
            onClose={() => setCreateMode(null)}
            footer={
              <>
                <Btn kind="ghost" onClick={() => setCreateMode(null)}>Cancel</Btn>
                <Btn
                  kind="primary"
                  icon="check"
                  data-testid="ws-create-submit"
                  disabled={!createPath.trim() || createFileMut.loading || makeDirMut.loading}
                  onClick={onSubmitCreate}
                >
                  {createMode === "dir" ? "Create folder" : "Create file"}
                </Btn>
              </>
            }
          >
            <label className="text-sm muted" style={{ display: "block", marginBottom: 4 }}>
              {createMode === "dir" ? "Folder path (relative to workspace root)" : "File path (relative to workspace root)"}
            </label>
            <input
              className="input mono"
              autoFocus
              data-testid="ws-create-path"
              placeholder={createMode === "dir" ? "e.g. src/utils" : "e.g. src/main.py"}
              value={createPath}
              onChange={(e) => setCreatePath(e.target.value)}
              onKeyDown={(e) => { if (e.key === "Enter" && createMode === "dir") onSubmitCreate(); }}
              style={{ width: "100%" }}
            />
            {createMode === "file" && (
              <>
                <label className="text-sm muted" style={{ display: "block", margin: "12px 0 4px" }}>
                  Initial contents (optional)
                </label>
                <textarea
                  className="textarea mono"
                  data-testid="ws-create-content"
                  value={createContent}
                  onChange={(e) => setCreateContent(e.target.value)}
                  style={{ width: "100%", minHeight: 160, fontSize: 12, lineHeight: 1.55 }}
                />
              </>
            )}
            <p className="text-sm muted" style={{ marginTop: 10 }}>
              Parent folders are created automatically. Paths under <span className="mono">.state</span> / <span className="mono">.tmp</span> are reserved.
            </p>
          </Modal>
        )}
        {saveConflict && selected && (
          <div
            className="row"
            data-testid="ws-file-conflict"
            style={{ padding: "8px 12px", borderBottom: "1px solid var(--border)", gap: 8, alignItems: "center" }}
          >
            <span className="muted text-sm">
              This file changed on disk while you edited it. Reload takes
              the new version (your draft is lost); Overwrite keeps yours.
            </span>
            <div style={{ marginLeft: "auto", display: "flex", gap: 6 }}>
              <Btn size="sm" kind="ghost" data-testid="ws-file-conflict-reload" onClick={onReload}>Reload</Btn>
              <Btn size="sm" kind="primary" data-testid="ws-file-conflict-overwrite" busy={saveFile.loading} onClick={() => onSave(true)}>Overwrite</Btn>
            </div>
          </div>
        )}
        <div style={{ flex: 1, overflow: "auto", background: "var(--bg)" }}>
          {!selected ? (
            <div className="muted text-sm" style={{ padding: 24, textAlign: "center" }}>
              Click a file in the tree to view its contents
            </div>
          ) : fileContent.loading && !fileContent.data ? (
            <div className="muted text-sm" style={{ padding: 24, textAlign: "center" }}>Loading…</div>
          ) : fileContent.error ? (
            <div className="muted text-sm" style={{ padding: 24, textAlign: "center" }}>
              {fileContent.error.title || "Couldn't read file"}
              {fileContent.error.detail && <div className="text-sm">{fileContent.error.detail}</div>}
            </div>
          ) : editing ? (
            <textarea
              className="textarea mono"
              data-testid="ws-file-edit"
              style={{ width: "100%", border: 0, borderRadius: 0, height: "100%", minHeight: 400, background: "var(--bg)", fontSize: 12, lineHeight: 1.55, padding: 14 }}
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
            />
          ) : selected && selected.toLowerCase().endsWith(".md") && viewMode === "rendered" ? (
            <div
              className="md-rendered"
              style={{ padding: 14, fontSize: 13, lineHeight: 1.6, color: "var(--text)" }}
              data-testid="ws-file-md-rendered"
            >
              {typeof window.renderMarkdown === "function"
                ? window.renderMarkdown(fileContent.data?.content || "")
                : (
                  <pre className="mono" style={{ margin: 0, whiteSpace: "pre-wrap" }}>
                    {fileContent.data?.content || ""}
                  </pre>
                )}
            </div>
          ) : (
            <pre className="mono" style={{ margin: 0, padding: 14, fontSize: 12, lineHeight: 1.55, color: "var(--text-2)", whiteSpace: "pre-wrap" }}>
              <WS_CodeHighlight code={fileContent.data?.content || ""} lang={_wsGuessLang(selected)} />
            </pre>
          )}
        </div>
      </div>
    </div>
  );
}

function WS_DirNode({ wid, path, depth, openDirs, toggleDir, selected, selectFile, onDelete, rootEntries }) {
  // The root node receives its entries pre-fetched (so the tree is one round-
  // trip when closed). Sub-directories lazy-fetch when they're opened.
  const { useResource, apiFetch } = window.primerApi;
  const isRoot = depth === 0;
  const open = openDirs.has(path);

  const sub = useResource(
    `workspace-files:${wid}:${path}`,
    (signal) => apiFetch(
      "GET",
      `/workspaces/${encodeURIComponent(wid)}/files?path=${encodeURIComponent(path || ".")}`,
      null,
      { signal }
    ),
    { deps: [wid, path], pauseWhile: () => isRoot || !open }
  );

  const entries = isRoot ? rootEntries : (sub.data?.items ?? []);
  const sorted = React.useMemo(() => {
    const arr = [...entries];
    arr.sort((a, b) => {
      const ad = a.kind === "dir";
      const bd = b.kind === "dir";
      if (ad && !bd) return -1;
      if (!ad && bd) return 1;
      const aSys = (a.path || "").split("/").pop().startsWith(".");
      const bSys = (b.path || "").split("/").pop().startsWith(".");
      if (aSys && !bSys) return 1;
      if (!aSys && bSys) return -1;
      return (a.path || "").localeCompare(b.path || "");
    });
    return arr;
  }, [entries]);

  return (
    <div>
      {!isRoot && (
        <WS_FileRow
          path={path}
          name={path.split("/").pop()}
          isDir
          open={open}
          depth={depth - 1}
          system={path.startsWith(".state") || path.startsWith(".tmp")}
          onClick={() => toggleDir(path)}
          onDelete={onDelete}
        />
      )}
      {(isRoot || open) && sorted.map((e) => {
        const baseName = (e.path || "").split("/").pop();
        if (e.kind === "dir") {
          return (
            <WS_DirNode
              key={e.path}
              wid={wid}
              path={e.path}
              depth={depth + 1}
              openDirs={openDirs}
              toggleDir={toggleDir}
              selected={selected}
              selectFile={selectFile}
              onDelete={onDelete}
              rootEntries={null}
            />
          );
        }
        return (
          <WS_FileRow
            key={e.path}
            path={e.path}
            name={baseName}
            depth={depth}
            isSelected={e.path === selected}
            onClick={() => selectFile(e.path)}
            size={e.size_bytes}
            system={(e.path || "").startsWith(".state") || (e.path || "").startsWith(".tmp")}
            onDelete={onDelete}
          />
        );
      })}
    </div>
  );
}

function WS_FileRow({ path, name, depth, isDir, open, isSelected, system, onClick, size, onDelete }) {
  const [hover, setHover] = React.useState(false);
  // Reserved/backend-managed entries are not deletable from the console.
  const canDelete = !system && typeof onDelete === "function";
  return (
    <div
      onClick={onClick}
      data-testid={`ws-file-row:${path}`}
      style={{
        display: "flex",
        alignItems: "center",
        gap: 4,
        padding: "4px 12px",
        paddingLeft: 12 + Math.max(0, depth) * 14,
        cursor: "pointer",
        background: isSelected ? "var(--accent-dim)" : undefined,
        color: system ? "var(--text-4)" : isSelected ? "var(--text)" : "var(--text-2)",
        fontSize: 13,
      }}
      title={system ? "backend-managed; do not edit directly" : undefined}
      onMouseEnter={(e) => { setHover(true); if (!isSelected) e.currentTarget.style.background = "var(--bg-hover)"; }}
      onMouseLeave={(e) => { setHover(false); if (!isSelected) e.currentTarget.style.background = "transparent"; }}
    >
      {isDir ? (
        <>
          <Icon name={open ? "chevron-down" : "chevron-right"} size={10} className="muted" />
          <Icon name="box" size={12} style={{ color: "var(--text-3)" }} />
        </>
      ) : (
        <>
          <span style={{ width: 10 }} />
          <Icon name="doc" size={11} style={{ color: "var(--text-4)" }} />
        </>
      )}
      <span className="mono" style={{ fontSize: 12 }}>{name}</span>
      {!isDir && size != null && !(hover && canDelete) && (
        <span className="muted mono text-sm" style={{ marginLeft: "auto", fontSize: 11}}>
          {size === 0 ? "0" : size < 1024 ? `${size}B` : `${(size / 1024).toFixed(1)}K`}
        </span>
      )}
      {canDelete && hover && (
        <button
          className="icon-btn"
          style={{ marginLeft: "auto", width: 18, height: 18 }}
          title={isDir ? "Delete folder" : "Delete file"}
          data-testid={`ws-row-delete:${path}`}
          onClick={(e) => { e.stopPropagation(); onDelete(path, !!isDir); }}
        >
          <Icon name="trash" size={10} />
        </button>
      )}
    </div>
  );
}

// Expand every ancestor directory of `path` in the tree so a freshly
// created file/folder is revealed without the operator hand-expanding.
function _wsExpandParents(setOpenDirs, path) {
  const parts = (path || "").split("/").filter(Boolean);
  const ancestors = [];
  for (let i = 1; i < parts.length; i++) {
    ancestors.push(parts.slice(0, i).join("/"));
  }
  if (!ancestors.length) return;
  setOpenDirs((prev) => {
    const next = new Set(prev);
    ancestors.forEach((a) => next.add(a));
    return next;
  });
}

function _wsGuessLang(path) {
  if (!path) return null;
  if (path.endsWith(".py")) return "python";
  if (path.endsWith(".json")) return "json";
  if (path.endsWith(".js") || path.endsWith(".jsx") || path.endsWith(".ts") || path.endsWith(".tsx")) return "js";
  return null;
}

function WS_CodeHighlight({ code, lang }) {
  // The single-pass vendor highlighter (ui/vendor/highlight-python.js):
  // keyword colouring only when lang is "python", comment/string/number
  // otherwise; plain escaped lines when the vendor file is not loaded.
  const hl = window.primerVendor?.highlightPython;
  const lines = hl
    ? hl(code || "", lang)
    : (code || "").split("\n").map((line) => line.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;"));
  return (
    <>
      {lines.map((line, i) => (
        <div key={i} style={{ display: "flex" }}>
          <span style={{ width: 36, color: "var(--text-4)", textAlign: "right", paddingRight: 12, userSelect: "none", flexShrink: 0 }}>{i + 1}</span>
          <span dangerouslySetInnerHTML={{ __html: line || "&nbsp;" }} />
        </div>
      ))}
    </>
  );
}

// ============================================================================
// Sessions tab — SessionInfo field names per commit 505e76e
// ============================================================================

function WS_SessionsTab({ wid, onOpen }) {
  const { useResource, useRouter, apiFetch } = window.primerApi;
  const { navigate } = useRouter();

  // Every session of the workspace, every page (PR_fetchAllPages; its rows are keyed by session_id), polled every 5 s per page read
  // (PR_usePagedResource, ui/foundation/api.js).
  const list = PR_usePagedResource(
    `workspace-sessions:${wid}`,
    (signal) => PR_fetchAllPages(`/workspaces/${encodeURIComponent(wid)}/sessions`, { signal, apiFetch, idKey: "session_id" }),
    { pollMs: 5000, deps: [wid] }
  );
  const items = list.data?.items ?? [];

  const openRow = (sid) => {
    if (typeof onOpen === "function") onOpen(sid);
    else navigate("/sessions/" + sid, { workspace_id: wid });
  };

  return (
    <div style={{ padding: 14 }}>
      <div style={{ display: "flex", alignItems: "center", marginBottom: 10 }}>
        <div>
          <div className="text-sm muted">Sessions running on this workspace</div>
        </div>
        <div style={{ marginLeft: "auto" }}>
          <Btn size="sm" kind="ghost" icon="refresh" onClick={list.refetch}>Refresh</Btn>
        </div>
      </div>
      <PR_PagedNote list={list.data} noun="sessions" testid="ws-sessions-note" />

      {list.error && items.length === 0 ? (
        <Banner
          kind="error"
          title={list.error.title || "Couldn't load sessions"}
          detail={list.error.detail || list.error.message}
          actions={<Btn size="sm" icon="refresh" onClick={list.refetch}>Retry</Btn>}
        />
      ) : items.length === 0 ? (
        <div className="empty">
          <div className="ico-wrap"><Icon name="zap" size={18} /></div>
          <div className="head">No sessions</div>
          <div className="sub">Start a session to run an agent (or graph) against this workspace.</div>
        </div>
      ) : (
        <div className="tbl-wrap">
          <table className="tbl">
            <thead>
              <tr>
                <th>Status</th>
                <th>Session</th>
                <th>Agent</th>
                <th>Started</th>
                <th>Last activity</th>
              </tr>
            </thead>
            <tbody>
              {items.map((s) => {
                // SessionInfo fields (per primer/model/session.py:188):
                // session_id, agent_id, status, started_at, last_activity_at
                const sid = s.session_id;
                const started = s.started_at ? _wsAgeSec(s.started_at) : null;
                const last = s.last_activity_at ? _wsAgeSec(s.last_activity_at) : null;
                return (
                  <tr key={sid} onClick={() => openRow(sid)} style={{ cursor: "pointer" }}>
                    <td><StatusPill status={s.status} /></td>
                    <td className="mono">{sid}</td>
                    <td className="mono">{s.agent_id || ""}</td>
                    <td className="mono muted">{started != null ? relativeTime(started) : ""}</td>
                    <td className="mono muted">{last != null ? relativeTime(last) : ""}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

// ============================================================================
// Log tab — manual refresh, no poll
// ============================================================================

function WS_LogTab({ wid }) {
  const { useResource, apiFetch } = window.primerApi;
  const [limit, setLimit] = React.useState(50);
  const [openSha, setOpenSha] = React.useState(null);

  const log = useResource(
    `workspace-log:${wid}:${limit}`,
    (signal) => apiFetch("GET", `/workspaces/${encodeURIComponent(wid)}/log?limit=${limit}`, null, { signal }),
    { deps: [wid, limit] }
  );

  const commits = log.data?.commits ?? [];

  return (
    <div style={{ padding: 14 }}>
      <div style={{ display: "flex", alignItems: "center", marginBottom: 10 }}>
        <div className="muted text-sm">
          <span className="mono">git log</span> of <span className="mono">.state</span> · click a row to see the diff
        </div>
        <div style={{ marginLeft: "auto" }}>
          <Btn size="sm" kind="ghost" icon="refresh" onClick={log.refetch}>Refresh</Btn>
        </div>
      </div>

      {log.error && commits.length === 0 ? (
        <Banner
          kind="error"
          title={log.error.title || "Couldn't load log"}
          detail={log.error.detail || log.error.message}
          actions={<Btn size="sm" icon="refresh" onClick={log.refetch}>Retry</Btn>}
        />
      ) : commits.length === 0 ? (
        <div className="empty">
          <div className="ico-wrap"><Icon name="git-commit" size={18} /></div>
          <div className="head">No commits yet</div>
          <div className="sub">The workspace's <span className="mono">.state</span> repo is empty until a session writes to it.</div>
        </div>
      ) : (
        <>
          <div style={{ position: "relative", paddingLeft: 16}}>
            <div style={{ position: "absolute", left: 6, top: 6, bottom: 6, width: 1, background: "var(--border)" }}></div>
            {commits.map((e) => (
              <WS_LogRow
                key={e.sha}
                wid={wid}
                commit={e}
                expanded={openSha === e.sha}
                onToggle={() => setOpenSha(openSha === e.sha ? null : e.sha)}
              />
            ))}
          </div>
          <div style={{ marginTop: 14, display: "flex", justifyContent: "center" }}>
            {limit < 500 && (
              <Btn size="sm" kind="ghost" onClick={() => setLimit(Math.min(500, limit + 50))}>Load more</Btn>
            )}
          </div>
        </>
      )}
    </div>
  );
}

function WS_LogRow({ wid, commit, expanded, onToggle }) {
  const { useResource, apiFetch } = window.primerApi;
  const sha = (commit.sha || "").slice(0, 7);
  const at = commit.committed_at;
  const sec = at ? _wsAgeSec(at) : null;
  // Op chip colour by family.
  const opColor = (
    commit.op === "message" ? "var(--blue)"
    : commit.op === "user_instruction" ? "var(--accent)"
    : commit.op === "status_change" ? "var(--amber)"
    : commit.op === "attach" ? "var(--text-3)"
    : commit.op === "tool" ? "var(--violet)"
    : "var(--text-3)"
  );
  const sessionShort = commit.session_id ? commit.session_id.slice(-10) : null;

  return (
    <div style={{ position: "relative", padding: "4px 0", marginBottom: 2 }}>
      <div style={{ position: "absolute", left: -4, top: 11, width: 11, height: 11, borderRadius: "50%", background: "var(--bg-2)", border: "2px solid var(--accent)" }}></div>
      <div
        onClick={onToggle}
        className="touch-target"
        style={{
          display: "flex", alignItems: "center", gap: 10, padding: "6px 8px 6px 16px",
          cursor: "pointer", borderRadius: 4,
          background: expanded ? "var(--bg-hover)" : "transparent",
        }}
        title={`Click to ${expanded ? "collapse" : "expand"} the diff`}
      >
        <Icon name={expanded ? "chevron-down" : "chevron-right"} size={11} className="muted" />
        <span className="mono" style={{ color: "var(--accent)", fontSize: 12, fontWeight: 500 }}>{sha}</span>
        {commit.op && (
          <span
            className="mono"
            style={{
              fontSize: 11, padding: "1px 6px", borderRadius: 3,
              background: "var(--bg-2)", color: opColor, border: `1px solid ${opColor}`,
            }}
          >{commit.op}</span>
        )}
        {commit.agent_id && (
          <span className="mono text-sm" style={{ color: "var(--text-2)" }}>
            <Icon name="agent" size={10} style={{ display: "inline", verticalAlign: "-1px" }} /> {commit.agent_id}
          </span>
        )}
        {sessionShort && (
          <span className="mono text-sm muted" title={commit.session_id}>
            {sessionShort}
          </span>
        )}
        {sec != null && <span className="muted mono text-sm">{relativeTime(sec)}</span>}
        <span style={{ fontSize: 13, flex: 1, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
          {commit.subject || ""}
        </span>
      </div>
      {expanded && <WS_CommitDiff wid={wid} sha={commit.sha} />}
    </div>
  );
}

function WS_CommitDiff({ wid, sha }) {
  const { useResource, apiFetch } = window.primerApi;
  const diff = useResource(
    `workspace-commit:${wid}:${sha}`,
    (signal) => apiFetch("GET", `/workspaces/${encodeURIComponent(wid)}/commit/${encodeURIComponent(sha)}`, null, { signal }),
    { deps: [wid, sha] }
  );

  if (diff.loading && !diff.data) {
    return (
      <div className="muted text-sm" style={{ padding: "8px 28px" }}>Loading diff…</div>
    );
  }
  if (diff.error) {
    return (
      <div style={{ padding: "8px 28px" }}>
        <Banner
          kind="error"
          title={diff.error.title || "Couldn't load diff"}
          detail={diff.error.detail || diff.error.message}
        />
      </div>
    );
  }
  const files = diff.data?.files || [];
  if (files.length === 0 && diff.data?.files_hidden) {
    return (
      <div className="muted text-sm" style={{ padding: "8px 28px" }}>
        This commit changes the workspace runtime's state; its file changes are visible to admins only.
      </div>
    );
  }
  if (files.length === 0) {
    return (
      <div className="muted text-sm" style={{ padding: "8px 28px" }}>
        Trailer-only commit, no file changes.
      </div>
    );
  }
  return (
    <div style={{ padding: "6px 28px 10px", display: "flex", flexDirection: "column", gap: 8 }}>
      {diff.data?.body && (
        <pre className="mono text-sm muted" style={{ margin: 0, whiteSpace: "pre-wrap" }}>
          {diff.data.body}
        </pre>
      )}
      {files.map((f) => (
        <div key={f.path} style={{ border: "1px solid var(--border)", borderRadius: 4 }}>
          <div style={{ padding: "4px 8px", background: "var(--bg-2)", display: "flex", alignItems: "center", gap: 8, borderBottom: "1px solid var(--border)" }}>
            <span
              className="mono"
              style={{
                fontSize: 11, padding: "0 4px", borderRadius: 2,
                background: "var(--bg-1)",
                color: (
                  f.status === "A" ? "var(--green)"
                  : f.status === "D" ? "var(--red)"
                  : f.status === "M" ? "var(--blue)"
                  : "var(--text-3)"
                ),
              }}
            >{f.status}</span>
            <span className="mono text-sm">{f.path}</span>
          </div>
          {f.patch ? (
            <pre className="mono text-sm" style={{ margin: 0, padding: 8, overflow: "auto", maxHeight: 360, background: "var(--bg-1)" }}>
              {f.patch.split("\n").map((line, i) => {
                let color = "var(--text-2)";
                if (line.startsWith("+") && !line.startsWith("+++")) color = "var(--green)";
                else if (line.startsWith("-") && !line.startsWith("---")) color = "var(--red)";
                else if (line.startsWith("@@")) color = "var(--violet)";
                return (
                  <div key={i} style={{ color }}>{line || " "}</div>
                );
              })}
            </pre>
          ) : (
            <div className="muted text-sm" style={{ padding: 8 }}>(binary or no diff)</div>
          )}
        </div>
      ))}
    </div>
  );
}

// ============================================================================
// Channels tab - workspace-owned reply binding
// ============================================================================

function WS_ChannelsTab({ wid, ws, pushToast }) {
  const { useResource, useMutation, apiFetch } = window.primerApi;
  const [showLink, setShowLink] = React.useState(false);

  // The standing reply binding lives on the workspace row itself.
  const wsData = ws.data || {};
  const currentBinding = wsData.reply_binding || null;
  const linkedChannelId = currentBinding?.channel_id || null;
  const boundAnchor = currentBinding?.anchor || null;

  // Fetch channels list for display (label) + link picker: every page (PR_fetchAllPages)
  const channelsList = useResource(
    "workspace-channels-options",
    (signal) => PR_fetchAllPages("/channels", { signal, apiFetch }),
    {}
  );
  const channels = channelsList.data?.items ?? [];

  const linkedChannel = linkedChannelId
    ? channels.find((c) => c.id === linkedChannelId) || null
    : null;

  const unlink = useMutation(
    () => apiFetch("DELETE", `/workspaces/${encodeURIComponent(wid)}/reply_binding`),
    {
      invalidates: [`workspace-detail:${wid}`],
      onSuccess: () => {
        if (typeof pushToast === "function") {
          pushToast({ kind: "warning", title: "Reply binding cleared" });
        }
        ws.refetch && ws.refetch();
      },
      onError: _wsToastErr(pushToast, "Unlink failed"),
    }
  );

  return (
    <div style={{ padding: 14 }}>
      <div style={{ display: "flex", alignItems: "center", marginBottom: 10 }}>
        <div>
          <div className="text-sm" style={{ fontWeight: 600 }}>Reply binding</div>
          <div className="text-sm muted">
            The standing outbound channel for this workspace's session gates
            (ask_user / approvals / inform_user / final result).
          </div>
        </div>
        <div style={{ marginLeft: "auto", display: "flex", gap: 8 }}>
          {linkedChannelId && (
            <Btn
              size="sm"
              kind="danger"
              icon="x"
              disabled={unlink.loading}
              onClick={() => unlink.mutate()}
            >
              {unlink.loading ? "Unlinking…" : "Unlink"}
            </Btn>
          )}
          <Btn size="sm" kind="primary" icon="plus" onClick={() => setShowLink(true)}>
            {linkedChannelId ? "Change channel" : "Link channel"}
          </Btn>
        </div>
      </div>

      {ws.error && !wsData.id ? (
        <Banner
          kind="error"
          title={ws.error.title || "Couldn't load workspace"}
          detail={ws.error.detail || ws.error.message}
          actions={<Btn size="sm" icon="refresh" onClick={ws.refetch}>Retry</Btn>}
        />
      ) : !linkedChannelId ? (
        <div className="empty">
          <div className="ico-wrap"><Icon name="bell" size={18} /></div>
          <div className="head">No reply binding set</div>
          <div className="sub">Bind an external channel (Slack, Telegram, Discord) to forward this workspace's session gates and final results to that channel.</div>
          <div className="actions">
            <Btn size="sm" kind="primary" icon="plus" onClick={() => setShowLink(true)}>Link channel</Btn>
          </div>
        </div>
      ) : (
        <div className="panel">
          <div className="panel-body">
            <dl className="kv" style={{ gridTemplateColumns: "140px 1fr" }}>
              <dt>channel id</dt>
              <dd className="mono">{linkedChannelId}</dd>
              {boundAnchor && (
                <>
                  <dt>anchor</dt>
                  <dd className="mono">{boundAnchor}</dd>
                </>
              )}
              {linkedChannel && linkedChannel.label && (
                <>
                  <dt>label</dt>
                  <dd>{linkedChannel.label}</dd>
                </>
              )}
              {linkedChannel && linkedChannel.provider_id && (
                <>
                  <dt>provider</dt>
                  <dd className="mono">{linkedChannel.provider_id}</dd>
                </>
              )}
            </dl>
          </div>
        </div>
      )}

      {showLink && (
        <WS_LinkChannelModal
          wid={wid}
          channels={channels}
          channelsList={channelsList.data}
          boundChannelId={linkedChannelId}
          boundAnchor={boundAnchor}
          onClose={() => setShowLink(false)}
          onLinked={() => { ws.refetch && ws.refetch(); }}
          pushToast={pushToast}
        />
      )}
    </div>
  );
}

function WS_LinkChannelModal({ wid, channels, channelsList, boundChannelId, boundAnchor, onClose, onLinked, pushToast }) {
  const { useMutation, apiFetch } = window.primerApi;
  // A re-save starts from the binding the workspace already has: its channel, and the anchor a tool set (round 2 of #932, item 8:
  // the modal used to start blank and send the stored anchor back as null, dropping it). Picking another channel blanks the
  // anchor: a thread id belongs to one room.
  const [channelId, setChannelId] = React.useState(
    boundChannelId && channels.some((c) => c.id === boundChannelId) ? boundChannelId : ((channels[0] && channels[0].id) || "")
  );
  const [anchor, setAnchor] = React.useState(boundAnchor || "");

  const pickChannel = (id) => {
    setChannelId(id);
    if (id !== boundChannelId) setAnchor("");
  };

  const link = useMutation(
    (body) => apiFetch("PUT", `/workspaces/${encodeURIComponent(wid)}/reply_binding`, body),
    {
      invalidates: [`workspace-detail:${wid}`],
      onSuccess: () => {
        onClose();
        if (typeof onLinked === "function") onLinked();
        if (typeof pushToast === "function") {
          pushToast({ kind: "success", title: "Reply binding set" });
        }
      },
      onError: _wsToastErr(pushToast, "Link failed"),
    }
  );

  const onLink = () => {
    if (!channelId) return;
    link.mutate({ channel_id: channelId, anchor: anchor || null });
  };

  return (
    <Modal
      title="Link channel"
      onClose={onClose}
      footer={
        <>
          <Btn kind="ghost" onClick={onClose}>Cancel</Btn>
          <Btn kind="primary" icon="check" disabled={!channelId || link.loading} onClick={onLink}>
            {link.loading ? "Linking…" : "Link channel"}
          </Btn>
        </>
      }
    >
      <div className="field" style={{ marginBottom: 12 }}>
        <label className="field-label">workspace <span className="hint">auto-filled</span></label>
        <input className="input mono" value={wid} readOnly style={{ width: "100%" }} />
      </div>
      <div className="field">
        <label className="field-label">channel</label>
        {channels.length === 0 ? (
          <div className="muted text-sm">No channels registered. Create one under Channels first.</div>
        ) : (
          <select
            className="select mono"
            style={{ width: "100%" }}
            value={channelId}
            onChange={(e) => pickChannel(e.target.value)}
          >
            {channels.map((c) => (
              <option key={c.id} value={c.id}>
                {c.id}{c.label ? ` · ${c.label}` : ""}
              </option>
            ))}
          </select>
        )}
        <PR_PagedNote list={channelsList} noun="channels" testid="ws-link-channels-note" />
      </div>
      <div className="field" style={{ marginTop: 12 }}>
        <label className="field-label">anchor <span className="hint">optional</span></label>
        <input
          className="input mono"
          style={{ width: "100%" }}
          value={anchor}
          placeholder="room / thread id"
          onChange={(e) => setAnchor(e.target.value)}
        />
        <div className="muted text-sm" style={{ marginTop: 4 }}>
          optional - the default room/thread to post into
        </div>
      </div>
    </Modal>
  );
}

// ============================================================================
// Config tab — derived from ws.data (no extra fetch)
// ============================================================================

// Terminal — user access. Backed by the REAL WorkspaceRow field + PUT
// endpoint (batch-1 fix: the field never existed at all before, so the
// integrated terminal's non-admin gate could never actually be granted
// regardless of operator intent -- terminal.py read it off the wrong
// object entirely). This toggle is genuinely wired, not the prototype's
// static "always on" stub (component-inventory finding #8).
function WS_TerminalAccessToggle({ wid, ws }) {
  const { apiFetch } = window.primerApi;
  const data = ws.data || {};
  const [busy, setBusy] = React.useState(false);
  const [err, setErr] = React.useState(null);
  const enabled = !!data.terminal_user_access;
  // Only an admin may grant or revoke it (security review 2026-10-08, INJ-01: the server answers anyone else 403
  // forbidden_role). Same cache key as the shell's own auth-status probe, so this costs no extra fetch.
  const status = window.primerApi.useResource(
    "auth-status",
    (signal) => apiFetch("GET", "/auth/status", null, { signal }),
    { pollMs: 0 },
  );
  const isAdmin = !!(status.data && status.data.role === "admin");
  const locked = busy || !isAdmin;

  const toggle = async () => {
    if (!isAdmin) return;
    setBusy(true);
    setErr(null);
    try {
      await apiFetch(
        "PUT", `/workspaces/${encodeURIComponent(wid)}/terminal_access`,
        { enabled: !enabled },
      );
      ws.refetch();
    } catch (e) {
      setErr((e && (e.detail || e.message)) || "Could not update terminal access");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="mt-4">
      <div className="field-label" style={{ marginBottom: 6 }}>Terminal: user access</div>
      <label style={{ display: "flex", alignItems: "flex-start", gap: 10, cursor: locked ? "default" : "pointer", opacity: locked ? 0.6 : 1 }}>
        <button
          type="button"
          role="switch"
          aria-checked={enabled}
          disabled={locked}
          data-testid="workspace-terminal-access-toggle"
          onClick={toggle}
          style={{
            flex: "0 0 auto", width: 34, height: 20, borderRadius: 999,
            border: "1px solid var(--border)", padding: 0, marginTop: 1,
            background: enabled ? "var(--accent)" : "var(--bg-2)",
            position: "relative", cursor: locked ? "default" : "pointer",
            transition: "background 0.12s ease",
          }}
        >
          <span
            style={{
              position: "absolute", top: 1, left: enabled ? 15 : 1,
              width: 16, height: 16, borderRadius: "50%",
              background: enabled ? "var(--accent-fg)" : "var(--text-3)",
              transition: "left 0.12s ease",
            }}
          />
        </button>
        <span style={{ fontSize: 13, lineHeight: 1.4 }}>
          Let non-admin (user-role) operators open this workspace's integrated terminal.
          <span className="muted"> Restricted accounts never get a shell regardless of this toggle.</span>
        </span>
      </label>
      {!isAdmin && status.data && (
        <div className="field-help" data-testid="workspace-terminal-access-admin-only">
          Only an admin can change terminal access.
        </div>
      )}
      {err && <div className="field-help" style={{ color: "var(--red)" }} data-testid="workspace-terminal-access-error">{err}</div>}
    </div>
  );
}

function WS_ConfigTab({ wid, ws, pushToast }) {
  // Rename lives here since the Workspaces page left (platform revamp 08, Task 14): it was only on that page's cards.
  const [renaming, setRenaming] = React.useState(false);
  const [editingDetails, setEditingDetails] = React.useState(false);
  if (ws.loading && !ws.data) {
    return <div className="muted text-sm" style={{ padding: 24, textAlign: "center" }}>Loading workspace…</div>;
  }
  if (ws.error && !ws.data) {
    return (
      <div style={{ padding: 14 }}>
        <Banner
          kind="error"
          title={ws.error.title || "Couldn't load workspace"}
          detail={ws.error.detail || ws.error.message}
          actions={<Btn size="sm" icon="refresh" onClick={ws.refetch}>Retry</Btn>}
        />
      </div>
    );
  }
  const data = ws.data || {};
  return (
    <div style={{ padding: 14 }}>
      <div className="muted text-sm mb-3">
        Row materialised from <span className="mono">/v1/workspaces/{wid}</span>.
      </div>
      <dl className="kv" style={{ gridTemplateColumns: "160px 1fr" }}>
        <dt>name</dt>
        <dd data-testid="ws-config-name" style={{ display: "flex", alignItems: "center", gap: 8 }}>
          {data.name ? <span>{data.name}</span> : <span className="muted">No name</span>}
          <Btn size="sm" kind="ghost" icon="edit" data-testid="ws-config-rename" onClick={() => setRenaming(true)}>Rename</Btn>
        </dd>
        <dt>purpose</dt>
        <dd data-testid="ws-config-purpose" style={{ display: "flex", alignItems: "center", gap: 8 }}>
          {data.purpose ? <span>{data.purpose}</span> : <span className="muted">No purpose set</span>}
          <Btn size="sm" kind="ghost" icon="edit" data-testid="ws-config-edit-details" onClick={() => setEditingDetails(true)}>Edit</Btn>
        </dd>
        <dt>retention</dt>
        <dd data-testid="ws-config-retention">{data.retention === "kept" ? "Kept" : "Throwaway"}</dd>
        <dt>id</dt><dd className="mono">{data.id || wid}</dd>
        <dt>template_id</dt><dd className="mono">{data.template_id || ""}</dd>
        <dt>provider_id</dt><dd className="mono">{data.provider_id || ""}</dd>
        <dt>created_at</dt><dd className="mono">{data.created_at ? fmtDate(new Date(data.created_at)) : ""}</dd>
        <dt>exec_isolation</dt><dd data-testid="ws-config-exec-isolation" className="mono">{data.exec_isolation || ""}</dd>
      </dl>
      {data.exec_isolation === "unavailable" && (
        <div className="mt-3" data-testid="ws-exec-unavailable">
          <Banner
            kind="error"
            title="Sandbox unavailable"
            detail="this host cannot sandbox local workspace commands; install bubblewrap (with user namespaces enabled), or have an admin mark the workspace template privileged"
          />
        </div>
      )}
      <WS_TerminalAccessToggle wid={wid} ws={ws} />
      {renaming && (
        <WS_RenameWorkspaceModal
          workspace={{ id: data.id || wid, name: data.name || "" }}
          onClose={() => setRenaming(false)}
          onRenamed={() => { setRenaming(false); ws.refetch(); }}
          pushToast={pushToast || window.primerApi.toastPush}
        />
      )}
      {editingDetails && (
        <WS_WorkspaceDetailsModal
          workspace={{ id: data.id || wid, purpose: data.purpose || "", retention: data.retention || "throwaway" }}
          onClose={() => setEditingDetails(false)}
          onSaved={() => { setEditingDetails(false); ws.refetch(); }}
          pushToast={pushToast || window.primerApi.toastPush}
        />
      )}
      {data.overrides && (
        <div className="mt-4">
          <div className="field-label" style={{ marginBottom: 6 }}>Overrides</div>
          <div className="code-block" style={{ maxHeight: 360, overflow: "auto" }}>
            {JSON.stringify(data.overrides, null, 2)}
          </div>
        </div>
      )}
    </div>
  );
}

// ============================================================================
// Destroy tab — confirmation modal then DELETE
// ============================================================================

function WS_DestroyTab({ wid, pushToast, sessionsForBadge }) {
  const { useMutation, useRouter, apiFetch } = window.primerApi;
  const { navigate } = useRouter();
  const [showConfirm, setShowConfirm] = React.useState(false);
  const [cascadeError, setCascadeError] = React.useState(null);

  const items = sessionsForBadge?.data?.items ?? [];
  const active = items.filter((s) => !WS_TERMINAL.has(s.status));
  // UI-L9e: while the badge read is out, the cells printed a 0 that reads as
  // "nothing to cancel" before the destroy confirm; a loading state until it lands.
  const counting = !sessionsForBadge || sessionsForBadge.data == null;

  const destroy = useMutation(
    () => apiFetch("DELETE", `/workspaces/${encodeURIComponent(wid)}`),
    {
      // The rail's list (the Workspaces page and its workspaces:list are gone, platform revamp 08 Task 14).
      invalidates: ["nv-workspaces"],
      onSuccess: () => {
        if (typeof pushToast === "function") {
          pushToast({ kind: "warning", title: "Workspace destroyed", detail: wid });
        }
        navigate("/workspaces");
      },
      onError: (err) => {
        if (err && err.status === 409) {
          setCascadeError(err);
          return;
        }
        if (typeof pushToast === "function") {
          pushToast({
            kind: "error",
            title: err?.title || "Destroy failed",
            detail: err?.detail || err?.message,
            requestId: err?.requestId,
          });
        }
      },
    }
  );

  // The confirm stays open while the request is out: its "Destroy permanently" is busy and keeps the focus. It used to close first, so the busy state never rendered and the trap sent the focus back to an opener that
  // was natively disabled for the whole request (review of #732, B2). A refusal closes it onto the cascade Banner; a success leaves the page.
  const onConfirm = () => {
    setCascadeError(null);
    destroy.mutate().then(() => setShowConfirm(false), () => setShowConfirm(false));
  };

  return (
    <div style={{ padding: 14 }}>
      <Banner
        kind="error"
        title="Permanent action"
        detail="Destroying a workspace cancels any in-flight sessions, deletes the .state repo, and removes all files. This cannot be undone."
      />
      {cascadeError && (
        <div className="mt-3">
          <Banner
            kind="error"
            title={cascadeError.title || "Destroy blocked"}
            detail={cascadeError.detail || cascadeError.message || "Cascade conflict: resolve dependent rows first."}
          />
        </div>
      )}
      <div className="kv mt-3" style={{ gridTemplateColumns: "160px 1fr" }}>
        <dt>workspace</dt><dd className="mono">{wid}</dd>
        <dt>active sessions</dt><dd className="mono" data-testid="ws-destroy-active">{counting ? "…" : active.length} {!counting && active.length > 0 && <span className="muted">(will be cancelled)</span>}</dd>
        <dt>total sessions</dt><dd className="mono" data-testid="ws-destroy-total">{counting ? "…" : items.length}</dd>
      </div>
      <div className="mt-4">
        <Btn kind="danger" icon="trash" busy={destroy.loading} onClick={() => setShowConfirm(true)}>Destroy workspace</Btn>
      </div>

      {showConfirm && (
        <Modal
          title={`Destroy ${wid}?`}
          danger
          onClose={() => setShowConfirm(false)}
          footer={
            <>
              <Btn kind="ghost" onClick={() => setShowConfirm(false)}>Cancel</Btn>
              <Btn kind="danger" icon="trash" busy={destroy.loading} onClick={onConfirm}>Destroy permanently</Btn>
            </>
          }
        >
          <ul>
            <li><strong>{active.length}</strong> active session(s) on this workspace will be <strong>cancelled before destroy</strong>.</li>
            <li>The <span className="mono">.state</span> git repo will be deleted <strong>permanently</strong>: turn history will be gone.</li>
            <li>Any files written by sessions are removed.</li>
            <li>This cannot be undone.</li>
          </ul>
        </Modal>
      )}
    </div>
  );
}

// ============================================================================
// Diagnostic modal — POSTs to /v1/workspaces/{id}/diagnostic with a
// whitelisted command (echo, pwd, whoami, uname, ls) and renders
// stdout/stderr/exit_code. Surfaces the backend whitelist as a <select>
// so users can't trip the 400 by typing a non-whitelisted head token.
// ============================================================================

function WS_DiagnosticModal({ workspaceId, onClose }) {
  const { apiFetch } = window.primerApi;
  const [command, setCommand] = React.useState("echo");
  const [args, setArgs] = React.useState("hello");
  const [result, setResult] = React.useState(null);
  const [error, setError] = React.useState(null);
  const [busy, setBusy] = React.useState(false);

  const run = async () => {
    setBusy(true);
    setError(null);
    setResult(null);
    try {
      const trimmedArgs = (args || "").trim();
      const fullCommand = trimmedArgs ? `${command} ${trimmedArgs}` : command;
      const data = await apiFetch(
        "POST",
        `/workspaces/${encodeURIComponent(workspaceId)}/diagnostic`,
        { command: fullCommand }
      );
      setResult(data);
    } catch (e) {
      // apiFetch throws an ApiError with .title/.detail/.message — fall back
      // to a plain string for native errors (network, etc.).
      const detail = e?.detail || e?.message || String(e);
      setError(typeof detail === "string" ? detail : JSON.stringify(detail));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      title="Run diagnostic command"
      onClose={onClose}
      footer={
        <>
          <Btn kind="ghost" onClick={onClose}>Close</Btn>
          <Btn kind="primary" icon="zap" disabled={busy} onClick={run}>Run</Btn>
        </>
      }
    >
      <div className="field" style={{ marginBottom: 12 }}>
        <label className="field-label">workspace <span className="hint">auto-filled</span></label>
        <input className="input mono" value={workspaceId} readOnly style={{ width: "100%" }} />
      </div>
      <div className="field" style={{ marginBottom: 12 }}>
        <label className="field-label">command <span className="hint">whitelisted</span></label>
        <select
          className="select mono"
          style={{ width: "100%" }}
          value={command}
          onChange={(e) => setCommand(e.target.value)}
        >
          <option value="echo">echo</option>
          <option value="pwd">pwd</option>
          <option value="whoami">whoami</option>
          <option value="uname">uname</option>
          <option value="ls">ls</option>
        </select>
      </div>
      <div className="field" style={{ marginBottom: 12 }}>
        <label className="field-label">arguments <span className="hint">optional</span></label>
        <input
          className="input mono"
          value={args}
          onChange={(e) => setArgs(e.target.value)}
          placeholder="(optional)"
          style={{ width: "100%" }}
        />
      </div>
      {error && (
        <div style={{ marginTop: 8 }}>
          <Banner kind="error" title="Diagnostic failed" detail={error} />
        </div>
      )}
      {result && (
        <div style={{ marginTop: 8 }}>
          <div className="muted text-sm" style={{ marginBottom: 6 }}>
            exit_code: <span className="mono">{result.exit_code}</span>
            {typeof result.duration_seconds === "number" && (
              <> · duration: <span className="mono">{result.duration_seconds.toFixed(3)}s</span></>
            )}
          </div>
          {result.stdout && (
            <pre className="mono" style={{ maxHeight: 240, overflow: "auto", background: "var(--bg-2)", padding: 8, borderRadius: 4, fontSize: 12 }}>
              stdout:{"\n"}{result.stdout}
            </pre>
          )}
          {result.stderr && (
            <pre className="mono" style={{ maxHeight: 240, overflow: "auto", background: "var(--bg-2)", padding: 8, borderRadius: 4, fontSize: 12 }}>
              stderr:{"\n"}{result.stderr}
            </pre>
          )}
          {!result.stdout && !result.stderr && (
            <div className="muted text-sm">(no output)</div>
          )}
        </div>
      )}
    </Modal>
  );
}

window.WorkspaceDetail = WorkspaceDetail;
// Reusable detail panels — surfaced to window.* so the Studio's Workspace
// Settings overlay (studio-settings.jsx) can render the SAME components for
// the orphaned channels/reply-binding · config · git-log · destroy features
// without reimplementing them. WorkspaceDetail continues to reference these
// via their in-file bindings; the exports are additive.
window.WS_ChannelsTab = WS_ChannelsTab;
window.WS_ConfigTab = WS_ConfigTab;
window.WS_LogTab = WS_LogTab;
window.WS_DestroyTab = WS_DestroyTab;
