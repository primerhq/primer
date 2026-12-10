"""The Platform secrets page and its write-only value form (task 1.3).

Static pins over the wiring: the grammar, the page config and the script tag. The form itself
(secrets.jsx) runs in V8 on the mini_react hook runtime (the pattern of
tests/ui/test_auth_password_field_a11y.py): a create posts a plaintext value and no id (the
model autogenerates one, the name is the identity a ${secret:NAME} placeholder uses), an
update never pre-fills the value (a served row carries the mask, which the form does not
draw) and posts the served mask back when nothing was re-entered and the new plaintext
otherwise, a bad name is refused client-side, and the share button opens the shared share
dialog over the secrets access sub-resource. No render of the form ever shows a served
value: the only value-shaped strings it draws are the fingerprint and the help text.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from tests.ui._mini_react import mini_react_context, transpile

ROOT = Path(__file__).resolve().parents[2]
SECRETS = (ROOT / "ui" / "components" / "secrets.jsx").resolve()
PLAT = (ROOT / "ui" / "components" / "console" / "nv-platform.jsx").read_text(encoding="utf-8")
URLJS = (ROOT / "ui" / "foundation" / "shell-url.js").read_text(encoding="utf-8")
HTML = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")
CSS = (ROOT / "ui" / "styles.css").read_text(encoding="utf-8")

_ROW = {
    "id": "secret-abcd1234",
    "name": "deploy_key",
    "description": "Deploy key for the CI runner",
    "value": "***",
    "fingerprint": "e5bf47ca",
    "last_used_at": "2026-12-04T09:00:00Z",
}

# The globals secrets.jsx draws from (the kit's Modal/Btn/Banner and the shared share
# dialog), stubbed as host elements the test can read, and a primerApi that records the
# requests and toasts instead of making them. The wrapped createElement records every host
# element it is asked to draw, so a render is readable as a flat list.
_PRELUDE = r"""
window.primerApi = {
  apiFetch: function (method, path, body) {
    window.__calls.push({ method: method, path: path, body: body });
    return window.__next();
  },
  toastPush: function (t) { window.__toasts.push(t); },
  // The edit form's "rows that reference it" list reads through useResource; the
  // stub answers the test's table (REFS), so the section renders without a network.
  useResource: function (key, fetcher) { return { data: window.__refs, error: null, loading: false, refetch: function () {} }; },
};
window.__refs = [];
window.__calls = [];
window.__toasts = [];
window.__next = function () {
  return Promise.resolve({ id: "secret-abcd1234", name: "deploy_key", description: "Deploy key", value: "***", fingerprint: "e5bf47ca" });
};

window.Modal = function (props) {
  return React.createElement("div", { role: "dialog", className: "modal" },
    props.children,
    props.footer ? React.createElement("div", { className: "modal-f", "data-testid": "stub-modal-f" }, props.footer) : null);
};
window.Btn = function (props) {
  var p = { type: "button", className: props.kind || "btn", disabled: props.disabled };
  p.onClick = props.onClick;
  return React.createElement("button", p, props.children);
};
window.Banner = function (props) {
  return React.createElement("div", { className: "banner", role: "alert" }, (props.title || "") + " " + (props.detail || ""));
};
window.SHR_ShareDialog = function (props) {
  return React.createElement("div", { "data-testid": "share-dialog", "data-plural": props.plural, "data-id": props.id });
};

var ELS = [];
var __ce = React.createElement;
React.createElement = function (type, props) {
  var el = __ce.apply(null, arguments);
  if (typeof type === "string") {
    var text = Array.prototype.slice.call(arguments, 2).filter(function (c) { return typeof c === "string"; }).join("");
    ELS.push({ type: type, props: props || {}, text: text });
  }
  return el;
};
function __view() {
  return JSON.stringify(ELS.map(function (e) {
    var p = e.props;
    return {
      type: e.type, inputType: p.type, id: p.id, htmlFor: p.htmlFor, role: p.role,
      className: p.className, text: e.text, value: p.value, disabled: p.disabled,
      ariaLabel: p["aria-label"], ariaInvalid: p["aria-invalid"], describedBy: p["aria-describedby"],
      testid: p["data-testid"], plural: p["data-plural"], shareId: p["data-id"],
    };
  }));
}
function __draw() { ELS.length = 0; MR.rerender(); }
function __byId(id) { return ELS.filter(function (e) { return e.props.id === id; })[0]; }
function __button(label) {
  return ELS.filter(function (e) { return e.type === "button" && e.text === label; })[0];
}
"""

_FIELDS = (
    "type", "inputType", "id", "htmlFor", "role", "className", "text", "value",
    "disabled", "ariaLabel", "ariaInvalid", "describedBy", "testid", "plural", "shareId",
)


@pytest.fixture(scope="module")
def code() -> str:
    return transpile(SECRETS)


def _mount(ctx, row: str) -> None:
    ctx.eval(
        f"MR.mount(window.SEC_SecretModal, {{ row: {row}, onClose: function () {{}}, onSaved: function () {{}} }}); __draw();"
    )


def _view(ctx) -> list[dict]:
    return [{k: e.get(k) for k in _FIELDS} for e in json.loads(ctx.eval("__view()"))]


def test_the_page_is_wired_into_the_console() -> None:
    # The grammar admits the nav (held to NV_PLAT_GROUPS by test_console_platform.py).
    block = re.search(r'platform: \[([\s\S]*?)\]', URLJS)
    assert block and "secrets" in re.findall(r'"([a-z]+)"', block.group(1))
    # The page config with the form the sweep table names, and its del path.
    pages = PLAT.split("var NV_PLAT_PAGES = {", 1)[1].split("\n};", 1)[0]
    assert "secrets: {" in pages and 'createLabel: "+ Secret"' in pages
    assert '"/secrets/" + encodeURIComponent(row.id)' in pages
    # The modal host, and the script tag that loads the form (after the share dialog it opens).
    assert 'modal.kind === "secret"' in PLAT and "NV_SecretModalHost" in PLAT
    assert "window.SEC_SecretModal = SEC_SecretModal;" in (ROOT / "ui" / "components" / "secrets.jsx").read_text(encoding="utf-8")
    assert HTML.index('src="components/secrets.jsx"') > HTML.index('src="components/shared/share-dialog.jsx"')


def test_a_create_never_prefills_and_posts_a_plaintext_value_and_no_id(code) -> None:
    ctx = mini_react_context(code, _PRELUDE)
    try:
        _mount(ctx, "null")
        view = _view(ctx)
        by_id = {e["id"]: e for e in view if e["id"]}
        # A create form: name, description and a password value, all empty, every input
        # named by a label that points at its id.
        assert by_id["sec-name"]["value"] == ""
        assert by_id["sec-description"]["value"] == ""
        assert by_id["sec-value"]["value"] == "" and by_id["sec-value"]["inputType"] == "password"
        labels = {e["htmlFor"]: e["text"] for e in view if e["type"] == "label" and e["htmlFor"]}
        assert labels == {"sec-name": "Name", "sec-description": "Description", "sec-value": "Value"}

        ctx.eval("__byId('sec-name').props.onChange({ target: { value: 'deploy_key' } }); __draw();")
        ctx.eval("__byId('sec-value').props.onChange({ target: { value: 's3cr3t-value-42' } }); __draw();")
        ctx.eval("__button('Create').props.onClick(); __draw();")
        calls = json.loads(ctx.eval("JSON.stringify(window.__calls)"))
        assert len(calls) == 1
        assert calls[0]["method"] == "POST" and calls[0]["path"] == "/secrets"
        # No id: the model autogenerates one; the name is the identity a placeholder uses.
        assert calls[0]["body"] == {"name": "deploy_key", "description": "", "value": "s3cr3t-value-42"}
        # The toast names the secret, never the value.
        toasts = json.loads(ctx.eval("JSON.stringify(window.__toasts)"))
        assert [t["title"] for t in toasts] == ["Secret created"]
        assert all("s3cr3t-value-42" not in str(t) for t in toasts)
    finally:
        ctx.close()


def test_a_create_without_a_value_is_refused_locally(code) -> None:
    ctx = mini_react_context(code, _PRELUDE)
    try:
        _mount(ctx, "null")
        ctx.eval("__byId('sec-name').props.onChange({ target: { value: 'deploy_key' } }); __draw();")
        view = _view(ctx)
        create = [e for e in view if e["type"] == "button" and e["text"] == "Create"]
        assert len(create) == 1 and create[0]["disabled"], "the create is not offerable without a value"
        assert json.loads(ctx.eval("JSON.stringify(window.__calls)")) == []
    finally:
        ctx.close()


def test_a_bad_name_is_refused_locally_and_tied_to_its_input(code) -> None:
    ctx = mini_react_context(code, _PRELUDE)
    try:
        _mount(ctx, "null")
        ctx.eval("__byId('sec-name').props.onChange({ target: { value: 'bad name' } }); __draw();")
        ctx.eval("__byId('sec-value').props.onChange({ target: { value: 'v' } }); __draw();")
        ctx.eval("__button('Create').props.onClick(); __draw();")
        assert json.loads(ctx.eval("JSON.stringify(window.__calls)")) == [], "no request for a name the model would refuse"
        view = _view(ctx)
        errs = [e for e in view if e["role"] == "alert" and "start with a letter" in e["text"]]
        assert len(errs) == 1, "the refusal is announced"
        by_id = {e["id"]: e for e in view if e["id"]}
        assert by_id["sec-name"]["ariaInvalid"] == "true" and by_id["sec-name"]["describedBy"] == errs[0]["id"]
    finally:
        ctx.close()


def test_an_update_never_prefills_the_value_and_names_the_fingerprint(code) -> None:
    ctx = mini_react_context(code, _PRELUDE)
    try:
        _mount(ctx, json.dumps(_ROW))
        view = _view(ctx)
        by_id = {e["id"]: e for e in view if e["id"]}
        # The value is a password field that starts empty (a served row's value is the
        # mask, which the form never draws), while the description is pre-filled.
        assert by_id["sec-value"]["inputType"] == "password" and by_id["sec-value"]["value"] == ""
        assert by_id["sec-description"]["value"] == _ROW["description"]
        # The served forms of the value: the fingerprint and the last resolution.
        texts = " ".join(e["text"] or "" for e in view)
        assert _ROW["fingerprint"] in texts and _ROW["last_used_at"] in texts
        # The mask the row carries is never drawn either (it is posted back, not shown).
        assert "***" not in texts
    finally:
        ctx.close()


def test_an_update_with_nothing_reentered_posts_the_mask_back(code) -> None:
    ctx = mini_react_context(code, _PRELUDE)
    try:
        _mount(ctx, json.dumps(_ROW))
        ctx.eval("__button('Save').props.onClick(); __draw();")
        calls = json.loads(ctx.eval("JSON.stringify(window.__calls)"))
        assert len(calls) == 1
        assert calls[0]["method"] == "PUT" and calls[0]["path"] == "/secrets/secret-abcd1234"
        body = calls[0]["body"]
        assert body["value"] == "***", "nothing re-entered: the served mask rides back and the stored value is kept"
        assert body["fingerprint"] == _ROW["fingerprint"]
        assert body["name"] == _ROW["name"]
        toasts = json.loads(ctx.eval("JSON.stringify(window.__toasts)"))
        assert [t["title"] for t in toasts] == ["Secret updated"]
    finally:
        ctx.close()


def test_an_update_with_a_new_value_posts_the_plaintext(code) -> None:
    ctx = mini_react_context(code, _PRELUDE)
    try:
        _mount(ctx, json.dumps(_ROW))
        ctx.eval("__byId('sec-value').props.onChange({ target: { value: 'rotated-value-77' } }); __draw();")
        ctx.eval("__button('Save').props.onClick(); __draw();")
        calls = json.loads(ctx.eval("JSON.stringify(window.__calls)"))
        assert len(calls) == 1
        assert calls[0]["body"]["value"] == "rotated-value-77", "a re-entered value is posted in plaintext for the server to seal"
    finally:
        ctx.close()


def test_the_share_button_opens_the_shared_dialog_over_secrets(code) -> None:
    ctx = mini_react_context(code, _PRELUDE)
    try:
        _mount(ctx, json.dumps(_ROW))
        assert [e for e in _view(ctx) if e["testid"] == "share-dialog"] == [], "no dialog before the click"
        ctx.eval("__button('Share').props.onClick(); __draw();")
        dialogs = [e for e in _view(ctx) if e["testid"] == "share-dialog"]
        assert len(dialogs) == 1
        assert dialogs[0]["plural"] == "secrets" and dialogs[0]["shareId"] == _ROW["id"]
    finally:
        ctx.close()


def test_the_edit_form_lists_the_rows_that_reference_the_secret(code) -> None:
    """The references read (spec 5.6): a secret an update form draws names the rows that use it; an unused one says so."""
    ctx = mini_react_context(code, _PRELUDE)
    try:
        _mount(ctx, json.dumps(_ROW))
        texts = " ".join(e["text"] or "" for e in _view(ctx))
        assert "Used by" in texts
        assert "Nothing references this secret yet" in texts

        ctx.eval(
            "window.__refs = [{ kind: 'web_fetch_providers', id: 'wfp-1', field: 'config.api_key' }]; __draw();"
        )
        view = _view(ctx)
        lines = [e for e in view if e["testid"] == "sec-ref-web_fetch_providers"]
        assert len(lines) == 1
        assert "web_fetch_providers" in lines[0]["text"] and "config.api_key" in lines[0]["text"]
        assert "Nothing references this secret yet" not in " ".join(e["text"] or "" for e in view)
    finally:
        ctx.close()


def _form_views(ctx) -> tuple[dict, list[dict]]:
    """The mounted form, by class (the wrapper the fields ride) and the full flat view."""
    view = _view(ctx)
    by_class = {}
    for e in view:
        for c in (e.get("className") or "").split():
            by_class.setdefault(c, []).append(e)
    return by_class, view


def test_the_form_fields_ride_the_full_width_form_language(code) -> None:
    """The dialog's inputs used to be shrink-wrapped to their placeholder: the form is not mounted inside
    the console overlay's wrapper, so it carried the nv-legacy-host class on its own body - the same
    .field/.input rules every other legacy form gets (label above, control stretched, help under)."""
    rule = re.search(r"\.nv-legacy-host \.field[^{]*\.input\s*\{([^}]*)\}", CSS)
    assert rule and "width: 100%" in rule.group(1), "the wrapper's input rule is the one that stretches the control"
    for row in (json.dumps(_ROW), "null"):
        ctx = mini_react_context(code, _PRELUDE)
        try:
            _mount(ctx, row)
            by_class, view = _form_views(ctx)
            assert "nv-legacy-host" in by_class, "the dialog body carries the wrapper class"
            body = by_class["nv-legacy-host"][0]
            assert "col" in body["className"].split(), "the body's own layout is kept"
            inputs = [e for e in view if e["type"] == "input"]
            assert [e["id"] for e in inputs] == (
                ["sec-name", "sec-description", "sec-value"] if row == "null" else ["sec-description", "sec-value"]
            )
            assert all("input" in (e.get("className") or "").split() for e in inputs)
            fields = by_class["field"]
            # three .field sections either way: the create form's Name, Description and Value;
            # the edit form's Description, Value and the Used by section.
            assert len(fields) == 3, "one .field per section, the create form's Name included"
        finally:
            ctx.close()


def test_the_used_by_section_sits_like_the_other_form_sections(code) -> None:
    """The heading and its content used to float under a loose section title: the section now uses the
    same .field/.field-label structure as the Name, Description and Value sections above it."""
    ctx = mini_react_context(code, _PRELUDE)
    try:
        _mount(ctx, json.dumps(_ROW))
        by_class, view = _form_views(ctx)
        assert "sec-refs" in by_class, "the section is one of the form's fields"
        assert "pk-section-title" not in by_class, "no loose section title of its own"
        heading = [e for e in view if e["text"] == "Used by"]
        assert len(heading) == 1 and "field-label" in heading[0]["className"].split()
        content = [e for e in view if e["testid"] == "sec-refs-empty"]
        assert len(content) == 1 and "field-help" in content[0]["className"].split()
    finally:
        ctx.close()


def test_the_footer_is_the_modals_own_with_share_on_the_left(code) -> None:
    """The buttons sat inside the scrollable body (Share far left, the row space-between): the other
    platform form dialogs hand their footer to the Modal, which draws it as the bordered .modal-f
    with the verbs on the left and the actions on the right."""
    ctx = mini_react_context(code, _PRELUDE)
    try:
        _mount(ctx, json.dumps(_ROW))
        by_class, view = _form_views(ctx)
        assert "modal-f" in by_class, "the footer is the Modal's own, not a row in the body"
        assert [e["text"] for e in by_class.get("row", [])] == [], "no leftover footer row in the body"
        for c in ("pk-foot", "pk-foot-left", "pk-foot-right"):
            assert c in by_class, "the kit's footer groups"
        buttons = {e["text"]: e for e in view if e["type"] == "button"}
        assert set(buttons) >= {"Share", "Cancel", "Save"}
        assert buttons["Share"]["className"] == "ghost"
        # The create form carries no Share: its footer is the actions only.
        ctx2 = mini_react_context(code, _PRELUDE)
        try:
            _mount(ctx2, "null")
            view2 = _view(ctx2)
            assert "modal-f" in [e.get("className") for e in view2]
            assert "Share" not in [e["text"] for e in view2 if e["type"] == "button"], "no verbs on the create form's left"
        finally:
            ctx2.close()
    finally:
        ctx.close()
