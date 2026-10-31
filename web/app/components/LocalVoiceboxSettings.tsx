"use client";

import { useEffect, useState } from "react";
import {
  LOCAL_VOICEBOX_DEFAULT,
  LocalVoiceboxClient,
  LocalVoiceboxError,
  clearLocalVoicebox,
  loadLocalVoicebox,
  normalizeLocalUrl,
  saveLocalVoicebox,
  type LocalVoiceboxErrorKind,
} from "@/lib/localVoicebox";
import { Icon } from "./Icon";
import { useToast } from "./Toast";
import { Notice, button, input } from "./ui";

type Result =
  | { ok: true; host: string; profiles: number; modelLoaded: boolean }
  | { ok: false; kind: LocalVoiceboxErrorKind; message: string };

const FAILURE_TITLE: Record<LocalVoiceboxErrorKind, string> = {
  invalid_url: "Address not valid",
  unreachable: "Voicebox unreachable",
  cors: "Blocked by CORS",
  bad_response: "Bad response",
  timeout: "No answer in time",
  http: "Voicebox returned an error",
  generation_failed: "Voicebox failed",
  cancelled: "Cancelled",
};

function code(text: string) {
  return <code className="rounded bg-sunken px-1 py-0.5 font-mono text-[12px] text-ink">{text}</code>;
}

/** Settings → Integrations → Voicebox → "On this computer". The URL is kept in this browser only. */
export function LocalVoiceboxSettings() {
  const notify = useToast();
  const [saved, setSaved] = useState<string | null>(null);
  const [url, setUrl] = useState(LOCAL_VOICEBOX_DEFAULT);
  const [origin, setOrigin] = useState("");
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<Result | null>(null);

  useEffect(() => {
    const stored = loadLocalVoicebox();
    setSaved(stored);
    if (stored) setUrl(stored);
    setOrigin(window.location.origin);
  }, []);

  async function test(target: string) {
    setBusy(true);
    setResult(null);
    try {
      const vb = new LocalVoiceboxClient(target);
      const health = await vb.health();
      const profiles = await vb.profiles();
      setResult({ ok: true, host: vb.host, profiles: profiles.length, modelLoaded: health.modelLoaded });
    } catch (err) {
      setResult(
        err instanceof LocalVoiceboxError
          ? { ok: false, kind: err.kind, message: err.message }
          : { ok: false, kind: "unreachable", message: "The test stopped with an unexpected error. Try again." },
      );
    } finally {
      setBusy(false);
    }
  }

  async function save(e: React.FormEvent) {
    e.preventDefault();
    let clean: string;
    try {
      clean = normalizeLocalUrl(url);
    } catch (err) {
      setResult({ ok: false, kind: "invalid_url", message: (err as Error).message });
      return;
    }
    saveLocalVoicebox(clean);
    setSaved(clean);
    setUrl(clean);
    await test(clean);
  }

  function forget() {
    clearLocalVoicebox();
    setSaved(null);
    setUrl(LOCAL_VOICEBOX_DEFAULT);
    setResult(null);
    notify("Local Voicebox removed from this browser.", "success");
  }

  return (
    <div className="space-y-4" data-testid="local-voicebox-settings">
      <div className="flex items-center gap-2 text-sm font-medium" data-testid="local-voicebox-state">
        <span aria-hidden className={`inline-block size-2 rounded-full ${saved ? "bg-success" : "bg-faint"}`} />
        {saved ? (
          <>
            Saved in this browser: <span className="font-mono">{saved.replace(/^https?:\/\//, "")}</span>
          </>
        ) : (
          "Not set up in this browser"
        )}
      </div>

      <form onSubmit={save} className="space-y-3" noValidate>
        <div>
          <label htmlFor="local-voicebox-url" className="block text-sm font-medium">
            Local Voicebox address
          </label>
          <input
            id="local-voicebox-url"
            type="url"
            inputMode="url"
            autoComplete="off"
            spellCheck={false}
            value={url}
            onChange={(e) => setUrl(e.target.value)}
            aria-describedby="local-voicebox-help"
            className={`${input} mt-1.5 font-mono`}
          />
          <p id="local-voicebox-help" className="mt-1.5 text-[13px] text-muted">
            Kept in this browser only. Video Studio&apos;s server never sees this address: your browser talks to Voicebox
            and uploads the finished voiceover.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button type="submit" className={button.primary} disabled={busy || url.trim().length < 8}>
            {busy ? "Testing…" : "Save and test"}
          </button>
          {saved ? (
            <>
              <button type="button" onClick={() => test(saved)} className={button.secondary} disabled={busy}>
                <Icon name="refresh" className="size-4" />
                Test connection
              </button>
              <button type="button" onClick={forget} className={button.ghost} disabled={busy}>
                <Icon name="trash" className="size-4" />
                Forget
              </button>
            </>
          ) : null}
        </div>
      </form>

      <div aria-live="polite" data-testid="local-voicebox-result" data-kind={result ? (result.ok ? "ok" : result.kind) : ""}>
        {busy ? (
          <Notice tone="info" title="Testing the connection…">
            Your browser is calling /health and /profiles on your Voicebox.
          </Notice>
        ) : result?.ok ? (
          <Notice tone="success" title="Connected">
            Voicebox at {result.host} answered.{" "}
            {result.profiles === 0
              ? "It has no voice profiles yet: create one in Voicebox, then test again."
              : `${result.profiles} voice${result.profiles === 1 ? "" : "s"} now appear${result.profiles === 1 ? "s" : ""} in the voice picker under "On this computer".`}
          </Notice>
        ) : result ? (
          <Notice tone="danger" title={FAILURE_TITLE[result.kind]}>
            {result.message}
          </Notice>
        ) : null}
      </div>

      <div className="rounded-xl bg-sunken p-4 text-[13px] text-muted" data-testid="local-voicebox-steps">
        <p className="font-medium text-ink">Set up once</p>
        <ol className="mt-2 list-decimal space-y-2 pl-5">
          <li>
            Start Voicebox so that it accepts requests from this site:
            <pre className="mt-1 overflow-x-auto rounded-lg bg-surface p-2 font-mono text-[12px] text-ink" data-testid="local-voicebox-cors">
              VOICEBOX_CORS_ORIGINS={origin || "<this dashboard's address>"}
            </pre>
            Set it in the environment of the Voicebox server (for Docker: {code("-e VOICEBOX_CORS_ORIGINS=…")}). Without
            it the test says &quot;Blocked by CORS&quot;.
          </li>
          <li>
            When Chrome asks to let this site access devices on your local network, click <strong>Allow</strong>. If you
            clicked Block, allow it again in the site settings (the icon left of the address bar).
          </li>
          <li>Use Chrome or Edge. Safari and Firefox can block calls from an https site to your computer; see docs/VOICEBOX.md.</li>
        </ol>
      </div>
    </div>
  );
}
