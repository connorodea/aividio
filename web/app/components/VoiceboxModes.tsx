"use client";

import { useEffect, useState } from "react";
import { loadLocalVoicebox } from "@/lib/localVoicebox";
import type { VoiceboxConnection } from "@/lib/server";
import { LocalVoiceboxSettings } from "./LocalVoiceboxSettings";
import { VoiceboxSettings } from "./VoiceboxSettings";

type Mode = "local" | "server";

const MODES: [Mode, string, string][] = [
  ["local", "On this computer", "Your browser calls Voicebox on this computer. Nothing to expose to the internet."],
  ["server", "On a server (https)", "Our server calls your Voicebox at a public https address, for example a tunnel."],
];

/** Settings → Integrations → Voicebox: a Voicebox on this computer (browser relay, VS-11-006) or on a server. */
export function VoiceboxModes({ initial }: { initial: VoiceboxConnection | null }) {
  const [mode, setMode] = useState<Mode>(initial ? "server" : "local");

  useEffect(() => {
    if (loadLocalVoicebox()) setMode("local");
  }, []);

  return (
    <div className="space-y-5">
      <div role="tablist" aria-label="Where Voicebox runs" className="inline-flex flex-wrap rounded-xl bg-sunken p-1">
        {MODES.map(([id, label]) => (
          <button
            key={id}
            type="button"
            role="tab"
            id={`voicebox-tab-${id}`}
            aria-selected={mode === id}
            aria-controls={`voicebox-panel-${id}`}
            onClick={() => setMode(id)}
            className={`rounded-lg px-4 py-2 text-sm font-medium transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring ${
              mode === id ? "bg-surface text-ink shadow-sm ring-1 ring-line" : "text-muted hover:text-ink"
            }`}
          >
            {label}
          </button>
        ))}
      </div>
      <p className="text-[13px] text-muted">{MODES.find(([id]) => id === mode)?.[2]}</p>
      <div role="tabpanel" id={`voicebox-panel-${mode}`} aria-labelledby={`voicebox-tab-${mode}`}>
        {mode === "local" ? <LocalVoiceboxSettings /> : <VoiceboxSettings initial={initial} />}
      </div>
    </div>
  );
}
