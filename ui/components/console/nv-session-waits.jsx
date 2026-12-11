// The session's waits (non-blocking waits, Task 5): the waiting waits under
// the transcript (desktop and phone - the phone reuses the session doc
// verbatim, so the one mount covers both). One quiet row per waiting wait:
// what it waits for (its own ``on`` word), its deadline, and a Stop waiting
// that cancels the wait over SH_api.cancelWait (it never fires and no message
// is delivered for it; the record keeps the state).
//
// The read is the shared per-session waits key (the console's one), the
// ``?state=waiting`` read, polling every 5 seconds while the session is live
// (the doc's stopped state stops it: an ended session's waits are dropped, so
// nothing is lost - and the gate is liveness, never the item list, so a wait
// created mid-turn still appears). Nothing renders without a
// waiting wait - an error read (a session the person may not read) or an
// empty answer draws no rows and no words. The panel draws no live region:
// its only moving part is the poll itself, like NV_WaitBar's countdown stays
// outside any status region so a screen reader is not re-read.

function NV_sessionWaitDeadline(iso) {
  // The deadline's stored time (UTC), zero-padded as stored; a missing value
  // is no word. The full stamp rides along as the row's deadline title.
  var t = String(iso || "");
  if (t.length < 19) return "";
  return t.slice(11, 19);
}

function NV_SessionWaits(props) {
  var sid = props.sid;
  // The doc's stopped state (a terminal, gone or not-live session): its waits
  // are dropped on end, so the poll stops instead of re-reading a dead row.
  var stopped = props.stopped === true;
  var res = window.primerApi.useResource(
    SH_api.keys.sessionWaits(sid),
    function (signal) { return SH_api.sessionWaits(sid, signal); },
    { pollMs: stopped ? 0 : 5000 }
  );
  if (!res || res.data == null) return null;
  var items = res.data.items || [];
  if (!items.length) return null;
  var pushToast = props.pushToast || function () {};
  var stop = function (waitId) {
    SH_api.cancelWait(sid, waitId).catch(function () {
      // A cancel that refused (another stop won the race, the wait fired
      // first): a warning, not an error; the next poll settles the row.
      pushToast("Could not stop waiting", { kind: "warning" });
    });
  };
  return (
    <div className="nv-session-waits" data-testid="nv-session-waits">
      {items.map(function (w) {
        return (
          <div className="nv-session-waits-row" key={w.id}
            data-testid={"nv-session-waits-row:" + w.id}>
            <span className="nv-session-waits-on"
              data-testid={"nv-session-waits-on:" + w.id}>{w.on}</span>
            <span className="nv-session-waits-deadline"
              data-testid={"nv-session-waits-deadline:" + w.id}
              title={w.deadline || null}>{NV_sessionWaitDeadline(w.deadline)}</span>
            <button type="button" className="nv-interrupt-btn nv-session-waits-stop"
              data-testid={"nv-session-waits-stop:" + w.id}
              onClick={function () { stop(w.id); }}>
              Stop waiting
            </button>
          </div>
        );
      })}
    </div>
  );
}

window.NV_sessionWaitDeadline = NV_sessionWaitDeadline;
window.NV_SessionWaits = NV_SessionWaits;
