// What a whole .mdx file finds in the sealed frame: the parts of an answer, and
// a component that runs its `jsx live` fences. The console has already turned
// the file into a module (features/studio/viewers/mdx.ts).
import * as React from "react";
import * as jsxRuntime from "react/jsx-runtime";
import { compile } from "./compile";
import { SCOPE } from "./scope";

function LiveFence({ source, line }: { source: string; line: string }) {
  const Block = React.useMemo(() => {
    try {
      return compile(source, SCOPE, { react: React });
    } catch (error) {
      // The place in the error counts from the fence's own first line.
      const what = error instanceof Error ? error.message : String(error);
      throw new Error(`The live block at line ${line}: ${what}`);
    }
  }, [source, line]);
  return (
    <div className="my-3">
      <Block />
    </div>
  );
}

const COMPONENTS = {
  ...SCOPE,
  LiveFence,
  wrapper: ({ children }: { children: React.ReactNode }) => (
    <div className="mdx prose-measure">{children}</div>
  ),
};

/** What the source in the frame may import. The last two are for .mdx files. */
export const MODULES: Record<string, unknown> = {
  react: React,
  "react/jsx-runtime": jsxRuntime,
  "primer:mdx": { useMDXComponents: () => COMPONENTS },
};
