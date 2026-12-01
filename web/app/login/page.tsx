"use client";

import Link from "next/link";
import { projectFolderCursor } from "@/lib/projectFolderCursor";
import { projectAfterLogin } from "@/lib/projectLoginReturn";
import { useState } from "react";
import { AuthFrame } from "../components/AuthFrame";
import { Icon } from "../components/Icon";
import { button } from "../components/ui";

const HELP: Record<string, string> = {
  "API key not recognised": "Check that you pasted the whole key, with no spaces. Keys start with vs_.",
  "invalid API key": "That does not look like a key. It should be one line of letters, numbers, - and _.",
  "API unreachable": "The server did not answer. It may be restarting; try again in a minute.",
};

export default function LoginPage() {
  const [key, setKey] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [shown, setShown] = useState(false);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const res = await fetch("/api/auth", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ api_key: key.trim() }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(typeof body.error === "string" ? body.error : "login failed");
        return;
      }
      // Full navigation: the client router may hold a cached pre-login redirect for "/".
      const hash = window.location.hash;
      const params = new URLSearchParams(window.location.search);
      const publication = params.get("publication") ?? "";
      const asset = params.get("asset") ?? "";
      const folder = params.get("folder") ?? "";
      const projectFolder = params.get("projectFolder") ?? "";
      const uuid = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
      const cursor = projectFolderCursor(params.getAll("cursor"));
      const folderQuery = cursor ? `?${new URLSearchParams({ cursor })}` : "";
      const destination = /^#partner_import=[A-Za-z0-9_-]{43}$/.test(hash)
        ? `/partner-import${hash}`
        : /^[a-f0-9]{32}$/.test(publication) ? `/published/${publication}`
        : params.has("project") ? (projectAfterLogin(params) ?? "/")
        : uuid.test(asset) ? `/library/${asset}`
        : uuid.test(folder) ? `/library/folders/${folder}`
        : uuid.test(projectFolder) ? `/project-folders/${projectFolder}${folderQuery}` : "/";
      window.location.assign(destination);
    } catch {
      setError("API unreachable");
    } finally {
      setBusy(false);
    }
  }

  return (
    <AuthFrame>
      <form onSubmit={submit} className="w-full max-w-sm space-y-6">
        <div>
          <h1 className="font-display text-[28px] font-semibold leading-tight tracking-[-0.02em]">Log in with an API key</h1>
          <p className="mt-2 text-[15px] text-muted">Paste the key you were given. It stays in this browser only.</p>
        </div>
        <div>
          <label htmlFor="api-key" className="block text-sm font-medium">
            API key
          </label>
          <div className="mt-2 flex items-center rounded-xl bg-surface ring-1 ring-line-strong focus-within:ring-2 focus-within:ring-ring">
            <input
              id="api-key"
              type={shown ? "text" : "password"}
              autoComplete="off"
              spellCheck={false}
              required
              autoFocus
              value={key}
              onChange={(e) => setKey(e.target.value)}
              placeholder="vs_…"
              aria-invalid={error ? true : undefined}
              aria-describedby={error ? "login-error" : undefined}
              className="h-12 min-w-0 flex-1 rounded-xl bg-transparent px-4 font-mono text-sm text-ink placeholder:text-faint outline-none focus-visible:outline-none"
            />
            <button
              type="button"
              onClick={() => setShown((s) => !s)}
              aria-label={shown ? "Hide key" : "Show key"}
              className="mr-1.5 inline-flex size-9 items-center justify-center rounded-lg text-muted hover:bg-sunken hover:text-ink"
            >
              <Icon name={shown ? "eyeOff" : "eye"} className="size-[18px]" />
            </button>
          </div>
        </div>
        {error ? (
          <div id="login-error" role="alert" className="flex gap-3 rounded-xl bg-danger-soft px-4 py-3 text-sm text-danger">
            <Icon name="alert" className="mt-0.5 size-4 shrink-0" />
            <div>
              <p className="font-semibold">{error}</p>
              {HELP[error] ? <p className="mt-0.5 text-ink/80">{HELP[error]}</p> : null}
            </div>
          </div>
        ) : null}
        <button type="submit" disabled={busy || key.trim().length === 0} className={`${button.primary} w-full`}>
          {busy ? "Checking key…" : "Log in"}
        </button>
        <p className="text-sm text-muted">
          No key yet?{" "}
          <Link href="/help" className="font-medium text-ink underline underline-offset-4">
            How to get an API key
          </Link>
        </p>
      </form>
    </AuthFrame>
  );
}
