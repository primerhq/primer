/** Has the browser ask before the page goes away, as long as the last call said so. One guard per reason. */
export function leaveGuard(): (needed: boolean) => void {
  const ask = (event: BeforeUnloadEvent): void => {
    event.preventDefault();
    event.returnValue = "";
  };
  // Adding a listener that is there already changes nothing.
  return (needed) =>
    needed
      ? window.addEventListener("beforeunload", ask)
      : window.removeEventListener("beforeunload", ask);
}
