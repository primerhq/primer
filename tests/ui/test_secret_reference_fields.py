"""A credential field picks a secret (secret references, Task 5).

The shared secret-or-value control (``window.SR_SecretValue``) and the real provider form
(``PC_ProviderForm``) run in V8 on the register harness: the ``_types`` map is what the route
serves, the secrets list is what ``GET /secrets`` would serve (access-scoped server-side), and
a refused save is the server's own RFC 7807 422 shape (matched on the field and the message).
"""

from __future__ import annotations

import json

import pytest

from tests.ui._register_harness import base_code, context, js, settle, types_of

FRAME = r"""
var DRAFTS = [], SUBMITTED = [], CANCELLED = 0;
var ON_SUBMIT = function (body) { SUBMITTED.push(JSON.parse(JSON.stringify(body))); return Promise.resolve(); };
function frameFn(parts) {
  return el("div", { "data-testid": "frame" },
    el("div", { "data-testid": "frame-body" }, parts.body),
    el("div", { "data-testid": "frame-right" }, parts.footerRight),
    parts.error ? el("div", { "data-testid": "frame-error" }, parts.error) : null);
}
function FormHost(props) {
  var s = React.useState(props.value || {});
  return el(PC_ProviderForm, Object.assign({
    onChange: function (next) { DRAFTS.push(next); s[1](next); },
    onSubmit: function (body) { return ON_SUBMIT(body); },
    onCancel: function () { CANCELLED += 1; },
    frame: frameFn,
  }, props, { value: s[0] }));
}
function mountFramed(props) { MR.mount(FormHost, props); }
function serveSecrets(names) {
  var items = names.map(function (n, i) { return { id: "secret-" + (i + 1), name: n, description: i ? "" : "the key the server uses" }; });
  serve("secrets:usable", { items: items });
  MR.rerender();
}
"""


def _envelope(status: int, title: str, **extensions) -> str:
    return json.dumps({"status": status, "title": title, "type": "about:blank", "extensions": extensions})


def _mount_jina(ctx, draft: dict) -> None:
    """The web fetch form in the frame, kind jina: one config field, the password ``api_key``."""
    ctx.eval(
        "mountFramed({ plural: 'web_fetch_providers', classKey: 'web_fetch', kindSelect: true, canTest: false,"
        " submitLabel: 'Register', editing: false, value: " + json.dumps(draft) + " });"
    )
    ctx.eval("serve(PC_typesKey('web_fetch_providers'), " + json.dumps(types_of("web_fetch_providers")) + "); MR.rerender();")


@pytest.fixture(scope="module")
def code() -> str:
    return base_code()


@pytest.fixture
def ctx(code):
    c = context(code)
    c.eval(FRAME)
    try:
        yield c
    finally:
        c.close()


def test_a_reference_served_on_edit_loads_as_the_chip(ctx) -> None:
    """Task 3 serves a stored reference unmasked as ${secret:NAME}; the field draws it as the chip on load."""
    _mount_jina(ctx, {"id": "jf", "provider": "jina", "config": {"api_key": "${secret:jina_key}"}})
    ctx.eval("serveSecrets(['jina_key'])")
    chip = js(ctx, "textOf(MR.find('pc-field:api_key-chip'))")
    assert "secret: jina_key" in chip
    assert ctx.eval("MR.find('pc-field:api_key') === null") is True, "no value input while the chip is up"
    for testid in ("pc-field:api_key-change", "pc-field:api_key-use-value"):
        assert ctx.eval(f"MR.find({json.dumps(testid)}) !== null"), testid


def test_the_picker_lists_the_usable_secrets_and_writes_the_reference(ctx) -> None:
    _mount_jina(ctx, {"id": "jf", "provider": "jina"})
    ctx.eval("serveSecrets(['jina_key', 'other_key'])")
    # A literal (or empty) value: the value input plus the switch to a reference.
    assert ctx.eval("MR.find('pc-field:api_key') !== null") is True
    assert ctx.eval("MR.find('pc-field:api_key-use-secret') !== null") is True
    assert ctx.eval("MR.find('pc-field:api_key-picker') === null") is True, "the picker is closed at rest"

    ctx.eval("MR.click('pc-field:api_key-use-secret')")
    assert ctx.eval("MR.find('pc-field:api_key-picker-list') !== null") is True
    assert ctx.eval("MR.find('pc-field:api_key-picker-jina_key') !== null") is True
    assert ctx.eval("MR.find('pc-field:api_key-picker-other_key') !== null") is True

    ctx.eval("MR.click('pc-field:api_key-picker-jina_key')")
    chip = js(ctx, "textOf(MR.find('pc-field:api_key-chip'))")
    assert "secret: jina_key" in chip
    assert ctx.eval("MR.find('pc-field:api_key') === null") is True
    assert ctx.eval("MR.find('pc-field:api_key-picker') === null") is True, "the picker closes after a pick"

    # The pick wrote the reference text into the draft: a submit sends it.
    ctx.eval("MR.click('provider-form-save')")
    settle(ctx)
    sent = js(ctx, "SUBMITTED")
    assert sent and sent[0]["config"]["api_key"] == "${secret:jina_key}"


def test_switching_back_offers_the_value_input_again(ctx) -> None:
    _mount_jina(ctx, {"id": "jf", "provider": "jina", "config": {"api_key": "${secret:jina_key}"}})
    ctx.eval("serveSecrets(['jina_key'])")
    ctx.eval("MR.click('pc-field:api_key-use-value')")
    node = js(ctx, "MR.find('pc-field:api_key') && { value: MR.find('pc-field:api_key').props.value }")
    assert node == {"value": ""}, "the reference is dropped, not left half-erased"
    assert ctx.eval("MR.find('pc-field:api_key-use-secret') !== null") is True


def test_the_picker_says_loading_error_and_empty(ctx) -> None:
    """The picker's three states: loading (no answer yet), error (a retry), empty (a link to Platform > Secrets)."""
    ctx.eval("MR.mount(window.SR_SecretValue, { testid: 'sr-t', value: '', onChange: function () {} })")
    ctx.eval("MR.click('sr-t-use-secret')")
    # No secrets list answered yet: the loading state.
    assert "Loading" in js(ctx, "textOf(MR.find('sr-t-picker-loading'))")

    ctx.eval("fail('secrets:usable', " + _envelope(500, "Internal Server Error") + "); MR.rerender();")
    assert js(ctx, "textOf(MR.find('sr-t-picker-error'))")
    ctx.eval("MR.click('sr-t-picker-retry')")

    ctx.eval("serve('secrets:usable', { items: [] }); MR.rerender();")
    assert "No usable secrets" in js(ctx, "textOf(MR.find('sr-t-picker-empty'))")
    link = js(ctx, "MR.find('sr-t-picker-manage').props.href")
    assert link == "#/platform:secrets"


def test_a_refused_save_is_said_under_the_field_that_was_refused(ctx) -> None:
    """The 422 refusal (secret_not_usable) is matched on the RFC 7807 field and shown under that field."""
    _mount_jina(ctx, {"id": "jf", "provider": "jina", "config": {"api_key": "${secret:hidden_one}"}})
    ctx.eval("serveSecrets([])")
    ctx.eval(
        "ON_SUBMIT = function (body) { return refuse(" + _envelope(
            422, "Validation Error", code="secret_not_usable",
            errors=[{"loc": ["body", "config", "api_key"], "msg": "you may not use the secret hidden_one"}],
        ) + "); };"
    )
    ctx.eval("MR.click('provider-form-save')")
    settle(ctx)
    field_error = js(ctx, "textOf(MR.find('pc-field:api_key-error'))")
    assert "hidden_one" in field_error
    # The banner says it too (the form's own save refusal), not instead of the field.
    assert "hidden_one" in js(ctx, "textOf(MR.find('frame-error'))")


def test_a_refusal_that_names_another_field_is_not_shown_under_this_one(ctx) -> None:
    _mount_jina(ctx, {"id": "jf", "provider": "jina", "config": {"api_key": "${secret:ok_key}"}})
    ctx.eval("serveSecrets(['ok_key'])")
    ctx.eval(
        "ON_SUBMIT = function (body) { return refuse(" + _envelope(
            422, "Validation Error",
            errors=[{"loc": ["body", "id"], "msg": "the id already exists"}],
        ) + "); };"
    )
    ctx.eval("MR.click('provider-form-save')")
    settle(ctx)
    assert ctx.eval("MR.find('pc-field:api_key-error') === null") is True
    assert "already exists" in js(ctx, "textOf(MR.find('frame-error'))")


def test_the_switch_stays_when_the_layout_is_the_phone_one(ctx) -> None:
    """No viewport hides the switch: the control is a column (the chip row wraps), so the phone layout keeps it."""
    _mount_jina(ctx, {"id": "jf", "provider": "jina", "config": {"api_key": "${secret:jina_key}"}})
    ctx.eval("serveSecrets(['jina_key'])")
    root = js(ctx, "MR.find('pc-field:api_key-root')")
    assert root is not None
    # The chip row wraps (flexWrap), so the switch buttons stay reachable on a narrow line.
    chip_row = js(ctx, "ALL('pc-field:api_key-root').filter(function (n) { return n.props && n.props['data-testid'] === 'pc-field:api_key-chip'; })[0]")
    assert chip_row["props"]["style"]["flexWrap"] == "wrap"
