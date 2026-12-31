// Turns the source of a live block into a component. Only the sealed frame
// runs it: the console never compiles or evaluates a block.
import { type ComponentType, isValidElement } from "react";
import { transform } from "sucrase";

const WANTED =
  "A live block needs `export default`, a function named App, or one JSX element.";

const isComponent = (made: unknown): made is ComponentType =>
  typeof made === "function" ||
  // memo and forwardRef make objects.
  (typeof made === "object" && made !== null && "$$typeof" in made);

/**
 * `scope` is what the source can name without an import, `modules` what it may
 * import. Throws with words for the person who reads the block.
 */
export function compile(
  source: string,
  scope: Record<string, unknown>,
  modules: Record<string, unknown>,
): ComponentType {
  const text = source.trim().replace(/;$/, "");
  // One element or fragment stands for the component that returns it.
  const whole = text.startsWith("<")
    ? `export default function Live() { return (${text}\n); }`
    : text;
  const { code } = transform(whole, {
    transforms: ["jsx", "typescript", "imports"],
    production: true,
    // Or an import nobody uses is dropped, and a wrong one goes unsaid.
    keepUnusedImports: true,
  });
  // The names of the scope stand one function outside the source, so that it
  // may declare its own `Card`.
  const outer = new Function(
    ...Object.keys(scope),
    `return function (exports, require) {${code}\n;return exports.default ?? (typeof App === "function" ? App : undefined);};`,
  ) as (
    ...values: unknown[]
  ) => (exports: object, require: (name: string) => unknown) => unknown;
  const made = outer(...Object.values(scope))({}, (name) => {
    if (Object.hasOwn(modules, name)) return modules[name];
    throw new Error(`A live block can import "react" only, not "${name}".`);
  });
  if (isValidElement(made)) return () => made;
  if (isComponent(made)) return made;
  throw new Error(WANTED);
}
