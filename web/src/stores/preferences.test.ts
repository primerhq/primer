import { beforeEach, describe, expect, it } from "vitest";
import { usePreferences } from "./preferences";

// The store persists layout on every change and mirrors the theme into
// the key theme-init.js reads; both land in localStorage, so every test
// starts from a clean slate.
beforeEach(() => {
  window.localStorage.clear();
  usePreferences.setState({
    themeChoice: "system",
    leftRailOpen: true,
    leftRailWidth: 260,
    rightPanelOpen: true,
    rightPanelWidth: 260,
    rightPanelTab: "files",
    terminalOpen: false,
    terminalHeight: 260,
    focusMode: false,
    activeWorkspaceId: null,
    expandedWorkspaceIds: {},
    preFocus: null,
  });
});

describe("theme persistence", () => {
  it("persists light and dark and mirrors them into primer.tweaks", () => {
    usePreferences.getState().setThemeChoice("light");
    expect(
      JSON.parse(window.localStorage.getItem("primer.tweaks") ?? "{}"),
    ).toEqual({ theme: "light" });
    expect(document.documentElement.getAttribute("data-theme")).toBe("light");

    usePreferences.getState().setThemeChoice("dark");
    expect(
      JSON.parse(window.localStorage.getItem("primer.tweaks") ?? "{}"),
    ).toEqual({ theme: "dark" });
    expect(document.documentElement.getAttribute("data-theme")).toBe("dark");
  });

  it("mirrors system as null so the pre-paint script follows the OS", () => {
    usePreferences.getState().setThemeChoice("system");
    expect(
      JSON.parse(window.localStorage.getItem("primer.tweaks") ?? "{}"),
    ).toEqual({ theme: null });
    // The DOM still carries a concrete theme (resolved from the OS).
    expect(document.documentElement.getAttribute("data-theme")).toBeTruthy();
  });

  it("writes the per-user key when a username is known", () => {
    usePreferences.getState().setThemeChoice("dark", "ada");
    expect(window.localStorage.getItem("primer.theme.ada")).toBe("dark");
  });

  it("restoreThemeFor picks the per-user saved choice", () => {
    window.localStorage.setItem("primer.theme.grace", "light");
    usePreferences.getState().setThemeChoice("dark");
    usePreferences.getState().restoreThemeFor("grace");
    expect(usePreferences.getState().themeChoice).toBe("light");
    expect(document.documentElement.getAttribute("data-theme")).toBe("light");
  });
});

describe("right panel tab", () => {
  it("persists the Subscriptions tab", () => {
    usePreferences.getState().setRightPanelTab("subscriptions");
    expect(
      JSON.parse(window.localStorage.getItem("primer.next.layout") ?? "{}"),
    ).toMatchObject({ rightPanelTab: "subscriptions" });
  });
});

describe("focus mode", () => {
  it("collapses both sidebars and restores the prior states on exit", () => {
    usePreferences.setState({ leftRailOpen: true, rightPanelOpen: true });
    usePreferences.getState().toggleFocusMode();
    expect(usePreferences.getState().focusMode).toBe(true);
    expect(usePreferences.getState().leftRailOpen).toBe(false);
    expect(usePreferences.getState().rightPanelOpen).toBe(false);

    usePreferences.getState().toggleFocusMode();
    expect(usePreferences.getState().focusMode).toBe(false);
    expect(usePreferences.getState().leftRailOpen).toBe(true);
    expect(usePreferences.getState().rightPanelOpen).toBe(true);
  });

  it("restores a collapsed arrangement too", () => {
    usePreferences.setState({ leftRailOpen: false, rightPanelOpen: true });
    usePreferences.getState().toggleFocusMode();
    usePreferences.getState().toggleFocusMode();
    expect(usePreferences.getState().leftRailOpen).toBe(false);
    expect(usePreferences.getState().rightPanelOpen).toBe(true);
  });
});

describe("workspace navigation state", () => {
  it("expands without touching the active workspace", () => {
    usePreferences.getState().setActiveWorkspace("ws-a");
    usePreferences.getState().toggleWorkspaceExpanded("ws-b");
    expect(usePreferences.getState().expandedWorkspaceIds).toEqual({
      "ws-b": true,
    });
    expect(usePreferences.getState().activeWorkspaceId).toBe("ws-a");
  });

  it("toggling twice collapses again", () => {
    usePreferences.getState().toggleWorkspaceExpanded("ws-c");
    expect(usePreferences.getState().expandedWorkspaceIds["ws-c"]).toBe(true);
    usePreferences.getState().toggleWorkspaceExpanded("ws-c");
    expect(usePreferences.getState().expandedWorkspaceIds["ws-c"]).toBe(false);
  });
});
