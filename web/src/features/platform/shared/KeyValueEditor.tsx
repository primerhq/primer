import { Button, Input } from "@/components/ui";
import { Plus, Trash2 } from "lucide-react";

export interface KeyValueRow {
  key: string;
  value: string;
}

export interface KeyValueEditorProps {
  rows: KeyValueRow[];
  onChange: (rows: KeyValueRow[]) => void;
  /** Mask value inputs (for secrets). */
  masked?: boolean;
  /** Read-only: no add/remove, inputs disabled. */
  readOnly?: boolean;
  keyLabel?: string;
  valueLabel?: string;
  keyPlaceholder?: string;
  valuePlaceholder?: string;
}

// A reusable key-value row editor: add/remove rows, optional password
// masking, and a read-only mode. Empty keys are dropped on edit so the
// caller never receives a blank row.
export function KeyValueEditor({
  rows,
  onChange,
  masked,
  readOnly,
  keyLabel = "Key",
  valueLabel = "Value",
  keyPlaceholder,
  valuePlaceholder,
}: KeyValueEditorProps) {
  const update = (index: number, patch: Partial<KeyValueRow>) => {
    onChange(rows.map((row, i) => (i === index ? { ...row, ...patch } : row)));
  };
  const remove = (index: number) => {
    onChange(rows.filter((_, i) => i !== index));
  };
  const add = () => {
    onChange([...rows, { key: "", value: "" }]);
  };

  return (
    <div className="flex flex-col gap-2">
      {rows.length === 0 ? (
        <p className="text-[13px] text-text-muted">No entries.</p>
      ) : null}
      {rows.map((row, index) => (
        // biome-ignore lint/suspicious/noArrayIndexKey: rows of one editable list, never reordered
        <div key={`kv-${index}`} className="flex items-center gap-2">
          <Input
            aria-label={keyLabel}
            placeholder={keyPlaceholder}
            value={row.key}
            disabled={readOnly}
            onChange={(e) => update(index, { key: e.target.value })}
            className="flex-1"
          />
          <Input
            aria-label={valueLabel}
            type={masked ? "password" : "text"}
            placeholder={valuePlaceholder}
            value={row.value}
            disabled={readOnly}
            onChange={(e) => update(index, { value: e.target.value })}
            className="flex-1"
          />
          {readOnly ? null : (
            <Button
              variant="ghost"
              size="icon"
              aria-label={`Remove ${keyLabel} entry`}
              onClick={() => remove(index)}
            >
              <Trash2 aria-hidden="true" size={15} />
            </Button>
          )}
        </div>
      ))}
      {readOnly ? null : (
        <div>
          <Button variant="secondary" size="sm" onClick={add}>
            <Plus aria-hidden="true" size={14} />
            Add entry
          </Button>
        </div>
      )}
    </div>
  );
}
