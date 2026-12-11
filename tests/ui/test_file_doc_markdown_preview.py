"""The .md/.markdown file doc's Text | Preview switch and mermaid diagrams.

The switch (nv-file-docs.jsx) appears only for markdown paths
(nv-md-preview.jsx's NV_mdIsMarkdownPath), defaults to Preview, remembers the
choice per path for the browser session, and never touches the draft: Text is
the textarea, Preview is the same content through the house markdown renderer
(vendor/markdown.jsx, the real one loaded here), and Save works in both.

Mermaid: the ```mermaid fence registers through the renderer's own directive
registry and becomes NV_MermaidBlock, which shows its source while the lazy
loader is out and the diagram renders, swaps to mermaid's SVG when it lands,
and on a parse failure keeps the source with a short error line instead of
breaking the preview. The loader is swapped for a fake here (the component
calls it through window), so no vendored 3.2 MB script runs in the test.
"""

from __future__ import annotations

import json
from pathlib import Path

from tests.ui._mini_react import mini_react_context, transpile

ROOT = Path(__file__).resolve().parents[2]
CONSOLE = ROOT / "ui" / "components" / "console"
VENDOR = ROOT / "ui" / "vendor"

PRELUDE = r"""
window.requestAnimationFrame = function () { return 0; };
window.cancelAnimationFrame = function () {};
var TOASTS = [];
var CON = { wid: "ws-a", toast: function (t) { TOASTS.push(t); }, promoteDoc: function () {} };
function NV_useConsole() { return CON; }
// The file read: the content the doc opens with (tests rewrite FILEH.v before mounting).
var FILEH = { v: null, snap: null };
var WRITES = [];
var SH_api = {
  keys: { file: function (wid, path) { return wid + ":" + path; } },
  fileRead: function () { return Promise.resolve(FILEH.snap); },
  fileWrite: function (wid, path, content, etag) {
    WRITES.push({ wid: wid, path: path, content: content, etag: etag });
    return Promise.resolve({});
  },
  fileDownloadUrl: function () { return ""; }
};
window.SH_api = SH_api;
window.primerApi = {
  useResource: function () {
    return { data: FILEH.snap, error: null, refetch: function () { return Promise.resolve(); } };
  }
};
"""

DRIVER = r"""
function __file(content) {
  FILEH.v = { content: content, etag: "e1", encoding: "utf-8", size_bytes: content.length };
  FILEH.snap = FILEH.v;
}
function __type(v) { MR.find("nv-file-edit").props.onChange({ target: { value: v } }); MR.rerender(); }
function __value() { var el = MR.find("nv-file-edit"); return el ? el.props.value : null; }
// The mermaid block's state (loading | ready | error) and, when ready, its SVG.
function __mermaid() {
  var el = MR.find("nv-mermaid-block");
  if (!el) return null;
  var html = el.props.dangerouslySetInnerHTML;
  return { state: el.props["data-state"], svg: html ? html.__html : null };
}
// A fake loader the component reaches through window: the test resolves it.
var MER = { calls: 0, resolve: null, reject: null, mermaid: null };
window.NV_loadMermaid = function () {
  MER.calls += 1;
  return new Promise(function (res, rej) { MER.resolve = res; MER.reject = rej; });
};
function __loaderResolveMermaid() {
  MER.mermaid = {
    initialize: function () {},
    render: function () { return Promise.resolve({ svg: "<svg data-diagram='1'></svg>" }); }
  };
  MER.resolve(MER.mermaid);
}
function __loaderFailParse() {
  MER.mermaid = {
    initialize: function () {},
    render: function () { return Promise.reject(new Error("Parse error on line 2")); }
  };
  MER.resolve(MER.mermaid);
}
"""


def _ctx(path: str, content: str) -> "object":
    ctx = mini_react_context(
        "\n".join([
            transpile(VENDOR / "markdown.jsx"),
            transpile(CONSOLE / "nv-md-preview.jsx"),
            transpile(CONSOLE / "nv-file-docs.jsx"),
        ]),
        PRELUDE,
    )
    ctx.eval(DRIVER)
    ctx.eval("__file(" + json.dumps(content) + ");")
    ctx.eval("MR.mount(NV_FileDoc, { path: " + json.dumps(path) + " });")
    return ctx


MD = "# Title\n\nIntro **bold** text.\n\n| col | col |\n|-----|-----|\n| a   | b   |\n"


def _js(ctx, expr: str):
    return json.loads(ctx.eval("JSON.stringify(" + expr + ")"))


def test_the_switch_appears_only_for_markdown_paths() -> None:
    ctx = _ctx("notes.md", MD)
    assert ctx.eval("!!MR.find('nv-file-md-switch')")
    assert ctx.eval("!!MR.find('nv-md-preview')"), "the default view is Preview"
    assert not ctx.eval("!!MR.find('nv-file-edit')")
    ctx.close()

    for path in ("README.markdown", "NOTES.MD"):
        ctx = _ctx(path, MD)
        assert ctx.eval("!!MR.find('nv-file-md-switch')"), path
        ctx.close()

    ctx = _ctx("script.py", "print(1)\n")
    assert not ctx.eval("!!MR.find('nv-file-md-switch')")
    assert ctx.eval("!!MR.find('nv-file-edit')"), "other files keep the textarea only"
    ctx.close()


def test_preview_renders_headings_and_a_table_from_the_draft() -> None:
    ctx = _ctx("notes.md", MD)
    # The draft is typed in Text mode, then read back through the preview.
    ctx.eval("MR.click('nv-file-md-text');")
    ctx.eval("__type('# Fresh\\n\\n| k | v |\\n|---|---|\\n| one | two |\\n');")
    ctx.eval("MR.click('nv-file-md-preview');")
    assert not ctx.eval("!!MR.find('nv-file-edit')")
    entries = _js(ctx, "MR.subtree('nv-md-preview')")
    classes = [e["className"] for e in entries]
    assert any("md-h1" in c for c in classes), "the draft's heading renders"
    assert any("md-table" in c for c in classes), "the draft's table renders"
    # The markup the browser's selectors address: the renderer draws the header
    # row as <th> cells and the data rows as <td> cells (the journey waits for
    # exactly these), so the unit test checks the same shapes.
    types = [e["type"] for e in entries]
    assert "th" in types and "td" in types, "the table draws th header and td data cells"
    texts = _js(ctx, "MR.texts()")
    assert "Fresh" in texts and "one" in texts and "two" in texts
    assert "k" in texts and "v" in texts, "the header cells carry the header strings"
    ctx.close()


def test_a_mermaid_block_is_a_placeholder_the_loader_fills() -> None:
    ctx = _ctx("diagram.md", "# Flow\n\n```mermaid\ngraph TD;\n  A-->B;\n```\n\nAfter.\n")
    # The block shows its own source while the lazy loader is out.
    assert _js(ctx, "__mermaid()") == {"state": "loading", "svg": None}
    assert ctx.eval("MER.calls") == 1, "one load serves every block"
    # The rest of the preview did not wait on it.
    assert any("md-h1" in e["className"] for e in _js(ctx, "MR.subtree('nv-md-preview')"))
    # The loader lands: the placeholder becomes the diagram's SVG.
    ctx.eval("__loaderResolveMermaid();")
    ctx.eval("MR.settle(); MR.rerender();")
    assert _js(ctx, "__mermaid()") == {"state": "ready", "svg": "<svg data-diagram='1'></svg>"}
    ctx.close()


def test_a_bad_mermaid_block_keeps_its_source_with_an_error_line() -> None:
    ctx = _ctx("bad.md", "# Flow\n\n```mermaid\ngraph TD;\n  A-->\n```\n\nAfter.\n")
    ctx.eval("__loaderFailParse();")
    ctx.eval("MR.settle(); MR.rerender();")
    assert _js(ctx, "__mermaid()")["state"] == "error"
    texts = _js(ctx, "MR.texts()")
    assert "Parse error on line 2" in texts, "the error line names the failure"
    assert any("graph TD;" in t for t in texts), "the block keeps its source"
    # The failure broke nothing else: the heading and the paragraph after it render.
    classes = [e["className"] for e in _js(ctx, "MR.subtree('nv-md-preview')")]
    assert any("md-h1" in c for c in classes)
    assert "After." in texts
    ctx.close()


def test_switching_keeps_the_draft_and_save_works_in_preview_mode() -> None:
    ctx = _ctx("notes.md", MD)
    ctx.eval("MR.click('nv-file-md-text');")
    ctx.eval("__type('# Saved body\\n');")
    ctx.eval("MR.click('nv-file-md-preview');")
    assert "Saved body" in _js(ctx, "MR.texts()"), "the draft renders in the preview"
    ctx.eval("MR.click('nv-file-md-preview'); MR.click('nv-file-md-text');")
    assert ctx.eval("__value()") == "# Saved body\n", "switching views never loses the draft"
    ctx.eval("MR.click('nv-file-save');")
    writes = _js(ctx, "WRITES")
    assert writes and writes[0]["content"] == "# Saved body\n", "Save works from the preview"
    ctx.close()


def test_the_view_choice_is_remembered_per_path_for_the_session() -> None:
    ctx = _ctx("a.md", MD)
    ctx.eval("MR.click('nv-file-md-text');")
    # A tab switch unmounts the doc (the harness keeps state per component
    # position, so the detour through another component is the real unmount);
    # the module-level map brings the choice back.
    ctx.eval("MR.mount(function Dummy() { return null; }, {});")
    ctx.eval("MR.mount(NV_FileDoc, { path: 'a.md' });")
    assert ctx.eval("!!MR.find('nv-file-edit')"), "a.md still opens in Text"
    ctx.eval("MR.mount(function Dummy2() { return null; }, {});")
    ctx.eval("MR.mount(NV_FileDoc, { path: 'b.md' });")
    assert ctx.eval("!!MR.find('nv-md-preview')"), "b.md keeps the Preview default"
    ctx.close()


def test_the_renderer_never_injects_the_files_raw_html() -> None:
    """The brief's safety question, pinned: inline HTML in a .md file renders
    as text. The house renderer composes React elements (vendor/markdown.jsx
    never sets dangerouslySetInnerHTML on file content; the only one it has
    is the code highlighter's, which HTML-escapes its input first)."""
    ctx = _ctx("xss.md", "# Hi\n\n<script>window.__pwned = 1</script>\n\n<img src=x onerror=alert(1)>\n")
    assert not ctx.eval("!!window.__pwned"), "the inline script never ran"
    texts = _js(ctx, "MR.texts()")
    assert any("<script>window.__pwned = 1</script>" in t for t in texts), "it renders as text"
    # And the directive registration is exactly the mermaid fence: nothing else changed.
    assert ctx.eval("!!window.MarkdownDirectives.lookup('mermaid')")
    assert not ctx.eval("!!window.MarkdownDirectives.lookup('python')")
    ctx.close()