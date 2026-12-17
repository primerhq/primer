import { useQuery } from "@tanstack/react-query";
import { Banner } from "@/components/ui";
import { apiGet } from "@/api/client";
import { queryKeys } from "@/api/query-client";
import type { Capabilities } from "@/api/types";

// Provider backend value -> the Python extra that backs it (parity:
// ui/foundation/capabilities.js EXTRA_FOR_PROVIDER_TYPE).
export const EXTRA_FOR_PROVIDER_TYPE: Record<string, string> = {
  huggingface: "huggingface",
  lance: "lance",
  container: "docker",
  kubernetes: "kubernetes",
  s3: "s3",
};

export interface CapabilityBannerProps {
  /** The provider backend the form or row targets, if any. */
  providerType?: string | null;
}

// An honest informational banner: when the selected provider backend needs
// a Python extra that is not installed on the server, say so before the
// operator saves a row that can never connect. Reads the cached
// capabilities fetch (staleTime: Infinity) so it costs no extra request.
export function CapabilityBanner({ providerType }: CapabilityBannerProps) {
  const extra = providerType
    ? EXTRA_FOR_PROVIDER_TYPE[providerType]
    : undefined;
  const { data } = useQuery({
    queryKey: queryKeys.capabilities,
    queryFn: ({ signal }) => apiGet<Capabilities>("/capabilities", { signal }),
    staleTime: Infinity,
    enabled: Boolean(extra),
  });

  if (!extra) return null;
  const status = data?.extras?.[extra];
  // Unknown or loading reads as installed so the banner never flashes.
  if (!status || status.installed) return null;

  return (
    <Banner
      tone="warn"
      title={`${extra} support is not installed on this server`}
    >
      This provider backend needs the {extra} extra. Enable it with
      {` pip install 'primer-ai[${extra}]' `}
      and restart the server, then register this provider.
    </Banner>
  );
}
