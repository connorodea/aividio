"use client";

import { useState, type ReactNode } from "react";
import { Icon, type IconName } from "./Icon";

const TABS: { id: "topic" | "upload"; label: string; icon: IconName }[] = [
  { id: "topic", label: "Generate a video", icon: "spark" },
  { id: "upload", label: "Caption my video", icon: "upload" },
];

/** Two ways to make a short: generate from a topic, or caption your own video. */
export function CreateTabs({ topic, upload }: { topic: ReactNode; upload: ReactNode }) {
  const [tab, setTab] = useState<"topic" | "upload">("topic");
  return (
    <div className="space-y-8">
      <div role="tablist" aria-label="How to make the video" className="inline-flex rounded-xl bg-sunken p-1">
        {TABS.map((t) => (
          <button
            key={t.id}
            type="button"
            role="tab"
            id={`tab-${t.id}`}
            aria-selected={tab === t.id}
            aria-controls={`panel-${t.id}`}
            onClick={() => setTab(t.id)}
            className={`inline-flex items-center gap-2 rounded-lg px-4 py-2 text-sm font-medium transition-colors ${
              tab === t.id ? "bg-surface text-ink shadow-sm ring-1 ring-line" : "text-muted hover:text-ink"
            }`}
          >
            <Icon name={t.icon} className="size-4" />
            {t.label}
          </button>
        ))}
      </div>
      <div role="tabpanel" id={`panel-${tab}`} aria-labelledby={`tab-${tab}`}>
        {tab === "topic" ? topic : upload}
      </div>
    </div>
  );
}
