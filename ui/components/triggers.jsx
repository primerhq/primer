/* global React, Icon, Btn, Modal, Banner, FormField, PR_fetchAllPages, PR_PagedNote */
// Triggers list + detail (stub) + create wizard.
// Prefix TR_ to avoid global name collisions.

// ============================================================================
// Constants
// ============================================================================

const TR_SLUG_RE = /^[a-z][a-z0-9-]{1,63}$/;

const TR_CATCHUP_OPTIONS = [
  { value: "one", label: "one: fire once for the most recent missed tick" },
  { value: "all", label: "all: replay up to 64 missed ticks per claim (oldest first)" },
  { value: "none", label: "none: drop missed ticks" },
];

// Fallback timezone list used when Intl.supportedValuesOf("timeZone") is
// unavailable (older browsers / non-standard runtimes). Keep this short
// and curated — the spec calls it out as the documented fallback.
const TR_TIMEZONE_FALLBACK = [
  "UTC",
  "America/Los_Angeles",
  "America/Denver",
  "America/Chicago",
  "America/New_York",
  "America/Sao_Paulo",
  "Europe/London",
  "Europe/Berlin",
  "Europe/Paris",
  "Europe/Moscow",
  "Africa/Cairo",
  "Asia/Dubai",
  "Asia/Karachi",
  "Asia/Kolkata",
  "Asia/Singapore",
  "Asia/Tokyo",
  "Australia/Sydney",
  "Pacific/Auckland",
];

// ============================================================================
// Helpers
// ============================================================================

function TR_supportedTimezones() {
  try {
    if (
      typeof Intl !== "undefined"
      && typeof Intl.supportedValuesOf === "function"
    ) {
      const list = Intl.supportedValuesOf("timeZone");
      if (Array.isArray(list) && list.length > 0) return list;
    }
  } catch (_e) { /* fall through */ }
  return TR_TIMEZONE_FALLBACK;
}

function TR_browserTimezone() {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  } catch (_e) {
    return "UTC";
  }
}

function TR_validateSlug(v) {
  if (!v) return "Slug is required";
  if (!TR_SLUG_RE.test(v)) return "Slug must match ^[a-z][a-z0-9-]{1,63}$";
  return "";
}

// A CONSERVATIVE shape check of a cron expression, run when leaving step 2 (admin review ADM-21). The server's validator (croniter) accepts the
// aliases (@daily, @hourly, ...) and 5 to 7 space-separated fields, so anything else is certainly refused and can be said at once; whether the
// VALUES are valid (a 60 in the minute field) is the server's call and comes back as cron_invalid, which returns to the cron field
// (TR_scheduleFault). It must never refuse what the server accepts. "" means "looks fine".
// tests/ui/test_trigger_wizard_schedule_errors.py checks that against the real croniter.
function TR_cronShapeError(expr) {
  var s = String(expr || "").trim();
  if (!s) return "Enter a cron expression, for example 0 9 * * 1 for 09:00 every Monday.";
  if (s.charAt(0) === "@") return "";
  var n = s.split(/\s+/).length;
  if (n >= 5 && n <= 7) return "";
  return "A cron expression has 5 fields: minute, hour, day of month, month and day of week (0 9 * * 1 is 09:00 every Monday). This one has "
    + n + (n === 1 ? " field." : " fields.");
}

// The schedule refusal of a failed create as {field, message} (field "cron" or "timezone"), or null when the failure is about something else. The code
// comes from the one reader (window.primerApi.readRefusal), wherever the API put it.
function TR_scheduleFault(err) {
  var r = window.primerApi.readRefusal(err);
  if (r.code !== "cron_invalid" && r.code !== "timezone_invalid") return null;
  return { field: r.code === "cron_invalid" ? "cron" : "timezone", message: r.sentence || (err && err.message) || "" };
}

// Auto-slug a free-text name (lowercase, hyphenate, trim length).
function TR_autoSlug(str) {
  return (str || "")
    .toLowerCase()
    .replace(/[^a-z0-9-]/g, "-")
    .replace(/-+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 63);
}

// Relative-time formatter for next/last fire timestamps. Returns a short
// string like "in 2h" / "5m ago" / "—" for null.
function TR_relTime(iso) {
  if (!iso) return "";
  const t = typeof iso === "string" ? Date.parse(iso) : (iso instanceof Date ? iso.getTime() : NaN);
  if (!Number.isFinite(t)) return iso;
  const diffMs = t - Date.now();
  const future = diffMs > 0;
  const abs = Math.abs(diffMs);
  const s = Math.round(abs / 1000);
  const m = Math.round(s / 60);
  const h = Math.round(m / 60);
  const d = Math.round(h / 24);
  let body;
  if (s < 45) body = `${s}s`;
  else if (m < 45) body = `${m}m`;
  else if (h < 36) body = `${h}h`;
  else body = `${d}d`;
  return future ? `in ${body}` : `${body} ago`;
}

// Build the default datetime-local value for "now + 1 hour" in the
// browser's local timezone (datetime-local inputs use local time, no
// offset). Returns "YYYY-MM-DDTHH:MM".
function TR_defaultFireAtLocal() {
  const d = new Date(Date.now() + 60 * 60 * 1000);
  const pad = (n) => String(n).padStart(2, "0");
  return (
    d.getFullYear() + "-" +
    pad(d.getMonth() + 1) + "-" +
    pad(d.getDate()) + "T" +
    pad(d.getHours()) + ":" +
    pad(d.getMinutes())
  );
}

// The server serves a webhook token only to the trigger's owner or an admin
// (security review A-20); everyone else gets this mask in its place.
const TR_TOKEN_MASK = "•••redacted•••";
function TR_tokenMasked(trigger) {
  return trigger?.config?.token === TR_TOKEN_MASK;
}

// Build the full webhook URL from a trigger object.
// Uses window.location.origin so it adapts to the deployment URL.
function TR_webhookUrl(trigger) {
  if (!trigger || trigger.config?.kind !== "webhook") return null;
  const token = trigger.config?.token;
  if (!token || TR_tokenMasked(trigger)) return null;
  const origin = (typeof window !== "undefined" && window.location?.origin) || "";
  return `${origin}/v1/webhooks/${token}`;
}

// What a failed trigger write says, for Rotate token, Clear HMAC and the HMAC dialog: the same text every other dialog shows (TR_refusalText), so a
// 403 on a webhook secret says WHY and what to do, and the auth gate's bare code is never printed.
function TR_writeErrorText(err, fallback) {
  return TR_refusalText(err, fallback);
}

// What to do about each refusal the triggers API can answer (ticket 01a11bf7-15b7). The CODE is never shown: it only picks the sentence, a template
// with a {message} slot for the server's own words, because some messages are whole sentences and some are a bare id (trigger_not_found carries just
// "tr-9fab..."). tests/ui/test_trigger_refusals.py checks the keys against the codes primer/api/routers/triggers.py raises, so the table cannot drift.
var TR_REMEDIES = {
  trigger_slug_conflict: "{message}. Choose a different slug.",
  trigger_not_found: "Trigger {message} was not found: it may have been deleted. Go back to the triggers list.",
  subscription_not_found: "Subscription {message} was not found: it may have been deleted. Reload the trigger to see its current subscriptions.",
  trigger_kind_immutable: "{message}. To change the kind, create a new trigger.",
  not_a_webhook_trigger: "{message}. Only a webhook trigger has a token.",
  parked_session_only_from_yield: "{message}. A session creates one itself when it waits on the trigger; it is not made from here.",
  cron_invalid: "{message}. Check each field's range (minute 0-59, hour 0-23, day of month 1-31, month 1-12, weekday 0-6).",
  text_pattern_unsafe: "{message}. Use a pattern without nested unbounded repetition, for example (a+)+, then save it again.",
  timezone_invalid: "{message}. Pick a timezone from the list.",
  reply_target_channel_not_found: "{message}. Name a channel that exists (or use a relative target), then save again.",
  reply_target_anchor_invalid: "{message}. Copy a thread id from that channel, then save again.",
  webhook_token_invalid: "{message}. A webhook token you set yourself must be 32 hexadecimal characters; leave it empty to keep the current one or rotate it to get a new one.",
};

// The code, the field and the server's own sentence of a failed write are read by the ONE reader in ui/foundation/api.js (window.primerApi.readRefusal,
// ticket 01a11cd1-7aaf): where the API puts them (extensions.code, extensions.error for the auth gate, an older detail object, a detail that is only a code),
// what a bare auth code means (a session that ended, a role that may not write) and what is not a sentence. tests/ui/test_trigger_refusals_real_envelopes.py
// feeds it the real envelopes of the auth gate and of this router.

// The banner's detail for a refused write: the server's message worked into one sentence about what to do. A code with no template shows the message
// alone; a code with no sentence from the server (the auth gate) gets the reader's own sentence; the code itself is never part of the text.
function TR_refusalText(err, fallback) {
  var r = window.primerApi.readRefusal(err, fallback, { codeAfterTitle: false });      // a code never goes in a banner's title: with no sentence it is the HTTP title alone
  if (!r.sentence) return r.message;
  var template = r.code ? TR_REMEDIES[r.code] : "";
  if (!template) return r.message;
  return template.replace("{message}", String(r.message).replace(/[.\s]+$/, ""));
}

// What a Fire now that the server ANSWERED says (the toast for it). POST /triggers/{id}/fire_now is a 200 in three cases: a disabled (or missing) trigger is
// {skipped: true, fire_id: null, results: []} and nothing was fired; otherwise `results` is one row per subscription delivery attempted, {ok, skipped, error_code,
// error_message ...}, and a delivery that failed is still a fire. A delivery that was skipped on purpose (no event match) is not a failure.
function TR_fireOutcome(res, label) {
  if (res && res.skipped) return { kind: "warning", title: "Not fired", detail: label + " is disabled; enable it to fire it." };
  const attempted = ((res && res.results) || []).filter((r) => r && !r.skipped);
  const failed = attempted.filter((r) => !r.ok);
  if (failed.length) {
    return { kind: "warning", title: "Fired, with failures", detail: label + ": " + failed.length + " of " + attempted.length + " deliveries failed; open the trigger to see why." };
  }
  return { kind: "success", title: "Trigger fired", detail: label };
}

// ACL-P3-T7: the access-level rule of the detail's buttons, the same shape as the collection's KN_writeGates:
// read sees but cannot write, full edits, fires and manages subscriptions but loses the owner verbs (delete,
// token rotation, sharing) to the owner. An unknown level (the access read in flight) fails open - the server
// enforces every write, this only removes the dead click.
const TR_RO_NOTE = "Read-only: you can view this trigger";
const TR_OWNER_NOTE = "Only an owner can do this";
function TR_writeGates(level) {
  var ro = level === "read";
  return { ro: ro, ownerOnly: !ro && level === "full" };
}
window.TR_writeGates = TR_writeGates;

// Copy text to clipboard + flash a brief toast.
function TR_CopyButton({ text, label, testId }) {
  const [copied, setCopied] = React.useState(false);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch (_e) {
      // Fallback: select the text.
    }
  };
  return (
    <Btn size="sm" kind="ghost" icon={copied ? "check" : "copy"} onClick={copy} data-testid={testId}>
      {copied ? "Copied" : (label || "Copy")}
    </Btn>
  );
}

// ============================================================================
// TR_TriggersPage — router shim
// ============================================================================

function TR_TriggersPage({ triggerId }) {
  const { useRouter } = window.primerApi;
  const { params } = useRouter();
  const id = triggerId || params.id;
  if (id) {
    const Detail = window.TR_TriggerDetail;
    if (Detail) return <Detail id={id} />;
    return null;
  }
  return <TR_TriggerList />;
}

// ============================================================================
// TR_TriggerList
// ============================================================================

// Page size for the triggers list table pager. Mirrors the windowing
// pattern used by the provider model picker (PAGE_SIZE = 50).
const TR_PAGE_SIZE = 25;

function TR_TriggerList() {
  const { useRouter, usePagedList, Pager } = window.primerApi;
  const { navigate } = useRouter();
  const [createOpen, setCreateOpen] = React.useState(false);

  // Server-side offset pagination (bug #19). Replaces the client-side slice
  // over a default-limit /triggers fetch, which silently capped the visible
  // list at the server's default page size.
  const list = usePagedList({
    key: "triggers:list",
    path: "/triggers",
    pageSize: TR_PAGE_SIZE,
    pollMs: 5000,
  });

  const items = list.items;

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

  const onCreated = (trigger) => {
    setCreateOpen(false);
    list.refetch();
    navigate("/triggers/" + trigger.id);
  };

  return (
    <div className="col" style={{ gap: 14 }}>
      <div className="filter-bar">
        <span style={{ fontSize: 13, fontWeight: 600 }}>Triggers</span>
        <div style={{ marginLeft: "auto", display: "flex", gap: 6 }}>
          <Btn size="sm" kind="ghost" icon="refresh" onClick={list.refetch}>Refresh</Btn>
          <Btn size="sm" kind="primary" icon="plus" onClick={() => setCreateOpen(true)}>Create trigger</Btn>
        </div>
      </div>

      {list.loading && items.length === 0 && (
        <div className="muted text-sm" style={{ padding: 40, textAlign: "center" }}>Loading…</div>
      )}
      {list.error && items.length === 0 && (
        <Banner
          kind="error"
          title={list.error.title || "Couldn't load triggers"}
          detail={window.primerApi.readRefusal(list.error).message}
          actions={<Btn size="sm" icon="refresh" onClick={list.refetch}>Retry</Btn>}
        />
      )}
      {!list.loading && !list.error && items.length === 0 && (
        <div className="empty" style={{ padding: "40px 20px" }}>
          <div className="ico-wrap"><Icon name="clock" size={22} /></div>
          <div className="head">No triggers configured</div>
          <div className="sub">
            Triggers fire on a delay, cron schedule, or inbound webhook POST
            and dispatch to subscriptions (steer an existing session, start a
            fresh agent session or a fresh graph session).
          </div>
          <div className="actions">
            <Btn kind="primary" icon="plus" onClick={() => setCreateOpen(true)}>Create trigger</Btn>
          </div>
        </div>
      )}

      {items.length > 0 && (
        <div
          data-testid="triggers-grid"
          className="tbl-wrap"
        >
          <table className="tbl" data-testid="triggers-table">
            <thead>
              <tr>
                <th style={{ textAlign: "left" }}>Name</th>
                <th style={{ textAlign: "left" }}>Kind</th>
                <th style={{ textAlign: "left" }}>Schedule</th>
                <th style={{ textAlign: "left" }}>Status</th>
                <th style={{ textAlign: "left" }}>Next fire</th>
                <th style={{ textAlign: "left" }}>Created</th>
                <th style={{ textAlign: "right" }}>Actions</th>
              </tr>
            </thead>
            <tbody>
              {items.map((t) => (
                <TR_TriggerRow
                  key={t.id}
                  trigger={t}
                  me={meId}
                  names={ownerNames}
                  onOpen={() => navigate("/triggers/" + t.id)}
                  onChanged={list.refetch}
                />
              ))}
            </tbody>
          </table>
        </div>
      )}

      <Pager pager={list} label="triggers" />

      {createOpen && (
        <TR_CreateTriggerDialog
          onClose={() => setCreateOpen(false)}
          onCreated={onCreated}
        />
      )}
    </div>
  );
}

// Short human label for a trigger's schedule/detail, keyed on kind:
//   delayed   -> the fire_at instant
//   scheduled -> "cron · timezone"
//   webhook   -> "webhook" (the URL lives on the detail page)
function TR_scheduleLabel(trigger) {
  const cfg = trigger?.config || {};
  // Reuse the shared empty placeholder (TR_relTime(null)) so the glyph
  // matches the rest of the page without re-typing the placeholder here.
  const dash = TR_relTime(null);
  if (cfg.kind === "delayed") return cfg.fire_at || dash;
  if (cfg.kind === "scheduled") {
    return cfg.cron ? `${cfg.cron}${cfg.timezone ? " · " + cfg.timezone : ""}` : dash;
  }
  if (cfg.kind === "webhook") return "webhook";
  if (cfg.kind === "channel") {
    // The binding is channel-owned; name it here so the generic surface is self-describing (G11-04).
    const label = "channel: " + (cfg.provider_id || "unknown provider");
    return cfg.channel_id ? label + " / " + cfg.channel_id : label;
  }
  return dash;
}

// ============================================================================
// TR_TriggerRow - one row of the triggers list table.
//
// Replaces the former card. Mirrors the AT_TokenRow pattern: click the row
// to open the detail page, with inline Fire-now / Delete actions that stop
// propagation. Edit and the webhook URL reveal live on the detail page,
// reached via the row click - parity with how api_tokens routes edit-like
// affordances through the detail surface.
// ============================================================================

// A write that refetches the row away (a confirmed delete, an Already-deleted delete, a fire_now the
// server answers trigger_not_found) leaves focus where the refetch cannot reach: the confirm Modal
// restores focus to this row's Delete button, and the gone trigger's Fire now keeps focus on its
// button; the refetch then unmounts the row and focus would end on <body>. Move it, before the
// refetch, to the adjacent row's Delete (next, or previous when this is the last row) or, with no
// row left, to the overlay's h1 (the surface's one heading, focusable for this reason) (ticket
// 01a12144). tr is captured by the caller before the await, so it is still the row's element even
// if a concurrent refetch unmounts it while the write is in flight.
function TR_focusAfterRowGone(tr) {
  var nextRow = (tr && (tr.nextElementSibling || tr.previousElementSibling)) || null;
  // The h1 fallback is the FIRST [data-testid="nv-overlay-title"] in document order. That is the
  // surface's own heading while the shell renders exactly one overlay panel at a time (the e2e
  // suite addresses surfaces by the single h1.page-title). If a future shell change ever stacks
  // two overlay panels, this would focus the back panel's h1, not the one that held the gone row,
  // and the query would need scoping to that panel (the gone row's panel cannot be recovered from
  // tr once the refetch unmounts it) (#739 r1 nit 2).
  var focusTarget = (nextRow && nextRow.querySelector("[data-testid^='trigger-row-delete-']"))
    || document.querySelector('[data-testid="nv-overlay-title"]');
  if (focusTarget) focusTarget.focus();
}

function TR_TriggerRow({ trigger, me, names, onOpen, onChanged }) {
  const { apiFetch } = window.primerApi;
  const kind = trigger?.config?.kind || "";
  const enabled = !!trigger.enabled;
  const [busy, setBusy] = React.useState(false);

  // The row mirrors no access rule (ACL-P3-T7): it always offers Fire now / Edit / Delete and says a refusal on
  // the spot (the row's toasts below - the server is the decider). The level rule of the buttons lives on the
  // detail page (TR_writeGates).

  const stop = (e) => { e.stopPropagation(); };

  // A refusal is said on the spot, in the words the detail page shows for the same refusal (the one reader): nothing is stored anywhere the detail page could read it from, and a
  // refused fire or delete used to look like nothing had happened (ticket 01a11db6-44fd). A trigger that is already gone (trigger_not_found) is the one refusal worded for THIS row,
  // not for the detail page ("go back to the triggers list"): the list is refreshed, so the stale row goes.
  const toast = (t) => window.primerApi.toastPush(t);
  const label = trigger.name || trigger.slug || trigger.id;
  const isGone = (err) => window.primerApi.readRefusal(err).code === "trigger_not_found";

  const fireNow = async (e) => {
    e.stopPropagation();
    // The row's element, captured before the await (ticket 01a12144).
    const tr = document.querySelector('[data-testid="trigger-row-' + trigger.id + '"]');
    setBusy(true);
    let res = null;
    let refusal = null;
    try {
      res = await apiFetch("POST", "/triggers/" + encodeURIComponent(trigger.id) + "/fire_now", {});
    } catch (err) {
      refusal = err;
    } finally { setBusy(false); }
    if (refusal) {
      const gone = isGone(refusal);
      toast({
        kind: "error", title: "Fire failed", requestId: refusal && refusal.requestId,
        detail: gone ? label + " no longer exists; the list has been refreshed." : TR_refusalText(refusal, "Fire failed"),
      });
      if (gone) {
        TR_focusAfterRowGone(tr);
        if (onChanged) onChanged();
      }
      return;
    }
    const outcome = TR_fireOutcome(res, label);
    toast(outcome);
    if (!(res && res.skipped) && onChanged) onChanged();
  };

  const remove = async (e) => {
    e.stopPropagation();
    // The row's element, captured before the await (ticket 01a12144).
    const tr = document.querySelector('[data-testid="trigger-row-' + trigger.id + '"]');
    if (!(await confirmDialog({
      title: "Delete trigger?",
      message: `Delete trigger ${trigger.name || trigger.slug}? This cascades to its subscriptions and cannot be undone.`,
      confirmLabel: "Delete",
      danger: true,
    }))) return;
    setBusy(true);
    let deleted = false;
    let refusal = null;
    try {
      await apiFetch("DELETE", "/triggers/" + encodeURIComponent(trigger.id));
      deleted = true;
    } catch (err) {
      refusal = err;
    } finally { setBusy(false); }
    if (refusal) {
      if (isGone(refusal)) {
        toast({ kind: "info", title: "Already deleted", detail: label + " was already deleted; the list has been refreshed.", requestId: refusal && refusal.requestId });
        TR_focusAfterRowGone(tr);
        if (onChanged) onChanged();
      } else {
        toast({ kind: "error", title: "Delete failed", detail: TR_refusalText(refusal, "The trigger could not be deleted."), requestId: refusal && refusal.requestId });
      }
      return;
    }
    if (deleted) {
      // The confirm Modal's close restored focus to this row's Delete button, which the refetch
      // below unmounts; focus would end on <body>. Move it before the refetch (ticket 01a12144).
      TR_focusAfterRowGone(tr);
      if (onChanged) onChanged();
    }
  };

  return (
    <tr
      data-testid={`trigger-row-${trigger.id}`}
      onClick={onOpen}
      style={{ cursor: "pointer" }}
    >
      <td>
        <div style={{ fontWeight: 600 }}>{trigger.name || trigger.slug}</div>
        <div className="mono muted text-sm" style={{ fontSize: 11 }}>{trigger.slug}</div>
        <SHR_AccessMarkers access={trigger.access} me={me} names={names} />
        {trigger.last_fire_error && (
          <span
            className="pill pill-failed"
            title={typeof trigger.last_fire_error === "string"
              ? trigger.last_fire_error
              : JSON.stringify(trigger.last_fire_error)}
            style={{ fontSize: 11, marginTop: 4, display: "inline-block" }}
          >
            last fire error
          </span>
        )}
      </td>
      <td>
        <span className="pill pill-paused" title={`Trigger kind: ${kind}`} style={{ fontSize: 11}}>
          {kind}
        </span>
      </td>
      <td>
        <span className="mono" style={{ fontSize: 11, wordBreak: "break-word" }}>
          {TR_scheduleLabel(trigger)}
        </span>
      </td>
      <td>
        <span
          className={`pill ${enabled ? "pill-claimed" : "pill-ended"}`}
          title={enabled ? "Trigger is enabled" : "Trigger is disabled"}
          style={{ fontSize: 11}}
        >
          {enabled ? "enabled" : "disabled"}
        </span>
      </td>
      <td title={trigger.next_fire_at || ""}>
        <span className="mono">{TR_relTime(trigger.next_fire_at)}</span>
      </td>
      <td title={trigger.created_at || ""}>
        <span className="mono">{TR_relTime(trigger.created_at)}</span>
      </td>
      <td style={{ textAlign: "right", whiteSpace: "nowrap" }} onClick={stop}>
        <Btn
          size="sm"
          kind="ghost"
          icon="zap"
          disabled={busy}
          onClick={fireNow}
          title="Fire this trigger immediately, bypassing the schedule"
          data-testid={`trigger-row-fire-${trigger.id}`}
        >
          Fire now
        </Btn>
        <Btn
          size="sm"
          kind="ghost"
          icon="edit"
          disabled={busy}
          onClick={(e) => { e.stopPropagation(); onOpen(); }}
          title="Open the trigger to edit it"
          data-testid={`trigger-row-edit-${trigger.id}`}
        >
          Edit
        </Btn>
        <Btn
          size="sm"
          kind="danger"
          icon="trash"
          disabled={busy}
          onClick={remove}
          title="Delete this trigger"
          data-testid={`trigger-row-delete-${trigger.id}`}
        >
          Delete
        </Btn>
      </td>
    </tr>
  );
}

// ============================================================================
// TR_CreateTriggerDialog — three-step wizard for POST /v1/triggers
//
// Step 1: kind picker (delayed | scheduled)
// Step 2: per-kind config
//   delayed   -> datetime-local input for fire_at (default now + 1 hour)
//   scheduled -> cron expression + IANA timezone dropdown + catchup
// Step 3: slug (validated client-side), name, description
// Submits POST /v1/triggers with {slug, name, description, config, enabled: true}
// then navigates to /triggers/{id} via window.primerApi.useRouter().navigate.
// ============================================================================

// Kind registry — single source of truth for the Step 1 dropdown.
// To add a new trigger kind: append an entry here and add a render
// branch in Step 2 (the existing `delayed`/`scheduled` blocks
// below are the template).
const TR_KIND_OPTIONS = [
  {
    value: "delayed",
    label: "Delayed",
    help: "One-off. Fires once at a chosen UTC instant.",
  },
  {
    value: "scheduled",
    label: "Scheduled",
    help: "Recurring cron expression evaluated in a chosen timezone",
  },
  {
    value: "webhook",
    label: "Webhook",
    help: "Event-driven. Fires when an HTTP POST arrives at the generated URL.",
  },
];

function TR_CreateTriggerDialog({ onClose, onCreated }) {
  const { apiFetch } = window.primerApi;

  const [step, setStep] = React.useState(1);

  // Step 1
  const [kind, setKind] = React.useState("delayed");

  // Step 2 — delayed
  const [fireAtLocal, setFireAtLocal] = React.useState(TR_defaultFireAtLocal());

  // Step 2 — scheduled
  const [cron, setCron] = React.useState("0 * * * *");
  const [timezone, setTimezone] = React.useState(TR_browserTimezone());
  const [catchup, setCatchup] = React.useState("one");

  // Step 2 — webhook (G11-05): interactive mode + wait bound, both at the model defaults until changed.
  const [whInteractive, setWhInteractive] = React.useState(false);
  const [whWait, setWhWait] = React.useState("60");
  const timezones = React.useMemo(() => TR_supportedTimezones(), []);

  // Step 3
  const [slug, setSlug] = React.useState("");
  const [name, setName] = React.useState("");
  const [description, setDescription] = React.useState("");
  const [slugError, setSlugError] = React.useState("");
  // A refused schedule, shown under its field on step 2: {field: "cron" | "timezone", message} | null (admin review ADM-21).
  const [scheduleError, setScheduleError] = React.useState(null);

  // Submit state
  const [submitError, setSubmitError] = React.useState(null); // {message} | null
  const [busy, setBusy] = React.useState(false);

  const mountedRef = React.useRef(true);
  React.useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);

  const onNameChange = (v) => {
    setName(v);
    if (!slug || slug === TR_autoSlug(name)) {
      setSlug(TR_autoSlug(v));
    }
  };

  const step1Valid = kind === "delayed" || kind === "scheduled" || kind === "webhook";
  const step2Valid = (
    kind === "delayed"
      ? !!fireAtLocal
      : kind === "scheduled"
        ? (!!cron && !!timezone && !!catchup)
        : kind === "webhook"
          ? true  // No config required - server mints the token
          : false
  );
  const step3Valid = !TR_validateSlug(slug) && !!name;

  // Build the trigger config payload for POST /v1/triggers.
  const buildConfig = () => {
    if (kind === "delayed") {
      // datetime-local has no timezone — interpret as the browser's
      // local time and emit a UTC ISO8601 instant so the server stores
      // a tz-aware timestamp.
      const dt = new Date(fireAtLocal);
      const fireAtIso = isNaN(dt.getTime()) ? fireAtLocal : dt.toISOString();
      return { kind: "delayed", fire_at: fireAtIso };
    }
    if (kind === "webhook") {
      // Token is server-minted - omit from payload (or send empty string).
      // hmac_secret can be set after creation via PUT.
      // interactive / wait ride the POST only when off their model defaults (the server fills the rest in).
      const config = { kind: "webhook" };
      if (whInteractive) config.interactive = true;
      const wait = Number(whWait);
      if (wait >= 1 && wait <= 600 && wait !== 60) config.wait_timeout_seconds = wait;
      return config;
    }
    return {
      kind: "scheduled",
      cron,
      timezone,
      catchup,
    };
  };

  const submit = async () => {
    const slugErr = TR_validateSlug(slug);
    if (slugErr) { setSlugError(slugErr); return; }
    setSlugError("");
    setSubmitError(null);
    setBusy(true);
    try {
      const body = {
        slug,
        name: name || slug,
        description: description,
        config: buildConfig(),
        enabled: true,
      };
      // POST /v1/triggers — see primer/api/routers/triggers.py:create_trigger_endpoint
      const created = await apiFetch("POST", "/triggers", body);
      if (!mountedRef.current) return;
      onCreated(created);
    } catch (err) {
      if (!mountedRef.current) return;
      // A refused schedule goes back to the step where it can be fixed, with what was typed on step 3 kept (admin review ADM-21).
      const fault = TR_scheduleFault(err);
      if (fault) {
        setScheduleError(fault);
        setStep(2);
        return;
      }
      // A refusal the server explains: its message worked into what to do about it; the code is never shown (TR_refusalText).
      setSubmitError({ message: TR_refusalText(err, "Request failed") });
    } finally {
      if (mountedRef.current) setBusy(false);
    }
  };

  const goNext = () => {
    if (step === 2 && kind === "scheduled") {
      const shape = TR_cronShapeError(cron);
      if (shape) { setScheduleError({ field: "cron", message: shape }); return; }
    }
    setScheduleError(null);
    setStep(step + 1);
  };

  const stepTitle = step === 1
    ? "Create trigger, Step 1: Kind"
    : step === 2
      ? `Create trigger - Step 2: ${kind === "delayed" ? "Delay" : kind === "scheduled" ? "Schedule" : "Webhook"}`
      : "Create trigger, Step 3: Details";

  return (
    <Modal
      title={stepTitle}
      onClose={onClose}
      footer={
        <>
          <Btn kind="ghost" onClick={onClose} disabled={busy}>Cancel</Btn>
          {step > 1 && (
            <Btn kind="ghost" icon="chevron-left" onClick={() => setStep(step - 1)} disabled={busy}>Back</Btn>
          )}
          {step < 3 && (
            <Btn
              kind="primary"
              icon="chevron-right"
              onClick={goNext}
              disabled={step === 1 ? !step1Valid : !step2Valid}
            >
              Next
            </Btn>
          )}
          {step === 3 && (
            <Btn
              kind="primary"
              icon="check"
              onClick={submit}
              disabled={busy || !step3Valid}
            >
              {busy ? "Creating…" : "Create"}
            </Btn>
          )}
        </>
      }
    >
      {step === 1 && (
        <div data-testid="tr-step-kind">
          <div className="field-help" style={{ marginBottom: 10 }}>
            Pick the trigger kind. The list below grows as new kinds
            land; their config form lands on Step 2 once selected.
          </div>
          <div className="field">
            <label className="field-label" htmlFor="tr-kind-select">Kind</label>
            <select
              id="tr-kind-select"
              className="select"
              value={kind}
              onChange={(e) => setKind(e.target.value)}
              style={{ width: "100%" }}
            >
              {TR_KIND_OPTIONS.map((k) => (
                <option key={k.value} value={k.value}>{k.label}</option>
              ))}
            </select>
            <div className="field-help muted text-sm" style={{ marginTop: 6 }}>
              {TR_KIND_OPTIONS.find((k) => k.value === kind)?.help || ""}
            </div>
          </div>
        </div>
      )}

      {step === 2 && kind === "delayed" && (
        <div data-testid="tr-step-delayed">
          <div className="field">
            <label className="field-label" htmlFor="tr-fire-at">
              Fire at <span className="hint">browser local time · converted to UTC on submit</span>
            </label>
            <input
              id="tr-fire-at"
              className="input mono"
              type="datetime-local"
              value={fireAtLocal}
              onChange={(e) => setFireAtLocal(e.target.value)}
              style={{ width: "100%" }}
            />
            <div className="field-help muted text-sm" style={{ marginTop: 4 }}>
              Defaults to one hour from now.
            </div>
          </div>
        </div>
      )}

      {step === 2 && kind === "scheduled" && (
        <div data-testid="tr-step-scheduled">
          <div className="field">
            <label className="field-label" htmlFor="tr-cron">
              Cron expression <span className="hint">standard 5-field cron (m h dom mon dow)</span>
            </label>
            <input
              id="tr-cron"
              className="input mono"
              value={cron}
              onChange={(e) => { setCron(e.target.value); setScheduleError(null); }}
              placeholder="0 * * * *"
              style={{ width: "100%" }}
            />
            {scheduleError && scheduleError.field === "cron" && (
              <div className="field-help" style={{ color: "var(--red)" }} data-testid="tr-cron-error">{scheduleError.message}</div>
            )}
          </div>
          <div className="field">
            <label className="field-label" htmlFor="tr-timezone">
              Timezone <span className="hint">IANA tz name</span>
            </label>
            <select
              id="tr-timezone"
              className="input mono"
              value={timezone}
              onChange={(e) => { setTimezone(e.target.value); setScheduleError(null); }}
              style={{ width: "100%" }}
            >
              {timezones.map((tz) => (
                <option key={tz} value={tz}>{tz}</option>
              ))}
            </select>
            {scheduleError && scheduleError.field === "timezone" && (
              <div className="field-help" style={{ color: "var(--red)" }} data-testid="tr-timezone-error">{scheduleError.message}</div>
            )}
          </div>
          <div className="field">
            <label className="field-label" htmlFor="tr-catchup">
              Catchup policy <span className="hint">behaviour after downtime</span>
            </label>
            <select
              id="tr-catchup"
              className="input"
              value={catchup}
              onChange={(e) => setCatchup(e.target.value)}
              style={{ width: "100%" }}
            >
              {TR_CATCHUP_OPTIONS.map((opt) => (
                <option key={opt.value} value={opt.value}>{opt.label}</option>
              ))}
            </select>
          </div>
        </div>
      )}

      {step === 2 && kind === "webhook" && (
        <div data-testid="tr-step-webhook">
          <div className="field-help muted text-sm" style={{ marginBottom: 12 }}>
            The server will generate a unique, unguessable URL for this webhook.
            You can optionally add an HMAC secret for signature verification after
            the trigger is created. With a secret set, senders must send an
            <span className="mono"> X-Primer-Timestamp </span> header and sign
            <span className="mono"> {"<timestamp>\\n<body>"} </span>
            (HMAC-SHA256) as <span className="mono">X-Primer-Signature</span>; a 300 s
            window rejects replayed requests.
          </div>
          <div className="field">
            <div
              className="panel"
              style={{ background: "var(--bg-1)", padding: "10px 14px", borderRadius: 4 }}
            >
              <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                <Icon name="info" size={13} />
                <span className="muted text-sm">
                  A secure token will be minted on create. The webhook URL will
                  be shown on the trigger detail page.
                </span>
              </div>
            </div>
          </div>
          <div className="field">
            <label style={{ display: "flex", alignItems: "center", gap: 8, cursor: "pointer" }}>
              <input
                type="checkbox"
                id="tr-wh-interactive"
                checked={whInteractive}
                onChange={(e) => setWhInteractive(e.target.checked)}
              />
              <span>Interactive</span>
            </label>
            <div className="field-help muted text-sm" style={{ marginTop: 4 }}>
              Hold the POST until the fired run finishes and return its final text; off keeps the
              immediate 202.
            </div>
          </div>
          <div className="field">
            <label className="field-label" htmlFor="tr-wh-wait">
              Wait bound <span className="hint">seconds, 1 to 600, only while interactive</span>
            </label>
            <input
              id="tr-wh-wait"
              className="input mono"
              type="number"
              min={1}
              max={600}
              value={whWait}
              onChange={(e) => setWhWait(e.target.value)}
              style={{ width: "100%" }}
            />
          </div>
        </div>
      )}

      {step === 3 && (
        <div data-testid="tr-step-meta">
          <div className="field">
            <label className="field-label" htmlFor="tr-name">Name</label>
            <input
              id="tr-name"
              className="input"
              value={name}
              onChange={(e) => onNameChange(e.target.value)}
              placeholder="My trigger"
              style={{ width: "100%" }}
            />
          </div>
          <div className="field">
            <label className="field-label" htmlFor="tr-slug">
              Slug <span className="hint" style={{ textTransform: "none" }}>lowercase letters, digits and hyphens, starting with a letter, 2 to 64 characters</span>
            </label>
            <input
              id="tr-slug"
              className="input mono"
              value={slug}
              onChange={(e) => { setSlug(e.target.value); setSlugError(TR_validateSlug(e.target.value)); }}
              placeholder="my-trigger"
              style={{ width: "100%" }}
            />
            {slugError && <div className="field-help" style={{ color: "var(--red)" }}>{slugError}</div>}
          </div>
          <div className="field">
            <label className="field-label" htmlFor="tr-description">Description <span className="hint">optional</span></label>
            <textarea
              id="tr-description"
              className="input"
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              rows={3}
              style={{ width: "100%", resize: "vertical" }}
            />
          </div>
          {submitError && (
            <Banner
              kind="error"
              title="Create failed"
              detail={submitError.message || ""}
            />
          )}
        </div>
      )}
    </Modal>
  );
}

// ============================================================================
// TR_TriggerEditDialog — name / description / enabled, plus the same-kind config.
//
// Per Spec §13.4: the detail page exposes an Edit affordance for the
// trigger. Only the kind discriminator is immutable (the server answers 409
// trigger_kind_immutable): a same-kind config updates IN PLACE - the service's
// update_trigger and the agent update tool both say exactly that, and
// delete-then-recreate would cascade away the trigger's subscriptions and
// re-mint its owner. The dialog therefore renders a kind-specific config
// section (G11-02). Channel bindings (provider_id / channel_id) are
// channel-owned and stay read-only here (manage them on the Channels page).
// ============================================================================

function TR_TriggerEditDialog({ trigger, onClose, onSaved }) {
  const { apiFetch } = window.primerApi;
  const cfg = trigger.config || {};
  const [name, setName] = React.useState(trigger.name || "");
  const [description, setDescription] = React.useState(trigger.description || "");
  const [enabled, setEnabled] = React.useState(!!trigger.enabled);
  // Same-kind config, seeded from the row. The service replaces the config whole on a PUT, so each
  // branch below rebuilds the full config from these fields; the webhook token and HMAC round-trip
  // as read (an empty token or the stored echo keeps the stored token, the mask keeps the stored secret).
  const [cron, setCron] = React.useState(cfg.cron || "");
  const [timezone, setTimezone] = React.useState(cfg.timezone || "UTC");
  const [catchup, setCatchup] = React.useState(cfg.catchup || "one");
  const [fireAtLocal, setFireAtLocal] = React.useState(String(cfg.fire_at || "").slice(0, 16));
  const [whInteractive, setWhInteractive] = React.useState(!!cfg.interactive);
  const [whWait, setWhWait] = React.useState(String(cfg.wait_timeout_seconds ?? 60));
  // Lane J carry: naming the flag is the operator's switch (an update that omits it keeps the
  // stored one; a new trigger that omits it defaults off), so the dialog seeds it from the row
  // and sends it explicitly - the toggle, not an omitted field, decides.
  const [whLegacyHmac, setWhLegacyHmac] = React.useState(cfg.legacy_body_hmac !== false);
  const [busy, setBusy] = React.useState(false);
  const [error, setError] = React.useState(null);
  const timezones = React.useMemo(() => TR_supportedTimezones(), []);

  const mountedRef = React.useRef(true);
  React.useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);

  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      // Only the kind discriminator is immutable: a same-kind config goes on the PUT in place. Channel
      // bindings are channel-owned (managed from the Channels page), so a channel row sends no config.
      let config = null;
      if (cfg.kind === "scheduled") {
        config = { kind: "scheduled", cron, timezone, catchup };
      } else if (cfg.kind === "delayed" && fireAtLocal) {
        const dt = new Date(fireAtLocal + ":00Z");
        config = { kind: "delayed", fire_at: isNaN(dt.getTime()) ? cfg.fire_at : dt.toISOString() };
      } else if (cfg.kind === "webhook") {
        config = {
          kind: "webhook",
          token: cfg.token || "",
          hmac_secret: cfg.hmac_secret ?? null,
          interactive: whInteractive,
          wait_timeout_seconds: Number(whWait) || 60,
          // Named explicitly: that is the operator's switch (an omitted flag
          // keeps the stored value; a created trigger that omits it is off).
          legacy_body_hmac: whLegacyHmac,
        };
      }
      const updated = await apiFetch(
        "PUT",
        "/triggers/" + encodeURIComponent(trigger.id),
        { name: name || trigger.slug, description: description, enabled, config },
      );
      if (!mountedRef.current) return;
      onSaved(updated);
    } catch (err) {
      if (!mountedRef.current) return;
      // A refusal the server explains: its message worked into what to do about it; the code is never shown (TR_refusalText).
      setError({ message: TR_refusalText(err, "Request failed") });
    } finally {
      if (mountedRef.current) setBusy(false);
    }
  };

  return (
    <Modal
      title={`Edit trigger · ${trigger.slug}`}
      onClose={onClose}
      footer={
        <>
          <Btn kind="ghost" onClick={onClose} disabled={busy}>Cancel</Btn>
          <Btn kind="primary" icon="check" onClick={submit} disabled={busy}>
            {busy ? "Saving…" : "Save changes"}
          </Btn>
        </>
      }
    >
      <div data-testid="tr-edit-form">
        <div className="field">
          <label className="field-label" htmlFor="tr-edit-name">Name</label>
          <input
            id="tr-edit-name"
            className="input"
            value={name}
            onChange={(e) => setName(e.target.value)}
            style={{ width: "100%" }}
          />
        </div>
        <div className="field">
          <label className="field-label" htmlFor="tr-edit-description">
            Description <span className="hint">optional</span>
          </label>
          <textarea
            id="tr-edit-description"
            className="input"
            value={description}
            onChange={(e) => setDescription(e.target.value)}
            rows={3}
            style={{ width: "100%", resize: "vertical" }}
          />
        </div>
        <div className="field">
          <label style={{ display: "flex", alignItems: "center", gap: 8, cursor: "pointer" }}>
            <input
              type="checkbox"
              checked={enabled}
              onChange={(e) => setEnabled(e.target.checked)}
            />
            <span>Enabled</span>
          </label>
          <div className="field-help muted text-sm" style={{ marginTop: 4 }}>
            Disabled triggers never fire. The claim engine will not schedule them.
          </div>
        </div>
        {cfg.kind === "scheduled" && (
          <div data-testid="tr-edit-scheduled">
            <div className="field">
              <label className="field-label" htmlFor="tr-edit-cron">
                Cron expression <span className="hint">standard 5-field cron</span>
              </label>
              <input
                id="tr-edit-cron"
                className="input mono"
                value={cron}
                onChange={(e) => setCron(e.target.value)}
                style={{ width: "100%" }}
              />
            </div>
            <div className="field">
              <label className="field-label" htmlFor="tr-edit-timezone">
                Timezone <span className="hint">IANA tz name</span>
              </label>
              <select
                id="tr-edit-timezone"
                className="input mono"
                value={timezone}
                onChange={(e) => setTimezone(e.target.value)}
                style={{ width: "100%" }}
              >
                {timezones.map((tz) => (
                  <option key={tz} value={tz}>{tz}</option>
                ))}
              </select>
            </div>
            <div className="field">
              <label className="field-label" htmlFor="tr-edit-catchup">
                Catchup policy <span className="hint">behaviour after downtime</span>
              </label>
              <select
                id="tr-edit-catchup"
                className="input"
                value={catchup}
                onChange={(e) => setCatchup(e.target.value)}
                style={{ width: "100%" }}
              >
                {TR_CATCHUP_OPTIONS.map((opt) => (
                  <option key={opt.value} value={opt.value}>{opt.label}</option>
                ))}
              </select>
            </div>
          </div>
        )}
        {cfg.kind === "delayed" && (
          <div className="field" data-testid="tr-edit-delayed">
            <label className="field-label" htmlFor="tr-edit-fire-at">
              Fire at <span className="hint">UTC; leave empty to keep the stored instant</span>
            </label>
            <input
              id="tr-edit-fire-at"
              className="input mono"
              type="datetime-local"
              value={fireAtLocal}
              onChange={(e) => setFireAtLocal(e.target.value)}
              style={{ width: "100%" }}
            />
          </div>
        )}
        {cfg.kind === "webhook" && (
          <div data-testid="tr-edit-webhook">
            <div className="field">
              <label style={{ display: "flex", alignItems: "center", gap: 8, cursor: "pointer" }}>
                <input
                  type="checkbox"
                  id="tr-edit-wh-interactive"
                  checked={whInteractive}
                  onChange={(e) => setWhInteractive(e.target.checked)}
                />
                <span>Interactive</span>
              </label>
              <div className="field-help muted text-sm" style={{ marginTop: 4 }}>
                Hold the POST until the fired run finishes and return its final text; off keeps the immediate 202.
              </div>
            </div>
            <div className="field">
              <label className="field-label" htmlFor="tr-edit-wh-wait">
                Wait bound <span className="hint">seconds, 1 to 600, only while interactive</span>
              </label>
              <input
                id="tr-edit-wh-wait"
                className="input mono"
                type="number"
                min={1}
                max={600}
                value={whWait}
                onChange={(e) => setWhWait(e.target.value)}
                style={{ width: "100%" }}
              />
            </div>
            <div className="field">
              <label style={{ display: "flex", alignItems: "center", gap: 8, cursor: "pointer" }}>
                <input
                  type="checkbox"
                  id="tr-edit-legacy-hmac"
                  data-testid="tr-edit-legacy-hmac"
                  checked={whLegacyHmac}
                  onChange={(e) => setWhLegacyHmac(e.target.checked)}
                />
                <span>Also accept body-only signatures</span>
              </label>
              <div className="field-help muted text-sm" style={{ marginTop: 4 }}>
                Legacy senders sign the raw body alone, with no X-Primer-Timestamp, so their
                requests can be replayed. Off accepts only the timestamped signature. Only
                meaningful while an HMAC secret is set.
              </div>
            </div>
          </div>
        )}
        {cfg.kind === "channel" && (
          <div className="field" data-testid="tr-edit-channel">
            <div className="field-help muted text-sm">
              Bound to <span className="mono">{cfg.provider_id || "unknown provider"}</span>
              {cfg.channel_id ? <> / <span className="mono">{cfg.channel_id}</span></> : null}. The
              binding is channel-owned and managed from the Channels page; only name, description and
              enabled change here.
            </div>
          </div>
        )}
        <div className="field-help muted text-sm">
          The kind cannot change. The fields above update this trigger's config in place - one PUT, no
          delete + recreate round-trip that would cascade away its subscriptions.
        </div>
        {error && (
          <Banner
            kind="error"
            title="Save failed"
            detail={error.message || ""}
          />
        )}
      </div>
    </Modal>
  );
}

// ============================================================================
// TR_FireErrorChip — small red chip rendering a {code, message} or plain string.
// ============================================================================

function TR_FireErrorChip({ error, testId }) {
  if (!error) return null;
  let code = null;
  let msg = null;
  // The backend stores last_fire_error as a JSON-ENCODED string
  // ({code, message, ...}) on both Trigger and Subscription rows, so a
  // string that decodes to an object is the structured shape, not prose.
  // Without this the chip printed the raw JSON text as its message.
  if (typeof error === "string") {
    try {
      const parsed = JSON.parse(error);
      if (parsed && typeof parsed === "object") error = parsed;
    } catch (_e) { /* plain-string message: render as-is */ }
  }
  if (typeof error === "string") {
    msg = error;
  } else if (error && typeof error === "object") {
    code = error.code || error.error_code || null;
    msg = error.message || error.error_message || error.detail || null;
    if (!msg) {
      try { msg = JSON.stringify(error); } catch (_e) { msg = String(error); }
    }
  }
  const title = code ? `${code}: ${msg || ""}` : (msg || "");
  return (
    <span
      data-testid={testId}
      className="pill pill-failed"
      title={title}
      style={{ fontSize: 11}}
    >
      {code || "error"}
      {msg ? <span style={{ marginLeft: 6, fontWeight: 400, opacity: 0.85 }}>{msg}</span> : null}
    </span>
  );
}

// ============================================================================
// TR_SubTargetLabel — human-readable target for a subscription row.
//
// Per Spec §13.4: chat id / agent name / graph name / "(dynamic) session-{id}"
// for parked_session. We fetch by id when available (workspace + agent/graph
// or chat) so we can show a friendly name; falls back to the raw id.
// ============================================================================

function TR_SubTargetLabel({ sub }) {
  const cfg = sub?.config || {};
  const kind = cfg.kind;
  if (kind === "session_append") {
    return <span className="mono">{cfg.session_id || ""}</span>;
  }
  if (kind === "agent_fresh_session") {
    return (
      <span className="mono" title={`workspace ${cfg.workspace_id || ""}`}>
        {cfg.agent_id || ""}
      </span>
    );
  }
  if (kind === "graph_fresh_session") {
    return (
      <span className="mono" title={`workspace ${cfg.workspace_id || ""}`}>
        {cfg.graph_id || ""}
      </span>
    );
  }
  if (kind === "parked_session") {
    return (
      <span className="muted">
        <span style={{ marginRight: 4 }}>(dynamic)</span>
        <span className="mono">session-{cfg.session_id || "?"}</span>
      </span>
    );
  }
  return <span className="muted"></span>;
}

// ============================================================================
// TR_SubscriptionsPanel — table of subscriptions with inline toggles + actions.
//
// One row per subscription. The parked_session rows are read-only per
// Spec §13.6 — operators cannot toggle enabled / parallelism (the agent
// owns the lifecycle); only the delete button is offered, which the
// server treats as cancel-and-unpark.
// ============================================================================

function TR_SubscriptionsPanel({ trigger, subs, onChanged, onAdd, onEdit, ro }) {
  const { apiFetch } = window.primerApi;
  const [busyId, setBusyId] = React.useState(null);
  const [error, setError] = React.useState(null);

  const setEnabled = async (sub, enabled) => {
    setBusyId(sub.id);
    setError(null);
    try {
      await apiFetch(
        "PUT",
        "/triggers/" + encodeURIComponent(trigger.id)
          + "/subscriptions/" + encodeURIComponent(sub.id),
        { enabled },
      );
      onChanged();
    } catch (err) {
      setError(err);
    } finally {
      setBusyId(null);
    }
  };

  const setParallelism = async (sub, parallelism) => {
    setBusyId(sub.id);
    setError(null);
    try {
      await apiFetch(
        "PUT",
        "/triggers/" + encodeURIComponent(trigger.id)
          + "/subscriptions/" + encodeURIComponent(sub.id),
        { parallelism },
      );
      onChanged();
    } catch (err) {
      setError(err);
    } finally {
      setBusyId(null);
    }
  };

  const remove = async (sub) => {
    var _isParked = sub.config?.kind === "parked_session";
    if (!(await confirmDialog({
      title: _isParked ? "Cancel subscription?" : "Delete subscription?",
      message: _isParked
        ? "Cancel this dynamic subscription? The parked session will be unparked."
        : "Delete this subscription? This cannot be undone.",
      confirmLabel: _isParked ? "Cancel subscription" : "Delete",
      danger: true,
    }))) return;
    setBusyId(sub.id);
    setError(null);
    try {
      await apiFetch(
        "DELETE",
        "/triggers/" + encodeURIComponent(trigger.id)
          + "/subscriptions/" + encodeURIComponent(sub.id),
      );
      onChanged();
    } catch (err) {
      setError(err);
    } finally {
      setBusyId(null);
    }
  };

  return (
    <div className="panel">
      <div className="panel-h">
        <Icon name="link" size={13} />
        <span>Subscriptions</span>
        <span className="muted text-sm" style={{ marginLeft: 6 }}>({subs.length})</span>
        <div style={{ marginLeft: "auto" }}>
          <Btn
            size="sm"
            kind="primary"
            icon="plus"
            data-testid="add-subscription-btn"
            disabled={ro}
            title={ro ? TR_RO_NOTE : undefined}
            onClick={onAdd}
          >
            Add subscription
          </Btn>
        </div>
      </div>
      <div className="panel-body" style={{ padding: 0 }}>
        {error && (
          <div style={{ padding: "8px 14px" }}>
            <Banner
              kind="error"
              title="Subscription update failed"
              detail={TR_refusalText(error, "The subscription could not be updated.")}
            />
          </div>
        )}
        {subs.length === 0 ? (
          <div className="muted text-sm" style={{ padding: "20px 14px", textAlign: "center" }}>
            No subscriptions yet. Add one to dispatch when this trigger fires.
          </div>
        ) : (
          <table
            className="table"
            data-testid="subscriptions-table"
            style={{ width: "100%", fontSize: 12 }}
          >
            <thead>
              <tr>
                <th style={{ textAlign: "left", padding: "6px 12px" }}>Kind</th>
                <th style={{ textAlign: "left", padding: "6px 12px" }}>Target</th>
                <th style={{ textAlign: "left", padding: "6px 12px" }}>Parallelism</th>
                <th style={{ textAlign: "left", padding: "6px 12px" }}>Enabled</th>
                <th style={{ textAlign: "left", padding: "6px 12px" }}>Last fired</th>
                <th style={{ textAlign: "left", padding: "6px 12px" }}>Status</th>
                <th style={{ textAlign: "right", padding: "6px 12px" }}>Actions</th>
              </tr>
            </thead>
            <tbody>
              {subs.map((sub) => {
                const kind = sub?.config?.kind || "";
                const isDynamic = kind === "parked_session";
                const rowBusy = busyId === sub.id;
                return (
                  <tr
                    key={sub.id}
                    data-testid={`sub-row-${sub.id}`}
                    style={{ borderTop: "1px solid var(--border)" }}
                  >
                    <td style={{ padding: "8px 12px" }}>
                      <span
                        className="pill pill-paused"
                        title={isDynamic ? "Dynamic subscription created by the yielding tool" : `Subscription kind: ${kind}`}
                        style={{ fontSize: 11}}
                      >
                        {kind}
                      </span>
                    </td>
                    <td style={{ padding: "8px 12px" }}>
                      <TR_SubTargetLabel sub={sub} />
                      {sub.description && (
                        <div className="muted text-sm" style={{ fontSize: 11, marginTop: 2 }}>
                          {sub.description}
                        </div>
                      )}
                    </td>
                    <td style={{ padding: "8px 12px" }}>
                      {isDynamic ? (
                        <span className="muted text-sm">n/a</span>
                      ) : (
                        <select
                          className="input"
                          value={sub.parallelism || "skip"}
                          disabled={rowBusy || ro}
                          onChange={(e) => setParallelism(sub, e.target.value)}
                          style={{ fontSize: 11, padding: "2px 6px" }}
                        >
                          <option value="skip">skip</option>
                          <option value="queue">queue</option>
                        </select>
                      )}
                    </td>
                    <td style={{ padding: "8px 12px" }}>
                      {isDynamic ? (
                        <span className="muted text-sm">n/a</span>
                      ) : (
                        <label style={{ display: "inline-flex", alignItems: "center", gap: 4, cursor: "pointer" }}>
                          <input
                            type="checkbox"
                            checked={!!sub.enabled}
                            disabled={rowBusy || ro}
                            onChange={(e) => setEnabled(sub, e.target.checked)}
                          />
                        </label>
                      )}
                    </td>
                    <td style={{ padding: "8px 12px" }} title={sub.last_fired_at || ""}>
                      <span className="mono">{TR_relTime(sub.last_fired_at)}</span>
                    </td>
                    <td style={{ padding: "8px 12px" }}>
                      {sub.last_fire_error ? (
                        <TR_FireErrorChip
                          error={sub.last_fire_error}
                          testId={`sub-row-${sub.id}-error`}
                        />
                      ) : (
                        <span className="muted text-sm" style={{ fontSize: 11 }}></span>
                      )}
                    </td>
                    <td style={{ padding: "8px 12px", textAlign: "right", whiteSpace: "nowrap" }}>
                      {!isDynamic && (
                        <button
                          className="icon-btn"
                          style={{ width: 22, height: 22, marginRight: 4 }}
                          title={ro ? TR_RO_NOTE : "Edit subscription"}
                          onClick={() => onEdit(sub)}
                          disabled={rowBusy || ro}
                        >
                          <Icon name="edit" size={10} />
                        </button>
                      )}
                      <button
                        className="icon-btn"
                        style={{ width: 22, height: 22 }}
                        title={ro ? TR_RO_NOTE : (isDynamic ? "Cancel dynamic subscription" : "Delete subscription")}
                        onClick={() => remove(sub)}
                        disabled={rowBusy || ro}
                      >
                        <Icon name="trash" size={10} />
                      </button>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
      </div>
    </div>
  );
}

// ============================================================================
// TR_TriggerDetail — real Phase 10.1 implementation.
//
// Layout (Spec §13.4):
//   * Action bar with name + slug + kind + enabled status + Edit / Delete / Back
//   * Metadata panel (slug, name, description, config summary)
//   * Status panel (next_fire_at, last_fired_at, last_fire_error, Fire now)
//   * Subscriptions table (+ Add subscription)
//
// Polling: useResource with pollMs 2000 keeps next_fire_at / last_fired_at
// fresh while operators are watching things land.
// ============================================================================

function TR_TriggerDetail({ id }) {
  const { useResource, useRouter, apiFetch } = window.primerApi;
  const { navigate } = useRouter();

  const detail = useResource(
    "trigger-detail:" + id,
    (signal) => apiFetch("GET", "/triggers/" + encodeURIComponent(id), null, { signal }),
    { pollMs: 2000, deps: [id] },
  );

  const subs = useResource(
    "trigger-subs:" + id,
    (signal) => apiFetch(
      "GET",
      "/triggers/" + encodeURIComponent(id) + "/subscriptions",
      null,
      { signal },
    ),
    { pollMs: 2000, deps: [id] },
  );

  // The viewer's access level for this trigger (GET /triggers/{id}/access, ACL-P3-T7): read sees but cannot
  // write, full edits, fires and manages subscriptions, owner keeps every verb.
  const access = useResource(
    "trigger-access:" + id,
    (signal) => apiFetch("GET", "/triggers/" + encodeURIComponent(id) + "/access", null, { signal }),
    { pollMs: null, deps: [id] },
  );

  const [editOpen, setEditOpen] = React.useState(false);
  const [confirmDelete, setConfirmDelete] = React.useState(false);
  const [deleteBusy, setDeleteBusy] = React.useState(false);
  const [deleteError, setDeleteError] = React.useState(null);
  const [fireBusy, setFireBusy] = React.useState(false);
  const [fireError, setFireError] = React.useState(null);
  const [fireResult, setFireResult] = React.useState(null);
  const [subDialog, setSubDialog] = React.useState(null); // {mode:"create"|"edit", sub?}
  // Webhook-specific state
  const [rotateBusy, setRotateBusy] = React.useState(false);
  const [rotateError, setRotateError] = React.useState(null);
  const [hmacError, setHmacError] = React.useState(null);
  const [hmacDialogOpen, setHmacDialogOpen] = React.useState(false);

  // ACL-P3-T7: the Share dialog (the action bar's Share button or the
  // palette's entity.share verb dispatches to it while this surface is open).
  const [shareOpen, setShareOpen] = window.SHR_useShareOpen();

  // ACL-P6-T3: the marker row (the trigger's own access) and "Runs as" (the
  // trigger's owner field: the user its fires run as) both go through one
  // batched lookup.
  const con = (typeof NV_useConsole === "function") ? NV_useConsole() : null;
  const meId = (con && con.viewer && (con.viewer.user_id || con.viewer.id)) || null;
  const ownerIds = React.useMemo(() => {
    const out = [];
    const t = detail.data;
    ((t && t.access && t.access.owners) || []).forEach((o) => { if (out.indexOf(o) < 0) out.push(o); });
    if (t && t.owner && t.owner.user_id && out.indexOf(t.owner.user_id) < 0) out.push(t.owner.user_id);
    return out;
  }, [detail.data]);
  const ownerNames = window.SHR_useUserNames(ownerIds);

  const refetchAll = React.useCallback(() => {
    detail.refetch();
    subs.refetch();
  }, [detail, subs]);

  const fireNow = async () => {
    setFireBusy(true);
    setFireError(null);
    setFireResult(null);
    try {
      const res = await apiFetch(
        "POST",
        "/triggers/" + encodeURIComponent(id) + "/fire_now",
        {},
      );
      setFireResult(res);
      refetchAll();
    } catch (err) {
      // A refusal the server explains: its message worked into what to do about it; the code is never shown (TR_refusalText).
      setFireError({ message: TR_refusalText(err, "Fire failed") });
    } finally {
      setFireBusy(false);
    }
  };

  const doDelete = async () => {
    setDeleteBusy(true);
    setDeleteError(null);
    try {
      await apiFetch("DELETE", "/triggers/" + encodeURIComponent(id));
      // Said before the page leaves: the detail closes onto the Triggers page, which has no record of what just happened (design 10, D1).
      if (window.primerApi.toastPush) {
        window.primerApi.toastPush({
          kind: "warning", title: "Trigger deleted",
          detail: (detail.data && (detail.data.name || detail.data.slug)) || id,
        });
      }
      navigate("/triggers");
    } catch (err) {
      setDeleteError(err);
    } finally {
      setDeleteBusy(false);
    }
  };

  const rotateToken = async () => {
    if (!(await confirmDialog({
      title: "Rotate webhook token?",
      message: "Rotate the webhook token? The old URL will stop working immediately.",
      confirmLabel: "Rotate",
      danger: true,
    }))) return;
    setRotateBusy(true);
    setRotateError(null);
    try {
      await apiFetch("POST", "/triggers/" + encodeURIComponent(id) + "/rotate_token", {});
      refetchAll();
    } catch (err) {
      setRotateError(TR_writeErrorText(err, "Rotate failed"));
    } finally {
      setRotateBusy(false);
    }
  };

  if (detail.loading && !detail.data) {
    return (
      <div className="col" style={{ gap: 14 }}>
        <div style={{ display: "flex", justifyContent: "flex-end" }}>
          <Btn icon="chevron-left" kind="ghost" onClick={() => navigate("/triggers")}>Back</Btn>
        </div>
        <div className="muted text-sm" style={{ padding: 40, textAlign: "center" }}>Loading…</div>
      </div>
    );
  }
  if (detail.error && !detail.data) {
    return (
      <div className="col" style={{ gap: 14 }}>
        <div style={{ display: "flex", justifyContent: "flex-end" }}>
          <Btn icon="chevron-left" kind="ghost" onClick={() => navigate("/triggers")}>Back</Btn>
        </div>
        <Banner
          kind="error"
          title={detail.error.title || "Couldn't load trigger"}
          detail={window.primerApi.readRefusal(detail.error).message}
          actions={<Btn size="sm" icon="chevron-left" onClick={() => navigate("/triggers")}>Back to list</Btn>}
        />
      </div>
    );
  }

  const t = detail.data;
  const kind = t?.config?.kind || "";
  const subItems = subs.data?.items ?? [];
  // The level rule of the buttons, one decision (TR_writeGates, top of this file).
  const gates = TR_writeGates(access.data?.your_level);
  // The reason a disabled control says (never hidden silently): read-only first, then owner-only.
  const gateNote = (own) => (gates.ro ? TR_RO_NOTE : (gates.ownerOnly ? TR_OWNER_NOTE : own));
  // ACL-P6-T3: who the fires run as. The lookup answers the id while it is
  // out and for an id that names no user (deleted), so a name that came back
  // equal to the id is the deleted-user case, not a name.
  const runsAsId = t && t.owner && t.owner.user_id ? t.owner.user_id : null;
  const runsAsName = runsAsId && ownerNames[runsAsId] !== runsAsId ? ownerNames[runsAsId] : null;

  return (
    <div className="col" data-testid="trigger-detail" style={{ gap: 14 }}>
      {/* Action bar */}
      <div style={{ display: "flex", alignItems: "center", gap: 6, justifyContent: "space-between", flexWrap: "wrap" }}>
        <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
          <span style={{ fontWeight: 600, fontSize: 14 }}>{t.name || t.slug}</span>
          <span className="mono muted text-sm">{t.slug}</span>
          <span
            className="pill pill-paused"
            title={`Trigger kind: ${kind}`}
            style={{ fontSize: 11}}
          >
            {kind}
          </span>
          <span
            className={`pill ${t.enabled ? "pill-claimed" : "pill-ended"}`}
            title={t.enabled ? "Trigger is enabled" : "Trigger is disabled"}
            style={{ fontSize: 11}}
          >
            {t.enabled ? "enabled" : "disabled"}
          </span>
          <span data-testid="trigger-access-markers" style={{ display: "inline-flex", gap: 6 }}>
            <SHR_AccessMarkers access={t.access} me={meId} names={ownerNames} />
          </span>
        </div>
        <div style={{ display: "flex", gap: 6 }}>
          <Btn
            size="sm"
            kind="ghost"
            icon="send"
            data-testid="trigger-share"
            data-verb="entity.share"
            disabled={gates.ro || gates.ownerOnly}
            title={gateNote(undefined)}
            onClick={() => setShareOpen(true)}
          >
            Share
          </Btn>
          <Btn
            size="sm"
            kind="ghost"
            icon="edit"
            disabled={gates.ro}
            title={gates.ro ? TR_RO_NOTE : "Edit this trigger"}
            onClick={() => setEditOpen(true)}
          >
            Edit
          </Btn>
          <Btn
            size="sm"
            kind="danger"
            icon="trash"
            disabled={gates.ro || gates.ownerOnly}
            title={gateNote("Delete this trigger and its subscriptions")}
            onClick={() => setConfirmDelete(true)}
          >
            Delete trigger
          </Btn>
          <Btn size="sm" kind="ghost" icon="chevron-left" onClick={() => navigate("/triggers")}>Back</Btn>
        </div>
      </div>

      {/* Metadata panel */}
      <div className="panel">
        <div className="panel-h"><Icon name="info" size={13} /><span>Metadata</span></div>
        <div className="panel-body" style={{ padding: "8px 14px" }}>
          <dl className="kv" style={{ gridTemplateColumns: "160px 1fr", rowGap: 4 }}>
            <dt>Slug</dt>
            <dd className="mono">{t.slug}</dd>
            <dt>Name</dt>
            <dd>{t.name || ""}</dd>
            <dt>Kind</dt>
            <dd className="mono">{kind}</dd>
            <dt>Runs as</dt>
            <dd data-testid="trigger-runs-as">
              {runsAsName ? "Runs as " + runsAsName
                : runsAsId ? "Runs as a deleted user: edit it to take it over"
                : "Runs as an ordinary user"}
            </dd>
            {kind === "delayed" && t.config?.fire_at && (
              <>
                <dt>Fire at</dt>
                <dd className="mono" title={t.config.fire_at}>{t.config.fire_at}</dd>
              </>
            )}
            {kind === "scheduled" && (
              <>
                <dt>Cron</dt>
                <dd className="mono">{t.config?.cron || ""}</dd>
                <dt>Timezone</dt>
                <dd className="mono">{t.config?.timezone || ""}</dd>
                <dt>Catchup</dt>
                <dd className="mono">{t.config?.catchup || ""}</dd>
              </>
            )}
            {kind === "channel" && (
              <>
                <dt data-testid="tr-detail-channel">Channel binding</dt>
                <dd className="mono">
                  {t.config?.provider_id || ""}{t.config?.channel_id ? " / " + t.config?.channel_id : ""}
                </dd>
                <dt>Interactive</dt>
                <dd>{t.config?.interactive ? "on: the run's result posts back into the channel" : "off"}</dd>
              </>
            )}
            {kind === "webhook" && (() => {
              const whUrl = TR_webhookUrl(t);
              const hasHmac = !!t.config?.hmac_secret;
              return (
                <>
                  <dt>Webhook URL</dt>
                  <dd style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                    <span className="mono" style={{ wordBreak: "break-all", fontSize: 11 }} data-testid="webhook-url">
                      {whUrl || (TR_tokenMasked(t)
                        ? "visible only to the trigger's owner or an admin"
                        : "(loading…)")}
                    </span>
                    {whUrl && <TR_CopyButton text={whUrl} label="Copy URL" testId="copy-webhook-url-btn" />}
                  </dd>
                  <dt>HMAC secret</dt>
                  <dd style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                    <span className={hasHmac ? "pill pill-claimed" : "muted text-sm"} style={{ fontSize: 11}}>
                      {hasHmac ? "configured" : "not set"}
                    </span>
                    {hasHmac && t.config.legacy_body_hmac !== false && (
                      // Lane J carry: the trigger also accepts the legacy body-only HMAC, which
                      // carries no timestamp, so a captured request replays indefinitely. Say so,
                      // and only with a secret set: without one no signature is accepted at all,
                      // so the flag (and its replay risk) does not apply.
                      <span className="pill pill-claimed" data-testid="webhook-legacy-hmac-badge" style={{ fontSize: 11}}
                        title="This trigger also accepts the legacy body-only signature, which carries no timestamp: a captured request can be replayed indefinitely. Turn the flag off in Edit to accept only the timestamped signature.">
                        Body-only signatures accepted (replayable)
                      </span>
                    )}
                    <Btn
                      size="sm"
                      kind="ghost"
                      icon="edit"
                      disabled={gates.ro || gates.ownerOnly}
                      title={gateNote(undefined)}
                      onClick={() => setHmacDialogOpen(true)}
                      data-testid="set-hmac-btn"
                    >
                      {hasHmac ? "Update" : "Set"}
                    </Btn>
                    {hasHmac && (
                      <Btn
                        size="sm"
                        kind="ghost"
                        icon="trash"
                        onClick={async () => {
                          if (!(await confirmDialog({
                            title: "Clear HMAC secret?",
                            message: "Clear the HMAC secret? Requests will no longer be verified.",
                            confirmLabel: "Clear",
                            danger: true,
                          }))) return;
                          setHmacError(null);
                          try {
                            // The service replaces the config whole: carry the current mode and
                            // wait, or clearing the secret would also switch interactive off;
                            // and the legacy-signature flag, so the write never depends on the
                            // keep-stored-when-omitted default.
                            await apiFetch(
                              "PUT",
                              "/triggers/" + encodeURIComponent(id),
                              {
                                config: {
                                  kind: "webhook",
                                  token: t.config.token || "",
                                  hmac_secret: null,
                                  interactive: !!t.config.interactive,
                                  wait_timeout_seconds: t.config.wait_timeout_seconds || 60,
                                  legacy_body_hmac: t.config.legacy_body_hmac !== false,
                                },
                              },
                            );
                            refetchAll();
                          } catch (err) {
                            // A refusal (403 for anyone but the owner or an admin) used to vanish: the secret stayed and nothing said so.
                            setHmacError(TR_writeErrorText(err, "Could not clear the HMAC secret"));
                          }
                        }}
                        disabled={gates.ro || gates.ownerOnly}
                        title={gateNote(undefined)}
                        data-testid="clear-hmac-btn"
                      >
                        Clear
                      </Btn>
                    )}
                    {hmacError && (
                      <span className="muted text-sm" role="alert" data-testid="hmac-error" style={{ color: "var(--red)" }}>{hmacError}</span>
                    )}
                  </dd>
                  <dt>Token</dt>
                  <dd style={{ display: "flex", alignItems: "center", gap: 8 }}>
                    <Btn
                      size="sm"
                      kind="ghost"
                      icon="refresh"
                      onClick={rotateToken}
                      disabled={rotateBusy || gates.ro || gates.ownerOnly}
                      title={gateNote(undefined)}
                      data-testid="rotate-token-btn"
                    >
                      {rotateBusy ? "Rotating…" : "Rotate token"}
                    </Btn>
                    {rotateError && (
                      <span className="muted text-sm" style={{ color: "var(--red)" }}>{rotateError}</span>
                    )}
                  </dd>
                  <dt data-testid="tr-detail-wh-interactive">Interactive</dt>
                  <dd>{t.config?.interactive ? "on: a POST holds for the run's final text" : "off: 202 immediately"}</dd>
                  <dt data-testid="tr-detail-wh-wait">Wait bound</dt>
                  <dd className="mono">{t.config?.wait_timeout_seconds ?? 60}s</dd>
                </>
              );
            })()}
            {t.description && (
              <>
                <dt>Description</dt>
                <dd>{t.description}</dd>
              </>
            )}
            {/* Who last saved the trigger. A fired run ranks no higher
                than this owner's current role (security review A-20). */}
            <dt>Owner</dt>
            <dd data-testid="trigger-owner">
              {t.owner ? (
                <span className="mono">{t.owner.display || t.owner.id}</span>
              ) : (
                <span className="muted">
                  none recorded: fires as an ordinary user until an admin re-saves it
                </span>
              )}
            </dd>
          </dl>
        </div>
      </div>

      {/* HMAC secret dialog (webhook only) */}
      {hmacDialogOpen && kind === "webhook" && (
        <TR_HmacSecretDialog
          triggerId={id}
          config={t ? t.config : null}
          onClose={() => setHmacDialogOpen(false)}
          onSaved={() => { setHmacDialogOpen(false); setHmacError(null); refetchAll(); }}
        />
      )}

      {/* Status panel */}
      <div className="panel" data-testid="trigger-status-panel">
        <div className="panel-h">
          <Icon name="clock" size={13} />
          <span>Status</span>
          <div style={{ marginLeft: "auto" }}>
            <Btn
              size="sm"
              kind="primary"
              icon="zap"
              data-testid="fire-now-btn"
              onClick={fireNow}
              disabled={fireBusy || gates.ro}
              title={gates.ro ? TR_RO_NOTE : "Fire this trigger immediately, bypassing the schedule"}
            >
              {fireBusy ? "Firing…" : "Fire now"}
            </Btn>
          </div>
        </div>
        <div className="panel-body" style={{ padding: "8px 14px" }}>
          <dl className="kv" style={{ gridTemplateColumns: "160px 1fr", rowGap: 4 }}>
            <dt>Next fire</dt>
            <dd>
              <span className="mono" title={t.next_fire_at || ""}>
                {TR_relTime(t.next_fire_at)}
              </span>
              {t.next_fire_at && (
                <span className="muted text-sm" style={{ marginLeft: 8 }}>
                  ({t.next_fire_at})
                </span>
              )}
            </dd>
            <dt>Last fired</dt>
            <dd>
              <span className="mono" title={t.last_fired_at || ""}>
                {TR_relTime(t.last_fired_at)}
              </span>
              {t.last_fired_at && (
                <span className="muted text-sm" style={{ marginLeft: 8 }}>
                  ({t.last_fired_at})
                </span>
              )}
            </dd>
            {t.last_fire_error && (
              <>
                <dt>Last error</dt>
                <dd>
                  <TR_FireErrorChip
                    error={t.last_fire_error}
                    testId="trigger-last-fire-error"
                  />
                </dd>
              </>
            )}
          </dl>
          {fireError && (
            <div style={{ marginTop: 8 }}>
              <Banner
                kind="error"
                title="Fire failed"
                detail={fireError.message || ""}
              />
            </div>
          )}
          {fireResult && (
            <div style={{ marginTop: 8 }} data-testid="fire-now-result">
              {(function () {
                // fire_now is a 200 even when the server SKIPPED it (a disabled trigger answers
                // {skipped: true, fire_id: null, results: []}): say it was not fired and why, in
                // the same words the list row's toast uses (TR_fireOutcome), not the bare 'Fired'.
                var o = TR_fireOutcome(fireResult, t.name || t.slug || t.id);
                if (fireResult.skipped) {
                  return (
                    <div className="muted text-sm" data-testid="fire-now-skipped">
                      {o.title + ": " + o.detail}
                    </div>
                  );
                }
                return (
                  <div className="muted text-sm">
                    Fired{fireResult.fire_id ? <> · fire id <span className="mono">{fireResult.fire_id}</span></> : null}
                  </div>
                );
              })()}
              {/* Per-subscription results inline (notes 3.6) -- POST
                  .../fire_now is synchronous and already returns one
                  result dict per subscription (primer/trigger/dispatch.py),
                  the summary count alone threw that away. */}
              {Array.isArray(fireResult.results) && fireResult.results.length > 0 && (
                <div
                  style={{
                    marginTop: 6, border: "1px solid var(--border)",
                    borderRadius: 6, overflow: "hidden",
                  }}
                  data-testid="fire-now-results-list"
                >
                  {fireResult.results.map((r, i) => {
                    const tone = !r.ok ? "var(--red)" : r.skipped ? "var(--text-3)" : "var(--green)";
                    const label = !r.ok ? "failed" : r.skipped ? "skipped" : "delivered";
                    return (
                      <div
                        key={r.subscription_id || i}
                        data-testid={`fire-now-result-row-${r.subscription_id || i}`}
                        style={{
                          display: "flex", alignItems: "center", gap: 8,
                          padding: "6px 10px", fontSize: 12,
                          borderTop: i === 0 ? "none" : "1px solid var(--border)",
                        }}
                      >
                        <span
                          className="mono"
                          style={{
                            color: tone, fontWeight: 600, minWidth: 66,
                          }}
                        >{label}</span>
                        <span className="mono muted" style={{ minWidth: 0, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                          {r.subscription_id || ""}
                        </span>
                        <span style={{ flex: 1 }} />
                        {r.artefact_id && (
                          <span
                            className="mono text-sm"
                            style={{ color: "var(--text-3)", cursor: "pointer" }}
                            title="Open the session this fire started"
                            data-testid="fire-now-result-artefact"
                            onClick={() => navigate("/sessions/" + r.artefact_id)}
                          >
                            {r.artefact_id}
                          </span>
                        )}
                        {r.error_message && (
                          <span className="text-sm" style={{ color: tone }}>{r.error_message}</span>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          )}
        </div>
      </div>

      {/* Subscriptions */}
      <TR_SubscriptionsPanel
        trigger={t}
        subs={subItems}
        onChanged={refetchAll}
        onAdd={() => setSubDialog({ mode: "create" })}
        onEdit={(sub) => setSubDialog({ mode: "edit", sub })}
        ro={gates.ro}
      />

      {/* Edit dialog */}
      {editOpen && (
        <TR_TriggerEditDialog
          trigger={t}
          onClose={() => setEditOpen(false)}
          onSaved={() => { setEditOpen(false); refetchAll(); }}
        />
      )}

      {/* Subscription create/edit dialog */}
      {subDialog && window.TR_SubscriptionDialog && (
        <window.TR_SubscriptionDialog
          triggerId={t.id}
          mode={subDialog.mode}
          initial={subDialog.sub}
          onClose={() => setSubDialog(null)}
          onSaved={() => { setSubDialog(null); refetchAll(); }}
        />
      )}

      {/* Confirm delete */}
      {confirmDelete && (
        <Modal
          title={`Delete trigger ${t.name || t.slug}?`}
          danger
          onClose={() => setConfirmDelete(false)}
          footer={
            <>
              <Btn kind="ghost" onClick={() => setConfirmDelete(false)} disabled={deleteBusy}>Cancel</Btn>
              <Btn
                kind="danger"
                icon="trash"
                disabled={deleteBusy}
                onClick={doDelete}
              >
                {deleteBusy ? "Deleting…" : "Delete trigger"}
              </Btn>
            </>
          }
        >
          <ul>
            <li>This deletes the trigger and cascades to all its subscriptions.</li>
            <li>In-flight fires complete; future fires are cancelled.</li>
            <li>This action cannot be undone.</li>
          </ul>
          {deleteError && (
            <Banner
              kind="error"
              title="Delete failed"
              detail={TR_refusalText(deleteError, "The trigger could not be deleted.")}
            />
          )}
        </Modal>
      )}

      {/* ACL-P3-T7: the share dialog (no public-tools section - a trigger
          has no per-tool public exposure). */}
      {shareOpen && (
        <SHR_ShareDialog
          plural="triggers"
          id={id}
          title={t.name || t.slug}
          onClose={() => setShareOpen(false)}
        />
      )}
    </div>
  );
}

// ============================================================================
// TR_SubscriptionDialog — create / edit a subscription (Phase 10.2).
//
// Spec §13.5. Three creatable kinds:
//   * agent_fresh_session     — workspace + agent pickers
//   * graph_fresh_session     — workspace + graph pickers
//   * session_append          — session picker (steers an existing session)
//
// parked_session is intentionally EXCLUDED — it is created only by the
// subscribe_to_trigger yielding tool (see Spec §5.4 and the
// `parked_session_only_from_yield` error code §14). The dialog enforces
// this client-side by omitting it from the kind picker; the server is
// the source of truth.
//
// Common fields: payload_template (Jinja2), parallelism (skip|queue),
// description, enabled. Edit mode pre-populates everything from `initial`
// and locks the kind + config (config is immutable on PUT — only
// payload_template, parallelism, enabled, description are sent).
// ============================================================================

const TR_SUB_KIND_OPTIONS = [
  { value: "agent_fresh_session", label: "agent_fresh_session", description: "Start a fresh workspace session bound to an agent." },
  { value: "graph_fresh_session", label: "graph_fresh_session", description: "Start a fresh workspace session bound to a graph." },
  { value: "session_append", label: "session_append", description: "Steer an existing session with the rendered payload." },
];

// Help text shown beneath the payload_template textarea. Echoes Spec §3.3.
const TR_SUB_FIRE_CONTEXT_HELP = (
  "Fire context variables available: "
  + "{{ trigger_id }}, {{ trigger_slug }}, {{ kind }}, "
  + "{{ fired_at }}, {{ scheduled_for }}, {{ fire_id }}"
);

function TR_SubscriptionDialog({ triggerId, mode, initial, onClose, onSaved }) {
  const { apiFetch, useResource } = window.primerApi;
  const isEdit = mode === "edit" && initial != null;

  // Lock the kind in edit mode; default to agent_fresh_session in create
  // mode. The chat kinds are gone with the chat surface (S6 P5);
  // session_append replaces them for "put this text on that session".
  const initialKind = isEdit ? (initial?.config?.kind || "agent_fresh_session") : "agent_fresh_session";
  const [kind, setKind] = React.useState(initialKind);

  // Per-kind config state.
  const [workspaceId, setWorkspaceId] = React.useState(
    isEdit && initial?.config?.workspace_id ? initial.config.workspace_id : "",
  );
  const [agentId, setAgentId] = React.useState(
    isEdit && initial?.config?.kind === "agent_fresh_session" ? (initial.config.agent_id || "") : "",
  );
  const [graphId, setGraphId] = React.useState(
    isEdit && initial?.config?.kind === "graph_fresh_session" ? (initial.config.graph_id || "") : "",
  );
  const [sessionId, setSessionId] = React.useState(
    isEdit && initial?.config?.kind === "session_append" ? (initial.config.session_id || "") : "",
  );
  // Report back to (report-back follow-up): the optional target a fired
  // session reports its end to. Create mode only: the config is immutable on
  // edit (Spec §13.5), so the field is drawn for the fresh-session kinds in
  // create mode and rides the saved config as report_to_session_id.
  const [reportTo, setReportTo] = React.useState("");

  // Common fields.
  const [payloadTemplate, setPayloadTemplate] = React.useState(
    isEdit && initial?.payload_template != null ? initial.payload_template : "",
  );
  const [parallelism, setParallelism] = React.useState(
    isEdit && initial?.parallelism ? initial.parallelism : "skip",
  );
  const [description, setDescription] = React.useState(
    isEdit && initial?.description ? initial.description : "",
  );
  const [enabled, setEnabled] = React.useState(
    isEdit ? !!initial?.enabled : true,
  );

  // Submit state.
  const [submitError, setSubmitError] = React.useState(null);
  const [busy, setBusy] = React.useState(false);

  const mountedRef = React.useRef(true);
  React.useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);

  // Picker data (always queried so hook count stays fixed; the form
  // only renders the relevant picker for the selected kind). Every page of
  // each list (PR_fetchAllPages, ui/foundation/api.js), so a workspace,
  // agent or graph past the 200th is in its dropdown; a list cut short
  // says so under the dropdown (PR_PagedNote).
  const workspaces = useResource(
    "tr-sub-workspaces",
    (signal) => PR_fetchAllPages("/workspaces", { signal, apiFetch }),
    { pollMs: null },
  );
  const agents = useResource(
    "tr-sub-agents",
    (signal) => PR_fetchAllPages("/agents", { signal, apiFetch }),
    { pollMs: null },
  );
  const graphs = useResource(
    "tr-sub-graphs",
    (signal) => PR_fetchAllPages("/graphs", { signal, apiFetch }),
    { pollMs: null },
  );
  // The report-back targets: the person's sessions that have not ended (the
  // newest-200 window, the same read SH_api.allSessions makes).
  const reportSessions = useResource(
    "tr-sub-report-sessions",
    (signal) => apiFetch("POST", "/sessions/find", {
      predicate: null,
      page: { kind: "offset", offset: 0, length: 200 },
      order_by: [{ field: "created_at", direction: "desc" }],
    }, { signal }),
    { pollMs: null },
  );
  const reportTargets = (reportSessions.data?.items ?? []).filter((s) => s.status !== "ended");

  const workspaceItems = workspaces.data?.items ?? [];
  // Filter agents/graphs by workspace if the workspace picker is set.
  // Many agent/graph rows carry a workspace_id; if not, show the full list.
  const agentItems = (agents.data?.items ?? []).filter((a) => (
    !workspaceId || !a.workspace_id || a.workspace_id === workspaceId
  ));
  const graphItems = (graphs.data?.items ?? []).filter((g) => (
    !workspaceId || !g.workspace_id || g.workspace_id === workspaceId
  ));

  // Validation gates.
  const configValid = (
    kind === "agent_fresh_session" ? (!!workspaceId && !!agentId)
      : kind === "graph_fresh_session" ? (!!workspaceId && !!graphId)
        : kind === "session_append" ? !!sessionId
          : false
  );
  const canSubmit = isEdit ? !busy : (!busy && configValid);

  const buildConfig = () => {
    if (kind === "agent_fresh_session") {
      return {
        kind: "agent_fresh_session", workspace_id: workspaceId, agent_id: agentId,
        report_to_session_id: reportTo || null,
      };
    }
    if (kind === "session_append") {
      return { kind: "session_append", session_id: sessionId };
    }
    return {
      kind: "graph_fresh_session", workspace_id: workspaceId, graph_id: graphId,
      report_to_session_id: reportTo || null,
    };
  };

  const submit = async () => {
    setSubmitError(null);
    setBusy(true);
    try {
      const tpl = payloadTemplate.trim() === "" ? null : payloadTemplate;
      const desc = description.trim() === "" ? null : description;
      let sub;
      if (isEdit) {
        // config is immutable per Spec §13.5 — only mutable fields sent.
        const body = {
          payload_template: tpl,
          parallelism,
          enabled,
          description: desc,
        };
        sub = await apiFetch(
          "PUT",
          "/triggers/" + encodeURIComponent(triggerId)
            + "/subscriptions/" + encodeURIComponent(initial.id),
          body,
        );
      } else {
        const body = {
          config: buildConfig(),
          payload_template: tpl,
          parallelism,
          description: desc,
          enabled,
        };
        sub = await apiFetch(
          "POST",
          "/triggers/" + encodeURIComponent(triggerId) + "/subscriptions",
          body,
        );
      }
      if (!mountedRef.current) return;
      onSaved(sub);
    } catch (err) {
      if (!mountedRef.current) return;
      // A refusal the server explains: its message worked into what to do about it; the code is never shown (TR_refusalText).
      setSubmitError({ message: TR_refusalText(err, "Request failed") });
    } finally {
      if (mountedRef.current) setBusy(false);
    }
  };

  return (
    <Modal
      title={isEdit ? `Edit subscription · ${initial.id}` : "Add subscription"}
      onClose={onClose}
      footer={
        <>
          <Btn kind="ghost" onClick={onClose} disabled={busy}>Cancel</Btn>
          <Btn
            kind="primary"
            icon={isEdit ? "check" : "plus"}
            onClick={submit}
            disabled={!canSubmit}
          >
            {busy
              ? (isEdit ? "Saving…" : "Adding…")
              : (isEdit ? "Save changes" : "Add subscription")}
          </Btn>
        </>
      }
    >
      <div data-testid="tr-sub-dialog">
        {/* Kind picker — create mode only; locked in edit mode. */}
        <FormField label="Kind" hint={isEdit ? "locked: config is immutable" : undefined}>
          {isEdit ? (
            <div className="mono" style={{ padding: "6px 8px", border: "1px solid var(--border)", borderRadius: 4, background: "var(--bg-1)" }}>
              {kind}
            </div>
          ) : (
            <div data-testid="tr-sub-kind-picker">
              {TR_SUB_KIND_OPTIONS.map((opt) => (
                <label
                  key={opt.value}
                  className="row"
                  style={{ display: "flex", alignItems: "flex-start", gap: 8, padding: "6px 0", cursor: "pointer" }}
                >
                  <input
                    type="radio"
                    name="tr-sub-kind"
                    value={opt.value}
                    checked={kind === opt.value}
                    onChange={() => setKind(opt.value)}
                  />
                  <div>
                    <div style={{ fontWeight: 600 }}>{opt.label}</div>
                    <div className="muted text-sm">{opt.description}</div>
                  </div>
                </label>
              ))}
              <div className="field-help muted text-sm" style={{ marginTop: 4 }}>
                Note: <span className="mono">parked_session</span> subscriptions are created
                only by the <span className="mono">subscribe_to_trigger</span> yielding tool
                and cannot be added here.
              </div>
            </div>
          )}
        </FormField>

        {/* Per-kind config */}
        {(kind === "agent_fresh_session" || kind === "graph_fresh_session") && !isEdit && (
          <div className="field">
            <label className="field-label" htmlFor="tr-sub-workspace">Workspace</label>
            <select
              id="tr-sub-workspace"
              className="input mono"
              value={workspaceId}
              onChange={(e) => {
                setWorkspaceId(e.target.value);
                // Reset agent/graph when workspace changes.
                setAgentId("");
                setGraphId("");
              }}
              style={{ width: "100%" }}
            >
              <option value="">Select a workspace…</option>
              {workspaceItems.map((w) => (
                <option key={w.id} value={w.id}>
                  {w.name ? `${w.name} · ${w.id}` : w.id}
                </option>
              ))}
            </select>
            {workspaces.loading && (
              <div className="field-help muted text-sm">Loading workspaces…</div>
            )}
            <PR_PagedNote list={workspaces.data} noun="workspaces" testid="tr-sub-workspaces-note" />
          </div>
        )}

        {kind === "agent_fresh_session" && !isEdit && (
          <div className="field">
            <label className="field-label" htmlFor="tr-sub-agent">Agent</label>
            <select
              id="tr-sub-agent"
              className="input mono"
              value={agentId}
              onChange={(e) => setAgentId(e.target.value)}
              disabled={!workspaceId}
              style={{ width: "100%" }}
            >
              <option value="">Select an agent…</option>
              {agentItems.map((a) => (
                <option key={a.id} value={a.id}>
                  {a.name ? `${a.name} · ${a.id}` : a.id}
                </option>
              ))}
            </select>
            {agents.loading && (
              <div className="field-help muted text-sm">Loading agents…</div>
            )}
            <PR_PagedNote list={agents.data} noun="agents" testid="tr-sub-agents-note" />
          </div>
        )}

        {kind === "graph_fresh_session" && !isEdit && (
          <div className="field">
            <label className="field-label" htmlFor="tr-sub-graph">Graph</label>
            <select
              id="tr-sub-graph"
              className="input mono"
              value={graphId}
              onChange={(e) => setGraphId(e.target.value)}
              disabled={!workspaceId}
              style={{ width: "100%" }}
            >
              <option value="">Select a graph…</option>
              {graphItems.map((g) => (
                <option key={g.id} value={g.id}>
                  {g.name ? `${g.name} · ${g.id}` : g.id}
                </option>
              ))}
            </select>
            {graphs.loading && (
              <div className="field-help muted text-sm">Loading graphs…</div>
            )}
            <PR_PagedNote list={graphs.data} noun="graphs" testid="tr-sub-graphs-note" />
            <div className="field-help muted text-sm" style={{ marginTop: 4 }}>
              The rendered payload must be JSON that validates against the
              graph&apos;s Begin <span className="mono">input_schema</span>.
            </div>
          </div>
        )}

        {(kind === "agent_fresh_session" || kind === "graph_fresh_session") && !isEdit && (
          <div className="field">
            <label className="field-label" htmlFor="tr-sub-report-back">Report back to</label>
            <select
              id="tr-sub-report-back"
              className="input mono"
              value={reportTo}
              onChange={(e) => setReportTo(e.target.value)}
              style={{ width: "100%" }}
            >
              <option value="">No one</option>
              {reportTargets.map((s) => (
                <option key={s.session_id} value={s.session_id}>
                  {`${s.name || s.session_id} · ${s.workspace_id || "?"}`}
                </option>
              ))}
            </select>
            <div className="field-help muted text-sm" style={{ marginTop: 4 }}>
              The fired session messages this session when it ends, with how
              it ended and its final answer. When the target is gone or has
              ended at fire time, the fire still starts the session, without
              the report.
            </div>
            {reportSessions.loading && (
              <div className="field-help muted text-sm">Loading sessions…</div>
            )}
          </div>
        )}

        {kind === "session_append" && !isEdit && (
          <div className="field">
            <label className="field-label" htmlFor="tr-sub-session">Session id</label>
            <input
              id="tr-sub-session"
              className="input mono"
              value={sessionId}
              onChange={(e) => setSessionId(e.target.value)}
              placeholder="sess-..."
              style={{ width: "100%" }}
            />
            <div className="field-help muted text-sm" style={{ marginTop: 4 }}>
              The rendered payload becomes a user message on this session. A
              steer that lands mid-turn is queued and realized when the turn
              drains (parallelism <span className="mono">queue</span>) or
              dropped (<span className="mono">skip</span>).
            </div>
          </div>
        )}

        {/* In edit mode, display the locked config summary in lieu of pickers. */}
        {isEdit && (
          <FormField label="Target" hint="locked">
            <div className="mono" style={{ padding: "6px 8px", border: "1px solid var(--border)", borderRadius: 4, background: "var(--bg-1)" }}>
              <TR_SubTargetLabel sub={initial} />
            </div>
          </FormField>
        )}

        {/* Payload template */}
        <div className="field">
          <label className="field-label" htmlFor="tr-sub-payload-template">
            Payload template <span className="hint">Jinja2 · optional</span>
          </label>
          <textarea
            id="tr-sub-payload-template"
            name="payload_template"
            className="input mono"
            value={payloadTemplate}
            onChange={(e) => setPayloadTemplate(e.target.value)}
            rows={5}
            placeholder={kind === "graph_fresh_session"
              ? '{"task": "Fired at {{ fired_at }}"}'
              : 'Heads up: trigger {{ trigger_slug }} fired at {{ fired_at }}.'}
            style={{ width: "100%", resize: "vertical" }}
          />
          <div className="field-help muted text-sm" style={{ marginTop: 4 }}>
            {TR_SUB_FIRE_CONTEXT_HELP}
          </div>
        </div>

        {/* Parallelism */}
        <FormField label="Parallelism">
          <div data-testid="tr-sub-parallelism" style={{ display: "flex", gap: 12 }}>
            <label style={{ display: "flex", alignItems: "center", gap: 6, cursor: "pointer" }}>
              <input
                type="radio"
                name="tr-sub-parallelism"
                value="skip"
                checked={parallelism === "skip"}
                onChange={() => setParallelism("skip")}
              />
              <span><span className="mono">skip</span>: no-op if the previous fire&apos;s unit is still in-flight</span>
            </label>
            <label style={{ display: "flex", alignItems: "center", gap: 6, cursor: "pointer" }}>
              <input
                type="radio"
                name="tr-sub-parallelism"
                value="queue"
                checked={parallelism === "queue"}
                onChange={() => setParallelism("queue")}
              />
              <span><span className="mono">queue</span>: always fire</span>
            </label>
          </div>
        </FormField>

        {/* Description */}
        <div className="field">
          <label className="field-label" htmlFor="tr-sub-description">
            Description <span className="hint">optional</span>
          </label>
          <textarea
            id="tr-sub-description"
            className="input"
            value={description}
            onChange={(e) => setDescription(e.target.value)}
            rows={2}
            style={{ width: "100%", resize: "vertical" }}
          />
        </div>

        {/* Enabled */}
        <div className="field">
          <label style={{ display: "flex", alignItems: "center", gap: 8, cursor: "pointer" }}>
            <input
              type="checkbox"
              checked={enabled}
              onChange={(e) => setEnabled(e.target.checked)}
            />
            <span>Enabled</span>
          </label>
          <div className="field-help muted text-sm" style={{ marginTop: 4 }}>
            Disabled subscriptions are skipped when the trigger fires.
          </div>
        </div>

        {submitError && (
          <Banner
            kind="error"
            title={`${isEdit ? "Save" : "Create"} failed`}
            detail={submitError.message || ""}
          />
        )}
      </div>
    </Modal>
  );
}

// ============================================================================
// TR_HmacSecretDialog - set or update the HMAC secret on a webhook trigger.
//
// The server stores the secret verbatim (inside the config JSONB). This
// dialog lets the operator enter a new secret and PUT it via the standard
// trigger update route.
// ============================================================================

function TR_HmacSecretDialog({ triggerId, config, onClose, onSaved }) {
  const { apiFetch } = window.primerApi;
  const [secret, setSecret] = React.useState("");
  const [busy, setBusy] = React.useState(false);
  const [error, setError] = React.useState(null);

  const mountedRef = React.useRef(true);
  React.useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);

  const submit = async () => {
    if (!secret.trim()) { setError({ message: "Secret cannot be empty" }); return; }
    setBusy(true);
    setError(null);
    try {
      // The service replaces the config whole and the model defaults the fields a PUT omits
      // (interactive off, 60 s wait): send the webhook config as it stands - the legacy-
      // signature flag included - or setting the secret would silently turn an interactive
      // webhook non-interactive.
      const cfg = config || {};
      await apiFetch(
        "PUT",
        "/triggers/" + encodeURIComponent(triggerId),
        {
          config: {
            kind: "webhook",
            token: cfg.token || "",
            hmac_secret: secret,
            interactive: !!cfg.interactive,
            wait_timeout_seconds: cfg.wait_timeout_seconds || 60,
            legacy_body_hmac: cfg.legacy_body_hmac !== false,
          },
        },
      );
      if (!mountedRef.current) return;
      onSaved();
    } catch (err) {
      if (!mountedRef.current) return;
      setError({ message: TR_writeErrorText(err, "Save failed") });
    } finally {
      if (mountedRef.current) setBusy(false);
    }
  };

  return (
    <Modal
      title="Set HMAC secret"
      onClose={onClose}
      footer={
        <>
          <Btn kind="ghost" onClick={onClose} disabled={busy}>Cancel</Btn>
          <Btn kind="primary" icon="check" onClick={submit} disabled={busy || !secret.trim()}>
            {busy ? "Saving…" : "Save secret"}
          </Btn>
        </>
      }
    >
      <div data-testid="tr-hmac-dialog">
        <div className="field-help muted text-sm" style={{ marginBottom: 10 }}>
          When set, every inbound webhook request must include a
          <span className="mono"> X-Primer-Signature: sha256=&lt;hex&gt;</span> header
          computed as HMAC-SHA256 over the raw request body using this secret.
          Requests without a valid signature are rejected 401.
        </div>
        <div className="field">
          <label className="field-label" htmlFor="tr-hmac-secret">HMAC secret</label>
          <input
            id="tr-hmac-secret"
            type="password"
            className="input mono"
            value={secret}
            onChange={(e) => setSecret(e.target.value)}
            placeholder="Enter a strong secret"
            style={{ width: "100%" }}
            autoComplete="new-password"
            data-testid="tr-hmac-secret-input"
          />
          <div className="field-help muted text-sm" style={{ marginTop: 4 }}>
            Use a long random string. This value is stored server-side and
            never returned in API responses after creation.
          </div>
        </div>
        {error && (
          <Banner kind="error" title="Save failed" detail={error.message || ""} />
        )}
      </div>
    </Modal>
  );
}

// ============================================================================
// Exports
// ============================================================================

window.TR_TriggersPage = TR_TriggersPage;
window.TR_TriggerList = TR_TriggerList;
window.TR_TriggerRow = TR_TriggerRow;
window.TR_TriggerDetail = TR_TriggerDetail;
window.TR_TriggerEditDialog = TR_TriggerEditDialog;
window.TR_SubscriptionsPanel = TR_SubscriptionsPanel;
window.TR_SubscriptionDialog = TR_SubscriptionDialog;
window.TR_CreateTriggerDialog = TR_CreateTriggerDialog;
window.TR_HmacSecretDialog = TR_HmacSecretDialog;
// The one-reader words every surface shares (the console shell's mobile fact sheet toasts the
// same outcome and refusal a list-row toast does; ticket 01a12144): module-local here, window-
// exported so a sibling component can call them.
window.TR_fireOutcome = TR_fireOutcome;
window.TR_refusalText = TR_refusalText;
