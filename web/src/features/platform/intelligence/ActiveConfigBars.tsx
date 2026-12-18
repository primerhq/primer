import { useEffect, useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { Button, Input, Select } from "@/components/ui";
import { apiGet, apiPut } from "@/api/client";
import { notifyError, notifySuccess } from "@/lib/notify";

interface Row {
  id?: string | null;
}

// The active speech config singleton: GET/PUT /speech_active_config.
interface SpeechActiveConfig {
  stt_provider_id?: string | null;
  tts_provider_id?: string | null;
  tts_voice?: string | null;
}

// The active artifact store singleton: GET/PUT /artifact_storage_active_config.
interface ArtifactActiveConfig {
  provider_id?: string | null;
}

function optionsFor(items: Row[]): Array<{ value: string; label: string }> {
  return items
    .map((row) => String(row.id ?? ""))
    .filter((id) => id !== "")
    .map((id) => ({ value: id, label: id }));
}

// Merge the stored active provider into the option list even when the
// provider list is momentarily empty (a stale read must not blank the
// Select and save the row back to "None").
function withActive(
  options: Array<{ value: string; label: string }>,
  activeId: string,
): Array<{ value: string; label: string }> {
  if (activeId === "" || options.some((o) => o.value === activeId)) {
    return options;
  }
  return [{ value: activeId, label: activeId }, ...options];
}

// The TTS/STT active-provider bar: reads and saves the speech_active_config
// singleton. The tts mode also carries the install-wide default voice.
export function ActiveSpeechBar({
  mode,
  providers,
}: {
  mode: "tts" | "stt";
  providers: Row[];
}) {
  const activeQuery = useQuery({
    queryKey: ["platform", "speech-active-config"],
    queryFn: ({ signal }) =>
      apiGet<SpeechActiveConfig>("/speech_active_config", { signal }),
    staleTime: 30_000,
    retry: false,
  });
  const [providerId, setProviderId] = useState("");
  const [voice, setVoice] = useState("");

  useEffect(() => {
    const row = activeQuery.data;
    if (row == null) return;
    setProviderId(
      mode === "tts"
        ? (row.tts_provider_id ?? "")
        : (row.stt_provider_id ?? ""),
    );
    if (mode === "tts") setVoice(row.tts_voice ?? "");
  }, [activeQuery.data, mode]);

  const save = useMutation({
    mutationFn: () =>
      apiPut<SpeechActiveConfig>("/speech_active_config", {
        ...(mode === "tts"
          ? { tts_provider_id: providerId === "" ? null : providerId }
          : { stt_provider_id: providerId === "" ? null : providerId }),
        ...(mode === "tts" ? { tts_voice: voice === "" ? null : voice } : {}),
      }),
    onSuccess: () => {
      notifySuccess("Active speech config saved");
    },
    onError: (err: unknown) => {
      notifyError(err, "Could not save the active speech config");
    },
  });

  if (providers.length === 0) return null;

  return (
    <div
      className="flex flex-wrap items-end gap-3 rounded-xl border border-border-subtle bg-bg-1/75 p-3 shadow-[inset_0_1px_0_oklch(1_0_0/0.06)]"
      data-testid="active-speech-bar"
    >
      <div className="min-w-[220px]">
        <p className="mb-1 text-[12px] uppercase tracking-wide text-text-muted">
          {mode === "tts" ? "Active TTS provider" : "Active STT provider"}
        </p>
        <Select
          options={[
            { value: "", label: "None" },
            ...withActive(optionsFor(providers), providerId),
          ]}
          value={providerId}
          onValueChange={setProviderId}
          aria-label={
            mode === "tts" ? "Active TTS provider" : "Active STT provider"
          }
        />
      </div>
      {mode === "tts" ? (
        <div className="min-w-[160px]">
          <p className="mb-1 text-[12px] uppercase tracking-wide text-text-muted">
            Default voice
          </p>
          <Input
            value={voice}
            onChange={(e) => setVoice(e.target.value)}
            placeholder="install-wide default voice"
            aria-label="Default voice"
          />
        </div>
      ) : null}
      <Button
        variant="secondary"
        size="sm"
        busy={save.isPending}
        onClick={() => save.mutate()}
      >
        Save
      </Button>
    </div>
  );
}

// The artifact-store active bar: reads and saves the
// artifact_storage_active_config singleton (the provider_id for new writes).
export function ActiveArtifactStoreBar({ providers }: { providers: Row[] }) {
  const activeQuery = useQuery({
    queryKey: ["platform", "artifact-active-config"],
    queryFn: ({ signal }) =>
      apiGet<ArtifactActiveConfig>("/artifact_storage_active_config", {
        signal,
      }),
    staleTime: 30_000,
    retry: false,
  });
  const [providerId, setProviderId] = useState("");

  useEffect(() => {
    const row = activeQuery.data;
    if (row == null) return;
    setProviderId(row.provider_id ?? "");
  }, [activeQuery.data]);

  const save = useMutation({
    mutationFn: () =>
      apiPut<ArtifactActiveConfig>("/artifact_storage_active_config", {
        provider_id: providerId,
      }),
    onSuccess: () => {
      notifySuccess("Active artifact store saved");
    },
    onError: (err: unknown) => {
      notifyError(err, "Could not save the active artifact store");
    },
  });

  const options = withActive(optionsFor(providers), providerId);
  if (options.length === 0) return null;

  return (
    <div
      className="flex flex-wrap items-end gap-3 rounded-xl border border-border-subtle bg-bg-1/75 p-3 shadow-[inset_0_1px_0_oklch(1_0_0/0.06)]"
      data-testid="active-artifact-bar"
    >
      <div className="min-w-[220px]">
        <p className="mb-1 text-[12px] uppercase tracking-wide text-text-muted">
          Active artifact store
        </p>
        <Select
          options={options}
          value={providerId}
          onValueChange={setProviderId}
          aria-label="Active artifact store"
        />
      </div>
      <Button
        variant="secondary"
        size="sm"
        busy={save.isPending}
        onClick={() => save.mutate()}
      >
        Save
      </Button>
    </div>
  );
}
