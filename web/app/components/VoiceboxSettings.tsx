"use client";

import { useRouter } from "next/navigation";
import { useState } from "react";
import type { VoiceboxConnection } from "@/lib/server";
import { Icon } from "./Icon";
import { useToast } from "./Toast";
import { Notice, button, input } from "./ui";

type TestResult =
  | { ok: true; host: string; version: string | null; profiles: number; model_loaded: boolean }
  | { ok: false; host: string; error: string; retryable: boolean };

/** The API's message for a failed request: FastAPI's `detail` (string or validation list) or our `error`. */
function errorText(body: unknown, status: number): string {
  const b = (body ?? {}) as Record<string, unknown>;
  if (typeof b.error === "string") return b.error;
  if (typeof b.detail === "string") return b.detail;
  if (Array.isArray(b.detail)) {
    const msgs = b.detail.map((d) => (typeof d?.msg === "string" ? d.msg.replace(/^Value error, /, "") : "")).filter(Boolean);
    if (msgs.length) return msgs.join(" ");
  }
  return `The server answered with error ${status}.`;
}

function parseTest(raw: unknown): TestResult | null {
  const r = (raw ?? {}) as Record<string, unknown>;
  const host = typeof r.host === "string" ? r.host : "";
  if (r.ok === true) {
    return {
      ok: true,
      host,
      version: typeof r.version === "string" ? r.version : null,
      profiles: typeof r.profiles === "number" ? r.profiles : 0,
      model_loaded: r.model_loaded === true,
    };
  }
  if (r.ok === false) return { ok: false, host, error: typeof r.error === "string" ? r.error : "Unknown error", retryable: r.retryable === true };
  return null;
}

export function VoiceboxSettings({ initial }: { initial: VoiceboxConnection | null }) {
  const router = useRouter();
  const notify = useToast();
  const [saved, setSaved] = useState(initial);
  const [url, setUrl] = useState(initial?.base_url ?? "");
  const [token, setToken] = useState("");
  const [removeToken, setRemoveToken] = useState(false);
  const [busy, setBusy] = useState<"save" | "test" | "delete" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<TestResult | null>(null);

  async function test() {
    setBusy("test");
    setResult(null);
    try {
      const res = await fetch("/api/integrations/voicebox/test", { method: "POST" });
      const body = await res.json().catch(() => null);
      const parsed = res.ok ? parseTest(body) : null;
      setResult(parsed ?? { ok: false, host: "", error: errorText(body, res.status), retryable: res.status >= 500 });
    } catch {
      setResult({ ok: false, host: "", error: "The dashboard could not reach the Video Studio API.", retryable: true });
    } finally {
      setBusy(null);
    }
  }

  async function save(e: React.FormEvent) {
    e.preventDefault();
    setBusy("save");
    setError(null);
    setResult(null);
    const body: Record<string, unknown> = { base_url: url.trim() };
    if (token.trim()) body.token = token.trim();
    else if (removeToken) body.token = null;
    try {
      const res = await fetch("/api/integrations/voicebox", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const data = await res.json().catch(() => null);
      if (!res.ok) {
        setError(errorText(data, res.status));
        setBusy(null);
        return;
      }
      setSaved({ base_url: data.base_url, has_token: data.has_token === true, updated_at: String(data.updated_at ?? "") });
      setUrl(data.base_url);
      setToken("");
      setRemoveToken(false);
      router.refresh();
    } catch {
      setError("The dashboard could not reach the Video Studio API.");
      setBusy(null);
      return;
    }
    await test();
  }

  async function disconnect() {
    setBusy("delete");
    setError(null);
    try {
      const res = await fetch("/api/integrations/voicebox", { method: "DELETE" });
      if (!res.ok && res.status !== 404) {
        setError(errorText(await res.json().catch(() => null), res.status));
        return;
      }
      setSaved(null);
      setUrl("");
      setToken("");
      setResult(null);
      notify("Voicebox disconnected. Its voices are no longer offered.", "success");
      router.refresh();
    } finally {
      setBusy(null);
    }
  }

  return (
    <div className="space-y-4" data-testid="voicebox-settings">
      <div className="flex items-center gap-2 text-sm font-medium" data-testid="voicebox-state">
        <span aria-hidden className={`inline-block size-2 rounded-full ${saved ? "bg-success" : "bg-faint"}`} />
        {saved ? <>Connected to <span className="font-mono">{saved.base_url.replace(/^https:\/\//, "")}</span></> : "Not connected"}
      </div>

      <form onSubmit={save} className="space-y-3" noValidate>
        <div>
          <label htmlFor="voicebox-url" className="block text-sm font-medium">
            Voicebox URL
          </label>
          <input
            id="voicebox-url"
            type="url"
            inputMode="url"
            autoComplete="off"
            spellCheck={false}
            required
            placeholder="https://your-tunnel.trycloudflare.com"
            value={url}
            onChange={(e) => setUrl(e.target.value)}
            aria-describedby="voicebox-url-help"
            aria-invalid={error ? true : undefined}
            className={`${input} mt-1.5 font-mono`}
          />
          <p id="voicebox-url-help" className="mt-1.5 text-[13px] text-muted">
            Must be a public https address. For Voicebox on your computer, run{" "}
            <code className="rounded bg-sunken px-1 py-0.5 font-mono text-[12px]">cloudflared tunnel --url http://localhost:17493</code>{" "}
            and paste the URL it prints.
          </p>
        </div>
        <div>
          <label htmlFor="voicebox-token" className="block text-sm font-medium">
            Token <span className="font-normal text-muted">(optional)</span>
          </label>
          <input
            id="voicebox-token"
            type="password"
            autoComplete="new-password"
            placeholder={saved?.has_token ? "Saved — leave empty to keep it" : "Only if a proxy in front of Voicebox asks for one"}
            value={token}
            onChange={(e) => setToken(e.target.value)}
            className={`${input} mt-1.5 font-mono`}
          />
          {saved?.has_token ? (
            <label className="mt-2 flex items-center gap-2 text-[13px] text-muted">
              <input type="checkbox" checked={removeToken} onChange={(e) => setRemoveToken(e.target.checked)} disabled={!!token} />
              Remove the saved token
            </label>
          ) : null}
        </div>

        {error ? (
          <Notice tone="danger" title="Not saved">
            <span data-testid="voicebox-error">{error}</span>
          </Notice>
        ) : null}

        <div className="flex flex-wrap items-center gap-2">
          <button type="submit" className={button.primary} disabled={busy !== null || url.trim().length < 8}>
            {busy === "save" ? "Saving…" : saved ? "Save and test" : "Connect"}
          </button>
          {saved ? (
            <>
              <button type="button" onClick={test} className={button.secondary} disabled={busy !== null}>
                <Icon name="refresh" className="size-4" />
                {busy === "test" ? "Testing…" : "Test connection"}
              </button>
              <button type="button" onClick={disconnect} className={button.ghost} disabled={busy !== null}>
                <Icon name="trash" className="size-4" />
                Disconnect
              </button>
            </>
          ) : null}
        </div>
      </form>

      <div aria-live="polite" data-testid="voicebox-test-result">
        {busy === "test" ? (
          <Notice tone="info" title="Testing the connection…">Calling your Voicebox&apos;s /health and listing its voices.</Notice>
        ) : result?.ok ? (
          <Notice tone="success" title="Connected">
            Voicebox{result.version ? ` ${result.version}` : ""} at {result.host} answered.{" "}
            {result.profiles === 0
              ? "It has no voice profiles yet: create one in Voicebox, then test again."
              : `${result.profiles} voice${result.profiles === 1 ? "" : "s"} now appear${result.profiles === 1 ? "s" : ""} in the voice picker.`}
          </Notice>
        ) : result ? (
          <Notice tone="danger" title="Connection failed">
            {result.error}
            {result.retryable ? " Check that Voicebox and the tunnel are running, then test again." : ""}
          </Notice>
        ) : null}
      </div>
    </div>
  );
}
