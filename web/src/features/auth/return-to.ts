// Where to go after signing in: the page whose server sent the visitor here with ?return_to=.

/** The path on this site named by `return_to`, or null. The browser itself reads the value, so "//host", "/\host" and forms with a tab
 *  or a line break in them, which all leave this site, are refused by comparing the origin. */
export function readReturnTo(
  search: string = window.location.search,
): string | null {
  const value = new URLSearchParams(search).get("return_to");
  if (value == null || !value.startsWith("/")) return null;
  let url: URL;
  try {
    url = new URL(value, window.location.origin);
  } catch {
    return null;
  }
  if (url.origin !== window.location.origin) return null;
  if (url.pathname === "/console" || url.pathname.startsWith("/console/"))
    return null;
  // "/..//host" is this site while it is read as a URL, and what is left of it, "//host", is another one when read again.
  if (url.pathname.startsWith("//")) return null;
  return url.pathname + url.search + url.hash;
}

/** Leave the console for `path`, without keeping the sign-in page in the history. */
export function leaveFor(path: string): void {
  window.location.replace(path);
}
