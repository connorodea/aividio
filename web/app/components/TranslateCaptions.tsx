"use client";

import { useState } from "react";
import { useToast } from "./Toast";
import { card } from "./ui";

// Must match CAPTION_LANGUAGES in src/video_studio/translate.py.
const LANGUAGES: { code: string; name: string }[] = [
  { code: "es", name: "Spanish" },
  { code: "de", name: "German" },
  { code: "fr", name: "French" },
  { code: "pt", name: "Portuguese" },
  { code: "it", name: "Italian" },
  { code: "nl", name: "Dutch" },
  { code: "pl", name: "Polish" },
  { code: "sv", name: "Swedish" },
  { code: "da", name: "Danish" },
  { code: "no", name: "Norwegian" },
  { code: "fi", name: "Finnish" },
  { code: "cs", name: "Czech" },
  { code: "hu", name: "Hungarian" },
  { code: "ro", name: "Romanian" },
  { code: "tr", name: "Turkish" },
  { code: "el", name: "Greek" },
  { code: "ru", name: "Russian" },
  { code: "uk", name: "Ukrainian" },
  { code: "en", name: "English" },
];

function apiDetail(body: unknown): string {
  const b = body as { error?: unknown; detail?: unknown } | null;
  if (typeof b?.error === "string") return b.error;
  if (typeof b?.detail === "string") return b.detail;
  if (Array.isArray(b?.detail) && typeof b.detail[0]?.msg === "string") return b.detail[0].msg;
  return "";
}

export function TranslateCaptions({ jobId, current }: { jobId: string; current: string | null }) {
  const notify = useToast();
  const choices = LANGUAGES.filter((l) => l.code !== current);
  const [language, setLanguage] = useState(choices[0].code);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function translate() {
    setPending(true);
    setError(null);
    try {
      const res = await fetch(`/api/jobs/${jobId}/translations`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ language }),
      });
      const body = (await res.json().catch(() => null)) as { id?: string } | null;
      if (res.status === 202) {
        notify("Translation started. It renders as a new video.", "success");
        window.location.assign(typeof body?.id === "string" ? `/jobs/${body.id}` : "/library");
        return;
      }
      setError(apiDetail(body) || `The translation could not start (error ${res.status}).`);
    } catch {
      setError("Could not reach the translation service. Check your connection and try again.");
    } finally {
      setPending(false);
    }
  }

  return (
    <section aria-labelledby="translate-heading" className={`${card} p-5 sm:p-6`}>
      <h2 id="translate-heading" className="text-lg font-semibold">
        Translate the captions
      </h2>
      <p className="mt-0.5 text-sm text-muted">
        New captions in another language, written by a model; check them before you publish. The voice does not change.
        It becomes its own video in your library.
      </p>
      <div className="mt-4 flex flex-wrap items-center gap-2">
        <label htmlFor="translate-language" className="sr-only">
          Caption language
        </label>
        <select
          id="translate-language"
          value={language}
          onChange={(e) => setLanguage(e.target.value)}
          className="rounded-xl bg-transparent px-3 py-2 text-sm ring-1 ring-line-strong"
        >
          {choices.map((l) => (
            <option key={l.code} value={l.code}>
              {l.name}
            </option>
          ))}
        </select>
        <button
          type="button"
          onClick={translate}
          disabled={pending}
          className="rounded-xl px-3 py-2 text-sm font-semibold ring-1 ring-line-strong transition-colors hover:bg-sunken disabled:cursor-not-allowed disabled:opacity-55"
        >
          {pending ? "Starting…" : "Translate"}
        </button>
      </div>
      {error ? (
        <p role="alert" className="mt-3 text-sm text-danger">
          {error}
        </p>
      ) : null}
    </section>
  );
}
