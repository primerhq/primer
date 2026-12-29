import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Banner, Button, Input, Select } from "@/components/ui";
import { apiGet, apiPut } from "@/api/client";
import { useAuth } from "@/features/auth/useAuth";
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

// The active object store singleton: GET/PUT /object_store_active_config.
interface ActiveObjectStoreConfig {
  provider_id?: string | null;
  // False while a new install's own store is active and no admin has picked one.
  chosen?: boolean;
}

// One problem one machine has with a store: GET /object_store_health (admins).
interface ObjectStoreProblem {
  id?: string | null;
  store_id: string;
  host: string;
  detail: string;
}

// Radix Select rejects an empty-string item value at runtime; the "None"
// option carries this sentinel instead, and the saved payload maps it
// back to null.
const NONE_VALUE = "__none__";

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
  if (
    activeId === "" ||
    activeId === NONE_VALUE ||
    options.some((o) => o.value === activeId)
  ) {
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
  const queryClient = useQueryClient();
  const activeQuery = useQuery({
    queryKey: ["platform", "speech-active-config"],
    queryFn: ({ signal }) =>
      apiGet<SpeechActiveConfig>("/speech_active_config", { signal }),
    staleTime: 30_000,
    retry: false,
  });
  const [providerId, setProviderId] = useState(NONE_VALUE);
  const [voice, setVoice] = useState("");

  useEffect(() => {
    const row = activeQuery.data;
    if (row == null) return;
    const active =
      mode === "tts"
        ? (row.tts_provider_id ?? "")
        : (row.stt_provider_id ?? "");
    setProviderId(active === "" || active == null ? NONE_VALUE : active);
    if (mode === "tts") setVoice(row.tts_voice ?? "");
  }, [activeQuery.data, mode]);

  const save = useMutation({
    mutationFn: () => {
      // PUT replaces the whole singleton: preserve the untouched fields
      // from the current read so saving one mode never wipes the other.
      const current = activeQuery.data;
      const payload: SpeechActiveConfig = {
        stt_provider_id:
          mode === "stt"
            ? providerId === NONE_VALUE
              ? null
              : providerId
            : (current?.stt_provider_id ?? null),
        tts_provider_id:
          mode === "tts"
            ? providerId === NONE_VALUE
              ? null
              : providerId
            : (current?.tts_provider_id ?? null),
        tts_voice:
          mode === "tts"
            ? voice.trim() === ""
              ? null
              : voice.trim()
            : (current?.tts_voice ?? null),
      };
      return apiPut<SpeechActiveConfig>("/speech_active_config", payload);
    },
    onSuccess: () => {
      notifySuccess("Active speech config saved");
      queryClient.invalidateQueries({
        queryKey: ["platform", "speech-active-config"],
      });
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
            { value: NONE_VALUE, label: "None" },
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

// The object-store active bar: reads and saves the
// object_store_active_config singleton (the provider_id for new writes).
export function ActiveObjectStoreBar({ providers }: { providers: Row[] }) {
  const queryClient = useQueryClient();
  const { isAdmin } = useAuth();
  const problems = useQuery({
    queryKey: ["platform", "object-store-health"],
    queryFn: ({ signal }) =>
      apiGet<ObjectStoreProblem[]>("/object_store_health", { signal }),
    staleTime: 30_000,
    retry: false,
    enabled: isAdmin,
  });
  const activeQuery = useQuery({
    queryKey: ["platform", "object-store-active-config"],
    queryFn: ({ signal }) =>
      apiGet<ActiveObjectStoreConfig>("/object_store_active_config", {
        signal,
      }),
    staleTime: 30_000,
    retry: false,
  });
  const [providerId, setProviderId] = useState(NONE_VALUE);

  useEffect(() => {
    const row = activeQuery.data;
    if (row == null) return;
    const active = row.provider_id ?? "";
    setProviderId(active === "" || active == null ? NONE_VALUE : active);
  }, [activeQuery.data]);

  const save = useMutation({
    mutationFn: () =>
      apiPut<ActiveObjectStoreConfig>("/object_store_active_config", {
        provider_id: providerId === NONE_VALUE ? null : providerId,
      }),
    onSuccess: () => {
      notifySuccess("Active object store saved");
      queryClient.invalidateQueries({
        queryKey: ["platform", "object-store-active-config"],
      });
    },
    onError: (err: unknown) => {
      notifyError(err, "Could not save the active object store");
    },
  });

  const options = withActive(optionsFor(providers), providerId);
  if (options.length === 0) return null;

  return (
    <div className="flex flex-col gap-3">
      <div
        className="flex flex-wrap items-end gap-3 rounded-xl border border-border-subtle bg-bg-1/75 p-3 shadow-[inset_0_1px_0_oklch(1_0_0/0.06)]"
        data-testid="active-object-store-bar"
      >
        <div className="min-w-[220px]">
          <p className="mb-1 text-[12px] uppercase tracking-wide text-text-muted">
            Active object store
          </p>
          <Select
            options={options}
            value={providerId}
            onValueChange={setProviderId}
            aria-label="Active object store"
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
        {activeQuery.data?.chosen === false ? (
          <p className="basis-full text-[13px] text-text-muted">
            Files kept with a workspace go here. Message attachments stay in the
            database until you save a store.
          </p>
        ) : null}
      </div>
      {problems.isError ? (
        <Banner tone="warn" onRetry={() => void problems.refetch()}>
          Could not check the object stores for problems.
        </Banner>
      ) : null}
      {(problems.data ?? []).map((problem) => (
        <Banner
          key={problem.id ?? `${problem.store_id}:${problem.host}`}
          tone="warn"
          title={`${problem.store_id} on ${problem.host}`}
        >
          {problem.detail}
        </Banner>
      ))}
    </div>
  );
}
