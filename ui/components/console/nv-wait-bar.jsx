// Stop waiting bar (stop-waiting design, Task 3): every park that is NOT a
// human gate (not _approval, not ask_user) shows what it waits on, the
// countdown to parked_until, and a Stop button that posts the tool-agnostic
// cancel (POST /sessions/{sid}/yields/{tcid}/cancel) with the kind of yield
// the bar was drawn for - expected_tool_name is ALWAYS sent, because the
// provider repeats tool_call_id across rounds and a click left open for one
// wait must not cancel a different park that reused the id. A graph park
// labels its outer yield _approval whatever the leaf is, so the leaf is read
// off the checkpoint's pending agent yield keyed on the row's tool_call_id.
// Below the workspace's decide level the bar says so (the shared access
// words) and offers no button. The bar draws no live region: its only ticking
// text is the countdown, which - like NV_StatusStrip's clock - stays outside
// any status region so a screen reader is not re-read once a second.

function NV_waitParkOf(row) {
  var GATES = ["_approval", "ask_user"];
  if (!row || row.status === "ended" || !row.parked_status) return null;
  var ps = row.parked_state;
  if (!ps) return null;
  var yielded = ps.yielded || {};
  var meta = yielded.resume_metadata || {};
  // The row's own id first; older parks keep it in the metadata only (the
  // cancel route's own fallback).
  var tcid = ps.tool_call_id || meta.tool_call_id;
  if (!tcid) return null;
  var tool = yielded.tool_name;
  if (tool && GATES.indexOf(tool) === -1) {
    return { tool: tool, tcid: tcid, meta: meta };
  }
  // A human-gate label (a graph park's outer yield): the leaf the row is
  // keyed on is the pending agent yield with this tool_call_id, and only an
  // entry that is itself not a gate earns the bar - a node's own approval is
  // the approval card's, not the bar's.
  var entries = (ps.graph_checkpoint && ps.graph_checkpoint.pending_agent_yields) || [];
  for (var i = 0; i < entries.length; i++) {
    var e = entries[i];
    if (e && e.tool_call_id === tcid && e.tool_name && GATES.indexOf(e.tool_name) === -1) {
      return { tool: e.tool_name, tcid: tcid, meta: e.resume_metadata || {} };
    }
  }
  return null;
}

function NV_waitLabelOf(park) {
  var tool = park.tool;
  if (tool === "canvas_wait") return "Waiting for a canvas interaction";
  if (tool === "sleep") return "Sleeping";
  if (tool === "watch_files") return "Watching files";
  if (tool === "wait_for_event") {
    var types = park.meta && Array.isArray(park.meta.event_types) ? park.meta.event_types : [];
    if (types.length) return "Waiting for " + types.join(", ");
  }
  return "Waiting on " + tool;
}

function NV_waitCountdown(parkedUntil, now) {
  if (!parkedUntil) return null;
  var target = new Date(parkedUntil).getTime();
  if (!isFinite(target)) return null;
  var ms = target - now;
  if (ms <= 0) return null;
  var s = Math.floor(ms / 1000);
  var h = Math.floor(s / 3600);
  var m = Math.floor((s % 3600) / 60);
  var sec = s % 60;
  function pad(n) { return n < 10 ? "0" + n : String(n); }
  if (h > 0) return h + ":" + pad(m) + ":" + pad(sec);
  return pad(m) + ":" + pad(sec);
}

function NV_WaitBar(props) {
  var session = props.session || null;
  var park = NV_waitParkOf(session);
  var parkedUntil = session && session.parked_until;
  // The countdown is the only thing that ticks: its own 1s interval, like
  // NV_StatusStrip's clock, so the transcript does not re-render for it.
  var setTick = React.useState(0)[1];
  React.useEffect(function () {
    if (!parkedUntil) return undefined;
    var id = setInterval(function () { setTick(function (n) { return n + 1; }); }, 1000);
    return function () { clearInterval(id); };
  }, [parkedUntil]);
  if (!park) return null;
  // The same gate every decision surface draws (the shared helper, the open
  // workspace's level): an unknown level fails open, so a loading read does
  // not hide the button on a guess.
  var mayDecide = typeof window.SH_mayDecideFor !== "function"
    || window.SH_mayDecideFor(props.viewer, props.session, props.level);
  var pushToast = props.pushToast || function () {};
  var cancel = function () {
    var who = (props.viewer && (props.viewer.display || props.viewer.id)) || "";
    window.primerApi.apiFetch(
      "POST",
      "/sessions/" + encodeURIComponent(props.sid) + "/yields/" + encodeURIComponent(park.tcid) + "/cancel",
      {
        reason: "stopped by " + who,
        expected_tool_name: park.tool,
      },
    ).catch(function (err) {
      if (window.SH_isStaleGate && window.SH_isStaleGate(err)) {
        // The awaited event, or another Stop, landed first: the first
        // decision wins, so this click is a warning, not an error.
        pushToast("Already resumed", { kind: "warning" });
        return;
      }
      pushToast("Could not stop waiting", { kind: "error" });
    });
  };
  var cd = NV_waitCountdown(parkedUntil, Date.now());
  return (
    <div className="nv-wait-bar" data-testid="nv-wait-bar">
      <span className="nv-wait-bar-label" data-testid="nv-wait-bar-label">
        {NV_waitLabelOf(park)}
      </span>
      {cd ? (
        <span className="nv-wait-bar-countdown" data-testid="nv-wait-bar-countdown">{cd}</span>
      ) : null}
      <span style={{ flex: 1 }} />
      {mayDecide ? (
        <button type="button" className="nv-interrupt-btn nv-wait-bar-stop"
          data-testid="nv-wait-bar-stop" onClick={cancel}>
          Stop waiting
        </button>
      ) : null}
      {!mayDecide ? (
        <span className="nv-wait-bar-rank" data-testid="nv-wait-bar-rank-note">
          {window.SH_accessDecisionWords()}
        </span>
      ) : null}
    </div>
  );
}

window.NV_waitParkOf = NV_waitParkOf;
window.NV_WaitBar = NV_WaitBar;
