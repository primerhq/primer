"""The workspace's Settings > Config tab shows its purpose and a Kept or Throwaway marker, both editable through
``PATCH /v1/workspaces/{workspace_id}`` (workspaces-as-pets design 3.2).

``WS_ConfigTab`` gains a ``purpose`` row and a ``retention`` row beside ``name``, each with an Edit button that opens
``WS_WorkspaceDetailsModal`` (purpose textarea + a Kept checkbox). A save sends both fields together and refetches the
row and the rail's workspace list, the same ``nv-workspaces``/``workspace-detail:<id>`` keys the rename modal
invalidates.

The real ``shared.jsx`` (``Modal``, ``Btn``) and ``workspaces.jsx`` run here on the hook runtime
(``tests/ui/_register_harness.py``), with the network and ``useMutation`` stubbed.
"""

from __future__ import annotations

import json

import pytest

from tests.ui._register_harness import COMPONENTS, base_code, context, js, settle, transpiled
from tests.ui._wt_envelopes import envelope

WORKSPACES_FILE = COMPONENTS / "workspaces.jsx"

STUBS = r"""
var REFETCHED = 0, INVALIDATES = [];
window.primerApi.useMutation = function (fn, opts) {
  var state = React.useState(false);
  var inv = JSON.stringify((opts && opts.invalidates) || []);
  if (INVALIDATES.indexOf(inv) < 0) INVALIDATES.push(inv);
  return {
    mutate: function (arg) {
      state[1](true);
      var p = fn(arg).then(function (answer) {
        state[1](false);
        if (opts && opts.onSuccess) opts.onSuccess(answer);
        return answer;
      }, function (err) {
        state[1](false);
        if (opts && opts.onError) opts.onError(err);
        throw err;
      });
      p.catch(function () {});
      return p;
    },
    loading: state[0]
  };
};
function ws(row) { return { data: row, loading: false, error: null, refetch: function () { REFETCHED += 1; } }; }
function value(testid) { var n = MR.find(testid); return n ? n.props.value : null; }
"""

ROW = {
    "id": "ws-1", "name": "Primer", "template_id": "local-default", "provider_id": "local",
    "created_at": "2026-10-20T10:00:00Z", "purpose": None, "retention": "throwaway",
}


@pytest.fixture(scope="module")
def code() -> str:
    return base_code() + "\n" + transpiled(WORKSPACES_FILE)


@pytest.fixture
def ctx(code: str):
    c = context(code)
    c.eval(STUBS)
    try:
        yield c
    finally:
        c.close()


def _mount(ctx, row: dict) -> None:
    ctx.eval(f"MR.mount(window.WS_ConfigTab, {{ wid: {json.dumps(row['id'])}, ws: ws({json.dumps(row)}), pushToast: window.primerApi.toastPush }});")


def test_the_config_tab_shows_no_purpose_set_and_throwaway_by_default(ctx):
    _mount(ctx, ROW)
    assert ctx.eval("textOf(MR.find('ws-config-purpose'))").startswith("No purpose set")
    assert ctx.eval("textOf(MR.find('ws-config-retention'))") == "Throwaway"
    assert ctx.eval("MR.find('ws-details-purpose') === null"), "the edit dialog opens on the button only"


def test_the_config_tab_shows_a_set_purpose_and_kept(ctx):
    _mount(ctx, {**ROW, "purpose": "Investing research", "retention": "kept"})
    assert ctx.eval("textOf(MR.find('ws-config-purpose'))").startswith("Investing research")
    assert ctx.eval("textOf(MR.find('ws-config-retention'))") == "Kept"


def test_edit_sends_the_patch_and_refreshes_the_row_and_the_rail(ctx):
    _mount(ctx, ROW)
    ctx.eval("press('ws-config-edit-details');")
    assert js(ctx, "value('ws-details-purpose')") == ""
    assert js(ctx, "MR.find('ws-details-kept').props.checked") is False
    ctx.eval("setValue('ws-details-purpose', 'Investing research'); setValue('ws-details-kept', true); press('ws-details-save');")
    settle(ctx)
    assert [(c["method"], c["path"], c["body"]) for c in js(ctx, "CALLS")] == [
        ("PATCH", "/workspaces/ws-1", {"purpose": "Investing research", "retention": "kept"})
    ]
    assert js(ctx, "REFETCHED") == 1
    assert ctx.eval("MR.find('ws-details-purpose') === null"), "the dialog closed"
    assert js(ctx, "TOASTS")[0]["title"] == "Workspace updated"
    invalidated = [json.loads(i) for i in js(ctx, "INVALIDATES")]
    assert any("nv-workspaces" in i and "workspace-detail:ws-1" in i for i in invalidated), invalidated


def test_clearing_purpose_sends_an_empty_string(ctx):
    _mount(ctx, {**ROW, "purpose": "Old purpose"})
    ctx.eval("press('ws-config-edit-details'); setValue('ws-details-purpose', ''); press('ws-details-save');")
    settle(ctx)
    assert [(c["method"], c["path"], c["body"]) for c in js(ctx, "CALLS")] == [
        ("PATCH", "/workspaces/ws-1", {"purpose": "", "retention": "throwaway"})
    ]


def test_save_is_busy_not_disabled_while_the_request_is_out(ctx):
    _mount(ctx, ROW)
    ctx.eval("press('ws-config-edit-details'); HANDLER = function () { return new Promise(function () {}); }; press('ws-details-save');")
    settle(ctx)
    save = js(ctx, "nativeButton('ws-details-save').props")
    assert save.get("aria-busy") == "true" and not save.get("disabled")
    cancel = js(ctx, "nativeButton('ws-details-cancel').props")
    assert cancel.get("aria-disabled") == "true" and not cancel.get("disabled")


def test_a_refused_edit_keeps_the_dialog_open_and_says_why(ctx):
    status, env = envelope("PATCH", "/v1/workspaces/ws-1", {"purpose": "x" * 501, "retention": "throwaway"})
    assert status == 422
    _mount(ctx, ROW)
    ctx.eval("var ENV = " + json.dumps(env) + "; HANDLER = function () { return refuse(ENV); };")
    ctx.eval("press('ws-config-edit-details'); setValue('ws-details-purpose', 'x'); press('ws-details-save');")
    settle(ctx)
    assert ctx.eval("!!MR.find('ws-details-purpose')") and js(ctx, "REFETCHED") == 0
    toast = js(ctx, "TOASTS")[0]
    assert toast["kind"] == "error" and toast["title"] == "Update failed"
    assert toast["detail"] == js(ctx, "window.primerApi.readRefusal(new window.primerApi.ApiError(ENV)).message")
