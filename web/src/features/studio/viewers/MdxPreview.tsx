// An .mdx file as it looks: translated in a worker, drawn and run in the sealed
// frame.
import { useEffect, useState } from "react";
import { Banner, Skeleton } from "@/components/ui";
import { SealedPage } from "../session/LiveBlock";
import type { Read } from "./mdx";

// Data inside a tag takes the compiler a time that grows with its square.
const TIME_LIMIT_MS = 15_000;
const TOO_SLOW =
  "The file takes too long to translate. Long data is faster as `export const data = [...]` than inside a tag.";

export function MdxPreview({ source }: { source: string }) {
  const [made, setMade] = useState<Read | null>(null);

  useEffect(() => {
    const worker = new Worker(new URL("./mdx.worker.ts", import.meta.url), {
      type: "module",
    });
    const end = (result: Read): void => {
      stop();
      setMade(result);
    };
    const timer = setTimeout(() => end({ problem: TOO_SLOW }), TIME_LIMIT_MS);
    const stop = (): void => {
      clearTimeout(timer);
      worker.terminate();
    };
    worker.onmessage = ({ data }: MessageEvent<Read>) => end(data);
    worker.onerror = (event) =>
      end({ problem: event.message || "The translation did not start." });
    worker.postMessage(source);
    return stop;
  }, [source]);

  if (made === null) return <Skeleton className="m-4 h-16" />;
  if ("module" in made) return <SealedPage source={made.module} />;
  return (
    <Banner tone="danger" title="This file cannot be drawn" className="m-4">
      {made.problem}
    </Banner>
  );
}
