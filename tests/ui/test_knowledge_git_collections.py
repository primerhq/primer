"""Task 2.3 console (ruling 6): git-backed collections.

``KN_NewCollectionModal`` gains a "From a git repository" mode (url, branch, folder,
files, secret id, refresh period, writable, push mode) that POSTs a ``source`` with
the create body (the first sync runs server-side: a failing one still creates the
row and the modal toasts the failure); ``KN_SourcePanel`` draws the repository and
the last sync (commit, when, status, a failure's message) with a Fetch now that
runs ``POST /collections/{id}/sync``, and on a writable source the pending changes
plus the Push (``POST /collections/{id}/push`` with a commit message). The document
writes of a read-only git collection stay drawn but disabled (the server refuses
them) through ``KN_writeGates``'s new read-only-git input.
"""
from __future__ import annotations

import json

from tests.ui._mini_react import ROOT, mini_react_context, transpile

KNOWLEDGE_PATH = ROOT / "ui" / "components" / "knowledge.jsx"

PRELUDE = r"""
var TOASTS = [], CREATED = [], PENDING = [], CHANGED = 0, COL = null;
var Modal = function (p) { return React.createElement("div", {className: "modal", "data-testid": "kn-modal"}, p.children); };
var Btn = function (p) {
  return React.createElement("button", {type: "button", "data-testid": p["data-testid"], disabled: p.disabled, onClick: p.onClick}, p.children);
};
var Icon = function (p) { return React.createElement("i", {name: p.name}); };
var StatusPill = function (p) { return React.createElement("span", {status: p.status}, p.status); };
var relativeTime = function (sec) { return sec + "s ago"; };
window.primerApi = {
  apiFetch: function (m, p, body) {
    return new Promise(function (resolve, reject) { PENDING.push({m: m, p: p, body: body, resolve: resolve, reject: reject}); });
  },
  readRefusal: function (e, m) { return { message: (e && e.detail) || (e && e.message) || "refused" }; },
};
function mountCreate(onCreate) {
  MR.mount(KN_NewCollectionModal, {
    pushToast: function (t) { TOASTS.push(t); },
    onClose: function () {},
    onCreate: onCreate || function (row) { CREATED.push(row); },
  });
}
function mountPanel(cid, collection) {
  CHANGED = 0;
  COL = collection;
  MR.mount(KN_SourcePanel, {
    cid: cid,
    collection: collection,
    pushToast: function (t) { TOASTS.push(t); },
    onChanged: function () { CHANGED++; },
  });
}
function settlePanel() {
  // The panel's mount refetch (GET /collections/{cid}) answers the opened row:
  // the facts under test stay the prop's.
  if (PENDING.length) { PENDING[0].resolve(COL); }
  MR.settle();
}
"""


def _ctx():
    return mini_react_context(transpile(KNOWLEDGE_PATH), PRELUDE)


def _resolve(ctx, index: int, payload) -> None:
    ctx.eval(f"PENDING[{index}].resolve({json.dumps(payload)}); MR.settle();")


def _reject(ctx, index: int, payload) -> None:
    ctx.eval(f"PENDING[{index}].reject({json.dumps(payload)}); MR.settle();")


def _toasts(ctx) -> list:
    return json.loads(ctx.eval("JSON.stringify(TOASTS)"))


# ---------------------------------------------------------------------------
# create form
# ---------------------------------------------------------------------------


def test_create_empty_sends_no_source():
    ctx = _ctx()
    try:
        ctx.eval("mountCreate();")
        ctx.eval("MR.find('kn-create-description').props.onChange({target:{value:'kb'}}); MR.settle();")
        ctx.eval("MR.click('kn-create-submit');")
        assert ctx.eval("PENDING.length") == 1
        body = json.loads(ctx.eval("JSON.stringify(PENDING[0].body)"))
        assert body == {"description": "kb"}, body
        _resolve(ctx, 0, {"id": "kb"})
        assert ctx.eval("CREATED.length") == 1
        toasts = _toasts(ctx)
        assert toasts[0]["kind"] == "success" and toasts[0]["title"] == "Collection created", toasts
    finally:
        ctx.close()


def test_create_git_mode_sends_the_source():
    ctx = _ctx()
    try:
        ctx.eval("mountCreate();")
        ctx.eval("MR.click('kn-create-mode-git'); MR.settle();")
        ctx.eval("MR.find('kn-create-description').props.onChange({target:{value:'repo kb'}}); MR.settle();")
        ctx.eval("MR.find('kn-create-url').props.onChange({target:{value:'https://x.example/acme/wiki.git'}}); MR.settle();")
        ctx.eval("MR.find('kn-create-branch').props.onChange({target:{value:'main'}}); MR.settle();")
        ctx.eval("MR.find('kn-create-folder').props.onChange({target:{value:'docs/'}}); MR.settle();")
        ctx.eval("MR.find('kn-create-files').props.onChange({target:{value:'**/*.md, notes/*.txt'}}); MR.settle();")
        ctx.eval("MR.find('kn-create-secret').props.onChange({target:{value:'gh-token'}}); MR.settle();")
        ctx.eval("MR.find('kn-create-refresh').props.onChange({target:{value:'30'}}); MR.settle();")
        ctx.eval("MR.find('kn-create-writable').props.onChange({target:{checked:true}}); MR.settle();")
        ctx.eval("MR.click('kn-create-push-pr'); MR.settle();")
        ctx.eval("MR.click('kn-create-submit');")
        body = json.loads(ctx.eval("JSON.stringify(PENDING[0].body)"))
        assert body["source"] == {
            "kind": "git",
            "url": "https://x.example/acme/wiki.git",
            "include": ["**/*.md", "notes/*.txt"],
            "writable": True,
            "branch": "main",
            "subdir": "docs/",
            "secret_id": "gh-token",
            "refresh_minutes": 30,
            "push_mode": "pull_request",
        }, body
        _resolve(ctx, 0, {"id": "repo-kb"})
        assert ctx.eval("CREATED.length") == 1
    finally:
        ctx.close()


def test_create_git_mode_requires_a_url():
    ctx = _ctx()
    try:
        ctx.eval("mountCreate();")
        ctx.eval("MR.find('kn-create-description').props.onChange({target:{value:'kb'}}); MR.settle();")
        ctx.eval("MR.click('kn-create-mode-git'); MR.settle();")
        assert ctx.eval("MR.find('kn-create-submit').props.disabled") is True
        ctx.eval("MR.find('kn-create-url').props.onChange({target:{value:'https://x.example/a.git'}}); MR.settle();")
        assert ctx.eval("MR.find('kn-create-submit').props.disabled") is False
    finally:
        ctx.close()


def test_create_failing_first_sync_toasts_but_still_opens():
    ctx = _ctx()
    try:
        ctx.eval("mountCreate();")
        ctx.eval("MR.click('kn-create-mode-git'); MR.settle();")
        ctx.eval("MR.find('kn-create-description').props.onChange({target:{value:'kb'}}); MR.settle();")
        ctx.eval("MR.find('kn-create-url').props.onChange({target:{value:'https://x.example/broken.git'}}); MR.settle();")
        ctx.eval("MR.click('kn-create-submit');")
        _resolve(ctx, 0, {
            "id": "kb",
            "source": {"state": {"status": "error", "error": "fatal: repository not found"}},
        })
        assert ctx.eval("CREATED.length") == 1, "a failing first sync still opens the collection"
        toasts = _toasts(ctx)
        assert toasts[0]["title"] == "Collection created", toasts
        assert toasts[1]["kind"] == "error" and toasts[1]["title"] == "First sync failed", toasts
        assert "repository not found" in toasts[1]["detail"], toasts
    finally:
        ctx.close()


def test_create_error_toasts_and_does_not_open():
    ctx = _ctx()
    try:
        ctx.eval("mountCreate();")
        ctx.eval("MR.find('kn-create-description').props.onChange({target:{value:'kb'}}); MR.settle();")
        ctx.eval("MR.click('kn-create-submit');")
        _reject(ctx, 0, {"detail": "taken"})
        assert ctx.eval("CREATED.length") == 0
        toasts = _toasts(ctx)
        assert toasts[-1]["kind"] == "error" and toasts[-1]["title"] == "Create failed", toasts
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# source panel
# ---------------------------------------------------------------------------


def test_source_panel_draws_the_facts_and_hides_push_on_read_only():
    ctx = _ctx()
    try:
        ctx.eval(r"""
mountPanel("kb-1", {
  id: "kb-1",
  source: {
    kind: "git", url: "https://x.example/acme/wiki.git", branch: "main", subdir: "docs",
    writable: false,
    state: {status: "idle", last_commit: "abc12345def67890", last_synced_at: "2026-12-04T10:00:00Z", pending_changes: 0},
  },
});
""")
        ctx.eval("settlePanel();")
        assert ctx.eval("!!MR.find('kn-source-url')") is True
        url_children = ctx.eval("JSON.stringify(MR.find('kn-source-url').props.children)")
        assert "https://x.example/acme/wiki.git" in url_children, url_children
        assert json.loads(ctx.eval("JSON.stringify(MR.find('kn-source-status').props.children)")) == "idle"
        commit_children = ctx.eval("JSON.stringify(MR.find('kn-source-commit').props.children)")
        assert "abc12345" in commit_children, commit_children
        assert ctx.eval("!!MR.find('kn-source-fetch')") is True
        assert ctx.eval("!!MR.find('kn-source-push')") is False, "no Push on a read-only source"
        assert ctx.eval("!!MR.find('kn-source-pending')") is False
    finally:
        ctx.close()


def test_source_panel_error_state_draws_the_message():
    ctx = _ctx()
    try:
        ctx.eval(r"""
mountPanel("kb-1", {
  id: "kb-1",
  source: {
    kind: "git", url: "https://x.example/acme/wiki.git", writable: false,
    state: {status: "error", error: "fatal: could not read remote", pending_changes: 0},
  },
});
""")
        ctx.eval("settlePanel();")
        assert json.loads(ctx.eval("JSON.stringify(MR.find('kn-source-status').props.children)")) == "error"
        assert json.loads(ctx.eval("JSON.stringify(MR.find('kn-source-error').props.children)")) == "fatal: could not read remote"
    finally:
        ctx.close()


def test_fetch_now_runs_the_sync_and_toasts_the_report():
    ctx = _ctx()
    try:
        ctx.eval(r"""
mountPanel("kb-1", {
  id: "kb-1",
  source: {kind: "git", url: "https://x.example/a.git", writable: true, push_mode: "direct", state: {}},
});
""")
        ctx.eval("settlePanel();")
        ctx.eval("MR.click('kn-source-fetch');")
        assert ctx.eval("PENDING.length") == 2
        call = json.loads(ctx.eval("JSON.stringify(PENDING[1])"))
        assert call["m"] == "POST" and call["p"] == "/collections/kb-1/sync", call
        _resolve(ctx, 1, {
            "report": {"commit": "def67890", "created": ["a", "b"], "updated": ["c"], "deleted": [], "skipped": []},
            "collection": {"id": "kb-1", "source": {"state": {"status": "idle", "last_commit": "def67890"}}},
        })
        toasts = _toasts(ctx)
        assert toasts[-1]["kind"] == "success" and toasts[-1]["title"] == "Synced", toasts
        assert "2 created" in toasts[-1]["detail"] and "1 updated" in toasts[-1]["detail"], toasts
        assert ctx.eval("CHANGED") == 1, "the tree reloads after a sync"
    finally:
        ctx.close()


def test_fetch_now_conflict_toasts_the_refusal():
    ctx = _ctx()
    try:
        ctx.eval(r"""
mountPanel("kb-1", {
  id: "kb-1",
  source: {kind: "git", url: "https://x.example/a.git", writable: false, state: {}},
});
""")
        ctx.eval("settlePanel();")
        ctx.eval("MR.click('kn-source-fetch');")
        _reject(ctx, 1, {"detail": "a sync of this collection is already running"})
        toasts = _toasts(ctx)
        assert toasts[-1]["kind"] == "error" and toasts[-1]["title"] == "Sync failed", toasts
        assert "already running" in toasts[-1]["detail"], toasts
    finally:
        ctx.close()


def test_writable_source_panel_pushes_with_a_message():
    ctx = _ctx()
    try:
        ctx.eval(r"""
mountPanel("kb-1", {
  id: "kb-1",
  source: {
    kind: "git", url: "https://x.example/a.git", writable: true, push_mode: "direct",
    state: {status: "idle", last_commit: "abc12345def67890", pending_changes: 2},
  },
});
""")
        ctx.eval("settlePanel();")
        assert ctx.eval("!!MR.find('kn-source-push')") is True
        pending = json.loads(ctx.eval("JSON.stringify(MR.find('kn-source-pending').props.children)"))
        assert "2 local changes" in pending, pending
        ctx.eval("MR.find('kn-push-message').props.onChange({target:{value:'docs: add runbook'}}); MR.settle();")
        ctx.eval("MR.click('kn-source-push');")
        call = json.loads(ctx.eval("JSON.stringify(PENDING[1])"))
        assert call["m"] == "POST" and call["p"] == "/collections/kb-1/push", call
        assert call["body"] == {"message": "docs: add runbook"}, call
        _resolve(ctx, 1, {"commit": "def6789012345678", "branch": "main", "pr": None, "manual": None})
        toasts = _toasts(ctx)
        assert toasts[-1]["title"] == "Pushed", toasts
        assert toasts[-1]["detail"] == "def678901234", toasts
        assert ctx.eval("CHANGED") == 1
    finally:
        ctx.close()


def test_write_gates_refuse_read_only_git_writes():
    """A read-only git source disables every document write (the server refuses them),
    whatever the level; the read level and the writable-git cases keep their old shape."""
    ctx = _ctx()
    try:
        out = json.loads(ctx.eval(
            "JSON.stringify(["
            + "KN_writeGates(\"owner\", false, true),"
            + "KN_writeGates(\"owner\", false, false),"
            + "KN_writeGates(\"full\", false, true),"
            + "KN_writeGates(\"read\", false, false)"
            + "])"
        ))
        assert out[0] == {"ro": True, "ownerOnly": False}, out[0]
        assert out[1] == {"ro": False, "ownerOnly": False}, out[1]
        assert out[2] == {"ro": True, "ownerOnly": False}, out[2]
        assert out[3] == {"ro": True, "ownerOnly": False}, out[3]
    finally:
        ctx.close()
