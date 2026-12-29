import { describe, expect, it } from "vitest";
import { readReturnTo } from "./return-to";

describe("readReturnTo", () => {
  it("gives a same-site path back unchanged, with its query and hash", () => {
    const value = "/files/ws-1/a%20b.txt?x=1#y";
    expect(readReturnTo(`?return_to=${encodeURIComponent(value)}`)).toBe(value);
  });

  it.each([
    ["a protocol-relative host", "//evil.test/x"],
    ["an absolute https URL", "https://evil.test/x"],
    ["a backslash-prefixed host", "/\\evil.test"],
    ["a tab inside the value", "/\t/evil.test"],
    ["dots before a host", "/..//evil.test"],
    ["one dot before a host", "/.//evil.test/x"],
    ["encoded dots before a host", "/%2e%2e//evil.test"],
    ["a folder and dots before a host", "/files/..//evil.test"],
    ["dots and backslashes before a host", "/..\\\\evil.test"],
    ["a line break inside the value", "/\n/evil.test"],
    ["a script scheme", "javascript:alert(1)"],
    ["a bare path without a leading slash", "files/x"],
    ["a broken authority", "//["],
    ["a console path", "/console/"],
    ["a deeper console path", "/console/platform"],
    ["an empty value", ""],
  ])("refuses %s", (_name, value) => {
    expect(readReturnTo(`?return_to=${encodeURIComponent(value)}`)).toBeNull();
  });

  it("is null when the parameter is missing", () => {
    expect(readReturnTo("")).toBeNull();
    expect(readReturnTo("?other=1")).toBeNull();
  });
});
