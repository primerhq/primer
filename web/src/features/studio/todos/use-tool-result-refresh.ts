// A tool result on the tap is the one sign that an agent may have changed a
// file, from any session of the workspace and also in the background.
import { useEffect, useRef } from "react";
import { retainWorkspaceTap } from "../session/tap-hub";

// The first result starts the wait and later ones join it: at most one read a
// second, however busy the agents are.
const WAIT_MS = 1000;

export function useToolResultRefresh(
  wid: string,
  refresh: () => void,
  enabled = true,
): void {
  const latest = useRef(refresh);
  latest.current = refresh;
  useEffect(() => {
    if (!enabled || wid === "") return undefined;
    let timer: ReturnType<typeof setTimeout> | null = null;
    const release = retainWorkspaceTap(wid, (frame) => {
      if (frame.class !== "tool_result" || timer != null) return;
      timer = setTimeout(() => {
        timer = null;
        latest.current();
      }, WAIT_MS);
    });
    return () => {
      release();
      if (timer != null) clearTimeout(timer);
    };
  }, [wid, enabled]);
}
