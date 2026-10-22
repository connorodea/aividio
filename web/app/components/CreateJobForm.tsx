"use client";

import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";

type Template = { id: string; name: string; description: string };

const FALLBACK_TEMPLATES: Template[] = [{ id: "bold", name: "Bold", description: "" }];

export function CreateJobForm() {
  const router = useRouter();
  const [topic, setTopic] = useState("");
  const [templates, setTemplates] = useState<Template[]>(FALLBACK_TEMPLATES);
  const [template, setTemplate] = useState("bold");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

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
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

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
          onChange={(e) => setTemplate(e.target.value)}
          aria-describedby={selected?.description ? "template-description" : undefined}
          className="mt-1 w-full rounded border border-slate-300 bg-white px-3 py-2 text-sm dark:border-slate-700 dark:bg-slate-800"
        >
          {templates.map((t) => (
            <option key={t.id} value={t.id}>
              {t.name}
            </option>
          ))}
        </select>
        {selected?.description ? (
          <p id="template-description" className="mt-1 text-sm text-slate-500 dark:text-slate-400">
            {selected.description}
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
