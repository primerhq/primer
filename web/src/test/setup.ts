import "@testing-library/jest-dom/vitest";

// happy-dom reports clientHeight 0 for every element, so @tanstack/react-virtual
// computes an empty range and draws no rows; give elements a default size so a
// virtualized list lays its rows out in tests.
Object.defineProperty(HTMLElement.prototype, "clientHeight", {
  configurable: true,
  get(): number {
    return this instanceof HTMLTextAreaElement ? 200 : 600;
  },
});
