import { useQuery } from "@tanstack/react-query";
import { apiGet } from "@/api/client";

interface RuntimeInfo {
  confines_code?: boolean;
}

// Whether the server keeps the code of a Python toolset in a sandbox. It draws
// nothing until the server has said so.
export function PythonSandboxNote({ toolsetId }: { toolsetId: string }) {
  const runtime = useQuery({
    queryKey: ["platform", "/toolsets", toolsetId, "runtime"],
    queryFn: ({ signal }) =>
      apiGet<RuntimeInfo>(
        `/toolsets/${encodeURIComponent(toolsetId)}/runtime`,
        { signal },
      ),
  });
  const confines = runtime.data?.confines_code;
  if (typeof confines !== "boolean") return null;
  return confines ? (
    <p className="text-[13px] leading-relaxed text-text-secondary">
      This server runs the code in a sandbox. It cannot read the server's files,
      start other programs, or open a connection without primer.
    </p>
  ) : (
    <p role="note" className="text-[13px] leading-relaxed text-attention">
      This server has no sandbox for the code, which can read the server's
      files. Only an admin may write it here. macOS has a sandbox, and so has
      Linux with Landlock (kernel 5.13 or newer) and libseccomp.
    </p>
  );
}
