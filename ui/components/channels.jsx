/* global React, Icon, StatusPill, Btn, Modal, Banner, CardList, Card, Fab, relativeTime, FormField, PR_fetchAllPages, PR_PagedNote, SHR_useBadge, SHR_UseShare */

// Top-level scope is shared with the babel-standalone IIFE; prefix all
// consts with CH_ to avoid clashes with other components (notably the
// `PROVIDER_FIELDS` const which collided with providers.jsx during the
// Task 3 wiring — see plan §"Task 3").

// NOTE: do NOT destructure window.primerApi at module top level. The docs
// embeds install a fixture-backed stub (DocsMakeStubApi) AFTER this module is
// evaluated, so a top-level capture would freeze the real (network) apiFetch.
// Each component reads from window.primerApi inside its own render instead.

const CH_LIST_PROVIDERS = "channels:providers";
const CH_LIST_CHANNELS = "channels:channels";
const CH_DETAIL_PREFIX = "channel-provider-detail:";

const CH_PROVIDER_FIELDS = {
  slack: [
    { key: "app_token", label: "App token", placeholder: "xapp-…", secret: true, required: true, hint: "App-level token (Basic Information panel)" },
    { key: "bot_token", label: "Bot token", placeholder: "xoxb-…", secret: true, required: true, hint: "Bot OAuth token" },
    { key: "signing_secret", label: "Signing secret", secret: true, hint: "Unused in Socket Mode; only for HTTP delivery" },
  ],
  telegram: [
    { key: "bot_token", label: "Bot token", placeholder: "123456:ABCDEF…", secret: true, required: true, hint: "From @BotFather. `<id>:<hash>`, min 20 chars" },
    { key: "poll_timeout_seconds", label: "Poll timeout (s)", type: "number", default: 25, hint: "Long-poll timeout per getUpdates. 25 balances latency vs churn" },
  ],
  discord: [
    { key: "bot_token", label: "Bot token", secret: true, required: true, hint: "From Developer Portal. Don't include the `Bot ` prefix" },
    { key: "enable_dms", label: "Enable DMs", type: "checkbox", default: true, hint: "Request the dm_messages intent" },
  ],
};

const CH_PROVIDER_COLORS = { slack: "var(--violet)", telegram: "var(--blue)", discord: "var(--accent)" };

function CH_toastErr(pushToast, fallbackTitle) {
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

function CH_relAge(iso) {
  if (!iso) return "";
  const t = typeof iso === "number" ? iso : new Date(iso).getTime();
  if (!Number.isFinite(t)) return "";
  const sec = Math.max(0, (Date.now() - t) / 1000);
  return relativeTime(sec);
}

function ProviderBadge({ kind }) {
  const tone = CH_PROVIDER_COLORS[kind] || "var(--text-3)";
  return (
    <span className="pill" style={{ background: "var(--bg-2)", color: tone, border: "1px solid var(--border)" }}>
      <span className="dot" style={{ background: tone }}></span>
      <span className="mono text-sm">{kind || "unknown"}</span>
    </span>
  );
}

// ============== Providers list ==============

function ChannelProvidersPage({ onOpen, pushToast }) {
  const { apiFetch, useResource, useViewport, usePagedList, Pager } = window.primerApi;
  const { isMobile } = useViewport();
  const [showNew, setShowNew] = React.useState(false);
  const [filter, setFilter] = React.useState("");
  const [platform, setPlatform] = React.useState("");
  // Banner, not a gate: rows may already exist from a fatter deployment
  // sharing this database, and viewing/deleting them stays useful even
  // where the SDKs to run them are absent.
  const caps = window.primerApi.useCapabilities();

  // Providers are the paginated table (bug #19); text + platform filters
  // narrow the current page and reset to page 0. The channels fetch is only a
  // per-provider count lookup, so it stays a bounded full fetch.
  const providers = usePagedList({
    key: CH_LIST_PROVIDERS,
    path: "/channel_providers",
    pageSize: 50,
    resetKey: filter + "|" + platform,
  });
  // Every channel, every page (PR_fetchAllPages): each provider's row counts its channels.
  const channels = useResource(
    CH_LIST_CHANNELS,
    (signal) => PR_fetchAllPages("/channels", { signal, apiFetch }),
    {},
  );

  const items = providers.items;
  const channelItems = channels.data?.items ?? [];
  const filtered = items.filter((p) => {
    if (platform && p.provider !== platform) return false;
    if (filter && !(p.id || "").toLowerCase().includes(filter.toLowerCase())) return false;
    return true;
  });

  return (
    <div className="col" style={{ gap: 14 }}>
      {!window.primerApi.extraInstalled(caps, "channels") && (
        <div className="banner warn" data-capability-banner="channels">
          {window.primerApi.capabilityHint("channels")}
        </div>
      )}
      <div className="filter-bar">
        <div className="input-icon">
          <Icon name="search" size={13} className="icon" />
          <input
            className="input"
            aria-label="Filter providers"
            placeholder="Filter providers"
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
          />
        </div>
        <div className="sep-v" />
        <select aria-label="Filter by platform" className="select" value={platform} onChange={(e) => setPlatform(e.target.value)}>
          <option value="">all platforms</option>
          <option value="slack">slack</option>
          <option value="telegram">telegram</option>
          <option value="discord">discord</option>
        </select>
        <div style={{ marginLeft: "auto" }}>
          <Btn size="sm" kind="primary" icon="plus" onClick={() => setShowNew(true)}>New provider</Btn>
        </div>
      </div>

      {providers.error && !providers.data && (
        <Banner
          kind="error"
          title={providers.error.title || "Couldn't load channel providers"}
          detail={providers.error.detail || providers.error.message}
          actions={<Btn size="sm" icon="refresh" onClick={providers.refetch}>Retry</Btn>}
        />
      )}
      <PR_PagedNote list={channels.data} noun="channels" testid="ch-provider-channels-note" />

      {isMobile ? (
        <CardList
          items={filtered}
          empty={items.length === 0 ? "No channel providers yet" : "No providers match"}
          renderCard={(p) => {
            const chs = channelItems.filter((c) => c.provider_id === p.id);
            return (
              <Card
                title={p.id}
                subtitle={<ProviderBadge kind={p.provider} />}
                pill={window.SHR_useBadge(p.access) ? (
                  <span className="pill" data-testid={"ch-provider-access-badge-" + window.SHR_useBadge(p.access)} style={{ background: "var(--bg-2)", borderColor: "var(--border)" }}>
                    {window.SHR_useBadge(p.access)}
                  </span>
                ) : null}
                meta={`${chs.length} channel${chs.length === 1 ? "" : "s"} · ${CH_relAge(p.created_at)}`}
                onClick={() => onOpen(p.id)}
              />
            );
          }}
        />
      ) : (
      <div className="tbl-wrap">
        <table className="tbl">
          <thead><tr><th>ID</th><th>Platform</th><th style={{ textAlign: "right" }}>Channels</th><th>Created</th><th></th></tr></thead>
          <tbody>
            {filtered.length === 0 && !providers.loading && (
              <tr><td colSpan={5}>
                <div className="empty" style={{ padding: 20 }}>
                  <div className="head">No channel providers</div>
                  <div className="sub">Create a Slack / Telegram / Discord provider to start routing messages.</div>
                </div>
              </td></tr>
            )}
            {filtered.map((p) => {
              const chs = channelItems.filter((c) => c.provider_id === p.id);
              return (
                <tr key={p.id} onClick={() => onOpen(p.id)} style={{ cursor: "pointer" }}>
                  <td className="mono">
                    {p.id}
                    {window.SHR_useBadge(p.access) ? (
                      <span
                        className="pill pill-ended"
                        data-testid={"ch-provider-access-badge-" + window.SHR_useBadge(p.access)}
                        style={{ marginLeft: 6, background: "var(--bg-2)", borderColor: "var(--border)" }}
                      >
                        <span className="dot"></span>{window.SHR_useBadge(p.access)}
                      </span>
                    ) : null}
                  </td>
                  <td><ProviderBadge kind={p.provider} /></td>
                  <td className="mono num tabular">{chs.length}</td>
                  <td className="mono muted">{CH_relAge(p.created_at)}</td>
                  <td style={{ textAlign: "right", paddingRight: 12 }}><Icon name="chevron-right" size={12} className="muted" /></td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      )}

      <Pager pager={providers} label="providers" />

      {isMobile && (
        <Fab icon="plus" label="New channel provider" onClick={() => setShowNew(true)} />
      )}

      {showNew && (
        <NewChannelProviderModal
          onClose={() => setShowNew(false)}
          onCreated={(row) => {
            setShowNew(false);
            if (pushToast) pushToast({ kind: "success", title: "Channel provider created", detail: row.id });
            onOpen(row.id);
          }}
          pushToast={pushToast}
        />
      )}
    </div>
  );
}

function NewChannelProviderModal({ onClose, onCreated, pushToast, existing, frame = null, onSaved = null, blocked = false }) {
  const { apiFetch, useMutation } = window.primerApi;
  const isEdit = !!existing;
  const [id, setId] = React.useState(existing?.id || "");
  const [provider, setProvider] = React.useState(existing?.provider || "slack");
  const [values, setValues] = React.useState(() => {
    if (isEdit) {
      // Blank out password fields on edit-mode prefill so the redacted
      // "**********" placeholder doesn't get PUT back over the real secret.
      const seed = { ...(existing?.config || {}) };
      const fs = CH_PROVIDER_FIELDS[existing?.provider] || [];
      for (const f of fs) {
        if (f.secret) {
          // A stored reference arrives unmasked as ${secret:NAME}: keep it, so it
          // loads as the chip; a literal (the served mask) blanks as before.
          if (!window.SR_refName(seed[f.key])) seed[f.key] = "";
        }
      }
      return seed;
    }
    const seeded = {};
    for (const f of CH_PROVIDER_FIELDS.slack) {
      if (f.default !== undefined) seeded[f.key] = f.default;
    }
    return seeded;
  });
  const [fieldErrors, setFieldErrors] = React.useState({});
  // Secret fields the operator ticked "Clear" on: blank keeps a stored secret, only this sends null (GU-20).
  const [cleared, setCleared] = React.useState({});
  // ACL-P4-T7: the create form's Public switch (off by default); the POST
  // cannot set the access, so save follows it with the access PUT.
  const [pub, setPub] = React.useState(false);

  // Re-seed defaults whenever the provider type changes - skip the
  // FIRST render in edit mode so we keep the prefill we just set up.
  const _isFirstRender = React.useRef(true);
  React.useEffect(() => {
    if (isEdit && _isFirstRender.current) {
      _isFirstRender.current = false;
      return;
    }
    _isFirstRender.current = false;
    const seeded = {};
    for (const f of CH_PROVIDER_FIELDS[provider] || []) {
      if (f.default !== undefined) seeded[f.key] = f.default;
    }
    setValues(seeded);
    setFieldErrors({});
  }, [provider]);  // eslint-disable-line react-hooks/exhaustive-deps

  const fields = CH_PROVIDER_FIELDS[provider] || [];

  const cleanConfig = () => {
    const out = {};
    for (const f of fields) {
      const v = values[f.key];
      if (isEdit && f.secret && cleared[f.key]) {
        out[f.key] = null;
        continue;
      }
      if (v === undefined || v === null || v === "") {
        if (isEdit && f.secret && existing?.config?.[f.key] !== undefined) {
          out[f.key] = existing.config[f.key];
        } else if (isEdit && !f.secret) {
          out[f.key] = f.default !== undefined ? f.default : null;
        }
        continue;
      }
      if (f.type === "number") {
        const n = Number(v);
        if (Number.isFinite(n)) out[f.key] = n;
      } else {
        out[f.key] = v;
      }
    }
    return out;
  };

  const create = useMutation(
    (body) => isEdit
      ? apiFetch("PUT", "/channel_providers/" + encodeURIComponent(existing.id), body)
      : apiFetch("POST", "/channel_providers", body),
    {
      invalidates: isEdit
        ? [CH_LIST_PROVIDERS, "channel-provider-detail:" + (existing?.id || "")]
        : [CH_LIST_PROVIDERS],
      onSuccess: (row) => {
        const after = () => {
          if (typeof onSaved === "function") {
            onSaved(row);
          } else if (typeof onCreated === "function") {
            onCreated(row);
          }
        };
        // ACL-P4-T7: the POST cannot set the access (the server stamps a
        // private one and ignores the body), so the switch follows it with
        // the access PUT, and the handoff waits for it.
        if (!isEdit && pub) {
          window.SHR_makePublic("channel_providers", row.id).then(after, function (err) {
            if (pushToast) pushToast({
              kind: "error",
              title: "Channel provider created, but it stayed private",
              detail: (err && (err.detail || err.message)) || "",
            });
            after();
          });
          return;
        }
        after();
      },
      onError: (err) => {
        if (err.status === 422 && Array.isArray(err.fieldErrors)) {
          const map = {};
          for (const fe of err.fieldErrors) map[(fe.loc || []).join(".")] = fe.msg;
          setFieldErrors(map);
        } else {
          if (pushToast) pushToast({
            kind: "error",
            title: err.title || (isEdit ? "Save failed" : "Create failed"),
            detail: window.primerApi.readRefusal(err).message,
            requestId: err.requestId,
          });
        }
      },
    },
  );

  const submit = () => {
    setFieldErrors({});
    const cleaned = cleanConfig();
    const config = (isEdit && existing?.config && window.PC_mergeKeep)
      ? window.PC_mergeKeep(existing.config, cleaned)
      : cleaned;
    const body = {
      ...(isEdit ? { id: existing.id } : (id ? { id } : {})),
      provider,
      config,
    };
    create.mutate(body);
  };

  const formReady = fields.every((f) => {
    if (!f.required) return true;
    if (isEdit && f.secret) return true;
    const v = values[f.key];
    return v !== undefined && v !== null && v !== "";
  });

  const modalBody = (
    <>
      <FormField label="id" hint={isEdit ? "locked: id cannot change after create" : "auto-generated if blank"} err={fieldErrors["body.id"]}>
        <input
          className="input mono"
          placeholder="auto-generated"
          value={id}
          onChange={(e) => setId(e.target.value)}
          disabled={isEdit}
          style={{ width: "100%" }}
        />
      </FormField>
      <FormField label="platform" hint={isEdit ? "locked: recreate to change platform" : undefined} err={fieldErrors["body.provider"]}>
        <select
          className="select mono"
          value={provider}
          onChange={(e) => setProvider(e.target.value)}
          disabled={isEdit}
          style={{ width: "100%" }}
        >
          <option value="slack">Slack</option>
          <option value="telegram">Telegram</option>
          <option value="discord">Discord</option>
        </select>
      </FormField>
      <div style={{ borderTop: "1px dashed var(--border)", paddingTop: 12, marginTop: 4 }}>
        <div className="mono" style={{ fontSize: 11, fontWeight: 600, color: "var(--text-3)", marginBottom: 10 }}>{provider} config</div>
        {fields.map((f) => {
          // The server's per-config field_validators emit loc=("body",
          // "{field}") because ChannelProvider._coerce_config_type pre-
          // instantiates the inner config (e.g. SlackChannelProviderConfig)
          // inside its model_validator(mode="before"), so the "config"
          // path segment is lost from the ValidationError's loc tuple.
          // Match the server emission rather than the request-body shape.
          const errKey = `body.${f.key}`;
          const err = fieldErrors[errKey];
          return (
            <FormField key={f.key} label={f.label} hint={(!isEdit && f.required) ? <span style={{ color: "var(--amber)" }}>required</span> : undefined} help={f.type === "checkbox" ? undefined : f.hint} err={err}>
              {f.type === "checkbox" ? (
                <label style={{ display: "inline-flex", alignItems: "center", gap: 8, fontSize: 13}}>
                  <input
                    type="checkbox"
                    aria-required={f.required ? "true" : undefined}
                    checked={values[f.key] !== undefined ? !!values[f.key] : !!f.default}
                    onChange={(e) => { const c = e.target.checked; setValues((prev) => ({ ...prev, [f.key]: c })); }}
                  />
                  <span>{f.hint}</span>
                </label>
              ) : f.type === "number" ? (
                <input
                  className="input mono"
                  type="number"
                  aria-required={f.required ? "true" : undefined}
                  value={values[f.key] ?? ""}
                  onChange={(e) => { const n = e.target.value === "" ? "" : Number(e.target.value); setValues((prev) => ({ ...prev, [f.key]: n })); }}
                  style={{ width: "100%" }}
                />
              ) : f.secret ? (
                // A credential field: a literal value or a whole-value
                // ${secret:NAME} (the chip), with the picker (secret references,
                // Task 5). Blank on edit means "keep the stored value", as the
                // plain input said.
                <window.SR_SecretValue
                  testid={"ch-field-" + f.key}
                  ariaLabel={f.label}
                  aria-required={f.required ? "true" : undefined}
                  value={values[f.key] ?? ""}
                  disabled={!!cleared[f.key]}
                  placeholder={isEdit ? "Leave blank to keep the stored secret" : f.placeholder}
                  onChange={(v) => setValues((prev) => ({ ...prev, [f.key]: v }))}
                />
              ) : (
                <input
                  className="input mono"
                  type="text"
                  aria-required={f.required ? "true" : undefined}
                  placeholder={f.placeholder}
                  value={values[f.key] ?? ""}
                  onChange={(e) => { const v = e.target.value; setValues((prev) => ({ ...prev, [f.key]: v })); }}
                  style={{ width: "100%" }}
                />
              )}
              {isEdit && f.secret && !f.required && existing?.config?.[f.key] ? (
                <label style={{ display: "inline-flex", alignItems: "center", gap: 8, fontSize: 13, marginTop: 6 }}>
                  <input type="checkbox" data-testid={"ch-clear-" + f.key} checked={!!cleared[f.key]}
                    onChange={(e) => { const c = e.target.checked; setCleared((prev) => ({ ...prev, [f.key]: c })); }} />
                  <span>Clear the stored value</span>
                </label>
              ) : null}
            </FormField>
          );
        })}
      </div>
      {/* ACL-P4-T7: a new provider defaults private (who can use it is the
      admin's call); the switch makes the new row public through the access
      PUT that follows the register. */}
      {!isEdit && (
        <FormField label="Public" hint="off by default · who can use this provider is set after it exists">
          <label style={{ display: "flex", gap: 6, alignItems: "center" }}>
            <input type="checkbox" data-testid="ch-provider-public" checked={pub} onChange={(e) => setPub(e.target.checked)} />
            <span>Everyone can use this provider</span>
          </label>
        </FormField>
      )}
    </>
  );

  if (typeof frame === "function") {
    const footerLeft = (
      <Btn kind="ghost" onClick={onClose} blocked={blocked}>Cancel</Btn>
    );
    const footerRight = (
      <Btn kind="primary" onClick={submit} disabled={!formReady} busy={create.loading} blocked={blocked}>
        {isEdit ? "Save" : "Register"}
      </Btn>
    );
    return frame({
      body: modalBody,
      footerLeft,
      footerRight,
      error: create.error ? (create.error.detail || create.error.message || String(create.error)) : null,
      busy: create.loading,
    });
  }

  return (
    <Modal
      title={isEdit ? `Edit channel provider · ${existing.id}` : "New channel provider"}
      onClose={onClose}
      footer={
        <>
          <Btn kind="ghost" onClick={onClose}>Cancel</Btn>
          <Btn kind="primary" icon={isEdit ? "check" : "plus"} onClick={submit} disabled={!formReady} busy={create.loading}>
            {create.loading ? (isEdit ? "Saving…" : "Creating…") : (isEdit ? "Save changes" : "Create provider")}
          </Btn>
        </>
      }
    >
      {modalBody}
    </Modal>
  );
}

// ============== Provider detail ==============

function ChannelProviderDetail({ providerId, pushToast, onBack = null, onDeleted = null }) {
  const { apiFetch, useResource, useMutation, useRouter } = window.primerApi;
  const { navigate } = useRouter();
  const detailKey = CH_DETAIL_PREFIX + providerId;
  const [showDelete, setShowDelete] = React.useState(false);
  const [deleteError, setDeleteError] = React.useState(null);
  const [editing, setEditing] = React.useState(false);

  const detail = useResource(
    detailKey,
    (signal) => apiFetch("GET", `/channel_providers/${encodeURIComponent(providerId)}`, null, { signal }),
    { deps: [providerId] },
  );

  // Channels under this provider - fetched from the channels list and
  // filtered client-side (no per-provider sub-route on the server).
  const channels = useResource(
    CH_LIST_CHANNELS,
    (signal) => PR_fetchAllPages("/channels", { signal, apiFetch }),
    {},
  );
  const channelsState = window.primerApi.resourceState(channels);
  const chs = (channels.data?.items ?? []).filter((c) => c.provider_id === providerId);

  const del = useMutation(
    () => apiFetch("DELETE", `/channel_providers/${encodeURIComponent(providerId)}`),
    {
      invalidates: [CH_LIST_PROVIDERS, CH_LIST_CHANNELS],
      onSuccess: () => {
        if (pushToast) pushToast({ kind: "warning", title: "Provider deleted", detail: providerId });
        setShowDelete(false);
        if (typeof onDeleted === "function") {
          onDeleted(providerId);
        } else {
          navigate("/channels/providers");
        }
      },
      onError: (err) => {
        if (err?.status === 409) {
          setDeleteError(err.detail || "Cannot delete - channels still reference this provider.");
        } else {
          setShowDelete(false);
          CH_toastErr(pushToast, "Delete failed")(err);
        }
      },
    },
  );

  const handleBack = () => {
    if (typeof onBack === "function") onBack();
    else navigate("/channels/providers");
  };

  if (detail.loading && !detail.data) {
    return (
      <div className="panel"><div className="panel-body" style={{ padding: 16}}>
        <span className="muted text-sm">Loading provider…</span>
      </div></div>
    );
  }

  if (detail.error && !detail.data) {
    return (
      <Banner
        kind="error"
        title={detail.error.title || `Couldn't load ${providerId}`}
        detail={detail.error.detail || detail.error.message}
        actions={<Btn size="sm" icon="refresh" onClick={detail.refetch}>Retry</Btn>}
      />
    );
  }

  const p = detail.data;
  if (!p) return null;

  const configFields = CH_PROVIDER_FIELDS[p.provider] || [];
  const RegisterOverlay = window.PC_RegisterOverlay || (typeof PC_RegisterOverlay !== "undefined" ? PC_RegisterOverlay : null);

  return (
    <div className="col" style={{ gap: 14 }}>
      <div>
        <button
          type="button"
          className="link muted text-sm"
          data-testid="ch-detail-back"
          onClick={handleBack}
          style={{ cursor: "pointer", display: "inline-flex", alignItems: "center", gap: 4, border: 0, background: "none", padding: 0 }}
        >
          ‹ Channel Providers
        </button>
      </div>
      <div className="panel">
        <div className="panel-body" style={{ display: "flex", alignItems: "center", gap: 14, padding: "14px 16px" }}>
          <ProviderBadge kind={p.provider} />
          <div style={{ flex: 1 }}>
            <div className="mono" style={{ fontSize: 16, fontWeight: 600 }}>{p.id}</div>
            <div className="muted text-sm mono">created {CH_relAge(p.created_at)}</div>
          </div>
          <SHR_UseShare plural="channel_providers" id={p.id} title={p.id} />
          <Btn
            size="sm"
            kind="ghost"
            icon="zap"
            disabled
            title="Probe endpoint not yet implemented (backend follow-up)"
          >
            Probe
          </Btn>
          <Btn size="sm" kind="secondary" icon="edit" data-testid="ch-detail-edit" onClick={() => setEditing(true)}>Edit</Btn>
          <Btn size="sm" kind="danger" icon="trash" data-testid="ch-detail-delete" onClick={() => { setDeleteError(null); setShowDelete(true); }}>Delete</Btn>
        </div>
        <div style={{ padding: 16, display: "flex", flexDirection: "column", gap: 16}}>
          <PK_Section title="Overview" testid="ch-section-overview" cols={1}>
            <dl className="kv" style={{ gridTemplateColumns: "180px 1fr" }}>
              <dt>id</dt><dd className="mono">{p.id}</dd>
              <dt>platform</dt><dd><ProviderBadge kind={p.provider} /></dd>
              <dt>created</dt><dd className="mono">{CH_relAge(p.created_at)}</dd>
            </dl>
          </PK_Section>
          <PK_Section title="Configuration" testid="ch-section-config" cols={1}>
            <dl className="kv" style={{ gridTemplateColumns: "180px 1fr" }}>
              {configFields.map((f) => {
                const v = p.config?.[f.key];
                return (
                  <React.Fragment key={f.key}>
                    <dt>{f.key}</dt>
                    <dd>
                      {f.secret
                        ? (v
                            ? <span className="mono">{String(v)} <span className="muted">(masked)</span></span>
                            : <span className="muted">(not set)</span>)
                        : <span className="mono">{v === undefined || v === null ? "-" : String(v)}</span>}
                    </dd>
                  </React.Fragment>
                );
              })}
            </dl>
          </PK_Section>
          <PK_Section title="Channels" testid="ch-section-channels" cols={1}>
            {channelsState === "loading" ? (
              <div className="muted text-sm" role="status" data-testid="ch-channels-loading">Loading channels...</div>
            ) : channelsState === "stuck" ? (
              <Banner kind="error" title="Couldn't load channels" detail={channels.error?.detail || channels.error?.message} actions={<Btn size="sm" icon="refresh" onClick={channels.refetch}>Retry</Btn>} />
            ) : chs.length === 0 ? (
              <div className="empty" style={{ padding: 20 }}>
                <div className="head">No channels</div>
                <div className="sub">Create channels under this provider to start routing.</div>
              </div>
            ) : (
              <table className="tbl">
                <tbody>
                  {chs.map((c) => (
                    <tr key={c.id}>
                      <td className="mono">{c.id}</td>
                      <td className="mono muted">{c.external_id}</td>
                      <td>{c.label}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
            <PR_PagedNote list={channels.data} noun="channels" testid="ch-detail-channels-note" />
          </PK_Section>
        </div>
      </div>

      {showDelete && (
        <Modal
          title={`Delete ${providerId}?`}
          danger
          testid="modal"
          onClose={() => { setShowDelete(false); setDeleteError(null); }}
          footer={
            <>
              <Btn kind="ghost" onClick={() => { setShowDelete(false); setDeleteError(null); }}>Cancel</Btn>
              <Btn
                kind="danger"
                icon="trash"
                disabled={chs.length > 0}
                busy={del.loading}
                onClick={() => del.mutate()}
              >
                {del.loading ? "Deleting…" : "Delete provider"}
              </Btn>
            </>
          }
        >
          <div className="muted text-sm" style={{ marginBottom: 10 }}>
            Deleting a channel provider is irreversible.
            The server returns <span className="mono">409 Conflict</span> if any
            channel still references it; remove those first.
          </div>
          {chs.length > 0 && (
            <div className="field-help" style={{ color: "var(--amber)" }}>
              {chs.length} channel{chs.length === 1 ? "" : "s"} currently reference this provider.
            </div>
          )}
          {deleteError && (
            <div style={{ marginTop: 10 }}>
              <Banner kind="error" title="409 Conflict" detail={deleteError} />
            </div>
          )}
        </Modal>
      )}
      {editing && RegisterOverlay && (
        <RegisterOverlay
          initialClass="channel"
          editRow={p}
          onClose={() => setEditing(false)}
          onSaved={() => {
            setEditing(false);
            if (typeof pushToast === "function") {
              pushToast({ kind: "info", title: "Provider updated", detail: p.id });
            }
            detail.refetch();
          }}
          onDeleted={(id) => {
            setEditing(false);
            if (typeof onDeleted === "function") onDeleted(id);
            else navigate("/channels/providers");
          }}
        />
      )}
    </div>
  );
}

// ============== Channels list ==============

function ChannelsPage({ onNavigate, pushToast }) {
  const { apiFetch, useResource, useMutation, useViewport, usePagedList, Pager, useRouter } = window.primerApi;
  const { isMobile } = useViewport();
  const { navigate } = useRouter();
  const [showNew, setShowNew] = React.useState(false);
  const [editing, setEditing] = React.useState(null);
  const [filter, setFilter] = React.useState("");
  const [providerFilter, setProviderFilter] = React.useState("");
  // G11-08: the channel created in this view: its screen names the missing-rule
  // next step (the zero-to-working-channel path is four steps across three pages
  // and nothing said steps 3-4 are missing until the first inbound message did
  // not route).
  const [justCreated, setJustCreated] = React.useState(null);

  // Providers back the dropdown + row badges, so they are a full fetch: every
  // page (PR_fetchAllPages). Only the channels table is offset-paginated (bug #19);
  // the text + provider filters narrow the current page and reset to page 0.
  const providers = useResource(
    CH_LIST_PROVIDERS,
    (signal) => PR_fetchAllPages("/channel_providers", { signal, apiFetch }),
    {},
  );
  const channels = usePagedList({
    key: CH_LIST_CHANNELS,
    path: "/channels",
    pageSize: 50,
    resetKey: filter + "|" + providerFilter,
  });

  const providerItems = providers.data?.items ?? [];
  const channelItems = channels.items;
  const filtered = channelItems.filter((c) => {
    if (providerFilter && c.provider_id !== providerFilter) return false;
    if (!filter) return true;
    const q = filter.toLowerCase();
    return (
      (c.id || "").toLowerCase().includes(q)
      || (c.external_id || "").toLowerCase().includes(q)
      || (c.label || "").toLowerCase().includes(q)
    );
  });

  // ACL-P6-T3: the marker's viewer + the looked-up owner names (one batched
  // lookup for the page).
  const con = (typeof NV_useConsole === "function") ? NV_useConsole() : null;
  const meId = (con && con.viewer && (con.viewer.user_id || con.viewer.id)) || null;
  const ownerIds = React.useMemo(() => {
    const out = [];
    channelItems.forEach((c) => {
      ((c.access && c.access.owners) || []).forEach((o) => { if (out.indexOf(o) < 0) out.push(o); });
    });
    return out;
  }, [channelItems]);
  const ownerNames = window.SHR_useUserNames(ownerIds);

  const del = useMutation(
    (cid) => apiFetch("DELETE", `/channels/${encodeURIComponent(cid)}`),
    {
      invalidates: [CH_LIST_CHANNELS],
      onSuccess: () => {
        setJustCreated(null);
        if (pushToast) pushToast({ kind: "warning", title: "Channel deleted" });
      },
      onError: (err) => {
        // No 409 special case: the channel router carries no reference check
        // (only the ChannelProvider router has the cascade-block one), so the
        // route never answers a workspace-associations 409 (audit G11-07).
        CH_toastErr(pushToast, "Delete failed")(err);
      },
    },
  );

  // G11-07: the row's trash used to delete in one click while the provider
  // delete two navigation levels away got a confirm; mirror that gate.
  const removeChannel = async (c) => {
    if (typeof window.confirmDialog !== "function") return;
    const ok = await window.confirmDialog({
      title: `Delete ${c.id}?`,
      message: `This deletes the ${c.id} channel binding; inbound messages from that conversation stop routing.`,
      confirmLabel: "Delete channel",
      danger: true,
    });
    if (!ok) return;
    del.mutate(c.id);
  };

  return (
    <div className="col" style={{ gap: 14 }}>
      <div className="filter-bar">
        <div className="input-icon">
          <Icon name="search" size={13} className="icon" />
          <input
            className="input"
            aria-label="Filter channels"
            placeholder="Filter channels"
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
          />
        </div>
        <div className="sep-v" />
        <select aria-label="Filter by provider" className="select" value={providerFilter} onChange={(e) => setProviderFilter(e.target.value)}>
          <option value="">all providers</option>
          {providerItems.map((p) => <option key={p.id} value={p.id}>{p.id}</option>)}
        </select>
        <div style={{ marginLeft: "auto" }}>
          <Btn size="sm" kind="primary" icon="plus" onClick={() => setShowNew(true)} disabled={providerItems.length === 0}>
            New channel
          </Btn>
        </div>
      </div>
      <PR_PagedNote list={providers.data} noun="channel providers" testid="ch-providers-note" />

      {justCreated && (
        <div className="row" style={{ gap: 8, alignItems: "center" }}>
          <span className="text-sm">
            Next: add a rule for <span className="mono">{justCreated.id}</span> on the Channel-rules page; inbound messages from it will not route until then.
          </span>
          <Btn size="sm" kind="ghost" onClick={() => { setJustCreated(null); navigate("/channels?tab=rules"); }}>Add rule</Btn>
        </div>
      )}

      {channels.error && !channels.data && (
        <Banner
          kind="error"
          title={channels.error.title || "Couldn't load channels"}
          detail={channels.error.detail || channels.error.message}
          actions={<Btn size="sm" icon="refresh" onClick={channels.refetch}>Retry</Btn>}
        />
      )}

      {isMobile ? (
        <CardList
          items={filtered}
          empty={
            channelItems.length === 0
              ? (providerItems.length === 0 ? "Create a channel provider first" : "No channels yet")
              : "No channels match"
          }
          renderCard={(c) => {
            const p = providerItems.find((x) => x.id === c.provider_id);
            return (
              <Card
                title={c.id}
                subtitle={c.provider_id}
                pill={p ? <ProviderBadge kind={p.provider} /> : null}
                meta={`${c.external_id || ""}${c.label ? " · " + c.label : ""}`}
                onClick={() => setEditing(c)}
              />
            );
          }}
        />
      ) : (
      <div className="tbl-wrap">
        <table className="tbl">
          <thead><tr><th>ID</th><th>Provider</th><th>External ID</th><th>Label</th><th></th></tr></thead>
          <tbody>
            {filtered.length === 0 && !channels.loading && (
              <tr><td colSpan={5}>
                <div className="empty" style={{ padding: 20 }}>
                  <div className="head">No channels</div>
                  <div className="sub">
                    {providerItems.length === 0
                      ? "Create a channel provider first"
                      : "Bind a Slack/Telegram/Discord conversation to a provider"}
                  </div>
                </div>
              </td></tr>
            )}
            {filtered.map((c) => {
              const p = providerItems.find((x) => x.id === c.provider_id);
              return (
                <tr key={c.id} onClick={() => setEditing(c)} style={{ cursor: "pointer" }}>
                  <td className="mono">
                    {c.id}
                    <SHR_AccessMarkers access={c.access} me={meId} names={ownerNames} />
                  </td>
                  <td>
                    <a
                      className="mono"
                      style={{ color: "var(--accent)", cursor: "pointer", marginRight: 6 }}
                      onClick={(e) => { e.stopPropagation(); onNavigate("channel-provider-detail", c.provider_id); }}
                    >
                      {c.provider_id}
                    </a>
                    {p && <ProviderBadge kind={p.provider} />}
                  </td>
                  <td className="mono muted">{c.external_id}</td>
                  <td>{c.label}</td>
                  <td style={{ textAlign: "right", paddingRight: 12, whiteSpace: "nowrap" }} onClick={(e) => e.stopPropagation()}>
                    <button
                      className="row-action"
                      title="Edit channel"
                      onClick={(e) => { e.stopPropagation(); setEditing(c); }}
                      style={{ background: "none", border: "none", cursor: "pointer", color: "var(--text-3)", padding: "2px 6px", marginRight: 4 }}
                    >
                      <Icon name="edit" size={13} />
                    </button>
                    <button
                      className="row-action"
                      title="Delete channel"
                      onClick={(e) => { e.stopPropagation(); removeChannel(c); }}
                      disabled={del.loading}
                      style={{ background: "none", border: "none", cursor: "pointer", color: "var(--text-3)", padding: "2px 6px" }}
                    >
                      <Icon name="trash" size={13} />
                    </button>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      )}

      <Pager pager={channels} label="channels" />

      {isMobile && providerItems.length > 0 && (
        <Fab icon="plus" label="New channel" onClick={() => setShowNew(true)} />
      )}

      {showNew && (
        <NewChannelModal
          providers={providerItems}
          providersList={providers.data}
          onClose={() => setShowNew(false)}
          onCreated={(row) => {
            setShowNew(false);
            if (row) setJustCreated(row);
            if (pushToast) pushToast({ kind: "success", title: "Channel created", detail: row ? row.id : undefined });
          }}
          pushToast={pushToast}
        />
      )}
      {editing && (
        <NewChannelModal
          providers={providerItems}
          providersList={providers.data}
          existing={editing}
          onClose={() => setEditing(null)}
          onCreated={() => {
            const editedId = editing.id;
            setEditing(null);
            if (pushToast) pushToast({ kind: "info", title: "Channel updated", detail: editedId });
          }}
          pushToast={pushToast}
        />
      )}
    </div>
  );
}

// CH_Toggle — a switch-style on/off control (used for the chat-config toggles
// that progressively reveal the rest of the chat controls).
function CH_Toggle({ checked, onChange, label, help, disabled, testid }) {
  return (
    <label
      style={{
        display: "flex", alignItems: "flex-start", gap: 10,
        cursor: disabled ? "default" : "pointer", opacity: disabled ? 0.5 : 1,
      }}
    >
      <button
        type="button"
        role="switch"
        aria-checked={checked}
        disabled={disabled}
        data-testid={testid}
        onClick={() => !disabled && onChange(!checked)}
        style={{
          flex: "0 0 auto", width: 34, height: 20, borderRadius: 999,
          border: "1px solid var(--border)", padding: 0, marginTop: 1,
          background: checked ? "var(--accent)" : "var(--bg-2)",
          position: "relative", cursor: disabled ? "default" : "pointer",
          transition: "background 0.12s ease",
        }}
      >
        <span
          style={{
            position: "absolute", top: 1, left: checked ? 15 : 1,
            width: 16, height: 16, borderRadius: "50%",
            background: checked ? "var(--accent-fg)" : "var(--text-3)",
            transition: "left 0.12s ease",
          }}
        />
      </button>
      <span style={{ fontSize: 13, lineHeight: 1.4 }}>
        {label}
        {help && <span className="muted">: {help}</span>}
      </span>
    </label>
  );
}

// providersList (optional): what the read of the providers answered (PR_fetchAllPages), so a list cut short is said under the provider select.
function NewChannelModal({ providers, providersList, onClose, onCreated, pushToast, existing }) {
  const { apiFetch, useResource, useMutation } = window.primerApi;
  const isEdit = !!existing;
  const [id, setId] = React.useState(existing?.id || "");
  const [providerId, setProviderId] = React.useState(
    existing?.provider_id || providers[0]?.id || ""
  );
  const [externalId, setExternalId] = React.useState(existing?.external_id || "");
  const [label, setLabel] = React.useState(existing?.label || "");
  const [fieldErrors, setFieldErrors] = React.useState({});

  // ACL-P1 T10: the Share dialog (the footer's Share button opens it in edit
  // mode; channels have no per-channel detail overlay, so this form is the
  // shareable surface and the verb's palette gate stays off for it).
  const [shareOpen, setShareOpen] = window.SHR_useShareOpen();

  // ACL-P6-T3: the marker row of the form header (the channel's own access;
  // this form is the channel's detail surface). Unconditional hooks: create
  // mode looks up nobody.
  const con = (typeof NV_useConsole === "function") ? NV_useConsole() : null;
  const meId = (con && con.viewer && (con.viewer.user_id || con.viewer.id)) || null;
  const detailOwnerIds = React.useMemo(
    () => ((existing && existing.access && existing.access.owners) || []),
    [existing]
  );
  const detailOwnerNames = window.SHR_useUserNames(detailOwnerIds);

  // Chats config state
  const [chatsEnabled, setChatsEnabled] = React.useState(
    existing?.config?.chats?.enabled ?? false
  );
  const create = useMutation(
    (body) => isEdit
      ? apiFetch("PUT", "/channels/" + encodeURIComponent(existing.id), body)
      : apiFetch("POST", "/channels", body),
    {
      invalidates: [CH_LIST_CHANNELS],
      onSuccess: (row) => onCreated(row),
      onError: (err) => {
        if (err.status === 422 && Array.isArray(err.fieldErrors)) {
          const map = {};
          for (const fe of err.fieldErrors) map[(fe.loc || []).join(".")] = fe.msg;
          setFieldErrors(map);
        } else {
          if (pushToast) pushToast({
            kind: "error",
            title: err.title || (isEdit ? "Save failed" : "Create failed"),
            detail: window.primerApi.readRefusal(err).message,
            requestId: err.requestId,
          });
        }
      },
    },
  );

  const submit = () => {
    setFieldErrors({});
    // Derive provider type from the selected ChannelProvider so the server
    // gets the provider string even on creates (avoids a second lookup).
    const selectedProvider = providers.find((p) => p.id === providerId);
    const body = {
      ...(isEdit ? { id: existing.id } : (id ? { id } : {})),
      provider_id: providerId,
      ...(selectedProvider ? { provider: selectedProvider.provider } : {}),
      external_id: externalId,
      ...(label ? { label } : {}),
      config: {
        chats: {
          enabled: chatsEnabled,
        },
      },
    };
    create.mutate(body);
  };

  const formReady = !!providerId && !!externalId;

  return (
    <>
    <Modal
      title={isEdit ? `Edit channel · ${existing.id}` : "New channel"}
      onClose={onClose}
      footer={
        <>
          <Btn kind="ghost" onClick={onClose}>Cancel</Btn>
          {isEdit && (
            <Btn kind="ghost" data-testid="channel-share" data-verb="entity.share" onClick={() => setShareOpen(true)}>Share</Btn>
          )}
          <Btn kind="primary" icon={isEdit ? "check" : "plus"} onClick={submit} disabled={!formReady} busy={create.loading}>
            {create.loading ? (isEdit ? "Saving…" : "Creating…") : (isEdit ? "Save changes" : "Create channel")}
          </Btn>
        </>
      }
    >
      {isEdit && existing?.access && (
        <div data-testid="channel-access-markers" style={{ marginBottom: 10 }}>
          <SHR_AccessMarkers access={existing.access} me={meId} names={detailOwnerNames} />
        </div>
      )}
      <FormField label="id" hint={isEdit ? "locked" : "auto"} err={fieldErrors["body.id"]}>
        <input
          className="input mono"
          placeholder="auto-generated"
          value={id}
          onChange={(e) => setId(e.target.value)}
          disabled={isEdit}
          style={{ width: "100%" }}
        />
      </FormField>
      <FormField label="provider" hint={isEdit ? "locked: recreate to change provider" : undefined} err={fieldErrors["body.provider_id"]}>
        <select
          className="select mono"
          value={providerId}
          onChange={(e) => setProviderId(e.target.value)}
          disabled={isEdit}
          style={{ width: "100%" }}
        >
          {providers.map((p) => <option key={p.id} value={p.id}>{p.id} ({p.provider})</option>)}
        </select>
      </FormField>
      <PR_PagedNote list={providersList} noun="channel providers" testid="ch-new-providers-note" />
      <FormField label="external id" help="Slack: channel ID · Telegram: chat ID · Discord: snowflake" err={fieldErrors["body.external_id"]}>
        <input
          className="input mono"
          placeholder="C0123ABC456 / chat-id / snowflake"
          value={externalId}
          onChange={(e) => setExternalId(e.target.value)}
          style={{ width: "100%" }}
        />
      </FormField>
      <FormField label="label" hint="optional · ≤200 chars" err={fieldErrors["body.label"]}>
        <input
          className="input"
          placeholder="#ops-alerts"
          value={label}
          onChange={(e) => setLabel(e.target.value)}
          style={{ width: "100%" }}
        />
      </FormField>

      <div style={{ borderTop: "1px dashed var(--border)", paddingTop: 12, marginTop: 4 }}>
        <div className="mono" style={{ fontSize: 11, fontWeight: 600, color: "var(--text-3)", marginBottom: 10 }} title="config.chats">Inbound messages</div>
        <div className="field">
          <CH_Toggle
            checked={chatsEnabled}
            onChange={setChatsEnabled}
            label="Start sessions from inbound messages"
            help="messages posted in this room start sessions; the channel's trigger decides which agent runs. Sessions already running in the room still hear it."
            testid="channel-chats-enabled"
          />
        </div>
      </div>
    </Modal>
    {isEdit && shareOpen && (
      <SHR_ShareDialog
        plural="channels"
        id={existing.id}
        title={existing.id}
        onClose={() => setShareOpen(false)}
      />
    )}
    </>
  );
}

window.ChannelProvidersPage = ChannelProvidersPage;
window.NewChannelProviderModal = NewChannelProviderModal;
window.ChannelProviderDetail = ChannelProviderDetail;
window.ChannelsPage = ChannelsPage;
window.NewChannelModal = NewChannelModal;
// Legacy mock export kept as empty stub — app.jsx reads
// `window.CHANNELS_DATA` for the sidebar count.
window.CHANNELS_DATA = [];
