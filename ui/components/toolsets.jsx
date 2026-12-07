/* global React, Icon, Btn, Modal, Banner, CardList, Card, Fab, relativeTime, CapabilityBadges, FormField, PR_fetchAllPages, PR_fetchAllFind, PR_PagedNote */

// Toolsets page + detail wired to the real API. The Designer's mock-data
// scaffold was replaced in Phase 2 — every fetch goes through
// window.primerApi.{apiFetch, useResource, useMutation}. Cache-key convention
// follows other components: "toolsets:list", "toolset-detail:${tid}",
// "toolset-tools:${tid}" (also used by agents.jsx for the same per-toolset
// /tools fetch — single canonical key keeps invalidation in sync across
// pages), "toolsets:approval-policies".
//
// Babel-standalone shares the global scope across <script> tags so every
// top-level binding in this file is prefixed with TS_ to avoid name clashes
// with agents.jsx (AG_TABS), providers.jsx (PROVIDER_FIELDS), and
// workspaces.jsx (WS_TERMINAL).

// The built-in toolset ids, in catalogue order: a copy of
// primer/api/routers/providers.py _BUILTIN_TOOLSETS that
// tests/ui/test_toolset_builtin_ids.py pins to it. The New toolset hint names them.
const TS_BUILTIN_RESERVED_IDS = ["system", "workspaces", "collections", "misc", "web", "trigger", "workspace_ext", "crud", "canvas", "diagnostics"];

// Internal-search status + dialog helpers for the Collections toolset card
// (Revamp 06 Task 5; Task 6 wires them into the page). Plain JS, no JSX:
// tests/ui/test_toolsets_internal_search.py slices this block (from
// TS_BUILTIN_RESERVED_IDS to TS_TABS) out of the file and runs it in MiniRacer.
const TS_INTERNAL_SEARCH_DIALOG = {
  title: "Internal search is off",
  message: "Internal search indexes the system collection, the map of this install's agents, graphs, collections and tools, so agents can search it by meaning with the Collections toolset's search tool. While it is off, that search matches keywords only.",
  confirmLabel: "Open Internal collections",
  cancelLabel: "Close",
};

function TS_openInternalSearchDialog(con) {
  return Promise.resolve(window.confirmDialog(TS_INTERNAL_SEARCH_DIALOG)).then(function (ok) {
    if (ok) con.openOverlay("internal-collections", null, null);
    return ok;
  });
}

function TS_toolsetCardStatus(row, con) {
  if (row.available === false) return { label: "unavailable", tone: "error" };
  if (row.id === "collections" && row.internal_search === false) {
    const status = { label: "Internal search: off", tone: "warn", testid: "ts-internal-search-chip" };
    if (con && con.role === "admin" && typeof con.openOverlay === "function") {
      status.onClick = function () { return TS_openInternalSearchDialog(con); };
    }
    return status;
  }
  // The normal state says nothing: only an exception carries a status.
  return null;
}

const TS_TABS = [
  { id: "config", label: "Config", icon: "settings" },
  { id: "tools", label: "Tools", icon: "tools" },
  { id: "sessions", label: "Sessions", icon: "zap" },
];

function _tsToastErr(pushToast, fallbackTitle) {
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

// ============================================================================
// Unified toolsets list (built-in + user)
// ============================================================================

function ToolsetsPage({ pushToast }) {
  const { useResource, useRouter, useViewport, apiFetch } = window.primerApi;
  const { navigate } = useRouter();
  const { isMobile } = useViewport();

  // /v1/tools is the merged catalogue: each entry has {id, builtin,
  // tagline, available, tools[]}. Cheaper than fetching /toolsets and
  // /toolsets/builtin separately, and gives us the same row shape for
  // both kinds.
  const catalogue = useResource(
    "toolsets:catalogue",
    (signal) => apiFetch("GET", "/tools", null, { signal }),
    { pollMs: null }
  );

  const [createOpen, setCreateOpen] = React.useState(false);
  const [textFilter, setTextFilter] = React.useState("");
  const [kindFilter, setKindFilter] = React.useState("");

  const items = catalogue.data?.items ?? [];
  const filtered = React.useMemo(() => {
    let arr = items;
    if (textFilter) {
      const q = textFilter.toLowerCase();
      arr = arr.filter((t) => (t.id || "").toLowerCase().includes(q)
        || (t.label || "").toLowerCase().includes(q));
    }
    if (kindFilter === "builtin") arr = arr.filter((t) => t.builtin);
    if (kindFilter === "user") arr = arr.filter((t) => !t.builtin);
    if (kindFilter === "available") arr = arr.filter((t) => t.available);
    return arr;
  }, [items, textFilter, kindFilter]);

  // ACL-P6-T3: the marker's viewer + the looked-up owner names (one batched
  // lookup for the page).
  const con = (typeof NV_useConsole === "function") ? NV_useConsole() : null;
  const meId = (con && con.viewer && (con.viewer.user_id || con.viewer.id)) || null;
  const ownerIds = React.useMemo(() => {
    const out = [];
    items.forEach((t) => {
      ((t.access && t.access.owners) || []).forEach((o) => { if (out.indexOf(o) < 0) out.push(o); });
    });
    return out;
  }, [items]);
  const ownerNames = window.SHR_useUserNames(ownerIds);

  return (
    <div className="col" style={{ gap: 14 }}>
      <div className="filter-bar">
        <div className="input-icon">
          <Icon name="search" size={13} className="icon" />
          <input
            className="input"
            aria-label="Filter toolsets"
            placeholder="Filter toolsets"
            value={textFilter}
            onChange={(e) => setTextFilter(e.target.value)}
          />
        </div>
        <div className="sep-v" />
        <select
          className="select"
          aria-label="Filter by kind"
          value={kindFilter}
          onChange={(e) => setKindFilter(e.target.value)}
        >
          <option value="">all kinds</option>
          <option value="builtin">built-in</option>
          <option value="user">user</option>
          <option value="available">available only</option>
        </select>
        <div style={{ marginLeft: "auto", display: "flex", gap: 6 }}>
          <Btn size="sm" kind="ghost" icon="refresh" onClick={catalogue.refetch}>Refresh</Btn>
          <Btn size="sm" kind="primary" icon="plus" onClick={() => setCreateOpen(true)}>New toolset</Btn>
        </div>
      </div>

      {isMobile ? (
        catalogue.loading && items.length === 0 ? (
          <div className="muted text-sm" style={{ padding: 20, textAlign: "center" }}>Loading…</div>
        ) : catalogue.error && items.length === 0 ? (
          <Banner
            kind="error"
            title={catalogue.error.title || "Couldn't load toolsets"}
            detail={catalogue.error.detail || catalogue.error.message}
            actions={<Btn size="sm" icon="refresh" onClick={catalogue.refetch}>Retry</Btn>}
          />
        ) : (
          <CardList
            items={filtered}
            empty="No toolsets match"
            renderCard={(t) => {
              const kindLabel = t.builtin ? "built-in" : "user";
              const kindColor = t.builtin ? "var(--blue)" : "var(--accent)";
              const authState = window.TS_cardAuthStatus && window.TS_cardAuthStatus(t);
              const statusPill = authState ? (
                <span className={`pill ${authState.tone === "ok" ? "pill-ended" : "pill-cancelled"}`} title={authState.title || undefined}>
                  <span className="dot"></span>{authState.label}
                </span>
              ) : t.available ? (
                <span className="pill pill-ended"><span className="dot"></span>available</span>
              ) : (
                <span className="pill pill-cancelled" title={t.unavailable_reason || ""}><span className="dot"></span>unavailable</span>
              );
              return (
                <Card
                  title={t.id}
                  subtitle={
                    <span className="pill" style={{ color: kindColor, borderColor: "var(--border)", background: "var(--bg-2)" }}>
                      <span className="dot" style={{ background: kindColor }}></span>
                      {kindLabel}
                    </span>
                  }
                  pill={statusPill}
                  meta={`${(t.tools || []).length} tool${(t.tools || []).length === 1 ? "" : "s"}${t.tagline ? " · " + t.tagline : ""}`}
                  onClick={() => navigate("/toolsets/" + t.id)}
                />
              );
            }}
          />
        )
      ) : (
      <div className="tbl-wrap">
        <table className="tbl">
          <thead>
            <tr>
              <th>ID</th>
              <th>Kind</th>
              <th>Status</th>
              <th>Tools</th>
              <th>Tagline</th>
            </tr>
          </thead>
          <tbody>
            {catalogue.loading && items.length === 0 ? (
              <tr><td colSpan={5} className="muted text-sm" style={{ padding: 20, textAlign: "center" }}>Loading…</td></tr>
            ) : catalogue.error && items.length === 0 ? (
              <tr><td colSpan={5} style={{ padding: 20, textAlign: "center" }}>
                <span style={{ color: "var(--red)" }}>{catalogue.error.title || catalogue.error.message}</span>
                {" · "}<a onClick={catalogue.refetch} style={{ cursor: "pointer" }}>Retry</a>
              </td></tr>
            ) : filtered.length === 0 ? (
              <tr><td colSpan={5} className="muted text-sm" style={{ padding: 20, textAlign: "center" }}>No toolsets match.</td></tr>
            ) : filtered.map((t) => {
              const kindLabel = t.builtin ? "built-in" : "user";
              const kindColor = t.builtin ? "var(--blue)" : "var(--accent)";
              const authState = window.TS_cardAuthStatus && window.TS_cardAuthStatus(t);
              return (
                <tr key={t.id} onClick={() => navigate("/toolsets/" + t.id)} style={{ cursor: "pointer" }}>
                  <td className="mono">
                    {t.id}
                    <SHR_AccessMarkers access={t.access} me={meId} names={ownerNames} />
                  </td>
                  <td>
                    <span className="pill" style={{ color: kindColor, borderColor: "var(--border)", background: "var(--bg-2)" }}>
                      <span className="dot" style={{ background: kindColor }}></span>
                      {kindLabel}
                    </span>
                  </td>
                  <td>
                    {authState ? (
                      <span className={`pill ${authState.tone === "ok" ? "pill-ended" : "pill-cancelled"}`} title={authState.title || undefined}>
                        <span className="dot"></span>{authState.label}
                      </span>
                    ) : t.available ? (
                      <span className="pill pill-ended"><span className="dot"></span>available</span>
                    ) : (
                      <span
                        className="pill pill-cancelled"
                        title={t.unavailable_reason || ""}
                      ><span className="dot"></span>unavailable</span>
                    )}
                  </td>
                  <td className="mono muted text-sm tabular num">{(t.tools || []).length}</td>
                  <td className="muted text-sm" style={{ maxWidth: 360, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                    {t.tagline || ""}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      )}

      {isMobile && (
        <Fab icon="plus" label="New toolset" onClick={() => setCreateOpen(true)} />
      )}

      {createOpen && (
        <TS_NewToolsetModal
          onClose={() => setCreateOpen(false)}
          onCreate={(row) => {
            setCreateOpen(false);
            if (typeof pushToast === "function") {
              pushToast({ kind: "success", title: "Toolset created", detail: row.id });
            }
            catalogue.refetch();
            navigate("/toolsets/" + row.id);
          }}
          pushToast={pushToast}
        />
      )}
    </div>
  );
}

function _tsTransport(t) {
  return t?.config?.transport || null;
}

function _tsTarget(t) {
  const cfg = t?.config?.config || {};
  if (cfg.url) return cfg.url;
  if (Array.isArray(cfg.command) && cfg.command.length > 0) return cfg.command.join(" ");
  if (typeof cfg.command === "string") return cfg.command;
  return null;
}

// ---- a 422's errors, where the toolset form draws them (audit G4-05) ----
// pydantic names a field inside a union through the member it tried, so a loc is not the field's path: a refused token endpoint comes back as
// ["config", "function-after[_validate_config_matches_transport(), McpConfig]", "config", "HttpConfig", "oauth", "token_endpoint"], and the
// PUT route validates the body itself, so its locs have no leading "body". These are the union members a toolset's config can be
// (primer/model/providers/toolset.py). A member missing from the list stays in the key, so its error lands in the form's banner, not nowhere.
const TS_CONFIG_MEMBERS = ["McpConfig", "PythonConfig", "StdioConfig", "HttpConfig"];

// One loc as { key, members }. The key is the path FastAPI gives a body field ("body.config.config.oauth.token_endpoint") with the union
// segments taken out: a validator wrapper ("function-after[...]") and a member's class name. `members` lists the members those segments named.
function TS_errorPath(loc) {
  const members = [];
  const kept = [];
  (Array.isArray(loc) ? loc : []).forEach(function (part) {
    const segment = String(part);
    const wrapper = /^[a-z]+(?:-[a-z]+)*\[(.*)\]$/.exec(segment);
    if (wrapper) {
      const named = /(\w+)\s*$/.exec(wrapper[1]);
      if (named && TS_CONFIG_MEMBERS.indexOf(named[1]) >= 0) members.push(named[1]);
      return;
    }
    if (TS_CONFIG_MEMBERS.indexOf(segment) >= 0) {
      members.push(segment);
      return;
    }
    kept.push(segment);
  });
  if (kept[0] !== "body" && kept[0] !== "query" && kept[0] !== "path") kept.unshift("body");
  return { key: kept.join("."), members: members };
}

// The union members a body chose. pydantic reports every member of a union that failed, so a bad token endpoint on an http toolset also
// brings StdioConfig's "command: Field required" and four PythonConfig errors: those are about a shape the operator did not pick.
function TS_bodyMembers(provider, transport) {
  return provider === "python"
    ? ["PythonConfig"]
    : ["McpConfig", transport === "stdio" ? "StdioConfig" : "HttpConfig"];
}

// A 422's error list as { key: message }, keeping the errors of the members the body chose (`chosen`). When that keeps none (a member this
// form does not know), every error is kept: a refusal is never drawn nowhere. pydantic's "Value error, " prefix is dropped.
function TS_fieldErrorsOf(errors, chosen) {
  const all = (Array.isArray(errors) ? errors : []).map(function (fe) {
    const path = TS_errorPath(fe && fe.loc);
    const msg = String((fe && fe.msg) || "Invalid value").replace(/^Value error, /, "");
    return { key: path.key, members: path.members, msg: msg };
  });
  const mine = all.filter(function (e) {
    return e.members.every(function (m) { return (chosen || []).indexOf(m) >= 0; });
  });
  const out = {};
  (mine.length ? mine : all).forEach(function (e) {
    out[e.key] = out[e.key] && out[e.key] !== e.msg ? out[e.key] + " " + e.msg : e.msg;
  });
  return out;
}

// The error keys the form draws under one of its fields, for what is on screen now: the id, the provider, the stdio command or the URL, and
// the auth section's fields for its mode (TS_authErrorKeys). Every other error goes to the form's banner.
function TS_shownErrorKeys(provider, transport, authForm) {
  const keys = ["body.id", "body.provider"];
  if (provider !== "mcp") return keys;
  if (transport === "stdio") return keys.concat(["body.config.config.command"]);
  const auth = window.TS_authErrorKeys ? window.TS_authErrorKeys(authForm) : [];
  return keys.concat(["body.config.config.url"], auth.map(function (k) { return "body.config.config." + k; }));
}

// The errors no field draws, as { key, label, msg }; the label is the path an operator recognises ("oauth", "headers.X-Tenant"), without
// "body." and the config's "config.config.", and empty for an error about the whole body.
function TS_unshownErrors(fieldErrors, shownKeys) {
  return Object.keys(fieldErrors || {})
    .filter(function (key) { return shownKeys.indexOf(key) < 0; })
    .map(function (key) {
      const label = key === "body" ? "" : key.replace(/^body\./, "").replace(/^config\.config\./, "");
      return { key: key, label: label, msg: fieldErrors[key] };
    });
}

// Whether a freshly saved toolset has a connection to check. Only an MCP server does. A Python toolset's tools are the functions in the source the
// operator writes AFTER the create, so probing it reports "0 tools" and a "Connected" that means nothing (ADM-11).
function TS_hasConnection(row) {
  return !!row && row.provider === "mcp";
}

// Post-registration connection result shown inside the New/Edit modal: a
// loading state while we probe, then "connected · N tools" or the classified
// connection error (so a bad URL / unreachable server is obvious immediately
// instead of a silent save).
function TS_ConnectResult({ row, isEdit, probing, probe }) {
  if (!TS_hasConnection(row)) {
    return (
      <div style={{ padding: "4px 2px" }} data-testid="toolset-connect-result">
        <div className="field-help" data-testid="toolset-created-note">
          {isEdit ? "Saved" : "Created"} <span className="mono">{row.id}</span>.
          {row.provider === "python" ? " A Python toolset" : " This toolset"} has no connection to check{isEdit ? "." : ", and no tools until you write its source: the editor opens next."}
        </div>
      </div>
    );
  }
  const spinner = (
    <span
      aria-hidden="true"
      style={{
        width: 16, height: 16, flexShrink: 0, borderRadius: "50%",
        border: "2px solid var(--border)", borderTopColor: "var(--accent)",
        animation: "spin 0.8s linear infinite",
      }}
    />
  );
  return (
    <div style={{ padding: "4px 2px" }} data-testid="toolset-connect-result">
      <div className="field-help" style={{ marginBottom: 12 }}>
        {isEdit ? "Saved" : "Registered"} <span className="mono">{row.id}</span>: checking the connection.
      </div>
      {probing && (
        <div style={{ display: "flex", alignItems: "center", gap: 10, padding: "14px 12px", background: "var(--bg-2)", borderRadius: 8 }}>
          {spinner}
          <span className="muted text-sm">Connecting to the MCP server and importing tools…</span>
        </div>
      )}
      {!probing && probe && probe.ok && (
        <div
          data-testid="toolset-connect-ok"
          style={{ display: "flex", alignItems: "center", gap: 10, padding: "14px 12px", background: "var(--green-dim)", borderRadius: 8, color: "var(--green)" }}
        >
          <Icon name="check" size={16} />
          <span><strong>Connected.</strong> {probe.count} tool{probe.count === 1 ? "" : "s"} imported.</span>
        </div>
      )}
      {!probing && probe && !probe.ok && (
        <div data-testid="toolset-connect-error" style={{ padding: "14px 12px", background: "var(--red-dim)", borderRadius: 8 }}>
          <div style={{ display: "flex", alignItems: "center", gap: 10, color: "var(--red)" }}>
            <Icon name="alert" size={16} />
            <strong>Could not connect.</strong>
          </div>
          <div className="text-sm" style={{ marginTop: 6, color: "var(--text-2)", wordBreak: "break-word" }}>{probe.message}</div>
          {probe.type === "/errors/mcp-sign-in-required" ? (
            <React.Fragment>
              <div className="field-help" style={{ marginTop: 8 }}>
                This server needs a sign-in before its tools can be listed.
              </div>
              {window.TS_McpAuthPanel ? (
                <TS_McpAuthPanel toolsetId={row.id} pushToast={window.primerApi.toastPush} compact />
              ) : null}
            </React.Fragment>
          ) : null}
          <div className="field-help" style={{ marginTop: 8 }}>
            The toolset is saved, but its tools stay unavailable until it connects. Double-check the URL/command: if Primer runs in a container, <span className="mono">localhost</span> is the container, not your host (try the host IP or <span className="mono">host.docker.internal</span>).
          </div>
        </div>
      )}
    </div>
  );
}

// ============================================================================
// New toolset modal — MCP-stdio + MCP-http variants
// ============================================================================

function TS_NewToolsetModal({ onClose, onCreate, pushToast, existing }) {
  // Same modal: create when existing == null, otherwise edit. In edit
  // mode the id field locks and PUT-replaces.
  const isEdit = !!existing;
  const { useMutation, apiFetch } = window.primerApi;
  const useResource = window.primerApi.useResource;
  const useViewport = window.primerApi.useViewport;

  // Re-hydrate dict[str,str] fields back into the KV-editor pair shape.
  const _dictToPairs = (d) => d && typeof d === "object"
    ? Object.entries(d).map(([key, value]) => ({ key, value: String(value) }))
    : [];
  const _initialCommand = () => {
    const cmd = existing?.config?.config?.command;
    return Array.isArray(cmd) ? cmd.join(" ") : "";
  };
  const _initialTransport = () =>
    ["http", "sse"].includes(existing?.config?.transport)
      ? existing.config.transport
      : "stdio";

  const [id, setId] = React.useState(existing?.id || "");
  const [provider, setProvider] = React.useState(existing?.provider || "mcp");
  const [transport, setTransport] = React.useState(_initialTransport);
  const [command, setCommand] = React.useState(_initialCommand);
  const [stdioEnv, setStdioEnv] = React.useState(
    () => _dictToPairs(existing?.config?.config?.env)
  );
  const [url, setUrl] = React.useState(existing?.config?.config?.url || "");
  const [authForm, setAuthForm] = React.useState(
    () => window.TS_authFormOf
      ? window.TS_authFormOf(existing?.config?.config || {})
      : {
          mode: existing?.config?.config?.headers ? "header" : "none",
          headers: _dictToPairs(existing?.config?.config?.headers),
          scopes: "", clientId: "", clientSecret: "", resource: "", tokenEndpoint: "",
        }
  );
  const [fieldErrors, setFieldErrors] = React.useState({});
  const viewport = typeof useViewport === "function" ? useViewport() : { isMobile: false };
  const authStatus = typeof useResource === "function"
    ? useResource(
        "auth-status",
        (signal) => apiFetch("GET", "/auth/status", null, { signal }),
        { pollMs: 0 },
      )
    : { data: null };
  const isAdmin = !!(authStatus.data && authStatus.data.role === "admin");
  const existingUsesOAuth = !!(existing && existing.config && existing.config.config && existing.config.config.oauth);
  const authLocked = isEdit && existingUsesOAuth && !isAdmin;
  // "Create anyway" escape hatch. When the backend rejects the create because
  // the MCP endpoint is unreachable (400 + type "/errors/toolset-unreachable"),
  // we hold the connection message + the exact body so the operator can
  // re-submit with ?allow_unreachable=true to save it despite being down.
  const [unreachable, setUnreachable] = React.useState(null); // {message} | null
  const [lastBody, setLastBody] = React.useState(null);

  // After the row is saved we probe it (reusing the now-graceful
  // GET /toolsets/{id}/tools) so the operator sees whether it actually
  // connected and how many tools were imported -- instead of a blind save
  // with no signal. `createdRow` flips the modal from the form to the result.
  const [createdRow, setCreatedRow] = React.useState(null);
  const [probing, setProbing] = React.useState(false);
  const [probe, setProbe] = React.useState(null); // {ok:true,count} | {ok:false,message}

  React.useEffect(() => {
    // Only an MCP server has a connection to check (TS_hasConnection).
    if (!createdRow || !TS_hasConnection(createdRow)) return undefined;
    let alive = true;
    setProbing(true);
    setProbe(null);
    apiFetch("GET", "/toolsets/" + encodeURIComponent(createdRow.id) + "/tools")
      .then((res) => {
        if (alive) {
          setProbe({ ok: true, count: Array.isArray(res && res.tools) ? res.tools.length : 0 });
        }
      })
      .catch((err) => {
        if (alive) {
          setProbe({
            ok: false,
            type: err && err.type,
            message: (err && (err.detail || err.message || err.title)) || "Could not connect",
          });
        }
      })
      .finally(() => { if (alive) setProbing(false); });
    return () => { alive = false; };
  }, [createdRow, apiFetch]);

  const create = useMutation(
    // mutate({ body, allowUnreachable }): allowUnreachable appends
    // ?allow_unreachable=true so the create skips the backend connectivity
    // probe ("Create anyway"). Edit (PUT) never probes.
    ({ body, allowUnreachable }) => isEdit
      ? apiFetch("PUT", "/toolsets/" + encodeURIComponent(existing.id), body)
      : apiFetch("POST", "/toolsets" + (allowUnreachable ? "?allow_unreachable=true" : ""), body),
    {
      // A saved edit that changes OAuth settings signs the toolset out (#834 T12),
      // so refresh the open panel's status in the same T18 overlay session.
      invalidates: isEdit
        ? [
            "toolsets:list",
            "toolset-detail:" + (existing?.id || ""),
            "toolset-auth:" + (existing?.id || ""),
          ]
        : ["toolsets:list"],
      // Don't close yet -- show the connection result first (see the effect
      // above). `onCreate` fires from the "Done" button.
      onSuccess: (row) => setCreatedRow(row),
      onError: (err) => {
        if (err && err.status === 422 && Array.isArray(err.fieldErrors)) {
          // Under its field when the form draws one, else in the banner above the form (TS_unshownErrors).
          setFieldErrors(TS_fieldErrorsOf(err.fieldErrors, TS_bodyMembers(provider, transport)));
        } else if (err && err.type === "/errors/toolset-unreachable") {
          // Endpoint unreachable — surface inline with a "Create anyway"
          // button instead of a toast. Contract mirrors the backend reject in
          // primer/api/routers/providers.py (_toolset_on_pre_create).
          setUnreachable({ message: err.detail || err.message || "Could not connect to the MCP endpoint." });
        } else if (typeof pushToast === "function") {
          pushToast({
            kind: "error",
            title: err?.title || (isEdit ? "Save failed" : "Create failed"),
            detail: err?.detail || err?.message,
            requestId: err?.requestId,
          });
        }
      },
    }
  );

  const kvToDict = (pairs) => Object.fromEntries(
    pairs.map((p) => [p.key.trim(), p.value]).filter(([k]) => k.length > 0)
  );

  const submit = async () => {
    const authErrors = provider === "mcp" && transport !== "stdio" && window.TS_validateAuth
      ? window.TS_validateAuth(authForm)
      : {};
    if (Object.keys(authErrors).length) {
      const nextErrors = {};
      Object.entries(authErrors).forEach(function (entry) {
        nextErrors["body.config.config." + entry[0]] = entry[1];
      });
      setFieldErrors(nextErrors);
      return;
    }
    setFieldErrors({});
    setUnreachable(null);
    let config = null;
    if (provider === "python") {
      // Empty, deliberately. An empty module registers fine -- it just yields
      // zero tools -- so seeding a starter here only meant every new toolset
      // shipped a `greet` tool the operator never wrote, live and callable by
      // any agent bound to it, indistinguishable from an intentional one. The
      // editor's "Insert example" button is where the template belongs; that
      // way nothing is callable until someone writes it.
      config = {
        source: "",
        source_version: 1,
      };
    }
    if (provider === "mcp") {
      config = transport === "stdio"
        ? {
            transport: "stdio",
            config: {
              command: command.trim().split(/\s+/).filter(Boolean),
              env: kvToDict(stdioEnv),
            },
          }
        : {
            transport: transport,
            config: window.TS_applyAuth
              ? window.TS_applyAuth(
                  { ...(existing?.config?.config || {}), url: url.trim() },
                  authForm,
                )
              : {
                  ...(existing?.config?.config || {}),
                  url: url.trim(),
                  headers: kvToDict(authForm.headers || []),
                },
          };
    }
    const body = {
      ...(isEdit ? { id: existing.id } : (id ? { id } : {})),
      provider,
      ...(config ? { config } : {}),
    };
    // Remember the exact body so "Create anyway" can re-submit it unchanged.
    setLastBody(body);
    try { await create.mutate({ body, allowUnreachable: false }); } catch (_e) { /* surfaced via onError */ }
  };

  const canSubmit = provider === "mcp"
    ? (transport === "stdio" ? !!command.trim() : !!url.trim())
    : provider === "python";
  const formErrors = TS_unshownErrors(fieldErrors, TS_shownErrorKeys(provider, transport, authForm));

  return (
    <Modal
      title={isEdit ? `Edit toolset · ${existing.id}` : "New toolset"}
      onClose={onClose}
      footer={
        createdRow ? (
          <Btn kind="primary" icon="check" onClick={() => onCreate(createdRow)} disabled={probing} data-testid="toolset-connect-done">
            {probing ? "Connecting…" : (TS_hasConnection(createdRow) || isEdit ? "Done" : "Open the editor")}
          </Btn>
        ) : (
          <>
            <Btn kind="ghost" onClick={onClose}>Cancel</Btn>
            <Btn kind="primary" icon={isEdit ? "check" : "plus"} onClick={submit} disabled={!canSubmit || create.loading} data-testid="toolset-create-btn">
              {create.loading ? (isEdit ? "Saving…" : "Creating…") : (isEdit ? "Save changes" : "Create")}
            </Btn>
          </>
        )
      }
    >
      {createdRow ? (
        <TS_ConnectResult row={createdRow} isEdit={isEdit} probing={probing} probe={probe} />
      ) : (
      <>
      {formErrors.length > 0 && (
        <div role="alert" data-testid="toolset-form-errors" style={{ marginBottom: 12 }}>
          <Banner
            kind="error"
            title={isEdit ? "Could not save the toolset" : "Could not create the toolset"}
            detail={formErrors.map((e) => (
              <div key={e.key}>
                {e.label ? <><span className="mono">{e.label}</span>{": "}</> : null}
                {e.msg}
              </div>
            ))}
          />
        </div>
      )}
      {unreachable && (
        <div
          data-testid="toolset-unreachable"
          style={{ padding: "12px", marginBottom: 12, background: "var(--red-dim)", borderRadius: 8 }}
        >
          <div style={{ display: "flex", alignItems: "center", gap: 10, color: "var(--red)" }}>
            <Icon name="alert" size={16} />
            <strong>Endpoint unreachable.</strong>
          </div>
          <div className="text-sm" style={{ marginTop: 6, color: "var(--text-2)", wordBreak: "break-word" }}>
            {unreachable.message}
          </div>
          <div className="field-help" style={{ marginTop: 8 }}>
            The create was blocked because the MCP endpoint could not be reached. Fix the URL/headers and try again, or create it anyway and its tools will stay unavailable until it connects.
          </div>
          <div style={{ marginTop: 10 }}>
            <Btn
              size="sm"
              kind="secondary"
              icon="plus"
              data-testid="toolset-create-anyway"
              disabled={create.loading || !lastBody}
              onClick={async () => {
                setUnreachable(null);
                // Re-submit the SAME body with ?allow_unreachable=true.
                try { await create.mutate({ body: lastBody, allowUnreachable: true }); }
                catch (_e) { /* surfaced via onError */ }
              }}
            >
              {create.loading ? "Creating…" : "Create anyway"}
            </Btn>
          </div>
        </div>
      )}
      <FormField label="ID" hint={isEdit ? "locked: id cannot change after create" : "optional, the backend assigns one if blank"} err={fieldErrors["body.id"]}>
        <input
          className="input"
          data-testid="toolset-id-input"
          value={id}
          onChange={(e) => setId(e.target.value)}
          placeholder="auto-generated"
          disabled={isEdit}
          style={{ width: "100%" }}
        />
      </FormField>

      <FormField label="Provider" err={fieldErrors["body.provider"]}>
        <select
          className="select"
          data-testid="toolset-provider-select"
          value={provider}
          onChange={(e) => setProvider(e.target.value)}
          style={{ width: "100%" }}
        >
          <option value="mcp">MCP server</option>
          <option value="python">Python functions</option>
        </select>
        <div className="field-help" data-testid="toolset-builtin-hint">
          Internal toolsets ({TS_BUILTIN_RESERVED_IDS.map((tid, i) => (
            <React.Fragment key={tid}>{i ? ", " : ""}<span className="mono">{tid}</span></React.Fragment>
          ))}) are runtime built-ins: they cannot be created via this form.
        </div>
        {provider === "python" && (
          <div className="field-help warn" data-testid="toolset-python-admin-only">
            Admin only: a python toolset runs its source on the Primer host, so creating or changing one needs the admin role. Any other role gets a 403 on save.
          </div>
        )}
      </FormField>

      {provider === "mcp" && (
        <>
          <FormField label="Transport">
            <div className="chip-group" style={{ display: "inline-flex" }}>
              <span
                className={`chip ${transport === "stdio" ? "active" : ""}`}
                onClick={() => setTransport("stdio")}
              >stdio</span>
              <span
                className={`chip ${transport === "http" ? "active" : ""}`}
                onClick={() => setTransport("http")}
              >http</span>
              <span
                className={`chip ${transport === "sse" ? "active" : ""}`}
                onClick={() => setTransport("sse")}
              >sse</span>
            </div>
            <div className="field-help">
              http = streamable HTTP (modern); sse = legacy HTTP+SSE. Both use the
              same URL / headers / OAuth below.
            </div>
          </FormField>

          {transport === "stdio" ? (
            <>
              <FormField label="Command" err={fieldErrors["body.config.config.command"]}>
                <input
                  className="input mono"
                  data-testid="toolset-command-input"
                  value={command}
                  onChange={(e) => setCommand(e.target.value)}
                  placeholder="npx @modelcontextprotocol/server-github"
                  style={{ width: "100%" }}
                />
                {/*
                  T0245 / U0014 — anomaly-surface warning. The allowlist is
                  server-side (AppConfig.mcp_stdio_allowed_commands) and not
                  reachable from the UI, so we always render the warning when
                  transport=stdio is selected. First session-open will raise
                  ConfigError if the first token is not in the allowlist.
                */}
                <div className="field-help warn">
                  Space-separated argv. First token must be in <span className="mono">AppConfig.mcp_stdio_allowed_commands</span> or the first session-open call will raise ConfigError.
                </div>
                <div className="field-help warn" data-testid="toolset-stdio-admin-only">
                  Admin only: a stdio toolset launches this command on the Primer host, so creating or changing one needs the admin role. Any other role gets a 403 on save.
                </div>
              </FormField>
              <TS_KvEditor
                label="Environment"
                hint="optional · env vars set when launching the subprocess"
                pairs={stdioEnv}
                onChange={setStdioEnv}
                keyPlaceholder="GITHUB_TOKEN"
                valuePlaceholder="ghp_…"
                testid="ts-stdio-env"
                secretValues
              />
            </>
          ) : (
            <>
              <FormField label="URL" err={fieldErrors["body.config.config.url"]}>
                <input
                  className="input mono"
                  data-testid="toolset-url-input"
                  value={url}
                  onChange={(e) => setUrl(e.target.value)}
                  placeholder="https://mcp.example.com/sse"
                  disabled={authLocked}
                  style={{ width: "100%" }}
                />
                {isEdit && (
                  <div className="field-help warn" data-testid="toolset-url-secrets-reenter">
                    Changing the URL or the OAuth settings? Re-enter the header values and the OAuth client secret in the same save: stored secrets are kept only for the endpoint they were set for. Only an admin may change an OAuth toolset's URL or OAuth settings, and the change signs it out.
                  </div>
                )}
              </FormField>
              {window.TS_McpAuthSection ? (
                <TS_McpAuthSection
                  form={authForm}
                  onChange={setAuthForm}
                  errors={fieldErrors}
                  locked={authLocked}
                  isMobile={!!viewport.isMobile}
                />
              ) : (
                <TS_KvEditor
                  label="Headers"
                  hint="optional: sent on every request to the MCP server"
                  pairs={authForm.headers || []}
                  onChange={(headers) => setAuthForm({ ...authForm, headers })}
                  keyPlaceholder="Authorization"
                  valuePlaceholder="Bearer ..."
                  testid="ts-headers"
                  secretValues
                />
              )}
            </>
          )}
        </>
      )}
      </>
      )}
    </Modal>
  );
}

// Reusable key/value editor for dict[str, str] fields (env vars, HTTP headers).
// With `secretValues` the value cell is the shared secret-or-value control: a
// value may hold a whole-value ${secret:NAME} (secret references, Task 5), and
// the cell says so as the chip instead of as raw text.
function TS_KvEditor({ label, hint, pairs, onChange, keyPlaceholder, valuePlaceholder, testid, secretValues }) {
  const updateAt = (i, patch) => onChange(pairs.map((p, idx) => idx === i ? { ...p, ...patch } : p));
  const removeAt = (i) => onChange(pairs.filter((_, idx) => idx !== i));
  const add = () => onChange([...pairs, { key: "", value: "" }]);
  return (
    <FormField label={label} hint={hint}>
      {pairs.length === 0 && <div className="field-help muted">none</div>}
      {pairs.map((p, i) => (
        <div key={i} style={{ display: "flex", gap: 6, marginTop: 4, alignItems: "flex-start" }}>
          <input
            className="input mono"
            value={p.key}
            aria-label={label + " key " + (i + 1)}
            data-testid={testid ? testid + "-key-" + i : undefined}
            onChange={(e) => updateAt(i, { key: e.target.value })}
            placeholder={keyPlaceholder}
            style={{ flex: 1 }}
          />
          {secretValues ? (
            <div style={{ flex: 2, minWidth: 0 }}>
              <window.SR_SecretValue
                testid={testid ? testid + "-value-" + i : "ts-kv-value-" + i}
                ariaLabel={label + " value " + (i + 1)}
                value={p.value}
                onChange={(next) => updateAt(i, { value: next })}
                placeholder={valuePlaceholder}
              />
            </div>
          ) : (
            <input
              className="input mono"
              value={p.value}
              aria-label={label + " value " + (i + 1)}
              data-testid={testid ? testid + "-value-" + i : undefined}
              onChange={(e) => updateAt(i, { value: e.target.value })}
              placeholder={valuePlaceholder}
              style={{ flex: 2 }}
            />
          )}
          <Btn size="sm" kind="ghost" onClick={() => removeAt(i)} title="Remove">×</Btn>
        </div>
      ))}
      <div style={{ marginTop: 6 }}>
        <Btn size="sm" kind="ghost" icon="plus" onClick={add}>Add {label.toLowerCase().replace(/s$/, "")}</Btn>
      </div>
    </FormField>
  );
}

// ============================================================================
// Toolset detail (tabbed: Config / Tools / Sessions)
// ============================================================================

// The reason a 404 toolset detail says it is not found. The retired ids
// search and _search name where search went; canvas is off, not deleted
// (the server leaves it out while canvas.agent_tools_enabled is off - an operator
// choice now that the canvas panel ships and it is on by default: audit G3-08);
// every other id says the plain thing.
function TS_notFoundReason(id) {
  if (id === "search" || id === "_search") {
    return "There is no search toolset. Agents search this install's agents, graphs, collections and tools with the Collections toolset's search tool, by meaning once internal search is on in System \u203a Internal collections.";
  }
  if (id === "canvas") {
    return "The canvas toolset is off. An operator switched it off (canvas.agent_tools_enabled); it stays out of the catalogue, and agents cannot bind its tools, until it is switched back on.";
  }
  return "There is no toolset named " + id + ". It may have been deleted, or the link is out of date.";
}

// The 404 state of the toolset detail: the console's own words, with the
// reason, and the same Back navigation as the rest of the detail.
function TS_ToolsetNotFound({ id, onBack }) {
  return (
    <div data-testid="toolset-not-found">
      <Banner
        kind="warning"
        title="Toolset not found"
        detail={<span data-testid="toolset-not-found-reason">{TS_notFoundReason(id)}</span>}
        actions={<Btn size="sm" icon="chevron-left" data-testid="toolset-not-found-back" onClick={onBack}>Back to Toolsets</Btn>}
      />
    </div>
  );
}

function ToolsetDetail({ toolsetId, pushToast }) {
  const { useResource, useMutation, useRouter, apiFetch } = window.primerApi;
  const { params, query, navigate } = useRouter();
  const id = toolsetId || params.id;
  const tab = TS_TABS.some((t) => t.id === query.tab) ? query.tab : "config";
  const setTab = (t) => navigate("/toolsets/" + id, { tab: t });

  React.useEffect(() => {
    if (!window.TS_takeOAuthReturn || !window.location || !window.history) return;
    const result = window.TS_takeOAuthReturn(window.location, window.history);
    if (!result || result.toolsetId !== id || typeof pushToast !== "function") return;
    if (result.outcome === "connected") {
      pushToast({ kind: "success", title: "Connected", detail: id });
    } else {
      pushToast({
        kind: "error",
        title: "Sign-in not completed",
        detail: window.TS_oauthReturnText(result.code),
      });
    }
  }, [id, pushToast]);

  const detail = useResource(
    "toolset-detail:" + id,
    (signal) => apiFetch("GET", "/toolsets/" + encodeURIComponent(id), null, { signal }),
    { pollMs: null, deps: [id] }
  );

  // ACL-P1 T10: the Share dialog (the header's Share button or the palette's
  // entity.share verb dispatches to it while this surface is open). The tool
  // names for the per-tool public switches ride the same key TS_ToolsTab reads,
  // so an open Tools tab shares its cache entry instead of refetching.
  const [shareOpen, setShareOpen] = window.SHR_useShareOpen();

  // ACL-P6-T3: the marker row of the detail header (the toolset's own access).
  const con = (typeof NV_useConsole === "function") ? NV_useConsole() : null;
  const meId = (con && con.viewer && (con.viewer.user_id || con.viewer.id)) || null;
  const ownerIds = React.useMemo(
    () => ((detail.data && detail.data.access && detail.data.access.owners) || []),
    [detail.data]
  );
  const ownerNames = window.SHR_useUserNames(ownerIds);

  const tsTools = useResource(
    "toolset-tools:" + id,
    (signal) => apiFetch("GET", "/toolsets/" + encodeURIComponent(id) + "/tools", null, { signal }),
    { pollMs: null, deps: [id] }
  );

  const invalidate = useMutation(
    () => apiFetch("POST", "/toolsets/" + encodeURIComponent(id) + "/invalidate"),
    {
      invalidates: ["toolset-tools:" + id, "toolset-detail:" + id],
      onSuccess: () => {
        if (typeof pushToast === "function") {
          pushToast({ kind: "success", title: "Cache dropped", detail: id });
        }
      },
      onError: _tsToastErr(pushToast, "Invalidate failed"),
    }
  );

  const [confirmDelete, setConfirmDelete] = React.useState(false);
  const [cascadeError, setCascadeError] = React.useState(null);

  const del = useMutation(
    () => apiFetch("DELETE", "/toolsets/" + encodeURIComponent(id)),
    {
      invalidates: ["toolsets:list"],
      onSuccess: () => {
        if (typeof pushToast === "function") {
          pushToast({ kind: "warning", title: "Toolset deleted", detail: id });
        }
        navigate("/toolsets");
      },
      onError: (err) => {
        if (err && err.status === 409) {
          // Cascade conflict — surface inline in the delete modal so the
          // operator can see which ToolApprovalPolicy still references this
          // toolset before the delete clears.
          setCascadeError(err);
        } else if (typeof pushToast === "function") {
          pushToast({
            kind: "error",
            title: err?.title || "Delete failed",
            detail: err?.detail || err?.message,
            requestId: err?.requestId,
          });
        }
      },
    }
  );

  if (detail.loading && !detail.data) {
    return (
      <div className="col" style={{ gap: 14 }}>
        <TS_DetailActions onInvalidate={null} onDelete={null} onBack={() => navigate("/toolsets")} />
        <div className="muted text-sm" style={{ padding: 40, textAlign: "center" }}>Loading…</div>
      </div>
    );
  }
  if (detail.error && !detail.data) {
    return (
      <div className="col" style={{ gap: 14 }}>
        <TS_DetailActions onInvalidate={null} onDelete={null} onBack={() => navigate("/toolsets")} />
        {detail.error.status === 404 ? (
          <TS_ToolsetNotFound id={id} onBack={() => navigate("/toolsets")} />
        ) : (
          <Banner
            kind="error"
            title={detail.error.title || "Couldn't load toolset"}
            detail={detail.error.detail || detail.error.message}
            actions={<Btn size="sm" icon="chevron-left" onClick={() => navigate("/toolsets")}>Back to list</Btn>}
          />
        )}
      </div>
    );
  }

  const ts = detail.data;

  return (
    <div className="col" style={{ gap: 14 }}>
      <TS_DetailActions
        onInvalidate={() => invalidate.mutate()}
        onDelete={() => { setCascadeError(null); setConfirmDelete(true); }}
        onBack={() => navigate("/toolsets")}
        onShare={() => setShareOpen(true)}
      />
      {ts?.access && (
        <div data-testid="toolset-access-markers">
          <SHR_AccessMarkers access={ts.access} me={meId} names={ownerNames} />
        </div>
      )}

      <div className="panel">
        <div style={{ display: "flex", alignItems: "center", borderBottom: "1px solid var(--border)", padding: "0 12px" }}>
          {TS_TABS.map((t) => (
            <button
              key={t.id}
              role="tab"
              aria-selected={tab === t.id}
              onClick={() => setTab(t.id)}
              className={tab === t.id ? "active" : ""}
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
              <Icon name={t.icon} size={13} />
              {t.label}
            </button>
          ))}
        </div>
        <div className="panel-body" style={{ padding: 0 }}>
          {tab === "config" && <TS_ConfigTab ts={ts} pushToast={pushToast} />}
          {tab === "tools" && <TS_ToolsTab id={id} ts={ts} pushToast={pushToast} onInvalidate={() => invalidate.mutate()} />}
          {tab === "sessions" && <TS_SessionsTab id={id} />}
        </div>
      </div>

      {confirmDelete && (
        <Modal
          title={`Delete ${id}?`}
          danger
          onClose={() => setConfirmDelete(false)}
          footer={
            <>
              <Btn kind="ghost" onClick={() => setConfirmDelete(false)}>Cancel</Btn>
              <Btn
                kind="danger"
                icon="trash"
                busy={del.loading}
                onClick={async () => {
                  try { await del.mutate(); setConfirmDelete(false); }
                  catch (_e) { /* onError handled inline */ }
                }}
              >Delete</Btn>
            </>
          }
        >
          {cascadeError && (
            <Banner
              kind="error"
              title={cascadeError.title || "Delete blocked"}
              detail={cascadeError.detail || cascadeError.message || "Cascade conflict: a ToolApprovalPolicy still references this toolset. Disable or delete it first."}
            />
          )}
          <ul>
            <li>Removes the toolset row from storage.</li>
            <li>Any agent referencing this toolset will fail at next session-open with a config error.</li>
            <li>A ToolApprovalPolicy referencing this toolset will block the delete with 409. Resolve it first.</li>
            <li>DELETE is NOT idempotent on entities. A second DELETE returns 404 (app spec §5).</li>
          </ul>
        </Modal>
      )}

      {shareOpen && (
        <SHR_ShareDialog
          plural="toolsets"
          id={id}
          title={id}
          allowPublicTools
          tools={(tsTools.data?.tools ?? []).map((t) => t.name || t.id)}
          onClose={() => setShareOpen(false)}
        />
      )}
    </div>
  );
}

// Internal action bar — rendered INSIDE the page body so the outer
// page-header (rendered by app.jsx) is supplemented by detail-level
// actions without double-rendering the title.
function TS_DetailActions({ onInvalidate, onDelete, onBack, onShare }) {
  return (
    <div className="page-header" style={{ marginBottom: 0, justifyContent: "flex-end" }}>
      <div className="page-actions">
        {onShare && <Btn icon="send" kind="ghost" data-testid="toolset-share" data-verb="entity.share" onClick={onShare}>Share</Btn>}
        {onInvalidate && <Btn icon="refresh" kind="ghost" onClick={onInvalidate}>Invalidate</Btn>}
        {onDelete && <Btn icon="trash" kind="danger" onClick={onDelete}>Delete</Btn>}
        {onBack && <Btn icon="chevron-left" kind="ghost" onClick={onBack}>Back</Btn>}
      </div>
    </div>
  );
}

// ============================================================================
// Config tab — read-only JSON dump
// ============================================================================

function TS_ConfigTab({ ts, pushToast }) {
  const hl = window.primerVendor?.highlightJson;
  const transport = _tsTransport(ts);
  const pretty = React.useMemo(() => JSON.stringify(ts, null, 2), [ts]);
  const [editing, setEditing] = React.useState(false);

  // A python toolset's config IS its source, so the config tab is the editor
  // rather than a JSON blob nobody can meaningfully edit by hand.
  if (ts?.provider === "python" && typeof window.PythonToolsetEditor === "function") {
    return (
      <div style={{ padding: 14 }}>
        <window.PythonToolsetEditor toolsetId={ts.id} pushToast={pushToast} />
      </div>
    );
  }

  return (
    <div style={{ padding: 14 }}>
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", marginBottom: 10, gap: 10 }}>
        <div className="muted text-sm">
          PUT-replace edit via the form. Provider <span className="mono">{ts?.provider || ""}</span>
          {transport && <> · transport <span className="mono">{transport}</span></>}
        </div>
        <div style={{ display: "flex", gap: 6, flexShrink: 0 }}>
          <Btn size="sm" icon="edit" kind="secondary" onClick={() => setEditing(true)}>Edit</Btn>
        </div>
      </div>
      {ts?.provider === "mcp" && (transport === "http" || transport === "sse") ? (
        window.TS_McpAuthPanel ? (
          <TS_McpAuthPanel toolsetId={ts.id} pushToast={pushToast} />
        ) : null
      ) : null}
      {editing && (
        <TS_NewToolsetModal
          existing={ts}
          pushToast={pushToast}
          onClose={() => setEditing(false)}
          onCreate={() => {
            setEditing(false);
            if (typeof pushToast === "function") {
              pushToast({ kind: "info", title: "Toolset updated", detail: ts.id });
            }
          }}
        />
      )}
      {hl
        ? <div className="code-block" dangerouslySetInnerHTML={{ __html: hl(pretty) }} />
        : <pre className="code-block">{pretty}</pre>}
    </div>
  );
}

// ============================================================================
// Tools tab — fetches /tools + T0711 banner + per-tool approval badges
// ============================================================================

function TS_ToolsTab({ id, ts, pushToast, onInvalidate }) {
  const { useResource, apiFetch } = window.primerApi;
  const tools = useResource(
    "toolset-tools:" + id,
    (signal) => apiFetch("GET", "/toolsets/" + encodeURIComponent(id) + "/tools", null, { signal }),
    { pollMs: null, deps: [id] }
  );
  // §12.4 of tool-approval spec: per-tool approval badge. Fetch all
  // policies once (every page, PR_fetchAllPages) and look up by (toolset_id, tool_name).
  const policies = useResource(
    "toolsets:approval-policies",
    (signal) => PR_fetchAllPages("/tool_approval_policies", { signal, apiFetch }),
    { pollMs: null, deps: [] }
  );

  if (tools.loading && !tools.data) {
    return <div className="muted text-sm" style={{ padding: 24, textAlign: "center" }}>Loading tools…</div>;
  }
  if (tools.error) {
    if (tools.error.type === "/errors/mcp-sign-in-required") {
      return (
        <div style={{ padding: 14 }}>
          <Banner
            kind="warning"
            title="Needs sign-in"
            detail="This server needs a sign-in before its tools can be listed."
          />
          {window.TS_McpAuthPanel ? (
            <TS_McpAuthPanel toolsetId={id} pushToast={pushToast} compact />
          ) : null}
        </div>
      );
    }
    // T0711 — an unreachable / erroring MCP-HTTP upstream. It now surfaces as
    // a proper 5xx (NetworkError -> 504, ProviderError -> 502, ...) rather than
    // the old leaked 500, so treat any server-side failure on an HTTP toolset
    // as the "tools unavailable" anomaly surface.
    const transport = _tsTransport(ts);
    const t711 = (transport === "http" || transport === "sse") && tools.error.status >= 500;
    if (t711) {
      return (
        <div style={{ padding: 14 }}>
          <Banner
            kind="error"
            title="Tools list unavailable"
            detail={
              "The MCP-HTTP server for this toolset is unreachable (T0711), " +
              "so its tools can't be listed. Confirm the URL is reachable, " +
              "then Invalidate to drop the cached provider and retry."
            }
            actions={
              <>
                <Btn size="sm" icon="refresh" onClick={tools.refetch}>Retry</Btn>
                {onInvalidate && <Btn size="sm" kind="ghost" onClick={onInvalidate}>Invalidate</Btn>}
              </>
            }
          />
        </div>
      );
    }
    return (
      <div style={{ padding: 14 }}>
        <Banner
          kind="error"
          title={tools.error.title || "Couldn't load tools"}
          detail={tools.error.detail || tools.error.message}
          actions={<Btn size="sm" icon="refresh" onClick={tools.refetch}>Retry</Btn>}
        />
      </div>
    );
  }
  const items = tools.data?.tools ?? [];
  if (items.length === 0) {
    return <div className="muted text-sm" style={{ padding: 24, textAlign: "center" }}>No tools exposed by this toolset.</div>;
  }
  const policyItems = policies.data?.items ?? [];
  return (
    <div style={{ padding: 14 }}>
      <div className="muted text-sm mb-3">
        {items.length} tool{items.length === 1 ? "" : "s"}. Canonical identifier is <span className="mono">id</span> (T0140/T0141), not <span className="mono">name</span>.
      </div>
      <PR_PagedNote list={policies.data} noun="approval policies" testid="ts-tools-policies-note" />
      <table className="tbl">
        <thead>
          <tr>
            <th>Name</th>
            <th>Description</th>
            <th>Capabilities</th>
            <th>Approval</th>
          </tr>
        </thead>
        <tbody>
          {items.map((tool, i) => {
            const toolName = tool.name || tool.id;
            const policy = policyItems.find(
              (p) => p.toolset_id === id && p.tool_name === toolName && p.enabled,
            );
            return (
              <tr key={tool.id || toolName || i}>
                <td className="mono">{tool.id || toolName}</td>
                <td className="muted text-sm" style={{ fontSize: 11 }}>{tool.description || tool.desc || ""}</td>
                <td><CapabilityBadges tool={tool} testid={`toolset-tool-badges-${tool.id || toolName}`} /></td>
                <td>
                  {policy ? (
                    <span
                      className="pill"
                      style={{
                        background: "var(--bg-2)",
                        color: "var(--amber)",
                        border: "1px solid var(--border)",
                      }}
                      title={`Policy ${policy.id}`}
                    >
                      <span className="dot" style={{ background: "var(--amber)" }}></span>
                      ⓘ approval: {policy.approval?.type || "required"}
                    </span>
                  ) : (
                    <span className="muted text-sm"></span>
                  )}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

// ============================================================================
// Sessions tab - the server's filter queries select the rows (ticket 01a16eaa)
// ============================================================================

function TS_SessionsTab({ id }) {
  const { useResource, useRouter, apiFetch } = window.primerApi;
  const { navigate } = useRouter();
  // The server's filter queries, not whole-table reads (ticket 01a16eaa): POST /agents/find keeps the agents whose
  // tools include this id (`tools CONTAINS id`) and POST /sessions/find keeps the sessions bound to those agents
  // (`binding.agent_id IN <the ids that came back>`), newest first, so the page cap keeps the newest. Every page of
  // each answer is read (PR_fetchAllFind); what a read left out is said under the list (PR_PagedNote), never silent.
  const res = useResource(
    "toolset-sessions:" + id,
    (signal) => (async () => {
      const agents = await PR_fetchAllFind(
        "/agents/find",
        {
          kind: "predicate",
          left: { kind: "field", name: "tools" },
          op: "contains",
          right: { kind: "value", value: id },
        },
        { signal, apiFetch }
      );
      const ids = agents.items.map((a) => a.id);
      let sessions;
      if (ids.length === 0) {
        sessions = { items: [], total: 0, pages: 0, truncated: false, limit: 0, serverTotal: 0, error: null };
      } else {
        sessions = await PR_fetchAllFind(
          "/sessions/find",
          {
            kind: "predicate",
            left: { kind: "field", name: "binding.agent_id" },
            op: "in",
            right: { kind: "value", value: ids },
          },
          { signal, apiFetch, order_by: [{ field: "created_at", direction: "desc" }] }
        );
        // A cut-short agents read made the id set - and so the sessions it selects - incomplete; say it.
        if (agents.truncated && !sessions.truncated) sessions = Object.assign({}, sessions, { truncated: true });
      }
      return { agents, sessions };
    })(),
    { pollMs: null, deps: [id] }
  );

  if (res.loading && !res.data) {
    return <div className="muted text-sm" style={{ padding: 24, textAlign: "center" }}>Loading…</div>;
  }
  if (res.error && !res.data) {
    return (
      <div style={{ padding: 14 }}>
        <Banner
          kind="error"
          title={res.error.title || "Couldn't load sessions"}
          detail={res.error.detail || res.error.message}
          actions={<Btn size="sm" icon="refresh" onClick={res.refetch}>Retry</Btn>}
        />
      </div>
    );
  }

  const agents = res.data?.agents ?? { items: [] };
  const sessions = res.data?.sessions ?? { items: [] };

  return (
    <div style={{ padding: 14 }}>
      <div className="muted text-sm mb-3">
        Sessions whose bound agent references <span className="mono">{id}</span> ({agents.items.length} agent{agents.items.length === 1 ? "" : "s"}).
      </div>
      <PR_PagedNote list={sessions} noun="sessions" testid="ts-sessions-note" />
      <PR_PagedNote list={agents} noun="agents" testid="ts-agents-note" />
      {sessions.items.length === 0 ? (
        <div className="muted text-sm" style={{ padding: 16, textAlign: "center" }}>No sessions reference this toolset.</div>
      ) : (
        <div className="tbl-wrap">
          <table className="tbl">
            <thead>
              <tr><th>Status</th><th>Session</th><th>Agent</th><th>Workspace</th></tr>
            </thead>
            <tbody>
              {sessions.items.map((s) => (
                <tr key={s.id} onClick={() => navigate("/sessions/" + s.id, { workspace_id: s.workspace_id })} style={{ cursor: "pointer" }}>
                  <td><span className={`pill pill-${_tsPillCls(s.status)}`}><span className="dot"></span>{s.status}</span></td>
                  <td className="mono">{s.id}</td>
                  <td className="mono">{s.binding?.agent_id || ""}</td>
                  <td className="mono muted">{s.workspace_id || ""}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

function _tsPillCls(status) {
  if (status === "running") return "running";
  if (status === "paused") return "paused";
  if (status === "ended" || status === "completed") return "ended";
  if (status === "failed") return "failed";
  if (status === "cancelled") return "cancelled";
  if (status === "claimed") return "claimed";
  return "";
}

window.ToolsetsPage = ToolsetsPage;
window.ToolsetDetail = ToolsetDetail;
// The create dialog is also hosted by the Platform page (nv-platform.jsx): "New toolset" there opens this form directly.
window.TS_NewToolsetModal = TS_NewToolsetModal;
window.TS_BUILTIN_RESERVED_IDS = TS_BUILTIN_RESERVED_IDS;
window.TS_INTERNAL_SEARCH_DIALOG = TS_INTERNAL_SEARCH_DIALOG;
window.TS_openInternalSearchDialog = TS_openInternalSearchDialog;
window.TS_toolsetCardStatus = TS_toolsetCardStatus;
