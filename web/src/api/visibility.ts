// A browser allows six HTTP/1.1 connections to one server and every event
// stream holds one, so a tab nobody sees holds none. It lets go only after a
// moment, so a quick look at another tab does not reconnect.

export const HIDDEN_GRACE_MS = 10_000;

export function isPageHidden(): boolean {
  return document.visibilityState === "hidden";
}

/**
 * `show` or `hide` now, as the page is; then `show` on every return to it and
 * `hide` once it has stayed hidden for the grace time. `show` must be safe to
 * call on a stream that is still open. Returns the unsubscribe.
 */
export function watchVisibility(
  show: () => void,
  hide: () => void,
): () => void {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const follow = () => {
    clearTimeout(timer);
    if (isPageHidden()) timer = setTimeout(hide, HIDDEN_GRACE_MS);
    else show();
  };
  document.addEventListener("visibilitychange", follow);
  if (isPageHidden()) hide();
  else show();
  return () => {
    clearTimeout(timer);
    document.removeEventListener("visibilitychange", follow);
  };
}
