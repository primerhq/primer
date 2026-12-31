import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { apiGet, apiPut, readRefusal } from "@/api/client";
import type { components } from "@/api/schema";
import { Banner, Button, FormField, Skeleton, Textarea } from "@/components/ui";
import { notifyError, notifySuccess } from "@/lib/notify";

type Stored = components["schemas"]["ArtifactSites"];
type FieldName = "data" | "images" | "scripts" | "styles" | "fonts";

// The fields as they show: the order, the label and the help.
const FIELDS: Array<{
  name: FieldName;
  label: string;
  help?: string;
}> = [
  {
    name: "data",
    label: "Data",
    help: "Sites a page may read from and send to.",
  },
  { name: "images", label: "Images", help: "Pictures, sound and video." },
  { name: "scripts", label: "Scripts", help: "Code that runs in the page." },
  { name: "styles", label: "Styles" },
  { name: "fonts", label: "Fonts" },
];

const SITE = /^https:\/\/[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:[0-9]{1,5})?$/;

/** One site per line: split, trim, lower-case, drop a trailing "/", drop empty lines and doubles. */
function sites(text: string): string[] {
  const kept: string[] = [];
  for (const line of text.split("\n")) {
    const site = line.trim().toLowerCase().replace(/\/$/, "");
    if (site && !kept.includes(site)) kept.push(site);
  }
  return kept;
}

const toText = (list: string[] | undefined): string => (list ?? []).join("\n");

function fieldTexts(stored: Stored): Record<FieldName, string> {
  return {
    scripts: toText(stored.scripts),
    styles: toText(stored.styles),
    images: toText(stored.images),
    fonts: toText(stored.fonts),
    data: toText(stored.data),
  };
}

/** The other sites every artifact may use. */
export function TrustedSitesPage() {
  const query = useQuery({
    queryKey: ["artifact-sites"],
    queryFn: ({ signal }) => apiGet<Stored>("/artifact_sites", { signal }),
    // The form is filled once: never from what an earlier visit left behind.
    gcTime: 0,
  });

  return (
    <div className="flex max-w-[60ch] flex-col gap-4">
      <div>
        <h1 className="text-[18px] font-semibold text-text">Trusted sites</h1>
        <p className="mt-1 text-[13px] text-text-secondary">
          An artifact loads its own files, and scripts and styles from a few
          well-known sites. Here you add other sites, for every artifact on this
          primer.
        </p>
      </div>

      <Banner tone="warn">
        A page can send what its viewer lets it read to any site you add here,
        under every heading. Add only sites you trust with that.
      </Banner>

      {query.isPending ? (
        <Skeleton className="h-24 w-full" data-testid="sites-loading" />
      ) : query.data == null ? (
        <Banner
          tone="danger"
          title="Couldn't load the trusted sites"
          onRetry={() => void query.refetch()}
        >
          {readRefusal(query.error).message}
        </Banner>
      ) : (
        <SitesForm stored={query.data} />
      )}
    </div>
  );
}

function SitesForm({ stored }: { stored: Stored }) {
  const [texts, setTexts] = useState<Record<FieldName, string>>(() =>
    fieldTexts(stored),
  );
  const [errors, setErrors] = useState<Partial<Record<FieldName, string>>>({});
  const [saving, setSaving] = useState(false);

  const change = (name: FieldName, text: string) => {
    setTexts((prev) => ({ ...prev, [name]: text }));
    // Typing clears the error of the field it happens in.
    setErrors(({ [name]: _, ...others }) => others);
  };

  const save = async () => {
    const next: Partial<Record<FieldName, string>> = {};
    for (const { name } of FIELDS) {
      const bad = sites(texts[name]).find((site) => !SITE.test(site));
      if (bad)
        next[name] = `${bad} is not a whole site such as https://example.com`;
    }
    if (Object.keys(next).length > 0) {
      setErrors(next);
      return;
    }

    setSaving(true);
    try {
      const answer = await apiPut<Stored>("/artifact_sites", {
        scripts: sites(texts.scripts),
        styles: sites(texts.styles),
        images: sites(texts.images),
        fonts: sites(texts.fonts),
        data: sites(texts.data),
      });
      // The fields show what was stored.
      setTexts(fieldTexts(answer));
      setErrors({});
      notifySuccess("Saved. Pages use it the next time they are opened.");
    } catch (err) {
      notifyError(err, "Could not save the sites");
    } finally {
      setSaving(false);
    }
  };

  return (
    <form
      className="flex flex-col gap-4"
      onSubmit={(e) => {
        e.preventDefault();
        void save();
      }}
    >
      {FIELDS.map(({ name, label, help }) => (
        <FormField
          key={name}
          label={label}
          {...(help ? { help } : {})}
          {...(errors[name] ? { error: errors[name] } : {})}
        >
          <Textarea
            rows={3}
            spellCheck={false}
            placeholder="https://example.com"
            value={texts[name]}
            invalid={errors[name] != null}
            readOnly={saving}
            onChange={(e) => change(name, e.target.value)}
          />
        </FormField>
      ))}
      <div>
        <Button variant="primary" type="submit" busy={saving}>
          Save
        </Button>
      </div>
    </form>
  );
}
