"use client";

import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";

type Template = { id: string; name: string; description: string };

type Recommendation = {
  template: string;
  confidence: "none" | "low" | "medium" | "high";
};

const FALLBACK_TEMPLATES: Template[] = [{ id: "bold", name: "Bold", description: "" }];

export function CreateJobForm() {
  const router = useRouter();
  const [topic, setTopic] = useState("");
  const [templates, setTemplates] = useState<Template[]>(FALLBACK_TEMPLATES);
  const [templatesLoaded, setTemplatesLoaded] = useState(false);
  const [template, setTemplate] = useState("bold");
  const [recommended, setRecommended] = useState<Recommendation | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const touchedRef = useRef(false);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const res = await fetch("/api/templates");
        if (!res.ok) return;
        const data: unknown = await res.json().catch(() => null);
        if (cancelled || !Array.isArray(data)) return;
        const list: Template[] = [];
        for (const row of data) {
          if (typeof row !== "object" || row === null) continue;
          const { id, name, description } = row as Record<string, unknown>;
          if (typeof id !== "string" || !id || typeof name !== "string" || !name) continue;
          list.push({ id, name, description: typeof description === "string" ? description : "" });
        }
        if (cancelled || list.length === 0) return;
        setTemplates(list);
        setTemplate(list.some((t) => t.id === "bold") ? "bold" : list[0].id);
      } catch {
        // Any load failure leaves the fallback 'bold' option in place; submission stays available.
      } finally {
        if (!cancelled) setTemplatesLoaded(true);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    if (!templatesLoaded) return;
    let cancelled = false;
    (async () => {
      try {
        const res = await fetch("/api/recommendations");
        if (!res.ok) return;
        const data: unknown = await res.json().catch(() => null);
        if (cancelled || typeof data !== "object" || data === null) return;
        const { template: pick, confidence: conf } = data as Record<string, unknown>;
        if (typeof pick !== "string" || !templates.some((t) => t.id === pick)) return;
        if (conf !== "low" && conf !== "medium" && conf !== "high") return;
        setRecommended({ template: pick, confidence: conf });
        if (!touchedRef.current) setTemplate(pick);
      } catch {
        // Recommendation failures are silent and never block the form.
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [templatesLoaded, templates]);

  function pickTemplate(value: string) {
    touchedRef.current = true;
    setTemplate(value);
  }

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const res = await fetch("/api/jobs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ topic: topic.trim(), template }),
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        const msg = typeof body.error === "string" ? body.error : typeof body.detail === "string" ? body.detail : null;
        setError(msg ?? `API error ${res.status}`);
        return;
      }
      setTopic("");
      router.refresh();
    } catch {
      setError("Could not reach the server. Please try again.");
    } finally {
      setBusy(false);
    }
  }

  const selected = templates.find((t) => t.id === template);

  return (
    <form onSubmit={submit} className="space-y-3">
      <div>
        <label htmlFor="topic" className="block text-sm font-medium">
          New job topic (3-500 characters)
        </label>
        <textarea
          id="topic"
          required
          minLength={3}
          maxLength={500}
          rows={2}
          value={topic}
          onChange={(e) => setTopic(e.target.value)}
          className="mt-1 w-full rounded border border-slate-300 bg-white px-3 py-2 text-sm dark:border-slate-700 dark:bg-slate-800"
        />
      </div>
      <div>
        <label htmlFor="template" className="block text-sm font-medium">
          Template
        </label>
        <select
          id="template"
          value={template}
          onChange={(e) => pickTemplate(e.target.value)}
          aria-describedby={selected?.description ? "template-description" : undefined}
          className="mt-1 w-full rounded border border-slate-300 bg-white px-3 py-2 text-sm dark:border-slate-700 dark:bg-slate-800"
        >
          {templates.map((t) => (
            <option key={t.id} value={t.id}>
              {t.id === recommended?.template ? `${t.name} (recommended)` : t.name}
            </option>
          ))}
        </select>
        {selected?.description ? (
          <p id="template-description" className="mt-1 text-sm text-slate-500 dark:text-slate-400">
            {selected.description}
          </p>
        ) : null}
        {recommended ? (
          <p className="text-sm text-slate-500 dark:text-slate-400">
            Recommended from your A/B tests (confidence: {recommended.confidence})
          </p>
        ) : null}
      </div>
      {error ? (
        <p role="alert" className="text-sm text-red-700 dark:text-red-400">
          {error}
        </p>
      ) : null}
      <button
        type="submit"
        disabled={busy}
        className="rounded bg-sky-700 px-4 py-2 text-sm font-medium text-white disabled:opacity-50"
      >
        {busy ? "Creating…" : "Create job"}
      </button>
    </form>
  );
}
