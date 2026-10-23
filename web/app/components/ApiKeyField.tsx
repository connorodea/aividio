"use client";

import { useState } from "react";
import { maskKey } from "@/lib/format";
import { Icon } from "./Icon";
import { useToast } from "./Toast";

export function ApiKeyField({ apiKey }: { apiKey: string }) {
  const notify = useToast();
  const [shown, setShown] = useState(false);
  const [copied, setCopied] = useState(false);

  async function copy() {
    try {
      await navigator.clipboard.writeText(apiKey);
      setCopied(true);
      notify("API key copied to the clipboard.", "success");
      setTimeout(() => setCopied(false), 2000);
    } catch {
      notify("Copy failed. Select the key and copy it by hand.", "error");
      setShown(true);
    }
  }

  return (
    <div className="flex items-center gap-2 rounded-xl bg-sunken p-1.5 pl-4">
      <code data-testid="api-key" className="min-w-0 flex-1 truncate font-mono text-sm" aria-label={shown ? "API key" : "API key (hidden)"}>
        {shown ? apiKey : maskKey(apiKey)}
      </code>
      <button
        type="button"
        onClick={() => setShown((s) => !s)}
        aria-pressed={shown}
        aria-label={shown ? "Hide API key" : "Show API key"}
        className="inline-flex size-9 items-center justify-center rounded-lg text-muted hover:bg-surface hover:text-ink"
      >
        <Icon name={shown ? "eyeOff" : "eye"} className="size-[18px]" />
      </button>
      <button
        type="button"
        onClick={copy}
        className="inline-flex h-9 items-center gap-1.5 rounded-lg bg-surface px-3 text-sm font-medium ring-1 ring-line hover:bg-raised"
      >
        <Icon name={copied ? "check" : "copy"} className="size-4" />
        {copied ? "Copied" : "Copy key"}
      </button>
    </div>
  );
}
