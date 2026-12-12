"""The console file viewer shows PNG, JPEG, GIF and WebP files inline (spec 5.3).

For a path whose extension `NV_fileImageMediaType` recognizes, the file doc (`nv-file-docs.jsx`)
asks the read route for base64 instead of today's text read, and renders an `img` built from the
extension's media type and the returned content, up to a 5 MB cap (`NV_IMAGE_PREVIEW_MAX_BYTES`):
over the cap it shows a size notice instead, and an `img` that fails to load (a `.png` that is not
a valid image, say) shows a message instead of a blank pane. Every other path keeps today's text
read: no `encoding` is sent. Image docs are read-only, so there is no draft or Save for them.

The harness here is a fake `useResource` that, unlike the other file-doc tests, actually calls the
`fetcher` it is given (through a real `React.useEffect`), so a call to `SH_api.fileRead` is really
made and recorded; the promise it returns resolves through the harness's own microtask queue, which
is why a mount or a path switch is followed by a separate `MR.settle(); MR.rerender();` step.
"""

from __future__ import annotations

import json
from pathlib import Path

from tests.ui._mini_react import mini_react_context, transpile

CONSOLE = Path(__file__).resolve().parents[2] / "ui" / "components" / "console"

PRELUDE = r"""
window.requestAnimationFrame = function () { return 0; };
window.cancelAnimationFrame = function () {};
var CON = { wid: "ws-a", toast: function () {}, promoteDoc: function () {} };
function NV_useConsole() { return CON; }
// Every read SH_api.fileRead answers, keyed by path: a plain response body, or a function of
// (encoding) for a test that cares what was asked. Every call is recorded in READS regardless.
var FILE_RESPONSES = {};
var READS = [];
var SH_api = {
  keys: { file: function (wid, path) { return wid + ":" + path; } },
  fileRead: function (wid, path, signal, encoding) {
    READS.push({ wid: wid, path: path, encoding: encoding === undefined ? null : encoding });
    var body = FILE_RESPONSES[path];
    if (typeof body === "function") body = body(encoding);
    return Promise.resolve(body);
  },
  fileWrite: function () { return new Promise(function () {}); },
  fileDownloadUrl: function () { return ""; },
};
window.SH_api = SH_api;
// Unlike the other file-doc tests' fake, this one calls the fetcher it is given (through a real
// effect), so SH_api.fileRead is actually invoked and its arguments land in READS: the whole point
// of this file is pinning what is asked for, not just what is shown.
window.primerApi = {
  useResource: function (key, fetcher) {
    var state = React.useState(null);
    var data = state[0], setData = state[1];
    React.useEffect(function () {
      fetcher(null).then(function (d) { setData(d); });
    }, [key]);
    return { data: data, error: null, refetch: function () { return Promise.resolve(); } };
  },
};
"""


def _ctx():
    return mini_react_context(transpile(CONSOLE / "nv-file-docs.jsx"), PRELUDE)


def _js(ctx, expr: str):
    return json.loads(ctx.eval("JSON.stringify(" + expr + ")"))


def _mount(ctx, path: str) -> None:
    ctx.eval(f"MR.mount(NV_FileDoc, {{ path: {json.dumps(path)} }});")
    ctx.eval("MR.settle(); MR.rerender();")


def test_a_png_is_read_as_base64_and_shown_inline() -> None:
    ctx = _ctx()
    try:
        ctx.eval(
            'FILE_RESPONSES["screenshots/t/1.png"] = '
            '{ encoding: "base64", content: "iVBORw0KGgo=", size_bytes: 8 };'
        )
        _mount(ctx, "screenshots/t/1.png")
        reads = _js(ctx, "READS")
        assert reads and reads[-1]["encoding"] == "base64"
        assert ctx.eval('MR.find("nv-file-image").props.src') == "data:image/png;base64,iVBORw0KGgo="
    finally:
        ctx.close()


def test_an_upper_case_extension_is_an_image() -> None:
    ctx = _ctx()
    try:
        assert ctx.eval('window.NV_fileImageMediaType("SHOT.PNG")') == "image/png"
        assert ctx.eval('window.NV_fileImageMediaType("a.JPeG")') == "image/jpeg"
        assert ctx.eval('window.NV_fileImageMediaType("notes.txt")') is None
    finally:
        ctx.close()


def test_an_image_over_the_cap_is_not_rendered() -> None:
    ctx = _ctx()
    try:
        ctx.eval(
            'FILE_RESPONSES["shots/big.png"] = '
            '{ encoding: "base64", content: "AAAA", size_bytes: 5242881 };'
        )
        _mount(ctx, "shots/big.png")
        assert not ctx.eval('!!MR.find("nv-file-image")')
        texts = _js(ctx, "MR.texts()")
        assert any("too large to show" in t for t in texts)
    finally:
        ctx.close()


def test_an_image_that_fails_to_load_says_so() -> None:
    ctx = _ctx()
    try:
        ctx.eval(
            'FILE_RESPONSES["shots/bad.png"] = '
            '{ encoding: "base64", content: "AAAA", size_bytes: 4 };'
        )
        _mount(ctx, "shots/bad.png")
        assert ctx.eval('!!MR.find("nv-file-image")')
        ctx.eval('MR.find("nv-file-image").props.onError(); MR.rerender();')
        assert not ctx.eval('!!MR.find("nv-file-image")')
        texts = _js(ctx, "MR.texts()")
        assert any("could not be shown as an image" in t for t in texts)
    finally:
        ctx.close()


def test_a_text_path_reads_without_an_encoding() -> None:
    ctx = _ctx()
    try:
        ctx.eval('FILE_RESPONSES["notes.md"] = { content: "hi", encoding: "utf-8", size_bytes: 2 };')
        ctx.eval('FILE_RESPONSES["notes.txt"] = { content: "hi", encoding: "utf-8", size_bytes: 2 };')
        _mount(ctx, "notes.md")
        _mount(ctx, "notes.txt")
        reads = _js(ctx, "READS")
        assert len(reads) == 2
        assert all(r["encoding"] is None for r in reads)
    finally:
        ctx.close()


def test_switching_from_an_image_to_a_text_path_drops_the_encoding() -> None:
    """Review Focus 4: the same doc tab switching from an image path to a text path sends no
    encoding for the text read, not whatever the image read before it asked for."""
    ctx = _ctx()
    try:
        ctx.eval(
            'FILE_RESPONSES["shots/1.png"] = '
            '{ encoding: "base64", content: "iVBORw0KGgo=", size_bytes: 8 };'
        )
        ctx.eval('FILE_RESPONSES["notes.md"] = { content: "hi", encoding: "utf-8", size_bytes: 2 };')
        _mount(ctx, "shots/1.png")
        _mount(ctx, "notes.md")
        reads = _js(ctx, "READS")
        assert len(reads) == 2
        assert reads[0]["encoding"] == "base64"
        assert reads[1]["encoding"] is None
    finally:
        ctx.close()


def test_a_good_image_after_a_failed_one_clears_the_failure() -> None:
    """nv-file-docs.jsx:122-124: the load-failure flag is keyed to the read's own data identity, so
    a later image that loads fine is not shown through the previous image's failure message."""
    ctx = _ctx()
    try:
        ctx.eval(
            'FILE_RESPONSES["shots/bad.png"] = '
            '{ encoding: "base64", content: "AAAA", size_bytes: 4 };'
        )
        ctx.eval(
            'FILE_RESPONSES["shots/good.png"] = '
            '{ encoding: "base64", content: "iVBORw0KGgo=", size_bytes: 8 };'
        )
        _mount(ctx, "shots/bad.png")
        ctx.eval('MR.find("nv-file-image").props.onError(); MR.rerender();')
        assert any("could not be shown as an image" in t for t in _js(ctx, "MR.texts()"))
        _mount(ctx, "shots/good.png")
        assert not any("could not be shown as an image" in t for t in _js(ctx, "MR.texts()"))
        assert ctx.eval('MR.find("nv-file-image").props.src') == "data:image/png;base64,iVBORw0KGgo="
    finally:
        ctx.close()
