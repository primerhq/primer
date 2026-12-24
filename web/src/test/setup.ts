import "@testing-library/jest-dom/vitest";

// happy-dom reports a height of 0, and a virtualized list of height 0 draws no rows.
Object.defineProperty(HTMLElement.prototype, "clientHeight", {
  configurable: true,
  get: () => 600,
});
