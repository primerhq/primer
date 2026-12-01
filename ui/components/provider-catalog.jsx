/* global React, window, Btn, Banner, PK_PageHeader, PK_CardGrid, PK_Card, PK_usePagedFilter, PK_Fold, PK_cardFacts, PR_fetchAllPages, PR_PagedNote, NV_useConsole */
// ============================================================================
// Unified provider catalog (Plan 01 kit switch-over, Plan 02 Task 20).
//
// Mount contract: props are exactly { initialClass, initialInstanceId, onNavigate }
// Navigation leaves through onNavigate as a structured ref.
// ============================================================================

const PROVIDER_CLASSES = window.PC_CLASSES;

function PC_cardFor(klass, row, ctx) {
  const isBuiltin = window.PC_isBuiltin(klass.key, row.id);
  const kind = row.provider || row.provider_type || row.backend;
  const kindLabel = window.PC_kindLabel(klass.key, kind);
  const subParts = [klass.label];
  if (kindLabel) subParts.push(kindLabel);
  const flavor = row.config && row.config.flavor;
  if (flavor && flavor !== "other") {
    const flavorLabel = (window.PC_FLAVOR_LABELS && window.PC_FLAVOR_LABELS[flavor]) || flavor;
    subParts.push(flavorLabel);
  }

  // The normal state says nothing: a provider that answers draws no status, only an unreachable one.
  let status = null;
  if (klass.profiles && row.last_probe_at != null && !row.last_probe_ok) {
    status = { label: "unreachable", tone: "error" };
  }

  const rawFacts = [];
  if (klass.profiles) {
    const url = (row.config && (row.config.url || row.config.base_url)) || row.url;
    if (url) {
      try {
        rawFacts.push(new URL(url).host);
      } catch (e) {
        rawFacts.push(url);
      }
    }
    const count = (ctx.profileCounts && ctx.profileCounts[row.id]) || 0;
    rawFacts.push(window.PC_countOf ? window.PC_countOf(count, "profile", "profiles") : `${count} ${count === 1 ? "profile" : "profiles"}`);
    if (row.last_probe_at != null && !row.last_probe_ok && row.last_error) {
      rawFacts.push(String(row.last_error).slice(0, 80));
    }
  } else if (klass.key === "embedding" || klass.key === "cross_encoder") {
    const models = row.models || [];
    rawFacts.push(window.PC_countOf ? window.PC_countOf(models.length, "model", "models") : `${models.length} ${models.length === 1 ? "model" : "models"}`);
    if (models.length > 0) {
      const first = models[0];
      const firstName = typeof first === "string" ? first : (first && first.name) || "";
      if (firstName) rawFacts.push(firstName);
    }
  } else if (klass.key === "ssp") {
    const cfg = row.config || {};
    if (cfg.path) {
      rawFacts.push(String(cfg.path));
    } else if (cfg.hostname && cfg.database) {
      rawFacts.push(`${cfg.hostname}/${cfg.database}`);
    } else if (cfg.hostname) {
      rawFacts.push(String(cfg.hostname));
    }
  } else if (klass.key === "workspace") {
    const cfg = row.config || {};
    const k = row.provider || "";
    if (k === "local") {
      rawFacts.push(cfg.root_path || cfg.path || "");
    } else if (k === "container") {
      rawFacts.push(cfg.runtime || "");
    } else if (k === "kubernetes") {
      rawFacts.push(`namespace ${cfg.namespace || "default"}`);
    }
  } else if (klass.key === "web_search") {
    if (isBuiltin) rawFacts.push("cannot be deleted");
  } else if (klass.key === "channel") {
    // channel has no facts
  } else if (klass.key === "artifact_storage") {
    const cfg = row.config || {};
    if (cfg.root) rawFacts.push(String(cfg.root));
    else if (cfg.bucket) rawFacts.push(String(cfg.bucket));
  } else if (klass.key === "tts") {
    if (row.default_model) rawFacts.push(`model ${row.default_model}`);
    if (row.default_voice) rawFacts.push(`voice ${row.default_voice}`);
  } else if (klass.key === "stt") {
    if (row.default_model) rawFacts.push(`model ${row.default_model}`);
  }

  const menu = isBuiltin || ctx.readOnly ? null : [
    {
      label: "Delete",
      danger: true,
      testid: `pc-card-delete:${klass.key}:${row.id}`,
      onClick: () => ctx.onDelete(klass, row),
    },
  ];

  // ACL-P4-T7: who can use a grantable provider (Public / N people /
  // Admins only), from the row's access. The catalog's grantable classes are
  // the seven a user-owned entity references; the global-settings classes
  // (web search / fetch, TTS / ASR, artifact store) carry no grant. Rides the
  // badge slot (the reachability status chip is the profile-carrying classes' own).
  const GRANTABLE = { llm: 1, agent_runtime: 1, embedding: 1, cross_encoder: 1, ssp: 1, workspace: 1, channel: 1 };
  let badge = isBuiltin ? "built in" : null;
  if (GRANTABLE[klass.key]) {
    const useBadge = typeof window.SHR_useBadge === "function" ? window.SHR_useBadge(row.access) : null;
    if (useBadge) badge = isBuiltin ? "built in · " + useBadge : useBadge;
  }

  return {
    id: `${klass.key}:${row.id}`,
    icon: { path: klass.iconPath },
    title: row.id,
    subtitle: subParts.join(" · "),
    badge: badge,
    status: status,
    facts: rawFacts,
    menu: menu,
    onOpen: () => { if (!ctx.readOnly) ctx.onOpen(klass, row); },
  };
}

function resolveClassKey(initialClass) {
  if (initialClass && window.PC_CLASSES && window.PC_CLASSES.some((c) => c.nav && c.key === initialClass)) {
    return initialClass;
  }
  return "all";
}

function ProviderCatalog({ initialClass, initialInstanceId, onNavigate }) {
  const { apiFetch, useViewport, toastPush } = window.primerApi || {};
  // ACL-P4 Task 9: the provider reads are user tier (the global-settings classes are); only an admin registers, edits or deletes.
  const con = typeof NV_useConsole === "function" ? NV_useConsole() : null;
  const readOnly = !con || con.role !== "admin";
  const viewport = typeof useViewport === "function" ? useViewport() : { isMobile: false };
  const isMobile = !!(viewport && viewport.isMobile);

  const [classKey, setClassKey] = React.useState(() => resolveClassKey(initialClass));
  const [instanceId, setInstanceId] = React.useState(initialInstanceId || null);
  const [reloadKey, setReloadKey] = React.useState(0);
  const [loading, setLoading] = React.useState(true);
  const [classData, setClassData] = React.useState({});
  const [classErrors, setClassErrors] = React.useState({});
  // What each class's read answered (PR_fetchAllPages): its note says when it was cut short.
  const [classLists, setClassLists] = React.useState({});
  // The reads last drawn, per class: a reload cut short by a failure keeps them (as useResource keeps a list it shows; PR_partialFailure).
  const classListsRef = React.useRef({});
  const [profileCounts, setProfileCounts] = React.useState({});
  const [profilesList, setProfilesList] = React.useState(null);
  // The failure of a profiles read that came back failed outright (a first-page failure resolves
  // to {items: [], error}); a cut-short read keeps speaking through the envelope's own truncated note.
  const [profilesError, setProfilesError] = React.useState(null);

  const [overlayState, setOverlayState] = React.useState({
    open: false,
    initialClass: null,
    editRow: null,
  });
  // PC_RegisterOverlay reports a successful save and then reports its close.
  // A panel-class save uses the first callback to open the created provider's
  // detail; the following close must not replace that navigation with the list.
  const savedPanelRef = React.useRef(false);

  const refetch = React.useCallback(() => {
    setReloadKey((k) => k + 1);
  }, []);

  React.useEffect(() => {
    setClassKey(resolveClassKey(initialClass));
  }, [initialClass]);

  React.useEffect(() => {
    setInstanceId(initialInstanceId || null);
  }, [initialInstanceId]);

  const classesToFetch = React.useMemo(() => {
    if (!window.PC_CLASSES) return [];
    if (classKey === "all") {
      return window.PC_CLASSES.filter((c) => c.nav);
    }
    const found = window.PC_classByKey ? window.PC_classByKey(classKey) : window.PC_CLASSES.find((c) => c.key === classKey);
    return found ? [found] : [];
  }, [classKey]);

  React.useEffect(() => {
    let cancelled = false;
    // Aborted when the classes change or the page closes, so a read stops asking for pages nobody will draw.
    const ctrl = new AbortController();
    const signal = ctrl.signal;
    setLoading(true);

    // Every provider of each class and every profile, every page of each (PR_fetchAllPages, ui/foundation/api.js).
    const fetches = classesToFetch.map(async (c) => {
      try {
        const res = await PR_fetchAllPages(`/${c.plural}`, { apiFetch, signal });
        // Two classes read one plural (LLM and Agent runtimes, the claude_code plan task 8): each draws only the rows its class accepts.
        return { key: c.key, items: ((res && res.items) || []).filter((row) => window.PC_classAccepts(c, row)), list: res, error: null };
      } catch (err) {
        return { key: c.key, items: [], list: null, error: err };
      }
    });

    const hasProfilesClass = classesToFetch.some((c) => c.profiles);
    // G10-2: a FAILED profiles read keeps its error (the class reads' PR_partialFailure shape), so
    // every card of a profile-carrying class does not silently read 0 profiles with the note silent.
    const profilesPromise = hasProfilesClass
      ? PR_fetchAllPages("/model_profiles", { apiFetch, signal }).catch((err) => ({ items: [], error: err }))
      : Promise.resolve({ items: [] });

    Promise.all([Promise.all(fetches), profilesPromise]).then(([results, profRes]) => {
      if (cancelled) return;
      const nextData = {};
      const nextErrors = {};
      const nextLists = {};
      results.forEach((r) => {
        const failure = window.PR_partialFailure(r.list);
        const kept = classListsRef.current[r.key];
        if (failure && kept) {
          // A reload cut short by a failure: the providers already drawn stay, and the failure is said in the class's error.
          nextData[r.key] = kept.items || [];
          nextLists[r.key] = kept;
          nextErrors[r.key] = failure;
          return;
        }
        nextData[r.key] = r.items;
        nextLists[r.key] = r.list;
        if (r.error) nextErrors[r.key] = r.error;
      });
      classListsRef.current = nextLists;
      const counts = {};
      ((profRes && profRes.items) || []).forEach((p) => {
        if (p.provider_id) {
          counts[p.provider_id] = (counts[p.provider_id] || 0) + 1;
        }
      });
      setClassData(nextData);
      setClassErrors(nextErrors);
      setClassLists(nextLists);
      setProfileCounts(counts);
      setProfilesList(profRes || null);
      setProfilesError(profRes && typeof profRes.error === "object" ? profRes.error : null);
      setLoading(false);
    });

    return () => {
      cancelled = true;
      ctrl.abort();
    };
  }, [classesToFetch, reloadKey, apiFetch]);

  const allRows = React.useMemo(() => {
    const rows = [];
    classesToFetch.forEach((c) => {
      const items = classData[c.key] || [];
      items.forEach((item) => {
        rows.push({
          key: `${c.key}:${item.id}`,
          klass: c,
          row: item,
        });
      });
    });
    return rows;
  }, [classesToFetch, classData]);

  // Deep-link initial instance resolution once loaded
  React.useEffect(() => {
    if (!instanceId || loading) return;
    const item = allRows.find((r) => r.row.id === instanceId);
    if (!item) return;
    if (item.klass.form !== "panel") {
      setOverlayState({
        open: true,
        initialClass: item.klass.key,
        editRow: item.row,
      });
    }
  }, [instanceId, loading, allRows]);

  // Command palette / register request listener
  React.useEffect(() => {
    if (typeof window.PC_useRegisterRequest === "function") {
      const take = (requestedKey) => {
        const target = requestedKey || (classKey === "all" ? "llm" : classKey);
        setOverlayState({ open: true, initialClass: target, editRow: null });
      };
      if (window.PC_REGISTER_REQUESTS && Array.isArray(window.PC_REGISTER_REQUESTS.takers)) {
        window.PC_REGISTER_REQUESTS.takers.push(take);
        if (window.PC_REGISTER_REQUESTS.pending) {
          const p = window.PC_REGISTER_REQUESTS.pending;
          window.PC_REGISTER_REQUESTS.pending = null;
          take(p.classKey);
        }
        return () => {
          const idx = window.PC_REGISTER_REQUESTS.takers.indexOf(take);
          if (idx >= 0) window.PC_REGISTER_REQUESTS.takers.splice(idx, 1);
        };
      }
    }
  }, [classKey]);

  const openRegister = (targetKey) => {
    setOverlayState({
      open: true,
      initialClass: targetKey || (classKey === "all" ? "llm" : classKey),
      editRow: null,
    });
  };

  const closeOverlay = () => {
    if (savedPanelRef.current) {
      savedPanelRef.current = false;
      return;
    }
    setOverlayState({ open: false, initialClass: null, editRow: null });
    setInstanceId(null);
    refetch();
    if (typeof onNavigate === "function") {
      onNavigate({ kind: "provider-class", classKey: classKey });
    }
  };

  const openProvider = (k, r) => {
    if (typeof onNavigate === "function") {
      onNavigate({ kind: "provider-instance", classKey: k.key, id: r.id });
    }
    if (k.form === "panel") {
      setInstanceId(r.id);
    } else {
      setOverlayState({
        open: true,
        initialClass: k.key,
        editRow: r,
      });
    }
  };

  const deleteProvider = async (klass, row) => {
    if (typeof window.confirmDialog !== "function") return;
    const ok = await window.confirmDialog({
      title: `Delete ${row.id}?`,
      message: `This removes the ${klass.noun} provider. Anything that uses it stops working.`,
      confirmLabel: "Delete provider",
      danger: true,
    });
    if (!ok) return;

    try {
      await apiFetch("DELETE", `/${klass.plural}/${encodeURIComponent(row.id)}`);
      if (typeof toastPush === "function") {
        toastPush({ kind: "success", title: "Provider deleted", detail: row.id });
      }
      refetch();
    } catch (err) {
      const refusal = (window.primerApi && window.primerApi.readRefusal && window.primerApi.readRefusal(err)) || {
        message: err.message || "Delete failed",
      };
      if (typeof toastPush === "function") {
        toastPush({ kind: "error", title: "Delete refused", detail: refusal.message });
      }
    }
  };

  const cardCtx = React.useMemo(() => ({
    profileCounts: profileCounts,
    readOnly: readOnly,
    onOpen: openProvider,
    onDelete: deleteProvider,
  }), [profileCounts, readOnly]);

  const paged = PK_usePagedFilter(allRows, {
    pageSize: 12,
    text: (r) => [r.row.id, r.klass.label, window.PC_kindLabel ? window.PC_kindLabel(r.klass.key, r.row.provider || r.row.provider_type || r.row.backend) : ""].join(" "),
  });

  const activeKlass = classKey !== "all" ? (window.PC_classByKey ? window.PC_classByKey(classKey) : (window.PC_CLASSES || []).find((c) => c.key === classKey)) : null;

  const savedFromOverlay = (row) => {
    if (activeKlass && activeKlass.form === "panel" && row && row.id) {
      savedPanelRef.current = true;
      setOverlayState({ open: false, initialClass: null, editRow: null });
      refetch();
      openProvider(activeKlass, row);
      return;
    }
    closeOverlay();
  };

  // Panel class inline detail
  if (instanceId && activeKlass && activeKlass.form === "panel") {
    const klass = activeKlass;
    const Detail = klass.key === "ssp" ? window.SSPDetail : klass.key === "workspace" ? window.WorkspaceProviderDetail : klass.key === "channel" ? window.ChannelProviderDetail : (klass.detail ? klass.detail() : null);
    const detailProps = {
      pushToast: toastPush,
      onBack: () => {
        setInstanceId(null);
        if (typeof onNavigate === "function") {
          onNavigate({ kind: "provider-class", classKey: classKey });
        }
      },
      onDeleted: () => {
        setInstanceId(null);
        if (typeof onNavigate === "function") {
          onNavigate({ kind: "provider-class", classKey: classKey });
        }
        refetch();
      },
    };
    detailProps[klass.detailProp || "providerId"] = instanceId;
    return (
      <div data-testid={`provider-body-${classKey}`}>
        {Detail ? <Detail {...detailProps} /> : null}
      </div>
    );
  }

  const totalCount = allRows.length;
  const headerTitle = classKey === "all" ? "Providers" : `${(activeKlass && activeKlass.label) || ""} providers`;
  const headerCount = `${totalCount} ${totalCount === 1 ? "provider" : "providers"}`;

  const ExtraComponent = classKey !== "all" && window.PC_TYPE_EXTRAS ? window.PC_TYPE_EXTRAS[classKey] : null;
  const classRows = classKey !== "all" ? (classData[classKey] || []) : [];
  const PC_RegisterOverlay = window.PC_RegisterOverlay;

  return (
    <div className="col pc-catalog" style={{ gap: 16 }}>
      <PK_PageHeader
        title={headerTitle}
        count={headerCount}
        filter={{
          value: paged.q,
          onChange: paged.setQ,
          label: "Filter providers",
          testid: "pc-filter",
        }}
        pager={{ ...paged, onPage: paged.setPage }}
        action={{
          label: "+ Register",
          onClick: () => openRegister(classKey === "all" ? "llm" : classKey),
          disabled: readOnly || undefined,
          title: readOnly ? "Only an admin can change this" : undefined,
          testid: "pc-register-open",
        }}
      />

      {ExtraComponent ? (
        <div data-testid={`pc-extras:${classKey}`}>
          {isMobile ? (
            <PK_Fold label="Defaults">
              <ExtraComponent rows={classRows} reload={refetch} />
            </PK_Fold>
          ) : (
            <ExtraComponent rows={classRows} reload={refetch} />
          )}
        </div>
      ) : null}

      <div data-testid={`provider-body-${classKey}`}>
        {classesToFetch.map((c) => {
          const err = classErrors[c.key];
          if (!err) return null;
          return (
            <div key={`err-${c.key}`} data-testid={`pc-error:${c.key}`} style={{ marginBottom: 12 }}>
              <Banner
                kind="error"
                title={`Could not load ${c.label} providers`}
                detail={window.primerApi.readRefusal(err, err && err.message).message}
                actions={
                  <Btn size="sm" icon="refresh" onClick={refetch}>Retry</Btn>
                }
              />
            </div>
          );
        })}

        {/* A class read cut short (the page cap, or a later page that failed) says so; a whole list says nothing (PR_PagedNote). */}
        {classesToFetch.map((c) => (
          <PR_PagedNote key={`trunc-${c.key}`} list={classLists[c.key]} noun={`${c.label} providers`} testid={`pc-truncated:${c.key}`} />
        ))}
        {classesToFetch.some((c) => c.profiles) ? (
          <PR_PagedNote list={profilesList} error={profilesError} noun="LLM profiles" testid="pc-truncated:profiles" />
        ) : null}

        {loading && totalCount === 0 && Object.keys(classErrors).length === 0 ? (
          <div className="pc-loading" role="status" data-testid="pc-loading">
            Loading providers…
          </div>
        ) : totalCount === 0 ? (
          <div className="pc-empty" data-testid={`pc-empty:${classKey}`}>
            No {classKey === "all" ? "providers registered" : `${(activeKlass && activeKlass.label) || ""} providers`} yet. Use + Register to add one.
          </div>
        ) : paged.visible.length === 0 ? (
          <div className="pc-filter-empty" data-testid="pc-filter-empty">
            No providers match "{paged.q}"
          </div>
        ) : (
          <PK_CardGrid testid="pc-cards">
            {paged.visible.map((item) => (
              <PK_Card key={item.key} {...PC_cardFor(item.klass, item.row, cardCtx)} />
            ))}
          </PK_CardGrid>
        )}
      </div>

      {overlayState.open && typeof PC_RegisterOverlay === "function" ? (
        <PC_RegisterOverlay
          initialClass={overlayState.initialClass}
          allowedClasses={classKey === "all" ? undefined : [classKey]}
          editRow={overlayState.editRow}
          onClose={closeOverlay}
          onSaved={savedFromOverlay}
          onDeleted={() => {
            closeOverlay();
          }}
        />
      ) : null}
    </div>
  );
}

window.PROVIDER_CLASSES = PROVIDER_CLASSES;
window.ProviderCatalog = ProviderCatalog;
window.PC_cardFor = PC_cardFor;
