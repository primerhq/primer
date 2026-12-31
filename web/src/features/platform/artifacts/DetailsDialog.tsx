import { useState, type FormEvent } from "react";
import { apiPatch } from "@/api/client";
import type { ArtifactInfo } from "@/api/types";
import { Button, Dialog, FormField, Input } from "@/components/ui";
import { artifactUrl, useChange } from "./use-artifacts";

/** What an artifact is called, and its address as long as nobody knows it. */
export function DetailsDialog({
  page,
  onClose,
}: {
  page: ArtifactInfo;
  onClose: () => void;
}) {
  // As it was when the dialog opened: only what was typed here is sent, never an older name over somebody else's newer one.
  const [opened] = useState(page);
  const [title, setTitle] = useState(opened.title);
  const [description, setDescription] = useState(opened.description);
  const [slug, setSlug] = useState(opened.slug);
  const { busy, run } = useChange();
  const mayName = !page.versions?.length;

  const save = async (event: FormEvent) => {
    event.preventDefault();
    const body: { title?: string; description?: string; slug?: string } = {};
    if (title !== opened.title) body.title = title;
    if (description !== opened.description) body.description = description;
    if (mayName && slug !== opened.slug) body.slug = slug;
    if (!Object.keys(body).length) {
      onClose();
      return;
    }
    if (await run(() => apiPatch(artifactUrl(page.id), body), "Saved")) {
      onClose();
    }
  };

  return (
    <Dialog
      open
      onOpenChange={(next) => {
        if (!next) onClose();
      }}
      title="Edit details"
    >
      <form onSubmit={save} className="flex flex-col gap-3">
        <FormField label="Title">
          <Input
            value={title}
            onChange={(event) => setTitle(event.target.value)}
          />
        </FormField>
        <FormField label="Description">
          <Input
            value={description}
            onChange={(event) => setDescription(event.target.value)}
          />
        </FormField>
        {mayName ? (
          <FormField
            label="Address"
            help="The part after /a/. It cannot change once a version was published."
          >
            <Input
              value={slug}
              onChange={(event) => setSlug(event.target.value)}
            />
          </FormField>
        ) : null}
        <div className="flex flex-wrap justify-end gap-2">
          <Button variant="ghost" onClick={onClose}>
            Cancel
          </Button>
          <Button
            variant="primary"
            type="submit"
            busy={busy}
            disabled={title.trim() === ""}
          >
            Save
          </Button>
        </div>
      </form>
    </Dialog>
  );
}
