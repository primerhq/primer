/* global React, Btn */
// ============================================================================
// Secret references in credential fields (secret-references epic, Task 5).
//
// A credential field holds either a literal value or a reference to a named
// secret (${secret:NAME}). SR_SecretValue draws one field as whichever it is:
// a literal value in the field's own input (password or textarea) with a
// "Use a secret" button that opens a picker of the secrets the person may use
// (the secrets list they can see); a whole-value reference as a "secret: NAME"
// chip with "Use a value instead" to switch back and a "Change" to re-pick.
// The picker says its loading, error and empty states (empty links to
// Platform > Secrets). The caller draws a refused save's message under the
// field by passing it as `error` (matched on the RFC 7807 field and message).
//
// The picker reads the list every field shares: one useResource entry
// ("secrets:usable"), so a form with several credential fields issues one read.
// ============================================================================

// The model's name rule (primer/model/secret.py) as a whole-value reference:
// ${secret:NAME} and nothing else. A mixed literal-plus-placeholder is NOT a
// reference (it is served masked and stays a value here).
var SR_REF_RE = /^\$\{secret:([A-Za-z_][A-Za-z0-9_]{0,63})\}$/;

function SR_refName(value) {
  var m = SR_REF_RE.exec(String(value == null ? "" : value));
  return m ? m[1] : null;
}

function SR_refText(name) {
  return "${secret:" + name + "}";
}

// The secrets the person may use: the list their read serves (owned, shared or
// public; an admin every one). One shared cache entry across every field.
function SR_useSecrets() {
  var api = window.primerApi;
  return api.useResource("secrets:usable", function (signal) {
    return window.PR_fetchAllPages("/secrets", { signal: signal, apiFetch: api.apiFetch });
  }, { pollMs: 0 });
}

function SR_SecretPicker({ secrets, testid, onPick, onDone }) {
  var rows = (secrets.data && secrets.data.items) || [];
  var loading = !!secrets.loading && !secrets.data;
  var error = secrets.error && !secrets.data;
  return (
    <div className="sr-picker col" style={{ gap: 6, marginTop: 6, minWidth: 0 }} data-testid={testid + "-picker"}>
      {loading ? (
        <div className="muted text-sm" role="status" data-testid={testid + "-picker-loading"}>Loading secrets…</div>
      ) : null}
      {error ? (
        <div className="row" style={{ gap: 8 }} data-testid={testid + "-picker-error"}>
          <span className="field-help" role="alert">Could not load the secrets</span>
          <Btn size="sm" kind="ghost" data-testid={testid + "-picker-retry"} onClick={secrets.refetch}>Try again</Btn>
        </div>
      ) : null}
      {!loading && !error && rows.length === 0 ? (
        <div className="col" style={{ gap: 4 }} data-testid={testid + "-picker-empty"}>
          <span className="field-help">No usable secrets</span>
          <a href="#/platform:secrets" data-testid={testid + "-picker-manage"}>Manage secrets in Platform</a>
        </div>
      ) : null}
      {!loading && !error && rows.length > 0 ? (
        <div className="sr-picker-list col" style={{ gap: 4, maxWidth: 320 }} data-testid={testid + "-picker-list"}>
          {rows.map(function (row) {
            return (
              <button
                key={row.id}
                type="button"
                className="sr-picker-option"
                data-testid={testid + "-picker-" + row.name}
                onClick={function () { onPick(row.name); }}
              >
                <span className="mono">{row.name}</span>
                {row.description ? <span className="muted"> {row.description}</span> : null}
              </button>
            );
          })}
          <Btn size="sm" kind="ghost" data-testid={testid + "-picker-done"} onClick={onDone}>Done</Btn>
        </div>
      ) : null}
    </div>
  );
}

function SR_SecretValue(props) {
  var value = props.value;
  var onChange = props.onChange;
  var disabled = !!props.disabled;
  var testid = props.testid || "sr-secret";
  var ariaLabel = props.ariaLabel;
  var inputId = props.id;
  var secrets = SR_useSecrets();
  var name = SR_refName(value);
  var [open, setOpen] = React.useState(false);

  // The row's label names the input by id (FormField's wiring); the input's
  // own aria-label would shadow that name (name computation prefers
  // aria-label) and drop the label's wording - the amber "required" word
  // included - from assistive tech. A standalone field (no id, no label to
  // point at) keeps its aria-label. aria-* and required are the row's to
  // give (FormField ties the error and help lines to the input) and pass
  // through to the control, whatever state draws it.
  var labelled = !!inputId;
  var inputAria = {
    "aria-required": props["aria-required"],
    "aria-invalid": props["aria-invalid"],
    "aria-describedby": props["aria-describedby"],
  };

  var pick = function (picked) {
    onChange(SR_refText(picked));
    setOpen(false);
  };
  var useValue = function () {
    onChange("");
    setOpen(false);
  };

  var control;
  if (props.textarea) {
    control = (
      <textarea
        className="input mono"
        id={inputId}
        data-testid={testid}
        aria-label={labelled ? undefined : ariaLabel}
        value={value == null ? "" : String(value)}
        disabled={disabled}
        rows={props.rows || 3}
        placeholder={props.placeholder}
        onChange={function (e) { onChange(e.target.value); }}
        style={{ width: "100%" }}
        {...inputAria}
      />
    );
  } else {
    control = (
      <input
        className="input mono"
        id={inputId}
        data-testid={testid}
        aria-label={labelled ? undefined : ariaLabel}
        type={props.type || "password"}
        value={value == null ? "" : String(value)}
        disabled={disabled}
        placeholder={props.placeholder}
        autoComplete="off"
        required={props.required}
        onChange={function (e) { onChange(e.target.value); }}
        style={{ width: "100%" }}
        {...inputAria}
      />
    );
  }

  var body;
  if (name) {
    // A whole-value reference: the chip, with a way back to a value and a re-pick.
    body = (
      <div className="row" style={{ gap: 6, flexWrap: "wrap", alignItems: "center" }} data-testid={testid + "-chip"}>
        <span className="chip active sr-ref-chip" data-testid={testid + "-chip-name"}>secret: {name}</span>
        <Btn size="sm" kind="ghost" data-testid={testid + "-change"} disabled={disabled}
          onClick={function () { setOpen(!open); }}>Change</Btn>
        <Btn size="sm" kind="ghost" data-testid={testid + "-use-value"} disabled={disabled} onClick={useValue}>
          Use a value instead
        </Btn>
      </div>
    );
  } else {
    // A literal (or empty): the value input plus the switch to a reference.
    body = (
      <div className="col" style={{ gap: 6, minWidth: 0 }}>
        {control}
        <div>
          <Btn size="sm" kind="ghost" data-testid={testid + "-use-secret"} disabled={disabled}
            onClick={function () { setOpen(!open); }}>
            {open ? "Hide the secret picker" : "Use a secret"}
          </Btn>
        </div>
      </div>
    );
  }

  // While the chip is up the value input is unmounted, so the field's
  // accessible name moves to the chip's own group, named by the row's
  // label (FormField hands over its label id as labelledBy).
  return (
    <div
      className="sr-secret-value"
      data-testid={testid + "-root"}
      role={name && props.labelledBy ? "group" : undefined}
      aria-labelledby={name && props.labelledBy ? props.labelledBy : undefined}
    >
      {body}
      {open ? (
        <SR_SecretPicker secrets={secrets} testid={testid} onPick={pick} onDone={function () { setOpen(false); }} />
      ) : null}
      {props.error ? (
        <div className="field-help" role="alert" data-testid={testid + "-error"} style={{ color: "var(--red)" }}>
          {props.error}
        </div>
      ) : null}
    </div>
  );
}

window.SR_REF_RE = SR_REF_RE;
window.SR_refName = SR_refName;
window.SR_refText = SR_refText;
window.SR_useSecrets = SR_useSecrets;
window.SR_SecretPicker = SR_SecretPicker;
window.SR_SecretValue = SR_SecretValue;
