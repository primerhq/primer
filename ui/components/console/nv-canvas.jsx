/* global React, NV_useConsole, SH_api */
// The session canvas, live and shared (pivot P5). An agent draws it with
// canvas_apply, a person clicks and chooses on it, and the agent reads what
// they did. The panel (NV_CanvasPanel, with the frame - the sandboxed iframe
// the renderer draws into - and the bridge - the MessageChannel the console
// and the renderer talk over) is the canvas's ONE home (feat/canvas-tab):
// its own doc kind, its own tab beside the session doc on a desktop, its
// own screen on a phone.
//
// Security (the lead's S8 rulings, binding):
//   * the frame is sandboxed to an OPAQUE origin - never same-origin (ruling 4).
//     Its only script control is the /canvas/frame route's CSP, so the raw copy
//     of the frame's source under the console origin must not be reachable
//     (/console/canvas/* answers 404, primer/api/_app_middleware.py).
//   * run_html is the console's word that THIS viewer may run the canvas's Html
//     at once: true ONLY for the session's creator with strict_mode off (ruling
//     1). Every other viewer gets every Html element inert, behind a Run button.
//   * the console accepts NOTHING from the canvas frame tree on window after the
//     port is up (ruling 2). The renderer frame and its Html sub-frames can all
//     postMessage to this (top) window; none of it is the data channel (that is
//     the MessagePort). Before the handshake, only the renderer's own `ready`
//     reply, and only from the renderer frame's own window, is accepted.

// --- pure seams (run in MiniRacer, tests/ui/test_canvas_panel.py) ---------------

// The frame->console message shapes (ui/canvas/renderer.js's header): `ready`,
// `event`, `open_link`, `copy`, `error`. Every inbound message is validated and
// dropped when it does not fit - the size cap is the 16 KiB the renderer itself
// enforces on the way out.
var CV_FRAME_MAX_BYTES = 16 * 1024;
var CV_ID_RE = /^[a-z][a-z0-9_]{0,31}$/;
var CV_EVENT_KINDS = ["click", "change", "emit", "set_value", "play", "pause", "ended", "open"];
function CV_isFrameId(v) { return typeof v === "string" && CV_ID_RE.test(v); }
function NV_canvasValidateFrameMessage(msg) {
  if (!msg || typeof msg !== "object" || typeof msg.type !== "string") return null;
  if (JSON.stringify(msg).length > CV_FRAME_MAX_BYTES) return null;
  var t = msg.type;
  if (t === "ready") {
    return (msg.protocol === 1) ? { type: "ready", protocol: 1 } : null;
  }
  if (t === "event") {
    if (!CV_isFrameId(msg.element)) return null;
    if (CV_EVENT_KINDS.indexOf(msg.kind) < 0) return null;
    var out = { type: "event", element: msg.element, kind: msg.kind };
    if (msg.value !== undefined) out.value = msg.value;
    if (typeof msg.name === "string") out.name = msg.name;
    if (msg.data !== undefined) out.data = msg.data;
    if (typeof msg.position === "number") out.position = msg.position;
    return out;
  }
  if (t === "open_link") {
    if (typeof msg.url !== "string" || !msg.url) return null;
    // UI-L4: the console opens this URL after the confirm (window.open), so the
    // console side must not steer it to another scheme - the same rule the
    // vendor's markdown link renderer uses (http(s) and mailto only).
    if (!/^(https?:|mailto:)/i.test(msg.url)) return null;
    var o = { type: "open_link", url: msg.url };
    if (msg.element !== undefined) {
      if (!CV_isFrameId(msg.element)) return null;
      o.element = msg.element;
    }
    return o;
  }
  if (t === "copy") {
    if (!CV_isFrameId(msg.element)) return null;
    if (typeof msg.text !== "string" || msg.text.length > 10000) return null;
    return { type: "copy", element: msg.element, text: msg.text };
  }
  if (t === "error") {
    if (typeof msg.message !== "string" || msg.message.length > 500) return null;
    return { type: "error", message: msg.message };
  }
  return null;
}

// The server's words for a refused canvas event, the way a person reads them.
// 409 and 429 say it plainly (the server's message); a 422 unknown_element is
// the canvas having changed under the click; everything else is a generic
// "couldn't send that". Both read the refusal through the foundation's one
// reader (window.primerApi.readRefusal, ui/foundation/api.js): the server's
// words and the code come from there, never out of the envelope directly.
function NV_canvasProblemText(err, fallback) {
  return window.primerApi.readRefusal(err, fallback || "the request failed").message;
}
function NV_canvasEventErrorText(err) {
  var refusal = window.primerApi.readRefusal(err, "the request failed");
  var status = err && err.status;
  if (status === 409 || status === 429) return refusal.message;
  if (status === 422 && refusal.code === "unknown_element") return "That control is gone: the canvas changed.";
  return "Couldn't send that to the agent: " + refusal.message;
}

// Ruling 1 (inert HTML): run_html is true ONLY when the viewer created the
// session AND strict_mode allows it (is off). The identity rule is the same
// type-and-id match the server's rank floor uses (shell-attention.js). Every
// other viewer - an admin viewing a user's session, a shared-prime reader - gets
// every Html element inert, behind a Run button.
function NV_canvasIsCreator(viewer, session) {
  if (!viewer || !session) return false;
  var c = session.initiated_by;
  if (!c) return false;
  return viewer.type === c.type && viewer.id === c.id;
}
function NV_canvasRunHtml(viewer, session, settings) {
  if (!NV_canvasIsCreator(viewer, session)) return false;
  if (settings && settings.strict_mode) return false;
  return true;
}

// The theme the frame draws with, read from the console's own design tokens so
// the canvas matches the surrounding surface. `readVar` is a getter for one CSS
// custom property (the component hands it getComputedStyle on :root).
function NV_canvasThemeVars(readVar) {
  function g(name) { try { return (readVar && readVar(name)) || ""; } catch (e) { return ""; } }
  return {
    "--cv-bg": g("--bg-1"), "--cv-surface": g("--bg-2"), "--cv-fg": g("--text"),
    "--cv-muted": g("--text-3"), "--cv-accent": g("--accent"), "--cv-accent-fg": g("--accent-fg"),
    "--cv-danger": g("--danger"), "--cv-border": g("--border"), "--cv-radius": g("--r-8"),
    "--cv-font": g("--font-ui"), "--cv-mono": g("--font-mono"),
  };
}

// Ruling 2 (window messages): the decision for the console's window `message`
// listener. `ev.source` must be the renderer frame's own window (an Html
// sub-frame, or any other frame, is dropped at once); after the handshake
// (handshakeDone) the port owns everything and window is dead; before it, only
// the renderer's `ready` reply is accepted. Returns "ready" or null.
function NV_canvasWindowMessage(ev, frameWindow, handshakeDone) {
  if (!ev || !frameWindow) return null;
  if (ev.source !== frameWindow) return null;
  if (handshakeDone) return null;
  var m = NV_canvasValidateFrameMessage(ev.data);
  return (m && m.type === "ready") ? "ready" : null;
}

// The best-effort host of a URL, for the "Open link?" dialog (no DOM in the
// harness, so a plain match, not a URL parse).
function NV_canvasHostOf(url) {
  var m = /^https?:\/\/([^\/]+)/i.exec(String(url || ""));
  return m ? m[1] : String(url || "");
}

// The canvas's view: whether its tab is open (or its phone screen) and how many
// elements it holds. Written by the two components that see the canvas's
// snapshot - the panel (NV_CanvasPanel, while the tab or screen is mounted: the
// canvas is shown) and the session doc's monitor (NV_CanvasMonitor: the tab's
// existence from the TG model) - and read by the verbs' `available`
// predicates, the session header's Canvas button and the rail's row button.
var NV_CANVAS_VIEWS = {};
function NV_canvasViewFor(sid) {
  return NV_CANVAS_VIEWS[sid] || { shown: false, count: 0 };
}

// The rail's row-button visibility rule (the lead's call): the button shows on
// hover or focus for every row (CSS), and STAYS visible while the console knows
// the session's canvas has elements - no new server field, the view's count.
function NV_railCanvasVisible(view) {
  return !!(view && view.count > 0);
}

// The auto-open-once rule (the lead's call), as a pure decision: the agent's
// first draw in this browser session - the elements go from 0 to more than 0
// (the first read the console makes is the baseline, not a draw) - seen at most
// once per session (openedBefore), and only when the canvas tab is not already
// open (tabOpen): a person who closed the tab does not get it reopened, and a
// tab they opened themselves is not opened a second time. The open itself is
// the QUIET one (TG_openTabQuiet): it lands beside the session doc without
// taking its focus.
function NV_canvasAutoOpen(p) {
  p = p || {};
  if (p.openedBefore) return false;
  if (p.prevCount !== 0) return false;
  if (!(p.count > 0)) return false;
  return !p.tabOpen;
}

// The sids whose first draw this browser session has already seen (in memory on
// purpose: a reload is a new browser session, a new chance to open once).
var NV_CANVAS_AUTO_OPENED = {};

// The canvas doc's open: the rail's row button, the session header's Canvas
// button, the phone's chip and the canvas.show verb all open or focus the
// canvas tab through this one seam. A real navigation (a doc open - setDoc
// carries its own markPush); promoted, so a single click does not leave it a
// preview the next doc open would replace.
function NV_canvasOpenTab(con, sid) {
  // The session doc the canvas belongs to is the person's anchor: if it is only a
  // preview tab (a URL-seeded open), opening the canvas doc would replace it (a new
  // preview takes the group's single preview slot), so promote it first.
  if (con.promoteDoc) con.promoteDoc("session:" + sid);
  con.setDoc({ kind: "canvas", ref: sid });
  if (con.promoteDoc) con.promoteDoc("canvas:" + sid);
}

// --- the verbs (the palette entry + the tab-menu pointer affordance) -----------

function NV_registerCanvasVerbs(registry, focused) {
  function reg(v) { if (!registry.get(v.id)) registry.register(v); }
  // Show and Hide are the canvas tab's open and close (feat/canvas-tab): the
  // tab is the panel's one home, so "shown" is "the canvas tab is open" (the
  // view's shown, written by the panel and the session doc's monitor).
  reg({
    id: "canvas.show", label: "Show Canvas",
    contexts: ["session"], surfaces: ["palette", "tab-menu"],
    available: function (c) { return !!(c && c.session) && !NV_canvasViewFor(c.session.id).shown; },
    run: function () {
      var f = focused(); if (!f || !f.con) return;
      NV_canvasOpenTab(f.con, f.sid);
    },
  });
  reg({
    id: "canvas.hide", label: "Hide Canvas",
    contexts: ["session"], surfaces: ["palette", "tab-menu"],
    available: function (c) { return !!(c && c.session) && NV_canvasViewFor(c.session.id).shown; },
    run: function () {
      var f = focused(); if (!f || !f.con) return;
      if (f.con.closeCanvasTab) f.con.closeCanvasTab(f.sid);
    },
  });
  reg({
    id: "canvas.clear", label: "Clear Canvas",
    contexts: ["session"], surfaces: ["palette", "tab-menu"], destructive: true,
    available: function (c) { return !!(c && c.session) && NV_canvasViewFor(c.session.id).count > 0; },
    run: function () {
      var f = focused(); if (!f) return;
      window.confirmDialog({
        title: "Clear the canvas?",
        message: "The agent's elements and the user's values are removed. The agent sees an empty canvas on its next read.",
        confirmLabel: "Clear", danger: true,
      }).then(function (ok) {
        if (!ok) return;
        SH_api.canvasClear(f.wid, f.sid).then(function () {
          f.con.toast("Canvas cleared");
          if (f.refetchAll) f.refetchAll();
        }, function (err) {
          f.con.toast("Couldn't clear the canvas: " + NV_canvasEventErrorText(err));
        });
      });
    },
  });
}

// --- the frame (the sandboxed iframe + the bridge) ------------------------------

// The elements whose busy mark the console clears: each was clicked at a (rev, event_seq), and a snapshot where either has moved means the agent (or the server's
// refusal) has answered (GU-2). `pending` is {element: {rev, seq}}; `data` the latest snapshot.
function NV_canvasBusyCleared(pending, data) {
  if (!data) return [];
  return Object.keys(pending).filter(function (id) {
    return pending[id].rev !== data.rev || pending[id].seq !== data.event_seq;
  });
}

// Whether a canvas error message is worth a toast: the first of each message, and only a few distinct ones per frame, so an Html element that throws in a loop
// does not flood the console's chrome (GU-24). `seen` is a per-frame object.
function NV_canvasErrorIsNew(seen, message) {
  var key = String(message);
  if (seen[key]) return false;
  if (Object.keys(seen).length >= 5) return false;
  seen[key] = true;
  return true;
}

function NV_CanvasFrame(props) {
  var con = NV_useConsole();
  var iframeRef = React.useRef(null);
  var portRef = React.useRef(null);
  var readyRef = React.useRef(false);
  var dataRef = React.useRef(props.data);
  dataRef.current = props.data;
  var sessionRef = React.useRef(props.session);
  sessionRef.current = props.session;

  function uuid() {
    return (typeof crypto !== "undefined" && crypto.randomUUID)
      ? crypto.randomUUID()
      : "c-" + Date.now() + "-" + Math.floor(Math.random() * 1e9);
  }

  // The console->frame `state`: what the canvas is (rev, elements, values), the
  // settings, the minted file URLs, the theme, and run_html (ruling 1).
  function pushState() {
    var port = portRef.current;
    var d = dataRef.current;
    if (!port || !d) return;
    port.postMessage({
      type: "state",
      rev: d.rev,
      elements: d.elements,
      values: d.values,
      settings: d.settings,
      file_urls: d.file_urls,
      own_origin: (window.location && window.location.origin) || "",
      theme: window.NV_canvasThemeVars(function (name) {
        try {
          return (typeof getComputedStyle !== "undefined" && document.documentElement)
            ? getComputedStyle(document.documentElement).getPropertyValue(name) : "";
        } catch (e) { return ""; }
      }),
      run_html: window.NV_canvasRunHtml(con.viewer, sessionRef.current, d.settings),
    });
  }

  // The elements clicked and not yet answered, for the renderer's busy mark (GU-2): the console clears it, the renderer's 30 s timer is the last resort.
  var busyRef = React.useRef({});
  var errorsSeenRef = React.useRef({});
  function clearBusy(ids) {
    var port = portRef.current;
    ids.forEach(function (id) {
      delete busyRef.current[id];
      if (port) port.postMessage({ type: "busy", element: id, on: false });
    });
  }

  function postEvent(body) {
    SH_api.canvasEvent(props.wid, props.sid, body).then(
      function () { /* a 202: recorded (or a deduped repeat) */ },
      function (err) {
        // A refused or failed POST answers the click too: the person can press the control again.
        if (body.element && busyRef.current[body.element]) clearBusy([body.element]);
        con.toast(window.NV_canvasEventErrorText(err));
      }
    );
  }

  // A validated frame->console message, off the port.
  function onPortMessage(ev) {
    var m = window.NV_canvasValidateFrameMessage(ev && ev.data);
    if (!m) return;
    if (m.type === "ready") { readyRef.current = true; pushState(); return; }
    if (m.type === "event") {
      var at = dataRef.current;
      if (m.kind === "click" && at) busyRef.current[m.element] = { rev: at.rev, seq: at.event_seq };
      postEvent({
        element: m.element, kind: m.kind,
        value: m.value, name: m.name, data: m.data, position: m.position,
        client_event_id: uuid(),
      });
      // Tell the panel a person just acted: it refetches the snapshot now rather
      // than waiting for the tap's canvas frame to move the store's channel.
      if (typeof props.onEvent === "function") props.onEvent(m);
      return;
    }
    if (m.type === "open_link") {
      window.confirmDialog({
        title: "Open link?", message: window.NV_canvasHostOf(m.url) + "\n" + m.url, confirmLabel: "Open",
      }).then(function (ok) {
        if (!ok) return;
        window.open(m.url, "_blank", "noopener,noreferrer");
        // A native Link element's open is worth the agent's knowing; an Html
        // element's open_link carries no element (the server requires one), so it
        // is just opened, not recorded.
        if (m.element) postEvent({ element: m.element, kind: "open", client_event_id: uuid() });
      });
      return;
    }
    if (m.type === "copy") {
      var text = m.text;
      // The copy is a toast with an action: the click on the action is the user
      // activation that the clipboard write needs.
      window.primerApi.toastPush({
        kind: "info", text: "Copy text from the canvas",
        actions: [{
          label: "Copy",
          run: function () {
            if (typeof navigator !== "undefined" && navigator.clipboard && navigator.clipboard.writeText) {
              navigator.clipboard.writeText(text).then(
                function () { con.toast("Copied"); },
                function () { /* the clipboard is unavailable; the toast is the record */ }
              );
            }
          },
        }],
      });
      return;
    }
    if (m.type === "error") { if (NV_canvasErrorIsNew(errorsSeenRef.current, m.message)) con.toast(m.message); return; }
  }

  // The console's window `message` listener (ruling 2). It exists only to be
  // dropped-by-default: everything the canvas tree can post to this (top) window
  // is refused unless it is the renderer's own `ready` reply, from the renderer
  // frame's window, before the handshake.
  function onWindowMessage(ev) {
    var frame = iframeRef.current;
    if (!frame || !frame.contentWindow) return;
    if (window.NV_canvasWindowMessage(ev, frame.contentWindow, readyRef.current) === "ready") {
      readyRef.current = true;
    }
  }

  // The frame's load count. The handshake post must reach the frame's document
  // once the renderer's own `message` listener is registered, and it is not
  // safe to post at the moment frame_url first appears (the frame document is
  // mid-load; the post lands where the renderer is not listening and is lost,
  // and the renderer waits forever for the handshake). The bridge is re-run on
  // every load of the frame: the load event fires after the frame's scripts ran,
  // so the post lands with the renderer listening.
  var loadState = React.useState(0);
  function onFrameLoad() { loadState[1](function (t) { return t + 1; }); }

  // The bridge: a fresh MessageChannel per load, the handshake posted to the
  // renderer frame's window (port1 transferred), then everything over the port.
  React.useEffect(function () {
    var frame = iframeRef.current;
    if (!frame || !frame.contentWindow || typeof window.MessageChannel !== "function") return undefined;
    var channel = new window.MessageChannel();
    var port = channel.port2;
    portRef.current = port;
    port.onmessage = onPortMessage;
    window.addEventListener("message", onWindowMessage);
    try {
      frame.contentWindow.postMessage({ type: "primer.canvas.connect", protocol: 1 }, "*", [channel.port1]);
    } catch (e) { /* the frame may not be ready to receive yet */ }
    return function () {
      window.removeEventListener("message", onWindowMessage);
      try { port.close(); } catch (e) { /* already closed */ }
    };
  }, [props.data && props.data.frame_url, loadState[0]]);

  // Re-post state whenever the snapshot the frame draws changes. round 4c: the identity the first pushState (fired on the
  // frame's "ready") reads - the viewer and the session's initiated_by - must also be in the deps, because that first
  // pushState can land BEFORE the identity resolves (under runner load), so run_html is computed false and no later re-post
  // corrects it (the old deps never changed). When the identity resolves the effect re-fires and re-posts the state with
  // run_html true, and the renderer transitions inert->frame.
  React.useEffect(function () {
    if (readyRef.current) pushState();
    clearBusy(NV_canvasBusyCleared(busyRef.current, dataRef.current));
  }, [
    props.data && props.data.rev,
    props.data && props.data.event_seq,
    props.data && JSON.stringify(props.data.settings),
    props.data && JSON.stringify(props.data.file_urls),
    con.viewer && con.viewer.type,
    con.viewer && con.viewer.id,
    props.session && props.session.initiated_by && props.session.initiated_by.type,
    props.session && props.session.initiated_by && props.session.initiated_by.id,
  ]);

  return (
    <iframe
      ref={iframeRef}
      className="nv-canvas-frame"
      data-testid="nv-canvas-frame"
      title="Agent canvas"
      src={props.data ? props.data.frame_url : ""}
      onLoad={onFrameLoad}
      sandbox="allow-scripts allow-forms"
      allow="autoplay"
      referrerPolicy="no-referrer" />
  );
}

// --- the panel -----------------------------------------------------------------

// The canvas's panel (feat/canvas-tab): the frame, the bridge, and the three
// states (loading, an error with retry, the empty words). Mounted full size in
// the canvas doc - its own tab on a desktop, its own screen on a phone - so it
// no longer computes a split, a sheet or a visibility: the doc's existence is
// the visibility.
function NV_CanvasPanel(props) {
  var con = NV_useConsole();
  var sid = props.sid;
  var wid = props.wid;
  // The session store's canvas channel is a REFRESH signal (the tap's CanvasFrame
  // {rev, event_seq}), not data: the panel refetches the snapshot when it moves.
  var canvasChannel = window.useSessionStore(wid, sid, "canvas");
  var res = window.primerApi.useResource(
    SH_api.keys.canvas(sid),
    function (signal) { return SH_api.canvas(wid, sid, signal); },
    { deps: [sid, wid, canvasChannel && canvasChannel.rev, canvasChannel && canvasChannel.eventSeq], ignoreIdle: true }
  );
  var data = res.data;
  var count = (data && data.element_count) || 0;
  // Written while the tab (or the phone's screen) is mounted: the canvas is
  // shown, and the verbs and the surfaces beside it (the rail, the session
  // header) read the view here.
  NV_CANVAS_VIEWS[sid] = { shown: true, count: count };

  var loading = !!res.loading && !data;
  var errored = !!res.error && !data;

  // The body: loading, error, empty, or the frame (with the bridge).
  function body() {
    if (loading) {
      return (
        <div className="nv-canvas-state" data-testid="nv-canvas-loading">Loading canvas…</div>
      );
    }
    if (errored) {
      return (
        <div className="nv-canvas-state nv-canvas-state-error" data-testid="nv-canvas-error">
          <span>The canvas could not load: {NV_canvasProblemText(res.error)}</span>
          <button type="button" className="nv-btn-secondary"
            data-testid="nv-canvas-error-retry"
            onClick={function () { if (res.refetch) res.refetch(); }}>Try again</button>
        </div>
      );
    }
    if (count === 0) {
      return (
        <div className="nv-canvas-state" data-testid="nv-canvas-empty">
          Nothing on the canvas yet. The agent draws here when it needs your input.
        </div>
      );
    }
    return (
      <NV_CanvasFrame sid={sid} wid={wid} session={props.session} data={data}
        onEvent={function () { if (res.refetch) res.refetch(); }} />
    );
  }

  return (
    <div className="nv-canvas nv-canvas-doc" data-testid="nv-canvas">
      <div className="nv-canvas-head">
        <span className="nv-canvas-title">Canvas</span>
        {data ? <span className="nv-canvas-rev">rev {data.rev}</span> : null}
      </div>
      <div className="nv-canvas-body">{body()}</div>
    </div>
  );
}

// The canvas doc (feat/canvas-tab): the tab host's renderDoc for the canvas
// kind - the panel, full size. The frame's run_html identity (ruling 1) reads
// the session's initiated_by, so the doc fetches the session row; the session
// doc's detail read shares the key, so an open session doc pays no second
// request.
function NV_CanvasDoc(props) {
  var con = NV_useConsole();
  var sid = props.sid;
  var meta = con.resolveSessionMeta ? con.resolveSessionMeta(sid) : null;
  var wid = (meta && meta.wid) || con.wid;
  var detail = window.primerApi.useResource(
    SH_api.keys.session(sid),
    function (signal) { return SH_api.session(sid, signal); },
    { deps: [sid], ignoreIdle: true }
  );
  return (
    <NV_CanvasPanel sid={sid} wid={wid} session={detail.data} />
  );
}

// The session doc's canvas monitor (feat/canvas-tab): the panel's home moved to
// its own doc kind, but the surfaces beside it (the rail's row button, the
// session header's Canvas button, the canvas verbs) still need the element
// count and whether the canvas tab is open. The monitor keeps the snapshot
// fresh on the session's delta channel (the SAME resource key the panel reads,
// so an open canvas tab pays no second request) and writes the view the rest
// of the console reads. It renders nothing.
//
// The auto-open-once (the lead's call): when the agent first draws (elements go
// from 0 to more than 0) while this session's doc is open, the canvas tab opens
// beside it WITHOUT taking focus, once per session per browser session; a tab
// a person closed is not reopened (NV_CANVAS_AUTO_OPENED holds for the whole
// browser session - a reload is a new one).
function NV_CanvasMonitor(props) {
  var con = NV_useConsole();
  var sid = props.sid;
  var wid = props.wid;
  var canvasChannel = window.useSessionStore(wid, sid, "canvas");
  var res = window.primerApi.useResource(
    SH_api.keys.canvas(sid),
    function (signal) { return SH_api.canvas(wid, sid, signal); },
    { deps: [sid, wid, canvasChannel && canvasChannel.rev, canvasChannel && canvasChannel.eventSeq], ignoreIdle: true }
  );
  var data = res.data;
  var count = (data && data.element_count) || 0;
  var shown = !!(con.tgModel && window.TG_findTab(con.tgModel, window.TG_tabId("canvas", sid)));
  NV_CANVAS_VIEWS[sid] = { shown: shown, count: count };
  var prevCountRef = React.useRef(null);
  React.useEffect(function () {
    if (!data) return;   // nothing loaded yet: the count while loading is not a baseline
    var prev = prevCountRef.current;
    prevCountRef.current = count;
    if (prev === null) return;   // the first read the console makes is the baseline, not a draw
    if (NV_CANVAS_AUTO_OPENED[sid]) return;   // the first draw was seen already: once per session per browser session
    if (prev !== 0 || !(count > 0)) return;   // not the 0 -> more-than-0 move
    NV_CANVAS_AUTO_OPENED[sid] = true;
    if (window.NV_canvasAutoOpen({ openedBefore: false, prevCount: prev, count: count, tabOpen: shown })
        && con.openCanvasTabQuiet) {
      con.openCanvasTabQuiet(sid);
    }
  }, [count, shown, data]);
  return null;
}

// --- the header chip ---------------------------------------------------------------

// The Canvas button the session header draws while the canvas has elements
// (desktop and phone alike): it names the element count and opens the canvas -
// the tab on a desktop, the canvas screen on a phone (NV_canvasOpenTab).
function NV_CanvasChip(props) {
  return (
    <button type="button" className="nv-canvas-chip"
      data-testid="nv-canvas-chip" data-verb="canvas.show"
      onClick={props.onOpen}>
      {"Canvas · " + props.count}
    </button>
  );
}

// --- the admin's settings dialog (pivot P5, Task 23) ------------------------------------------

// The five limits (Task 5) and their bounds, from the CanvasSettings model.
function NV_canvasSettingsBounds() {
  return [
    { key: "max_elements", label: "Most elements", min: 1, max: 1000 },
    { key: "max_html_bytes", label: "Most bytes of one Html body", min: 1024, max: 262144 },
    { key: "max_canvas_bytes", label: "Most bytes of a whole canvas", min: 16384, max: 4194304 },
    { key: "max_events", label: "Events kept for the agent", min: 10, max: 1000 },
    { key: "max_waking_events_per_minute", label: "Waking events per minute", min: 1, max: 120 },
  ];
}

// The field errors of a 422, keyed by field name: the thrown ApiError's fieldErrors (the
// RFC 7807 envelope's extensions.errors), read off the error - never off err.envelope (the
// one-reader rule). Each entry's loc's last named segment (after the body/query/path
// prefix) is the field.
function NV_canvasSettingsFieldErrors(err) {
  var errors = err && Array.isArray(err.fieldErrors) ? err.fieldErrors : [];
  var out = {};
  for (var i = 0; i < errors.length; i++) {
    var e = errors[i];
    var loc = e && Array.isArray(e.loc) ? e.loc : [];
    var field = null;
    for (var j = loc.length - 1; j >= 0; j--) {
      var seg = loc[j];
      if (typeof seg === "string" && seg !== "body" && seg !== "query" && seg !== "path") { field = seg; break; }
    }
    if (field && e && typeof e.msg === "string") out[field] = e.msg;
  }
  return out;
}

// The admin's canvas settings dialog (pivot P5, Task 23): the media policy, the media
// allowlist, strict mode and the limits, on the platform kit. Save sends the WHOLE row
// (every field round-trips - the master's Review Focus 1); a 422 shows each field's error
// under its own control.
function NV_CanvasSettingsDialog(props) {
  var con = NV_useConsole();
  var res = window.primerApi.useResource(
    "nv-canvas-settings",
    function (signal) { return SH_api.canvasSettings(signal); },
    { deps: [] }
  );
  var loaded = res && res.data;
  var formState = React.useState(null);
  var form = formState[0], setForm = formState[1];
  var feState = React.useState(null);
  var fieldErrors = feState[0], setFieldErrors = feState[1];
  var svState = React.useState(false);
  var saving = svState[0], setSaving = svState[1];

  // Initialise the form when the settings arrive: the allowlist becomes the textarea's
  // one-host-per-line text (split back into hosts on save).
  React.useEffect(function () {
    if (loaded) setForm(Object.assign({}, loaded, { media_allowlist: (loaded.media_allowlist || []).join("\n") }));
  }, [loaded]);

  function patch(part) {
    setForm(function (f) { return f ? Object.assign({}, f, part) : f; });
  }

  function save() {
    if (!form) return;
    var allowlist = String(form.media_allowlist || "").split("\n")
      .map(function (s) { return s.trim(); }).filter(Boolean);
    var body = {
      agent_tools_enabled: !!form.agent_tools_enabled,
      media_policy: form.media_policy,
      media_allowlist: allowlist,
      strict_mode: !!form.strict_mode,
      max_elements: Math.round(Number(form.max_elements)),
      max_html_bytes: Math.round(Number(form.max_html_bytes)),
      max_canvas_bytes: Math.round(Number(form.max_canvas_bytes)),
      max_events: Math.round(Number(form.max_events)),
      max_waking_events_per_minute: Math.round(Number(form.max_waking_events_per_minute)),
    };
    setSaving(true);
    SH_api.putCanvasSettings(body).then(
      function () { con.toast("Canvas settings saved"); props.onClose(); },
      function (err) { setSaving(false); setFieldErrors(NV_canvasSettingsFieldErrors(err)); }
    );
  }

  // loading and error states inside the overlay: the form is null until the settings
  // arrive, so neither a loaded form nor (with an error) a retry is drawn until then.
  if (!form) {
    return (
      <window.PK_FormOverlay title="Canvas settings" onClose={props.onClose} testid="canvas-settings">
        {res && res.error ? (
          <div className="nv-canvas-settings-state" data-testid="canvas-settings-error">
            <span>{window.NV_canvasProblemText(res.error, "The canvas settings could not load.")}</span>
            <button type="button" className="nv-btn-secondary" data-testid="canvas-settings-retry"
              onClick={function () { if (res.refetch) res.refetch(); }}>Try again</button>
          </div>
        ) : (
          <div className="nv-canvas-settings-state" data-testid="canvas-settings-loading">Loading the canvas settings…</div>
        )}
      </window.PK_FormOverlay>
    );
  }

  var mediaOptions = [
    { value: "any-https", label: "Any https" },
    { value: "allowlist", label: "Listed hosts" },
    { value: "none", label: "No external media" },
  ];
  var bounds = NV_canvasSettingsBounds();

  return (
    <window.PK_FormOverlay title="Canvas settings" onClose={props.onClose} testid="canvas-settings"
      footer={{ right: (
        <div style={{ display: "flex", gap: 8 }}>
          <button type="button" className="nv-btn-secondary" data-testid="canvas-settings-cancel"
            onClick={props.onClose}>Cancel</button>
          <Btn kind="primary" data-testid="canvas-settings-save" busy={saving} onClick={save}>
            {saving ? "Saving…" : "Save"}
          </Btn>
        </div>
      ) }}>
      <window.PK_Field label="Media policy" help="Where a canvas may load external images and audio from."
        error={fieldErrors && fieldErrors.media_policy ? fieldErrors.media_policy : null}>
        <window.PK_Segmented testid="canvas-settings-media" ariaLabel="Media policy"
          options={mediaOptions} value={form.media_policy}
          onChange={function (v) { patch({ media_policy: v }); }} />
      </window.PK_Field>
      {form.media_policy === "allowlist" ? (
        <window.PK_Field label="Allowed hosts" span="full" help="One host per line (a host name or *.domain)."
          error={fieldErrors && fieldErrors.media_allowlist ? fieldErrors.media_allowlist : null}>
          <textarea className="nv-canvas-settings-allowlist" data-testid="canvas-settings-allowlist"
            value={form.media_allowlist} rows={3}
            onChange={function (ev) { patch({ media_allowlist: ev.target.value }); }} />
        </window.PK_Field>
      ) : null}
      <window.PK_Field label="Strict mode"
        error={fieldErrors && fieldErrors.strict_mode ? fieldErrors.strict_mode : null}>
        <label className="nv-canvas-settings-strict">
          <input type="checkbox" data-testid="canvas-settings-strict"
            checked={!!form.strict_mode}
            onChange={function (ev) { patch({ strict_mode: ev.target.checked }); }} />
          <span>Run Html only after a click</span>
        </label>
      </window.PK_Field>
      <window.PK_Section title="Limits" testid="canvas-settings-limits" cols={2}>
        {bounds.map(function (b) {
          return (
            <window.PK_Field key={b.key} label={b.label}
              error={fieldErrors && fieldErrors[b.key] ? fieldErrors[b.key] : null}>
              <input type="number" className={"nv-canvas-settings-limit nv-canvas-settings-limit-" + b.key}
                data-testid={"canvas-settings-limit:" + b.key}
                min={b.min} max={b.max} value={form[b.key]}
                onChange={function (ev) { patch({ [b.key]: ev.target.value }); }} />
            </window.PK_Field>
          );
        })}
      </window.PK_Section>
    </window.PK_FormOverlay>
  );
}

// --- window exports --------------------------------------------------------------
window.NV_canvasAutoOpen = NV_canvasAutoOpen;
window.NV_railCanvasVisible = NV_railCanvasVisible;
window.NV_canvasOpenTab = NV_canvasOpenTab;
window.NV_canvasValidateFrameMessage = NV_canvasValidateFrameMessage;
window.NV_canvasProblemText = NV_canvasProblemText;
window.NV_canvasEventErrorText = NV_canvasEventErrorText;
window.NV_canvasIsCreator = NV_canvasIsCreator;
window.NV_canvasRunHtml = NV_canvasRunHtml;
window.NV_canvasThemeVars = NV_canvasThemeVars;
window.NV_canvasWindowMessage = NV_canvasWindowMessage;
window.NV_canvasHostOf = NV_canvasHostOf;
window.NV_CANVAS_VIEWS = NV_CANVAS_VIEWS;
window.NV_canvasViewFor = NV_canvasViewFor;
window.NV_registerCanvasVerbs = NV_registerCanvasVerbs;
window.NV_CanvasPanel = NV_CanvasPanel;
window.NV_CanvasDoc = NV_CanvasDoc;
window.NV_CanvasMonitor = NV_CanvasMonitor;
window.NV_CanvasFrame = NV_CanvasFrame;
window.NV_CanvasChip = NV_CanvasChip;
window.NV_CanvasSettingsDialog = NV_CanvasSettingsDialog;
