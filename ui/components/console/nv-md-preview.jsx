/* global React */
// Markdown preview support for the file editor (owner request 2026-12-11):
// which paths get the Text | Preview switch, and the mermaid fenced blocks
// the house markdown renderer (ui/vendor/markdown.jsx) turns into diagrams.
//
// Mermaid is vendored (ui/vendor/mermaid.min.js, ui/vendor/MANIFEST.md) but
// deliberately NOT loaded at boot: NV_loadMermaid appends one script tag the
// first time a preview actually holds a mermaid block and caches the promise,
// so every block in every preview shares one load and consoles without a
// diagram never pay for it. The block registers itself as the renderer's
// "mermaid" directive (window.MarkdownDirectives, vendor/markdown.jsx), so
// ```mermaid fences become NV_MermaidBlock and every other fence keeps the
// renderer's own highlighting untouched.

// Relative to the console root, like every other vendor tag in ui/index.html.
var NV_MERMAID_SRC = "vendor/mermaid.min.js";

// The one load's promise (null until the first block asks). Cleared on a
// load failure so a later preview retries instead of caching the failure.
var NV_mermaidLoad = null;

function NV_loadMermaid() {
  if (window.mermaid) return Promise.resolve(window.mermaid);
  if (NV_mermaidLoad) return NV_mermaidLoad;
  NV_mermaidLoad = new Promise(function (resolve, reject) {
    var tag = document.createElement("script");
    tag.src = NV_MERMAID_SRC;
    tag.onload = function () {
      if (window.mermaid) resolve(window.mermaid);
      else reject(new Error("mermaid loaded but did not register"));
    };
    tag.onerror = function () {
      NV_mermaidLoad = null;
      reject(new Error("mermaid failed to load"));
    };
    document.head.appendChild(tag);
  });
  return NV_mermaidLoad;
}

// The console's theme (data-theme on <html>, written by foundation/tweaks.js):
// mermaid's own "dark" theme on dark, its "default" on light. No attribute yet
// means the dark-first default.
function NV_mermaidTheme() {
  try {
    return document.documentElement.getAttribute("data-theme") === "light" ? "default" : "dark";
  } catch (_e) { return "dark"; }
}

var NV_MERMAID_SEQ = 0;

// One fenced mermaid block. While the loader is out (or mermaid is rendering)
// it shows its own source, so the rest of the preview never waits on it; a
// block whose diagram fails to parse shows its source plus a short error line
// instead of breaking the preview (and the other blocks keep rendering).
function NV_MermaidBlock(props) {
  var body = String(props.body || "");
  var state = React.useState({ phase: "loading", svg: null, err: null });
  var s = state[0];
  var setS = state[1];
  React.useEffect(function () {
    var alive = true;
    var id = "nv-mermaid-" + (++NV_MERMAID_SEQ);
    // Through window so a test can swap the loader for a fake (the real one
    // appends the vendored script tag once).
    window.NV_loadMermaid().then(function (mermaid) {
      if (!alive) return undefined;
      mermaid.initialize({ startOnLoad: false, securityLevel: "strict", theme: NV_mermaidTheme() });
      return mermaid.render(id, body);
    }).then(function (out) {
      if (!alive) return;
      if (!out || !out.svg) { setS({ phase: "error", svg: null, err: "the diagram did not render" }); return; }
      setS({ phase: "ready", svg: out.svg, err: null });
    }, function (err) {
      if (!alive) return;
      setS({ phase: "error", svg: null, err: String((err && (err.message || err.str)) || err) });
    });
    return function () { alive = false; };
  }, [body]);
  if (s.phase === "ready") {
    // mermaid.render's own SVG. securityLevel "strict" is mermaid's own
    // sanitisation level: it strips script tags and event handlers from the
    // diagram source before it emits, so this is the one place a preview
    // injects markup, and the file's text never reaches it unsanitized.
    return <div className="nv-mermaid nv-mermaid-ready" data-testid="nv-mermaid-block"
      data-state="ready" dangerouslySetInnerHTML={{ __html: s.svg }} />;
  }
  if (s.phase === "error") {
    return (
      <div className="nv-mermaid nv-mermaid-failed" data-testid="nv-mermaid-block" data-state="error">
        <pre className="md-pre">{body}</pre>
        <div className="nv-mermaid-error" data-testid="nv-mermaid-error">
          diagram failed to render: {s.err}
        </div>
      </div>
    );
  }
  return (
    <div className="nv-mermaid" data-testid="nv-mermaid-block" data-state="loading">
      <pre className="md-pre">{body}</pre>
    </div>
  );
}

// The renderer's fenced-block branch looks this up: ```mermaid becomes
// NV_MermaidBlock; every other info-string keeps the plain renderer. The
// registry ships with vendor/markdown.jsx, which index.html loads first.
if (window.MarkdownDirectives) {
  window.MarkdownDirectives.register("mermaid", function (fence) {
    return <NV_MermaidBlock body={fence.body} />;
  });
}

// Whether the file editor offers a rendered preview for this path: the two
// extensions, case-insensitive, matched on the path's tail.
function NV_mdIsMarkdownPath(path) {
  return /\.(md|markdown)$/i.test(String(path || ""));
}

window.NV_mdIsMarkdownPath = NV_mdIsMarkdownPath;
window.NV_MermaidBlock = NV_MermaidBlock;
window.NV_loadMermaid = NV_loadMermaid;