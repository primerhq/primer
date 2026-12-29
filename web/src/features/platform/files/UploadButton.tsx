import { useRef } from "react";
import { Upload } from "lucide-react";
import { Button } from "@/components/ui/Button";

export function UploadButton({ onPick }: { onPick: (files: File[]) => void }) {
  const inputRef = useRef<HTMLInputElement>(null);
  return (
    <>
      <Button variant="primary" onClick={() => inputRef.current?.click()}>
        <Upload aria-hidden="true" size={14} />
        Upload
      </Button>
      <input
        ref={inputRef}
        type="file"
        multiple
        aria-label="Files to upload"
        className="hidden"
        onChange={(event) => {
          const input = event.currentTarget;
          const files = Array.from(input.files ?? []);
          if (files.length > 0) onPick(files);
          // Clear it so the same file can be picked again.
          input.value = "";
        }}
      />
    </>
  );
}
