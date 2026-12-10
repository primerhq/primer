/* global React, Btn, Modal, Banner, PR_fetchAllPages */
// ============================================================================
// Secrets (Platform page, task 1.3): named secrets sealed at rest, the value
// write-only. A read serves the mask "***" and the value's fingerprint, never
// the value, so this form never pre-fills a value and never draws one after a
// save: a create posts a plaintext (the server seals it and answers the mask
// and fingerprint), and an update posts a new plaintext or nothing, in which
// case the mask the list served rides back and the stored value is kept. The
// share button opens the console's share dialog over the access sub-resource.
//
// In edit mode the form also lists the rows that reference the secret (the
// server's own person-scoped read: a row the caller may not see is not
// listed), so a value change or a delete names what it would break.
//
// The component name and its window export are PINNED: the Platform page's
// modal host (nv-platform.jsx) mounts window.SEC_SecretModal.
//
// The form's fields ride the console's one form language: the dialog body
// carries the nv-legacy-host class, the same rules every other legacy form
// gets from the overlay panel's wrapper (label above the control, the
// control stretched to the body's width, the help under it). The footer is
// the Modal's own (the Share verb on the left, Cancel and Save on the
// right), like the other platform form dialogs.
// ============================================================================

// The model's name rule (primer/model/secret.py): a letter or underscore,
// then up to 63 more letters, digits or underscores.
const SEC_NAME_RE = /^[A-Za-z_][A-Za-z0-9_]{0,63}$/;

// The rows that reference the secret (spec 5.6): the server answers the
// section-2 rows whose credential field names it, scoped to the rows the
// caller may see (an invisible row is not listed). A failed read says so and
// offers a retry; an empty list is the normal state of a fresh secret.
function SEC_References({ id, name }) {
  const { useResource, apiFetch } = window.primerApi;
  const refs = useResource(
    "secrets:references:" + id,
    (signal) => apiFetch("GET", "/secrets/" + encodeURIComponent(id) + "/references", null, { signal }),
    { pollMs: null },
  );
  var loading = !!refs.loading && !refs.data;
  var error = !!refs.error && !refs.data;
  var rows = refs.data || [];
  return (
    // A section of the form, not a free-standing block: the same .field/.field-label
    // structure as the Name, Description and Value sections above, so the heading
    // and its content sit the way the other dialog sections do.
    <div className="field sec-refs">
      <span className="field-label" data-testid="sec-refs-title">Used by</span>
      {loading ? (
        <div className="muted text-sm" role="status" data-testid="sec-refs-loading">Loading the rows that use it…</div>
      ) : null}
      {error ? (
        <div className="row" style={{ gap: 8, alignItems: "center" }} data-testid="sec-refs-error">
          <span className="field-help">Could not load the rows that use it</span>
          <Btn size="sm" kind="ghost" data-testid="sec-refs-retry" onClick={refs.refetch}>Try again</Btn>
        </div>
      ) : null}
      {!loading && !error && rows.length === 0 ? (
        <div className="field-help" data-testid="sec-refs-empty">Nothing references this secret yet.</div>
      ) : null}
      {!loading && !error && rows.length > 0 ? (
        <div className="col" style={{ gap: 2 }} data-testid="sec-refs-list">
          {rows.map(function (u) {
            return (
              <div key={u.kind + ":" + u.id + ":" + u.field} className="muted text-sm mono"
                data-testid={"sec-ref-" + u.kind}>
                {u.kind} · {u.field}
              </div>
            );
          })}
        </div>
      ) : null}
    </div>
  );
}

function SEC_SecretModal({ row, onClose, onSaved }) {
  var isEdit = !!row;
  const [name, setName] = React.useState(isEdit ? row.name : "");
  const [description, setDescription] = React.useState(isEdit ? (row.description || "") : "");
  // Never pre-filled: the only value a read serves is the mask.
  const [value, setValue] = React.useState("");
  const [nameError, setNameError] = React.useState("");
  const [error, setError] = React.useState(null);
  const [busy, setBusy] = React.useState(false);
  const [shareOpen, setShareOpen] = React.useState(false);

  var nameValid = SEC_NAME_RE.test(name);
  var nameBlocked = !isEdit && !nameValid;

  const submit = async () => {
    if (nameBlocked) {
      setNameError("must start with a letter or underscore and be at most 64 characters of letters, digits or underscores");
      return;
    }
    if (!isEdit && !value) {
      setError("the value is required");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      var body;
      if (isEdit) {
        // The mask the list served rides back when nothing was re-entered
        // (the write surface restores the stored value); a new plaintext is
        // sealed and re-fingerprinted by the server.
        body = {
          id: row.id,
          name: row.name,
          description: description,
          value: value || row.value,
          fingerprint: row.fingerprint,
        };
        await window.primerApi.apiFetch("PUT", "/secrets/" + encodeURIComponent(row.id), body);
        window.primerApi.toastPush && window.primerApi.toastPush({ kind: "success", title: "Secret updated", detail: row.name });
      } else {
        // No id: the model autogenerates one; the name is the identity a
        // ${secret:NAME} placeholder uses.
        body = { name: name, description: description, value: value };
        await window.primerApi.apiFetch("POST", "/secrets", body);
        window.primerApi.toastPush && window.primerApi.toastPush({ kind: "success", title: "Secret created", detail: name });
      }
      onSaved && onSaved();
    } catch (err) {
      setError((err && (err.detail || err.message)) || "The secret could not be saved");
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <Modal title={isEdit ? "Secret " + row.name : "New secret"} onClose={onClose}
        footer={
          <div className="pk-foot">
            <div className="pk-foot-left">
              {isEdit ? (
                <Btn kind="ghost" onClick={function () { setShareOpen(true); }}>Share</Btn>
              ) : null}
            </div>
            <div className="pk-foot-right">
              <Btn kind="ghost" onClick={onClose}>Cancel</Btn>
              <Btn onClick={submit} disabled={!isEdit && !value} busy={busy}>
                {busy ? "Saving…" : isEdit ? "Save" : "Create"}
              </Btn>
            </div>
          </div>
        }>
        <div className="nv-legacy-host col" style={{ gap: 12 }}>
          {!isEdit ? (
            <div className="field">
              <label className="field-label" htmlFor="sec-name">Name</label>
              <input
                id="sec-name"
                className="input mono"
                value={name}
                onChange={(e) => { setName(e.target.value); setNameError(""); }}
                placeholder="deploy_key"
                aria-invalid={nameError ? "true" : undefined}
                aria-describedby={nameError ? "sec-name-err" : undefined}
              />
              {nameError ? (
                <div id="sec-name-err" className="field-help" role="alert" style={{ color: "var(--red)" }}>{nameError}</div>
              ) : (
                <div className="field-help">
                  Unique across the install; what a {"${secret:NAME}"} placeholder names.
                </div>
              )}
            </div>
          ) : null}
          <div className="field">
            <label className="field-label" htmlFor="sec-description">Description</label>
            <input
              id="sec-description"
              className="input"
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              placeholder="Deploy key for the CI runner"
            />
          </div>
          <div className="field">
            <label className="field-label" htmlFor="sec-value">Value</label>
            <input
              id="sec-value"
              className="input"
              type="password"
              autoComplete="new-password"
              value={value}
              onChange={(e) => setValue(e.target.value)}
              placeholder={isEdit ? "leave empty to keep the current value" : "secret value"}
            />
            <div className="field-help">
              Stored encrypted; no read of any kind returns it.
              {isEdit && row.fingerprint
                ? <> The current value fingerprints as <span className="mono">{row.fingerprint}</span>.</>
                : null}
            </div>
          </div>
          {isEdit && row.last_used_at ? (
            <div className="muted text-sm">Last used {row.last_used_at}</div>
          ) : null}
          {isEdit ? <SEC_References id={row.id} name={row.name} /> : null}
          {error ? <Banner kind="error" title="Save failed" detail={error} /> : null}
        </div>
      </Modal>
      {isEdit && shareOpen ? (
        <SHR_ShareDialog plural="secrets" id={row.id} title={row.name}
          onClose={function () { setShareOpen(false); }} />
      ) : null}
    </>
  );
}

window.SEC_SecretModal = SEC_SecretModal;
