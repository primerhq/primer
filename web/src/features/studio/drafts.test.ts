import { beforeEach, describe, expect, it } from "vitest";
import { useDrafts } from "./drafts";

// Whether the browser would ask before the page is left.
function asksBeforeLeaving(): boolean {
  const event = new Event("beforeunload", { cancelable: true });
  window.dispatchEvent(event);
  return event.defaultPrevented;
}

beforeEach(() => {
  useDrafts.setState({ owner: null, files: {}, messages: {} });
});

describe("unsaved work", () => {
  it("has the browser ask only while a file is unsaved", () => {
    const put = (text: string) =>
      useDrafts
        .getState()
        .putFile("ws-1:a.txt", { text, saved: "old", etag: null });
    expect(asksBeforeLeaving()).toBe(false);
    put("new");
    expect(asksBeforeLeaving()).toBe(true);
    put("old");
    expect(asksBeforeLeaving()).toBe(false);
  });

  it("is kept for the same user and dropped for another", () => {
    const { claim, editMessage } = useDrafts.getState();
    claim("ada");
    editMessage("s1", (d) => ({ ...d, text: "half a thought" }));
    claim("ada");
    expect(useDrafts.getState().messages).toHaveProperty("s1");
    claim("grace");
    expect(useDrafts.getState().messages).toEqual({});
  });
});
