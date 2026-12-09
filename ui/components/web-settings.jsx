var WEB_KINDS = {
  search: {
    title: "Web search",
    testid: "web-search",
    noun: "provider",
    builtinId: "DuckDuckGo",
    activePath: "/web_search_active_config",
    listPath: "/web_search_providers",
    types: { duckduckgo: "DuckDuckGo", tavily: "Tavily", firecrawl: "Firecrawl", exa: "Exa" },
    defaultLabel: "Default provider",
    defaultHelp: "Every web search goes to this provider.",
    orderLabel: "Provider order",
    orderHelp: "Providers are tried in this order. The next one is used when one fails.",
    loading: "Loading web search settings\u2026",
    loadError: "Web search settings did not load",
    saved: "Web search updated",
    notSaved: "Web search not saved",
  },
  fetch: {
    title: "Web fetch",
    testid: "web-fetch",
    noun: "fetcher",
    builtinId: "local",
    activePath: "/web_fetch_active_config",
    listPath: "/web_fetch_providers",
    types: { local: "Local", jina: "Jina Reader", firecrawl: "Firecrawl", exa: "Exa" },
    defaultLabel: "Default fetcher",
    defaultHelp: "Every page fetch goes to this fetcher.",
    orderLabel: "Fetcher order",
    orderHelp: "Fetchers are tried in this order. The next one is used when one fails or returns too little text.",
    loading: "Loading web fetch settings\u2026",
    loadError: "Web fetch settings did not load",
    saved: "Web fetch updated",
    notSaved: "Web fetch not saved",
  },
};

function WEB_typeLabel(kind, providerType) {
  if (!providerType) return "";
  var k = WEB_KINDS[kind];
  if (k && k.types) {
    if (k.types[providerType]) return k.types[providerType];
    var lower = String(providerType).toLowerCase();
    if (k.types[lower]) return k.types[lower];
  }
  return String(providerType);
}

function WEB_optionLabel(kind, row) {
  if (!row) return "";
  if (row.missing) {
    return row.id + " (missing)";
  }
  var k = WEB_KINDS[kind];
  if (k && row.id === k.builtinId) {
    return (kind === "fetch" ? "Local" : "DuckDuckGo") + " (built in)";
  }
  var type = WEB_typeLabel(kind, row.provider_type || (row.config && row.config.type));
  return row.id + (type ? " (" + type + ")" : "");
}

function WEB_sortProviders(kind, rows) {
  if (!rows || !Array.isArray(rows)) return [];
  var builtin = WEB_KINDS[kind] ? WEB_KINDS[kind].builtinId : null;
  return rows.slice().sort(function (a, b) {
    var aBuiltin = a.id === builtin;
    var bBuiltin = b.id === builtin;
    if (aBuiltin && !bBuiltin) return -1;
    if (!aBuiltin && bBuiltin) return 1;
    return a.id.localeCompare(b.id);
  });
}

function WEB_switchMode(config, mode, remembered) {
  if (!config || config.mode === mode) return config;
  if (mode === "aggregated") {
    var currentId = config.provider_id || (config.provider_ids && config.provider_ids[0]) || "";
    var ids = currentId ? [currentId] : [];
    if (Array.isArray(remembered)) {
      for (var i = 0; i < remembered.length; i++) {
        var rid = remembered[i];
        if (rid && ids.indexOf(rid) === -1) {
          ids.push(rid);
        }
      }
    }
    return { mode: "aggregated", provider_ids: ids };
  }
  if (mode === "single") {
    var firstId = (config.provider_ids && config.provider_ids[0]) || config.provider_id || "";
    return { mode: "single", provider_id: firstId };
  }
  return config;
}

function WEB_toggleMember(config, id) {
  if (!config || config.mode !== "aggregated") return config;
  var list = Array.isArray(config.provider_ids) ? config.provider_ids.slice() : [];
  var idx = list.indexOf(id);
  if (idx >= 0) {
    if (list.length <= 1) {
      return null;
    }
    list.splice(idx, 1);
  } else {
    list.push(id);
  }
  return { mode: "aggregated", provider_ids: list };
}

function WEB_moveMember(config, id, delta) {
  if (!config || config.mode !== "aggregated") return config;
  var list = Array.isArray(config.provider_ids) ? config.provider_ids.slice() : [];
  var idx = list.indexOf(id);
  if (idx < 0) return config;
  var target = idx + delta;
  if (target < 0 || target >= list.length) return config;
  var temp = list[idx];
  list[idx] = list[target];
  list[target] = temp;
  return { mode: "aggregated", provider_ids: list };
}

function WEB_chainRows(kind, config, rows) {
  var out = [];
  var list = (config && Array.isArray(config.provider_ids)) ? config.provider_ids : [];
  var rowList = Array.isArray(rows) ? rows : [];
  var byId = {};
  for (var i = 0; i < rowList.length; i++) {
    byId[rowList[i].id] = rowList[i];
  }
  var seen = {};
  for (var j = 0; j < list.length; j++) {
    var id = list[j];
    seen[id] = true;
    var row = byId[id];
    if (row) {
      out.push({
        key: id,
        label: WEB_optionLabel(kind, row),
        checked: true,
        missing: false,
      });
    } else {
      out.push({
        key: id,
        label: id + " (missing)",
        checked: true,
        missing: true,
      });
    }
  }
  var remaining = [];
  for (var k = 0; k < rowList.length; k++) {
    if (!seen[rowList[k].id]) {
      remaining.push(rowList[k]);
    }
  }
  remaining.sort(function (a, b) {
    return a.id.localeCompare(b.id);
  });
  for (var m = 0; m < remaining.length; m++) {
    out.push({
      key: remaining[m].id,
      label: WEB_optionLabel(kind, remaining[m]),
      checked: false,
      missing: false,
    });
  }
  return out;
}

function WEB_summary(kind, config, rows) {
  if (!config) return "";
  var rowList = Array.isArray(rows) ? rows : [];
  var byId = {};
  for (var i = 0; i < rowList.length; i++) {
    byId[rowList[i].id] = rowList[i];
  }
  if (config.mode === "single") {
    var pid = config.provider_id;
    var row = byId[pid] || { id: pid, missing: true };
    return "Single: " + WEB_optionLabel(kind, row);
  }
  if (config.mode === "aggregated") {
    var ids = Array.isArray(config.provider_ids) ? config.provider_ids : [];
    var labels = [];
    for (var j = 0; j < ids.length; j++) {
      var id = ids[j];
      var r = byId[id] || { id: id, missing: true };
      labels.push(WEB_optionLabel(kind, r));
    }
    return "Aggregated: " + labels.join(" \u203a ");
  }
  return "";
}

function WEB_refusalText(err, fallback) {
  var r = window.primerApi.readRefusal(err, fallback);
  if (r.code === "unknown_provider_ids" || r.code === "unknown_fetcher_ids") {
    var ids = [];
    var re = /'([^']+)'|"([^"]+)"/g;
    var m;
    while ((m = re.exec(r.sentence || "")) !== null) {
      ids.push(m[1] || m[2]);
    }
    if (ids.length > 0) {
      return "No longer exists: " + ids.join(", ") + ". The list has been reloaded.";
    }
  }
  return r.message;
}

function WEB_ActiveConfigSection(props) {
  var kind = props.kind || "search";
  var active = props.active;
  var providers = props.providers;
  var cols = props.cols !== undefined ? props.cols : 2;
  var onManageProviders = props.onManageProviders;
  var children = props.children;
  // ACL-P4 Task 9: a non-admin reads the section but changes nothing; the
  // controls stay visible and say why they take no input.
  var readOnly = !!props.readOnly;

  var [saving, setSaving] = React.useState(false);
  var [fieldError, setFieldError] = React.useState(null);
  // Which field the error is under: "mode" when a switch of Mode was refused, else "value" (the default, or the ordered list). A refused save says why
  // under the field that changed.
  var [errorAt, setErrorAt] = React.useState("value");
  var [remembered, setRemembered] = React.useState([]);
  var savingRef = React.useRef(false);

  var info = WEB_KINDS[kind] || WEB_KINDS.search;
  var t = info.testid;

  var cfg = (active && active.data && active.data.config) ? active.data.config : (active && active.data);
  var providerRows = (providers && providers.data) ? (Array.isArray(providers.data) ? providers.data : (providers.data.items || [])) : [];

  React.useEffect(function () {
    if (cfg && cfg.mode === "aggregated" && Array.isArray(cfg.provider_ids)) {
      setRemembered(cfg.provider_ids);
    }
  }, [cfg]);

  var isLoading = (!active || (!active.data && !active.error)) || (!providers || (!providers.data && !providers.error));
  var hasError = (active && active.error && !active.data) || (providers && providers.error && !providers.data);

  if (isLoading) {
    return (
      <div className="muted" data-testid={t + "-loading"}>
        {info.loading}
      </div>
    );
  }

  if (hasError) {
    var err = (active && active.error) || (providers && providers.error);
    var detailMsg = "";
    if (window.primerApi && typeof window.primerApi.readRefusal === "function") {
      detailMsg = window.primerApi.readRefusal(err, "Load failed").message;
    } else if (err && err.message) {
      detailMsg = err.message;
    }
    var isRetrying = !!((active && active.loading) || (providers && providers.loading));
    return (
      <div data-testid={t + "-error"}>
        <Banner
          kind="error"
          title={info.loadError}
          detail={detailMsg}
          actions={
            <Btn
              data-testid={t + "-retry"}
              busy={isRetrying}
              onClick={function () {
                if (active && typeof active.refetch === "function") active.refetch();
                if (providers && typeof providers.refetch === "function") providers.refetch();
              }}
            >
              Retry
            </Btn>
          }
        />
      </div>
    );
  }

  function doSave(nextConfig, at) {
    if (savingRef.current) return;
    savingRef.current = true;
    setSaving(true);
    setFieldError(null);

    window.primerApi.apiFetch("PUT", info.activePath, { config: nextConfig })
      .then(function () {
        savingRef.current = false;
        setSaving(false);
        setFieldError(null);
        if (window.primerApi && typeof window.primerApi.toastPush === "function") {
          window.primerApi.toastPush({
            kind: "success",
            title: info.saved,
            detail: WEB_summary(kind, nextConfig, providerRows),
          });
        }
        if (active && typeof active.refetch === "function") active.refetch();
      })
      .catch(function (err) {
        savingRef.current = false;
        setSaving(false);
        var text = WEB_refusalText(err, info.notSaved);
        setFieldError(text);
        setErrorAt(at === "mode" ? "mode" : "value");
        if (window.primerApi && typeof window.primerApi.toastPush === "function") {
          window.primerApi.toastPush({
            kind: "error",
            title: info.notSaved,
            detail: text,
            requestId: (err && err.requestId) || null,
          });
        }
        if (active && typeof active.refetch === "function") active.refetch();
        if (providers && typeof providers.refetch === "function") providers.refetch();
      });
  }

  function handleModeChange(newMode) {
    if (newMode === (cfg ? cfg.mode : "single")) return;
    var rowIds = providerRows.map(function (r) { return r.id; });
    var validRemembered = [];
    for (var i = 0; i < remembered.length; i++) {
      if (rowIds.indexOf(remembered[i]) >= 0) {
        validRemembered.push(remembered[i]);
      }
    }
    var nextCfg = WEB_switchMode(cfg, newMode, validRemembered);
    doSave(nextCfg, "mode");
  }

  function handleDefaultChange(e) {
    var val = e.target.value;
    doSave({ mode: "single", provider_id: val }, "value");
  }

  function handleToggle(id) {
    var next = WEB_toggleMember(cfg, id);
    if (!next) {
      setFieldError("Keep at least one " + info.noun + ". Switch to Single to use one " + info.noun + ".");
      setErrorAt("value");
      return;
    }
    setFieldError(null);
    doSave(next, "value");
  }

  function handleToggleAll(checked, keys) {
    if (!checked) {
      setFieldError("Keep at least one " + info.noun + ". Switch to Single to use one " + info.noun + ".");
      setErrorAt("value");
      return;
    }
    var nextIds = (cfg && Array.isArray(cfg.provider_ids)) ? cfg.provider_ids.slice() : [];
    for (var i = 0; i < keys.length; i++) {
      if (nextIds.indexOf(keys[i]) === -1) {
        nextIds.push(keys[i]);
      }
    }
    setFieldError(null);
    doSave({ mode: "aggregated", provider_ids: nextIds }, "value");
  }

  var sortedProviders = WEB_sortProviders(kind, providerRows);
  var currentSingleId = cfg ? (cfg.provider_id || "") : "";
  var isCurrentMissing = currentSingleId !== "" && !providerRows.some(function (r) { return r.id === currentSingleId; });
  var modeError = errorAt === "mode" ? fieldError : null;
  var valueError = errorAt === "mode" ? null : fieldError;
  var defaultError = valueError || (isCurrentMissing ? (currentSingleId + " no longer exists. Pick another " + info.noun + ".") : null);

  var baseChainRows = WEB_chainRows(kind, cfg, providerRows);
  var memberIds = (cfg && Array.isArray(cfg.provider_ids)) ? cfg.provider_ids : [];
  var memberCount = memberIds.length;

  var checkTableRows = baseChainRows.map(function (r) {
    if (!r.checked) {
      return {
        key: r.key,
        label: r.label,
        checked: false,
        disabled: readOnly || undefined,
        extra: null,
      };
    }
    var idx = memberIds.indexOf(r.key);
    var pos = idx >= 0 ? idx + 1 : 1;
    var isFirst = idx === 0;
    var isLast = idx === memberCount - 1;

    var extraNode = (
      <span className="row" style={{ alignItems: "center", gap: 4 }}>
        <span data-testid={t + "-pos:" + r.key} className="muted" style={{ minWidth: 20 }}>
          {pos}
        </span>
        <Btn
          size="sm"
          kind="ghost"
          data-testid={t + "-up:" + r.key}
          aria-label={"Move " + r.key + " up"}
          disabled={isFirst || readOnly}
          blocked={saving}
          onClick={function () {
            var next = WEB_moveMember(cfg, r.key, -1);
            if (next) doSave(next, "value");
          }}
        >
          {"\u2191"}
        </Btn>
        <Btn
          size="sm"
          kind="ghost"
          data-testid={t + "-down:" + r.key}
          aria-label={"Move " + r.key + " down"}
          disabled={isLast || readOnly}
          blocked={saving}
          onClick={function () {
            var next = WEB_moveMember(cfg, r.key, 1);
            if (next) doSave(next, "value");
          }}
        >
          {"\u2193"}
        </Btn>
      </span>
    );

    return {
      key: r.key,
      label: r.label,
      checked: true,
      disabled: readOnly || undefined,
      extra: extraNode,
    };
  });

  return (
    <PK_Section title={info.title} testid={t + "-section"}>
      <PK_Grid cols={cols}>
        <PK_Field label="Mode" error={modeError}>
          <PK_Segmented
            options={[
              { value: "single", label: "Single" },
              { value: "aggregated", label: "Aggregated" },
            ]}
            value={cfg ? cfg.mode : "single"}
            onChange={handleModeChange}
            disabled={readOnly || undefined}
            testid={t + "-mode"}
            ariaLabel={info.title + " mode"}
          />
        </PK_Field>
        {cfg && cfg.mode === "aggregated" ? (
          <PK_Field label={info.orderLabel} help={info.orderHelp} error={valueError}>
            <PK_CheckTable
              rows={checkTableRows}
              onToggle={handleToggle}
              onToggleAll={handleToggleAll}
              extraLabel="Order"
              testid={t + "-chain"}
            />
          </PK_Field>
        ) : (
          <PK_Field label={info.defaultLabel} help={info.defaultHelp} error={defaultError}>
            <select
              data-testid={t + "-default"}
              aria-label={info.defaultLabel}
              value={currentSingleId}
              onChange={handleDefaultChange}
              disabled={readOnly || undefined}
              aria-busy={saving ? "true" : "false"}
            >
              {isCurrentMissing ? (
                <option key={currentSingleId} value={currentSingleId}>
                  {currentSingleId + " (missing)"}
                </option>
              ) : null}
              {sortedProviders.map(function (r) {
                return (
                  <option key={r.id} value={r.id}>
                    {WEB_optionLabel(kind, r)}
                  </option>
                );
              })}
            </select>
          </PK_Field>
        )}
      </PK_Grid>
      {readOnly ? (
        <div className="muted" data-testid={t + "-readonly-note"}>
          Only an admin can change this
        </div>
      ) : null}
      {kind === "search" ? (
        <div style={{ marginTop: 8 }}>
          <Btn
            kind="ghost"
            size="sm"
            data-testid="web-search-manage"
            onClick={onManageProviders || function () {}}
          >
            {"Manage search providers in Providers \u203a Web Search \u2192"}
          </Btn>
        </div>
      ) : null}
      {children}
      <PR_PagedNote list={props.providers && props.providers.data} noun={WEB_KINDS[kind].noun + "s"} testid={WEB_KINDS[kind].testid + "-providers-note"} />
    </PK_Section>
  );
}

function WEB_useKind(kind, enabled) {
  var k = WEB_KINDS[kind];
  var activeKey = enabled ? ("web:" + kind + ":active") : null;
  var listKey = enabled ? ("web:" + kind + ":providers") : null;
  var activeFetcher = function () {
    return window.primerApi.apiFetch("GET", k.activePath);
  };
  // Every provider, every page (PR_fetchAllPages, ui/foundation/api.js).
  var listFetcher = function (signal) {
    return PR_fetchAllPages(k.listPath, { signal: signal });
  };
  var activeRes = window.primerApi.useResource(activeKey, activeFetcher, { pollMs: 0 });
  var providersRes = window.primerApi.useResource(listKey, listFetcher, { pollMs: 0 });
  return { active: activeRes, providers: providersRes };
}

function WEB_fetcherCard(row, config) {
  var title = row.id;
  var subtitle = WEB_typeLabel("fetch", row.provider_type || (row.config && row.config.type));
  var badge = row.id === "local" ? "built in" : undefined;
  var icon = {
    path: "M7 1.5a5.5 5.5 0 1 0 0 11 5.5 5.5 0 0 0 0-11Z M1.5 7h11 M7 1.5c2.4 2.6 2.4 8.4 0 11-2.4-2.6-2.4-8.4 0-11",
  };
  var facts = [];
  if (row.id === "local") {
    facts.push("Fetches pages directly; no key");
  } else if (row.provider_type === "jina" || (row.config && row.config.type === "jina")) {
    if (row.config && row.config.api_key && String(row.config.api_key).trim() !== "") {
      facts.push("Key set");
    } else {
      facts.push("No key (rate-limited)");
    }
  } else {
    if (row.config && row.config.api_key && String(row.config.api_key).trim() !== "") {
      facts.push("Key set");
    }
  }

  if (config) {
    if (config.mode === "single" && config.provider_id === row.id) {
      facts.push("Default fetcher");
    } else if (config.mode === "aggregated" && Array.isArray(config.provider_ids)) {
      var idx = config.provider_ids.indexOf(row.id);
      if (idx >= 0) {
        facts.push("Fetch order: " + (idx + 1) + " of " + config.provider_ids.length);
      }
    }
  }

  return {
    id: row.id,
    icon: icon,
    badge: badge,
    title: title,
    subtitle: subtitle,
    facts: facts,
  };
}

function WEB_countText(shown, total) {
  var noun = total === 1 ? "fetcher" : "fetchers";
  if (shown !== total) {
    return shown + " of " + total + " " + noun;
  }
  return total + " " + noun;
}

function WEB_emptyText(q, total) {
  if (q && String(q).trim() && total > 0) {
    return 'No fetchers match "' + q + '"';
  }
  return "No fetchers yet";
}

var WEB_EGRESS = {
  title: "Allowed internal addresses",
  testid: "web-egress",
  help: "Web tools refuse internal addresses. Add a range (100.64.0.0/10), an address or a host name to allow it. Cloud metadata addresses stay blocked.",
  baselineLabel: "Set by the server config",
  loading: "Loading allowed internal addresses\u2026",
  loadError: "Allowed internal addresses did not load",
  saved: "Allowed internal addresses updated",
  notSaved: "Allowed internal addresses not saved",
};

// The textarea's lines as the PUT's entries: trimmed, blanks dropped.
function WEB_egressEntries(text) {
  var out = [];
  var lines = String(text == null ? "" : text).split("\n");
  for (var i = 0; i < lines.length; i++) {
    var t = lines[i].trim();
    if (t !== "") out.push(t);
  }
  return out;
}

// Egress allowlist (2026-12-09 egress-allowlist-setting): the stored list the
// admin edits one entry per line, the env baseline beside it read-only.
// Admin only (the page renders it for admins alone); the route is
// admin-only too.
function WEB_EgressSection() {
  var res = window.primerApi.useResource("web:egress:policy", function (signal) {
    return window.SH_api.egressPolicy(signal);
  }, { pollMs: 0 });

  var [draft, setDraft] = React.useState(null);
  var [saving, setSaving] = React.useState(false);
  var [fieldError, setFieldError] = React.useState(null);
  var savingRef = React.useRef(false);

  var policy = (res && res.data) ? res.data : null;
  var allow = (policy && Array.isArray(policy.allow)) ? policy.allow : [];
  var baseline = (policy && Array.isArray(policy.baseline)) ? policy.baseline : [];

  React.useEffect(function () {
    if (policy) setDraft(allow.join("\n"));
  }, [policy]);

  var isLoading = !res || (!res.data && !res.error);
  if (isLoading) {
    return (
      <div className="muted" data-testid="web-egress-loading">
        {WEB_EGRESS.loading}
      </div>
    );
  }

  if (res.error && !res.data) {
    var detailMsg = "";
    if (window.primerApi && typeof window.primerApi.readRefusal === "function") {
      detailMsg = window.primerApi.readRefusal(res.error, "Load failed").message;
    } else if (res.error && res.error.message) {
      detailMsg = res.error.message;
    }
    return (
      <div data-testid="web-egress-error">
        <Banner
          kind="error"
          title={WEB_EGRESS.loadError}
          detail={detailMsg}
          actions={
            <Btn
              data-testid="web-egress-retry"
              busy={!!res.loading}
              onClick={function () {
                if (typeof res.refetch === "function") res.refetch();
              }}
            >
              Retry
            </Btn>
          }
        />
      </div>
    );
  }

  var entriesText = draft === null ? "" : String(draft);

  function doSave(entries) {
    if (savingRef.current) return;
    savingRef.current = true;
    setSaving(true);
    setFieldError(null);

    window.SH_api.setEgressPolicy(entries).then(function () {
      savingRef.current = false;
      setSaving(false);
      if (window.primerApi && typeof window.primerApi.toastPush === "function") {
        window.primerApi.toastPush({ kind: "success", title: WEB_EGRESS.saved });
      }
      if (typeof res.refetch === "function") res.refetch();
    }).catch(function (err) {
      savingRef.current = false;
      setSaving(false);
      var text = WEB_refusalText(err, WEB_EGRESS.notSaved);
      setFieldError(text);
      if (window.primerApi && typeof window.primerApi.toastPush === "function") {
        window.primerApi.toastPush({
          kind: "error",
          title: WEB_EGRESS.notSaved,
          detail: text,
          requestId: (err && err.requestId) || null,
        });
      }
      if (typeof res.refetch === "function") res.refetch();
    });
  }

  return (
    <PK_Section title={WEB_EGRESS.title} testid={WEB_EGRESS.testid}>
      <PK_Grid cols={2}>
        <PK_Field label="Allowed" help={WEB_EGRESS.help} error={fieldError}>
          <textarea
            data-testid="web-egress-entries"
            aria-label={WEB_EGRESS.title}
            value={entriesText}
            onChange={function (e) { setDraft(e.target.value); }}
            aria-busy={saving ? "true" : "false"}
          />
        </PK_Field>
        <PK_Field label={WEB_EGRESS.baselineLabel}>
          <div className="muted" data-testid="web-egress-baseline">
            {baseline.length === 0 ? "None" : baseline.join("\n")}
          </div>
        </PK_Field>
      </PK_Grid>
      <div style={{ marginTop: 8 }}>
        <Btn
          kind="primary"
          size="sm"
          data-testid="web-egress-save"
          busy={saving}
          onClick={function () { doSave(WEB_egressEntries(entriesText)); }}
        >
          Save
        </Btn>
      </div>
    </PK_Section>
  );
}

function WEB_SettingsPage() {
  var con = (typeof NV_useConsole === "function") ? NV_useConsole() : { role: "admin", goView: function () {} };
  var isAdmin = con && con.role === "admin";
  // ACL-P4 Task 9: everyone reads the web settings (secrets masked by the
  // server); only an admin changes them.
  var readOnly = !isAdmin;
  var viewport = (window.primerApi && typeof window.primerApi.useViewport === "function")
    ? window.primerApi.useViewport()
    : { isMobile: false };
  var isMobile = !!(viewport && viewport.isMobile);

  var searchRes = WEB_useKind("search", true);
  var fetchRes = WEB_useKind("fetch", true);

  var fetchProviders = (fetchRes.providers && fetchRes.providers.data)
    ? (Array.isArray(fetchRes.providers.data) ? fetchRes.providers.data : (fetchRes.providers.data.items || []))
    : [];
  var sortedFetchers = WEB_sortProviders("fetch", fetchProviders);

  var pf = PK_usePagedFilter(sortedFetchers, {
    pageSize: 12,
    text: function (row) {
      return row.id + " " + WEB_typeLabel("fetch", row.provider_type || (row.config && row.config.type));
    },
  });

  var [overlayRow, setOverlayRow] = React.useState(null);
  var [overlayOpen, setOverlayOpen] = React.useState(false);

  var RegisterOverlay = window.PC_RegisterOverlay;
  var hasOverlay = typeof RegisterOverlay === "function";

  function closeOverlay() {
    setOverlayOpen(false);
    setOverlayRow(null);
    if (fetchRes.providers && typeof fetchRes.providers.refetch === "function") {
      fetchRes.providers.refetch();
    }
    if (fetchRes.active && typeof fetchRes.active.refetch === "function") {
      fetchRes.active.refetch();
    }
  }

  var headerAction = hasOverlay ? {
    label: "+ Fetcher",
    onClick: function () {
      if (readOnly) return;
      setOverlayRow(null);
      setOverlayOpen(true);
    },
    disabled: readOnly || undefined,
    title: readOnly ? "Only an admin can change this" : undefined,
    testid: "web-add-fetcher",
  } : null;

  var fetchCfg = (fetchRes.active && fetchRes.active.data && fetchRes.active.data.config)
    ? fetchRes.active.data.config
    : (fetchRes.active && fetchRes.active.data);

  var sectionCols = isMobile ? 1 : 2;

  return (
    <div className="col" data-testid="web-page" style={{ gap: 16 }}>
      <PK_PageHeader
        title="Web"
        count={WEB_countText(pf.total, sortedFetchers.length)}
        filter={{
          value: pf.q,
          onChange: pf.setQ,
          label: "Filter fetchers",
          testid: "web-fetcher-filter",
        }}
        pager={{
          page: pf.page,
          pages: pf.pages,
          from: pf.from,
          to: pf.to,
          total: pf.total,
          onPage: pf.setPage,
        }}
        action={headerAction}
      />
      <WEB_ActiveConfigSection
        kind="search"
        active={searchRes.active}
        providers={searchRes.providers}
        cols={sectionCols}
        readOnly={readOnly}
        onManageProviders={function () {
          con.goView("platform", "providers", "web_search");
        }}
      />
      <WEB_ActiveConfigSection
        kind="fetch"
        active={fetchRes.active}
        providers={fetchRes.providers}
        cols={sectionCols}
        readOnly={readOnly}
      >
        <div style={{ marginTop: 16 }}>
          <PK_CardGrid testid="web-fetchers">
            {pf.visible.length === 0 ? (
              <div className="muted" data-testid="web-fetchers-empty">
                {WEB_emptyText(pf.q, sortedFetchers.length)}
              </div>
            ) : (
              pf.visible.map(function (row) {
                var card = WEB_fetcherCard(row, fetchCfg);
                return (
                  <PK_Card
                    key={row.id}
                    id={row.id}
                    icon={card.icon}
                    badge={card.badge}
                    title={card.title}
                    subtitle={card.subtitle}
                    facts={card.facts}
                    onOpen={function () {
                      if (readOnly) return;
                      setOverlayRow(row);
                      setOverlayOpen(true);
                    }}
                  />
                );
              })
            )}
          </PK_CardGrid>
        </div>
      </WEB_ActiveConfigSection>
      {/* Egress allowlist: stored entries an admin edits without a restart;
          the env baseline shows beside them read-only. Non-admins see no
          section (the route is admin-only, so there is nothing to read). */}
      {isAdmin ? <WEB_EgressSection /> : null}
      {overlayOpen && hasOverlay ? (
        <RegisterOverlay
          initialClass="web_fetch"
          allowedClasses={["web_fetch"]}
          editRow={overlayRow || undefined}
          onClose={closeOverlay}
          onSaved={closeOverlay}
        />
      ) : null}
    </div>
  );
}

window.WEB_SettingsPage = WEB_SettingsPage;
