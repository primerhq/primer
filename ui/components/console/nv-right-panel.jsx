/* global React */
// The right panel's tab bar (session-audit Task 4): Files and Audit, Files
// the default and unchanged behind its own tab (the sidebar keeps its whole
// body), the Audit tab hosting the session list (nv-audit-list.jsx). Both
// panes stay mounted and the inactive one is hidden (the hidden attribute,
// display:none, out of assistive tech), so the Files tree's own state -
// expanded folders - survives a tab switch (review fold-in). The choice is
// remembered for the browser session (sessionStorage, the phone's
// Files surface reads the same key through the helpers below); it is NOT
// URL state - the panel writes no doc or view state, a reload or a shared
// link lands on Files like before.

var NV_RIGHT_PANEL_TAB_KEY = "primer:right-panel-tab";

// The remembered choice: "audit" only when the store says so, anything
// else (absent, stale) is the Files default. The store is guarded so a
// hostile environment (a private-mode window that refuses it) still gets
// the panel, just never the remembered tab.
function NV_readRightPanelTab() {
  if (typeof window.sessionStorage === "undefined") return "files";
  return window.sessionStorage.getItem(NV_RIGHT_PANEL_TAB_KEY) === "audit"
    ? "audit" : "files";
}

function NV_writeRightPanelTab(tab) {
  if (typeof window.sessionStorage === "undefined") return;
  window.sessionStorage.setItem(NV_RIGHT_PANEL_TAB_KEY, tab);
}

function NV_RightPanel() {
  var tabState = React.useState(NV_readRightPanelTab);
  var tab = tabState[0];
  var setTab = tabState[1];
  function choose(next) {
    setTab(next);
    NV_writeRightPanelTab(next);
  }
  return (
    <div className="nv-right-panel" data-testid="nv-right-panel"
      role="complementary" aria-label="Files and Audit">
      {/* Files|Audit tabs: the studio's own segmented-control idiom
          (nv-seg), not default boxed buttons (Task 4 polish). */}
      <div className="nv-right-tabbar" data-testid="nv-right-tabbar">
        <div className="nv-seg" role="group">
          <button type="button" className="nv-seg-btn"
            data-testid="nv-right-tab-files"
            data-active={tab === "files" ? "true" : "false"}
            aria-pressed={tab === "files"}
            onClick={function () { choose("files"); }}>Files</button>
          <button type="button" className="nv-seg-btn"
            data-testid="nv-right-tab-audit"
            data-active={tab === "audit" ? "true" : "false"}
            aria-pressed={tab === "audit"}
            onClick={function () { choose("audit"); }}>Audit</button>
        </div>
      </div>
      <div className="nv-right-pane" hidden={tab !== "files"} data-testid="nv-right-files-pane">
        {typeof window.NV_FilesSidebar === "function"
          ? <window.NV_FilesSidebar />
          : null}
      </div>
      <div className="nv-right-pane" hidden={tab !== "audit"} data-testid="nv-right-audit-pane">
        {typeof window.NV_AuditList === "function"
          ? <window.NV_AuditList />
          : null}
      </div>
    </div>
  );
}

window.NV_RightPanel = NV_RightPanel;
window.NV_readRightPanelTab = NV_readRightPanelTab;
window.NV_writeRightPanelTab = NV_writeRightPanelTab;